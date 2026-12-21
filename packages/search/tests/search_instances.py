"""Fully-populated instances of every wire-crossing contract type.

Shared by the round-trip and canonical-serialization suites so "every
contract type" means one list, checked for completeness against the
package's exported surface rather than maintained by hand.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from threetears.search.contracts import (
    AnswerMetadata,
    FACET_EXTRACTION_STATUS,
    FACET_HAS_DOWNLOADABLE_DATA,
    FACET_HEIGHT,
    FACET_LOCATOR_KIND,
    FACET_MEDIA_CATEGORY,
    FACET_RIGHTS_STATUS,
    FACET_WIDTH,
    PRICING_FREE_SELF_HOSTED,
    PRODUCER_API_PROVIDER,
    SCALE_RANK,
    PRICING_PER_WEIGHTED_UNIT,
    SCALE_UNIT_INTERVAL,
    Anchor,
    AnswerCapabilities,
    AnswerRequest,
    Candidate,
    CandidateSet,
    ContentSlot,
    Converter,
    Corpus,
    CorpusEntry,
    Criterion,
    CriterionDisposition,
    Decoding,
    FailureRecord,
    FetchRecord,
    GroundedAnswer,
    Locator,
    Provenance,
    ProviderCapabilities,
    ScoreEntry,
    SearchRequest,
    SearchResultsMetadata,
    Shortlist,
    Spend,
    TextCoverage,
)

RETRIEVED_AT = datetime(2026, 8, 10, 12, 30, 0, tzinfo=UTC)

SPEND = Spend(
    money=Decimal("0.02"),
    currency="USD",
    wall_clock_seconds=1.25,
    calls=2,
    provider_units=Decimal("2"),
    bytes_transferred=40960,
)

PROVENANCE = Provenance(
    query="capybara habitat range",
    provider_instance="searxng-main",
    provider_ids={"engine": "duckduckgo", "positions": "1"},
    retrieved_at=RETRIEVED_AT,
    egress="warp",
    producer=PRODUCER_API_PROVIDER,
)

SCORE = ScoreEntry.provider_native(
    name="relevance",
    value=0.87,
    scale=SCALE_UNIT_INTERVAL,
    provider_instance="searxng-main",
)

CRITERION = Criterion.time_range(
    start=datetime(2026, 1, 1, tzinfo=UTC),
    end=datetime(2026, 8, 1, tzinfo=UTC),
)

DISPOSITION = CriterionDisposition(
    criterion_key="time-range",
    disposition="pushdown",
    detail="mapped to provider date filters; absolute dates win over relative ranges",
)

LOCATOR = Locator(url="https://example.org/capybaras", rel="canonical")

#: what a provider's text records: the provider, and no bytes.
PROVIDER_RECORD = FetchRecord(
    url="https://example.org/capybaras",
    acquisition="provider-supplied",
    fetched_at=RETRIEVED_AT,
    media_type="text/html",
    converter=Converter(name="tavily", settings={"include_raw_content": "text"}),
)

CONVERTER = Converter(name="a-pdf-reader", version="2.1.0", settings={"max_pages": 100, "ocr": False})
DECODING = Decoding(charset="utf-8", source="header")
COVERAGE = TextCoverage(characters=48213, whole=False, pages_read=100, pages_total=240)

#: a fetch with every fact a fetch can hold: the frame a thin page held, read after a redirect.
FETCH_RECORD = FetchRecord(
    url="https://example.org/viewer/capybaras.html",
    reached_by="frame",
    reached_from="https://example.org/capybaras",
    acquisition="served",
    fetched_at=RETRIEVED_AT,
    status_code=200,
    final_url="https://cdn.example.org/viewer/capybaras.html",
    media_type="text/html",
    body_sha256="853ff93762a06ddbf722c4ebe9ddd66d8f63ddaea97f521c3ecc20da7c976020",
    body_length=13,
    body_complete=True,
    received_sha1_base32="4PO6JKZOG3BZWZGFLKSE2WROYITZK6HF",
    received_length=33,
    content_encoding=("gzip",),
    converter=CONVERTER,
    decoding=DECODING,
    coverage=TextCoverage(characters=48213, whole=True),
    reason=None,
)

CONTENT = ContentSlot(
    text="Capybaras range across most of South America...",
    origin="provider-response",
    mime_type="text/html",
    size_bytes=18231,
    fetch=PROVIDER_RECORD,
)

CANDIDATE = Candidate(
    identity="https://example.org/capybaras",
    locators=(LOCATOR, Locator(url="https://example.org/capybaras.pdf", rel="direct-file")),
    provenance=PROVENANCE,
    title="Capybara habitats",
    snippet="Where capybaras live, and why.",
    published_at=datetime(2026, 3, 4, 9, 0, 0, tzinfo=UTC),
    scores=(SCORE,),
    fidelity_available="content",
    fidelity_achieved="content",
    content=CONTENT,
    facets={
        FACET_MEDIA_CATEGORY: "document",
        FACET_EXTRACTION_STATUS: "complete",
        FACET_HAS_DOWNLOADABLE_DATA: True,
        FACET_LOCATOR_KIND: "direct-file",
        FACET_RIGHTS_STATUS: "CC BY-SA 4.0",
        FACET_WIDTH: 1920,
        FACET_HEIGHT: 1080,
    },
    fetches=(PROVIDER_RECORD,),
)

CANDIDATE_SET = CandidateSet(
    candidates=(CANDIDATE,),
    dispositions=(DISPOSITION,),
    spend=SPEND,
    notices=(
        "searxng reported engines unresponsive, so this result set is narrower than the query: brave (access denied)",
    ),
)

CORPUS_ENTRY = CorpusEntry(
    identity=CANDIDATE.identity,
    contributions=(CANDIDATE,),
    derived_scores=(
        ScoreEntry(
            name="reciprocal-rank-fusion",
            value=0.0327868852459016,
            scale=SCALE_RANK,
            source="aggregate.reciprocal-rank-fusion",
            comparable=True,
        ),
    ),
)

CORPUS = Corpus(
    entries=(CORPUS_ENTRY,),
    dispositions=(DISPOSITION,),
    spend=SPEND,
    notices=("call failed (rate-limited): provider returned 429",),
)

SHORTLIST = Shortlist(
    entries=(CORPUS_ENTRY,),
    ranked=True,
    ranker="cross-encoder-ms-marco",
    dispositions=(DISPOSITION,),
    spend=SPEND,
    notices=("time-range: 2 candidate(s) lacked the data to be judged",),
)

CAPABILITIES = ProviderCapabilities(
    provider="searxng",
    pushdown_criteria=("language", "carrier"),
    local_criteria=("domains-include", "max-results"),
    unsatisfiable_criteria=("time-range", "rights-class"),
    namespaced_parameters=("searxng:engines",),
    supports_paging=True,
    max_results_per_page=None,
    categories=("general", "images"),
    safesearch_levels=(0, 1, 2),
    relative_time_ranges=("day", "week", "month", "year"),
    pricing_model=PRICING_FREE_SELF_HOSTED,
)

REQUEST = SearchRequest(
    query="capybara habitat range",
    criteria=(CRITERION, Criterion.language("en")),
    fidelity="content",
    record=True,
    budget_scope_tags=("persona:capy", "run:eval-042"),
)

FAILURE_RECORD = FailureRecord(
    failure_class="rate-limited",
    message="provider returned 429",
    spend=SPEND,
    provider_instance="searxng-main",
    remediation="lower the configured rate for this instance",
    egress="warp",
    occurred_at=RETRIEVED_AT,
    retry_after_seconds=30.0,
)

METADATA = SearchResultsMetadata.from_candidate_set(
    query="capybara habitat range",
    candidate_set=CANDIDATE_SET,
)

FAILED_METADATA = SearchResultsMetadata.from_failure(
    query="capybara habitat range",
    failure=FAILURE_RECORD,
)

ANSWER_REQUEST = AnswerRequest(
    question="where do capybaras live?",
    criteria=(Criterion.language("en"), Criterion.namespaced("brave", "country", "us")),
    budget_scope_tags=("persona:capy", "run:eval-042"),
)

ANSWER_PROVENANCE = Provenance(
    query="where do capybaras live?",
    provider_instance="brave-answers",
    provider_ids={"model": "brave"},
    retrieved_at=RETRIEVED_AT,
    egress="warp",
)

CITED = Candidate(
    identity="https://example.org/capybaras",
    locators=(LOCATOR,),
    provenance=Provenance(
        query="where do capybaras live?",
        provider_instance="brave-answers",
        provider_ids={"number": "1", "favicon": "https://example.org/favicon.ico"},
        retrieved_at=RETRIEVED_AT,
        egress="warp",
    ),
    snippet="Capybaras live throughout South America.",
    fidelity_available="snippet",
)

ANCHOR = Anchor(start=0, end=38, source_index=0)

GROUNDED_ANSWER = GroundedAnswer(
    text="Capybaras live across South America, near water.",
    sources=(CITED,),
    anchors=(ANCHOR,),
    provenance=ANSWER_PROVENANCE,
    spend=Spend(money=Decimal("0.01567"), calls=1, provider_units=Decimal("2"), provider_unit="brave:searches"),
    notices=("anchor offsets are provisional",),
    dispositions=(CriterionDisposition(criterion_key="language", disposition="pushdown"),),
    prompt_tokens=1234,
    completion_tokens=300,
)

ANSWER_CAPABILITIES = AnswerCapabilities(
    provider="brave",
    modes=("single",),
    citations_in_modes=("single",),
    pushdown_criteria=("language",),
    unsatisfiable_criteria=("time-range",),
    namespaced_parameters=("brave:country",),
    pricing_model=PRICING_PER_WEIGHTED_UNIT,
    metered_unit="searches",
    minimum_timeout_seconds=30.0,
)

ANSWER_METADATA = AnswerMetadata(
    question="where do capybaras live?", answer=GROUNDED_ANSWER, spend=GROUNDED_ANSWER.spend
)

FAILED_ANSWER_METADATA = AnswerMetadata(
    question="where do capybaras live?", spend=FAILURE_RECORD.spend, failure=FAILURE_RECORD
)

#: one fully-populated instance per exported wire type. The round-trip
#: suite asserts this list covers every exported ContractModel subclass.
ALL_INSTANCES = [
    SPEND,
    PROVENANCE,
    SCORE,
    CRITERION,
    DISPOSITION,
    LOCATOR,
    PROVIDER_RECORD,
    CONVERTER,
    DECODING,
    COVERAGE,
    FETCH_RECORD,
    CONTENT,
    CANDIDATE,
    CANDIDATE_SET,
    CORPUS_ENTRY,
    CORPUS,
    SHORTLIST,
    REQUEST,
    FAILURE_RECORD,
    METADATA,
    CAPABILITIES,
    ANSWER_REQUEST,
    ANCHOR,
    GROUNDED_ANSWER,
    ANSWER_CAPABILITIES,
    ANSWER_METADATA,
]
