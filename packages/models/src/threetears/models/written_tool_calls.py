"""Tool calls a model wrote into its reply as text, instead of making them.

A model that can call tools sometimes writes the call out as markup in its reply rather than making
it: the reply ends ``<invoke name="look_up"><parameter name="q">ferry</parameter>``, often unclosed.
The provider hands back text and no ``tool_calls``, so an agent loop takes the markup as the answer,
shows it to the person, and nothing runs. Each model family writes its own syntax:

- **Anthropic's** ``<invoke name="NAME">`` with ``<parameter name="KEY">VALUE</parameter>`` values,
  bare or inside ``<function_calls>``, and ``<tool_use name="NAME">{json arguments}</tool_use>``. A
  model on the Claude subscription route (the Claude CLI, where tools are served over MCP) writes
  the first, sometimes under the CLI's own name for the tool, ``mcp__<server>__<name>``.
- **Hermes'** ``<function=NAME>`` with ``<parameter=KEY>VALUE`` blocks, each optionally closed.
- ``<tool_call>{"name": ..., "arguments": {...}}</tool_call>``, and **GLM's**
  ``<tool_call>NAME<arg_key>KEY</arg_key><arg_value>VALUE</arg_value>``.
- **DeepSeek's** ``<｜DSML｜ invoke name="NAME">`` with ``<｜DSML｜ parameter name="KEY">`` values, and
  its native block ``<｜tool▁calls▁begin｜>`` holding ``<｜tool▁call▁begin｜>`` calls: V3
  ``function<｜tool▁sep｜>NAME`` then the arguments as fenced JSON, V3.1 ``NAME<｜tool▁sep｜>{json}``.
  Its arguments must be a JSON object; a call whose name or arguments cannot be read without guessing
  is no call (it is still stripped).

Every syntax is one row of :data:`WRITTEN_CALL_OPENERS`, which :func:`has_written_tool_call` (the
detector) and :func:`strip_written_tool_calls` (the stripper) both read, so a syntax one knows the
other knows. Every row is parsed into calls by :func:`parse_written_tool_calls`, except a Hermes
``<parameter=`` (read with the ``<function=`` before it) and the ``<function_calls>`` wrapper (the
``<invoke>`` blocks inside it are the calls).

**Values.** A value is kept as the text the model wrote, stripped of surrounding whitespace: the
tool's own argument schema coerces ``"42"`` to an int where it declares one. The one exception is an
``<invoke>`` value that is a JSON list or object, which is how that syntax writes one; a tool
declaring a list refuses the text of it. A truncated final block still yields what it has.

**Promotion.** :func:`promote_written_tool_calls` turns a finished message's written calls into
real ``tool_calls``, but only when the message made no call of its own and every written call names
a tool the caller bound (matched through :func:`match_bound_tool_name`, which undoes 3tears' own
renaming: the wire form of a dotted name, and the CLI's ``mcp__<server>__`` prefix) whose name is a
valid tool name. Anything less is left alone: a call to a tool the caller never bound is not the
caller's to run, and the markup stays so a caller can see it and ask the model again. Prose that
merely mentions a function, or shows a tag in passing, parses to nothing.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from collections.abc import Iterable, Sequence
from typing import Any, Final

from langchain_core.messages import AIMessage, AIMessageChunk, ToolCall
from langchain_core.messages.tool import tool_call, tool_call_chunk
from langchain_core.tools import BaseTool
from uuid_utils import uuid7

from threetears.models.tool_name_translation import mangle_tool_name
from threetears.models.tool_name_validation import is_valid_tool_name
from threetears.observe import get_logger

__all__ = [
    "WRITTEN_CALLS_DROPPED",
    "WRITTEN_CALL_OPENERS",
    "bound_tool_names",
    "has_written_tool_call",
    "log_dropped",
    "log_promoted",
    "match_bound_tool_name",
    "parse_written_tool_calls",
    "promote_written_tool_calls",
    "resolved_written_calls",
    "strip_written_tool_calls",
]

_logger = get_logger(__name__)

#: The most distinct calls one reply may write and have run. A model stuck repeating itself writes
#: thousands until its output runs out (4357 copies of one call, in samhla on 2026-12-03, whose
#: results then overflowed every later call's context); past this many, none is run and the caller
#: asks the model again.
_MAX_WRITTEN_CALLS: Final = 64

#: The ``response_metadata`` key a reply carries when ``drop_unpromoted`` cut written calls from it that cannot
#: run (to a tool that was not bound, or too broken to read), whether or not prose is left: the names the cut
#: calls were written under, a list, empty when no call in the markup could be read (a tag cut off before its
#: name closed). With the markup gone the text no longer shows that the model wrote a call, and prose such as
#: "Sure." promises an action that never happens, so this is how a reader (``WrittenToolCallMiddleware``)
#: still knows the reply was a call that did not run. Not set for markup echoed beside a call the model made:
#: that reply's call runs. Set by :func:`promote_written_tool_calls` and by the stream filter alike.
WRITTEN_CALLS_DROPPED: Final = "written_calls_dropped"

# ``<function=NAME>``: the name is any run of non-space, non-``>`` characters.
_FUNCTION_OPEN_RE = re.compile(r"<\s*function\s*=\s*([^>\s]+)\s*>", re.IGNORECASE)

# ``<parameter=KEY>VALUE``: the value runs to its ``</parameter>``, the next ``<parameter=``, a
# ``</function>``, or the end (a truncated final block). Non-greedy, so an unclosed value stops at
# the first boundary rather than swallowing its siblings.
_PARAMETER_RE = re.compile(
    r"<\s*parameter\s*=\s*([^>\s]+)\s*>(.*?)"
    r"(?:</\s*parameter\s*>|(?=<\s*parameter\s*=)|(?=<\s*/\s*function)|\Z)",
    re.IGNORECASE | re.DOTALL,
)

# ``<tool_call>{json}</tool_call>``: the whole JSON payload.
_TOOL_CALL_RE = re.compile(r"<\s*tool_call\s*>(.*?)</\s*tool_call\s*>", re.IGNORECASE | re.DOTALL)
# Any ``<tool_call>`` block, closed or running to the next one or the end: what the stripper removes.
_TOOL_CALL_BLOCK_RE = re.compile(
    r"<\s*tool_call\s*>.*?(?:</\s*tool_call\s*>|(?=<\s*tool_call\s*>)|\Z)", re.IGNORECASE | re.DOTALL
)

# GLM: the name bare where the JSON form opens a brace, often unclosed.
_GLM_CALL_RE = re.compile(
    r"<\s*tool_call\s*>\s*([A-Za-z_][\w.\-]*)\s*(<\s*arg_key\s*>.*?)?"
    r"(?:</\s*tool_call\s*>|(?=<\s*tool_call\s*>)|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_GLM_ARG_RE = re.compile(
    r"<\s*arg_key\s*>(.*?)</\s*arg_key\s*>\s*<\s*arg_value\s*>(.*?)"
    r"(?:</\s*arg_value\s*>|(?=<\s*arg_key\s*>)|(?=</\s*tool_call\s*>)|\Z)",
    re.IGNORECASE | re.DOTALL,
)

# DeepSeek: the tag word bracketed by U+FF5C FULLWIDTH VERTICAL LINE on both sides.
_DSML = "<｜DSML｜"
_DSML_INVOKE_RE = re.compile(
    _DSML + r'\s*invoke\s+name\s*=\s*"([^"]+)"\s*>(.*?)(?:</' + _DSML[1:] + r"\s*invoke\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_DSML_PARAM_RE = re.compile(
    _DSML + r'\s*parameter\s+name\s*=\s*"([^"]+)"[^>]*>(.*?)(?:</' + _DSML[1:] + r"\s*parameter\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
# Every DSML tag, open or close.
_DSML_ANY_RE = re.compile(r"</?" + _DSML[1:] + r"[^>]*>", re.IGNORECASE)

# DeepSeek's native block: U+FF5C FULLWIDTH VERTICAL LINE and U+2581 LOWER ONE EIGHTH BLOCK in its token
# words. A block or call left unclosed runs to the end of the reply.
_DS_CALLS_BEGIN = "<｜tool▁calls▁begin｜>"
_DS_CALLS_END = "<｜tool▁calls▁end｜>"
_DS_CALL_BEGIN = "<｜tool▁call▁begin｜>"
_DS_CALL_END = "<｜tool▁call▁end｜>"
_DS_SEP = "<｜tool▁sep｜>"
_DS_CALLS_BLOCK_RE = re.compile(re.escape(_DS_CALLS_BEGIN) + r".*?(?:" + re.escape(_DS_CALLS_END) + r"|\Z)", re.DOTALL)
# One call: its body runs to its end token, the next call, the block's end, or the end of the reply.
_DS_CALL_RE = re.compile(
    re.escape(_DS_CALL_BEGIN)
    + r"(.*?)(?:"
    + re.escape(_DS_CALL_END)
    + r"|(?="
    + re.escape(_DS_CALL_BEGIN)
    + r")|(?="
    + re.escape(_DS_CALLS_END)
    + r")|\Z)",
    re.DOTALL,
)
# Any of its tokens, left over once the blocks are cut.
_DS_TOKEN_RE = re.compile(r"<｜tool▁(?:calls?▁(?:begin|end)|sep)｜>")
_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)

# Anthropic: other attributes may come before or after the name. An unclosed block ends at the next
# block of its kind, so its values stay its own.
_INVOKE_RE = re.compile(
    r"""<\s*invoke\b[^>]*?\bname\s*=\s*["']([^"']*)["'][^>]*>(.*?)(?:</\s*invoke\s*>|(?=<\s*invoke\b)|\Z)""",
    re.IGNORECASE | re.DOTALL,
)
_INVOKE_PARAM_RE = re.compile(
    r"""<\s*parameter\b[^>]*?\bname\s*=\s*["']([^"']*)["'][^>]*>(.*?)(?:</\s*parameter\s*>|(?=<\s*parameter\b)|\Z)""",
    re.IGNORECASE | re.DOTALL,
)
_TOOL_USE_RE = re.compile(
    r"""<\s*tool_use\b[^>]*?\bname\s*=\s*["']([^"']*)["'][^>]*>(.*?)(?:</\s*tool_use\s*>|(?=<\s*tool_use\b)|\Z)""",
    re.IGNORECASE | re.DOTALL,
)
_INVOKE_BLOCK_RE = re.compile(r"<\s*invoke\b[^>]*>.*?(?:</\s*invoke\s*>|\Z)", re.IGNORECASE | re.DOTALL)
_TOOL_USE_BLOCK_RE = re.compile(r"<\s*tool_use\b[^>]*>.*?(?:</\s*tool_use\s*>|\Z)", re.IGNORECASE | re.DOTALL)
_FUNCTION_CALLS_TAG_RE = re.compile(r"</?\s*function_calls\b[^>]*>", re.IGNORECASE)

#: How each written-call syntax's opening tag starts, after ``<``, as a regular expression: the one
#: list of what a model may write a call in. Each row has a strip rule in
#: :func:`strip_written_tool_calls`, and a stream that holds back markup until it is decided starts
#: holding at the first of these.
WRITTEN_CALL_OPENERS: tuple[str, ...] = (
    r"function\s*=",
    r"parameter\s*=",
    r"tool_call\b",
    r"invoke\b",
    r"tool_use\b",
    r"function_calls\b",
    "｜DSML｜",
    "｜tool▁calls▁begin｜",
    "｜tool▁call▁begin｜",
)

#: a run of calls written the way a flattened history shows past ones: ``[Tool calls: name({...}), ...]``
#: (the Claude CLI route renders an assistant turn's calls so, and a model that reads them writes its
#: own calls in the same form instead of making them)
BRACKET_CALLS_OPENER = r"\[\s*tool\s+calls\s*:"
_BRACKET_CALLS_OPEN_RE = re.compile(BRACKET_CALLS_OPENER, re.IGNORECASE)

#: where any written call starts: a tag opener, or a bracketed run of calls
WRITTEN_CALL_START_RE = re.compile(
    r"<\s*(?:" + "|".join(WRITTEN_CALL_OPENERS) + ")|" + BRACKET_CALLS_OPENER, re.IGNORECASE
)
_WRITTEN_CALL_RE = WRITTEN_CALL_START_RE

#: an opening tag the reply was cut off inside, before its ``>``: no block rule reads it, so it goes to the end
_CUT_OFF_TAG_RE = re.compile(r"<\s*(?:" + "|".join(WRITTEN_CALL_OPENERS) + r")[^>]*\Z", re.IGNORECASE)

#: three or more line breaks in a row, LF or CRLF, where a cut block left them; they close up to one blank line,
#: written in the run's first line break
_BLANK_RUN_RE = re.compile(r"(\r?\n)(?:\r?\n){2,}")

#: closing tags left behind when a model ends a bracketed call with the tag form's closers
_STRAY_CLOSERS_RE = re.compile(r"</\s*(?:parameter|invoke|tool_use|function)\s*>", re.IGNORECASE)

#: the block rules the stripper cuts by, in order, before the Hermes form, which runs to the end
_CUT_RULES = (
    _DS_CALLS_BLOCK_RE,
    _DS_CALL_RE,
    _DS_TOKEN_RE,
    _DSML_INVOKE_RE,
    _DSML_ANY_RE,
    _TOOL_CALL_BLOCK_RE,
    _INVOKE_BLOCK_RE,
    _TOOL_USE_BLOCK_RE,
    _FUNCTION_CALLS_TAG_RE,
)

#: The CLI's name for a tool it serves over MCP: ``mcp__<server>__<tool>``. The server name has no
#: double underscore, so the first ``__`` after it ends the prefix.
_MCP_PREFIX_RE = re.compile(r"^mcp__(?:[^_]|_(?!_))+__")


def has_written_tool_call(text: str) -> bool:
    """Whether ``text`` holds the markup of a tool call written out instead of made.

    Keyed on the tag forms (``<function=``, ``<invoke``, ``<tool_call>``...), so prose that uses the
    word "function" does not trip it. A match does not mean a call parses out of it: a truncated
    or malformed block is detected and parses to nothing.

    :param text: the model's reply text
    :ptype text: str
    :return: whether written-call markup is present
    :rtype: bool
    """
    return bool(text) and bool(_WRITTEN_CALL_RE.search(text))


def strip_written_tool_calls(text: str) -> str:
    """``text`` without any of the written-call markup this module recognises.

    What is left is what the model said to the person, its paragraphs kept. Empty means the reply
    was a written call and nothing else, whichever syntax it was written in. A Hermes block runs to
    the end of the reply (it has no reliable end), so everything after a ``<function=`` goes, as does
    an opening tag the reply ended inside, before its ``>``. Where a cut sat inside a line, the text on
    either side rejoins with one space (none when neither side had any); where it crossed lines, the
    line breaks around it stay and the spaces beside them go. Three or more line breaks in a row
    close up to one blank line, in LF or CRLF as the run was written.

    :param text: the model's reply text
    :ptype text: str
    :return: the text with every recognised call block removed, stripped
    :rtype: str
    """
    if not text:
        return ""
    # each cut leaves a mark, so the whitespace around it is judged once every block is gone
    mark = _cut_mark(text)
    out = text
    for (start, end), _calls in reversed(_bracket_calls(text)):
        out = out[:start] + mark + out[end:]
    for rule in _CUT_RULES:
        out = rule.sub(mark, out)
    opens = list(_FUNCTION_OPEN_RE.finditer(out))
    if opens:
        out = out[: opens[0].start()]
    out = _PARAMETER_RE.sub(mark, out)
    out = _STRAY_CLOSERS_RE.sub(mark, out)
    out = _CUT_OFF_TAG_RE.sub(mark, out)
    out = re.sub(r"(\s*)" + re.escape(mark) + r"(?:\s*" + re.escape(mark) + r")*(\s*)", _rejoined, out)
    return _BLANK_RUN_RE.sub(lambda run: run.group(1) * 2, out).strip()


def _cut_mark(text: str) -> str:
    """A character ``text`` does not hold, to mark where the stripper cut.

    :param text: the model's reply text
    :ptype text: str
    :return: the mark: NUL, or the first private-use character ``text`` lacks
    :rtype: str
    """
    return next(ch for ch in ("\x00", *map(chr, range(0xE000, 0xF900))) if ch not in text)


def _rejoined(cut: re.Match[str]) -> str:
    """What one cut (a run of marks and the whitespace around it) leaves between the text on its sides.

    Only the whitespace outside the run counts: whitespace between two cut blocks was the markup's. Line
    breaks there stay, so a paragraph break around a block is kept; otherwise one space, or none when
    neither side had whitespace.

    :param cut: the run, its leading and trailing whitespace as groups 1 and 2
    :ptype cut: re.Match[str]
    :return: the text that replaces it
    :rtype: str
    """
    outside = cut.group(1) + cut.group(2)
    breaks = "".join(re.findall(r"\r?\n", outside))
    return breaks or (" " if outside else "")


def _invoke_value(value: str) -> Any:
    """An ``<invoke>`` parameter's value: a JSON list or object read as one, anything else the text.

    :param value: the value as written, stripped
    :ptype value: str
    :return: the parsed list or object, or the text
    :rtype: Any
    """
    if value.startswith(("[", "{")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _deepseek_call(body: str) -> tuple[str, dict[str, Any]] | None:
    """One DeepSeek-native call's body as ``(name, args)``; ``None`` when it cannot be read without guessing.

    V3 writes ``function<｜tool▁sep｜>NAME`` and the arguments on the lines after, usually fenced as
    JSON; V3.1 writes ``NAME<｜tool▁sep｜>`` and the JSON. A name holding whitespace, or arguments that
    are not a JSON object, make no call.

    :param body: the text between a call's begin token and its end
    :ptype body: str
    :return: the call, or ``None``
    :rtype: tuple[str, dict[str, Any]] | None
    """
    head, separator, tail = body.partition(_DS_SEP)
    if not separator:
        return None
    if head.strip() == "function":
        name, _newline, raw = tail.partition("\n")
    else:
        name, raw = head, tail
    name = name.strip()
    fenced = _JSON_FENCE_RE.match(raw)
    text = (fenced.group(1) if fenced else raw).strip()
    try:
        args: Any = json.loads(text) if text else {}
    except json.JSONDecodeError:  # NOSILENT: arguments that are not JSON make no call; the markup is still cut
        args = None
    readable = bool(name) and not any(ch.isspace() for ch in name) and isinstance(args, dict)
    return (name, args) if readable else None


def _named_args(pairs: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    """The ``(key, value)`` pairs as arguments, a blank key dropped.

    :param pairs: the keys as written and their values
    :ptype pairs: Iterable[tuple[str, Any]]
    :return: the arguments
    :rtype: dict[str, Any]
    """
    return {key.strip(): value for key, value in pairs if key.strip()}


def _literal(node: ast.expr) -> Any:
    """A call argument written as a Python or JSON literal (``true``/``false``/``null`` read as JSON's).

    :param node: the argument's expression
    :ptype node: ast.expr
    :return: its value
    :rtype: Any
    :raises ValueError: the expression is not a literal
    """
    json_names = {"true": True, "false": False, "null": None}

    class _JsonNames(ast.NodeTransformer):
        def visit_Name(self, name: ast.Name) -> ast.AST:  # noqa: N802 -- ast's visitor naming
            if name.id in json_names:
                return ast.copy_location(ast.Constant(json_names[name.id]), name)
            return name

    return ast.literal_eval(_JsonNames().visit(node))


def _bracket_calls(text: str) -> list[tuple[tuple[int, int], list[tuple[str, dict[str, Any]]]]]:
    """Each ``[Tool calls: name({...}), ...]`` run in ``text``: its span and its calls.

    The run ends at the first ``]`` after which everything read so far parses as calls, so a ``]``
    inside an argument does not end it early.

    :param text: the model's reply text
    :ptype text: str
    :return: ``((start, end), [(name, args), ...])`` for each run that parses
    :rtype: list[tuple[tuple[int, int], list[tuple[str, dict[str, Any]]]]]
    """
    runs: list[tuple[tuple[int, int], list[tuple[str, dict[str, Any]]]]] = []
    for opened in _BRACKET_CALLS_OPEN_RE.finditer(text):
        if runs and opened.start() < runs[-1][0][1]:
            continue
        body_start = opened.end()
        close = text.find("]", body_start)
        while close != -1:
            calls = _calls_in(text[body_start:close])
            if calls is not None:
                runs.append(((opened.start(), close + 1), calls))
                break
            close = text.find("]", close + 1)
    return runs


def _calls_in(body: str) -> list[tuple[str, dict[str, Any]]] | None:
    """``name({...}), name2({...})`` as calls; ``None`` when it isn't that.

    :param body: the text between ``[Tool calls:`` and a ``]``
    :ptype body: str
    :return: ``[(name, args), ...]``, or ``None``
    :rtype: list[tuple[str, dict[str, Any]]] | None
    """
    try:
        tree = ast.parse(body.strip(), mode="eval").body
    except SyntaxError:  # NOSILENT: text that isn't calls is no call; the caller keeps it as prose
        return None
    nodes = tree.elts if isinstance(tree, ast.Tuple) else [tree]
    calls: list[tuple[str, dict[str, Any]]] = []
    for node in nodes:
        if not isinstance(node, ast.Call) or not isinstance(node.func, (ast.Name, ast.Attribute)):
            return None
        name = ast.unparse(node.func)
        try:
            if node.args:
                args = _literal(node.args[0]) if len(node.args) == 1 else None
            else:
                args = {kw.arg: _literal(kw.value) for kw in node.keywords if kw.arg}
        except ValueError, TypeError, SyntaxError:  # NOSILENT: an argument that isn't a literal makes no call
            return None
        if not isinstance(args, dict):
            return None
        calls.append((name, args))
    return calls


def parse_written_tool_calls(text: str) -> list[ToolCall]:
    """The tool calls a model wrote into ``text``, in every syntax this module knows.

    Names are returned as written; :func:`match_bound_tool_name` says which bound tool one means.
    Each call gets a fresh unique id (``call_<uuid7 hex>``, 37 characters: inside OpenAI's 40), so a
    promoted call never shares an id with another in the history, which providers refuse.

    :param text: the model's reply text
    :ptype text: str
    :return: the calls, as LangChain tool calls; empty when nothing parses
    :rtype: list[ToolCall]
    """
    if not text or not has_written_tool_call(text):
        return []
    found: list[tuple[str, dict[str, Any]]] = []

    # Hermes: each block runs from its open tag to the next one, or the end.
    opens = list(_FUNCTION_OPEN_RE.finditer(text))
    for idx, match in enumerate(opens):
        end = opens[idx + 1].start() if idx + 1 < len(opens) else len(text)
        segment = text[match.end() : end]
        args = _named_args((p.group(1), p.group(2).strip()) for p in _PARAMETER_RE.finditer(segment))
        found.append((match.group(1).strip(), args))

    for call in _DS_CALL_RE.finditer(text):
        parsed = _deepseek_call(call.group(1))
        if parsed is not None:
            found.append(parsed)

    for block in _DSML_INVOKE_RE.finditer(text):
        args = _named_args((p.group(1), p.group(2).strip()) for p in _DSML_PARAM_RE.finditer(block.group(2)))
        found.append((block.group(1).strip(), args))

    for block in _INVOKE_RE.finditer(text):
        args = _named_args(
            (p.group(1), _invoke_value(p.group(2).strip())) for p in _INVOKE_PARAM_RE.finditer(block.group(2))
        )
        found.append((block.group(1).strip(), args))

    for block in _TOOL_USE_RE.finditer(text):
        try:
            body = json.loads(block.group(2).strip() or "{}")
        except json.JSONDecodeError:
            body = {}
        found.append((block.group(1).strip(), body if isinstance(body, dict) else {}))

    for block in _GLM_CALL_RE.finditer(text):
        args = _named_args((p.group(1), p.group(2).strip()) for p in _GLM_ARG_RE.finditer(block.group(2) or ""))
        found.append((block.group(1).strip(), args))

    for _span, calls in _bracket_calls(text):
        found.extend(calls)

    for block in _TOOL_CALL_RE.finditer(text):
        try:
            obj = json.loads(block.group(1).strip())
        except json.JSONDecodeError:  # NOSILENT: a malformed block is no call; its well-formed siblings still count
            continue
        name = obj.get("name") if isinstance(obj, dict) else None
        if not isinstance(name, str):
            continue
        raw_args = obj.get("arguments", obj.get("args", {}))
        found.append((name.strip(), raw_args if isinstance(raw_args, dict) else {}))

    return [tool_call(name=name, args=args, id=f"call_{uuid7().hex}") for name, args in found if name]


def match_bound_tool_name(written: str, bound_names: Sequence[str]) -> str | None:
    """The bound tool a written call names, under the name it was bound with.

    A model writes a tool under whatever name it was shown: the name itself, its wire form (dots
    replaced, :func:`~threetears.models.tool_name_translation.mangle_tool_name`), or on the Claude
    CLI ``mcp__<server>__<wire name>``. An exact match wins; otherwise the written name, its MCP
    prefix removed, must match exactly one bound name in wire form. Two bound names with one wire
    form are not guessed between.

    :param written: the name as the model wrote it
    :ptype written: str
    :param bound_names: the names of the tools the call was made with
    :ptype bound_names: Sequence[str]
    :return: the bound name, or ``None`` when the written name means no bound tool
    :rtype: str | None
    """
    if written in bound_names:
        return written
    wire = mangle_tool_name(_MCP_PREFIX_RE.sub("", written, count=1))
    matches = {name for name in bound_names if mangle_tool_name(name) == wire}
    return matches.pop() if len(matches) == 1 else None


def bound_tool_names(tools: Iterable[Any]) -> list[str]:
    """The names of the caller's own tools among ``tools``, as a call binds them.

    Reads a ``BaseTool``, an OpenAI function spec (``{"type": "function", "function": {"name": ...}}``
    or the flat Responses form), and an Anthropic tool spec (``{"name": ..., "input_schema": ...}``).
    A provider's server tool (Anthropic's web search, say) has none of those shapes and is left
    out: a written call to it is not the caller's to run.

    :param tools: what was bound: tools, or provider tool specs
    :ptype tools: Iterable[Any]
    :return: the names, in order
    :rtype: list[str]
    """
    names: list[str] = []
    for tool in tools:
        name: Any = None
        if isinstance(tool, BaseTool):
            name = tool.name
        elif isinstance(tool, dict):
            function = tool.get("function")
            if isinstance(function, dict):
                name = function.get("name")
            elif "input_schema" in tool or tool.get("type") == "function":
                name = tool.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def resolved_written_calls(text: str, bound_names: Sequence[str]) -> list[ToolCall] | None:
    """The calls written in ``text``, each under its bound tool's name; ``None`` unless all resolve.

    A call written again with the same arguments is one call: a reply means each call once, and a
    model repeating itself writes the same one over and over. More than 64 (``_MAX_WRITTEN_CALLS``)
    distinct calls is a runaway, not a plan: none is returned, so nothing runs.

    :param text: the model's reply text
    :ptype text: str
    :param bound_names: the names of the tools the call was made with
    :ptype bound_names: Sequence[str]
    :return: the calls, or ``None`` when there are none, any names a tool that was not bound, or
        there are more than 64 (``_MAX_WRITTEN_CALLS``)
    :rtype: list[ToolCall] | None
    """
    calls = parse_written_tool_calls(text)
    if not calls or not bound_names:
        return None
    resolved: list[ToolCall] = []
    seen: set[tuple[str, str]] = set()
    for call in calls:
        name = match_bound_tool_name(call["name"], bound_names)
        if name is None or not is_valid_tool_name(name):
            return None
        key = (name, json.dumps(call["args"], sort_keys=True, default=str))
        if key in seen:
            continue
        seen.add(key)
        resolved.append({**call, "name": name})
    if len(resolved) < len(calls):
        _logger.warning(
            "the model wrote the same tool call more than once; each runs once",
            extra={"extra_data": {"written": len(calls), "distinct": len(resolved)}},
        )
    if len(resolved) > _MAX_WRITTEN_CALLS:
        _logger.warning(
            "the model wrote more tool calls than one reply may run; none runs",
            extra={"extra_data": {"distinct": len(resolved), "max": _MAX_WRITTEN_CALLS}},
        )
        return None
    return resolved


def _message_text(content: Any) -> str:
    """The text of a message's content: the string, or its text blocks joined.

    :param content: ``AIMessage.content``
    :ptype content: Any
    :return: the text
    :rtype: str
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) and block.get("type") == "text" else ""
            for block in content
        )
    return ""


def _stripped_content(content: Any, prose: str) -> Any:
    """``content`` with its text replaced by ``prose``: a string, or the blocks with one text block.

    In block form the first text block keeps its place and its other keys, holding ``prose``, and
    every other text block goes; with no prose left there is no text block. Non-text blocks stay.

    :param content: ``AIMessage.content``
    :ptype content: Any
    :param prose: the text to keep
    :ptype prose: str
    :return: the new content
    :rtype: Any
    """
    if not isinstance(content, list):
        return prose
    out: list[Any] = []
    placed = False
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            if not placed and prose:
                out.append({**block, "text": prose})
            placed = True
            continue
        out.append(block)
    return out


def promote_written_tool_calls(
    message: AIMessage, bound_names: Sequence[str], *, drop_unpromoted: bool = False
) -> list[ToolCall]:
    """Make the calls ``message`` wrote out into its real tool calls, in place.

    Only a message with no tool call of its own is touched, and only when every call written in it
    names a bound tool (:func:`match_bound_tool_name`) with a valid tool name: then ``tool_calls``
    holds them under their bound names (on a chunk, ``tool_call_chunks`` too) and the content keeps
    only the prose around the markup. Logged at INFO. Otherwise nothing changes, unless
    ``drop_unpromoted``: then markup that was not promoted (a call to a tool that was not bound, or
    markup beside a call the model made) is cut from the content, so no reader sees it. Unless the
    message made a call of its own, ``response_metadata[WRITTEN_CALLS_DROPPED]`` then names the calls
    that were cut.

    :param message: a finished reply (``AIMessage`` or a summed ``AIMessageChunk``)
    :ptype message: AIMessage
    :param bound_names: the names of the tools the call was made with
    :ptype bound_names: Sequence[str]
    :param drop_unpromoted: cut written-call markup that was not promoted, rather than keep it
    :ptype drop_unpromoted: bool
    :return: the promoted calls; empty when nothing was promoted
    :rtype: list[ToolCall]
    """
    text = _message_text(message.content)
    made = bool(message.tool_calls or getattr(message, "tool_call_chunks", None))
    calls = None if made else resolved_written_calls(text, bound_names)
    if calls is None:
        if drop_unpromoted and has_written_tool_call(text):
            names = [call["name"] for call in parse_written_tool_calls(text)]
            message.content = _stripped_content(message.content, strip_written_tool_calls(text))
            if not made:
                message.response_metadata[WRITTEN_CALLS_DROPPED] = names
            log_dropped(names, beside_a_made_call=made)
        return []
    message.content = _stripped_content(message.content, strip_written_tool_calls(text))
    message.tool_calls = list(calls)
    if isinstance(message, AIMessageChunk):
        message.tool_call_chunks = [
            tool_call_chunk(name=call["name"], args=json.dumps(call["args"]), id=call["id"], index=index)
            for index, call in enumerate(calls)
        ]
    log_promoted(calls)
    return list(calls)


def log_dropped(names: Sequence[str], *, beside_a_made_call: bool) -> None:
    """Log the written calls cut from a reply (``drop_unpromoted``) because they could not run.

    At WARNING when the reply made no call of its own: the model meant an action that never ran, and a
    reader sees only the prose around it. At INFO for an echo beside a call the model made, whose call
    runs.

    :param names: the names the cut calls were written under; empty when none could be read
    :ptype names: Sequence[str]
    :param beside_a_made_call: whether the reply made a call of its own
    :ptype beside_a_made_call: bool
    """
    _logger.log(
        logging.INFO if beside_a_made_call else logging.WARNING,
        "written tool calls that could not run were cut from the reply",
        extra={
            "extra_data": {"count": len(names), "tool_names": list(names), "beside_a_made_call": beside_a_made_call}
        },
    )


def log_promoted(calls: Sequence[ToolCall]) -> None:
    """Log, at INFO, the written calls made into real ones.

    :param calls: the promoted calls
    :ptype calls: Sequence[ToolCall]
    """
    _logger.info(
        "the model wrote its tool calls as text; they were made into tool calls",
        extra={"extra_data": {"count": len(calls), "tool_names": [call["name"] for call in calls]}},
    )
