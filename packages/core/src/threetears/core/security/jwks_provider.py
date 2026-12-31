"""Cached provider of the Hub's JWKS for identity-token verifiers (registry proxy + tool pods).

The Hub publishes its public JWKS -- the keys identity tokens are signed under -- via NATS
request/reply on :meth:`Subjects.hub_jwks`. Verifiers call :func:`verify_identity_token` with a
JWKS dict on the hot path, so they need it synchronously. This provider fetches the JWKS once at
:meth:`start` and refreshes it on a background interval; ``__call__`` returns the cached dict with
no IO. Public material only -- nothing here is secret.

Fail-closed: before the first successful fetch the cache is an EMPTY JWKS (``{"keys": []}``), so a
token verifies against no key and is rejected. A later refresh FAILURE keeps the last good JWKS
(tolerating a transient Hub blip and overlap-window key rotation), logged but never cleared to
empty -- only the never-yet-fetched initial state is empty.

Self-healing on a Hub re-key: the steady interval would otherwise reject a VALID token signed under a
freshly-rotated key for up to a full ``refresh_interval``. So the provider also exposes
:meth:`refresh_now` -- a verifier whose verification failed with a kid-not-in-cache miss triggers ONE
immediate refresh and re-verifies, so the re-key heals on the FIRST failed-but-valid token.
:meth:`refresh_now` is debounced (one in-flight refresh) and rate-limited (one Hub fetch per short
window) so a flood of bad tokens cannot stampede the Hub. The background refresh loop is a supervisor
loop: no exception type can end it (only cancellation), so the self-heal source never dies. The
:attr:`is_warmed` flag exposes the first-fetch-succeeded state so a consuming verifier can gate its
k8s readiness on the cache being able to verify anything at all.

**A reply is never trusted blind.** Any client in the account can get bytes delivered onto the
fetch's reply inbox, so every reply goes through one
:class:`~threetears.core.security.jwks_trust.JwksTrust`: the hub's signed statement is checked
against the root pinned in ``THREETEARS_HUB_JWKS_ROOT_PUBLIC_KEY``; an unsigned reply is taken only
while the hub JWKS door's window is open and the hub has not yet signed one; a key a verified reply
brought in is held through the rotation overlap, and a key only an unsigned reply vouched for is
dropped by the next reply that omits it. The reactive refresh runs through a
:class:`~threetears.core.security.jwks_trust.RefreshGate`, once per window whatever the callers.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from threetears.nats import Subjects
from threetears.observe import contain, NextDelay, PeriodicTask, get_logger

from threetears.core.security.door_proof import DoorProofSwitch, process_door_proofs
from threetears.core.security.jwks_trust import (
    HUB_JWKS_STATEMENT_WINDOW,
    REACTIVE_REFRESH_WINDOW_SECONDS,
    THUMBPRINT_WINDOW,
    JwksKeyring,
    JwksTrust,
    RefreshGate,
    hub_jwks_root_public_key_from_env,
)

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from threetears.nats import NatsClient

__all__ = ["CachedHubJwksProvider"]

log = get_logger(__name__)

_EMPTY_JWKS: dict[str, Any] = {"keys": []}

#: the issuer a hub JWKS statement names.
HUB_JWKS_ISSUER = "hub"


class CachedHubJwksProvider:
    """fetches + caches the Hub JWKS so a verifier's sync ``jwks_provider()`` returns it with no IO.

    :param nats_client: connected canonical :class:`threetears.nats.NatsClient` (the fetch transport)
    :ptype nats_client: NatsClient
    :param request_timeout_seconds: per-fetch request/reply timeout; sourced from the caller's
        config layer (no default here -- timeouts are configuration, not a buried magic number)
    :ptype request_timeout_seconds: float
    :param refresh_interval_seconds: seconds between background refreshes once the cache is warm
    :ptype refresh_interval_seconds: float
    :param initial_retry_interval_seconds: seconds between retries BEFORE the first successful fetch.
        Short so a verifier that started before the Hub's JWKS responder was up warms within seconds
        rather than waiting a full ``refresh_interval`` -- under enforce an empty cache rejects every
        call, so a slow cold-start warm is a multi-minute reject window.
    :ptype initial_retry_interval_seconds: float
    :param reactive_min_interval_seconds: the rate-limit window for :meth:`refresh_now`. After a
        reactive refresh runs, further reactive triggers inside this window are suppressed so a flood
        of bad (kid-miss) tokens cannot stampede the Hub: at most ONE reactive Hub fetch per window,
        on top of the at-most-one-in-flight collapse a concurrency lock provides. Short so a genuine
        Hub re-key still self-heals on the first failed-but-valid token within seconds.
    :ptype reactive_min_interval_seconds: float
    :param root_public_key: the hub's pinned JWKS root key, delivered by deployment configuration;
        read from the pod environment when not given, which refuses to be without one
        (:func:`~threetears.core.security.jwks_trust.hub_jwks_root_public_key_from_env`)
    :ptype root_public_key: Ed25519PublicKey | None
    :param statement_switch: the hub JWKS statement door's switch; the process registry's
        (:func:`~threetears.core.security.door_proof.process_door_proofs`) when not given
    :ptype statement_switch: DoorProofSwitch | None
    :param thumbprint_switch: the thumbprint window's switch; the process registry's when not given
    :ptype thumbprint_switch: DoorProofSwitch | None
    :param keyring: the key set with each key's provenance; a fresh one when not given
    :ptype keyring: JwksKeyring | None
    :param namespace: the subject namespace its requests to the hub are built in; the process's default when None (a
        server provisioning it names its own, so two servers in one process never share one)
    :ptype namespace: str | None
    """

    def __init__(
        self,
        nats_client: NatsClient,
        *,
        request_timeout_seconds: float,
        refresh_interval_seconds: float = 300.0,
        initial_retry_interval_seconds: float = 2.0,
        reactive_min_interval_seconds: float = REACTIVE_REFRESH_WINDOW_SECONDS,
        root_public_key: Ed25519PublicKey | None = None,
        statement_switch: DoorProofSwitch | None = None,
        thumbprint_switch: DoorProofSwitch | None = None,
        keyring: JwksKeyring | None = None,
        namespace: str | None = None,
    ) -> None:
        self._nc = nats_client
        self._namespace = namespace
        doors = process_door_proofs()
        self._trust = JwksTrust(
            door="hub.jwks",
            issuer=HUB_JWKS_ISSUER,
            root_public_key=root_public_key if root_public_key is not None else hub_jwks_root_public_key_from_env(),
            statement_switch=statement_switch or doors.switch(HUB_JWKS_STATEMENT_WINDOW),
            thumbprint_switch=thumbprint_switch or doors.switch(THUMBPRINT_WINDOW),
            keyring=keyring,
        )
        if not all(0 < v < float("inf") for v in (refresh_interval_seconds, initial_retry_interval_seconds)):
            raise ValueError(
                "refresh_interval_seconds and initial_retry_interval_seconds must be positive, got "
                f"{refresh_interval_seconds} and {initial_retry_interval_seconds}"
            )
        self._refresh_interval = refresh_interval_seconds
        self._initial_retry_interval = initial_retry_interval_seconds
        self._request_timeout = request_timeout_seconds
        self._jwks: dict[str, Any] = dict(_EMPTY_JWKS)
        self._loop: PeriodicTask | None = None
        #: resolved when a start in progress finishes; overlapping starts wait on it
        self._start_done: asyncio.Future[None] | None = None
        #: set by stop(); a start in progress checks it before building its loop
        self._stop_requested = False
        #: True after the first SUCCESSFUL fetch; gates the fast cold-start retry vs the steady loop
        self._warmed = False
        #: the reactive refresh: concurrent triggers share one in-flight fetch, one per window
        self._refresh_gate = RefreshGate(self.refresh, window_seconds=reactive_min_interval_seconds)

    @property
    def is_warmed(self) -> bool:
        """whether the FIRST successful JWKS fetch has populated the cache.

        Before this flips ``True`` the cache is empty and every token verifies against no key (fail
        closed), so a consuming verifier gates its k8s readiness on it: report NOT-READY until warmed
        so the verifier does not accept calls it would immediately fail closed.

        :return: True once at least one fetch has succeeded
        :rtype: bool
        """
        return self._warmed

    def __call__(self) -> dict[str, Any]:
        """return the cached JWKS (sync, no IO); EMPTY until the first successful fetch.

        :return: the current cached JWKS document
        :rtype: dict[str, Any]
        """
        return self._jwks

    async def start(self) -> None:
        """best-effort initial fetch, then a background refresh loop.

        A failed initial fetch does NOT raise -- the verifier must still come up; the cache stays
        empty (fail closed) and the refresh loop retries. A ``start`` overlapping one already in
        progress returns when that one has finished (so "started" means the same thing to both); one
        made while the loop runs is a no-op. A ``stop`` made during the initial fetch wins: no loop
        is started once the fetch returns.

        :return: nothing
        :rtype: None
        """
        if self._loop is not None and self._loop.running:
            return
        if self._start_done is not None:
            await asyncio.shield(self._start_done)
            return
        # claimed BEFORE the await: two overlapping starts would otherwise both build a loop, leaving
        # one that stop() never reaches.
        self._start_done = asyncio.get_running_loop().create_future()
        self._stop_requested = False
        try:
            await self.refresh()
            if not self._stop_requested:
                # Until the first SUCCESSFUL fetch the loop retries on the short ``initial_retry_interval``
                # so a verifier whose initial fetch raced the Hub's responder at boot warms within seconds
                # (under enforce an empty cache rejects every call); after the first success it settles to
                # the steady ``refresh_interval``. The loop is a supervisor: it must be unkillable, because
                # a Hub re-key only self-heals while it keeps running -- _refresh_pass never raises, and
                # only cancellation (``stop``) ends it.
                self._loop = PeriodicTask(
                    self._refresh_pass,
                    # a pass never raises (see _refresh_pass) and always returns the delay it wants, so
                    # the interval is only the fallback.
                    interval=self._refresh_interval,
                    first_delay=self._next_delay(),
                    # the two cadences are the provider's own validated configuration, so neither is floored
                    min_delay=min(self._initial_retry_interval, self._refresh_interval),
                    name="hub-jwks-refresh",
                    logger=log,
                )
                self._loop.start()
        finally:
            done, self._start_done = self._start_done, None
            done.set_result(None)

    async def stop(self) -> None:
        """cancel the background refresh loop -- including one a start in progress would build.

        :return: nothing
        :rtype: None
        """
        self._stop_requested = True
        loop, self._loop = self._loop, None
        if loop is not None:
            await loop.stop()

    async def refresh(self) -> None:
        """fetch the JWKS once; on failure keep the last good cache (never clear to empty).

        Called by :meth:`start` and the background loop; safe to call directly to force a refresh.

        :return: nothing
        :rtype: None
        """
        try:
            response = await self._nc.request_raw(
                subject=Subjects.hub_jwks(namespace=self._namespace),
                payload=b"",
                timeout=timedelta(seconds=self._request_timeout),
            )
            jwks = json.loads(response)
            if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
                raise ValueError("hub jwks reply is not a JWKS document")
            if not jwks["keys"]:
                # a shape-valid but EMPTY keyset can verify NOTHING (every token rejects fail-closed),
                # so treat it like a transient blip: keep the last-good cache (never clear to empty)
                # and stay UN-warmed, so the readiness gate keeps holding traffic and the fast
                # cold-start retry continues until the Hub serves a real key. a keyless Hub JWKS is a
                # misconfiguration, not a reason to report ready.
                log.warning("hub jwks reply has no keys; keeping cached keys, staying un-warmed")
                return
            judgement, merged = self._trust.take(jwks)
            if merged is None:
                return
            self._jwks = self._trust.keyring.document()
            self._warmed = True
            if merged.added or merged.retired:
                log.info(
                    "hub jwks keys changed",
                    extra={
                        "extra_data": {
                            "added": list(merged.added),
                            "retired": list(merged.retired),
                            "trust": judgement.trust.value,
                        }
                    },
                )
            log.debug("hub jwks refreshed: keys=%d held=%d", len(self._jwks["keys"]), len(merged.held))
        except Exception as exc:
            # tolerate a transient Hub blip + overlap-window rotation: keep the last good JWKS,
            # logged. only the never-yet-fetched initial state is empty (fail closed). the catch is
            # broadened from (RequestError, ValueError) to Exception on purpose -- once Hub-backed a
            # fetch can raise far beyond those (ConnectionError, TimeoutError, a transport-level
            # error), and NONE of them may end the background refresh loop or escape a reactive
            # trigger. CancelledError is a BaseException (not Exception), so cooperative cancellation
            # still propagates and :meth:`stop` cancels cleanly.
            contain(
                exc,
                log=log,
                what="hub jwks refresh failed; keeping cached keys",
                extra={"reason": type(exc).__name__, "detail": str(exc)},
            )

    async def refresh_now(self) -> bool:
        """trigger at most ONE immediate JWKS refresh, debounced + rate-limited; for reactive re-key.

        The reactive companion to the steady loop: when token verification fails because the cached
        JWKS holds no key for the token's ``kid`` (a Hub re-key, or a stale cache after a Hub pod
        move), the consuming verifier calls this so a VALID-but-unverifiable token self-heals on the
        FIRST such failure instead of waiting up to a full ``refresh_interval`` for the steady tick.

        Two guards keep a flood of bad tokens from stampeding the Hub:

        - **collapse** -- a concurrency lock serializes triggers, so concurrent callers ride a SINGLE
          in-flight refresh rather than each firing their own Hub request;
        - **rate-limit** -- after a reactive refresh runs, triggers within ``reactive_min_interval``
          are suppressed, so a sustained flood of unverifiable tokens drives at most one Hub fetch
          per window. A genuinely-forged kid then costs one fetch per window, not one per token.

        :return: ``True`` if a refresh actually ran in this call, ``False`` if suppressed by the
            rate-limit (a refresh ran recently; the consumer should still re-verify against the cache
            either way -- a concurrent/recent refresh may already have brought the key)
        :rtype: bool
        """
        return await self._refresh_gate.run()

    def _next_delay(self) -> float:
        """the sleep before the next refresh: short until the first success, then the steady interval.

        :return: seconds
        :rtype: float
        """
        return self._refresh_interval if self._warmed else self._initial_retry_interval

    async def _refresh_pass(self) -> NextDelay:
        """one refresh; returns the delay before the next.

        :meth:`refresh` already keeps-last-good and logs the failures it models. This belt-and-braces
        guard catches anything else (a future programming error in the body) so the pass still returns
        the cadence the provider's state calls for: short until warm, steady after.

        :return: the delay until the next pass
        :rtype: NextDelay
        """
        try:
            await self.refresh()
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- a supervisor loop: a Hub re-key only self-heals while it keeps running
            contain(
                exc,
                log=log,
                what="hub jwks refresh loop iteration failed; loop continues",
                extra={"reason": type(exc).__name__, "detail": str(exc)},
            )
        return NextDelay(self._next_delay())
