"""
LLM 数据隔离边界

核心原则：任何外部接口（LLM API、网络请求、日志输出）只能拿到文件元数据，
绝对不能拿到文件内容或文件本身。

FileMetadata 是唯一允许跨安全边界传递的数据结构。
所有外部代码必须通过 PrivacyGuard.sanitize() 获取安全数据。
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..models import _human_size


@dataclass
class FileMetadata:
    """
    安全的文件元数据 — 唯一允许离开安全边界的数据结构。

    设计约束：
    - 不包含文件内容（二进制/文本）
    - 不包含可重建文件的完整路径（只保留目录层级，不含用户名等隐私）
    - 敏感路径段自动脱敏
    """
    name: str                # 文件名（含扩展名）
    ext: str                 # 扩展名（.jpg）
    size: int                # 字节大小
    category: str            # 分类标签（照片/视频/文档/...）
    disk_id: int             # 所在磁盘ID
    disk_model: str          # 磁盘型号
    mtime: str = ""          # 修改时间（ISO格式）
    dir_path: str = ""       # 所在目录（脱敏后）
    value: str = ""          # 数据价值等级

    def to_dict(self) -> dict[str, Any]:
        """序列化为安全字典（只包含允许的字段）"""
        return {
            'name': self.name,
            'ext': self.ext,
            'size': self.size,
            'category': self.category,
            'disk_id': self.disk_id,
            'disk_model': self.disk_model,
            'mtime': self.mtime,
            'dir_path': self.dir_path,
            'value': self.value,
        }

    def to_llm_prompt(self) -> str:
        """
        生成可安全发送给 LLM 的文本描述。

        注意：不包含任何绝对路径或可定位文件的信息。
        """
        lines = [
            f"文件: {self.name}",
            f"类型: {self.ext or '未知'}",
            f"大小: {_human_size(self.size)}",
            f"分类: {self.category}",
            f"价值: {self.value}",
            f"磁盘: {self.disk_model}",
        ]
        if self.dir_path:
            lines.append(f"目录: {self.dir_path}")
        if self.mtime:
            lines.append(f"时间: {self.mtime[:10]}")
        return " | ".join(lines)


# 允许暴露给外部系统的字段白名单
SAFE_FIELDS = frozenset({
    'name', 'ext', 'size', 'category',
    'disk_id', 'disk_model', 'mtime',
    'dir_path', 'value',
})

# 绝对禁止暴露的字段
FORBIDDEN_FIELDS = frozenset({
    'path',           # 绝对路径可能包含用户名/隐私
    'hash_xxh',       # hash 可用于指纹追踪
    'hash_md5',       # 同上
    'content',        # 文件内容
    'data',           # 二进制数据
})

class PrivacyGuard:
    """
    LLM 数据隔离守卫。

    所有要离开进程边界的数据（发给 LLM、写日志、网络传输）必须经过此守卫。

    用法:
        guard = PrivacyGuard()
        safe_dict = guard.sanitize(file_record)
        safe_metadata = guard.to_metadata(file_record)
        safe_batch = guard.sanitize_batch(file_records)
        llm_text = guard.to_llm_batch(file_records)
    """

    # 脱敏时保留的目录层级深度（从文件名往上数）
    MAX_DIR_DEPTH = 2

    def sanitize(self, record: dict | Any) -> dict[str, Any]:
        """
        将文件记录清洗为安全字典。

        移除所有 FORBIDDEN_FIELDS，只保留 SAFE_FIELDS。
        路径自动脱敏为相对目录路径。
        """
        raw = dict(record) if isinstance(record, dict) else {}

        # 过滤：只保留白名单字段
        safe = {}
        for key in SAFE_FIELDS:
            if key in raw:
                safe[key] = raw[key]

        # 特殊处理路径 → 脱敏目录
        if 'path' in raw and raw['path']:
            safe['dir_path'] = self._sanitize_path(raw['path'])
        elif 'dir_path' not in safe:
            safe['dir_path'] = '(unknown)'

        # 扩展名规范化
        if 'ext' in safe and safe['ext']:
            safe['ext'] = str(safe['ext']).lower()
            if not safe['ext'].startswith('.'):
                safe['ext'] = '.' + safe['ext']

        return safe

    def to_metadata(self, record: dict | Any) -> FileMetadata:
        """将文件记录转换为安全的 FileMetadata 对象"""
        safe = self.sanitize(record)
        return FileMetadata(**{k: safe.get(k, '') for k in SAFE_FIELDS})

    def sanitize_batch(self, records: list[dict]) -> list[dict]:
        """批量清洗"""
        return [self.sanitize(r) for r in records]

    def to_metadata_batch(self, records: list[dict]) -> list[FileMetadata]:
        """批量转换为 FileMetadata"""
        return [self.to_metadata(r) for r in records]

    def to_llm_batch(self, records: list[dict], max_items: int = 100) -> str:
        """
        生成可安全发送给 LLM 的批量文本。

        限制条数防止 token 过载。格式紧凑，无路径泄露。
        """
        metas = self.to_metadata_batch(records[:max_items])
        lines = [f"共 {len(records)} 个文件，展示前 {len(metas)} 个:\n"]
        for i, m in enumerate(metas, 1):
            lines.append(f"[{i}] {m.to_llm_prompt()}")
        return "\n".join(lines)

    def validate_output(self, data: Any) -> bool:
        """
        验证输出数据是否安全（不含禁止字段）。

        用于防御性检查：在数据离开进程前最后一道关卡。
        """
        if isinstance(data, dict):
            for key in data:
                if key.lower() in FORBIDDEN_FIELDS:
                    return False
            # 递归检查嵌套字典和字符串值
            for k, v in data.items():
                if isinstance(v, (dict, list)):
                    if not self.validate_output(v):
                        return False
                elif isinstance(v, str):
                    if self._looks_like_absolute_path(v):
                        return False
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, (dict, list)):
                    if not self.validate_output(item):
                        return False
                elif isinstance(item, str):
                    if self._looks_like_absolute_path(item):
                        return False
        return True

    def _sanitize_path(self, path: str) -> str:
        """将绝对路径脱敏为相对目录路径"""
        p = Path(path)
        parts = p.parts

        # 保留最后 MAX_DIR_DEPTH 层目录
        depth = min(self.MAX_DIR_DEPTH, max(0, len(parts) - 1))
        if depth > 0:
            return str(Path(*parts[-(depth + 1):-1]))  # 去掉文件名
        return '(root)'

    def _looks_like_absolute_path(self, text: str) -> bool:
        """检测文本是否可能包含绝对路径"""
        import re
        # Linux 绝对路径
        if re.search(r'/home/\w+/', text):
            return True
        if re.search(r'/Users/\w+/', text):
            return True
        # Windows 绝对路径
        if re.search(r'[A-Z]:\\', text):
            return True
        # 路径包含 /mnt/ /media/ 等挂载点
        if re.search(r'/mnt/\w+', text) or re.search(r'/media/\w+', text):
            return True
        return False
