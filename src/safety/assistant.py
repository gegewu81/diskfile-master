"""
LLM 辅助分类接口

让大模型帮助分类和分析磁盘文件，但严格遵循数据隔离原则：
- ✅ 可用：文件名、目录名、扩展名、文件大小、修改时间
- ❌ 禁用：文件内容、绝对路径、hash值、文件二进制数据

设计理念：
1. extract_features() — 从文件记录中提取纯文本特征（不接触文件本身）
2. build_classification_prompt() — 构建分类 prompt（只含特征，无内容）
3. parse_llm_response() — 解析 LLM 返回的分类建议，安全写入数据库
4. classify_batch() — 端到端：提取特征 → 发给LLM → 解析结果 → 验证安全

安全边界由 PrivacyGuard 强制执行，此模块不直接读取文件。
"""
from __future__ import annotations
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Any

from .privacy import PrivacyGuard, FileMetadata, SAFE_FIELDS
from ..models import _human_size

# ─── 扩展名分类常量（模块级，避免每次调用重建 set）───

_PHOTO_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.heic', '.raw', '.cr2', '.nef', '.arw', '.dng'})
_VIDEO_EXTS = frozenset({'.mov', '.mp4', '.avi', '.mkv', '.wmv', '.flv', '.rmvb', '.3gp', '.mts', '.m2ts', '.ts', '.webm'})
_AUDIO_EXTS = frozenset({'.mp3', '.flac', '.wav', '.aac', '.ogg', '.wma', '.opus', '.m4a'})
_DOC_EXTS = frozenset({'.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.pdf', '.rtf', '.odt', '.ods', '.odp', '.txt', '.md'})
_CODE_EXTS = frozenset({'.py', '.js', '.ts', '.java', '.go', '.rs', '.c', '.cpp', '.h', '.rb', '.php', '.swift', '.kt'})
_ARCHIVE_EXTS = frozenset({'.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz'})
_INSTALLER_EXTS = frozenset({'.exe', '.msi', '.dmg', '.app', '.deb', '.rpm', '.apk', '.iso'})
_DB_EXTS = frozenset({'.sql', '.db', '.sqlite', '.sqlite3', '.dump', '.csv'})


@dataclass
class FileFeatures:
    """
    从文件记录中提取的纯文本特征 — 这是 LLM 唯一能看到的信息。

    不包含任何文件内容或可定位的绝对路径。
    """
    file_id: int
    name: str                    # 文件名（含扩展名）
    stem: str                    # 文件名（不含扩展名）
    ext: str                     # 扩展名
    size: int                    # 字节
    size_human: str              # 人类可读大小
    parent_dirs: list[str]       # 父目录名列表（从近到远，不含根）
    category_hint: str           # 基于扩展名的初始分类
    mtime: str = ""              # 修改日期（仅日期部分）
    value_hint: str = ""         # 价值评估提示

    def to_prompt_line(self) -> str:
        """生成 prompt 中的一行描述"""
        dirs = " > ".join(self.parent_dirs[-3:]) if self.parent_dirs else "(root)"
        parts = [
            f"ID:{self.file_id}",
            f"name:{self.name}",
            f"ext:{self.ext}",
            f"size:{self.size_human}",
            f"dir:{dirs}",
            f"hint:{self.category_hint}",
        ]
        if self.mtime:
            parts.append(f"date:{self.mtime}")
        if self.value_hint:
            parts.append(f"value:{self.value_hint}")
        return " | ".join(parts)


@dataclass
class LLMClassifyResult:
    """LLM 分类结果（单条）"""
    file_id: int
    suggested_category: str      # 建议分类
    confidence: float            # 置信度 0-1
    suggested_action: str        # keep/archive/delete/review
    reason: str = ""             # LLM 的分类理由
    override_value: Optional[str] = None  # 是否建议修改价值评估


@dataclass
class ClassifyBatchResult:
    """批量分类结果"""
    results: list[LLMClassifyResult] = field(default_factory=list)
    total: int = 0
    classified: int = 0
    review_needed: int = 0
    errors: list[str] = field(default_factory=list)


# ─── Prompt 模板 ───

SYSTEM_PROMPT = """你是一个磁盘文件分类助手。你的任务是根据文件的**元信息**（文件名、目录名、扩展名、大小、日期）帮助分类，绝不读取文件内容。

## 分类规则

### 文件类别
- **个人照片**: 文件名含 IMG/照片/photo/DSC/截图/screenshot，扩展名 .jpg/.png/.heic 等
- **工作文档**: 目录含 工作/project/workspace/文档，扩展名 .doc/.xlsx/.pdf/.ppt 等
- **个人视频**: 扩展名 .mov/.mp4/.3gp，文件名含 VID/video
- **影视音乐**: 大文件(.mkv/.mp4/.mp3/.flac)，文件名含电影/剧集/专辑名
- **代码项目**: 目录含 .git/src/lib，扩展名 .py/.js/.go/.rs 等
- **安装包/软件**: 扩展名 .exe/.dmg/.deb/.apk/.msi
- **游戏数据**: 目录含 Steam/games/游戏/save
- **数据库/备份**: 扩展名 .sql/.bak/.dump，目录含 backup/备份
- **其他**: 无法判断的文件

### 处理建议
- **keep**: 不可再生的个人数据（照片、视频、个人文档）
- **archive**: 有价值但日常不用的数据（工作文档、旧项目）
- **delete**: 明确的垃圾（缓存、临时文件、重复安装包）
- **review**: 不确定，需要人工检查

## 重要约束
- 仅根据文件名/目录/类型/大小/日期判断，不要猜测文件内容
- 不确定时标记为 review，不要瞎猜
- 返回严格的 JSON 格式"""


USER_PROMPT_TEMPLATE = """请对以下文件进行分类。每个文件返回一个 JSON 对象。

## 输入文件（{count}个）

{file_list}

## 输出格式

返回 JSON 数组，每个元素:
```json
{{
  "id": 文件ID,
  "category": "分类名称",
  "confidence": 0.0-1.0,
  "action": "keep/archive/delete/review",
  "reason": "一句话说明理由"
}}
```

只返回 JSON 数组，不要其他文字。"""


def extract_features(file_record: dict) -> FileFeatures:
    """
    从文件记录中提取纯文本特征。

    这是 LLM 能看到的唯一信息。不读取文件本身。
    """
    path = file_record.get('path', '')
    p = Path(path)
    size = file_record.get('size', 0)
    mtime = str(file_record.get('mtime', ''))[:10]  # 只取日期部分

    # 父目录名列表（从近到远）
    parent_dirs = []
    if len(p.parts) > 1:
        parent_dirs = list(p.parts[-2::-1])  # 从直接父目录往上
        # 脱敏：去掉根 '/' 和挂载点（/mnt/xxx, /media/xxx）
        while parent_dirs:
            last = parent_dirs[-1]
            if last == '/' or last.startswith('/') or last in ('mnt', 'media', 'run', 'tmp', 'var'):
                parent_dirs.pop()
            else:
                break
        # 只保留最后 3 层目录（脱敏后的）
        parent_dirs = parent_dirs[:3]

    # 基于扩展名的初始分类提示
    ext = str(file_record.get('ext', '')).lower()
    if not ext.startswith('.'):
        ext = '.' + ext
    category_hint = _ext_to_category_hint(ext)

    # 价值评估提示（基于已有分析）
    value_hint = ""
    if file_record.get('value'):
        value_hint = str(file_record['value'])
    elif file_record.get('category'):
        value_hint = str(file_record['category'])

    return FileFeatures(
        file_id=file_record.get('id', 0),
        name=p.name,
        stem=p.stem,
        ext=ext,
        size=size,
        size_human=_human_size(size),
        parent_dirs=parent_dirs,
        category_hint=category_hint,
        mtime=mtime,
        value_hint=value_hint,
    )


def build_classification_prompt(
    files: list[dict],
    max_files: int = 50,
) -> tuple[str, str, list[FileFeatures]]:
    """
    构建发送给 LLM 的分类 prompt。
    Returns:
        (system_prompt, user_prompt, 提取的特征列表)
    """
    features = [extract_features(f) for f in files[:max_files]]

    file_lines = []
    for i, feat in enumerate(features, 1):
        file_lines.append(f"[{i}] {feat.to_prompt_line()}")

    user_prompt = USER_PROMPT_TEMPLATE.format(
        count=len(features),
        file_list="\n".join(file_lines),
    )

    return SYSTEM_PROMPT, user_prompt, features


def parse_llm_response(
    response_text: str,
    features: list[FileFeatures],
    privacy_guard: Optional[PrivacyGuard] = None,
) -> ClassifyBatchResult:
    """
    解析 LLM 返回的分类结果。

    安全检查：
    - 验证返回数据不含禁止字段
    - 验证 file_id 与输入对应
    - 过滤置信度过低的建议
    """
    result = ClassifyBatchResult(total=len(features))

    # 提取 JSON（可能被 markdown 代码块包裹）
    json_str = response_text.strip()
    # 去掉 ```json ... ``` 包裹
    json_match = re.search(r'```(?:json)?\s*\n?(.*?)\n?\s*```', json_str, re.DOTALL)
    if json_match:
        json_str = json_match.group(1).strip()

    try:
        items = json.loads(json_str)
        if not isinstance(items, list):
            items = [items]
    except json.JSONDecodeError as e:
        result.errors.append(f"JSON 解析失败: {e}")
        return result

    # 构建 file_id → features 映射
    id_to_feat = {f.file_id: f for f in features}
    # 也支持按数组索引映射
    id_to_feat.update({i + 1: f for i, f in enumerate(features)})

    for item in items:
        try:
            # 支持 "id" 或 "file_id" 字段
            fid = item.get('id') or item.get('file_id', 0)
            if isinstance(fid, str):
                fid = int(fid)

            feat = id_to_feat.get(fid)
            if not feat:
                result.errors.append(f"未知文件ID: {fid}")
                continue

            confidence = float(item.get('confidence', 0.5))

            classify = LLMClassifyResult(
                file_id=fid,
                suggested_category=str(item.get('category', '其他')),
                confidence=confidence,
                suggested_action=str(item.get('action', 'review')),
                reason=str(item.get('reason', '')),
            )
            result.results.append(classify)
            result.classified += 1

            if classify.suggested_action == 'review' or confidence < 0.6:
                result.review_needed += 1

        except (ValueError, KeyError, TypeError) as e:
            result.errors.append(f"解析条目失败: {e}")

    # 安全验证：确保返回数据不含禁止信息
    if privacy_guard:
        for r in result.results:
            output = {
                'category': r.suggested_category,
                'action': r.suggested_action,
                'reason': r.reason,
            }
            if not privacy_guard.validate_output(output):
                result.errors.append(f"安全验证失败: file_id={r.file_id}")
                r.suggested_action = 'review'
                r.confidence = 0.0

    return result


def _ext_to_category_hint(ext: str) -> str:
    """基于扩展名给出分类提示"""
    ext = ext.lower()
    if ext in _PHOTO_EXTS:
        return "可能是照片"
    elif ext in _VIDEO_EXTS:
        return "可能是视频"
    elif ext in _AUDIO_EXTS:
        return "可能是音频"
    elif ext in _DOC_EXTS:
        return "可能是文档"
    elif ext in _CODE_EXTS:
        return "可能是代码"
    elif ext in _ARCHIVE_EXTS:
        return "压缩包"
    elif ext in _INSTALLER_EXTS:
        return "安装程序"
    elif ext in _DB_EXTS:
        return "数据库/表格"
    return "未知类型"


# ─── LLM 调用层 ───

import os
import time
import urllib.request
import urllib.error


# 智谱 API 默认配置
_DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
_DEFAULT_MODEL = "glm-4-flash"  # 便宜快速，适合分类任务


class LLMClassifier:
    """
    LLM 分类器 — 调用 LLM API 完成文件分类。

    零依赖实现（urllib + json），不强制 openai 库。
    支持智谱 GLM 和任何 OpenAI 兼容 API。

    用法:
        classifier = LLMClassifier(api_key="your-key")
        result = classifier.classify(files_batch, privacy_guard)
        # 或者使用环境变量:
        # export DISKFILE_LLM_API_KEY=xxx
        # export DISKFILE_LLM_BASE_URL=https://...
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        max_retries: int = 3,
        retry_delay: float = 2.0,
        timeout: int = 30,
        batch_size: int = 50,
    ):
        self.api_key = api_key or os.environ.get(
            "DISKFILE_LLM_API_KEY",
            os.environ.get("GLM_API_KEY", ""),
        )
        self.base_url = (
            base_url
            or os.environ.get("DISKFILE_LLM_BASE_URL", _DEFAULT_BASE_URL)
        )
        self.model = model or os.environ.get(
            "DISKFILE_LLM_MODEL", _DEFAULT_MODEL
        )
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.timeout = timeout
        self.batch_size = batch_size

    @property
    def is_configured(self) -> bool:
        """是否已配置 API Key"""
        return bool(self.api_key)

    def _call_llm(self, system_prompt: str, user_prompt: str) -> str:
        """
        调用 LLM API（零依赖，urllib 实现）。

        Raises:
            RuntimeError: API 调用失败（重试耗尽）
        """
        if not self.api_key:
            raise RuntimeError(
                "未配置 LLM API Key。请设置环境变量 DISKFILE_LLM_API_KEY "
                "或 GLM_API_KEY，或在创建 LLMClassifier 时传入 api_key。"
            )

        payload = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,  # 低温度，分类任务要确定性
            "max_tokens": 4096,
        }, ensure_ascii=False).encode("utf-8")

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        last_error = None
        for attempt in range(1, self.max_retries + 1):
            try:
                req = urllib.request.Request(
                    self.base_url,
                    data=payload,
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    return body["choices"][0]["message"]["content"]

            except urllib.error.HTTPError as e:
                last_error = f"HTTP {e.code}: {e.reason}"
                if e.code in (429, 500, 502, 503):
                    # 可重试错误
                    if attempt < self.max_retries:
                        time.sleep(self.retry_delay * attempt)
                        continue
            except (urllib.error.URLError, OSError, KeyError, IndexError) as e:
                last_error = str(e)
                if attempt < self.max_retries:
                    time.sleep(self.retry_delay * attempt)
                    continue
            except Exception as e:
                raise RuntimeError(f"LLM API 调用异常: {e}") from e

        raise RuntimeError(f"LLM API 调用失败（重试 {self.max_retries} 次）: {last_error}")

    def _try_openai_fallback(self, system_prompt: str, user_prompt: str) -> Optional[str]:
        """尝试用 openai 库调用（如果已安装，速度更好）"""
        try:
            from openai import OpenAI
            client = OpenAI(api_key=self.api_key, base_url=self.base_url.rsplit("/chat/", 1)[0] if "/chat/" in self.base_url else None)
            resp = client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=4096,
            )
            return resp.choices[0].message.content
        except ImportError:
            return None
        except Exception:
            return None

    def call(self, system_prompt: str, user_prompt: str) -> str:
        """调用 LLM，优先用 openai 库，fallback 到 urllib"""
        result = self._try_openai_fallback(system_prompt, user_prompt)
        if result:
            return result
        return self._call_llm(system_prompt, user_prompt)

    def classify_batch(
        self,
        files: list[dict],
        privacy_guard: Optional[PrivacyGuard] = None,
        progress_callback: Optional[object] = None,
    ) -> ClassifyBatchResult:
        """
        端到端分类一批文件。

        自动分批（每批 batch_size 个），逐批发送给 LLM。

        Args:
            files: 文件记录列表
            privacy_guard: PrivacyGuard 实例（用于输出安全验证）
            progress_callback: 进度回调 fn(current_batch, total_batches, classified_so_far)

        Returns:
            ClassifyBatchResult
        """
        total = len(files)
        total_batches = (total + self.batch_size - 1) // self.batch_size
        overall = ClassifyBatchResult(total=total)

        for batch_idx in range(total_batches):
            start = batch_idx * self.batch_size
            batch = files[start:start + self.batch_size]
            batch_num = batch_idx + 1

            # 构建 prompt
            sys_prompt, usr_prompt, features = build_classification_prompt(batch)

            # 调用 LLM
            try:
                llm_response = self.call(sys_prompt, usr_prompt)
            except RuntimeError as e:
                overall.errors.append(f"批次 {batch_num}: {e}")
                # 跳过这批，继续下一批
                if progress_callback:
                    progress_callback(batch_num, total_batches, overall.classified)
                continue

            # 解析 + 安全验证
            batch_result = parse_llm_response(llm_response, features, privacy_guard)
            overall.results.extend(batch_result.results)
            overall.classified += batch_result.classified
            overall.review_needed += batch_result.review_needed
            overall.errors.extend(batch_result.errors)

            if progress_callback:
                progress_callback(batch_num, total_batches, overall.classified)

        return overall
