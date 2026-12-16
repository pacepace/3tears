"""Unit tests for the ScrapeDriver interface, NodriverSidecarDriver, and the
scrape collections' entity logic.

All tests are fully mocked/in-memory -- no network calls, no sidecar
container. This package ships no live-sidecar suite of its own: proving a
real Chromium render end to end needs the container running, so it belongs
to whoever operates one.
"""

from __future__ import annotations

import functools
import json
from typing import Any

import httpx
import pytest
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.scrape.collections import (
    ScrapeExtraction,
    ScrapeExtractionCollection,
    ScrapeRecipe,
    ScrapeTarget,
    ScrapeTargetCollection,
)
from threetears.scrape.driver import NavStep, NetworkCall, RenderedPage, ScrapeDriver
from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver, NodriverSidecarError

_test_config = DefaultCoreConfig()


@functools.cache
def get_registry() -> CollectionRegistry:
    # built on first use, inside a test, not at import: a registry mints its origin id from the clock and
    # randomness, which at import would count against every later test in the process
    return CollectionRegistry()


def get_config() -> DefaultCoreConfig:
    return _test_config


# ===========================================================================
# RenderedPage / ScrapeDriver
# ===========================================================================


class TestRenderedPage:
    def test_construction(self) -> None:
        page = RenderedPage(html="<html></html>", status=200, final_url="https://example.gov", timing_ms=123.4)
        assert page.html == "<html></html>"
        assert page.status == 200
        assert page.final_url == "https://example.gov"
        assert page.timing_ms == 123.4

    def test_network_calls_defaults_to_empty_list(self) -> None:
        page = RenderedPage(html="", status=200, final_url="https://example.gov", timing_ms=1.0)
        assert page.network_calls == []

    def test_network_calls_default_is_not_a_shared_mutable(self) -> None:
        """A dataclass field default must be a fresh list per instance, not
        one list object shared (and silently accumulated into) across every
        RenderedPage ever constructed."""
        page_a = RenderedPage(html="", status=200, final_url="https://example.gov", timing_ms=1.0)
        page_b = RenderedPage(html="", status=200, final_url="https://example.gov", timing_ms=1.0)
        page_a.network_calls.append(NetworkCall(url="x", method="GET", status=200, content_type="", body=""))
        assert page_b.network_calls == []


class TestScrapeDriverIsAbstract:
    def test_cannot_instantiate_directly(self) -> None:
        with pytest.raises(TypeError):
            ScrapeDriver()  # type: ignore[abstract]


# ===========================================================================
# NodriverSidecarDriver
# ===========================================================================


class TestNodriverSidecarDriver:
    def test_name(self) -> None:
        driver = NodriverSidecarDriver("http://localhost:8088")
        assert driver.name == "nodriver"

    async def test_render_success_parses_response(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = request.content
            return httpx.Response(
                200,
                json={
                    "html": "<html>ok</html>",
                    "status": 200,
                    "final_url": "https://example.gov/page",
                    "timing_ms": 456.7,
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        page = await driver.render("https://example.gov/page", timeout=15.0, wait_for=".content")

        assert captured["url"] == "http://sidecar.test/v1/render"
        assert page == RenderedPage(
            html="<html>ok</html>", status=200, final_url="https://example.gov/page", timing_ms=456.7
        )
        await client.aclose()

    async def test_render_sends_request_payload_shape(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured["payload"] = _json.loads(request.content)
            return httpx.Response(
                200, json={"html": "", "status": 200, "final_url": "https://example.gov", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        await driver.render("https://example.gov", timeout=9.5, wait_for=None)

        assert captured["payload"] == {
            "url": "https://example.gov",
            "timeout": 9.5,
            "wait_for": None,
            "capture_network": False,
            "nav_steps": None,
        }
        await client.aclose()

    async def test_render_forwards_capture_network_flag(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured["payload"] = _json.loads(request.content)
            return httpx.Response(
                200, json={"html": "", "status": 200, "final_url": "https://example.gov", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        await driver.render("https://example.gov", capture_network=True)

        assert captured["payload"]["capture_network"] is True
        await client.aclose()

    async def test_render_forwards_nav_steps_as_plain_dicts(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured["payload"] = _json.loads(request.content)
            return httpx.Response(
                200, json={"html": "", "status": 200, "final_url": "https://example.gov", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)
        steps = [NavStep(action="click", selector="#search"), NavStep(action="fill", selector="#q", value="hi")]

        await driver.render("https://example.gov", nav_steps=steps)

        assert captured["payload"]["nav_steps"] == [
            {"action": "click", "selector": "#search", "value": None, "ms": None},
            {"action": "fill", "selector": "#q", "value": "hi", "ms": None},
        ]
        await client.aclose()

    async def test_render_omits_nav_steps_key_when_none(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured["payload"] = _json.loads(request.content)
            return httpx.Response(
                200, json={"html": "", "status": 200, "final_url": "https://example.gov", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        await driver.render("https://example.gov")

        assert captured["payload"]["nav_steps"] is None
        await client.aclose()

    async def test_render_parses_network_calls_from_response(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "html": "<html></html>",
                    "status": 200,
                    "final_url": "https://example.gov",
                    "timing_ms": 1.0,
                    "network_calls": [
                        {
                            "url": "https://example.gov/api/notices",
                            "method": "GET",
                            "status": 200,
                            "content_type": "application/json",
                            "body": '{"notices": []}',
                        }
                    ],
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        page = await driver.render("https://example.gov", capture_network=True)

        assert page.network_calls == [
            NetworkCall(
                url="https://example.gov/api/notices",
                method="GET",
                status=200,
                content_type="application/json",
                body='{"notices": []}',
            )
        ]
        await client.aclose()

    async def test_render_omits_network_calls_key_defaults_to_empty(self) -> None:
        """A sidecar response with no network_calls key at all (older sidecar,
        or capture_network=False) must not crash the parse."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"html": "", "status": 200, "final_url": "https://example.gov", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        page = await driver.render("https://example.gov")

        assert page.network_calls == []
        await client.aclose()

    async def test_render_raises_on_sidecar_error_body(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(504, json={"error": {"code": "navigation_timeout", "message": "page did not load"}})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        with pytest.raises(NodriverSidecarError) as exc_info:
            await driver.render("https://example.gov")

        assert exc_info.value.code == "navigation_timeout"
        assert exc_info.value.message == "page did not load"
        await client.aclose()

    async def test_render_raises_on_transport_failure(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        with pytest.raises(NodriverSidecarError) as exc_info:
            await driver.render("https://example.gov")

        assert exc_info.value.code == "transport"
        await client.aclose()

    async def test_a_non_json_error_body_still_raises_the_driver_error(self) -> None:
        """A 5xx the sidecar did not write -- an ingress or proxy page -- has no JSON body.

        It must still surface as this driver's documented error, not as a bare decode error
        from inside the driver that no caller is written to catch.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="<html>service unavailable</html>")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        driver = NodriverSidecarDriver("http://sidecar.test", client=client)

        with pytest.raises(NodriverSidecarError) as exc_info:
            await driver.render("https://example.gov")

        assert exc_info.value.code == "unknown"
        assert "service unavailable" in exc_info.value.message
        await client.aclose()


# ===========================================================================
# ScrapeExtraction entity defaults (no eval loop, no enrichment pass involved)
# ===========================================================================


class TestScrapeExtractionDefaults:
    def test_pre_eval_loop_fields_default_none(self) -> None:
        entity = ScrapeExtraction(
            {
                "target_id": "warn_act_ca",
                "source_url": "https://edd.ca.gov/warn",
                "structured_fields": {"employer": "Acme"},
            }
        )
        assert entity.extraction_recipe_id is None
        assert entity.field_confidences is None
        assert entity.enrichment_notes is None

    def test_validation_status_defaults_needs_review(self) -> None:
        entity = ScrapeExtraction({"target_id": "warn_act_ca", "source_url": "https://edd.ca.gov/warn"})
        assert entity.validation_status == "needs_review"

    def test_id_auto_generated_as_uuid7(self) -> None:
        entity = ScrapeExtraction({"target_id": "warn_act_ca", "source_url": "https://edd.ca.gov/warn"})
        assert entity.id
        # uuid7's version nibble is 7 (positions per RFC 9562)
        assert entity.id[14] == "7"

    def test_explicit_fields_are_not_overridden_by_defaults(self) -> None:
        entity = ScrapeExtraction(
            {
                "target_id": "warn_act_ca",
                "source_url": "https://edd.ca.gov/warn",
                "extraction_recipe_id": "recipe-1",
                "validation_status": "validated",
            }
        )
        assert entity.extraction_recipe_id == "recipe-1"
        assert entity.validation_status == "validated"

    def test_structured_fields_round_trips_dict(self) -> None:
        entity = ScrapeExtraction(
            {
                "target_id": "warn_act_ca",
                "source_url": "https://edd.ca.gov/warn",
                "structured_fields": {"employer": "Acme"},
            }
        )
        assert entity.structured_fields == {"employer": "Acme"}


class TestScrapeTargetAndRecipe:
    def test_scrape_target_reads_fields(self) -> None:
        target = ScrapeTarget(
            {
                "target_id": "warn_act_ca",
                "url": "https://edd.ca.gov/warn",
                "driver_backend": "nodriver",
                "rate_limit_key": "warn_act_state_sites",
                "cadence": "daily",
            }
        )
        assert target.target_id == "warn_act_ca"
        assert target.driver_backend == "nodriver"
        assert target.rate_limit_key == "warn_act_state_sites"

    def test_scrape_recipe_failure_count_defaults_zero(self) -> None:
        recipe = ScrapeRecipe({"target_id": "warn_act_ca", "extraction_strategy": {}})
        assert recipe.consecutive_validation_failures == 0


# ===========================================================================
# ScrapeExtractionCollection persistence (in-memory L3 fallback)
# ===========================================================================


class TestScrapeExtractionCollection:
    async def test_save_and_get_round_trips(self) -> None:
        collection = ScrapeExtractionCollection(get_registry(), get_config(), nats_client=None)
        entity = collection.create(
            {
                "target_id": "warn_act_ca",
                "source_url": "https://edd.ca.gov/warn",
                "structured_fields": {"employer": "Acme Corp"},
            }
        )
        await collection.save_entity(entity)

        fetched = await collection.get(entity.id)
        assert fetched is not None
        assert fetched.target_id == "warn_act_ca"
        assert fetched.structured_fields == {"employer": "Acme Corp"}
        assert fetched.extraction_recipe_id is None
        assert fetched.validation_status == "needs_review"

    async def test_table_name(self) -> None:
        collection = ScrapeExtractionCollection(get_registry(), get_config(), nats_client=None)
        assert collection.table_name == "scrape_extractions"


class TestScrapeTargetCollection:
    async def test_save_and_get_round_trips(self) -> None:
        collection = ScrapeTargetCollection(get_registry(), get_config(), nats_client=None)
        entity = collection.create(
            {
                "target_id": "warn_act_ca",
                "url": "https://edd.ca.gov/warn",
                "driver_backend": "nodriver",
                "rate_limit_key": "warn_act_state_sites",
                "cadence": "daily",
            }
        )
        await collection.save_entity(entity)

        fetched = await collection.get("warn_act_ca")
        assert fetched is not None
        assert fetched.url == "https://edd.ca.gov/warn"


class TestSidecarDriverEgress:
    async def test_a_configured_exit_is_sent_with_the_render(self) -> None:
        """The producer for `egress_proxy`, which had none.

        A request field with no producer is a field nothing can reach: the sidecar honoured it
        and no driver in this package ever set it, so per-target egress was reachable only by
        hand-building a payload.
        """
        import httpx
        from threetears.core.egress import ProxyEgress
        from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver

        sent: dict[str, Any] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            sent.update(json.loads(request.content))
            return httpx.Response(
                200, json={"html": "<html></html>", "status": 200, "final_url": "https://x", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        driver = NodriverSidecarDriver(
            "http://sidecar:8088", client=client, egress=ProxyEgress("tor", "socks5://tor:9050")
        )

        await driver.render("https://example.gov/x")

        assert sent.get("egress_proxy") == "socks5://tor:9050"

    async def test_no_exit_configured_sends_no_field(self) -> None:
        """A sidecar built before per-context proxying still accepts the payload."""
        import httpx
        from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver

        sent: dict[str, Any] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            sent.update(json.loads(request.content))
            return httpx.Response(
                200, json={"html": "<html></html>", "status": 200, "final_url": "https://x", "timing_ms": 1.0}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        await NodriverSidecarDriver("http://sidecar:8088", client=client).render("https://example.gov/x")

        assert "egress_proxy" not in sent

    async def test_the_exit_name_is_sent_so_the_echo_is_not_a_placeholder(self) -> None:
        """`egress_name` had no producer, so the sidecar's echo evaluated to the literal
        "unnamed" for every proxied render -- a field that existed on both ends and carried
        nothing either way."""
        import httpx
        from threetears.core.egress import ProxyEgress
        from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver

        sent: dict[str, Any] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            sent.update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "html": "<html></html>",
                    "status": 200,
                    "final_url": "https://x",
                    "timing_ms": 1.0,
                    "egress": "tor",
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        driver = NodriverSidecarDriver(
            "http://sidecar:8088", client=client, egress=ProxyEgress("tor", "socks5://tor:9050")
        )

        page = await driver.render("https://example.gov/x")

        assert sent.get("egress_name") == "tor"
        # And the reported exit reaches the caller, rather than being assumed from what was sent.
        assert page.egress == "tor"

    async def test_selecting_the_default_route_is_sent_as_a_selection(self) -> None:
        """`DirectEgress` has to reach the wire as an instruction, not as an omission.

        The sidecar applies a container-wide `--proxy-server` at launch, so anything it reads as
        "the caller expressed no preference" falls through to that proxy. If this driver sent
        `egress_proxy: null` for `DirectEgress`, a target explicitly configured to leave by the
        default route would leave by the container's exit instead -- silently, and while the
        response still said `direct`.

        Contrast `test_no_egress_configured_sends_no_proxy_argument` above: omitting the key
        entirely is the correct wire form for "nothing was configured", and this is the correct
        one for "the default route was chosen". The whole value of `DirectEgress` is that those
        are different requests.
        """
        import httpx
        from threetears.core.egress import DirectEgress
        from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver

        sent: dict[str, Any] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            sent.update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "html": "<html></html>",
                    "status": 200,
                    "final_url": "https://x",
                    "timing_ms": 1.0,
                    "egress": "direct",
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        driver = NodriverSidecarDriver("http://sidecar:8088", client=client, egress=DirectEgress())

        page = await driver.render("https://example.gov/x")

        assert sent.get("egress_proxy") is not None, (
            "the default route was sent as an absent proxy, which the sidecar reads as "
            "'no preference' and answers with the container's own exit"
        )
        assert sent["egress_name"] == "direct"
        assert page.egress == "direct"

    async def test_the_reported_exit_is_the_sidecars_not_the_drivers_assumption(self) -> None:
        """An older sidecar that ignores the proxy argument reports its own exit.

        That mismatch is the point. The driver stamps what the SIDECAR reported rather than
        what it asked for, so a dropped argument shows up as a disagreement instead of being
        recorded as an exit that was never taken.

        Reported, not observed: the sidecar derives its answer from the request too, so this
        catches a sidecar that ignored the argument, not a proxy Chromium accepted and then
        failed to use. Nothing inside either process can see that second case.
        """
        import httpx
        from threetears.core.egress import ProxyEgress
        from threetears.scrape.drivers.nodriver_sidecar import NodriverSidecarDriver

        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "html": "<html></html>",
                    "status": 200,
                    "final_url": "https://x",
                    "timing_ms": 1.0,
                    "egress": "direct",
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        driver = NodriverSidecarDriver(
            "http://sidecar:8088", client=client, egress=ProxyEgress("tor", "socks5://tor:9050")
        )

        page = await driver.render("https://example.gov/x")

        assert page.egress == "direct", "the driver reported the exit it asked for, not the one used"
