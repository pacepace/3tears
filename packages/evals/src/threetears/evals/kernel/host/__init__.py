"""The host contract — what a consuming product declares, and what the engine never interprets.

Everything under this package holds **no host vocabulary**. The engine keeps the arithmetic; the
host keeps the taxonomy — the same move the spend port makes: the thing that made a call reports
what it consumed, in units the engine does not interpret.

A product adopts the engine by building one :class:`EvalHost` (:mod:`~threetears.evals.kernel.host.eval_host`)
and handing it to every entrypoint: its :class:`HostProfile` (the registries below), its storage
and its services. There is no installed host, so two of them in one process are two values.

Not every member is a registry, and the two that are not point in opposite directions.
:mod:`~threetears.evals.kernel.host.apparatus` is a leaf holding one exception — the fault in the
measuring rig that a host raises and the engine acts on — and it imports nothing, which is what
lets a host's tool layer import it without either side acquiring a dependency on the other's
internals. :mod:`~threetears.evals.schema.traces` is a port rather than a vocabulary: the engine
states what it needs from a host's tracing and takes an implementation of it, because a cell's
wall-clock and its spans are produced by a runtime the engine did not instrument.
:mod:`~threetears.evals.kernel.host.timeouts` is the same kind of port for a cell's wall-clock budget.

**Why a package rather than a module.** Each registry answers a different question and a host
adopts them at different rates — a host with dozens of levers and no simulated world registers
sweepables and measures and supplies no ``world`` at all. One module per registry keeps a partial
adoption expressible.

Two gates hold this boundary, and they fail for different reasons:

* ``tests/test_extraction_import_boundary.py`` — no module here imports a host package.
* ``tests/test_no_host_names_in_shared_contract.py`` — no module here *names* a host concept,
  which the import gate cannot see: a host's inputs read fields on the engine's own ``EvalRun``,
  so there is no import to catch.

**This module is the package's public root.** A host imports from here and from no module below
it, and only the names in ``__all__``; ``tests/test_package_matrix.py`` holds that. Code inside the
package imports its own modules directly. Each name is served by the module ``__getattr__`` from the module
defining it, on first read.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from threetears.evals.kernel.host.apparatus import ApparatusError, ReplayMiss
    from threetears.evals.kernel.host.bars import (
        DEFAULT_PASS_THRESHOLD,
        Bar,
        BarRegistry,
        PassThreshold,
        load_bar_registry,
        BarProposal,
        BarRegistrationError,
    )
    from threetears.evals.kernel.host.eval_host import (
        AttestsPerson,
        CompletionClients,
        CompletionRole,
        EvalHost,
        IgnoresTemplateFields,
        ModelListingReader,
        PersonOperation,
        TemplateCaseFields,
        TemplateChecks,
        WebSearchFactory,
    )
    from threetears.evals.kernel.host.kinds import (
        ActsOn,
        Interval,
        KindContract,
        KindContractError,
        MemberActsOn,
        Ordinal,
        ResolvesInto,
        UnsetMeans,
        freeze,
    )
    from threetears.evals.kernel.host.measures import (
        ClaimReader,
        ClaimReaderDefect,
        ClaimRecutRequest,
        ClaimRecutter,
        ClaimView,
        MeasureRegistrationError,
        MeasureRegistry,
        MeasureRereader,
        MeasureRereadRequest,
        ViewedClaim,
        ViewedDroppedClaim,
        ViewedSegment,
    )
    from threetears.evals.kernel.host.profile import (
        Coverage,
        HostProfile,
        UNSEATED_LEVEL,
        ActionParameterReader,
        CoverageState,
        ProfileRegistrationError,
        ToolActionReader,
        VariantLeverReader,
    )
    from threetears.evals.kernel.host.sweepables import (
        CANDIDATE_MODEL_LEVER,
        SHARED_CORE,
        RolePins,
        Sweepable,
        SweepableRegistry,
        Comparability,
        FamilyMemberTest,
        ProductionDepartureReader,
        RegistrationError,
        ResidualReader,
        ResolvedLevers,
        SweepableReader,
        SweepableRole,
    )
    from threetears.evals.kernel.host.timeouts import CellTimeoutFactory, EvalCellTimeout, default_cell_timeout
    from threetears.evals.kernel.host.world import (
        Triggered,
        WorldDimension,
        WorldRegistry,
        Evidence,
        TriggerKind,
        When,
        WorldCapability,
        WorldRegistrationError,
    )
    from threetears.evals.kernel.host.world_conformance import (
        CheckName,
        ConformanceResult,
        Outcome,
        Qualification,
        WorldConformanceError,
        WorldConformanceReport,
        check_world_conformance,
        obligations,
    )
    from threetears.evals.kernel.host.world_schema import UnsupportedSchemaError
    from threetears.evals.kernel.host.world_seed import SeedRefused, SeedWrite, check_seed, SeedRefusalKind

__all__ = [
    "CANDIDATE_MODEL_LEVER",
    "SHARED_CORE",
    "UNSEATED_LEVEL",
    "ActionParameterReader",
    "ActsOn",
    "ApparatusError",
    "ReplayMiss",
    "Bar",
    "DEFAULT_PASS_THRESHOLD",
    "PersonOperation",
    "PassThreshold",
    "load_bar_registry",
    "AttestsPerson",
    "BarProposal",
    "BarRegistrationError",
    "BarRegistry",
    "CellTimeoutFactory",
    "CheckName",
    "ClaimReader",
    "ClaimReaderDefect",
    "ClaimRecutRequest",
    "ClaimRecutter",
    "ClaimView",
    "Comparability",
    "CompletionClients",
    "CompletionRole",
    "ConformanceResult",
    "Coverage",
    "CoverageState",
    "EvalCellTimeout",
    "EvalHost",
    "Evidence",
    "FamilyMemberTest",
    "HostProfile",
    "IgnoresTemplateFields",
    "TemplateCaseFields",
    "Interval",
    "KindContract",
    "KindContractError",
    "MeasureRegistrationError",
    "MeasureRegistry",
    "MeasureRereadRequest",
    "MeasureRereader",
    "MemberActsOn",
    "ModelListingReader",
    "Ordinal",
    "Outcome",
    "ProductionDepartureReader",
    "ProfileRegistrationError",
    "Qualification",
    "RegistrationError",
    "ResidualReader",
    "ResolvedLevers",
    "ResolvesInto",
    "RolePins",
    "SeedRefusalKind",
    "SeedRefused",
    "SeedWrite",
    "Sweepable",
    "SweepableReader",
    "SweepableRegistry",
    "SweepableRole",
    "TemplateChecks",
    "ToolActionReader",
    "TriggerKind",
    "Triggered",
    "UnsetMeans",
    "UnsupportedSchemaError",
    "VariantLeverReader",
    "ViewedClaim",
    "ViewedDroppedClaim",
    "ViewedSegment",
    "WebSearchFactory",
    "When",
    "WorldCapability",
    "WorldConformanceError",
    "WorldConformanceReport",
    "WorldDimension",
    "WorldRegistrationError",
    "WorldRegistry",
    "check_seed",
    "check_world_conformance",
    "default_cell_timeout",
    "freeze",
    "obligations",
]

#: Each name of ``__all__``, by the module defining it: served by :func:`__getattr__` on first read, so importing this
#: root, or one name from it, loads no more of the host contract than the name asked for.
_LAZY_EXPORTS: Mapping[str, str] = MappingProxyType(
    {
        "CANDIDATE_MODEL_LEVER": "threetears.evals.kernel.host.sweepables",
        "SHARED_CORE": "threetears.evals.kernel.host.sweepables",
        "UNSEATED_LEVEL": "threetears.evals.kernel.host.profile",
        "ActionParameterReader": "threetears.evals.kernel.host.profile",
        "ActsOn": "threetears.evals.kernel.host.kinds",
        "ApparatusError": "threetears.evals.kernel.host.apparatus",
        "ReplayMiss": "threetears.evals.kernel.host.apparatus",
        "Bar": "threetears.evals.kernel.host.bars",
        "DEFAULT_PASS_THRESHOLD": "threetears.evals.kernel.host.bars",
        "PersonOperation": "threetears.evals.kernel.host.eval_host",
        "PassThreshold": "threetears.evals.kernel.host.bars",
        "load_bar_registry": "threetears.evals.kernel.host.bars",
        "AttestsPerson": "threetears.evals.kernel.host.eval_host",
        "BarProposal": "threetears.evals.kernel.host.bars",
        "BarRegistrationError": "threetears.evals.kernel.host.bars",
        "BarRegistry": "threetears.evals.kernel.host.bars",
        "CellTimeoutFactory": "threetears.evals.kernel.host.timeouts",
        "CheckName": "threetears.evals.kernel.host.world_conformance",
        "ClaimReader": "threetears.evals.kernel.host.measures",
        "ClaimReaderDefect": "threetears.evals.kernel.host.measures",
        "ClaimRecutRequest": "threetears.evals.kernel.host.measures",
        "ClaimRecutter": "threetears.evals.kernel.host.measures",
        "ClaimView": "threetears.evals.kernel.host.measures",
        "Comparability": "threetears.evals.kernel.host.sweepables",
        "CompletionClients": "threetears.evals.kernel.host.eval_host",
        "CompletionRole": "threetears.evals.kernel.host.eval_host",
        "ConformanceResult": "threetears.evals.kernel.host.world_conformance",
        "Coverage": "threetears.evals.kernel.host.profile",
        "CoverageState": "threetears.evals.kernel.host.profile",
        "EvalCellTimeout": "threetears.evals.kernel.host.timeouts",
        "EvalHost": "threetears.evals.kernel.host.eval_host",
        "Evidence": "threetears.evals.kernel.host.world",
        "FamilyMemberTest": "threetears.evals.kernel.host.sweepables",
        "HostProfile": "threetears.evals.kernel.host.profile",
        "IgnoresTemplateFields": "threetears.evals.kernel.host.eval_host",
        "TemplateCaseFields": "threetears.evals.kernel.host.eval_host",
        "Interval": "threetears.evals.kernel.host.kinds",
        "KindContract": "threetears.evals.kernel.host.kinds",
        "KindContractError": "threetears.evals.kernel.host.kinds",
        "MeasureRegistrationError": "threetears.evals.kernel.host.measures",
        "MeasureRegistry": "threetears.evals.kernel.host.measures",
        "MeasureRereadRequest": "threetears.evals.kernel.host.measures",
        "MeasureRereader": "threetears.evals.kernel.host.measures",
        "MemberActsOn": "threetears.evals.kernel.host.kinds",
        "ModelListingReader": "threetears.evals.kernel.host.eval_host",
        "Ordinal": "threetears.evals.kernel.host.kinds",
        "Outcome": "threetears.evals.kernel.host.world_conformance",
        "ProductionDepartureReader": "threetears.evals.kernel.host.sweepables",
        "ProfileRegistrationError": "threetears.evals.kernel.host.profile",
        "Qualification": "threetears.evals.kernel.host.world_conformance",
        "RegistrationError": "threetears.evals.kernel.host.sweepables",
        "ResidualReader": "threetears.evals.kernel.host.sweepables",
        "ResolvedLevers": "threetears.evals.kernel.host.sweepables",
        "ResolvesInto": "threetears.evals.kernel.host.kinds",
        "RolePins": "threetears.evals.kernel.host.sweepables",
        "SeedRefusalKind": "threetears.evals.kernel.host.world_seed",
        "SeedRefused": "threetears.evals.kernel.host.world_seed",
        "SeedWrite": "threetears.evals.kernel.host.world_seed",
        "Sweepable": "threetears.evals.kernel.host.sweepables",
        "SweepableReader": "threetears.evals.kernel.host.sweepables",
        "SweepableRegistry": "threetears.evals.kernel.host.sweepables",
        "SweepableRole": "threetears.evals.kernel.host.sweepables",
        "TemplateChecks": "threetears.evals.kernel.host.eval_host",
        "ToolActionReader": "threetears.evals.kernel.host.profile",
        "TriggerKind": "threetears.evals.kernel.host.world",
        "Triggered": "threetears.evals.kernel.host.world",
        "UnsetMeans": "threetears.evals.kernel.host.kinds",
        "UnsupportedSchemaError": "threetears.evals.kernel.host.world_schema",
        "VariantLeverReader": "threetears.evals.kernel.host.profile",
        "ViewedClaim": "threetears.evals.kernel.host.measures",
        "ViewedDroppedClaim": "threetears.evals.kernel.host.measures",
        "ViewedSegment": "threetears.evals.kernel.host.measures",
        "WebSearchFactory": "threetears.evals.kernel.host.eval_host",
        "When": "threetears.evals.kernel.host.world",
        "WorldCapability": "threetears.evals.kernel.host.world",
        "WorldConformanceError": "threetears.evals.kernel.host.world_conformance",
        "WorldConformanceReport": "threetears.evals.kernel.host.world_conformance",
        "WorldDimension": "threetears.evals.kernel.host.world",
        "WorldRegistrationError": "threetears.evals.kernel.host.world",
        "WorldRegistry": "threetears.evals.kernel.host.world",
        "check_seed": "threetears.evals.kernel.host.world_seed",
        "check_world_conformance": "threetears.evals.kernel.host.world_conformance",
        "default_cell_timeout": "threetears.evals.kernel.host.timeouts",
        "freeze": "threetears.evals.kernel.host.kinds",
        "obligations": "threetears.evals.kernel.host.world_conformance",
    }
)


# Under ``not TYPE_CHECKING``: a checker that saw a module ``__getattr__`` would type every name a host imports from
# here as its return, ``Any``, so a misspelt or removed name would check. It sees the imports above instead.
if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:  # Any: each name is whatever its defining module holds
        """Serve each name of ``__all__`` from the module defining it, on first read.

        :param name: The attribute asked for.
        :ptype name: str
        :return: The exported object.
        :rtype: Any
        :raises AttributeError: When ``name`` is not one this root exports.
        """
        if (defined_in := _LAZY_EXPORTS.get(name)) is not None:
            return getattr(import_module(defined_in), name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
