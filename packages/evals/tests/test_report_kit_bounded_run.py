"""A render's subprocess is bounded: past its time its whole process group is killed and the test fails saying where.

The render tests drive headless Chromium in a subprocess (``report_kit_support.rendered`` and ``render_checked``). On
loaded Apple-silicon runners the browser sometimes stopped answering, and its test hung until the run's own limit
killed it, 300 or 600 s later, with no word of where. These run plain Python commands in its place (no browser):
one that sleeps past its bound, holding the pipes through a process it started; one a signal ends; one that exits on
its own.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from packages.evals.tests.report_kit_support import BROWSER_LINES, TAIL_CHARS, bounded_run

#: A render that reports its steps, starts a process that holds its pipes (as playwright's driver and Chromium do),
#: writes that process's pid, then stops answering.
_HANGS = """
import subprocess, sys, time
print("step launch at 0.1 s", file=sys.stderr, flush=True)
held = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print("step goto at 0.2 s", file=sys.stderr, flush=True)
print(held.pid, flush=True)
time.sleep(120)
"""


def _gone(pid: int) -> bool:
    """The process is gone, or a zombie waiting to be reaped: it runs no more."""
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc to see the held process gone")
def test_a_render_past_its_bound_is_killed_with_what_it_started_and_fails_naming_its_last_step() -> None:
    started = time.monotonic()
    with pytest.raises(AssertionError) as failed:
        bounded_run([sys.executable, "-c", _HANGS], what="the render of page.html at 688 px", timeout=2)
    took = time.monotonic() - started
    said = str(failed.value)
    assert said.startswith("the render of page.html at 688 px gave no answer in "), said
    assert "(bound 2 s) and was killed" in said, said
    assert "last step: goto at 0.2 s" in said, said
    # the process it started held the pipes: killed with the group, or reading them would have waited 120 s for it
    assert took < 30, took
    held = int(said.split("--- stdout ---\n", 1)[1].split()[0])
    for _ in range(50):
        if _gone(held):
            break
        time.sleep(0.1)
    assert _gone(held), held


def test_a_render_a_signal_ends_fails_with_chromium_s_lines_and_the_end_of_its_output() -> None:
    ends = """
import os, signal, sys
print("step probe at 1.0 s", file=sys.stderr, flush=True)
for n in range(100):
    print(f"chromium: event {n}", file=sys.stderr, flush=True)
sys.stderr.write("x" * 50_000 + "the end of stderr\\n")
sys.stdout.write("y" * 50_000 + "the end of stdout\\n")
sys.stdout.flush(); sys.stderr.flush()
os.kill(os.getpid(), signal.SIGKILL)
"""
    with pytest.raises(AssertionError) as failed:
        bounded_run([sys.executable, "-c", ends], what="check.py on page.html", timeout=60)
    said = str(failed.value)
    assert said.startswith("check.py on page.html was ended by signal 9 after "), said
    assert "last step: probe at 1.0 s" in said
    browser = said.split("--- Chromium's own lines", 1)[1].split("--- stdout ---", 1)[0].splitlines()[1:]
    assert browser == [f"chromium: event {n}" for n in range(100 - BROWSER_LINES, 100)], browser
    assert "the end of stderr" in said and "the end of stdout" in said
    assert len(said) < 2 * TAIL_CHARS + 4_000, len(said)


def test_a_render_that_exits_is_its_run_whatever_its_code_with_the_browser_s_output_asked_for() -> None:
    exits = "import os, sys; print(os.environ['DEBUG']); sys.exit(3)"
    run = bounded_run([sys.executable, "-c", exits], what="check.py on page.html", timeout=60)
    assert run.returncode == 3
    assert "pw:browser" in run.stdout.strip().split(","), run.stdout
