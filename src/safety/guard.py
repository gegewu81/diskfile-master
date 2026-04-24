"""
删除守卫 — 不可再生数据保护 + 批量删除上限

任何删除操作前必须经过守卫检查：
1. 不可再生数据（照片/视频/个人文档）默认禁止删除
2. 批量操作有硬性上限，防止一次删太多
3. 唯一数据（只在一块盘上存在）额外警告
"""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional
from pathlib import Path

from ..analyzer.rules import assess_file_value, DataValue
from ..models import _human_size


class GuardAction(Enum):
    """守卫决策"""
    ALLOW = "allow"          # 允许删除
    DENY = "deny"            # 拒绝删除
    WARN = "warn"            # 允许但需警告（不可再生但用户强制）


@dataclass
class GuardResult:
    """守卫检查结果"""
    action: GuardAction
    reason: str = ""
    protected_count: int = 0    # 被保护的文件数
    protected_size: int = 0     # 被保护的数据量
    allowed_count: int = 0      # 允许删除的文件数
    allowed_size: int = 0       # 允许删除的数据量
    warnings: list[str] = field(default_factory=list)


class DeletionGuard:
    """
    删除操作守卫。

    用法:
        guard = DeletionGuard(max_delete=100, allow_irreplaceable=False)
        result = guard.check(files_to_delete)
        if result.action == GuardAction.DENY:
            print(f"被拦截: {result.reason}")
    """

    # 默认批量删除上限
    DEFAULT_MAX_DELETE = 200

    # 默认单次最大删除数据量（10GB）
    DEFAULT_MAX_DELETE_BYTES = 10 * 1024 * 1024 * 1024

    def __init__(
        self,
        max_delete: int = DEFAULT_MAX_DELETE,
        max_delete_bytes: int = DEFAULT_MAX_DELETE_BYTES,
        allow_irreplaceable: bool = False,
        allow_unique: bool = False,
    ):
        """
        Args:
            max_delete: 单次最多删除文件数
            max_delete_bytes: 单次最多删除数据量（字节）
            allow_irreplaceable: 是否允许删除不可再生数据
            allow_unique: 是否允许删除唯一数据（只在一块盘上）
        """
        self.max_delete = max_delete
        self.max_delete_bytes = max_delete_bytes
        self.allow_irreplaceable = allow_irreplaceable
        self.allow_unique = allow_unique

    def check(
        self,
        files: list[dict],
        unique_file_ids: Optional[set[int]] = None,
    ) -> GuardResult:
        """
        检查一批文件是否可以安全删除。

        Args:
            files: 文件记录列表，每个需包含 path, ext, size, id(可选)
            unique_file_ids: 唯一数据文件 ID 集合（来自分析引擎）

        Returns:
            GuardResult 包含决策和统计
        """
        protected = []
        allowed = []
        warnings = []

        total_size = 0

        for f in files:
            path = f.get('path', '')
            ext = str(f.get('ext', ''))
            size = f.get('size', 0)

            # 评估数据价值
            value = assess_file_value(path, ext, size)

            # 不可再生数据保护
            if value == DataValue.IRREPLACEABLE and not self.allow_irreplaceable:
                protected.append((f, value))
                continue

            # 唯一数据保护
            if unique_file_ids and f.get('id') in unique_file_ids:
                if not self.allow_unique:
                    protected.append((f, value))
                    warnings.append(
                        f"唯一数据保护: {Path(path).name} 只在一块盘上存在"
                    )
                    continue

            allowed.append(f)
            total_size += size

        result = GuardResult(
            action=GuardAction.ALLOW,
            allowed_count=len(allowed),
            allowed_size=total_size,
            protected_count=len(protected),
            protected_size=sum(p[0].get('size', 0) for p in protected),
            warnings=warnings,
        )

        # 数量上限检查
        if len(allowed) > self.max_delete:
            result.action = GuardAction.DENY
            result.reason = (
                f"删除数量 {len(allowed)} 超过上限 {self.max_delete}。"
                f"请分批操作或使用 --max-delete 调整上限。"
            )
            return result

        # 数据量上限检查
        if total_size > self.max_delete_bytes:
            result.action = GuardAction.DENY
            result.reason = (
                f"删除数据量 {_human_size(total_size)} 超过上限 "
                f"{_human_size(self.max_delete_bytes)}。"
            )
            return result

        # 有保护文件时发出警告
        if protected:
            if warnings:
                result.action = GuardAction.WARN
                result.reason = (
                    f"有 {len(protected)} 个受保护文件被跳过 "
                    f"(含 {len(warnings)} 个唯一数据)。"
                    f"使用 --force-irreplaceable 跳过不可再生保护。"
                )
            else:
                result.action = GuardAction.WARN
                result.reason = (
                    f"有 {len(protected)} 个不可再生数据被保护。"
                    f"使用 --force-irreplaceable 强制删除。"
                )

        return result

    def check_single(self, file: dict) -> tuple[bool, str]:
        """
        检查单个文件是否可删除。

        Returns:
            (can_delete, reason)
        """
        path = file.get('path', '')
        ext = str(file.get('ext', ''))
        size = file.get('size', 0)

        value = assess_file_value(path, ext, size)

        if value == DataValue.IRREPLACEABLE and not self.allow_irreplaceable:
            return False, f"不可再生数据，禁止删除: {Path(path).name}"

        return True, ""
