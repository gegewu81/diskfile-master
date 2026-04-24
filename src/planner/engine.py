"""
diskfile-master Phase 4: Planner Engine
硬盘分配方案 — 角色分配、冷热分层、容量规划、迁移方案

核心逻辑：
1. 收集所有磁盘 + 文件数据
2. 按容量/性能/SMART 给每块盘分角色
3. 按文件时间/类型分冷热层级
4. 匹配层级到磁盘，生成迁移方案
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from ..models import DiskInfo, DiskInterface, DiskFormFactor, _human_size
from ..db import DiskFileDB


class DiskRole(Enum):
    """磁盘角色"""
    NAS_SYSTEM = "nas_system"       # NAS 系统盘（快速、可靠）
    NAS_STORAGE = "nas_storage"     # NAS 主存储（大容量）
    COLD_BACKUP = "cold_backup"     # 冷备份（HDD，SMART ok）
    PORTABLE = "portable"           # 便携盘（小容量）
    DOWNLOAD = "download"           # 下载/临时缓冲
    ARCHIVE = "archive"             # 深度归档

    @property
    def label(self) -> str:
        return {
            DiskRole.NAS_SYSTEM: "NAS系统盘",
            DiskRole.NAS_STORAGE: "NAS主存储",
            DiskRole.COLD_BACKUP: "冷备份",
            DiskRole.PORTABLE: "便携盘",
            DiskRole.DOWNLOAD: "下载缓冲",
            DiskRole.ARCHIVE: "深度归档",
        }[self]

    @property
    def priority(self) -> int:
        """优先级（数值越小越优先分配数据）"""
        return {
            DiskRole.NAS_SYSTEM: 0,
            DiskRole.NAS_STORAGE: 1,
            DiskRole.COLD_BACKUP: 2,
            DiskRole.PORTABLE: 3,
            DiskRole.DOWNLOAD: 4,
            DiskRole.ARCHIVE: 5,
        }[self]


class DataTier(Enum):
    """数据冷热层级"""
    HOT = "hot"           # 近1年，常用数据
    WARM = "warm"         # 1-3年
    COLD = "cold"         # 3-5年
    FROZEN = "frozen"     # 5年以上，几乎不访问

    @property
    def label(self) -> str:
        return {
            DataTier.HOT: "热数据（近1年）",
            DataTier.WARM: "温数据（1-3年）",
            DataTier.COLD: "冷数据（3-5年）",
            DataTier.FROZEN: "冰封数据（5年+）",
        }[self]


@dataclass
class TierStats:
    """某个冷热层级的统计"""
    tier: DataTier
    file_count: int = 0
    total_size: int = 0
    categories: dict[str, int] = field(default_factory=dict)  # cat -> size

    @property
    def size_human(self) -> str:
        return _human_size(self.total_size)


@dataclass
class DiskAssignment:
    """单块磁盘的分配方案"""
    disk: DiskInfo
    role: DiskRole
    assigned_tiers: list[DataTier] = field(default_factory=list)
    assigned_size: int = 0          # 分配的数据总量
    available_after: int = 0        # 分配后剩余空间
    utilization_pct: float = 0.0
    reason: str = ""

    @property
    def assigned_human(self) -> str:
        return _human_size(self.assigned_size)

    @property
    def available_human(self) -> str:
        return _human_size(self.available_after)


@dataclass
class MigrationStep:
    """迁移步骤"""
    source_disk_id: int
    source_disk_model: str
    target_disk_id: int
    target_disk_model: str
    tier: DataTier
    file_count: int = 0
    total_size: int = 0
    action: str = "copy"  # copy / move

    @property
    def size_human(self) -> str:
        return _human_size(self.total_size)


@dataclass
class PlannerResult:
    """规划结果"""
    created_at: str = ""
    tier_stats: list[TierStats] = field(default_factory=list)
    assignments: list[DiskAssignment] = field(default_factory=list)
    migrations: list[MigrationStep] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_data: int = 0
    total_capacity: int = 0

    @property
    def utilization_pct(self) -> float:
        if self.total_capacity == 0:
            return 0
        return self.total_data / self.total_capacity * 100


# ─── 角色分配规则 ───

# 角色容量阈值（字节）
_ROLE_THRESHOLDS = {
    'small': 120 * 1024**3,     # <120GB → portable
    'medium': 500 * 1024**3,    # <500GB → download/cold
    'large': 2000 * 1024**3,    # <2TB → nas_storage
    # ≥2TB → nas_system/nas_storage
}


class StoragePlanner:
    """存储规划引擎"""

    def __init__(self, db: DiskFileDB):
        self.db = db

    def plan(self) -> PlannerResult:
        """生成完整规划方案"""
        result = PlannerResult(created_at=datetime.now().isoformat())

        # 1. 收集磁盘信息
        disks = self.db.list_disks()
        if not disks:
            result.warnings.append("没有已扫描的磁盘数据")
            return result

        # 2. 按文件年份分析冷热分层
        self._compute_tier_stats(result)

        # 3. 给每块盘分配角色
        self._assign_roles(disks, result)

        # 4. 匹配层级到磁盘
        self._match_tiers_to_disks(result)

        # 5. 生成迁移建议
        self._generate_migrations(result)

        # 6. 汇总
        result.total_data = sum(t.total_size for t in result.tier_stats)
        result.total_capacity = sum(
            a.disk.size_bytes for a in result.assignments
        )

        return result

    def _compute_tier_stats(self, result: PlannerResult):
        """按文件修改时间计算冷热层级统计"""
        rows = self.db.conn.execute("""
            SELECT f.size, f.category,
                   substr(f.mtime, 1, 4) as year
            FROM files f
            WHERE f.size > 0 AND f.mtime IS NOT NULL
        """).fetchall()

        now_year = datetime.now().year
        tier_map: dict[DataTier, TierStats] = {
            tier: TierStats(tier=tier) for tier in DataTier
        }

        for r in rows:
            try:
                file_year = int(r['year'])
            except (ValueError, TypeError):
                file_year = now_year
            age = now_year - file_year

            # 分配层级
            if age <= 1:
                tier = DataTier.HOT
            elif age <= 3:
                tier = DataTier.WARM
            elif age <= 5:
                tier = DataTier.COLD
            else:
                tier = DataTier.FROZEN

            ts = tier_map[tier]
            ts.file_count += 1
            ts.total_size += r['size']
            cat = r['category'] or '其他'
            ts.categories[cat] = ts.categories.get(cat, 0) + r['size']

        result.tier_stats = [tier_map[t] for t in DataTier]

    def _assign_roles(self, disks: list[dict], result: PlannerResult):
        """根据磁盘硬件特征分配角色"""
        # 转换为 DiskInfo 对象
        disk_infos = []
        for d in disks:
            info = DiskInfo(
                device=d['device'],
                mount_point=d.get('mount_point', ''),
                model=d.get('model', 'unknown'),
                serial=d.get('serial', 'unknown'),
                size_bytes=d.get('size_bytes', 0),
                used_bytes=d.get('used_bytes', 0),
                free_bytes=d.get('free_bytes', 0),
                filesystem=d.get('filesystem', 'unknown'),
                interface=DiskInterface(d.get('interface', 'unknown')),
                form_factor=DiskFormFactor(d.get('form_factor', 'unknown')),
                smart_status=d.get('smart_status', 'unknown'),
                temperature=d.get('temperature'),
                scan_time=d.get('scan_time', ''),
            )
            disk_infos.append(info)

        # 按容量降序排列
        disk_infos.sort(key=lambda d: d.size_bytes, reverse=True)

        assigned_roles: list[DiskRole] = []
        for disk in disk_infos:
            role, reason = self._evaluate_role(disk, assigned_roles, len(disk_infos))
            assigned_roles.append(role)
            result.assignments.append(DiskAssignment(
                disk=disk,
                role=role,
                reason=reason,
            ))

    def _evaluate_role(
        self, disk: DiskInfo,
        existing_roles: list[DiskRole],
        total_disks: int,
    ) -> tuple[DiskRole, str]:
        """评估单块磁盘的角色"""
        size = disk.size_bytes
        is_ssd = disk.form_factor in (DiskFormFactor.SSD_25, DiskFormFactor.SSD_M2)
        is_hdd = disk.form_factor in (DiskFormFactor.HDD_35, DiskFormFactor.HDD_25)
        smart_ok = disk.smart_status in ('ok', 'unknown')
        is_large = size >= _ROLE_THRESHOLDS['large']
        is_medium = _ROLE_THRESHOLDS['small'] <= size < _ROLE_THRESHOLDS['large']
        is_small = size < _ROLE_THRESHOLDS['small']

        # 已分配角色计数
        role_count = {}
        for r in existing_roles:
            role_count[r] = role_count.get(r, 0) + 1

        # ─── 决策树 ───

        # 规则1: SMART fail → 只做归档（数据拷走后退役）
        if disk.smart_status == 'fail':
            return DiskRole.ARCHIVE, "SMART状态异常，建议拷贝数据后退役"

        # 规则1.5: SMART warn → 降低优先级，放在兜底逻辑
        smart_warn = disk.smart_status == 'warn'

        # 规则2: 小盘 → 便携
        if is_small:
            return DiskRole.PORTABLE, f"容量{_human_size(size)}较小，适合做便携盘"

        # 规则3: 最大且SSD → NAS系统盘
        if is_large and is_ssd and not smart_warn and role_count.get(DiskRole.NAS_SYSTEM, 0) == 0:
            return DiskRole.NAS_SYSTEM, f"SSD {_human_size(size)}，适合做NAS系统盘"

        # 规则4: 最大HDD → NAS主存储
        if is_large and is_hdd and not smart_warn and role_count.get(DiskRole.NAS_STORAGE, 0) == 0:
            return DiskRole.NAS_STORAGE, f"大容量HDD {_human_size(size)}，适合做主存储"

        # 规则5: SSD已分完，次大HDD → NAS主存储
        if is_large and not smart_warn and role_count.get(DiskRole.NAS_STORAGE, 0) == 0:
            return DiskRole.NAS_STORAGE, f"大容量 {_human_size(size)}，做主存储"

        # 规则6: 中等HDD + SMART ok → 冷备份
        if is_medium and is_hdd and smart_ok:
            if role_count.get(DiskRole.COLD_BACKUP, 0) < 2:
                return DiskRole.COLD_BACKUP, f"中等容量HDD {_human_size(size)}，做冷备份"

        # 规则7: 剩余 → 下载缓冲或归档
        if role_count.get(DiskRole.DOWNLOAD, 0) == 0 and is_medium:
            return DiskRole.DOWNLOAD, f"{_human_size(size)}，做下载缓冲"

        # 规则8: 兜底 → 归档
        return DiskRole.ARCHIVE, f"{_human_size(size)}，做深度归档"

    def _match_tiers_to_disks(self, result: PlannerResult):
        """将冷热层级匹配到磁盘角色"""
        # 角色优先承载的层级
        role_tier_map: dict[DiskRole, list[DataTier]] = {
            DiskRole.NAS_SYSTEM: [DataTier.HOT],
            DiskRole.NAS_STORAGE: [DataTier.HOT, DataTier.WARM],
            DiskRole.COLD_BACKUP: [DataTier.WARM, DataTier.COLD],
            DiskRole.PORTABLE: [DataTier.HOT],  # 便携盘只放少量热数据
            DiskRole.DOWNLOAD: [DataTier.HOT],
            DiskRole.ARCHIVE: [DataTier.COLD, DataTier.FROZEN],
        }

        for assignment in result.assignments:
            preferred_tiers = role_tier_map.get(assignment.role, [DataTier.COLD])

            # 同角色的盘数量（提到循环外避免重复计算）
            same_role_count = sum(
                1 for a in result.assignments if a.role == assignment.role
            )

            # 计算该盘能承载多少数据
            assigned_size = 0
            assigned_tiers = []

            for tier in preferred_tiers:
                ts = next((t for t in result.tier_stats if t.tier == tier), None)
                if ts is None or ts.total_size == 0:
                    continue

                # 同角色的盘平分该层级数据
                share = ts.total_size // same_role_count

                # 不超过磁盘容量
                if assigned_size + share <= assignment.disk.size_bytes:
                    assigned_size += share
                    assigned_tiers.append(tier)
                else:
                    # 塞到80%为止
                    target = int(assignment.disk.size_bytes * 0.8)
                    remaining = target - assigned_size
                    if remaining > 0:
                        assigned_size += min(remaining, ts.total_size)
                        assigned_tiers.append(tier)

            assignment.assigned_tiers = assigned_tiers
            assignment.assigned_size = assigned_size
            assignment.available_after = assignment.disk.size_bytes - assigned_size
            assignment.utilization_pct = (
                assigned_size / assignment.disk.size_bytes * 100
                if assignment.disk.size_bytes > 0 else 0
            )

    def _generate_migrations(self, result: PlannerResult):
        """生成迁移建议"""
        # 预构建 device+serial → disk_id 映射（避免 N+1 查询）
        disk_id_map: dict[tuple[str, str], int] = {}
        disk_rows = self.db.conn.execute("SELECT id, device, serial FROM disks").fetchall()
        for r in disk_rows:
            disk_id_map[(r['device'], r['serial'])] = r['id']

        def get_disk_id(assignment: DiskAssignment) -> int:
            return disk_id_map.get((assignment.disk.device, assignment.disk.serial), 0)

        # 获取每块盘当前数据按年份分布
        disk_year_data = self.db.conn.execute("""
            SELECT f.disk_id, substr(f.mtime, 1, 4) as year,
                   COUNT(*) as cnt, SUM(f.size) as total_size
            FROM files f
            WHERE f.size > 0 AND f.mtime IS NOT NULL
            GROUP BY f.disk_id, year
            ORDER BY f.disk_id, year
        """).fetchall()

        # 构建 disk_id → {year: {count, size}} 映射
        disk_data: dict[int, dict[str, dict]] = {}
        for r in disk_year_data:
            if r['disk_id'] not in disk_data:
                disk_data[r['disk_id']] = {}
            disk_data[r['disk_id']][r['year']] = {
                'count': r['cnt'],
                'size': r['total_size'],
            }

        # 找到归档盘和冷备份盘（接收冷数据的）
        archive_disks = [
            a for a in result.assignments
            if a.role == DiskRole.ARCHIVE or a.role == DiskRole.COLD_BACKUP
        ]
        nas_disks = [
            a for a in result.assignments
            if a.role in (DiskRole.NAS_SYSTEM, DiskRole.NAS_STORAGE)
        ]

        now_year = datetime.now().year

        # 简化迁移逻辑：
        # - 非NAS盘上的热数据 → 应迁移到NAS
        # - NAS盘上的冷冻数据 → 应迁移到归档盘
        for assignment in result.assignments:
            disk_id = get_disk_id(assignment)
            if disk_id == 0:
                continue

            year_data = disk_data.get(disk_id, {})
            if not year_data:
                continue

            # 非NAS盘上的热数据 → 迁到NAS
            if assignment.role not in (DiskRole.NAS_SYSTEM, DiskRole.NAS_STORAGE):
                hot_size = 0
                hot_count = 0
                for year, stats in year_data.items():
                    try:
                        age = now_year - int(year)
                    except (ValueError, TypeError):
                        continue
                    if age <= 1:
                        hot_size += stats['size']
                        hot_count += stats['count']

                if hot_count > 0 and nas_disks:
                    target = nas_disks[0]
                    result.migrations.append(MigrationStep(
                        source_disk_id=disk_id,
                        source_disk_model=assignment.disk.model,
                        target_disk_id=get_disk_id(target),
                        target_disk_model=target.disk.model,
                        tier=DataTier.HOT,
                        file_count=hot_count,
                        total_size=hot_size,
                        action="copy",
                    ))

            # NAS盘上的冷冻数据 → 迁到归档
            if assignment.role in (DiskRole.NAS_SYSTEM, DiskRole.NAS_STORAGE) and archive_disks:
                cold_size = 0
                cold_count = 0
                for year, stats in year_data.items():
                    try:
                        age = now_year - int(year)
                    except (ValueError, TypeError):
                        continue
                    if age > 5:
                        cold_size += stats['size']
                        cold_count += stats['count']

                if cold_count > 0:
                    target = archive_disks[0]
                    result.migrations.append(MigrationStep(
                        source_disk_id=disk_id,
                        source_disk_model=assignment.disk.model,
                        target_disk_id=get_disk_id(target),
                        target_disk_model=target.disk.model,
                        tier=DataTier.FROZEN,
                        file_count=cold_count,
                        total_size=cold_size,
                        action="move",
                    ))
