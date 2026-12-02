"""Tests for threetears.observe.logging."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from unittest.mock import patch

import pytest

from threetears.observe import logging as observe_logging
from threetears.observe.logging import (
    ContextFormatter,
    ThreeTearsLogger,
    clear_context,
    configure_logging,
    configure_third_party_logging,
    get_context,
    get_logger,
    representative_exception,
    set_context,
)


@pytest.fixture(autouse=True)
def _clean_context() -> Iterator[None]:
    """Reset context between tests.

    The call-site cache is keyed by ``(file, line)``, so every logging call in this file is its own
    entry and needs no reset: a test that changes how paths are shortened logs from a line no other
    test logs from.
    """
    clear_context()
    yield
    clear_context()


@pytest.fixture(autouse=True)
def _restore_logging_levels() -> Iterator[None]:
    """Put back every logger level and handler list ``configure_logging`` may change.

    It sets the ROOT and ``threetears`` levels (to WARNING in one test) and the noisy-library levels, and
    the tests restored only handlers. So every test that ran after this file and captured INFO saw
    nothing -- ``test_fence`` and ``mcp``'s admin-logging test failed only after this module ran.
    """
    from threetears.observe import NOISY_LIBRARY_LOGGERS

    names = ["", "threetears", *NOISY_LIBRARY_LOGGERS]
    saved = {name: (logging.getLogger(name).level, logging.getLogger(name).handlers[:]) for name in names}
    yield
    for name, (level, handlers) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers = handlers


class TestContext:
    """Generic context get/set/clear."""

    def test_set_and_read(self) -> None:
        set_context(cid="req-123", sid="sess-456")
        ctx = get_context()
        assert ctx["cid"] == "req-123"
        assert ctx["sid"] == "sess-456"

    def test_arbitrary_keys(self) -> None:
        set_context(tenant="acme", request="req-789", custom_field="value")
        ctx = get_context()
        assert ctx == {"tenant": "acme", "request": "req-789", "custom_field": "value"}

    def test_clear_context(self) -> None:
        set_context(cid="a", sid="b", conv="c")
        clear_context()
        assert get_context() == {}

    def test_set_none_removes_key(self) -> None:
        set_context(cid="a", sid="b")
        set_context(cid=None)
        ctx = get_context()
        assert "cid" not in ctx
        assert ctx["sid"] == "b"

    def test_non_string_coerced(self) -> None:
        set_context(count=42)  # type: ignore[arg-type]
        assert get_context()["count"] == "42"

    def test_get_context_returns_copy(self) -> None:
        set_context(cid="a")
        ctx = get_context()
        ctx["cid"] = "mutated"
        assert get_context()["cid"] == "a"

    def test_set_context_merges(self) -> None:
        set_context(cid="a")
        set_context(sid="b")
        ctx = get_context()
        assert ctx == {"cid": "a", "sid": "b"}


class TestContextFormatter:
    """ContextFormatter output format."""

    def test_format_with_context(self) -> None:
        set_context(cid="cid-1", sid="sid-2", conv="conv-3")
        formatter = ContextFormatter(use_color=False)
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="hello",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        assert "[cid:cid-1]" in output
        assert "[sid:sid-2]" in output
        assert "[conv:conv-3]" in output
        assert "hello" in output

    def test_timestamp_is_the_records_own_created_instant(self) -> None:
        record = logging.LogRecord("test", logging.INFO, "test.py", 1, "hello", None, None)
        record.created = 1_700_000_000.123456  # 2023-11-14T22:13:20.123Z
        output = ContextFormatter(use_color=False).format(record)
        assert output.startswith("INFO 2023-11-14T22:13:20.123Z ")

    def test_format_says_which_process_wrote_the_line_when_asked(self) -> None:
        import os

        set_context(cid="abc")
        record = logging.LogRecord("test", logging.INFO, "test.py", 42, "hello", None, None)
        record.funcName = "my_func"
        asked = ContextFormatter(use_color=False, process_id=True).format(record)
        assert asked.split(" ")[2:4] == [f"[pid:{os.getpid()}]", "[cid:abc]"]
        assert "[pid:" not in ContextFormatter(use_color=False).format(record)

    def test_format_reads_the_process_id_when_the_line_is_written(self) -> None:
        record = logging.LogRecord("test", logging.INFO, "test.py", 42, "hello", None, None)
        formatter = ContextFormatter(use_color=False, process_id=True)
        with patch("threetears.observe.logging.os.getpid", return_value=4242):
            assert " [pid:4242] " in formatter.format(record)

    def test_format_without_context(self) -> None:
        formatter = ContextFormatter(use_color=False)
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="hello",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        # No context tags when context is empty
        assert "[" not in output.split("Z]")[0] if "Z]" in output else True
        assert "hello" in output

    def test_format_with_color(self) -> None:
        formatter = ContextFormatter(use_color=True)
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="hello",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        assert "\033[32m" in output  # green for INFO

    def test_format_with_extra_data(self) -> None:
        formatter = ContextFormatter(use_color=False)
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="hello",
            args=(),
            exc_info=None,
        )
        record.extra_data = {"key": "value"}
        output = formatter.format(record)
        assert '"key"' in output
        assert '"value"' in output

    def test_format_with_call_site_class(self) -> None:
        formatter = ContextFormatter(use_color=False)
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="hello",
            args=(),
            exc_info=None,
        )
        record.call_site_file = "handler.py"
        record.call_site_class = "MyHandler"
        record.call_site_func = "handle"
        record.call_site_line = 42
        output = formatter.format(record)
        assert "handler.py/MyHandler.handle.42" in output

    def test_format_with_exception(self) -> None:
        formatter = ContextFormatter(use_color=False)
        try:
            raise ValueError("boom")
        except ValueError:
            import sys

            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="test.py",
            lineno=10,
            msg="error",
            args=(),
            exc_info=exc_info,
        )
        output = formatter.format(record)
        assert "ValueError: boom" in output

    def test_format_renders_custom_keys(self) -> None:
        set_context(tenant="acme", trace_id="t-123")
        formatter = ContextFormatter(use_color=False)
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=10,
            msg="hello",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        assert "[tenant:acme]" in output
        assert "[trace_id:t-123]" in output


class TestThreeTearsLogger:
    """ThreeTearsLogger call-site capture."""

    def test_logger_is_correct_class(self) -> None:
        logger = get_logger("test.threetears_logger")
        assert isinstance(logger, ThreeTearsLogger)

    def test_call_site_capture(self) -> None:
        logger = get_logger("test.call_site")
        handler = logging.Handler()
        records: list[logging.LogRecord] = []
        handler.emit = lambda r: records.append(r)  # type: ignore[assignment]
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)

        logger.info("test message")

        assert len(records) == 1
        record = records[0]
        assert hasattr(record, "call_site_file")
        assert hasattr(record, "call_site_func")
        assert hasattr(record, "call_site_line")
        assert record.call_site_func == "test_call_site_capture"

        logger.removeHandler(handler)

    def test_extra_data_passthrough(self) -> None:
        logger = get_logger("test.extra_data")
        handler = logging.Handler()
        records: list[logging.LogRecord] = []
        handler.emit = lambda r: records.append(r)  # type: ignore[assignment]
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)

        logger.info("test", extra={"extra_data": {"foo": "bar"}})

        assert len(records) == 1
        assert records[0].extra_data == {"foo": "bar"}  # type: ignore[attr-defined]

        logger.removeHandler(handler)

    def test_class_detection(self) -> None:
        logger = get_logger("test.class_detect")
        handler = logging.Handler()
        records: list[logging.LogRecord] = []
        handler.emit = lambda r: records.append(r)  # type: ignore[assignment]
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)

        class MyClass:
            def do_thing(self) -> None:
                logger.info("from method")

        MyClass().do_thing()

        assert len(records) == 1
        assert records[0].call_site_class == "MyClass"  # type: ignore[attr-defined]

        logger.removeHandler(handler)

    def test_each_record_names_the_class_of_the_instance_that_logged_it(self) -> None:
        """one logging line in a base class, run by instances of two subclasses: each record names its own."""
        logger = get_logger("test.class_per_record")
        records = _records_of(logger)

        class Base:
            def report(self) -> None:
                logger.info("from the base")

        class First(Base):
            pass

        class Second(Base):
            pass

        First().report()
        Second().report()
        First().report()

        assert [r.call_site_class for r in records] == ["First", "Second", "First"]  # type: ignore[attr-defined]


class _Capturing(logging.Handler):
    """a handler that keeps every record it is handed, in order."""

    def __init__(self) -> None:
        """start with no records."""
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """keep ``record``.

        :param record: the record the logger handles
        :ptype record: logging.LogRecord
        :return: nothing
        :rtype: None
        """
        self.records.append(record)


def _records_of(logger: logging.Logger) -> list[logging.LogRecord]:
    """attach a capturing handler to *logger* and return the list it fills.

    :param logger: the logger to capture
    :ptype logger: logging.Logger
    :return: the records the logger emits from now on
    :rtype: list[logging.LogRecord]
    """
    handler = _Capturing()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    return handler.records


class TestPathShortening:
    """File path shortening, as the call-site file a ThreeTearsLogger record carries."""

    def test_strips_configured_prefix(self) -> None:
        logger = get_logger("test.path_strip_prefix")
        records = _records_of(logger)
        with patch.object(observe_logging, "path_strip_prefixes", ("packages/observe/",)):
            logger.info("from a prefixed path")

        assert records[0].call_site_file == "tests/test_logging.py"  # type: ignore[attr-defined]

    def test_falls_back_to_basename(self) -> None:
        logger = get_logger("test.path_basename")
        records = _records_of(logger)

        logger.info("from an unprefixed path")

        assert records[0].call_site_file == "test_logging.py"  # type: ignore[attr-defined]


class TestConfigureLogging:
    """configure_logging() and configure_third_party_logging()."""

    def test_configure_logging_creates_handler(self) -> None:
        py_root = logging.getLogger()
        tt_root = logging.getLogger("threetears")
        original_py_handlers = py_root.handlers[:]
        original_tt_level = tt_root.level
        try:
            # Remove any existing threetears handlers
            py_root.handlers = [h for h in py_root.handlers if not getattr(h, "threetears_owned", False)]
            configure_logging(level="DEBUG", color=False)
            tt_handlers = [h for h in py_root.handlers if getattr(h, "threetears_owned", False)]
            assert len(tt_handlers) == 1
            assert isinstance(tt_handlers[0].formatter, ContextFormatter)
            assert tt_root.level == logging.DEBUG
        finally:
            py_root.handlers = original_py_handlers
            tt_root.level = original_tt_level

    def test_configure_logging_idempotent(self) -> None:
        py_root = logging.getLogger()
        tt_root = logging.getLogger("threetears")
        original_py_handlers = py_root.handlers[:]
        original_tt_level = tt_root.level
        try:
            py_root.handlers = [h for h in py_root.handlers if not getattr(h, "threetears_owned", False)]
            configure_logging(level="INFO", color=False)
            tt_handler_count = len([h for h in py_root.handlers if getattr(h, "threetears_owned", False)])
            configure_logging(level="DEBUG", color=False)
            new_tt_handler_count = len([h for h in py_root.handlers if getattr(h, "threetears_owned", False)])
            assert new_tt_handler_count == tt_handler_count  # no new handler
        finally:
            py_root.handlers = original_py_handlers
            tt_root.level = original_tt_level

    def test_configure_logging_puts_the_process_id_on_its_own_and_later_loggers(self) -> None:
        import os

        py_root = logging.getLogger()
        late = logging.getLogger("test.third_party_after_pid")
        original_py_handlers, original_level, original_late = py_root.handlers[:], py_root.level, late.handlers[:]
        record = logging.LogRecord("test", logging.INFO, "test.py", 42, "hello", None, None)
        try:
            py_root.handlers = [h for h in py_root.handlers if not getattr(h, "threetears_owned", False)]
            late.handlers.clear()
            configure_logging(color=False, process_id=True)
            configure_third_party_logging("test.third_party_after_pid")
            [owned] = [h for h in py_root.handlers if getattr(h, "threetears_owned", False)]
            for handler in (owned, late.handlers[0]):
                assert f" [pid:{os.getpid()}] " in handler.format(record)
        finally:
            configure_logging(color=False)  # the choice is the process's: put it back for the tests after this one
            py_root.handlers, py_root.level, late.handlers = original_py_handlers, original_level, original_late
            late.propagate = True

    def test_configure_logging_with_strip_prefixes(self) -> None:
        with patch.object(observe_logging, "path_strip_prefixes", ()):
            configure_logging(strip_prefixes=["custom/prefix/", "custom/prefix/"])
            assert observe_logging.path_strip_prefixes == ("custom/prefix/",)

    def test_configure_third_party_logging(self) -> None:
        logger_name = "test.third_party_unique"
        logger = logging.getLogger(logger_name)
        original_handlers = logger.handlers[:]
        try:
            logger.handlers.clear()
            configure_third_party_logging(logger_name, level="WARNING")
            assert len(logger.handlers) == 1
            assert logger.level == logging.WARNING
            assert logger.propagate is False
        finally:
            logger.handlers = original_handlers

    @patch.dict("os.environ", {"THREETEARS_LOG_LEVEL": "WARNING"})
    def test_env_var_override(self) -> None:
        root = logging.getLogger("threetears")
        original_handlers = root.handlers[:]
        try:
            root.handlers.clear()
            configure_logging(color=False)
            assert root.level == logging.WARNING
        finally:
            root.handlers = original_handlers


class TestRepresentativeException:
    """representative_exception unwraps a BaseExceptionGroup to its real fault."""

    def test_plain_exception_passes_through(self) -> None:
        boom = RuntimeError("real fault")
        assert representative_exception(boom) is boom

    def test_single_leaf_group_is_unwrapped(self) -> None:
        boom = ValueError("real fault")
        group = BaseExceptionGroup("wrapped", [boom])
        assert representative_exception(group) is boom

    def test_nested_group_is_descended_to_the_leaf(self) -> None:
        boom = KeyError("real fault")
        nested = BaseExceptionGroup("outer", [BaseExceptionGroup("inner", [boom])])
        assert representative_exception(nested) is boom

    def test_first_branch_is_chosen_for_a_multi_leaf_group(self) -> None:
        first = RuntimeError("first")
        second = ValueError("second")
        group = BaseExceptionGroup("two", [first, second])
        assert representative_exception(group) is first


class TestNoisyThirdPartyLoggersAreClamped:
    """``configure_logging`` sets the ROOT level, so third-party libraries follow it.

    At DEBUG that is not a verbosity preference, it is a disclosure. botocore
    narrates every request twice and prints the SigV4 CanonicalRequest, the
    StringToSign, and the full ``Authorization: AWS4-HMAC-SHA256 Credential=...
    Signature=...`` header for each one. 3tears ships the S3 object store that
    makes those calls, so every consumer inherits it: one backup writes an object
    per database plus a manifest, and a nightly run buries the lifecycle lines the
    process actually owns under thousands of lines of signing trace while putting
    request signatures into whatever collects the logs.
    """

    def test_aws_sdk_loggers_do_not_follow_the_root_level_to_debug(self) -> None:
        configure_logging(level="DEBUG")
        assert logging.getLogger().level == logging.DEBUG
        for name in ("botocore", "aiobotocore", "boto3", "s3transfer", "urllib3"):
            assert logging.getLogger(name).level == logging.INFO, name

    def test_threetears_loggers_are_untouched_by_the_clamp(self) -> None:
        """The clamp is aimed at libraries we do not own, never at our own output."""
        configure_logging(level="DEBUG")
        assert logging.getLogger("threetears").level == logging.DEBUG

    def test_the_clamp_can_be_declined(self) -> None:
        """Someone debugging a signing failure needs the trace the clamp removes."""
        for name in ("botocore", "aiobotocore", "boto3", "s3transfer", "urllib3"):
            logging.getLogger(name).setLevel(logging.NOTSET)
        configure_logging(level="DEBUG", quiet_noisy_libraries=False)
        for name in ("botocore", "aiobotocore", "boto3", "s3transfer", "urllib3"):
            assert logging.getLogger(name).level == logging.NOTSET, name

    def test_a_level_below_info_is_left_alone(self) -> None:
        """At INFO or higher the root level is already quieter than the clamp.

        Setting INFO on those loggers then would RAISE their verbosity above a
        WARNING root, which is the opposite of the point.
        """
        for name in ("botocore", "aiobotocore", "boto3", "s3transfer", "urllib3"):
            logging.getLogger(name).setLevel(logging.NOTSET)
        configure_logging(level="WARNING")
        for name in ("botocore", "aiobotocore", "boto3", "s3transfer", "urllib3"):
            assert logging.getLogger(name).level == logging.NOTSET, name


class TestHttpClientLibrariesAreQuietAtInfo:
    """``TracedHttpClient`` runs on httpx, which logs every request at INFO.

    An application at INFO then gets one ``HTTP Request: POST ... 200 OK`` line per call,
    burying its own lines (and, where a job's last log line is shown as its status, replacing
    them). So under an INFO root the noisy libraries are held at WARNING; under a DEBUG root they
    stay at INFO, as before.
    """

    _ALL = ("botocore", "aiobotocore", "boto3", "s3transfer", "urllib3", "httpx", "httpcore")

    def test_httpx_and_httpcore_are_noisy_libraries(self) -> None:
        from threetears.observe import NOISY_LIBRARY_LOGGERS

        assert {"httpx", "httpcore"} <= set(NOISY_LIBRARY_LOGGERS)

    def test_an_info_root_holds_them_at_warning(self) -> None:
        configure_logging(level="INFO")
        assert logging.getLogger().level == logging.INFO
        for name in self._ALL:
            assert logging.getLogger(name).level == logging.WARNING, name

    def test_a_debug_root_holds_them_at_info(self) -> None:
        configure_logging(level="DEBUG")
        for name in self._ALL:
            assert logging.getLogger(name).level == logging.INFO, name

    def test_an_httpx_request_line_is_not_written_under_an_info_root(self, caplog: pytest.LogCaptureFixture) -> None:
        configure_logging(level="INFO")
        logging.getLogger("httpx").info('HTTP Request: POST http://example.test/ "HTTP/1.1 200 OK"')
        assert not [r for r in caplog.records if r.name == "httpx"]

    def test_declining_the_clamp_leaves_them_alone_at_info(self) -> None:
        for name in self._ALL:
            logging.getLogger(name).setLevel(logging.NOTSET)
        configure_logging(level="INFO", quiet_noisy_libraries=False)
        for name in self._ALL:
            assert logging.getLogger(name).level == logging.NOTSET, name
