"""Rungs 0 and 1, ``examples/1-triage/``: one email-triage eval, as a TOML file and as a 15-line program, offline.

Both run from a copy of the directory against the recordings committed beside them, through the same command a
newcomer types (``python -m threetears.evals FILE``), so the test reads what that prints and the report it writes.
Nothing here assumes what the model said beyond what its recording holds: the figures asserted are the recording's.
"""

from __future__ import annotations

import re

import ast
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from packages.evals.tests.style_support import lint_page

from threetears.evals.kernel import strict_response_format
from threetears.evals.kernel import RECORD_ENV
from threetears.evals.quick.files import main
from threetears.evals.testing import RecordedCompletions, RecordedPrompt
from packages.evals.tests.example_loader import EXAMPLES
from packages.evals.tests.json_support import json_at
from packages.evals.tests.rung_support import (
    program_lines,
    recorded,
    recorded_cost,
    recorded_settings,
    root_only_imports,
)
from packages.evals.tests.ladder_support import offline_copy
from packages.evals.tests.offline_support import assert_no_connects, refuse_connects
from packages.evals.tests.test_package_matrix import REPO_ROOT, SOURCE_ROOT, public_root_violations

RUNG = EXAMPLES / "1-triage"

#: What the rung's README promises: the Python program is 15 lines, the TOML file no more.
MAX_PROGRAM_LINES = 15


@pytest.fixture
def triage_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of ``examples/1-triage/`` as the working directory, with no key: every call must replay."""
    return offline_copy("1-triage", tmp_path, monkeypatch)


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("triage_rung", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _emails(directory: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (directory / "emails.jsonl").read_text(encoding="utf-8").splitlines()]


def test_the_cases_are_thirty_emails_with_lookalike_hard_negatives() -> None:
    emails = _emails(RUNG)
    assert len(emails) == 30 and len({email["id"] for email in emails}) == 30
    assert {email["stratum"] for email in emails} == {"plain", "lookalike"}
    lookalikes = [email for email in emails if email["stratum"] == "lookalike"]
    assert len(lookalikes) >= 10
    # A lookalike looks like another category: a phishing mail shouting about the account is spam.
    assert {email["category"] for email in lookalikes} == {"billing", "bug", "account", "sales", "spam"}
    assert {email["category"] for email in emails} == {"billing", "bug", "account", "sales", "spam"}
    assert all(set(email) == {"id", "stratum", "email", "category", "urgent", "needs_human"} for email in emails)


def test_the_program_is_fifteen_lines_and_the_toml_file_no_longer() -> None:
    assert program_lines(RUNG / "triage.py") <= MAX_PROGRAM_LINES
    assert len((RUNG / "triage.toml").read_text(encoding="utf-8").splitlines()) <= MAX_PROGRAM_LINES


def test_the_line_count_reads_the_program_and_not_its_docstring(tmp_path: Path) -> None:
    padded = tmp_path / "triage.py"
    padded.write_text((RUNG / "triage.py").read_text(encoding="utf-8") + "\nprint('one line more')\n", encoding="utf-8")
    assert program_lines(padded) == program_lines(RUNG / "triage.py") + 1


def test_each_recording_covers_every_call_its_file_makes(triage_dir: Path) -> None:
    """Checked before any replay, so a prompt that changed under its recording is named rather than met as a miss."""
    module = _load(triage_dir / "triage.py")
    prompts = [f"Triage this support email:\n\n{email['email']}" for email in _emails(triage_dir)]
    for recording, schema_name in (("triage.jsonl", "Triage"), ("triage-toml.jsonl", "Output")):
        path = triage_dir / "recordings" / recording
        directive = strict_response_format(schema_name, module.Triage.model_json_schema() | {"title": schema_name})
        calls = [RecordedPrompt("", prompt, directive) for prompt in prompts for _ in range(3)]
        RecordedCompletions.check_covers(path, calls, settings=recorded_settings(path), rerecord=f"{RECORD_ENV}=1")
        assert {json_at(line, "result", "model") for line in recorded(path)} == {"deepseek/deepseek-v4-flash"}


def test_the_program_runs_offline_prints_its_readings_and_writes_its_report(
    triage_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["triage.py"]) == 0

    printed = capsys.readouterr().out
    assert "90 result(s): 90 scored" in printed and "excluded" not in printed
    # The classifier is the first field, read per label; the other field and the code grader are pass rates.
    # Each measure is printed as the page names it: the classifier's label match as the Accuracy the page reads.
    assert "Accuracy: 90%, 81 of 90 trials" in printed and "per label:" in printed
    # Each label's precision and recall count trials over cases, since k=3 answers each case three times, in percent
    # with their intervals in the one form (number rule 3), each rate at its interval's precision.
    assert (
        "    account: precision 100% (17 of 17 trials over 7 cases, 57 to 100%), recall 81% (17 of 21 trials over 7"
        " cases, 44 to 96%)" in printed
    )
    # An end that would round onto 100% keeps the digit that holds it off (the owner's boundary rule).
    assert "recall 92% (11 of 12 trials over 4 cases, 33 to 99.6%)" in printed
    assert "Urgent score: 83%, 75 of 90 trials" in printed
    assert "Escalates score: 99%, 89 of 90 trials" in printed
    assert "top misses (5 of 20 failed trials):" in printed
    assert "total spend: under $0.01, the results' cost" in printed
    assert "stored in .evals/evals.sqlite, scope 'emails'" in printed
    assert (triage_dir / ".evals" / "reports" / "emails" / "report.html").is_file()
    page = (triage_dir / ".evals" / "reports" / "emails" / "report.md").read_text(encoding="utf-8")
    # One arm's verdict is its pass rate as a count, then the cases it missed: once, first in its aspect's fold,
    # under the arm.
    lines = page.splitlines()
    (verdict,) = [index for index, line in enumerate(lines) if line.startswith("**triage passed ") and "Cases" in line]
    assert re.fullmatch(
        r"\*\*triage passed \d+ of \d+ trials on \d+ cases\. Cases that failed a trial: .+\*\*", lines[verdict]
    )
    # The campaign's lead is its first sentence, word for word.
    assert f"{lines[verdict].split('. Cases', 1)[0]}.**" in lines[:verdict]
    arm = lines[verdict - 2]
    assert " · " in arm
    # The Scorecard names the one arm as the eval does, never `control`: one arm is measured, so its matrix has no
    # Arm column and its title names the arm, and every folded row under it names the arm.
    # The aspect the engine labelled `classify` is called by the campaign's name, and its fold, named as the page
    # is, heads as its evidence.
    above = lines[: lines.index("## Evidence")]
    assert "**triage by aspect**" in above and not any("control" in line for line in above)
    # One arm's matrix is turned, a row per measure (visual pass V2); its folded rows name the arm.
    matrix = [line for line in above if line.startswith("| emails |") and not line.startswith("| emails | triage |")]
    rows = [line for line in above if line.startswith("| emails | triage |")]
    # The pass rate carries the count it is computed over beside it, and every other rate
    # reads in percent with its count beside it too (never 0.9 beside 77.8), each at its measure's precision
    # from its intervals (number rule 2), its interval in the one form (rule 3).
    assert matrix[:3] == [
        "| emails | Pass rate | 78% (70 of 90 trials, 30 cases) | 60 to 89% | 30 |",
        "| emails | Accuracy | 90% (81 of 90 trials, 30 cases) | 77 to 96% | 30 |",
        "| emails | Precision of account | 100% (17 of 17 trials, 7 cases) | 57 to 100% | 7 |",
    ], matrix[:3]
    assert rows and len(rows) == len(matrix)
    # The matrix heads a column by each measure's name, as its folded rows name it: a name, not a header's words.
    measured = {line.split(" | ")[2] for line in rows}
    assert lint_page(page, names={arm.split(" · ")[0], *measured}) == []


def test_the_toml_file_runs_from_another_directory_and_its_symmetric_field_misses_what_escalates_forgives(
    triage_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rung 0 grades ``needs_human`` both ways; rung 1's ``escalates`` fails only an email left alone."""
    monkeypatch.chdir(triage_dir.parent)
    assert main([str(triage_dir / "triage.toml")]) == 0

    printed = capsys.readouterr().out
    assert "90 result(s): 90 scored" in printed and "excluded" not in printed
    assert "Needs human score: 81%, 73 of 90 trials" in printed
    assert "total spend: under $0.01, the results' cost" in printed
    assert (triage_dir.parent / ".evals" / "reports" / "triage" / "report.html").is_file()


def test_the_console_and_the_page_count_one_number_of_cases_passed(
    triage_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trial passes when every check the file declares passes (``category``, ``urgent`` and ``needs_human``
    alike), on the console's first line as on the page's verdict, read off one run."""
    assert main(["triage.toml"]) == 0

    counted = r"triage passed (\d+) of (\d+) trials on (\d+) cases"
    console = re.match(rf"triage: {counted}", capsys.readouterr().out)
    reports = triage_dir / ".evals" / "reports" / "triage"
    markdown = re.search(rf"\*\*{counted}", (reports / "report.md").read_text())
    # One arm's verdict is a count, nothing decided, so the page sets it at the line's own weight.
    page = re.search(rf'class="verdict"[^>]*>{counted}', (reports / "report.html").read_text())
    assert console is not None and markdown is not None and page is not None
    assert console.groups() == markdown.groups() == page.groups() == ("62", "90", "30")


def test_the_console_lists_the_misses_in_the_page_s_order(triage_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """One order on both surfaces, the page's: the verdict's cases missed, and the top misses as the Trials table
    lists its failed trials."""
    assert main(["triage.toml"]) == 0

    printed = capsys.readouterr().out
    page = (triage_dir / ".evals" / "reports" / "triage" / "report.md").read_text(encoding="utf-8")
    named = r"triage passed \d+ of \d+ trials on \d+ cases\. Cases that failed a trial: (.+)"
    console_cases = re.match(rf"triage: {named}", printed)
    page_cases = re.search(rf"\*\*{named}\*\*", page)
    assert console_cases is not None and page_cases is not None
    assert console_cases.group(1).split("\n")[0] == page_cases.group(1)
    top = re.findall(r"^  case (\S+) \(repeat \d+\): ", printed, flags=re.M)
    failed = re.findall(r"^\| T\d+ \| (\S+) \| triage \| failed \|", page, flags=re.M)
    assert len(top) == 5 and top == failed[:5]


def test_the_program_runs_from_another_directory_through_the_module_entry(
    triage_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One door: ``python -m threetears.evals examples/1-triage/triage.py`` from the package's directory, not the rung's.

    Its cases and its recording are read beside the file, and the store and the report land where it is run.
    """
    monkeypatch.chdir(triage_dir.parent)
    assert main([f"{triage_dir.name}/triage.py"]) == 0

    printed = capsys.readouterr().out
    assert "90 result(s): 90 scored" in printed and "excluded" not in printed
    assert "Escalates score: 99%, 89 of 90 trials" in printed
    assert (triage_dir.parent / ".evals" / "reports" / "emails" / "report.html").is_file()
    assert not (triage_dir / ".evals").exists()


def test_an_email_the_recording_does_not_hold_fails_the_run_naming_its_call_and_is_never_sent_to_a_model(
    triage_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An email added after the recording was made asks a call the recording does not hold: a replay miss, so the
    recordings are stale for every cell, and the run fails naming that call (owner ruling, 2026-11-14, #1162) where it
    once excluded the email's cells and read on. The email is never sent to a model: no key is set and no socket opens.
    """
    attempts = refuse_connects(monkeypatch, run="a replayed triage run")
    added = {"id": "new", "stratum": "plain", "email": "Is there a student discount?", "category": "sales"}
    with (triage_dir / "emails.jsonl").open("a", encoding="utf-8") as cases:
        cases.write(json.dumps(added | {"urgent": False, "needs_human": False}) + "\n")

    assert main(["triage.py"]) == 1

    printed = capsys.readouterr().out
    assert_no_connects(attempts)
    # The print leads with the failure, naming the call that missed, and prints no verdict: what the cells that
    # finished first came to is no reading of the eval, so the next line says the readings cover only those.
    first, second, *_ = printed.splitlines()
    lead = "emails: the run failed, so there is no verdict: recording recordings/triage.jsonl: "
    assert first.startswith(lead), first
    assert "no call is recorded for the prompt" in first and "Is there a student discount" in first, first
    assert re.fullmatch(r"the readings below cover only the \d+ result\(s\) recorded before it failed", second), second
    assert "triage passed" not in printed, "a failed run prints no verdict"
    errors = [line for line in printed.splitlines() if line.startswith("  error: ")]
    # The email's cell is recorded as the rig's failure, never scored, and the run's failure names the same call.
    assert any(line.startswith("  error: case new: apparatus: RecordingRefused: ") for line in errors), errors
    assert any(line.startswith("  error: recording ") for line in errors), errors
    assert all("Is there a student discount" in line for line in errors), errors
    assert re.search(r"^  excluded: \d+ x apparatus: RecordingRefused: ", printed, flags=re.M), printed


def test_each_docstring_states_the_cost_its_recordings_record() -> None:
    docstring = _load_docstring(RUNG / "triage.py")
    for recording in ("triage.jsonl", "triage-toml.jsonl"):
        calls, cost = recorded_cost(RUNG / "recordings" / recording)
        assert f"{calls} calls, {cost}" in docstring, f"triage.py's docstring does not state {recording}'s {cost}"


def _load_docstring(path: Path) -> str:
    docstring = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
    assert docstring is not None
    return " ".join(docstring.split())


def test_the_program_imports_only_the_package_root() -> None:
    path = RUNG / "triage.py"
    assert root_only_imports(path) == []
    assert public_root_violations(SOURCE_ROOT, [("triage.py", path)], consumer_root=REPO_ROOT) == []


def test_the_inventory_guide_s_last_step_writes_the_rung_s_own_files() -> None:
    """``docs/building-an-inventory.md`` ends by writing rung 0: its blocks are the shipped files, verbatim."""
    guide = (RUNG.parents[1] / "docs" / "building-an-inventory.md").read_text(encoding="utf-8")
    toml_block = guide.split("```toml\n", 1)[1].split("```", 1)[0]
    assert toml_block == (RUNG / "triage.toml").read_text(encoding="utf-8")
    json_lines = guide.split("```json\n", 1)[1].split("```", 1)[0].splitlines()
    shipped = (RUNG / "emails.jsonl").read_text(encoding="utf-8").splitlines()
    assert json_lines and all(line in shipped for line in json_lines)
