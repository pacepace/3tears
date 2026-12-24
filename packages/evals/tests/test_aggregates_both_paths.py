"""The aggregates, the planning block and the regression watch's judged tiers answer alike on either read path.

Every aggregate reads through the reading seams (``EvalStorage.iter_result_readings`` and ``result_groups``), which
take the store's path when the store offers its narrowed and grouped reads
(:class:`~threetears.evals.schema.store_port.ResultReadings`) and the engine's otherwise. Each family is read over the
same documents twice, through the reference store as it is and through the same store with those reads hidden
(:class:`~packages.evals.tests.read_path_support.EngineOnlyStore`), and the outputs are compared byte for byte:

- **the aggregates:** ``pivot`` (every measure), ``history`` (every measure), ``frontier`` (with and without a bar),
  ``program_budget``, ``orphaned_runs`` and ``comparison_sets`` (whole and narrowed to a campaign);
- **the regression watch** on a step that regressed, so its judged tiers are read;
- **the planning block** a launch estimate carries (``detectable_effects``).

The read path is the one each ``eval.read_tier`` line names: always ``engine`` with the reads hidden.

The spend lenses fold figures read off a grouped read's values rather than hydrated results; their answers are held,
byte for byte, to the same lens folded over the scope's results read whole. Their grouped read asks for one group (no
``by``), so its values come in the read's order and no group order reaches the fold.
"""

from __future__ import annotations

import functools
import json
import logging
import re
from collections.abc import Mapping, Sequence
from itertools import zip_longest
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError

from threetears.evals.analysis import comparison_sets, orphaned_runs, program_budget
from threetears.evals.analysis import service as analysis_service
from threetears.evals.analysis.bundle.comparisons import planning_readings
from threetears.evals.analysis.lenses.comparison_sets import compute_comparison_sets
from threetears.evals.analysis.lenses.orphaned_runs import compute_orphaned_runs
from threetears.evals.analysis.lenses.program_budget import ResultSpend, compute_program_budget
from threetears.evals.kernel.errors import StorageError
from threetears.evals.kernel.result_reading import GroupsRead
from threetears.evals.kernel.storage import EvalStorage
from threetears.evals.run.reads import list_runs
from threetears.evals.schema.models import ClaimRescore, EvalResult, EvalRun
from threetears.evals.schema.store_port import DocumentStore, GroupMeasure
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import make_eval_result, make_eval_run, memory_storage
from packages.evals.tests.hot_path_support import (
    ARM_MODELS,
    CASES_PER_RUN,
    HOT_PATH_SCOPE,
    K_RUNS,
    hot_path_corpus,
)
from packages.evals.tests.read_path_support import EngineOnlyStore
from packages.evals.tests.test_result_reading_fields import (
    AGGREGATE_PIECES,
    ENRICHED_CASES,
    ENRICHED_SCOPE,
    REGRESSED_SCOPE,
    REPORT_NOW,
    WATCH_PIECE,
    Campaign,
    add_a_regressed_step,
    enrich,
    read_aggregates,
    read_planning,
    regressed_steps,
)

#: The logger the read-tier lines are written to.
LOGGER = "threetears.evals.analysis.reads"

#: Each campaign the aggregates are read over, by piece (:data:`AGGREGATE_PIECES`): the regressed campaign's family is
#: read without its lenses, so it is its regression watch's piece alone (:data:`WATCH_PIECE`).
AGGREGATE_READS = [
    *((name, piece) for name in ("scaled", "enriched") for piece in AGGREGATE_PIECES),
    ("regressed", WATCH_PIECE),
]

#: A read-tier line's lens and its path.
PATH = re.compile(r"eval\.read_tier lens=(?P<lens>\S+) .* path=(?P<path>\S+) store_calls=(?P<calls>\d+)")


@functools.cache
def built(name: str) -> tuple[Campaign, InMemoryDocumentStore]:
    """The campaign ``name`` and the reference store holding it, built once per process."""
    store = InMemoryDocumentStore()
    if name == "scaled":
        corpus = hot_path_corpus(scale=1, store=store)
        scope_id, cases = HOT_PATH_SCOPE, CASES_PER_RUN
    elif name == "regressed":
        corpus = hot_path_corpus(scale=1, scope_id=REGRESSED_SCOPE, store=store)
        add_a_regressed_step(corpus.host, REGRESSED_SCOPE)
        scope_id, cases = REGRESSED_SCOPE, CASES_PER_RUN
    elif name == "enriched":
        corpus = hot_path_corpus(scale=1, scope_id=ENRICHED_SCOPE, cases_per_run=ENRICHED_CASES, store=store)
        enrich(corpus.host, ENRICHED_SCOPE)
        scope_id, cases = ENRICHED_SCOPE, ENRICHED_CASES
    else:
        raise KeyError(name)
    read = Campaign(corpus.host, corpus.campaign.id, scope_id, corpus.template_ids[0], cases, K_RUNS, len(ARM_MODELS))
    return read, store


def on(read: Campaign, store: DocumentStore) -> Campaign:
    """``read`` with its host reading through ``store``."""
    return replace(read, host=replace(read.host, storage=EvalStorage(store)))


def both_paths(name: str) -> tuple[Campaign, Campaign]:
    """The campaign ``name`` read through its store as it is, and through the same store with its narrowed and grouped
    reads hidden (the engine's path)."""
    read, store = built(name)
    return on(read, store), on(read, EngineOnlyStore(store))


def paths_logged(caplog: pytest.LogCaptureFixture) -> set[str]:
    """Every read path the read-tier lines logged so far name."""
    return {match["path"] for record in caplog.records if (match := PATH.match(record.getMessage()))}


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(analysis_service, "utc_now_iso", lambda: REPORT_NOW)


class TestEveryFamilyAnswersAlikeOnEitherPath:
    # A piece of the family at a time (AGGREGATE_PIECES), so the pool spreads them: the family read without its lenses
    # (the regressed campaign's) is the watch's piece alone.
    @pytest.mark.parametrize(("name", "piece"), AGGREGATE_READS)
    def test_the_aggregates(self, name: str, piece: str, caplog: pytest.LogCaptureFixture) -> None:
        as_is, hidden = both_paths(name)
        steps = regressed_steps(as_is) if piece == WATCH_PIECE else []
        lenses = name != "regressed"

        with caplog.at_level(logging.INFO, logger=LOGGER):
            engine = read_aggregates(hidden, steps, lenses=lenses, piece=piece)
        engine_paths = paths_logged(caplog)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=LOGGER):
            stored = read_aggregates(as_is, steps, lenses=lenses, piece=piece)

        assert engine == stored
        assert engine_paths == {"engine"}, "with the store's narrowed reads hidden, every read is the engine's"
        assert paths_logged(caplog) == {"store"}, "one store, one path: the store's own, in every piece alike"
        if name == "regressed":
            assert steps, "a step regressed, so the watch read its judged tiers on it"

    @pytest.mark.parametrize("name", ("scaled", "enriched"))
    def test_the_planning_block(self, name: str) -> None:
        as_is, hidden = both_paths(name)

        engine = read_planning(hidden)

        assert json.loads(engine[0])["run_ids"], "the block read earlier runs"
        assert engine == read_planning(as_is)


class TestThePlanningReadDoesNotDependOnTheOrderAcrossRuns:
    """A store's own read may hand a set of runs' results out in its order, runs interleaved; the planning read
    groups by run itself, so the readings are the ones a read run by run gives."""

    @pytest.mark.parametrize("name", ("scaled", "enriched"))
    def test_interleaved_runs_plan_as_runs_read_one_after_another(self, name: str) -> None:
        read, _ = built(name)
        runs = [run for run in list_runs(read.host, read.scope_id) if run.template_id == read.template_id]
        readings = list(read.host.storage.iter_result_readings([run.id for run in runs], read.scope_id))
        by_run: dict[str, list[Any]] = {}
        for reading in readings:
            by_run.setdefault(reading.eval_run_id, []).append(reading)
        # Round robin over the runs, each run's own results kept in their order; and the runs named last first.
        interleaved = [reading for column in zip_longest(*by_run.values()) for reading in column if reading is not None]
        reversed_runs = [reading for run in reversed(runs) for reading in by_run.get(run.id, [])]

        expected = planning_readings(runs, readings, profile=read.host.profile)

        assert len({reading.eval_run_id for reading in interleaved[: len(by_run)]}) == len(by_run) > 1
        assert planning_readings(runs, interleaved, profile=read.host.profile) == expected
        assert planning_readings(runs, reversed_runs, profile=read.host.profile) == expected


def _lister(read: Campaign) -> Any:
    return lambda scope_id, **kwargs: list_runs(read.host, scope_id, **kwargs)


class TestTheSpendLensesFoldTheFiguresAsTheResultsFoldThem:
    """The spend lenses read figures off the store's rows, never hydrated, and answer exactly as the same lens folded
    over the results read whole."""

    @pytest.mark.parametrize("name", ("scaled", "enriched"))
    def test_program_budget(self, name: str) -> None:
        for read in both_paths(name):
            runs = list_runs(read.host, read.scope_id, include_archived=True)
            whole = compute_program_budget(runs, read.host.storage.query_eval_results(read.scope_id))

            answered = program_budget(read.host.storage, read.scope_id, list_runs=_lister(read))

            assert json.dumps(answered) == json.dumps(whole.model_dump(mode="json"))

    @pytest.mark.parametrize("name", ("scaled", "enriched"))
    def test_orphaned_runs(self, name: str) -> None:
        for read in both_paths(name):
            storage = read.host.storage
            runs = list_runs(read.host, read.scope_id, include_archived=True)
            claimed = [campaign.run_ids for campaign in storage.list_campaigns(read.scope_id)]
            whole = compute_orphaned_runs(runs, storage.query_eval_results(read.scope_id), claimed)

            answered = orphaned_runs(storage, read.scope_id, list_runs=_lister(read))

            assert json.dumps(answered) == json.dumps(whole.model_dump(mode="json"))

    def test_the_enriched_campaign_carries_rejudge_spend(self) -> None:
        read, _ = built("enriched")
        results = read.host.storage.query_eval_results(read.scope_id)

        assert any(rescore.cost_usd for result in results for rescore in result.judge_rescores), (
            "a re-judge's spend is folded, so the figures' re-judge column is read"
        )

    def test_the_spend_read_asks_for_one_group(self) -> None:
        read, store = built("enriched")
        storage = _RecordsGroupedReads(EvalStorage(store))

        program_budget(storage, read.scope_id, list_runs=_lister(read))

        assert storage.groupings == [
            (
                (),
                (
                    "eval_run_id",
                    "cost_usd",
                    "judge_rescores",
                    "cost_roles",
                    "claim_rescores",
                    "claim_regrades",
                    "schema_version",
                    "schema_minor",
                ),
            )
        ]
        # A re-judge's prose is never shipped to a lens that reads its spend alone (#1058), nor a claims re-judge's or
        # re-grade's usage rows.
        assert storage.narrowings == [
            {"judge_rescores": ["cannot_tell", "errors"], "claim_rescores": ["usage"], "claim_regrades": ["usage"]}
        ]


class TestComparisonSetsReadTheirWindowsAndBadgesOffReadings:
    @pytest.mark.parametrize("name", ("scaled", "enriched"))
    def test_as_from_the_results_read_whole(self, name: str) -> None:
        for read in both_paths(name):
            runs = list_runs(read.host, read.scope_id, status="completed")
            whole = compute_comparison_sets(
                runs, results=read.host.storage.query_eval_results(read.scope_id), profile=read.host.profile
            )

            answered = comparison_sets(
                read.host.storage, read.scope_id, list_runs=_lister(read), profile=read.host.profile
            )

            assert json.dumps(answered) == json.dumps(whole.model_dump(mode="json"))


class _RecordsGroupedReads:
    """The engine's storage, recording each grouped read's grouping and measure names; every other read passes."""

    def __init__(self, inner: EvalStorage) -> None:
        self._inner = inner
        self.groupings: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        #: Each grouped read's ``exclude_in_items``.
        self.narrowings: list[dict[str, list[str]]] = []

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
        self.groupings.append((tuple(by), tuple(measures)))
        self.narrowings.append({path: list(paths) for path, paths in exclude_in_items.items()})
        return self._inner.result_groups(run_ids, scope_id, by=by, measures=measures, exclude_in_items=exclude_in_items)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


#: The scope the spend refusals are read in.
REFUSED_SCOPE = "spend-refused"

#: One stored row's field set to a value a stored result's read refuses, by kind.
UNREADABLE: dict[str, tuple[str, Any]] = {
    "a negative spend": ("cost_usd", -1.0),
    "a role this build does not know": ("cost_roles", ["candidate", "no_such_role"]),
    "a re-judge missing its fields": ("judge_rescores", [{"cost_usd": 0.01}]),
    "a re-judge that is no object": ("judge_rescores", ["not a re-judge"]),
}


def _scope_with(
    field: str | None = None, value: Any = None
) -> tuple[EvalStorage, InMemoryDocumentStore, list[EvalRun]]:
    """A scope of two runs of two results each, one row's ``field`` overwritten in the store with ``value``."""
    storage, store = memory_storage()
    runs = []
    for index in range(2):
        run = make_eval_run(id=f"run-{index}", scope_id=REFUSED_SCOPE, created_at=f"2026-10-30T00:0{index}:00+00:00")
        storage.save_eval_run(run)
        runs.append(run)
        for case in range(2):
            storage.save_eval_result(
                make_eval_result(
                    id=f"{run.id}-{case}", eval_run_id=run.id, scope_id=REFUSED_SCOPE, test_case_id=f"c{case}"
                )
            )
    if field is not None:
        store.upsert(store.documents[(REFUSED_SCOPE, "run-1-0")] | {field: value})
    return storage, store, runs


def _refusal(read: Any) -> str:
    """The ``ValidationError`` ``read`` raises, as text."""
    with pytest.raises(ValidationError) as refused:
        read()
    return str(refused.value)


def _spend_lenses(storage: Any) -> dict[str, Any]:
    """Each spend lens over :data:`REFUSED_SCOPE`, read through ``storage``."""

    def lister(scope_id: str, **kwargs: Any) -> list[EvalRun]:
        return list(storage.query_eval_runs(scope_id))

    return {
        "program_budget": lambda: program_budget(storage, REFUSED_SCOPE, list_runs=lister),
        "orphaned_runs": lambda: orphaned_runs(storage, REFUSED_SCOPE, list_runs=lister),
    }


class TestTheSpendLensesRefuseARowAStoredReadRefuses:
    """The spend lenses read figures off the store's rows, never a hydrated result, and are refused by a row the
    stored read of results refuses, with the same ``ValidationError``, on either path."""

    @pytest.mark.parametrize("kind", sorted(UNREADABLE))
    def test_on_either_path(self, kind: str) -> None:
        storage, store, _ = _scope_with(*UNREADABLE[kind])
        before = _refusal(lambda: storage.query_eval_results(REFUSED_SCOPE))

        for path in (storage, EvalStorage(EngineOnlyStore(store))):
            for lens, call in _spend_lenses(path).items():
                assert _refusal(call) == before, (kind, lens)

    def test_a_scope_of_readable_rows_is_answered(self) -> None:
        storage, store, _ = _scope_with()

        for path in (storage, EvalStorage(EngineOnlyStore(store))):
            budget = _spend_lenses(path)["program_budget"]()
            assert [row["n_results"] for row in budget["runs"]] == [2, 2]
            assert json.dumps(budget) == json.dumps(
                compute_program_budget(
                    storage.query_eval_runs(REFUSED_SCOPE), storage.query_eval_results(REFUSED_SCOPE)
                ).model_dump(mode="json")
            )

    def test_a_claims_rejudges_spend_is_billed_on_either_path(self) -> None:
        """A re-judge of a result's claim criteria is spend paid after the run, recorded on the result alone: the
        budget bills it, priced or counted unpriced, read off the stored row as off the hydrated result."""
        storage, store, _ = _scope_with()
        result = storage.load_eval_result("run-1-0", REFUSED_SCOPE)
        assert result is not None
        rescores = [
            ClaimRescore(criteria=["c.claims"], prior={"c.claims": "cost_cap"}, judge_model="j", cost_usd=0.25),
            ClaimRescore(criteria=["c.claims"], prior={"c.claims": "unreadable"}, judge_model="j", cost_usd=None),
        ]
        storage.replace_eval_result(result.model_copy(update={"claim_rescores": rescores}), if_match=None)
        before = compute_program_budget(
            storage.query_eval_runs(REFUSED_SCOPE), storage.query_eval_results(REFUSED_SCOPE)
        )
        without = compute_program_budget(
            storage.query_eval_runs(REFUSED_SCOPE),
            [r.model_copy(update={"claim_rescores": []}) for r in storage.query_eval_results(REFUSED_SCOPE)],
        )

        assert before.rejudge_cost_usd == pytest.approx(without.rejudge_cost_usd + 0.25)
        assert before.total_cost_usd == pytest.approx(without.total_cost_usd + 0.25)
        assert before.n_unpriced == without.n_unpriced + 1, "an unpriced re-judge is counted, never $0"
        for path in (storage, EvalStorage(EngineOnlyStore(store))):
            assert json.dumps(_spend_lenses(path)["program_budget"]()) == json.dumps(before.model_dump(mode="json"))

    @pytest.mark.parametrize("version", (14, 16, None, "15"))
    def test_a_version_this_build_does_not_read(self, version: Any) -> None:
        _, store, _ = _scope_with()
        row = dict(store.documents[(REFUSED_SCOPE, "run-1-0")], schema_version=version)
        before = _refusal(lambda: EvalResult.from_dict(row))

        refused = _refusal(
            lambda: ResultSpend.of_stored(
                row["eval_run_id"],
                row["cost_usd"],
                row.get("judge_rescores"),
                row["cost_roles"],
                schema_version=version,
                schema_minor=row.get("schema_minor"),
            )
        )

        assert refused == before

    @pytest.mark.parametrize(
        ("field", "value"),
        (
            ("schema_version", 16),
            ("schema_version", 14),
            ("schema_version", None),
            ("schema_minor", -1),
            ("schema_minor", "11"),
        ),
    )
    def test_a_stored_row_at_a_version_this_build_does_not_read(self, field: str, value: Any) -> None:
        _, store, _ = _scope_with(field, value)
        before = _refusal(lambda: EvalResult.from_dict(dict(store.documents[(REFUSED_SCOPE, "run-1-0")])))

        for path in (EvalStorage(store), EvalStorage(EngineOnlyStore(store))):
            for lens, call in _spend_lenses(path).items():
                assert _refusal(call) == before, (field, value, lens)

    @pytest.mark.parametrize(("field", "value"), (("judge_rescores", None), ("schema_minor", None), ("cost_usd", None)))
    def test_a_null_reads_as_an_absent_field_where_a_results_read_refuses_it(self, field: str, value: Any) -> None:
        """A grouped read cannot tell a null from an absent field: an explicit null re-judge list or minor reads as
        absent, and an absent spend (null in the grouped read) as unpriced. No writer produces such a row."""
        _, store, _ = _scope_with()
        row = dict(store.documents[(REFUSED_SCOPE, "run-1-0")])
        stored = dict(row, **{field: value}) if field != "cost_usd" else {k: v for k, v in row.items() if k != field}
        _refusal(lambda: EvalResult.from_dict(stored))

        spend = ResultSpend.of_stored(
            row["eval_run_id"],
            None if field == "cost_usd" else row["cost_usd"],
            None if field == "judge_rescores" else row.get("judge_rescores"),
            row["cost_roles"],
            schema_version=row["schema_version"],
            schema_minor=None if field == "schema_minor" else row.get("schema_minor"),
        )

        assert spend.eval_run_id == row["eval_run_id"]
        if field == "cost_usd":
            assert spend.cost_usd is None, "unpriced"
        if field == "judge_rescores":
            assert spend.judge_rescores == ()

    def test_a_spend_stored_as_an_integer_is_read_as_the_float_a_result_holds(self) -> None:
        spend = ResultSpend.of_stored("run-0", 0, [], ["candidate"])

        assert spend.cost_usd == 0.0 and type(spend.cost_usd) is float


class TestAGroupedReadOutOfStepIsRefused:
    def test_columns_out_of_step(self) -> None:
        storage, _, _ = _scope_with()

        with pytest.raises(StorageError, match="out of step at result"):
            _spend_lenses(_SwapsOneColumn(storage))["program_budget"]()


class _SwapsOneColumn:
    """The engine's storage, answering a grouped read with its ``cost_usd`` column's first two rows swapped."""

    def __init__(self, inner: EvalStorage) -> None:
        self._inner = inner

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
        read = self._inner.result_groups(run_ids, scope_id, by=by, measures=measures, exclude_in_items=exclude_in_items)
        groups = [dict(group) for group in read.groups]
        column = list(groups[0]["cost_usd"])
        column[0], column[1] = column[1], column[0]
        groups[0]["cost_usd"] = column
        return GroupsRead(read.path, read.store_calls, groups)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
