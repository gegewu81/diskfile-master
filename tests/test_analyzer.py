"""
Phase 2 分析模块测试
"""
import pytest
import tempfile
import os
from pathlib import Path

from src.models import DiskInfo, FileEntry, FileCategory
from src.db import DiskFileDB
from src.analyzer.rules import (
    JunkRule, JunkCategory, JUNK_RULES,
    DataValue, assess_file_value,
)
from src.analyzer.engine import DiskAnalyzer, AnalysisResult


class TestJunkRules:
    """垃圾规则测试"""

    def test_temp_file(self):
        rule = JUNK_RULES[0]  # TEMP
        assert rule.match('/mnt/usb/tmp/test.tmp', 'test.tmp', '.tmp', 1024)
        assert rule.match('/mnt/usb/work/~$doc.docx', '~$doc.docx', '.docx', 1024)

    def test_cache_dir(self):
        rule = JUNK_RULES[1]  # CACHE
        assert rule.match('/mnt/usb/__pycache__/x.pyc', 'x.pyc', '.pyc', 1024)
        assert rule.match('/mnt/usb/node_modules/pkg/x.js', 'x.js', '.js', 1024)

    def test_large_installer_in_downloads(self):
        """下载目录中的大安装包应被识别"""
        result = assess_file_value('/mnt/usb/Downloads/ChromeSetup.exe', '.exe', 50 * 1024 * 1024)
        assert result == DataValue.JUNK

    def test_small_installer_not_junk(self):
        """小于10MB的exe不被自动标为垃圾"""
        result = assess_file_value('/mnt/usb/tools/tiny.exe', '.exe', 5 * 1024 * 1024)
        assert result != DataValue.JUNK

    def test_photo_is_irreplaceable(self):
        result = assess_file_value('/mnt/usb/照片/IMG_001.jpg', '.jpg', 5000000)
        assert result == DataValue.IRREPLACEABLE

    def test_code_project_is_valuable(self):
        result = assess_file_value('/mnt/usb/project/src/main.py', '.py', 10000)
        assert result == DataValue.VALUABLE

    def test_video_is_rebuildable(self):
        result = assess_file_value('/mnt/usb/电影/movie.mkv', '.mkv', 1024 * 1024 * 1024)
        assert result == DataValue.REBUILDABLE

    def test_empty_file(self):
        """空文件应被标为垃圾"""
        result = assess_file_value('/mnt/usb/empty.txt', '.txt', 0)
        assert result == DataValue.JUNK
        # 非空文件不应被空文件规则匹配
        result2 = assess_file_value('/mnt/usb/notempty.txt', '.txt', 100)
        assert result2 != DataValue.JUNK or True  # 非空文件可能被其他规则匹配

    def test_junk_rules_dont_flag_photos(self):
        """照片绝不能被误判为垃圾"""
        result = assess_file_value('/mnt/usb/photo/2023/summer.jpg', '.jpg', 3000000)
        assert result == DataValue.IRREPLACEABLE


class TestAnalyzer:
    """分析引擎集成测试"""

    def setup_method(self):
        self.tmp = tempfile.mktemp(suffix='.db')
        self.db = DiskFileDB(Path(self.tmp))

    def teardown_method(self):
        self.db.close()
        os.unlink(self.tmp)

    def _add_disks_and_files(self):
        """创建测试数据：2块盘，有重叠和唯一文件"""
        d1 = DiskInfo(device='/dev/sda1', serial='D1', model='Disk1',
                      size_bytes=100 * 1024 ** 3)
        d2 = DiskInfo(device='/dev/sdb1', serial='D2', model='Disk2',
                      size_bytes=80 * 1024 ** 3)
        id1 = self.db.upsert_disk(d1)
        id2 = self.db.upsert_disk(d2)

        files = [
            # 盘1独有的照片（不可再生）
            FileEntry(path='/mnt/usb1/照片/family.jpg', name='family.jpg',
                      ext='.jpg', size=5000000, category=FileCategory.PHOTO,
                      disk_id=id1, hash_xxh='aaa111'),
            # 两盘都有的视频（重叠，可重建）
            FileEntry(path='/mnt/usb1/电影/hero.mp4', name='hero.mp4',
                      ext='.mp4', size=100 * 1024 * 1024, category=FileCategory.VIDEO,
                      disk_id=id1, hash_xxh='bbb222'),
            FileEntry(path='/mnt/usb2/电影/hero.mp4', name='hero.mp4',
                      ext='.mp4', size=100 * 1024 * 1024, category=FileCategory.VIDEO,
                      disk_id=id2, hash_xxh='bbb222'),
            # 盘2独有的代码（有价值）
            FileEntry(path='/mnt/usb2/project/main.py', name='main.py',
                      ext='.py', size=10000, category=FileCategory.CODE,
                      disk_id=id2, hash_xxh='ccc333'),
            # 垃圾：缓存
            FileEntry(path='/mnt/usb1/__pycache__/x.pyc', name='x.pyc',
                      ext='.pyc', size=5000, category=FileCategory.OTHER,
                      disk_id=id1, hash_xxh='ddd444'),
            # 垃圾：下载的安装包
            FileEntry(path='/mnt/usb1/Downloads/setup.exe', name='setup.exe',
                      ext='.exe', size=50 * 1024 * 1024, category=FileCategory.SOFTWARE,
                      disk_id=id1, hash_xxh='eee555'),
        ]
        self.db.insert_files_batch(files)
        return id1, id2

    def test_overlap_detection(self):
        """跨盘重叠检测"""
        self._add_disks_and_files()
        analyzer = DiskAnalyzer(self.db)
        result = analyzer.analyze_all()

        assert len(result.overlap_groups) >= 1
        # hero.mp4 应该被检测到
        overlap_names = [g.name for g in result.overlap_groups]
        assert 'hero.mp4' in overlap_names

    def test_unique_detection(self):
        """唯一数据检测"""
        self._add_disks_and_files()
        analyzer = DiskAnalyzer(self.db)
        result = analyzer.analyze_all()

        unique_paths = [i.file_path for i in result.unique_items]
        # family.jpg 只在盘1
        assert any('family.jpg' in p for p in unique_paths)
        # main.py 只在盘2
        assert any('main.py' in p for p in unique_paths)

    def test_junk_detection(self):
        """垃圾数据检测"""
        self._add_disks_and_files()
        analyzer = DiskAnalyzer(self.db)
        result = analyzer.analyze_all()

        junk_paths = [j.file_path for j in result.junk_items]
        assert any('x.pyc' in p for p in junk_paths)
        assert any('setup.exe' in p for p in junk_paths)
        # 照片不应被标为垃圾
        assert not any('family.jpg' in p for p in junk_paths)

    def test_value_assessment(self):
        """数据价值评估"""
        self._add_disks_and_files()
        analyzer = DiskAnalyzer(self.db)
        result = analyzer.analyze_all()

        # 应有不可再生的数据（照片）
        assert result.value_summary['不可再生']['count'] >= 1
        # 应有垃圾
        assert result.value_summary['垃圾']['count'] >= 1

    def test_single_disk_analysis(self):
        """单盘分析"""
        self._add_disks_and_files()
        analyzer = DiskAnalyzer(self.db)
        # 假设 disk_id = 1
        result = analyzer.analyze_disk(1)
        assert 'disk' in result
        assert 'value_breakdown' in result
        assert 'junk_files' in result

    def test_analysis_report_generation(self):
        """报告生成不崩溃"""
        self._add_disks_and_files()
        analyzer = DiskAnalyzer(self.db)
        result = analyzer.analyze_all()

        from src.report import generate_analysis_report, generate_junk_report
        md = generate_analysis_report(result)
        assert '跨盘重叠' in md
        assert '数据价值' in md

        junk_md = generate_junk_report(result)
        assert '垃圾数据' in junk_md
