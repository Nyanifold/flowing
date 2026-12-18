"""``flowing.parser`` —— ``.fya`` 字面前端与声明字段装配机制。

.. rubric:: 功能介绍

字面管线把文本转换为 :class:`FyaDocument`（或中间的 :class:`RawFya`），
字段管线再由 :func:`assemble_fields` 按调用方声明的策略装配后端对象。
:class:`FyaDocument` 分四部分：

- ``fields``：各 YAML 段合并后的映射（``_`` 已映射为 :data:`flowing.parsable.PENDING`；
  ``entry_fields`` 声明的资源列表已规范化为 ``list[EntryRef]``）；
- ``blocks``：具名块（``$<点分路径>:``）块体原文，原样持有、不填回——
  填回（merge）属装配层；
- ``body``：匿名正文块原文；
- ``script``：``$script`` 块原文。

本模块与资源无关：不内置 "agent" / "tool" / "skill" 等任何关键词；
“哪些字段是资源列表”由调用方经 ``entry_fields`` 声明，“路径形态怎么
推断名字”由调用方经 :class:`flowing.paths.NamingRules` 提供。

.. rubric:: ``.fya`` 词法规则（本模块管辖的全部语法）

- 文件由 YAML 段、可选匿名正文与具名块组成，顶头且独占一行的 ``---``
  是候选分隔符；文件可由 ``---`` 开头。具名块按合法 ``$<点分路径>:``
  块头识别，其余后继段解析为映射时作为 YAML 配置；多个配置段合并到
  ``fields``，重复顶层字段报错；
- 匿名正文与普通具名块中的顶头围栏优先于分节：开围栏后的信息串不得
  含反引号；闭围栏只去右侧空白，标记字符相同且长度不短于开围栏。
  围栏内的分隔线与块头都是内容，未闭合围栏延伸到 EOF；
- ``$script`` 是 Python 脚本：字符串、括号和续行中的分隔线归脚本，
  完整块经 AST 语法校验；原文单独取出，不进 ``blocks``；
- YAML 标量恰为 ``_`` → :data:`~flowing.parsable.PENDING` （递归进嵌套
  dict/list）；``$"_"`` 是普通字符串不受影响；非字符串 YAML 值保持原生
  类型（``Parsable`` 包装是装配层职责）。

.. rubric:: 边界

- 不 merge 具名块（填回规则与导航在装配层）；
- 不做引用解析：``EntryRef.raw`` 保留原始字符串，形态判别经
  :func:`flowing.paths.classify_ref`，实际查找在各 registry；
- 除共享 ``name`` 身份断言外，不识别资源专属字段；``tools`` / ``args``
  等字段的语义全部由调用方经 :class:`FieldSpec` 提供。

.. seealso::

    - :mod:`flowing.paths` —— 引用形态与命名词汇。
    - :mod:`flowing.compiler` —— 合成层（内存类 / 落盘 ``.py`` 两形态
      同源），共享本前端。
"""

from __future__ import annotations   # 注解延迟求值：配合 TYPE_CHECKING 破注解级循环边

import ast
import io
import re
import tokenize
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Mapping, Sequence

from ruamel.yaml import YAML   # 全项目统一 ruamel（与 flowing.model 同库）
from ruamel.yaml.error import MarkedYAMLError, YAMLError
from ruamel.yaml.nodes import MappingNode

from flowing.errors import FormatError, MissingFieldError, NameMismatchError
from flowing.parsable import PENDING
from flowing.paths import NamingRules, classify_ref, infer_name

__all__ = [
    "EntryRef",
    "FieldSpec",
    "FyaDocument",
    "RawFya",
    "assemble_fields",
    "parse_fya",
    "split_fya",
    "normalize_entries",
    "split_as",
    "load_fya_yaml",
]

# ---------------------------------------------------------------------------
# 产物类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntryRef:
    """资源列表条目的字面规范化产物。

    .. rubric:: 功能介绍

    ``tools:`` / ``subagents:`` / ``skills:`` 列表项的统一形态：原始引用
    串不拆、别名落定、覆写映射原样持有。本类型只携带“指向谁、叫什么、
    临时附言”三件字面事实——解析到目标（注册表查找 / 候选链探测）不在
    此层。

    .. rubric:: 使用示例

    ``- ./payment as pay: {args: [...]}`` 产出：

    .. code-block:: python

        EntryRef(raw="./payment", alias="pay",
                 body={"args": [...]})

    .. rubric:: 行为要点

    - ``raw`` 从不被本模块内部解析——路径内的 ``::``、限定名的 ``ns::``
      都原样保留；消费方按需再调 :func:`flowing.paths.classify_ref`
      分流。
    - ``alias`` 在规范化后永远有值（推断规则见
      :func:`normalize_entries`），是后续一切匹配（装配层深层块导航、
      冲突检测、LLM 可见名）的唯一键。

    .. seealso:: :func:`normalize_entries` —— 唯一构造通道。
    """

    raw: str
    """``as`` 前的原始字符串：路径 / 裸名 / ``ns::name``，不拆。"""

    alias: str
    """最终别名：显式 ``as`` 值 > 限定名 name 段 > 裸名本身 > 路径形态
    经 :func:`flowing.paths.infer_name` 推断。"""

    body: Mapping[str, Any] = field(default_factory=dict)
    """单键映射项的值（如 ``{args: [...]}``）；字符串项
    为空映射。内容对本模块不透明——命名取中性的“映射体”，不预设
    “覆写”语义（语义解释归各资源装配层 / ``Agent.add_tool`` 等消费方）。"""


@dataclass(frozen=True)
class RawFya:
    """:func:`split_fya` 的中间产物：文本切分结果，YAML 尚未加载。

    .. rubric:: 功能介绍

    公开供调试与测试；正常调用方应使用 :func:`parse_fya` 一次走完。
    """

    yaml_text: str
    """各 YAML 段按文件顺序组成的文档流（以 ``---`` 连接；可能为空串）。"""

    blocks: dict[str, str]
    """具名块路径 → 块体原文（不含 ``$script``）。"""

    script: str | None
    """``$script`` 块体原文；无则 ``None``。"""

    body: str | None = None
    """匿名正文块原文；空正文为 ``""``，未声明为 ``None``。"""

    _yaml_sections: tuple[tuple[int, str], ...] = field(
        default=(), repr=False, compare=False)
    """各 YAML 配置段的 ``(1-based 起始行号, 原始文本)``，供诊断定位。"""


@dataclass(frozen=True)
class FyaDocument:
    """``.fya`` 文件的字面解析终产物（:func:`parse_fya` 的返回）。

    .. rubric:: 功能介绍

    “字段已汇总、具名块未填回、未求值”的声明文档：``fields`` 中 ``_`` 已是
    :data:`~flowing.parsable.PENDING`、声明为资源列表的字段已是
    ``list[EntryRef]``；``blocks`` 原样持有等待装配层填回；``script``
    等待装配层编译为类体方法。

    .. rubric:: 行为要点

    - 产出值都是“生的”：具名块是原始字符串，YAML 值是原生类型；
      不构造 ``Parsable``、不做文件查找、不校验字段语义。
    - 不变量：``blocks`` 的 key 唯一（重复路径在切分期已报错）且
      不含 ``$script``。
    """

    fields: dict[str, Any]
    """各 YAML 段合并的字段（``_`` → ``PENDING`` 已映射；``entry_fields`` 列表
    已规范化为 ``list[EntryRef]``）。"""

    blocks: dict[str, str]
    """具名块（路径 → 原文），未填回。"""

    script: str | None
    """``$script`` 块原文；无则 ``None``。"""

    body: str | None = None
    """匿名正文块原文，由后端映射为对应语义字段。"""


@dataclass(frozen=True)
class FieldSpec:
    """一个声明字段的装配策略。

    .. rubric:: 功能介绍

    :func:`assemble_fields` 按 specs 表的声明顺序分派字段。``apply`` 接收
    调用方的装配对象与字段值，把校验、归一化和状态合成留给声明方；缺省
    ``apply`` 的条目只把字段标记为保留字段，不执行其他动作。

    .. rubric:: 使用示例

    .. code-block:: python

        def apply_description(target, value):
            target.description = value

        specs = {
            "name": FieldSpec(pending_as_missing=True),
            "description": FieldSpec(apply_description, required=True),
        }

    .. rubric:: 行为要点

    - ``required=True`` 时，字段未声明、值为 ``None``，或按
      ``pending_as_missing`` 规则视同未声明 → :class:`MissingFieldError`。
    - ``pending_as_missing=False`` 时 :data:`PENDING` 是实际声明值，照常
      进入 ``apply``；为 ``True`` 时视同未声明。
    - ``name`` 是共享身份断言字段：非空声明值与 ``target.identity`` 不同
      → :class:`NameMismatchError`，不调用 ``apply``。

    .. seealso:: :func:`assemble_fields` —— 字段分派内核。
    """

    apply: Callable[[Any, Any], None] | None = None
    """字段处理器，参数为 ``(target, value)``；缺省仅保留字段。"""

    required: bool = False
    """字段是否必须具有实际声明值。"""

    pending_as_missing: bool = False
    """:data:`PENDING` 是否视同未声明。"""


_FIELD_MISSING = object()
"""字段未声明的内部哨兵。"""


def assemble_fields(fields: Mapping[str, Any], target: Any, *,
                    specs: Mapping[str, FieldSpec]) -> Any:
    """按声明策略把字段逐步装配到目标对象。

    .. rubric:: 功能介绍

    这是声明式文件后端的共享分派机制，不构造固定中间产物。``target`` 是
    调用方私有的装配对象，必须提供字符串属性 ``identity`` 与 ``source``，
    以及 ``apply_extra(name, value)`` 方法。字段 handler 可直接读取此前
    合成到 target 上的状态，因此允许显式的阶段与字段依赖。

    .. rubric:: 使用示例

    .. code-block:: python

        assemble_fields(doc.fields, builder, specs={
            "name": FieldSpec(),
            "metadata": FieldSpec(apply_metadata),
            "args": FieldSpec(apply_args),
        })

    .. rubric:: 行为要点

    - 按 ``specs`` 的顺序处理保留字段；未声明的可选字段不调用 handler。
    - ``name`` 执行身份一致性断言；``None`` 视同未声明，PENDING 是否
      视同未声明由其 :class:`FieldSpec` 决定。
    - 未列入 specs 的字段按原映射顺序逐个交给 ``target.apply_extra``。
    - handler 抛出的异常原样传播，不包装、不中断语义。
    - 返回原 ``target``，便于调用方继续组合后续装配阶段。

    :param fields: 已加载的顶层字段映射。
    :param target: 调用方的可变装配对象。
    :param specs: 保留字段名到装配策略的映射，声明顺序即处理顺序。
    :return: 原装配对象。
    :raises flowing.errors.MissingFieldError: 必填字段无实际声明值。
    :raises flowing.errors.NameMismatchError: 声明名与推断身份不符。
    """

    for name, spec in specs.items():
        value = fields.get(name, _FIELD_MISSING)
        pending_missing = value is PENDING and spec.pending_as_missing
        if name == "name":
            if value is _FIELD_MISSING or value is None or pending_missing:
                continue
            if value != target.identity:
                raise NameMismatchError(value, target.identity, target.source)
            continue
        if value is _FIELD_MISSING or pending_missing or (spec.required and value is None):
            if spec.required:
                raise MissingFieldError(name, target.source)
            continue
        if spec.apply is not None:
            spec.apply(target, value)
    for name, value in fields.items():
        if name not in specs:
            target.apply_extra(name, value)
    return target


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def parse_fya(
    text: str,
    *,
    entry_fields: Collection[str] = (),
    naming: NamingRules | None = None,
) -> FyaDocument:
    """``.fya`` 文本 → :class:`FyaDocument` （字面层流水一次走完）。

    .. rubric:: 功能介绍

    主管线（顺序不变量）：

    1. :func:`split_fya` 提取 YAML 文档流、匿名正文、具名块、``$script``；
    2. :func:`load_fya_yaml` 合并各 YAML 映射（``_`` → ``PENDING`` 递归映射）；
    3. 对 ``entry_fields`` 声明的字段调 :func:`normalize_entries`
       规范化资源列表；其余字段原样不动。

    具名块填回（含深层导航、PENDING 替换规则）是装配层职责。

    .. rubric:: 使用示例

    .. code-block:: python

        from flowing.runtime import AGENT_NAMING

        # agent 装配层（有资源列表字段）
        doc = parse_fya(text, entry_fields={"subagents", "tools"},
                        naming=AGENT_NAMING)
        # tool / skill 装配层（无资源列表）
        doc = parse_fya(text)

    .. rubric:: 行为要点

    - 各 YAML 段按文件顺序合并，重复顶层字段 → :class:`FormatError`，
      包括值相同或其中一个值为 ``PENDING`` 的情况；嵌套映射不跨段合并。
    - ``entry_fields`` 中声明但文件里不存在的字段：不报错（缺省视为
      无声明——字段缺失语义由装配层按“必填 / 可选”各自决定）。
    - 声明字段的值不是列表 → :class:`FormatError` （资源列表必须是
      YAML 列表）。
    - ``naming`` 仅在条目规范化遇路径形态时需要；其余形态可缺省。
    - 边缘情况：空文件 / 仅 YAML 无块 / 仅块无 YAML——均合法，
      ``fields`` 与 ``blocks`` 相应为空。

    :param text: ``.fya`` 文件全文。
    :param entry_fields: 声明为资源列表的字段名集合（值会被规范化
        为 ``list[EntryRef]``）。
    :param naming: 路径形态条目的别名推断规则表。
    :return: 规范化后的声明文档。
    :raises flowing.errors.FormatError: 声明字段的值不是列表；或切分 /
        YAML 加载阶段发现非法结构（块路径重复、块头不合法、顶层非映射、
        YAML 语法错误等）。

    .. seealso:: :class:`FyaDocument` —— 产物契约。
    """
    raw = split_fya(text)
    fields = _load_raw_yaml(raw)
    for name in entry_fields:
        if name in fields:
            items = fields[name]
            if not isinstance(items, list):
                raise FormatError(f"resource list field {name!r} must be a YAML list")
            fields[name] = normalize_entries(items, naming=naming)
    return FyaDocument(fields=fields, blocks=raw.blocks, script=raw.script, body=raw.body)


# ---------------------------------------------------------------------------
# 第 1 层：文本切分
# ---------------------------------------------------------------------------

_LINE_PATTERN = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+")
"""物理行切分模式：仅识别 CRLF / LF / CR，不拆 U+2028 等 Unicode 字符。"""


def _split_lines(text: str) -> list[str]:
    """按物理换行符（CRLF / LF / CR）切分行，与 Python tokenizer / AST 一致。"""
    return _LINE_PATTERN.findall(text)


def _join_yaml_parts(parts: Sequence[str]) -> str:
    """按原换行边界拼接多段 YAML，不向已有行尾额外插入空行。"""
    if not parts:
        return ""
    joined = [parts[0]]
    for part in parts[1:]:
        prev = joined[-1]
        if prev and not prev.endswith(("\n", "\r")):
            joined.append("\n---\n")
        else:
            joined.append("---\n")
        joined.append(part)
    return "".join(joined)


_BLOCK_HEADER_PATTERN = re.compile(r"^\$([A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*):$")
"""块头模式：``$<点分路径>:`` 独占一行；段字符集不含 ``[``，下标段天然失配。"""


_FENCE_PATTERN = re.compile(r"^(`{3,}|~{3,})([^\r\n]*)")
"""顶头围栏：反引号或波浪线至少三个，后接信息串。"""


def _block_header_at(lines: list[str], index: int) -> str | None:
    if index >= len(lines):
        return None
    match = _BLOCK_HEADER_PATTERN.match(lines[index].rstrip("\r\n"))
    return match.group(1) if match is not None else None


def _separated_header_at(lines: list[str], index: int) -> str | None:
    header = _block_header_at(lines, index)
    if header is None and index < len(lines):
        source = lines[index].rstrip("\r\n")
        if source.startswith("$"):
            raise FormatError(
                f"invalid block header (line {index + 1}): {source!r}"
                " — must be $<dotted path>: (segment charset [A-Za-z0-9_-], no index segments)")
    return header


def _is_yaml_mapping(text: str) -> bool:
    """按节点类型识别配置段，重复键等构造错误留给 YAML 加载层。"""
    try:
        return isinstance(YAML(typ="safe").compose(text), MappingNode)
    except YAMLError:
        return False


def _fence_start(line: str) -> tuple[str, int] | None:
    match = _FENCE_PATTERN.match(line)
    if match is None:
        return None
    marker = match.group(1)
    if "`" in match.group(2):
        return None
    return marker[0], len(marker)


def _fence_end(line: str, fence: tuple[str, int]) -> bool:
    char, minimum = fence
    stripped = line.rstrip()
    return (len(stripped) >= minimum and set(stripped) == {char})


def _next_separator(lines: list[str], start: int) -> int:
    """YAML 段按顶头且独占一行的分隔符切分。"""
    return next((i for i in range(start, len(lines))
                 if lines[i].rstrip("\r\n") == "---"), len(lines))


def _text_section_end(lines: list[str], start: int) -> int:
    """文本段的围栏内保留分隔符，未闭合围栏延伸到 EOF。"""
    fence = None
    for index in range(start, len(lines)):
        line = lines[index]
        if fence is not None:
            if _fence_end(line, fence):
                fence = None
        elif line.rstrip("\r\n") == "---":
            return index
        else:
            fence = _fence_start(line)
    return len(lines)


def _script_section_end(lines: list[str], start: int) -> int:
    """用 Python token 定位脚本边界，再以 AST 校验完整脚本。"""
    end = len(lines)
    depth = 0
    statement_start = True
    tokens = tokenize.generate_tokens(
        io.StringIO("".join(lines[start:]), newline=None).readline)
    try:
        for token in tokens:
            index = start + token.start[0] - 1
            if (token.type == tokenize.OP and token.string == "-"
                    and token.start[1] == 0 and depth == 0 and statement_start
                    and lines[index].rstrip("\r\n") == "---"):
                end = index
                break
            if token.type == tokenize.OP:
                if token.string in ("(", "[", "{"):
                    depth += 1
                elif token.string in (")", "]", "}"):
                    depth -= 1
            if token.type == tokenize.NEWLINE:
                statement_start = True
            elif token.type not in (
                tokenize.NL, tokenize.INDENT, tokenize.DEDENT,
                tokenize.COMMENT, tokenize.ENDMARKER,
            ):
                statement_start = False
    except (tokenize.TokenError, SyntaxError):
        # 未闭合字符串、括号及缩进错误交由 AST 统一诊断，不把半段代码
        # 当作可执行脚本，也不通过 SyntaxError 猜测分节边界。
        pass
    script = "".join(lines[start:end])
    try:
        ast.parse(script, filename="<fya $script>")
    except SyntaxError as exc:
        line = start + (exc.lineno or 1)
        raise FormatError(f"invalid Python in $script (line {line}): {exc.msg}") from exc
    return end


def split_fya(text: str) -> RawFya:
    """``.fya`` 文本 → YAML 文档流、匿名正文、具名块与 Python 脚本。

    .. rubric:: 功能介绍

    文件首个分隔符之前是 YAML 段，可为空。顶头且独占一行的 ``---``
    后紧跟合法 ``$<点分路径>:`` 时开启具名块；没有具名块头的后继段，
    完整解析为 YAML 映射时归入配置文档流，否则作为文本。多个 YAML 段
    可位于文本或脚本前后，交由 :func:`load_fya_yaml` 合并。

    .. rubric:: 行为要点

    - 块路径字符集为 ``[A-Za-z0-9_-]+``，不支持 ``[n]`` 下标段；路径重复
      或 ``$script`` 重复 → :class:`FormatError`。
    - 匿名正文至多一个，原文进 :attr:`RawFya.body`；声明为空时为 ``""``，
      未声明时为 ``None``。普通文本后继段与原分隔线保留在当前文本块；
      被 YAML 或具名块隔开的第二个匿名正文 → :class:`FormatError`。
    - 文本中的开围栏必须顶头，由至少三个反引号或波浪线开始，后续信息串
      不得含反引号，可含 ``c++`` 等符号。闭围栏仅删除右侧空白，须顶头、
      字符相同且长度不少于开围栏。围栏内不分节，未闭合时延伸到 EOF。
    - YAML 段内的顶头 ``---`` 一律分节，缩进后的分隔线由 YAML 解析器
      处理。普通文本不能仅因它是合法 YAML 字符串就被识别成配置。
    - ``$script`` 由 Python tokenizer 识别字符串、括号和续行边界，完整
      脚本经 AST 校验；本函数不执行脚本，不对脚本应用 Markdown 围栏规则。
    - 匿名正文与普通具名块中的裸 ``$key:`` 不单独开块；分隔符后以 ``$``
      开头却不是合法块头的行 → :class:`FormatError`。
    - 块体保留原文；``$script`` 单独进 :attr:`RawFya.script`。

    .. rubric:: 使用示例

    .. code-block:: python

        raw = split_fya("description: demo\\n---\\n你好，Agent。\\n---\\n$script:\\npass")
        # raw.body == "你好，Agent。\\n"
        # raw.script == "pass"

    :param text: ``.fya`` 文件全文。
    :return: :class:`RawFya` （YAML 文档流 / 匿名正文 / 具名块 / ``$script``）。
    :raises flowing.errors.FormatError: 块头非法、块重复或 Python 脚本语法错误。

    .. seealso:: :func:`load_fya_yaml` —— 紧接着的 YAML 加载层。
    """
    lines = _split_lines(text)
    yaml_sections: list[tuple[int, str]] = []
    blocks: dict[str, str] = {}
    block_lines: dict[str, int] = {}
    body: str | None = None
    body_line: int | None = None
    script: str | None = None
    script_line: int | None = None
    current_path: str | None = None
    current_kind: str | None = None
    current_line: int | None = None
    parts: list[str] = []

    def close_current():
        nonlocal body, body_line, script, script_line
        nonlocal current_kind, current_path, current_line, parts
        content = "".join(parts)
        if current_kind == "body":
            if body is not None:
                raise FormatError(
                    f"the anonymous body block appears more than once "
                    f"(line {current_line}, first declared at line {body_line})")
            body = content
            body_line = current_line
        elif current_path == "script":
            if script is not None:
                raise FormatError(
                    f"the $script block appears more than once "
                    f"(line {current_line}, first declared at line {script_line})")
            script = content
            script_line = current_line
        elif current_path is not None:
            if current_path in blocks:
                raise FormatError(
                    f"duplicate block path: ${current_path}: "
                    f"(line {current_line}, first declared at line {block_lines[current_path]})")
            blocks[current_path] = content
            block_lines[current_path] = current_line or 1
        current_kind = current_path = current_line = None
        parts = []

    start = 0
    first = True
    while start <= len(lines):
        header = None if first else _separated_header_at(lines, start)
        if header is not None:
            close_current()
            header_line = start + 1
            if header == "script" and script is not None:
                raise FormatError(
                    f"the $script block appears more than once "
                    f"(line {header_line}, first declared at line {script_line})")
            if header in blocks:
                raise FormatError(
                    f"duplicate block path: ${header}: "
                    f"(line {header_line}, first declared at line {block_lines[header]})")
            current_kind = "block"
            current_path = header
            current_line = header_line
            start += 1
            end = (_script_section_end(lines, start) if header == "script"
                   else _text_section_end(lines, start))
            parts = ["".join(lines[start:end])]
        else:
            end = _next_separator(lines, start)
            content = "".join(lines[start:end])
            if first or _is_yaml_mapping(content):
                close_current()
                if content:
                    yaml_sections.append((start + 1, content))
            else:
                end = _text_section_end(lines, start)
                content = "".join(lines[start:end])
                if current_kind is not None and current_path != "script":
                    # 无块头且不是配置的后继段仍属当前文本；原分隔线是
                    # 正文的一部分。独立匿名正文之间则须经过 YAML 段分隔。
                    parts.extend((lines[start - 1], content))
                else:
                    close_current()
                    current_kind = "body"
                    current_line = start + 1
                    parts = [content]
        if end == len(lines):
            break
        start = end + 1
        first = False

    close_current()
    yaml_text = _join_yaml_parts([section for _, section in yaml_sections])
    return RawFya(yaml_text=yaml_text, blocks=blocks, body=body, script=script,
                  _yaml_sections=tuple(yaml_sections))


# ---------------------------------------------------------------------------
# YAML 加载(含 _ → PENDING 映射)
# ---------------------------------------------------------------------------


def load_fya_yaml(text: str) -> dict[str, Any]:
    """合并 YAML 文档流中的映射，标量 ``_`` 递归映射为 ``PENDING``。

    .. rubric:: 功能介绍

    ``.fya`` 配置段与 skill ``.md`` frontmatter 共用的 YAML 加载器——
    保证 ``_`` → ``PENDING`` 语义全框架只有这一处实现。

    .. rubric:: 行为要点

    - 支持以 ``---`` 分隔的多个 YAML 文档；空文档跳过，各映射按顺序
      合并。重复顶层字段 → :class:`FormatError`，不覆盖也不深度合并。
    - 映射规则：YAML 标量值恰为字符串 ``"_"`` →
      :data:`~flowing.parsable.PENDING`，递归作用于嵌套 dict/list
      （``args: {description: _}`` 内同样生效）；``$"_"`` 等其它字符串
      原样（RAW 语义无涉本层）。
    - 列表项位置的 ``PENDING`` 在本层不报错：``tools: [payment, _]``
      可以加载；但 :func:`normalize_entries` 会拒绝（列表项无别名
      寻址通道，``_`` 无法兑现——见该函数）。
    - 非字符串 YAML 值保持原生类型（``max_turns: 10`` → ``int``）；
      ``Parsable`` 包装属装配层。
    - 空文本 → 空 dict；顶层不是映射（如标量 / 列表）→
      :class:`FormatError` （报文含首个非注释非空行的行号）；YAML 语法
      错误 → :class:`FormatError` （包装原始异常，报文含行号）。
    - 本函数不做环境变量展开、不做 ``$`` 引用解析（那是 Parsable
      求值期）。

    .. rubric:: 使用示例

    .. code-block:: python

        from flowing.parsable import PENDING

        load_fya_yaml("a: _")["a"] is PENDING          # True

    :param text: 单段 YAML 或多文档 YAML 文本。
    :return: 合并后的顶层映射 dict。
    :raises flowing.errors.FormatError: 顶层不是映射、顶层字段重复或 YAML 语法错误。

    .. seealso:: :data:`flowing.parsable.PENDING` —— 哨兵语义本体。
    """
    return _load_yaml_sections(((1, text),))


def _load_raw_yaml(raw: RawFya) -> dict[str, Any]:
    """按切分记录的源文件起始行号加载 ``RawFya`` 中的全部 YAML 段。"""
    if raw._yaml_sections:
        return _load_yaml_sections(raw._yaml_sections)
    return _load_yaml_sections(((1, raw.yaml_text),)) if raw.yaml_text else {}


def _shift_yaml_error(exc: YAMLError, offset: int) -> None:
    """将单段 YAML 异常中的行号偏移回原 ``.fya`` 文件行号。"""
    if offset and isinstance(exc, MarkedYAMLError):
        if exc.problem_mark is not None:
            exc.problem_mark.line += offset
        if exc.context_mark is not None and exc.context_mark is not exc.problem_mark:
            exc.context_mark.line += offset


def _load_yaml_sections(sections: Sequence[tuple[int, str]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    seen_lines: dict[Any, int] = {}
    doc_index = 0
    for start_line, section_text in sections:
        offset = start_line - 1
        yaml = YAML(typ="safe")
        try:
            for node in yaml.compose_all(section_text):
                doc_index += 1
                if node is None:
                    continue
                doc_line = start_line + (
                    node.start_mark.line if node.start_mark is not None else 0)
                document = yaml.constructor.construct_document(node)
                if document is None:
                    continue
                if not isinstance(document, dict):
                    raise FormatError(
                        f".fya top level must be a mapping, got "
                        f"{type(document).__name__} in document {doc_index} "
                        f"(line {doc_line})")
                doc_key_lines: dict[Any, int] = {}
                if isinstance(node, MappingNode):
                    for key_node, _ in node.value:
                        if key_node.start_mark is not None:
                            key_line = start_line + key_node.start_mark.line
                            try:
                                key_obj = yaml.constructor.construct_object(key_node)
                                doc_key_lines.setdefault(key_obj, key_line)
                            except (YAMLError, TypeError):
                                continue
                repeated = data.keys() & document.keys()
                if repeated:
                    details = ", ".join(
                        f"{key!r} (line {doc_key_lines.get(key, doc_line)}, "
                        f"first declared at line {seen_lines[key]})"
                        for key in sorted(repeated, key=str)
                    )
                    raise FormatError(
                        f"duplicate top-level YAML field in document {doc_index}: "
                        f"{details}")
                data.update(document)
                for key in document:
                    seen_lines[key] = doc_key_lines.get(key, doc_line)
        except YAMLError as exc:
            _shift_yaml_error(exc, offset)
            raise FormatError(f".fya top-level YAML syntax error:\n{exc}") from exc
    return _map_pending(data)


def _map_pending(value: Any) -> Any:
    """递归把 YAML 标量值 ``"_"`` 映射为 ``PENDING`` （嵌套 dict/list 内同样生效）。"""
    if isinstance(value, dict):
        return {k: _map_pending(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_pending(v) for v in value]
    if value == "_" and isinstance(value, str):
        return PENDING
    return value


# ---------------------------------------------------------------------------
# 第 2 层:列表条目规范化
# ---------------------------------------------------------------------------

_AS_PATTERN = re.compile(r"\s+as\s+")
"""``as`` 切分模式:两侧至少一空白;全框架唯一定义(条目与覆写参数共用)。"""


def split_as(s: str) -> tuple[str, str | None]:
    """``"<ref> as <alias>"`` → ``(ref, alias)``；无 ``as`` → ``(s, None)``。

    .. rubric:: 功能介绍

    ``as`` 语法的唯一切分实现。两个消费点：本模块的条目规范化
    （资源列表项）与装配层的覆写参数项判别（``working_dir as cwd``
    → ``param_aliases``）。

    .. rubric:: 行为要点

    - 按两侧至少一个空白的 ``as`` 切分；出现多个 ``as`` →
      :class:`FormatError` （嵌套引用无意义，几乎必为笔误）；
    - ``as`` 任一侧为空串 → :class:`FormatError`；
    - 返回的两段均 ``strip``；内部空白原样保留（``ref`` 可能是含
      目录段的路径，但不会含首尾空白）。
    - 本函数不校验 ref / alias 的字符集与形态（各属
      :func:`flowing.paths.classify_ref` 与装配层）。

    .. rubric:: 使用示例

    .. code-block:: python

        split_as("payment as pay") == ("payment", "pay")
        split_as("payment") == ("payment", None)
        split_as("a  as  b") == ("a", "b")   # 空白宽容

    :param s: 引用串（可含 ``as``）。
    :return: ``(ref, alias)`` 二元组；无 ``as`` 时 ``alias`` 为 ``None``。
    :raises flowing.errors.FormatError: 出现多个 ``as``，或任一侧为空。
    """
    parts = _AS_PATTERN.split(s)
    if len(parts) > 2:
        raise FormatError(f"multiple as in one entry: {s!r}")
    ref = parts[0].strip()
    alias = parts[1].strip() if len(parts) == 2 else None
    if not ref or (alias is not None and not alias):
        raise FormatError(f"both sides of as must be non-empty: {s!r}")
    return ref, alias


def normalize_entries(
    items: list[Any],
    *,
    naming: NamingRules | None = None,
) -> list[EntryRef]:
    """资源列表 → ``list[EntryRef]`` （``as`` 切分 + 形态判别 + 别名推断）。

    .. rubric:: 功能介绍

    逐条处理顺序（不变量）：

    1. 形态校验：项须为字符串（纯引用）或单键映射
       （``{<引用>: <覆写映射>}``）；其余（含多键映射、标量）→
       :class:`FormatError`；
    2. :func:`split_as` 切分引用串；
    3. :func:`flowing.paths.classify_ref` 判别形态（路径前缀优先——
       路径内 ``::`` 不解析；否则按第一个 ``::`` 为限定名）；
    4. 别名推断（首个命中者生效），规则见下表。

    .. list-table:: 别名推断（按优先级，首个命中者生效）
       :header-rows: 1

       * - 情形
         - 别名取值
       * - 显式 ``as`` （``- payment as pay``）
         - ``as`` 右侧的别名
       * - 限定名（``ns::name``）
         - 第一个 ``::`` 后的 ``name`` 段
       * - 裸名
         - 引用串本身
       * - 路径形态（``./a/payment`` 等）
         - 经 :func:`flowing.paths.infer_name` 推断（需 ``naming``
           规则表，否则 :class:`FormatError`）

    .. rubric:: 行为要点

    - 列表项为 ``PENDING`` （YAML 写了 ``- _``）→ :class:`FormatError`：
      列表项没有别名无法被深层块寻址，``_`` 在此是永远无法兑现的
      承诺（``PENDING`` 只存在于可按名寻址的位置：标量字段与覆写值）。
    - 单键映射的值为 ``PENDING`` （``- payment: _``）→ 解析为空
      覆写 ``{}`` （空补丁语义：声明了覆写位、内容为空，可从原始定义
      全量回填）；值为标量 / 列表 → :class:`FormatError` （覆写集合必须
      是映射或 ``_``）。
    - 重复别名不在本层报错：撞名检测（``EntryNameConflictError``）
      是装配层职责（它需要目标身份做 glob 例外判定，本层没有）。
    - 本函数不解析 ``raw`` （不读文件、不查注册表）；不解释 ``body``
      内容。

    .. rubric:: 使用示例

    .. code-block:: python

        from flowing.runtime import AGENT_NAMING

        normalize_entries(["payment as pay", "./a/payment",
                           {"builtin::web-search": {"visible": True}}],
                          naming=AGENT_NAMING)
        # → [EntryRef("payment", "pay", {}),
        #    EntryRef("./a/payment", "payment", {}),
        #    EntryRef("builtin::web-search", "web-search", {"visible": True})]

    :param items: 资源列表项（字符串或单键映射）。
    :param naming: 路径形态条目的别名推断规则表。
    :return: 规范化后的 ``EntryRef`` 列表。
    :raises flowing.errors.FormatError: 项形态非法、列表项为 ``PENDING``、
        覆写集合不是映射或 ``_``、路径形态条目缺 ``naming``。

    .. seealso:: :func:`parse_fya` —— 按 ``entry_fields`` 调用本函数。
    """
    refs: list[EntryRef] = []
    for item in items:
        # 1. 形态校验：字符串（纯引用）或单键映射；其余 -> FormatError
        if isinstance(item, str):
            ref_str, body = item, {}
        elif isinstance(item, Mapping):
            if len(item) != 1:
                raise FormatError(f"entry must be a single-key mapping: {item!r}")
            ref_str, body = next(iter(item.items()))
            if body is PENDING:
                body = {}   # 覆写位 PENDING = 空补丁语义
            elif not isinstance(body, Mapping):
                raise FormatError(f"override set must be a mapping or _ (PENDING): {item!r}")
        else:
            if item is PENDING:
                # 列表项 PENDING：无别名无法被深层块寻址，永远无法兑现
                raise FormatError("list items may not be _ (PENDING)")
            raise FormatError(f"entry must be a string or a single-key mapping: {item!r}")
        if not isinstance(ref_str, str):
            raise FormatError(f"entry reference must be a string: {ref_str!r}")
        # 2. as 切分
        raw, alias = split_as(ref_str)
        # 3. 形态判别（路径前缀优先；否则按第一个 :: 为限定名）
        kind = classify_ref(raw)
        # 4. 别名推断：显式 as > 限定名 name 段 > 裸名本身 > 路径形态 infer_name
        if alias is None:
            if kind == "qualified":
                alias = raw.split("::", 1)[1]
            elif kind == "bare":
                alias = raw
            else:   # 路径形态：经 infer_name 推断（naming 必传）
                if naming is None:
                    raise FormatError(
                        f"alias inference for path-form entries requires a naming rule table: {raw!r}")
                alias = infer_name(raw, naming=naming)
        refs.append(EntryRef(raw=raw, alias=alias, body=body))
    return refs
