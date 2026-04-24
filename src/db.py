"""
diskfile-master SQLite持久存储层
零依赖，单文件数据库，跨盘查询
"""
from __future__ import annotations
import sqlite3
import json
from datetime import datetime
from pathlib import Path
from typing import Optional
from .models import (
    DiskInfo, FileEntry, FileCategory, DedupGroup,
    classify_file, EXT_CATEGORY_MAP
)

# 数据库默认路径
DEFAULT_DB_PATH = Path.home() / ".diskfile" / "diskfile.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS disks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device TEXT NOT NULL,
    mount_point TEXT,
    model TEXT DEFAULT 'unknown',
    serial TEXT DEFAULT 'unknown',
    size_bytes INTEGER DEFAULT 0,
    used_bytes INTEGER DEFAULT 0,
    free_bytes INTEGER DEFAULT 0,
    filesystem TEXT DEFAULT 'unknown',
    interface TEXT DEFAULT 'unknown',
    form_factor TEXT DEFAULT 'unknown',
    temperature INTEGER,
    smart_status TEXT DEFAULT 'unknown',
    scan_time TEXT,
    UNIQUE(device, serial)
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    disk_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    ext TEXT DEFAULT '',
    size INTEGER DEFAULT 0,
    mtime TEXT,
    category TEXT DEFAULT '其他',
    hash_xxh TEXT,
    hash_full TEXT,
    is_duplicate INTEGER DEFAULT 0,
    FOREIGN KEY (disk_id) REFERENCES disks(id),
    UNIQUE(disk_id, path)
);

CREATE INDEX IF NOT EXISTS idx_files_disk ON files(disk_id);
CREATE INDEX IF NOT EXISTS idx_files_category ON files(category);
CREATE INDEX IF NOT EXISTS idx_files_ext ON files(ext);
CREATE INDEX IF NOT EXISTS idx_files_size ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_hash_xxh ON files(hash_xxh);
CREATE INDEX IF NOT EXISTS idx_files_mtime ON files(mtime);

CREATE TABLE IF NOT EXISTS scan_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    disk_id INTEGER NOT NULL,
    report_type TEXT DEFAULT 'markdown',
    content TEXT,
    created_at TEXT,
    FOREIGN KEY (disk_id) REFERENCES disks(id)
);

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class DiskFileDB:
    """SQLite存储层"""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self):
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---- Disk CRUD ----

    def upsert_disk(self, disk: DiskInfo) -> int:
        """插入或更新磁盘信息，返回disk_id"""
        cur = self.conn.execute("""
            INSERT INTO disks (device, mount_point, model, serial, size_bytes,
                used_bytes, free_bytes, filesystem, interface, form_factor,
                temperature, smart_status, scan_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device, serial) DO UPDATE SET
                mount_point=excluded.mount_point,
                size_bytes=excluded.size_bytes,
                used_bytes=excluded.used_bytes,
                free_bytes=excluded.free_bytes,
                smart_status=excluded.smart_status,
                temperature=excluded.temperature,
                scan_time=excluded.scan_time
        """, (
            disk.device, disk.mount_point, disk.model, disk.serial,
            disk.size_bytes, disk.used_bytes, disk.free_bytes,
            disk.filesystem, disk.interface.value, disk.form_factor.value,
            disk.temperature, disk.smart_status, disk.scan_time
        ))
        self.conn.commit()
        # 获取ID
        row = self.conn.execute(
            "SELECT id FROM disks WHERE device=? AND serial=?",
            (disk.device, disk.serial)
        ).fetchone()
        return row['id']

    def get_disk(self, disk_id: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM disks WHERE id=?", (disk_id,)).fetchone()
        return dict(row) if row else None

    def list_disks(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM disks ORDER BY size_bytes DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_disk(self, disk_id: int):
        """删除磁盘及其所有文件记录"""
        self.conn.execute("DELETE FROM files WHERE disk_id=?", (disk_id,))
        self.conn.execute("DELETE FROM scan_reports WHERE disk_id=?", (disk_id,))
        self.conn.execute("DELETE FROM disks WHERE id=?", (disk_id,))
        self.conn.commit()

    # ---- File CRUD ----

    def insert_files_batch(self, files: list[FileEntry]):
        """批量插入文件记录"""
        self.conn.executemany("""
            INSERT OR REPLACE INTO files
                (disk_id, path, name, ext, size, mtime, category, hash_xxh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            (f.disk_id, f.path, f.name, f.ext, f.size,
             f.mtime, f.category.value, f.hash_xxh)
            for f in files
        ])
        self.conn.commit()

    def get_files_by_disk(self, disk_id: int,
                          category: Optional[str] = None,
                          min_size: int = 0,
                          limit: int = 1000) -> list[dict]:
        sql = "SELECT * FROM files WHERE disk_id=? AND size >= ?"
        params: list = [disk_id, min_size]
        if category:
            sql += " AND category=?"
            params.append(category)
        sql += " ORDER BY size DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_category_stats(self, disk_id: Optional[int] = None) -> list[dict]:
        """获取分类统计"""
        if disk_id:
            rows = self.conn.execute("""
                SELECT category, COUNT(*) as cnt, SUM(size) as total_size
                FROM files WHERE disk_id=?
                GROUP BY category ORDER BY total_size DESC
            """, (disk_id,)).fetchall()
        else:
            rows = self.conn.execute("""
                SELECT category, COUNT(*) as cnt, SUM(size) as total_size
                FROM files GROUP BY category ORDER BY total_size DESC
            """).fetchall()
        return [dict(r) for r in rows]

    def get_year_dist(self, disk_id: Optional[int] = None) -> list[dict]:
        """获取年份分布"""
        if disk_id:
            rows = self.conn.execute("""
                SELECT substr(mtime, 1, 4) as year,
                       COUNT(*) as cnt, SUM(size) as total_size
                FROM files WHERE disk_id=? AND mtime IS NOT NULL
                GROUP BY year ORDER BY year
            """, (disk_id,)).fetchall()
        else:
            rows = self.conn.execute("""
                SELECT substr(mtime, 1, 4) as year,
                       COUNT(*) as cnt, SUM(size) as total_size
                FROM files WHERE mtime IS NOT NULL
                GROUP BY year ORDER BY year
            """).fetchall()
        return [dict(r) for r in rows]

    def get_extension_stats(self, disk_id: Optional[int] = None,
                            limit: int = 20) -> list[dict]:
        """获取扩展名排行"""
        if disk_id:
            rows = self.conn.execute("""
                SELECT ext, COUNT(*) as cnt, SUM(size) as total_size
                FROM files WHERE disk_id=?
                GROUP BY ext ORDER BY total_size DESC LIMIT ?
            """, (disk_id, limit)).fetchall()
        else:
            rows = self.conn.execute("""
                SELECT ext, COUNT(*) as cnt, SUM(size) as total_size
                FROM files GROUP BY ext ORDER BY total_size DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get_top_large_files(self, disk_id: Optional[int] = None,
                            limit: int = 20) -> list[dict]:
        """获取大文件TOP-N"""
        if disk_id:
            rows = self.conn.execute("""
                SELECT f.*, d.model as disk_model
                FROM files f JOIN disks d ON f.disk_id = d.id
                WHERE f.disk_id=?
                ORDER BY f.size DESC LIMIT ?
            """, (disk_id, limit)).fetchall()
        else:
            rows = self.conn.execute("""
                SELECT f.*, d.model as disk_model
                FROM files f JOIN disks d ON f.disk_id = d.id
                ORDER BY f.size DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 跨盘去重 ----

    def find_duplicates(self) -> list[DedupGroup]:
        """查找跨盘重复文件（基于xxhash）"""
        # 找出有重复hash的组
        rows = self.conn.execute("""
            SELECT hash_xxh, COUNT(*) as cnt, SUM(size) as total_size, MIN(size) as file_size
            FROM files
            WHERE hash_xxh IS NOT NULL AND hash_xxh != ''
            GROUP BY hash_xxh
            HAVING cnt > 1
            ORDER BY total_size DESC
        """).fetchall()

        groups = []
        for row in rows:
            file_rows = self.conn.execute("""
                SELECT f.*, d.model as disk_model, d.device as disk_device
                FROM files f JOIN disks d ON f.disk_id = d.id
                WHERE f.hash_xxh=?
                ORDER BY f.mtime ASC
            """, (row['hash_xxh'],)).fetchall()

            entries = []
            for fr in file_rows:
                entries.append(FileEntry(
                    path=fr['path'],
                    name=fr['name'],
                    ext=fr['ext'],
                    size=fr['size'],
                    mtime=fr['mtime'],
                    category=classify_file(fr['ext']),
                    hash_xxh=fr['hash_xxh'],
                    disk_id=fr['disk_id'],
                ))

            wasted = row['file_size'] * (row['cnt'] - 1)
            groups.append(DedupGroup(
                hash=row['hash_xxh'],
                size=row['file_size'],
                files=entries,
                wasted_bytes=wasted,
            ))

        return groups

    def get_duplicate_summary(self) -> dict:
        """获取去重统计摘要"""
        row = self.conn.execute("""
            SELECT COUNT(DISTINCT hash_xxh) as dup_groups,
                   SUM(cnt - 1) as dup_files,
                   SUM(wasted) as wasted_bytes
            FROM (
                SELECT hash_xxh, COUNT(*) as cnt,
                       MIN(size) * (COUNT(*) - 1) as wasted
                FROM files
                WHERE hash_xxh IS NOT NULL AND hash_xxh != ''
                GROUP BY hash_xxh
                HAVING cnt > 1
            )
        """).fetchone()
        if row and row['dup_groups']:
            return dict(row)
        return {'dup_groups': 0, 'dup_files': 0, 'wasted_bytes': 0}

    # ---- 报告存储 ----

    def save_report(self, disk_id: int, report_type: str, content: str):
        self.conn.execute("""
            INSERT INTO scan_reports (disk_id, report_type, content, created_at)
            VALUES (?, ?, ?, ?)
        """, (disk_id, report_type, content, datetime.now().isoformat()))
        self.conn.commit()

    # ---- 统计概览 ----

    def get_overview(self) -> dict:
        """获取所有盘的总览"""
        disks = self.list_disks()
        total_files = self.conn.execute("SELECT COUNT(*) as c FROM files").fetchone()['c']
        total_size = self.conn.execute("SELECT COALESCE(SUM(size),0) as s FROM files").fetchone()['s']
        dup_summary = self.get_duplicate_summary()
        cat_stats = self.get_category_stats()

        return {
            'disks': disks,
            'disk_count': len(disks),
            'total_files': total_files,
            'total_size': total_size,
            'duplicate': dup_summary,
            'categories': cat_stats,
        }

    def get_file_count(self, disk_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) as c FROM files WHERE disk_id=?", (disk_id,)
        ).fetchone()
        return row['c']

    # ---- 分析用查询 ----

    def get_all_files(self, limit: int = 0) -> list[dict]:
        """获取所有文件（用于分析），可设limit"""
        sql = """
            SELECT f.*, d.model as disk_model, d.device as disk_device
            FROM files f JOIN disks d ON f.disk_id = d.id
            ORDER BY f.size DESC
        """
        if limit > 0:
            sql += f" LIMIT {limit}"
        rows = self.conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def get_files_with_hash_count(self) -> list[dict]:
        """获取有hash的文件及其跨盘出现次数"""
        rows = self.conn.execute("""
            SELECT f.*, d.model as disk_model,
                   (SELECT COUNT(DISTINCT f2.disk_id)
                    FROM files f2
                    WHERE f2.hash_xxh = f.hash_xxh AND f2.hash_xxh IS NOT NULL AND f2.hash_xxh != ''
                   ) as disk_count
            FROM files f
            JOIN disks d ON f.disk_id = d.id
            WHERE f.hash_xxh IS NOT NULL AND f.hash_xxh != ''
            ORDER BY disk_count DESC, f.size DESC
        """).fetchall()
        return [dict(r) for r in rows]

    def get_path_overlap_count(self) -> list[dict]:
        """基于文件名+大小统计跨盘重叠"""
        rows = self.conn.execute("""
            SELECT LOWER(f.name) as name_lower, f.size,
                   COUNT(DISTINCT f.disk_id) as disk_count,
                   GROUP_CONCAT(DISTINCT f.disk_id) as disk_ids
            FROM files f
            WHERE f.size > 0
            GROUP BY LOWER(f.name), f.size
            HAVING disk_count > 1
            ORDER BY f.size * (disk_count - 1) DESC
        """).fetchall()
        return [dict(r) for r in rows]

    def get_disk_file_paths(self, disk_id: int) -> set[str]:
        """获取某块盘的所有文件路径（用于对比）"""
        rows = self.conn.execute(
            "SELECT path FROM files WHERE disk_id=?", (disk_id,)
        ).fetchall()
        return {r['path'] for r in rows}

    def mark_duplicates(self, hash_groups: list[tuple[str, int]]):
        """批量标记重复文件 is_duplicate=1"""
        for hash_val, keep_disk_id in hash_groups:
            self.conn.execute("""
                UPDATE files SET is_duplicate = 1
                WHERE hash_xxh = ? AND disk_id != ?
            """, (hash_val, keep_disk_id))
        self.conn.commit()

    # ---- LLM 分类结果写入 ----

    def update_file_category(self, file_id: int, category: str):
        """更新单个文件的分类"""
        self.conn.execute(
            "UPDATE files SET category = ? WHERE id = ?",
            (category, file_id),
        )
        self.conn.commit()

    def update_categories_batch(self, updates: list[tuple[str, int]]):
        """批量更新文件分类 [(category, file_id), ...]"""
        self.conn.executemany(
            "UPDATE files SET category = ? WHERE id = ?",
            updates,
        )
        self.conn.commit()

    def get_pending_files(self, category: Optional[str] = None) -> list[dict]:
        """
        获取待 LLM 分类文件（默认取 category='其他' 的文件）。

        Args:
            category: 筛选指定分类，默认 '其他'
        """
        target = category or '其他'
        rows = self.conn.execute("""
            SELECT f.*, d.model as disk_model
            FROM files f JOIN disks d ON f.disk_id = d.id
            WHERE f.category = ?
            ORDER BY f.size DESC
        """, (target,)).fetchall()
        return [dict(r) for r in rows]

    def save_llm_classify_result(
        self,
        file_id: int,
        suggested_category: str,
        confidence: float,
        suggested_action: str,
        reason: str = "",
    ):
        """保存 LLM 分类结果到 metadata 表"""
        key = f"llm_classify_{file_id}"
        value = json.dumps({
            "suggested_category": suggested_category,
            "confidence": confidence,
            "suggested_action": suggested_action,
            "reason": reason,
            "classified_at": datetime.now().isoformat(),
        }, ensure_ascii=False)
        # INSERT OR REPLACE
        self.conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            (key, value),
        )
        self.conn.commit()

    def apply_llm_classifications(
        self,
        results: list,
        min_confidence: float = 0.6,
    ) -> dict:
        """
        将 LLM 分类结果写入数据库。

        只应用置信度 >= min_confidence 且 action 不是 review 的结果。
        action=review 的不修改分类，留给人工决定。

        Args:
            results: LLMClassifyResult 列表
            min_confidence: 最低置信度阈值

        Returns:
            {'updated': N, 'skipped_review': N, 'skipped_low_conf': N}
        """
        stats = {'updated': 0, 'skipped_review': 0, 'skipped_low_conf': 0}
        updates = []

        for r in results:
            # 保存原始结果到 metadata（不管置信度）
            self.save_llm_classify_result(
                file_id=r.file_id,
                suggested_category=r.suggested_category,
                confidence=r.confidence,
                suggested_action=r.suggested_action,
                reason=r.reason,
            )

            if r.suggested_action == 'review' or r.confidence < min_confidence:
                stats['skipped_review'] += 1
                continue

            # 应用分类更新
            updates.append((r.suggested_category, r.file_id))
            stats['updated'] += 1

        if updates:
            self.update_categories_batch(updates)

        return stats
