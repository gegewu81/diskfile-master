"""
diskfile-master 归档方案规划器

核心能力：
- 根据文件分类自动规划目标目录结构
- 按年份/类型/大小分组
- 智能冲突处理策略
- 增量迁移（跳过已存在的文件）
"""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional
from datetime import datetime

from ..models import FileCategory, _human_size, classify_file


class ConflictStrategy(Enum):
    """冲突处理策略"""
    SKIP = "skip"              # 跳过（保留目标）
    OVERWRITE = "overwrite"    # 覆盖（用源替换目标）
    RENAME = "rename"          # 重命名（保留两份）
    ASK = "ask"                # 询问用户


class OrganizeStrategy(Enum):
    """归档策略"""
    # 按类型分组：01_照片/02_视频/03_文档/...
    BY_CATEGORY = "by_category"
    # 按类型+年份：01_照片/2018/ 01_照片/2019/
    BY_CATEGORY_YEAR = "by_category_year"
    # 按年份：2018/2019/2020/
    BY_YEAR = "by_year"
    # 扁平复制（保持原目录结构）
    FLAT = "flat"


# 类型→目录名映射
CATEGORY_DIR_MAP = {
    FileCategory.PHOTO: "01_照片",
    FileCategory.VIDEO: "02_视频",
    FileCategory.MUSIC: "03_音乐",
    FileCategory.DOCUMENT: "04_文档",
    FileCategory.ARCHIVE: "05_压缩包",
    FileCategory.CODE: "06_代码",
    FileCategory.SOFTWARE: "07_程序",
    FileCategory.IMAGE: "08_镜像",
    FileCategory.DATABASE: "09_数据库",
    FileCategory.OTHER: "10_其他",
}


@dataclass
class CopyTask:
    """单个复制任务"""
    src_path: str           # 源文件绝对路径
    dst_path: str           # 目标文件绝对路径
    src_disk_id: int
    src_disk_model: str
    size: int
    category: str
    year: str = ""
    status: str = "pending"  # pending / skipped / copied / error / conflict
    error_msg: str = ""


@dataclass
class OrganizePlan:
    """归档方案"""
    target_disk_id: int
    target_path: str
    strategy: OrganizeStrategy
    tasks: list[CopyTask] = field(default_factory=list)
    conflict_strategy: ConflictStrategy = ConflictStrategy.SKIP
    created_at: str = ""
    dry_run: bool = True

    # 统计
    total_files: int = 0
    total_size: int = 0
    skip_dupes: int = 0
    skip_junk: bool = True  # 是否跳过垃圾文件

    @property
    def total_size_human(self) -> str:
        return _human_size(self.total_size)

    def get_stats(self) -> dict:
        """获取任务统计"""
        stats = {'pending': 0, 'copied': 0, 'skipped': 0, 'error': 0, 'conflict': 0}
        for t in self.tasks:
            if t.status in stats:
                stats[t.status] += 1
        return stats

    def to_json(self) -> dict:
        """序列化为JSON"""
        return {
            'target_disk_id': self.target_disk_id,
            'target_path': self.target_path,
            'strategy': self.strategy.value,
            'conflict_strategy': self.conflict_strategy.value,
            'created_at': self.created_at,
            'total_files': self.total_files,
            'total_size': self.total_size,
            'tasks': [
                {
                    'src': t.src_path,
                    'dst': t.dst_path,
                    'size': t.size,
                    'category': t.category,
                    'status': t.status,
                }
                for t in self.tasks
            ],
        }


class OrganizePlanner:
    """归档方案规划器"""

    def __init__(self, db):
        self.db = db

    def create_plan(
        self,
        target_path: str,
        strategy: OrganizeStrategy = OrganizeStrategy.BY_CATEGORY_YEAR,
        source_disk_ids: Optional[list[int]] = None,
        conflict: ConflictStrategy = ConflictStrategy.SKIP,
        skip_junk: bool = True,
        skip_dupes: bool = True,
        min_size: int = 0,
        categories: Optional[list[str]] = None,
        dry_run: bool = True,
    ) -> OrganizePlan:
        """
        创建归档方案

        Args:
            target_path: 目标盘挂载点路径
            strategy: 归档策略
            source_disk_ids: 源磁盘ID列表（None=全部）
            conflict: 冲突处理策略
            skip_junk: 跳过垃圾文件
            skip_dupes: 跳过已标记为重复的文件
            min_size: 最小文件大小（字节）
            categories: 只归档指定分类（None=全部）
            dry_run: 是否为预览模式
        """
        from ..analyzer.rules import assess_file_value, DataValue

        # 获取目标盘信息
        target_disk = None
        for d in self.db.list_disks():
            if d['mount_point'] == target_path or target_path.startswith(d['mount_point']):
                target_disk = d
                break

        target_disk_id = target_disk['id'] if target_disk else 0
        target_path = str(Path(target_path).resolve())

        plan = OrganizePlan(
            target_disk_id=target_disk_id,
            target_path=target_path,
            strategy=strategy,
            conflict_strategy=conflict,
            skip_junk=skip_junk,
            dry_run=dry_run,
            created_at=datetime.now().isoformat(),
        )

        # 获取源文件
        all_files = self.db.conn.execute("""
            SELECT f.*, d.model as disk_model, d.id as did
            FROM files f
            JOIN disks d ON f.disk_id = d.id
        """).fetchall()

        # 构建目标盘已有文件索引（用于去重/冲突检测）
        existing_files: set[str] = set()
        if target_disk:
            existing = self.db.get_files_by_disk(target_disk['id'], limit=999999)
            existing_files = {Path(e['path']).name for e in existing}

        # 已见文件名→路径（用于检测目标内重名）
        dst_names: dict[str, str] = {}

        for row in all_files:
            f = dict(row)

            # 过滤源盘
            if source_disk_ids and f['disk_id'] not in source_disk_ids:
                continue

            # 跳过目标盘自身的文件
            if f['disk_id'] == target_disk_id:
                continue

            # 跳过重复文件
            if skip_dupes and f.get('is_duplicate'):
                plan.skip_dupes += 1
                continue

            # 跳过垃圾文件
            if skip_junk:
                ext = f['ext'].lower() if f['ext'] else ''
                value = assess_file_value(f['path'], ext, f['size'])
                if value == DataValue.JUNK:
                    continue

            # 大小过滤
            if f['size'] < min_size:
                continue

            # 分类过滤
            if categories:
                cat = f.get('category', '其他')
                if cat not in categories:
                    continue

            # 计算目标路径
            dst_rel = self._compute_dst_path(
                src_path=f['path'],
                ext=f['ext'],
                mtime=f.get('mtime', ''),
                category=f.get('category', '其他'),
                strategy=strategy,
            )
            dst_full = str(Path(target_path) / dst_rel)

            # 冲突检测
            task = CopyTask(
                src_path=f['path'],
                dst_path=dst_full,
                src_disk_id=f['disk_id'],
                src_disk_model=f['disk_model'],
                size=f['size'],
                category=f.get('category', '其他'),
                year=f.get('mtime', '')[:4] if f.get('mtime') else '',
            )

            # 检查目标是否已存在同名文件
            dst_name = Path(dst_full).name
            if dst_name in dst_names or Path(dst_full).exists():
                task.status = "conflict"
            else:
                dst_names[dst_name] = dst_full

            plan.tasks.append(task)
            plan.total_files += 1
            plan.total_size += f['size']

        return plan

    def _compute_dst_path(
        self,
        src_path: str,
        ext: str,
        mtime: str,
        category: str,
        strategy: OrganizeStrategy,
    ) -> str:
        """根据策略计算目标相对路径"""
        src = Path(src_path)
        name = src.name
        cat = classify_file(ext)
        cat_dir = CATEGORY_DIR_MAP.get(cat, "10_其他")
        year = mtime[:4] if mtime and len(mtime) >= 4 else "unknown"

        if strategy == OrganizeStrategy.BY_CATEGORY:
            return f"{cat_dir}/{name}"

        elif strategy == OrganizeStrategy.BY_CATEGORY_YEAR:
            return f"{cat_dir}/{year}/{name}"

        elif strategy == OrganizeStrategy.BY_YEAR:
            return f"{year}/{name}"

        elif strategy == OrganizeStrategy.FLAT:
            # 保持原始目录结构，但去掉挂载点前缀
            parts = src.parts
            # 去掉前2层（/mnt/usb1 或 /media/user/DISK）
            if len(parts) > 2:
                return str(Path(*parts[2:]))
            return name

        return name
