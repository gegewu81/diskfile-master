"""
统一安全上下文 — 所有危险操作的唯一入口

SafetyContext 将 PrivacyGuard + TrashBin + DeletionGuard + AuditLogger
组合为统一的安全层，确保任何文件操作都经过完整的保护链。

用法:
    ctx = SafetyContext(db)
    # 安全删除（自动经过守卫 + 回收站 + 审计）
    result = ctx.safe_delete(files, reason="junk")
    # 获取可安全发给 LLM 的数据
    llm_data = ctx.prepare_for_llm(files)
"""
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .privacy import PrivacyGuard
from .trash import TrashBin
from .guard import DeletionGuard, GuardResult, GuardAction
from .audit import AuditLogger, AuditRecord


@dataclass
class SafetyDeleteResult:
    """安全删除结果"""
    deleted: int = 0
    moved_to_trash: int = 0
    skipped: int = 0
    blocked: int = 0
    errors: int = 0
    freed_bytes: int = 0
    guard_result: Optional[GuardResult] = None
    errors_detail: list[str] = field(default_factory=list)


class SafetyContext:
    """
    统一安全上下文。

    提供安全删除、LLM 数据准备等高层接口。
    所有文件操作都经过：守卫检查 → 回收站 → 审计日志。
    """

    def __init__(
        self,
        db=None,
        max_delete: int = DeletionGuard.DEFAULT_MAX_DELETE,
        max_delete_bytes: int = DeletionGuard.DEFAULT_MAX_DELETE_BYTES,
        allow_irreplaceable: bool = False,
        allow_unique: bool = False,
        trash_root: Optional[str] = None,
        audit_dir: Optional[str] = None,
    ):
        self.db = db
        self.privacy = PrivacyGuard()
        self.trash = TrashBin(trash_root=trash_root)
        self.guard = DeletionGuard(
            max_delete=max_delete,
            max_delete_bytes=max_delete_bytes,
            allow_irreplaceable=allow_irreplaceable,
            allow_unique=allow_unique,
        )
        self.audit = AuditLogger(log_dir=audit_dir)

    def safe_delete(
        self,
        files: list[dict],
        reason: str = "manual",
        unique_file_ids: Optional[set[int]] = None,
    ) -> SafetyDeleteResult:
        """
        安全删除一批文件。

        完整流程：
        1. 守卫检查（不可再生保护 + 数量上限）
        2. 逐个移入回收站（不直接 unlink）
        3. 每个操作记录审计日志

        Args:
            files: 文件记录列表 [{path, ext, size, ...}]
            reason: 删除原因
            unique_file_ids: 唯一数据 ID 集合

        Returns:
            SafetyDeleteResult
        """
        result = SafetyDeleteResult()

        # Step 1: 守卫检查
        guard_result = self.guard.check(files, unique_file_ids)
        result.guard_result = guard_result

        if guard_result.action == GuardAction.DENY:
            # 全部拒绝
            result.blocked = len(files)
            self.audit.log_guard_block(
                action="delete",
                source=f"batch:{len(files)}files",
                reason=guard_result.reason,
                size=sum(f.get('size', 0) for f in files),
            )
            return result

        # 分离允许的和被保护的
        blocked_paths = set()
        if guard_result.protected_count > 0:
            # 找出被保护的文件
            allowed_paths = set()
            for f in files:
                can, _ = self.guard.check_single(f)
                if can:
                    allowed_paths.add(f.get('path', ''))
                else:
                    blocked_paths.add(f.get('path', ''))

            result.blocked = len(blocked_paths)
            # 记录被拦截的
            for p in blocked_paths:
                self.audit.log_guard_block(
                    action="delete", source=p,
                    reason="不可再生或唯一数据",
                )

        # Step 2: 移入回收站
        for f in files:
            path = f.get('path', '')
            if path in blocked_paths:
                result.skipped += 1
                continue

            item = self.trash.move_to_trash(
                file_path=path,
                reason=reason,
                source_disk=f.get('disk_model', ''),
            )

            if item:
                result.moved_to_trash += 1
                result.deleted += 1
                result.freed_bytes += item.size
                self.audit.log(
                    action="delete",
                    source=path,
                    target=item.trash_path,
                    size=item.size,
                    detail=f"reason={reason}",
                )
            else:
                result.errors += 1
                result.errors_detail.append(f"回收失败: {path}")
                self.audit.log(
                    action="delete",
                    source=path,
                    status="error",
                    detail="移入回收站失败",
                )

        return result

    def safe_delete_single(
        self,
        file_path: str,
        reason: str = "manual",
    ) -> tuple[bool, str]:
        """安全删除单个文件"""
        src = Path(file_path)
        # 获取真实文件大小用于守卫检查
        actual_size = 0
        if src.exists():
            actual_size = src.stat().st_size

        can, why = self.guard.check_single({
            'path': file_path,
            'ext': src.suffix,
            'size': actual_size,
        })

        if not can:
            self.audit.log_guard_block("delete", source=file_path, reason=why)
            return False, why

        item = self.trash.move_to_trash(file_path, reason=reason)
        if item:
            self.audit.log("delete", source=file_path, target=item.trash_path, size=item.size)
            return True, f"已移入回收站: {item.trash_path}"
        else:
            self.audit.log("delete", source=file_path, status="error", detail="移入回收站失败")
            return False, "移入回收站失败"

    def prepare_for_llm(
        self,
        files: list[dict],
        max_items: int = 100,
        include_structure: bool = True,
    ) -> str:
        """
        准备可安全发送给 LLM 的数据。

        只包含：文件名、扩展名、大小、分类、目录结构。
        绝对不包含：文件内容、绝对路径、hash值。

        Args:
            files: 文件记录列表
            max_items: 最多发送条数
            include_structure: 是否包含目录树摘要

        Returns:
            可安全发送给 LLM 的文本
        """
        parts = []

        # 批量元数据
        parts.append(self.privacy.to_llm_batch(files, max_items=max_items))

        # 目录结构摘要（只含层级，不含完整路径）
        if include_structure:
            dir_tree = self._build_dir_tree(files)
            if dir_tree:
                parts.append(f"\n\n目录结构摘要:\n{dir_tree}")

        return "\n".join(parts)

    def validate_llm_output(self, data: any) -> bool:
        """
        验证从 LLM 返回的数据是否安全（不含文件路径泄露等）。
        在将 LLM 的分类建议写入数据库前调用。
        """
        return self.privacy.validate_output(data)

    def get_audit_stats(self) -> dict:
        """获取审计统计"""
        return self.audit.get_stats()

    def get_trash_status(self) -> dict:
        """获取回收站状态"""
        items = self.trash.list_items()
        return {
            'item_count': len(items),
            'total_size': self.trash.total_size(),
            'items': [i.to_dict() for i in items[:20]],  # 最多返回20条
        }

    def _build_dir_tree(self, files: list[dict]) -> str:
        """构建脱敏的目录树摘要"""
        dirs: dict[str, int] = {}
        for f in files:
            path = f.get('path', '')
            if not path:
                continue
            # 通过 PrivacyGuard 脱敏路径
            sanitized = self.privacy._sanitize_path(path)
            if sanitized and sanitized != '(root)':
                dirs[sanitized] = dirs.get(sanitized, 0) + 1

        if not dirs:
            return ""

        lines = []
        for d, cnt in sorted(dirs.items(), key=lambda x: x[1], reverse=True)[:30]:
            lines.append(f"  {d}/ ({cnt} files)")
        return "\n".join(lines)
