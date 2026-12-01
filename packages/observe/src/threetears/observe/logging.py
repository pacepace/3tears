"""Structured logging with context correlation and automatic call-site capture.

Library-friendly: ``get_logger`` returns a ``ThreeTearsLogger`` with a
``NullHandler`` so log output is silent unless the host application calls
``configure_logging()`` or attaches its own handlers to the ``threetears``
logger hierarchy.

Context is generic -- applications call ``set_context()`` with whatever
key-value pairs make sense for their domain.  The built-in
``ContextFormatter`` renders all active context as ``[key:value]`` pairs
in every log line.  No hardcoded field names.

The ``ThreeTearsLogger`` subclass automatically captures call-site information
(file path, class name, function name, line number) via stack inspection,
giving structured logs accurate source locations even through wrapper layers.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from types import FrameType
from typing import Any

from threetears.observe.build_once import BuildOnce

__all__ = [
    "NOISY_LIBRARY_LOGGERS",
    "ContextFormatter",
    "ThreeTearsLogger",
    "add_filter",
    "clear_context",
    "configure_logging",
    "configure_third_party_logging",
    "get_context",
    "get_logger",
    "path_strip_prefixes",
    "representative_exception",
    "set_context",
]

# ---------------------------------------------------------------------------
# Generic context -- apps set whatever keys they need
# ---------------------------------------------------------------------------

_log_context: ContextVar[dict[str, str]] = ContextVar("threetears_log_context", default={})


def set_context(**kwargs: str | None) -> None:
    """Set context values that appear in every log line.

    Any keyword argument becomes a ``[key:value]`` tag in formatted output.
    Setting a key to ``None`` removes it from context.  Non-string values
    are coerced to ``str``.

    Example::

        set_context(cid=str(correlation_id), sid=str(session_id))
        # log output: INFO ... [cid:abc-123] [sid:def-456] ...

        set_context(tenant="acme", request="req-789")
        # log output: INFO ... [tenant:acme] [request:req-789] ...
    """
    ctx = _log_context.get().copy()
    for key, value in kwargs.items():
        if value is None:
            ctx.pop(key, None)
        else:
            ctx[key] = str(value)
    _log_context.set(ctx)


def clear_context() -> None:
    """Remove all context values."""
    _log_context.set({})


def get_context() -> dict[str, str]:
    """Return a copy of the current context dict."""
    return _log_context.get().copy()


def representative_exception(exc: BaseException) -> BaseException:
    """Unwrap a (possibly nested) exception group to a representative leaf.

    ``asyncio.TaskGroup.__aexit__`` re-raises a child task's failure wrapped in
    a :class:`BaseExceptionGroup`, so a caller that logs ``type(exc).__name__``
    records ``ExceptionGroup`` -- the wrapper -- and loses the real fault's type
    and message. Call this at a log site that may receive a group so the logged
    ``error_type`` names the actual error. Descends the first branch of each
    nested group to the underlying leaf; a non-group exception is returned
    unchanged. The first leaf is representative for the common case where a
    ``TaskGroup``'s cancel-all-on-first-error semantics leave a single genuine
    failure.

    :param exc: the caught exception, possibly a ``BaseExceptionGroup``
    :ptype exc: BaseException
    :return: the underlying leaf exception (or ``exc`` when not a group)
    :rtype: BaseException
    """
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


# ---------------------------------------------------------------------------
# Call-site detection -- read by ThreeTearsLogger and ContextFormatter
# ---------------------------------------------------------------------------

# Configurable path prefixes to strip from filenames for shorter log output.
# Host apps add to it through ``configure_logging(strip_prefixes=[...])``; it is replaced whole, never changed in place
# (decision 46), so a reader mid-loop never sees it change.
path_strip_prefixes: tuple[str, ...] = ()


def _shorten_path(filepath: str) -> str:
    """Shorten a file path by stripping known prefixes."""
    for prefix in path_strip_prefixes:
        if prefix in filepath:
            return filepath.split(prefix)[-1]
    return os.path.basename(filepath)


# ---------------------------------------------------------------------------
# Formatter
# ---------------------------------------------------------------------------

_LEVEL_COLORS: dict[int, str] = {
    logging.DEBUG: "\033[36m",  # cyan
    logging.INFO: "\033[32m",  # green
    logging.WARNING: "\033[33m",  # yellow
    logging.ERROR: "\033[31m",  # red
    logging.CRITICAL: "\033[1;31m",  # bold red
}
_RESET = "\033[0m"


def _color_enabled() -> bool:
    """Check whether ANSI color output is enabled."""
    env = os.environ.get("THREETEARS_LOG_COLOR", "true").lower()
    if env in ("0", "false", "no"):
        return False
    return sys.stderr.isatty()


#: Whether :func:`configure_logging` was asked for the process id on every line;
#: read by :func:`configure_third_party_logging` so a logger attached later matches.
_process_id_on_lines = False


class ContextFormatter(logging.Formatter):
    """Formats log records with context tags, call-site info, and optional color.

    Reads the generic context dict and renders each entry as ``[key:value]``.
    When used with ``ThreeTearsLogger``, also includes enriched call-site
    attributes (shortened file path, class name).

    Format::

        LEVEL TIMESTAMP [key1:val1] [key2:val2] path/Class.func.line: message {extra}

    With ``process_id`` the line also says which process wrote it, before the
    context tags: ``LEVEL TIMESTAMP [pid:1234] [key1:val1] ...``. Several
    processes that write one log (workers under one supervisor) are otherwise
    indistinguishable in it. The id is read when the line is formatted, so a
    forked child reports its own.
    """

    def __init__(self, use_color: bool = False, *, process_id: bool = False) -> None:
        super().__init__()
        self._use_color = use_color
        self._process_id = process_id

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record with context tags and call-site info.

        The timestamp is the record's own ``created`` instant (UTC), not the moment of
        formatting, so a queued or buffered handler still stamps when the event happened.

        :param record: the record to format
        :ptype record: logging.LogRecord
        :return: the formatted line
        :rtype: str
        """
        level = record.levelname
        if self._use_color:
            color = _LEVEL_COLORS.get(record.levelno, "")
            level = f"{color}{level}{_RESET}"

        ts = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        # Use enriched call-site attrs if available (from ThreeTearsLogger)
        call_file = getattr(record, "call_site_file", record.pathname)
        call_class = getattr(record, "call_site_class", None)
        call_func = getattr(record, "call_site_func", record.funcName)
        call_line = getattr(record, "call_site_line", record.lineno)

        if call_class:
            location = f"{call_file}/{call_class}.{call_func}.{call_line}"
        else:
            location = f"{call_file}/{call_func}.{call_line}"

        parts = [f"{level} {ts}"]
        if self._process_id:
            parts.append(f"[pid:{os.getpid()}]")

        # Render all context tags in insertion order
        ctx = _log_context.get()
        if ctx:
            for key, value in ctx.items():
                parts.append(f"[{key}:{value}]")

        parts.append(f"{location}:")
        parts.append(record.getMessage())

        extra_data: dict[str, Any] | None = getattr(record, "extra_data", None)
        if extra_data:
            try:
                parts.append(json.dumps(extra_data, default=str))
            except TypeError, ValueError:
                parts.append(repr(extra_data))

        msg = " ".join(parts)

        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            msg = f"{msg}\n{record.exc_text}"
        return msg


# ---------------------------------------------------------------------------
# ThreeTearsLogger -- custom Logger with call-site capture
# ---------------------------------------------------------------------------


def _find_call_site_class(fn: str, lno: int) -> str | None:
    """walk the calling stack to the frame at *fn*:*lno* and name the class it runs in.

    the class comes from ``self`` or ``cls`` in that frame's locals; a frame with neither, or no
    matching frame at all, has none. walked for every record, never cached by call site: one line
    of a base class logs for instances of every subclass, and a cached answer would name the
    first one's class on all of them.

    :param fn: the call site's filename
    :ptype fn: str
    :param lno: the call site's line number
    :ptype lno: int
    :return: the enclosing class's name, or None
    :rtype: str | None
    """
    call_site_class: str | None = None
    # the public spelling of ``sys._getframe()``: this function's own frame, or None on an
    # interpreter without frame support, where the walk below finds nothing and names no class.
    frame: FrameType | None = inspect.currentframe()
    while frame is not None:
        frame_info = frame.f_code
        if frame_info.co_filename == fn and frame.f_lineno == lno:
            f_locals = frame.f_locals
            if "self" in f_locals:
                call_site_class = type(f_locals["self"]).__name__
            elif "cls" in f_locals:
                cls_obj = f_locals["cls"]
                if isinstance(cls_obj, type):
                    call_site_class = cls_obj.__name__
            break
        frame = frame.f_back
    return call_site_class


class ThreeTearsLogger(logging.Logger):
    """Custom logger with automatic call-site capture.

    Overrides ``makeRecord`` to walk the stack and detect the actual call site,
    including class name detection via ``self``/``cls`` in local variables.
    Both are found per record, never cached by call site: one line of a base class logs for
    instances of every subclass, and a cached class would name the first one's on all of them.
    """

    def makeRecord(  # noqa: N802
        self,
        name: str,
        level: int,
        fn: str,
        lno: int,
        msg: object,
        args: tuple[object, ...] | Mapping[str, object],
        exc_info: Any,
        func: str | None = None,
        extra: Mapping[str, object] | None = None,
        sinfo: str | None = None,
    ) -> logging.LogRecord:
        """Create log record with enriched call-site information."""
        call_site_line = lno
        call_site_func = func or "unknown"

        call_site_file = _shorten_path(fn)
        call_site_class = _find_call_site_class(fn, lno)

        record = super().makeRecord(name, level, fn, lno, msg, args, exc_info, func, extra, sinfo)

        setattr(record, "call_site_file", call_site_file)
        setattr(record, "call_site_class", call_site_class)
        setattr(record, "call_site_func", call_site_func)
        setattr(record, "call_site_line", call_site_line)

        if extra and "extra_data" in extra:
            setattr(record, "extra_data", extra["extra_data"])

        return record


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

#: the loggers given their NullHandler, each once however many threads ask for it first
_configured_loggers: BuildOnce[str, bool] = BuildOnce()


def _quiet(logger: logging.Logger) -> bool:
    """attach the ``NullHandler`` that keeps a 3tears logger silent until the host configures handlers.

    :param logger: the logger
    :ptype logger: logging.Logger
    :return: True, the mark that it was attached
    :rtype: bool
    """
    logger.addHandler(logging.NullHandler())
    return True


def get_logger(name: str) -> ThreeTearsLogger:
    """Return a ``ThreeTearsLogger`` for *name*.

    Adds a ``NullHandler`` so that 3tears never produces output unless the
    host application configures handlers (via ``configure_logging()`` or
    manually).  This follows the Python library logging best practice.

    The first call for a given *name* installs the ``ThreeTearsLogger`` class
    and attaches a ``NullHandler``.  Subsequent calls return the existing logger.
    """
    logging.setLoggerClass(ThreeTearsLogger)
    logger = logging.getLogger(name)
    _configured_loggers.get(name, lambda: _quiet(logger))
    return logger  # type: ignore[return-value]


#: Libraries whose output is voluminous and, in the AWS SDK's case, discloses
#: credentials. ``configure_logging`` sets the ROOT level, so without this these
#: follow it: at DEBUG botocore narrates every request twice and prints the SigV4
#: CanonicalRequest, the StringToSign, and the full
#: ``Authorization: AWS4-HMAC-SHA256 Credential=... Signature=...`` header for each
#: one, and at INFO httpx logs a line for every request (``HTTP Request: POST ...
#: "HTTP/1.1 200 OK"``), which buries an application's own lines under
#: ``TracedHttpClient``'s traffic. 3tears ships the S3 object store and the HTTP
#: client that make those calls, so every consumer inherits them. Nothing in the
#: platform reads their chatter, and a failed call still raises with the detail.
NOISY_LIBRARY_LOGGERS: tuple[str, ...] = (
    "botocore",
    "aiobotocore",
    "boto3",
    "s3transfer",
    "urllib3",
    "httpx",
    "httpcore",
)


def configure_logging(
    level: str = "INFO",
    *,
    color: bool | None = None,
    strip_prefixes: list[str] | None = None,
    quiet_noisy_libraries: bool = True,
    process_id: bool = False,
) -> None:
    """Configure the ``threetears`` logger hierarchy with structured output.

    Call this from standalone applications or entry points that want 3tears
    log output on stderr.  Library code should NOT call this -- it is the
    host application's responsibility.

    :param level: log level name (e.g. ``"INFO"``, ``"DEBUG"``).
        Defaults to the ``THREETEARS_LOG_LEVEL`` env var, then ``"INFO"``.
    :param color: force color on/off.  ``None`` (default) auto-detects from
        the ``THREETEARS_LOG_COLOR`` env var and terminal capability.
    :param strip_prefixes: path prefixes to strip from log file paths
        (e.g. ``["myapp/src/"]``).  Appended to the global
        ``path_strip_prefixes``.
    :param quiet_noisy_libraries: hold the libraries in
        :data:`NOISY_LIBRARY_LOGGERS` one step quieter than a root below WARNING
        (INFO under a DEBUG root, WARNING under an INFO root) instead of letting
        them follow it.  Default ``True``.  Pass ``False`` when you are
        debugging one of those libraries and genuinely want its trace.
    :param process_id: put ``[pid:<id>]`` on every line, for a deployment where
        several processes write one log.  Default ``False``.  It also applies to
        loggers attached afterwards with :func:`configure_third_party_logging`.
    """
    global _process_id_on_lines, path_strip_prefixes
    _process_id_on_lines = process_id

    if strip_prefixes:
        added = tuple(p for p in dict.fromkeys(strip_prefixes) if p not in path_strip_prefixes)
        path_strip_prefixes = (*path_strip_prefixes, *added)

    level_str = os.environ.get("THREETEARS_LOG_LEVEL", level).upper()
    level_val = getattr(logging, level_str, logging.INFO)

    use_color = color if color is not None else _color_enabled()

    logging.setLoggerClass(ThreeTearsLogger)

    # Configure root logger so ALL loggers get output (not just threetears.*)
    py_root = logging.getLogger()
    if not any(
        isinstance(h, logging.StreamHandler) and getattr(h, "threetears_owned", False) for h in py_root.handlers
    ):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(ContextFormatter(use_color=use_color, process_id=process_id))
        handler.threetears_owned = True  # type: ignore[attr-defined]
        py_root.addHandler(handler)
    py_root.setLevel(level_val)

    # Also set the threetears hierarchy level
    tt_root = logging.getLogger("threetears")
    tt_root.setLevel(level_val)

    # One step quieter than the root, and only while the root is below WARNING: a
    # DEBUG root holds them at INFO, an INFO root at WARNING. At WARNING or higher
    # the root is already as quiet as the clamp, and setting a level here would
    # RAISE these libraries' verbosity above it -- the opposite of the point.
    if quiet_noisy_libraries and level_val < logging.WARNING:
        clamp = logging.INFO if level_val < logging.INFO else logging.WARNING
        for noisy in NOISY_LIBRARY_LOGGERS:
            logging.getLogger(noisy).setLevel(clamp)


def configure_third_party_logging(name: str, level: str | None = None) -> None:
    """Attach 3tears formatter and handler to a third-party logger.

    This lets external libraries emit structured logs through the same
    handler/format as 3tears' own loggers.

    :param name: logger name (e.g. ``"langchain_openrouter"``)
    :param level: log level override; defaults to ``THREETEARS_LOG_LEVEL`` env var.
    """
    logger = logging.getLogger(name)
    if not logger.handlers:
        level_str = os.environ.get("THREETEARS_LOG_LEVEL", level or "INFO").upper()
        level_val = getattr(logging, level_str, logging.INFO)

        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(ContextFormatter(use_color=_color_enabled(), process_id=_process_id_on_lines))
        logger.addHandler(handler)
        logger.setLevel(level_val)
        logger.propagate = False


def add_filter(name: str, log_filter: logging.Filter) -> None:
    """Add a filter to an existing stdlib logger by name.

    Centralises ``logging.getLogger()`` calls so consuming code never needs
    to import :mod:`logging` directly.
    """
    logging.getLogger(name).addFilter(log_filter)
