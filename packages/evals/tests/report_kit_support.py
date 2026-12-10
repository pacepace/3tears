"""The eval report kit as the tests reach it: where its documentation copy lives, how its scripts run, whether
headless Chromium can launch for its render checks, what a page looks like once Chromium has drawn it, and a report
page holding the blocks a test hands it.

The kit's scripts run under the test's own interpreter in isolated mode (``-I``), so nothing in the working
directory shadows a module they import. The render check drives headless Chromium through playwright, which not
every machine has; a test that needs it carries the ``browser`` marker and skips with the launch error, so a skip
there names a missing browser. A run that must have Chromium sets ``THREETEARS_REQUIRE_CHROMIUM=1`` (the testament
pool's manifest does, since its image holds the browser), and there a launch that fails fails the test instead.

No render reaches the network. The kit's reference memos link IBM Plex from Google Fonts (the package's own pages link
nothing); every render here answers those requests from :data:`PLEX_FONTS`, a copy of the same faces from IBM's own
release under the SIL Open Font License, through ``check.py --fonts``, and fails any other request off the page.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.analysis import report_html
from threetears.evals.analysis.report import Report, ReportBlock
from packages.evals.tests.fixtures.toyhost.campaign import toyhost_bundle

__all__ = [
    "KIT",
    "MARKED_CHARTS",
    "Marked",
    "PLEX_FONTS",
    "bounded_run",
    "chromium_unavailable",
    "render_checked",
    "rendered",
    "report_of",
    "report_page",
    "run_script",
]

#: The kit's documentation copy: its stylesheet and script, the reference memos and the scripts that build and check.
KIT = Path(__file__).resolve().parents[3] / "docs" / "eval-report-kit"

#: The IBM Plex faces the reference memos link from Google Fonts, as ``check.py --fonts`` reads them: ``fonts.css``
#: declares each face as Google does, from IBM's own woff2 beside it (``LICENSE.txt``: SIL OFL 1.1).
PLEX_FONTS = Path(__file__).resolve().parent / "fixtures" / "plex_fonts"

#: The environment variable that makes a run require headless Chromium: set to ``1``, a launch that fails fails the
#: test that asked for the browser rather than skipping it.
REQUIRE_CHROMIUM = "THREETEARS_REQUIRE_CHROMIUM"


def run_script(script: str, *args: Path) -> subprocess.CompletedProcess[str]:
    """One of the kit's scripts, run on ``args``."""
    return subprocess.run(
        [sys.executable, "-I", str(KIT / "scripts" / script), *(str(a) for a in args)],
        capture_output=True,
        text=True,
        check=False,
    )


def chromium_unavailable() -> str | None:
    """Why headless Chromium cannot launch here, or ``None`` when it can.

    A launch that worked is remembered for the process. One that failed is tried once more before it counts, and a
    failure is never remembered, so the next test asks again: one slow launch on a busy machine fails no other test.
    Where :data:`REQUIRE_CHROMIUM` is ``1`` a launch that failed twice fails the calling test with its reason instead of
    returning it, so a machine without the browser never reads as a skip.
    """
    if _launched:
        return None
    reason = _launch_failure()
    if reason is not None:
        reason = _launch_failure()
    if reason is None:
        _launched.add(True)
        return None
    if os.environ.get(REQUIRE_CHROMIUM) == "1":
        pytest.fail(
            f"headless Chromium cannot launch, and {REQUIRE_CHROMIUM}=1 requires it here: {reason}", pytrace=False
        )
    return reason


#: Holds ``True`` once headless Chromium has launched in this process.
_launched: set[bool] = set()


def _launch_failure() -> str | None:
    probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "from playwright.sync_api import sync_playwright\n"
            "with sync_playwright() as p:\n"
            "    p.chromium.launch(args=['--disable-dev-shm-usage']).close()\n",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        return None
    # playwright boxes its install advice after the error itself; the error line names the cause
    errors = [line.strip() for line in probe.stderr.splitlines() if "Error" in line]
    return errors[-1] if errors else f"exit code {probe.returncode}: {probe.stderr.strip()[-300:]}"


#: The most one probe render (:func:`rendered`: one page at one width) may take. A whole test of five such renders
#: passed in at most 47 s on the pool in the 30 days to 2026-12-10, loaded runners included, so a render still running
#: at this bound is a browser that stopped, not a slow one; and Chromium's own 30 s navigation timeout reports first.
RENDER_TIMEOUT_S = 90

#: The most one ``check.py`` run (:func:`render_checked`: eight renders and their screenshots) may take. A test of two
#: such runs passed in at most 154 s on the pool in the 30 days to 2026-12-10 (brooks-nas, loaded): about 77 s a run,
#: and this is over twice that.
CHECK_TIMEOUT_S = 200

#: The most of a failed render's stdout, and of its stderr, a failure message carries: their ends, where the failure is.
TAIL_CHARS = 6000

#: The most of Chromium's own lines (its crash events, the browser process's output) a failure message carries.
BROWSER_LINES = 40

#: How the probe runner starts each step's line on its stderr, with the seconds since it began.
_STEP = "step "


def _tail(text: str) -> str:
    return text if len(text) <= TAIL_CHARS else f"[{len(text) - TAIL_CHARS} characters before]\n{text[-TAIL_CHARS:]}"


def _text(output: str | bytes | None) -> str:
    return output.decode(errors="replace") if isinstance(output, bytes) else output or ""


def _browser_lines(stderr: str) -> list[str]:
    """Chromium's own lines in a render's stderr: the crash and disconnect events the runners write (``chromium:``),
    and the browser process's output and exit, which playwright writes under ``DEBUG=pw:browser``."""
    lines = [line for line in stderr.splitlines() if line.startswith("chromium:") or "pw:browser" in line]
    return lines[-BROWSER_LINES:]


def _last_step(stdout: str, stderr: str) -> str:
    """The last step a render reported: the probe runner's last step line, else the last line ``check.py`` printed (one
    a render), else none."""
    steps = [line[len(_STEP) :] for line in stderr.splitlines() if line.startswith(_STEP)]
    printed = [line.strip() for line in stdout.splitlines() if line.strip()]
    return steps[-1] if steps else f"after {printed[-1]!r}" if printed else "none reported"


def _failure(what: str, said: str, stdout: str, stderr: str) -> str:
    browser = _browser_lines(stderr)
    return "\n".join(
        [
            f"{what} {said}; last step: {_last_step(stdout, stderr)}",
            f"--- Chromium's own lines ({len(browser)}, the last {BROWSER_LINES} at most) ---",
            *browser,
            "--- stdout ---",
            _tail(stdout),
            "--- stderr ---",
            _tail(stderr),
        ]
    )


def bounded_run(
    args: Sequence[str], *, what: str, timeout: float, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """``args`` run to its end in a process group of its own, playwright writing the browser's own output to its
    stderr (``DEBUG=pw:browser``): the run, whatever its exit code.

    Past ``timeout`` seconds the whole group is killed (the process, playwright's driver and whatever else it started
    there) and the run fails naming what it was, the seconds it ran, the last step it reported, Chromium's own lines
    and the ends of its output. Unbounded, a browser that stopped answering on a loaded Apple-silicon runner hung its
    test until the run's own limit killed it (300 or 600 s), with no word of where. A run a signal ended fails the same
    way.

    :param args: the command
    :ptype args: Sequence[str]
    :param what: what the run is, for the failure message
    :ptype what: str
    :param timeout: the most seconds it may take
    :ptype timeout: float
    :param stdin: the text written to its stdin; None for none
    :ptype stdin: str | None
    :return: the run
    :rtype: subprocess.CompletedProcess[str]
    :raises AssertionError: when it ran past ``timeout``, or a signal ended it
    """
    env = dict(os.environ)
    env["DEBUG"] = ",".join(filter(None, (env.get("DEBUG"), "pw:browser")))
    started = time.monotonic()
    with subprocess.Popen(
        list(args),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired as still:
                # something outside the group still holds the pipes: what was read before it is all there is
                stdout, stderr = _text(still.output), _text(still.stderr)
            said = f"gave no answer in {time.monotonic() - started:.0f} s (bound {timeout:.0f} s) and was killed"
            raise AssertionError(_failure(what, said, stdout, stderr)) from None
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
    if process.returncode < 0:
        said = f"was ended by signal {-process.returncode} after {time.monotonic() - started:.0f} s"
        raise AssertionError(_failure(what, said, stdout, stderr))
    return subprocess.CompletedProcess(list(args), process.returncode, stdout, stderr)


def render_checked(page: Path, shots: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """``scripts/check.py`` run on ``page``, its screenshots in ``shots`` and its fonts from :data:`PLEX_FONTS`: the run,
    and its line for each of the eight renders (1200, 1104, 688 and 390 px, light and dark).

    The run's own verdict (exit 1 for a page that fails a check) is the caller's to read. A run that raised instead
    (Chromium closed under it, a navigation that timed out) fails here with Chromium's own lines, and one past
    :data:`CHECK_TIMEOUT_S` in :func:`bounded_run`. The run's stderr, which holds the browser's own output, is
    returned as its end only (:data:`TAIL_CHARS`).
    """
    what = f"check.py on {page.name}"
    script = KIT / "scripts" / "check.py"
    checked = bounded_run(
        [sys.executable, "-I", "-u", str(script), str(page), "--out", str(shots), "--fonts", str(PLEX_FONTS)],
        what=what,
        timeout=CHECK_TIMEOUT_S,
    )
    if "Traceback (most recent call last)" in checked.stderr:
        raise AssertionError(_failure(what, f"raised (exit code {checked.returncode})", checked.stdout, checked.stderr))
    runs = [line for line in checked.stdout.splitlines() if "px" in line and "scrollWidth=" in line]
    return subprocess.CompletedProcess(checked.args, checked.returncode, checked.stdout, _tail(checked.stderr)), runs


#: Loads a page in headless Chromium at a width (1200 px unless given), its fonts answered as ``check.py --fonts``
#: answers them, waits as ``check.py`` does for its fonts to load and its script to draw, runs a probe (a JavaScript
#: function's source, from stdin) and prints its result with every console error and page error.
_PROBE_RUNNER = """
import asyncio, json, pathlib, re, sys, time
page_path, width, fonts, scripts = pathlib.Path(sys.argv[1]), int(sys.argv[2]), pathlib.Path(sys.argv[3]), sys.argv[4]
sys.dont_write_bytecode = True  # importing check.py leaves no __pycache__ in the kit
sys.path.insert(0, scripts)
from check import offline, settle
from playwright.async_api import async_playwright

began = time.monotonic()

def step(name):
    print(f"step {name} at {time.monotonic() - began:.1f} s", file=sys.stderr, flush=True)

def said(event):
    print(f"chromium: {event} at {time.monotonic() - began:.1f} s", file=sys.stderr, flush=True)

async def main(probe):
    errors = []
    step("start playwright")
    async with async_playwright() as p:
        step("launch")
        browser = await p.chromium.launch(args=["--disable-dev-shm-usage"])
        browser.on("disconnected", lambda b: said("the browser disconnected"))
        step("new page")
        page = await browser.new_page(viewport={"width": width, "height": 900})
        page.on("crash", lambda pg: said("the page crashed"))
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        blocked = []
        await page.route(re.compile(r"^https?://"), offline(fonts, blocked))
        step("goto")
        await page.goto(page_path.resolve().as_uri())
        step("settle")
        errors += await settle(page)
        step("probe")
        result = await page.evaluate(probe)
        errors += [f"blocked: {url}" for url in blocked]
        step("close")
        await browser.close()
    step("done")
    return {"result": result, "errors": errors}

print(json.dumps(asyncio.run(main(sys.stdin.read()))))
"""


def rendered(page: Path, probe: str, *, width: int = 1200) -> tuple[Any, list[str]]:
    """``page`` as headless Chromium draws it at ``width`` px: what the JavaScript function ``probe`` returns once the
    page's script has run, and every console error and page error it logged."""
    what = f"the render of {page.name} at {width} px"
    run = bounded_run(
        [sys.executable, "-I", "-c", _PROBE_RUNNER, str(page), str(width), str(PLEX_FONTS), str(KIT / "scripts")],
        what=what,
        timeout=RENDER_TIMEOUT_S,
        stdin=probe,
    )
    if run.returncode != 0:
        raise AssertionError(_failure(what, f"failed (exit code {run.returncode})", run.stdout, run.stderr))
    out = json.loads(run.stdout)
    return out["result"], out["errors"]


def report_of(blocks: Sequence[ReportBlock] | Sequence[dict[str, Any]]) -> Report:
    """A report holding ``blocks``, over the toy host's bundle."""
    fields: dict[str, Any] = {
        "title": "Charts",
        "source": {
            "campaign_id": "c",
            "scope_id": "s",
            "behavior": "b",
            "generated_at": "2026-10-05T00:00:00+00:00",
            "bundle_fingerprint": "f",
        },
        "blocks": list(blocks),
        "bundle": toyhost_bundle(),
    }
    return Report.model_validate(fields)


def report_page(blocks: Sequence[ReportBlock] | Sequence[dict[str, Any]]) -> str:
    """The page of a report holding ``blocks`` (:func:`report_of`)."""
    return report_html(report_of(blocks))


@dataclass(frozen=True)
class Marked:
    """A chart whose every drawn value carries a marker text of its own, beside where each marker must be drawn.

    :ivar kind: The chart's kind.
    :ivar data: Its ``data-chart`` JSON.
    :ivar tips: Each mark's tooltip, as its lines, in drawn order: a value's, then its interval's ends, each in its
        place, so a low end's text drawn as the high end's reads as another tooltip.
    :ivar texts: Each marker drawn as text of its own (a note, an end label, a tile), in drawn order.
    """

    kind: str
    data: dict[str, Any]
    tips: tuple[tuple[str, ...], ...]
    texts: tuple[str, ...] = ()


#: One marked chart per kind the static page draws (and the kit draws), every value's text a marker no format spells:
#: ``test_report_kit_contract`` holds the kinds here to the static page's own registry of drawers
#: (:data:`~threetears.evals.analysis.report.chart_svg.DRAWERS`), whatever kinds the fixtures' pages draw.
MARKED_CHARTS: dict[str, Marked] = {
    "bars": Marked(
        "bars",
        {
            "rows": [
                {"label": "a", "value": 2, "lo": 1, "hi": 3, "value_text": "BV", "lo_text": "BL", "hi_text": "BH"},
                {"label": "b", "value": 1, "lo": 0.5, "value_text": "OV", "lo_text": "OL"},
            ],
            "domain": [0, 4],
            "fmt": "num",
            "level": "95%",
        },
        (("a", "BV (BL to BH)"), ("b", "OV (from OL up, no upper bound)")),
        ("BV", "OV"),
    ),
    "bars as dots": Marked(
        "bars",
        {
            "rows": [
                {"label": "a", "value": 2, "lo": 1, "hi": 3, "value_text": "DV", "lo_text": "DL", "hi_text": "DH"}
            ],
            "domain": [0, 4],
            "fmt": "num",
            "level": "95%",
            "dots": True,
        },
        (("a", "DV (DL to DH)"),),
    ),
    "diverging_bars": Marked(
        "diverging_bars",
        {
            "rows": [
                {"label": "a", "value": -1, "lo": -2, "hi": 0.5, "value_text": "NV", "lo_text": "NL", "hi_text": "NH"},
                {"label": "b", "value": 1, "lo": 0.5, "hi": 2, "value_text": "PV", "lo_text": "PL", "hi_text": "PH"},
            ],
            "domain": [-3, 3],
            "fmt": "num",
            "level": "95%",
        },
        (("a", "NV (NL to NH)"), ("b", "PV (PL to PH)")),
        ("NV", "PV"),
    ),
    "forest": Marked(
        "forest",
        {
            "rows": [
                {"label": "a", "value": -1, "lo": -2, "hi": 0.5, "value_text": "FV", "lo_text": "FL", "hi_text": "FH"}
            ],
            "domain": [-3, 3],
            "fmt": "num",
            "level": "95%",
        },
        (("a", "FV (FL to FH)"),),
        ("FV",),
    ),
    "lines": Marked(
        "lines",
        {
            "categories": ["c1", "c2"],
            "series": [
                {
                    "name": "s",
                    "values": [1, 2],
                    "lo": [0.5, 1.5],
                    "hi": [1.5, 2.5],
                    "values_text": ["LV1", "LV2"],
                    "lo_text": ["LL1", "LL2"],
                    "hi_text": ["LH1", "LH2"],
                }
            ],
            "domain": [0, 3],
            "fmt": "num",
            "level": "95%",
        },
        (("s · c1", "LV1 (LL1 to LH1)"), ("s · c2", "LV2 (LL2 to LH2)")),
    ),
    "scatter_frontier": Marked(
        "scatter_frontier",
        {
            "points": [
                {"x": 1, "y": 2, "label": "p", "x_text": "SX1", "y_text": "SY1"},
                {"x": 2, "y": 1, "label": "q", "x_text": "SX2", "y_text": "SY2"},
            ],
            "x_domain": [0, 3],
            "y_domain": [0, 3],
            "x_fmt": "num",
            "y_fmt": "num",
        },
        (("p", "SX1 · SY1"), ("q", "SX2 · SY2")),
    ),
    "gate_scatter": Marked(
        "gate_scatter",
        {
            "points": [{"x": 1, "y": 2, "label": "p", "x_text": "GX", "y_text": "GY"}],
            "x_domain": [0, 3],
            "y_domain": [0, 3],
            "x_fmt": "num",
            "y_fmt": "num",
            "reference": {"value": 1, "kind": "floor"},
            "x_reference": {"value": 2, "kind": "budget"},
        },
        (("p", "GX · GY"),),
    ),
    "dot_interval": Marked(
        "dot_interval",
        {
            "rows": [
                {"label": "a", "value": 50, "lo": 40, "hi": 60, "value_text": "IV", "lo_text": "IL", "hi_text": "IH"}
            ],
            "domain": [0, 100],
            "fmt": "pct",
            "level": "95%",
        },
        (("a", "IV (IL to IH)"),),
    ),
    "range_bars": Marked(
        "range_bars",
        {
            "groups": [
                {"label": "g", "rows": [{"label": "a", "from": 1, "to": 2, "from_text": "RF", "to_text": "RT"}]}
            ],
            "domain": [0, 3],
            "fmt": "s",
        },
        (("a · g", "RF to RT"),),
    ),
    "heatmap": Marked(
        "heatmap",
        {
            "columns": [{"label": "c"}],
            "rows": [{"label": "r", "cells": [{"value": 50, "n": 3, "value_text": "HV"}]}],
            "domain": [0, 100],
            "fmt": "pct",
        },
        (("r · c", "HV · n = 3"),),
        ("HV",),
    ),
    "diff_heatmap": Marked(
        "diff_heatmap",
        {
            "columns": [{"label": "c"}],
            "rows": [{"label": "r", "cells": [{"value": 1, "detail": 2, "value_text": "XV", "detail_text": "XD"}]}],
            "fmt": "num",
            "detail_fmt": "num",
        },
        (("r · c", "XV"),),
        ("XV", "XD"),
    ),
    "confusion": Marked(
        "confusion",
        {"labels": ["x", "y"], "matrix": [[90, 10], [5, 95]], "matrix_text": [["CA", "CB"], ["CC", "CD"]]},
        (
            ("x → x", "CA of the row"),
            ("x → y", "CB of the row"),
            ("y → x", "CC of the row"),
            ("y → y", "CD of the row"),
        ),
        ("CA", "CB", "CC", "CD"),
    ),
}
