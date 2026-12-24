"""``python -m threetears.evals``: the courier end to end in a subprocess, each command, and each refusal.

The subprocess test is the one that proves the command line is real: a fresh interpreter, the host
named by ``module:factory`` alone, a launch through the engine's own path, and the runs' summaries on
stdout. The rest drive :func:`~threetears.evals.quick.run_cli` in process, which is also how a product
mounts the commands under its own CLI.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.kernel import default_job_timeout
from threetears.evals.analysis import AnalysisContextBundle
from threetears.evals.analysis.report.aspect.method import NO_ANALYSIS
from threetears.evals.kernel import CandidateOutput
from threetears.evals.kernel.host import EvalHost
from threetears.evals.schema import EvalRun, EvalTestCase, JudgedArtifact
from threetears.evals.ops import report_read
from threetears.evals import Eval
from threetears.evals.quick import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_RUN_DID_NOT_COMPLETE,
    as_host,
    run_cli,
)
from threetears.evals.quick import cli as quick_cli
from threetears.evals.run import (
    KindWiring,
    LaunchableKind,
    LaunchHost,
    LaunchRequest,
    launch_run,
    start_run,
)
from packages.evals.tests.fixtures.toyhost.host import with_registry
from packages.evals.tests.fixtures.courierhost import (
    COURIER_KIND,
    COURIER_LAUNCH_SETTINGS,
    COURIER_MODELS,
    COURIER_SCOPE,
    COURIER_SUBJECT,
    COURIER_TEMPLATE_ID,
    courier_cases,
    courier_host,
    courier_launch_host,
    courier_template,
    run_courier_campaign,
)
from packages.evals.tests.test_package_matrix import REPO_ROOT
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.page_contract_support import what_runs

COURIER_FACTORY = "packages.evals.tests.fixtures.courierhost:courier_launch_host"


def _courier_run_args(*models: str) -> list[str]:
    args = ["run", "--scope", COURIER_SCOPE, "--template", COURIER_TEMPLATE_ID, "--subject", COURIER_SUBJECT.subject_id]
    for model in models:
        args += ["--model", model]
    return args


def test_the_cli_runs_the_courier_end_to_end_from_a_subprocess() -> None:
    """Both planner arms launch, finish and are summarised, from nothing but the command line."""
    completed = subprocess.run(
        [sys.executable, "-m", "threetears.evals", *_courier_run_args(*COURIER_MODELS), "--k", "2", "--host"]
        + [COURIER_FACTORY],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    out = completed.stdout
    for model in COURIER_MODELS:
        assert f"completed: {model} over 3 case(s) x k=2" in out
    assert out.count("6 result(s): 6 scored\n") == 2, "no failure, no exclusion and no judge: no zero counts"
    # The pro planner is never late; the lite one misses stops behind the two closed roads.
    assert "on_time_rate: mean 1 (n=6" in out
    assert "on_time_rate: mean 0.6389 (n=6" in out


def test_ls_lists_the_scopes_templates_runs_and_campaigns(capsys: pytest.CaptureFixture[str]) -> None:
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    assert run_cli(["ls", "--scope", COURIER_SCOPE], host_factory=lambda: host) == 0
    out = capsys.readouterr().out
    assert "templates (1)" in out and COURIER_TEMPLATE_ID in out
    assert "runs (2)" in out and out.count("  completed  planner-") == 2
    assert "campaigns (1)" in out and f"{campaign.id}  planner model bake-off  2 run(s)" in out


def test_ls_over_an_empty_store_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(["ls", "--scope", "empty"], host_factory=lambda: _eval_host()) == 0
    assert capsys.readouterr().out.splitlines() == ["templates (0)", "runs (0)", "campaigns (0)"]


def test_bundle_prints_the_campaigns_bundle_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    """The bundle inspection ``report`` used to print, under its own name."""
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    assert run_cli(["bundle", campaign.id, "--scope", COURIER_SCOPE], host_factory=lambda: host) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["campaign_id"] == report["bundle"]["campaign_id"] == campaign.id
    assert sorted(report["bundle"]["run_ids"]) == sorted(campaign.run_ids)


def test_report_of_a_campaign_with_no_analysis_is_the_code_only_report(capsys: pytest.CaptureFixture[str]) -> None:
    """No analysis, no keyless analyst: the report is the campaign's page over the evidence as code computed it, saying
    what it is and leading on code's reading, with the aspect's page in its fold."""
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    assert run_cli(["report", campaign.id, "--scope", COURIER_SCOPE], host_factory=lambda: host) == 0
    out = capsys.readouterr().out
    title = out.splitlines()[0]
    # The page is headed by the campaign's name, what it compares the line under what the page is.
    assert title == f"# {campaign.name}"
    lines = out.splitlines()
    assert lines[1:3] == ["Exploratory comparison.", ""] and "planner-lite" in lines[3] and " vs " in lines[3]
    # The courier's planners are graded by numbers alone, so nothing can fail a trial and the page leads on the aspect's
    # own line, never on a pass rate that would count every trial passed.
    assert lines[4:6] == [
        "",
        "**Exploratory: planner-pro and planner-lite ran 3 cases each; no grader here says pass or fail; too few cases to "
        "call a difference.**",
    ]
    assert f"| Analysis | {NO_ANALYSIS} |" in out and out.count(NO_ANALYSIS) == 1
    # The aspect's page in its fold, its methods headed as the aspect's: a campaign graded by numbers alone reads no
    # pass-rate pair, so the campaign has no comparison of its own to give methods for.
    assert "**Scoreboard**" in out and "## Cases" in out and "### Aspect methods" in out


def test_report_is_the_report_read_actions_report(capsys: pytest.CaptureFixture[str]) -> None:
    """One resolver, both callers: the command line prints exactly the body the action returns."""
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    for form in ("markdown", "html", "json"):
        assert (
            run_cli(["report", campaign.id, "--scope", COURIER_SCOPE, "--format", form], host_factory=lambda: host) == 0
        )
        body = report_read(host, campaign.id, COURIER_SCOPE, format=form).body
        printed = body + "\n" if form == "json" else body
        assert _without_assembly_time(capsys.readouterr().out) == _without_assembly_time(printed)


def _without_assembly_time(text: str) -> str:
    """A code-only report states when it was assembled; two reads a moment apart differ there and only there."""
    return re.sub(r"\d{4}-\d{2}-\d{2}T[0-9:.+]+(Z|[+-]\d{2}:\d{2})?", "<at>", text)


def test_report_as_json_names_the_bundle_the_report_was_computed_from(capsys: pytest.CaptureFixture[str]) -> None:
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    args = ["report", campaign.id, "--scope", COURIER_SCOPE, "--format", "json"]
    assert run_cli(args, host_factory=lambda: host) == 0
    document = json.loads(capsys.readouterr().out)

    assert (document["kind"], document["campaign_id"]) == ("campaign", campaign.id)
    (aspect,) = document["aspects"]
    assert run_cli(["report", campaign.id, "--scope", COURIER_SCOPE], host_factory=lambda: host) == 0
    assert aspect["bundle_fingerprint"] in capsys.readouterr().out, "the page names the bundle it was computed from"


def test_report_writes_the_page_its_markdown_and_its_bundle_to_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    out = tmp_path / "report"
    args = ["report", campaign.id, "--scope", COURIER_SCOPE, "--out", str(out)]
    assert run_cli(args, host_factory=lambda: host) == 0

    page = (out / "report.html").read_text(encoding="utf-8")
    assert page.startswith("<!doctype html>") and 'data-basis="code_only"' in page and what_runs(page) == []
    first_line = (out / "report.md").read_text(encoding="utf-8").splitlines()[0]
    assert first_line == f"# {campaign.name}"
    (bundle,) = out.glob("bundle-*.json")
    assert AnalysisContextBundle.from_json(bundle.read_text(encoding="utf-8")).campaign_id == campaign.id
    assert json.loads((out / "campaign.json").read_text(encoding="utf-8"))["campaign_id"] == campaign.id
    assert capsys.readouterr().out == (
        f"wrote the code-only report of campaign {campaign.id} to {out}: report.html, report.md, campaign.json, "
        f"{bundle.name}\n"
    )


def test_report_refuses_an_out_it_cannot_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    host = courier_host()
    campaign = asyncio.run(run_courier_campaign(host))
    blocked = tmp_path / "a-file"
    blocked.write_text("not a directory", encoding="utf-8")
    args = ["report", campaign.id, "--scope", COURIER_SCOPE, "--out", str(blocked / "report")]
    assert run_cli(args, host_factory=lambda: host) == 2
    assert f"--out {blocked / 'report'}: cannot write the report there" in capsys.readouterr().err


def test_report_refuses_a_format_it_does_not_serialize() -> None:
    with pytest.raises(SystemExit) as exited:
        run_cli(["report", "c", "--scope", COURIER_SCOPE, "--format", "pdf"], host_factory=courier_host)
    assert exited.value.code == 2


def test_a_mounted_cli_takes_no_host_option(capsys: pytest.CaptureFixture[str]) -> None:
    """A product mounting the commands names the host itself, so its users cannot name another."""
    with pytest.raises(SystemExit) as exited:
        run_cli(["ls", "--scope", "s", "--host", COURIER_FACTORY], host_factory=courier_launch_host, prog="app evals")
    assert exited.value.code == 2
    assert "unrecognized arguments: --host" in capsys.readouterr().err


def test_run_exits_one_when_a_run_does_not_complete(capsys: pytest.CaptureFixture[str]) -> None:
    """A launch whose kind breaks every cell ends its run ``failed``, and the command says so by its code."""
    eval_host = courier_host()
    world = eval_host.profile.world
    assert world is not None
    eval_host.storage.save_template(courier_template())

    class _Broken:
        judged_artifact = JudgedArtifact.UNJUDGED
        max_concurrent_cells: int | None = 1

        async def prepare(self, **_: Any) -> None:
            raise RuntimeError("the planner would not start")

        async def invoke(self, instance: None, test_case: EvalTestCase, sink: Any) -> CandidateOutput:
            raise AssertionError("never prepared")

    async def launch(request: LaunchRequest) -> EvalRun:
        cases = courier_cases()
        for case in cases:
            off_loop(eval_host.storage.save_test_case, case)
        wiring = KindWiring(
            kind_factory=lambda _cell: _Broken(),
            subject=COURIER_SUBJECT,
            test_cases=cases,
            payload={"courier": {"search_depth": 3, "traffic_feed": "feed-v2"}},
        )
        return await launch_run(launch_host, request, wiring)

    launch_host = LaunchHost(
        eval_host=with_registry(
            eval_host, {COURIER_KIND: LaunchableKind(launch=launch, resolve_subject=lambda _subject, _scope: None)}
        ),
        settings=lambda: COURIER_LAUNCH_SETTINGS,
        job_timeout_factory=default_job_timeout,
        world_placements=lambda _run: world.place(seeded=(), carriers=()),
    )
    assert run_cli(_courier_run_args("planner-lite"), host_factory=lambda: launch_host) == 1
    assert "failed: planner-lite" in capsys.readouterr().out


@pytest.mark.parametrize(("given", "launched"), [(["--max-cost-usd", "0.5"], 0.5), ([], None)])
def test_run_hands_the_launch_the_max_cost_it_is_given(
    given: list[str], launched: float | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--max-cost-usd`` reaches the launch as ``run_launch``'s ``max_cost_usd`` does; omitted, the host's applies."""
    seen: list[float | None] = []

    async def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["max_cost_usd"])
        return await start_run(*args, **kwargs)

    monkeypatch.setattr(quick_cli, "start_run", recording)

    assert run_cli([*_courier_run_args("planner-lite"), *given], host_factory=courier_launch_host) == 0
    assert seen == [launched]


@pytest.mark.parametrize(
    ("given", "launched"),
    [
        (["--judge-model", "judge-a", "--simulator-model", "voice-a"], ("judge-a", "voice-a")),
        ([], (None, None)),
    ],
)
def test_run_hands_the_launch_the_judge_and_simulator_it_is_given(
    given: list[str],
    launched: tuple[str | None, str | None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--judge-model`` and ``--simulator-model`` reach the launch as ``run_launch``'s pins do; omitted, the kind's
    own defaults apply — so a kind that names no simulator can still be launched from the command line."""
    seen: list[tuple[str | None, str | None]] = []

    async def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append((kwargs["judge_model"], kwargs["simulator_model"]))
        return await start_run(*args, **{**kwargs, "judge_model": None, "simulator_model": None})

    monkeypatch.setattr(quick_cli, "start_run", recording)

    assert run_cli([*_courier_run_args("planner-lite"), *given], host_factory=courier_launch_host) == 0
    assert seen == [launched]


def test_run_relays_the_launchers_refusal_of_a_cap_that_is_not_positive(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli([*_courier_run_args("planner-lite"), "--max-cost-usd", "0"], host_factory=courier_launch_host) == 2
    assert "max_cost_usd" in capsys.readouterr().err


def test_run_relays_the_launchers_refusal_of_a_cap_above_the_hosts(capsys: pytest.CaptureFixture[str]) -> None:
    """``--max-cost-usd`` may only lower the host's ceiling: one above it is refused before anything launches."""
    assert COURIER_LAUNCH_SETTINGS.max_cost_usd < 7.5, "the fixture's ceiling sits below the cap the test names"
    assert run_cli([*_courier_run_args("planner-lite"), "--max-cost-usd", "7.5"], host_factory=courier_launch_host) == 2
    assert "max_cost_usd=7.5 is above the host's ceiling" in capsys.readouterr().err


# --- an unanticipated error: its own exit code, never "a run did not complete" -----------------------


def _factory_that_raises() -> Any:
    raise ValueError("the host's config file is missing")


def _launch_host_whose_launcher_raises() -> LaunchHost:
    eval_host = courier_host()
    world = eval_host.profile.world
    assert world is not None
    eval_host.storage.save_template(courier_template())

    async def launch(request: LaunchRequest) -> EvalRun:
        raise ValueError("the launcher tripped over its own config")

    return LaunchHost(
        eval_host=with_registry(
            eval_host, {COURIER_KIND: LaunchableKind(launch=launch, resolve_subject=lambda _subject, _scope: None)}
        ),
        settings=lambda: COURIER_LAUNCH_SETTINGS,
        job_timeout_factory=default_job_timeout,
        world_placements=lambda _run: world.place(seeded=(), carriers=()),
    )


@pytest.mark.parametrize(
    ("argv", "factory", "said"),
    [
        (["ls", "--scope", COURIER_SCOPE], _factory_that_raises, "the host's config file is missing"),
        (_courier_run_args("planner-lite"), _factory_that_raises, "the host's config file is missing"),
        (
            _courier_run_args("planner-lite"),
            _launch_host_whose_launcher_raises,
            "the launcher tripped over its own config",
        ),
    ],
    ids=["a factory raising, for ls", "a factory raising, for run", "a launcher raising"],
)
def test_an_unanticipated_error_exits_three_with_its_traceback(
    argv: list[str], factory: Any, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Not 1: a script branching on the code must not read a broken host as runs that finished and did not complete."""
    assert run_cli(argv, host_factory=factory) == EXIT_FAILED == 3
    err = capsys.readouterr().err
    assert "failed on an unanticipated error" in err
    assert "Traceback (most recent call last)" in err and f"ValueError: {said}" in err


def test_the_exit_codes_are_four_distinct_values() -> None:
    assert len({EXIT_OK, EXIT_RUN_DID_NOT_COMPLETE, EXIT_REFUSED, EXIT_FAILED}) == 4


def _graded(case: Mapping[str, Any], answer: Any) -> float:
    return 1.0


async def _unused(case: Mapping[str, Any]) -> float:
    return 1.0


def _eval() -> Eval:
    """One case, run by :func:`_unused` and graded by :func:`_graded`."""
    return Eval([{"q": "a"}], _unused, [_graded])


def _eval_host() -> EvalHost:
    """The host :func:`_eval` runs in, in memory."""
    return as_host([_eval()], store=":memory:")


# --- refusals: each prints its reason to stderr and exits 2 ----------------------------------------


@pytest.mark.parametrize(
    ("spec", "said"),
    [
        ("packages.evals.tests.fixtures.courierhost", "--host takes module:factory"),
        (":courier_launch_host", "--host takes module:factory"),
        ("no.such.module:factory", "cannot import 'no.such.module'"),
        ("packages.evals.tests.fixtures.courierhost:no_such_factory", "has no attribute 'no_such_factory'"),
        ("packages.evals.tests.fixtures.courierhost:COURIER_SCOPE", "is a str, not a callable"),
        ("packages.evals.tests.fixtures.courierhost:courier_cases", "returned a list, not an EvalHost"),
    ],
    ids=["no colon", "no module", "unimportable", "no attribute", "not callable", "not a host"],
)
def test_a_host_spec_that_names_no_host_is_refused(spec: str, said: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(["ls", "--scope", COURIER_SCOPE, "--host", spec]) == 2
    assert said in capsys.readouterr().err


def test_run_refuses_a_host_that_cannot_launch(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(_courier_run_args("planner-lite"), host_factory=courier_host) == 2
    assert "must return a LaunchHost" in capsys.readouterr().err


def test_run_refuses_a_template_the_scope_does_not_hold(capsys: pytest.CaptureFixture[str]) -> None:
    args = [
        "run",
        *("--scope", COURIER_SCOPE, "--template", "nope", "--subject", COURIER_SUBJECT.subject_id),
        *("--model", "planner-lite"),
    ]
    assert run_cli(args, host_factory=courier_launch_host) == 2
    assert "nope" in capsys.readouterr().err


def test_run_refuses_a_subject_the_host_does_not_hold_with_the_hosts_remedy(capsys: pytest.CaptureFixture[str]) -> None:
    args = [
        "run",
        "--scope",
        COURIER_SCOPE,
        "--template",
        COURIER_TEMPLATE_ID,
        "--subject",
        "x",
        "--model",
        "planner-lite",
    ]
    assert run_cli(args, host_factory=courier_launch_host) == 2
    assert f"subject 'x' not found; the courier host holds one subject, {COURIER_SUBJECT.subject_id}" in (
        capsys.readouterr().err
    )


def test_run_relays_the_launchers_own_refusal(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(_courier_run_args("planner-max"), host_factory=courier_launch_host, prog="app evals") == 2
    err = capsys.readouterr().err
    assert err.startswith("app evals run: ") and "'planner-max' is none of them" in err


@pytest.mark.parametrize("command", ["report", "bundle"])
def test_report_and_bundle_refuse_a_campaign_the_scope_does_not_hold(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli([command, "nope", "--scope", COURIER_SCOPE], host_factory=courier_host) == 2
    assert "nope" in capsys.readouterr().err


async def test_an_eval_host_is_one_the_cli_can_read(capsys: pytest.CaptureFixture[str]) -> None:
    """An eval run in a host the caller keeps leaves runs ``ls`` lists, so the two batteries meet."""
    host = _eval_host()
    summary = (await _eval().run(host=host, scope="batteries")).summary
    capsys.readouterr()
    assert off_loop(run_cli, ["ls", "--scope", "batteries"], host_factory=lambda: host) == 0
    out = capsys.readouterr().out
    assert f"  {summary.run_id}  completed  _unused  template {summary.template_id}" in out


async def test_judge_temperature_on_a_host_with_no_clients_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    """A host that supplies no completion clients cannot run a comparison that calls a model: that is a refusal
    naming the remedy (exit 2), never an unanticipated error with a traceback (exit 3)."""
    host = _eval_host()
    summary = (await _eval().run(host=host, scope="no-clients")).summary
    capsys.readouterr()
    given = ["judge-temperature", summary.run_id, "--scope", "no-clients", "--no-cap", "--estimate"]
    assert off_loop(run_cli, given, host_factory=lambda: host) == EXIT_REFUSED
    said = capsys.readouterr().err
    assert "supplies no completion clients" in said
    assert "build the host with clients=" in said
    assert "Traceback" not in said


@pytest.mark.parametrize(
    ("given", "said"),
    [
        (["--n-variations", "2"], "cannot honour n_variations=2"),
        (["--variation-model", "writer-a"], "variation_model='writer-a' names the model that writes generated cases"),
    ],
    ids=["n-variations", "variation-model"],
)
def test_run_hands_the_launch_both_generation_arguments(
    given: list[str], said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The courier kind declines generation, so the launch refusing them is the proof they reached it."""
    assert run_cli([*_courier_run_args("planner-lite"), *given], host_factory=courier_launch_host) == 2
    assert said in capsys.readouterr().err


def test_the_help_breaks_no_outcome_or_option_at_its_hyphens(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``strong-evidence-`` / ``worse`` over two lines is refused by the option it was copied from the help of."""
    for columns in range(60, 110):
        monkeypatch.setenv("COLUMNS", str(columns))
        with pytest.raises(SystemExit):
            run_cli(["gate", "--help"], host_factory=lambda: None)  # type: ignore[arg-type,return-value]
        lines = capsys.readouterr().out.splitlines()
        assert not [line for line in lines if re.search(r"\w-$", line)], columns
        words = " ".join(lines).split()
        assert "regressed,strong-evidence-worse,breached,undecided-guardrail)" in words, columns
