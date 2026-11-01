"""Skill 匿名正文块与 Tool 禁止正文的实际文件验收。"""

from __future__ import annotations

import pytest

from flowing.errors import FormatError
from flowing.plugins.skills.registry import _parse_skill_fya
from flowing.tool.registry import ToolRegistry


def test_real_skill_body_and_on_load(fixtures_dir):
    path = fixtures_dir / "fya" / "body" / "skill-with-body.skill.fya"
    skill = _parse_skill_fya(path, "skill-with-body")
    assert skill.description.source == "Skill declared with an anonymous body"
    assert skill.content.source.startswith("# Review checklist")
    assert "---\n$not_a_block:\n$script:\n" in skill.content.source
    assert skill.content.source.endswith("Check error paths first.")
    assert skill.on_load({}) == "loaded"


def test_skill_body_conflicts_with_concrete_content(tmp_path):
    path = tmp_path / "conflict.skill.fya"
    path.write_text(
        "description: demo\ncontent: concrete\n---\nanonymous\n",
        encoding="utf-8")
    with pytest.raises(FormatError, match="both content and an anonymous body"):
        _parse_skill_fya(path, "conflict")


def test_tool_rejects_real_body_file(fixtures_dir):
    path = fixtures_dir / "fya" / "body" / "tool-with-body.tool.fya"
    with pytest.raises(FormatError, match="blocks unsupported by Tool"):
        ToolRegistry().get(str(path))
