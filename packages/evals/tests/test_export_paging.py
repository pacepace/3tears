"""A scope's export is bounded: a scope too large for one call is exported in pages of whole runs, never read whole.

An unnamed ``scope_export`` once read every result in its scope into memory and serialized them into one response,
and a large scope took its host down (Discodon, 2026-10-27). Pinned here, through
:func:`~threetears.evals.analysis.export_results` over a store that counts what it is asked for, and through the
action:

- **A scope past the ceiling is never read whole.** No whole-scope read is made, and no page reads more results than
  :data:`~threetears.evals.analysis.EXPORT_PAGE_RESULTS` (the ceiling itself, unpatched, in one test).
- **Pages cover every row exactly once**, following ``next_after_run_id`` from the first page to the last, with
  archived runs and runs of another status left out and counted, and a run added between calls joining the end.
- **A scope that fits is exported as before**: its body and exclusions are the whole-scope projection's, and it
  carries no page.
- **A listing that promised less than the store holds** (results whose run was deleted) is not serialized whole.
- **Named runs past the ceiling are paged as the scope is** (owner ruling: run reads incremental, no per-run
  ceiling), their pages holding the named runs alone, archived ones included: whole runs oldest first, each page
  naming the set (``named_run_ids``) and the run the next starts after; a named run past the ceiling is paged by its
  cases inside the set, one named alone too; a cursor inside the set goes on, one naming a run outside it is refused by
  name.
- **A run past the ceiling is paged by its cases**, never read whole, in a scope's pages and named alone: each page
  reads whole cases of it by id after one pass over its keys, none past the ceiling; the cursor carries the case
  (``next_after_case_id``), following it covers every row once, a CSV page's rows join the whole export's by column
  name, and a case cursor without its run, or naming no case of it, is refused.
- **The action teaches the next call**: its text names ``export_after_run_id`` (and ``export_after_case_id`` and
  ``export_run_ids`` for named runs) and repeats a non-default format and status, and following it reads the next
  page.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``reads.export_results``: the whole-scope read taken without the estimate; the post-read count check dropped;
  ``_results_estimate`` returning ``len(test_case_ids)`` alone.
- ``reads._export_page``: ``>=`` for ``>`` against the ceiling; a page allowed to be empty when a run remains;
  ``next_after_run_id`` set on the last page; the order by id alone.
- ``reads._export_named``: named runs past the ceiling read whole; one named run past the ceiling read whole; the
  named set left off the page.
- ``reads.export_results``: a cursor outside the named set let through.
- ``reads._export_page``: a run past the ceiling read whole as a page of its own; the case cursor ignored.
- ``reads._export_run_page``: ``next_after_case_id`` set on a run's last page.
- ``render.render_export``: the format or status left out of the hint; the case or the named run left out of it.
"""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from threetears.evals.actions import MountedTool, eval_catalogue, standard_tools
from threetears.evals.analysis import EXPORT_PAGE_RESULTS, ScoreExport, export_results, reads
from threetears.evals.analysis.lenses.export import export_projection
from threetears.evals.analysis.reporting import ScoreProjection, project_score_records
from threetears.evals.kernel import ValidationFailedError
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.judge_profiles import EvalJudgeProfile
from threetears.evals.kernel.run_pages import ResultKey
from threetears.evals.kernel.result_reading import GroupsRead, ReadingsRead
from threetears.evals.kernel.storage import EvalStorage
from threetears.evals.schema.claim_read import ClaimRead
from threetears.evals.schema.store_port import GroupMeasure
from threetears.evals.run.reads import list_runs
from threetears.evals.schema.models import (
    CalibrationRating,
    EvalResult,
    EvalRun,
    EvalTemplate,
    RunCompleteness,
    UnitRating,
)
from packages.evals.tests.factories import make_eval_result, make_eval_run, memory_storage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, ops_fixture

PROFILE = toyhost_profile(every_seat=True)
SCOPE = "uni-export-paging"
#: The ceiling most tests export under, patched in so a scope past it is a few dozen results.
CEILING = 20
#: Cases per run, so three runs fit a page of :data:`CEILING` and a fourth does not.
CASES = 6


# parity-with: threetears.evals.analysis.reads.LensStore
class FakeCountingStore:
    """The engine's store, counting each read a lens makes of results: the whole scope's, and each run's."""

    def __init__(self, inner: EvalStorage) -> None:
        self._inner = inner
        #: The rows each whole-scope read returned, one entry per read.
        self.scope_reads: list[int] = []
        #: The rows each by-run read returned, in call order.
        self.run_reads: list[tuple[str, int]] = []
        #: The keys each read of a run's result keys returned, in call order: a few scalars a result, never a row.
        self.key_reads: list[tuple[str, int]] = []
        #: The rows each read of results by id returned, in call order.
        self.id_reads: list[int] = []

    def query_eval_results(self, scope_id: str, /, *, elide: Sequence[str] = ()) -> list[EvalResult]:
        rows = self._inner.query_eval_results(scope_id, elide=elide)
        self.scope_reads.append(len(rows))
        return rows

    def query_eval_results_by_run(
        self, run_id: str, scope_id: str, /, *, elide: Sequence[str] = ()
    ) -> list[EvalResult]:
        rows = self._inner.query_eval_results_by_run(run_id, scope_id, elide=elide)
        self.run_reads.append((run_id, len(rows)))
        return rows

    def query_eval_result_keys_by_run(self, run_id: str, scope_id: str, /) -> list[ResultKey]:
        keys = self._inner.query_eval_result_keys_by_run(run_id, scope_id)
        self.key_reads.append((run_id, len(keys)))
        return keys

    def load_eval_results(self, result_ids: Sequence[str], scope_id: str, /) -> list[EvalResult]:
        rows = self._inner.load_eval_results(result_ids, scope_id)
        self.id_reads.append(len(rows))
        return rows

    def list_campaigns(self, scope_id: str, /) -> list[EvalCampaign]:
        return self._inner.list_campaigns(scope_id)

    def load_campaign(self, campaign_id: str, scope_id: str, /) -> EvalCampaign | None:
        return self._inner.load_campaign(campaign_id, scope_id)

    def query_calibration_ratings(
        self, scope_id: str, /, *, run_ids: Sequence[str] | None = None
    ) -> list[CalibrationRating]:
        return self._inner.query_calibration_ratings(scope_id, run_ids=run_ids)

    def query_unit_ratings(self, scope_id: str, /) -> list[UnitRating]:
        return self._inner.query_unit_ratings(scope_id)

    def query_judge_profiles(self, scope_id: str, /) -> list[EvalJudgeProfile]:
        return self._inner.query_judge_profiles(scope_id)

    def query_claim_reads(self, scope_id: str, /, *, campaign_id: str | None = None) -> list[ClaimRead]:
        return self._inner.query_claim_reads(scope_id, campaign_id=campaign_id)

    def load_templates(self, template_ids: Sequence[str], scope_id: str, /) -> list[EvalTemplate]:
        return self._inner.load_templates(template_ids, scope_id)

    def load_eval_run(self, run_id: str, scope_id: str, /) -> EvalRun | None:
        return self._inner.load_eval_run(run_id, scope_id)

    # An export reads by its own pages, never through the reading seams; they pass through, uncounted.
    def iter_result_readings(self, run_ids: Sequence[str] | None, scope_id: str, /) -> ReadingsRead:
        return self._inner.iter_result_readings(run_ids, scope_id)

    def result_groups(
        self,
        run_ids: Sequence[str] | None,
        scope_id: str,
        /,
        *,
        by: Sequence[str],
        measures: Mapping[str, GroupMeasure],
        exclude_in_items: Mapping[str, Sequence[str]] = {},
    ) -> GroupsRead:
        return self._inner.result_groups(run_ids, scope_id, by=by, measures=measures, exclude_in_items=exclude_in_items)

    def rows_read(self) -> int:
        """Every result row any read returned."""
        return sum(self.scope_reads) + sum(rows for _, rows in self.run_reads) + sum(self.id_reads)

    def largest_read(self) -> int:
        """The most result rows one read returned."""
        return max([0, *self.scope_reads, *(rows for _, rows in self.run_reads), *self.id_reads])


def _seed_run(
    storage: EvalStorage,
    index: int,
    *,
    cases: int = CASES,
    status: str = "completed",
    archived: bool = False,
    results: int | None = None,
    k_runs: int = 1,
    completeness: RunCompleteness | None = None,
    scope_id: str = SCOPE,
) -> EvalRun:
    """A run created ``index`` minutes into the day, its matrix ``cases`` × ``k_runs``, and that many results (or
    ``results``)."""
    run = make_eval_run(
        scope_id=scope_id,
        candidate_model=f"model-{index}",
        status=status,
        archived=archived,
        k_runs=k_runs,
        completeness=completeness,
        test_case_ids=[f"tc-{case}" for case in range(cases)],
        created_at=f"2026-10-27T{index // 60:02d}:{index % 60:02d}:00+00:00",
    )
    storage.save_eval_run(run)
    for cell in range(cases * k_runs if results is None else results):
        storage.save_eval_result(
            make_eval_result(
                id=f"{run.id}-{cell}",
                eval_run_id=run.id,
                scope_id=scope_id,
                model=run.candidate_model,
                test_case_id=f"tc-{cell % cases}",
                k_iteration=cell // cases + 1,
            )
        )
    return run


def _export(store: FakeCountingStore | EvalStorage, inner: EvalStorage, **arguments: Any) -> ScoreExport:
    host = toyhost_host(storage=inner)
    return export_results(
        store,
        SCOPE,
        list_runs=lambda scope, **kwargs: list_runs(host, scope, **kwargs),
        profile=PROFILE,
        **arguments,
    )


def _record_keys(export: ScoreExport) -> list[tuple[str, str, str | None]]:
    """Each row of a JSON export, by the result, measure and dimension it is."""
    projection = ScoreProjection.model_validate(json.loads(export.body))
    return [(record.result_id, record.metric, record.rubric_dim) for record in projection.records]


def _whole_projection(storage: EvalStorage, *, status: str | None = "completed") -> ScoreProjection:
    """The whole scope projected as an unbounded export projected it, independently of the lens."""
    every = list_runs(toyhost_host(storage=storage), SCOPE, include_archived=True)
    cohort = [run for run in every if not run.archived and (status is None or run.status == status)]
    return project_score_records(
        cohort,
        storage.query_eval_results(SCOPE),
        known_run_ids={run.id for run in every},
        archived_run_ids={run.id for run in every if run.archived},
        profile=PROFILE,
    )


@pytest.fixture
def ceiling(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", CEILING)
    return CEILING


@pytest.fixture
def large_scope() -> tuple[EvalStorage, list[EvalRun]]:
    """Seven completed runs of six results (42, past a ceiling of 20), one archived, one failed, in creation order."""
    storage, _ = memory_storage()
    completed = [_seed_run(storage, index) for index in range(7)]
    _seed_run(storage, 7, archived=True)
    _seed_run(storage, 8, status="failed")
    return storage, completed


def _pages(
    store: FakeCountingStore, inner: EvalStorage, *, after_run_id: str | None = None, **arguments: Any
) -> list[ScoreExport]:
    """Every page of an export, following each page's cursor (its next run, and its next case inside a run) from the
    first (or from ``after_run_id``)."""
    pages = [_export(store, inner, after_run_id=after_run_id, **arguments)]
    while (page := pages[-1].page) is not None and page.next_after_run_id is not None:
        assert len(pages) < 50, "the pages never ended"
        pages.append(
            _export(
                store,
                inner,
                after_run_id=page.next_after_run_id,
                after_case_id=page.next_after_case_id,
                **arguments,
            )
        )
    return pages


class TestAScopePastTheCeilingIsNeverReadWhole:
    def test_its_first_page_reads_its_runs_alone_and_names_the_next(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, completed = large_scope
        store = FakeCountingStore(storage)

        export = _export(store, storage)

        assert store.scope_reads == [], "no whole-scope read"
        assert store.rows_read() <= ceiling
        assert export.page is not None
        assert export.page.run_ids == [run.id for run in completed[:3]], "whole runs up to the ceiling, oldest first"
        assert [run_id for run_id, _ in store.run_reads] == export.page.run_ids
        assert (export.page.runs_before, export.page.runs_after) == (0, 4)
        assert export.page.next_after_run_id == completed[2].id
        assert export.page.result_ceiling == ceiling
        assert (export.page.archived_runs, export.page.runs_outside_status) == (1, 1)

    def test_at_the_real_ceiling_no_call_reads_past_it(self) -> None:
        storage, _ = memory_storage()
        per_run = EXPORT_PAGE_RESULTS // 4
        for index in range(6):
            _seed_run(storage, index, cases=per_run)
        store = FakeCountingStore(storage)

        pages = _pages(store, storage, fmt="json")

        assert store.scope_reads == []
        assert [len(page.page.run_ids) for page in pages if page.page] == [4, 2]
        assert store.rows_read() == 6 * per_run, "each result read once, across every page"
        assert all(page.n_records > 0 for page in pages)


class TestPagesCoverEveryRowExactlyOnce:
    def test_the_pages_rows_are_the_whole_scopes(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, completed = large_scope
        store = FakeCountingStore(storage)

        pages = _pages(store, storage, fmt="json")

        assert [page.page.run_ids for page in pages if page.page] == [
            [run.id for run in completed[:3]],
            [run.id for run in completed[3:6]],
            [completed[6].id],
        ]
        assert pages[-1].page is not None and pages[-1].page.next_after_run_id is None
        rows = Counter(key for page in pages for key in _record_keys(page))
        whole = Counter(
            (record.result_id, record.metric, record.rubric_dim) for record in _whole_projection(storage).records
        )
        assert rows == whole, "every row once, none twice, none from the archived or failed run"
        assert max(rows.values()) == 1

    def test_every_status_pages_the_failed_run_too(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, _ = large_scope
        pages = _pages(FakeCountingStore(storage), storage, fmt="json", status="all")

        rows = Counter(key for page in pages for key in _record_keys(page))
        assert rows == Counter(
            (record.result_id, record.metric, record.rubric_dim)
            for record in _whole_projection(storage, status=None).records
        )
        assert all(page.page is not None and page.page.runs_outside_status == 0 for page in pages)
        assert all(page.page is not None and page.page.run_status is None for page in pages)

    def test_a_run_finished_or_added_between_pages_is_neither_lost_nor_repeated(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, completed = large_scope
        store = FakeCountingStore(storage)
        first = _export(store, storage, fmt="json")
        assert first.page is not None and first.page.next_after_run_id is not None

        # Between the calls, an early run is archived (already exported) and a new run completes.
        storage.set_eval_run_archived(completed[0].id, SCOPE, archived=True)
        added = _seed_run(storage, 30)
        rest = _pages(store, storage, fmt="json", after_run_id=first.page.next_after_run_id)

        later = [run_id for page in rest if page.page for run_id in page.page.run_ids]
        assert later == [run.id for run in completed[3:]] + [added.id]

    def test_a_run_larger_than_the_ceiling_is_paged_by_its_cases_never_read_whole(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        small = _seed_run(storage, 0)
        big = _seed_run(storage, 1, cases=ceiling + 5)
        last = _seed_run(storage, 2)
        store = FakeCountingStore(storage)

        pages = _pages(store, storage, fmt="json")

        held = [page.page for page in pages if page.page]
        assert [page.run_ids for page in held] == [[small.id], [big.id], [big.id], [last.id]]
        assert [page.case_ids for page in held] == [
            None,
            [f"tc-{case}" for case in range(ceiling)],
            [f"tc-{case}" for case in range(ceiling, ceiling + 5)],
            None,
        ]
        assert [(page.cases_before, page.cases_after) for page in held[1:3]] == [(0, 5), (ceiling, 0)]
        assert [(page.next_after_run_id, page.next_after_case_id) for page in held] == [
            (small.id, None),
            (big.id, f"tc-{ceiling - 1}"),
            (big.id, None),
            (None, None),
        ]
        assert [(page.runs_before, page.runs_after) for page in held] == [(0, 2), (1, 1), (1, 1), (2, 0)]
        assert store.run_reads == [(small.id, CASES), (last.id, CASES)], "the big run is never read by run"
        assert store.id_reads == [ceiling, 5], "the big run read by id, a page of its cases at a time"
        assert store.key_reads == [(big.id, ceiling + 5)] * 2, "after one pass over its keys a page"
        assert store.largest_read() <= ceiling
        rows = Counter(key for page in pages for key in _record_keys(page))
        assert rows == Counter(
            (record.result_id, record.metric, record.rubric_dim) for record in _whole_projection(storage).records
        ), "every row once"

    def test_runs_are_paged_in_the_order_they_were_created_not_by_id(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        # Seeded newest first, so each later id (time-ordered as it is minted) is an earlier run.
        runs = [_seed_run(storage, index) for index in (6, 5, 4, 3, 2, 1, 0)]

        pages = _pages(FakeCountingStore(storage), storage)

        assert [run_id for page in pages if page.page for run_id in page.page.run_ids] == [run.id for run in runs[::-1]]

    def test_a_page_after_a_run_no_longer_in_the_scope_is_refused_teaching_a_restart(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, _ = large_scope
        with pytest.raises(ValidationFailedError) as refused:
            _export(FakeCountingStore(storage), storage, after_run_id="deleted-run")

        assert "'deleted-run' is not in this scope" in refused.value.message
        assert "first page" in refused.value.remedy
        assert refused.value.details == {"after_run_id": "deleted-run"}


class TestAScopeThatFitsIsExportedAsBefore:
    @pytest.mark.parametrize("fmt", ["csv", "json"])
    def test_its_body_and_exclusions_are_the_whole_projections(self, fmt: str) -> None:
        storage, _ = memory_storage()
        for index in range(3):
            _seed_run(storage, index)
        _seed_run(storage, 3, archived=True)
        _seed_run(storage, 4, status="failed")
        store = FakeCountingStore(storage)

        export = _export(store, storage, fmt=fmt)

        expected = export_projection(_whole_projection(storage), fmt=fmt)
        assert export.body == expected.body
        assert export.exclusions == expected.exclusions
        assert export.exclusions.results_from_archived_runs == CASES
        assert export.exclusions.results_outside_queried_runs == CASES
        assert export == expected and export.page is None
        assert store.scope_reads == [5 * CASES] and store.run_reads == []

    def test_a_listing_that_promised_less_than_the_store_holds_is_paged_not_serialized_whole(
        self, ceiling: int
    ) -> None:
        storage, _ = memory_storage()
        kept = _seed_run(storage, 0)
        # Results of a run since deleted: in no listing, so the estimate cannot see them.
        for index in range(ceiling):
            storage.save_eval_result(
                make_eval_result(id=f"orphan-{index}", eval_run_id="deleted", scope_id=SCOPE, test_case_id="tc-0")
            )
        store = FakeCountingStore(storage)

        export = _export(store, storage, fmt="json")

        assert store.scope_reads == [CASES + ceiling], "the estimate let the read through"
        assert export.page is not None and export.page.run_ids == [kept.id], "but not the serialization"
        assert {key[0] for key in _record_keys(export)} == {f"{kept.id}-{case}" for case in range(CASES)}


class TestNamedRunsPastTheCeilingArePaged:
    def test_three_named_runs_past_the_real_ceiling_export_in_pages_of_whole_runs(self) -> None:
        storage, _ = memory_storage()
        per_run = 400
        first = _seed_run(storage, 0, cases=per_run)
        _seed_run(storage, 1, cases=per_run)  # Not named: in no page.
        archived = _seed_run(storage, 2, cases=per_run, archived=True)  # Named, so read.
        last = _seed_run(storage, 3, cases=per_run)
        named = [last.id, first.id, archived.id]
        assert 3 * per_run > EXPORT_PAGE_RESULTS
        store = FakeCountingStore(storage)

        pages = _pages(store, storage, run_ids=named, fmt="json")

        held = [page.page for page in pages]
        assert all(page is not None for page in held)
        assert [page.run_ids for page in held if page] == [[first.id, archived.id], [last.id]]
        assert [page.next_after_run_id for page in held if page] == [archived.id, None]
        assert [(page.runs_before, page.runs_after) for page in held if page] == [(0, 1), (2, 0)]
        order = [first.id, archived.id, last.id]
        assert [page.named_run_ids for page in held if page] == [order, order], "each page names the set it pages"
        assert [(page.archived_runs, page.runs_outside_status) for page in held if page] == [(0, 0), (0, 0)]
        assert store.scope_reads == [] and store.largest_read() <= EXPORT_PAGE_RESULTS
        assert [run_id for run_id, _ in store.run_reads] == order
        assert sorted(key[0] for page in pages for key in _record_keys(page) if key[1] == "composite") == sorted(
            f"{run_id}-{cell}" for run_id in order for cell in range(per_run)
        )

    def test_the_estimate_counts_every_repeat(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        runs = [_seed_run(storage, index, k_runs=2) for index in range(2)]

        export = _export(FakeCountingStore(storage), storage, run_ids=[run.id for run in runs])

        # 2 runs of 2 * CASES results each pass the ceiling (one alone does not): a page of the first.
        assert 2 * CASES * 2 > ceiling >= CASES * 2
        assert export.page is not None and export.page.run_ids == [runs[0].id]
        assert export.page.next_after_run_id == runs[0].id

    def test_the_estimate_counts_what_a_run_recorded_persisting_past_its_matrix(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        past = RunCompleteness(
            expected_cells=2, produced_cells=15, persisted_cells=15, infra_excluded_cells=0, counted_from="run_loop"
        )
        runs = [_seed_run(storage, index, cases=2, results=15, completeness=past) for index in range(2)]

        export = _export(FakeCountingStore(storage), storage, run_ids=[run.id for run in runs])

        # 30 results persisted past a matrix of 4: paged, a page of the first run.
        assert export.page is not None and export.page.run_ids == [runs[0].id]

    def test_named_runs_within_it_are_exported_whole_and_unpaged(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, completed = large_scope
        export = _export(FakeCountingStore(storage), storage, run_ids=[run.id for run in completed[:3]], fmt="json")

        assert export.page is None
        assert {key[0].rsplit("-", 1)[0] for key in _record_keys(export)} == {run.id for run in completed[:3]}

    def test_one_named_run_larger_than_the_ceiling_is_paged_by_its_cases(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        big = _seed_run(storage, 0, cases=ceiling + 5, archived=True)
        store = FakeCountingStore(storage)

        pages = _pages(store, storage, run_ids=[big.id], fmt="json")

        held = [page.page for page in pages if page.page]
        assert [page.case_ids for page in held] == [
            [f"tc-{case}" for case in range(ceiling)],
            [f"tc-{case}" for case in range(ceiling, ceiling + 5)],
        ]
        assert [page.named_run_ids for page in held] == [[big.id], [big.id]]
        assert [(page.next_after_run_id, page.next_after_case_id) for page in held] == [
            (big.id, f"tc-{ceiling - 1}"),
            (None, None),
        ]
        assert [(page.archived_runs, page.runs_outside_status) for page in held] == [(0, 0), (0, 0)]
        assert store.run_reads == [] and store.largest_read() <= ceiling
        assert sorted(key[0] for page in pages for key in _record_keys(page) if key[1] == "composite") == sorted(
            f"{big.id}-{cell}" for cell in range(ceiling + 5)
        )

    def test_a_named_run_past_the_ceiling_among_others_is_paged_by_its_cases_inside_the_set(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        small = _seed_run(storage, 0)
        big = _seed_run(storage, 1, cases=ceiling + 5)
        _seed_run(storage, 2)  # Not named.
        after = _seed_run(storage, 3)
        named = [small.id, big.id, after.id]
        store = FakeCountingStore(storage)

        pages = _pages(store, storage, run_ids=named, fmt="json")

        held = [page.page for page in pages if page.page]
        assert [(page.run_ids, page.case_ids) for page in held] == [
            ([small.id], None),
            ([big.id], [f"tc-{case}" for case in range(ceiling)]),
            ([big.id], [f"tc-{case}" for case in range(ceiling, ceiling + 5)]),
            ([after.id], None),
        ]
        assert [(page.next_after_run_id, page.next_after_case_id) for page in held] == [
            (small.id, None),
            (big.id, f"tc-{ceiling - 1}"),
            (big.id, None),
            (None, None),
        ]
        assert all(page.named_run_ids == named for page in held)
        assert store.largest_read() <= ceiling

    def test_a_continuation_inside_the_named_set_reads_the_page_after_its_run(
        self, ceiling: int, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, completed = large_scope
        named = [run.id for run in completed[1:6]]

        export = _export(FakeCountingStore(storage), storage, run_ids=named, after_run_id=completed[2].id)

        # After the second named run: the next three, whole, up to the ceiling of 20 (three runs of 6).
        assert export.page is not None
        assert export.page.run_ids == [run.id for run in completed[3:6]]
        assert (export.page.runs_before, export.page.runs_after, export.page.next_after_run_id) == (2, 0, None)
        assert export.page.named_run_ids == named

    def test_a_continuation_naming_a_run_outside_the_set_is_refused_by_name(
        self, large_scope: tuple[EvalStorage, list[EvalRun]]
    ) -> None:
        storage, completed = large_scope
        store = FakeCountingStore(storage)
        with pytest.raises(ValidationFailedError) as refused:
            _export(store, storage, run_ids=[completed[0].id], after_run_id=completed[1].id)

        assert refused.value.message == (
            f"run {completed[1].id!r} is not one of the runs this export names ({completed[0].id}), so no page of it "
            "starts after it"
        )
        assert refused.value.details == {"after_run_id": completed[1].id, "run_ids": [completed[0].id]}
        assert store.rows_read() == 0, "refused before anything is read"


class TestTheCursorInsideARun:
    def test_a_case_is_named_only_with_its_run(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        _seed_run(storage, 0, cases=ceiling + 5)

        with pytest.raises(ValidationFailedError) as refused:
            _export(FakeCountingStore(storage), storage, after_case_id="tc-3")

        assert refused.value.details == {"after_case_id": "tc-3"}
        assert "export_after_run_id" in refused.value.remedy

    def test_a_case_no_longer_in_its_run_is_refused_teaching_a_restart(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        big = _seed_run(storage, 0, cases=ceiling + 5)

        with pytest.raises(ValidationFailedError) as refused:
            _export(FakeCountingStore(storage), storage, after_run_id=big.id, after_case_id="tc-gone")

        assert (
            refused.value.message
            == f"case 'tc-gone' is not one of run {big.id!r}'s cases, so no export page starts after it"
        )
        assert refused.value.details == {"after_run_id": big.id, "after_case_id": "tc-gone"}
        assert "first page" in refused.value.remedy

    def test_a_run_archived_between_its_pages_is_left_and_the_next_run_follows(self, ceiling: int) -> None:
        storage, _ = memory_storage()
        big = _seed_run(storage, 0, cases=ceiling + 5)
        last = _seed_run(storage, 1)
        store = FakeCountingStore(storage)
        first = _export(store, storage)
        assert first.page is not None and first.page.next_after_case_id is not None

        storage.set_eval_run_archived(big.id, SCOPE, archived=True)
        rest = _export(
            store, storage, after_run_id=first.page.next_after_run_id, after_case_id=first.page.next_after_case_id
        )

        assert rest.page is not None and rest.page.run_ids == [last.id] and rest.page.case_ids is None

    def test_a_case_with_more_rows_than_a_page_is_a_page_of_its_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", 5)
        storage, _ = memory_storage()
        _seed_run(storage, 0, cases=3, k_runs=6)
        store = FakeCountingStore(storage)

        pages = _pages(store, storage)

        assert [page.page.case_ids for page in pages if page.page] == [["tc-0"], ["tc-1"], ["tc-2"]]
        assert store.id_reads == [6] * 3, "a page splits no case"

    def test_csv_pages_join_the_whole_exports_rows_by_column_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        storage, _ = memory_storage()
        big = _seed_run(storage, 0, cases=CASES * 3, k_runs=2)
        whole = _export(FakeCountingStore(storage), storage, fmt="csv")
        assert whole.page is None, "under the real ceiling the run fits"

        monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", CEILING)
        pages = _pages(FakeCountingStore(storage), storage, fmt="csv")

        assert len(pages) == 2 and all(page.page is not None and page.page.run_ids == [big.id] for page in pages)
        columns = next(csv.reader(io.StringIO(whole.body)))
        joined: Counter[str] = Counter()
        for page in pages:
            reader = csv.DictReader(io.StringIO(page.body))
            assert set(reader.fieldnames or ()) <= set(columns), "a page's columns are some of the whole export's"
            joined.update(json.dumps([row.get(column, "") for column in columns]) for row in reader)
        expected = Counter(
            json.dumps([row[column] for column in columns]) for row in csv.DictReader(io.StringIO(whole.body))
        )
        assert joined == expected
        assert sum(page.n_records for page in pages) == whole.n_records


# =============================================================================
# The action
# =============================================================================


@pytest.fixture
def evals() -> MountedTool:
    return eval_catalogue().mount_all(standard_tools())[0]


async def test_the_action_names_the_call_that_reads_the_next_page(
    evals: MountedTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = off_loop(ops_fixture)
    storage = fixture.host.eval_host.storage
    # Past whatever the toy corpus already holds, so the export pages; each added run is one page of its own.
    corpus = len(off_loop(storage.query_eval_results, TOYHOST_SCOPE))
    monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", max(corpus, CASES))
    for index in range(3):
        off_loop(_seed_run, storage, 600 + index, status="failed", scope_id=TOYHOST_SCOPE, cases=max(corpus, CASES))

    arguments = {"action": "scope_export", "export_format": "json", "run_status": "failed"}
    first = await evals.call(arguments, host=fixture.host, caller=CALLER)

    assert not first.is_error, first.text
    page = ScoreExport.model_validate(first.structured).page
    assert page is not None and page.next_after_run_id is not None
    hint = (
        f"More: action='scope_export', export_after_run_id='{page.next_after_run_id}', export_format='json', "
        "run_status='failed'."
    )
    assert hint in first.text
    assert first.text.index("page: runs 1-1 of 3, oldest first") < first.text.index(hint)
    assert first.text.endswith(ScoreExport.model_validate(first.structured).body)

    second = await evals.call(
        {**arguments, "export_after_run_id": page.next_after_run_id}, host=fixture.host, caller=CALLER
    )
    following = ScoreExport.model_validate(second.structured).page
    assert following is not None and following.runs_before == 1 and following.run_ids != page.run_ids


async def test_the_actions_last_page_names_no_next_call(evals: MountedTool, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = off_loop(ops_fixture)
    storage = fixture.host.eval_host.storage
    corpus = len(off_loop(storage.query_eval_results, TOYHOST_SCOPE))
    monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", corpus)
    off_loop(_seed_run, storage, 600, status="failed", scope_id=TOYHOST_SCOPE, cases=corpus)

    outcome = await evals.call({"action": "scope_export", "run_status": "failed"}, host=fixture.host, caller=CALLER)

    page = ScoreExport.model_validate(outcome.structured).page
    assert page is not None and page.next_after_run_id is None
    assert "More:" not in outcome.text


async def test_the_action_names_the_named_runs_in_the_call_that_reads_their_next_page(
    evals: MountedTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = off_loop(ops_fixture)
    storage = fixture.host.eval_host.storage
    monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", CEILING)
    runs = [
        off_loop(_seed_run, storage, 600 + index, scope_id=TOYHOST_SCOPE, cases=CEILING // 2 + 1) for index in range(3)
    ]
    named = [run.id for run in runs]

    arguments = {"action": "scope_export", "export_run_ids": named}
    first = await evals.call(arguments, host=fixture.host, caller=CALLER)

    assert not first.is_error, first.text
    page = ScoreExport.model_validate(first.structured).page
    assert page is not None and page.run_ids == [runs[0].id] and page.named_run_ids == named
    listed = ", ".join(f"'{run_id}'" for run_id in named)
    hint = f"More: action='scope_export', export_after_run_id='{runs[0].id}', export_run_ids=[{listed}]."
    assert hint in first.text
    assert "page: runs 1-1 of 3, oldest first" in first.text

    second = await evals.call({**arguments, "export_after_run_id": runs[0].id}, host=fixture.host, caller=CALLER)
    following = ScoreExport.model_validate(second.structured).page
    assert following is not None and following.run_ids == [runs[1].id] and following.runs_before == 1


async def test_the_action_names_the_case_and_the_named_run_inside_a_run(
    evals: MountedTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = off_loop(ops_fixture)
    storage = fixture.host.eval_host.storage
    monkeypatch.setattr(reads, "EXPORT_PAGE_RESULTS", CEILING)
    big = off_loop(_seed_run, storage, 600, status="failed", scope_id=TOYHOST_SCOPE, cases=CEILING + 5)

    arguments = {"action": "scope_export", "export_run_ids": [big.id], "run_status": "all"}
    first = await evals.call(arguments, host=fixture.host, caller=CALLER)

    assert not first.is_error, first.text
    page = ScoreExport.model_validate(first.structured).page
    assert page is not None and page.next_after_case_id == f"tc-{CEILING - 1}"
    hint = (
        f"More: action='scope_export', export_after_run_id='{big.id}', export_after_case_id='tc-{CEILING - 1}', "
        f"export_run_ids=['{big.id}'], run_status='all'."
    )
    assert hint in first.text
    assert f"page: run 1 of 1, its cases 1-{CEILING} of {CEILING + 5}, oldest first" in first.text

    second = await evals.call(
        {**arguments, "export_after_run_id": big.id, "export_after_case_id": page.next_after_case_id},
        host=fixture.host,
        caller=CALLER,
    )
    following = ScoreExport.model_validate(second.structured).page
    assert following is not None and following.case_ids == [f"tc-{case}" for case in range(CEILING, CEILING + 5)]
    assert following.next_after_run_id is None and "More:" not in second.text
