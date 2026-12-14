"""Unit tests for the eval variation generator."""

from __future__ import annotations

import random
import threading
from typing import Any
from concurrent.futures import ThreadPoolExecutor

import pytest
<<<<<<< HEAD

from threetears.evals.kernel import AdmittedGeneration, EvalStorage, OutOfRunBudget, plan_variation_calls
from threetears.evals.schema import OutOfRunSpend
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.schema.models import ActorPolicy, ConversationSpec, EvalTemplate, EvalTestCase, VariationAxis
||||||| merged common ancestors

from threetears.evals.kernel import AdmittedGeneration, EvalStorage, OutOfRunBudget, plan_variation_calls
from threetears.evals.schema import OutOfRunSpend
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.schema.models import ActorPolicy, ConversationSpec, EvalTemplate, EvalTestCase, VariationAxis
from threetears.evals.gen import price_variations
=======
from threetears.evals.gen import price_variations
>>>>>>> origin/develop
from threetears.evals.gen.variation_gen import generate_variations
from threetears.evals.kernel import AdmittedGeneration, EvalStorage, OutOfRunBudget, plan_variation_calls
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.schema import OutOfRunSpend
from threetears.evals.schema.models import ActorPolicy, ConversationSpec, EvalTemplate, EvalTestCase, VariationAxis
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.off_loop import off_loop

# =============================================================================
# Fake storage — captures saves, supplies queries
# =============================================================================


# parity-with: threetears.evals.gen.variation_gen.EvalTestCaseStore
class _FakeStorage:
    def __init__(self, existing: list[EvalTestCase] | None = None) -> None:
        self.test_cases: list[EvalTestCase] = list(existing or [])
        self.saved: list[EvalTestCase] = []

    def query_test_cases(self, scope_id: str, /, *, template_id: str | None = None) -> list[EvalTestCase]:
        return [
            tc
            for tc in self.test_cases
            if tc.scope_id == scope_id and (template_id is None or tc.template_id == template_id)
        ]

    def save_test_case(self, test_case: EvalTestCase, /) -> None:
        self.saved.append(test_case)
        self.test_cases.append(test_case)


# parity-with: threetears.evals.schema.completion.VariationLLM
class _FakeLLM:
    """Returns a sequence of canned responses; records each call's args.

    ``generate`` accepts ``response_format`` to match the real generator client
    (the axis generator sends its values schema); the value is
    recorded so a test can assert the caller opted in.
    """

    model_name = "writer-model"

    def __init__(self, responses: list[str], *, ceilings: list[float | None] | None = None) -> None:
        self._responses = list(responses)
        self._ceilings = list(ceilings) if ceilings is not None else None
        self.calls: list[tuple[str, str]] = []
        self.priced: list[tuple[str, str]] = []
        self.response_formats: list[dict[str, Any] | None] = []

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        self.priced.append((system, user))
        if self._ceilings is None:
            return 0.01
        return self._ceilings.pop(0)

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> Any:
        self.calls.append((system, user))
        self.response_formats.append(response_format)
        if not self._responses:
            raise AssertionError("FakeLLM exhausted")

        class _R:
            content = self._responses.pop(0)

        return _R()

    def __getattr__(self, name: str) -> None:
        raise AttributeError(name)


def _budget(*, cap_usd: float | None = 1.0) -> OutOfRunBudget:
    """An out-of-run budget over its own in-memory ledger, capped at a dollar unless told otherwise."""
    return OutOfRunBudget(EvalStorage(InMemoryDocumentStore()), scope_id="u", cap_usd=cap_usd, blocking_executor=None)


def _admitted(
    template: EvalTemplate,
    n_variations: int,
    llm: _FakeLLM,
    budget: OutOfRunBudget | None = None,
    storage: _FakeStorage | None = None,
) -> AdmittedGeneration:
    """The generation's calls planned and admitted, as its caller does in the call before handing them in."""
    budget = budget if budget is not None else _budget()
    # Read straight off the fake's list: the caller's read is not the generation's, whose store calls a test watches.
    existing = [tc for tc in (storage.test_cases if storage else []) if tc.template_id == template.id]
    planned = plan_variation_calls(template, n_variations, existing)
    admitted = budget.admit(llm, "variation", list(planned.values()))
    return AdmittedGeneration(writer=llm, budget=budget, calls=dict(zip(planned, admitted, strict=True)))


def _template(*axes: VariationAxis, name: str = "t", scope_id: str = "uni") -> EvalTemplate:
    return EvalTemplate(
        scope_id="uni-1",
        name=name,
        intent="test",
        variation_axes=list(axes),
        conversation=ConversationSpec(actors=[ActorPolicy(id="x", policy="p", intent="i")]),
        candidate_kind="test-kind",
    )


# =============================================================================
# enum generator
# =============================================================================


async def test_enum_axis_yields_every_value_once_within_cap() -> None:
    template = _template(VariationAxis(name="tone", generator="enum", values=["casual", "cocky", "uncertain"]))
    storage = _FakeStorage()
    out = (
        await generate_variations(template, n_variations=10, storage=storage, scope_id="uni", blocking_executor=None)
    ).cases
    assert len(out) == 3
    tones = sorted(tc.variation_params["tone"] for tc in out)
    assert tones == ["casual", "cocky", "uncertain"]


async def test_enum_axis_persists_each_unique_test_case() -> None:
    template = _template(VariationAxis(name="tone", generator="enum", values=["a", "b"]))
    storage = _FakeStorage()
    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases
    assert len(out) == 2
    assert len(storage.saved) == 2


async def test_existing_test_case_reused_not_duplicated() -> None:
    """A second call with the same template+scope returns the same test cases."""
    template = _template(VariationAxis(name="tone", generator="enum", values=["a", "b"]))
    storage = _FakeStorage()
    out1 = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases
    assert len(storage.saved) == 2

    out2 = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases
    assert len(storage.saved) == 2  # nothing new saved
    # Same test case objects returned (same id).
    out1_ids = {tc.id for tc in out1}
    out2_ids = {tc.id for tc in out2}
    assert out1_ids == out2_ids


# =============================================================================
# sample generator
# =============================================================================


async def test_sample_axis_chooses_n_distinct_values() -> None:
    template = _template(VariationAxis(name="x", generator="sample", values=["a", "b", "c", "d", "e"]))
    storage = _FakeStorage()
    rng = random.Random(42)
    out = (
        await generate_variations(
            template, n_variations=3, storage=storage, scope_id="u", rng=rng, blocking_executor=None
        )
    ).cases
    values = [tc.variation_params["x"] for tc in out]
    assert len(values) == 3
    assert len(set(values)) == 3
    assert all(v in {"a", "b", "c", "d", "e"} for v in values)


async def test_sample_axis_handles_n_larger_than_values() -> None:
    template = _template(VariationAxis(name="x", generator="sample", values=["a", "b"]))
    storage = _FakeStorage()
    out = (await generate_variations(template, 10, storage=storage, scope_id="u", blocking_executor=None)).cases
    # Only 2 distinct values available.
    assert len(out) == 2


async def test_an_axis_with_no_values_refuses_rather_than_generating_nothing() -> None:
    template = _template(VariationAxis(name="x", generator="sample", values=[]))
    storage = _FakeStorage()
    with pytest.raises(ValidationFailedError, match="'x'"):
        await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)
    assert storage.saved == []


async def test_an_empty_axis_does_not_fall_back_to_the_templates_stored_cases() -> None:
    """The fallback froze a case set nobody asked for under a run that said it generated one."""
    template = _template(VariationAxis(name="x", generator="sample", values=[]))
    storage = _FakeStorage()
    storage.saved.append(EvalTestCase(template_id=template.id, scope_id="u", variation_params={"x": "old"}))
    with pytest.raises(ValidationFailedError):
        await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)


# =============================================================================
# llm generator
# =============================================================================


async def test_llm_axis_parses_json_object_response() -> None:
    template = _template(VariationAxis(name="category_pair", generator="llm", description="Category pairings"))
    storage = _FakeStorage()
    llm = _FakeLLM(['{"values": ["kitchen + garden", "toys + stationery", "tools + linen"]}'])
    out = (
        await generate_variations(
            template,
            3,
            storage=storage,
            scope_id="u",
            generation=_admitted(template, 3, llm, storage=storage),
            blocking_executor=None,
        )
    ).cases
    pairs = [tc.variation_params["category_pair"] for tc in out]
    assert sorted(pairs) == ["kitchen + garden", "tools + linen", "toys + stationery"]


async def test_llm_axis_sends_the_values_schema_it_was_planned_with() -> None:
    """The axis generator sends its envelope as a strict schema, as planned and priced."""
    template = _template(VariationAxis(name="x", generator="llm"))
    storage = _FakeStorage()
    llm = _FakeLLM(['{"values": ["a"]}'])
    await generate_variations(
        template,
        1,
        storage=storage,
        scope_id="u",
        generation=_admitted(template, 1, llm, storage=storage),
        blocking_executor=None,
    )
    (planned,) = plan_variation_calls(template, 1, []).values()
    assert llm.response_formats[0] == planned.response_format
    assert planned.response_format is not None and planned.response_format["type"] == "json_schema"


async def test_llm_axis_strips_code_fences_and_commentary() -> None:
    template = _template(VariationAxis(name="x", generator="llm"))
    storage = _FakeStorage()
    llm = _FakeLLM(['Sure! Here are three: ```json\n{"values": ["a", "b", "c"]}\n```'])
    out = (
        await generate_variations(
            template,
            3,
            storage=storage,
            scope_id="u",
            generation=_admitted(template, 3, llm, storage=storage),
            blocking_executor=None,
        )
    ).cases
    assert sorted(tc.variation_params["x"] for tc in out) == ["a", "b", "c"]


async def test_llm_axis_dedupes_against_existing() -> None:
    """LLM-generated values that match existing test cases are excluded from output.

    Existing test cases are *reused* only when the new generation re-discovers
    their variation_params. LLM axes strip existing values from the response,
    so the existing test case isn't re-produced — its row remains in storage
    but isn't returned by this call. This matches the specified behaviour: "generate
    that many new EvalTestCases for this template (deduplicating against
    existing test cases; persisting each unique one)".
    """
    template = _template(VariationAxis(name="x", generator="llm"))
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params={"x": "stale"})
    storage = _FakeStorage(existing=[existing])
    # LLM returns one stale + two novel
    llm = _FakeLLM(['{"values": ["stale", "novel1", "novel2"]}'])
    out = (
        await generate_variations(
            template,
            2,
            storage=storage,
            scope_id="u",
            generation=_admitted(template, 2, llm, storage=storage),
            blocking_executor=None,
        )
    ).cases
    new_values = sorted(tc.variation_params["x"] for tc in out)
    # The stale value is filtered out of the LLM response; only the novel
    # two appear in this generation's output.
    assert new_values == ["novel1", "novel2"]
    # Both novel ones were freshly persisted; the existing 'stale' row is
    # untouched (still in storage from before).
    saved_values = sorted(tc.variation_params["x"] for tc in storage.saved)
    assert saved_values == ["novel1", "novel2"]


async def test_enum_axis_with_existing_reuses_matching_test_cases() -> None:
    """When an enum axis produces a combo matching an existing test case, the existing case is returned (not re-saved)."""
    template = _template(VariationAxis(name="x", generator="enum", values=["a", "b"]))
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params={"x": "a"})
    storage = _FakeStorage(existing=[existing])
    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases
    by_x = {tc.variation_params["x"]: tc for tc in out}
    # 'a' is the existing test case (reused, same id).
    assert by_x["a"].id == existing.id
    # 'b' is freshly persisted.
    assert len(storage.saved) == 1
    assert storage.saved[0].variation_params == {"x": "b"}


async def test_llm_axis_dedupes_passed_to_prompt() -> None:
    """The existing values block is rendered into the prompt for the LLM to see."""
    template = _template(VariationAxis(name="x", generator="llm"))
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params={"x": "Stale Category"})
    storage = _FakeStorage(existing=[existing])
    llm = _FakeLLM(['{"values": ["novel"]}'])
    await generate_variations(
        template,
        1,
        storage=storage,
        scope_id="u",
        generation=_admitted(template, 1, llm, storage=storage),
        blocking_executor=None,
    )

    _system, user = llm.calls[0]
    assert "Stale Category" in user


async def test_an_llm_axis_whose_response_is_unparseable_refuses() -> None:
    template = _template(VariationAxis(name="x", generator="llm"))
    storage = _FakeStorage()
    llm = _FakeLLM(["I'm sorry but I cannot help with that request."])
    # The refusal said only "produced no values", as for a reply that offered nothing new; the cause was logged.
    with pytest.raises(ValidationFailedError, match="produced no values: the model's reply is not a JSON object"):
        await generate_variations(
            template,
            3,
            storage=storage,
            scope_id="u",
            generation=_admitted(template, 3, llm, storage=storage),
            blocking_executor=None,
        )


async def test_an_llm_axis_whose_object_has_no_values_key_refuses() -> None:
    """A parseable JSON object that carries no 'values' array refuses by name, not a crash."""
    template = _template(VariationAxis(name="x", generator="llm"))
    storage = _FakeStorage()
    llm = _FakeLLM(['{"result": ["a", "b"]}'])  # valid object, wrong key
    with pytest.raises(ValidationFailedError, match=r"carries no 'values' array \(its keys: \['result'\]\)"):
        await generate_variations(
            template,
            3,
            storage=storage,
            scope_id="u",
            generation=_admitted(template, 3, llm, storage=storage),
            blocking_executor=None,
        )


async def test_llm_axis_requires_an_admitted_generation() -> None:
    template = _template(VariationAxis(name="x", generator="llm"))
    storage = _FakeStorage()
    with pytest.raises(ValueError, match="no admitted generation was supplied"):
        await generate_variations(template, 1, storage=storage, scope_id="u", blocking_executor=None)


# =============================================================================
# Multi-axis Cartesian product
# =============================================================================


async def test_multi_axis_combines_via_cartesian_product() -> None:
    template = _template(
        VariationAxis(name="tone", generator="enum", values=["casual", "cocky"]),
        VariationAxis(name="depth", generator="enum", values=["short", "long"]),
    )
    storage = _FakeStorage()
    out = (
        await generate_variations(template, n_variations=10, storage=storage, scope_id="u", blocking_executor=None)
    ).cases
    assert len(out) == 4
    combos = sorted((tc.variation_params["tone"], tc.variation_params["depth"]) for tc in out)
    assert combos == [
        ("casual", "long"),
        ("casual", "short"),
        ("cocky", "long"),
        ("cocky", "short"),
    ]


async def test_multi_axis_truncates_when_product_exceeds_n_variations() -> None:
    template = _template(
        VariationAxis(name="a", generator="enum", values=["1", "2", "3"]),
        VariationAxis(name="b", generator="enum", values=["x", "y", "z"]),
    )
    storage = _FakeStorage()
    rng = random.Random(0)
    out = (
        await generate_variations(
            template, n_variations=4, storage=storage, scope_id="u", rng=rng, blocking_executor=None
        )
    ).cases
    assert len(out) == 4
    # All 4 combos must be distinct.
    combos = {(tc.variation_params["a"], tc.variation_params["b"]) for tc in out}
    assert len(combos) == 4


# =============================================================================
# Preview mode
# =============================================================================


async def test_preview_mode_does_not_persist() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a", "b"]))
    storage = _FakeStorage()
    out = (
        await generate_variations(template, 5, storage=storage, scope_id="u", preview=True, blocking_executor=None)
    ).cases
    assert len(out) == 2
    assert storage.saved == []


async def test_preview_mode_does_not_dedup_against_storage() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params={"x": "a"})
    storage = _FakeStorage(existing=[existing])
    out = (
        await generate_variations(template, 1, storage=storage, scope_id="u", preview=True, blocking_executor=None)
    ).cases
    # Preview generates a fresh test case (different id from existing).
    assert len(out) == 1
    assert out[0].id != existing.id


# =============================================================================
# Edge cases
# =============================================================================


async def test_n_variations_zero_raises() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    with pytest.raises(ValueError, match="positive"):
        await generate_variations(template, 0, storage=_FakeStorage(), scope_id="u", blocking_executor=None)


async def test_the_dedup_key_is_stable_under_key_order() -> None:
    """A stored case written in another key order is the same case, so it is reused, not re-minted."""
    template = _template(
        VariationAxis(name="x", generator="enum", values=["1"]),
        VariationAxis(name="y", generator="enum", values=["2"]),
    )
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params={"y": "2", "x": "1"})
    storage = _FakeStorage(existing=[existing])

    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases

    assert [tc.id for tc in out] == [existing.id]
    assert storage.saved == []


async def test_the_dedup_key_distinguishes_different_values() -> None:
    """A stored case with a different value blocks nothing: the new combination is persisted."""
    template = _template(VariationAxis(name="x", generator="enum", values=["2"]))
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params={"x": "1"})
    storage = _FakeStorage(existing=[existing])

    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases

    assert [tc.variation_params for tc in out] == [{"x": "2"}]
    assert [tc.variation_params for tc in storage.saved] == [{"x": "2"}]


# =============================================================================
# Generated-artifact identity
# =============================================================================


async def test_generated_cases_are_content_hashed() -> None:
    """A generated artifact carries a pinned identity, or 'the same cell' can drift.

    Without it, a regenerated variation set silently becomes different inputs
    wearing the old test-case ids, and every downstream comparison is confounded.
    """
    from threetears.evals.kernel.identity import compute_content_hash

    template = _template(VariationAxis(name="tone", generator="enum", values=["a", "b"]))
    storage = _FakeStorage()
    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases

    assert len(out) == 2
    for tc in out:
        assert tc.content_hash == compute_content_hash(tc.variation_params)
        assert tc.content_hash is not None


async def test_distinct_variations_get_distinct_content_hashes() -> None:
    template = _template(VariationAxis(name="tone", generator="enum", values=["a", "b"]))
    storage = _FakeStorage()
    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases
    assert len({tc.content_hash for tc in out}) == 2


async def test_dedup_and_content_identity_agree() -> None:
    """Two cases the generator considers duplicates must hash identically.

    These are two independent notions of 'same generated artifact' — the
    generation-time dedup key and the persisted content hash. If they ever
    disagreed, generation would either mint a second case that hashes the same
    as the first, or reuse a case whose content hash says it is different.
    """
    from threetears.evals.kernel.identity import compute_content_hash

    params_a = {"tone": "casual", "category": "garden"}
    params_b = {"category": "garden", "tone": "casual"}
    template = _template(
        VariationAxis(name="tone", generator="enum", values=["casual"]),
        VariationAxis(name="category", generator="enum", values=["garden"]),
    )
    existing = EvalTestCase(template_id=template.id, scope_id="u", variation_params=params_b)
    storage = _FakeStorage(existing=[existing])

    out = (await generate_variations(template, 5, storage=storage, scope_id="u", blocking_executor=None)).cases

    # The generator treats the stored case as a duplicate of what it generated...
    assert [tc.id for tc in out] == [existing.id] and storage.saved == []
    # ...and the persisted content hash says the same about the two spellings.
    assert compute_content_hash(params_a) == compute_content_hash(params_b)


async def test_a_case_with_no_generated_content_carries_no_content_hash() -> None:
    """A template with no variation axes generates nothing to pin.

    ``None`` here means 'no generated content', which is why an empty params
    dict must not be given the digest of ``{}`` — that would assert a
    provenance the case does not have.
    """
    from threetears.evals.kernel.identity import compute_content_hash

    assert compute_content_hash({}) is None
    assert EvalTestCase(scope_id="u", template_id="t").content_hash is None


# =============================================================================
# The counts a launch records
# =============================================================================


async def test_a_short_generation_says_it_ran_short() -> None:
    """Two enum values cannot make five cases; the counts say so rather than the run looking whole."""
    template = _template(VariationAxis(name="x", generator="enum", values=["a", "b"]))
    counts = (
        await generate_variations(template, 5, storage=_FakeStorage(), scope_id="u", blocking_executor=None)
    ).counts
    assert (counts.requested, counts.kept, counts.reused) == (5, 2, 0)
    assert counts.short


async def test_a_full_generation_is_not_short_and_counts_what_it_reused() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a", "b"]))
    storage = _FakeStorage()
    await generate_variations(template, 2, storage=storage, scope_id="u", blocking_executor=None)
    counts = (await generate_variations(template, 2, storage=storage, scope_id="u", blocking_executor=None)).counts
    assert (counts.requested, counts.kept, counts.reused) == (2, 2, 2)
    assert not counts.short


async def test_the_counts_name_the_model_that_wrote_the_llm_axis() -> None:
    """Read off the client that made the calls, so the run cannot record a writer other than the one called."""
    template = _template(VariationAxis(name="x", generator="llm"))
    counts = (
        await generate_variations(
            template,
            1,
            storage=_FakeStorage(),
            scope_id="u",
            generation=_admitted(template, 1, _FakeLLM(['{"values": ["a"]}'])),
            blocking_executor=None,
        )
    ).counts
    assert counts.variation_model == "writer-model"


async def test_the_counts_name_no_writer_when_no_axis_is_llm() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    counts = (
        await generate_variations(template, 1, storage=_FakeStorage(), scope_id="u", blocking_executor=None)
    ).counts
    assert counts.variation_model is None


async def test_a_generation_for_a_template_no_model_writes_is_refused() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    stray = AdmittedGeneration(writer=_FakeLLM([]), budget=_budget(), calls={})
    with pytest.raises(ValueError, match="no llm-generated axis"):
        await generate_variations(
            template, 1, storage=_FakeStorage(), scope_id="u", generation=stray, blocking_executor=None
        )


# =============================================================================
# The llm axes' calls are out-of-run spend: priced together first, ledgered once made
# =============================================================================


def _two_llm_axes() -> EvalTemplate:
    return _template(
        VariationAxis(name="x", generator="llm", description="first"),
        VariationAxis(name="y", generator="llm", description="second"),
    )


async def test_every_llm_axis_is_planned_and_admitted_together_before_the_first_call_is_made() -> None:
    """Admitted one axis at a time, the first would be paid for and the second then refused."""
    llm = _FakeLLM(['{"values": ["a"]}', '{"values": ["b"]}'], ceilings=[0.4, 0.7])
    budget = _budget(cap_usd=1.0)

    with pytest.raises(
        ValidationFailedError, match=r"2 variation call\(s\).*\$1\.1000, above the out-of-run cap \$1\.00"
    ):
        _admitted(_two_llm_axes(), 1, llm, budget)

    assert len(llm.priced) == 2 and llm.calls == [], "both priced, neither made"
    assert budget.recorded == ()


async def test_a_generation_admitting_other_axes_than_the_template_writes_is_refused_before_any_call() -> None:
    llm = _FakeLLM(['{"values": ["a"]}'])
    one_axis = _template(VariationAxis(name="x", generator="llm"))
    admitted = _admitted(one_axis, 1, llm)
    with pytest.raises(ValueError, match="admit exactly the calls plan_variation_calls plans"):
        await generate_variations(
            _two_llm_axes(), 1, storage=_FakeStorage(), scope_id="u", generation=admitted, blocking_executor=None
        )
    assert llm.calls == []


async def test_generation_admits_nothing_of_its_own() -> None:
    """The caller's admission is what is made: the writer is priced once, by the caller, and never again."""
    llm = _FakeLLM(['{"values": ["a"]}', '{"values": ["b"]}'], ceilings=[0.4, 0.5])
    template = _two_llm_axes()
    admitted = _admitted(template, 1, llm)
    priced_before = list(llm.priced)

    await generate_variations(
        template, 1, storage=_FakeStorage(), scope_id="u", generation=admitted, blocking_executor=None
    )

    assert llm.priced == priced_before and len(llm.calls) == 2


async def test_an_admitted_generation_ledgers_one_row_per_llm_call_and_returns_them() -> None:
    llm = _FakeLLM(['{"values": ["a"]}', '{"values": ["b"]}'], ceilings=[0.4, 0.5])
    ledger = EvalStorage(InMemoryDocumentStore())
    budget = OutOfRunBudget(
        ledger, scope_id="u", cap_usd=1.0, template_id="t-1", launch_group_id="group-1", blocking_executor=None
    )

    template = _two_llm_axes()
    generated = await generate_variations(
        template,
        1,
        storage=_FakeStorage(),
        scope_id="u",
        generation=_admitted(template, 1, llm, budget),
        blocking_executor=None,
    )

    assert llm.priced == llm.calls, "what was priced is what was called"
    assert len(generated.spend) == 2 and generated.spend == budget.recorded
    assert off_loop(ledger.query_out_of_run_spend, "u", launch_group_id="group-1") == list(generated.spend)
    assert [(row.purpose, row.model, row.priced_ceiling_usd, row.cap_usd) for row in generated.spend] == [
        ("variation", "writer-model", 0.4, 1.0),
        ("variation", "writer-model", 0.5, 1.0),
    ]
    assert budget.committed_usd == pytest.approx(0.9)


async def test_a_generation_no_model_writes_ledgers_nothing() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    generated = await generate_variations(template, 1, storage=_FakeStorage(), scope_id="u", blocking_executor=None)
    assert generated.spend == ()


<<<<<<< HEAD
||||||| merged common ancestors
async def test_price_variations_quotes_what_a_generation_would_admit_and_calls_nothing():
    llm = _FakeLLM([], ceilings=[0.4, 0.5])
    budget = _budget(cap_usd=1.0)

    ceilings = await price_variations(
        _two_llm_axes(), 1, storage=_FakeStorage(), scope_id="u", llm=llm, budget=budget, blocking_executor=None
    )

    assert ceilings == [0.4, 0.5]
    assert llm.calls == [] and budget.committed_usd == 0.0, "a quote commits nothing"


async def test_price_variations_refuses_what_the_generation_would_refuse():
    llm = _FakeLLM([], ceilings=[0.4, 0.7])
    with pytest.raises(ValidationFailedError, match="above the out-of-run cap"):
        await price_variations(
            _two_llm_axes(),
            1,
            storage=_FakeStorage(),
            scope_id="u",
            llm=llm,
            budget=_budget(cap_usd=1.0),
            blocking_executor=None,
        )
    assert llm.calls == []


async def test_price_variations_refuses_a_template_no_model_writes():
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    with pytest.raises(ValueError, match="no llm-generated axis"):
        await price_variations(
            template,
            1,
            storage=_FakeStorage(),
            scope_id="u",
            llm=_FakeLLM([]),
            budget=_budget(),
            blocking_executor=None,
        )


=======
async def test_price_variations_quotes_what_a_generation_would_admit_and_calls_nothing() -> None:
    llm = _FakeLLM([], ceilings=[0.4, 0.5])
    budget = _budget(cap_usd=1.0)

    ceilings = await price_variations(
        _two_llm_axes(), 1, storage=_FakeStorage(), scope_id="u", llm=llm, budget=budget, blocking_executor=None
    )

    assert ceilings == [0.4, 0.5]
    assert llm.calls == [] and budget.committed_usd == 0.0, "a quote commits nothing"


async def test_price_variations_refuses_what_the_generation_would_refuse() -> None:
    llm = _FakeLLM([], ceilings=[0.4, 0.7])
    with pytest.raises(ValidationFailedError, match="above the out-of-run cap"):
        await price_variations(
            _two_llm_axes(),
            1,
            storage=_FakeStorage(),
            scope_id="u",
            llm=llm,
            budget=_budget(cap_usd=1.0),
            blocking_executor=None,
        )
    assert llm.calls == []


async def test_price_variations_refuses_a_template_no_model_writes() -> None:
    template = _template(VariationAxis(name="x", generator="enum", values=["a"]))
    with pytest.raises(ValueError, match="no llm-generated axis"):
        await price_variations(
            template,
            1,
            storage=_FakeStorage(),
            scope_id="u",
            llm=_FakeLLM([]),
            budget=_budget(),
            blocking_executor=None,
        )


>>>>>>> origin/develop
# =============================================================================
# Where the store calls run: off the loop, on the executor named; the model calls on the loop
# =============================================================================


# parity-with: threetears.evals.gen.variation_gen.EvalTestCaseStore
class _FakeThreadRecordingCaseStore(_FakeStorage):
    """Records the thread each store call ran on."""

    def __init__(self, threads: list[tuple[str, int]], existing: list[EvalTestCase] | None = None) -> None:
        super().__init__(existing)
        self._threads = threads

    def query_test_cases(self, scope_id: str, /, *, template_id: str | None = None) -> list[EvalTestCase]:
        self._threads.append(("query_test_cases", threading.get_ident()))
        return super().query_test_cases(scope_id, template_id=template_id)

    def save_test_case(self, test_case: EvalTestCase, /) -> None:
        self._threads.append(("save_test_case", threading.get_ident()))
        super().save_test_case(test_case)


# parity-with: threetears.evals.schema.out_of_run_spend.OutOfRunSpendStore
class _FakeThreadRecordingLedger:
    """Records the thread each ledger write ran on."""

    def __init__(self, threads: list[tuple[str, int]]) -> None:
        self._threads = threads
        self.rows: list[OutOfRunSpend] = []

    def save_out_of_run_spend(self, spend: OutOfRunSpend, /) -> None:
        self._threads.append(("save_out_of_run_spend", threading.get_ident()))
        self.rows.append(spend)


# parity-with: threetears.evals.schema.completion.VariationLLM
class _FakeThreadRecordingLLM(_FakeLLM):
    """Records the thread each model call ran on — the loop's, since the client is bound to it."""

    def __init__(self, responses: list[str], threads: list[tuple[str, int]]) -> None:
        super().__init__(responses)
        self._threads = threads

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> Any:
        self._threads.append(("generate", threading.get_ident()))
        return await super().generate(system=system, user=user, response_format=response_format)


@pytest.mark.parametrize("named_pool", [True, False], ids=["host-pool", "default-executor"])
async def test_no_store_call_from_a_generation_runs_on_the_loop_thread(named_pool: bool) -> None:
    """Every store call — the dedup read, each save, each ledger row — leaves the loop; the model call does not.

    One existing case so the dedup read has something to find, an ``llm`` axis so a ledger row is written,
    and an ``enum`` axis so several cases are saved. Run under a named pool and under ``None`` (the loop's
    default executor): either way no store call shares the loop's thread, and under the pool every one runs
    on the pool's own threads, so the executor named is the one used.
    """
    threads: list[tuple[str, int]] = []
    loop_thread = threading.get_ident()
    template = _template(
        VariationAxis(name="tone", generator="enum", values=["a", "b"]),
        VariationAxis(name="topic", generator="llm"),
    )
    existing = EvalTestCase(
        template_id=template.id, scope_id="u", variation_params={"tone": "z", "topic": "old"}, content_hash="h"
    )
    storage = _FakeThreadRecordingCaseStore(threads, [existing])
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="host-io") as pool:
        executor = pool if named_pool else None
        pool_thread = pool.submit(threading.get_ident).result()
        budget = OutOfRunBudget(
            _FakeThreadRecordingLedger(threads), scope_id="u", cap_usd=1.0, blocking_executor=executor
        )
        llm = _FakeThreadRecordingLLM(['{"values": ["new"]}'], threads)

        out = await generate_variations(
            template,
            4,
            storage=storage,
            scope_id="u",
            generation=_admitted(template, 4, llm, budget, storage),
            blocking_executor=executor,
        )

    calls = {name for name, _ in threads}
    assert {"query_test_cases", "save_test_case", "save_out_of_run_spend", "generate"} <= calls, (
        f"the precondition: every kind of call was made, so none can pass by not happening — {sorted(calls)}"
    )
    assert len(storage.saved) == len(out.cases) == 2
    store_threads = {(name, ident) for name, ident in threads if name != "generate"}
    assert all(ident != loop_thread for _, ident in store_threads), f"a store call ran on the loop: {store_threads}"
    assert {ident for name, ident in threads if name == "generate"} == {loop_thread}, "the model call stays on the loop"
    if named_pool:
        assert {ident for _, ident in store_threads} == {pool_thread}, "the executor named is the one used"
<<<<<<< HEAD
||||||| merged common ancestors


async def test_pricing_a_generation_reads_its_cases_off_the_loop_thread():
    threads: list[tuple[str, int]] = []
    loop_thread = threading.get_ident()
    storage = _FakeThreadRecordingCaseStore(threads)

    await price_variations(
        _two_llm_axes(), 1, storage=storage, scope_id="u", llm=_FakeLLM([]), budget=_budget(), blocking_executor=None
    )

    assert [name for name, _ in threads] == ["query_test_cases"]
    assert all(ident != loop_thread for _, ident in threads)
=======


async def test_pricing_a_generation_reads_its_cases_off_the_loop_thread() -> None:
    threads: list[tuple[str, int]] = []
    loop_thread = threading.get_ident()
    storage = _FakeThreadRecordingCaseStore(threads)

    await price_variations(
        _two_llm_axes(), 1, storage=storage, scope_id="u", llm=_FakeLLM([]), budget=_budget(), blocking_executor=None
    )

    assert [name for name, _ in threads] == ["query_test_cases"]
    assert all(ident != loop_thread for _, ident in threads)
>>>>>>> origin/develop
