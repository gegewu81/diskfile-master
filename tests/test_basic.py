"""
基础测试
"""
import pytest
import tempfile
import os
from pathlib import Path

# 测试可以跑在WSL上
from src.models import (
    DiskInfo, FileEntry, FileCategory, classify_file,
    EXT_CATEGORY_MAP, _human_size,
)
from src.db import DiskFileDB


class TestClassify:
    def test_photo(self):
        assert classify_file('.jpg') == FileCategory.PHOTO
        assert classify_file('.JPG') == FileCategory.PHOTO
        assert classify_file('.png') == FileCategory.PHOTO

    def test_video(self):
        assert classify_file('.mp4') == FileCategory.VIDEO
        assert classify_file('.mkv') == FileCategory.VIDEO

    def test_document(self):
        assert classify_file('.pdf') == FileCategory.DOCUMENT
        assert classify_file('.docx') == FileCategory.DOCUMENT

    def test_unknown(self):
        assert classify_file('.xyz123') == FileCategory.OTHER
        assert classify_file('') == FileCategory.OTHER


class TestHumanSize:
    def test_bytes(self):
        assert _human_size(500) == "500.0 B"

    def test_kb(self):
        assert _human_size(1024) == "1.0 KB"

    def test_mb(self):
        assert _human_size(1024 * 1024) == "1.0 MB"

    def test_gb(self):
        assert _human_size(1024 ** 3) == "1.0 GB"

    def test_tb(self):
        assert _human_size(1024 ** 4) == "1.0 TB"

    def test_zero(self):
        assert _human_size(0) == "0.0 B"


class TestDB:
    def setup_method(self):
        self.tmp = tempfile.mktemp(suffix='.db')
        self.db = DiskFileDB(Path(self.tmp))

    def teardown_method(self):
        self.db.close()
        os.unlink(self.tmp)

    def test_upsert_disk(self):
        disk = DiskInfo(
            device='/dev/sda1',
            mount_point='/mnt/usb1',
            model='TOSHIBA MK...',
            serial='X12345',
            size_bytes=240 * 1024 ** 3,
            used_bytes=180 * 1024 ** 3,
            free_bytes=60 * 1024 ** 3,
        )
        disk_id = self.db.upsert_disk(disk)
        assert disk_id > 0

        # 查回
        d = self.db.get_disk(disk_id)
        assert d['model'] == 'TOSHIBA MK...'
        assert d['size_bytes'] == 240 * 1024 ** 3

    def test_insert_files(self):
        # 先建盘
        disk = DiskInfo(device='/dev/sdb1', serial='ABC')
        disk_id = self.db.upsert_disk(disk)

        # 插文件
        files = [
            FileEntry(path='/photo/1.jpg', name='1.jpg', ext='.jpg',
                      size=5000000, category=FileCategory.PHOTO, disk_id=disk_id),
            FileEntry(path='/doc/report.pdf', name='report.pdf', ext='.pdf',
                      size=2000000, category=FileCategory.DOCUMENT, disk_id=disk_id),
        ]
        self.db.insert_files_batch(files)

        # 查
        result = self.db.get_files_by_disk(disk_id)
        assert len(result) == 2

    def test_category_stats(self):
        disk = DiskInfo(device='/dev/sdc1', serial='DEF')
        disk_id = self.db.upsert_disk(disk)

        files = [
            FileEntry(path='/1.jpg', name='1.jpg', ext='.jpg',
                      size=1000, category=FileCategory.PHOTO, disk_id=disk_id),
            FileEntry(path='/2.jpg', name='2.jpg', ext='.jpg',
                      size=2000, category=FileCategory.PHOTO, disk_id=disk_id),
            FileEntry(path='/3.mp4', name='3.mp4', ext='.mp4',
                      size=10000, category=FileCategory.VIDEO, disk_id=disk_id),
        ]
        self.db.insert_files_batch(files)

        stats = self.db.get_category_stats(disk_id)
        assert len(stats) == 2

    def test_dedup(self):
        # 两个盘上有相同hash的文件
        d1 = DiskInfo(device='/dev/sdd1', serial='G1')
        d2 = DiskInfo(device='/dev/sde1', serial='G2')
        id1 = self.db.upsert_disk(d1)
        id2 = self.db.upsert_disk(d2)

        files = [
            FileEntry(path='/a/photo.jpg', name='photo.jpg', ext='.jpg',
                      size=5000, category=FileCategory.PHOTO, disk_id=id1,
                      hash_xxh='deadbeef'),
            FileEntry(path='/b/photo_copy.jpg', name='photo_copy.jpg', ext='.jpg',
                      size=5000, category=FileCategory.PHOTO, disk_id=id2,
                      hash_xxh='deadbeef'),
            FileEntry(path='/a/unique.doc', name='unique.doc', ext='.doc',
                      size=3000, category=FileCategory.DOCUMENT, disk_id=id1,
                      hash_xxh='cafebabe'),
        ]
        self.db.insert_files_batch(files)

        groups = self.db.find_duplicates()
        assert len(groups) == 1
        assert groups[0].wasted_bytes == 5000

    def test_overview(self):
        disk = DiskInfo(device='/dev/sdf1', serial='HHH', size_bytes=500 * 1024 ** 3)
        self.db.upsert_disk(disk)

        ov = self.db.get_overview()
        assert ov['disk_count'] == 1
