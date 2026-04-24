"""
持久化审计日志

所有涉及文件操作（复制/移动/删除/清理）的动作都记录到 JSON 日志文件。
追加写入，不可修改历史记录。

日志格式（每行一个 JSON 对象，JSONL 格式）：
    {
        "timestamp": "2026-04-23T10:00:00",
        "action": "delete|copy|move|restore|scan",
        "source": "/path/to/source",
        "target": "/path/to/target",
        "size": 1024,
        "status": "ok|error|skipped",
        "detail": "补充说明",
        "session_id": "操作会话ID"
    }
"""
from __future__ import annotations
import json
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional


@dataclass
class AuditRecord:
    """审计日志条目"""
    timestamp: str
    action: str               # delete/copy/move/restore/scan/guard_block
    source: str = ""
    target: str = ""
    size: int = 0
    status: str = "ok"        # ok/error/skipped/blocked
    detail: str = ""
    session_id: str = ""
    guard_reason: str = ""    # 如果被守卫拦截，记录原因

    def to_dict(self) -> dict:
        return asdict(self)

    def to_jsonl(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


class AuditLogger:
    """
    审计日志记录器。

    JSONL 格式（每行一个 JSON），追加写入，不修改历史。

    用法:
        logger = AuditLogger()
        logger.log("copy", source="/src/file.jpg", target="/dst/file.jpg", size=1024)
        logger.log_guard_block("delete", source="/src/photo.jpg", reason="不可再生数据")
    """

    # 默认日志目录
    DEFAULT_LOG_DIR = "~/.diskfile-master/audit"

    # 单个日志文件最大行数（超过后自动轮转）
    MAX_LINES = 100_000

    # 日志保留天数
    RETENTION_DAYS = 90

    def __init__(self, log_dir: Optional[str] = None):
        self.log_dir = Path(log_dir or self.DEFAULT_LOG_DIR).expanduser().resolve()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.session_id = uuid.uuid4().hex[:8]
        self._current_file = self._get_current_log_file()
        self._line_count_cache: int = self._count_lines_initial()

    def log(
        self,
        action: str,
        source: str = "",
        target: str = "",
        size: int = 0,
        status: str = "ok",
        detail: str = "",
        guard_reason: str = "",
    ) -> AuditRecord:
        """记录一条审计日志"""
        record = AuditRecord(
            timestamp=datetime.now().isoformat(timespec='seconds'),
            action=action,
            source=source,
            target=target,
            size=size,
            status=status,
            detail=detail,
            session_id=self.session_id,
            guard_reason=guard_reason,
        )
        self._append(record)
        return record

    def log_guard_block(
        self,
        action: str,
        source: str = "",
        reason: str = "",
        size: int = 0,
    ) -> AuditRecord:
        """记录被守卫拦截的操作"""
        return self.log(
            action=f"guard_block:{action}",
            source=source,
            size=size,
            status="blocked",
            detail=f"守卫拦截: {reason}",
            guard_reason=reason,
        )

    def log_batch(
        self,
        action: str,
        items: list[dict],
        status: str = "ok",
    ) -> list[AuditRecord]:
        """批量记录"""
        records = []
        for item in items:
            r = self.log(
                action=action,
                source=item.get('source', item.get('src_path', '')),
                target=item.get('target', item.get('dst_path', '')),
                size=item.get('size', 0),
                status=item.get('status', status),
                detail=item.get('detail', ''),
            )
            records.append(r)
        return records

    def get_recent(self, limit: int = 50) -> list[AuditRecord]:
        """读取最近的日志条目"""
        records = self._read_current_file()
        return [AuditRecord(**r) for r in records[-limit:]]

    def get_by_session(self, session_id: str) -> list[AuditRecord]:
        """按会话ID查询日志"""
        records = self._read_current_file()
        return [
            AuditRecord(**r) for r in records
            if r.get('session_id') == session_id
        ]

    def get_stats(self) -> dict:
        """获取审计统计"""
        records = self._read_current_file()
        stats = {
            'total_records': len(records),
            'sessions': set(),
            'by_action': {},
            'by_status': {},
            'blocked_count': 0,
            'total_bytes_processed': 0,
        }
        for r in records:
            stats['sessions'].add(r.get('session_id', ''))
            action = r.get('action', 'unknown')
            status = r.get('status', 'unknown')
            stats['by_action'][action] = stats['by_action'].get(action, 0) + 1
            stats['by_status'][status] = stats['by_status'].get(status, 0) + 1
            if status == 'blocked':
                stats['blocked_count'] += 1
            stats['total_bytes_processed'] += r.get('size', 0)

        stats['sessions'] = len(stats['sessions'])
        return stats

    def _append(self, record: AuditRecord):
        """追加写入一条记录（JSONL格式）"""
        # 检查是否需要轮转
        if self._line_count_cache >= self.MAX_LINES:
            self._rotate()
            self._line_count_cache = 0

        with open(self._current_file, 'a', encoding='utf-8') as f:
            f.write(record.to_jsonl() + '\n')
        self._line_count_cache += 1

    def _get_current_log_file(self) -> Path:
        """获取当前活跃的日志文件"""
        today = datetime.now().strftime("%Y%m%d")
        # 查找今天的日志文件
        for f in self.log_dir.glob(f"audit_{today}_*.jsonl"):
            if f.stat().st_size < 50 * 1024 * 1024:  # < 50MB
                return f
        # 新建
        return self.log_dir / f"audit_{today}_{self.session_id}.jsonl"

    def _read_current_file(self) -> list[dict]:
        """读取当前日志文件"""
        if not self._current_file.exists():
            return []
        try:
            lines = self._current_file.read_text(encoding='utf-8').strip().split('\n')
            records = []
            for line in lines:
                if line.strip():
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            return records
        except OSError:
            return []

    def _line_count(self) -> int:
        """计算当前日志文件行数（已弃用，改用 _line_count_cache）"""
        return self._line_count_cache

    def _count_lines_initial(self) -> int:
        """初始化时计算行数（仅调用一次）"""
        if not self._current_file.exists():
            return 0
        try:
            return sum(1 for _ in self._current_file.open(encoding='utf-8'))
        except OSError:
            return 0

    def _rotate(self):
        """日志轮转"""
        new_file = self.log_dir / f"audit_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"
        self._current_file = new_file
