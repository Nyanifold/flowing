"""``flowing.interfaces.serve`` —— HTTP API 服务子命令（``serve``，纯 API 无前端）。

参数分层、退出码与信号处理的总约定见 ``flowing.interfaces`` 包 docstring。
"""

import asyncio
import dataclasses
import json
import logging
import sys
from collections import OrderedDict
from datetime import datetime
from uuid import uuid4

from aiohttp import web

from flowing.agent import Agent, TurnContext, TurnResult, build_turn_result
from flowing.errors import AgentTypeNotFoundError
from flowing.interfaces._http_security import (
    build_security_middlewares,
    is_wildcard_host,
    resolve_auth_token,
)
from flowing.interfaces.controls import available_model_tags, command_specs, slash_lines
from flowing.interfaces.repl_debug import _eval_agent, _eval_runtime
from flowing.message import Message, TextBlock, to_record
from flowing.providers import ProviderDelta
from flowing.runtime import Runtime, launch

from flowing.interfaces import (
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    _default_agent_type,
    _list_agent_records,
)


def _install_signal_handlers(runtime) -> None:
    """安装 SIGINT / SIGTERM → ``runtime.shutdown()`` 的优雅关闭桥
    （serve 子命令本地件，不属稳定契约）。非主线程 / 不支持信号的
    平台为 no-op。"""
    import asyncio
    import signal

    def _handler(signum: int, frame: object) -> None:
        # 信号处理器跑在主线程、事件循环阻塞在 select 时 ensure_future 不会
        # 唤醒循环（PEP 475 自动重试 select）→ call_soon_threadsafe 经
        # self-pipe 显式唤醒
        loop = asyncio.get_running_loop()
        loop.call_soon_threadsafe(asyncio.ensure_future, runtime.shutdown())

    try:
        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError, RuntimeError):
        pass


SERVE_ENDPOINTS: tuple[str, ...] = (
    "POST /agents/<agent-id>/message",
    "GET /agents",
    "POST /agents",
    "GET /agents/<agent-id>/messages",
    "GET /agents/<agent-id>/stream",
    "POST /agents/<agent-id>/cancel",
    "POST /agents/<agent-id>/abort",
    "POST /agents/<agent-id>/pause",
    "POST /agents/<agent-id>/resume",
    "POST /agents/<agent-id>/rewind",
    "GET /agents/<agent-id>/model",
    "PATCH /agents/<agent-id>/model",
    "GET /agents/<agent-id>/models",
    "GET /agents/<agent-id>/status",
    "GET /agents/<agent-id>/tasks",
    "POST /agents/<agent-id>/tasks/<task-id>/cancel",
    "GET /agents/<agent-id>/export",
    "GET /agents/<agent-id>/tree",
    "POST /agents/<agent-id>/command",
    "GET /agents/<agent-id>/debug",
    "PATCH /agents/<agent-id>/debug",
    "POST /agents/<agent-id>/debug/eval",
    "PATCH /agents/<agent-id>",
    "GET /commands",
    "GET /help",
    "GET /snapshot",
    "GET /healthz",
)
"""默认 serve 暴露的 HTTP 端点封闭集（共 :data:`SERVE_ENDPOINTS` 所列条数）：
serve 是纯 API 的冷启动
观察窗口，固定端点集保证行为可预测，不接受开放注册任意 endpoint；
集合之外的任何路径返回 ``404``。

风格约定：REST 集合资源式，集合一律复数 ``/agents``——集合
（``GET /agents`` 列出 / ``POST /agents`` 创建，id 由服务端分配故创建
走 POST 集合）+ 成员（``/agents/<id>/...`` 子资源动作）。

端点语义：

- ``POST /agents/<agent-id>/message``：向指定 Agent 投递一条 USER
  消息并等待回合结果（见 :func:`cmd_serve` 的端点契约）。
- ``GET /agents``：列出池名录全部 Agent（含休眠记录；每项
  ``agent_id`` + 最后一次回复前缀 + 最后修改时间；数据源与懒读规则
  同 REPL ``/agents``）。
- ``POST /agents``：创建根 Agent（body ``{"agent_type"?: str,
  "args"?: dict}``，缺省类型 = 项目默认主 Agent，同 REPL 未绑定态
  发消息的隐式创建）。
- ``GET /agents/<agent-id>/messages``：当前 head 上溯链的消息视图
  （渲染对话用；休眠 id 经 ``get_agent`` 现场恢复后读）。
- ``GET /agents/<agent-id>/stream``：SSE 长连接（生成过程流式推送，
  事件序列见 :func:`cmd_serve` 的端点契约）。
- ``POST /agents/<agent-id>/cancel``：协作式取消当前回合
  （``agent.cancel()``）；无活跃回合幂等。
- ``GET /snapshot``：返回 ``runtime.snapshot()`` 的 JSON 序列化，
  只读、无副作用。
- ``GET /healthz``：健康检查，返回 ``{"status": "ok"}``；只表示
  HTTP 进程与 Runtime 存活，不做深度检查。

根选取无状态：API 层没有“默认主 Agent”或“当前选中”概念——一切
目标选择由客户端基于 ``GET /agents`` / ``GET /snapshot`` 自行完成，
“切换 Agent”是纯客户端动作（改自己请求里的 id），无服务端对应
端点。

.. seealso:: :func:`cmd_serve`、:data:`WEB_EXTRA_ENDPOINTS`
"""


_SERVE_HOOK_POINTS = ("on_provider_delta", "on_turn_append", "after_turn", "after_destroy")
"""SSE 连接订阅的钩子点集合（断开 / destroy 时按 owner 整组摘除）。"""

_SSE_HEARTBEAT_INTERVAL = 1.0
"""SSE 心跳间隔（秒）：无事件时写注释行保活并检测客户端断线。"""


_IDEMPOTENCY_MAX_PER_AGENT = 256
_DEBUG_REPR_LIMIT = 400
_DEBUG_PROTECTED_ATTRS = frozenset({
    "node_id", "runtime", "hooks",
    "_messages", "_state_bag", "_state_bags", "_core_state", "_tree_store",
    "_parent_id", "_tool_entries", "_subagent_entries",
})
_logger = logging.getLogger("flowing.serve")


def _debug_serialize(value: object, *, _depth: int = 0) -> tuple[object, bool, str, str]:
    """将任意 Python 对象安全投影为调试面板可展示的 ``(value, json_editable, raw_type, repr)``。"""
    raw_type = type(value).__name__
    if value is None or isinstance(value, (bool, int, float, str)):
        r = repr(value)
        if len(r) > _DEBUG_REPR_LIMIT:
            r = r[:_DEBUG_REPR_LIMIT] + "…"
        return value, True, raw_type, r
    if _depth < 3 and isinstance(value, list) and len(value) <= 200:
        items = []
        all_ok = True
        for item in value:
            sv, ok, _, _ = _debug_serialize(item, _depth=_depth + 1)
            items.append(sv)
            if not ok:
                all_ok = False
        r = repr(value)
        if len(r) > _DEBUG_REPR_LIMIT:
            r = r[:_DEBUG_REPR_LIMIT] + "…"
        return items, all_ok, raw_type, r
    if _depth < 3 and isinstance(value, dict) and len(value) <= 200:
        out: dict[str, object] = {}
        all_ok = True
        for k, v in value.items():
            if not isinstance(k, (str, int, float, bool)) and k is not None:
                all_ok = False
                ks = str(k)
            else:
                ks = str(k)
                if not isinstance(k, str):
                    all_ok = False
            sv, ok, _, _ = _debug_serialize(v, _depth=_depth + 1)
            out[ks] = sv
            if not ok:
                all_ok = False
        r = repr(value)
        if len(r) > _DEBUG_REPR_LIMIT:
            r = r[:_DEBUG_REPR_LIMIT] + "…"
        return out, all_ok, raw_type, r
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            d = dataclasses.asdict(value)
            r = repr(value)
            if len(r) > _DEBUG_REPR_LIMIT:
                r = r[:_DEBUG_REPR_LIMIT] + "…"
            return json.loads(json.dumps(d, ensure_ascii=False, default=str)), False, raw_type, r
        except Exception:
            pass
    try:
        r = repr(value)
    except Exception as exc:
        r = f"<repr failed: {exc}>"
    if len(r) > _DEBUG_REPR_LIMIT:
        r = r[:_DEBUG_REPR_LIMIT] + "…"
    return r, False, raw_type, r


def _inspect_agent_debug(
    agent: Agent,
    *,
    include_private: bool = False,
    watch_exprs: list[str] | None = None,
) -> dict:
    """采集 Agent 的 state / state_bags / attributes / properties / watches 调试视图。"""
    state_bag = agent.__dict__.get("_state_bag")
    default_state: dict[str, object] = {}
    if state_bag is not None:
        persisted = object.__getattribute__(state_bag, "_persisted") if hasattr(state_bag, "_persisted") else {}
        for k, v in dict(persisted).items():
            default_state[str(k)] = v

    named_bags: dict[str, dict[str, object]] = {}
    raw_bags = agent.__dict__.get("_state_bags")
    if isinstance(raw_bags, dict):
        for bag_name, bag_view in raw_bags.items():
            if bag_view is state_bag:
                continue
            try:
                b_persisted = object.__getattribute__(bag_view, "_persisted")
                named_bags[str(bag_name)] = dict(b_persisted)
            except Exception:
                named_bags[str(bag_name)] = {}

    attributes: list[dict[str, object]] = []
    seen: set[str] = set()

    # 1. @property 描述符（含只读属性与可写属性）
    for cls in type(agent).__mro__:
        if cls is object:
            break
        for name, descriptor in cls.__dict__.items():
            if name in seen or not isinstance(descriptor, property):
                continue
            is_priv = name.startswith("_")
            if is_priv and not include_private:
                continue
            seen.add(name)
            try:
                val = getattr(agent, name)
            except Exception as exc:
                attributes.append({
                    "name": name,
                    "origin": "property",
                    "value": f"<error: {exc}>",
                    "raw_type": "error",
                    "repr": f"<error: {exc}>",
                    "editable": False,
                    "json_editable": False,
                    "is_private": is_priv,
                    "deletable": False,
                })
                continue
            sv, json_ok, raw_type, r = _debug_serialize(val)
            editable = (descriptor.fset is not None and name not in _DEBUG_PROTECTED_ATTRS) or name == "paused"
            if name == "paused":
                json_ok = True
            attributes.append({
                "name": name,
                "origin": "property",
                "value": sv,
                "raw_type": raw_type,
                "repr": r,
                "editable": editable and json_ok,
                "json_editable": json_ok,
                "is_private": is_priv,
                "deletable": False,
            })

    # 2. 实例 __dict__ 属性
    for name, val in sorted(agent.__dict__.items()):
        if name in seen:
            continue
        is_priv = name.startswith("_")
        if is_priv and not include_private:
            continue
        seen.add(name)
        if name in ("_messages", "_state_bag", "_state_bags", "_core_state"):
            summary = (
                f"<{type(val).__name__} len={len(val)}>"
                if hasattr(val, "__len__")
                else f"<{type(val).__name__}>"
            )
            attributes.append({
                "name": name,
                "origin": "instance",
                "value": summary,
                "raw_type": type(val).__name__,
                "repr": summary,
                "editable": False,
                "json_editable": False,
                "is_private": is_priv,
                "deletable": False,
            })
            continue
        sv, json_ok, raw_type, r = _debug_serialize(val)
        protected = name in _DEBUG_PROTECTED_ATTRS or (name.startswith("__") and name.endswith("__"))
        attributes.append({
            "name": name,
            "origin": "instance",
            "value": sv,
            "raw_type": raw_type,
            "repr": r,
            "editable": (not protected) and json_ok,
            "json_editable": json_ok,
            "is_private": is_priv,
            "deletable": (not protected) and (not is_priv),
        })

    # 3. _extra 扩展域
    extra = agent.__dict__.get("_extra")
    if isinstance(extra, dict):
        for name, val in sorted(extra.items()):
            if name in seen:
                continue
            sv, json_ok, raw_type, r = _debug_serialize(val)
            attributes.append({
                "name": str(name),
                "origin": "extra",
                "value": sv,
                "raw_type": raw_type,
                "repr": r,
                "editable": json_ok,
                "json_editable": json_ok,
                "is_private": False,
                "deletable": True,
            })

    # 4. 可选 watch 表达式实时求值
    watches: list[dict[str, object]] = []
    for expr in watch_exprs or []:
        e = expr.strip()
        if not e:
            continue
        ok, res = _eval_agent(agent, e)
        if ok:
            sv, _, raw_type, r = _debug_serialize(res)
            watches.append({"expr": e, "ok": True, "value": sv, "raw_type": raw_type, "repr": r})
        else:
            watches.append({"expr": e, "ok": False, "error": str(res)})

    return {
        "meta": {
            "agent_id": agent.node_id,
            "agent_type": agent.runtime._agent_pool.get(agent.node_id, {}).get("agent_type"),
            "head": agent.current_head_id,
            "busy": agent.current_turn is not None,
            "paused": bool(agent.paused),
            "message_count": len(agent._messages),
            "task_count": len(agent.get_background_tasks()),
            "model_tag": getattr(agent, "model_tag", None),
            "state_bag_names": list(named_bags.keys()),
        },
        "state": default_state,
        "state_bags": named_bags,
        "attributes": attributes,
        "watches": watches,
    }


def _context_usage_dict(agent: Agent) -> dict | None:
    """安全读取 Agent 上下文占用估计（含 ``usage_ratio``）。"""
    try:
        est = agent.estimate_context_tokens()
        d = dataclasses.asdict(est)
        d["usage_ratio"] = (
            d["tokens"] / d["context_window"]
            if d.get("context_window") else None
        )
        return d
    except Exception:
        return None


def _message_chain(agent: Agent, *, head_id: str | None = None) -> list[Message]:
    """按时间正序（根 → head）返回指定 head 的消息祖先链。"""
    chain: list[Message] = []
    mid = agent.current_head_id if head_id is None else head_id
    while mid is not None:
        msg = agent._messages.get(mid)
        if msg is None:
            break   # 孤儿链断点：到断点即终止（与 _assemble_context 同口径）
        chain.append(msg)
        mid = msg.parent_id
    chain.reverse()
    return chain


def _json(data: object, status: int = 200, *, headers: dict[str, str] | None = None) -> web.Response:
    """JSON 响应的统一出口（中文不转义；datetime 等非原生类型经 str 兜底）。"""
    return web.Response(
        text=json.dumps(data, ensure_ascii=False, default=str),
        status=status,
        content_type="application/json",
        headers=headers,
    )


def _error(status: int, message: str, *, code: str | None = None) -> web.Response:
    """错误响应的统一出口（body 一律 ``{"error": ...}``，机器可读码走 ``X-Error-Code``）。"""
    headers = {"X-Error-Code": code} if code else None
    return _json({"error": message}, status=status, headers=headers)


@web.middleware
async def _error_middleware(request: web.Request, handler) -> web.Response:
    """未捕获异常一律映射 ``500 {"error": ...}`` （含 ``before_cancel``
    的 ``Intercepted`` 等直挂 ``Exception`` 的信号类），不散落 HTML
    错误页。``web.HTTPException`` 原样上抛（由 aiohttp 处理）。"""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as exc:
        return _error(500, f"{type(exc).__name__}: {exc}", code="internal_error")


async def _resolve_agent(runtime: Runtime, agent_id: str) -> Agent | web.Response:
    """带 id 端点的统一目标解析（内部 API，不属稳定契约）。

    纯 ghost（不在活体表也不在池名录）→ ``404``；休眠记录经
    ``get_agent`` 现场恢复，恢复管线抛异常 → ``500`` （含错误摘要）；
    活体表中非 Agent 节点（Workflow 等）按 ghost 同律 ``404``。

    成功返回 :class:`Agent` 实例；失败返回就绪的错误
    :class:`web.Response` （调用方 ``isinstance`` 判别后直接返回）。
    """
    if agent_id not in runtime._nodes and agent_id not in runtime._agent_pool:
        return _error(404, "unknown agent", code="unknown_agent")
    try:
        node = await runtime.get_agent(agent_id)   # 休眠记录现场恢复
    except Exception as exc:
        # 有记录但 recover 抛异常（session 目录损坏等）：500 + 错误摘要
        return _error(500, f"recover failed: {exc}", code="recover_failed")
    if not isinstance(node, Agent):
        return _error(404, "unknown agent", code="unknown_agent")
    return node


def _build_app(
    runtime: Runtime,
    extra_routes: tuple[tuple[str, str, object], ...] = (),
    *,
    bind_host: str | None = "127.0.0.1",
    auth_token: str | None = None,
) -> web.Application:
    """serve / web 共享的 HTTP 骨架（内部 API，不属稳定契约）。

    端点注册表 ``routes`` 的键与 :data:`SERVE_ENDPOINTS` 一一对应
    （构造期断言，封闭集由此可机械化检验）；``extra_routes`` 是 web 的
    增量端点（``GET /`` / ``GET /assets/{name}``），serve 侧恒为空。
    ``(method, aiohttp 路径模板, handler)`` 三元组逐条注册。
    """
    # 每 Agent 幂等表：request_id → (text, response_payload, status_code)
    idempotency: dict[str, OrderedDict[str, tuple[str, dict, int]]] = {}
    background_tasks: set[asyncio.Task] = set()

    def _remember_request(agent_id: str, req_id: str, text: str, payload: dict, status: int) -> None:
        cache = idempotency.setdefault(agent_id, OrderedDict())
        cache[req_id] = (text, payload, status)
        cache.move_to_end(req_id)
        while len(cache) > _IDEMPOTENCY_MAX_PER_AGENT:
            cache.popitem(last=False)

    async def _post_message(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object", code="invalid_json")
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            return _error(
                400,
                "request body is missing a text field or text is not a string",
                code="invalid_text",
            )
        text: str = body["text"]
        req_id = body.get("request_id")
        if req_id is not None and (not isinstance(req_id, str) or not req_id.strip()):
            return _error(400, "request_id must be a non-empty string", code="invalid_request_id")
        agent_id = request.match_info["agent_id"]
        agent = await _resolve_agent(runtime, agent_id)
        if isinstance(agent, web.Response):
            return agent

        if req_id:
            cached = idempotency.get(agent_id, {}).get(req_id)
            if cached is not None:
                prev_text, prev_payload, prev_status = cached
                if prev_text != text:
                    return _error(
                        409,
                        "request_id already used with a different message text",
                        code="request_id_conflict",
                    )
                return _json(prev_payload, status=prev_status)

        wait_param = request.query.get("wait")
        wait = body.get("wait", True) if wait_param is None else wait_param.lower() not in ("0", "false", "no")

        if not wait:
            async def _run_turn() -> None:
                try:
                    await agent.query(text)
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    _logger.warning("background query failed for %s: %s", agent_id, exc)

            task = asyncio.create_task(_run_turn())
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)
            payload = {"status": "accepted"}
            if req_id:
                payload["request_id"] = req_id
                _remember_request(agent_id, req_id, text, payload, 202)
            return _json(payload, status=202)

        result: TurnResult = await agent.query(text)   # 等待回合结果
        # message_id = 本回合首条挂树消息（query 驱动的回合即该 USER 消息）；
        # 空 turn（挂树前被阻断）无消息可指，退化为空串
        message_id = result.turn.message_ids[0] if result.turn.message_ids else ""
        payload = {"message_id": message_id, "final_text": result.final_text}
        if req_id:
            _remember_request(agent_id, req_id, text, payload, 200)
        return _json(payload)

    async def _list_agents(request: web.Request) -> web.Response:
        active_filter = request.query.get("active")
        want_active: bool | None = None
        if active_filter is not None:
            low = active_filter.lower()
            if low in ("true", "1"):
                want_active = True
            elif low in ("false", "0"):
                want_active = False
            else:
                return _error(400, "active query must be true or false", code="invalid_query")
        # 名录懒读共享辅助（与 repl /agents 同口径）；mtime 转 ISO 字符串输出
        items = []
        for rec in _list_agent_records(runtime):
            if want_active is not None and bool(rec["active"]) is not want_active:
                continue
            pool_meta = runtime._agent_pool.get(rec["agent_id"], {})
            items.append({
                "agent_id": rec["agent_id"],
                "agent_type": rec["agent_type"],
                "parent_agent_id": rec["parent_agent_id"],
                "name": pool_meta.get("name"),
                "created_at": rec["created_at"],
                "active": rec["active"],
                "last_reply": rec["last_reply"],
                "modified_at": (
                    datetime.fromtimestamp(rec["mtime"]).isoformat()
                    if rec["mtime"] is not None else None
                ),
            })
        return _json(items)

    async def _create_agent(request: web.Request) -> web.Response:
        if request.can_read_body and (await request.text()).strip():
            try:
                body = await request.json()
            except json.JSONDecodeError:
                return _error(400, "request body must be a JSON object")
        else:
            body = {}   # 空 body 合法：缺省类型 = 项目默认主 Agent
        if not isinstance(body, dict):
            return _error(400, "request body must be a JSON object")
        # id-adopt：body 带 id 且该会话已存在 → 现场恢复(get_agent)并返回 200；
        # 框架分配 id，不接受带未知 id 新建
        requested_id = body.get("id")
        if requested_id is not None:
            if not isinstance(requested_id, str) or not requested_id:
                return _error(400, "id must be a non-empty string")
            if requested_id not in runtime._nodes and requested_id not in runtime._agent_pool:
                return _error(404, "unknown agent to adopt")
            try:
                node = await runtime.get_agent(requested_id)
            except Exception as exc:
                return _error(500, f"recover failed: {exc}")
            if not isinstance(node, Agent):
                return _error(404, "unknown agent")
            return _json({"agent_id": node.node_id}, status=200)   # adopt/resume
        agent_type = body.get("agent_type")
        args = body.get("args", {})
        if agent_type is not None and not isinstance(agent_type, str):
            return _error(400, "agent_type must be a string")
        if not isinstance(args, dict):
            return _error(400, "args must be an object")
        if agent_type is None:
            # 缺省类型 = 项目默认主 Agent（共享辅助，与 repl 未绑定态隐式创建同口径）；
            # 池无根记录 → 类型无法确定，视为创建参数错误映射 400
            agent_type = _default_agent_type(runtime)
            if agent_type is None:
                return _error(400, "cannot determine the default agent type (no root record in the pool)")
        try:
            agent = await runtime.create_agent(agent_type, **args)
        except AgentTypeNotFoundError:
            return _error(400, f"unknown agent_type: {agent_type!r}")
        except Exception as exc:
            # setup 抛异常：创建管线在注册前先跑 setup，池无半注册实例
            return _error(500, f"{type(exc).__name__}: {exc}")
        return _json({"agent_id": agent.node_id}, status=201)

    async def _get_messages(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        before = request.query.get("before")
        limit_raw = request.query.get("limit")
        limit: int | None = None
        if limit_raw is not None:
            try:
                limit = int(limit_raw)
                if limit < 1:
                    raise ValueError("limit must be positive")
            except ValueError:
                return _error(400, "limit must be a positive integer", code="invalid_limit")
        # 当前 head 上溯链（渲染对话用），输出按时间正序（根 → head）
        chain = _message_chain(agent)
        if before:
            idx = next((i for i, m in enumerate(chain) if m.id == before), None)
            if idx is None:
                return _error(404, f"unknown before message_id: {before!r}", code="unknown_message")
            chain = chain[:idx]
        has_more = False
        if limit is not None and len(chain) > limit:
            chain = chain[-limit:]
            has_more = True
        headers = {"X-Has-More": "true" if has_more else "false"} if (limit is not None or before) else None
        return _json([to_record(m) for m in chain], headers=headers)

    async def _stream(request: web.Request) -> web.StreamResponse:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        resp = web.StreamResponse(status=200, headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        })
        await resp.prepare(request)
        # 钩子订阅 → SSE 事件的转发桥：handler 是同步纯观察（put_nowait 不
        # 阻塞回合），事件经队列串行化写出；owner 每连接唯一，断开时按
        # owner 精确摘除，不误删其他连接的订阅
        queue: asyncio.Queue[tuple[str, object] | None] = asyncio.Queue()
        owner = f"serve-sse:{uuid4().hex}"

        def _on_delta(host: Agent, delta: ProviderDelta) -> ProviderDelta:
            # 正文与思考各自成事件流：text → event:delta，thinking → event:thinking；
            # 其它流式增量（如 tool_use / tool_delta）走 event:tool_delta
            if delta.kind == "text" and delta.text:
                queue.put_nowait(("delta", {"message_id": delta.message_id,
                                            "text": delta.text}))
            elif delta.kind == "thinking" and delta.text:
                queue.put_nowait(("thinking", {"message_id": delta.message_id,
                                               "text": delta.text}))
            elif delta.kind not in ("text", "thinking"):
                queue.put_nowait(("tool_delta", {
                    "message_id": delta.message_id,
                    "kind": delta.kind,
                    "content_index": delta.content_index,
                    "text": delta.text,
                }))
            return delta

        def _on_append(host: Agent, msg: Message) -> Message:
            queue.put_nowait(("message", to_record(msg)))
            return msg

        def _on_before_turn(host: Agent, turn: TurnContext) -> TurnContext:
            queue.put_nowait(("status", {"state": "running"}))
            return turn

        def _on_turn_abort(host: Agent, turn: TurnContext) -> TurnContext:
            queue.put_nowait(("status", {"state": "aborted"}))
            return turn

        def _on_turn(host: Agent, turn: TurnContext) -> TurnContext:
            # after_turn dispatch 时 TurnResult 尚未组装，复用同一聚合函数
            # 现场取 status，并顺带推送最新 head 与上下文占用估计
            result = build_turn_result(turn, host)
            queue.put_nowait(("turn_end", {
                "status": result.status,
                "aborted": bool(getattr(turn, "aborted", False)),
                "head": host.current_head_id,
                "usage": _context_usage_dict(host),
            }))
            return turn

        def _on_destroy(host: Agent, _value: object = None) -> None:
            queue.put_nowait(None)   # Agent destroy：收尾哨兵，正常结束本连接

        agent.hooks.on_provider_delta["_turn"](_on_delta, by=owner)   # 只看主 Turn 流式
        agent.hooks.on_turn_append(_on_append, by=owner)
        agent.hooks.before_turn(_on_before_turn, by=owner)
        agent.hooks.on_turn_abort(_on_turn_abort, by=owner)
        agent.hooks.after_turn(_on_turn, by=owner)
        agent.hooks.after_destroy(_on_destroy, by=owner)

        # 首帧 ready 基线：forward-only 下重连无需盲猜当前状态
        queue.put_nowait(("ready", {
            "agent_id": agent.node_id,
            "head": agent.current_head_id,
            "busy": agent.current_turn is not None,
            "paused": bool(agent.paused),
            "model_tag": getattr(agent, "model_tag", None),
            "context_usage": _context_usage_dict(agent),
            "task_count": len(agent.get_background_tasks()),
        }))

        get_task = asyncio.ensure_future(queue.get())
        try:
            while True:
                done, _ = await asyncio.wait({get_task}, timeout=_SSE_HEARTBEAT_INTERVAL)
                if not done:
                    # 心跳注释行：SSE 无事件时的保活，同时承担断线检测
                    # （对等端关闭后 write 抛 ConnectionError → except 收尾）
                    await resp.write(b": keepalive\n\n")
                    continue
                item = get_task.result()
                if item is None:
                    break   # Agent destroy 收尾哨兵：正常结束本连接
                name, data = item
                payload = json.dumps(data, ensure_ascii=False, default=str)
                await resp.write(f"event: {name}\ndata: {payload}\n\n".encode("utf-8"))
                get_task = asyncio.ensure_future(queue.get())
        except (ConnectionError, asyncio.CancelledError):
            pass   # 客户端断开 / shutdown 清理：订阅移除走 finally
        finally:
            get_task.cancel()
            for hook_point in (
                agent.hooks.on_provider_delta,
                agent.hooks.on_turn_append,
                agent.hooks.before_turn,
                agent.hooks.on_turn_abort,
                agent.hooks.after_turn,
                agent.hooks.after_destroy,
            ):
                hook_point.remove_by_owner(owner)
        return resp

    async def _cancel(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        if agent.current_turn is None:
            return _json({"status": "idle"})   # 无活跃回合：幂等
        await agent.cancel()   # 协作式取消当前回合
        return _json({"status": "cancelled"})

    async def _snapshot(request: web.Request) -> web.Response:
        # dataclasses.asdict 展开嵌套快照结构，datetime 等经 default=str 兜底
        return _json(dataclasses.asdict(runtime.snapshot()))

    async def _healthz(request: web.Request) -> web.Response:
        return _json({"status": "ok"})

    async def _abort(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        agent.abort_turn()   # 仅终止当前逻辑 Turn；Agent 继续消费队列
        return _json({"status": "aborted"})

    async def _pause(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        recursive = request.query.get("recursive", "false").lower() == "true"
        (agent.pause_recursive if recursive else agent.pause)()
        return _json({"paused": True})

    async def _resume(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        recursive = request.query.get("recursive", "false").lower() == "true"
        (agent.resume_recursive if recursive else agent.resume)()
        return _json({"paused": False})

    async def _rewind(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object")
        mid = body.get("message_id") if isinstance(body, dict) else None
        if not isinstance(mid, str) or not mid:
            return _error(400, "message_id must be a string")
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        if mid not in agent._messages:
            return _error(400, "unknown message_id")
        await agent.fork(mid)   # 消息级 fork：把 current_head 切到该历史消息
        return _json({"head": agent.current_head_id})

    async def _model_get(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        return _json({
            "model_tag": getattr(agent, "model_tag", None),
            "model": getattr(agent.model, "model", None),
            "provider": getattr(agent.model, "provider", None),
            "context_window": getattr(agent.model, "context_window", None),
            "max_output_tokens": getattr(agent.model, "max_output_tokens", None),
        })

    async def _model_set(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object")
        tag = body.get("model_tag") if isinstance(body, dict) else None
        if not isinstance(tag, str) or not tag:
            return _error(400, "model_tag must be a non-empty string")
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        try:
            agent.model_tag = tag   # 运行时切换模型 tag（下轮 provider_gen 重新解析）
        except Exception as exc:
            return _error(400, f"unknown model_tag: {tag!r} ({exc})")
        return _json({"model_tag": tag})

    async def _models(request: web.Request) -> web.Response:
        # 可用 model tags：与 repl /model 同口径（runtime 登记的
        # model-tags 来源现场解析，见 controls.available_model_tags）
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        return _json({"current": getattr(agent, "model_tag", None),
                      "model_tags": available_model_tags(agent)})

    async def _status(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        snap = agent.snapshot(keys={"model", "paused", "message_queue", "current_turn",
                                    "executions", "context_usage"})
        body = dataclasses.asdict(snap)
        cu = body.get("context_usage")
        if cu is not None:
            # usage_ratio 是 ContextUsageEstimate 的 @property，asdict 不序列化——补
            cu["usage_ratio"] = (cu["tokens"] / cu["context_window"]
                                 if cu.get("context_window") else None)
        body["active_turn"] = agent.current_turn is not None
        body["task_count"] = len(agent.get_background_tasks())
        body["model_tag"] = getattr(agent, "model_tag", None)
        return _json(body)

    async def _tasks(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        tasks = agent.get_background_tasks()
        return _json([{"task_id": tid, "done": t.done(),
                       "cancelled": t.cancelled()}
                      for tid, t in tasks.items()])

    async def _task_cancel(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        ok = agent.cancel_background_task(request.match_info["task_id"])
        return _json({"status": "cancelled" if ok else "not_found"})

    async def _export(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        fmt = request.query.get("format", "jsonl")
        download = request.query.get("download", "").lower() in ("1", "true", "yes")
        chain = _message_chain(agent)
        if fmt == "md":
            lines = []
            for m in chain:
                text = "".join(b.text for b in m.content if isinstance(b, TextBlock))
                lines.append(f"**{m.kind.value}**: {text}")
            headers = (
                {"Content-Disposition": f'attachment; filename="{agent.node_id}.md"'}
                if download else None
            )
            return web.Response(
                text="\n\n".join(lines),
                content_type="text/markdown",
                headers=headers,
            )
        headers = (
            {"Content-Disposition": f'attachment; filename="{agent.node_id}.json"'}
            if download else None
        )
        return _json([to_record(m) for m in chain], headers=headers)

    async def _tree(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        # 整棵消息树（含分支/多根/孤儿断点），head 标记当前头，active 标记当前祖先链
        children: dict[str | None, list[str]] = {}
        for mid in agent._messages:
            parent = agent._messages[mid].parent_id
            children.setdefault(parent, []).append(mid)

        active_ids: set[str] = set()
        cursor = agent.current_head_id
        while cursor is not None and cursor in agent._messages and cursor not in active_ids:
            active_ids.add(cursor)
            cursor = agent._messages[cursor].parent_id

        def build(mid: str) -> dict:
            m = agent._messages[mid]
            # 分叉预览：首条文本/思考块的截断摘要（树子页与记录视图共用）
            parts = []
            tool_calls = []
            for b in m.content:
                if getattr(b, "type", None) == "tool_call" and getattr(b, "name", None):
                    tool_calls.append(str(b.name))
                parts.append(getattr(b, "text", None) or getattr(b, "thinking", None)
                             or f"[{b.type}]")
            preview = " ".join(p for p in parts if p).replace("\n", " ")[:120]
            ts = getattr(m, "timestamp", None)
            ts_str = ts.isoformat() if hasattr(ts, "isoformat") else (str(ts) if ts else None)
            tool_status = getattr(m, "tool_status", None)
            status_val = tool_status.value if hasattr(tool_status, "value") else tool_status
            return {
                "id": mid,
                "parent_id": m.parent_id,
                "kind": m.kind.value,
                "head": mid == agent.current_head_id,
                "active": mid in active_ids,
                "turn_end": bool(getattr(m, "turn_end", False)),
                "tool_status": status_val,
                "tool_calls": tool_calls,
                "timestamp": ts_str,
                "preview": preview,
                "children": [build(c) for c in children.get(mid, [])],
            }

        roots = [mid for mid in agent._messages
                 if agent._messages[mid].parent_id is None
                 or agent._messages[mid].parent_id not in agent._messages]
        return _json({"head": agent.current_head_id,
                      "roots": [build(r) for r in roots]})

    async def _debug_get(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        include_private = request.query.get("private", "false").lower() in ("true", "1", "yes")
        watch_exprs = request.query.getall("watch", [])
        return _json(_inspect_agent_debug(
            agent,
            include_private=include_private,
            watch_exprs=watch_exprs,
        ))

    async def _debug_patch(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object", code="invalid_json")
        if not isinstance(body, dict):
            return _error(400, "request body must be a JSON object", code="invalid_json")
        key = body.get("key")
        if not isinstance(key, str) or not key:
            return _error(400, "key must be a non-empty string", code="invalid_key")
        op = body.get("op", "set")
        if op not in ("set", "delete"):
            return _error(400, "op must be 'set' or 'delete'", code="invalid_op")
        scope = body.get("scope", "auto")
        if scope not in ("auto", "state", "state_bag", "extra", "attr"):
            return _error(400, "invalid scope", code="invalid_scope")
        value = body.get("value")

        try:
            if scope == "state":
                if op == "delete":
                    del agent.state[key]
                    return _json({"ok": True, "scope": "state", "key": key, "deleted": True})
                agent.state[key] = value
                sv, _, raw_type, r = _debug_serialize(agent.state[key])
                return _json({"ok": True, "scope": "state", "key": key, "value": sv, "raw_type": raw_type, "repr": r})

            if scope == "state_bag":
                bag_name = body.get("bag")
                raw_bags = agent.__dict__.get("_state_bags")
                if not isinstance(bag_name, str) or not isinstance(raw_bags, dict) or bag_name not in raw_bags:
                    return _error(404, f"unknown state bag: {bag_name!r}", code="unknown_state_bag")
                bag = raw_bags[bag_name]
                if op == "delete":
                    del bag[key]
                    return _json({"ok": True, "scope": "state_bag", "bag": bag_name, "key": key, "deleted": True})
                bag[key] = value
                sv, _, raw_type, r = _debug_serialize(bag[key])
                return _json({"ok": True, "scope": "state_bag", "bag": bag_name, "key": key, "value": sv, "raw_type": raw_type, "repr": r})

            if scope == "extra":
                extra = agent.__dict__.get("_extra")
                if extra is None:
                    return _error(404, "agent has no _extra store", code="no_extra")
                if op == "delete":
                    extra.pop(key, None)
                    return _json({"ok": True, "scope": "extra", "key": key, "deleted": True})
                extra[key] = value
                sv, _, raw_type, r = _debug_serialize(extra[key])
                return _json({"ok": True, "scope": "extra", "key": key, "value": sv, "raw_type": raw_type, "repr": r})

            # scope == "attr" 或 "auto"
            if key in _DEBUG_PROTECTED_ATTRS or (key.startswith("__") and key.endswith("__")):
                return _error(403, f"attribute {key!r} is protected", code="protected_attr")
            if key == "paused" and op == "set":
                if not isinstance(value, bool):
                    return _error(400, "paused must be a boolean", code="invalid_value")
                (agent.pause if value else agent.resume)()
                return _json({"ok": True, "scope": "attr", "key": "paused", "value": bool(agent.paused), "raw_type": "bool", "repr": repr(bool(agent.paused))})

            if op == "delete":
                if scope == "auto":
                    agent.delete(key)
                else:
                    delattr(agent, key)
                return _json({"ok": True, "scope": scope, "key": key, "deleted": True})

            if scope == "auto":
                agent.set(key, value)
                updated = agent.get(key)
            else:
                setattr(agent, key, value)
                updated = getattr(agent, key)
            sv, _, raw_type, r = _debug_serialize(updated)
            return _json({"ok": True, "scope": scope, "key": key, "value": sv, "raw_type": raw_type, "repr": r})
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            return _error(400, f"{type(exc).__name__}: {exc}", code="debug_mutation_failed")

    async def _debug_eval(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object", code="invalid_json")
        if not isinstance(body, dict):
            return _error(400, "request body must be a JSON object", code="invalid_json")
        ctx = body.get("context", "agent")
        if ctx not in ("agent", "runtime"):
            return _error(400, "context must be 'agent' or 'runtime'", code="invalid_context")

        def _run_one(expr: str) -> dict:
            ok, res = _eval_agent(agent, expr) if ctx == "agent" else _eval_runtime(runtime, expr)
            if ok:
                sv, _, raw_type, r = _debug_serialize(res)
                return {"ok": True, "expr": expr, "context": ctx, "value": sv, "raw_type": raw_type, "repr": r}
            return {"ok": False, "expr": expr, "context": ctx, "error": str(res)}

        if isinstance(body.get("expressions"), list):
            items = []
            for raw in body["expressions"]:
                if isinstance(raw, str) and raw.strip():
                    items.append(_run_one(raw.strip()))
            return _json({"results": items})

        expr = body.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            return _error(400, "expr must be a non-empty string", code="invalid_expr")
        return _json(_run_one(expr.strip()))

    async def _agent_patch(request: web.Request) -> web.Response:
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object", code="invalid_json")
        name = body.get("name") if isinstance(body, dict) else None
        if name is not None and not isinstance(name, str):
            return _error(400, "name must be a string", code="invalid_name")
        meta = runtime._agent_pool.setdefault(agent.node_id, {})
        meta["name"] = name
        return _json({"agent_id": agent.node_id, "name": meta.get("name")})

    async def _commands(request: web.Request) -> web.Response:
        return _json(command_specs())

    async def _help(request: web.Request) -> web.Response:
        return _json({"endpoints": list(SERVE_ENDPOINTS), "commands": command_specs()})

    async def _command(request: web.Request) -> web.Response:
        # 共享命令目录执行：web 输入框经此运行任意 repl 指令（与 repl 同源）
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _error(400, "request body must be a JSON object", code="invalid_json")
        line = body.get("line") if isinstance(body, dict) else None
        if not isinstance(line, str) or not line.startswith("/"):
            return _error(400, "line must be a slash command (starting with '/')", code="invalid_command")
        agent = await _resolve_agent(runtime, request.match_info["agent_id"])
        if isinstance(agent, web.Response):
            return agent
        cmd, _, arg = line.partition(" ")
        lines = await slash_lines(cmd, arg.strip(), agent, runtime)
        return _json({"lines": lines})

    routes = {
        "POST /agents/<agent-id>/message": ("POST", "/agents/{agent_id}/message", _post_message),
        "GET /agents": ("GET", "/agents", _list_agents),
        "POST /agents": ("POST", "/agents", _create_agent),
        "GET /agents/<agent-id>/messages": ("GET", "/agents/{agent_id}/messages", _get_messages),
        "GET /agents/<agent-id>/stream": ("GET", "/agents/{agent_id}/stream", _stream),
        "POST /agents/<agent-id>/cancel": ("POST", "/agents/{agent_id}/cancel", _cancel),
        "POST /agents/<agent-id>/abort": ("POST", "/agents/{agent_id}/abort", _abort),
        "POST /agents/<agent-id>/pause": ("POST", "/agents/{agent_id}/pause", _pause),
        "POST /agents/<agent-id>/resume": ("POST", "/agents/{agent_id}/resume", _resume),
        "POST /agents/<agent-id>/rewind": ("POST", "/agents/{agent_id}/rewind", _rewind),
        "GET /agents/<agent-id>/model": ("GET", "/agents/{agent_id}/model", _model_get),
        "PATCH /agents/<agent-id>/model": ("PATCH", "/agents/{agent_id}/model", _model_set),
        "GET /agents/<agent-id>/models": ("GET", "/agents/{agent_id}/models", _models),
        "GET /agents/<agent-id>/status": ("GET", "/agents/{agent_id}/status", _status),
        "GET /agents/<agent-id>/tasks": ("GET", "/agents/{agent_id}/tasks", _tasks),
        "POST /agents/<agent-id>/tasks/<task-id>/cancel": ("POST", "/agents/{agent_id}/tasks/{task_id}/cancel", _task_cancel),
        "GET /agents/<agent-id>/export": ("GET", "/agents/{agent_id}/export", _export),
        "GET /agents/<agent-id>/tree": ("GET", "/agents/{agent_id}/tree", _tree),
        "POST /agents/<agent-id>/command": ("POST", "/agents/{agent_id}/command", _command),
        "GET /agents/<agent-id>/debug": ("GET", "/agents/{agent_id}/debug", _debug_get),
        "PATCH /agents/<agent-id>/debug": ("PATCH", "/agents/{agent_id}/debug", _debug_patch),
        "POST /agents/<agent-id>/debug/eval": ("POST", "/agents/{agent_id}/debug/eval", _debug_eval),
        "PATCH /agents/<agent-id>": ("PATCH", "/agents/{agent_id}", _agent_patch),
        "GET /commands": ("GET", "/commands", _commands),
        "GET /help": ("GET", "/help", _help),
        "GET /snapshot": ("GET", "/snapshot", _snapshot),
        "GET /healthz": ("GET", "/healthz", _healthz),
    }
    assert tuple(routes) == SERVE_ENDPOINTS, "endpoint registry must correspond one-to-one with SERVE_ENDPOINTS"
    middlewares = [
        *build_security_middlewares(bind_host=bind_host, auth_token=auth_token),
        _error_middleware,
    ]
    app = web.Application(middlewares=middlewares)

    async def _on_cleanup(_app: web.Application) -> None:
        for t in list(background_tasks):
            t.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)

    app.on_cleanup.append(_on_cleanup)
    for method, path, handler in (*routes.values(), *extra_routes):
        app.router.add_route(method, path, handler)
    return app


async def _serve_runtime(runtime: Runtime, app: web.Application, host: str, port: int) -> int:
    """绑定 ``host:port`` 并把 HTTP server 的生命周期挂在 Runtime 上
    （内部 API，不属稳定契约）。

    端口绑定失败 → stderr 报错，先 ``runtime.shutdown()`` 再返回
    :data:`EXIT_RUNTIME_ERROR` （此时信号处理器已装、Runtime 已活，
    shutdown 不依赖 HTTP 骨架就绪）；正常路径 ``await runtime`` 阻塞
    至 shutdown，唤醒后 ``runner.cleanup()`` 取消残余连接（等待中的
    POST / SSE 随之收尾，不承诺返回结果）再返回 :data:`EXIT_OK`。
    """
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
    except OSError as exc:
        print(f"port binding failed ({host}:{port}): {exc}", file=sys.stderr)
        await runner.cleanup()
        await runtime.shutdown()
        return EXIT_RUNTIME_ERROR
    print(f"serving on http://{host}:{port} (Ctrl-C to stop)", flush=True)   # 启动提示行（flush：重定向下不丢）
    await runtime   # 阻塞至 shutdown（HTTP server 生命周期挂在 Runtime 上）
    await runner.cleanup()
    return EXIT_OK


async def cmd_serve(
    path: str,
    main_file: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    **kwargs: str | bool,
) -> int:
    """``flowing serve <path>``：把 Runtime 挂到 HTTP 服务（纯 API）。

    .. rubric:: 功能介绍

    拉起 Runtime 后启动 HTTP 服务，暴露 :data:`SERVE_ENDPOINTS` 定义的
    封闭固定端点集（REST 复数风格：消息投递 / 列举创建 / 消息视图 /
    SSE 流 / 回合与模型控制 / 任务 / 导出 / 树 / help / 快照 / 健康检查；
    完整清单以 ``GET /help`` 为权威）。无前端，供程序调用。

    ``-a <host>`` / ``-p <port>`` 是本命令专属的 CLI 参数（在 CLI 层
    剥离为 ``host`` / ``port``，不进入子项目 ``main`` 的 kwargs；
    默认 ``127.0.0.1:8000``）。

    HTTP 层只是消息入口之一：请求经 ``agent.query()`` （打包 + 入队 +
    等待回合）与 ``runtime.create_agent()`` 等公开 API 与 Agent 交互，
    与 CLI stdin、Cron 定时器、通信扩展的 peer message 完全等价。
    服务进程内感知后台事件（其它 Agent 的回合、钩子触发等）经
    ``agent.hooks`` 挂观察 handler 实现——端点集本身不含推送通道。

    .. rubric:: 使用示例

    .. code-block:: console

        $ flowing serve . -p 9000

    .. code-block:: console

        $ curl -X POST localhost:9000/agents -d '{}'
        {"agent_id": "agent-..."}
        $ curl localhost:9000/agents
        [{"agent_id": "agent-...", "last_reply": "...", "modified_at": "..."}]
        $ curl -X POST localhost:9000/agents/agent-.../message -d '{"text": "你好"}'
        {"message_id": "msg-...", "final_text": "..."}
        $ curl localhost:9000/agents/agent-.../messages
        [{"id": "msg-...", "kind": "user", ...}, ...]
        $ curl localhost:9000/agents/agent-.../cancel
        {"status": "cancelled"}
        $ curl localhost:9000/snapshot
        {...}
        $ curl localhost:9000/healthz
        {"status": "ok"}

    .. rubric:: 行为要点

    时序：

    1. ``runtime = await launch(path, main_file=main_file, **kwargs)``，
       安装信号处理器；``launch`` 失败 → stderr 异常摘要 +
       :data:`EXIT_RUNTIME_ERROR`。
    2. 绑定 ``host:port`` 并开始服务；随后 ``await runtime`` 直到
       shutdown（HTTP server 的生命周期挂在 Runtime 上）。
    3. shutdown 路径同 :func:`flowing.interfaces.run.cmd_run`。

    端点契约：

    - ``POST /agents/<agent-id>/message``：请求体 ``{"text": str}`` →
      以 ``str`` 调 :meth:`flowing.agent.Agent.query` （打包 USER 消息、
      入队、等待回合结果在其内部完成）→ ``200 {"message_id": str,
      "final_text": str}``。休眠 / 已销毁但有记录的 id 经
      ``get_agent`` 现场恢复后投递。API 层没有“默认主 Agent”概念，
      目标必须显式指定。
    - ``GET /agents``：→ ``200``，body 为池名录全部 Agent 的列表
      （含休眠记录；每项含 ``agent_id`` / ``agent_type`` /
      ``parent_agent_id`` / ``created_at`` / ``active`` / ``last_reply`` /
      ``modified_at``；名录与懒读规则同 REPL ``/agents``）。
    - ``POST /agents``：请求体 ``{"agent_type"?: str, "args"?: dict}``
      （空 body 合法）→ ``runtime.create_agent()`` （缺省类型 = 项目
      默认主 Agent，同 REPL 未绑定态隐式创建；池无根记录 → ``400``）
      → ``201 {"agent_id": str}``。创建失败不残留半注册实例。
    - ``GET /agents/<agent-id>/messages``：→ ``200``，body 为当前
      head 上溯链的消息列表（渲染对话用；休眠 id 同样经
      ``get_agent`` 恢复）。
    - ``GET /agents/<agent-id>/stream`` （SSE 长连接）：订阅指定
      Agent 的钩子并逐事件推送——``on_provider_delta`` 的正文 →
      ``event: delta`` （流式正文），思考增量 → ``event: thinking``
      （adapter 真流式时逐段推送）；``on_turn_append`` →
      ``event: message`` （新消息挂树，工具调用与结果、steer 注入等
      对前端可见，data 为消息 JSON）；``after_turn`` →
      ``event: turn_end`` （回合收尾，data 含 ``TurnResult.status``）。
      连接断开 / Agent destroy → 订阅清理。一个 POST /message 的等待
      期与 SSE 流可以并存。
    - ``POST /agents/<agent-id>/cancel``：→ ``agent.cancel()``
      协作式取消当前回合 → ``200 {"status": "cancelled"}``；无活跃
      回合时幂等 ``200 {"status": "idle"}``。
    - ``GET /snapshot``：→ ``200``，body 为 ``runtime.snapshot()``
      的 JSON 序列化（只读视图）。
    - ``GET /healthz``：→ ``200 {"status": "ok"}``。

    错误映射与边缘情况：

    - 纯 ghost id（不在活体表也不在池名录）→ ``404``，body
      ``{"error": "unknown agent"}`` （对 message / messages / cancel /
      stream 四个带 id 端点同律；休眠但有记录的 id 不走 ``404``——
      ``get_agent`` 现场恢复）。活体表中非 Agent 节点（Workflow 等）
      按 ghost 同律 ``404``。
    - 请求体缺 ``text`` 字段或 ``text`` 非字符串 → ``400``。
    - ``POST /agents`` 的 ``agent_type`` 未注册 → ``400``；setup 抛
      异常 → ``500`` （实例不残留，池无半注册）。
    - 端点集之外的路径 → ``404``。
    - 端口绑定失败 → 打印错误到 stderr，返回
      :data:`EXIT_RUNTIME_ERROR` （Runtime 已 launch 成功的也要先
      shutdown 再退出）。
    - 回合进行中服务收到 shutdown：等待中的 POST 连接随 destroy 被
      取消，不承诺返回结果。

    :param path: 子项目路径（普通文件系统路径）。
    :param main_file: 替代的入口 main 文件（可选，经 CLI ``-f`` 传入）。
    :param host: 监听地址，默认 ``127.0.0.1``。
    :param port: 监听端口，默认 ``8000``。
    :param kwargs: 透传给 ``launch`` 与子项目 ``main`` 的 ``--key
        value`` 参数。
    :return: :data:`EXIT_OK` （正常关闭）或
        :data:`EXIT_RUNTIME_ERROR` （``launch`` 失败或端口绑定失败）。

    .. seealso::

        :data:`SERVE_ENDPOINTS`、:func:`flowing.interfaces.web.cmd_web`
        :meth:`flowing.agent.Agent.query`
        :meth:`flowing.runtime.Runtime.snapshot`
    """
    # 第 1 步：launch 拿 Runtime 并安装信号处理器；launch 失败按包
    # docstring 退出码约定走 EXIT_RUNTIME_ERROR
    try:
        runtime = await launch(path, main_file=main_file, **kwargs)
    except Exception as exc:
        print(f"launch failed: {exc}", file=sys.stderr)
        return EXIT_RUNTIME_ERROR
    _install_signal_handlers(runtime)
    # 访问日志与框架 warning 上屏（aiohttp.access 走 stdlib logging）
    logging.basicConfig(level=logging.INFO)
    if is_wildcard_host(host) and not resolve_auth_token():
        print(
            f"warning: binding to {host} without FLOWING_SERVE_TOKEN exposes the HTTP API without auth",
            file=sys.stderr,
        )
    # 第 2–10 步：端点注册表建 app（与 SERVE_ENDPOINTS 一一对应），绑定
    # host:port 开始服务，await runtime 阻塞至 shutdown
    return await _serve_runtime(runtime, _build_app(runtime, bind_host=host), host, port)
