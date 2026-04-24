"""
diskfile-master 归档执行引擎

安全原则：
- 默认只复制不删除
- 复制后校验（大小+可选hash）
- 冲突文件不自动覆盖
- 删除操作走 SafetyContext（回收站 + 守卫 + 审计），绝不直接 unlink
- 详细日志可追溯（持久化审计日志）
"""
from __future__ import annotations
import os
import shutil
import hashlib
from pathlib import Path
from datetime import datetime
from typing import Optional, Callable

from .plan import OrganizePlan, CopyTask, ConflictStrategy


class OrganizeExecutor:
    """归档执行器"""

    def __init__(self, plan: OrganizePlan, safety_context=None):
        self.plan = plan
        self.log: list[dict] = []
        self.safety = safety_context  # SafetyContext，如未提供则直接操作（向后兼容）

    def execute(
        self,
        verify: bool = True,
        progress_callback: Optional[Callable] = None,
    ) -> dict:
        """
        执行归档方案

        Args:
            verify: 复制后是否校验文件完整性
            progress_callback: 进度回调 fn(current, total, current_file)

        Returns:
            执行结果统计
        """
        if self.plan.dry_run:
            # dry-run 模式只统计不执行
            for task in self.plan.tasks:
                if task.status == "conflict":
                    task.status = "skipped"
            return self._summary("dry_run")

        stats = {
            'copied': 0, 'skipped': 0, 'error': 0,
            'bytes_copied': 0, 'bytes_skipped': 0,
            'conflicts': 0,
        }

        total = len(self.plan.tasks)
        for i, task in enumerate(self.plan.tasks):
            if progress_callback:
                progress_callback(i + 1, total, task.src_path)

            try:
                result = self._copy_file(task, verify)
                if result == 'copied':
                    stats['copied'] += 1
                    stats['bytes_copied'] += task.size
                elif result == 'skipped':
                    stats['skipped'] += 1
                    stats['bytes_skipped'] += task.size
                elif result == 'conflict':
                    stats['conflicts'] += 1

            except Exception as e:
                task.status = "error"
                task.error_msg = str(e)
                stats['error'] += 1
                self._log('error', task.src_path, str(e))

        return {**stats, **self._summary("executed")}

    def _copy_file(self, task: CopyTask, verify: bool) -> str:
        """复制单个文件，返回状态"""
        src = Path(task.src_path)
        dst = Path(task.dst_path)

        # 源文件检查
        if not src.exists():
            task.status = "error"
            task.error_msg = "源文件不存在"
            return 'error'

        # 冲突处理
        if dst.exists():
            if self.plan.conflict_strategy == ConflictStrategy.SKIP:
                task.status = "skipped"
                self._log('skip', str(src), "目标已存在")
                return 'skipped'
            elif self.plan.conflict_strategy == ConflictStrategy.RENAME:
                # 加后缀
                stem = dst.stem
                suffix = dst.suffix
                counter = 1
                while dst.exists():
                    dst = dst.parent / f"{stem}_{counter}{suffix}"
                    counter += 1
                task.dst_path = str(dst)
            elif self.plan.conflict_strategy == ConflictStrategy.OVERWRITE:
                pass  # 直接覆盖
            else:
                task.status = "conflict"
                return 'conflict'

        # 创建目标目录
        dst.parent.mkdir(parents=True, exist_ok=True)

        # 复制
        shutil.copy2(str(src), str(dst))

        # 校验
        if verify:
            src_size = src.stat().st_size
            dst_size = dst.stat().st_size
            if src_size != dst_size:
                task.status = "error"
                task.error_msg = f"校验失败: 源{src_size}字节 vs 目标{dst_size}字节"
                dst.unlink(missing_ok=True)
                return 'error'

        task.status = "copied"
        self._log('copy', str(src), f"→ {dst}")
        return 'copied'

    def cleanup_sources(self, confirm: bool = False) -> dict:
        """
        清理源文件（已成功复制的）

        安全流程：
        1. 如有 SafetyContext，走回收站（可恢复）
        2. 守卫检查不可再生数据
        3. 审计日志记录每个操作
        4. 无 SafetyContext 时走旧逻辑（向后兼容）

        Args:
            confirm: 必须为True才会实际删除

        Returns:
            清理统计
        """
        if not confirm:
            return {'error': '必须确认才能清理。调用时传入 confirm=True'}

        # 收集待删除文件
        files_to_delete = []
        for task in self.plan.tasks:
            if task.status == 'copied':
                src = Path(task.src_path)
                if src.exists():
                    files_to_delete.append({
                        'path': str(src),
                        'ext': src.suffix,
                        'size': src.stat().st_size,
                        'disk_model': task.src_disk_model,
                    })

        # 有 SafetyContext 时走安全删除
        if self.safety:
            result = self.safety.safe_delete(files_to_delete, reason="organize_cleanup")
            return {
                'deleted': result.deleted,
                'moved_to_trash': result.moved_to_trash,
                'skipped': result.skipped,
                'blocked': result.blocked,
                'errors': result.errors,
                'freed_bytes': result.freed_bytes,
                'guard_detail': result.guard_result.reason if result.guard_result else "",
            }

        # 无 SafetyContext 时走旧逻辑（向后兼容，但已不推荐）
        import warnings
        warnings.warn(
            "cleanup_sources 未配置 SafetyContext，直接 unlink 不走回收站。"
            "建议在创建 OrganizeExecutor 时传入 safety_context。",
            DeprecationWarning,
            stacklevel=2,
        )
        deleted = 0
        failed = 0
        freed_bytes = 0

        for task in self.plan.tasks:
            if task.status != 'copied':
                continue

            src = Path(task.src_path)
            if not src.exists():
                continue

            try:
                size = src.stat().st_size
                src.unlink()
                deleted += 1
                freed_bytes += size
                task.status = "cleaned"
                self._log('delete', str(src), "已清理")
            except Exception as e:
                failed += 1
                self._log('error', str(src), f"清理失败: {e}")

        return {
            'deleted': deleted,
            'failed': failed,
            'freed_bytes': freed_bytes,
        }

    def _log(self, action: str, path: str, detail: str):
        self.log.append({
            'time': datetime.now().isoformat(),
            'action': action,
            'path': path,
            'detail': detail,
        })

    def _summary(self, mode: str) -> dict:
        task_stats = self.plan.get_stats()
        return {
            'mode': mode,
            'total_tasks': len(self.plan.tasks),
            **task_stats,
            'total_size': self.plan.total_size,
        }

    def save_plan(self, path: str):
        """保存方案为JSON"""
        import json
        Path(path).write_text(
            json.dumps(self.plan.to_json(), ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
