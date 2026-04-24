"""
diskfile-master 报告生成器
"""
from __future__ import annotations
from datetime import datetime
from pathlib import Path
from .models import ScanReport, _human_size
from .db import DiskFileDB


def generate_disk_report(report: ScanReport) -> str:
    """生成单盘Markdown报告"""
    lines = []
    disk = report.disk

    lines.append(f"# 磁盘扫描报告")
    lines.append("")
    lines.append(f"- 扫描时间: {disk.scan_time or datetime.now().isoformat()}")
    lines.append(f"- 设备: {disk.device}")
    lines.append(f"- 型号: {disk.model}")
    lines.append(f"- 序列号: {disk.serial}")
    lines.append(f"- 接口: {disk.interface.value}")
    lines.append(f"- 文件系统: {disk.filesystem}")
    lines.append(f"- 挂载点: {disk.mount_point}")
    lines.append(f"- SMART状态: {disk.smart_status}")
    if disk.temperature:
        lines.append(f"- 温度: {disk.temperature}°C")
    lines.append("")

    # 空间概览
    lines.append("## 空间概览")
    lines.append("")
    lines.append("| 项目 | 大小 |")
    lines.append("|---|---|")
    lines.append(f"| 总容量 | {_human_size(disk.size_bytes)} |")
    lines.append(f"| 已使用 | {_human_size(disk.used_bytes)} ({disk.usage_pct:.1f}%) |")
    lines.append(f"| 可用 | {_human_size(disk.free_bytes)} |")
    lines.append("")

    # 扫描统计
    lines.append("## 扫描统计")
    lines.append("")
    lines.append(f"- 文件总数: {report.total_files:,}")
    lines.append(f"- 目录总数: {report.total_dirs:,}")
    lines.append(f"- 扫描到文件总大小: {_human_size(report.total_size)}")
    lines.append("")

    # 分类统计
    if report.categories:
        lines.append("## 文件分类统计")
        lines.append("")
        lines.append("| 类别 | 文件数 | 大小 | 占比 |")
        lines.append("|---|---|---|---|")
        total = report.total_size if report.total_size > 0 else 1
        for cat_name in ['照片', '视频', '音乐', '文档', '压缩包', '程序', '代码', '镜像', '数据库', '其他']:
            c = report.categories.get(cat_name, {})
            cnt = c.get('count', 0)
            sz = c.get('size', 0)
            if cnt > 0:
                pct = sz / total * 100
                lines.append(f"| {cat_name} | {cnt:,} | {_human_size(sz)} | {pct:.1f}% |")
        lines.append("")

    # 年份分布
    if report.year_dist:
        lines.append("## 年份分布")
        lines.append("")
        lines.append("| 年份 | 文件数 | 大小 |")
        lines.append("|---|---|---|")
        for year in sorted(report.year_dist.keys()):
            y = report.year_dist[year]
            lines.append(f"| {year} | {y['count']:,} | {_human_size(y['size'])} |")
        lines.append("")

    # 大文件
    if report.large_files:
        lines.append("## 大文件 (>1GB)")
        lines.append("")
        for path, size in report.large_files[:20]:
            lines.append(f"- `{path}` — {_human_size(size)}")
        lines.append("")

    # 扩展名TOP20
    if report.top_extensions:
        lines.append("## 扩展名TOP20")
        lines.append("")
        lines.append("| 扩展名 | 文件数 | 大小 |")
        lines.append("|---|---|---|")
        for ext, cnt, sz in report.top_extensions:
            lines.append(f"| {ext or '(无)'} | {cnt:,} | {_human_size(sz)} |")
        lines.append("")

    return "\n".join(lines)


def generate_overview(db: DiskFileDB) -> str:
    """生成多盘总览报告"""
    overview = db.get_overview()
    lines = []

    lines.append("# 磁盘总览")
    lines.append("")
    lines.append(f"扫描时间: {datetime.now().isoformat()}")
    lines.append("")

    # 盘列表
    lines.append("## 磁盘列表")
    lines.append("")
    lines.append("| # | 型号 | 容量 | 已用 | SMART | 文件数 | 挂载点 |")
    lines.append("|---|---|---|---|---|---|---|")
    for i, d in enumerate(overview['disks'], 1):
        fc = db.get_file_count(d['id'])
        pct = d['used_bytes'] / d['size_bytes'] * 100 if d['size_bytes'] else 0
        lines.append(
            f"| {i} | {d['model']} | {_human_size(d['size_bytes'])} | "
            f"{_human_size(d['used_bytes'])} ({pct:.0f}%) | {d['smart_status']} | "
            f"{fc:,} | {d['mount_point']} |"
        )
    lines.append("")

    # 总计
    lines.append("## 总计")
    lines.append("")
    lines.append(f"- 磁盘数: {overview['disk_count']}")
    lines.append(f"- 文件总数: {overview['total_files']:,}")
    lines.append(f"- 数据总量: {_human_size(overview['total_size'])}")
    lines.append("")

    # 分类统计
    if overview['categories']:
        lines.append("## 全盘分类统计")
        lines.append("")
        lines.append("| 类别 | 文件数 | 大小 |")
        lines.append("|---|---|---|")
        for cat in overview['categories']:
            lines.append(
                f"| {cat['category']} | {cat['cnt']:,} | {_human_size(cat['total_size'])} |"
            )
        lines.append("")

    # 去重摘要
    dup = overview.get('duplicate', {})
    if dup and dup.get('dup_groups', 0) > 0:
        lines.append("## 重复文件摘要")
        lines.append("")
        lines.append(f"- 重复组数: {dup['dup_groups']:,}")
        lines.append(f"- 重复文件数: {dup.get('dup_files', 0):,}")
        lines.append(f"- 冗余占用: {_human_size(dup.get('wasted_bytes', 0))}")
        lines.append("")

    return "\n".join(lines)


def generate_dedup_report(groups: list) -> str:
    """生成去重报告"""
    from .models import DedupGroup

    lines = []
    lines.append("# 跨盘重复文件报告")
    lines.append("")

    total_wasted = sum(g.wasted_bytes for g in groups)
    lines.append(f"**共 {len(groups)} 组重复，冗余占用 {_human_size(total_wasted)}**")
    lines.append("")

    for i, group in enumerate(groups[:50], 1):  # 最多显示50组
        lines.append(f"## 重复组 {i}")
        lines.append(f"文件大小: {_human_size(group.size)} × {len(group.files)}份 "
                      f"(冗余 {_human_size(group.wasted_bytes)})")
        lines.append("")
        for f in group.files:
            lines.append(f"- `{f.path}` ({f.category.value})")
        lines.append("")

    if len(groups) > 50:
        lines.append(f"... 共 {len(groups)} 组，仅显示前50组")
        lines.append("")

    return "\n".join(lines)


def generate_analysis_report(result) -> str:
    """生成完整分析报告"""
    from .analyzer.engine import AnalysisResult
    from .models import _human_size

    lines = []
    lines.append("# 磁盘数据分析报告")
    lines.append("")

    # ── 一、重叠分析 ──
    lines.append("## 一、跨盘重叠分析")
    lines.append("")
    lines.append(f"**重叠文件组: {len(result.overlap_groups)} 组**")
    lines.append(f"**重叠冗余占用: {_human_size(result.overlap_total_wasted)}**")
    lines.append("")

    if result.overlap_groups:
        lines.append("### 重叠 TOP 20（按浪费空间排序）")
        lines.append("")
        lines.append("| 文件名 | 大小 | 出现次数 | 分布磁盘 |")
        lines.append("|---|---|---|---|")
        for g in result.overlap_groups[:20]:
            disks_str = ", ".join(
                f"{loc[1]}" for loc in g.locations
            )
            lines.append(
                f"| `{g.name}` | {_human_size(g.size)} | "
                f"{g.disk_count}盘 | {disks_str} |"
            )
        lines.append("")

    # ── 二、唯一数据 ──
    lines.append("## 二、唯一数据（仅存在于一块盘）")
    lines.append("")
    lines.append(f"**唯一数据总量: {_human_size(result.unique_total_size)}**")
    lines.append(f"**其中不可再生数据: {_human_size(result.unique_irreplaceable_size)}**")
    lines.append("")

    if result.unique_items:
        from .analyzer.rules import DataValue
        # 不可再生的
        irreplaceable = [i for i in result.unique_items if i.value == DataValue.IRREPLACEABLE]
        if irreplaceable:
            lines.append("### ⚠️ 不可再生的唯一数据（最重要！）")
            lines.append("")
            lines.append("| 文件路径 | 大小 | 所在磁盘 |")
            lines.append("|---|---|---|")
            for item in irreplaceable[:30]:
                lines.append(
                    f"| `{item.file_path}` | {_human_size(item.size)} | "
                    f"{item.disk_model} |"
                )
            if len(irreplaceable) > 30:
                lines.append(f"| ... 共 {len(irreplaceable)} 个 | | |")
            lines.append("")

        # 有价值的
        valuable = [i for i in result.unique_items if i.value == DataValue.VALUABLE]
        if valuable:
            lines.append(f"### 有价值的唯一数据（{len(valuable)} 个）")
            lines.append("")
            lines.append("| 文件路径 | 大小 | 所在磁盘 |")
            lines.append("|---|---|---|")
            for item in valuable[:20]:
                lines.append(
                    f"| `{item.file_path}` | {_human_size(item.size)} | "
                    f"{item.disk_model} |"
                )
            lines.append("")

    # ── 三、数据价值评估 ──
    lines.append("## 三、数据价值分布")
    lines.append("")
    lines.append("| 价值等级 | 文件数 | 大小 | 说明 |")
    lines.append("|---|---|---|---|")

    value_desc = {
        "不可再生": "个人照片、视频、文档 — 删了就没有了",
        "有价值": "工作文档、代码项目 — 重建成本高",
        "可重建": "影视、音乐、安装包 — 可重新下载",
        "垃圾": "临时文件、缓存 — 可安全删除",
        "待定": "无法自动判断 — 需人工检查",
    }

    total_valued = sum(
        v['size'] for v in result.value_summary.values()
    )
    for val_name, stats in result.value_summary.items():
        if stats['count'] > 0:
            pct = stats['size'] / total_valued * 100 if total_valued else 0
            desc = value_desc.get(val_name, "")
            lines.append(
                f"| {val_name} | {stats['count']:,} | "
                f"{_human_size(stats['size'])} ({pct:.1f}%) | {desc} |"
            )
    lines.append("")

    # ── 四、总结 ──
    lines.append("## 四、总结与建议")
    lines.append("")
    lines.append(f"- 📊 跨盘重叠可释放: **{_human_size(result.overlap_total_wasted)}**")
    lines.append(f"- 🗑️ 垃圾数据可清理: **{_human_size(result.junk_total_size)}**")
    lines.append(f"- 💎 不可再生唯一数据: **{_human_size(result.unique_irreplaceable_size)}**（务必保留！）")
    potential_free = result.overlap_total_wasted + result.junk_total_size
    lines.append(f"- 💡 总计潜在可释放空间: **{_human_size(potential_free)}**")
    lines.append("")

    return "\n".join(lines)


def generate_analysis_report_single(result: dict) -> str:
    """生成单盘分析报告"""
    from .models import _human_size

    lines = []
    disk = result['disk']
    lines.append(f"# 单盘分析: {disk['model']}")
    lines.append("")
    lines.append(f"- 容量: {_human_size(disk['size_bytes'])}  已用: {_human_size(disk['used_bytes'])}")
    lines.append(f"- 文件总数: {result['total_files']:,}  数据总量: {_human_size(result['total_size'])}")
    lines.append(f"- 垃圾文件: {result['junk_files']:,} ({_human_size(result['junk_size'])})")
    lines.append("")

    lines.append("## 数据价值分布")
    lines.append("")
    lines.append("| 价值等级 | 文件数 | 大小 |")
    lines.append("|---|---|---|")
    for val_name, stats in result['value_breakdown'].items():
        if stats['count'] > 0:
            lines.append(
                f"| {val_name} | {stats['count']:,} | {_human_size(stats['size'])} |"
            )
    lines.append("")

    return "\n".join(lines)


def generate_junk_report(result) -> str:
    """生成垃圾数据报告"""
    from .analyzer.engine import AnalysisResult
    from .models import _human_size

    lines = []
    lines.append("# 垃圾数据扫描报告")
    lines.append("")

    # 总览
    lines.append(f"**发现 {len(result.junk_items):,} 个垃圾文件，总计 {_human_size(result.junk_total_size)}**")
    lines.append("")

    # 按类别汇总
    if result.junk_by_category:
        lines.append("## 按类别统计")
        lines.append("")
        lines.append("| 类别 | 文件数 | 大小 |")
        lines.append("|---|---|---|")
        for cat_name, stats in sorted(
            result.junk_by_category.items(), key=lambda x: x[1]['size'], reverse=True
        ):
            lines.append(f"| {cat_name} | {stats['count']:,} | {_human_size(stats['size'])} |")
        lines.append("")

    # 大文件垃圾 TOP 30
    if result.junk_items:
        lines.append("## 垃圾大文件 TOP 30")
        lines.append("")
        lines.append("| 文件路径 | 大小 | 类别 |")
        lines.append("|---|---|---|")
        for item in result.junk_items[:30]:
            lines.append(
                f"| `{item.file_path}` | {_human_size(item.size)} | "
                f"{item.junk_category.value} |"
            )
        if len(result.junk_items) > 30:
            lines.append(f"| ... 共 {len(result.junk_items):,} 个 | | |")
        lines.append("")

    # 清理建议
    lines.append("## 清理建议")
    lines.append("")
    lines.append("1. 先检查上述列表，确认没有误判")
    lines.append("2. 建议先用 `diskfile junk` 预览，确认后再加 `--delete` 执行")
    lines.append("3. 安装包类（可重新下载）可优先清理")
    lines.append("4. 缓存/临时文件可放心删除")
    lines.append(f"5. 清理后可释放约 **{_human_size(result.junk_total_size)}** 空间")
    lines.append("")

    return "\n".join(lines)


def generate_organize_report(plan) -> str:
    """生成归档方案报告"""
    from .models import _human_size

    lines = []
    mode = "预览模式" if plan.dry_run else "执行模式"

    lines.append(f"# 归档方案 ({mode})")
    lines.append("")
    lines.append(f"- 目标路径: `{plan.target_path}`")
    lines.append(f"- 归档策略: {plan.strategy.value}")
    lines.append(f"- 冲突处理: {plan.conflict_strategy.value}")
    lines.append(f"- 跳过垃圾: {'是' if plan.skip_junk else '否'}")
    lines.append(f"- 创建时间: {plan.created_at}")
    lines.append("")

    # 统计
    lines.append("## 任务统计")
    lines.append("")
    stats = plan.get_stats()
    lines.append(f"| 状态 | 文件数 |")
    lines.append("|---|---|")
    lines.append(f"| 待处理 | {stats.get('pending', 0):,} |")
    lines.append(f"| 已复制 | {stats.get('copied', 0):,} |")
    lines.append(f"| 已跳过 | {stats.get('skipped', 0):,} |")
    lines.append(f"| 冲突 | {stats.get('conflict', 0):,} |")
    lines.append(f"| 失败 | {stats.get('error', 0):,} |")
    lines.append("")
    lines.append(f"**总计: {plan.total_files:,} 个文件，{_human_size(plan.total_size)}**")
    lines.append("")

    # 按分类统计
    if plan.tasks:
        cat_stats: dict[str, dict] = {}
        for t in plan.tasks:
            if t.category not in cat_stats:
                cat_stats[t.category] = {'count': 0, 'size': 0}
            cat_stats[t.category]['count'] += 1
            cat_stats[t.category]['size'] += t.size

        lines.append("## 按分类统计")
        lines.append("")
        lines.append("| 分类 | 文件数 | 大小 |")
        lines.append("|---|---|---|")
        for cat, s in sorted(cat_stats.items(), key=lambda x: x[1]['size'], reverse=True):
            lines.append(f"| {cat} | {s['count']:,} | {_human_size(s['size'])} |")
        lines.append("")

    # 目标目录结构预览
    if plan.tasks:
        lines.append("## 目标目录结构预览")
        lines.append("")
        dirs: dict[str, int] = {}
        for t in plan.tasks:
            rel = str(Path(t.dst_path).relative_to(plan.target_path))
            parts = Path(rel).parts
            if len(parts) >= 2:
                dir_key = str(Path(*parts[:2]))
            elif len(parts) == 1:
                dir_key = "(根目录)"
            else:
                dir_key = rel
            dirs[dir_key] = dirs.get(dir_key, 0) + 1

        lines.append("| 目标目录 | 文件数 |")
        lines.append("|---|---|")
        for d, cnt in sorted(dirs.items(), key=lambda x: x[1], reverse=True)[:30]:
            lines.append(f"| `{d}/` | {cnt:,} |")
        lines.append("")

    # 冲突文件列表
    conflicts = [t for t in plan.tasks if t.status == "conflict"]
    if conflicts:
        lines.append("## ⚠️ 冲突文件")
        lines.append("")
        for t in conflicts[:20]:
            lines.append(f"- `{t.src_path}` → `{t.dst_path}`")
        if len(conflicts) > 20:
            lines.append(f"- ... 共 {len(conflicts)} 个冲突")
        lines.append("")

    return "\n".join(lines)


def generate_plan_report(result) -> str:
    """生成硬盘分配规划报告"""
    from .planner.engine import PlannerResult, DiskRole, DataTier
    from .models import _human_size

    lines = []
    lines.append("# 硬盘分配方案")
    lines.append("")
    lines.append(f"- 生成时间: {result.created_at}")
    lines.append(f"- 数据总量: {_human_size(result.total_data)}")
    lines.append(f"- 总容量: {_human_size(result.total_capacity)}")
    lines.append(f"- 综合利用率: {result.utilization_pct:.1f}%")
    lines.append("")

    # ── 一、冷热分层 ──
    lines.append("## 一、数据冷热分层")
    lines.append("")
    lines.append("| 层级 | 文件数 | 数据量 | 占比 | 主要分类 |")
    lines.append("|---|---|---|---|---|")

    total_data = max(result.total_data, 1)
    for ts in result.tier_stats:
        if ts.file_count == 0:
            continue
        pct = ts.total_size / total_data * 100
        # 找出该层级top3分类
        top_cats = sorted(ts.categories.items(), key=lambda x: -x[1])[:3]
        cat_str = "、".join(c for c, _ in top_cats)
        lines.append(
            f"| {ts.tier.label} | {ts.file_count:,} | "
            f"{_human_size(ts.total_size)} ({pct:.1f}%) | {cat_str} |"
        )
    lines.append("")

    # ── 二、磁盘角色分配 ──
    lines.append("## 二、磁盘角色分配")
    lines.append("")
    lines.append("| # | 型号 | 容量 | 角色 | 分配数据 | 利用率 | 说明 |")
    lines.append("|---|---|---|---|---|---|---|")

    for i, a in enumerate(result.assignments, 1):
        lines.append(
            f"| {i} | {a.disk.model} | {_human_size(a.disk.size_bytes)} | "
            f"{a.role.label} | {_human_size(a.assigned_size)} | "
            f"{a.utilization_pct:.0f}% | {a.reason} |"
        )
    lines.append("")

    # ── 三、容量规划 ──
    lines.append("## 三、容量规划")
    lines.append("")
    lines.append("| 磁盘 | 角色 | 分配数据 | 可用空间 | 警告 |")
    lines.append("|---|---|---|---|---|")

    for a in result.assignments:
        warning = ""
        if a.utilization_pct > 90:
            warning = "🔴 接近满载"
        elif a.utilization_pct > 80:
            warning = "🟡 较高"
        elif a.utilization_pct < 30:
            warning = "🟢 空闲较多"
        lines.append(
            f"| {a.disk.model} | {a.role.label} | "
            f"{_human_size(a.assigned_size)} | {_human_size(a.available_after)} | {warning} |"
        )
    lines.append("")

    # ── 四、迁移建议 ──
    lines.append("## 四、迁移建议")
    lines.append("")

    if result.migrations:
        lines.append(f"**共 {len(result.migrations)} 个迁移建议**")
        lines.append("")
        lines.append("| 源磁盘 | 目标磁盘 | 层级 | 文件数 | 数据量 | 操作 |")
        lines.append("|---|---|---|---|---|---|")

        for m in result.migrations:
            action_icon = "📋 复制" if m.action == "copy" else "📦 移动"
            lines.append(
                f"| {m.source_disk_model} | {m.target_disk_model} | "
                f"{m.tier.label} | {m.file_count:,} | {_human_size(m.total_size)} | {action_icon} |"
            )
        lines.append("")
        lines.append("### 建议")
        lines.append("")
        lines.append("1. 先执行**复制**操作确认数据完整")
        lines.append("2. 验证后再执行**移动**释放源盘空间")
        lines.append("3. 每次迁移前先确认目标盘有足够空间")
        lines.append("")
    else:
        lines.append("当前数据分布合理，无需迁移。")
        lines.append("")

    # ── 五、总结 ──
    lines.append("## 五、总结")
    lines.append("")
    if result.warnings:
        lines.append("### ⚠️ 注意事项")
        lines.append("")
        for w in result.warnings:
            lines.append(f"- {w}")
        lines.append("")

    hot = next((t for t in result.tier_stats if t.tier == DataTier.HOT), None)
    cold = next((t for t in result.tier_stats if t.tier == DataTier.COLD), None)
    frozen = next((t for t in result.tier_stats if t.tier == DataTier.FROZEN), None)

    lines.append(f"- 🔥 热数据: {_human_size(hot.total_size) if hot else '0 B'}（应放在NAS系统盘/主存储）")
    lines.append(f"- ❄️ 冷数据: {_human_size(cold.total_size) if cold else '0 B'}（可放冷备份盘）")
    lines.append(f"- 🧊 冰封数据: {_human_size(frozen.total_size) if frozen else '0 B'}（可放归档盘）")
    if result.migrations:
        migrate_size = sum(m.total_size for m in result.migrations)
        lines.append(f"- 📦 待迁移数据量: {_human_size(migrate_size)}")
    lines.append("")

    return "\n".join(lines)
