"""
Safety 模块测试
"""
import json
import os
import tempfile
from pathlib import Path

import pytest


class TestPrivacyGuard:
    """LLM 数据隔离测试"""

    def setup_method(self):
        from src.safety.privacy import PrivacyGuard
        self.guard = PrivacyGuard()

    def test_sanitize_removes_forbidden_fields(self):
        """清洗后不应包含 path/hash 等禁止字段"""
        record = {
            'id': 1, 'name': 'photo.jpg', 'path': '/home/user/photos/photo.jpg',
            'ext': '.jpg', 'size': 1024, 'category': '照片',
            'hash_xxh': 'abc123', 'disk_model': 'TOSHIBA', 'mtime': '2020-01-01',
        }
        safe = self.guard.sanitize(record)
        assert 'path' not in safe
        assert 'hash_xxh' not in safe
        assert 'name' in safe
        assert 'size' in safe
        assert 'dir_path' in safe

    def test_sanitize_path_anonymization(self):
        """绝对路径应被脱敏为相对目录"""
        record = {
            'name': 'file.txt', 'path': '/home/user/documents/work/report.txt',
            'ext': '.txt', 'size': 100,
        }
        safe = self.guard.sanitize(record)
        # 不应包含 /home/user
        assert '/home' not in safe.get('dir_path', '')
        assert 'user' not in safe.get('dir_path', '')

    def test_to_metadata_structure(self):
        """FileMetadata 只包含允许的字段"""
        from src.safety.privacy import FileMetadata, SAFE_FIELDS
        record = {
            'name': 'test.py', 'path': '/tmp/test.py',
            'ext': '.py', 'size': 500, 'category': '代码',
        }
        meta = self.guard.to_metadata(record)
        assert isinstance(meta, FileMetadata)
        d = meta.to_dict()
        for key in d:
            assert key in SAFE_FIELDS

    def test_to_llm_prompt_no_absolute_path(self):
        """LLM prompt 不应包含绝对路径"""
        record = {
            'name': 'secret.docx', 'path': '/home/alice/Desktop/secret.docx',
            'ext': '.docx', 'size': 2048, 'category': '文档',
            'disk_model': 'Samsung', 'value': '不可再生',
        }
        meta = self.guard.to_metadata(record)
        prompt = meta.to_llm_prompt()
        assert '/home' not in prompt
        assert '/home/alice' not in prompt

    def test_validate_output_safe(self):
        """安全数据应通过验证"""
        data = {'name': 'test.jpg', 'size': 1024, 'category': '照片'}
        assert self.guard.validate_output(data) is True

    def test_validate_output_forbidden_key(self):
        """包含禁止字段应失败"""
        data = {'name': 'test.jpg', 'path': '/home/user/test.jpg'}
        assert self.guard.validate_output(data) is False

    def test_validate_output_absolute_path_in_string(self):
        """字符串中含绝对路径应失败"""
        data = {'name': 'test', 'info': '文件位于 /home/user/photos/test.jpg'}
        assert self.guard.validate_output(data) is False

    def test_validate_output_nested_forbidden(self):
        """嵌套字典中的禁止字段也应被检测"""
        data = {'items': [{'name': 'a', 'hash_md5': 'abc'}]}
        assert self.guard.validate_output(data) is False

    def test_sanitize_batch(self):
        """批量清洗"""
        records = [
            {'name': 'a.txt', 'path': '/home/x/a.txt', 'ext': '.txt', 'size': 10},
            {'name': 'b.jpg', 'path': '/home/x/b.jpg', 'ext': '.jpg', 'size': 20},
        ]
        result = self.guard.sanitize_batch(records)
        assert len(result) == 2
        for r in result:
            assert 'path' not in r


class TestTrashBin:
    """回收站测试"""

    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        from src.safety.trash import TrashBin
        self.trash = TrashBin(trash_root=self.tmpdir)

    def test_move_to_trash_and_restore(self):
        """文件移入回收站后可恢复"""
        # 创建测试文件
        test_file = Path(self.tmpdir) / "original_dir" / "test.txt"
        test_file.parent.mkdir(parents=True, exist_ok=True)
        test_file.write_text("hello")

        original_path = str(test_file)

        # 移入回收站
        item = self.trash.move_to_trash(original_path, reason="test")
        assert item is not None
        assert not test_file.exists()

        # 恢复
        restored = self.trash.restore(original_path)
        assert restored is True
        assert test_file.exists()
        assert test_file.read_text() == "hello"

    def test_move_nonexistent_file(self):
        """不存在的文件返回 None"""
        item = self.trash.move_to_trash("/nonexistent/file.txt")
        assert item is None

    def test_list_items(self):
        """列出回收站文件"""
        for i in range(3):
            f = Path(self.tmpdir) / f"file_{i}.txt"
            f.write_text(f"content {i}")
            self.trash.move_to_trash(str(f))

        items = self.trash.list_items()
        assert len(items) == 3

    def test_empty_trash(self):
        """清空回收站"""
        f = Path(self.tmpdir) / "del.txt"
        f.write_text("bye")
        self.trash.move_to_trash(str(f))

        result = self.trash.empty()
        assert result['purged'] >= 1
        assert len(self.trash.list_items()) == 0

    def test_total_size(self):
        """回收站总大小"""
        f = Path(self.tmpdir) / "big.txt"
        f.write_text("x" * 1000)
        self.trash.move_to_trash(str(f))

        assert self.trash.total_size() >= 1000

    def test_manifest_persistence(self):
        """manifest 在多次实例化后保持一致"""
        f = Path(self.tmpdir) / "persist.txt"
        f.write_text("data")

        # 第一个实例
        trash1 = self.trash
        trash1.move_to_trash(str(f), reason="persist_test")

        # 新实例
        from src.safety.trash import TrashBin
        trash2 = TrashBin(trash_root=self.tmpdir)
        items = trash2.list_items()
        assert len(items) == 1
        assert items[0].reason == "persist_test"


class TestDeletionGuard:
    """删除守卫测试"""

    def setup_method(self):
        from src.safety.guard import DeletionGuard, GuardAction
        self.DeletionGuard = DeletionGuard
        self.GuardAction = GuardAction

    def test_irreplaceable_blocked(self):
        """不可再生数据默认被拦截"""
        guard = self.DeletionGuard()
        files = [
            {'path': '/disk/photo.jpg', 'ext': '.jpg', 'size': 5000, 'id': 1},
            {'path': '/disk/cache.tmp', 'ext': '.tmp', 'size': 100, 'id': 2},
        ]
        result = guard.check(files)
        assert result.protected_count >= 1  # photo.jpg 被保护

    def test_irreplaceable_allowed_when_forced(self):
        """强制模式下不可再生数据可删除"""
        guard = self.DeletionGuard(allow_irreplaceable=True)
        files = [
            {'path': '/disk/photo.jpg', 'ext': '.jpg', 'size': 5000, 'id': 1},
        ]
        result = guard.check(files)
        assert result.protected_count == 0

    def test_batch_limit(self):
        """超过批量上限被拒绝"""
        guard = self.DeletionGuard(max_delete=5)
        files = [
            {'path': f'/disk/cache_{i}.tmp', 'ext': '.tmp', 'size': 10, 'id': i}
            for i in range(10)
        ]
        result = guard.check(files)
        assert result.action == self.GuardAction.DENY
        assert '上限' in result.reason

    def test_size_limit(self):
        """超过数据量上限被拒绝"""
        guard = self.DeletionGuard(max_delete_bytes=1000)
        files = [
            {'path': '/disk/big.tmp', 'ext': '.tmp', 'size': 2000, 'id': 1},
        ]
        result = guard.check(files)
        assert result.action == self.GuardAction.DENY

    def test_unique_data_protection(self):
        """唯一数据被保护"""
        guard = self.DeletionGuard()
        files = [
            {'path': '/disk/code.py', 'ext': '.py', 'size': 100, 'id': 42},
        ]
        result = guard.check(files, unique_file_ids={42})
        assert result.protected_count >= 1

    def test_check_single_allows_junk(self):
        """单个垃圾文件允许删除"""
        guard = self.DeletionGuard()
        ok, _ = guard.check_single({
            'path': '/disk/cache.tmp', 'ext': '.tmp', 'size': 50,
        })
        assert ok is True

    def test_check_single_blocks_irreplaceable(self):
        """单个不可再生文件被拦截"""
        guard = self.DeletionGuard()
        ok, reason = guard.check_single({
            'path': '/disk/IMG_001.jpg', 'ext': '.jpg', 'size': 5000,
        })
        assert ok is False
        assert '不可再生' in reason


class TestAuditLogger:
    """审计日志测试"""

    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        from src.safety.audit import AuditLogger
        self.logger = AuditLogger(log_dir=self.tmpdir)

    def test_log_and_retrieve(self):
        """记录日志并读取"""
        self.logger.log("delete", source="/test/file.txt", size=1024)
        records = self.logger.get_recent()
        assert len(records) >= 1
        assert records[-1].action == "delete"

    def test_guard_block_logging(self):
        """守卫拦截记录"""
        self.logger.log_guard_block("delete", source="/test/photo.jpg", reason="不可再生")
        records = self.logger.get_recent()
        assert records[-1].status == "blocked"

    def test_stats(self):
        """统计信息"""
        for i in range(5):
            self.logger.log("copy", source=f"/src/{i}", target=f"/dst/{i}", size=100)
        self.logger.log_guard_block("delete", source="/photo.jpg", reason="test")

        stats = self.logger.get_stats()
        assert stats['total_records'] >= 6
        assert stats['blocked_count'] >= 1

    def test_session_isolation(self):
        """会话ID隔离"""
        records = self.logger.get_by_session(self.logger.session_id)
        self.logger.log("test")
        new_records = self.logger.get_by_session(self.logger.session_id)
        assert len(new_records) > len(records)

    def test_persistence(self):
        """日志文件持久化"""
        self.logger.log("delete", source="/persistent.txt", size=999)

        # 新实例读取同一目录
        from src.safety.audit import AuditLogger
        logger2 = AuditLogger(log_dir=self.tmpdir)
        stats = logger2.get_stats()
        assert stats['total_records'] >= 1


class TestAssistant:
    """LLM 辅助分类测试"""

    def setup_method(self):
        from src.safety.assistant import (
            extract_features, build_classification_prompt, parse_llm_response,
        )
        self.extract = extract_features
        self.build_prompt = build_classification_prompt
        self.parse = parse_llm_response

    def test_extract_features_no_content(self):
        """提取的特征不包含文件内容"""
        record = {
            'id': 1, 'name': 'IMG_20200101_123456.jpg', 'path': '/disk/DCIM/100CANON/IMG_20200101_123456.jpg',
            'ext': '.jpg', 'size': 3000000, 'mtime': '2020-01-01 12:00:00',
        }
        feat = self.extract(record)
        assert feat.name == 'IMG_20200101_123456.jpg'
        assert feat.ext == '.jpg'
        assert feat.stem == 'IMG_20200101_123456'
        assert feat.size == 3000000
        # 不应包含文件内容
        assert not hasattr(feat, 'content')

    def test_build_prompt_no_absolute_path(self):
        """分类 prompt 不应包含绝对路径"""
        records = [
            {'id': 1, 'name': 'photo.jpg', 'path': '/home/alice/照片/photo.jpg',
             'ext': '.jpg', 'size': 1000},
        ]
        sys_prompt, user_prompt, features = self.build_prompt(records)
        assert '/home/alice' not in user_prompt
        assert '照片' in user_prompt  # 目录名应该出现

    def test_parse_llm_response(self):
        """解析 LLM 返回的 JSON"""
        records = [
            {'id': 1, 'name': 'photo.jpg', 'path': '/disk/photo.jpg', 'ext': '.jpg', 'size': 1000},
            {'id': 2, 'name': 'cache.tmp', 'path': '/disk/cache.tmp', 'ext': '.tmp', 'size': 50},
        ]
        _, _, features = self.build_prompt(records)

        # 模拟 LLM 返回
        llm_response = json.dumps([
            {"id": 1, "category": "个人照片", "confidence": 0.9, "action": "keep", "reason": "文件名含IMG模式"},
            {"id": 2, "category": "临时文件", "confidence": 0.8, "action": "delete", "reason": "tmp扩展名"},
        ])

        from src.safety.privacy import PrivacyGuard
        guard = PrivacyGuard()
        result = self.parse(llm_response, features, privacy_guard=guard)

        assert result.total == 2
        assert result.classified == 2
        assert result.results[0].suggested_action == "keep"
        assert result.results[1].suggested_action == "delete"

    def test_parse_llm_response_with_code_block(self):
        """解析被 markdown 代码块包裹的响应"""
        records = [{'id': 1, 'name': 'test.py', 'path': '/disk/test.py', 'ext': '.py', 'size': 100}]
        _, _, features = self.build_prompt(records)

        llm_response = '```json\n[{"id": 1, "category": "代码", "confidence": 0.95, "action": "archive", "reason": "py文件"}]\n```'

        from src.safety.privacy import PrivacyGuard
        result = self.parse(llm_response, features, privacy_guard=PrivacyGuard())
        assert result.classified == 1

    def test_parse_llm_response_invalid_json(self):
        """无效 JSON 返回错误"""
        records = [{'id': 1, 'name': 'test.txt', 'path': '/disk/test.txt', 'ext': '.txt', 'size': 10}]
        _, _, features = self.build_prompt(records)

        result = self.parse("not json at all", features)
        assert len(result.errors) >= 1
        assert result.classified == 0


class TestSafetyContext:
    """安全上下文集成测试"""

    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        from src.safety import SafetyContext
        self.ctx = SafetyContext(
            trash_root=os.path.join(self.tmpdir, "trash"),
            audit_dir=os.path.join(self.tmpdir, "audit"),
        )

    def test_safe_delete_moves_to_trash(self):
        """安全删除把文件移到回收站"""
        f = Path(self.tmpdir) / "to_delete.txt"
        f.write_text("delete me")

        result = self.ctx.safe_delete([
            {'path': str(f), 'ext': '.txt', 'size': f.stat().st_size, 'disk_model': 'Test'},
        ], reason="test")

        assert result.deleted >= 1
        assert not f.exists()

    def test_safe_delete_blocks_irreplaceable(self):
        """安全删除拦截不可再生数据"""
        result = self.ctx.safe_delete([
            {'path': '/fake/IMG_001.jpg', 'ext': '.jpg', 'size': 5000, 'id': 1},
        ], reason="test")

        assert result.blocked >= 1

    def test_safe_delete_single(self):
        """单个文件安全删除"""
        f = Path(self.tmpdir) / "single.txt"
        f.write_text("single")

        ok, msg = self.ctx.safe_delete_single(str(f))
        assert ok is True
        assert '回收站' in msg
        assert not f.exists()

    def test_prepare_for_llm_safety(self):
        """LLM 数据准备不含敏感信息"""
        files = [
            {'id': 1, 'name': 'a.jpg', 'path': '/home/user/photos/a.jpg',
             'ext': '.jpg', 'size': 1000},
        ]
        text = self.ctx.prepare_for_llm(files)
        assert '/home/user' not in text
        assert 'a.jpg' in text

    def test_validate_llm_output(self):
        """验证 LLM 输出安全性"""
        assert self.ctx.validate_llm_output({'category': '照片'}) is True
        assert self.ctx.validate_llm_output({'path': '/home/user/secret.jpg'}) is False


class TestLLMClassifier:
    """LLM 分类器测试（不实际调用 API）"""

    def setup_method(self):
        from src.safety.assistant import LLMClassifier, build_classification_prompt
        self.LLMClassifier = LLMClassifier
        self.build_classification_prompt = build_classification_prompt

    def test_init_default(self):
        """默认初始化"""
        cls = self.LLMClassifier()
        assert cls.model == 'glm-4-flash'
        assert cls.batch_size == 50
        assert cls.max_retries == 3

    def test_init_custom(self):
        """自定义参数"""
        cls = self.LLMClassifier(
            api_key='test-key',
            base_url='https://example.com/api',
            model='glm-4',
            batch_size=10,
        )
        assert cls.api_key == 'test-key'
        assert cls.base_url == 'https://example.com/api'
        assert cls.model == 'glm-4'
        assert cls.batch_size == 10
        assert cls.is_configured is True

    def test_is_configured_no_key(self):
        """无 API Key 时不认为已配置"""
        # 清除环境变量
        old_glm = os.environ.pop('GLM_API_KEY', None)
        old_df = os.environ.pop('DISKFILE_LLM_API_KEY', None)
        try:
            cls = self.LLMClassifier(api_key='')
            assert cls.is_configured is False
        finally:
            if old_glm:
                os.environ['GLM_API_KEY'] = old_glm
            if old_df:
                os.environ['DISKFILE_LLM_API_KEY'] = old_df

    def test_call_no_key_raises(self):
        """无 API Key 时调用报错"""
        cls = self.LLMClassifier(api_key='')
        try:
            cls._call_llm("system", "user")
            assert False, "应该抛出 RuntimeError"
        except RuntimeError as e:
            assert "未配置 LLM API Key" in str(e)

    def test_classify_batch_mock(self):
        """mock LLM 调用测试端到端流程"""
        cls = self.LLMClassifier(api_key='fake-key')

        # 构造假文件数据
        files = [
            {'id': 1, 'path': '/mnt/usb1/docs/report.docx', 'name': 'report.docx', 'ext': '.docx', 'size': 102400},
            {'id': 2, 'path': '/mnt/usb1/photos/IMG_001.jpg', 'name': 'IMG_001.jpg', 'ext': '.jpg', 'size': 2048000},
        ]

        # Mock _call_llm 返回假 JSON
        fake_response = json.dumps([
            {"id": 1, "category": "工作文档", "confidence": 0.9, "action": "keep", "reason": "文件名含report，目录含docs"},
            {"id": 2, "category": "个人照片", "confidence": 0.95, "action": "keep", "reason": "IMG开头，jpg扩展名"},
        ])

        original_call = cls._call_llm
        cls._call_llm = lambda s, u: fake_response

        from src.safety.privacy import PrivacyGuard
        privacy = PrivacyGuard()
        result = cls.classify_batch(files, privacy_guard=privacy)

        assert result.total == 2
        assert result.classified == 2
        assert len(result.results) == 2
        assert result.results[0].suggested_category == '工作文档'
        assert result.results[1].suggested_action == 'keep'

        # 恢复
        cls._call_llm = original_call

    def test_classify_batch_retry_on_error(self):
        """API 失败时跳过批次继续"""
        cls = self.LLMClassifier(api_key='fake-key')

        files = [
            {'id': 1, 'path': '/mnt/usb1/file.dat', 'name': 'file.dat', 'ext': '.dat', 'size': 100},
        ]

        call_count = 0
        def failing_call(s, u):
            nonlocal call_count
            call_count += 1
            raise RuntimeError("API down")

        original_call = cls._call_llm
        cls._call_llm = failing_call

        result = cls.classify_batch(files)

        assert result.total == 1
        assert result.classified == 0
        assert len(result.errors) == 1
        assert "API down" in result.errors[0]

        cls._call_llm = original_call

    def test_classify_batch_progress_callback(self):
        """进度回调被正确调用"""
        cls = self.LLMClassifier(api_key='fake-key')

        files = [
            {'id': 1, 'path': '/mnt/usb1/f.txt', 'name': 'f.txt', 'ext': '.txt', 'size': 10},
        ]

        fake_response = json.dumps([
            {"id": 1, "category": "文档", "confidence": 0.8, "action": "archive", "reason": "文本文件"},
        ])
        cls._call_llm = lambda s, u: fake_response

        progress_calls = []
        def on_progress(batch_num, total_batches, classified):
            progress_calls.append((batch_num, total_batches, classified))

        cls.classify_batch(files, progress_callback=on_progress)

        assert len(progress_calls) == 1
        assert progress_calls[0] == (1, 1, 1)

    def test_prompt_contains_no_absolute_paths(self):
        """生成的 prompt 不含绝对路径"""
        files = [
            {'id': 1, 'path': '/mnt/usb1/home/user/docs/report.docx', 'name': 'report.docx', 'ext': '.docx', 'size': 102400},
            {'id': 2, 'path': '/home/wuchao/Photos/IMG_001.jpg', 'name': 'IMG_001.jpg', 'ext': '.jpg', 'size': 2048000},
        ]

        sys_prompt, usr_prompt, features = self.build_classification_prompt(files)

        # 检查 user prompt 不含完整绝对路径
        assert '/mnt/usb1/home/user/docs' not in usr_prompt
        assert '/home/wuchao/Photos' not in usr_prompt
        # 但应该包含文件名
        assert 'report.docx' in usr_prompt
        assert 'IMG_001.jpg' in usr_prompt
