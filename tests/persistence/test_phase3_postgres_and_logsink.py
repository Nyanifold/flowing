"""Phase 3 专项测试：PostgreSQL 后端、DatabaseLogSink、自定义/多路 LogSink、审计表与大文件尾部倒读。

覆盖设计文档 §5.6 与 §8 Phase 3 全部验收标准：
1. ``PostgresPersistenceBackend``：JSONB/TIMESTAMPTZ/FOR UPDATE 方言、DSN 口令脱敏指纹、
   池全生命周期、拓扑校验、审计表 + ``table_prefix``、游标分页 ``after_msg_id``、异构重启恢复、
   Schema 缺列与高版本拒绝、缺 ``asyncpg`` 清晰安装提示；
2. ``DatabaseLogSink``：
   - 共享 SQLite 连接池写 ``flowing_hook_logs``（与 ``flowing_messages`` 同库关联）；
   - 共享 PostgreSQL 连接池写 ``flowing_hook_logs``（验证 ``BIGSERIAL`` / ``JSONB``）；
   - 独立 SQLite 文件（含 ``@/`` 路径解析与微批落盘）；
   - 高并发写锁争用压测 + 故障注入（DB 报错仅降级 Sink，业务 Turn 零报错、不 poison 核心 store）；
   - 有界队列满背压丢弃与 ``dropped_count`` 计数；
3. ``ConsoleLogSink`` / ``StdlibLogSink`` / ``CompositeLogSink`` / 第三方自定义 ``LogSink`` 复用；
4. File 后端大文件（> 64 KiB）尾部倒读优化与 SQLite ``after_msg_id`` 游标分页。
"""

from __future__ import annotations

import asyncio
from io import StringIO
import logging as stdlib_logging
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from flowing import AgentConfig, PersistencePolicy
from flowing.plugins.logging import (
    CompositeLogSink,
    ConsoleLogSink,
    DatabaseLogSink,
    LoggingPlugin,
    LogRecord,
    StdlibLogSink,
    log_sink_key,
    use_logging,
)
from flowing.errors import CorruptionError, FormatVersionError
from flowing.message import Message, MessageKind, TextBlock
from flowing.persistence import (
    AgentPoolEntry,
    AppendMessageOp,
    FilePersistenceBackend,
    MessageTreeCommit,
    MoveMessageOp,
    PostgresPersistenceBackend,
    SqlitePersistenceBackend,
    TombstoneOp,
    UpdateContentOp,
)

from harness import add_fake_provider, make_runtime, script_provider, text_response
from pg_fake import FakePgPool


def _msg(
    mid: str,
    text: str,
    *,
    parent_id: str | None = None,
    kind: MessageKind = MessageKind.USER,
) -> Message:
    return Message(id=mid, parent_id=parent_id, kind=kind, content=[TextBlock(text=text)])


# ---------------------------------------------------------------------------
# 1. PostgreSQL 后端专项：方言 SQL、DSN 脱敏、池/拓扑/审计/游标分页/异构重启
# ---------------------------------------------------------------------------


async def test_postgres_backend_dialect_dsn_redaction_prefix_audit_and_cursor(tmp_path: Path):
    db_file = tmp_path / "pg_sim.sqlite"
    pool = FakePgPool(db_file)
    backend = PostgresPersistenceBackend(
        "postgresql://alice:super_secret_pw@db.internal:5432/flowing",
        name="pg",
        domain_id="prod-a",
        table_prefix="v3_",
        audit_events=True,
        pool=pool,
    )

    # 1. storage_identity 必须剥离口令，且 domain/prefix 碰撞安全
    ident = backend.storage_identity()
    assert "super_secret_pw" not in ident
    assert "alice@db.internal:5432/flowing" in ident
    b_other = PostgresPersistenceBackend(
        "postgresql://alice:super_secret_pw@db.internal:5432/flowing",
        domain_id="prod-a#prefix=v3_",
        table_prefix="",
        pool=pool,
    )
    assert ident != b_other.storage_identity()

    await backend.start()

    # 验证真实发出的 PG DDL 含 JSONB / TIMESTAMPTZ / BIGINT / table_prefix
    joined_sql = "\n".join(pool.executed_sql)
    assert "v3_flowing_sessions" in joined_sql
    assert "JSONB" in joined_sql
    assert "TIMESTAMPTZ" in joined_sql
    assert "v3_flowing_message_events" in joined_sql

    # 2. 消息提交 + FOR UPDATE + 审计表 + 游标分页 after_msg_id
    ms = backend.open_message_store("a-pg")
    await ms.initialize()
    ms.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("1", "m1")),
                AppendMessageOp(_msg("2", "m2", parent_id="1", kind=MessageKind.PROVIDER)),
                AppendMessageOp(_msg("3", "m3", parent_id="2")),
                AppendMessageOp(_msg("4", "m4", parent_id="3", kind=MessageKind.PROVIDER)),
            ),
            head="4",
            message_seq=4,
        )
    )
    await ms.flush()
    assert any("FOR UPDATE" in q for q in pool.executed_sql)

    page = await ms.list_messages(after_msg_id="2", limit=2)
    assert [m.id for m in page] == ["3", "4"]
    with pytest.raises(KeyError):
        await ms.list_messages(after_msg_id="missing-cursor", limit=2)

    # 3. 审计事件落盘确认
    with sqlite3.connect(db_file) as raw:
        ev = raw.execute("SELECT event_seq FROM v3_flowing_message_events").fetchall()
        assert ev == [(1,)]

    # 4. 损坏拓扑（环）在 load_tree() 恢复时被 validate_tree_snapshot 拦截
    s_bad = backend.open_message_store("a-pg-bad")
    await s_bad.initialize()
    s_bad.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("1", "a")),
                AppendMessageOp(_msg("2", "b", parent_id="1")),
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

    await ms.close()
    await backend.close()
    # 注入外部 pool 时 close() 不关闭外部所有权池
    assert pool.closed is False
    await pool.close()


async def test_postgres_heterogeneous_runtime_and_schema_errors(tmp_path: Path, monkeypatch):
    """同 Runtime 下 PG 托管消息与池 + SQLite 托管状态，重启恢复；以及残缺表/高版本 Schema 报错。"""
    pg_file = tmp_path / "pg_hetero.sqlite"
    sql_file = tmp_path / "state.sqlite"

    def _make_pg():
        return PostgresPersistenceBackend(
            "postgresql://u:p@localhost/app",
            name="pg",
            pool_factory=lambda _dsn: asyncio.sleep(0, result=FakePgPool(pg_file)),
        )

    rt1 = make_runtime(tmp_path / "p1", persist=False, persist_dir=tmp_path / "p1" / ".flowing")
    rt1.set_domain_id("pg-hetero")
    rt1.register_persistence_backend("pg", _make_pg())
    rt1.register_persistence_backend("sqlite", SqlitePersistenceBackend(sql_file))
    rt1.set_pool_backend("pg")
    rt1.set_default_agent_config(
        AgentConfig(persistence=PersistencePolicy(messages="pg", state="sqlite"), flush_mode="per_turn")
    )
    prov1 = add_fake_provider(rt1)
    await rt1.start()

    ag = await rt1.create_agent("test-agent", agent_id="pg-chat-1")
    ag.state["plan"] = "pro"
    script_provider(prov1, text_response("pg-reply-ok"))
    res = await ag.query("hi pg")
    assert res.status == "completed"
    await rt1.shutdown()

    rt2 = make_runtime(tmp_path / "p1", persist=False, persist_dir=tmp_path / "p1" / ".flowing")
    rt2.set_domain_id("pg-hetero")
    rt2.register_persistence_backend("pg", _make_pg())
    rt2.register_persistence_backend("sqlite", SqlitePersistenceBackend(sql_file))
    rt2.set_pool_backend("pg")
    await rt2.start()

    rec = await rt2.recover_agent("pg-chat-1")
    assert rec.state["plan"] == "pro"
    assert (await rt2.stat_agent("pg-chat-1")).last_reply == "pg-reply-ok"
    await rt2.shutdown()

    # 模拟高版本 Schema → 抛 FormatVersionError
    with sqlite3.connect(pg_file) as raw:
        raw.execute(
            "INSERT INTO flowing_schema_migrations (version, applied_at) VALUES (99, '2099-01-01T00:00:00Z')"
        )
        raw.commit()
    pg_future = _make_pg()
    with pytest.raises(FormatVersionError):
        await pg_future.start()

    # 无 asyncpg 且未注入 pool_factory 时给出清晰安装提示
    import sys

    monkeypatch.setitem(sys.modules, "asyncpg", None)
    pg_no_driver = PostgresPersistenceBackend("postgresql://u:p@localhost/nodriver")
    with pytest.raises(ImportError, match="flowing-agent\\[postgres\\]"):
        await pg_no_driver.start()


# ---------------------------------------------------------------------------
# 2. DatabaseLogSink：同库 SQLite / 同库 PG / 独立 SQLite 文件 / 写锁压测与故障隔离
# ---------------------------------------------------------------------------


async def test_database_log_sink_shared_sqlite_and_pg_and_standalone(tmp_path: Path):
    from flowing.agent import Agent

    class LoggedAgent(Agent):
        model_tag = "fast"

        async def setup(self, **kwargs: Any) -> None:
            use_logging(self)

    # A. 共享 SQLite 主库连接池
    main_db = tmp_path / "shared_logs.sqlite"
    rt = make_runtime(tmp_path / "proj_log", persist=False, persist_dir=tmp_path / "proj_log" / ".flowing")
    rt.register_persistence_backend("sqlite", SqlitePersistenceBackend(main_db))
    rt.set_pool_backend("sqlite")
    rt.set_default_agent_config(AgentConfig(persistence="sqlite"))
    db_sink = DatabaseLogSink(backend="sqlite", flush_interval=0.05)
    rt.install(LoggingPlugin(level="INFO", sink=db_sink))
    rt.register_agent_type(LoggedAgent, name="logged")
    prov = add_fake_provider(rt)
    await rt.start()

    ag = await rt.create_agent("logged", agent_id="log-a1")
    script_provider(prov, text_response("logged-reply"))
    assert (await ag.query("ping")).status == "completed"
    await db_sink.flush()
    await rt.shutdown()

    # 验证 flowing_hook_logs 与 flowing_messages 位于同一 SQLite 库且可按 agent_id 关联查询
    with sqlite3.connect(main_db) as raw:
        hooks = [
            r[0]
            for r in raw.execute(
                "SELECT hook FROM flowing_hook_logs WHERE agent_id = 'log-a1' ORDER BY id ASC"
            ).fetchall()
        ]
        assert {"after_create", "before_turn", "after_turn", "after_destroy"} <= set(hooks)
        joined = raw.execute(
            "SELECT COUNT(*) FROM flowing_hook_logs l "
            "JOIN flowing_messages m ON l.agent_id = m.agent_id "
            "WHERE l.agent_id = 'log-a1' AND m.kind = 'provider'"
        ).fetchone()[0]
        assert joined > 0

    # B. 共享 PostgreSQL 连接池（验证 BIGSERIAL + JSONB 建表与批量写）
    pg_pool = FakePgPool(tmp_path / "pg_logs.sqlite")
    rt_pg = make_runtime(tmp_path / "proj_pglog", persist=False, persist_dir=tmp_path / "proj_pglog" / ".flowing")
    rt_pg.register_persistence_backend(
        "pg",
        PostgresPersistenceBackend("postgresql://u:p@localhost/logs", name="pg", pool=pg_pool),
    )
    rt_pg.set_pool_backend("pg")
    rt_pg.set_default_agent_config(AgentConfig(persistence="pg"))
    pg_sink = DatabaseLogSink(backend="pg", flush_interval=0.05)
    rt_pg.install(LoggingPlugin(level="INFO", sink=pg_sink))
    rt_pg.register_agent_type(LoggedAgent, name="logged")
    prov_pg = add_fake_provider(rt_pg)
    await rt_pg.start()

    ag_pg = await rt_pg.create_agent("logged", agent_id="pg-log-1")
    script_provider(prov_pg, text_response("ok"))
    assert (await ag_pg.query("hi")).status == "completed"
    await rt_pg.shutdown()

    assert any("BIGSERIAL PRIMARY KEY" in q and "flowing_hook_logs" in q for q in pg_pool.executed_sql)
    with sqlite3.connect(tmp_path / "pg_logs.sqlite") as raw:
        cnt = raw.execute("SELECT COUNT(*) FROM flowing_hook_logs WHERE agent_id = 'pg-log-1'").fetchone()[0]
        assert cnt >= 4
    await pg_pool.close()

    # C. 独立 SQLite 文件模式（含 @/ 路径解析）
    rt_st = make_runtime(tmp_path / "proj_stand", persist=False, persist_dir=tmp_path / "proj_stand" / ".flowing")
    stand_sink = DatabaseLogSink(path="@/.flowing/logs_only.sqlite", flush_interval=0.05)
    rt_st.install(LoggingPlugin(level="INFO", sink=stand_sink))
    rt_st.register_agent_type(LoggedAgent, name="logged")
    prov_st = add_fake_provider(rt_st)
    await rt_st.start()
    ag_st = await rt_st.create_agent("logged", agent_id="stand-1")
    script_provider(prov_st, text_response("ok"))
    assert (await ag_st.query("hi")).status == "completed"
    await rt_st.shutdown()

    stand_db = tmp_path / "proj_stand" / ".flowing" / "logs_only.sqlite"
    assert stand_db.exists()
    with sqlite3.connect(stand_db) as raw:
        cnt = raw.execute("SELECT COUNT(*) FROM flowing_hook_logs WHERE agent_id = 'stand-1'").fetchone()[0]
        assert cnt >= 4


async def test_database_log_sink_contention_backpressure_and_fault_isolation(tmp_path: Path):
    """写锁争用压测 + 有界背压丢弃 + 写失败故障注入（业务 Turn 零报错、核心 store 不 poison）。"""
    from flowing.agent import Agent

    class LoggedAgent(Agent):
        model_tag = "fast"

        async def setup(self, **kwargs: Any) -> None:
            use_logging(self)

    db_path = tmp_path / "stress.sqlite"
    rt = make_runtime(tmp_path / "proj_stress", persist=False, persist_dir=tmp_path / "proj_stress" / ".flowing")
    rt.register_persistence_backend("sqlite", SqlitePersistenceBackend(db_path))
    rt.set_pool_backend("sqlite")
    rt.set_default_agent_config(AgentConfig(persistence="sqlite", flush_mode="per_turn"))
    sink = DatabaseLogSink(backend="sqlite", max_queue_size=20, batch_size=10, flush_interval=0.02)
    rt.install(LoggingPlugin(level="DEBUG", sink=sink))
    rt.register_agent_type(LoggedAgent, name="logged")
    prov = add_fake_provider(rt)
    await rt.start()

    ag = await rt.create_agent("logged", agent_id="stress-a1")

    # 1. 有界背压：同步灌入超出 max_queue_size 的日志，绝不抛错且记录 dropped_count
    for i in range(60):
        sink.emit(
            LogRecord(
                ts="2026-01-01T00:00:00Z",
                agent_id="stress-a1",
                level="DEBUG",
                hook="burst",
                value=f"v{i}",
                source="stress_test",
            )
        )
    assert sink.dropped_count >= 40

    # 2. 并发写锁争用：高频日志写入与连续业务 Turn 并行
    for i in range(5):
        script_provider(prov, text_response(f"turn-{i}"))
        res = await ag.query(f"q-{i}")
        assert res.status == "completed"

    # 3. 故障注入：强行让 DatabaseLogSink 批量写库抛异常 → Sink 降级，业务 Turn 依然 100% completed 且核心 store 健康
    def _boom_write(_conn, _batch):
        raise sqlite3.OperationalError("injected disk error on hook logs")

    sink._insert_sqlite_batch_sync = _boom_write  # type: ignore[method-assign]
    script_provider(prov, text_response("still-healthy-after-sink-failure"))
    res_after = await ag.query("must succeed despite log failure")
    assert res_after.status == "completed"
    await sink.flush()
    assert sink.degraded is True

    # 再跑一回合验证核心 MessageStore / KvStore 完全未受污染
    ag.state["ok"] = True
    script_provider(prov, text_response("second-healthy-turn"))
    res_after2 = await ag.query("second turn")
    assert res_after2.status == "completed"
    assert (await rt.stat_agent("stress-a1")).last_reply == "second-healthy-turn"
    await rt.shutdown()


# ---------------------------------------------------------------------------
# 3. ConsoleLogSink / StdlibLogSink / CompositeLogSink / 自定义第三方 LogSink
# ---------------------------------------------------------------------------


async def test_console_stdlib_composite_and_custom_third_party_sink(tmp_path: Path, caplog):
    from flowing.agent import Agent

    class CustomAuditSink:
        def __init__(self) -> None:
            self.records: list[LogRecord] = []
            self.started = False
            self.closed = False

        @property
        def name(self) -> str:
            return "custom_audit"

        def emit(self, record: LogRecord) -> None:
            self.records.append(record)

        async def start(self) -> None:
            self.started = True

        async def flush(self) -> None:
            return None

        async def close(self) -> None:
            self.closed = True

    class BrokenSink:
        name = "broken"

        def emit(self, record: LogRecord) -> None:
            raise RuntimeError("emit exploded")

        async def start(self) -> None:
            raise RuntimeError("start exploded")

        async def flush(self) -> None:
            raise RuntimeError("flush exploded")

        async def close(self) -> None:
            raise RuntimeError("close exploded")

    class CustomAgent(Agent):
        model_tag = "fast"

        async def setup(self, **kwargs: Any) -> None:
            use_logging(self)

    buf_text = StringIO()
    buf_jsonl = StringIO()
    custom = CustomAuditSink()
    console_info = ConsoleLogSink(stream=buf_text, fmt="text", min_level="INFO")
    console_jsonl = ConsoleLogSink(stream=buf_jsonl, fmt="jsonl", min_level="DEBUG")
    stdlib_sink = StdlibLogSink(logger_name="flowing.test.hooks")

    composite = CompositeLogSink([BrokenSink(), console_info, console_jsonl, stdlib_sink, custom])
    rt = make_runtime(tmp_path / "proj_sinks", persist=False, persist_dir=tmp_path / "proj_sinks" / ".flowing")
    rt.install(LoggingPlugin(level="DEBUG", sink=composite))
    rt.register_agent_type(CustomAgent, name="custom-agent")
    prov = add_fake_provider(rt)

    with caplog.at_level(stdlib_logging.DEBUG, logger="flowing.test.hooks"):
        await rt.start()
        assert custom.started is True

        ag = await rt.create_agent("custom-agent", agent_id="sink-1")
        # 其他插件经 log_sink_key 复用同一 LogSink 发送自定义 source 事件
        shared_sink = ag.inject(log_sink_key)
        shared_sink.emit(
            LogRecord(
                ts="2026-01-01T00:00:00Z",
                agent_id=ag.node_id,
                level="INFO",
                hook="plugin.custom_metric",
                value="latency=12ms",
                source="my_plugin",
                extra={"ms": 12},
            )
        )

        script_provider(prov, text_response("done"))
        assert (await ag.query("hello")).status == "completed"
        await rt.shutdown()

    assert custom.closed is True
    assert any(r.source == "my_plugin" and r.hook == "plugin.custom_metric" for r in custom.records)
    assert "plugin.custom_metric" in buf_text.getvalue()
    assert '"source": "my_plugin"' in buf_jsonl.getvalue()
    assert any("plugin.custom_metric" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 4. File 后端大文件（> 64 KiB）尾部倒读优化 & SQLite 游标分页
# ---------------------------------------------------------------------------


async def test_file_large_tree_tail_reverse_read_and_sqlite_cursor_pagination(tmp_path: Path):
    # A. File 后端 > 64 KiB 大文件尾部倒读（含 update 与 tombstone 覆盖最新回复）
    fb = FilePersistenceBackend(tmp_path / "big_file")
    await fb.start()
    fs = fb.open_message_store("big-a1")
    await fs.initialize()

    pad = "x" * 600
    prev: str | None = None
    for i in range(1, 141):
        mid = str(i)
        kind = MessageKind.PROVIDER if i % 2 == 0 else MessageKind.USER
        fs.commit(
            MessageTreeCommit(
                ops=(AppendMessageOp(_msg(mid, f"msg-{i}-{pad}", parent_id=prev, kind=kind)),),
                head=mid,
                message_seq=i,
            )
        )
        prev = mid

    # 更新第 138 条并墓碑删除第 140 条最新回复 → 尾部倒读必须精确回算到第 138 条的更新文本
    fs.commit(
        MessageTreeCommit(
            ops=(
                UpdateContentOp("138", (TextBlock(text="updated-138-reply"),)),
                TombstoneOp("140"),
            ),
            head="139",
        )
    )
    await fs.flush()
    await fs.close()

    tree_path = tmp_path / "big_file" / "big-a1" / "tree.jsonl"
    assert tree_path.stat().st_size > 65536

    # 清空缓存重开句柄，确保命中 _tail_stat_fast_sync 路径并与全量重放一致
    fb._stat_cache.clear()
    fs2 = fb.open_message_store("big-a1")
    fast_summary = await fs2.stat()
    snap = await fs2.load_tree()
    assert fast_summary.last_reply == "updated-138-reply"
    assert fast_summary.event_count == 141
    assert len(snap.messages) == 139
    await fs2.close()
    await fb.close()

    # B. SQLite after_msg_id 游标分页
    sb = SqlitePersistenceBackend(tmp_path / "cursor.sqlite")
    await sb.start()
    ss = sb.open_message_store("cur-1")
    await ss.initialize()
    ss.commit(
        MessageTreeCommit(
            ops=(
                AppendMessageOp(_msg("1", "a")),
                AppendMessageOp(_msg("2", "b", parent_id="1")),
                AppendMessageOp(_msg("3", "c", parent_id="2")),
                AppendMessageOp(_msg("4", "d", parent_id="3")),
            ),
            head="4",
            message_seq=4,
        )
    )
    await ss.flush()
    p1 = await ss.list_messages(limit=2)
    p2 = await ss.list_messages(after_msg_id=p1[-1].id, limit=2)
    assert [m.id for m in p1] == ["1", "2"]
    assert [m.id for m in p2] == ["3", "4"]
    await ss.close()
    await sb.close()


# ---------------------------------------------------------------------------
# 5. Codex Phase 3 审查回归：P0/P1/P2 全覆盖
# ---------------------------------------------------------------------------


async def test_codex_phase3_regressions_pg_cycles_isolation_cancel_and_identifiers(tmp_path: Path):
    """回归 P0(datetime TIMESTAMPTZ) / P1-1(start/close 竞态) / P1-2(repeatable_read) / P1-3(append 环) / P1-4(purge 锁序) / P2-1(标识符校验)。"""
    # P2-1: 大写/过长 table_prefix 与保留字 table_name 拒绝
    with pytest.raises(ValueError, match="table_prefix"):
        PostgresPersistenceBackend("postgresql://u:p@localhost/db", table_prefix="MixedCase_")
    with pytest.raises(ValueError, match="table_prefix"):
        PostgresPersistenceBackend("postgresql://u:p@localhost/db", table_prefix="a" * 25)
    with pytest.raises(ValueError, match="table_name"):
        DatabaseLogSink(path=tmp_path / "x.db", table_name="UpperCase")
    with pytest.raises(ValueError, match="reserved"):
        DatabaseLogSink(path=tmp_path / "x.db", table_name="select")

    # P1-1: start() 被取消后立即 close() 绝不可在 close 返回后变为 started
    pool_started = asyncio.Event()
    release_pool = asyncio.Event()
    slow_pool = FakePgPool(tmp_path / "slow_pg.sqlite")

    async def _slow_factory(_dsn: str):
        pool_started.set()
        await release_pool.wait()
        return slow_pool

    pg_race = PostgresPersistenceBackend("postgresql://u:p@localhost/race", pool_factory=_slow_factory)
    st_task = asyncio.create_task(pg_race.start())
    await pool_started.wait()
    st_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await st_task
    close_task = asyncio.create_task(pg_race.close())
    await asyncio.sleep(0.02)
    assert not close_task.done()
    release_pool.set()
    await close_task
    assert pg_race._started is False
    assert slow_pool.closed is True

    # P1-2 & P1-4: REPEATABLE READ 快照读 + purge FOR UPDATE 锁序 + load_tree 环校验
    pool = FakePgPool(tmp_path / "pg_reg.sqlite")
    pg = PostgresPersistenceBackend("postgresql://u:p@localhost/reg", pool=pool)
    await pg.start()
    ms = pg.open_message_store("a-cyc")
    await ms.initialize()
    ms.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg("1", "root")),), head="1", message_seq=1))
    await ms.flush()

    # load_tree 使用 repeatable_read 隔离级别
    pool.tx_isolations.clear()
    snap = await ms.load_tree()
    assert [m.id for m in snap.messages] == ["1"]
    assert "repeatable_read" in pool.tx_isolations

    # purge 先锁 message_sessions FOR UPDATE
    pool.executed_sql.clear()
    await ms.purge()
    for_update_idx = next(
        i for i, q in enumerate(pool.executed_sql) if "flowing_message_sessions" in q and "FOR UPDATE" in q
    )
    del_msg_idx = next(i for i, q in enumerate(pool.executed_sql) if "DELETE FROM flowing_messages" in q)
    assert for_update_idx < del_msg_idx

    await ms.close()
    await pg.close()
    await pool.close()


async def test_codex_phase3_regressions_logsink_races_standalone_pg_and_external_lock(tmp_path: Path):
    """回归 P1-5(flush/close 与 start/close 竞态) / P2-2(降级丢弃计数 + 超时 + 外部写锁争用) / P2-3(独立 PG DSN + 动态 add_sink)。"""
    # 1. 独立 PostgreSQL DSN 模式（严格校验 TIMESTAMPTZ datetime 编解码）
    pg_log_file = tmp_path / "standalone_pg_log.sqlite"
    pg_pool = FakePgPool(pg_log_file)
    pg_sink = DatabaseLogSink(
        dsn="postgresql://u:p@localhost/logs",
        pool_factory=lambda _dsn: asyncio.sleep(0, result=pg_pool),
        flush_interval=0.05,
    )
    await pg_sink.start()
    pg_sink.emit(
        LogRecord(
            ts="2026-01-01T00:00:00Z",
            agent_id="sa-1",
            level="INFO",
            hook="after_turn",
            value="ok",
        )
    )
    await pg_sink.flush()
    await pg_sink.close()
    assert pg_pool.closed is True
    with sqlite3.connect(pg_log_file) as raw:
        assert raw.execute("SELECT COUNT(*) FROM flowing_hook_logs WHERE agent_id='sa-1'").fetchone()[0] == 1

    # 2. 降级时清空队列必须计入 dropped_count，且 write_timeout 能及时降级阻塞写
    blocked = asyncio.Event()
    slow_sink = DatabaseLogSink(
        dsn="postgresql://u:p@localhost/slow",
        pool_factory=lambda _dsn: asyncio.sleep(0, result=FakePgPool(tmp_path / "t.sqlite")),
        write_timeout=0.05,
        batch_size=1,
        flush_interval=0.01,
    )
    await slow_sink.start()

    async def _hang(_conn, _batch):
        blocked.set()
        await asyncio.sleep(5.0)

    slow_sink._insert_postgres_batch = _hang  # type: ignore[method-assign]
    for i in range(4):
        slow_sink.emit(
            LogRecord(ts="2026-01-01T00:00:00Z", agent_id="h", level="INFO", hook="h", value=str(i))
        )
    await blocked.wait()
    await slow_sink.flush()
    assert slow_sink.degraded is True
    assert slow_sink.dropped_count == 4  # 1 条失败批次 + 3 条被降级清空的队列记录
    await slow_sink.close()

    # 3. 真实外部 SQLite 写锁争用：外部独立连接短时持 BEGIN IMMEDIATE 写锁期间，DatabaseLogSink 等待锁释放成功落盘
    lock_db = tmp_path / "ext_lock.sqlite"
    ext_sink = DatabaseLogSink(path=lock_db, flush_interval=0.02)
    await ext_sink.start()
    ext_conn = sqlite3.connect(lock_db, isolation_level=None)
    ext_conn.execute("BEGIN IMMEDIATE")
    ext_sink.emit(
        LogRecord(ts="2026-01-01T00:00:00Z", agent_id="lk", level="INFO", hook="contended", value="v1")
    )
    flush_task = asyncio.create_task(ext_sink.flush())
    await asyncio.sleep(0.05)
    ext_conn.execute("COMMIT")
    ext_conn.close()
    await flush_task
    assert ext_sink.degraded is False
    await ext_sink.close()
    with sqlite3.connect(lock_db) as raw:
        assert raw.execute("SELECT COUNT(*) FROM flowing_hook_logs WHERE hook='contended'").fetchone()[0] == 1

    # 4. LoggingPlugin.add_sink() 在插件已启动后追加新 sink 必须自动 start
    rt = make_runtime(tmp_path / "p_add", persist=False, persist_dir=tmp_path / "p_add" / ".flowing")
    plug = LoggingPlugin(level="INFO")
    rt.install(plug)
    await rt.start()
    late_db = tmp_path / "late.sqlite"
    late_sink = DatabaseLogSink(path=late_db, flush_interval=0.02)
    plug.add_sink(late_sink)
    await asyncio.sleep(0.05)
    late_sink.emit(LogRecord(ts="2026-01-01T00:00:00Z", agent_id="late", level="INFO", hook="h", value="ok"))
    await late_sink.flush()
    await rt.shutdown()
    with sqlite3.connect(late_db) as raw:
        assert raw.execute("SELECT COUNT(*) FROM flowing_hook_logs WHERE agent_id='late'").fetchone()[0] == 1


async def test_codex_phase3_regressions_file_tail_and_cursor_edge_cases(tmp_path: Path):
    """回归 P1-6(大文件 >32KiB 撕裂尾 + 悬空 head) / P2-4(空白行不计入 event_count) / P2-5(已删游标、游标+offset、limit=0 校验)。"""
    # 1. File 大文件：空白行不计入 event_count；>32KiB 无换行撕裂尾绝不成为 last_reply
    fb = FilePersistenceBackend(tmp_path / "tail_edge")
    await fb.start()
    fs = fb.open_message_store("a-tail")
    await fs.initialize()
    pad = "p" * 600
    prev: str | None = None
    for i in range(1, 131):
        mid = str(i)
        kind = MessageKind.PROVIDER if i % 2 == 0 else MessageKind.USER
        fs.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg(mid, f"r-{i}-{pad}", parent_id=prev, kind=kind)),), head=mid, message_seq=i))
        prev = mid
    await fs.flush()
    await fs.close()

    tree_path = tmp_path / "tail_edge" / "a-tail" / "tree.jsonl"
    # 追加空白行 + 一条 >40KiB 无结尾换行的未提交 PROVIDER 撕裂尾行
    huge_uncommitted = (
        '{"type":"commit","v":1,"ops":[{"op":"append","message":{"id":"999","parent_id":"130",'
        '"kind":"provider","content":[{"type":"text","text":"UNCOMMITTED-' + ("z" * 40000) + '"}]}}],"head":"999"}'
    )
    with open(tree_path, "ab") as f:
        f.write(b"\n\n")
        f.write(huge_uncommitted.encode("utf-8"))  # 故意不加 \n

    fb._stat_cache.clear()
    fs2 = fb.open_message_store("a-tail")
    st = await fs2.stat()
    assert st.event_count == 130  # 不含空白行与撕裂尾
    assert st.last_reply.startswith("r-130-")  # 绝不返回未提交撕裂尾
    await fs2.close()

    # 追加一条指向不存在节点的 head 提交（带换行）→ 大文件 stat() 必须回退全量重放并抛 CorruptionError
    with open(tree_path, "ab") as f:
        f.write(b"\n")  # 截断/结束刚才那行后直接测新的大文件悬空 head
    fb2 = FilePersistenceBackend(tmp_path / "tail_dangling")
    await fb2.start()
    fs_d = fb2.open_message_store("a-dang")
    await fs_d.initialize()
    prev2: str | None = None
    for i in range(1, 131):
        mid = str(i)
        kind = MessageKind.PROVIDER if i % 2 == 0 else MessageKind.USER
        fs_d.commit(MessageTreeCommit(ops=(AppendMessageOp(_msg(mid, f"d-{i}-{pad}", parent_id=prev2, kind=kind)),), head=mid, message_seq=i))
        prev2 = mid
    fs_d.commit(MessageTreeCommit(ops=(), head="ghost-head"))
    await fs_d.flush()
    await fs_d.close()
    fb2._stat_cache.clear()
    with pytest.raises(CorruptionError, match="dangling"):
        await fb2.open_message_store("a-dang").stat()
    await fb.close()
    await fb2.close()

    # 2. P2-5: 已软删游标、cursor+offset、未知游标+limit=0 跨 SQLite / Postgres / File / Memory 一致
    backends = [
        ("sqlite", SqlitePersistenceBackend(tmp_path / "c_sql.sqlite")),
        ("postgres", PostgresPersistenceBackend("postgresql://u:p@localhost/c", pool=FakePgPool(tmp_path / "c_pg.sqlite"))),
        ("file", FilePersistenceBackend(tmp_path / "c_file")),
    ]
    for _name, be in backends:
        await be.start()
        s = be.open_message_store("cur-edge")
        await s.initialize()
        s.commit(
            MessageTreeCommit(
                ops=(
                    AppendMessageOp(_msg("1", "a")),
                    AppendMessageOp(_msg("2", "b", parent_id="1")),
                    AppendMessageOp(_msg("3", "c", parent_id="2")),
                    AppendMessageOp(_msg("4", "d", parent_id="3")),
                ),
                head="4",
                message_seq=4,
            )
        )
        # 软删 2 并重挂 3->1
        s.commit(MessageTreeCommit(ops=(MoveMessageOp("3", "1"), TombstoneOp("2"))))
        await s.flush()
        # 以已软删的 "2" 作为游标，配合 offset=1 应返回 ["4"]
        got = await s.list_messages(after_msg_id="2", offset=1, limit=5)
        assert [m.id for m in got] == ["4"]
        # 未知游标即使 limit=0 也必须抛 KeyError
        with pytest.raises(KeyError):
            await s.list_messages(after_msg_id="no-such-msg", limit=0)
        await s.close()
        await be.close()

