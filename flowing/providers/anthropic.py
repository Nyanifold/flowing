"""``flowing.providers.anthropic`` —— Anthropic 官方端点内置 adapter。

.. rubric:: 功能介绍

本模块承载 Anthropic 官方 API 的实现 :class:`AnthropicProvider`，import
期经 :func:`register_provider` 进程级注册（``name="anthropic"``）。
家族叙述见 :mod:`flowing.providers.anthropic_messages`。

支持 API Key 与 Claude Pro/Max OAuth（``sk-ant-oat``）两种认证形态，
实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/api/anthropic-messages.ts``：
- 切换为 ``Authorization: Bearer <token>``（清空 ``x-api-key``）；
- 附 ``user-agent: claude-cli/2.1.322``、``x-app: cli``、
  ``anthropic-dangerous-direct-browser-access: true`` 与
  ``anthropic-beta: claude-code-20250219,oauth-2025-04-20``。

.. rubric:: 隐式上下文清洗

仅在 Claude Pro/Max OAuth 模式下触发以下隐式上下文改写（API Key 模式不触发）：
1. **系统提示注入**：在 ``system`` 首部自动插入 Claude Code 身份声明
   ``"You are Claude Code, Anthropic's official CLI for Claude."``；
2. **工具名双向映射**：出站将常见小写工具名（如 ``read``/``write``/``edit``/``bash`` 等）
   大小写无关映射为 Claude Code 2.x 规范名（``Read``/``Write``/``Edit``/``Bash``），
   入站 ``tool_use`` 时自动还原为调用方原始工具名。
"""

from __future__ import annotations

from typing import Any, ClassVar

from flowing.context import Context
from flowing.message import ToolCallBlock
from flowing.model import ModelConfig
from flowing.providers._http import merge_config_headers
from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.provider import register_provider

CLAUDE_CODE_VERSION = "2.1.322"
CLAUDE_CODE_SYSTEM_PROMPT = "You are Claude Code, Anthropic's official CLI for Claude."
CLAUDE_CODE_OAUTH_BETAS = ("claude-code-20250219", "oauth-2025-04-20")

# 对应 pi-ai packages/ai/src/api/anthropic-messages.ts claudeCodeTools
_CLAUDE_CODE_TOOLS: tuple[str, ...] = (
    "Read",
    "Write",
    "Edit",
    "Bash",
    "Grep",
    "Glob",
    "AskUserQuestion",
    "EnterPlanMode",
    "ExitPlanMode",
    "KillShell",
    "NotebookEdit",
    "Skill",
    "Task",
    "TaskOutput",
    "TodoWrite",
    "WebFetch",
    "WebSearch",
)
_CLAUDE_CODE_TOOL_LOOKUP: dict[str, str] = {t.lower(): t for t in _CLAUDE_CODE_TOOLS}


def is_claude_oauth_token(token: str | None) -> bool:
    """判断凭证是否为 Anthropic Claude Pro/Max OAuth 令牌（含 ``sk-ant-oat``）。"""
    return bool(token and "sk-ant-oat" in token)


def to_claude_code_name(name: str) -> str:
    """将常见小写工具名映射为 Claude Code 2.x 规范大小写。"""
    return _CLAUDE_CODE_TOOL_LOOKUP.get(name.lower(), name)


def from_claude_code_name(name: str, original_names: dict[str, str]) -> str:
    """将响应中的 Claude Code 规范工具名还原为调用方原始工具名。"""
    return original_names.get(name.lower(), name)


@register_provider
class AnthropicProvider(AnthropicMessagesProvider):
    """Anthropic 官方端点内置 adapter（``name="anthropic"``）。"""

    name: ClassVar[str] = "anthropic"
    oauth_flow_id: ClassVar[str] = "anthropic"
    default_base_url: ClassVar[str | None] = "https://api.anthropic.com"

    def __init__(self, config) -> None:
        super().__init__(config)
        self._last_tool_name_reverse: dict[str, str] = {}

    def _is_oauth_configured(self, api_key: str | None = None) -> bool:
        auth_cfg = self.config.get("auth")
        if isinstance(auth_cfg, dict) and auth_cfg.get("type") == "oauth":
            return True
        return is_claude_oauth_token(api_key if api_key is not None else self.get_credential())

    def _build_headers(self, auth: Any, *, stream: bool = False) -> dict[str, str]:
        if is_claude_oauth_token(auth.api_key) or self._is_oauth_configured(auth.api_key):
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "anthropic-version": self.anthropic_version,
                "user-agent": f"claude-cli/{CLAUDE_CODE_VERSION}",
                "x-app": "cli",
                "anthropic-dangerous-direct-browser-access": "true",
            }
            if stream:
                headers["Accept"] = "text/event-stream"
            if auth.api_key:
                headers["Authorization"] = f"Bearer {auth.api_key}"
            headers.update(auth.headers)
            extra = self._additional_headers()
            headers.update(extra)
            # 大小写无关合并 anthropic-beta，避免重复头
            existing_betas: list[str] = []
            for k in list(headers.keys()):
                if k.lower() == "anthropic-beta":
                    for b in str(headers.pop(k)).split(","):
                        b = b.strip()
                        if b and b not in existing_betas:
                            existing_betas.append(b)
            for beta in CLAUDE_CODE_OAUTH_BETAS:
                if beta not in existing_betas:
                    existing_betas.append(beta)
            headers["anthropic-beta"] = ",".join(existing_betas)
            return merge_config_headers(headers, self.config)
        return super()._build_headers(auth, stream=stream)

    def _map_outbound_tool_name(self, name: str) -> str:
        if not self._is_oauth_configured():
            return name
        return to_claude_code_name(name)

    def _build_tool_name_reverse_map(self, context: Context) -> dict[str, str]:
        """基于当次请求 Context 构造无状态工具名还原表（跨 Task 流式消费安全）。"""
        if not self._is_oauth_configured():
            return {}
        rev: dict[str, str] = {}
        for d in context.tools:
            mapped = to_claude_code_name(d.name)
            rev[mapped.lower()] = d.name
        for msg in context.messages:
            for block in msg.content:
                if isinstance(block, ToolCallBlock):
                    mapped = to_claude_code_name(block.name)
                    rev.setdefault(mapped.lower(), block.name)
        return rev

    def _map_inbound_tool_name(
        self, name: str, reverse_map: dict[str, str] | None = None
    ) -> str:
        if not self._is_oauth_configured():
            return name
        table = reverse_map if reverse_map is not None else self._last_tool_name_reverse
        if not table:
            return name
        return from_claude_code_name(name, table)

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        oauth_on = self._is_oauth_configured()
        if oauth_on:
            self._last_tool_name_reverse = self._build_tool_name_reverse_map(context)
        body = super()._build_request(context, model)
        if oauth_on:
            system_blocks = list(body.get("system") or [])
            if not system_blocks or system_blocks[0].get("text") != CLAUDE_CODE_SYSTEM_PROMPT:
                system_blocks.insert(0, {"type": "text", "text": CLAUDE_CODE_SYSTEM_PROMPT})
            body["system"] = system_blocks
        return body
