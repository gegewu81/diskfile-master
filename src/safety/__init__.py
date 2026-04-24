"""
diskfile-master Safety Layer

数据安全五道防线：
1. PrivacyGuard — LLM 数据隔离边界（只传元数据，不传文件内容）
2. TrashBin — 回收站机制（删除 → 移入 .trash，可恢复）
3. DeletionGuard — 不可再生数据保护 + 批量删除上限
4. AuditLogger — 持久化审计日志（JSON，不可篡改追加写）
5. SafetyContext — 统一安全上下文，所有危险操作必须经过
"""
from .privacy import PrivacyGuard, FileMetadata, SAFE_FIELDS
from .trash import TrashBin, TrashItem
from .guard import DeletionGuard, GuardResult
from .audit import AuditLogger, AuditRecord
from .context import SafetyContext
from .assistant import (
    FileFeatures, LLMClassifyResult, ClassifyBatchResult,
    extract_features, build_classification_prompt, parse_llm_response,
)
from .assistant import LLMClassifier
from .health import (
    HealthStatus, SmartInfo, BadBlocksResult, HealthReport,
    check_smart, check_badblocks, check_health,
)

__all__ = [
    'PrivacyGuard', 'FileMetadata', 'SAFE_FIELDS',
    'TrashBin', 'TrashItem',
    'DeletionGuard', 'GuardResult',
    'AuditLogger', 'AuditRecord',
    'SafetyContext',
    'FileFeatures', 'LLMClassifyResult', 'ClassifyBatchResult',
    'extract_features', 'build_classification_prompt', 'parse_llm_response',
    'LLMClassifier',
    'HealthStatus', 'SmartInfo', 'BadBlocksResult', 'HealthReport',
    'check_smart', 'check_badblocks', 'check_health',
]
