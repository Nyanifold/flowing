"""匿名正文块切分：真实文件与文本边界回归。"""

from __future__ import annotations

import textwrap

import pytest

from flowing.errors import FormatError
from flowing.parser import parse_fya, split_fya


def test_bare_script_header_after_body_is_content():
    raw = split_fya(textwrap.dedent("""\
        description: demo
        ---
        # Prompt

        Body text.
        $script:
        pass
        """))
    assert raw.body == "# Prompt\n\nBody text.\n$script:\npass\n"
    assert raw.blocks == {}
    assert raw.script is None


def test_body_accepts_legacy_separator_before_script():
    raw = split_fya("---\nBody line\n---\n$script:\npass")
    assert raw.body == "Body line\n"
    assert raw.script == "pass"


def test_plain_separator_inside_body_is_content():
    raw = split_fya("---\nBefore\n---\nnot a block header\nAfter")
    assert raw.body == "Before\n---\nnot a block header\nAfter"
    assert raw.blocks == {}


def test_fenced_separators_and_headers_are_body_content():
    raw = split_fya(textwrap.dedent("""\
        ---
        Before
        ```markdown
        ---
        $fake:
        $script:
        ```
        After
        ---
        $script:
        pass
        """))
    assert raw.body == ("Before\n```markdown\n---\n$fake:\n$script:\n```\nAfter\n")
    assert raw.blocks == {}
    assert raw.script == "pass\n"


def test_tilde_fence_and_longer_closing_fence():
    raw = split_fya("---\n~~~md\n$fake:\n---\n~~~~\nBody\n---\n$script:\npass")
    assert "$fake:\n---\n" in raw.body
    assert raw.script == "pass"


def test_unclosed_fence_consumes_everything_to_eof():
    raw = split_fya("---\n```\n$fake:\n---\n$script:\npass")
    assert raw.body == "```\n$fake:\n---\n$script:\npass"
    assert raw.blocks == {}
    assert raw.script is None


def test_named_block_fence_preserves_legacy_following_block():
    raw = split_fya(textwrap.dedent("""\
        ---
        $system_prompt:
        ```text
        $fake:
        ---
        ```
        ---
        $script:
        pass
        """))
    assert raw.blocks == {"system_prompt": "```text\n$fake:\n---\n```\n"}
    assert raw.script == "pass\n"


def test_direct_header_inside_named_block_remains_content():
    raw = split_fya("---\n$x:\nfirst\n$script:\nnot a real script")
    assert raw.blocks == {"x": "first\n$script:\nnot a real script"}
    assert raw.script is None


def test_empty_body_is_distinct_from_missing_body():
    assert split_fya("a: 1\n---\n").body == ""
    assert split_fya("a: 1\n").body is None


def test_real_yaml_flow_scalars_do_not_split(fixtures_dir):
    path = fixtures_dir / "fya" / "body" / "yaml-flow.fya"
    doc = parse_fya(path.read_text(encoding="utf-8"))
    assert "---" in doc.fields["description"]
    assert "second line" in doc.fields["description"]
    assert "---" in doc.fields["other"]
    assert "still scalar" in doc.fields["other"]
    assert doc.body == "Anonymous body starts here.\n"


def test_column_zero_separator_in_quoted_scalar_remains_invalid_yaml():
    with pytest.raises(FormatError, match="unexpected document separator"):
        parse_fya('description: "first\n---\nsecond"')


def test_real_legacy_file_keeps_named_blocks(fixtures_dir):
    path = fixtures_dir / "fya" / "body" / "legacy.agent.fya"
    doc = parse_fya(path.read_text(encoding="utf-8"))
    assert doc.body is None
    assert doc.blocks == {
        "system_prompt": "First named block.\n\n```text\n$still_content:\n```\n",
    }
    assert 'return "legacy"' in doc.script
