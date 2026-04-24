"""
diskfile-master 核心数据模型
"""
from __future__ import annotations
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional
import json


class DiskInterface(Enum):
    SATA = "sata"
    USB = "usb"
    NVME = "nvme"
    UNKNOWN = "unknown"


class DiskFormFactor(Enum):
    HDD_35 = "3.5\""
    HDD_25 = "2.5\""
    SSD_25 = "2.5\" SSD"
    SSD_M2 = "M.2 SSD"
    UNKNOWN = "unknown"


class FileCategory(Enum):
    PHOTO = "照片"
    VIDEO = "视频"
    MUSIC = "音乐"
    DOCUMENT = "文档"
    ARCHIVE = "压缩包"
    SOFTWARE = "程序"
    CODE = "代码"
    IMAGE = "镜像"
    DATABASE = "数据库"
    OTHER = "其他"


# 扩展名→分类映射
EXT_CATEGORY_MAP: dict[str, FileCategory] = {}

_BASE_MAP = {
    FileCategory.PHOTO: {
        '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.tif',
        '.raw', '.cr2', '.nef', '.heic', '.webp', '.svg', '.ico',
        '.arw', '.dng', '.orf', '.rw2', '.psd',
    },
    FileCategory.VIDEO: {
        '.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.rmvb',
        '.ts', '.m4v', '.3gp', '.webm', '.mpg', '.mpeg', '.vob',
    },
    FileCategory.MUSIC: {
        '.mp3', '.flac', '.wav', '.aac', '.ogg', '.wma', '.m4a',
        '.ape', '.alac', '.opus', '.wv',
    },
    FileCategory.DOCUMENT: {
        '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
        '.txt', '.md', '.csv', '.rtf', '.odt', '.ods', '.odp',
        '.pages', '.numbers', '.key', '.epub', '.mobi',
    },
    FileCategory.ARCHIVE: {
        '.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz',
        '.zst', '.lz4', '.cab', '.iso', '.dmg',
    },
    FileCategory.SOFTWARE: {
        '.exe', '.msi', '.deb', '.rpm', '.apk', '.app',
        '.bat', '.cmd', '.ps1', '.sh',
    },
    FileCategory.CODE: {
        '.py', '.js', '.ts', '.java', '.c', '.cpp', '.h', '.go',
        '.rs', '.rb', '.php', '.swift', '.kt', '.cs', '.html',
        '.css', '.scss', '.json', '.xml', '.yaml', '.yml', '.toml',
        '.sql', '.r', '.lua', '.vim', '.el',
    },
    FileCategory.IMAGE: {
        '.iso', '.img', '.gho', '.vhd', '.vmdk', '.wim',
    },
    FileCategory.DATABASE: {
        '.db', '.sqlite', '.sqlite3', '.sql', '.mdb', '.accdb',
    },
}

for cat, exts in _BASE_MAP.items():
    for ext in exts:
        EXT_CATEGORY_MAP[ext] = cat


def classify_file(ext: str) -> FileCategory:
    """根据扩展名分类文件"""
    return EXT_CATEGORY_MAP.get(ext.lower(), FileCategory.OTHER)


@dataclass
class DiskInfo:
    """磁盘硬件信息"""
    device: str = ""                 # /dev/sda
    mount_point: str = ""            # /mnt/usb1
    model: str = "unknown"
    serial: str = "unknown"
    size_bytes: int = 0
    used_bytes: int = 0
    free_bytes: int = 0
    filesystem: str = "unknown"
    interface: DiskInterface = DiskInterface.UNKNOWN
    form_factor: DiskFormFactor = DiskFormFactor.UNKNOWN
    temperature: Optional[int] = None   # 摄氏度
    smart_status: str = "unknown"       # ok/warn/fail/unknown
    scan_time: str = ""                 # ISO格式扫描时间

    @property
    def size_human(self) -> str:
        return _human_size(self.size_bytes)

    @property
    def used_human(self) -> str:
        return _human_size(self.used_bytes)

    @property
    def free_human(self) -> str:
        return _human_size(self.free_bytes)

    @property
    def usage_pct(self) -> float:
        if self.size_bytes == 0:
            return 0
        return self.used_bytes / self.size_bytes * 100

    def to_dict(self) -> dict:
        d = asdict(self)
        d['interface'] = self.interface.value
        d['form_factor'] = self.form_factor.value
        return d


@dataclass
class FileEntry:
    """单个文件条目"""
    path: str = ""
    name: str = ""
    ext: str = ""
    size: int = 0
    mtime: str = ""           # ISO格式
    category: FileCategory = FileCategory.OTHER
    hash_xxh: str = ""        # xxhash指纹（可选）
    hash_full: str = ""       # 完整内容hash（可选）
    disk_id: int = 0          # 所属磁盘ID（SQLite外键）
    is_duplicate: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d['category'] = self.category.value
        return d


@dataclass
class ScanReport:
    """扫描报告摘要"""
    disk: DiskInfo
    total_files: int = 0
    total_dirs: int = 0
    total_size: int = 0
    categories: dict[str, dict] = field(default_factory=dict)
    year_dist: dict[str, dict] = field(default_factory=dict)
    top_extensions: list[tuple[str, int, int]] = field(default_factory=list)
    large_files: list[tuple[str, int]] = field(default_factory=list)
    directory_tree: str = ""


@dataclass
class DedupGroup:
    """一组重复文件"""
    hash: str = ""
    size: int = 0
    files: list[FileEntry] = field(default_factory=list)
    wasted_bytes: int = 0  # 冗余占用

    @property
    def wasted_human(self) -> str:
        return _human_size(self.wasted_bytes)


@dataclass
class DiskRecommendation:
    """盘用途推荐"""
    disk: DiskInfo
    role: str = ""           # nas_system / nas_storage / cold_backup / portable / download / archive
    reason: str = ""
    needs: list[str] = field(default_factory=list)   # 需要的配件


def _human_size(size_bytes: int) -> str:
    if size_bytes < 0:
        return "0 B"
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    i = 0
    size = float(size_bytes)
    while size >= 1024 and i < len(units) - 1:
        size /= 1024
        i += 1
    return f"{size:.1f} {units[i]}"
