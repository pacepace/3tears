"""configuration dataclasses for dict-state-detection enforcement.

the dict-state-detection domain enforces a single contract: persistent
state attached to ``self`` in ``__init__`` methods must not be a raw
``dict`` / ``OrderedDict``. shared / cached state belongs in a 3tears L1
backend (``SQLiteBackend``) for pod-local cache or NATS KV for
cross-instance sharing. raw dicts are flagged so they cannot silently
become a hidden cache layer that disagrees with the rest of the system
on lifetime, eviction, and persistence.

the rule is universal — it does not vary per repo — but two per-repo
allowlist surfaces let consumers acknowledge legitimate exceptions
without forking the walker:

- :attr:`DictStateConfig.allowlist`: tuples of
  :class:`DictStateAllowlistEntry` describing **legitimately-ephemeral**
  state. live LangChain instances, circuit-breaker state machines,
  per-process counter dicts -- things that genuinely cannot be
  serialised. these are *allowed forever*.
- :attr:`DictStateConfig.known_violations`: tuples of
  :class:`DictStateAllowlistEntry` describing violations that are
  *tracked for migration*. semantically different from ``allowlist``
  but the same shape, so the dataclass is reused. listed entries are
  filtered out of the failing-violation set; their stale-entry check
  is reported under a different category so the two surfaces are
  auditable independently.

both surfaces apply rationale discipline (minimum length, blanket-phrase
rejection) at construction time so the lists cannot become silent
test-disablers.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "DictStateAllowlistEntry",
    "DictStateConfig",
    "AllowlistRationaleError",
]


_MIN_RATIONALE_LENGTH = 30

_BLANKET_RATIONALE_PHRASES: frozenset[str] = frozenset(
    {
        "internal access",
        "tests need this",
        "tests need access",
        "temporary",
        "todo",
        "fixme",
        "needed",
        "required",
        "necessary",
    }
)


class AllowlistRationaleError(ValueError):
    """raised when an allowlist / known-violation entry's rationale is invalid.

    inherits from :class:`ValueError` so dataclass ``__post_init__``
    failures surface idiomatically, and so callers can choose to catch
    either the specific subclass (audit log) or the broader stdlib
    type (defensive try-except in fixture builders).
    """


@dataclass(frozen=True)
class DictStateAllowlistEntry:
    """one allowlist or known-violation entry.

    instances are matched against detected violations by the triple
    ``(file, line, attr_name)``. the ``rationale`` is required and
    validated at construction time — empty rationales, blanket phrases,
    and rationales below the shared-domain minimum length all raise
    :class:`AllowlistRationaleError`. this is the same discipline the
    common :func:`~threetears.enforcement.common.exemptions.parse_exemptions_with_rationale`
    parser applies to file-based exemptions; centralising the rule in
    the dataclass means in-code allowlists cannot drift away from
    file-based ones.

    :ivar file: forward-slash repo-relative path of the file holding
        the offending assignment, as written in source. matched against
        :func:`~threetears.enforcement.common.ast_helpers.relative_posix_path`
        of the violation's file.
    :ivar class_name: name of the class whose ``__init__`` holds the
        assignment. the key is ``(file, class_name, attr_name)`` rather
        than ``(file, line, attr_name)``: a line number is invalidated
        by any edit ABOVE the assignment, so every entry in a long
        allowlist would go stale each time an unrelated import was
        added. the class is the thing the entry is actually about, and
        it survives that. a genuine move — the attribute leaving the
        class — still surfaces the entry as stale, which is the
        outcome precise matching is for.
    :ivar attr_name: name of the ``self.<attr>`` being assigned. always
        starts with an underscore because the walker only flags
        single-leading-underscore attributes.
    :ivar rationale: justification text. minimum
        :data:`_MIN_RATIONALE_LENGTH` characters; blanket phrases (e.g.
        ``"internal access"``, ``"tests need this"``) are rejected.
    """

    file: str
    class_name: str
    attr_name: str
    rationale: str

    def __post_init__(self) -> None:
        """validate ``rationale`` discipline at construction time.

        :raises AllowlistRationaleError: empty, blanket, or
            below-threshold rationale.
        """
        rationale = self.rationale.strip()
        if not rationale:
            raise AllowlistRationaleError(
                f"{self.file}:{self.class_name}.{self.attr_name}: rationale must be non-empty",
            )
        if len(rationale) < _MIN_RATIONALE_LENGTH:
            raise AllowlistRationaleError(
                f"{self.file}:{self.class_name}.{self.attr_name}: rationale "
                f"must be at least {_MIN_RATIONALE_LENGTH} characters; "
                f"got {len(rationale)}: {rationale!r}",
            )
        lower = rationale.lower()
        for phrase in _BLANKET_RATIONALE_PHRASES:
            if (
                lower == phrase
                or lower.startswith(phrase + " ")
                or lower.startswith(phrase + ".")
                or lower.startswith(phrase + ",")
            ):
                raise AllowlistRationaleError(
                    f"{self.file}:{self.class_name}.{self.attr_name}: rationale "
                    f"{rationale!r} matches blanket phrase {phrase!r}; "
                    f"rationales must be specific",
                )


@dataclass(frozen=True)
class DictStateConfig:
    """per-repo config for the dict-state-detection enforcement domain.

    :ivar repo_root: absolute path to the consumer repo's root (the
        directory containing its top-level ``pyproject.toml``).
    :ivar src_roots: optional explicit src-trees to scan. when
        ``None``, the runner calls
        :func:`threetears.enforcement.common.pyproject_discovery.discover_src_roots`
        so the walker sees every transitively-reachable path-dep src
        tree. set this to override discovery in tests or specialised
        harnesses.
    :ivar exemptions_path: path to
        ``_dict_state_detection_exemptions.txt``; ``None`` means "no
        exemptions file". retained for symmetry with sibling domains;
        in practice this domain leans on :attr:`allowlist` and
        :attr:`known_violations` for its escape hatches.
    :ivar mode_env_var: environment variable controlling strict vs
        report mode. defaults to ``THREETEARS_DICT_STATE_ENFORCEMENT_MODE``.
    :ivar allowlist: tuple of :class:`DictStateAllowlistEntry`
        describing legitimately-ephemeral state — live connection
        objects, state machines, per-process counters. matched on
        ``(file, line, attr_name)``. each entry's ``rationale`` is
        validated at construction time (minimum length, blanket-phrase
        rejection). injected by the per-repo thin shell.
    :ivar known_violations: tuple of :class:`DictStateAllowlistEntry`
        describing violations being tracked for migration. same shape
        and matching as :attr:`allowlist`; the distinction is purely
        semantic (allowed forever vs. tracked for fix). reusing the
        same dataclass keeps the matching logic uniform.
    :ivar immutable_roots: trees (directories or modules) where an object's dict or set state is never changed in
        place after ``__init__`` (:func:`~threetears.enforcement.dict_state_detection.mutation
        .find_mutated_state_violations`): its owner assigns the next immutable value whole. :attr:`allowlist`
        excuses nothing here (Pace, 2026-11-23: state that is small, owner-only and under a lock is no exception).
    :ivar immutable_known_violations: changes in place under :attr:`immutable_roots` tracked for a redesign, matched by
        ``(file, class_name, attr_name)`` and audited for staleness like :attr:`known_violations`. A debt list, never
        an allowance: each entry says what the redesign is.
    :ivar immutable_widened: walk :attr:`immutable_roots` with the widened rules of Pace's ruling of 2026-11-24
        (public attributes, lists and deques, class-body fields, changes through another object in the same module;
        :mod:`~threetears.enforcement.dict_state_detection.mutation`). Off until a repo's widened sites are paid or
        tracked, so turning it on is that repo's own change.
    :ivar non_serving_roots: trees (directories or modules) that are not serving code: the rule engine, test helpers,
        command-line and operator tooling reached only from a console script, never from a serving process (Pace,
        2026-11-24: the dict rule's scope is serving code, and non-serving code is declared by root, never per site).
        Neither walk reports a site under one, the ``__init__`` walk included. Anything a serving path imports is
        serving, whatever its name.
    """

    repo_root: Path
    src_roots: tuple[Path, ...] | None = None
    exemptions_path: Path | None = None
    mode_env_var: str = "THREETEARS_DICT_STATE_ENFORCEMENT_MODE"
    allowlist: tuple[DictStateAllowlistEntry, ...] = ()
    known_violations: tuple[DictStateAllowlistEntry, ...] = ()
    immutable_roots: tuple[Path, ...] = ()
    immutable_known_violations: tuple[DictStateAllowlistEntry, ...] = ()
    immutable_widened: bool = False
    non_serving_roots: tuple[Path, ...] = ()
