"""Phase 1 共享持久化契约测试套与异构/生命周期集成测试。

参数化覆盖全部内置后端（Phase 1: ``file`` / ``memory`` / ``noop``；
Phase 2 自动扩展 ``sqlite``；Phase 3 自动扩展 ``postgres``）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from flowing import Agent, AgentConfig, PersistencePolicy, Runtime
from flowing.plugins.logging import (
    CompositeLogSink,
    ConsoleLogSink,
    FileLogSink,
    LoggingPlugin,
    LogRecord,
    StdlibLogSink,
    log_sink_key,
    use_logging,
)
from flowing.errors import (
    BackendNotFoundError,
    CorruptionError,
    FormatVersionError,
    PersistencePolicyError,
    StorageMissingError,
)
from flowing.message import Message, MessageKind, TextBlock
from flowing.parsable import Parsable
from flowing.persistence import (
    UNSET,
    AgentPoolEntry,
    AppendMessageOp,
    FilePersistenceBackend,
    MemoryPersistenceBackend,
    MessageTreeCommit,
    MoveMessageOp,
    NoopPersistenceBackend,
    PostgresPersistenceBackend,
    SqlitePersistenceBackend,
    StateView,
    TombstoneOp,
    UpdateContentOp,
    atomic_replace,
)
from flowing.providers import FakeProvider, ProviderConfig, ProviderRegistry

from harness import PluginStub, SimpleAgent, add_fake_provider, make_runtime, script_provider, text_response
from pg_fake import FakePgPool


def _make_backend(kind: str, tmp_path: Path, *, domain_id: str = "default"):
    if kind == "file":
        return FilePersistenceBackend(tmp_path / f"file_{domain_id}", domain_id=domain_id)
    if kind == "sqlite":
        return SqlitePersistenceBackend(tmp_path / f"sqlite_{domain_id}.db", domain_id=domain_id)
    if kind == "postgres":
        pool = FakePgPool(tmp_path / f"pg_{domain_id}.db")
        return PostgresPersistenceBackend(
            f"postgresql://tester:secret@localhost:5432/flowing_{domain_id}",
            domain_id=domain_id,
            pool_factory=lambda _dsn: asyncio.sleep(0, result=pool),
        )
    if kind == "memory":
        return MemoryPersistenceBackend(domain_id=domain_id)
    if kind == "noop":
        return NoopPersistenceBackend(domain_id=domain_id)
    raise ValueError(kind)


def _msg(mid: str, text: str, *, parent_id: str | None = None, kind: MessageKind = MessageKind.USER) -> Message:
    return Message(id=mid, parent_id=parent_id, kind=kind, content=[TextBlock(text=text)])


# ---------------------------------------------------------------------------
# 1. MessageStore 共享契约测试（file / memory / noop）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["file", "sqlite", "postgres", "memory", "noop"])
async def test_message_store_commit_load_list_stat(backend_kind: str, tmp_path: Path):
    backend = _make_backend(backend_kind, tmp_path)
    await backend.start()
    store = backend.open_message_store("agent-1")
    await store.initialize()

    # 空会话 load_tree / stat
    snap0 = await store.load_tree()
    assert snap0.messages == []
    assert snap0.current_head_id is None
    assert snap0.message_seq == 0
    stat0 = await store.stat()
    assert stat0.agent_id == "agent-1"
    assert stat0.last_reply == ""

    # 1. 原子追加 + head + message_seq + 外部对象修改隔离
    m1 = _msg("1", "你好", parent_id=None, kind=MessageKind.USER)
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(m1),), head="1", message_seq=1))
    # 入队后立即篡改原对象，不得污染已提交快照
    m1.content[0].text = "被外部篡改"

    m2 = _msg("2", "第一条回复", parent_id="1", kind=MessageKind.PROVIDER)
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(m2),), head="2", message_seq=2))

    m3 = _msg("3", "第二条回复", parent_id="2", kind=MessageKind.PROVIDER)
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(m3),), head="3", message_seq=3))

    # 2. 更新内容 + 墓碑删除最新回复（stat 须回算到第一条存活 PROVIDER）
    store.commit(
        MessageTreeCommit(
            ops=(
                UpdateContentOp("2", (TextBlock(text="第一条已更新回复"),)),
                TombstoneOp("3"),
            ),
            head="2",
            message_seq=2,  # 低水位不得回退高水位 3
        )
    )

    # 3. 仅切 head 为 None（显式区分 None 与 UNSET）
    store.commit(MessageTreeCommit(ops=(), head=None))
    await store.flush()

    snap = await store.load_tree()
    summary = await store.stat()
    listed = await store.list_messages(offset=0, limit=10)

    if backend_kind == "noop":
        assert snap.messages == []
        assert snap.current_head_id is None
        assert snap.message_seq == 0
        assert summary.last_reply == ""
        assert listed == []
    else:
        assert [m.id for m in snap.messages] == ["1", "2"]
        assert snap.messages[0].content[0].text == "你好"  # 外部篡改零污染
        assert snap.messages[1].content[0].text == "第一条已更新回复"
        assert snap.current_head_id is None
        assert snap.message_seq == 3  # 高水位 max(old, new) 不回退
        assert summary.last_reply == "第一条已更新回复"
        assert [m.id for m in listed] == ["1", "2"]
        assert [m.id for m in await store.list_messages(offset=1, limit=1)] == ["2"]

    await store.close()
    await store.close()  # 幂等
    await backend.close()


@pytest.mark.parametrize("backend_kind", ["file", "sqlite", "postgres", "memory"])
async def test_message_store_reparent_and_dangling_head_corruption(backend_kind: str, tmp_path: Path):
    backend = _make_backend(backend_kind, tmp_path)
    await backend.start()
    store = backend.open_message_store("agent-2")
    await store.initialize()

    store.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("1", "a")),
                AppendMessageOp(_msg("2", "b", parent_id="1")),
                AppendMessageOp(_msg("3", "c", parent_id="2")),
            ),
            head="3",
            message_seq=3,
        )
    )
    # 原子删除中间节点 2 并把 3 重挂到 1
    store.commit(
        MessageTreeCommit(
            ops=(MoveMessageOp("3", "1"), TombstoneOp("2")),
            head=UNSET,
        )
    )
    await store.flush()
    snap = await store.load_tree()
    assert [m.id for m in snap.messages] == ["1", "3"]
    assert snap.messages[1].parent_id == "1"
    assert snap.current_head_id == "3"

    # 故意把 head 指向不存在的节点 → flush 或 load_tree 必须显式抛 CorruptionError（绝不静默回退）
    store.commit(MessageTreeCommit(ops=(), head="ghost-head"))
    with pytest.raises(CorruptionError):
        await store.flush()
        await store.load_tree()

    await store.close()
    await backend.close()


# ---------------------------------------------------------------------------
# 2. KvStore & StateView 共享契约测试（值语义、copy=True、mutate、poison）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["file", "sqlite", "postgres", "memory", "noop"])
async def test_kv_store_and_state_view_value_semantics(backend_kind: str, tmp_path: Path):
    backend = _make_backend(backend_kind, tmp_path)
    await backend.start()
    kv = backend.open_kv_store("agent", "a1", "state")
    view = StateView(kv)
    await view._load()

    # 无 state.set(...) 方法，保留属性命名空间纯净
    assert not hasattr(view, "set")

    # 写侧值语义：修改原局部变量不污染内存与落盘
    original = {"nested": [1, 2]}
    view["profile"] = original
    original["nested"].append(999)
    assert view["profile"] == {"nested": [1, 2]}

    # 标量 += 语法糖照常工作
    view.register("count", 0)
    view.count += 1
    assert view.count == 1

    # get(copy=True) 返回隔离副本，修改不污染 StateView
    snap_copy = view.get("profile", copy=True)
    snap_copy["nested"].append(888)
    assert view["profile"] == {"nested": [1, 2]}

    # with state.mutate(key)：正常退出单次提交
    with view.mutate("profile") as p:
        p["nested"].append(3)
        p["ok"] = True
    assert view["profile"] == {"nested": [1, 2, 3], "ok": True}

    # with state.mutate(key)：异常退出直接丢弃工作副本
    with pytest.raises(ValueError):
        with view.mutate("profile") as p:
            p["nested"].append(404)
            raise ValueError("abort mutation")
    assert view["profile"] == {"nested": [1, 2, 3], "ok": True}

    # with state.mutate(key)：非可变容器抛 TypeError
    with pytest.raises(TypeError):
        with view.mutate("count"):
            pass

    # with state.mutate(key)：期间整键被替换或重入冲突 → per-key revision 守卫抛 RuntimeError
    with pytest.raises(RuntimeError, match="conflict|concurrent|reentrant"):
        with view.mutate("profile") as p:
            p["nested"].append(5)
            view["profile"] = {"replaced": True}

    # 不可 JSON 序列化 fail-fast，且不污染内存
    with pytest.raises(TypeError):
        view["bad"] = object()
    assert "bad" not in view

    await view._flush()
    await view._close()

    # 重开验证持久化结果
    kv2 = backend.open_kv_store("agent", "a1", "state")
    loaded = await kv2.load_all()
    if backend_kind == "noop":
        assert loaded == {}
    else:
        assert loaded["count"] == 1
        assert loaded["profile"] == {"replaced": True}
    await kv2.close()
    await backend.close()


async def test_state_view_enqueue_failure_does_not_mutate_memory():
    """入队失败（如 poison / closed）时绝不修改 _persisted。"""
    backend = MemoryPersistenceBackend()
    await backend.start()
    kv = backend.open_kv_store("agent", "a1", "state")
    view = StateView(kv)
    view["k"] = "v1"
    await view._close()
    with pytest.raises(RuntimeError):
        view["k"] = "v2"
    assert view["k"] == "v1"
    with pytest.raises(RuntimeError):
        del view["k"]
    assert view["k"] == "v1"
    await backend.close()


# ---------------------------------------------------------------------------
# 3. File 后端专项：撕裂尾截断、poison 唤醒全部 flush、Windows atomic_replace 重试、
#    旧布局 FormatVersionError、域锁防冲突、ProviderRegistry.aclose 隔离
# ---------------------------------------------------------------------------


async def test_file_torn_tail_truncated_before_append_and_poison_wakes_all_waiters(tmp_path: Path):
    backend = FilePersistenceBackend(tmp_path / "root")
    await backend.start()
    store = backend.open_message_store("a1")
    await store.initialize()
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("1", "one")),), head="1", message_seq=1))
    await store.flush()
    await store.close()

    # 在文件末尾人工写入无换行的撕裂残行
    tree_path = tmp_path / "root" / "a1" / "tree.jsonl"
    with open(tree_path, "ab") as f:
        f.write(b'{"type": "commit", "v": 1, "ops": [{"op": "append"')

    # 重开并追加新提交：必须先截断撕裂尾，不能让撕裂残行粘在中间变损坏
    store2 = backend.open_message_store("a1")
    store2.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("2", "two", parent_id="1")),), head="2", message_seq=2))
    await store2.flush()
    snap = await store2.load_tree()
    assert [m.id for m in snap.messages] == ["1", "2"]
    assert snap.current_head_id == "2"

    # Poison 必须立即以首因唤醒全部并发等待中的 flush()
    boom = OSError("disk full")
    store2._append_batch_sync = lambda chunks: (_ for _ in ()).throw(boom)
    store2.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("3", "three", parent_id="2")),), head="3", message_seq=3))
    w1 = asyncio.create_task(store2.flush())
    w2 = asyncio.create_task(store2.flush())
    res = await asyncio.gather(w1, w2, return_exceptions=True)
    assert res[0] is boom and res[1] is boom
    await store2.close()
    await backend.close()


def test_atomic_replace_retries_permission_error(tmp_path: Path, monkeypatch):
    src = tmp_path / "a.tmp"
    dst = tmp_path / "a.jsonl"
    src.write_text("new", encoding="utf-8")
    dst.write_text("old", encoding="utf-8")

    real_replace = os.replace
    attempts = {"n": 0}

    def _flaky_replace(s, d):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError("simulated AV lock")
        return real_replace(s, d)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    atomic_replace(src, dst, max_retries=3, retry_delay=0.001)
    assert attempts["n"] == 3
    assert dst.read_text(encoding="utf-8") == "new"

    # 超过上限重试次数仍失败时原样抛出
    src2 = tmp_path / "b.tmp"
    src2.write_text("new2", encoding="utf-8")
    monkeypatch.setattr(os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(PermissionError):
        atomic_replace(src2, dst, max_retries=2, retry_delay=0.001)


async def test_provider_registry_aclose_isolates_failures():
    closed: list[str] = []

    class _FakeP:
        def __init__(self, name: str, boom: bool = False):
            self.name = name
            self.boom = boom

        async def aclose(self) -> None:
            closed.append(self.name)
            if self.boom:
                raise RuntimeError("close failed")

    reg = ProviderRegistry({})
    reg._instances["p1"] = _FakeP("p1", boom=True)
    reg._instances["p2"] = _FakeP("p2", boom=False)
    await reg.aclose()
    assert closed == ["p1", "p2"]
    assert reg._instances == {}


async def test_file_backend_detects_legacy_core_and_domain_lock(tmp_path: Path):
    # 1. 旧 core.jsonl (format_version=1) 触发 FormatVersionError
    legacy = tmp_path / "legacy_core"
    legacy.mkdir()
    (legacy / "core.jsonl").write_text(
        '{"type": "meta", "format_version": 1}\n'
        '{"op": "set", "key": "agents", "value": ["a1"]}\n',
        encoding="utf-8",
    )
    b_old = FilePersistenceBackend(legacy)
    with pytest.raises(FormatVersionError):
        await b_old.start()

    # 2. 同目录双所有者域锁冲突
    shared = tmp_path / "shared"
    b1 = FilePersistenceBackend(shared, create_root_on_start=True)
    b2 = FilePersistenceBackend(shared, create_root_on_start=True)
    await b1.start()
    try:
        with pytest.raises(RuntimeError, match="locked"):
            await b2.start()
    finally:
        await b1.close()
    # 释放后可重新打开
    await b2.start()
    await b2.close()


# ---------------------------------------------------------------------------
# 4. Runtime 两阶段启动、Plugin.start()、回滚、异构策略、ephemeral、per_turn 屏障
# ---------------------------------------------------------------------------


async def test_runtime_two_stage_start_plugin_reentry_and_rollback(tmp_path: Path):
    events: list[str] = []

    async def _p1_start(rt: Runtime) -> None:
        events.append("p1.start")
        # 允许在 Plugin.start() 中 await register_state 而不死锁
        bag = await rt.register_state("p1_ns")
        bag["ready"] = True
        # 禁止在 Plugin.start() 中重入 mount / create_agent / start / install
        with pytest.raises(RuntimeError, match="re-entrant|forbidden"):
            await rt.create_agent("test-agent")
        with pytest.raises(RuntimeError, match="re-entrant|forbidden"):
            await rt.start()
        with pytest.raises(RuntimeError, match="install"):
            rt.install(PluginStub("late_in_start"))

    async def _p1_shutdown() -> None:
        events.append("p1.shutdown")

    async def _p2_start(rt: Runtime) -> None:
        events.append("p2.start")
        raise ValueError("plugin 2 boom")

    rt = make_runtime(tmp_path)
    rt.install(
        PluginStub("p1", on_start=_p1_start, on_shutdown=_p1_shutdown),
        PluginStub("p2", on_start=_p2_start),
    )
    with pytest.raises(ValueError, match="plugin 2 boom"):
        await rt.start()
    # 启动失败必须逆序回滚已启动插件并复位状态为 NEW
    assert events == ["p1.start", "p2.start", "p1.shutdown"]
    assert rt._lifecycle == "NEW"
    await rt.shutdown()


async def test_heterogeneous_agents_ephemeral_noop_and_named_states(tmp_path: Path):
    rt = make_runtime(tmp_path)
    provider = add_fake_provider(rt)

    # Noop 不可设为 pool_backend
    with pytest.raises(PersistencePolicyError):
        rt.set_pool_backend("noop")

    # 异构配置：默认 file，路由 worker 为 memory + ephemeral=True
    rt.set_agent_route(
        "test-agent",
        AgentConfig(
            persistence=PersistencePolicy(messages="file", state="file"),
            flush_mode="per_turn",
        ),
    )
    await rt.start()

    # 1. File Agent + 命名袋挂 memory + per_turn 屏障
    file_agent = await rt.create_agent(
        "test-agent",
        agent_id="chat-1",
        agent_config=AgentConfig(provides={"work_directory": str(tmp_path / "ws")}),
    )
    assert file_agent.inject("work_directory") == str(tmp_path / "ws")
    audit = await file_agent.register_state("audit", backend="memory")
    audit["ok"] = True
    script_provider(provider, text_response("文件后端回复"))
    res = await file_agent.query("hello")
    assert res.status == "completed"

    # 2. Ephemeral Memory Agent：零磁盘目录、不入池、Agent.snapshot() 正常
    eph = await rt.create_agent(
        "test-agent",
        agent_id="eph-1",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="memory", state="memory", ephemeral=True)
        ),
    )
    assert eph._session_dir is None
    assert "eph-1" not in rt._agent_pool
    assert not (rt.persist_dir / "eph-1").exists()
    snap = eph.snapshot()
    assert snap.agent_type == "test-agent"
    # ephemeral 禁止绑定持久命名袋
    with pytest.raises(PersistencePolicyError):
        await eph.register_state("bad_bag", backend="file")
    # ephemeral 亲代节点禁止显式创建持久子 Agent
    with pytest.raises(PersistencePolicyError):
        await eph.create_subagent(
            "test-agent",
            agent_config=AgentConfig(
                persistence=PersistencePolicy(messages="file", state="file", ephemeral=False)
            ),
        )
    # 隐式继承 ephemeral=True
    eph_child = await eph.create_subagent("test-agent")
    assert eph_child._persistence_policy.ephemeral is True
    assert eph_child.node_id not in rt._agent_pool

    # 3. 持久亲代节点创建临时命名子 Agent：不写入持久 _core_state["child_ids"]
    temp_sub = await file_agent.create_subagent(
        "test-agent",
        name="tmp_worker",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="memory", state="memory", ephemeral=True)
        ),
    )
    assert file_agent.child_ids["tmp_worker"] == temp_sub.node_id
    assert "tmp_worker" not in file_agent._core_state["child_ids"]

    # 4. Noop Agent（messages="noop", state="file"）：恢复读恒空、不抛 StorageMissingError
    noop_agent = await rt.create_agent(
        "test-agent",
        agent_id="noop-msg-1",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="noop", state="file")
        ),
    )
    script_provider(provider, text_response("写完即丢"))
    await noop_agent.query("ping")
    noop_agent.state["kept"] = 42
    await noop_agent.destroy()
    noop_rec = await rt.recover_agent("noop-msg-1")
    assert noop_rec._messages == {}
    assert noop_rec.current_head_id is None
    assert noop_rec.state["kept"] == 42

    # 5. recover_agent 固化字段冲突报错
    await file_agent.destroy()
    with pytest.raises(PersistencePolicyError):
        await rt.recover_agent(
            "chat-1",
            agent_config=AgentConfig(persistence=PersistencePolicy(messages="memory", state="file")),
        )

    await rt.shutdown()
    # 关闭后拒绝新操作
    with pytest.raises(RuntimeError):
        await rt.create_agent("test-agent")


async def test_setup_failure_rolls_back_creating_entry_and_allows_retry(tmp_path: Path):
    fail_once = {"flag": True}

    class FlakyAgent(Agent):
        system_prompt = Parsable("flaky")

        async def setup(self, **kwargs):
            self.state["partial"] = "dirty"
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("setup exploded")

    rt = make_runtime(tmp_path)
    add_fake_provider(rt)
    rt.register_agent_type(FlakyAgent, name="flaky")

    with pytest.raises(RuntimeError, match="setup exploded"):
        await rt.create_agent("flaky", agent_id="agent-retry")
    assert "agent-retry" not in rt._agent_pool
    assert "agent-retry" not in rt._nodes
    # 回滚干净：同 id 重试创建必须成功且不留脏数据
    ok = await rt.create_agent("flaky", agent_id="agent-retry")
    assert ok.node_id == "agent-retry"
    assert "agent-retry" in rt._agent_pool
    await rt.shutdown()


async def test_per_turn_barrier_failure_never_reports_completed_and_stops_loop(tmp_path: Path):
    rt = make_runtime(tmp_path)
    provider = add_fake_provider(rt)
    agent = await rt.create_agent(
        "test-agent",
        agent_config=AgentConfig(flush_mode="per_turn"),
    )
    boom = OSError("flush boom")

    async def _fail_flush() -> None:
        raise boom

    agent._tree_store.flush = _fail_flush  # type: ignore[method-assign]
    script_provider(provider, text_response("看似完成但落盘失败"))
    result = await agent.query("hi")
    assert result.status == "error"
    assert agent._persistence_fault is boom
    # _work_loop 感知故障停止消费，后续 query 立即抛出故障而非挂死
    with pytest.raises(OSError) as exc_info:
        await agent.query("second")
    assert exc_info.value is boom
    await rt.shutdown()


async def test_logging_plugin_sinks_and_memory_agent_zero_crash(tmp_path: Path):
    buf = StringIO()
    seen_custom: list[LogRecord] = []

    class _CustomSink:
        name = "custom"

        def emit(self, record: LogRecord) -> None:
            seen_custom.append(record)

        async def start(self) -> None:
            return None

        async def flush(self) -> None:
            return None

        async def close(self) -> None:
            return None

    class LoggedAgent(SimpleAgent):
        async def setup(self, **kwargs):
            await super().setup(**kwargs)
            use_logging(self)

    rt = make_runtime(tmp_path)
    provider = add_fake_provider(rt)
    rt.register_agent_type(LoggedAgent, name="logged")
    rt.install(
        LoggingPlugin(
            level="INFO",
            sinks=[
                ConsoleLogSink(stream=buf, min_level="INFO", fmt="jsonl"),
                StdlibLogSink(),
                _CustomSink(),
            ],
        )
    )
    await rt.start()

    # Memory + ephemeral Agent 启用 use_logging 零崩溃、零磁盘目录
    mem_agent = await rt.create_agent(
        "logged",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="memory", state="memory", ephemeral=True)
        ),
    )
    script_provider(provider, text_response("hello"))
    res = await mem_agent.query("ping")
    assert res.status == "completed"
    assert any(r.hook == "after_turn" and r.agent_id == mem_agent.node_id for r in seen_custom)
    assert "after_turn" in buf.getvalue()

    # 逐 Agent 经 AgentConfig(provides={log_sink_key: ...}) 覆写单实例 sink
    override_buf = StringIO()
    override_agent = await rt.create_agent(
        "logged",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="memory", state="memory", ephemeral=True),
            provides={log_sink_key: ConsoleLogSink(stream=override_buf, min_level="INFO")},
        ),
    )
    script_provider(provider, text_response("override"))
    await override_agent.query("ping2")
    assert override_agent.node_id in override_buf.getvalue()
    await rt.shutdown()


async def test_concurrent_recover_and_stale_creating_cleanup_and_list_degradation(tmp_path: Path):
    """覆盖：并发 recover_agent 串行化只恢复一次、残留 creating 启动清理、
    归档后跨重启拦截同 ID、以及 _list_agent_records 单条故障降级。"""
    from flowing.interfaces import _list_agent_records

    persist = tmp_path / "persist"
    rt = make_runtime(tmp_path, persist=False, persist_dir=persist)
    provider = add_fake_provider(rt)
    a1 = await rt.create_agent("test-agent", agent_id="a1")
    a2 = await rt.create_agent("test-agent", agent_id="a2")
    script_provider(provider, text_response("reply-a1"))
    await a1.query("hi")
    await a1.destroy()
    await a2.destroy()

    # 1. 并发 recover_agent 同一 id 必须串行化，返回同一个活实例
    rec_a, rec_b = await asyncio.gather(rt.recover_agent("a1"), rt.recover_agent("a1"))
    assert rec_a is rec_b

    # 2. 破坏 a2 的 tree.jsonl，_list_agent_records 必须对 a2 单条降级而不拖垮 a1
    (a2._session_dir / "tree.jsonl").write_text("not-json\n", encoding="utf-8")
    records = await _list_agent_records(rt)
    by_id = {r["agent_id"]: r for r in records}
    assert by_id["a1"]["last_reply"] == "reply-a1"
    assert by_id["a2"]["last_reply"] == ""

    # 3. 归档 a1 并重启：同 ID 即使目录已移走仍被 archived 身份墓碑拦截
    file_identity = rt._backend_registry.get("file").storage_identity()
    await rt.archive_agent("a1")
    await rt.shutdown()

    # 人工注入一条前次崩溃遗留的 creating 占坑记录到 agents.jsonl（身份指纹匹配 → 清理）
    stale_entry = AgentPoolEntry(
        agent_id="stale-creating",
        agent_type="test-agent",
        parent_agent_id="runtime-0",
        created_at="2026-01-01T00:00:00+00:00",
        args={},
        persistence=PersistencePolicy(messages="file", state="file"),
        status="creating",
        backend_identities={"file": file_identity},
        location={"session_dir": "stale-creating"},
    )
    # 再注入一条身份指纹不匹配的 creating 占坑记录（绝不可误删目标文件）
    mismatch_entry = AgentPoolEntry(
        agent_id="stale-mismatch",
        agent_type="test-agent",
        parent_agent_id="runtime-0",
        created_at="2026-01-01T00:00:00+00:00",
        args={},
        persistence=PersistencePolicy(messages="file", state="file"),
        status="creating",
        backend_identities={"file": "file:/different/root"},
        location={"session_dir": "stale-mismatch"},
    )
    (persist / "stale-creating").mkdir(parents=True, exist_ok=True)
    (persist / "stale-creating" / "tree.jsonl").write_text(
        '{"type": "meta", "container_version": 2, "payload_version": 1, "agent_id": "stale-creating"}\n',
        encoding="utf-8",
    )
    (persist / "stale-mismatch").mkdir(parents=True, exist_ok=True)
    (persist / "stale-mismatch" / "tree.jsonl").write_text(
        '{"type": "meta", "container_version": 2, "payload_version": 1, "agent_id": "stale-mismatch"}\n',
        encoding="utf-8",
    )
    with open(persist / "agents.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"op": "reserve", "entry": stale_entry.to_dict()}) + "\n")
        f.write(json.dumps({"op": "reserve", "entry": mismatch_entry.to_dict()}) + "\n")

    rt2 = make_runtime(tmp_path, persist=False, persist_dir=persist)
    await rt2.start()
    # 残留 creating 条目均已撤回占坑，身份匹配者已删盘，身份不匹配者未误删盘
    assert "stale-creating" not in rt2._agent_pool
    assert "stale-mismatch" not in rt2._agent_pool
    assert not (persist / "stale-creating" / "tree.jsonl").exists()
    assert (persist / "stale-mismatch" / "tree.jsonl").exists()
    # 归档后的 a1 即使物理目录删除后依然被 archived 墓碑阻止同 ID 重建
    import shutil
    shutil.rmtree(persist / "a1", ignore_errors=True)
    with pytest.raises(ValueError, match="already exists"):
        await rt2.create_agent("test-agent", agent_id="a1")
    await rt2.shutdown()


async def test_file_store_close_waits_for_inflight_io(tmp_path: Path):
    """FileMessageStore.close() 必须等待在途 to_thread IO 真实完成后才返回。"""
    import threading
    import time

    backend = FilePersistenceBackend(tmp_path / "root")
    await backend.start()
    store = backend.open_message_store("a-io")
    await store.initialize()

    entered = threading.Event()
    finished = {"done": False}
    orig_append = store._append_batch_sync

    def _slow_append(chunks):
        entered.set()
        time.sleep(0.08)
        orig_append(chunks)
        finished["done"] = True

    store._append_batch_sync = _slow_append  # type: ignore[method-assign]
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("1", "hi")),), head="1", message_seq=1))
    # 等待写线程进入 _slow_append
    while not entered.is_set():
        await asyncio.sleep(0.005)
    await store.close()
    assert finished["done"] is True
    await backend.close()


async def test_codex_phase1_regressions_session_dir_and_lifecycle(tmp_path: Path):
    """回归：session_dir 独占保护、after_create 失败不删盘、shutdown 拦截在途发布、Workflow 归档与停机。"""
    from flowing.agent import Agent
    from flowing.plugins.workflow import Workflow, WorkflowPlugin

    persist = tmp_path / "persist"
    rt = make_runtime(tmp_path, persist=False, persist_dir=persist)
    rt.install(WorkflowPlugin())

    class BadAfterCreateAgent(Agent):
        model_tag = "fast"

        async def setup(self, **kwargs):
            async def _boom(host, _v=None):
                raise RuntimeError("after_create boom")
            self.hooks.after_create(_boom)

    setup_entered = asyncio.Event()
    release_setup = asyncio.Event()

    class SlowSetupAgent(Agent):
        model_tag = "fast"

        async def setup(self, **kwargs):
            setup_entered.set()
            await release_setup.wait()

    class ChildWorkflow(Workflow):
        async def run(self, **kwargs):
            await self.create_agent("test-agent", agent_id="wf-child")
            return "ok"

    rt.register_agent_type(BadAfterCreateAgent, name="bad-after")
    rt.register_agent_type(SlowSetupAgent, name="slow-setup")
    await rt.start()

    # 1. 同 session_dir 冲突时败者绝不可误删胜者的 tree.jsonl
    winner = await rt.create_agent(
        "test-agent",
        agent_id="win-1",
        agent_config=AgentConfig(session_dir="shared-dir"),
    )
    winner.chain.branch(None, _msg("1", "keep-me"))
    await winner._flush_all_stores()
    with pytest.raises(FileExistsError):
        await rt.create_agent(
            "test-agent",
            agent_id="lose-1",
            agent_config=AgentConfig(session_dir="shared-dir"),
        )
    assert (persist / "shared-dir" / "tree.jsonl").exists()
    snap = await winner._tree_store.load_tree()
    assert {m.id for m in snap.messages} == {"1"}

    # 2. after_create 失败：已发布条目转为 archived（不留悬空 active，也不删盘）
    with pytest.raises(RuntimeError, match="after_create boom"):
        await rt.create_agent("bad-after", agent_id="bad-1")
    assert "bad-1" not in rt._agent_pool
    assert "bad-1" not in rt._nodes
    assert (persist / "bad-1" / "tree.jsonl").exists()

    # 3. Workflow 子 Agent 归档（即使已 destroy 变为 dormant）绝不死锁
    parent = await rt.create_agent("test-agent", agent_id="wf-parent")
    wf = ChildWorkflow(caller=parent, runtime=rt)
    assert await wf.run() == "ok"
    child = rt.get_node("wf-child")
    await child.destroy()  # 变为 dormant
    await rt.archive_agent("wf-parent")
    assert "wf-parent" not in rt._agent_pool
    assert "wf-child" not in rt._agent_pool

    # 4. shutdown() 与在途慢 setup() 并发：shutdown 必须等其退出且禁止发布
    create_task = asyncio.create_task(rt.create_agent("slow-setup", agent_id="slow-1"))
    await setup_entered.wait()
    shutdown_task = asyncio.create_task(rt.shutdown())
    await asyncio.sleep(0.02)
    assert not shutdown_task.done()
    release_setup.set()
    with pytest.raises(RuntimeError, match="CLOSING"):
        await create_task
    await shutdown_task
    assert "slow-1" not in rt._agent_pool


async def test_codex_phase1_regressions_memory_domain_ephemeral_and_logsink(tmp_path: Path):
    """回归：Memory 批次原子回滚、File 单域保护、Workflow 透传 ephemeral、嵌套 tuple 拷贝、FileLogSink 显式 base_dir。"""
    from flowing.plugins.logging import FileLogSink, LogRecord
    from flowing.plugins.workflow import Workflow, WorkflowPlugin

    # 1. MemoryMessageStore 批次中途失败必须原子回滚，不留半截写入
    mem = MemoryPersistenceBackend()
    await mem.start()
    ms = mem.open_message_store("a-atom")
    await ms.initialize()
    ms.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("1", "orig")),), head="1", message_seq=1))
    with pytest.raises(CorruptionError, match="duplicate"):
        ms.commit(
            MessageTreeCommit(
                ops=(AppendMessageOp(_msg("2", "new")), AppendMessageOp(_msg("1", "dup"))),
                head="2",
                message_seq=2,
            )
        )
    snap = await ms.load_tree()
    assert {m.id for m in snap.messages} == {"1"}
    assert snap.current_head_id == "1"
    assert snap.message_seq == 1
    await mem.close()

    # 2. FilePersistenceBackend 同一目录切换 domain_id 必须报 PersistencePolicyError
    root = tmp_path / "domain-root"
    b1 = FilePersistenceBackend(root, domain_id="proj-a", create_root_on_start=True)
    await b1.start()
    await b1.close()
    b2 = FilePersistenceBackend(root, domain_id="proj-b")
    with pytest.raises(PersistencePolicyError, match="domain_id"):
        await b2.start()

    # 3. StateView.get(copy=True) 必须深拷贝 tuple 内嵌套 list
    kv = mem.open_kv_store("agent", "a-kv", "state")
    sv = StateView(kv)
    sv.register("nested", ([1, 2], {"x": 3}))
    got = sv.get("nested", copy=True)
    got[0].append(99)
    assert sv.get("nested")[0] == [1, 2]

    # 4. FileLogSink 显式 base_dir 优先且 buffered 模式 flush 落盘
    custom_dir = tmp_path / "custom-logs"
    sink = FileLogSink(base_dir=custom_dir, buffered=True)
    await sink.start()
    sink.emit(
        LogRecord(
            ts="2026-01-01T00:00:00Z",
            agent_id="a-log",
            level="INFO",
            hook="after_turn",
            value="ok",
        )
    )
    await sink.close()
    log_file = custom_dir / "a-log" / "logging.jsonl"
    assert log_file.exists()
    assert '"after_turn"' in log_file.read_text(encoding="utf-8")

    # 5. Ephemeral Agent → Workflow → Agent 必须继承 ephemeral=True
    rt = make_runtime(tmp_path, persist=False, persist_dir=tmp_path / "eph-persist")
    rt.install(WorkflowPlugin())

    class EphWorkflow(Workflow):
        async def run(self, **kwargs):
            return await self.create_agent("test-agent", agent_id="grandchild")

    await rt.start()
    eph_parent = await rt.create_agent(
        "test-agent",
        agent_id="eph-parent",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="noop", state="noop", ephemeral=True)
        ),
    )
    wf = EphWorkflow(caller=eph_parent, runtime=rt)
    grandchild = await wf.run()
    assert grandchild._persistence_policy.ephemeral is True
    assert grandchild.node_id not in rt._agent_pool
    await rt.shutdown()

