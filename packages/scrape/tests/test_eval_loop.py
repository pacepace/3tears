"""Unit tests for threetears.scrape.eval_loop -- recipe reuse vs. re-trigger
threshold logic and LLM-judge candidate comparison.

Every LLM call is mocked at ``create_chat_model``. This package ships no
live-LLM or live-sidecar suite of its own; both belong to a consuming
application, which owns the API keys and the running container.

Both the candidate-generation call (extraction.py) and the judge call
(eval_loop.py) now funnel through the single shared
``threetears.scrape.llm_retry.create_chat_model`` -- tests that
need to return different fakes for the two calls dispatch on the ``purpose``
kwarg (``LlmPurpose.EXTRACTION`` vs ``LlmPurpose.UTILITY``) via
:func:`_dispatch_by_purpose`, rather than patching two separate module
namespaces.
"""

from __future__ import annotations

import functools
import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.models import LlmPurpose
from threetears.scrape.collections import ScrapeExtraction, ScrapeExtractionCollection, ScrapeRecipeCollection
from threetears.scrape.eval_loop import run_eval_loop, run_eval_loop_multi_row
from threetears.scrape.extraction import FieldSchema, NoticeDocument
from threetears.scrape.llm_retry import StructuredCallExhaustedError, StructuredCallTimeoutError

from packages.scrape.tests.structured_output_fakes import fake_structured_model

_test_config = DefaultCoreConfig()


@functools.cache
def get_registry() -> CollectionRegistry:
    # built on first use, inside a test, not at import: a registry mints its origin id from the clock and
    # randomness, which at import would count against every later test in the process
    return CollectionRegistry()


def get_config() -> DefaultCoreConfig:
    return _test_config


_PAGE_HTML = """
<html><body>
    <table class="warn-notices">
        <tr><td class="employer">Acme Corp</td><td class="count">42</td></tr>
    </table>
</body></html>
"""
_SCHEMA: FieldSchema = {"employer": str, "affected_count": int}
_WINNING_STRATEGY = {"employer": "td.employer", "affected_count": "td.count"}

_ROWS_PAGE_HTML = """
<html><body>
<table><tbody>
    <tr><td class="employer">Acme Corp</td><td class="count">42</td></tr>
    <tr><td class="employer">Beta LLC</td><td class="count">7</td></tr>
</tbody></table>
</body></html>
"""
_WINNING_ROW_STRATEGY = {
    "row_selector": "tbody tr",
    "field_selectors": {"employer": "td.employer", "affected_count": "td.count"},
}

# Text-block pages (regex strategy) -- no <table> at all, mirroring
# Pennsylvania's real WARN page shape (the live case that motivated the
# regex strategy): labeled fields, one per line, per record.
_TEXT_PAGE_HTML = """
<html><body><p>Acme Corp</p><p>AFFECTED: 42</p></body></html>
"""
_WINNING_REGEX_PATTERN = r"(?P<employer>[^\n]+)\nAFFECTED: (?P<affected_count>\d+)"

_TEXT_ROWS_PAGE_HTML = """
<html><body>
<p>Acme Corp</p><p>AFFECTED: 42</p>
<p>Beta LLC</p><p>AFFECTED: 7</p>
</body></html>
"""
_WINNING_REGEX_ROW_PATTERN = r"(?P<employer>[^\n]+)\nAFFECTED: (?P<affected_count>\d+)"


def _dispatch_by_purpose(extraction_model: object, judge_model: object) -> Callable[..., object]:
    """``create_chat_model`` side_effect: pick the extraction or judge fake by ``purpose``."""

    def _dispatch(*args: object, purpose: LlmPurpose | None = None, **kwargs: object) -> object:
        return extraction_model if purpose == LlmPurpose.EXTRACTION else judge_model

    return _dispatch


def _collections() -> tuple[ScrapeRecipeCollection, ScrapeExtractionCollection]:
    recipe_collection = ScrapeRecipeCollection(get_registry(), get_config(), nats_client=None)
    extraction_collection = ScrapeExtractionCollection(get_registry(), get_config(), nats_client=None)
    return recipe_collection, extraction_collection


class TestRunEvalLoopFirstRun:
    async def test_no_existing_recipe_generates_and_persists_winner(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"selectors": _WINNING_STRATEGY}]}
        judge_verdict = {
            "winning_candidate_index": 0,
            "reasoning": "matches page content",
            "field_confidences": {"employer": "confident"},
        }

        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": [{"employer": "Acme Corp", "affected_count": 42}]}
        assert extraction.extraction_recipe_id == "warn_act_ca"
        assert extraction.field_confidences == {"employer": "confident"}

        recipe = await recipe_collection.get("warn_act_ca")
        assert recipe is not None
        assert recipe.extraction_strategy == {"selectors": _WINNING_STRATEGY}
        assert recipe.consecutive_validation_failures == 0

    async def test_no_structurally_valid_candidates_persists_failed_no_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        # Every proposed selector matches nothing in the page.
        candidates = {"candidates": [{"selectors": {"employer": ".nope", "affected_count": ".also-nope"}}]}
        fake_extraction_model, _ = fake_structured_model(candidates)

        with patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_extraction_model):
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "failed"
        assert extraction.extraction_recipe_id is None
        assert await recipe_collection.get("warn_act_ca") is None

    async def test_judge_picks_no_winner_persists_needs_review_no_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"selectors": _WINNING_STRATEGY}]}
        judge_verdict = {"winning_candidate_index": None, "reasoning": "none of these look right"}

        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "needs_review"
        assert extraction.extraction_recipe_id is None
        assert extraction.field_confidences is None  # the judge answered; nothing failed
        assert await recipe_collection.get("warn_act_ca") is None

    async def test_judge_failure_degrades_to_needs_review_not_a_crash(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"selectors": _WINNING_STRATEGY}]}
        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(side_effect=RuntimeError("boom"))

        with (
            patch(
                "threetears.scrape.llm_retry.create_chat_model",
                side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
            ),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
        ):
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "needs_review"
        # Distinguishable from a judge that confirmed none: the row says it could not be asked.
        assert extraction.field_confidences == {"judge_failure": "RuntimeError: boom"}


class TestRunEvalLoopRecipeReuse:
    async def test_healthy_recipe_reused_without_any_llm_call(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_ca",
                "extraction_strategy": {"selectors": _WINNING_STRATEGY},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": [{"employer": "Acme Corp", "affected_count": 42}]}
        assert extraction.extraction_recipe_id == "warn_act_ca"

        recipe = await recipe_collection.get("warn_act_ca")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 0

    async def test_below_threshold_failure_keeps_recipe_and_increments_counter(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_ca",
                # A selector that no longer matches the (changed) page -- simulates
                # a site markup change without yet crossing the failure threshold.
                "extraction_strategy": {"selectors": {"employer": ".gone", "affected_count": ".also-gone"}},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                failure_threshold=3,
            )

        create_model.assert_not_called()  # still below threshold -- no regeneration yet
        assert extraction.validation_status == "failed"
        assert extraction.extraction_recipe_id == "warn_act_ca"

        recipe = await recipe_collection.get("warn_act_ca")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 1
        assert recipe.extraction_strategy == {"selectors": {"employer": ".gone", "affected_count": ".also-gone"}}

    async def test_threshold_crossed_triggers_regeneration(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_ca",
                "extraction_strategy": {"selectors": {"employer": ".gone"}},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 3,  # already at the default threshold
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        candidates = {"candidates": [{"selectors": _WINNING_STRATEGY}]}
        judge_verdict = {"winning_candidate_index": 0, "reasoning": "matches page content"}
        fake_extraction_model, extraction_ainvoke = fake_structured_model(candidates)
        fake_judge_model, judge_ainvoke = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                failure_threshold=3,
            )

        assert extraction_ainvoke.await_count == 1
        assert judge_ainvoke.await_count == 1
        assert extraction.validation_status == "validated"

        recipe = await recipe_collection.get("warn_act_ca")
        assert recipe is not None
        assert recipe.extraction_strategy == {"selectors": _WINNING_STRATEGY}
        assert recipe.consecutive_validation_failures == 0

    async def test_second_run_against_same_healthy_recipe_reuses_it_again(self) -> None:
        """The build plan's own acceptance criteria: a second run against the
        same page reuses the recipe rather than re-invoking candidate generation."""
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"selectors": _WINNING_STRATEGY}]}
        judge_verdict = {"winning_candidate_index": 0, "reasoning": "matches"}
        fake_extraction_model, extraction_ainvoke = fake_structured_model(candidates)
        fake_judge_model, judge_ainvoke = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            first = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )
            second = await run_eval_loop(
                "warn_act_ca",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction_ainvoke.await_count == 1  # candidate generation ran exactly once
        assert judge_ainvoke.await_count == 1  # judge ran exactly once
        assert first.id != second.id  # two distinct fetch rows
        assert first.structured_fields == second.structured_fields
        assert second.extraction_recipe_id == "warn_act_ca"


# ===========================================================================
# run_eval_loop_multi_row -- many records per page, not one
# ===========================================================================


class TestRunEvalLoopMultiRowFirstRun:
    async def test_no_existing_recipe_generates_and_persists_every_row(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{**_WINNING_ROW_STRATEGY}]}
        judge_verdict = {
            "winning_candidate_index": 0,
            "reasoning": "matches page content",
            "field_confidences": {"employer": "confident"},
        }
        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {
            "records": [
                {"employer": "Acme Corp", "affected_count": 42},
                {"employer": "Beta LLC", "affected_count": 7},
            ]
        }
        assert extraction.extraction_recipe_id == "warn_act_md"
        assert extraction.field_confidences == {"employer": "confident"}

        recipe = await recipe_collection.get("warn_act_md")
        assert recipe is not None
        assert recipe.extraction_strategy == _WINNING_ROW_STRATEGY
        assert recipe.consecutive_validation_failures == 0

    async def test_no_structurally_valid_candidates_persists_failed_no_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"row_selector": ".nope", "field_selectors": {"employer": ".also-nope"}}]}
        fake_extraction_model, _ = fake_structured_model(candidates)

        with patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_extraction_model):
            extraction = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}
        assert extraction.extraction_recipe_id is None
        assert await recipe_collection.get("warn_act_md") is None

    async def test_judge_picks_no_winner_surfaces_best_row_count_candidate(self) -> None:
        """Unlike the single-record path, "best" has a real comparable signal
        here (row count captured), not just "first proposed"."""
        recipe_collection, extraction_collection = _collections()
        candidates = {
            "candidates": [
                # This one only captures 1 of the 2 real rows (employer selector too narrow).
                {"row_selector": "tbody tr", "field_selectors": {"employer": "td.employer:-soup-contains('Acme')"}},
                {**_WINNING_ROW_STRATEGY},
            ]
        }
        judge_verdict = {"winning_candidate_index": None, "reasoning": "none of these look right"}
        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction.validation_status == "needs_review"
        assert extraction.extraction_recipe_id is None
        # The 2-row candidate won on row count, not the 1-row candidate.
        assert len(extraction.structured_fields["records"]) == 2
        assert await recipe_collection.get("warn_act_md") is None


class TestRunEvalLoopMultiRowRecipeReuse:
    async def test_healthy_recipe_reused_without_any_llm_call(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_md",
                "extraction_strategy": _WINNING_ROW_STRATEGY,
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "validated"
        assert len(extraction.structured_fields["records"]) == 2

        recipe = await recipe_collection.get("warn_act_md")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 0

    async def test_below_threshold_failure_keeps_recipe_and_increments_counter(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_md",
                # Selectors that no longer match the (changed) page.
                "extraction_strategy": {"row_selector": "tbody tr", "field_selectors": {"employer": ".gone"}},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                failure_threshold=3,
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}

        recipe = await recipe_collection.get("warn_act_md")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 1

    async def test_threshold_crossed_triggers_regeneration(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_md",
                "extraction_strategy": {"row_selector": "tbody tr", "field_selectors": {"employer": ".gone"}},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 3,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        candidates = {"candidates": [{**_WINNING_ROW_STRATEGY}]}
        judge_verdict = {"winning_candidate_index": 0, "reasoning": "matches page content"}
        fake_extraction_model, extraction_ainvoke = fake_structured_model(candidates)
        fake_judge_model, judge_ainvoke = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                failure_threshold=3,
            )

        assert extraction_ainvoke.await_count == 1
        assert judge_ainvoke.await_count == 1
        assert extraction.validation_status == "validated"

        recipe = await recipe_collection.get("warn_act_md")
        assert recipe is not None
        assert recipe.extraction_strategy == _WINNING_ROW_STRATEGY
        assert recipe.consecutive_validation_failures == 0

    async def test_second_run_against_same_healthy_recipe_reuses_it_again(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{**_WINNING_ROW_STRATEGY}]}
        judge_verdict = {"winning_candidate_index": 0, "reasoning": "matches"}
        fake_extraction_model, extraction_ainvoke = fake_structured_model(candidates)
        fake_judge_model, judge_ainvoke = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            first = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )
            second = await run_eval_loop_multi_row(
                "warn_act_md",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )

        assert extraction_ainvoke.await_count == 1
        assert judge_ainvoke.await_count == 1
        assert first.id != second.id
        assert first.structured_fields == second.structured_fields


# ===========================================================================
# Regex/text-block strategy (2026-07-14) -- strategy_type="regex". Same
# propose -> structurally-validate -> judge -> persist cycle as the CSS
# tests above, mirrored exactly, just against a text-block page shape with
# no <table> at all (Pennsylvania's real WARN page is the concrete driver:
# fields all present, but as a text-block list, so the CSS candidate
# generator had no strategy shape it could even attempt). The judge step
# itself is unmodified/
# shared code, already covered by the CSS tests above.
# ===========================================================================


class TestRunEvalLoopRegexStrategyFirstRun:
    async def test_no_existing_recipe_generates_and_persists_winner(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": _WINNING_REGEX_PATTERN}]}
        judge_verdict = {
            "winning_candidate_index": 0,
            "reasoning": "matches page content",
            "field_confidences": {"employer": "confident"},
        }
        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop(
                "warn_act_pa",
                _TEXT_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": [{"employer": "Acme Corp", "affected_count": 42}]}
        assert extraction.extraction_recipe_id == "warn_act_pa"
        assert extraction.field_confidences == {"employer": "confident"}

        recipe = await recipe_collection.get("warn_act_pa")
        assert recipe is not None
        assert recipe.extraction_strategy == {"pattern": _WINNING_REGEX_PATTERN}
        assert recipe.consecutive_validation_failures == 0

    async def test_no_structurally_valid_candidates_persists_failed_no_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": r"NOPE: (?P<employer>x)(?P<affected_count>x)"}]}
        fake_extraction_model, _ = fake_structured_model(candidates)

        with patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_extraction_model):
            extraction = await run_eval_loop(
                "warn_act_pa",
                _TEXT_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        assert extraction.validation_status == "failed"
        assert extraction.extraction_recipe_id is None
        assert await recipe_collection.get("warn_act_pa") is None

    async def test_invalid_regex_pattern_is_rejected_not_a_crash(self) -> None:
        """A malformed pattern (unbalanced parens) must fail structural
        validation cleanly, not raise out of the eval loop."""
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": r"(?P<employer>["}]}
        fake_extraction_model, _ = fake_structured_model(candidates)

        with patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_extraction_model):
            extraction = await run_eval_loop(
                "warn_act_pa",
                _TEXT_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        assert extraction.validation_status == "failed"


class TestRunEvalLoopRegexStrategyRecipeReuse:
    async def test_healthy_recipe_reused_without_any_llm_call(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_pa",
                "extraction_strategy": {"pattern": _WINNING_REGEX_PATTERN},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop(
                "warn_act_pa",
                _TEXT_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": [{"employer": "Acme Corp", "affected_count": 42}]}

    async def test_below_threshold_failure_keeps_recipe_and_increments_counter(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_pa",
                "extraction_strategy": {"pattern": r"GONE: (?P<employer>x)(?P<affected_count>x)"},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop(
                "warn_act_pa",
                _TEXT_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
                failure_threshold=3,
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "failed"

        recipe = await recipe_collection.get("warn_act_pa")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 1


class TestRunEvalLoopMultiRowRegexStrategyFirstRun:
    async def test_no_existing_recipe_generates_and_persists_every_row(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": _WINNING_REGEX_ROW_PATTERN}]}
        judge_verdict = {
            "winning_candidate_index": 0,
            "reasoning": "matches page content",
            "field_confidences": {"employer": "confident"},
        }
        fake_extraction_model, _ = fake_structured_model(candidates)
        fake_judge_model, _ = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_pa",
                _TEXT_ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {
            "records": [
                {"employer": "Acme Corp", "affected_count": 42},
                {"employer": "Beta LLC", "affected_count": 7},
            ]
        }
        assert extraction.extraction_recipe_id == "warn_act_pa"

        recipe = await recipe_collection.get("warn_act_pa")
        assert recipe is not None
        assert recipe.extraction_strategy == {"pattern": _WINNING_REGEX_ROW_PATTERN}

    async def test_no_structurally_valid_candidates_persists_failed_no_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": r"NOPE: (?P<employer>x)(?P<affected_count>x)"}]}
        fake_extraction_model, _ = fake_structured_model(candidates)

        with patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_extraction_model):
            extraction = await run_eval_loop_multi_row(
                "warn_act_pa",
                _TEXT_ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}
        assert extraction.extraction_recipe_id is None


class TestRunEvalLoopMultiRowRegexStrategyRecipeReuse:
    async def test_healthy_recipe_reused_without_any_llm_call(self) -> None:
        recipe_collection, extraction_collection = _collections()
        recipe_entity = recipe_collection.create(
            {
                "target_id": "warn_act_pa",
                "extraction_strategy": {"pattern": _WINNING_REGEX_ROW_PATTERN},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
        await recipe_collection.save_entity(recipe_entity)

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop_multi_row(
                "warn_act_pa",
                _TEXT_ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "validated"
        assert len(extraction.structured_fields["records"]) == 2

    async def test_second_run_against_same_healthy_recipe_reuses_it_again(self) -> None:
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": _WINNING_REGEX_ROW_PATTERN}]}
        judge_verdict = {"winning_candidate_index": 0, "reasoning": "matches"}
        fake_extraction_model, extraction_ainvoke = fake_structured_model(candidates)
        fake_judge_model, judge_ainvoke = fake_structured_model(judge_verdict)

        with patch(
            "threetears.scrape.llm_retry.create_chat_model",
            side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
        ):
            first = await run_eval_loop_multi_row(
                "warn_act_pa",
                _TEXT_ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )
            second = await run_eval_loop_multi_row(
                "warn_act_pa",
                _TEXT_ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )

        assert extraction_ainvoke.await_count == 1
        assert judge_ainvoke.await_count == 1
        assert first.id != second.id
        assert first.structured_fields == second.structured_fields
        assert second.extraction_recipe_id == "warn_act_pa"


# ===========================================================================
# run_eval_loop_multi_row -- strategy_type="per_document"
# ===========================================================================

_NOTICES_PAGE_HTML = """
<html><body>
<div class="notice"><p>Acme Corp</p><p>We will terminate 42 employees on July 1.</p></div>
<div class="notice"><p>Beta LLC</p><p>7 positions eliminated effective August 15.</p></div>
</body></html>
"""


class TestRunEvalLoopMultiRowPerDocumentStrategy:
    """Holds the extraction (extract_fields_directly_chunked, patched on the eval_loop module)
    and the judge (an injected ``document_judge``) at their function boundaries, not the deep
    create_chat_model level -- these tests exercise per-document ROUTING/aggregation
    logic; extraction's and the default judge's own behaviour get their own dedicated
    tests in test_extraction.py and TestJudgeOneDocumentExtraction below."""

    async def test_extracts_one_confirmed_record_per_document(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()

        async def fake_extract(text: str, schema: FieldSchema, *, model_id: str, api_key: str) -> dict[str, Any]:
            return (
                {"employer": "Acme Corp", "affected_count": 42}
                if "Acme" in text
                else {"employer": "Beta LLC", "affected_count": 7}
            )

        judge_mock = AsyncMock(return_value=True)

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", fake_extract),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_wv",
                _NOTICES_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=judge_mock,
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {
            "records": [
                {"employer": "Acme Corp", "affected_count": 42},
                {"employer": "Beta LLC", "affected_count": 7},
            ]
        }
        assert extraction.extraction_recipe_id == "warn_act_wv"
        assert judge_mock.await_count == 2

    async def test_a_judge_rejected_record_is_dropped_even_though_structurally_complete(self) -> None:
        """The whole point of the per-document grounding check: a well-typed,
        complete-looking extraction that the judge says is wrong/hallucinated must
        never count as a real record."""
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        single_notice_html = '<html><body><div class="notice"><p>Acme Corp</p></div></body></html>'

        async def fake_extract(text: str, schema: FieldSchema, *, model_id: str, api_key: str) -> dict[str, Any]:
            return {"employer": "Acme Corp", "affected_count": 42}

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", fake_extract),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_wv",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=False),
            )

        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}

    async def test_second_run_always_calls_the_llm_again_no_caching(self) -> None:
        """Unlike css/regex, a healthy "recipe" (there isn't a reusable one) never
        skips the LLM call -- every document, every poll, gets its own fresh call."""
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        single_notice_html = '<html><body><div class="notice"><p>Acme Corp</p></div></body></html>'
        extract_mock = AsyncMock(return_value={"employer": "Acme Corp", "affected_count": 42})

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", extract_mock),
        ):
            await run_eval_loop_multi_row(
                "warn_act_wv",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
            )
            await run_eval_loop_multi_row(
                "warn_act_wv",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
            )

        assert extract_mock.await_count == 2

    async def test_a_document_missing_a_required_field_is_dropped_without_spending_a_judge_call(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        # affected_count missing (None) -- all-or-nothing, this record must not appear.
        extract_mock = AsyncMock(return_value={"employer": "Acme Corp"})
        judge_mock = AsyncMock(return_value=True)
        single_notice_html = '<html><body><div class="notice"><p>Acme Corp</p></div></body></html>'

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", extract_mock),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_wv",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=judge_mock,
            )

        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}
        assert extraction.extraction_recipe_id is None
        judge_mock.assert_not_called()

    async def test_no_notice_divs_found_persists_failed_not_a_crash(self) -> None:
        recipe_collection, extraction_collection = _collections()

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            extraction = await run_eval_loop_multi_row(
                "warn_act_wv",
                "<html><body>no notices here</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
            )

        create_model.assert_not_called()
        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}

    async def test_one_document_with_nothing_extracted_does_not_sink_the_others(self) -> None:
        """A document the extractor reads no fields from yields no record; the others still count.

        The extractor answers a document with nothing in it with ``{}``. It never answers
        ``None``: a call that fails every attempt raises, and fails the poll
        (``TestAModelOutageIsNotRecordedAsAnExtraction``).
        """
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()

        async def fake_extract(text: str, schema: FieldSchema, *, model_id: str, api_key: str) -> dict[str, Any]:
            if "Acme" in text:
                return {}
            return {"employer": "Beta LLC", "affected_count": 7}

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", fake_extract),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_wv",
                _NOTICES_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": [{"employer": "Beta LLC", "affected_count": 7}]}

    async def test_one_document_hanging_past_the_deadline_does_not_block_the_others(self) -> None:
        """Live-reproduced against a real document: the underlying chat client can hang well
        past its own per-attempt timeout with zero further retry activity -- a real
        West Virginia document reproduced this directly. asyncio.wait_for's outer
        deadline (per_document_deadline_seconds) is what actually bounds it, not
        extract_fields_directly_chunked's own timeout/attempts alone.

        Isolation bounds the wait, not the outcome: the other document still runs to
        completion, and the stuck one is then a failed call, raised after the batch -- never
        a "validated" row silently missing a document."""
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        finished: list[str] = []
        deadline = 0.5
        stuck_deadline_fired = asyncio.Event()

        async def fake_extract_chunked(
            text: str, schema: FieldSchema, *, model_id: str, api_key: str
        ) -> dict[str, Any]:
            if "Acme" in text:
                # Simulates the live-reproduced hang: it never returns on its own, and only
                # asyncio.wait_for's outer deadline ends it, by cancelling it.
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    stuck_deadline_fired.set()
                    raise
            # Half the deadline: this call keeps the other half in hand, and the judge that
            # follows starts its own deadline half a deadline after the stuck document's began.
            await asyncio.sleep(deadline / 2)
            return {"employer": "Beta LLC", "affected_count": 7}

        async def slow_judge(
            document: NoticeDocument,
            extracted: dict[str, Any],
            schema: FieldSchema,
            *,
            api_key: str,
            judge_model_id: str,
        ) -> bool:
            # Recorded only once the stuck document's deadline has fired -- an event, not a
            # timing guess -- so it proves the hang did not stop the rest of the batch. The wait
            # is about half of this call's own deadline, so neither call's margin is scheduler
            # jitter: each has half the deadline to spare.
            await stuck_deadline_fired.wait()
            finished.append(document.text)
            return True

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", fake_extract_chunked),
            pytest.raises(StructuredCallTimeoutError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_act_wv_hang",
                _NOTICES_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=slow_judge,
                per_document_deadline_seconds=deadline,
            )

        assert exc_info.value.deadline_seconds == deadline
        assert exc_info.value.log_label == "scrape direct per-document field extraction"
        assert isinstance(exc_info.value.last_error, TimeoutError)
        assert len(finished) == 1 and "Beta" in finished[0], "the hang stopped the other document"
        assert await _rows_for(extraction_collection, "warn_act_wv_hang") == []
        assert await recipe_collection.get("warn_act_wv_hang") is None

    async def test_a_hanging_judge_call_is_bounded_the_same_as_a_hanging_extraction(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        single_notice_html = '<html><body><div class="notice"><p>Acme Corp</p></div></body></html>'

        async def hanging_judge(
            document: NoticeDocument,
            extracted: dict[str, Any],
            schema: FieldSchema,
            *,
            api_key: str,
            judge_model_id: str,
        ) -> bool:
            await asyncio.sleep(1)
            raise AssertionError("should have been cancelled by the outer deadline")

        with (
            patch.object(
                eval_loop_module,
                "extract_fields_directly_chunked",
                AsyncMock(return_value={"employer": "Acme Corp", "affected_count": 42}),
            ),
            pytest.raises(StructuredCallTimeoutError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_act_wv_judge_hang",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=hanging_judge,
                per_document_deadline_seconds=0.05,
            )

        assert exc_info.value.log_label == "scrape per-document judge"
        assert await _rows_for(extraction_collection, "warn_act_wv_judge_hang") == []
        assert await recipe_collection.get("warn_act_wv_judge_hang") is None

    async def test_consecutive_failures_tracked_on_the_marker_recipe(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        single_notice_html = '<html><body><div class="notice"><p>Acme Corp</p></div></body></html>'

        with (
            patch.object(
                eval_loop_module, "extract_fields_directly_chunked", AsyncMock(return_value={"employer": "Acme Corp"})
            ),
        ):
            await run_eval_loop_multi_row(
                "warn_act_wv",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
            )
            await run_eval_loop_multi_row(
                "warn_act_wv",
                single_notice_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
            )

        recipe = await recipe_collection.get("warn_act_wv")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 2
        assert recipe.extraction_strategy == {"strategy": "per_document"}


# ===========================================================================
# run_eval_loop_multi_row -- per_document routing by document shape
# ===========================================================================

_MIXED_SHAPE_PAGE_HTML = """
<html><body>
<div class="notice" data-was-ocr="false"><p>Acme Corp born-digital</p></div>
<div class="notice" data-was-ocr="true"><p>ignored ocr text</p><img class="ocr-page-image" data-page="0" src="data:image/png;base64,ZmFrZS1wbmc="></div>
</body></html>
"""


class TestRunEvalLoopMultiRowVisionRouting:
    async def test_scanned_document_routes_to_vision_born_digital_routes_to_text(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        text_calls: list[str] = []
        vision_calls: list[list[bytes]] = []

        async def fake_text(text: str, schema: FieldSchema, *, model_id: str, api_key: str) -> dict[str, Any]:
            text_calls.append(text)
            return {"employer": "Acme Corp", "affected_count": 1}

        async def fake_vision(images: list[bytes], schema: FieldSchema, *, api_key: str) -> dict[str, Any]:
            vision_calls.append(images)
            return {"employer": "Scanned Co", "affected_count": 2}

        judge_calls: list[bool] = []

        async def fake_judge(
            document: NoticeDocument,
            extracted: dict[str, Any],
            schema: FieldSchema,
            *,
            api_key: str,
            judge_model_id: str,
        ) -> bool:
            judge_calls.append(document.was_ocr)
            return True

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", fake_text),
            patch.object(eval_loop_module, "extract_fields_from_images", fake_vision),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_hi",
                _MIXED_SHAPE_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=fake_judge,
            )

        assert len(text_calls) == 1
        assert len(vision_calls) == 1
        assert vision_calls[0] == [b"fake-png"]
        assert sorted(judge_calls) == [False, True]  # judged once per document, matching its own was_ocr
        assert extraction.validation_status == "validated"
        records = extraction.structured_fields["records"]
        assert {"employer": "Acme Corp", "affected_count": 1} in records
        assert {"employer": "Scanned Co", "affected_count": 2} in records

    async def test_a_hanging_vision_call_is_bounded_the_same_as_a_hanging_text_call(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        single_scanned_html = (
            '<html><body><div class="notice" data-was-ocr="true">'
            '<img class="ocr-page-image" data-page="0" src="data:image/png;base64,ZmFrZS1wbmc=">'
            "</div></body></html>"
        )

        async def hanging_vision(images: list[bytes], schema: FieldSchema, *, api_key: str) -> dict[str, Any]:
            await asyncio.sleep(1)
            raise AssertionError("should have been cancelled by the outer deadline")

        with (
            patch.object(eval_loop_module, "extract_fields_from_images", hanging_vision),
            pytest.raises(StructuredCallTimeoutError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_act_hi_hang",
                single_scanned_html,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
                per_document_deadline_seconds=0.05,
            )

        assert exc_info.value.log_label == "scrape vision per-document field extraction"
        assert await _rows_for(extraction_collection, "warn_act_hi_hang") == []


class TestRunEvalLoopMultiRowVisionStrategy:
    """Mocks at the extract_page_images / extract_multi_row_fields_from_images function
    boundary, with the judge an injected multi_row_judge, same mocking-pattern-evolution
    lesson as TestRunEvalLoopMultiRowPerDocumentStrategy -- these tests exercise
    multi_row_vision's own ROUTING/aggregation/validation_status logic; extraction's
    and the judge's own internals get their own dedicated unit tests below and in
    test_extraction.py."""

    async def test_all_records_confirmed_is_validated(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        records = [
            {"employer": "Acme Corp", "affected_count": 42},
            {"employer": "Beta LLC", "affected_count": 7},
        ]

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", AsyncMock(return_value=records)),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>irrelevant, extract_page_images is mocked</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=AsyncMock(return_value={0, 1}),
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": records}
        assert extraction.extraction_recipe_id == "warn_act_nv"

    async def test_some_records_rejected_is_needs_review_not_silently_validated(self) -> None:
        """The real teeth of the multi-row grounding requirement: a 17-row table
        that's 15/17 right must never look identical to a 17/17 clean pass."""
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        records = [
            {"employer": "Acme Corp", "affected_count": 42},
            {"employer": "Wrong Row", "affected_count": 999},
            {"employer": "Beta LLC", "affected_count": 7},
        ]

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", AsyncMock(return_value=records)),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=AsyncMock(return_value={0, 2}),
            )

        assert extraction.validation_status == "needs_review"
        assert extraction.structured_fields == {
            "records": [
                {"employer": "Acme Corp", "affected_count": 42},
                {"employer": "Beta LLC", "affected_count": 7},
            ]
        }
        # the rejected row is dropped, never persisted as if it were correct
        assert {"employer": "Wrong Row", "affected_count": 999} not in extraction.structured_fields["records"]

    async def test_zero_records_confirmed_is_failed(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        records = [{"employer": "Acme Corp", "affected_count": 42}]

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", AsyncMock(return_value=records)),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=AsyncMock(return_value=set()),
            )

        assert extraction.validation_status == "failed"
        assert extraction.structured_fields == {"records": []}

    async def test_no_page_images_fails_without_calling_extraction_or_judge(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        extract_mock = AsyncMock()
        judge_mock = AsyncMock()

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: []),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", extract_mock),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>no images here</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=judge_mock,
            )

        assert extraction.validation_status == "failed"
        extract_mock.assert_not_called()
        judge_mock.assert_not_called()

    async def test_no_page_images_still_persists_a_recipe_bumping_the_failure_counter(self) -> None:
        """Independent-review finding: the zero-images early return skipped
        _save_recipe entirely, contradicting this strategy's own claim to persist
        a marker recipe for the same operational-observability reason per_document
        does (consecutive_validation_failures must advance on every real failure,
        not just extraction/judge failures downstream of a successful image find)."""
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()

        with patch.object(eval_loop_module, "extract_page_images", lambda html: []):
            await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>no images here</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
            )

        recipe = await recipe_collection.get("warn_act_nv")
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 1

    async def test_a_record_missing_a_required_field_is_dropped_before_spending_a_judge_call(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        records = [
            {"employer": "Acme Corp", "affected_count": 42},
            {"employer": "Incomplete Row"},  # missing affected_count
        ]
        judge_mock = AsyncMock(return_value={0})

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", AsyncMock(return_value=records)),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=judge_mock,
            )

        assert extraction.validation_status == "validated"
        assert extraction.structured_fields == {"records": [{"employer": "Acme Corp", "affected_count": 42}]}
        # only the one complete record was ever handed to the judge
        judge_mock.assert_awaited_once()
        assert judge_mock.await_args is not None
        assert judge_mock.await_args.args[1] == [{"employer": "Acme Corp", "affected_count": 42}]

    async def test_extraction_returning_none_is_failed_not_a_crash(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        judge_mock = AsyncMock()

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", AsyncMock(return_value=None)),
        ):
            extraction = await run_eval_loop_multi_row(
                "warn_act_nv",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=judge_mock,
            )

        assert extraction.validation_status == "failed"
        judge_mock.assert_not_called()

    async def test_a_hanging_extraction_call_is_bounded_and_moves_no_counter(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        recipe = recipe_collection.create(
            {
                "target_id": "warn_act_nv_hang",
                "extraction_strategy": {"strategy": "multi_row_vision"},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 1,
            }
        )
        await recipe_collection.save_entity(recipe)

        async def hanging_extraction(images: list[bytes], schema: FieldSchema, *, api_key: str) -> list[dict[str, Any]]:
            await asyncio.sleep(1)
            raise AssertionError("should have been cancelled by the outer deadline")

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", hanging_extraction),
            pytest.raises(StructuredCallTimeoutError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_act_nv_hang",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_vision_deadline_seconds=0.05,
            )

        assert exc_info.value.log_label == "scrape multi-row vision extraction"
        assert exc_info.value.deadline_seconds == 0.05
        assert await _rows_for(extraction_collection, "warn_act_nv_hang") == []
        stored = await recipe_collection.get("warn_act_nv_hang")
        assert stored is not None
        assert stored.consecutive_validation_failures == 1

    async def test_a_hanging_judge_call_is_bounded_and_fails_the_poll(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        records = [{"employer": "Acme Corp", "affected_count": 42}]

        async def hanging_judge(
            images: list[bytes], records: list[dict[str, Any]], schema: FieldSchema, *, api_key: str
        ) -> set[int]:
            await asyncio.sleep(1)
            raise AssertionError("should have been cancelled by the outer deadline")

        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch.object(eval_loop_module, "extract_multi_row_fields_from_images", AsyncMock(return_value=records)),
            pytest.raises(StructuredCallTimeoutError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_act_nv_judge_hang",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
                multi_row_judge=hanging_judge,
                multi_row_vision_deadline_seconds=0.05,
            )

        assert exc_info.value.log_label == "scrape multi-row judge"
        assert await _rows_for(extraction_collection, "warn_act_nv_judge_hang") == []
        assert await recipe_collection.get("warn_act_nv_judge_hang") is None


# ===========================================================================
# the per_document grounding judge -- the default document_judge, driven through
# run_eval_loop_multi_row with the extraction held and only the judge's model faked
# ===========================================================================

_TEXT_DOCUMENT_HTML = '<html><body><div class="notice"><p>Acme Corp letter text</p></div></body></html>'
_SCANNED_DOCUMENT_HTML = (
    '<html><body><div class="notice" data-was-ocr="true">'
    '<img class="ocr-page-image" data-page="0" src="data:image/png;base64,ZmFrZS1wbmc=">'
    "</div></body></html>"
)
_EXTRACTED = {"employer": "Acme Corp", "affected_count": 42}


async def _judge_one_document(
    html: str, fake_model: object, *, judge_model_id: str = "deepseek/deepseek-chat-v3-0324"
) -> tuple[ScrapeExtraction, MagicMock]:
    """Run one per_document poll over *html* whose extraction always yields :data:`_EXTRACTED`,
    with the default judge asking *fake_model*. Returns the persisted extraction and the
    ``create_chat_model`` mock, which only the judge reaches."""
    import threetears.scrape.eval_loop as eval_loop_module

    recipe_collection, extraction_collection = _collections()
    with (
        patch.object(eval_loop_module, "extract_fields_directly_chunked", AsyncMock(return_value=dict(_EXTRACTED))),
        patch.object(eval_loop_module, "extract_fields_from_images", AsyncMock(return_value=dict(_EXTRACTED))),
        patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_model) as create_model,
        patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
    ):
        extraction = await run_eval_loop_multi_row(
            "warn_act_judge",
            html,
            "https://example.gov/warn",
            _SCHEMA,
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            api_key="k",
            judge_model_id=judge_model_id,
            strategy_type="per_document",
        )
    return extraction, create_model


class TestJudgeOneDocumentExtraction:
    async def test_confirmed_verdict_keeps_the_record(self) -> None:
        verdict = {"winning_candidate_index": 0, "reasoning": "matches the document"}
        fake_model, ainvoke_mock = fake_structured_model(verdict)
        extraction, _ = await _judge_one_document(_TEXT_DOCUMENT_HTML, fake_model)
        assert extraction.structured_fields == {"records": [_EXTRACTED]}
        assert ainvoke_mock.await_count == 1

    async def test_rejected_verdict_drops_the_record(self) -> None:
        verdict = {"winning_candidate_index": None, "reasoning": "affected_count is not stated anywhere"}
        fake_model, _ = fake_structured_model(verdict)
        extraction, _ = await _judge_one_document(_TEXT_DOCUMENT_HTML, fake_model)
        assert extraction.structured_fields == {"records": []}
        assert extraction.validation_status == "failed"

    async def test_total_judge_failure_raises_never_reads_as_a_rejection(self) -> None:
        """A judge that could not be asked has not rejected the record; the record is still
        never kept, because the failure stops the poll rather than answering ``True``."""
        fake_model, _ = fake_structured_model(side_effect=RuntimeError("boom"))
        with pytest.raises(StructuredCallExhaustedError):
            await _judge_one_document(_TEXT_DOCUMENT_HTML, fake_model)

    async def test_text_document_uses_the_given_judge_model_no_provider_override(self) -> None:
        fake_model, _ = fake_structured_model({"winning_candidate_index": 0, "reasoning": "ok"})
        _, create_model = await _judge_one_document(
            _TEXT_DOCUMENT_HTML, fake_model, judge_model_id="deepseek/deepseek-chat-v3-0324"
        )
        assert create_model.call_args is not None
        assert create_model.call_args.args[0] == "deepseek/deepseek-chat-v3-0324"
        assert create_model.call_args.kwargs["provider"] is None

    async def test_scanned_document_uses_the_vision_model_and_provider_ignoring_judge_model_id(self) -> None:
        fake_model, _ = fake_structured_model({"winning_candidate_index": 0, "reasoning": "matches the image"})
        extraction, create_model = await _judge_one_document(
            _SCANNED_DOCUMENT_HTML, fake_model, judge_model_id="this-should-be-ignored"
        )
        assert extraction.structured_fields == {"records": [_EXTRACTED]}
        assert create_model.call_args is not None
        assert create_model.call_args.args[0] == "anthropic/claude-sonnet-5"
        assert create_model.call_args.kwargs["provider"] == "openrouter"

    async def test_scanned_document_judge_prompt_includes_the_images(self) -> None:
        fake_model, ainvoke_mock = fake_structured_model({"winning_candidate_index": 0, "reasoning": "ok"})
        await _judge_one_document(_SCANNED_DOCUMENT_HTML, fake_model)
        [call] = ainvoke_mock.await_args_list
        [message] = call.args[0]
        image_blocks = [block for block in message.content if block.get("type") == "image_url"]
        assert len(image_blocks) == 1


# ===========================================================================
# the multi_row_vision grounding judge -- the default multi_row_judge, driven
# through run_eval_loop_multi_row with the page images and table read held
# ===========================================================================

_MULTI_ROW_RECORDS = [
    {"employer": "Acme Corp", "affected_count": 42},
    {"employer": "Beta LLC", "affected_count": 7},
]


async def _judge_multi_row(
    fake_model: object,
    *,
    images: tuple[bytes, ...] = (b"fake-png-page-0",),
    records: list[dict[str, Any]] = _MULTI_ROW_RECORDS,
) -> tuple[ScrapeExtraction, MagicMock]:
    """Run one multi_row_vision poll whose page holds *images* and whose table read yields
    *records*, with the default judge asking *fake_model*. Returns the persisted extraction and
    the ``create_chat_model`` mock, which only the judge reaches."""
    import threetears.scrape.eval_loop as eval_loop_module

    recipe_collection, extraction_collection = _collections()
    with (
        patch.object(eval_loop_module, "extract_page_images", lambda html: list(images)),
        patch.object(
            eval_loop_module,
            "extract_multi_row_fields_from_images",
            AsyncMock(return_value=[dict(record) for record in records]),
        ),
        patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_model) as create_model,
        patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
    ):
        extraction = await run_eval_loop_multi_row(
            "warn_act_nv_judge",
            "<html><body>a table</body></html>",
            "https://example.gov/warn",
            _SCHEMA,
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            api_key="k",
            strategy_type="multi_row_vision",
        )
    return extraction, create_model


class TestJudgeMultiRowExtraction:
    async def test_every_confirmed_record_is_kept(self) -> None:
        verdict = {"confirmed_record_indices": [0, 1], "reasoning": "both rows match"}
        fake_model, ainvoke_mock = fake_structured_model(verdict)
        extraction, _ = await _judge_multi_row(fake_model)
        assert extraction.structured_fields == {"records": _MULTI_ROW_RECORDS}
        assert extraction.validation_status == "validated"
        assert ainvoke_mock.await_count == 1

    async def test_a_subset_of_records_confirmed(self) -> None:
        verdict = {"confirmed_record_indices": [0], "reasoning": "row 1 bled into row 0's count"}
        fake_model, _ = fake_structured_model(verdict)
        extraction, _ = await _judge_multi_row(fake_model)
        assert extraction.structured_fields == {"records": [_MULTI_ROW_RECORDS[0]]}
        assert extraction.validation_status == "needs_review"

    async def test_out_of_range_indices_are_filtered_out_fail_closed(self) -> None:
        """A hallucinated index (the judge names a record that doesn't exist) must
        never crash the caller or silently pass through as a confirmed record."""
        verdict = {"confirmed_record_indices": [0, 99], "reasoning": "oops"}
        fake_model, _ = fake_structured_model(verdict)
        extraction, _ = await _judge_multi_row(fake_model)
        assert extraction.structured_fields == {"records": [_MULTI_ROW_RECORDS[0]]}
        assert extraction.validation_status == "needs_review"

    async def test_total_judge_failure_raises_never_an_empty_confirmation(self) -> None:
        fake_model, _ = fake_structured_model(side_effect=RuntimeError("boom"))
        with pytest.raises(StructuredCallExhaustedError):
            await _judge_multi_row(fake_model)

    async def test_empty_records_never_call_the_model(self) -> None:
        fake_model, _ = fake_structured_model({"confirmed_record_indices": [], "reasoning": "unused"})
        extraction, create_model = await _judge_multi_row(fake_model, records=[])
        assert extraction.structured_fields == {"records": []}
        create_model.assert_not_called()

    async def test_always_uses_the_vision_model_and_provider(self) -> None:
        fake_model, _ = fake_structured_model({"confirmed_record_indices": [0], "reasoning": "ok"})
        _, create_model = await _judge_multi_row(fake_model)
        assert create_model.call_args is not None
        assert create_model.call_args.args[0] == "anthropic/claude-sonnet-5"
        assert create_model.call_args.kwargs["provider"] == "openrouter"

    async def test_judge_prompt_includes_every_image_in_one_call(self) -> None:
        fake_model, ainvoke_mock = fake_structured_model({"confirmed_record_indices": [0, 1], "reasoning": "ok"})
        await _judge_multi_row(fake_model, images=(b"page-0", b"page-1"))
        assert ainvoke_mock.await_count == 1
        [call] = ainvoke_mock.await_args_list
        [message] = call.args[0]
        image_blocks = [block for block in message.content if block.get("type") == "image_url"]
        assert len(image_blocks) == 2


class TestRegexValidationRunsOffTheEventLoop:
    async def test_a_backtracking_candidate_does_not_stall_the_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A regex candidate may take up to REGEX_TIMEOUT_SECONDS to be rejected. The eval loop
        validates off the event loop, so other tasks keep running meanwhile: a heartbeat every 20ms
        must never see a gap anywhere near the candidate's 0.5s."""
        import time

        import threetears.scrape.extraction as extraction

        monkeypatch.setattr(extraction, "REGEX_TIMEOUT_SECONDS", 0.5)
        lines = "".join(
            f"<p>Employer {i}</p><p>Address {i}</p><p>COUNTY: Salt Lake</p><p>Notice received</p>"
            f"<p># AFFECTED: {i}</p><p>EFFECTIVE DATE: 1/1/2020</p>"
            for i in range(400)
        )
        page = f"<html><body>{lines}</body></html>"
        backtracking = (
            r"(?P<employer>[^\n]+)\n(?:[^\n]+\n)*?COUNTY:\s*[^\n]+\n# AFFECTED:\s*(?P<affected_count>\d+)"
            r"\nEFFECTIVE DATE:\s*[^\n]+\nNO SUCH LINE"
        )
        recipe_collection, extraction_collection = _collections()
        candidates = {"candidates": [{"pattern": backtracking}]}
        fake_extraction_model, _ = fake_structured_model(candidates)

        beats: list[float] = []
        stop = asyncio.Event()

        async def _heartbeat() -> None:
            while not stop.is_set():
                beats.append(time.monotonic())
                await asyncio.sleep(0.02)

        heartbeat = asyncio.create_task(_heartbeat())
        with patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_extraction_model):
            started = time.monotonic()
            extraction_row = await run_eval_loop(
                "warn_act_ut",
                page,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="regex",
            )
            elapsed = time.monotonic() - started
        stop.set()
        await heartbeat

        assert extraction_row.validation_status == "failed"
        assert elapsed >= 0.5, "the candidate was not actually run to its limit -- this case proves nothing"
        gaps = [later - earlier for earlier, later in zip(beats, beats[1:], strict=False)]
        assert max(gaps) < 0.3, f"the event loop stalled for {max(gaps):.2f}s while validating"


# ===========================================================================
# A model call that failed every attempt is not an observation of the page
# ===========================================================================


async def _rows_for(extraction_collection: ScrapeExtractionCollection, target_id: str) -> list[ScrapeExtraction]:
    return [row for row in await extraction_collection.list_all() if row.target_id == target_id]


class TestAModelOutageIsNotRecordedAsAnExtraction:
    """The eval loop used to turn an exhausted model call into "no candidates", "no
    confirmation" or "no record", and persist that as a page nothing could be extracted from.
    It now raises, persists no row and moves no recipe counter."""

    async def test_candidate_generation_outage_raises_and_persists_nothing(self) -> None:
        recipe_collection, extraction_collection = _collections()
        fake_model, _ = fake_structured_model(side_effect=RuntimeError("provider down"))
        with (
            patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_model),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
            pytest.raises(StructuredCallExhaustedError) as exc_info,
        ):
            await run_eval_loop(
                "warn_outage_css",
                _PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )
        assert exc_info.value.log_label == "scrape candidate generation"
        assert await _rows_for(extraction_collection, "warn_outage_css") == []
        assert await recipe_collection.get("warn_outage_css") is None

    async def test_row_candidate_generation_outage_raises_and_persists_nothing(self) -> None:
        recipe_collection, extraction_collection = _collections()
        fake_model, _ = fake_structured_model(side_effect=RuntimeError("provider down"))
        with (
            patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_model),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
            pytest.raises(StructuredCallExhaustedError),
        ):
            await run_eval_loop_multi_row(
                "warn_outage_rows",
                _ROWS_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
            )
        assert await _rows_for(extraction_collection, "warn_outage_rows") == []
        assert await recipe_collection.get("warn_outage_rows") is None

    # The four tests below mock at ``create_chat_model``, not at the extraction/judge function
    # boundary: the fix they pin lives INSIDE those functions (which used to answer a failed call
    # with {} / False / None / set()), so a fake that raises in their place would pass against
    # the unfixed code too.

    async def test_per_document_extraction_outage_fails_the_poll_after_every_document_ran(self) -> None:
        recipe_collection, extraction_collection = _collections()
        boom = RuntimeError("provider down")

        async def extraction_answer(prompt: object) -> dict[str, str]:
            if "Acme" in str(prompt):
                raise boom
            return {"employer": "Beta LLC", "affected_count": "7"}

        fake_extraction_model, _ = fake_structured_model(side_effect=extraction_answer)
        fake_judge_model, judge_ainvoke = fake_structured_model({"winning_candidate_index": 0, "reasoning": "grounded"})
        with (
            patch(
                "threetears.scrape.llm_retry.create_chat_model",
                side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
            ),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
            pytest.raises(StructuredCallExhaustedError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_outage_docs",
                _NOTICES_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
            )
        assert exc_info.value.last_error is boom
        # The other document ran all the way through its judge before the failure was raised.
        assert judge_ainvoke.await_count == 1
        assert await _rows_for(extraction_collection, "warn_outage_docs") == []
        assert await recipe_collection.get("warn_outage_docs") is None

    async def test_per_document_judge_outage_fails_the_poll(self) -> None:
        recipe_collection, extraction_collection = _collections()
        fake_extraction_model, _ = fake_structured_model({"employer": "Acme Corp", "affected_count": "42"})
        fake_judge_model, _ = fake_structured_model(side_effect=RuntimeError("judge down"))
        with (
            patch(
                "threetears.scrape.llm_retry.create_chat_model",
                side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
            ),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
            pytest.raises(StructuredCallExhaustedError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_outage_doc_judge",
                _NOTICES_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
            )
        assert exc_info.value.log_label == "scrape per-document judge"
        assert await _rows_for(extraction_collection, "warn_outage_doc_judge") == []
        assert await recipe_collection.get("warn_outage_doc_judge") is None

    async def test_multi_row_vision_extraction_outage_moves_no_recipe_counter(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        recipe = recipe_collection.create(
            {
                "target_id": "warn_outage_nv",
                "extraction_strategy": {"strategy": "multi_row_vision"},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 1,
            }
        )
        await recipe_collection.save_entity(recipe)
        fake_model, _ = fake_structured_model(side_effect=RuntimeError("vision down"))
        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch("threetears.scrape.llm_retry.create_chat_model", return_value=fake_model),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
            pytest.raises(StructuredCallExhaustedError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_outage_nv",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
            )
        assert exc_info.value.log_label == "scrape multi-row vision extraction"
        assert await _rows_for(extraction_collection, "warn_outage_nv") == []
        stored = await recipe_collection.get("warn_outage_nv")
        assert stored is not None
        assert stored.consecutive_validation_failures == 1

    async def test_multi_row_vision_judge_outage_fails_the_poll(self) -> None:
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()
        fake_extraction_model, _ = fake_structured_model(
            {"records": [{"employer": "Acme Corp", "affected_count": "42"}]}
        )
        fake_judge_model, _ = fake_structured_model(side_effect=RuntimeError("judge down"))
        with (
            patch.object(eval_loop_module, "extract_page_images", lambda html: [b"page-0"]),
            patch(
                "threetears.scrape.llm_retry.create_chat_model",
                side_effect=_dispatch_by_purpose(fake_extraction_model, fake_judge_model),
            ),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
            pytest.raises(StructuredCallExhaustedError) as exc_info,
        ):
            await run_eval_loop_multi_row(
                "warn_outage_nv_judge",
                "<html><body>irrelevant</body></html>",
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="multi_row_vision",
            )
        assert exc_info.value.log_label == "scrape multi-row judge"
        assert await _rows_for(extraction_collection, "warn_outage_nv_judge") == []
        assert await recipe_collection.get("warn_outage_nv_judge") is None


class TestACancelledPollIsNotADeadlineFailure:
    async def test_a_cancellation_is_never_translated_into_a_deadline_failure(self) -> None:
        """Only the loop's own ``wait_for`` deadline is a failure. A ``CancelledError`` that
        reaches a document's call from anywhere else -- the poll being cancelled, a shutdown --
        is not a model failure and must reach the caller untranslated, with nothing persisted.

        Raised from inside one document's call rather than by cancelling the poll task:
        cancelling the outer task raises at its own ``await`` whatever the per-document handler
        does, so that shape could not fail if the handler started swallowing cancellations."""
        import threetears.scrape.eval_loop as eval_loop_module

        recipe_collection, extraction_collection = _collections()

        async def cancelled_extract(text: str, schema: FieldSchema, *, model_id: str, api_key: str) -> dict[str, Any]:
            raise asyncio.CancelledError()

        with (
            patch.object(eval_loop_module, "extract_fields_directly_chunked", cancelled_extract),
            pytest.raises(asyncio.CancelledError),
        ):
            await run_eval_loop_multi_row(
                "warn_act_cancelled",
                _NOTICES_PAGE_HTML,
                "https://example.gov/warn",
                _SCHEMA,
                recipe_collection=recipe_collection,
                extraction_collection=extraction_collection,
                api_key="k",
                strategy_type="per_document",
                document_judge=AsyncMock(return_value=True),
            )

        assert await _rows_for(extraction_collection, "warn_act_cancelled") == []
