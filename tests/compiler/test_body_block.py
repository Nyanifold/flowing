"""Agent 匿名正文块的发射、冲突与 hash 验收。"""

from __future__ import annotations

import pytest

from flowing.compiler import _fya_hash, _build, compile_fya_class
from flowing.errors import FormatError
from flowing.parser import parse_fya


def test_real_agent_body_compiles_with_fenced_content(fixtures_dir):
    path = fixtures_dir / "fya" / "body" / "agent-with-body.agent.fya"
    assembly = _build(path, project_root=fixtures_dir)
    assert "# Coding instructions" in assembly.source
    assert "$not_a_block:" in assembly.source
    assert 'return "body-agent"' in assembly.source

    cls = compile_fya_class(path, project_root=fixtures_dir)
    prompt = cls.system_prompt.source
    assert prompt.startswith("# Coding instructions")
    assert "---\n$not_a_block:\n$script:\n" in prompt
    assert "The real script starts next." in prompt


def test_agent_body_conflicts_with_concrete_system_prompt(tmp_path):
    path = tmp_path / "conflict.agent.fya"
    path.write_text("system_prompt: concrete\n---\nanonymous\n", encoding="utf-8")
    with pytest.raises(FormatError, match="both system_prompt and an anonymous body"):
        _build(path)


def test_agent_body_can_fill_pending_system_prompt(tmp_path):
    path = tmp_path / "pending.agent.fya"
    path.write_text("system_prompt: _\n---\nfilled from body\n", encoding="utf-8")
    cls = compile_fya_class(path)
    assert cls.system_prompt.source == "filled from body"


def test_agent_hash_includes_body():
    first = parse_fya("---\nfirst")
    second = parse_fya("---\nsecond")
    trailing = parse_fya("---\nfirst\n\n")
    assert _fya_hash(first) != _fya_hash(second)
    assert _fya_hash(first) == _fya_hash(trailing)


def test_real_mixed_order_agent_compiles(fixtures_dir):
    path = fixtures_dir / "fya" / "body" / "mixed-order.agent.fya"
    cls = compile_fya_class(path, project_root=fixtures_dir)
    assert cls.system_prompt.source == "# Mixed-order system prompt"
    assert cls.description.source == "Agent with body, a named block, and a script"
