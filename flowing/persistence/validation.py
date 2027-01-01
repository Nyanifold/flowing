"""``flowing.persistence.validation`` —— 跨后端共享校验、快照冻结与安全原子替换。

统一维护容器/载荷/池三类版本号、JSON 快照冻结、消息树提交序列化与重放不变量检验
（重复 ID / 缺失亲代节点 / 环 / 悬空 head）、旧 v1 目录布局探测以及带 Windows 退避重试的
原子替换辅助函数。
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from flowing.errors import CorruptionError, FormatVersionError
from flowing.message import (
    Message,
    MessageKind,
    TextBlock,
    _block_from_record,
    _block_to_record,
    from_record,
    to_record,
)
from flowing.persistence.contracts import (
    UNSET,
    AppendMessageOp,
    MessageTreeCommit,
    MessageTreeSnapshot,
    MoveMessageOp,
    TombstoneOp,
    UpdateContentOp,
)

logger = logging.getLogger(__name__)

# 三类版本分离演进：文件容器版本、记录载荷版本、池容器版本
CONTAINER_FORMAT_VERSION: int = 2
"""文件容器格式版本（v2 = 单行原子 commit 协议；旧 v1 为 RecordStore 逐条记录）。"""

PAYLOAD_VERSION: int = 1
"""单条 commit / KV 记录载荷格式版本。"""

POOL_FORMAT_VERSION: int = 1
"""``agents.jsonl`` 池文件容器格式版本。"""

RESERVED_AGENT_STATE_NAMES: tuple[str, ...] = ("state", "core", "tree", "meta", "agents")
RESERVED_RUNTIME_STATE_NAMES: tuple[str, ...] = ("agents",)


def freeze_json(value: Any) -> str:
    """单次校验并序列化为不可变 JSON 字符串（不可序列化时直接抛 ``TypeError``）。"""
    return json.dumps(value, ensure_ascii=False)


def clone_json_value(value: Any, payload_json: str | None = None) -> Any:
    """对原生不可变 JSON 标量零拷贝返回，对其余任何容器（含 tuple/dict/list 及子类）
    一律经 JSON 序列化重建独立副本，彻底消除嵌套别名污染。"""
    if type(value) in (type(None), bool, int, float, str):
        return value
    raw = payload_json if payload_json is not None else freeze_json(value)
    return json.loads(raw)


def validate_state_name(
    name: str,
    *,
    reserved: tuple[str, ...] = RESERVED_AGENT_STATE_NAMES,
) -> None:
    """校验命名状态袋或 Runtime 命名空间名称合法性。"""
    if not isinstance(name, str) or not name or name in reserved:
        raise ValueError(
            f"state namespace name is unavailable: {name!r} "
            f"(empty or reserved name {'/'.join(reserved)})"
        )
    if "/" in name or "\\" in name or ".." in Path(name).parts or name in (".", ".."):
        raise ValueError(
            f"state namespace name must not contain path separators or '..': {name!r}"
        )


def serialize_commit(commit: MessageTreeCommit) -> dict[str, Any]:
    """将 :class:`MessageTreeCommit` 冻结为可 JSON 序列化的纯 dict。"""
    ops_payload: list[dict[str, Any]] = []
    for op in commit.ops:
        if isinstance(op, AppendMessageOp):
            ops_payload.append({
                "op": "append",
                "message": to_record(op.message),
            })
        elif isinstance(op, UpdateContentOp):
            ops_payload.append({
                "op": "update",
                "msg_id": op.msg_id,
                "content": [_block_to_record(b) for b in op.content],
            })
        elif isinstance(op, MoveMessageOp):
            ops_payload.append({
                "op": "move",
                "msg_id": op.msg_id,
                "parent_id": op.parent_id,
            })
        elif isinstance(op, TombstoneOp):
            ops_payload.append({
                "op": "tombstone",
                "msg_id": op.msg_id,
            })
        else:
            raise TypeError(f"unsupported MessageOp: {type(op).__name__}")

    record: dict[str, Any] = {
        "type": "commit",
        "v": PAYLOAD_VERSION,
        "ops": ops_payload,
    }
    if commit.head is not UNSET:
        record["head"] = commit.head
    if commit.message_seq is not None:
        record["message_seq"] = int(commit.message_seq)
    return record


def freeze_commit_json(commit: MessageTreeCommit) -> tuple[dict[str, Any], str]:
    """单次将 ``MessageTreeCommit`` 冻结为 ``(frozen_dict, json_line)``，切断外部引用别名。"""
    raw = serialize_commit(commit)
    payload_json = json.dumps(raw, ensure_ascii=False)
    # 若上游在 commit() 后继续改传入对象，json.loads(payload_json) 也确保内存副本完全隔离
    frozen = json.loads(payload_json)
    return frozen, payload_json


def apply_commit_record(
    record: Mapping[str, Any],
    messages: dict[str, Message],
    *,
    source: Path | str,
    lineno: int,
    current_head_id: str | None,
    message_seq: int,
    all_messages: dict[str, Message] | None = None,
) -> tuple[str | None, int]:
    """将单条已解析的 commit 记录应用到内存重放表。

    同时维护存活 ``messages``（保序 dict，墓碑删除为 O(1)）与可选全量表 ``all_messages``
    （用于 ``include_deleted=True`` 的分页查询）。
    """
    if record.get("type") != "commit":
        logger.error("corrupted commit record at %s:%d (unexpected type=%r)", source, lineno, record.get("type"))
        raise CorruptionError(source, lineno, detail=f"expected commit record, got {record.get('type')!r}")
    version = record.get("v")
    if not isinstance(version, int):
        logger.error("corrupted commit record version at %s:%d", source, lineno)
        raise CorruptionError(source, lineno, detail="commit version 'v' must be an int")
    if version > PAYLOAD_VERSION or version < 1:
        raise FormatVersionError(source, version, PAYLOAD_VERSION)

    ops = record.get("ops")
    if not isinstance(ops, list):
        logger.error("corrupted commit ops at %s:%d", source, lineno)
        raise CorruptionError(source, lineno, detail="commit 'ops' must be a list")

    for op in ops:
        if not isinstance(op, Mapping):
            logger.error("corrupted op entry at %s:%d", source, lineno)
            raise CorruptionError(source, lineno, detail="commit op must be an object")
        op_kind = op.get("op")
        if op_kind == "append":
            raw_msg = op.get("message")
            if not isinstance(raw_msg, Mapping):
                logger.error("corrupted append message at %s:%d", source, lineno)
                raise CorruptionError(source, lineno, detail="append op missing message object")
            try:
                msg = from_record(dict(raw_msg))
            except Exception as exc:
                logger.error("corrupted message payload at %s:%d: %s", source, lineno, exc)
                raise CorruptionError(source, lineno, detail=str(exc)) from None
            if msg.id in messages:
                logger.error("duplicate message id %r at %s:%d", msg.id, source, lineno)
                raise CorruptionError(source, lineno, detail=f"duplicate msg_id {msg.id!r}")
            messages[msg.id] = msg
            if all_messages is not None:
                all_messages[msg.id] = msg
        elif op_kind == "update":
            msg_id = op.get("msg_id")
            raw_content = op.get("content")
            if not isinstance(msg_id, str) or not isinstance(raw_content, list):
                logger.error("corrupted update op at %s:%d", source, lineno)
                raise CorruptionError(source, lineno, detail="malformed update op")
            target = messages.get(msg_id)
            if target is not None:
                try:
                    target.content = [_block_from_record(b) for b in raw_content]
                except Exception as exc:
                    logger.error("corrupted update content at %s:%d: %s", source, lineno, exc)
                    raise CorruptionError(source, lineno, detail=str(exc)) from None
        elif op_kind == "move":
            msg_id = op.get("msg_id")
            parent_id = op.get("parent_id")
            if not isinstance(msg_id, str) or (parent_id is not None and not isinstance(parent_id, str)):
                logger.error("corrupted move op at %s:%d", source, lineno)
                raise CorruptionError(source, lineno, detail="malformed move op")
            target = messages.get(msg_id)
            if target is not None:
                target.parent_id = parent_id
        elif op_kind == "tombstone":
            msg_id = op.get("msg_id")
            if not isinstance(msg_id, str):
                logger.error("corrupted tombstone op at %s:%d", source, lineno)
                raise CorruptionError(source, lineno, detail="malformed tombstone op")
            messages.pop(msg_id, None)
        else:
            logger.error("unknown commit op %r at %s:%d", op_kind, source, lineno)
            raise CorruptionError(source, lineno, detail=f"unknown commit op {op_kind!r}")

    if "head" in record:
        head_val = record["head"]
        if head_val is not None and not isinstance(head_val, str):
            logger.error("corrupted head value at %s:%d", source, lineno)
            raise CorruptionError(source, lineno, detail="commit 'head' must be str or null")
        current_head_id = head_val

    if "message_seq" in record and record["message_seq"] is not None:
        seq_val = record["message_seq"]
        if not isinstance(seq_val, int) or isinstance(seq_val, bool) or seq_val < 0:
            logger.error("corrupted message_seq at %s:%d", source, lineno)
            raise CorruptionError(source, lineno, detail="commit 'message_seq' must be non-negative int")
        message_seq = max(message_seq, seq_val)

    return current_head_id, message_seq


def validate_tree_snapshot(
    source: Path | str,
    messages: Mapping[str, Message],
    current_head_id: str | None,
    message_seq: int,
) -> MessageTreeSnapshot:
    """校验消息树恢复快照的全部拓扑与游标不变量，违例即抛 :class:`CorruptionError`。"""
    if message_seq < 0:
        logger.error("corrupted negative message_seq=%d at %s", message_seq, source)
        raise CorruptionError(source, 0, detail=f"negative message_seq: {message_seq}")

    # 1. 悬空 head 检验（绝不静默回退到任意叶子）
    if current_head_id is not None and current_head_id not in messages:
        logger.error("dangling current_head_id=%r at %s", current_head_id, source)
        raise CorruptionError(
            source, 0, detail=f"dangling current_head_id {current_head_id!r}"
        )

    # 2. 缺失亲代节点检验 + 成环检验（三色标记：0=未访, 1=在栈, 2=安全）
    state: dict[str, int] = {}
    for mid, msg in messages.items():
        if msg.parent_id is not None and msg.parent_id not in messages:
            logger.error(
                "missing parent_id=%r for message %r at %s",
                msg.parent_id, mid, source,
            )
            raise CorruptionError(
                source, 0,
                detail=f"message {mid!r} references missing parent_id {msg.parent_id!r}",
            )
        if state.get(mid, 0) != 0:
            continue
        cursor: str | None = mid
        path_nodes: list[str] = []
        while cursor is not None:
            st = state.get(cursor, 0)
            if st == 1:
                logger.error("cycle detected in message tree at %s involving %r", source, cursor)
                raise CorruptionError(
                    source, 0, detail=f"cycle detected involving msg_id {cursor!r}"
                )
            if st == 2:
                break
            state[cursor] = 1
            path_nodes.append(cursor)
            parent = messages[cursor].parent_id
            if parent is not None and parent not in messages:
                logger.error(
                    "missing parent_id=%r for message %r at %s",
                    parent, cursor, source,
                )
                raise CorruptionError(
                    source, 0,
                    detail=f"message {cursor!r} references missing parent_id {parent!r}",
                )
            cursor = parent
        for node_id in path_nodes:
            state[node_id] = 2

    return MessageTreeSnapshot(
        messages=list(messages.values()),
        current_head_id=current_head_id,
        message_seq=message_seq,
    )


def extract_provider_preview(msg: Message, *, limit: int = 40) -> str:
    """提取单条 ``PROVIDER`` 消息的折叠纯文本摘要（唯一摘要口径）。"""
    text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
    folded = " ".join(text.split())
    return folded[:limit] + ("…" if len(folded) > limit else "")


def latest_provider_preview(messages: Iterable[Message], *, limit: int = 40) -> str:
    """从按插入顺序排列的存活消息序列中取最新一条 ``PROVIDER`` 消息的折叠摘要。"""
    latest: Message | None = None
    for msg in messages:
        if msg.kind is MessageKind.PROVIDER:
            latest = msg
    if latest is None:
        return ""
    return extract_provider_preview(latest, limit=limit)


def detect_legacy_layout(root: Path) -> None:
    """显式探测旧 v1 持久化目录布局并抛 :class:`FormatVersionError`，防静默读空。

    检测两种典型旧布局特征：
    1. 持久化根下存在 ``<session_dir>/meta.json``（旧身份元数据文件）；
    2. 持久化根下 ``core.jsonl`` 仍为 v1 格式（``format_version: 1`` 且含 ``agents``/``session_dirs`` 键）。
    """
    if not root.exists() or not root.is_dir():
        return

    # 1. 检测旧 core.jsonl（v1 format_version 或包含 agents/session_dirs 池键）
    core_path = root / "core.jsonl"
    if core_path.is_file():
        raw = core_path.read_bytes()
        lines = [seg for seg in raw.split(b"\n")[:-1] if seg.strip()]
        if lines:
            try:
                first = json.loads(lines[0])
            except json.JSONDecodeError:
                first = None
            if isinstance(first, dict) and first.get("type") == "meta":
                if "container_version" not in first and "format_version" in first:
                    found = first.get("format_version")
                    found_int = found if isinstance(found, int) else 1
                    raise FormatVersionError(
                        core_path,
                        found_int,
                        CONTAINER_FORMAT_VERSION,
                        detail=(
                            "legacy v1 persistence layout (core.jsonl format_version) detected; "
                            "use a fresh persist_dir or migrate legacy data before upgrading"
                        ),
                    )
            for seg in lines:
                try:
                    rec = json.loads(seg)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(rec, dict)
                    and rec.get("op") == "set"
                    and rec.get("key") in ("agents", "session_dirs")
                ):
                    raise FormatVersionError(
                        core_path,
                        1,
                        CONTAINER_FORMAT_VERSION,
                        detail=(
                            "legacy v1 agent pool keys ('agents'/'session_dirs') found in core.jsonl; "
                            "use a fresh persist_dir or migrate legacy data before upgrading"
                        ),
                    )

    # 2. 检测任意子目录下的旧 meta.json
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_dir():
            meta_file = entry / "meta.json"
            if meta_file.is_file():
                raise FormatVersionError(
                    meta_file,
                    1,
                    CONTAINER_FORMAT_VERSION,
                    detail=(
                        "legacy v1 session directory (meta.json) detected; "
                        "use a fresh persist_dir or migrate legacy data before upgrading"
                    ),
                )


def atomic_replace(
    src: Path,
    dst: Path,
    *,
    max_retries: int = 3,
    retry_delay: float = 0.05,
) -> None:
    """统一原子替换辅助函数：对 Windows 瞬态 ``PermissionError`` 做有界退避重试。

    Windows 下 ``os.replace``（``MoveFileEx``）在杀毒软件或索引器短暂占用目标文件时
    偶发 ``PermissionError``；有限次短退避重试后仍失败则原样上抛。
    """
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= max_retries:
                raise
            time.sleep(retry_delay)
