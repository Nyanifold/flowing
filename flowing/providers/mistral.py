"""``flowing.providers.mistral`` —— Mistral 官方内置 adapter。

实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/api/mistral-conversations.ts`` 与
``openai-completions.ts`` 中的 Mistral 约束：
- 默认端点 ``https://api.mistral.ai/v1``；
- 禁用 ``stream_options``（Mistral 接口拒绝该顶层字段）。

.. rubric:: 隐式上下文清洗

发送前本 adapter 会对消息列表执行以下隐式清洗，以满足 Mistral 接口约束：
1. **Tool Call ID 重写**：所有 ``tool_call_id``（涵盖 assistant ``tool_calls[].id`` 与
   后续 ``tool`` 消息的 ``tool_call_id``）统一确定性哈希为 9 位纯字母数字串；
2. **工具结果补名**：为每条 ``tool`` 消息自动回填对应 ``ToolCallBlock.name``（缺省
   回退 ``"tool"``）；
3. **Assistant 空正文归一**：将 ``content: None`` 的 assistant 消息改写为 ``content: ""``；
4. **角色交替桥接**：若 ``user`` 消息紧跟在 ``tool`` 消息之后，自动插入合成桥接消息
   ``{"role": "assistant", "content": "Acknowledged."}``。
"""

from __future__ import annotations

from typing import Any, ClassVar

from flowing.context import Context
from flowing.message import MessageKind, ToolCallBlock
from flowing.model import ModelConfig
from flowing.providers._http import normalize_tool_call_id
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.provider import register_provider


def _mistral_id(raw_id: str) -> str:
    return normalize_tool_call_id(raw_id, alphanumeric_only=True, fixed_len=9)


@register_provider
class MistralProvider(OpenAICompletionsProvider):
    """Mistral 官方端点内置 adapter（``name="mistral"``）。"""

    name: ClassVar[str] = "mistral"
    default_base_url: ClassVar[str | None] = "https://api.mistral.ai/v1"
    supports_stream_options: ClassVar[bool] = False

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        # 收集 tool_call_id -> name 映射
        name_by_id: dict[str, str] = {}
        for msg in context.messages:
            if msg.kind is MessageKind.PROVIDER:
                for b in msg.content:
                    if isinstance(b, ToolCallBlock):
                        name_by_id[b.id] = b.name

        normalized_msgs: list[dict[str, Any]] = []
        for msg in body.get("messages") or []:
            role = msg.get("role")
            if role == "assistant":
                msg = dict(msg)
                if msg.get("content") is None:
                    msg["content"] = ""
                if isinstance(msg.get("tool_calls"), list):
                    new_tcs = []
                    for tc in msg["tool_calls"]:
                        tc_copy = dict(tc)
                        if isinstance(tc_copy.get("id"), str):
                            tc_copy["id"] = _mistral_id(tc_copy["id"])
                        new_tcs.append(tc_copy)
                    msg["tool_calls"] = new_tcs
            elif role == "tool":
                raw_id = str(msg.get("tool_call_id") or "")
                msg = {
                    **msg,
                    "tool_call_id": _mistral_id(raw_id),
                    "name": name_by_id.get(raw_id, "tool"),
                }
            elif role == "user" and normalized_msgs and normalized_msgs[-1].get("role") == "tool":
                # Mistral 要求 tool 消息与后续 user 消息之间存在 assistant 桥接
                normalized_msgs.append({"role": "assistant", "content": "Acknowledged."})
            normalized_msgs.append(msg)
        body["messages"] = normalized_msgs
        return body
