"""
diskfile-master 数据分类与价值评估规则

两类规则：
1. JunkRule — 识别可安全删除的垃圾数据
2. ValueRule — 评估数据的不可再生性
"""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from re import Pattern
import re


class JunkCategory(Enum):
    """垃圾数据类型"""
    TEMP = "临时文件"
    CACHE = "缓存"
    LOG = "日志"
    SYSTEM_JUNK = "系统垃圾"
    DUPLICATE_INSTALLER = "重复安装包"
    OLD_BACKUP = "旧备份"
    THUMBNAIL = "缩略图"
    IDE_GEN = "IDE生成物"
    DOWNLOADABLE = "可重新下载"
    EMPTY = "空文件"


class DataValue(Enum):
    """数据价值等级"""
    IRREPLACEABLE = "不可再生"    # 照片、个人文档、创作内容
    VALUABLE = "有价值"           # 工作文档、代码项目
    REBUILDABLE = "可重建"        # 安装包、影视、音乐
    JUNK = "垃圾"                 # 临时文件、缓存
    UNKNOWN = "待定"


@dataclass
class JunkRule:
    """垃圾数据匹配规则"""
    category: JunkCategory
    description: str
    # 匹配条件（任一命中即标记）
    patterns: list[str] = field(default_factory=list)      # 路径正则
    extensions: set[str] = field(default_factory=set)      # 精确扩展名
    exact_names: set[str] = field(default_factory=set)     # 精确文件名
    max_size: int = 0                                      # 大于此值的不算垃圾(0=不限)
    min_size: int = 0                                      # 小于此值的不算垃圾
    _compiled: list[Pattern] = field(default_factory=list, repr=False)

    def __post_init__(self):
        self._compiled = [re.compile(p, re.IGNORECASE) for p in self.patterns]

    def match(self, rel_path: str, name: str, ext: str, size: int) -> bool:
        """判断文件是否匹配此垃圾规则"""
        # 大小过滤
        if self.max_size > 0 and size > self.max_size:
            return False
        if self.min_size > 0 and size < self.min_size:
            return False
        # 精确文件名
        if name.lower() in self._exact_names_lower:
            return True
        # 精确扩展名
        if ext.lower() in self.extensions:
            return True
        # 路径正则
        for pat in self._compiled:
            if pat.search(rel_path):
                return True
        return False

    @property
    def _exact_names_lower(self) -> set[str]:
        return {n.lower() for n in self.exact_names}


# ═══════════════════════════════════════════════
#  垃圾数据规则库
# ═══════════════════════════════════════════════

JUNK_RULES: list[JunkRule] = [
    # --- 临时文件 ---
    JunkRule(
        category=JunkCategory.TEMP,
        description="系统与应用临时文件",
        patterns=[
            r'[\\/]tmp[\\/]',
            r'[\\/]temp[\\/]',
            r'[\\/]\.tmp[\\/]',
            r'\.tmp$',
            r'\.temp$',
            r'~\$',
            r'\.swp$',
            r'\.swo$',
            r'\.bak$',
            r'[\\/]Thumbs\.db$',
            r'[\\/]Desktop\.ini$',
            r'[\\:]\.DS_Store$',
            r'[\\/]\.DS_Store$',
        ],
        max_size=100 * 1024 * 1024,  # >100MB的不自动标为垃圾
    ),

    # --- 缓存 ---
    JunkRule(
        category=JunkCategory.CACHE,
        description="浏览器与应用缓存",
        patterns=[
            r'[\\/]cache[\\/]',
            r'[\\/]Cache[\\/]',
            r'[\\/]__pycache__[\\/]',
            r'[\\/]node_modules[\\/]',
            r'[\\/]\.npm[\\/]',
            r'[\\/]\.cache[\\/]',
            r'[\\/]\.gradle[\\/]',
            r'[\\/]\.m2[\\/]',
            r'[\\/]pip-cache[\\/]',
            r'[\\/]\.chromium[\\/]',
            r'[\\/]Code Cache[\\/]',
            r'[\\/]CachedData[\\/]',
            r'[\\/]CachedExtensions[\\/]',
            r'[\\/]GPUCache[\\/]',
            r'[\\/]Service Worker[\\/]',
            r'\.cache$',
        ],
        extensions={
            '.pyc', '.pyo', '.class', '.o', '.obj',
        },
        max_size=500 * 1024 * 1024,  # >500MB的缓存目录可能有价值
    ),

    # --- 日志 ---
    JunkRule(
        category=JunkCategory.LOG,
        description="日志文件",
        patterns=[
            r'[\\/]logs?[\\/]',
            r'[\\/]Log[\\/]',
            r'[\\/]log[\\/]',
        ],
        extensions={'.log', '.logs'},
        max_size=50 * 1024 * 1024,  # >50MB的日志可能有分析价值
    ),

    # --- IDE 生成物 ---
    JunkRule(
        category=JunkCategory.IDE_GEN,
        description="IDE自动生成的文件",
        patterns=[
            r'[\\/]\.idea[\\/]',
            r'[\\/]\.vscode[\\/]',
            r'[\\/]\.vs[\\/]',
            r'[\\/]target[\\/]',  # Maven/Java
            r'[\\/]build[\\/]',   # Gradle/CMake
            r'[\\/]out[\\/]',     # IntelliJ
            r'[\\/]dist[\\/]',    # Python wheel
            r'[\\/]\.pytest_cache[\\/]',
            r'[\\/]htmlcov[\\/]',
            r'[\\/]\.coverage',
            r'[\\/]coverage\.html',
        ],
    ),

    # --- 缩略图 ---
    JunkRule(
        category=JunkCategory.THUMBNAIL,
        description="系统缩略图缓存",
        patterns=[
            r'[\\/]\.thumbnails[\\/]',
            r'[\\/]Thumb[\\/]',
            r'[\\/]thumbnail[\\/]',
        ],
        max_size=10 * 1024 * 1024,
    ),

    # --- 可重新下载的安装包 ---
    JunkRule(
        category=JunkCategory.DOWNLOADABLE,
        description="可重新下载的安装程序（大文件）",
        patterns=[
            r'[\\/]Downloads[\\/]',
            r'[\\/]下载[\\/]',
        ],
        extensions={
            '.exe', '.msi', '.dmg', '.app',
            '.deb', '.rpm', '.apk',
            '.iso',
        },
        min_size=10 * 1024 * 1024,  # <10MB的可能是小工具，保留
    ),

    # --- 重复安装包（不限路径） ---
    JunkRule(
        category=JunkCategory.DUPLICATE_INSTALLER,
        description="散落各处的安装包",
        extensions={
            '.exe', '.msi', '.dmg',
            '.deb', '.rpm', '.apk',
        },
        min_size=10 * 1024 * 1024,
    ),

    # --- 空文件 ---
    JunkRule(
        category=JunkCategory.EMPTY,
        description="空文件（0字节）",
        patterns=[r'\.empty$', r'^\.__$'],  # fallback匹配
        max_size=0,
        min_size=0,
    ),

    # --- 系统垃圾 ---
    JunkRule(
        category=JunkCategory.SYSTEM_JUNK,
        description="系统回收站与系统文件",
        patterns=[
            r'[\\/]\$RECYCLE\.BIN[\\/]',
            r'[\\/]System Volume Information[\\/]',
            r'[\\/]\.Trashes[\\/]',
            r'[\\/]\.fseventsd[\\/]',
            r'[\\/]\.Spotlight-V100[\\/]',
            r'[\\/]found\.\d+[\\/]',
        ],
    ),
]


# ═══════════════════════════════════════════════
#  数据价值评估规则
# ═══════════════════════════════════════════════

# 不可再生数据 — 照片/视频/个人文档
IRREPLACEABLE_EXTENSIONS = {
    # 照片（含RAW）
    '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.tif',
    '.raw', '.cr2', '.nef', '.heic', '.arw', '.dng', '.orf',
    # 个人视频
    '.mov', '.mp4', '.avi', '.3gp', '.mts', '.m2ts',
    # 个人文档
    '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.pdf', '.rtf', '.odt', '.ods', '.odp',
    # 音频录音
    '.wav', '.m4a', '.aac',
}

# 有价值数据 — 代码项目/工作文件
VALUABLE_PATTERNS = [
    r'[\\/]\.git[\\/]',        # Git仓库
    r'[\\/]\.idea[\\/]',       # IntelliJ
    r'[\\/]src[\\/]',         # 源代码目录
    r'[\\/]project[\\/]',     # 项目目录
    r'[\\/]workspace[\\/]',   # 工作区
    r'[\\/]工作[\\/]',        # 工作目录
    r'[\\/]文档[\\/]',        # 文档目录
    r'[\\/]资料[\\/]',        # 资料目录
    r'\.py$', r'\.js$', r'\.ts$', r'\.java$', r'\.go$',
    r'\.cpp$', r'\.c$', r'\.h$', r'\.rs$',
]

# 可重建数据 — 影视/音乐/游戏/软件
REBUILDABLE_EXTENSIONS = {
    '.mp4', '.mkv', '.avi', '.wmv', '.flv', '.rmvb', '.ts', '.webm',  # 影视
    '.mp3', '.flac', '.ogg', '.wma', '.opus',  # 音乐
    '.zip', '.rar', '.7z', '.tar', '.gz',     # 压缩包（不含项目压缩）
}


def assess_file_value(rel_path: str, ext: str, size: int) -> DataValue:
    """评估单个文件的数据价值"""
    ext_lower = ext.lower()

    # 0: 空文件直接标为垃圾
    if size == 0:
        return DataValue.JUNK

    # 1. 检查是否匹配垃圾规则
    for rule in JUNK_RULES:
        if rule.match(rel_path, Path(rel_path).name, ext_lower, size):
            return DataValue.JUNK

    # 2. 检查是否为不可再生数据
    if ext_lower in IRREPLACEABLE_EXTENSIONS:
        return DataValue.IRREPLACEABLE

    # 3. 检查是否有价值数据
    import re
    for pat in VALUABLE_PATTERNS:
        if re.search(pat, rel_path, re.IGNORECASE):
            return DataValue.VALUABLE

    # 4. 检查是否为可重建数据
    if ext_lower in REBUILDABLE_EXTENSIONS:
        return DataValue.REBUILDABLE

    return DataValue.UNKNOWN
