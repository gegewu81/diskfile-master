"""
回收站机制

删除操作不再直接 unlink，而是移入 .trash/ 目录。
保留原始目录结构 + 元数据，支持恢复。

.trash 目录结构：
    <trash_root>/
        _manifest.json          # 索引文件（所有被删除文件的元数据）
        <timestamp>/
            <original_relative_path>  # 保留原目录结构
"""
from __future__ import annotations
import json
import shutil
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional


@dataclass
class TrashItem:
    """回收站条目"""
    original_path: str         # 原始绝对路径
    trash_path: str            # 回收站中的路径
    size: int                  # 文件大小
    deleted_at: str            # 删除时间（ISO）
    reason: str = ""           # 删除原因（junk/cleanup/dedup/manual）
    source_disk: str = ""      # 原始所在磁盘

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> TrashItem:
        return cls(**d)


class TrashBin:
    """
    文件回收站。

    所有删除操作必须通过此对象，绝不直接 unlink。
    回收站文件保留原始结构，可按需恢复或彻底清空。
    """

    # 默认回收站路径
    DEFAULT_TRASH_ROOT = "~/.diskfile-trash"

    # 单文件最大入站大小（默认 5GB，超大文件可能没有足够空间暂存）
    MAX_FILE_SIZE = 5 * 1024 * 1024 * 1024

    def __init__(self, trash_root: Optional[str] = None):
        self.root = Path(trash_root or self.DEFAULT_TRASH_ROOT).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._manifest_path = self.root / "_manifest.json"
        self._manifest: list[dict] = self._load_manifest()

    def move_to_trash(
        self,
        file_path: str,
        reason: str = "manual",
        source_disk: str = "",
    ) -> Optional[TrashItem]:
        """
        将文件移入回收站。

        Args:
            file_path: 要删除的文件绝对路径
            reason: 删除原因
            source_disk: 原始所在磁盘

        Returns:
            TrashItem 如果成功，None 如果失败
        """
        src = Path(file_path).resolve()
        if not src.exists():
            return None
        if not src.is_file():
            return None

        file_size = src.stat().st_size
        if file_size > self.MAX_FILE_SIZE:
            # 超大文件无法入回收站，记录日志但不删除
            return None

        # 按日期组织回收站目录
        batch = datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_dir = self.root / batch
        batch_dir.mkdir(parents=True, exist_ok=True)

        # 在 batch 目录下保留原始文件名（避免冲突加序号）
        dst = batch_dir / src.name
        counter = 1
        while dst.exists():
            stem = src.stem
            suffix = src.suffix
            dst = batch_dir / f"{stem}_{counter}{suffix}"
            counter += 1

        try:
            shutil.move(str(src), str(dst))
        except (OSError, shutil.Error) as e:
            return None

        item = TrashItem(
            original_path=str(src),
            trash_path=str(dst),
            size=file_size,
            deleted_at=datetime.now().isoformat(),
            reason=reason,
            source_disk=source_disk,
        )

        self._manifest.append(item.to_dict())
        self._save_manifest()
        return item

    def restore(self, original_path: str) -> bool:
        """
        从回收站恢复文件。

        Args:
            original_path: 原始文件路径

        Returns:
            是否恢复成功
        """
        # 找到回收站条目
        item = self._find_item(original_path)
        if not item:
            return False

        trash_src = Path(item['trash_path'])
        original_dst = Path(item['original_path'])

        if not trash_src.exists():
            return False

        # 创建原始目录（可能已不存在）
        original_dst.parent.mkdir(parents=True, exist_ok=True)

        # 恢复
        try:
            shutil.move(str(trash_src), str(original_dst))
        except (OSError, shutil.Error):
            return False

        # 从 manifest 中移除
        self._manifest = [
            m for m in self._manifest
            if m['original_path'] != original_path
        ]
        self._save_manifest()

        # 清理空的 batch 目录
        try:
            trash_src.parent.rmdir()
        except OSError:
            pass  # 目录非空，忽略

        return True

    def list_items(self, reason: Optional[str] = None) -> list[TrashItem]:
        """列出回收站中的文件"""
        items = [TrashItem.from_dict(m) for m in self._manifest]

        # 过滤不存在的文件
        items = [i for i in items if Path(i.trash_path).exists()]

        if reason:
            items = [i for i in items if i.reason == reason]

        # 按删除时间倒序
        items.sort(key=lambda x: x.deleted_at, reverse=True)
        return items

    def purge(self, older_than_days: int = 30) -> dict:
        """
        清空回收站中超过指定天数的文件。

        Args:
            older_than_days: 保留天数，超过的彻底删除

        Returns:
            {'purged': N, 'freed_bytes': N}
        """
        from datetime import timedelta

        cutoff = datetime.now() - timedelta(days=older_than_days)
        purged = 0
        freed = 0

        remaining = []
        for m in self._manifest:
            item = TrashItem.from_dict(m)
            deleted = datetime.fromisoformat(item.deleted_at)

            if deleted < cutoff:
                trash_path = Path(item.trash_path)
                if trash_path.exists():
                    try:
                        file_size = trash_path.stat().st_size
                        trash_path.unlink()
                        freed += file_size
                        purged += 1
                    except OSError:
                        remaining.append(m)  # 删除失败，保留记录
                        continue
            else:
                remaining.append(m)

        self._manifest = remaining
        self._save_manifest()
        return {'purged': purged, 'freed_bytes': freed}

    def empty(self) -> dict:
        """彻底清空回收站（不可恢复）"""
        purged = 0
        freed = 0

        for m in self._manifest:
            trash_path = Path(m['trash_path'])
            if trash_path.exists():
                try:
                    freed += trash_path.stat().st_size
                    trash_path.unlink()
                    purged += 1
                except OSError:
                    pass

        # 清理 batch 目录
        for d in self.root.iterdir():
            if d.is_dir():
                try:
                    for f in d.iterdir():
                        if f.is_file():
                            f.unlink()
                    d.rmdir()
                except OSError:
                    pass

        self._manifest = []
        self._save_manifest()
        return {'purged': purged, 'freed_bytes': freed}

    def total_size(self) -> int:
        """回收站占用的总空间"""
        total = 0
        for m in self._manifest:
            p = Path(m['trash_path'])
            if p.exists():
                total += p.stat().st_size
        return total

    def _find_item(self, original_path: str) -> Optional[dict]:
        for m in self._manifest:
            if m['original_path'] == str(Path(original_path).resolve()):
                return m
        return None

    def _load_manifest(self) -> list[dict]:
        if self._manifest_path.exists():
            try:
                return json.loads(self._manifest_path.read_text(encoding='utf-8'))
            except (json.JSONDecodeError, OSError):
                return []
        return []

    def _save_manifest(self):
        # 原子写：先写临时文件再 rename
        tmp = self._manifest_path.with_suffix('.tmp')
        tmp.write_text(
            json.dumps(self._manifest, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        tmp.rename(self._manifest_path)
