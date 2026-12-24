"""Unit tests for threetears.scrape.tool.ScrapeTool -- the ad-hoc MCP scrape tool.

All LLM/driver calls are mocked/fake; the real sidecar + real LLM proof
lives in a live script exercised manually against the running sidecar, and
in the consuming application's own live driver+LLM proof for the eval loop
this tool is a thin wrapper over.
"""

from __future__ import annotations

import functools
import asyncio
import json
import logging
import socket
import textwrap
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr
from threetears.agent.tools.base_tool import ToolResult
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.models.circuit_breaker import CircuitBreaker, CircuitState
from threetears.scrape.challenge import PageVerdict
from threetears.scrape.circuit import BackoffPolicy, TargetCircuit
from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection
from threetears.scrape.driver import NavStep, RenderedPage, ScrapeDriver
from threetears.scrape.health import ScrapeTargetHealthCollection
from threetears.scrape.llm_retry import StructuredCallTimeoutError
from threetears.scrape.robots import RobotsGate
from threetears.scrape.session_state import record_session_state, seal_session_state
from threetears.scrape.tool import MODEL_UNAVAILABLE_STATUS, ScrapeTool

from packages.scrape.tests.egress_fakes import FakeEgress
from packages.scrape.tests.pacer_fakes import FakeDelayPacer
from packages.scrape.tests.scrape_tool_support import derived_target_id, holds_no_probe

_test_config = DefaultCoreConfig()


@functools.cache
def get_registry() -> CollectionRegistry:
    # built on first use, inside a test, not at import: a registry mints its origin id from the clock and
    # randomness, which at import would count against every later test in the process
    return CollectionRegistry()


def get_config() -> DefaultCoreConfig:
    return _test_config


# Every tool here that is not about the SSRF guard is built with `block_private_hosts=False`,
# the documented opt-out for a caller scraping hosts the guard would refuse. The guard resolves
# the target host with a live DNS lookup, so a tool built with the secure default would reach
# the network for the fictional hosts these tests use -- and hang on a network-isolated runner.
# TestSsrfGuard below keeps the default: it is the guard's own coverage.


_ROW_STRATEGY = {
    "row_selector": "tbody tr",
    "field_selectors": {"employer": "td:nth-child(1)", "affected_count": "td:nth-child(2)"},
}
_SINGLE_STRATEGY = {"employer": "td:nth-child(1)", "affected_count": "td:nth-child(2)"}

_ROWS_HTML = """
<html><body><table><tbody>
  <tr><td>Acme Corp</td><td>42</td></tr>
  <tr><td>Beta LLC</td><td>7</td></tr>
</tbody></table></body></html>
"""

_SINGLE_HTML = "<html><body><table><tr><td>Acme Corp</td><td>42</td></tr></table></body></html>"


class _FakeDriver(ScrapeDriver):
    def __init__(
        self,
        html: str,
        final_url: str = "https://example.gov/warn",
        # BaseException, not Exception: a cancelled render is the case the driver's own
        # handler deliberately does not catch, so a fake that cannot raise one cannot
        # exercise it.
        raise_exc: BaseException | None = None,
        status: int = 200,
        page_faults: list[str] | None = None,
        page_images_fault: str | None = None,
    ):
        self._page_faults = page_faults or []
        self._page_images_fault = page_images_fault
        self._html = html
        self._final_url = final_url
        self._raise_exc = raise_exc
        self._status = status
        self.render_calls: list[str] = []
        self.wait_for_calls: list[str | None] = []
        self.nav_steps_calls: list[list[NavStep] | None] = []

    @property
    def name(self) -> str:
        return "fake"

    async def render(
        self,
        url: str,
        *,
        timeout: float = 30.0,
        wait_for: str | None = None,
        capture_network: bool = False,
        nav_steps: list[NavStep] | None = None,
        results_path: str | None = None,
        fragment_field: str | None = None,
        link_selector: str | None = None,
        seen_urls: set[str] | None = None,
        session_state: dict[str, Any] | None = None,
    ) -> RenderedPage:
        self.render_calls.append(url)
        self.wait_for_calls.append(wait_for)
        self.nav_steps_calls.append(nav_steps)
        if self._raise_exc is not None:
            raise self._raise_exc
        return RenderedPage(
            html=self._html,
            status=self._status,
            final_url=self._final_url,
            timing_ms=1.0,
            page_faults=list(self._page_faults),
            page_images_fault=self._page_images_fault,
        )


class _DriverPredatingSessionState(ScrapeDriver):
    """A driver written against 0.19.x, before ``render`` took ``session_state``.

    ``ScrapeDriver`` ships on PyPI as a pluggable contract, so drivers like this exist out of
    tree, and the tool must still use them. Its ``render`` lacks the parameter on purpose:
    that missing parameter is what every test using it is about.

    :param page_html: what a render answers; ``None`` means a render must never be attempted
    :ptype page_html: str | None
    """

    def __init__(self, page_html: str | None = None) -> None:
        self._page_html = page_html

    @property
    def name(self) -> str:
        return "old"

    async def render(  # type: ignore[override]  # the pre-session_state signature IS the fixture
        self,
        url: str,
        *,
        timeout: float = 30.0,
        wait_for: str | None = None,
        capture_network: bool = False,
        nav_steps: list[NavStep] | None = None,
        results_path: str | None = None,
        fragment_field: str | None = None,
        link_selector: str | None = None,
        seen_urls: set[str] | None = None,
    ) -> RenderedPage:
        if self._page_html is None:
            raise AssertionError("a driver that cannot take a stored solve was rendered with one")
        return RenderedPage(html=self._page_html, status=200, final_url=url, timing_ms=1.0)


def _collections() -> tuple[ScrapeRecipeCollection, ScrapeExtractionCollection]:
    return (
        ScrapeRecipeCollection(get_registry(), get_config(), nats_client=None),
        ScrapeExtractionCollection(get_registry(), get_config(), nats_client=None),
    )


async def _seed_recipe(recipe_collection: ScrapeRecipeCollection, target_id: str, strategy: dict[str, Any]) -> None:
    entity = recipe_collection.create(
        {
            "target_id": target_id,
            "extraction_strategy": strategy,
            "won_at": None,
            "last_validated_at": None,
            "consecutive_validation_failures": 0,
        }
    )
    await recipe_collection.save_entity(entity)


_STORED_SOLVE_KEY = SecretStr("an-operator-master-key-for-the-stored-solve-tests")
_STORED_SOLVE_SCHEMA = {"employer": "str"}


def _robots_file(body: str) -> Callable[[str], Awaitable[tuple[int, str]]]:
    """A robots fetcher serving *body* for every origin."""

    async def _fetch(_url: str) -> tuple[int, str]:
        return 200, body

    return _fetch


async def _settle_background_tasks() -> None:
    """Let fire-and-forget work scheduled by the call under test run to completion."""
    for _ in range(10):
        await asyncio.sleep(0)


async def _execute_with_a_stored_solve(
    driver: ScrapeDriver,
    health: ScrapeTargetHealthCollection,
    *,
    url: str,
    circuit: TargetCircuit | None = None,
    robots: RobotsGate | None = None,
) -> ToolResult:
    """Run ``execute`` for a target a human has already solved, through backend ``"old"``.

    The solve is stored the way the operator flow stores one -- sealed under the tool's key in
    the target's health row -- so the tool reads it itself and hands it to the render.
    """
    target_id = await derived_target_id(url, _STORED_SOLVE_SCHEMA)
    state = {"cookies": [{"name": "session", "value": "abc", "domain": ".example.gov"}], "origins": []}
    await record_session_state(health, target_id=target_id, state=seal_session_state(state, _STORED_SOLVE_KEY))
    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    tool = ScrapeTool(
        recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
        extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
        health_collection=health,
        session_state_key=_STORED_SOLVE_KEY,
        circuit=circuit,
        drivers={"old": driver},
        api_key="k",
        robots=robots,
        block_private_hosts=False,
    )
    return await tool.execute(url=url, field_schema=_STORED_SOLVE_SCHEMA, driver_backend="old")


class TestDeriveTargetId:
    """The recipe-reuse key an ad-hoc call is filed under, as the tool reports it."""

    async def test_deterministic_for_the_same_url_and_schema(self) -> None:
        assert await derived_target_id("https://x.gov", {"employer": "str"}) == await derived_target_id(
            "https://x.gov", {"employer": "str"}
        )

    async def test_field_order_does_not_change_the_id(self) -> None:
        assert await derived_target_id("https://x.gov", {"a": "str", "b": "int"}) == await derived_target_id(
            "https://x.gov", {"b": "int", "a": "str"}
        )

    async def test_different_url_changes_the_id(self) -> None:
        assert await derived_target_id("https://x.gov", {"a": "str"}) != await derived_target_id(
            "https://y.gov", {"a": "str"}
        )

    async def test_different_schema_changes_the_id(self) -> None:
        assert await derived_target_id("https://x.gov", {"a": "str"}) != await derived_target_id(
            "https://x.gov", {"b": "str"}
        )

    async def test_starts_with_adhoc_prefix(self) -> None:
        assert (await derived_target_id("https://x.gov", {"a": "str"})).startswith("adhoc_")

    async def test_a_caller_supplied_target_id_wins(self) -> None:
        """The derivation is the fallback for an ad-hoc call, never an override of a named target."""
        recipe_collection, extraction_collection = _collections()
        await _seed_recipe(recipe_collection, "warn_named", {"selectors": _SINGLE_STRATEGY})
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            robots=None,
            block_private_hosts=False,
        )

        result = await tool.execute(
            url="https://example.gov/warn",
            field_schema={"employer": "str", "affected_count": "int"},
            target_id="warn_named",
        )

        assert result.metadata is not None
        assert result.metadata["target_id"] == "warn_named"


class TestScrapeToolSchema:
    def test_mcp_name_and_version(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={},
            api_key="k",
            block_private_hosts=False,
        )
        assert tool.mcp_name() == "3tears.scrape"
        assert tool.mcp_version()

    def test_schema_requires_url_and_field_schema(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={},
            api_key="k",
            block_private_hosts=False,
        )
        schema = tool.mcp_schema()
        assert schema.input_schema["required"] == ["url", "field_schema"]
        assert "nav_steps" in schema.input_schema["properties"]
        assert "driver_backend" in schema.input_schema["properties"]


class TestScrapeToolExecute:
    async def test_what_the_document_could_not_read_reaches_the_eval_loop(self) -> None:
        """The eval loop decides what a partly read document's miss means; it has to be told."""
        recipe_collection, extraction_collection = _collections()
        driver = _FakeDriver(
            _SINGLE_HTML,
            page_faults=["page 2: tables could not be extracted (RuntimeError)"],
            page_images_fault="PDF page images could not be rendered (RuntimeError)",
        )
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )
        loop = AsyncMock(side_effect=RuntimeError("stop here"))

        with patch("threetears.scrape.tool.run_eval_loop", loop), pytest.raises(RuntimeError, match="stop here"):
            await tool.execute(url="https://example.gov/notice.pdf", field_schema={"employer": "str"})

        assert loop.await_args is not None
        assert loop.await_args.kwargs["page_faults"] == [
            "page 2: tables could not be extracted (RuntimeError)",
            "PDF page images could not be rendered (RuntimeError)",
        ]

    async def test_missing_url_is_an_error(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(field_schema={"employer": "str"})

        assert result.success is False
        assert "url" in (result.error or "")

    async def test_missing_field_schema_is_an_error(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(url="https://example.gov")

        assert result.success is False
        assert "field_schema" in (result.error or "")

    async def test_invalid_field_schema_type_name_is_an_error(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(url="https://example.gov", field_schema={"employer": "not_a_real_type"})

        assert result.success is False
        assert "employer" in (result.error or "")

    async def test_unsupported_driver_backend_is_an_error(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(
            url="https://example.gov", field_schema={"employer": "str"}, driver_backend="not_a_real_backend"
        )

        assert result.success is False
        assert "not_a_real_backend" in (result.error or "")

    async def test_render_failure_is_reported_not_raised(self) -> None:
        recipe_collection, extraction_collection = _collections()
        driver = _FakeDriver(_SINGLE_HTML, raise_exc=RuntimeError("connection refused"))
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(url="https://example.gov", field_schema={"employer": "str"})

        assert result.success is False
        assert "connection refused" in (result.error or "")

    async def test_invalid_nav_steps_is_an_error(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(
            url="https://example.gov",
            field_schema={"employer": "str"},
            nav_steps=[{"action": "click", "css_selector": "#x"}],
        )

        assert result.success is False
        assert "nav_steps" in (result.error or "")

    async def test_single_record_extraction_via_seeded_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        target_id = await derived_target_id("https://example.gov/warn", {"employer": "str", "affected_count": "int"})
        # single-record recipes wrap their strategy in a {"selectors": ...}
        # envelope -- unlike multi-row recipes, which store the strategy dict
        # directly. Both shapes declare that wrapping on their own
        # eval_loop._StrategyShape (as_strategy / from_strategy).
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver(_SINGLE_HTML)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(
            url="https://example.gov/warn", field_schema={"employer": "str", "affected_count": "int"}
        )

        assert result.success is True
        assert result.metadata is not None
        assert result.metadata["validation_status"] == "validated"
        assert result.metadata["target_id"] == target_id
        records = json.loads(result.content)["records"]
        assert records == [{"employer": "Acme Corp", "affected_count": 42}]

    async def test_multi_row_extraction_via_seeded_recipe(self) -> None:
        recipe_collection, extraction_collection = _collections()
        target_id = await derived_target_id("https://example.gov/warn", {"employer": "str", "affected_count": "int"})
        await _seed_recipe(recipe_collection, target_id, _ROW_STRATEGY)
        driver = _FakeDriver(_ROWS_HTML)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(
            url="https://example.gov/warn",
            field_schema={"employer": "str", "affected_count": "int"},
            multi_row=True,
        )

        assert result.success is True
        assert result.metadata is not None
        assert result.metadata["record_count"] == 2

    async def test_wait_for_and_nav_steps_are_forwarded_to_the_driver(self) -> None:
        recipe_collection, extraction_collection = _collections()
        target_id = await derived_target_id("https://example.gov/warn", {"employer": "str", "affected_count": "int"})
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver(_SINGLE_HTML)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        await tool.execute(
            url="https://example.gov/warn",
            field_schema={"employer": "str", "affected_count": "int"},
            wait_for=".content",
            nav_steps=[{"action": "click", "selector": "#search"}],
        )

        assert driver.wait_for_calls == [".content"]
        assert driver.nav_steps_calls == [[NavStep(action="click", selector="#search")]]

    async def test_explicit_target_id_is_used_verbatim(self) -> None:
        recipe_collection, extraction_collection = _collections()
        await _seed_recipe(recipe_collection, "my_custom_id", {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver(_SINGLE_HTML)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        result = await tool.execute(
            url="https://example.gov/warn",
            field_schema={"employer": "str", "affected_count": "int"},
            target_id="my_custom_id",
        )

        assert result.metadata is not None
        assert result.metadata["target_id"] == "my_custom_id"

    async def test_repeated_call_reuses_the_recipe_with_no_new_candidate_generation(self) -> None:
        """The self-healing recipe-reuse contract: a second identical call
        against a target with a healthy recipe never regenerates candidates
        -- proven here via the seeded-recipe path producing consistent
        output across two calls with the SAME derived target_id."""
        recipe_collection, extraction_collection = _collections()
        target_id = await derived_target_id("https://example.gov/warn", {"employer": "str", "affected_count": "int"})
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver(_SINGLE_HTML)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        first = await tool.execute(
            url="https://example.gov/warn", field_schema={"employer": "str", "affected_count": "int"}
        )
        second = await tool.execute(
            url="https://example.gov/warn", field_schema={"employer": "str", "affected_count": "int"}
        )

        assert first.metadata is not None
        assert second.metadata is not None
        assert first.metadata["target_id"] == second.metadata["target_id"] == target_id
        assert first.content == second.content
        recipe = await recipe_collection.get(target_id)
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 0


class TestScrapeToolFetchHealth:
    """The tool is this repo's only in-tree consumer of the eval loop.

    A parameter the entry point accepts but nothing in the repo ever passes is plumbing, not
    a feature, and it rots without anything noticing. These two tests are what make the
    classification path reachable from a real caller rather than only from a test that calls
    the eval loop directly.
    """

    async def test_a_wall_keeps_the_recipe_when_a_health_collection_is_supplied(self) -> None:
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        target_id = await derived_target_id("https://example.gov/walled", {"employer": "str"})
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver("<html><body><h1>Checking your browser</h1></body></html>", status=503)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            health_collection=health_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )
        verdict = PageVerdict(
            kind="blocked", evidence="the page asks the visitor to verify a browser", confidence="high"
        )
        seen: list[str] = []

        def _capture(*_args: object, **_kwargs: object) -> SimpleNamespace:
            def _with_structured_output(_schema: object, **_kw: object) -> SimpleNamespace:
                async def _ainvoke(prompt: str) -> object:
                    seen.append(prompt)
                    return verdict

                return SimpleNamespace(ainvoke=_ainvoke)

            return SimpleNamespace(with_structured_output=_with_structured_output)

        with patch("threetears.scrape.llm_retry.create_chat_model", side_effect=_capture):
            result = await tool.execute(url="https://example.gov/walled", field_schema={"employer": "str"})

        assert json.loads(result.content)["validation_status"] == "blocked"
        assert not result.success, "a walled fetch produced no records and must not report success"
        # A caller that cannot tell a wall from a broken extraction will retry forever and
        # count it against the target. `error` is the field a failed ToolResult is read
        # through, so the distinction has to survive there rather than only in metadata.
        assert result.error is not None
        assert "blocked" in result.error
        assert "not implicated" in result.error
        recipe = await recipe_collection.get(target_id)
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 0, "the tool let a wall count against the recipe"
        assert seen, "the tool never reached the classifier"
        assert "HTTP status 503" in seen[0], "the tool held the status and did not pass it to the classifier"

    async def test_without_a_health_collection_the_tool_behaves_exactly_as_before(self) -> None:
        """The default, and every pre-existing caller. No classification, no model call at all."""
        recipe_collection, extraction_collection = _collections()
        target_id = await derived_target_id("https://example.gov/unwatched", {"employer": "str"})
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver("<html><body><h1>Checking your browser</h1></body></html>", status=503)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )

        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            result = await tool.execute(url="https://example.gov/unwatched", field_schema={"employer": "str"})

        create_model.assert_not_called()
        assert json.loads(result.content)["validation_status"] == "failed"
        recipe = await recipe_collection.get(target_id)
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 1


class _WallDriver(ScrapeDriver):
    """A wall that renders a fresh per-request id every time, like a real interstitial.

    This is the shape that defeats the classifier's verdict cache: the cache keys on a
    digest of the page's visible text, and a per-request id lives in exactly that text, so
    every poll looks like a page nobody has ever classified.
    """

    def __init__(self) -> None:
        self.render_calls = 0

    @property
    def name(self) -> str:
        return "wall"

    async def render(
        self,
        url: str,
        *,
        timeout: float = 30.0,
        wait_for: str | None = None,
        capture_network: bool = False,
        nav_steps: list[NavStep] | None = None,
        results_path: str | None = None,
        fragment_field: str | None = None,
        link_selector: str | None = None,
        seen_urls: set[str] | None = None,
        session_state: dict[str, Any] | None = None,
    ) -> RenderedPage:
        del timeout, wait_for, capture_network, nav_steps
        self.render_calls += 1
        return RenderedPage(
            html=(
                f"<html><body><h1>Checking your browser</h1><p>Ray ID: 8f2c{self.render_calls:08d}</p></body></html>"
            ),
            status=503,
            final_url=url,
            timing_ms=1.0,
        )


class TestScrapeToolFetchCircuit:
    """The acceptance criteria for the backoff: BOTH rates decay, and they are not one rate.

    The fetch rate is the obvious one. The classification rate is the one that does not
    follow from it, because classification has its own cache and that cache provably misses
    on a page carrying a per-request id -- which is what a real interstitial is. Only the
    fetch never happening bounds it, so both are counted here, separately, over many polls.
    """

    @staticmethod
    def _tool(
        driver: ScrapeDriver,
        circuit: TargetCircuit,
        recipe_collection: ScrapeRecipeCollection,
        extraction_collection: ScrapeExtractionCollection,
        health_collection: ScrapeTargetHealthCollection,
        **kwargs: Any,
    ) -> ScrapeTool:
        return ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            health_collection=health_collection,
            circuit=circuit,
            drivers={"nodriver": driver},
            api_key="k",
            **kwargs,
            block_private_hosts=False,
        )

    async def test_a_repeatedly_blocked_target_stops_being_fetched_and_stops_being_classified(self) -> None:
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/decay"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})

        driver = _WallDriver()
        circuit = TargetCircuit(
            health_collection,
            policy=BackoffPolicy(failure_threshold=3, base_delay_seconds=900.0),
        )
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection)

        verdict = PageVerdict(
            kind="blocked", evidence="the page asks the visitor to verify a browser", confidence="high"
        )
        classifications: list[str] = []

        def _capture(*_args: object, **_kwargs: object) -> SimpleNamespace:
            def _with_structured_output(_schema: object, **_kw: object) -> SimpleNamespace:
                async def _ainvoke(prompt: str) -> object:
                    classifications.append(prompt)
                    return verdict

                return SimpleNamespace(ainvoke=_ainvoke)

            return SimpleNamespace(with_structured_output=_with_structured_output)

        with patch("threetears.scrape.llm_retry.create_chat_model", side_effect=_capture):
            results = [await tool.execute(url=url, field_schema=schema) for _ in range(20)]

        assert driver.render_calls == 3, "the circuit did not stop the fetch of a repeatedly walled target"
        assert len(classifications) == 3, (
            "the classification rate did not decay with the fetch rate -- a page carrying a "
            "per-request id misses the verdict cache on every poll, so only the suppressed "
            "fetch can bound it"
        )
        assert all(not r.success for r in results)
        assert "backing off" in (results[-1].error or "")
        assert results[-1].metadata is not None
        assert results[-1].metadata["circuit_state"] == "open"
        assert results[-1].metadata["retry_after_seconds"] > 0

        row = await health_collection.get(target_id)
        assert row is not None
        assert row.circuit_state == "open"
        recipe = await recipe_collection.get(target_id)
        assert recipe is not None
        assert recipe.consecutive_validation_failures == 0, "a wall counted against the recipe"

    async def test_a_suppressed_poll_persists_no_extraction(self) -> None:
        """Backing off harder must not write more rows than backing off less.

        A suppressed poll made no observation. Persisting one anyway would mean the emptier
        the result the busier the table, and would give an operator counting extractions a
        row saying "blocked" for a fetch that never happened.
        """
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/quiet"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)
        circuit = TargetCircuit(health_collection, policy=BackoffPolicy(failure_threshold=1))
        await circuit.record_blocked(target_id)

        driver = _WallDriver()
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection)
        with patch("threetears.scrape.llm_retry.create_chat_model") as create_model:
            result = await tool.execute(url=url, field_schema=schema)

        create_model.assert_not_called()
        assert driver.render_calls == 0
        # "backoff" even though this particular circuit was opened by a real wall. The status
        # describes THIS poll, and this poll observed nothing -- it is the same reason no
        # extraction row is written below. Whether the target was last walled is a historical
        # question, and `last_blocked_at` on the health row is where it is answered.
        assert json.loads(result.content)["validation_status"] == "backoff"
        assert await extraction_collection.get(target_id) is None

    async def test_a_target_that_comes_back_clears_its_circuit(self) -> None:
        """One good fetch is enough. A recovered target must not stay half-suppressed."""
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/recovers"
        schema = {"employer": "str", "affected_count": "int"}
        target_id = await derived_target_id(url, schema)
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        circuit = TargetCircuit(health_collection, policy=BackoffPolicy(failure_threshold=5))
        await circuit.record_blocked(target_id)
        await circuit.record_blocked(target_id)

        driver = _FakeDriver(_SINGLE_HTML)
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection)
        result = await tool.execute(url=url, field_schema=schema)

        assert result.success
        row = await health_collection.get(target_id)
        assert row is not None
        assert row.circuit_state == "closed"
        assert row.consecutive_fetch_failures == 0
        assert row.blocked_until is None

    async def test_a_render_that_never_returns_a_page_counts_as_a_fetch_failure(self) -> None:
        """A target that stops responding backs off too; it is just not recorded as walled."""
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/gone"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)
        circuit = TargetCircuit(health_collection, policy=BackoffPolicy(failure_threshold=2))
        driver = _FakeDriver("", raise_exc=RuntimeError("connection refused"))
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection)

        await tool.execute(url=url, field_schema=schema)
        await tool.execute(url=url, field_schema=schema)
        third = await tool.execute(url=url, field_schema=schema)

        assert "backing off" in (third.error or "")
        row = await health_collection.get(target_id)
        assert row is not None
        assert row.circuit_state == "open"
        assert row.last_blocked_at is None, "a transport failure was recorded as a bot wall"

        # The machine-readable half of the same claim. `error` is prose for whoever reads it;
        # `content` is the payload a consumer parses, and in this package "blocked" means a
        # bot wall stood there. This host simply stopped answering, and no fetch happened at
        # all, so reporting "blocked" would have a consumer chasing a challenge page that
        # does not exist.
        assert json.loads(third.content)["validation_status"] == "backoff", (
            "a suppressed poll on a circuit opened by transport failures reported the target as walled"
        )
        assert third.metadata is not None
        assert third.metadata["validation_status"] == "backoff"

    async def test_an_eval_loop_that_raises_does_not_strand_the_targets_probe(self) -> None:
        """The permitted path's version of the stranding the suppressed path already handles.

        A permitted decision can promote the in-process breaker to HALF_OPEN and mark its
        probe in flight; only an outcome clears that flag. The eval loop raising -- an L3
        write failing inside ``save_entity``, say -- means no outcome is ever reported, so
        the flag is held until the breaker's probe timeout takes the probe as lost. Every later
        ``check`` meanwhile fast-fails on the in-process branch before the durable row is read,
        so the tool refuses a target it is not actually fetching.

        Uses the real ``CircuitBreaker`` because the in-flight flag IS the behaviour under
        test, and drives it through ``tool.execute`` because the gap being closed is the
        tool's missing handler, not the circuit's.
        """
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/raises"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})

        breaker = CircuitBreaker(target_id, failure_threshold=1, recovery_timeout_seconds=0.0)
        breaker.record_failure()
        assert breaker.state is CircuitState.OPEN

        circuit = TargetCircuit(health_collection, breaker_for=lambda _target: breaker)
        tool = self._tool(
            _FakeDriver(_SINGLE_HTML), circuit, recipe_collection, extraction_collection, health_collection
        )

        with (
            patch("threetears.scrape.tool.run_eval_loop", side_effect=RuntimeError("L3 write failed")),
            pytest.raises(RuntimeError, match="L3 write failed"),
        ):
            await tool.execute(url=url, field_schema=schema)

        # The breaker promoted itself on the way in and its probe was abandoned; the tool is
        # the only thing that knows the probe is dead, so the tool has to say so.
        assert holds_no_probe(breaker), "the in-process breaker was left holding a probe no outcome will ever clear"

        decision = await circuit.check(target_id)
        assert decision.permitted, (
            "a stranded probe fast-failed the target before the durable row was read, so the "
            "caller is told to retry immediately into a circuit that cannot admit it"
        )

    async def test_a_cancelled_render_does_not_strand_the_targets_probe(self) -> None:
        """The same strand, in the longest await of the function, via the one exception class
        the driver's own handler does not catch.

        ``render`` is guarded by ``except Exception``, which a ``CancelledError`` is not, so
        a poll cancelled during the fetch propagates with no outcome recorded and no probe
        released. Cancellation is where this most often lands, because that await is where
        the time goes. It must not be recorded as a DURABLE fetch outcome either: a shutdown
        is not evidence about the target, and persisting it as one would back the target off
        for something it did not do, across every pod and past the process that was
        cancelled.

        The in-process breaker's probe is handed back without an outcome
        (``release_probe``): the cancellation is no evidence about the target, so neither
        circuit counts it. The health row is the expensive half to be wrong about, and is
        what this asserts stays untouched.
        """
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/cancelled"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)

        breaker = CircuitBreaker(target_id, failure_threshold=1, recovery_timeout_seconds=0.0)
        breaker.record_failure()
        circuit = TargetCircuit(health_collection, breaker_for=lambda _target: breaker)
        driver = _FakeDriver("", raise_exc=asyncio.CancelledError())
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection)

        with pytest.raises(asyncio.CancelledError):
            await tool.execute(url=url, field_schema=schema)

        assert holds_no_probe(breaker), (
            "a cancelled fetch left the in-process breaker holding a probe no outcome clears"
        )
        row = await health_collection.get(target_id)
        assert row is None or row.consecutive_fetch_failures == 0, (
            "a cancellation was persisted as a fetch failure, so a shutdown backs the target "
            "off across every pod and outlives the process that was cancelled"
        )
        assert row is None or row.circuit_state == "closed"

    async def test_a_cancellation_while_recording_the_failure_still_releases_the_probe(self) -> None:
        """A cancellation inside the failure REPORT, and the third strand in this family.

        A render that fails with an ordinary exception is handled by reporting the fetch
        failure, and ``record_unreachable`` clears the probe as its first act. But it awaits, so
        a cancellation can land inside it before that happens -- escaping the ``except
        Exception`` handler it is running in. `_render_once` returns its error rather than
        raising it precisely so this path stays inside the single guard: a failure in the
        recovery propagates out of the call, and the one handler releases the probe.
        """
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/cancelled-mid-report"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)

        breaker = CircuitBreaker(target_id, failure_threshold=1, recovery_timeout_seconds=0.0)
        breaker.record_failure()
        circuit = TargetCircuit(health_collection, breaker_for=lambda _target: breaker)
        driver = _FakeDriver("", raise_exc=RuntimeError("connection refused"))
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection)

        with (
            patch.object(TargetCircuit, "record_unreachable", side_effect=asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            await tool.execute(url=url, field_schema=schema)

        assert holds_no_probe(breaker), (
            "a cancellation inside the failure report escaped the guard and left the in-process breaker holding a probe"
        )

    async def test_a_refusal_before_the_driver_call_still_releases_the_probe(self) -> None:
        """The fifth strand, and the one the single guard structurally cannot catch.

        The four above are cancellations, which is why one `except BaseException` closed them:
        every escape raised. This one does not raise. The driver-cannot-accept-a-solve branch
        returns NORMALLY and reports no circuit outcome -- rightly, since a wiring error is not
        evidence about the target -- so the guard never runs and nothing gives the probe back.

        `TargetCircuit.check` can return permitted having already promoted the breaker to
        HALF_OPEN with its probe in flight, and only an outcome or an explicit release clears
        it. Stranded, the target is refused until the breaker's probe timeout takes the probe
        as lost -- and a signature mismatch recurs identically on every poll, so it strands
        again at once.

        The asymmetry is what gave it away: that same block already gave the robots fleet turn
        back and left the probe behind.
        """
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/mismatched-driver"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})

        breaker = CircuitBreaker(target_id, failure_threshold=1, recovery_timeout_seconds=0.0)
        breaker.record_failure()
        circuit = TargetCircuit(health_collection, breaker_for=lambda _target: breaker)
        tool = self._tool(
            _DriverPredatingSessionState(),
            circuit,
            recipe_collection,
            extraction_collection,
            health_collection,
            session_state_key=_STORED_SOLVE_KEY,
        )

        # A stored solve exists, sealed into the target's health row the way the operator flow
        # stores one, so the tool reads it itself and reaches the branch a solve leads to.
        await record_session_state(
            health_collection,
            target_id=target_id,
            state=seal_session_state({"cookies": [{"name": "s", "value": "1"}], "origins": []}, _STORED_SOLVE_KEY),
        )
        result = await tool.execute(url=url, field_schema=schema)

        assert result.success is False
        assert "does not accept session_state" in (result.error or "")
        assert holds_no_probe(breaker), (
            "a refusal issued before the driver call returned without raising, so the single "
            "guard never ran and the in-process breaker is still holding a probe that nothing "
            "will ever report an outcome for"
        )

    @staticmethod
    def _robots_fetcher(body: str) -> Callable[[str], Awaitable[tuple[int, str]]]:
        async def _fetch(_url: str) -> tuple[int, str]:
            return 200, body

        return _fetch

    async def test_a_cancellation_during_the_crawl_delay_still_releases_the_probe(self) -> None:
        """The fourth strand in this family, and the first one that is the EXPECTED case.

        The circuit admits a probe, then the crawl delay is waited before the render. That
        sleep sat outside every guard: the render's own handler starts after it. So a poll
        cancelled while being polite propagates with the probe still held, and
        the target is then fast-failed until the breaker's probe timeout takes the probe as
        lost -- a target that is behaving perfectly, punished for the one thing it asked us
        to do.

        Unlike the three before it this is not a narrow window. The tool advertises a deadline
        of ``default_timeout + 60`` while an honoured ``Crawl-delay`` is capped at 300s, so an
        executor cancelling inside the sleep is the ordinary outcome for any site polite
        enough to ask for a long one.
        """
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/slow-and-polite"
        schema = {"employer": "str"}
        target_id = await derived_target_id(url, schema)

        breaker = CircuitBreaker(target_id, failure_threshold=1, recovery_timeout_seconds=0.0)
        breaker.record_failure()
        circuit = TargetCircuit(health_collection, breaker_for=lambda _target: breaker)
        driver = _FakeDriver(_SINGLE_HTML)
        gate = RobotsGate(fetch=self._robots_fetcher("User-agent: *\nCrawl-delay: 120\n"))
        tool = self._tool(driver, circuit, recipe_collection, extraction_collection, health_collection, robots=gate)
        gate.note_fetched(url)

        with (
            patch("asyncio.sleep", side_effect=asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            await tool.execute(url=url, field_schema=schema)

        assert holds_no_probe(breaker), (
            "a cancellation during the crawl delay left the in-process breaker holding a "
            "probe, so this target is refused until the breaker's probe timeout"
        )
        assert len(driver.render_calls) == 0, "the fetch never happened, so nothing was observed"
        row = await health_collection.get(target_id)
        assert row is None or row.consecutive_fetch_failures == 0, (
            "a cancellation was persisted as a fetch failure for a target that did nothing wrong"
        )

    async def test_without_a_circuit_nothing_is_suppressed(self) -> None:
        """The default, and every pre-existing caller: every call fetches, as it always did."""
        recipe_collection, extraction_collection = _collections()
        url = "https://example.gov/ungated"
        schema = {"employer": "str", "affected_count": "int"}
        await _seed_recipe(recipe_collection, await derived_target_id(url, schema), {"selectors": _SINGLE_STRATEGY})
        driver = _FakeDriver(_SINGLE_HTML)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            block_private_hosts=False,
        )
        for _ in range(3):
            assert (await tool.execute(url=url, field_schema=schema)).success
        assert len(driver.render_calls) == 3


# ---------------------------------------------------------------------------
# Egress at the tool level: which exit this tool's own requests leave by, and
# what it says when the drivers are proxied and it is not. Here rather than in
# test_robots.py because the subject is ScrapeTool's wiring; robots is only how
# one of the symptoms shows up.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("driver_kind", ["api", "sidecar"], ids=["api-driver", "sidecar-driver"])
def test_a_proxied_driver_with_an_unproxied_tool_says_so(caplog: pytest.LogCaptureFixture, driver_kind: str) -> None:
    """One security property, two wiring points, and getting only one right is invisible.

    The page leaves by TOR while the robots.txt read in front of it leaves by the container's
    own address -- both halves work, and the target learns the real address from the request
    nobody was thinking about. A warning, not a refusal: a deployment may want it, but it
    should have to be a decision.
    """
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.core.egress import ProxyEgress
    from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection
    from threetears.scrape.drivers.api import ApiDriver
    from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver
    from threetears.scrape.tool import ScrapeTool

    # Parametrised over both drivers that carry an exit. Covering only ApiDriver left the
    # sidecar's property untested, so deleting it would keep the suite green while the
    # deployment shape the CHANGELOG actually describes -- a browser behind TOR -- silently
    # stopped emitting this warning.
    tor = ProxyEgress("tor", "socks5://127.0.0.1:9050")
    driver = ApiDriver(egress=tor) if driver_kind == "api" else NodriverSidecarDriver("http://s:8088", egress=tor)

    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    with caplog.at_level("WARNING", logger="threetears.scrape.tool"):
        ScrapeTool(
            recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={driver_kind: driver},
            api_key="k",
            block_private_hosts=False,
        )

    # Branch 1's own clause, not the phrase both branches share -- otherwise this passes when
    # the OTHER direction fires, which is a different defect wearing the same words.
    assert any("in front of every proxied fetch" in r.message for r in caplog.records), (
        f"a split egress configuration passed silently for the {driver_kind} driver: "
        f"{[r.message for r in caplog.records]}"
    )


def test_matching_egress_on_both_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """The correct configuration must not be noisy, or the warning stops being read."""
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.core.egress import ProxyEgress
    from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection
    from threetears.scrape.drivers.api import ApiDriver
    from threetears.scrape.tool import ScrapeTool

    tor = ProxyEgress("tor", "socks5://127.0.0.1:9050")
    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    with caplog.at_level("WARNING", logger="threetears.scrape.tool"):
        ScrapeTool(
            recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"api": ApiDriver(egress=tor)},
            egress=tor,
            api_key="k",
            block_private_hosts=False,
        )

    assert not caplog.records, f"the correct configuration was noisy: {[r.message for r in caplog.records]}"


def _build_tool(caplog: pytest.LogCaptureFixture, **kwargs: Any) -> list[str]:
    """Construct a ScrapeTool with the collections these warning tests do not care about.

    Returns the WARNING records emitted during construction, which is the only thing under test
    in the cases below.
    """
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection
    from threetears.scrape.tool import ScrapeTool

    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    with caplog.at_level("WARNING", logger="threetears.scrape.tool"):
        ScrapeTool(
            recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            api_key="k",
            **kwargs,
            block_private_hosts=False,
        )
    return [r.message for r in caplog.records]


def test_a_proxied_tool_with_an_unproxied_driver_says_so(caplog: pytest.LogCaptureFixture) -> None:
    """The mirror case, and the more damaging one.

    With the gate proxied and the driver not, what leaves by the container's own address is the
    PAGE FETCH -- the request the exit was configured for -- rather than a robots.txt read. The
    check covered only the other direction, so this configuration passed in silence while the
    noisier and less consequential one was reported.
    """
    from threetears.core.egress import ProxyEgress
    from threetears.scrape.drivers.api import ApiDriver

    messages = _build_tool(
        caplog,
        drivers={"api": ApiDriver()},
        egress=ProxyEgress("tor", "socks5://127.0.0.1:9050"),
    )

    # Keyed on the DIRECTION-specific clause, because this test's subject is which of the two
    # branches fired. Both branches say "the container's own address", so keying on that would
    # only prove SOME split warning fired. The silence tests above take the opposite approach
    # and assert on the absence of any record: a substring living in one branch cannot prove
    # the other stayed quiet.
    assert any("the page fetch itself goes out on" in m for m in messages), (
        f"a tool proxied in front of an unproxied driver passed silently: {messages}"
    )


def test_the_backends_that_cannot_honour_an_exit_are_named(caplog: pytest.LogCaptureFixture) -> None:
    """The README points an operator at this warning, so the warning has to be worth pointing at.

    Most backends construct their own bare `httpx.AsyncClient` or launch a browser with no proxy
    support, and reach the target on the container's default route no matter what this tool is
    configured with. Nothing in this package can route them; what it CAN do is refuse to let the
    bypass be quiet, and say which drivers are responsible so the message is actionable rather
    than a general disclaimer.

    Named-driver assertions rather than "some warning fired": an operator reading `document,
    camoufox` knows what to change, and a message that only said "some drivers" would pass this
    test while telling them nothing.
    """
    from threetears.core.egress import SocksEgress
    from threetears.scrape.drivers.camoufox import CamoufoxDriver
    from threetears.scrape.drivers.document import DocumentDriver

    messages = _build_tool(
        caplog,
        drivers={"document": DocumentDriver(), "camoufox": CamoufoxDriver()},
        egress=SocksEgress("tor"),
    )

    assert any("camoufox, document" in m for m in messages), (
        f"the drivers that cannot honour the configured exit were not named: {messages}"
    )


def test_the_download_driver_is_named_even_though_it_defers_to_the_sidecar(caplog: pytest.LogCaptureFixture) -> None:
    """It declares no exit, so it is unproxied like the others -- but for a different reason.

    Every other unproxied backend builds its own client and reaches the target on the
    container's own address. This one posts to the sidecar's `/v1/download`, which accepts no
    per-request exit, so its fetch leaves by the CONTAINER's `THREETEARS_SCRAPE_SIDECAR_EGRESS_PROXY`. Still not the exit
    this tool was configured with, which is why the warning is right to name it.

    Pinned because the README makes a claim about this driver specifically and the split-egress
    tests parametrise over `api` and `sidecar` only, so nothing exercised the one backend whose
    behaviour needed a paragraph of its own to explain.
    """
    from threetears.core.egress import SocksEgress
    from threetears.scrape.drivers.nodriver_download import NodriverDownloadDriver

    messages = _build_tool(
        caplog,
        drivers={"nodriver_download": NodriverDownloadDriver("http://s:8088")},
        egress=SocksEgress("tor"),
    )

    assert any("nodriver_download" in m for m in messages), (
        "the download driver honours no configured exit and was not named, so an operator "
        f"reading the warning would think it was covered: {messages}"
    )


def test_a_caller_supplied_proxied_gate_is_not_called_split(caplog: pytest.LogCaptureFixture) -> None:
    """Reading the constructor argument called a correct configuration wrong.

    Passing a `RobotsGate` built with its own egress is the documented way to control how the
    robots read leaves, and it makes `ScrapeTool(egress=...)` unnecessary. The check branched on
    that unused argument, so this pair -- proxied on both halves -- was reported as leaking on a
    request that was in fact proxied. A security warning that fires on correct configuration is
    one readers learn to filter, which costs the warnings that are true.
    """
    from threetears.core.egress import ProxyEgress
    from threetears.scrape.drivers.api import ApiDriver
    from threetears.scrape.robots import RobotsGate

    tor = ProxyEgress("tor", "socks5://127.0.0.1:9050")
    messages = _build_tool(caplog, drivers={"api": ApiDriver(egress=tor)}, robots=RobotsGate(egress=tor))

    # `assert not messages`, not a substring search. Both branches of the check must stay
    # silent here, and a substring that appears in only one of them cannot see the other --
    # swapping `proxied` and `unproxied` would leave this green while a security warning fired
    # on a correct configuration, which is the exact thing this test exists to forbid.
    assert not messages, f"a correctly proxied gate and driver were reported as split: {messages}"


def test_a_disabled_gate_has_no_split_to_report(caplog: pytest.LogCaptureFixture) -> None:
    """With robots off there is no second request, so there is nothing to be split about.

    The old check would warn here, describing a robots.txt read that never happens.
    """
    from threetears.core.egress import ProxyEgress
    from threetears.scrape.drivers.api import ApiDriver

    messages = _build_tool(
        caplog,
        drivers={"api": ApiDriver(egress=ProxyEgress("tor", "socks5://127.0.0.1:9050"))},
        robots=None,
    )

    assert not messages, f"warned about robots.txt reads for a tool with no robots gate: {messages}"


def test_a_wrapper_driver_does_not_hide_its_inner_exit(caplog: pytest.LogCaptureFixture) -> None:
    """A wrapper reporting the base class's `None` lands on the safe-looking side.

    `NetworkCaptureDriver` wraps a real browser driver and performs no fetch of its own, so the
    exit that matters is the inner one. Inheriting the default made a genuinely proxied sidecar
    read as unconfigured -- and because the reading is used to decide whether a configuration is
    split, the wrapper silently suppressed the warning it should have raised.
    """
    from threetears.core.egress import ProxyEgress
    from threetears.scrape.drivers.network_capture import NetworkCaptureDriver
    from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver

    tor = ProxyEgress("tor", "socks5://127.0.0.1:9050")
    wrapped = NetworkCaptureDriver(NodriverSidecarDriver("http://s:8088", egress=tor))
    assert wrapped.egress is tor, "the wrapper does not report the exit its fetches actually use"

    messages = _build_tool(caplog, drivers={"capture": wrapped})

    assert any("in front of every proxied fetch" in m for m in messages), (
        f"a proxied driver behind a wrapper passed silently: {messages}"
    )


async def test_the_exit_a_page_came_through_reaches_the_health_row() -> None:
    """The last unasserted link in the egress round trip.

    The driver reports which exit a page came through, and the tool passes it to the circuit --
    but nothing drove a real fetch and read `last_egress` back, so setting both call sites to
    `None` left the whole suite green. Every other assertion about that column calls the
    circuit or the health layer directly, which cannot see whether the tool wires them.
    """
    from unittest.mock import patch as _patch

    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.scrape.circuit import BackoffPolicy, TargetCircuit
    from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection
    from threetears.scrape.driver import RenderedPage
    from threetears.scrape.health import ScrapeTargetHealthCollection
    from threetears.scrape.tool import ScrapeTool

    class _ExitReportingDriver(ScrapeDriver):
        """Reports leaving by ``tor`` on a page nothing can be extracted from."""

        @property
        def name(self) -> str:
            return "exit-reporting"

        async def render(self, url: str, **_kw: Any) -> RenderedPage:
            # A page that fails extraction, so the circuit records a blocked observation and
            # the exit is stamped. Extraction succeeding would take the reachable path, which
            # is asserted separately at the circuit layer.
            return RenderedPage(
                html="<html><body>nothing extractable here</body></html>",
                status=200,
                final_url=url,
                timing_ms=1.0,
                egress="tor",
            )

    url = "https://example.gov/list"
    schema = {"employer": "str", "affected_count": "int"}
    target_id = await derived_target_id(url, schema)

    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    health = ScrapeTargetHealthCollection(reg, cfg, nats_client=None)
    # Seeded so the eval loop takes the REUSE path: its selectors miss this page, the verdict
    # says blocked, and the circuit records it. Without a recipe it regenerates instead, which
    # reaches candidate generation and spends its full retry budget against a fake key -- 32s
    # measured, for a path this test is not about.
    recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
    await recipes.save_entity(
        recipes.create(
            {
                "target_id": target_id,
                "extraction_strategy": {"employer": "td:nth-child(1)", "affected_count": "td:nth-child(2)"},
                "won_at": None,
                "last_validated_at": None,
                "consecutive_validation_failures": 0,
            }
        )
    )
    tool = ScrapeTool(
        recipe_collection=recipes,
        extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
        health_collection=health,
        circuit=TargetCircuit(health, policy=BackoffPolicy(failure_threshold=1), egress_name="container-default"),
        drivers={"nodriver": _ExitReportingDriver()},
        robots=None,
        api_key="k",
        block_private_hosts=False,
    )

    # A BLOCKED verdict, so the circuit records a failure and writes the row. A `None` verdict
    # takes the reachable path, which writes nothing at all on a healthy circuit -- so the
    # first version of this asserted against a row that never existed.
    from threetears.scrape.challenge import PageVerdict

    verdict = PageVerdict(kind="blocked", evidence="a wall stood here", confidence="high")
    with _patch("threetears.scrape.eval_loop.classify_failed_page", return_value=verdict):
        await tool.execute(url=url, field_schema=schema)

    row = await health.get(target_id)
    assert row is not None
    assert row.last_egress == "tor", (
        "the tool recorded the circuit's configured exit rather than the one the page came through"
    )


async def test_a_driver_predating_session_state_still_works() -> None:
    """`ScrapeDriver` ships on PyPI as a pluggable contract, so out-of-tree drivers exist.

    One written against 0.19.x has no `session_state` parameter. Passing it unconditionally
    made EVERY fetch through such a driver raise TypeError -- including the overwhelming
    majority that carry no stored solve at all. The egress half of the same change reasoned
    about precisely this consumer and reads its attribute through a getattr; this half did not,
    which is what makes it an oversight rather than a judgement.
    """
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
    url, schema = "https://example.gov/old-driver", {"employer": "str"}
    await _seed_recipe(recipes, await derived_target_id(url, schema), {"selectors": _SINGLE_STRATEGY})

    tool = ScrapeTool(
        recipe_collection=recipes,
        extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
        drivers={"nodriver": _DriverPredatingSessionState(_SINGLE_HTML)},
        api_key="k",
        robots=None,
        block_private_hosts=False,
    )

    result = await tool.execute(url=url, field_schema=schema)

    assert result.success, f"a pre-existing driver broke on an ordinary fetch: {result.error}"


async def test_a_driver_that_cannot_take_a_solve_is_not_backed_off() -> None:
    """A configuration error must not be answered with a timer.

    The sibling above covers the common case -- no stored solve, so nothing is passed and the
    old driver works. This is the other one: a solve EXISTS and the driver cannot take it. That
    is a static incompatibility, identical on every poll and unfixable by waiting, and it used
    to reach `record_unreachable` through the broad guard -- so `failure_threshold` polls later
    the durable circuit opened and suppressed the target for fifteen minutes escalating to six
    hours, while also stamping circuit state that `list_walled` and the operator queue then
    reason about.

    Both halves are asserted. The error alone would pass against a version that reported the
    problem AND still backed the target off, which is the actual defect.
    """
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig

    health = ScrapeTargetHealthCollection(CollectionRegistry(), DefaultCoreConfig(), nats_client=None)
    circuit = TargetCircuit(health, policy=BackoffPolicy(failure_threshold=1))
    pacer = FakeDelayPacer()
    gate = RobotsGate(fetch=_robots_file("User-agent: *\nCrawl-delay: 10\n"), delay_pacer=pacer)
    url = "https://example.gov/x"

    result = await _execute_with_a_stored_solve(
        _DriverPredatingSessionState(), health, url=url, circuit=circuit, robots=gate
    )

    assert result.success is False
    assert "does not accept session_state" in (result.error or ""), (
        f"the incompatibility was reported as something else: {result.error}"
    )
    target_id = await derived_target_id(url, _STORED_SOLVE_SCHEMA)
    assert (await circuit.check(target_id)).permitted, (
        "a driver that cannot take a solve was recorded as an unreachable fetch, so the durable "
        "circuit will back the target off for hours over a wiring mistake time cannot fix"
    )
    # A refusal issued before the driver call is not a fetch: the origin's fleet turn, claimed
    # for it, is given back -- which happens only when the render reports it never went out.
    await _settle_background_tasks()
    assert pacer.keys == ["https://example.gov"], "the fleet turn was never claimed, so this proves nothing"
    assert pacer.refunded == ["https://example.gov"], "a refusal before the driver call reported a fetch"


async def test_a_refused_fetch_does_not_charge_the_origins_clock() -> None:
    """The site is not owed patience for a request that was never sent.

    `note_fetched` starts the crawl-delay clock and its own docstring says a check that led
    nowhere must not consume the site's patience -- but it ran as `_render_once`'s first
    statement, ahead of the guard that returns without calling the driver. The clock is shared
    per ORIGIN, so a single misconfigured target paced every sibling target on that origin, and
    a signature mismatch recurs identically on every poll, so it never stopped.

    The sibling incompatibility test builds the tool with `robots=None`, which is exactly why
    this interaction had no coverage.
    """
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.scrape.robots import RobotsGate

    health = ScrapeTargetHealthCollection(CollectionRegistry(), DefaultCoreConfig(), nats_client=None)
    gate = RobotsGate(fetch=_robots_file("User-agent: *\nCrawl-delay: 10\n"))

    result = await _execute_with_a_stored_solve(
        _DriverPredatingSessionState(), health, url="https://example.gov/x", robots=gate
    )
    assert "does not accept session_state" in (result.error or ""), "the refusal path was not the one taken"

    owed = (await gate.check("https://example.gov/y")).wait_seconds
    assert owed == 0.0, (
        f"a fetch that was refused before the driver call still started the origin's crawl-delay "
        f"clock ({owed}s now owed), so every sibling target on that origin is paced for a request "
        "nobody sent"
    )


async def test_a_render_failure_logs_what_actually_went_wrong(caplog: pytest.LogCaptureFixture) -> None:
    """This is the log line an operator reads when the fleet backs off.

    The same guard calls `record_unreachable` three lines down, which opens the durable circuit
    and suppresses the target for fifteen minutes escalating to six hours. It used to log the
    url and the backend and nothing else -- so "why did my targets stop" could not distinguish a
    timeout from a proxy refusal from a `TypeError` inside a driver, and telling a dead exit
    apart from genuinely broken targets is the entire reason `EgressDriver.health()` exists.

    The cause was not lost, only misrouted: it reached the returned string, which goes to the
    ToolResult and never to the log.
    """
    from threetears.core.collections.registry import CollectionRegistry
    from threetears.core.config import DefaultCoreConfig
    from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

    reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
    boom = _FakeDriver(_SINGLE_HTML, raise_exc=TimeoutError("upstream did not answer"))
    tool = ScrapeTool(
        recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
        extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
        drivers={"nodriver": boom},
        api_key="k",
        robots=None,
        block_private_hosts=False,
    )

    with caplog.at_level("WARNING", logger="threetears.scrape.tool"):
        result = await tool.execute(url="https://example.gov/x", field_schema={"employer": "str"})

    assert result.success is False and "upstream did not answer" in (result.error or "")
    failed = [r for r in caplog.records if "render failed" in r.message]
    assert failed, "the render failure was not logged at all"
    record = failed[0]

    assert record.exc_info is not None, (
        "the log line carries no traceback, so the failure that opened the circuit is "
        "indistinguishable from every other failure that opens it"
    )
    extra_data: dict[str, Any] = getattr(record, "extra_data", {})
    assert extra_data.get("error_type") == "TimeoutError", (
        f"the error type is not filterable from the record: {extra_data or None}"
    )


def test_every_gate_is_handled_where_the_outcome_is_decided() -> None:
    """Each `_Gate` member must appear in `execute`'s tail, and the tail must read only that.

    The defect this guards is not a bug that exists; it is the SHAPE that produced a run of
    stranded-probe bugs. `execute` used to reconstruct which gate had refused from an error
    string, a robots decision, a circuit decision and a boolean derived from two of them, so
    adding a gate meant finding every place that reasoning had been spelled out, and missing
    one was silent.

    Source inspection rather than behaviour, deliberately: the behavioural tests already cover
    each gate's OUTCOME, and they pass just as well against a tail that infers it. What they
    cannot see is a fifth gate added without a branch, which is the failure this pins.
    """
    import ast
    import inspect as _inspect

    from threetears.scrape.tool import ScrapeTool

    # The gate enum's members, read from the module's source like the tail below rather than
    # imported: what this pins is the shape of the source, and a source-inspection test needs
    # no binding to the enum to read its member names.
    tool_module = _inspect.getmodule(ScrapeTool)
    assert tool_module is not None
    module_source = _inspect.getsource(tool_module)
    (gate_class,) = (
        node for node in ast.parse(module_source).body if isinstance(node, ast.ClassDef) and node.name == "_Gate"
    )
    gate_members = [
        target.id
        for statement in gate_class.body
        if isinstance(statement, ast.Assign)
        for target in statement.targets
        if isinstance(target, ast.Name)
    ]
    assert gate_members, "found no gate members to check; the enum's shape changed under this test"

    body = _inspect.getsource(ScrapeTool.execute)
    tail = body[body.index("except BaseException") :]

    unhandled = [name for name in gate_members if f"_Gate.{name}" not in tail]
    assert not unhandled, (
        f"these gates can refuse but the tail never branches on them, so their outcome falls "
        f"through to whatever the last branch happens to build: {unhandled}"
    )

    # And the predicate that decides whether a fetch happens reads the recorded gate rather
    # than recombining the signals the tail also uses. Re-deriving it is what made the two
    # drift apart.
    assert "fetch_will_happen = declined_by is None" in body, (
        "`fetch_will_happen` no longer reads the recorded refusal; if it is being re-derived "
        "from the individual gate signals again, the tail and this predicate can disagree"
    )


async def test_a_driver_taking_kwargs_is_not_called_incompatible() -> None:
    """A forwarding wrapper can take the solve, and refusing it would break a driver that works.

    Asserted alongside the negative case so the check is not merely rejecting everything it
    does not recognise: both drivers are handed a stored solve, and only the one with no way
    to receive it is refused before its render.
    """

    class _Forwards(ScrapeDriver):
        """A forwarding wrapper: everything it is given goes on in ``**kwargs``."""

        def __init__(self) -> None:
            self.session_states: list[Any] = []

        @property
        def name(self) -> str:
            return "forwards"

        async def render(self, url: str, **kwargs: Any) -> RenderedPage:
            self.session_states.append(kwargs.get("session_state"))
            raise NotImplementedError

    def _health() -> ScrapeTargetHealthCollection:
        return ScrapeTargetHealthCollection(CollectionRegistry(), DefaultCoreConfig(), nats_client=None)

    forwards = _Forwards()
    forwarded = await _execute_with_a_stored_solve(forwards, _health(), url="https://example.gov/fwd")
    declined = await _execute_with_a_stored_solve(
        _DriverPredatingSessionState(), _health(), url="https://example.gov/dec"
    )

    assert "does not accept session_state" not in (forwarded.error or ""), "a forwarding driver was refused"
    assert len(forwards.session_states) == 1 and forwards.session_states[0] is not None, (
        "the forwarding driver was never handed the solve"
    )
    assert "does not accept session_state" in (declined.error or "")


class TestEgressByName:
    """The registry's reason to exist: configuration names an exit, nothing branches on it."""

    @pytest.mark.real_robots_fetch
    async def test_a_name_resolves_through_the_registry(self) -> None:
        """Observed as the route the tool's own robots read takes, which is what the exit is for.

        A tool built with no ``robots`` argument builds its gate from the exit the name
        resolved to, so the robots request reaching the registered exit's transport is the
        resolution, seen from outside.
        """
        import httpx
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.core.egress import EgressRegistry
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        url = "https://example.gov/warn"
        schema = {"employer": "str", "affected_count": "int"}
        tor = FakeEgress("tor", respond=lambda _request: httpx.Response(200, text=""))
        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
        await _seed_recipe(recipes, await derived_target_id(url, schema), _SINGLE_STRATEGY)
        tool = ScrapeTool(
            recipe_collection=recipes,
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            egress="tor",
            egress_registry=EgressRegistry({"tor": tor}),
            block_private_hosts=False,
        )

        with patch("threetears.scrape.eval_loop.classify_failed_page", return_value=None):
            await tool.execute(url=url, field_schema=schema)

        assert [str(r.url) for r in tor.requests] == ["https://example.gov/robots.txt"], (
            "the exit named 'tor' is not the one this tool's robots read left by"
        )

    def test_an_unknown_name_raises_rather_than_quietly_going_direct(self) -> None:
        """The failure this forbids is silent and total: a deployment that asked for TOR,
        got the container's own address, and was told nothing by anything."""
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        with pytest.raises(KeyError, match="no egress driver named"):
            ScrapeTool(
                recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
                extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
                drivers={},
                api_key="k",
                egress="tor",
                robots=None,
                block_private_hosts=False,
            )


class TestTheFleetAndTheSiteBothBind:
    """The `max(local, fleet)` lives in `ScrapeTool`, so it is asserted here.

    The gate's own tests deliberately assert each half separately. Writing `max(...)` in a test
    body moves the combination into the test -- it then computes what production is supposed to
    compute, and deleting the `max` in the tool leaves the suite green. That is exactly what
    happened, and this class is the fix.
    """

    @staticmethod
    def _pacer(*, claimed: bool, retry_after: float = 0.0) -> FakeDelayPacer:
        return FakeDelayPacer(claimed=claimed, retry_after_seconds=retry_after)

    async def _slept_waiting_for(self, pacer: FakeDelayPacer) -> list[float]:
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        async def _fetch(_url: str) -> tuple[int, str]:
            return 200, "User-agent: *\nCrawl-delay: 10\n"

        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
        url, schema = "https://example.gov/paced", {"employer": "str"}
        await _seed_recipe(recipes, await derived_target_id(url, schema), {"selectors": _SINGLE_STRATEGY})

        gate = RobotsGate(fetch=_fetch, delay_pacer=pacer)
        gate.note_fetched(url)  # this pod owes the site ~10s
        tool = ScrapeTool(
            recipe_collection=recipes,
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            robots=gate,
            block_private_hosts=False,
        )

        slept: list[float] = []

        async def _record(seconds: float) -> None:
            slept.append(seconds)

        with patch("asyncio.sleep", _record):
            await tool.execute(url=url, field_schema=schema)
        return slept

    async def test_the_fleets_longer_wait_wins(self) -> None:
        """Deleting the `max` silently discards the fleet's answer."""
        slept = await self._slept_waiting_for(self._pacer(claimed=False, retry_after=25.0))

        assert slept, "nothing was waited"
        assert slept[0] == pytest.approx(25.0, abs=0.5), (
            f"the fleet owed 25s and this pod owed ~10s; the tool waited {slept[0]}s"
        )

    async def test_a_suppressed_poll_takes_no_turn_at_all(self) -> None:
        """The `and fetch_will_happen` guard, asserted where it lives.

        The gate-level version of this drives `RobotsGate` directly, and its own docstring says
        the scenario is a `ScrapeTool` one: robots is consulted BEFORE the circuit, so without
        this guard a walled target inside its backoff claims a token on every poll and delays
        every sibling target on the origin. Delete the guard and only a tool-level test that
        builds a real suppressing circuit can notice.
        """
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        async def _fetch(_url: str) -> tuple[int, str]:
            return 200, "User-agent: *\nCrawl-delay: 10\n"

        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        health = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url, schema = "https://example.gov/walled", {"employer": "str"}
        target_id = await derived_target_id(url, schema)

        circuit = TargetCircuit(health, policy=BackoffPolicy(failure_threshold=1))
        await circuit.record_blocked(target_id)

        pacer = self._pacer(claimed=True)
        gate = RobotsGate(fetch=_fetch, delay_pacer=pacer)
        tool = ScrapeTool(
            recipe_collection=ScrapeRecipeCollection(reg, cfg, nats_client=None),
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            health_collection=health,
            circuit=circuit,
            robots=gate,
            block_private_hosts=False,
        )

        # A delay is already owed, so the OTHER `fetch_will_happen` guard -- the one on the
        # sleep -- is exercised too. Without it a suppressed poll sleeps out the site's crawl
        # delay before being told it will not fetch: a caller blocked for up to the delay
        # ceiling to be handed a backoff result. The previous version never called
        # `note_fetched`, so the wait was zero either way and that guard was deletable green.
        gate.note_fetched(url)
        slept: list[float] = []

        async def _record(seconds: float) -> None:
            slept.append(seconds)

        with patch("asyncio.sleep", _record):
            result = await tool.execute(url=url, field_schema=schema)

        assert result.success is False, "the circuit should have suppressed this poll"
        assert slept == [], f"a suppressed poll waited {slept} before declining to fetch"
        assert pacer.keys == [], (
            "a suppressed poll spent the origin's shared token, so one walled target delays every sibling on that site"
        )

    async def test_the_sites_longer_wait_wins(self) -> None:
        """And a granted fleet turn must not shorten what the site itself asked for."""
        slept = await self._slept_waiting_for(self._pacer(claimed=True))

        assert slept, "nothing was waited"
        assert slept[0] == pytest.approx(10.0, abs=0.5), (
            f"the site asked 10s and the fleet owed nothing; the tool waited {slept[0]}s"
        )


class TestACancelledPollReturnsItsTurn:
    """SCR-6QF2: the leak the single guard in `execute` finally gave a home to.

    `claim_fleet_turn` consumes, and the sleep straight after it is the point this file's own
    comments call the EXPECTED cancellation site -- the tool advertises a deadline an honoured
    Crawl-delay can approach. So the ordinary case held the origin's shared budget down for a
    fetch that never happened.
    """

    async def test_a_cancellation_after_the_claim_gives_the_turn_back(self) -> None:
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        async def _fetch(_url: str) -> tuple[int, str]:
            return 200, "User-agent: *\nCrawl-delay: 10\n"

        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
        url, schema = "https://example.gov/cancelled-turn", {"employer": "str"}
        await _seed_recipe(recipes, await derived_target_id(url, schema), {"selectors": _SINGLE_STRATEGY})

        pacer = FakeDelayPacer()
        gate = RobotsGate(fetch=_fetch, delay_pacer=pacer)
        gate.note_fetched(url)  # a delay is owed, so the sleep below is real
        tool = ScrapeTool(
            recipe_collection=recipes,
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            robots=gate,
            block_private_hosts=False,
        )

        with (
            patch("asyncio.sleep", side_effect=asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            await tool.execute(url=url, field_schema=schema)

        # `fire_and_forget` schedules the refund as its own task rather than awaiting it, since
        # an await inside a cancellation handler re-raises before reaching the store. Yield once
        # so that task runs.
        await asyncio.sleep(0)

        assert pacer.keys == ["https://example.gov"], "the turn was never taken, so this asserts nothing"
        assert pacer.refunded == ["https://example.gov"], (
            "a cancelled poll kept the origin's shared turn, so a restart loop starves every other target on that site"
        )

    async def test_a_refused_turn_is_not_given_back(self) -> None:
        """A refusal consumed nothing, so refunding it credits the pod that DOES hold the turn.

        The sibling above covers a granted turn returned after a cancellation. This is the case
        that inverts the mechanism: `claim_fleet_turn` returns a positive wait when the claim is
        REFUSED, and a granted claim returns 0.0, so a caller reading the float alone cannot
        tell "took it" from "was told no" -- and the old code marked both as claimed. Under the
        scenario the refund was written for, a pod restarting in a loop, that added one spurious
        token per cancelled poll to a bucket sized for one.
        """
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        async def _fetch(_url: str) -> tuple[int, str]:
            return 200, "User-agent: *\nCrawl-delay: 10\n"

        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
        url, schema = "https://example.gov/refused-turn", {"employer": "str"}
        await _seed_recipe(recipes, await derived_target_id(url, schema), {"selectors": _SINGLE_STRATEGY})

        pacer = FakeDelayPacer(claimed=False, retry_after_seconds=25.0)
        gate = RobotsGate(fetch=_fetch, delay_pacer=pacer)
        gate.note_fetched(url)
        tool = ScrapeTool(
            recipe_collection=recipes,
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            robots=gate,
            block_private_hosts=False,
        )

        with (
            patch("asyncio.sleep", side_effect=asyncio.CancelledError()),
            pytest.raises(asyncio.CancelledError),
        ):
            await tool.execute(url=url, field_schema=schema)
        await asyncio.sleep(0)

        assert pacer.keys == ["https://example.gov"], "the claim was never attempted"
        assert pacer.refunded == [], (
            "a turn this pod was REFUSED was handed back anyway, crediting the bucket with a "
            "token another pod is currently holding"
        )

    async def test_an_uncancelled_poll_keeps_its_turn(self) -> None:
        """The turn is spent on a fetch that happened, so returning it would be wrong."""
        from threetears.core.collections.registry import CollectionRegistry
        from threetears.core.config import DefaultCoreConfig
        from threetears.scrape.collections import ScrapeExtractionCollection, ScrapeRecipeCollection

        async def _fetch(_url: str) -> tuple[int, str]:
            return 200, "User-agent: *\nCrawl-delay: 10\n"

        reg, cfg = CollectionRegistry(), DefaultCoreConfig(collection_flush="ALWAYS")
        recipes = ScrapeRecipeCollection(reg, cfg, nats_client=None)
        url, schema = "https://example.gov/kept-turn", {"employer": "str"}
        await _seed_recipe(recipes, await derived_target_id(url, schema), {"selectors": _SINGLE_STRATEGY})

        pacer = FakeDelayPacer()
        tool = ScrapeTool(
            recipe_collection=recipes,
            extraction_collection=ScrapeExtractionCollection(reg, cfg, nats_client=None),
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
            robots=RobotsGate(fetch=_fetch, delay_pacer=pacer),
            block_private_hosts=False,
        )

        with patch("asyncio.sleep", _noop_sleep):
            await tool.execute(url=url, field_schema=schema)
        await asyncio.sleep(0)

        assert pacer.keys == ["https://example.gov"]
        assert pacer.refunded == [], "a completed fetch gave back a turn it had legitimately spent"


async def _noop_sleep(_seconds: float) -> None:
    return None


class TestExecuteKeepsItsSingleExit:
    """`ScrapeTool.execute` documents a single-exit structure and nothing enforced it.

    The function is long by design: it is a sequence of independent gates (robots, the fetch
    circuit, a probe reservation, the crawl delay, the fleet pacer, a credential read, the render)
    and every one of them can decline. Its answer to that is one exit -- a gate records WHY in
    `error` or, when a refusal needs a whole `ToolResult` rather than a string, in `escalation`,
    and the tail returns it.

    That invariant lived in a comment addressed to "whoever adds the next gate", and a comment is
    not a constraint. An early return added in good faith would skip the tail, which is where the
    outcome is recorded against the target's health row -- so the failure mode is not a messy
    diff, it is a decline that never reaches the durable state the next poll reads.
    """

    def test_execute_has_exactly_one_return(self) -> None:
        """One `return`, checked structurally rather than by reading the function.

        Deliberately counts `return` statements rather than asserting a line number or a shape:
        the gates are expected to keep being added, and the only thing that must not change is
        how many ways out there are.
        """
        import ast
        import inspect

        from threetears.scrape.tool import ScrapeTool

        source = inspect.getsource(ScrapeTool.execute)
        tree = ast.parse(textwrap.dedent(source))
        returns = [node for node in ast.walk(tree) if isinstance(node, ast.Return)]

        assert len(returns) == 1, (
            f"`execute` has {len(returns)} return statements; it is documented as single-exit and "
            f"the tail is where an outcome is recorded against the health row. Use the `error` "
            f"sentinel for an error string, or a variable like `escalation` for a fuller result, "
            f"and let the tail return it."
        )


class TestSsrfGuard:
    """The SSRF guard, through ``ScrapeTool.execute``: a tool built with the secure default
    refuses a blocked target before any fetch, unless built with block_private_hosts=False.

    Every other tool in this suite opts out with ``block_private_hosts=False``, the documented
    knob for a caller that scrapes hosts the guard would refuse; these tests are the guard's
    own coverage, so they keep the default.
    """

    @staticmethod
    def _guarded_tool(driver: _FakeDriver) -> ScrapeTool:
        recipe_collection, extraction_collection = _collections()
        return ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": driver},
            api_key="k",
            robots=None,
        )

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/x",  # loopback
            "http://localhost/x",  # loopback by name
            "http://10.1.2.3/x",  # private
            "http://192.168.0.1/x",  # private
            "http://169.254.169.254/latest/meta-data/",  # cloud metadata (link-local)
            "ftp://example.com/x",  # disallowed scheme
            "file:///etc/passwd",  # disallowed scheme
            "not-a-url",  # no scheme/host
        ],
    )
    async def test_blocks_dangerous_urls(self, url: str) -> None:
        driver = _FakeDriver(_SINGLE_HTML)

        result = await self._guarded_tool(driver).execute(url=url, field_schema={"employer": "str"})

        assert (result.error or "").startswith("refused: ")
        assert driver.render_calls == [], "a refused target was fetched anyway"

    async def test_allows_public_ip_literal(self) -> None:
        # An IP literal resolves without a network lookup; 8.8.8.8 is public. The render
        # fails on purpose: reaching it is the claim, and stopping there keeps the call
        # away from the eval loop's model.
        driver = _FakeDriver(_SINGLE_HTML, raise_exc=RuntimeError("stop after the fetch"))

        result = await self._guarded_tool(driver).execute(
            url="https://8.8.8.8/robots.txt", field_schema={"employer": "str"}
        )

        assert not (result.error or "").startswith("refused: ")
        assert driver.render_calls == ["https://8.8.8.8/robots.txt"]

    async def test_blocks_hostname_resolving_to_private(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A public-looking hostname whose DNS answer is a private address.

        Not DNS rebinding, which the guard does not catch: that is a name answering
        differently between the guard's lookup and the one the client makes to connect.
        """
        fake = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 80))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: fake)
        driver = _FakeDriver(_SINGLE_HTML)

        result = await self._guarded_tool(driver).execute(
            url="http://evil.example.com/", field_schema={"employer": "str"}
        )

        assert (result.error or "").startswith("refused: ")
        assert "10.0.0.5" in (result.error or "")
        assert driver.render_calls == []

    async def test_blocks_hostname_with_an_unparseable_resolved_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """One record parses as public, the other does not parse at all: the host is refused.

        Skipping the unparseable record let the fetch through on the public record's word, and
        the connect step could then dial the record nobody classified.
        """
        fake = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 80)),
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("not-an-ip", 80, 0, 0)),
        ]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: fake)
        # Fails if reached, so a guard that lets the host through stops at the render rather
        # than going on to the extraction model.
        driver = _FakeDriver(_SINGLE_HTML, raise_exc=RuntimeError("stop after the fetch"))

        result = await self._guarded_tool(driver).execute(
            url="http://mixed.example.com/", field_schema={"employer": "str"}
        )

        assert (result.error or "").startswith("refused: ")
        assert "not-an-ip" in (result.error or "")
        assert driver.render_calls == []

    @pytest.mark.asyncio
    async def test_execute_refuses_a_blocked_target(self) -> None:
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
        )
        result = await tool.execute(url="http://127.0.0.1:8420/x", field_schema={"employer": "str"})
        assert result.success is False
        assert "refused" in (result.error or "")

    @pytest.mark.asyncio
    async def test_execute_logs_a_warning_when_it_refuses(self, caplog: pytest.LogCaptureFixture) -> None:
        """An SSRF refusal is a security event: it must leave a host-side WARNING
        trace, not only a returned error (unlike a benign input-validation error)."""
        recipe_collection, extraction_collection = _collections()
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML)},
            api_key="k",
        )
        with caplog.at_level(logging.WARNING, logger="threetears.scrape.tool"):
            await tool.execute(url="http://127.0.0.1:8420/x", field_schema={"employer": "str"})
        assert any(
            rec.levelno == logging.WARNING and "SSRF guard refused" in rec.getMessage() for rec in caplog.records
        ), "expected a WARNING naming the SSRF refusal"

    @pytest.mark.asyncio
    async def test_execute_allows_private_target_when_guard_disabled(self) -> None:
        """block_private_hosts=False opts a deployment that scrapes internal targets out of the guard."""
        recipe_collection, extraction_collection = _collections()
        url = "http://127.0.0.1/warn"
        target_id = await derived_target_id(url, {"employer": "str", "affected_count": "int"})
        await _seed_recipe(recipe_collection, target_id, {"selectors": _SINGLE_STRATEGY})
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML, final_url=url)},
            api_key="k",
            block_private_hosts=False,
        )
        result = await tool.execute(url=url, field_schema={"employer": "str", "affected_count": "int"})
        # Reached the fetch/extract path (recipe reuse, no network) rather than being SSRF-refused.
        assert result.success is True
        assert result.metadata is not None
        assert result.metadata["validation_status"] == "validated"


class TestScrapeToolModelOutage:
    """A model call the eval loop depended on failed every attempt.

    The page was fetched, so the fetch circuit hears a reachable target. The extraction was
    never attempted in any meaningful sense, so nothing is persisted and the caller is told
    so in ``error``, under its own status rather than as ``"failed"``.
    """

    async def test_an_outage_is_answered_as_model_unavailable_and_persists_nothing(self) -> None:
        recipe_collection, extraction_collection = _collections()
        health_collection = ScrapeTargetHealthCollection(get_registry(), get_config(), nats_client=None)
        url = "https://example.gov/model-down"
        schema = {"employer": "str", "affected_count": "int"}
        target_id = await derived_target_id(url, schema)
        circuit = TargetCircuit(health_collection, policy=BackoffPolicy(failure_threshold=5))
        # One earlier failed fetch, so the health row exists and has something to clear.
        await circuit.record_blocked(target_id)
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            health_collection=health_collection,
            circuit=circuit,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML, final_url=url)},
            api_key="k",
            block_private_hosts=False,
        )

        def _down(*_args: object, **_kwargs: object) -> SimpleNamespace:
            async def _ainvoke(_prompt: object) -> None:
                raise RuntimeError("provider down")

            return SimpleNamespace(with_structured_output=lambda _schema, **_kw: SimpleNamespace(ainvoke=_ainvoke))

        with (
            patch("threetears.scrape.llm_retry.create_chat_model", side_effect=_down),
            patch("threetears.scrape.llm_retry.asyncio.sleep", AsyncMock()),
        ):
            result = await tool.execute(url=url, field_schema=schema)

        assert not result.success
        assert json.loads(result.content) == {
            "target_id": target_id,
            "validation_status": MODEL_UNAVAILABLE_STATUS,
            "records": [],
        }
        assert result.metadata is not None
        assert result.metadata["validation_status"] == MODEL_UNAVAILABLE_STATUS
        assert result.error is not None
        assert result.error.startswith(
            f"{MODEL_UNAVAILABLE_STATUS}: scrape candidate generation: all 6 attempts failed"
        )
        assert "RuntimeError: provider down" in result.error
        assert await extraction_collection.list_all() == []
        assert await recipe_collection.get(target_id) is None
        health = await health_collection.get(target_id)
        assert health is not None
        assert health.circuit_state == "closed", "a fetched page is a reachable target, whatever the model did"
        assert health.consecutive_fetch_failures == 0

    async def test_a_call_that_outlived_the_loops_deadline_is_answered_the_same_way(self) -> None:
        recipe_collection, extraction_collection = _collections()
        url = "https://example.gov/model-hung"
        schema = {"employer": "str", "affected_count": "int"}
        tool = ScrapeTool(
            recipe_collection=recipe_collection,
            extraction_collection=extraction_collection,
            drivers={"nodriver": _FakeDriver(_SINGLE_HTML, final_url=url)},
            api_key="k",
            block_private_hosts=False,
        )
        hung = StructuredCallTimeoutError(
            "scrape multi-row judge", deadline_seconds=120.0, model_id="m", last_error=TimeoutError()
        )
        with patch("threetears.scrape.tool.run_eval_loop", AsyncMock(side_effect=hung)):
            result = await tool.execute(url=url, field_schema=schema)

        assert not result.success
        assert result.metadata is not None
        assert result.metadata["validation_status"] == MODEL_UNAVAILABLE_STATUS
        assert result.error is not None
        assert "scrape multi-row judge: no answer within the 120.0s deadline" in result.error
