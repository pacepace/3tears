"""3tears-langgraph: LangGraph integration with three-tier persistence.

provides checkpoint savers, graph builders, and context management
for building LangGraph agents backed by 3tears infrastructure.
"""

# Version derived from pyproject.toml so the metadata is the single
# source of truth -- a future release that bumps pyproject without
# updating ``__init__.py`` can't drift the runtime ``__version__``.
# The except guard handles the rare case where the package isn't
# installed via importlib.metadata (e.g. running directly from a
# checked-out source tree without ``uv sync``); the fallback keeps
# imports working but reports ``unknown`` rather than crashing.
from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _version

try:
    __version__ = _version("3tears-langgraph")
except _PackageNotFoundError:  # pragma: no cover - dev fallback
    __version__ = "unknown"

from threetears.langgraph.anonymize import (
    IDENTIFYING_METADATA_KEYS,
    KEPT_METADATA_KEYS,
    METADATA_CHANNEL,
    CheckpointAnonymization,
    MetadataKeyClassification,
    UnreadableCheckpointBlob,
    anonymize_checkpoint_value,
    declare_identifying_metadata_keys,
    declare_kept_metadata_keys,
    metadata_key_classification,
    unclassified_metadata_keys,
)
from threetears.langgraph.caching import (
    ChatModelCapabilities,
    annotate_system_prompt,
    compute_tool_key,
    detect_capabilities,
    extract_cache_usage,
    should_bind_tools_fresh,
)
from threetears.langgraph.catalog import ObjectCataloger
from threetears.langgraph.checkpoint import (
    CheckpointCacheError,
    CheckpointPruneResult,
    CheckpointPurgeIncompleteError,
    ThreeTierCheckpointSaver,
)
from threetears.langgraph.checkpoint_scope import (
    DEFAULT_CUSTOMER_CONFIG_KEY,
    CheckpointScope,
)
from threetears.langgraph.corrections import mark_correction, without_corrections
from threetears.langgraph.embeddings import EmbeddingUnavailableError, embed_documents, embed_query
from threetears.langgraph.events import (
    FrameworkEvent,
    FrameworkEventRegistry,
    ImageGeneratedEvent,
    PromptBuiltEvent,
    ReasoningStreamedEvent,
    ResponseCompletedEvent,
    ResponseFailedEvent,
    ToolCompletedEvent,
    ToolDispatchedEvent,
    ToolStartedEvent,
    WorkflowCompletedEvent,
    WorkflowStartedEvent,
    WorkflowStepCompletedEvent,
    default_registry,
    dispatch_event,
)
from threetears.langgraph.message_text import message_text
from threetears.langgraph.middleware import PromptCachingMiddleware
from threetears.langgraph.middleware_catalog import ObjectCatalogMiddleware
from threetears.langgraph.middleware_context import (
    ContextMergeMiddleware,
    ConversationContextProvider,
)
from threetears.langgraph.middleware_offload import ToolResultOffloadMiddleware
from threetears.langgraph.middleware_schema import SchemaPrimingMiddleware
from threetears.langgraph.middleware_rolling_summary import (
    DEFAULT_ROLLING_SUMMARY_PREFIX,
    USAGE_PURPOSE_METADATA_KEY,
    RollingSummaryMiddleware,
    SummaryState,
    SummaryStore,
)
from threetears.langgraph.middleware_summarize import SummarizationMiddleware
from threetears.langgraph.middleware_tool_budget import (
    DEFAULT_MAX_TOOL_CALLS_PER_TURN,
    DEFAULT_TOOL_BUDGET_FALLBACK_TEXT,
    ToolBudgetTier,
    ToolLoopBudgetMiddleware,
    ToolLoopBudgetState,
    recursion_limit_for,
)
from threetears.langgraph.offload import (
    DEFAULT_OFFLOAD_THRESHOLD_CHARS,
    NEVER_OFFLOAD_TOOLS,
    OffloadResult,
    ToolResultOffloader,
    format_offload_handle,
    has_offload_handle,
    is_never_offload_tool,
)
from threetears.langgraph.protocols import (
    AsyncpgPoolAdapter,
    AsyncQueryExecutor,
    CheckpointL1Cache,
    CheckpointL2Cache,
    CheckpointL2PrefixCache,
    CheckpointL2RevisionCache,
    CheckpointL2ValueLimit,
    FlushCallback,
)
from threetears.langgraph.serde import UUIDSafeSerializer
from threetears.langgraph.state import merge_metadata
from threetears.langgraph.streaming import (
    NOSTREAM_TAG,
    StreamEndEvent,
    StreamErrorEvent,
    StreamEvent,
    StreamingResponse,
    StreamingResponseError,
    StreamStartEvent,
    StreamTokenEvent,
    StreamTransport,
    ToolCallEndEvent,
    ToolCallProgressEvent,
    ToolCallStartEvent,
    parse_stream_event,
)
from threetears.langgraph.tool_structure import (
    DEFAULT_STRUCTURED_INLINE_MAX_CHARS,
    NO_STREAM_STRUCTURE,
    OMISSION_KEY,
    OMISSION_REASON_OVER_BOUND,
    OMISSION_REASON_UNSERIALIZABLE,
    STRUCTURED_KIND_HANDLE,
    STRUCTURED_KIND_INLINE,
    STRUCTURED_KIND_OMITTED,
    StreamStructure,
    StructuredToolResultFields,
    structure_for_stream,
)
from threetears.langgraph.summarize import (
    DEFAULT_SUMMARIZATION_PROMPT,
    SummarizationFailedError,
    summarize_older_messages,
)
from threetears.langgraph.util import summarize_args

__all__ = [
    "AsyncQueryExecutor",
    "AsyncpgPoolAdapter",
    "ChatModelCapabilities",
    "CheckpointAnonymization",
    "CheckpointCacheError",
    "CheckpointPruneResult",
    "CheckpointPurgeIncompleteError",
    "CheckpointL1Cache",
    "CheckpointL2Cache",
    "CheckpointL2PrefixCache",
    "CheckpointL2RevisionCache",
    "CheckpointL2ValueLimit",
    "CheckpointScope",
    "ContextMergeMiddleware",
    "ConversationContextProvider",
    "DEFAULT_CUSTOMER_CONFIG_KEY",
    "DEFAULT_MAX_TOOL_CALLS_PER_TURN",
    "DEFAULT_OFFLOAD_THRESHOLD_CHARS",
    "DEFAULT_STRUCTURED_INLINE_MAX_CHARS",
    "DEFAULT_SUMMARIZATION_PROMPT",
    "DEFAULT_TOOL_BUDGET_FALLBACK_TEXT",
    "EmbeddingUnavailableError",
    "FlushCallback",
    "FrameworkEvent",
    "FrameworkEventRegistry",
    "IDENTIFYING_METADATA_KEYS",
    "KEPT_METADATA_KEYS",
    "METADATA_CHANNEL",
    "MetadataKeyClassification",
    "ImageGeneratedEvent",
    "NEVER_OFFLOAD_TOOLS",
    "NOSTREAM_TAG",
    "NO_STREAM_STRUCTURE",
    "OMISSION_KEY",
    "OMISSION_REASON_OVER_BOUND",
    "OMISSION_REASON_UNSERIALIZABLE",
    "ObjectCatalogMiddleware",
    "ObjectCataloger",
    "OffloadResult",
    "PromptBuiltEvent",
    "PromptCachingMiddleware",
    "ReasoningStreamedEvent",
    "ResponseCompletedEvent",
    "ResponseFailedEvent",
    "STRUCTURED_KIND_HANDLE",
    "STRUCTURED_KIND_INLINE",
    "STRUCTURED_KIND_OMITTED",
    "SchemaPrimingMiddleware",
    "StreamEndEvent",
    "StreamErrorEvent",
    "StreamEvent",
    "StreamStartEvent",
    "StreamStructure",
    "StreamTokenEvent",
    "StreamTransport",
    "StreamingResponse",
    "StreamingResponseError",
    "StructuredToolResultFields",
    "SummarizationFailedError",
    "SummarizationMiddleware",
    "RollingSummaryMiddleware",
    "SummaryState",
    "SummaryStore",
    "DEFAULT_ROLLING_SUMMARY_PREFIX",
    "USAGE_PURPOSE_METADATA_KEY",
    "ThreeTierCheckpointSaver",
    "ToolCallEndEvent",
    "ToolCallProgressEvent",
    "ToolBudgetTier",
    "ToolCallStartEvent",
    "ToolCompletedEvent",
    "ToolDispatchedEvent",
    "ToolLoopBudgetMiddleware",
    "ToolLoopBudgetState",
    "ToolResultOffloadMiddleware",
    "ToolResultOffloader",
    "ToolStartedEvent",
    "UUIDSafeSerializer",
    "UnreadableCheckpointBlob",
    "WorkflowCompletedEvent",
    "WorkflowStartedEvent",
    "WorkflowStepCompletedEvent",
    "annotate_system_prompt",
    "anonymize_checkpoint_value",
    "declare_identifying_metadata_keys",
    "declare_kept_metadata_keys",
    "metadata_key_classification",
    "unclassified_metadata_keys",
    "compute_tool_key",
    "default_registry",
    "detect_capabilities",
    "embed_documents",
    "embed_query",
    "dispatch_event",
    "extract_cache_usage",
    "format_offload_handle",
    "has_offload_handle",
    "is_never_offload_tool",
    "mark_correction",
    "merge_metadata",
    "message_text",
    "parse_stream_event",
    "recursion_limit_for",
    "should_bind_tools_fresh",
    "structure_for_stream",
    "summarize_args",
    "summarize_older_messages",
    "without_corrections",
]
