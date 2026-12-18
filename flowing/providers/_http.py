"""``flowing.providers._http`` —— Provider 共享 HTTP、错误归类与 ID 规范化工具。

本模块为各线协议基类提供统一的内部辅助函数：
- ``parse_retry_after``：兼容浮点秒数与 RFC 7231 HTTP-date 的 Retry-After 解析。
- ``normalize_tool_call_id``：跨协议 tool_call_id 清洗与确定性截断哈希。
- ``extract_error_message``：提取厂商错误消息并附带 OpenRouter ``metadata.raw``。
- ``is_context_length_error`` / ``is_quota_exhausted_error``：跨厂商统一判定。
- ``resolve_timeout``：读取条目配置的请求超时时间。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import re
from typing import Any, AsyncIterator, Callable

import httpx

DEFAULT_TIMEOUT_SECONDS: float = 120.0
DEFAULT_STREAM_IDLE_TIMEOUT: float = 300.0

_CONTEXT_LENGTH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"context[_\s-]*length", re.I),
    re.compile(r"too\s+many\s+tokens", re.I),
    re.compile(r"prompt\s+is\s+too\s+long", re.I),
    re.compile(r"input\s+is\s+too\s+long", re.I),
    re.compile(r"maximum\s+context\s+length\s+is\s+\d+\s+tokens", re.I),
    re.compile(r"exceeds\s+the\s+maximum\s+allowed\s+input\s+length", re.I),
    re.compile(r"exceeds\s+the\s+maximum\s+number\s+of\s+tokens", re.I),
    re.compile(r"exceeds?\s+.*context\s+window", re.I),
    re.compile(r"max_tokens.*exceed", re.I),
    re.compile(r"token\s+limit\s+exceeded", re.I),
)

_QUOTA_EXHAUSTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"insufficient[_\s-]*quota", re.I),
    re.compile(r"exceeded[_\s-]*current[_\s-]*quota", re.I),
    re.compile(r"quota[_\s-]*exceeded", re.I),
    re.compile(r"credit\s+balance\s+is\s+too\s+low", re.I),
    re.compile(r"insufficient\s+credits?", re.I),
    re.compile(r"billing[_\s-]*hard[_\s-]*limit", re.I),
    re.compile(r"out\s+of\s+credits?", re.I),
)

_CONTENT_POLICY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"content[_\s-]*policy", re.I),
    re.compile(r"content[_\s-]*filter", re.I),
    re.compile(r"safety", re.I),
    re.compile(r"moderation", re.I),
)


def parse_retry_after(value: str | int | float | None) -> float | None:
    """解析 HTTP ``Retry-After`` 头（支持秒数与 HTTP-date），非法值返回 ``None``。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta)


def extract_error_message(body: Any, fallback: str = "") -> str:
    """从错误响应体中提取可读消息，并补充 OpenRouter ``error.metadata.raw``。"""
    if not isinstance(body, dict):
        return fallback
    err = body.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or fallback)
        meta = err.get("metadata")
        if isinstance(meta, dict):
            raw_meta = meta.get("raw")
            if isinstance(raw_meta, str) and raw_meta.strip() and raw_meta not in msg:
                msg = f"{msg} ({raw_meta.strip()})" if msg else raw_meta.strip()
        return msg
    if isinstance(err, str) and err:
        return err
    msg = body.get("message")
    if isinstance(msg, str) and msg:
        return msg
    return fallback


def is_context_length_error(message: str) -> bool:
    """判断错误文本是否表示上下文窗口 / token 长度超限。"""
    if not message:
        return False
    return any(p.search(message) for p in _CONTEXT_LENGTH_PATTERNS)


def is_content_policy_error(message: str) -> bool:
    """判断错误文本是否表示内容安全 / 审核拦截。"""
    if not message:
        return False
    return any(p.search(message) for p in _CONTENT_POLICY_PATTERNS)


_BILLING_MESSAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"credit\s+balance\s+is\s+too\s+low", re.I),
    re.compile(r"insufficient\s+credits?", re.I),
    re.compile(r"billing[_\s-]*hard[_\s-]*limit", re.I),
    re.compile(r"out\s+of\s+credits?", re.I),
    re.compile(r"insufficient_quota", re.I),
)


def is_quota_exhausted_error(status: int, body: Any, message: str) -> bool:
    """判断是否属于不可重试的额度 / 余额耗尽错误（如 HTTP 402、结构化配额码或余额不足文案）。"""
    if status == 402:
        return True
    # 检查嵌套错误码（支持最多 3 层，兼容 Kimi exceeded_current_quota_error 等）
    cur = body
    for _ in range(3):
        if not isinstance(cur, dict):
            break
        code = str(cur.get("code") or cur.get("type") or "")
        if code and any(p.search(code) for p in _QUOTA_EXHAUSTED_PATTERNS):
            return True
        cur = cur.get("error")
    # 明确余额/计费硬限制文案（不拦截普通 429 "quota exceeded" 以保持既有契约）
    return bool(message and any(p.search(message) for p in _BILLING_MESSAGE_PATTERNS))


def normalize_tool_call_id(
    raw_id: str,
    *,
    max_len: int = 40,
    alphanumeric_only: bool = False,
    fixed_len: int | None = None,
) -> str:
    """跨协议规范化 ``tool_call_id``，保留确定性唯一性。

    - 默认清洗为 ``[a-zA-Z0-9_-]`` 且长度不超过 ``max_len``（参考 pi-ai 对
      OpenAI Responses ``{call_id}|{item_id}`` 的清洗规则）。
    - 当 ``alphanumeric_only=True`` 且 ``fixed_len=9`` 时，生成 Mistral 要求的
      9 位纯字母数字 ID。
    """
    if fixed_len is not None and alphanumeric_only:
        if len(raw_id) == fixed_len and raw_id.isalnum() and raw_id.isascii():
            return raw_id
        digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()
        # base36-like pure alphanumeric of exact length
        chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        num = int(digest[:16], 16)
        out = []
        for _ in range(fixed_len):
            out.append(chars[num % len(chars)])
            num //= len(chars)
        return "".join(out)

    allowed = re.compile(r"[^a-zA-Z0-9]" if alphanumeric_only else r"[^a-zA-Z0-9_-]")
    # 处理 OpenAI Responses 管线 ID: "{call_id}|{item_id}"
    has_pipe = "|" in raw_id
    base_part = raw_id.split("|", 1)[0] if has_pipe else raw_id
    cleaned = allowed.sub("" if alphanumeric_only else "_", base_part)
    if not has_pipe and cleaned == raw_id and 0 < len(cleaned) <= max_len:
        return cleaned

    suffix = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]
    sep = "" if alphanumeric_only else "_"
    keep = max(1, max_len - len(sep) - len(suffix))
    prefix = cleaned[:keep] if cleaned else "call"
    return f"{prefix}{sep}{suffix}"


def merge_config_headers(headers: dict[str, str], config: Any) -> dict[str, str]:
    """合并 ``providers.yaml`` 中条目级自定义 ``headers``（值为 ``None`` 时抑制同名默认头）。"""
    custom = config.get("headers") if hasattr(config, "get") else None
    if not isinstance(custom, dict):
        return headers
    for k, v in custom.items():
        key = str(k)
        if v is None:
            for existing in [ek for ek in headers if ek.lower() == key.lower()]:
                headers.pop(existing, None)
        else:
            headers[key] = str(v)
    return headers


def _strip_trailing_commas_outside_strings(s: str) -> str:
    """仅移除 JSON 字符串字面量之外的尾随逗号（不破坏字符串内部的 ``,}`` / ``,]``）。"""
    out: list[str] = []
    in_str = False
    esc = False
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j == n or s[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_streaming_tool_args(raw: str) -> dict:
    """流式累积的工具参数 JSON → dict（栈式补闭合、剥尾随逗号，失败回退 ``{}``）。

    用于流式模式下工具调用参数被截断时的尽力修复：
    - 先尝试严格 ``json.loads``；
    - 失败时使用栈记录未闭合的 ``{`` / ``[`` 以及未闭合的字符串字面量，
      剥离非法控制字符与字符串字面量之外的尾随逗号，按 LIFO 顺序补全 ``}`` / ``]``。
    """
    s = raw.strip()
    if not s:
        return {}
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass

    # 剥离非法控制字符（保留 \t\n\r）
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in cleaned:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]" and stack and stack[-1] == ch:
            stack.pop()

    repaired = cleaned
    if in_str:
        if esc:
            repaired = repaired[:-1]
        repaired += '"'
    repaired = _strip_trailing_commas_outside_strings(repaired)
    if stack:
        repaired += "".join(reversed(stack))
    repaired = _strip_trailing_commas_outside_strings(repaired)

    try:
        parsed = json.loads(repaired)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


@asynccontextmanager
async def open_stream_with_oauth_retry(
    provider: Any,
    build_call: Callable[[Any], tuple[str, dict[str, str], dict[str, Any]]],
    timeout: httpx.Timeout,
) -> AsyncIterator[httpx.Response]:
    """打开流式 POST 响应；OAuth 条目首次遇 HTTP 401 时触发单次强制刷新重试。"""
    async with httpx.AsyncClient(timeout=timeout) as client:
        auth = await provider.resolve_auth()
        url, headers, req_kwargs = build_call(auth)
        async with client.stream("POST", url, headers=headers, **req_kwargs) as resp:
            if resp.status_code == 401 and provider._is_oauth_entry():
                await resp.aread()
            else:
                yield resp
                return
        auth = await provider.resolve_auth(force_refresh=True)
        url, headers, req_kwargs = build_call(auth)
        async with client.stream("POST", url, headers=headers, **req_kwargs) as resp:
            yield resp


def resolve_timeout(config: Any, default: float = DEFAULT_TIMEOUT_SECONDS) -> httpx.Timeout:
    """根据 ProviderConfig 构造 ``httpx.Timeout``（支持 ``timeout`` 配置项）。"""
    raw = config.get("timeout") if hasattr(config, "get") else None
    if isinstance(raw, (int, float)) and raw > 0:
        return httpx.Timeout(float(raw))
    return httpx.Timeout(default)
