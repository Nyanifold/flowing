"""匿名正文、具名块与脚本的组合顺序矩阵。"""

from __future__ import annotations

import textwrap

import pytest

from flowing.errors import FormatError
from flowing.parser import split_fya


def test_body_named_block_then_legacy_script():
    raw = split_fya(textwrap.dedent("""\
        ---
        Body
        ---
        $description:
        Description
        ---
        $script:
        pass
        """))
    assert raw.body == "Body\n"
    assert raw.blocks == {"description": "Description\n"}
    assert raw.script == "pass\n"


def test_body_then_multiple_named_blocks_and_script():
    raw = split_fya(textwrap.dedent("""\
        ---
        Body
        ---
        $description:
        First
        ---
        $metadata:
        Second
        ---
        $script:
        pass
        """))
    assert raw.body == "Body\n"
    assert raw.blocks == {"description": "First\n", "metadata": "Second\n"}
    assert raw.script == "pass\n"


def test_blank_body_can_end_at_legacy_script_header():
    raw = split_fya("---\n\n---\n$script:\npass")
    assert raw.body == "\n"
    assert raw.script == "pass"


def test_named_block_plain_separator_then_next_named_block():
    raw = split_fya(textwrap.dedent("""\
        ---
        $first:
        A
        ---
        ordinary text
        ---
        $second:
        B
        """))
    assert raw.body is None
    assert raw.blocks == {
        "first": "A\n---\nordinary text\n",
        "second": "B\n",
    }


def test_direct_script_after_body_named_block_is_named_content():
    raw = split_fya("---\nBody\n---\n$description:\nDesc\n$script:\nnot a script")
    assert raw.body == "Body\n"
    assert raw.blocks == {"description": "Desc\n$script:\nnot a script"}
    assert raw.script is None


def test_fences_reset_across_body_named_block_and_script():
    raw = split_fya(textwrap.dedent("""\
        ---
        Body
        ```md
        $body_fake:
        ```
        ---
        $description:
        Desc
        ~~~md
        $named_fake:
        ~~~
        ---
        $script:
        pass
        """))
    assert "$body_fake:" in raw.body
    assert raw.blocks == {"description": "Desc\n~~~md\n$named_fake:\n~~~\n"}
    assert raw.script == "pass\n"


def test_plain_separator_after_named_block_does_not_create_body():
    raw = split_fya("---\n$first:\nA\n---\nordinary text")
    assert raw.body is None
    assert raw.blocks == {"first": "A\n---\nordinary text"}


def test_body_then_named_plain_separator_then_script():
    raw = split_fya(textwrap.dedent("""\
        ---
        Body
        ---
        $description:
        Desc
        ---
        ordinary text
        ---
        $script:
        pass
        """))
    assert raw.body == "Body\n"
    assert raw.blocks == {"description": "Desc\n---\nordinary text\n"}
    assert raw.script == "pass\n"


def test_malformed_header_after_body_is_rejected():
    with pytest.raises(FormatError, match="invalid block header"):
        split_fya("---\nBody\n---\n$bad[0]:\ncontent")


def test_duplicate_path_after_body_transition_is_rejected():
    with pytest.raises(FormatError, match="duplicate block path"):
        split_fya(textwrap.dedent("""\
            ---
            Body
            ---
            $description:
            First
            ---
            $description:
            Second
            """))
