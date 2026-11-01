"""磁盘上多块排列文件的解析与真实 Agent 编译矩阵。"""

from __future__ import annotations

import pytest

from flowing.compiler import compile_fya_class
from flowing.parser import parse_fya


_CASES = [
    (
        "order-body-two-named.agent.fya",
        True,
        ["description", "model_tag"],
        True,
        "Body first.",
        "body-two-named",
    ),
    (
        "order-named-plain-named.agent.fya",
        False,
        ["system_prompt", "description"],
        True,
        "This separator and text stay in the prompt.",
        "named-plain-named",
    ),
    (
        "order-fenced-blocks.agent.fya",
        True,
        ["description"],
        True,
        "$body_fake:",
        "fenced-blocks",
    ),
    (
        "order-body-named-inline-script.agent.fya",
        True,
        ["description"],
        False,
        "Body before a named block.",
        None,
    ),
    (
        "order-legacy-three-blocks.agent.fya",
        False,
        ["system_prompt", "model_tag"],
        True,
        "Legacy prompt.",
        "legacy-three-blocks",
    ),
    (
        "order-blank-body.agent.fya",
        True,
        [],
        True,
        "",
        "blank-body",
    ),
    (
        "order-body-named-plain-script.agent.fya",
        True,
        ["description"],
        True,
        "Body first.",
        "body-named-plain-script",
    ),
]


@pytest.mark.parametrize(
    "filename,has_body,block_names,has_script,prompt_marker,script_marker",
    _CASES,
)
def test_multi_block_file_order(
    fixtures_dir, filename, has_body, block_names, has_script,
    prompt_marker, script_marker,
):
    path = fixtures_dir / "fya" / "body" / filename
    doc = parse_fya(path.read_text(encoding="utf-8"))
    assert (doc.body is not None) is has_body
    assert list(doc.blocks) == block_names
    assert (doc.script is not None) is has_script

    cls = compile_fya_class(path, project_root=fixtures_dir)
    assert prompt_marker in cls.system_prompt.source
    if script_marker is not None:
        assert script_marker in doc.script
    else:
        assert "$script:" in cls.description.source
