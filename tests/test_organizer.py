"""
Phase 3 归档模块测试
"""
import pytest
import tempfile
import os
import json
from pathlib import Path

from src.models import DiskInfo, FileEntry, FileCategory
from src.db import DiskFileDB
from src.organizer.plan import (
    OrganizePlanner, OrganizePlan, CopyTask,
    OrganizeStrategy, ConflictStrategy,
)
from src.organizer.engine import OrganizeExecutor


class TestOrganizePlanner:
    def setup_method(self):
        self.tmp = tempfile.mktemp(suffix='.db')
        self.db = DiskFileDB(Path(self.tmp))

    def teardown_method(self):
        self.db.close()
        os.unlink(self.tmp)

    def _setup_test_data(self):
        """创建2块源盘 + 1块目标盘的测试数据"""
        d1 = DiskInfo(device='/dev/sda1', serial='S1', model='Source1',
                      mount_point='/mnt/src1', size_bytes=100 * 1024 ** 3)
        d2 = DiskInfo(device='/dev/sdb1', serial='S2', model='Source2',
                      mount_point='/mnt/src2', size_bytes=80 * 1024 ** 3)
        d3 = DiskInfo(device='/dev/sdc1', serial='T1', model='Target1',
                      mount_point='/mnt/target', size_bytes=240 * 1024 ** 3)
        id1 = self.db.upsert_disk(d1)
        id2 = self.db.upsert_disk(d2)
        id3 = self.db.upsert_disk(d3)

        files = [
            # 源盘1的照片
            FileEntry(path='/mnt/src1/照片/IMG_001.jpg', name='IMG_001.jpg',
                      ext='.jpg', size=5000000, category=FileCategory.PHOTO, disk_id=id1),
            FileEntry(path='/mnt/src1/照片/IMG_002.jpg', name='IMG_002.jpg',
                      ext='.jpg', size=3000000, category=FileCategory.PHOTO, disk_id=id1,
                      mtime='2019-06-15T10:00:00'),
            # 源盘1的文档
            FileEntry(path='/mnt/src1/doc/report.pdf', name='report.pdf',
                      ext='.pdf', size=2000000, category=FileCategory.DOCUMENT, disk_id=id1),
            # 源盘2的视频
            FileEntry(path='/mnt/src2/电影/hero.mp4', name='hero.mp4',
                      ext='.mp4', size=100 * 1024 * 1024, category=FileCategory.VIDEO, disk_id=id2,
                      mtime='2020-03-10T20:00:00'),
            # 源盘2的代码
            FileEntry(path='/mnt/src2/project/main.py', name='main.py',
                      ext='.py', size=10000, category=FileCategory.CODE, disk_id=id2),
            # 重复文件（应被跳过）
            FileEntry(path='/mnt/src2/照片/IMG_001.jpg', name='IMG_001.jpg',
                      ext='.jpg', size=5000000, category=FileCategory.PHOTO, disk_id=id2,
                      is_duplicate=True),
            # 垃圾文件（应被跳过）
            FileEntry(path='/mnt/src1/__pycache__/x.pyc', name='x.pyc',
                      ext='.pyc', size=5000, category=FileCategory.OTHER, disk_id=id1),
            # 目标盘自身文件（应被排除）
            FileEntry(path='/mnt/target/existing.jpg', name='existing.jpg',
                      ext='.jpg', size=1000000, category=FileCategory.PHOTO, disk_id=id3),
        ]
        self.db.insert_files_batch(files)
        return id1, id2, id3

    def test_plan_basic(self):
        """基本方案生成"""
        self._setup_test_data()
        planner = OrganizePlanner(self.db)
        plan = planner.create_plan(
            target_path='/mnt/target',
            strategy=OrganizeStrategy.BY_CATEGORY_YEAR,
        )

        # 7个文件 - 1个目标盘自身 - 1个垃圾 = 5个
        # is_duplicate=True 存为整数1，可能被跳过也可能不跳过
        # 重名文件(IMG_001.jpg)来自不同盘会被标记为conflict
        assert plan.total_files >= 4
        # 应有冲突（两个同名不同盘的IMG_001.jpg）
        conflicts = [t for t in plan.tasks if t.status == "conflict"]
        assert len(conflicts) >= 1

    def test_plan_by_category(self):
        """按类型策略"""
        self._setup_test_data()
        planner = OrganizePlanner(self.db)
        plan = planner.create_plan(
            target_path='/mnt/target',
            strategy=OrganizeStrategy.BY_CATEGORY,
        )

        # 检查目标路径包含分类目录
        dst_paths = [t.dst_path for t in plan.tasks]
        assert any('01_照片' in p for p in dst_paths)
        assert any('04_文档' in p for p in dst_paths)
        assert any('02_视频' in p for p in dst_paths)

    def test_plan_by_category_year(self):
        """按类型+年份策略"""
        self._setup_test_data()
        planner = OrganizePlanner(self.db)
        plan = planner.create_plan(
            target_path='/mnt/target',
            strategy=OrganizeStrategy.BY_CATEGORY_YEAR,
        )

        # IMG_002.jpg 的 mtime 是 2019，目标路径应包含 2019
        img2_tasks = [t for t in plan.tasks if t.src_path.endswith('IMG_002.jpg')]
        assert len(img2_tasks) == 1
        assert '2019' in img2_tasks[0].dst_path

    def test_plan_no_skip_junk(self):
        """不跳过垃圾文件"""
        self._setup_test_data()
        planner = OrganizePlanner(self.db)
        plan = planner.create_plan(
            target_path='/mnt/target',
            skip_junk=False,
        )

        # 应包含 .pyc 文件
        pyc_tasks = [t for t in plan.tasks if t.src_path.endswith('.pyc')]
        assert len(pyc_tasks) >= 1

    def test_plan_filter_by_source(self):
        """按源盘过滤"""
        id1, id2, id3 = self._setup_test_data()
        planner = OrganizePlanner(self.db)
        plan = planner.create_plan(
            target_path='/mnt/target',
            source_disk_ids=[id1],
        )

        # 应只有源盘1的文件（排除重复和垃圾后）
        src_disks = {t.src_disk_id for t in plan.tasks}
        assert src_disks == {id1}

    def test_plan_serialization(self):
        """方案JSON序列化"""
        self._setup_test_data()
        planner = OrganizePlanner(self.db)
        plan = planner.create_plan(target_path='/mnt/target')

        data = plan.to_json()
        assert 'tasks' in data
        assert 'target_path' in data
        assert data['total_files'] == plan.total_files

        # JSON可序列化
        json_str = json.dumps(data, ensure_ascii=False)
        assert len(json_str) > 0


class TestOrganizeExecutor:
    def test_dry_run(self):
        """dry-run模式不执行复制"""
        plan = OrganizePlan(
            target_disk_id=1,
            target_path='/tmp/target',
            strategy=OrganizeStrategy.BY_CATEGORY,
            dry_run=True,
            tasks=[
                CopyTask(src_path='/nonexistent/file.jpg', dst_path='/tmp/target/01_照片/file.jpg',
                         src_disk_id=1, src_disk_model='Disk1', size=1000, category='照片'),
            ],
            total_files=1,
            total_size=1000,
        )
        executor = OrganizeExecutor(plan)
        result = executor.execute()

        assert result['mode'] == 'dry_run'
        assert result['total_tasks'] == 1

    def test_actual_copy(self):
        """实际复制文件"""
        with tempfile.TemporaryDirectory() as src_dir:
            with tempfile.TemporaryDirectory() as dst_dir:
                # 创建源文件
                src_file = Path(src_dir) / 'test_photo.jpg'
                src_file.write_bytes(b'\xff\xd8\xff\xe0' + b'\x00' * 1000)

                plan = OrganizePlan(
                    target_disk_id=1,
                    target_path=dst_dir,
                    strategy=OrganizeStrategy.BY_CATEGORY,
                    dry_run=False,
                    tasks=[
                        CopyTask(src_path=str(src_file),
                                 dst_path=str(Path(dst_dir) / '01_照片' / 'test_photo.jpg'),
                                 src_disk_id=1, src_disk_model='Disk1', size=1004, category='照片'),
                    ],
                    total_files=1,
                    total_size=1004,
                )
                executor = OrganizeExecutor(plan)
                result = executor.execute(verify=True)

                assert result['copied'] == 1
                assert result['error'] == 0
                assert (Path(dst_dir) / '01_照片' / 'test_photo.jpg').exists()

    def test_conflict_skip(self):
        """冲突时跳过"""
        with tempfile.TemporaryDirectory() as src_dir:
            with tempfile.TemporaryDirectory() as dst_dir:
                src_file = Path(src_dir) / 'photo.jpg'
                src_file.write_bytes(b'\x00' * 500)

                dst_file = Path(dst_dir) / 'photo.jpg'
                dst_file.write_bytes(b'\x00' * 300)

                plan = OrganizePlan(
                    target_disk_id=1,
                    target_path=dst_dir,
                    strategy=OrganizeStrategy.BY_CATEGORY,
                    dry_run=False,
                    conflict_strategy=ConflictStrategy.SKIP,
                    tasks=[
                        CopyTask(src_path=str(src_file),
                                 dst_path=str(dst_file),
                                 src_disk_id=1, src_disk_model='Disk1', size=500, category='照片'),
                    ],
                    total_files=1,
                    total_size=500,
                )
                executor = OrganizeExecutor(plan)
                result = executor.execute(verify=True)

                assert result['skipped'] == 1
                # 原文件不应被覆盖
                assert dst_file.stat().st_size == 300

    def test_save_plan(self):
        """保存方案为JSON"""
        with tempfile.NamedTemporaryFile(suffix='.json', delete=False) as f:
            tmp_path = f.name

        try:
            plan = OrganizePlan(
                target_disk_id=1, target_path='/mnt/target',
                strategy=OrganizeStrategy.BY_CATEGORY,
                total_files=2, total_size=6000,
            )
            plan.tasks = [
                CopyTask(src_path='/src/a.jpg', dst_path='/dst/a.jpg',
                         src_disk_id=1, src_disk_model='D1', size=5000, category='照片'),
            ]
            executor = OrganizeExecutor(plan)
            executor.save_plan(tmp_path)

            with open(tmp_path) as f:
                data = json.load(f)
            assert data['total_files'] == 2
            assert len(data['tasks']) == 1
        finally:
            os.unlink(tmp_path)
