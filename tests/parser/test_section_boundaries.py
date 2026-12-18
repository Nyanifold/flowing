"""YAML 多段、文本围栏与 Python 脚本的分节边界。"""

import ast

import pytest

from flowing.compiler import _fya_hash, compile_fya_class
from flowing.errors import FormatError
from flowing.parser import load_fya_yaml, parse_fya, split_fya
from flowing.parsable import PENDING
from flowing.plugins.skills.registry import _parse_skill_fya
from flowing.tool.registry import ToolRegistry


@pytest.mark.parametrize("leading", ["", "---\n"])
def test_yaml_mapping_sections_merge(leading):
    text = leading + "description: demo\n---\nargs: {value: str}\n---\nmetadata: {ready: _}\n"
    doc = parse_fya(text)
    assert doc.fields == {
        "description": "demo", "args": {"value": "str"},
        "metadata": {"ready": PENDING},
    }
    assert doc.body is None
    assert load_fya_yaml(split_fya(text).yaml_text) == doc.fields


def test_yaml_sections_merge_before_entry_normalization():
    doc = parse_fya("description: demo\n---\ntools: [builtin::pass as action]\n",
                    entry_fields={"tools"})
    assert doc.fields["tools"][0].alias == "action"


@pytest.mark.parametrize("text", [
    "description: one\n---\ndescription: two\n",
    "metadata: {a: 1}\n---\nmetadata: {b: 2}\n",
    "description: one\n---\ndescription: one\n",
    "description: _\n---\ndescription: two\n",
])
def test_yaml_sections_reject_duplicate_top_level_keys(text):
    with pytest.raises(FormatError, match="duplicate.*field"):
        parse_fya(text)


def test_duplicate_key_inside_yaml_section_is_an_error():
    with pytest.raises(FormatError, match="duplicate"):
        parse_fya("description: demo\n---\nmetadata: {}\nmetadata: {}\n")


def test_yaml_after_named_block_and_script():
    doc = parse_fya("---\n$description:\nname: literal text\n---\nmetadata: {a: 1}\n"
                    "---\n$script:\npass\n---\nargs: {value: str}\n")
    assert doc.blocks == {"description": "name: literal text\n"}
    assert doc.fields == {"metadata": {"a": 1}, "args": {"value": "str"}}
    assert doc.script == "pass\n"


def test_body_can_be_between_yaml_sections():
    doc = parse_fya("description: demo\n---\nBody text\n---\nmetadata: {a: 1}\n")
    assert doc.body == "Body text\n"
    assert doc.fields == {"description": "demo", "metadata": {"a": 1}}


def test_separate_anonymous_bodies_are_rejected():
    with pytest.raises(FormatError, match="anonymous body.*more than once"):
        split_fya("---\nFirst body\n---\na: 1\n---\nSecond body\n")


def test_equivalent_yaml_section_layout_has_the_same_hash():
    assert _fya_hash(parse_fya("a: 1\nb: 2\n")) == _fya_hash(
        parse_fya("---\na: 1\n---\nb: 2\n"))


@pytest.mark.parametrize("line", ["```inline code```", "```c`++", " ```c++", "\t```"])
def test_non_fence_line_does_not_hide_script(line):
    raw = split_fya(f"---\n$system_prompt:\n{line}\n---\n$script:\npass\n")
    assert raw.blocks == {"system_prompt": line + "\n"}
    assert raw.script == "pass\n"


@pytest.mark.parametrize("opening,closing", [
    ("```c++", "``` \t"), ("````c++ !", "`````"), ("~~~c++", "~~~~\t"),
])
def test_fence_accepts_language_symbols_and_trailing_closing_whitespace(opening, closing):
    content = f"{opening}\n---\n$fake:\n{closing}\n"
    raw = split_fya("---\n" + content + "---\n$script:\npass\n")
    assert raw.body == content
    assert raw.script == "pass\n"
    assert raw.blocks == {}


@pytest.mark.parametrize("closing", [" ```", "    ```", "\t```", "```extra", "~~", "~~~"])
def test_fence_only_closes_with_matching_column_zero_marker(closing):
    content = "```text\n" + closing + "\n---\n$fake:\nexample\n```\n"
    raw = split_fya("---\n" + content + "---\n$script:\npass\n")
    assert raw.body == content
    assert raw.blocks == {}
    assert raw.script == "pass\n"


@pytest.mark.parametrize("source", [
    'FENCE = """\n```python\n"""\n',
    'TEXT = """\n---\n$fake:\n"""\n',
    'TEXT = f"""\n---\n$fake:\n{1 + 2}\n"""\n',
    "NUMBER = (\n---\n1\n)\n",
    "~~~1\n",
])
def test_script_uses_python_boundaries(source):
    raw = split_fya("---\n$script:\n" + source + "---\n$description:\nExample\n")
    assert raw.script == source
    assert raw.blocks == {"description": "Example\n"}
    ast.parse(raw.script)


def test_script_ast_reports_invalid_syntax_at_original_line():
    with pytest.raises(FormatError, match=r"invalid Python.*line 3"):
        split_fya("---\n$script:\ndef setup(self)\n    pass\n---\na: 1\n")


@pytest.mark.parametrize("source", [
    'TEXT = """\n---\n$fake:\n',
    "NUMBER = (\n1\n---\n$fake:\n",
    "if True:\n    pass\n  pass\n",
])
def test_invalid_script_lexical_structure_is_reported(source):
    with pytest.raises(FormatError, match="invalid Python"):
        split_fya("---\n$script:\n" + source)


def test_script_parsing_does_not_execute_python():
    source = "raise RuntimeError('must not execute during parsing')\n"
    assert split_fya("---\n$script:\n" + source).script == source


def test_yaml_quoted_fence_text_does_not_hide_configuration_sections():
    doc = parse_fya('---\na: "first\n```python\nlast"\n---\nb: 2\n')
    assert "```python" in doc.fields["a"]
    assert doc.fields["b"] == 2
    assert doc.body is None


def test_multi_yaml_agent_compiles(fixtures_dir):
    path = fixtures_dir / "fya" / "sections" / "multi-yaml.agent.fya"
    cls = compile_fya_class(path, project_root=fixtures_dir)
    assert cls.description.source == "Agent with multiple YAML sections"
    assert cls.metadata == {"mode": "sections"}
    assert "# Instructions" in cls.system_prompt.source
    assert cls.marker(None).startswith("\n```python\n---\n$literal:")


def test_multi_yaml_tool_loads(fixtures_dir):
    path = fixtures_dir / "fya" / "sections" / "multi-yaml.tool.fya"
    tool = ToolRegistry().get(str(path))
    assert tool.definition.name == "multi-yaml"
    assert tool.definition.params_schema["text"]["type"] == "string"


def test_multi_yaml_skill_loads(fixtures_dir):
    path = fixtures_dir / "fya" / "sections" / "multi-yaml.skill.fya"
    skill = _parse_skill_fya(path, "multi-yaml")
    assert skill.description.source == "Skill with multiple YAML sections"
    assert skill.content.source == "# Instructions\nReview the supplied text."
    assert skill.args_schema["text"]["type"] == "string"
    assert skill.on_load(None, {}) == "loaded"


@pytest.mark.parametrize("indicator,body,expected", [
    ("|", "  Demo\n", "Demo\n"),
    ("|-", "  Demo\n", "Demo"),
    ("|+", "  Demo\n", "Demo\n"),
    ("|+", "  Demo\n\n", "Demo\n\n"),
    (">", "  Demo\n", "Demo\n"),
    (">+", "  Demo\n", "Demo\n"),
    (">+", "  Demo\n\n", "Demo\n\n"),
])
def test_multi_yaml_preserves_block_scalar_chomping(indicator, body, expected):
    text = f"description: {indicator}\n{body}---\na: 1\n"
    assert parse_fya(text).fields["description"] == expected
    assert load_fya_yaml(split_fya(text).yaml_text)["description"] == expected
    assert load_fya_yaml(text)["description"] == expected


@pytest.mark.parametrize("sep_char", ["\u2028", "\u2029", "\x85"])
def test_script_unicode_line_separators_keep_physical_line_alignment(sep_char):
    source = f'value = "a{sep_char}b"\n'
    raw = split_fya("---\n$script:\n" + source + "---\n$description:\ntext\n")
    assert raw.script == source
    assert raw.blocks == {"description": "text\n"}


def test_script_cr_line_endings_split_correctly():
    text = "---\r$script:\rx = 1\r---\r$description:\rtext\r"
    raw = split_fya(text)
    assert raw.script == "x = 1\r"
    assert raw.blocks == {"description": "text\r"}


def test_compile_agent_preserves_unicode_line_separator_in_script(tmp_path):
    fya = tmp_path / "unicode_sep.agent.fya"
    fya.write_text(
        'description: demo\n'
        '---\n'
        '$script:\n'
        'MARKER = "a\u2028b"\n'
        'def get_marker(self):\n'
        '    return "c\u2028d"\n',
        encoding="utf-8",
    )
    cls = compile_fya_class(fya, project_root=tmp_path)
    assert cls.get_marker(None) == "c\u2028d"


def test_yaml_error_reports_source_line_numbers():
    text = (
        "description: demo\n"
        "---\n"
        "$system_prompt:\n"
        "Prompt\n"
        "More prompt\n"
        "---\n"
        "metadata: {}\n"
        "metadata: {}\n"
    )
    with pytest.raises(FormatError) as exc_info:
        parse_fya(text)
    message = str(exc_info.value)
    assert "line 7" in message
    assert "line 8" in message


def test_cross_section_duplicate_yaml_field_reports_source_lines():
    text = (
        "description: one\n"
        "---\n"
        "$system_prompt:\n"
        "Prompt\n"
        "---\n"
        "metadata: {}\n"
        "description: two\n"
    )
    with pytest.raises(FormatError) as exc_info:
        parse_fya(text)
    message = str(exc_info.value)
    assert "line 7" in message
    assert "first declared at line 1" in message


def test_duplicate_block_and_body_report_source_lines():
    with pytest.raises(FormatError, match=r"line 7.*first declared at line 2"):
        split_fya("---\n$description:\nfirst\n---\na: 1\n---\n$description:\nsecond\n")
    with pytest.raises(FormatError, match=r"line 6.*first declared at line 2"):
        split_fya("---\nFirst body\n---\na: 1\n---\nSecond body\n")

