"""the one owner of every ``asyncpg`` private name ``threetears.core`` depends on.

:func:`~threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout` withholds the text
of an error from asyncpg's connection-parameter handling -- that text describes what the client
sent, and with a stray ``@`` or ``?`` in a password it quotes the password -- while every other
error keeps its own. asyncpg exposes no public boundary between parsing a DSN and its connect
options and the rest of a connect: both raise plain ``ValueError``. The boundary is the function
that does the parsing, so this module names it, and a release that renames or moves it fails
here, at import, by name -- not silently, by letting the parameter errors keep their text.

**Verified against asyncpg 0.31.0** (``asyncpg/connect_utils.py``) **and present in 0.30.0**, the
declared floor (``asyncpg>=0.30``). Moving to a new release: read ``connect_utils.py`` in it,
confirm the entry below still parses the DSN and its options and is still called from
``_parse_connect_arguments`` after the ``command_timeout`` and statement-cache checks, and run
``tests/unit/utils/test_asyncpg_internals.py`` on it.

The surface, and why each is used:

``asyncpg.connect_utils._parse_connect_dsn_and_args``
    :func:`raised_while_parsing_connect_parameters`. Turns a DSN and its connect arguments into
    addresses and parameters: the DSN's own parse (``urllib.parse``, ``int()`` of a port, the
    query string), the host list, ``sslmode`` and the other options. Every asyncpg error that can
    quote what was sent is raised inside it; ``ClientConfigurationError`` is raised nowhere else.

``asyncpg.Connection._get_statement``
    :class:`StatementHandover` and :func:`describe`. The one step every ``execute`` / ``fetch`` /
    ``fetchrow`` / ``fetchval`` with arguments takes before it runs (``_do_execute``, ``connection.py``
    2035-2113 in 0.32.0): Parse and Describe the statement (unnamed when the statement cache is off,
    ``connection.py`` 460-464), learn its types, and mark an unnamed one to be parsed again when it runs
    (506-515). :func:`describe` takes that step alone, so a caller learns the parameters' types from the
    database's own Describe; :class:`StatementHandover` hands the statement it learned to the connection's
    next ``_get_statement`` for the same text, so the statement then runs through the connection's own
    public method, every wrapper on it included, without being described twice. asyncpg's public
    ``Connection.prepare`` takes the same step but returns a ``PreparedStatement`` whose runs go past the
    connection's own methods (``prepared_stmt.py`` 254-272: straight to the protocol), and with the cache
    on it names a statement of its own that stays on the server until it is collected.

``PreparedStatementState._get_parameters``
    :func:`parameter_types`. The parameters' types from the Describe's ParameterDescription; asyncpg's own
    ``PreparedStatement.get_parameters`` returns exactly this (``prepared_stmt.py`` 61-77).

Verified against asyncpg 0.32.0, the locked version (``connection.py``, ``prepared_stmt.py``,
``protocol/protocol.pyx``); ``_get_statement``'s keywords are unchanged since 0.25.0 (``named``) and
``record_class`` since 0.22.0. ``tests/unit/utils/test_described_statement.py`` drives asyncpg's own
``Connection`` over a counting protocol and fails when a release changes the step (a run that describes
again counts a third round trip).
"""

from __future__ import annotations

from typing import Any

import asyncpg
import asyncpg.connect_utils
from asyncpg.types import Type

__all__ = ["StatementHandover", "describe", "parameter_types", "raised_while_parsing_connect_parameters"]

_PARAMETER_PARSER_CODE = asyncpg.connect_utils._parse_connect_dsn_and_args.__code__


def raised_while_parsing_connect_parameters(error: BaseException) -> bool:
    """whether ``error`` was raised inside asyncpg's DSN and connect-option parsing.

    read off the error's traceback: true when one of its frames is running the parser.

    :param error: what a connect raised, with its traceback
    :ptype error: BaseException
    :return: ``True`` when the parser is on the error's traceback
    :rtype: bool
    """
    result = False
    frame = error.__traceback__
    while frame is not None and not result:
        result = frame.tb_frame.f_code is _PARAMETER_PARSER_CODE
        frame = frame.tb_next
    return result


class StatementHandover(asyncpg.Connection):  # type: ignore[misc]
    """an asyncpg connection whose next statement for a given text can be one already described.

    :func:`describe` learns a statement's parameter types with the Parse and Describe asyncpg's own
    ``execute`` would send; :meth:`hand_statement` hands that statement to the next ``_get_statement`` for
    the same text, so the connection's own ``execute`` / ``fetch`` / ``fetchrow`` runs it without a second
    Parse and Describe, through every wrapper a subclass puts on those methods. The handover is taken by
    that one call, whatever it finds, and never outlives the run that set it (the caller clears it).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        #: the statement the next ``_get_statement`` for its text takes; None when none is handed
        self._handed_statement: Any = None

    def hand_statement(self, state: Any) -> None:
        """hand ``state`` to the next ``_get_statement`` for its text; ``None`` takes back what was handed.

        :param state: an unnamed statement :func:`describe` returned, or None
        :ptype state: Any
        :return: nothing
        :rtype: None
        """
        self._handed_statement = state

    async def _get_statement(self, query: str, timeout: float | None, **kwargs: Any) -> Any:
        """asyncpg's own, unless the statement for ``query`` was handed over: then that one, to be parsed again.

        Only an unnamed statement is handed (:func:`describe` decides), and only to a call made as
        ``_do_execute`` makes it (no name asked, the connection's own record class and codecs): a named
        one is the statement cache's, which asyncpg's own lookup finds. An unnamed statement is marked
        unprepared here, so the run sends its Parse again with the Bind and Execute (one round trip,
        ``protocol.pyx`` 180-181), whatever ran on the connection since it was described.

        :param query: the statement's text
        :ptype query: str
        :param timeout: asyncpg's timeout
        :ptype timeout: float | None
        :param kwargs: asyncpg's keywords
        :ptype kwargs: Any
        :return: the statement state
        :rtype: Any
        """
        handed, self._handed_statement = self._handed_statement, None
        if (
            handed is not None
            and handed.query == query
            and not handed.closed
            and not kwargs.get("named")
            and kwargs.get("record_class") is None
            and not kwargs.get("ignore_custom_codec")
        ):
            handed.mark_unprepared()
            state = handed
        else:
            state = await super()._get_statement(query, timeout, **kwargs)
        return state


async def describe(conn: Any, query: str, timeout: float | None) -> Any:
    """the statement asyncpg's own ``execute`` would prepare for ``query``: its Parse and Describe, nothing else.

    With the statement cache off it is the unnamed statement; with it on, the cache's (found there when
    held, else prepared and put there), exactly as ``execute`` would.

    :param conn: the connection, or a pool's proxy of one
    :ptype conn: Any
    :param query: the statement's text
    :ptype query: str
    :param timeout: asyncpg's timeout; None for the connection's ``command_timeout``
    :ptype timeout: float | None
    :return: the statement state
    :rtype: Any
    """
    return await conn._get_statement(query, timeout)


def parameter_types(state: Any) -> tuple[Type, ...]:
    """the parameter types the database's Describe reported for ``state``.

    :param state: a statement state :func:`describe` returned
    :ptype state: Any
    :return: one per parameter, in order
    :rtype: tuple[Type, ...]
    """
    found: tuple[Type, ...] = tuple(state._get_parameters())
    return found
