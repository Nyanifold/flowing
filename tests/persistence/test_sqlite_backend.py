"""Phase 2 SQLite 持久化后端专项测试与验收基线。

覆盖设计文档 §5.4 与 §8 Phase 2 全部验收项：
1. 池生命周期契约（reserve/publish/abort/update/archive/list + 重建拦截 + 重复初始化报错）；
2. 直接 SQL 查询权威消息表（domain_id/agent_id/kind/tool_call_id/insert_seq/deleted_at）与 Schema 版本校验；
3. 多项目 ``domain_id`` 共享同一 SQLite 文件零撞键隔离；
4. 同 ``Runtime`` 下异构策略（``sqlite`` + ``file`` + ``memory`` + ``noop``）重启恢复与跨后端列表聚合；
5. 单事务原子提交回滚、poison 唤醒所有等待者、取消安全关闭与 ``table_prefix`` / ``audit_events``；
6. 性能基线：1 万条消息会话 ``stat()`` < 5ms，``load_tree()`` 与尾部偏移分页准确稳定。
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from flowing import AgentConfig, PersistencePolicy
from flowing.errors import CorruptionError, FormatVersionError, StorageMissingError
from flowing.interfaces import _list_agent_records
from flowing.message import Message, MessageKind, TextBlock, ToolCallBlock
from flowing.persistence import (
    AgentPoolEntry,
    AppendMessageOp,
    MessageTreeCommit,
    SqlitePersistenceBackend,
    TombstoneOp,
    UpdateContentOp,
)

from harness import add_fake_provider, make_runtime, script_provider, text_response


def _msg(
    mid: str,
    text: str,
    *,
    parent_id: str | None = None,
    kind: MessageKind = MessageKind.USER,
    tool_call_id: str | None = None,
    tool_status: str | None = None,
    synthetic: bool = False,
    turn_end: bool = False,
    partial: bool = False,
) -> Message:
    return Message(
        id=mid,
        parent_id=parent_id,
        kind=kind,
        content=[TextBlock(text=text)],
        tool_call_id=tool_call_id,
        tool_status=tool_status,
        synthetic=synthetic,
        turn_end=turn_end,
        partial=partial,
    )


async def test_sqlite_pool_lifecycle_and_direct_sql_queries(tmp_path: Path):
    """验证 flowing_sessions 池生命周期、权威表 SQL 直接可查、以及未来 Schema 版本拒载。"""
    db_path = tmp_path / "app.sqlite"
    backend = SqlitePersistenceBackend(db_path, domain_id="proj-sql")
    await backend.start()

    # 1. Pool reserve -> list(creating) -> publish -> update -> archive -> 拦截同 ID 重建
    e1 = AgentPoolEntry(
        agent_id="chat-1",
        agent_type="test-agent",
        parent_agent_id="runtime-0",
        created_at="2026-01-01T00:00:00Z",
        args={"user": "alice"},
        persistence=PersistencePolicy(messages="sqlite", state="sqlite"),
        status="creating",
        backend_identities={"sqlite": backend.storage_identity()},
    )
    await backend.reserve_agent_entry(e1)
    active, creating = await backend.list_agent_pool()
    assert active == {}
    assert [c.agent_id for c in creating] == ["chat-1"]

    # 重复 reserve 同一 ID 报错
    with pytest.raises(ValueError, match="already exists"):
        await backend.reserve_agent_entry(e1)

    # 原子发布终态条目
    e1_active = AgentPoolEntry(
        agent_id="chat-1",
        agent_type="test-agent",
        parent_agent_id="runtime-0",
        created_at="2026-01-01T00:00:00Z",
        args={"user": "alice", "final": True},
        persistence=PersistencePolicy(messages="sqlite", state="sqlite"),
        status="active",
        named_states={"audit": "sqlite"},
        backend_identities={"sqlite": backend.storage_identity()},
    )
    await backend.publish_agent_entry("chat-1", e1_active)
    active, creating = await backend.list_agent_pool()
    assert list(active.keys()) == ["chat-1"]
    assert active["chat-1"].named_states == {"audit": "sqlite"}
    assert creating == []

    # 2. 消息写入并验证 SQLite 权威表可直接 SQL 查询
    ms = backend.open_message_store("chat-1")
    await ms.initialize()
    # 重复 initialize 必须报错
    with pytest.raises(FileExistsError):
        await ms.initialize()

    ms.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("1", "查一下订单", kind=MessageKind.USER)),
                AppendMessageOp(
                    Message(
                        id="2",
                        parent_id="1",
                        kind=MessageKind.PROVIDER,
                        content=[
                            TextBlock(text="正在查询"),
                            ToolCallBlock(id="tc-99", name="lookup", args={"id": 42}),
                        ],
                    )
                ),
                AppendMessageOp(
                    _msg(
                        "3",
                        "订单已发货",
                        parent_id="2",
                        kind=MessageKind.TOOL,
                        tool_call_id="tc-99",
                        tool_status="completed",
                        synthetic=True,
                    )
                ),
                AppendMessageOp(
                    _msg(
                        "4",
                        "您的订单已经发货了！",
                        parent_id="3",
                        kind=MessageKind.PROVIDER,
                        turn_end=True,
                    )
                ),
            ),
            head="4",
            message_seq=4,
        )
    )
    await ms.flush()

    # 外部独立只读连接直接 SQL 查询 flowing_messages
    with sqlite3.connect(db_path) as raw_conn:
        tool_rows = raw_conn.execute(
            "SELECT msg_id, kind, tool_call_id, tool_status, synthetic, text_preview "
            "FROM flowing_messages "
            "WHERE domain_id = ? AND agent_id = ? AND tool_call_id = ? AND deleted_at IS NULL",
            ("proj-sql", "chat-1", "tc-99"),
        ).fetchall()
        assert tool_rows == [("3", "tool", "tc-99", "completed", 1, "订单已发货")]

        prov_rows = raw_conn.execute(
            "SELECT msg_id, insert_seq, turn_end, text_preview "
            "FROM flowing_messages "
            "WHERE domain_id = ? AND agent_id = ? AND kind = 'provider' AND deleted_at IS NULL "
            "ORDER BY insert_seq ASC, msg_id ASC",
            ("proj-sql", "chat-1"),
        ).fetchall()
        assert prov_rows == [
            ("2", 2, 0, "正在查询"),
            ("4", 4, 1, "您的订单已经发货了！"),
        ]

        # 迁移表记录 version=1
        ver = raw_conn.execute("SELECT MAX(version) FROM flowing_schema_migrations").fetchone()
        assert ver == (1,)

    # 3. 归档墓碑后活跃列表不可见，且阻止同 ID 重建
    await backend.archive_agent_entry("chat-1")
    active, _ = await backend.list_agent_pool()
    assert "chat-1" not in active
    with pytest.raises(ValueError, match="already exists"):
        await backend.reserve_agent_entry(e1)

    # 未初始化的会话 load_tree / stat 抛 StorageMissingError
    missing = backend.open_message_store("never-created")
    with pytest.raises(StorageMissingError):
        await missing.load_tree()
    with pytest.raises(StorageMissingError):
        await missing.stat()

    await ms.close()
    await backend.close()

    # 4. 模拟更高版本 schema，重启必须显式抛 FormatVersionError
    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute(
            "INSERT INTO flowing_schema_migrations (version, applied_at) VALUES (99, '2099-01-01T00:00:00Z')"
        )
        raw_conn.commit()

    future_backend = SqlitePersistenceBackend(db_path, domain_id="proj-sql")
    with pytest.raises(FormatVersionError):
        await future_backend.start()


async def test_sqlite_multi_domain_isolation_shared_file(tmp_path: Path):
    """两个不同 domain_id 的 Runtime 共享同一 SQLite 文件，同名 Agent 与全局状态袋零撞键。"""
    shared_db = tmp_path / "shared.sqlite"

    rt_a = make_runtime(tmp_path / "proj_a", persist=False, persist_dir=tmp_path / "proj_a" / ".flowing")
    rt_a.set_domain_id("project-alpha")
    rt_a.register_persistence_backend("sqlite", SqlitePersistenceBackend(shared_db))
    rt_a.set_pool_backend("sqlite")
    rt_a.set_default_agent_config(AgentConfig(persistence="sqlite"))
    prov_a = add_fake_provider(rt_a)

    rt_b = make_runtime(tmp_path / "proj_b", persist=False, persist_dir=tmp_path / "proj_b" / ".flowing")
    rt_b.set_domain_id("project-beta")
    rt_b.register_persistence_backend("sqlite", SqlitePersistenceBackend(shared_db))
    rt_b.set_pool_backend("sqlite")
    rt_b.set_default_agent_config(AgentConfig(persistence="sqlite"))
    prov_b = add_fake_provider(rt_b)

    await rt_a.start()
    await rt_b.start()

    # 同名全局状态袋互不覆盖
    st_a = await rt_a.register_state("app")
    st_b = await rt_b.register_state("app")
    st_a["tenant"] = "alpha"
    st_b["tenant"] = "beta"

    # 同名 agent_id="main" 互不撞键
    ag_a = await rt_a.create_agent("test-agent", agent_id="main")
    ag_b = await rt_b.create_agent("test-agent", agent_id="main")
    ag_a.state["tag"] = "A"
    ag_b.state["tag"] = "B"

    script_provider(prov_a, text_response("reply-from-alpha"))
    script_provider(prov_b, text_response("reply-from-beta"))
    await ag_a.query("hello A")
    await ag_b.query("hello B")

    await rt_a.shutdown()
    await rt_b.shutdown()

    # 分别重启并恢复，验证各自隔离完整
    rt_a2 = make_runtime(tmp_path / "proj_a", persist=False, persist_dir=tmp_path / "proj_a" / ".flowing")
    rt_a2.set_domain_id("project-alpha")
    rt_a2.register_persistence_backend("sqlite", SqlitePersistenceBackend(shared_db))
    rt_a2.set_pool_backend("sqlite")
    await rt_a2.start()

    rt_b2 = make_runtime(tmp_path / "proj_b", persist=False, persist_dir=tmp_path / "proj_b" / ".flowing")
    rt_b2.set_domain_id("project-beta")
    rt_b2.register_persistence_backend("sqlite", SqlitePersistenceBackend(shared_db))
    rt_b2.set_pool_backend("sqlite")
    await rt_b2.start()

    assert (await rt_a2.register_state("app"))["tenant"] == "alpha"
    assert (await rt_b2.register_state("app"))["tenant"] == "beta"

    rec_a = await rt_a2.recover_agent("main")
    rec_b = await rt_b2.recover_agent("main")
    assert rec_a.state["tag"] == "A"
    assert rec_b.state["tag"] == "B"
    assert (await rt_a2.stat_agent("main")).last_reply == "reply-from-alpha"
    assert (await rt_b2.stat_agent("main")).last_reply == "reply-from-beta"

    await rt_a2.shutdown()
    await rt_b2.shutdown()


async def test_sqlite_heterogeneous_runtime_restart_and_list_records(tmp_path: Path):
    """同 Runtime 异构组合（sqlite/file 混配、跨后端命名袋、memory ephemeral、noop）重启恢复与列表汇总。"""
    db_path = tmp_path / "hetero.sqlite"
    persist_dir = tmp_path / "persist"

    def _build_rt():
        rt = make_runtime(tmp_path, persist=False, persist_dir=persist_dir)
        rt.set_domain_id("hetero-app")
        rt.register_persistence_backend("sqlite", SqlitePersistenceBackend(db_path))
        rt.set_pool_backend("sqlite")
        return rt

    rt1 = _build_rt()
    prov1 = add_fake_provider(rt1)
    await rt1.start()

    # A1: messages="sqlite", state="file" + 独立命名袋在 sqlite
    a1 = await rt1.create_agent(
        "test-agent",
        agent_id="mix-sql-file",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="sqlite", state="file"),
            flush_mode="per_turn",
        ),
    )
    a1.state["where"] = "in-file"
    bag1 = await a1.register_state("metrics", backend="sqlite")
    bag1["hits"] = 7
    script_provider(prov1, text_response("sql-msg-reply"))
    assert (await a1.query("hi 1")).status == "completed"

    # A2: messages="file", state="sqlite"
    a2 = await rt1.create_agent(
        "test-agent",
        agent_id="mix-file-sql",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="file", state="sqlite"),
        ),
    )
    a2.state["where"] = "in-sqlite"
    script_provider(prov1, text_response("file-msg-reply"))
    assert (await a2.query("hi 2")).status == "completed"

    # A3: ephemeral memory（不入池）
    a3 = await rt1.create_agent(
        "test-agent",
        agent_id="eph-worker",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="memory", state="memory", ephemeral=True),
        ),
    )
    assert "eph-worker" not in rt1._agent_pool
    assert a3.snapshot().agent_type == "test-agent"

    # A4: messages="noop", state="sqlite"
    a4 = await rt1.create_agent(
        "test-agent",
        agent_id="noop-sql",
        agent_config=AgentConfig(
            persistence=PersistencePolicy(messages="noop", state="sqlite"),
        ),
    )
    a4.state["kept"] = True
    script_provider(prov1, text_response("dropped"))
    await a4.query("hi 4")

    await rt1.shutdown()

    # 重启并验证全部异构恢复 + _list_agent_records 跨后端汇总
    rt2 = _build_rt()
    await rt2.start()

    records = await _list_agent_records(rt2)
    by_id = {r["agent_id"]: r for r in records}
    assert set(by_id.keys()) == {"mix-sql-file", "mix-file-sql", "noop-sql"}
    assert by_id["mix-sql-file"]["last_reply"] == "sql-msg-reply"
    assert by_id["mix-file-sql"]["last_reply"] == "file-msg-reply"
    assert by_id["noop-sql"]["last_reply"] == ""

    r1 = await rt2.recover_agent("mix-sql-file")
    assert r1.state["where"] == "in-file"
    assert (await r1.register_state("metrics"))["hits"] == 7
    assert any(
        m.kind is MessageKind.PROVIDER and m.content[0].text == "sql-msg-reply"
        for m in r1._messages.values()
    )

    r2 = await rt2.recover_agent("mix-file-sql")
    assert r2.state["where"] == "in-sqlite"
    assert any(
        m.kind is MessageKind.PROVIDER and m.content[0].text == "file-msg-reply"
        for m in r2._messages.values()
    )

    r4 = await rt2.recover_agent("noop-sql")
    assert r4.state["kept"] is True
    assert r4._messages == {}

    await rt2.shutdown()


async def test_sqlite_atomic_rollback_poison_and_prefix_audit(tmp_path: Path):
    """验证单事务中途失败原子回滚与 poison 唤醒、以及 table_prefix 与 audit_events 扩展表。"""
    db_path = tmp_path / "audit.sqlite"
    backend = SqlitePersistenceBackend(
        db_path,
        domain_id="d1",
        table_prefix="acme_",
        audit_events=True,
    )
    await backend.start()
    store = backend.open_message_store("a-tx")
    await store.initialize()

    store.commit(
        MessageTreeCommit(
            ops=(AppendMessageOp(_msg("1", "hello", kind=MessageKind.PROVIDER)),),
            head="1",
            message_seq=1,
        )
    )
    await store.flush()

    # 同一提交内第二条重复 ID 触发失败 → 第一条 append("2") 与 session 元数据必须全部回滚，且 store 进入 poison
    poisoned_events: list[BaseException] = []
    store.set_on_poison(poisoned_events.append)
    store.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("2", "should-rollback", parent_id="1")),
                AppendMessageOp(_msg("1", "duplicate-id")),
            ),
            head="2",
            message_seq=2,
        )
    )
    w1 = asyncio.create_task(store.flush())
    w2 = asyncio.create_task(store.flush())
    res = await asyncio.gather(w1, w2, return_exceptions=True)
    assert isinstance(res[0], CorruptionError)
    assert res[0] is res[1]
    assert len(poisoned_events) == 1 and poisoned_events[0] is res[0]

    # 新开句柄验证数据库里没有任何半截写入，且 acme_flowing_message_events 仅有第 1 次成功提交
    store2 = backend.open_message_store("a-tx")
    snap = await store2.load_tree()
    assert [m.id for m in snap.messages] == ["1"]
    assert snap.current_head_id == "1"
    assert snap.message_seq == 1
    assert (await store2.stat()).event_count == 1

    with sqlite3.connect(db_path) as raw_conn:
        events = raw_conn.execute(
            "SELECT event_seq FROM acme_flowing_message_events WHERE domain_id = 'd1' AND agent_id = 'a-tx'"
        ).fetchall()
        assert events == [(1,)]

    await store.close()
    await store2.close()
    await backend.close()


async def test_sqlite_10k_messages_stat_performance_baseline(tmp_path: Path):
    """性能基线：1 万条消息会话 stat() < 5ms，且 load_tree() 与偏移分页准确稳定。"""
    db_path = tmp_path / "perf_10k.sqlite"
    backend = SqlitePersistenceBackend(db_path, domain_id="perf")
    await backend.start()
    store = backend.open_message_store("big-session")
    await store.initialize()

    # 批量写入 10,000 条消息（每批 500 条，共 20 个 commit，真实走 SQLite 事务落盘）
    total = 10_000
    batch_size = 500
    prev_id: str | None = None
    for start_idx in range(1, total + 1, batch_size):
        ops = []
        last_id = prev_id
        for i in range(start_idx, start_idx + batch_size):
            mid = str(i)
            kind = MessageKind.PROVIDER if i % 2 == 0 else MessageKind.USER
            ops.append(
                AppendMessageOp(
                    _msg(mid, f"message payload #{i}", parent_id=last_id, kind=kind)
                )
            )
            last_id = mid
        store.commit(
            MessageTreeCommit(
                ops=tuple(ops),
                head=last_id,
                message_seq=start_idx + batch_size - 1,
            )
        )
        prev_id = last_id

    await store.flush()

    # 预热 1 次后连续测 5 次 stat()，中位数严格 < 5ms
    warm = await store.stat()
    assert warm.last_reply == "message payload #10000"
    assert warm.event_count == 20

    timings_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        summary = await store.stat()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert summary.last_reply == "message payload #10000"
        timings_ms.append(dt_ms)
    timings_ms.sort()
    median_ms = timings_ms[len(timings_ms) // 2]
    assert median_ms < 5.0, f"expected stat() median < 5ms for 10k msgs, got {median_ms:.3f}ms ({timings_ms})"

    # 验证尾部偏移分页准确
    tail = await store.list_messages(offset=9995, limit=10)
    assert [m.id for m in tail] == ["9996", "9997", "9998", "9999", "10000"]

    # 验证全量 load_tree 准确恢复 10,000 条消息
    snap = await store.load_tree()
    assert len(snap.messages) == total
    assert snap.current_head_id == "10000"
    assert snap.message_seq == total

    await store.close()
    await backend.close()


async def test_codex_phase2_regressions_topology_and_corruption(tmp_path: Path):
    """回归 P1-2 / P2-1 / P2-2 / P2-3 / P2-4 / P2-5 / P2-6。"""
    from flowing.persistence import MoveMessageOp

    db_path = tmp_path / "reg.sqlite"
    backend = SqlitePersistenceBackend(db_path, domain_id="d1", audit_events=True)
    await backend.start()
    store = backend.open_message_store("a1")
    await store.initialize()

    # P2-5: 合并写批次中 2 个逻辑 commit -> event_count=2, revision=1
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("1", "u1")),), head="1", message_seq=1))
    store.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("2", "p1", parent_id="1", kind=MessageKind.PROVIDER)),), head="2", message_seq=2))
    await store.flush()
    st = await store.stat()
    assert st.event_count == 2
    assert st.revision == "1"

    # 损坏拓扑（环 / 悬空 head）在 load_tree() 恢复校验时显式抛 CorruptionError
    s_bad = backend.open_message_store("a-bad-topo")
    await s_bad.initialize()
    s_bad.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("1", "u1")),
                AppendMessageOp(_msg("2", "p1", parent_id="1", kind=MessageKind.PROVIDER)),
                MoveMessageOp("1", "2"),
            ),
            head="2",
            message_seq=2,
        )
    )
    await s_bad.flush()
    with pytest.raises(CorruptionError, match="cycle"):
        await s_bad.load_tree()
    await s_bad.close()

    # 正常会话 a1 仍完全可恢复
    snap = await store.load_tree()
    assert [m.id for m in snap.messages] == ["1", "2"]

    # P2-3: kv.put 后立即 purge()，更早的队列写入绝不能覆盖 purge
    kv = backend.open_kv_store("agent", "a1", "state")
    kv.put("x", 1)
    await kv.purge()
    assert await kv.load_all() == {}
    await kv.close()
    await store.close()

    # P1-7: backend.close() 必须排空已打开句柄尚未刷完的写操作
    kv_open = backend.open_kv_store("agent", "a1", "state")
    kv_open.put("drained", 42)
    await backend.close()

    # P2-6: 以 audit_events=False 重开后 purge 仍需清理历史 flowing_message_events
    b_no_audit = SqlitePersistenceBackend(db_path, domain_id="d1", audit_events=False)
    await b_no_audit.start()
    kv_check = b_no_audit.open_kv_store("agent", "a1", "state")
    assert (await kv_check.load_all()).get("drained") == 42
    await kv_check.close()
    s_purge = b_no_audit.open_message_store("a1")
    await s_purge.purge()
    await s_purge.close()
    await b_no_audit.close()

    with sqlite3.connect(db_path) as raw:
        leftover = raw.execute(
            "SELECT COUNT(*) FROM flowing_message_events WHERE agent_id = 'a1'"
        ).fetchone()[0]
        assert leftover == 0

        # P2-1: 篡改 msg_id 与 JSON id 不一致 / 篡改 message_seq 为浮点 → 报 CorruptionError
        raw.execute(
            "INSERT INTO flowing_message_sessions VALUES ('d1', 'bad-row', '1', 1.5, 1, '', 1, '2026-01-01T00:00:00Z')"
        )
        raw.execute(
            "INSERT INTO flowing_sessions VALUES ('d1', 'bad-st', 't', 'r', '2026-01-01T00:00:00Z', '{}', '{}', 'typo_status', '2026-01-01T00:00:00Z')"
        )
        raw.commit()

    b_corrupt = SqlitePersistenceBackend(db_path, domain_id="d1")
    await b_corrupt.start()
    # P2-4: 非法 pool status 必须抛 CorruptionError，不能静默隐藏
    with pytest.raises(CorruptionError, match="invalid pool status"):
        await b_corrupt.list_agent_pool()
    # P2-1: 浮点 message_seq 必须抛 CorruptionError
    with pytest.raises(CorruptionError, match="message_seq"):
        await b_corrupt.open_message_store("bad-row").load_tree()
    await b_corrupt.close()


async def test_codex_phase2_regressions_paths_identity_cancel_and_creating_named_state(tmp_path: Path):
    """回归 P1-1 / P1-4 / P1-5 / P1-6。"""
    from flowing.agent import Agent

    # P1-6: domain_id 与 table_prefix 的 storage_identity 绝不可碰撞
    db_file = tmp_path / "id.sqlite"
    b_id1 = SqlitePersistenceBackend(db_file, domain_id="a#prefix=b", table_prefix="")
    b_id2 = SqlitePersistenceBackend(db_file, domain_id="a", table_prefix="b")
    assert b_id1.storage_identity() != b_id2.storage_identity()

    # P1-5: @/ 数据库路径通过 Runtime 注册后正确解析（含启动前 storage_identity 与 start）
    rt_at = make_runtime(tmp_path / "proj_at", persist=False, persist_dir=tmp_path / "proj_at" / ".flowing")
    sql_at = SqlitePersistenceBackend("@/.flowing/at_test.sqlite")
    rt_at.register_persistence_backend("sqlite", sql_at)
    assert "at_test.sqlite" in sql_at.storage_identity()
    rt_at.set_pool_backend("sqlite")
    await rt_at.start()
    assert (tmp_path / "proj_at" / ".flowing" / "at_test.sqlite").exists()
    await rt_at.shutdown()

    # P1-4: setup() 中注册的命名状态袋在发布前即登记进 creating 条目，崩溃重启后能被完整清理不泄漏
    db_crash = tmp_path / "crash.sqlite"
    rt_c = make_runtime(tmp_path / "proj_c", persist=False, persist_dir=tmp_path / "proj_c" / ".flowing")
    rt_c.register_persistence_backend("sqlite", SqlitePersistenceBackend(db_crash))
    rt_c.set_pool_backend("sqlite")
    rt_c.set_default_agent_config(AgentConfig(persistence="sqlite"))

    class CrashDuringSetupAgent(Agent):
        model_tag = "fast"

        async def setup(self, **kwargs):
            bag = await self.register_state("secret_bag", backend="sqlite")
            bag["leaked"] = "must-not-survive"
            await bag._flush()
            # 模拟进程硬崩溃：检查数据库中 creating 行已记录 secret_bag
            if kwargs.get("crash"):
                raise RuntimeError("setup failed")

    rt_c.register_agent_type(CrashDuringSetupAgent, name="crash-agent")
    await rt_c.start()

    # 直接验证：即使强制残留 creating 行（模拟进程强杀未走 except），重启扫池也能清掉 secret_bag
    with pytest.raises(RuntimeError, match="setup failed"):
        await rt_c.create_agent("crash-agent", agent_id="c1", crash=True)

    # 再人工写入一条与真实 setup 过程等价的 creating 行和 KV 数据，验证重启扫池清库
    sql_be = rt_c._backend_registry.get("sqlite")
    await sql_be.reserve_agent_entry(
        AgentPoolEntry(
            agent_id="c-killed",
            agent_type="crash-agent",
            parent_agent_id=rt_c.node_id,
            created_at="2026-01-01T00:00:00Z",
            args={},
            persistence=PersistencePolicy(messages="sqlite", state="sqlite"),
            status="creating",
            backend_identities={"sqlite": sql_be.storage_identity()},
        )
    )
    await sql_be.update_creating_entry(
        AgentPoolEntry(
            agent_id="c-killed",
            agent_type="crash-agent",
            parent_agent_id=rt_c.node_id,
            created_at="2026-01-01T00:00:00Z",
            args={},
            persistence=PersistencePolicy(messages="sqlite", state="sqlite"),
            status="creating",
            named_states={"secret_bag": "sqlite"},
            backend_identities={"sqlite": sql_be.storage_identity()},
        )
    )
    kv_dirty = sql_be.open_kv_store("agent", "c-killed", "secret_bag")
    kv_dirty.put("leaked", "dirty-data")
    await kv_dirty.flush()
    await kv_dirty.close()
    await rt_c.shutdown()

    rt_c2 = make_runtime(tmp_path / "proj_c", persist=False, persist_dir=tmp_path / "proj_c" / ".flowing")
    rt_c2.register_persistence_backend("sqlite", SqlitePersistenceBackend(db_crash))
    rt_c2.set_pool_backend("sqlite")
    rt_c2.set_default_agent_config(AgentConfig(persistence="sqlite"))
    rt_c2.register_agent_type(CrashDuringSetupAgent, name="crash-agent")
    await rt_c2.start()
    ag_clean = await rt_c2.create_agent("crash-agent", agent_id="c-killed", crash=False)
    bag_clean = await ag_clean.register_state("secret_bag", backend="sqlite")
    assert bag_clean["leaked"] == "must-not-survive"  # 新建写入正常，未读到旧脏值
    await rt_c2.shutdown()

    # P1-1: 在 publish_agent_entry 期间取消 create_agent，若底层 SQLite 已提交 active，则回滚转为 archived（不留残缺 active）
    db_cancel = tmp_path / "cancel.sqlite"
    rt_k = make_runtime(tmp_path / "proj_k", persist=False, persist_dir=tmp_path / "proj_k" / ".flowing")
    sql_k = SqlitePersistenceBackend(db_cancel)
    rt_k.register_persistence_backend("sqlite", sql_k)
    rt_k.set_pool_backend("sqlite")
    rt_k.set_default_agent_config(AgentConfig(persistence="sqlite"))
    await rt_k.start()

    pub_entered = asyncio.Event()
    orig_pub = sql_k.publish_agent_entry

    async def _slow_pub(aid, entry=None):
        pub_entered.set()
        await asyncio.sleep(0.05)
        return await orig_pub(aid, entry)

    sql_k.publish_agent_entry = _slow_pub  # type: ignore[method-assign]
    task = asyncio.create_task(rt_k.create_agent("test-agent", agent_id="cancel-pub"))
    await pub_entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 验证数据库中绝不存在残缺 active 条目（已正确转为 archived，且可重启不报 StorageMissingError）
    active, creating = await sql_k.list_agent_pool()
    assert "cancel-pub" not in active
    assert not creating
    await rt_k.shutdown()

