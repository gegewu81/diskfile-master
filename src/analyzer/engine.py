"""
diskfile-master 分析引擎

Phase 2 核心功能：
- 跨盘重叠分析（哪些数据在多块盘上重复存在）
- 唯一数据识别（只在某一块盘上存在的珍贵数据）
- 垃圾数据识别（可安全删除的文件）
- 数据价值评估（不可再生 vs 可重建）
"""
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..models import (
    DiskInfo, FileEntry, FileCategory,
    DedupGroup, _human_size,
)
from ..db import DiskFileDB
from .rules import (
    JunkRule, JUNK_RULES, JunkCategory,
    DataValue, assess_file_value,
)


@dataclass
class OverlapItem:
    """跨盘重叠的文件组（基于文件名+大小，不依赖hash）"""
    name: str
    size: int
    locations: list[tuple[int, str, str]] = field(default_factory=list)
    # (disk_id, disk_model, file_path)

    @property
    def disk_count(self) -> int:
        return len(self.locations)

    @property
    def size_human(self) -> str:
        return _human_size(self.size)


@dataclass
class UniqueDataItem:
    """独有数据（只在一块盘上存在）"""
    disk_id: int
    disk_model: str
    file_path: str
    name: str
    size: int
    category: str
    value: DataValue


@dataclass
class JunkItem:
    """垃圾数据条目"""
    file_path: str
    name: str
    size: int
    disk_id: int
    disk_model: str
    junk_category: JunkCategory
    rule_description: str


@dataclass
class AnalysisResult:
    """完整的分析结果"""
    # 重叠分析
    overlap_groups: list[OverlapItem] = field(default_factory=list)
    overlap_total_wasted: int = 0  # 重叠文件中可释放的空间

    # 唯一数据
    unique_items: list[UniqueDataItem] = field(default_factory=list)
    unique_total_size: int = 0
    unique_irreplaceable_size: int = 0

    # 垃圾数据
    junk_items: list[JunkItem] = field(default_factory=list)
    junk_total_size: int = 0
    junk_by_category: dict[str, dict] = field(default_factory=dict)

    # 价值评估
    value_summary: dict[str, dict] = field(default_factory=dict)
    # {DataValue.value: {'count': N, 'size': N}}


class DiskAnalyzer:
    """磁盘分析引擎"""

    def __init__(self, db: DiskFileDB):
        self.db = db

    def analyze_all(self, progress_callback=None) -> AnalysisResult:
        """运行全部分析"""
        result = AnalysisResult()

        self._analyze_overlap(result, progress_callback)
        self._analyze_unique(result, progress_callback)
        self._analyze_junk(result, progress_callback)
        self._analyze_value(result, progress_callback)

        return result

    # ─── 重叠分析（基于文件名+大小） ───

    def _analyze_overlap(self, result: AnalysisResult, progress_callback=None):
        """基于文件名+大小检测跨盘重叠（不依赖hash，更快）"""
        # 查询所有文件，按(name, size)分组
        rows = self.db.conn.execute("""
            SELECT f.name, f.size, f.disk_id, d.model as disk_model, f.path
            FROM files f
            JOIN disks d ON f.disk_id = d.id
            ORDER BY f.name, f.size
        """).fetchall()

        # 按 (name, size) 分组
        groups: dict[tuple[str, int], list] = {}
        for r in rows:
            key = (r['name'].lower(), r['size'])
            if key not in groups:
                groups[key] = []
            groups[key].append(r)

        # 筛选跨盘的组（出现在2+块盘上）
        for (name, size), items in groups.items():
            disk_ids = set(item['disk_id'] for item in items)
            if len(disk_ids) < 2:
                continue
            if size == 0:
                continue

            locations = [
                (item['disk_id'], item['disk_model'], item['path'])
                for item in items
            ]
            result.overlap_groups.append(OverlapItem(
                name=name,
                size=size,
                locations=locations,
            ))

        # 计算可释放空间（每组只保留1份）
        result.overlap_total_wasted = sum(
            g.size * (g.disk_count - 1) for g in result.overlap_groups
        )

        # 按浪费空间排序
        result.overlap_groups.sort(key=lambda x: x.size * (x.disk_count - 1), reverse=True)

    # ─── 唯一数据识别 ───

    def _analyze_unique(self, result: AnalysisResult, progress_callback=None):
        """识别只在某一块盘上存在的文件（珍贵的不可再生数据）"""
        # 用 hash 比较最准确；无 hash 时用 (name, size) 比较
        rows = self.db.conn.execute("""
            SELECT f.id, f.disk_id, f.path, f.name, f.size, f.category,
                   f.hash_xxh, d.model as disk_model
            FROM files f
            JOIN disks d ON f.disk_id = d.id
            ORDER BY f.disk_id
        """).fetchall()

        # 构建文件索引：以 hash 为 key
        hash_index: dict[str, list] = {}
        # 无 hash 的以 (name, size) 为 key
        name_index: dict[tuple[str, int], list] = {}

        for r in rows:
            entry = dict(r)
            if r['hash_xxh']:
                hash_index.setdefault(r['hash_xxh'], []).append(entry)
            else:
                key = (r['name'].lower(), r['size'])
                name_index.setdefault(key, []).append(entry)

        # 找出"唯一"文件（只在一块盘上出现）
        seen_in_multi = set()  # 出现在多块盘的 file id

        for entries in hash_index.values():
            disk_ids = set(e['disk_id'] for e in entries)
            if len(disk_ids) > 1:
                seen_in_multi.update(e['id'] for e in entries)

        for entries in name_index.values():
            disk_ids = set(e['disk_id'] for e in entries)
            if len(disk_ids) > 1:
                seen_in_multi.update(e['id'] for e in entries)

        # 标记唯一文件
        for r in rows:
            if r['id'] in seen_in_multi:
                continue
            if r['size'] == 0:
                continue

            value = assess_file_value(r['path'], Path(r['path']).suffix or '', r['size'])
            item = UniqueDataItem(
                disk_id=r['disk_id'],
                disk_model=r['disk_model'],
                file_path=r['path'],
                name=r['name'],
                size=r['size'],
                category=r['category'],
                value=value,
            )
            result.unique_items.append(item)
            result.unique_total_size += r['size']
            if value == DataValue.IRREPLACEABLE:
                result.unique_irreplaceable_size += r['size']

        # 按价值排序：不可再生 > 有价值 > 其他
        value_order = {DataValue.IRREPLACEABLE: 0, DataValue.VALUABLE: 1,
                       DataValue.UNKNOWN: 2, DataValue.REBUILDABLE: 3, DataValue.JUNK: 4}
        result.unique_items.sort(key=lambda x: value_order.get(x.value, 99))

    # ─── 垃圾数据识别 ───

    def _analyze_junk(self, result: AnalysisResult, progress_callback=None):
        """扫描所有文件，匹配垃圾数据规则"""
        rows = self.db.conn.execute("""
            SELECT f.path, f.name, f.size, f.disk_id, d.model as disk_model
            FROM files f
            JOIN disks d ON f.disk_id = d.id
        """).fetchall()

        for i, r in enumerate(rows):
            rel_path = r['path']
            name = r['name']
            ext = Path(rel_path).suffix.lower()
            size = r['size']

            for rule in JUNK_RULES:
                if rule.match(rel_path, name, ext, size):
                    item = JunkItem(
                        file_path=rel_path,
                        name=name,
                        size=size,
                        disk_id=r['disk_id'],
                        disk_model=r['disk_model'],
                        junk_category=rule.category,
                        rule_description=rule.description,
                    )
                    result.junk_items.append(item)
                    result.junk_total_size += size

                    cat_name = rule.category.value
                    if cat_name not in result.junk_by_category:
                        result.junk_by_category[cat_name] = {'count': 0, 'size': 0}
                    result.junk_by_category[cat_name]['count'] += 1
                    result.junk_by_category[cat_name]['size'] += size
                    break  # 一个文件只匹配第一个规则

            if progress_callback and i % 1000 == 0:
                progress_callback(i, len(rows))

        # 按大小排序
        result.junk_items.sort(key=lambda x: x.size, reverse=True)

    # ─── 数据价值评估 ───

    def _analyze_value(self, result: AnalysisResult, progress_callback=None):
        """全局数据价值统计"""
        rows = self.db.conn.execute("""
            SELECT f.path, f.size, f.category
            FROM files f
        """).fetchall()

        summary: dict[str, dict] = {}
        for v in DataValue:
            summary[v.value] = {'count': 0, 'size': 0}

        for r in rows:
            ext = Path(r['path']).suffix.lower()
            value = assess_file_value(r['path'], ext, r['size'])
            summary[value.value]['count'] += 1
            summary[value.value]['size'] += r['size']

        result.value_summary = summary

    # ─── 单盘分析 ───

    def analyze_disk(self, disk_id: int) -> dict:
        """分析单块盘的数据构成"""
        disk = self.db.get_disk(disk_id)
        if not disk:
            return {'error': f'磁盘 {disk_id} 不存在'}

        files = self.db.get_files_by_disk(disk_id, limit=999999)

        value_counts = {v.value: {'count': 0, 'size': 0} for v in DataValue}
        junk_count = 0
        junk_size = 0

        for f in files:
            ext = f['ext'].lower() if f['ext'] else ''
            value = assess_file_value(f['path'], ext, f['size'])
            value_counts[value.value]['count'] += 1
            value_counts[value.value]['size'] += f['size']
            if value == DataValue.JUNK:
                junk_count += 1
                junk_size += f['size']

        return {
            'disk': disk,
            'total_files': len(files),
            'total_size': sum(f['size'] for f in files),
            'value_breakdown': value_counts,
            'junk_files': junk_count,
            'junk_size': junk_size,
        }
