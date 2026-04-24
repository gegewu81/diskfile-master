"""
diskfile-master CLI 入口
"""
from __future__ import annotations
import sys
from pathlib import Path
from typing import Optional
from datetime import datetime

try:
    import click
except ImportError:
    # 简易fallback
    import argparse
    click = None

from .scanner.engine import find_usb_disks, scan_disk
from .db import DiskFileDB, DEFAULT_DB_PATH
from .report import (
    generate_disk_report, generate_overview, generate_dedup_report,
    generate_analysis_report, generate_junk_report,
)
from .analyzer.engine import DiskAnalyzer
from .organizer.plan import OrganizePlanner, OrganizeStrategy, ConflictStrategy
from .organizer.engine import OrganizeExecutor
from .safety import SafetyContext


def _human_size(size: int) -> str:
    if size < 0:
        return "0 B"
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    i = 0
    s = float(size)
    while s >= 1024 and i < len(units) - 1:
        s /= 1024
        i += 1
    return f"{s:.1f} {units[i]}"


# ========== Click版CLI ==========

if click:
    @click.group()
    @click.version_option(version="0.1.0")
    def cli():
        """diskfile-master - 老硬盘重生计划"""
        pass

    @cli.command()
    @click.argument('path', required=False)
    @click.option('--hash/--no-hash', default=False, help="是否计算文件hash（较慢）")
    @click.option('--depth', '-d', default=5, help="最大扫描深度")
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    def scan(path, hash, depth, db_path):
        """扫描磁盘。PATH为挂载点路径，不指定则列出可用磁盘。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        if not path:
            # 列出可用磁盘
            disks = find_usb_disks()
            if not disks:
                click.echo("未检测到USB外接磁盘。")
                click.echo("请插入硬盘后重试，或手动指定挂载点路径。")
                sys.exit(1)

            click.echo(f"\n检测到 {len(disks)} 个外接磁盘:\n")
            for i, d in enumerate(disks, 1):
                pct = d.usage_pct
                click.echo(f"  [{i}] {d.model} ({_human_size(d.size_bytes)}) "
                           f"已用{pct:.0f}%  SMART:{d.smart_status}")
                click.echo(f"      设备: {d.device}  挂载: {d.mount_point}")
                if d.temperature:
                    click.echo(f"      温度: {d.temperature}°C")
                click.echo()

            click.echo("用法: diskfile scan <挂载点路径>")
            click.echo("例如: diskfile scan /mnt/usb1")
            click.echo("     diskfile scan /media/user/TOSHIBA")
            return

        # 执行扫描
        click.echo(f"\n正在扫描: {path}")
        click.echo(f"(深度={depth}, hash={'开启' if hash else '关闭'})\n")

        def progress(current, total, current_path):
            if total > 0:
                pct = current / total * 100
                click.echo(f"\r  进度: {current:,}/{total:,} ({pct:.0f}%) - {current_path[:60]}", nl=False)

        report = scan_disk(
            mount_point=path,
            db=db,
            max_depth=depth,
            compute_hash=hash,
            progress_callback=progress,
        )

        click.echo(f"\r{'':80}")  # 清行
        click.echo(f"\n扫描完成!")
        click.echo(f"  文件: {report.total_files:,}")
        click.echo(f"  目录: {report.total_dirs:,}")
        click.echo(f"  大小: {_human_size(report.total_size)}")

        # 生成并保存报告
        md = generate_disk_report(report)
        report_dir = Path.home() / "disk_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_file = report_dir / f"scan_{report.disk.model}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
        report_file.write_text(md, encoding='utf-8')
        # 查找 disk_id 保存报告
        disk_row = db.conn.execute(
            "SELECT id FROM disks WHERE device=? AND serial=?",
            (report.disk.device, report.disk.serial)
        ).fetchone()
        if disk_row:
            db.save_report(disk_row['id'], 'markdown', md)

        click.echo(f"\n报告已保存: {report_file}")
        db.close()

    @cli.command()
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    def overview(db_path):
        """查看所有已扫描磁盘的总览。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        ov = db.get_overview()
        if ov['disk_count'] == 0:
            click.echo("还没有扫描过任何磁盘。请先用 diskfile scan 扫描。")
            db.close()
            return

        click.echo(generate_overview(db))
        db.close()

    @cli.command()
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    @click.option('--limit', '-n', default=50, help="最多显示的重复组数")
    def dedup(db_path, limit):
        """检测跨盘重复文件（需先scan并开启--hash）。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        # 检查是否有hash数据
        ov = db.get_overview()
        if ov['disk_count'] == 0:
            click.echo("还没有扫描过任何磁盘。请先用 diskfile scan 扫描。")
            db.close()
            return

        summary = db.get_duplicate_summary()
        if summary['dup_groups'] == 0:
            click.echo("未发现重复文件。")
            click.echo("提示: 需要在扫描时开启 --hash 选项才能检测重复。")
            click.echo("例如: diskfile scan /mnt/usb1 --hash")
            db.close()
            return

        groups = db.find_duplicates()
        click.echo(generate_dedup_report(groups[:limit]))
        db.close()

    @cli.command()
    @click.option('--health', 'do_health', is_flag=True, help='读取SMART健康信息')
    @click.option('--scan', 'do_scan', is_flag=True, help='执行坏道扫描（耗时较长，只读安全）')
    def disks(do_health, do_scan):
        """列出当前连接的USB磁盘。"""
        usb_disks = find_usb_disks()
        if not usb_disks:
            click.echo("未检测到USB外接磁盘。")
            return

        if do_health or do_scan:
            from .safety.health import check_health
            click.echo(f"\n磁盘健康检查...\n")
            for i, d in enumerate(usb_disks, 1):
                click.echo(f"  [{i}] {d.model} ({d.serial})")
                click.echo(f"      设备: {d.device}")

                report = check_health(d.device, scan_badblocks=do_scan)
                click.echo(report.summary)
                click.echo()
        else:
            click.echo(f"\n当前连接的USB磁盘 ({len(usb_disks)}):\n")
            for i, d in enumerate(usb_disks, 1):
                click.echo(f"  [{i}] {d.model}")
                click.echo(f"      设备: {d.device}")
                click.echo(f"      挂载: {d.mount_point}")
                click.echo(f"      容量: {_human_size(d.size_bytes)} "
                            f"(已用 {_human_size(d.used_bytes)}, {d.usage_pct:.0f}%)")
                click.echo(f"      接口: {d.interface.value}  "
                            f"文件系统: {d.filesystem}")
                click.echo(f"      SMART: {d.smart_status}"
                            + (f"  温度: {d.temperature}°C" if d.temperature else ""))
                click.echo()

    @cli.command('analyze')
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    @click.option('--disk', 'disk_id', type=int, default=None, help="只分析指定磁盘ID")
    @click.option('--llm-classify', is_flag=True, help="用LLM辅助分类'其他'类文件")
    @click.option('--llm-model', default=None, help="LLM模型名（默认 glm-4-flash）")
    @click.option('--min-confidence', type=float, default=0.6, help="最低置信度阈值（默认0.6）")
    @click.option('--dry-run', 'llm_dry_run', is_flag=True, help="LLM分类只预览不写入数据库")
    def analyze_cmd(db_path, disk_id, llm_classify, llm_model, min_confidence, llm_dry_run):
        """分析已扫描的磁盘数据（重叠/唯一/价值评估）。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        ov = db.get_overview()
        if ov['disk_count'] == 0:
            click.echo("还没有扫描过任何磁盘。请先用 diskfile scan 扫描。")
            db.close()
            return

        click.echo("正在分析...")
        analyzer = DiskAnalyzer(db)

        if disk_id is not None:
            result = analyzer.analyze_disk(disk_id)
            click.echo(generate_analysis_report_single(result))
        else:
            result = analyzer.analyze_all()
            click.echo(generate_analysis_report(result))

            # 保存报告
            from datetime import datetime
            report_dir = Path.home() / "disk_reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            report_file = report_dir / f"analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
            report_file.write_text(generate_analysis_report(result), encoding='utf-8')
            click.echo(f"\n详细报告已保存: {report_file}")

        # LLM 辅助分类
        if llm_classify:
            from .safety import LLMClassifier, PrivacyGuard

            # 获取待分类文件
            pending = db.get_pending_files('其他')
            if not pending:
                click.echo("\n✅ 没有待分类的文件（所有文件已有明确分类）。")
                db.close()
                return

            click.echo(f"\n🤖 LLM 辅助分类：共 {len(pending)} 个待分类文件")

            # 初始化分类器
            classifier = LLMClassifier(model=llm_model)
            if not classifier.is_configured:
                click.echo("\n❌ 未配置 LLM API Key。请设置环境变量：")
                click.echo("   export DISKFILE_LLM_API_KEY=your-key")
                click.echo("   # 或")
                click.echo("   export GLM_API_KEY=your-key")
                db.close()
                return

            click.echo(f"   模型: {classifier.model}")
            click.echo(f"   批大小: {classifier.batch_size} 个/批")
            click.echo(f"   总批数: {(len(pending) + classifier.batch_size - 1) // classifier.batch_size}")
            if llm_dry_run:
                click.echo("   模式: 📋 DRY-RUN（只预览不写入）")
            click.echo()

            privacy = PrivacyGuard()

            def progress(batch_num, total_batches, classified):
                click.echo(
                    f"\r  批次 {batch_num}/{total_batches} "
                    f"({classified}/{len(pending)} 已分类)"
                    + " " * 20,
                    nl=False,
                )

            # 执行分类
            classify_result = classifier.classify_batch(
                pending,
                privacy_guard=privacy,
                progress_callback=progress,
            )
            click.echo()  # 换行

            # 显示结果摘要
            action_counts: dict[str, int] = {}
            for r in classify_result.results:
                action_counts[r.suggested_action] = action_counts.get(r.suggested_action, 0) + 1

            click.echo(f"\n📊 LLM 分类结果:")
            click.echo(f"   成功分类: {classify_result.classified}/{classify_result.total}")
            for action, cnt in sorted(action_counts.items(), key=lambda x: -x[1]):
                icon = {"keep": "✅", "archive": "📁", "delete": "🗑️", "review": "❓"}.get(action, "❓")
                click.echo(f"   {icon} {action}: {cnt} 个")
            if classify_result.errors:
                click.echo(f"   ❌ 错误: {len(classify_result.errors)} 个")
                for err in classify_result.errors[:5]:
                    click.echo(f"      - {err}")

            # 写入数据库（除非 dry-run）
            if not llm_dry_run:
                click.echo("\n💾 写入数据库...")
                stats = db.apply_llm_classifications(
                    classify_result.results,
                    min_confidence=min_confidence,
                )
                click.echo(f"   ✅ 已更新: {stats['updated']} 个文件分类")
                click.echo(f"   ❓ 需人工审查: {stats['skipped_review']} 个")
            else:
                click.echo("\n📋 Dry-run 模式，未写入数据库。去掉 --dry-run 参数以应用结果。")

        db.close()

    @cli.command('junk')
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    @click.option('--delete', is_flag=True, help="实际删除（移入回收站，可恢复）")
    @click.option('--force-irreplaceable', is_flag=True, help="允许删除不可再生数据（慎用！）")
    @click.option('--disk', 'disk_id', type=int, default=None, help="只扫描指定磁盘")
    @click.option('--max-delete', type=int, default=200, help="单次最多删除文件数")
    def junk_cmd(db_path, delete, force_irreplaceable, disk_id, max_delete):
        """识别垃圾数据，显示可清理空间。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        ov = db.get_overview()
        if ov['disk_count'] == 0:
            click.echo("还没有扫描过任何磁盘。请先用 diskfile scan 扫描。")
            db.close()
            return

        click.echo("正在扫描垃圾数据...")
        analyzer = DiskAnalyzer(db)
        full_result = analyzer.analyze_all()

        click.echo(generate_junk_report(full_result))

        if delete:
            # 使用 SafetyContext 安全删除
            safety = SafetyContext(
                db=db,
                max_delete=max_delete,
                allow_irreplaceable=force_irreplaceable,
            )

            files_to_delete = [
                {
                    'path': item.file_path,
                    'ext': Path(item.file_path).suffix,
                    'size': item.size,
                    'disk_model': item.disk_model,
                }
                for item in full_result.junk_items
            ]

            click.echo(f"\n⚠️  即将移入回收站 {len(files_to_delete)} 个垃圾文件...")
            click.echo("（文件移入回收站，30天内可恢复）")
            if force_irreplaceable:
                click.echo("🔴 已启用 --force-irreplaceable：不可再生数据也将被删除！")

            if not click.confirm("确定要继续吗？"):
                click.echo("已取消。")
            else:
                result = safety.safe_delete(files_to_delete, reason="junk")
                click.echo(f"\n处理结果:")
                click.echo(f"  ✅ 已移入回收站: {result.deleted} 个文件")
                click.echo(f"  📦 回收站路径: {safety.trash.root}")
                click.echo(f"  💡 释放空间: {_human_size(result.freed_bytes)}")
                if result.blocked > 0:
                    click.echo(f"  🛡️ 被守卫保护: {result.blocked} 个文件")
                    if result.guard_result and result.guard_result.reason:
                        click.echo(f"     原因: {result.guard_result.reason}")
                if result.errors > 0:
                    click.echo(f"  ❌ 失败: {result.errors} 个文件")

                click.echo(f"\n恢复命令: diskfile safety restore <原始路径>")
                click.echo(f"查看回收站: diskfile safety trash")

        db.close()

    @cli.command('organize')
    @click.argument('target', required=True)
    @click.option('--strategy', '-s', type=click.Choice(['by_category', 'by_category_year', 'by_year', 'flat']),
                  default='by_category_year', help="归档策略")
    @click.option('--source', type=int, multiple=True, help="源磁盘ID（可多选，默认全部）")
    @click.option('--conflict', type=click.Choice(['skip', 'overwrite', 'rename']),
                  default='skip', help="冲突处理策略")
    @click.option('--no-skip-junk', is_flag=True, help="不跳过垃圾文件")
    @click.option('--no-skip-dupes', is_flag=True, help="不跳过重复文件")
    @click.option('--execute', is_flag=True, help="实际执行（默认dry-run预览）")
    @click.option('--cleanup', is_flag=True, help="执行后清理已复制的源文件（慎用）")
    @click.option('--min-size', type=int, default=0, help="最小文件大小（字节）")
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    def organize_cmd(target, strategy, source, conflict, no_skip_junk, no_skip_dupes,
                     execute, cleanup, min_size, db_path):
        """归档整理：将多盘数据集中到目标盘。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        ov = db.get_overview()
        if ov['disk_count'] == 0:
            click.echo("还没有扫描过任何磁盘。请先用 diskfile scan 扫描。")
            db.close()
            return

        # 策略映射
        strategy_map = {
            'by_category': OrganizeStrategy.BY_CATEGORY,
            'by_category_year': OrganizeStrategy.BY_CATEGORY_YEAR,
            'by_year': OrganizeStrategy.BY_YEAR,
            'flat': OrganizeStrategy.FLAT,
        }
        conflict_map = {
            'skip': ConflictStrategy.SKIP,
            'overwrite': ConflictStrategy.OVERWRITE,
            'rename': ConflictStrategy.RENAME,
        }

        click.echo("正在规划归档方案...")
        planner = OrganizePlanner(db)
        plan = planner.create_plan(
            target_path=target,
            strategy=strategy_map[strategy],
            source_disk_ids=list(source) if source else None,
            conflict=conflict_map[conflict],
            skip_junk=not no_skip_junk,
            skip_dupes=not no_skip_dupes,
            min_size=min_size,
            dry_run=not execute,
        )

        from .report import generate_organize_report
        click.echo(generate_organize_report(plan))

        if plan.skip_dupes > 0:
            click.echo(f"\nℹ️  跳过了 {plan.skip_dupes} 个已标记为重复的文件")

        if not execute:
            click.echo("\n📌 这是预览模式。加上 --execute 才会实际复制文件。")
        else:
            # 执行
            click.echo("\n开始执行归档...")
            safety = SafetyContext(db=db)
            executor = OrganizeExecutor(plan, safety_context=safety)

            def progress(cur, total, path):
                pct = cur / total * 100 if total else 0
                click.echo(f"\r  [{cur}/{total}] ({pct:.0f}%) {Path(path).name[:50]}", nl=False)

            result = executor.execute(verify=True, progress_callback=progress)
            click.echo(f"\r{'':80}")

            click.echo(f"\n执行完成:")
            click.echo(f"  ✅ 复制: {result['copied']} 个文件 ({_human_size(result.get('bytes_copied', 0))})")
            click.echo(f"  ⏭️  跳过: {result['skipped']} 个文件")
            if result.get('conflicts', 0) > 0:
                click.echo(f"  ⚠️  冲突: {result['conflicts']} 个文件")
            if result.get('error', 0) > 0:
                click.echo(f"  ❌ 失败: {result['error']} 个文件")

            # 清理
            if cleanup:
                click.echo("\n⚠️  即将清理已成功复制的源文件...")
                if click.confirm("确定要清理吗？"):
                    clean_result = executor.cleanup_sources(confirm=True)
                    click.echo(f"  🗑️  已清理: {clean_result['deleted']} 个文件")
                    if clean_result.get('moved_to_trash', 0):
                        click.echo(f"  📦 移入回收站: {clean_result['moved_to_trash']} 个")
                    if clean_result.get('blocked', 0):
                        click.echo(f"  🛡️ 被守卫拦截: {clean_result['blocked']} 个")
                    if clean_result.get('errors', 0):
                        click.echo(f"  ❌ 失败: {clean_result['errors']} 个")
                    if clean_result.get('guard_detail'):
                        click.echo(f"  📋 {clean_result['guard_detail']}")
                    click.echo(f"  💡 释放空间: {_human_size(clean_result['freed_bytes'])}")

            # 保存日志
            from datetime import datetime
            report_dir = Path.home() / "disk_reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            log_file = report_dir / f"organize_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            executor.save_plan(str(log_file))
            click.echo(f"\n日志已保存: {log_file}")

        db.close()

    @cli.command('plan')
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    def plan_cmd(db_path):
        """生成硬盘分配方案（角色/冷热分层/容量规划）。"""
        db = DiskFileDB(Path(db_path) if db_path else None)

        ov = db.get_overview()
        if ov['disk_count'] == 0:
            click.echo("还没有扫描过任何磁盘。请先用 diskfile scan 扫描。")
            db.close()
            return

        click.echo("正在规划硬盘分配方案...\n")
        from .planner import StoragePlanner
        from .report import generate_plan_report

        planner = StoragePlanner(db)
        result = planner.plan()

        click.echo(generate_plan_report(result))

        # 保存报告
        report_dir = Path.home() / "disk_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_file = report_dir / f"plan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
        report_file.write_text(generate_plan_report(result), encoding='utf-8')
        click.echo(f"\n报告已保存: {report_file}")

        db.close()

    @cli.command('safety')
    @click.argument('action', type=click.Choice(['trash', 'restore', 'empty', 'audit', 'status']))
    @click.option('--db', 'db_path', default=None, help="数据库路径")
    @click.option('--path', 'file_path', default=None, help="恢复的文件原始路径（restore用）")
    @click.option('--older-than', type=int, default=30, help="清空超过N天的回收站文件")
    @click.option('--limit', type=int, default=20, help="审计日志显示条数")
    def safety_cmd(action, db_path, file_path, older_than, limit):
        """安全管理：回收站/恢复/审计。"""
        db = DiskFileDB(Path(db_path) if db_path else None)
        safety = SafetyContext(db=db)

        if action == 'trash':
            status = safety.get_trash_status()
            click.echo(f"\n📦 回收站 ({safety.trash.root})")
            click.echo(f"   文件数: {status['item_count']}")
            click.echo(f"   占用空间: {_human_size(status['total_size'])}")
            if status['items']:
                click.echo(f"\n{'='*60}")
                for item in status['items']:
                    age = ""
                    if item['deleted_at']:
                        age = f"  [{item['deleted_at'][:10]}]"
                    click.echo(f"  {item['original_path']}")
                    click.echo(f"    → {_human_size(item['size'])}  reason={item['reason']}{age}")

        elif action == 'restore':
            if not file_path:
                click.echo("请指定要恢复的文件路径: diskfile safety restore <路径>")
                db.close()
                return
            restored = safety.trash.restore(file_path)
            if restored:
                click.echo(f"✅ 已恢复: {file_path}")
                safety.audit.log("restore", source=file_path)
            else:
                click.echo(f"❌ 恢复失败: 文件不在回收站或已不存在")

        elif action == 'empty':
            click.echo(f"⚠️  即将彻底清空回收站（超过 {older_than} 天的文件）")
            if click.confirm("确定？此操作不可恢复！"):
                result = safety.trash.purge(older_than_days=older_than)
                click.echo(f"✅ 清空 {result['purged']} 个文件，释放 {_human_size(result['freed_bytes'])}")

        elif action == 'audit':
            stats = safety.get_audit_stats()
            click.echo(f"\n📋 审计日志统计")
            click.echo(f"   总记录: {stats['total_records']}")
            click.echo(f"   会话数: {stats['sessions']}")
            click.echo(f"   被拦截: {stats['blocked_count']}")
            click.echo(f"   处理数据量: {_human_size(stats['total_bytes_processed'])}")
            click.echo(f"\n   按操作类型:")
            for act, cnt in sorted(stats['by_action'].items(), key=lambda x: x[1], reverse=True):
                click.echo(f"     {act}: {cnt}")
            click.echo(f"\n   最近 {limit} 条:")
            records = safety.audit.get_recent(limit)
            for r in records:
                status_icon = {"ok": "✅", "error": "❌", "skipped": "⏭️", "blocked": "🛡️"}.get(r.status, "❓")
                src_name = Path(r.source).name if r.source else ''
                click.echo(f"   {status_icon} [{r.timestamp}] {r.action} {src_name} ({_human_size(r.size)})")

        elif action == 'status':
            trash_status = safety.get_trash_status()
            audit_stats = safety.get_audit_stats()
            click.echo(f"\n🔒 安全系统状态")
            click.echo(f"   📦 回收站: {trash_status['item_count']} 个文件, {_human_size(trash_status['total_size'])}")
            click.echo(f"   📋 审计记录: {audit_stats['total_records']} 条")
            click.echo(f"   🛡️ 拦截次数: {audit_stats['blocked_count']}")
            click.echo(f"   🗂️  守卫限制: 最多 {safety.guard.max_delete} 个文件/次")
            click.echo(f"   🔒 LLM隔离: 仅传递文件名+类型+大小，不传内容")

        db.close()

    def main():
        cli()

else:
    # argparse fallback（不依赖click）
    def main():
        parser = argparse.ArgumentParser(description='diskfile-master - 老硬盘重生计划')
        sub = parser.add_subparsers(dest='command')

        scan_p = sub.add_parser('scan', help='扫描磁盘')
        scan_p.add_argument('path', nargs='?', help='挂载点路径')
        scan_p.add_argument('--hash', action='store_true', help='计算文件hash')
        scan_p.add_argument('--depth', type=int, default=5)

        sub.add_parser('overview', help='查看总览')
        sub.add_parser('disks', help='列出磁盘')
        sub.add_parser('dedup', help='跨盘去重')

        analyze_p = sub.add_parser('analyze', help='分析数据（重叠/唯一/价值）')
        analyze_p.add_argument('--disk', type=int, default=None)

        junk_p = sub.add_parser('junk', help='识别垃圾数据')
        junk_p.add_argument('--delete', action='store_true')
        junk_p.add_argument('--disk', type=int, default=None)

        # safety 命令
        safety_p = sub.add_parser('safety', help='安全管理：回收站/恢复/审计')
        safety_p.add_argument('action', choices=['trash', 'restore', 'empty', 'audit', 'status'])
        safety_p.add_argument('--path', default=None, help='恢复的文件原始路径（restore用）')
        safety_p.add_argument('--older-than', type=int, default=30)
        safety_p.add_argument('--limit', type=int, default=20)

        sub.add_parser('plan', help='硬盘分配方案（角色/冷热/容量）')

        # organize 命令
        organize_p = sub.add_parser('organize', help='归档整理')
        organize_p.add_argument('target', help='目标磁盘挂载点')
        organize_p.add_argument('--strategy', default='by_category', choices=['by_category', 'by_category_year'])
        organize_p.add_argument('--skip-junk', action='store_true')
        organize_p.add_argument('--source-disk', type=int, default=None)
        organize_p.add_argument('--dry-run', action='store_true')
        organize_p.add_argument('--cleanup', action='store_true')

        args = parser.parse_args()

        if args.command == 'disks':
            usb_disks = find_usb_disks()
            if not usb_disks:
                print("未检测到USB外接磁盘。")
                return
            for i, d in enumerate(usb_disks, 1):
                print(f"  [{i}] {d.model} ({_human_size(d.size_bytes)}) @ {d.mount_point}")

        elif args.command == 'scan':
            if not args.path:
                print("请指定挂载点路径: diskfile scan /mnt/usb1")
                return
            db = DiskFileDB()
            report = scan_disk(args.path, db, max_depth=args.depth, compute_hash=args.hash)
            md = generate_disk_report(report)
            report_dir = Path.home() / "disk_reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            f = report_dir / f"scan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
            f.write_text(md, encoding='utf-8')
            print(f"扫描完成: {report.total_files} 文件, {_human_size(report.total_size)}")
            print(f"报告: {f}")
            db.close()

        elif args.command == 'overview':
            db = DiskFileDB()
            print(generate_overview(db))
            db.close()

        elif args.command == 'dedup':
            db = DiskFileDB()
            groups = db.find_duplicates()
            print(generate_dedup_report(groups))
            db.close()

        elif args.command == 'analyze':
            db = DiskFileDB()
            analyzer = DiskAnalyzer(db)
            if args.disk is not None:
                result = analyzer.analyze_disk(args.disk)
                from .report import generate_analysis_report_single
                print(generate_analysis_report_single(result))
            else:
                result = analyzer.analyze_all()
                print(generate_analysis_report(result))
            db.close()

        elif args.command == 'junk':
            db = DiskFileDB()
            analyzer = DiskAnalyzer(db)
            full_result = analyzer.analyze_all()
            print(generate_junk_report(full_result))
            if args.delete:
                print("\n⚠️  argparse模式下不支持直接删除，请使用 --dry-run 先预览")
            db.close()

        elif args.command == 'safety':
            from .safety import SafetyContext
            db = DiskFileDB()
            safety = SafetyContext(db=db)

            if args.action == 'trash':
                status = safety.get_trash_status()
                print(f"\n📦 回收站 ({safety.trash.root})")
                print(f"   文件数: {status['item_count']}")
                print(f"   占用空间: {_human_size(status['total_size'])}")
                for item in status['items'][:20]:
                    print(f"  {item['original_path']}  ({_human_size(item['size'])})")

            elif args.action == 'restore':
                if not args.path:
                    print("请指定要恢复的文件路径: diskfile safety restore <路径>")
                else:
                    restored = safety.trash.restore(args.path)
                    print(f"{'✅ 已恢复' if restored else '❌ 恢复失败'}: {args.path}")

            elif args.action == 'empty':
                print(f"⚠️  即将清空超过 {args.older_than} 天的回收站文件（不可恢复）")
                confirm = input("确定？(yes/no): ")
                if confirm.lower() == 'yes':
                    result = safety.trash.purge(older_than_days=args.older_than)
                    print(f"✅ 清空 {result['purged']} 个文件，释放 {_human_size(result['freed_bytes'])}")

            elif args.action == 'audit':
                stats = safety.get_audit_stats()
                print(f"\n📋 审计日志统计")
                print(f"   总记录: {stats['total_records']}")
                print(f"   会话数: {stats['sessions']}")
                print(f"   被拦截: {stats['blocked_count']}")
                for act, cnt in sorted(stats['by_action'].items(), key=lambda x: x[1], reverse=True):
                    print(f"     {act}: {cnt}")

            elif args.action == 'status':
                trash_status = safety.get_trash_status()
                audit_stats = safety.get_audit_stats()
                print(f"\n🔒 安全系统状态")
                print(f"   📦 回收站: {trash_status['item_count']} 个文件, {_human_size(trash_status['total_size'])}")
                print(f"   📋 审计记录: {audit_stats['total_records']} 条")
                print(f"   🛡️ 拦截次数: {audit_stats['blocked_count']}")
                print(f"   🗂️  守卫限制: 最多 {safety.guard.max_delete} 个文件/次")

            db.close()

        elif args.command == 'organize':
            from .organizer.plan import OrganizePlanner
            from .organizer.engine import OrganizeExecutor
            from .safety import SafetyContext

            db = DiskFileDB()
            planner = OrganizePlanner(db)
            safety = SafetyContext(db=db)

            if args.dry_run:
                print("📋 Dry-run 模式，仅生成方案不执行")
                # TODO: argparse organize 实现
                print("   （建议安装 click 以获得完整 organize 功能）")
            else:
                print("⚠️  argparse模式下建议安装 click 以获得完整功能")

            db.close()

        elif args.command == 'plan':
            from .planner import StoragePlanner
            from .report import generate_plan_report

            db = DiskFileDB()
            planner = StoragePlanner(db)
            result = planner.plan()
            print(generate_plan_report(result))

            report_dir = Path.home() / "disk_reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            f = report_dir / f"plan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
            f.write_text(generate_plan_report(result), encoding='utf-8')
            print(f"\n报告已保存: {f}")
            db.close()

        else:
            parser.print_help()


if __name__ == '__main__':
    main()
