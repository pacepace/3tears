"""The certification command (``packages/evals/scripts/certify_stats.py``) sends every shard to the pool, says what it
does as it goes, and never hangs silently: a stall writes every thread's stack, names its phase and exits; a subprocess
past its limit is stopped and named; a signal stops it with its last line written.

Each test runs the command against a stub of ``testament`` (a small script that plays the pool's run, status and
metrics), never the pool itself, and a stub of the ``--local`` worker.
"""

from __future__ import annotations

import hashlib
import json
import re
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from packages.evals.tests import stats_certificate as cert
from packages.evals.tests.script_loader import load_script
from packages.evals.tests.test_certified_simulations import PARAMS

#: Plays ``testament`` from a JSON plan: ``run`` counts itself, writes the texts of ``edit_before`` to their files (an
#: edit made while the tree ships), then the plan's stderr lines (``stderr_every`` apart), then the texts of
#: ``edit_after`` (an edit made once the request is accepted), records the key file it saw and its arguments, sleeps,
#: then prints the envelope; ``status`` reports the request as the plan's
#: ``status`` says: ``advance`` (a test further each call), ``queued`` (waiting behind others, nothing running),
#: ``stuck`` (a batch running, nothing finishing), ``gone`` (not listed) or ``silent`` (the coordinator not answering);
#: ``metrics`` answers every name whose bucket and field the plan lists, after an optional sleep.
_STUB = r"""
import json, sys, time
from pathlib import Path
plan_path = Path(sys.argv[1])
plan = json.loads(plan_path.read_text())
command, args = sys.argv[2], sys.argv[3:]
if command == "run":
    Path(plan["seen"]).write_text(json.dumps({"args": args, "key": Path(plan["key_file"]).read_text().strip()}))
    with Path(plan["runs"]).open("a") as runs:
        runs.write("run\n")
    for path, text in plan.get("edit_before", {}).items():
        Path(path).write_text(text)
    for line in plan.get("stderr", []):
        print(line, file=sys.stderr, flush=True)
        time.sleep(plan.get("stderr_every", 0))
    for path, text in plan.get("edit_after", {}).items():
        Path(path).write_text(text)
    time.sleep(plan.get("run_sleep", 0))
    print(json.dumps(plan["envelope"]), flush=True)
elif command == "status":
    mode = plan.get("status", "advance")
    if mode == "silent":
        print(json.dumps({"status": "coordinator_unreachable", "exit_code": 2,
                          "error": {"code": "coordinator_unreachable", "message": "TimeoutError"}}))
        sys.exit(2)
    ticks = Path(plan["ticks"])
    done = int(ticks.read_text()) + 1 if ticks.exists() else 1
    ticks.write_text(str(done))
    done = done if mode == "advance" else 0
    batches = [{"batch_id": "b1", "items": 1, "done": 0, "requests": [plan["request"]]}] if mode == "stuck" else []
    requests = [] if mode == "gone" else [{"run_id": plan["request"], "state": "running", "done": done,
                                           "items": plan["items"], "passed": done, "failed": 0}]
    print(json.dumps({"requests": requests, "batches": batches}))
elif command == "metrics":
    time.sleep(plan.get("metrics_sleep", 0))
    name = args[args.index("--name") + 1]
    suffix = name.split("_", 2)[2]
    items = plan["metrics"].get(suffix, [])
    value = lambda item: 1 if suffix.split("_", 1)[1] in ("n", "held") else 0
    series = [{"item_id": item, "days": [{"last": value(item)}]} for item in items]
    print(json.dumps({"ok": True, "result": {"series": series}}))
"""

_REQUEST = "6d260b0aba9648f68a0eb6789dee8ba4"


@pytest.fixture(scope="module")
def command() -> ModuleType:
    return load_script("certify_stats.py")


@pytest.fixture(autouse=True)
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A closure of one file, which a test may edit while the certification runs. The real one is some 500 files, which
    each run digests three times (``test_stats_certificate.py`` holds what it reaches)."""
    held = tmp_path / "reading.py"
    held.write_text("ALPHA = 0.05\n")
    monkeypatch.setattr(cert, "current_files", lambda: {"reading.py": hashlib.sha256(held.read_bytes()).hexdigest()})
    return held


def _every_metric(command: ModuleType) -> dict[str, list[str]]:
    """Every (bucket, field) the shards record, as the stub's names end, with the pool test ids recording it."""
    answers: dict[str, list[str]] = {}
    for name, (_, shard_ids) in command.wanted("k").items():
        answers[name.split("_", 2)[2]] = [command.item_id(shard_id) for shard_id in shard_ids]
    return answers


def _stub(tmp_path: Path, **plan: Any) -> tuple[tuple[str, ...], Path]:
    script = tmp_path / "testament_stub.py"
    script.write_text(_STUB)
    plan_path = tmp_path / "plan.json"
    full = {
        "seen": str(tmp_path / "seen.json"),
        "ticks": str(tmp_path / "ticks.txt"),
        "runs": str(tmp_path / "runs.txt"),
        "key_file": str(tmp_path / "run_key.txt"),
        "request": _REQUEST,
        "items": len(cert.SHARDS),
        "stderr": [
            f"request {_REQUEST} accepted for 3tears at tree 61845b5002b1",
            f"collected {len(cert.SHARDS)} items",
        ],
        "envelope": {"verdict": "passed", "request_id": _REQUEST, "report": {"items": []}},
        "metrics": {},
        **plan,
    }
    plan_path.write_text(json.dumps(full))
    return (sys.executable, str(script), str(plan_path)), tmp_path / "run_key.txt"


#: A ``--local`` worker that must never run.
_NEVER_HERE = (sys.executable, "-c", "import sys; sys.exit('a shard ran on this machine')")

#: A ``--local`` worker that blocks.
_BLOCKS = (sys.executable, "-c", "import time; time.sleep(120)")


def _run(command: ModuleType, tmp_path: Path, argv: list[str], **kwargs: Any) -> tuple[int, str, list[int]]:
    stops: list[int] = []
    log_path = tmp_path / "log.txt"
    with log_path.open("w+") as log:
        code = command.main(["--out", str(tmp_path / "certificate.json"), *argv], log=log, stop=stops.append, **kwargs)
    return code, log_path.read_text(), stops


def test_every_shard_is_a_pool_shard() -> None:
    """The pool's test holds one parameter per shard, restated and product alike, so the one request runs them all."""
    assert [param.id for param in PARAMS] == [shard.id for shard in cert.SHARDS]
    assert {shard.through for shard in cert.SHARDS} == {"restated", "product"}


def test_the_default_run_sends_every_shard_to_the_pool_and_runs_none_here(command: ModuleType, tmp_path: Path) -> None:
    """With no ``--local`` the one request carries the simulation suite's whole file, every shard's counts come back
    from the metrics, and no worker starts here. A key file an earlier run left behind is replaced before the request
    goes out, and removed at the end."""
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), run_sleep=1.0)
    key_file.write_text("deadbeef0000\n")
    code, log, stops = _run(
        command,
        tmp_path,
        ["--stall-minutes", "1"],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2},
    )
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["args"][:7] == [
        "--no-fallback", "--no-cache", "--retry-failed", "--suite", "simulation", "--json=summary", "--"
    ]  # fmt: skip
    assert seen["args"][7] == command.SHARD_FILE
    assert seen["key"] != "deadbeef0000" and len(seen["key"]) == 12
    assert "replacing the key file an earlier run left behind (deadbeef0000)" in log
    assert not key_file.exists()
    written = json.loads((tmp_path / "certificate.json").read_text())
    assert written["pool_request"] == _REQUEST
    assert [claim["id"] for claim in written["claims"]] == [claim.id for claim in cert.CLAIMS]
    assert code in (0, 1) and not stops, log
    assert "local:" not in log


def test_the_run_says_what_it_does_as_it_goes(command: ModuleType, tmp_path: Path) -> None:
    """A start line naming the pid and how to dump its stacks; the request's id as soon as testament accepts it;
    where the request stands while it waits; the metrics read back; each phase's end; and the certificate's line."""
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), run_sleep=1.0)
    code, log, _ = _run(
        command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file, pool_options={"every_s": 0.2}
    )
    lines = log.splitlines()
    assert lines[0].startswith("certify: started ") and f"pid {os.getpid()}" in lines[0], lines[0]
    assert f"kill -USR1 {os.getpid()}" in lines[0] and f"py-spy dump --pid {os.getpid()}" in lines[0]
    in_order = [
        "pool request: started",
        f"pool: request {_REQUEST} accepted after ",
        f"pool: testament says: collected {len(cert.SHARDS)} items",
        f"request {_REQUEST[:8]} running: ",
        f"pool: request {_REQUEST} passed",
        "pool request: done in ",
        "metrics read-back: started",
        f"metrics: asked {len(command.wanted('k'))} metrics; {len(cert.SHARDS)} of {len(cert.SHARDS)} shards have",
        "metrics read-back: done in ",
        "certificate ",
    ]
    at = 0
    for expected in in_order:
        found = next((index for index in range(at, len(lines)) if expected in lines[index]), None)
        assert found is not None, f"{expected!r} not after line {at}:\n{log}"
        at = found + 1
    assert code in (0, 1)


def _passed_on_its_retry(first_outcome: str, message: str) -> dict[str, Any]:
    """The pool's envelope of a run it calls passed, one of whose shards ended ``first_outcome`` at first, saying
    ``message``, and passed when testament tried it again."""
    flaky = {"first_outcome": first_outcome, "runner": "slow-runner", "message": message}
    items = [{"id": "shard-x", "outcome": "passed", "message": "", "flaky": flaky}]
    return {
        "verdict": "passed",
        "verdict_reason": "passed_flaky",
        "request_id": _REQUEST,
        "report": {"items": items},
    }


#: What testament keeps of a failed test: its phase, then pytest's report of it, the ``E`` lines last.
_BROKE = """[call] shard = Shard(id='shard-x')

>       assert broke is None, f"{shard.id} comparison {index}: {broke}"
E       AssertionError: shard-x comparison 7: cells drew more than once: [('b', 3)]
E       assert "cells drew more than once: [('b', 3)]" is None

packages/evals/tests/stats_certificate.py:815: AssertionError"""

_TIMED_OUT = """[call] shard = Shard(id='shard-x')

>       counts = await run(shard)
E       Failed: Timeout (>1500.0s) from pytest-timeout.

packages/evals/tests/test_certified_simulations.py:52: Failed"""


@pytest.mark.parametrize(
    ("first_outcome", "message"),
    [
        pytest.param("error", "[setup] the runner lost its container", id="error"),
        pytest.param("failed", _TIMED_OUT, id="timeout"),
        pytest.param("failed", "[call] E   TimeoutError\nE   TimeoutError", id="timeout-raised"),
    ],
)
def test_a_shard_that_errored_or_timed_out_and_passed_on_its_retry_counts_and_is_named(
    command: ModuleType, tmp_path: Path, first_outcome: str, message: str
) -> None:
    """The machine's trouble, not the claim's: the shard's retry counts, and the log names it, so one that keeps
    needing a retry is seen."""
    envelope = _passed_on_its_retry(first_outcome, message)
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), envelope=envelope)
    code, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert f"pool: request {_REQUEST} passed" in log, log
    assert "pool: shard-x passed on its retry" in log, log
    assert code in (0, 1) and (tmp_path / "certificate.json").exists()


def test_a_shard_killed_at_its_memory_cap_that_passed_on_its_retry_counts_and_is_named(
    command: ModuleType, tmp_path: Path
) -> None:
    killed = {"first_outcome": "error", "runner": "small-runner", "message": "", "killed": {"signal": "SIGKILL"}}
    items = [{"id": "shard-x", "outcome": "passed", "memory_kill": killed}]
    envelope = {"verdict": "passed", "request_id": _REQUEST, "report": {"items": items}}
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), envelope=envelope)
    code, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert "pool: shard-x passed on its retry" in log, log
    assert code in (0, 1)


@pytest.mark.parametrize(
    "message",
    [
        pytest.param(_BROKE, id="assertion"),
        pytest.param("[call] >   draws[0]\nE   KeyError: ('b', 3)", id="raised"),
        pytest.param(_TIMED_OUT + "\nE   AssertionError: a cell drew twice", id="assertion-after-a-timeout"),
        pytest.param("", id="said-nothing"),
    ],
)
def test_a_shard_that_failed_and_passed_on_its_retry_certifies_nothing(
    command: ModuleType, tmp_path: Path, message: str
) -> None:
    """A shard's failure is a broken claim, and a race that broke it once need not break it again: the pool calls the
    run passed, and the certification refuses it, naming the shard and what it said first, and writes nothing."""
    testament, key_file = _stub(
        tmp_path, metrics=_every_metric(command), envelope=_passed_on_its_retry("failed", message)
    )
    code, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert code == command.FAILED, log
    assert "certification failed after " in log and "failed, and passed only when tried again" in log, log
    assert "shard-x" in log and all(line in log for line in message.splitlines()), log
    assert not (tmp_path / "certificate.json").exists()


def test_a_shard_that_failed_before_the_connection_dropped_is_not_sent_again(
    command: ModuleType, tmp_path: Path
) -> None:
    """A dropped connection sends the whole request again, which would run a broken claim until it passes: where a
    shard had already failed, the certification stops there."""
    envelope = {
        "verdict": "failed",
        "verdict_reason": "tests_failed",
        "error": {"code": "connection_lost", "message": "the coordinator closed the connection"},
        "report": {"items": [{"id": "shard-x", "outcome": "failed", "message": _BROKE}]},
    }
    testament, key_file = _stub(tmp_path, stderr=["testament: connection_lost"], envelope=envelope)
    code, log, _ = _run(
        command,
        tmp_path,
        [],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"retry_after_s": 0.0},
    )
    assert code == command.FAILED and "shard-x: failed" in log, log
    assert (tmp_path / "runs.txt").read_text().splitlines() == ["run"], log


def test_the_certificate_names_the_files_as_they_were_sent(command: ModuleType, tmp_path: Path, source: Path) -> None:
    sent = cert.current_files()
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command))
    code, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    written = json.loads((tmp_path / "certificate.json").read_text())
    assert code in (0, 1), log
    assert written["files"] == sent and written["digest"] == cert.sources_digest(sent)


def test_an_edit_made_during_the_run_is_never_certified(command: ModuleType, tmp_path: Path, source: Path) -> None:
    """The pool counted the code as it was sent; a file edited since is code no shard ran, so the certification
    refuses, names it and writes nothing."""
    testament, key_file = _stub(
        tmp_path, metrics=_every_metric(command), edit_after={str(source): "ALPHA = 0.5\n"}, run_sleep=0.5
    )
    code, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert code == command.FAILED, log
    assert "reading.py" in log.splitlines()[-1] and "certify again" in log, log
    assert not (tmp_path / "certificate.json").exists()


def test_an_edit_made_while_the_tree_ships_stops_the_run_at_once(
    command: ModuleType, tmp_path: Path, source: Path
) -> None:
    """Between the digest and the request's acceptance the tree ships, and an edit then may or may not have gone: the
    run is stopped once accepted, not after its hours."""
    testament, key_file = _stub(tmp_path, edit_before={str(source): "ALPHA = 0.5\n"}, run_sleep=120)
    started = time.monotonic()
    code, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert code == command.FAILED and "reading.py" in log, log
    assert time.monotonic() - started < 60 and not key_file.exists()


def test_an_edit_made_during_a_local_run_is_never_certified(
    command: ModuleType, tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cert, "SHARDS", cert.SHARDS[:1])
    edits = (sys.executable, "-c", f"open({str(source)!r}, 'w').write('ALPHA = 0.5'); print('{{\"n\": 1}}')")
    testament, key_file = _stub(tmp_path)
    code, log, _ = _run(
        command, tmp_path, ["--local", "--workers", "1"], testament=testament, worker=edits, key_file=key_file
    )
    assert code == command.FAILED and "reading.py" in log, log
    assert not (tmp_path / "certificate.json").exists()


def test_the_watchdog_fires_on_a_pool_request_that_blocks(command: ModuleType, tmp_path: Path) -> None:
    """A ``testament run`` that never says a word and never ends: past the stall limit the watchdog names the phase,
    writes every thread's stack, stops the subprocess, removes the key file and exits with its own code."""
    testament, key_file = _stub(tmp_path, stderr=[], run_sleep=120)
    started = time.monotonic()
    code, log, stops = _run(
        command, tmp_path, ["--stall-minutes", "0.02"], testament=testament, worker=_NEVER_HERE, key_file=key_file
    )
    assert stops == [command.STALLED], log
    assert "stalled in phase pool request: nothing moved for " in log
    assert "waiting for testament to accept the request" in log
    assert "most recent call first" in log, log
    assert "certification failed: stalled in phase pool request" in log
    assert not key_file.exists()
    assert time.monotonic() - started < 60, "the stalled subprocess was not stopped"
    assert code == command.FAILED


def test_the_watchdog_covers_the_local_shards(command: ModuleType, tmp_path: Path) -> None:
    """Under ``--local``, workers that block stall the run in the local phase, named, and are stopped."""
    testament, key_file = _stub(tmp_path)
    started = time.monotonic()
    code, log, stops = _run(
        command,
        tmp_path,
        ["--local", "--workers", "2", "--stall-minutes", "0.02"],
        testament=testament,
        worker=_BLOCKS,
        key_file=key_file,
    )
    assert stops == [command.STALLED], log
    assert "stalled in phase local shards: nothing moved for " in log
    assert "most recent call first" in log
    assert not key_file.exists()
    assert time.monotonic() - started < 60, "the blocked workers were not stopped"
    assert code == command.FAILED
    assert not (tmp_path / "seen.json").exists(), "--local sent a pool request"


def test_a_testament_run_past_its_limit_is_stopped_and_named(command: ModuleType, tmp_path: Path) -> None:
    testament, key_file = _stub(tmp_path, run_sleep=120)
    code, log, stops = _run(
        command,
        tmp_path,
        [],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"timeout_s": 1.0, "every_s": 0.2},
    )
    assert code == command.FAILED and not stops
    assert "certification failed after " in log
    assert "testament run ran 1s, past its limit of 1s, and was stopped" in log, log


def test_run_hours_sets_the_limit_a_testament_run_is_stopped_at(command: ModuleType, tmp_path: Path) -> None:
    """The option is in hours and reaches the pool request: a run asked to stop in about a second is stopped then."""
    testament, key_file = _stub(tmp_path, run_sleep=120)
    code, log, stops = _run(
        command,
        tmp_path,
        ["--run-hours", str(1 / 3600)],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2},
    )
    assert code == command.FAILED and not stops
    assert "past its limit of 1s, and was stopped" in log, log


def test_a_testament_metrics_past_its_limit_raises_naming_it(command: ModuleType, tmp_path: Path) -> None:
    testament, _ = _stub(tmp_path, metrics_sleep=30)
    started = time.monotonic()
    with pytest.raises(command.CommandTimeout, match=r"testament metrics --name simcert_k_0_n ran 1s, past its limit"):
        command.metrics("simcert_k_0_n", testament=testament, timeout_s=0.5)
    assert time.monotonic() - started < 20


def test_a_metrics_call_that_may_be_cut_off_is_refused(command: ModuleType, tmp_path: Path) -> None:
    """A call answering as many series as it may has perhaps cut some off: refused, never read as complete."""
    items = [f"item-{index}" for index in range(cert.METRICS_PER_CALL)]
    testament, _ = _stub(tmp_path, metrics={"0_n": items})
    with pytest.raises(command.CertificationFailed, match="some may be cut off"):
        command.metrics("simcert_k_0_n", testament=testament)


def test_the_read_back_covers_every_shard_s_every_count(command: ModuleType) -> None:
    """Every field each shard records is asked for by name, and no name is shared by more shards than one call
    returns."""
    asked = {(shard_id, field) for field, shard_ids in command.wanted("k").values() for shard_id in shard_ids}
    recorded = {(shard.id, field) for shard in cert.SHARDS for field in cert.recorded_fields(shard)}
    assert asked == recorded
    assert max(Counter(cert.metric_bucket(shard) for shard in cert.SHARDS).values()) < cert.METRICS_PER_CALL
    for claim in cert.CLAIMS:
        for shard in cert.SHARDS:
            if shard.group == claim.group:
                assert claim.field in cert.recorded_fields(shard), (claim.id, shard.id)


def _when_said(log_path: Path, words: str, then: Any) -> threading.Thread:
    def wait() -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if log_path.exists() and words in log_path.read_text():
                then()
                return
            time.sleep(0.05)

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    return thread


def test_sigusr1_writes_every_thread_s_stack(command: ModuleType, tmp_path: Path) -> None:
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), run_sleep=2.0)
    _when_said(tmp_path / "log.txt", "accepted after", lambda: os.kill(os.getpid(), signal.SIGUSR1))
    _, log, _ = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert "most recent call first" in log, log


def test_a_terminated_run_says_so_and_leaves_no_key_file(command: ModuleType, tmp_path: Path) -> None:
    """SIGTERM (``timeout``'s signal) stops the run with its last line written, its subprocess stopped and the key
    file removed."""
    testament, key_file = _stub(tmp_path, run_sleep=120)
    _when_said(tmp_path / "log.txt", "accepted after", lambda: os.kill(os.getpid(), signal.SIGTERM))
    started = time.monotonic()
    code, log, stops = _run(command, tmp_path, [], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert code == 128 + signal.SIGTERM and not stops
    assert log.splitlines()[-1].startswith("certification stopped by signal 15 in phase pool request after "), log
    assert not key_file.exists()
    assert time.monotonic() - started < 60


def test_a_dropped_connection_says_why_each_time(command: ModuleType, tmp_path: Path) -> None:
    """A run the pool could not give a verdict says testament's reason and error on each retry, and in its failure."""
    envelope = {
        "verdict": "unavailable",
        "verdict_reason": "coordinator_unreachable",
        "error": {"code": "coordinator_unreachable", "message": "no answer from the coordinator"},
        "report": {"items": []},
    }
    testament, key_file = _stub(tmp_path, stderr=["testament: coordinator_unreachable"], envelope=envelope)
    code, log, _ = _run(
        command,
        tmp_path,
        [],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"retry_after_s": 0.0},
    )
    why = (
        "verdict unavailable, coordinator_unreachable; error coordinator_unreachable: no answer from the coordinator; "
        "stderr ended testament: coordinator_unreachable"
    )
    for attempt in (1, 2, 3):
        assert f"pool: the connection dropped (attempt {attempt}, exit 0: {why}); trying again in 0s" in log, log
    assert f"pool: the shards did not all pass (exit 0: {why})" in log
    assert code == command.FAILED


#: A stall limit of about one second, as ``--stall-minutes`` takes it.
_ONE_SECOND = ["--stall-minutes", str(1 / 60)]


def test_a_run_whose_testament_keeps_talking_never_stalls(command: ModuleType, tmp_path: Path) -> None:
    """Before the request is accepted, each line testament says is progress: lines a third of a second apart, for three
    times the stall limit, never trip it."""
    lines = [f"shipping the tree: part {index}" for index in range(10)]
    accepted = f"request {_REQUEST} accepted for 3tears at tree 61845b5002b1"
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), stderr=[*lines, accepted], stderr_every=0.3)
    code, log, stops = _run(command, tmp_path, _ONE_SECOND, testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert not stops and "stalled" not in log, log
    assert "pool: testament says: shipping the tree: part 9" in log
    assert code in (0, 1)


def test_a_run_the_pool_keeps_moving_never_stalls(command: ModuleType, tmp_path: Path) -> None:
    """After the request is accepted, a request the coordinator lists, finishing tests, is alive: three times the
    stall limit passes with no line from testament and no stall."""
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), run_sleep=3.0)
    code, log, stops = _run(
        command,
        tmp_path,
        _ONE_SECOND,
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2},
    )
    assert not stops and "stalled" not in log, log
    assert code in (0, 1)


def test_a_read_back_that_keeps_answering_never_stalls(command: ModuleType, tmp_path: Path) -> None:
    """Each metric read back is progress: calls that take longer together than three times the stall limit, each well
    inside it, never trip it."""
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), metrics_sleep=1.0)
    started = time.monotonic()
    code, log, stops = _run(
        command,
        tmp_path,
        ["--stall-minutes", str(2 / 60)],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
    )
    assert time.monotonic() - started > 6, "the read-back was not three times the limit long"
    assert not stops and "stalled" not in log, log
    assert code in (0, 1)


def test_a_request_queued_behind_others_never_stalls(command: ModuleType, tmp_path: Path) -> None:
    """The pool busy with others' work: the request is listed, nothing of it runs or finishes, for three times the
    stall limit and past the stuck limit; it is waiting, not stalled."""
    testament, key_file = _stub(tmp_path, metrics=_every_metric(command), run_sleep=3.0, status="queued")
    code, log, stops = _run(
        command,
        tmp_path,
        _ONE_SECOND,
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2, "stuck_s": 1.0},
    )
    assert not stops and "stalled" not in log, log
    assert f"request {_REQUEST[:8]} running: 0 of {len(cert.SHARDS)} done, 0 batches running" in log
    assert code in (0, 1)


def test_a_silent_coordinator_stalls_saying_it_stopped_answering(command: ModuleType, tmp_path: Path) -> None:
    """Every ``testament status`` fails: past the stall limit the run stalls, saying the coordinator stopped answering,
    since when, for how long, and testament's own error."""
    testament, key_file = _stub(tmp_path, run_sleep=120, status="silent")
    code, log, stops = _run(
        command,
        tmp_path,
        _ONE_SECOND,
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2},
    )
    assert stops == [command.STALLED], log
    assert "stalled in phase pool request: the coordinator stopped answering: testament status has failed since " in log
    assert "last: exit 2, coordinator_unreachable: TimeoutError" in log
    assert "most recent call first" in log
    assert code == command.FAILED


def test_a_request_gone_from_the_coordinator_stalls(command: ModuleType, tmp_path: Path) -> None:
    testament, key_file = _stub(tmp_path, run_sleep=120, status="gone")
    code, log, stops = _run(
        command,
        tmp_path,
        _ONE_SECOND,
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2},
    )
    assert stops == [command.STALLED], log
    assert f"stalled in phase pool request: request {_REQUEST} is gone from the coordinator with no verdict" in log
    assert code == command.FAILED


def test_batches_that_run_and_never_finish_stall_past_the_stuck_limit(command: ModuleType, tmp_path: Path) -> None:
    testament, key_file = _stub(tmp_path, run_sleep=120, status="stuck")
    code, log, stops = _run(
        command,
        tmp_path,
        ["--stall-minutes", "1"],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2, "stuck_s": 1.0},
    )
    assert stops == [command.STALLED], log
    assert f"request {_REQUEST} has had batches running (1 now) and none finished for " in log
    assert code == command.FAILED


def test_liveness_at_the_real_limits(command: ModuleType) -> None:
    """At the command's own limits: a request queued for eleven minutes is alive; one with batches running is alive
    while tests finish, and stuck once none has finished for thirty minutes; a silent coordinator stalls at ten."""
    stall_s, stuck_s = command.STALL_MINUTES * 60, command.STUCK_MINUTES * 60
    queued = command.Standing(answered=True, listed=True, state="running", items=1217, done=0, running=0, waiting=1217)
    alive = command.Liveness(_REQUEST, stall_s, stuck_s)
    assert all(alive.stalled(queued, now=float(minute * 60)) == "" for minute in range(12))

    running = command.Liveness(_REQUEST, stall_s, stuck_s)
    for minute in range(0, 60, 5):
        moving = command.Standing(answered=True, listed=True, state="running", items=1217, done=minute, running=40)
        assert running.stalled(moving, now=float(minute * 60)) == ""
    still = command.Standing(answered=True, listed=True, state="running", items=1217, done=55, running=40)
    assert running.stalled(still, now=float(84 * 60)) == ""
    assert "none finished for 1800s" in running.stalled(still, now=float(85 * 60))

    silent = command.Liveness(_REQUEST, stall_s, stuck_s)
    gone = command.Standing(answered=False, error="exit 2, coordinator_unreachable: TimeoutError")
    assert silent.stalled(gone, now=0.0) == "" and silent.stalled(gone, now=599.0) == ""
    assert "the coordinator stopped answering" in silent.stalled(gone, now=600.0)


def test_sigusr1_at_once_dumps_the_stacks_and_the_run_goes_on(command: ModuleType) -> None:
    """The first line gives the pid; a SIGUSR1 sent the moment it appears, while the modules still load, writes every
    thread's stack and the command carries on (here to its help, and exit 0)."""
    process = subprocess.Popen(
        [sys.executable, str(command.__file__), "--help"],
        cwd=cert.ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None
    first = process.stdout.readline()
    assert first.startswith(f"certify: loading the certification's modules, pid {process.pid}"), first
    process.send_signal(signal.SIGUSR1)
    rest, _ = process.communicate(timeout=300)
    assert process.returncode == 0, rest
    assert "most recent call first" in rest and "usage:" in rest


def test_a_shard_still_missing_a_count_is_refused_by_name(command: ModuleType, tmp_path: Path) -> None:
    """The read-back asks again for a count still missing, and past its wait refuses the run naming the shard and the
    field, never reading it as 0."""
    answers = _every_metric(command)
    withheld = cert.SHARDS[0]
    suffix = f"{cert.metric_bucket(withheld)}_hits"
    answers[suffix] = [item for item in answers[suffix] if item != command.item_id(withheld.id)]
    testament, _ = _stub(tmp_path, metrics=answers)
    with (tmp_path / "log.txt").open("w+") as log:
        out = command.Out(log)
        watchdog = command.Watchdog(60.0, out, stop=lambda code: None)
        with pytest.raises(command.CertificationFailed, match=rf"1 of {len(cert.SHARDS)} shards") as refused:
            command.counts_of("k", watchdog, out, testament=testament, wait_s=0.3, every_s=0.1)
    assert f"  {withheld.id}: hits" in str(refused.value)


def test_the_tally_refuses_a_missing_count_and_reads_a_present_one_as_it_is() -> None:
    results = {
        shard.id: {field: index % 7 + 1 for index, field in enumerate(cert.recorded_fields(shard))}
        for shard in cert.SHARDS
    }
    expected = {
        claim.id: (
            sum(results[shard.id][claim.field] for shard in cert.SHARDS if shard.group == claim.group),
            sum(results[shard.id]["n"] for shard in cert.SHARDS if shard.group == claim.group),
        )
        for claim in cert.CLAIMS
    }
    assert cert.tally(results) == expected
    claim = cert.CLAIMS[0]
    shard = next(shard for shard in cert.SHARDS if shard.group == claim.group)
    del results[shard.id][claim.field]
    with pytest.raises(KeyError, match=rf"claim {claim.id} has no count for {shard.id} \({claim.field}\)"):
        cert.tally(results)


#: Two jobs a subset check names: one restated, one through the product.
_JOBS = ("small-cover", "engine-counted")


def test_the_jobs_named_choose_their_shards_and_exactly_the_claims_those_count() -> None:
    """A group's shards all run one job, so no claim is counted half by the shards chosen; the jobs together choose
    every shard and every claim once, and a name no shard runs is refused rather than choosing nothing."""
    by_group: dict[str, set[str]] = {}
    for shard in cert.SHARDS:
        by_group.setdefault(shard.group, set()).add(shard.job)
    assert all(len(jobs) == 1 for jobs in by_group.values())

    shards, claims = cert.chosen(_JOBS)

    assert shards and {shard.job for shard in shards} == set(_JOBS)
    assert [shard.id for shard in shards] == [shard.id for shard in cert.SHARDS if shard.job in _JOBS]
    assert claims and [claim.id for claim in claims] == [
        claim.id for claim in cert.CLAIMS if by_group[claim.group] <= set(_JOBS)
    ]
    assert len(shards) < len(cert.SHARDS) and len(claims) < len(cert.CLAIMS)
    every = [cert.chosen([job]) for job in sorted({shard.job for shard in cert.SHARDS})]
    assert sorted(shard.id for shards, _ in every for shard in shards) == sorted(shard.id for shard in cert.SHARDS)
    assert sorted(claim.id for _, claims in every for claim in claims) == sorted(claim.id for claim in cert.CLAIMS)
    with pytest.raises(ValueError, match="no shard runs engine; the jobs are advice, "):
        cert.chosen(["engine", "small-cover"])


def test_a_check_of_some_jobs_sends_only_their_shards_and_writes_no_certificate(
    command: ModuleType, tmp_path: Path
) -> None:
    """``--jobs`` names each chosen shard to the pool by its test's id, reads only those shards' counts back, judges
    the claims they count, and leaves the certificate alone: it holds every claim counted on one tree."""
    shards, claims = cert.chosen(_JOBS)
    answers: dict[str, list[str]] = {}
    for name, (_, shard_ids) in command.wanted("k", shards).items():
        answers[name.split("_", 2)[2]] = [command.item_id(shard_id) for shard_id in shard_ids]
    testament, key_file = _stub(tmp_path, metrics=answers, items=len(shards))

    code, log, stops = _run(
        command,
        tmp_path,
        ["--jobs", ", ".join(_JOBS)],
        testament=testament,
        worker=_NEVER_HERE,
        key_file=key_file,
        pool_options={"every_s": 0.2},
    )

    sent = json.loads((tmp_path / "seen.json").read_text())["args"]
    assert sent[sent.index("--") + 1 :] == [*(command.item_id(shard.id) for shard in shards), "-q"]
    assert command.SHARD_FILE not in sent
    assert not (tmp_path / "certificate.json").exists()
    assert f"{len(shards)} shards of {len(claims)} claims" in log
    assert f"{len(claims)} of the certificate's {len(cert.CLAIMS)}; it writes no certificate" in log
    judged = re.findall(r"(?:holds|FAILS)  (\S+): \d+/\d+ ", log)
    assert judged == [claim.id for claim in claims]
    assert f"no certificate written, checked {', '.join(_JOBS)}" in log
    assert code == (1 if "FAILS  " in log else 0) and not stops, log


def test_a_check_of_some_jobs_run_here_runs_only_their_shards(command: ModuleType, tmp_path: Path) -> None:
    shards, claims = cert.chosen(["small-cover"])
    ran = tmp_path / "ran.txt"
    counts = json.dumps(dict.fromkeys(cert.FIELDS, 1))
    worker = (
        sys.executable,
        "-c",
        f"import sys; open({str(ran)!r}, 'a').write(sys.argv[1] + '\\n'); print({counts!r})",
    )
    testament, key_file = _stub(tmp_path)

    code, log, _ = _run(
        command,
        tmp_path,
        ["--local", "--workers", "2", "--jobs", "small-cover"],
        testament=testament,
        worker=worker,
        key_file=key_file,
    )

    assert sorted(ran.read_text().split()) == sorted(shard.id for shard in shards)
    assert not (tmp_path / "certificate.json").exists() and not (tmp_path / "runs.txt").exists()
    assert f"of {len(claims)} claims hold" in log and code in (0, 1), log


@pytest.mark.parametrize(("named", "said"), [("product", "no shard runs product"), (" , ", "no job is named")])
def test_a_job_no_shard_runs_or_none_at_all_is_refused_before_anything_runs(
    command: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], named: str, said: str
) -> None:
    testament, key_file = _stub(tmp_path)
    with pytest.raises(SystemExit) as refused:
        _run(command, tmp_path, ["--jobs", named], testament=testament, worker=_NEVER_HERE, key_file=key_file)
    assert refused.value.code == 2 and f"{said}; the jobs are " in capsys.readouterr().err
    assert not (tmp_path / "runs.txt").exists()
