"""Asks a host's own route the recorded questions, and says where an answer breaks the contract.

    python3 check.py route suggest https://host/suggest --texts texts.txt --headers headers.txt
    python3 check.py route resolve https://host/resolve --texts names.txt
    python3 check.py answer suggest 200 answer.json

``route`` asks every question of ``cases/questions.jsonl`` that is of its kind, and each line of ``--texts`` (texts the
host's own data answers with rows). ``answer`` reads one recorded body and asks nothing. The rules are ``spec.txt``
sections 1 and 12 and the schemas beside this file, which it reads rather than restates. Python 3.12 or later, and
nothing but its standard library.

It prints a case, a place and a rule. It never prints what was typed, what came back, or a header: a place is made of the
contract's own names and of positions. Exit 0: everything was checked and nothing breaks. 1: something breaks. 2: nothing
broke, and something could not be checked, which is not a pass. 3: it could not run.
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

HERE = Path(__file__).resolve().parent
MAX_BODY_BYTES = 262144
MAX_LABEL = 512
MAX_TEXT = 256
MAX_OWN_CONTEXT = 4000
MARK = "zqmark7f3a"
MAX_WAIT_MS = 10_000
ANNOTATIONS = {"$schema", "$defs", "title"}
STATUS = {
    "invalid": 400,
    "unsupported_version": 400,
    "unauthenticated": 401,
    "forbidden": 403,
    "too_large": 413,
    "throttled": 429,
    "unavailable": 503,
}


@dataclass(frozen=True)
class Response:
    """What came back: a status, the headers by lower-case name, and the bytes, no more than may count and one.

    A header that was sent more than once has all of its values, with commas between them.
    """

    status: int
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class Finding:
    """One thing that breaks (or, ``checked`` false, could not be checked) in one case."""

    case: str
    place: str
    rule: str
    checked: bool = True


@dataclass
class Report:
    """What a run found, and how much of it there was to find anything in."""

    findings: list[Finding] = field(default_factory=list)
    asked: int = 0
    rows: int = 0
    outcomes: set[str] = field(default_factory=set)

    @property
    def code(self) -> int:
        """The exit code: a thing that could not be checked is not a pass."""
        if any(finding.checked for finding in self.findings):
            return 1
        return 2 if self.findings else 0


Send = Callable[[bytes], Response]
Problem = tuple[str, str]  # a place and a rule
Case = dict[str, Any]


class NotJson(Exception):
    """A body that is not JSON. It holds nothing of the body."""


class CouldNotRun(Exception):
    """It could not run. Its words are its own and hold nothing that was read."""


# --- JSON, and the part of JSON Schema the schemas use ---


def _never(_: str) -> Any:
    raise NotJson


def _integer(digits: str) -> int | float:
    # a whole number no double holds is read as one that is not whole, and Python refuses to parse a very long one
    number = float(digits)
    return int(digits) if abs(number) != float("inf") else number


def parsed(body: bytes) -> Any:
    """The body's JSON value, read as section 1 says; ``NotJson`` where it is none."""
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_never, parse_int=_integer)
    except RecursionError:
        pass
    except ValueError:
        pass
    # raised here, outside the handlers: an error chained to the parser's own would hold the body
    raise NotJson


def _is(kind: str, value: Any) -> bool:
    if kind == "integer":
        return not isinstance(value, bool) and (
            isinstance(value, int) or (isinstance(value, float) and value.is_integer())
        )
    return isinstance(value, {"object": dict, "array": list, "string": str, "boolean": bool}[kind])


def _same(one: Any, other: Any) -> bool:
    # Python's True is 1; JSON's is not
    return isinstance(one, bool) == isinstance(other, bool) and bool(one == other)


def problems(schema: Any, value: Any, place: str = "", root: Any = None) -> Iterator[Problem]:
    """Where ``value`` is not what ``schema`` says. A keyword this does not know is an error, never skipped."""
    root = schema if root is None else root
    if schema is False:
        yield place, "is not to be there"
        return
    known_type = schema.get("type")
    if known_type is not None and not _is(known_type, value):
        yield place, f"must be {known_type}"
        return
    for word, rule in schema.items():
        if word in ANNOTATIONS or word in ("type", "then"):
            continue
        check = KEYWORDS.get(word)
        if check is None:
            raise NotImplementedError(f"the schema keyword {word}")
        yield from check(rule, value, place, root, schema)


def _ref(rule: Any, value: Any, place: str, root: Any, _: Any) -> Iterator[Problem]:
    target = root
    for part in rule.removeprefix("#/").split("/"):
        target = target[part]
    yield from problems(target, value, place, root)


def _required(rule: Any, value: Any, place: str, _: Any, __: Any) -> Iterator[Problem]:
    if isinstance(value, dict):
        yield from ((f"{place}.{name}".lstrip("."), "is absent") for name in rule if name not in value)


def _properties(rule: Any, value: Any, place: str, root: Any, _: Any) -> Iterator[Problem]:
    if isinstance(value, dict):
        for name, schema in rule.items():
            if name in value:
                yield from problems(schema, value[name], f"{place}.{name}".lstrip("."), root)


def _const(rule: Any, value: Any, place: str, _: Any, __: Any) -> Iterator[Problem]:
    if not _same(rule, value):
        yield place, f"must be {json.dumps(rule)}"


def _enum(rule: Any, value: Any, place: str, _: Any, __: Any) -> Iterator[Problem]:
    if not any(_same(each, value) for each in rule):
        yield place, "must be one of " + ", ".join(rule)


def _items(rule: Any, value: Any, place: str, root: Any, schema: Any) -> Iterator[Problem]:
    if isinstance(value, list):
        first = len(schema.get("prefixItems", ()))
        for i, each in enumerate(value[first:], first):
            yield from problems(rule, each, f"{place}[{i}]", root)


def _prefix_items(rule: Any, value: Any, place: str, root: Any, _: Any) -> Iterator[Problem]:
    if isinstance(value, list):
        for i, (schema, each) in enumerate(zip(rule, value)):
            yield from problems(schema, each, f"{place}[{i}]", root)


def _contains(rule: Any, value: Any, place: str, root: Any, _: Any) -> Iterator[Problem]:
    if isinstance(value, list) and not any(not list(problems(rule, each, place, root)) for each in value):
        yield place, "has no member of the kind it must have one of"


def _bound(kind: type, measure: Callable[[Any], Any], least: bool, words: str) -> Any:
    def check(rule: Any, value: Any, place: str, _: Any, __: Any) -> Iterator[Problem]:
        fits = kind is float and (isinstance(value, (int, float)) and not isinstance(value, bool))
        if (fits or isinstance(value, kind)) and (measure(value) < rule if least else measure(value) > rule):
            yield place, f"must be {'at least' if least else 'at most'} {rule}{words}"

    return check


def _all_of(rule: Any, value: Any, place: str, root: Any, _: Any) -> Iterator[Problem]:
    for schema in rule:
        yield from problems(schema, value, place, root)


def _if(rule: Any, value: Any, place: str, root: Any, schema: Any) -> Iterator[Problem]:
    if not list(problems(rule, value, place, root)):
        for where, what in problems(schema["then"], value, place, root):
            yield where, what + ", as the rest of the answer is"


KEYWORDS: dict[str, Any] = {
    "$ref": _ref,
    "required": _required,
    "properties": _properties,
    "const": _const,
    "enum": _enum,
    "items": _items,
    "prefixItems": _prefix_items,
    "contains": _contains,
    "minItems": _bound(list, len, True, " long"),
    "maxItems": _bound(list, len, False, " long"),
    "minLength": _bound(str, len, True, " code points"),
    "maxLength": _bound(str, len, False, " code points"),
    "minimum": _bound(float, lambda n: n, True, ""),
    "maximum": _bound(float, lambda n: n, False, ""),
    "allOf": _all_of,
    "if": _if,
}


def schema_of(name: str) -> Any:
    """The schema beside this file that has that name."""
    return json.loads((HERE / "schema" / f"{name}.json").read_text(encoding="utf-8"))


# --- what an answerer sends ---


def _sums(rows: Any) -> Iterator[Problem]:
    # what the schemas can't say: the pieces together, and ids among themselves
    seen: set[str] = set()
    for i, row in enumerate(rows if isinstance(rows, list) else ()):
        if not isinstance(row, dict):
            continue
        for name in ("label", "via"):
            pieces = row.get(name)
            texts = [
                piece[0]
                for piece in (pieces if isinstance(pieces, list) else ())
                if isinstance(piece, list) and piece and isinstance(piece[0], str)
            ]
            if sum(map(len, texts)) > MAX_LABEL:
                yield f"rows[{i}].{name}", f"its pieces must be at most {MAX_LABEL} code points together"
        if isinstance(row.get("id"), str):
            if row["id"] in seen:
                yield f"rows[{i}].id", "is another row's too"
            seen.add(row["id"])


def answer_problems(ask: str, body: bytes, limit: int | None = None) -> Iterator[Problem]:
    """Where a body with a status that says it succeeded is not an answer to that kind of question."""
    if len(body) > MAX_BODY_BYTES:
        yield "body", f"must be at most {MAX_BODY_BYTES} bytes"
        return
    try:
        value = parsed(body)
    except NotJson:
        yield "body", "is not JSON"
        return
    for place, rule in problems(schema_of(f"{ask}-answer"), value):
        yield place or "body", rule
    if isinstance(value, dict):
        rows = value.get("rows")
        yield from _sums(rows)
        if limit is not None and isinstance(rows, list) and len(rows) > limit:
            yield "rows", "are more than the question's limit"


def _strings(value: Any) -> Iterator[str]:
    stack = [value]
    while stack:
        each = stack.pop()
        if isinstance(each, str):
            yield each
        elif isinstance(each, dict):
            stack.extend(each)
            stack.extend(each.values())
        elif isinstance(each, list):
            stack.extend(each)


def _holds(typed: Iterable[str], response: Response, value: Any) -> Iterator[Problem]:
    # as sent, as JSON escapes it, as an address does and a form, and as a page does
    body = response.body.decode("utf-8", "replace")
    for text in typed:
        address = urllib.request.quote(text, safe="", errors="replace")
        forms = {text, json.dumps(text)[1:-1], address, address.replace("%20", "+"), html.escape(text)}
        forms |= {
            re.sub("%..", lambda escape: escape[0].lower(), each) for each in (address, address.replace("%20", "+"))
        }
        if any(form in body for form in forms) or any(text in each for each in _strings(value)):
            yield "body", "holds the text that was typed"
        if any(form in each for form in forms for each in response.headers.values()):
            yield "headers", "hold the text that was typed"


def failure_problems(response: Response, typed: Iterable[str] = ()) -> Iterator[Problem]:
    """Where a response with a status that does not say it succeeded is not a failure as section 12 has it."""
    value: Any = None
    if len(response.body) > MAX_BODY_BYTES:
        yield "body", f"must be at most {MAX_BODY_BYTES} bytes"
    else:
        try:
            value = parsed(response.body)
        except NotJson:
            yield "body", "is not JSON"
        else:
            for place, rule in problems(schema_of("failure"), value):
                yield place or "body", rule
    code = code_of(value)
    if code in STATUS and response.status != STATUS[code]:
        yield "status", f"must be {STATUS[code]}, as its code is {code}"
    yield from _holds(typed, response, value)


def code_of(value: Any) -> str | None:
    """A failure's code, or none."""
    error = value.get("error") if isinstance(value, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def _header_problems(response: Response) -> Iterator[Problem]:
    directives = [each.strip().lower() for each in response.headers.get("cache-control", "").split(",")]
    if "no-store" not in directives:
        yield "headers", "must have a Cache-Control that holds no-store"
    if response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        yield "headers", "must have the Content-Type application/json"


# --- asking ---


def questions(ask: str) -> list[Case]:
    """The recorded questions of that kind."""
    lines = (HERE / "cases" / "questions.jsonl").read_text(encoding="utf-8").splitlines()
    return [case for case in map(json.loads, lines) if case["ask"] == ask]


def body_of(case: Case, context: dict[str, Any]) -> bytes:
    """The bytes a recorded question is. A context the host needs takes the place of one that is absent."""
    if "bytes" in case:
        return bytes.fromhex(case["bytes"])
    if "raw" in case:
        raw = case["raw"]
        return (raw if isinstance(raw, str) else "".join(piece * times for piece, times in raw)).encode()
    sent = dict(case["send"])
    if context and "context" not in sent:
        sent["context"] = context
    if "context_bytes" in case:
        filled = {**context, "zz": ""}
        size = len(json.dumps(filled, ensure_ascii=False, separators=(",", ":")).encode())
        sent["context"] = {**filled, "zz": "x" * (case["context_bytes"] - size)}
    return json.dumps(sent).encode()


def _typed(case: Case) -> list[str]:
    # the mark, or a host's own text of some length: a short one is in many a sentence, and finding it would say nothing
    written = bytes.fromhex(case["bytes"]).decode("utf-8", "replace") if "bytes" in case else json.dumps(case)
    return [MARK] if MARK in written else [text for text in case.get("typed", ()) if len(text) >= 5]


def _ask(send: Send, body: bytes, sleep: Callable[[float], None]) -> Response:
    # a route that says when to come back is asked once more, then
    response = send(body)
    if response.status == 429:
        try:
            value = parsed(response.body)
        except NotJson:
            return response
        error = value.get("error") if isinstance(value, dict) else None
        after = error.get("retry_after_ms") if isinstance(error, dict) else None
        if _is("integer", after) and 0 <= after <= MAX_WAIT_MS:
            sleep(after / 1000)
            response = send(body)
    return response


def check_case(case: Case, response: Response, report: Report) -> Iterator[Finding]:
    """What breaks, or could not be checked, in the response to one question."""
    name = case["case"]
    for place, rule in _header_problems(response):
        yield Finding(name, place, rule)
    if 300 <= response.status <= 399:
        yield Finding(name, "status", "a question is not redirected")
        yield from (Finding(name, *each) for each in _holds(_typed(case), response, None))
        return
    if 200 <= response.status <= 299:
        if case["expect"] != "answer":
            yield Finding(name, "status", f"must be refused, with the code {case['expect']}")
            return
        sent = case.get("send", {})
        limit = int(sent.get("limit", 10)) if case["ask"] == "suggest" else None
        found = list(answer_problems(case["ask"], response.body, limit))
        yield from (Finding(name, *each) for each in found)
        if not found:
            value = parsed(response.body)
            report.rows += len(value.get("rows", ()))
            report.outcomes.add(str(value.get("outcome", "")))
        return
    yield from (Finding(name, *each) for each in failure_problems(response, _typed(case)))
    try:
        code = code_of(parsed(response.body))
    except NotJson:
        code = None
    if code is None:
        return
    if code not in REFUSALS:
        # a code of the contract's own, and otherwise the status: a host's own code may hold anything
        how = code if code in STATUS else response.status
        yield Finding(name, "error.code", f"the route failed ({how}), so this was not checked", checked=False)
    elif case["expect"] == "answer":
        yield Finding(name, "error.code", f"is {code}, and this is a question")
    elif code != case["expect"]:
        yield Finding(name, "error.code", f"must be {case['expect']}")


REFUSALS = {"invalid", "unsupported_version", "too_large"}


def check_route(
    ask: str,
    send: Send,
    texts: Iterable[str] = (),
    context: dict[str, Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Report:
    """Ask a route every recorded question of a kind, and each of the host's own texts."""
    report = Report()
    context = context or {}
    own = [
        {
            "case": f"text {n} of the host's own",
            "ask": ask,
            "send": {"v": 1, "ask": ask, "text": text},
            "expect": "answer",
            "typed": [text],
        }
        for n, text in enumerate(texts, 1)
    ]
    for case in [*questions(ask), *own]:
        report.asked += 1
        try:
            response = _ask(send, body_of(case, context), sleep)
        except OSError as error:
            # what kind of error, and never its words; urllib puts the one that says why inside its own
            reason = getattr(error, "reason", None)
            kind = type(reason if isinstance(reason, OSError) else error).__name__
            rule = f"none came ({kind}), so this was not checked"
            report.findings.append(Finding(case["case"], "response", rule, False))
            continue
        report.findings.extend(check_case(case, response, report))
    if report.rows == 0:
        report.findings.append(
            Finding("the whole run", "rows", "none came, so no row was checked: give --texts that find some", False)
        )
    if ask == "resolve" and "one" not in report.outcomes:
        report.findings.append(
            Finding(
                "the whole run", "outcome", "one never came, so it was not checked: give --texts that find it", False
            )
        )
    return report


class _Stay(urllib.request.HTTPRedirectHandler):
    # following one would put a question, as a GET, at an address no one named
    def http_error_302(self, *_: Any) -> None:
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def route(url: str, headers: dict[str, str], timeout: float) -> Send:
    """A ``Send`` that POSTs to ``url``, follows nothing and reads no more than may count and one byte."""
    if not url.lower().startswith(("http://", "https://")):
        raise CouldNotRun("the address must begin with http:// or https://")
    opener = urllib.request.build_opener(_Stay)

    def send(body: bytes) -> Response:
        request = urllib.request.Request(
            url, data=body, headers={**headers, "Content-Type": "application/json"}, method="POST"
        )
        try:
            try:
                got = opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:
                got = error
            with got:
                return _response(got.status, got.headers, got)
        except http.client.HTTPException:
            pass
        # a response that is not HTTP; raised here, outside the handler, so nothing of it is carried along
        raise ConnectionError

    return send


def _response(status: int, headers: Any, stream: Any) -> Response:
    every: dict[str, str] = {}
    for name, value in headers.items():
        every[name.lower()] = f"{every[name.lower()]}, {value}" if name.lower() in every else value
    return Response(status, every, stream.read(MAX_BODY_BYTES + 1))


# --- the command ---


def _lines(path: str | None) -> list[str]:
    # split on line ends alone: str.splitlines also splits on characters a text may hold
    lines = [] if path is None else Path(path).read_bytes().decode("utf-8").split("\n")
    return [line.removesuffix("\r") for line in lines if line.removesuffix("\r")]


def _texts(path: str | None) -> list[str]:
    texts = _lines(path)
    if any(len(text) > MAX_TEXT for text in texts):
        raise CouldNotRun(f"--texts: each line is at most {MAX_TEXT} code points")
    return texts


def _headers(path: str | None) -> dict[str, str]:
    pairs = [line.partition(":") for line in _lines(path)]
    if not all(colon and (name + value).isprintable() for name, colon, value in pairs):
        raise CouldNotRun("--headers: each line is a name, a colon and a value, and nothing that does not print")
    return {name.strip(): value.strip() for name, _, value in pairs}


def _context(path: str | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        context = parsed(Path(path).read_bytes())
    except NotJson:
        context = None
    if not isinstance(context, dict):
        raise CouldNotRun("--context: must be a JSON object")
    if any(isinstance(each, float) for each in _scalars(context)):
        # JavaScript may write one at another length, and the size of a context is counted as it writes it
        raise CouldNotRun("--context: may hold no number with a part after the point")
    if len(json.dumps({**context, "zz": ""}, ensure_ascii=False).encode("utf-8", "surrogatepass")) > MAX_OWN_CONTEXT:
        # a context is at most 4096 bytes, and a question that fills one needs some of them
        raise CouldNotRun(f"--context: must be at most {MAX_OWN_CONTEXT} bytes")
    return context


def _scalars(value: Any) -> Iterator[Any]:
    if isinstance(value, (dict, list)):
        for each in value.values() if isinstance(value, dict) else value:
            yield from _scalars(each)
    else:
        yield value


class _Parser(argparse.ArgumentParser):
    # argparse's own exit code for this is 2, which here means that something could not be checked, and its words quote
    def error(self, message: str) -> NoReturn:
        self.exit(3, f"check.py: that is not how it is run; see {self.prog} --help\n")


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description="Checks answers against suggestion contract 1.")
    commands = parser.add_subparsers(dest="command", required=True)
    asking = commands.add_parser("route", help="ask a route the recorded questions")
    asking.add_argument("ask", choices=["suggest", "resolve"])
    asking.add_argument("url")
    # files, since what is on a command line is in the machine's process list and the shell's history
    asking.add_argument("--texts", help="a file of texts the host's data answers with rows, one on each line")
    asking.add_argument("--headers", help="a file of headers to send, such as who is asking, one on each line")
    asking.add_argument("--context", help="a file holding the context the route needs, a JSON object")
    asking.add_argument("--timeout", type=float, default=10.0, help="seconds (default 10)")
    answer = commands.add_parser("answer", help="check one recorded body, asking nothing")
    answer.add_argument("ask", choices=["suggest", "resolve"])
    answer.add_argument("status", type=int)
    answer.add_argument("file")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the command; the exit code."""
    args = _arguments(argv)
    try:
        if args.command == "route":
            send = route(args.url, _headers(args.headers), args.timeout)
            report = check_route(args.ask, send, _texts(args.texts), _context(args.context))
            found, counted = report.findings, f"{report.asked} questions asked, {report.rows} rows read"
            code = report.code
        else:
            body = Path(args.file).read_bytes()
            good = 200 <= args.status <= 299
            each = answer_problems(args.ask, body) if good else failure_problems(Response(args.status, {}, body))
            found = [Finding("the answer" if good else "the failure", *problem) for problem in each]
            counted, code = "1 body read", 1 if found else 0
    except CouldNotRun as error:
        print(f"check.py: {error}", file=sys.stderr)
        return 3
    except OSError as error:
        print(f"check.py: a file could not be read ({type(error).__name__})", file=sys.stderr)
        return 3
    except ValueError as error:
        # an address or a header that is not one, or a file that is not UTF-8; the error's own words may hold it
        print(f"check.py: an argument or a file is not what it must be ({type(error).__name__})", file=sys.stderr)
        return 3
    for finding in found:
        word = "breaks     " if finding.checked else "not checked"
        print(f"{word}  {finding.case}: {finding.place}: {finding.rule}")
    verdict = {0: "nothing breaks", 1: "breaks the contract", 2: "not everything was checked, which is not a pass"}
    print(f"{counted}: {verdict[code]}")
    return code


if __name__ == "__main__":
    sys.exit(main())
