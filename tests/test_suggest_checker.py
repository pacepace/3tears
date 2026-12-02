"""The suggestion contract's checker names every way a route can break the contract, and passes one that does not.

The sample route below is written from ``spec.txt`` alone and shares nothing with the checker, so the two agreeing says
something. Each breakage changes one thing the route does; the checker must name that thing, in that place, and quote
nothing that was typed or sent back.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

_SPEC = Path(__file__).resolve().parents[1] / "web" / "packages" / "suggest" / "spec"
_MARK = "zqmark7f3a"
_NAMES = {"a:1": "Ana Lovelace", "a:2": "Anaïs Nin", "a:3": "Bo"}


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("suggest_check", _SPEC / "check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check = _load()


def _never(_: str) -> Any:
    raise ValueError


def _refused(body: bytes, ask: str) -> str | None:
    """The code that refuses this body, or none: sections 1 and 12, written without the checker."""
    try:
        q = json.loads(body.decode("utf-8"), parse_constant=_never)
    except ValueError, RecursionError:
        return "invalid"
    if not isinstance(q, dict):
        return "invalid"
    v = q.get("v")
    if type(v) in (int, float) and v != 1:
        return "unsupported_version"
    text, limit, context, kinds = q.get("text"), q.get("limit", 10), q.get("context", {}), q.get("kinds", [])
    good = (
        type(v) in (int, float)
        and q.get("ask") == ask
        and isinstance(text, str)
        and len(text) <= 256
        and not any(0xD800 <= ord(c) <= 0xDFFF for c in text)
        and isinstance(context, dict)
        and float("inf") not in context.values()
        and len(json.dumps(context, separators=(",", ":")).encode()) <= 4096
        and (ask == "resolve" or (type(limit) in (int, float) and limit == limit // 1 and 1 <= limit <= 100))
        and (ask == "suggest" or (isinstance(kinds, list) and all(isinstance(k, str) for k in kinds)))
    )
    return None if good else "invalid"


_JSON = {"content-type": "application/json; charset=utf-8", "cache-control": "private, no-store"}


def _sample(ask: str) -> Callable[[bytes], Any]:
    """A route that answers as the contract says."""

    def route(body: bytes) -> Any:
        code = _refused(body, ask)
        if code is not None:
            failure = {"error": {"code": code, "message": "the question is not one"}}
            return check.Response(400, _JSON, json.dumps(failure).encode())
        q = json.loads(body)
        text = q["text"].strip().casefold()
        found = [(i, n) for i, n in _NAMES.items() if text and n.casefold().startswith(text)]
        if ask == "suggest":
            rows = [{"id": i, "label": [[n[: len(text)], True], [n[len(text) :], False]]} for i, n in found]
            answer = {"v": 1, "searched": "all", "rows": rows[: int(q.get("limit", 10))]}
        else:
            rows = [{"id": i, "label": [[n, False]]} for i, n in found if n.casefold() == text]
            answer = {"v": 1, "outcome": "one" if rows else "none", "rows": rows}
            if rows:
                answer["how"] = "name"
        return check.Response(200, _JSON, json.dumps(answer).encode())

    return route


_TEXTS = {"suggest": ["ana", "bo"], "resolve": ["Ana Lovelace"]}


def _run(ask: str, route: Callable[[bytes], Any]) -> Any:
    return check.check_route(ask, route, _TEXTS[ask], sleep=lambda _: None)


@pytest.mark.parametrize("ask", ["suggest", "resolve"])
def test_a_right_route_breaks_nothing_and_is_checked_whole(ask: str) -> None:
    report = _run(ask, _sample(ask))
    assert report.findings == []
    assert report.code == 0
    assert report.rows > 0
    assert report.asked == len(check.questions(ask)) + len(_TEXTS[ask])


# --- each breakage ---


def _answer(change: Callable[[Any], Any], ask: str = "suggest") -> Any:
    """Breaks an answer that has rows."""

    def send(body: bytes) -> Any:
        response = _sample(ask)(body)
        value = json.loads(response.body)
        if response.status != 200 or not value["rows"]:
            return response
        changed = change(value)
        raw = changed if isinstance(changed, bytes) else json.dumps(value if changed is None else changed).encode()
        return check.Response(200, response.headers, raw)

    return send


def _row(change: Callable[[Any], Any], ask: str = "suggest") -> Any:
    return _answer(lambda value: (change(value["rows"][0]), None)[1], ask)


def _set(name: str, to: Any) -> Callable[[Any], None]:
    return lambda target: target.__setitem__(name, to)


def _without(name: str) -> Callable[[Any], None]:
    def change(target: Any) -> None:
        del target[name]

    return change


def _failure(change: Callable[[Any, bytes], Any]) -> Any:
    """Breaks a refusal: ``change`` is given the response and the question, and gives another response."""

    def send(body: bytes) -> Any:
        response = _sample("suggest")(body)
        return response if response.status == 200 else change(response, body)

    return send


def _error(status: int, **members: Any) -> Any:
    raw = json.dumps({"error": {"code": "invalid", **members}}).encode()
    return _failure(lambda _, __: check.Response(status, _JSON, raw))


def _headers(**change: str) -> Any:
    return lambda body: check.Response(
        (r := _sample("suggest")(body)).status, {**_JSON, **{k.replace("_", "-"): v for k, v in change.items()}}, r.body
    )


_P = [["Ana", True]]
_LONG = [["x" * 300, False], ["y" * 213, False]]
_BROKEN: list[tuple[str, str, Any, str, str]] = [
    # name, ask, route, place, a part of the rule
    ("v absent", "suggest", _answer(_without("v")), "v", "absent"),
    ("v 2", "suggest", _answer(_set("v", 2)), "v", "must be 1"),
    ("v true", "suggest", _answer(_set("v", True)), "v", "must be 1"),
    ("searched absent", "suggest", _answer(_without("searched")), "searched", "absent"),
    ("searched unknown", "suggest", _answer(_set("searched", "most")), "searched", "one of all, some, skipped"),
    ("rows absent", "suggest", _answer(_without("rows")), "rows", "absent"),
    ("rows an object", "suggest", _answer(_set("rows", {})), "rows", "must be array"),
    ("skipped with rows", "suggest", _answer(_set("searched", "skipped")), "rows", "at most 0"),
    ("reason a number", "suggest", _answer(_set("reason", 1)), "reason", "must be string"),
    ("as_of a number", "suggest", _answer(_set("as_of", 1)), "as_of", "must be string"),
    ("more unknown", "suggest", _answer(_set("more", "maybe")), "more", "must be one of"),
    ("total negative", "suggest", _answer(_set("total", -1)), "total", "at least 0"),
    ("total half", "suggest", _answer(_set("total", 1.5)), "total", "must be integer"),
    ("total true", "suggest", _answer(_set("total", True)), "total", "must be integer"),
    ("an answer an array", "suggest", _answer(lambda _: b"[]"), "body", "must be object"),
    ("an answer not JSON", "suggest", _answer(lambda _: b"{"), "body", "is not JSON"),
    ("an answer holding NaN", "suggest", _answer(lambda _: b'{"v": NaN}'), "body", "is not JSON"),
    ("an answer not UTF-8", "suggest", _answer(lambda _: b'"\xff"'), "body", "is not JSON"),
    ("an answer with a byte order mark", "suggest", _answer(lambda _: b"\xef\xbb\xbf{}"), "body", "is not JSON"),
    ("an answer too deep", "suggest", _answer(lambda _: b"[" * 200_000), "body", "is not JSON"),
    ("an answer too large", "suggest", _answer(lambda _: b" " * 262145), "body", "at most 262144 bytes"),
    ("a row a string", "suggest", _answer(_set("rows", ["x"])), "rows[0]", "must be object"),
    ("a row with no id", "suggest", _row(_without("id")), "rows[0].id", "absent"),
    ("an id a number", "suggest", _row(_set("id", 5)), "rows[0].id", "must be string"),
    ("an id empty", "suggest", _row(_set("id", "")), "rows[0].id", "at least 1"),
    ("an id of 257", "suggest", _row(_set("id", "x" * 257)), "rows[0].id", "at most 256"),
    ("a row with no label", "suggest", _row(_without("label")), "rows[0].label", "absent"),
    ("a label a string", "suggest", _row(_set("label", "Ana")), "rows[0].label", "must be array"),
    ("a label of none", "suggest", _row(_set("label", [])), "rows[0].label", "at least 1"),
    ("a label of nothing", "suggest", _row(_set("label", [["", True]])), "rows[0].label", "has no member"),
    ("a piece a string", "suggest", _row(_set("label", ["Ana"])), "rows[0].label[0]", "must be array"),
    ("a piece of one", "suggest", _row(_set("label", [["Ana"]])), "rows[0].label[0]", "at least 2"),
    ("a piece of three", "suggest", _row(_set("label", [["A", True, 1]])), "rows[0].label[0][2]", "not to be there"),
    ("a flag a number", "suggest", _row(_set("label", [["Ana", 1]])), "rows[0].label[0][1]", "must be boolean"),
    ("a piece of 513", "suggest", _row(_set("label", [["x" * 513, True]])), "rows[0].label[0][0]", "at most 512"),
    ("a label of 513 together", "suggest", _row(_set("label", _LONG)), "rows[0].label", "512 code points together"),
    ("a via of 513 together", "suggest", _row(_set("via", _LONG)), "rows[0].via", "512 code points together"),
    ("a via a string", "suggest", _row(_set("via", "x")), "rows[0].via", "must be array"),
    ("a match unknown", "suggest", _row(_set("match", "near")), "rows[0].match", "must be one of"),
    ("a kind a number", "suggest", _row(_set("kind", 1)), "rows[0].kind", "must be string"),
    ("a detail of 513", "suggest", _row(_set("detail", "x" * 513)), "rows[0].detail", "at most 512"),
    (
        "an id twice",
        "suggest",
        _answer(lambda a: a["rows"].append(dict(a["rows"][0]))),
        "rows[2].id",
        "another row's",
    ),
    ("more rows than the limit", "suggest", None, "rows", "more than the question's limit"),
    (
        "101 rows",
        "suggest",
        _answer(_set("rows", [{"id": str(i), "label": _P} for i in range(101)])),
        "rows",
        "at most 100",
    ),
    (
        "an approximate row beside an exact one",
        "suggest",
        _answer(
            _set("rows", [{"id": "1", "label": _P, "match": "approximate"}, {"id": "2", "label": _P, "match": "exact"}])
        ),
        "rows[1].match",
        "must be",
    ),
    (
        "approximate rows with searched some",
        "suggest",
        _answer(lambda a: a.update(searched="some", rows=[{"id": "1", "label": _P, "match": "approximate"}])),
        "searched",
        "must be",
    ),
    ("an outcome absent", "resolve", _answer(_without("outcome"), "resolve"), "outcome", "absent"),
    ("an outcome unknown", "resolve", _answer(_set("outcome", "two"), "resolve"), "outcome", "must be one of"),
    ("one with no how", "resolve", _answer(_without("how"), "resolve"), "how", "absent"),
    ("a how unknown", "resolve", _answer(_set("how", "guess"), "resolve"), "how", "must be one of"),
    (
        "one of two rows",
        "resolve",
        _answer(lambda a: a["rows"].append({"id": "b", "label": _P}), "resolve"),
        "rows",
        "at most 1",
    ),
    ("several of one row", "resolve", _answer(_set("outcome", "several"), "resolve"), "rows", "at least 2"),
    ("a resolve row with no label", "resolve", _row(_without("label"), "resolve"), "rows[0].label", "absent"),
    ("a resolve reason a number", "resolve", _answer(_set("reason", 1), "resolve"), "reason", "must be string"),
    ("no Cache-Control", "suggest", _headers(cache_control=""), "headers", "no-store"),
    ("no-cache for no-store", "suggest", _headers(cache_control="no-cache"), "headers", "no-store"),
    ("text/html", "suggest", _headers(content_type="text/html"), "headers", "application/json"),
    ("a redirect", "suggest", _failure(lambda r, _: check.Response(302, _JSON, b"")), "status", "not redirected"),
    (
        "a redirect that holds the text",
        "suggest",
        _failure(lambda r, _: check.Response(302, {**_JSON, "location": f"/s?q={_MARK}"}, b"")),
        "headers",
        "hold the text",
    ),
    (
        "a failure not JSON",
        "suggest",
        _failure(lambda _, __: check.Response(400, _JSON, b"<html>")),
        "body",
        "is not JSON",
    ),
    (
        "a failure with no error",
        "suggest",
        _failure(lambda _, __: check.Response(400, _JSON, b"{}")),
        "error",
        "absent",
    ),
    (
        "a failure a list",
        "suggest",
        _failure(lambda _, __: check.Response(400, _JSON, b"[]")),
        "body",
        "must be object",
    ),
    ("a code a number", "suggest", _error(400, code=5), "error.code", "must be string"),
    ("a code empty", "suggest", _error(400, code=""), "error.code", "at least 1"),
    ("a code of 65", "suggest", _error(400, code="x" * 65), "error.code", "at most 64"),
    ("a message a number", "suggest", _error(400, message=5), "error.message", "must be string"),
    ("a time to come back below 0", "suggest", _error(400, retry_after_ms=-1), "error.retry_after_ms", "at least 0"),
    ("invalid with 422", "suggest", _error(422), "status", "must be 400"),
    ("throttled with 503", "suggest", _error(503, code="throttled"), "status", "must be 429"),
    ("the wrong refusal", "suggest", _error(413, code="too_large"), "error.code", "must be invalid"),
    ("a v of 2 that is invalid", "suggest", _error(400), "error.code", "must be unsupported_version"),
    (
        "a message that holds the text",
        "suggest",
        _failure(
            lambda _, b: check.Response(
                400, _JSON, json.dumps({"error": {"code": "invalid", "message": b.decode("latin-1")}}).encode()
            )
        ),
        "body",
        "holds the text",
    ),
    ("everything refused", "suggest", lambda _: _sample("suggest")(b""), "error.code", "this is a question"),
    (
        "everything answered",
        "suggest",
        lambda _: _sample("suggest")(b'{"v":1,"ask":"suggest","text":"bo"}'),
        "status",
        "must be refused",
    ),
]


def _too_many(body: bytes) -> Any:
    response = _sample("suggest")(body)
    if response.status != 200:
        return response
    rows = [{"id": str(i), "label": _P} for i in range(11)]
    return check.Response(200, _JSON, json.dumps({"v": 1, "searched": "all", "rows": rows}).encode())


@pytest.mark.parametrize(("name", "ask", "route", "place", "rule"), _BROKEN, ids=[each[0] for each in _BROKEN])
def test_each_breakage_is_named(name: str, ask: str, route: Any, place: str, rule: str) -> None:
    report = _run(ask, route or _too_many)
    named = [f for f in report.findings if f.checked and f.place == place and rule in f.rule]
    assert named, sorted({(f.place, f.rule) for f in report.findings})
    assert report.code == 1


@pytest.mark.parametrize(("name", "ask", "route", "place", "rule"), _BROKEN, ids=[each[0] for each in _BROKEN])
def test_what_is_named_quotes_nothing(name: str, ask: str, route: Any, place: str, rule: str) -> None:
    said = repr(_run(ask, route or _too_many).findings)
    for held in (_MARK, "Lovelace", "Nin", "maybe", "guess", "xxxx"):
        assert held not in said


# --- what could not be checked is not a pass ---


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "unauthenticated"), (403, "forbidden"), (429, "throttled"), (503, "unavailable"), (500, "its own")],
)
def test_a_route_that_only_fails_is_not_a_pass(status: int, code: str) -> None:
    raw = json.dumps({"error": {"code": code}}).encode()
    report = _run("suggest", lambda _: check.Response(status, _JSON, raw))
    assert report.code == 2
    assert not any(f.checked for f in report.findings)
    assert len(report.findings) == report.asked + 1


def test_a_route_that_never_answers_is_not_a_pass() -> None:
    def silent(_: bytes) -> Any:
        raise TimeoutError

    assert _run("suggest", silent).code == 2


def test_a_route_with_no_rows_is_not_a_pass() -> None:
    report = check.check_route("suggest", _sample("suggest"), ["nobody has this name"])
    # "a" is among the recorded questions, so a list with an A in it has rows without the host's own texts
    assert report.rows > 0
    empty = check.Response(200, _JSON, b'{"v": 1, "searched": "all", "rows": []}')
    right = _sample("suggest")
    none = check.check_route("suggest", lambda body: right(body) if _refused(body, "suggest") else empty)
    assert (none.code, [f.place for f in none.findings]) == (2, ["rows"])


def test_a_resolver_that_never_finds_one_is_not_a_pass() -> None:
    report = check.check_route("resolve", _sample("resolve"))
    assert (report.code, sorted(f.place for f in report.findings)) == (2, ["outcome", "rows"])


def test_a_route_that_says_when_to_come_back_is_asked_once_more_then() -> None:
    right, asked = _sample("suggest"), [0]
    slept: list[float] = []

    def busy_every_other(body: bytes) -> Any:
        asked[0] += 1
        if asked[0] % 2:
            return check.Response(429, _JSON, b'{"error": {"code": "throttled", "retry_after_ms": 250}}')
        return right(body)

    report = check.check_route("suggest", busy_every_other, ["ana"], sleep=slept.append)
    assert report.findings == []
    assert slept == [0.25] * report.asked


@pytest.mark.parametrize("after", [10_001, -1, 1.5, True, None, "5"])
def test_no_other_time_to_come_back_is_waited_for(after: Any) -> None:
    raw = json.dumps({"error": {"code": "throttled", "retry_after_ms": after}}).encode()
    slept: list[float] = []
    check.check_route("suggest", lambda _: check.Response(429, _JSON, raw), sleep=slept.append)
    assert slept == []


# --- the recorded questions ---


@pytest.mark.parametrize("ask", ["suggest", "resolve"])
def test_every_question_s_expectation_is_what_the_specification_says(ask: str) -> None:
    for case in check.questions(ask):
        assert (_refused(check.body_of(case, {}), ask) or "answer") == case["expect"], case["case"]


def test_every_refused_question_of_text_is_marked() -> None:
    for case in (*check.questions("suggest"), *check.questions("resolve")):
        if case["expect"] != "answer" and case["case"] not in ("a body that is empty", "a body nested 8000 deep"):
            assert _MARK.encode() in check.body_of(case, {}), case["case"]


def test_every_question_fits_what_an_answerer_must_read() -> None:
    for case in (*check.questions("suggest"), *check.questions("resolve")):
        assert len(check.body_of(case, {"tenant": "t" * 40})) <= 16384, case["case"]


def test_a_host_s_context_goes_with_every_question_that_has_none_of_its_own() -> None:
    cases = {case["case"]: case for case in check.questions("suggest")}
    assert json.loads(check.body_of(cases["one letter"], {"k": 1}))["context"] == {"k": 1}
    filled = json.loads(check.body_of(cases["a context of 4096 bytes"], {"k": "é"}))["context"]
    assert filled["k"] == "é"
    assert len(json.dumps(filled, ensure_ascii=False, separators=(",", ":")).encode()) == 4096
    assert json.loads(check.body_of(cases["a context that is null"], {"k": 1}))["context"] is None


# --- the schemas, as this reads them ---

_SCHEMA_CASES = [json.loads(line) for line in (_SPEC / "cases" / "schema.jsonl").read_text("utf-8").splitlines()]


@pytest.mark.parametrize("case", _SCHEMA_CASES, ids=lambda case: f"{case['schema']}: {case['case']}")
def test_the_schemas_are_read_as_a_full_validator_reads_them(case: dict[str, Any]) -> None:
    schema = check.schema_of(case["schema"])
    assert Draft202012Validator(schema).is_valid(case["value"]) is case["valid"]
    assert (not list(check.problems(schema, case["value"]))) is case["valid"]


@pytest.mark.parametrize("value", [1, 1.0, 1.5, True, None, "", "x", [], {}, [1], float("inf"), -0.0])
@pytest.mark.parametrize("name", sorted(path.stem for path in (_SPEC / "schema").glob("*.json")))
def test_any_value_anywhere_is_read_as_a_full_validator_reads_it(name: str, value: Any) -> None:
    schema = check.schema_of(name)
    full = Draft202012Validator(schema)
    for valid in (c["value"] for c in _SCHEMA_CASES if c["schema"] == name and isinstance(c["value"], dict)):
        for changed in (value, *({**valid, member: value} for member in schema.get("properties", {}))):
            if changed == float("inf") and "integer" in str(full.schema):
                continue
            try:
                expected = full.is_valid(changed)
            except OverflowError:
                expected = False
            assert (not list(check.problems(schema, changed))) is expected, (name, value)


def test_a_keyword_it_does_not_know_is_an_error_and_never_passed_over() -> None:
    with pytest.raises(NotImplementedError):
        list(check.problems({"type": "string", "pattern": "x"}, "y"))


# --- over HTTP, and the command ---


@contextmanager
def _served(answer: Callable[[bytes], Any], seen: list[tuple[str, str, dict[str, str]]]) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def _do(self) -> None:
            seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
            response = answer(self.rfile.read(int(self.headers.get("content-length", 0))))
            if response is None:
                self.wfile.write(b"this is not HTTP\r\n\r\n")
                return
            if isinstance(response, bytes):
                self.wfile.write(response)
                return
            self.send_response(response.status)
            for name, value in {**response.headers, "content-length": str(len(response.body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.body)

        def __getattr__(self, name: str) -> Any:
            # the base class finds what to do with a method by its name, do_POST
            if name.startswith("do_"):
                return self._do
            raise AttributeError(name)

        def log_message(self, *_: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _command(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(_SPEC / "check.py"), *args], capture_output=True, text=True, check=False, timeout=60
    )


def test_the_command_passes_a_right_route_and_posts_every_question(tmp_path: Path) -> None:
    (tmp_path / "texts").write_bytes(b"ana\r\n\nbo\n")
    (tmp_path / "headers").write_text("Authorization: Bearer secret-token\n")
    seen: list[tuple[str, str, dict[str, str]]] = []
    with _served(_sample("suggest"), seen) as url:
        done = _command(
            "route", "suggest", f"{url}/s", "--texts", str(tmp_path / "texts"), "--headers", str(tmp_path / "headers")
        )
    assert (done.returncode, done.stderr) == (0, ""), done.stdout
    assert done.stdout.endswith("nothing breaks\n")
    assert {(method, path) for method, path, _ in seen} == {("POST", "/s")}
    assert {headers["content-type"] for _, _, headers in seen} == {"application/json"}
    assert {headers["authorization"] for _, _, headers in seen} == {"Bearer secret-token"}
    assert "secret-token" not in done.stdout


def test_the_command_follows_no_redirect() -> None:
    seen: list[tuple[str, str, dict[str, str]]] = []
    with _served(lambda _: check.Response(302, {**_JSON, "location": "/elsewhere"}, b""), seen) as url:
        done = _command("route", "suggest", f"{url}/s")
    assert done.returncode == 1
    assert "a question is not redirected" in done.stdout
    assert {path for _, path, _ in seen} == {"/s"}


@pytest.mark.parametrize(
    ("code", "how"), [("unauthenticated", "unauthenticated"), ("throttled", "throttled"), ("SecretCode", "401")]
)
def test_a_route_that_fails_is_said_how_and_by_no_word_of_its_own(code: str, how: str) -> None:
    body = json.dumps({"error": {"code": code}}).encode()
    report = _run("suggest", lambda _: check.Response(401, _JSON, body))
    assert f"the route failed ({how}), so this was not checked" in {f.rule for f in report.findings}
    assert not [f for f in report.findings if "SecretCode" in f.rule]


def test_a_route_that_can_not_be_reached_is_said_how() -> None:
    with _served(lambda _: None, []) as gone:
        pass
    done = _command("route", "suggest", f"{gone}/s")
    assert (done.returncode, done.stderr) == (2, "")
    assert "none came (ConnectionRefusedError), so this was not checked" in done.stdout


def test_a_response_that_is_not_http_could_not_be_checked() -> None:
    with _served(lambda _: None, []) as url:
        done = _command("route", "suggest", f"{url}/s")
    assert (done.returncode, done.stderr) == (2, "")
    assert "none came" in done.stdout


@pytest.mark.parametrize("status", ["200 OK", "503 SecretReason"])
def test_a_response_cut_off_could_not_be_checked(status: str) -> None:
    head = f"HTTP/1.1 {status}\r\ncontent-type: application/json\r\ntransfer-encoding: chunked\r\n\r\n"
    with _served(lambda _: head.encode() + b'20\r\n{"error"', []) as url:
        done = _command("route", "suggest", f"{url}/s")
    assert (done.returncode, done.stderr) == (2, "")
    assert "none came" in done.stdout
    assert "SecretReason" not in done.stdout


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("location", ["http://[", "/elsewhere", "ftp://elsewhere/"])
def test_a_redirect_is_named_wherever_it_points(status: int, location: str) -> None:
    seen: list[tuple[str, str, dict[str, str]]] = []
    with _served(lambda _: check.Response(status, {**_JSON, "location": location}, b""), seen) as url:
        got = check.route(f"{url}/s", {}, 10)(b"{}")
    assert (got.status, [path for _, path, _ in seen]) == (status, ["/s"])


def test_a_header_sent_twice_has_both_its_values() -> None:
    head = b"HTTP/1.0 400 Bad\r\nSet-Cookie: a=zqmark7f3a\r\nSet-Cookie: b=1\r\n"
    head += b"Cache-Control: no-store\r\nCache-Control: private\r\ncontent-type: application/json\r\n\r\n"
    with _served(lambda _: head + b'{"error": {"code": "invalid"}}', []) as url:
        got = check.route(f"{url}/s", {}, 10)(b"{}")
    assert got.headers["cache-control"] == "no-store, private"
    assert list(check.failure_problems(got, [_MARK])) == [("headers", "hold the text that was typed")]
    case = next(each for each in check.questions("suggest") if each["expect"] == "invalid")
    rules = [each.rule for each in check.check_case(case, got, check.Report())]
    assert "must have a Cache-Control that holds no-store" not in rules


def test_no_more_of_a_body_is_read_than_may_count() -> None:
    with _served(lambda _: check.Response(200, _JSON, b" " * 400_000), []) as url:
        assert len(check.route(url, {}, 10)(b"{}").body) == 262145


@pytest.mark.parametrize("address", ["file:///etc/hostname", "ftp://x/", "nothing", ""])
def test_an_address_that_is_not_http_is_not_asked(address: str) -> None:
    assert _command("route", "suggest", address).returncode == 3


def test_the_command_reads_one_recorded_body(tmp_path: Path) -> None:
    body = tmp_path / "answer.json"
    body.write_text('{"v": 1, "searched": "all", "rows": [{"id": "x", "label": [["SecretName", true]]}]}')
    assert _command("answer", "suggest", "200", str(body)).returncode == 0
    body.write_text('{"v": 1, "searched": "all", "rows": [{"id": "x", "label": "SecretName"}]}')
    done = _command("answer", "suggest", "200", str(body))
    assert (done.returncode, done.stderr) == (1, "")
    assert "rows[0].label: must be array" in done.stdout
    assert "SecretName" not in done.stdout
    body.write_text('{"error": {"code": "throttled"}}')
    assert _command("answer", "suggest", "429", str(body)).returncode == 0
    assert _command("answer", "suggest", "400", str(body)).returncode == 1


@pytest.mark.parametrize(
    ("option", "content"),
    [
        ("--headers", "no colon SecretName"),
        ("--headers", ": SecretName"),
        ("--context", json.dumps({"SecretName": "x" * 4000})),
        ("--texts", "SecretName" * 26),
        ("--context", '["SecretName"]'),
        ("--context", '{"SecretName": 1.5}'),
        ("--context", '{"SecretName": '),
        ("--headers", "A: SecretName\x00"),
        ("--headers", "A: SecretName€"),
    ],
    ids=lambda each: each[:24],
)
def test_what_it_can_t_use_is_refused_with_nothing_of_it(tmp_path: Path, option: str, content: str) -> None:
    (tmp_path / "file").write_text(content, encoding="utf-8")
    done = _command("route", "suggest", "http://127.0.0.1:9/", option, str(tmp_path / "file"))
    assert done.returncode == 3, done.stdout
    assert "SecretName" not in done.stdout + done.stderr


def test_a_file_that_is_not_there_is_said(tmp_path: Path) -> None:
    done = _command("answer", "suggest", "200", str(tmp_path / "none"))
    assert done.returncode == 3
    assert done.stderr.startswith("check.py: a file could not be read")


def test_the_readme_s_answer_is_one_and_its_commands_are_the_command_s() -> None:
    readme = (_SPEC.parent / "README.md").read_text(encoding="utf-8")
    block = readme.split("```json\n")[1].split("```")[0]
    assert list(check.answer_problems("suggest", block.encode(), 10)) == []
    written = [line for line in readme.splitlines() if line.startswith("python3 spec/check.py ")]
    assert [line.split()[2:4] for line in written] == [["route", "suggest"], ["answer", "suggest"]]


def test_the_file_parses_under_the_oldest_python_it_says_it_runs_on() -> None:
    ast.parse((_SPEC / "check.py").read_text(encoding="utf-8"), feature_version=(3, 12))


# --- the edges: what is just allowed, and what is just not ---


def _rows(*rows: Any, **members: Any) -> bytes:
    return json.dumps({"v": 1, "searched": "all", "rows": list(rows), **members}).encode()


def _found(body: bytes, limit: int | None = None) -> list[tuple[str, str]]:
    return list(check.answer_problems("suggest", body, limit))


def test_what_is_just_allowed_is() -> None:
    label = [["x" * 300, False], ["y" * 212, True]]
    assert _found(_rows({"id": "i" * 256, "label": label, "via": label, "detail": "d" * 512})) == []
    body = _rows({"id": "1", "label": _P})
    assert _found(body + b" " * (262144 - len(body))) == []
    assert _found(_rows({"id": "1", "label": _P}), 1) == []
    assert _found(_rows({"id": "1", "label": _P}, {"id": "2", "label": _P}), 1) == [
        ("rows", "are more than the question's limit")
    ]


def test_a_body_too_large_is_that_and_nothing_else() -> None:
    assert _found(b"x" * 262145) == [("body", "must be at most 262144 bytes")]
    allowed = b'{"error": {"code": "busy"}}'
    full = check.Response(500, _JSON, allowed + b" " * (262144 - len(allowed)))
    assert list(check.failure_problems(full)) == []
    over = check.Response(500, _JSON, b" " * 262145)
    assert list(check.failure_problems(over)) == [("body", "must be at most 262144 bytes")]


@pytest.mark.parametrize("digits", [400, 5000])
def test_a_whole_number_no_double_holds_is_not_whole(digits: int) -> None:
    body = b'{"v": 1, "searched": "all", "rows": [], "total": ' + b"9" * digits + b"}"
    assert _found(body) == [("total", "must be integer")]


def test_a_large_whole_number_is_whole() -> None:
    assert _found(b'{"v": 1, "searched": "all", "rows": [], "total": 123456789012345678901234567890}') == []


@pytest.mark.parametrize("value", [5, None, True, "x", [], {}, [5], [[]], [[5, True]], [[None]], [{}], [["x"], 5]])
@pytest.mark.parametrize("place", ["rows", "label", "via", "id", "row"])
def test_any_shape_anywhere_is_named_and_stops_nothing(place: str, value: Any) -> None:
    row = {"id": "1", "label": _P}
    body = {"rows": value} if place == "rows" else {"rows": [value if place == "row" else {**row, place: value}]}
    found = _found(json.dumps({"v": 1, "searched": "all", **body}).encode())
    fine = (place, value) in (("rows", []), ("id", "x"))
    assert bool(found) is not fine


def test_a_bound_on_a_number_says_nothing_of_what_is_none() -> None:
    values: list[Any] = [True, False, "x", None, [], {}]
    for value in values:
        assert list(check.problems({"minimum": 5, "maximum": -5}, value)) == []
    assert len(list(check.problems({"minimum": 5}, 4))) == 1
    assert len(list(check.problems({"maximum": 5}, 6.5))) == 1
    assert list(check.problems({"minLength": 2, "minItems": 2}, 1)) == []


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("invalid", 400),
        ("unsupported_version", 400),
        ("unauthenticated", 401),
        ("forbidden", 403),
        ("too_large", 413),
        ("throttled", 429),
        ("unavailable", 503),
    ],
)
def test_each_code_has_its_status(code: str, status: int) -> None:
    body = json.dumps({"error": {"code": code}}).encode()
    assert list(check.failure_problems(check.Response(status, _JSON, body))) == []
    found = list(check.failure_problems(check.Response(status + 1, _JSON, body)))
    assert found == [("status", f"must be {status}, as its code is {code}")]


@pytest.mark.parametrize(
    "body",
    [
        '"hello"',
        '{"error": {"code": "x", "message": "you typed hello"}}',
        '{"error": {"code": "x"}, "hello": 1}',
        '{"error": {"code": "x"}, "detail": [{"input": ["hello"]}]}',
        '{"error": {"code": "x", "message": "h\\u0065llo"}}',
        '{"error": {"code": "x"}, "h\\u0065llo": 1}',
        '{"error": {"code": "x"}, "detail": ["h\\u0065llo"]}',
        "<html>hello",
    ],
)
def test_the_text_is_found_wherever_a_failure_holds_it(body: str) -> None:
    found = list(check.failure_problems(check.Response(500, _JSON, body.encode()), ["hello"]))
    assert ("body", "holds the text that was typed") in found


@pytest.mark.parametrize(
    ("body", "typed"),
    [
        ('<p>a\\"b c', 'a"b c'),
        ("<p>a%22b%20c", 'a"b c'),
        ('<p>a"b c', 'a"b c'),
        ("<p>a%22b+c", 'a"b c'),
        ("<p>a%2fb%20c", "a/b c"),
        ("<p>a%2fb+c", "a/b c"),
        ("<p>a%2Fb+c", "a/b c"),
        ("<p>a&quot;b c", 'a"b c'),
    ],
)
def test_the_text_is_found_however_it_was_escaped(body: str, typed: str) -> None:
    found = list(check.failure_problems(check.Response(500, _JSON, body.encode()), [typed]))
    assert ("body", "holds the text that was typed") in found
    header = check.Response(302, {**_JSON, "location": "/s?q=a%22b%20c"}, b"{}")
    assert ("headers", "hold the text that was typed") in list(check.failure_problems(header, ['a"b c']))


def test_a_host_s_own_text_of_five_is_looked_for_and_one_of_four_is_not() -> None:
    right = _sample("suggest")

    def echo(body: bytes) -> Any:
        if _refused(body, "suggest") is None and json.loads(body)["text"] in ("abcd", "abcde"):
            return check.Response(500, _JSON, json.dumps({"error": {"code": "x", "message": body.decode()}}).encode())
        return right(body)

    report = check.check_route("suggest", echo, ["abcd", "abcde"])
    assert [(f.case, f.place) for f in report.findings if f.checked] == [("text 2 of the host's own", "body")]


@pytest.mark.parametrize("status", [300, 301, 399])
def test_a_redirect_is_that_and_nothing_else(status: int) -> None:
    case = check.questions("suggest")[0]
    found = list(check.check_case(case, check.Response(status, _JSON, b""), check.Report()))
    assert [(f.place, f.rule) for f in found] == [("status", "a question is not redirected")]


def test_the_last_status_that_says_it_succeeded_is_299() -> None:
    case = check.questions("suggest")[0]
    assert list(check.check_case(case, check.Response(299, _JSON, _rows()), check.Report())) == []


def test_a_failure_with_no_code_is_named_once() -> None:
    case = next(c for c in check.questions("suggest") if c["expect"] == "invalid")
    found = list(check.check_case(case, check.Response(400, _JSON, b'{"error": {}}'), check.Report()))
    assert [(f.place, f.rule, f.checked) for f in found] == [("error.code", "is absent", True)]


def test_a_question_with_no_limit_has_one_of_ten() -> None:
    case = next(c for c in check.questions("suggest") if c["case"] == "a limit absent")
    rows = [{"id": str(i), "label": _P} for i in range(11)]
    assert list(check.check_case(case, check.Response(200, _JSON, _rows(*rows[:10])), check.Report())) == []
    found = list(check.check_case(case, check.Response(200, _JSON, _rows(*rows)), check.Report()))
    assert [(f.place, f.rule) for f in found] == [("rows", "are more than the question's limit")]


@pytest.mark.parametrize(("after", "slept"), [(0, [0.0]), (1, [0.001]), (10_000, [10.0])])
def test_the_times_to_come_back_that_are_waited_for(after: int, slept: list[float]) -> None:
    raw = json.dumps({"error": {"code": "throttled", "retry_after_ms": after}}).encode()
    got: list[float] = []
    report = check.check_route("suggest", lambda _: check.Response(429, _JSON, raw), sleep=got.append)
    assert got == slept * report.asked


def test_only_a_context_a_host_gives_is_sent_and_then_with_its_texts_too() -> None:
    sent: list[Any] = []
    right = _sample("suggest")

    def route(body: bytes) -> Any:
        if _refused(body, "suggest") is None:
            sent.append(json.loads(body))
        return right(body)

    check.check_route("suggest", route, ["ana"])
    assert "context" not in sent[-1]
    check.check_route("suggest", route, ["ana"], {"event": 7})
    assert sent[-1] == {"v": 1, "ask": "suggest", "text": "ana", "context": {"event": 7}}


def test_the_command_sends_the_context_and_takes_a_text_of_256(tmp_path: Path) -> None:
    (tmp_path / "context").write_text('{"event": 7}')
    (tmp_path / "texts").write_text("a" * 256 + "\nana\n")
    bodies: list[bytes] = []
    right = _sample("suggest")

    def route(body: bytes) -> Any:
        bodies.append(body)
        return right(body)

    with _served(route, []) as url:
        done = _command(
            "route", "suggest", url, "--context", str(tmp_path / "context"), "--texts", str(tmp_path / "texts")
        )
    assert done.returncode == 0, done.stdout
    assert json.loads(bodies[-1])["context"] == {"event": 7}


@pytest.mark.parametrize(
    "args", [(), ("route",), ("route", "SecretName", "http://x/"), ("answer", "suggest", "SecretName", "f")]
)
def test_a_command_that_is_not_one_could_not_run_and_is_not_quoted(args: tuple[str, ...]) -> None:
    done = _command(*args)
    assert done.returncode == 3
    assert "SecretName" not in done.stdout + done.stderr


@pytest.mark.parametrize(("status", "code"), [("299", 0), ("300", 1)])
def test_the_statuses_a_recorded_answer_may_have(tmp_path: Path, status: str, code: int) -> None:
    (tmp_path / "a").write_bytes(_rows())
    assert _command("answer", "suggest", status, str(tmp_path / "a")).returncode == code


@pytest.mark.parametrize("body", ["you typed hell", "you typed ello", "nothing"])
def test_part_of_the_text_is_not_the_text(body: str) -> None:
    assert list(check.failure_problems(check.Response(500, _JSON, body.encode()), ["hello"])) == [
        ("body", "is not JSON")
    ]


@pytest.mark.parametrize(
    ("option", "content", "code"),
    [
        ("--texts", "a" * 256, 2),
        ("--texts", "a" * 257, 3),
        ("--context", json.dumps({"k": "x" * (4000 - len('{"k": "", "zz": ""}'))}), 2),
        ("--context", json.dumps({"k": "x" * (4001 - len('{"k": "", "zz": ""}'))}), 3),
        ("--context", json.dumps({"k": "é" * 1900}, ensure_ascii=False), 2),
        ("--context", json.dumps({"k": "é" * 2000}, ensure_ascii=False), 3),
    ],
    ids=["text of 256", "text of 257", "context of 4000", "context of 4001", "3800 bytes in UTF-8", "4000 and more"],
)
def test_the_most_a_host_may_give(tmp_path: Path, option: str, content: str, code: int) -> None:
    (tmp_path / "file").write_text(content, encoding="utf-8")

    def busy(_: bytes) -> Any:
        return check.Response(503, _JSON, b'{"error": {"code": "unavailable"}}')

    with _served(busy, []) as url:
        assert _command("route", "suggest", url, option, str(tmp_path / "file")).returncode == code
