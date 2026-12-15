"""a described statement's parameter type OIDs come back as one array, read from asyncpg's own decode.

What these hold, with no database: asyncpg's own ``Protocol`` over a transport that keeps what it is sent, fed the
bytes a server answers a Parse and Describe with (ParseComplete, ParameterDescription, NoData), so the statement state
is asyncpg's real ``PreparedStatementState`` with the OIDs it decoded itself. A release that moves or retypes
``parameters_desc`` fails here.

- :attr:`DescribedStatement.parameter_type_ids` equals the OIDs of :attr:`~DescribedStatement.parameter_types`
  (asyncpg's ``_get_parameters``), in order, at asyncpg's 32,767-parameter ceiling too;
- a statement with no parameters gives an empty array;
- describing builds no ``asyncpg.types.Type``, and neither does reading the ids; ``parameter_types`` still builds
  them when read;
- a state not laid out as asyncpg 0.32.0 lays it out is refused, never guessed at.
"""

from __future__ import annotations

import asyncio
import struct
from array import array
from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import asyncpg
import asyncpg.types
import pytest
from asyncpg.protocol import protocol as asyncpg_protocol

from threetears.core.utils import DescribedStatement

#: asyncpg's ceiling on a statement's arguments (``protocol/prepared_stmt.pyx`` 130-132 in 0.32.0)
_MOST_PARAMETERS = 32767


def _message(kind: bytes, body: bytes = b"") -> bytes:
    """one backend message: its type byte, its length, its body.

    :param kind: the message type
    :ptype kind: bytes
    :param body: the message body
    :ptype body: bytes
    :return: the message as the server sends it
    :rtype: bytes
    """
    return kind + struct.pack("!i", len(body) + 4) + body


class _Transport(asyncio.Transport):
    """keeps what the protocol writes; never sends anything."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[bytes] = []

    def write(self, data: Any) -> None:
        self.sent.append(bytes(data))

    def writelines(self, list_of_data: Any) -> None:
        self.sent.extend(bytes(data) for data in list_of_data)

    def is_closing(self) -> bool:
        return False

    def pause_reading(self) -> None:
        return None

    def resume_reading(self) -> None:
        return None

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return default

    def close(self) -> None:
        return None

    def abort(self) -> None:
        return None


async def _described_state(oids: Sequence[int], query: str = "SELECT 1") -> Any:
    """asyncpg's own statement state for ``query``, described as having parameters of ``oids``.

    :param oids: the parameter OIDs the server's ParameterDescription carries
    :ptype oids: Sequence[int]
    :param query: the statement's text
    :ptype query: str
    :return: the ``PreparedStatementState`` asyncpg's ``Protocol.prepare`` returned
    :rtype: Any
    """
    loop = asyncio.get_running_loop()
    # the fields asyncpg's ``connect_utils._ConnectionParameters`` carries, which its protocol reads
    params = SimpleNamespace(
        user="u",
        password=None,
        database="d",
        ssl=None,
        sslmode=None,
        ssl_negotiation=None,
        server_settings=None,
        target_session_attrs=None,
        krbsrvname=None,
        gsslib=None,
    )
    connected = loop.create_future()
    protocol = asyncpg_protocol.Protocol(("h", 5432), connected, params, asyncpg.Record, loop)
    protocol.connection_made(_Transport())
    protocol.data_received(
        _message(b"R", struct.pack("!i", 0))
        + _message(b"S", b"server_version\x0016.4\x00")
        + _message(b"S", b"client_encoding\x00UTF8\x00")
        + _message(b"Z", b"I")
    )
    await connected
    prepared = asyncio.ensure_future(protocol.prepare("", query, 60.0, record_class=asyncpg.Record))
    await asyncio.sleep(0)
    description = struct.pack("!h", len(oids)) + struct.pack(f"!{len(oids)}I", *oids)
    protocol.data_received(_message(b"1") + _message(b"t", description) + _message(b"n"))
    return await prepared


def _described(state: Any) -> DescribedStatement:
    """``state`` as :func:`~threetears.core.utils.describe_statement` hands it back (never run here).

    :param state: asyncpg's statement state
    :ptype state: Any
    :return: the described statement
    :rtype: DescribedStatement
    """
    return DescribedStatement(object(), "SELECT 1", state)


@pytest.fixture
def types_built(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """counts every ``asyncpg.types.Type`` asyncpg builds (``_get_parameters`` looks the class up on the module).

    :param monkeypatch: pytest's
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: a one-item list holding the count
    :rtype: Iterator[list[int]]
    """
    built = [0]
    real = asyncpg.types.Type

    def counting(*args: Any) -> asyncpg.types.Type:
        built[0] += 1
        return real(*args)

    monkeypatch.setattr(asyncpg.types, "Type", counting)
    yield built


#: json, jsonb, text, timestamptz, int8, float8, bool, bytea (built-in codecs: arrays need the introspection a database answers)
_MIXED = (114, 3802, 25, 1184, 20, 701, 16, 17)


class TestTheIdsAreTheDescribesAnswer:
    """the array holds exactly the OIDs asyncpg decoded, in order."""

    async def test_the_ids_equal_get_parameters_oids(self) -> None:
        described = _described(await _described_state(_MIXED))
        ids = described.parameter_type_ids
        assert isinstance(ids, array)
        assert ids.typecode == "I"
        assert list(ids) == [kind.oid for kind in described.parameter_types] == list(_MIXED)

    async def test_the_ids_equal_get_parameters_oids_at_the_ceiling(self) -> None:
        oids = [_MIXED[at % len(_MIXED)] for at in range(_MOST_PARAMETERS)]
        described = _described(await _described_state(oids))
        assert list(described.parameter_type_ids) == [kind.oid for kind in described.parameter_types] == oids

    async def test_no_parameters_is_an_empty_array(self) -> None:
        assert _described(await _described_state(())).parameter_type_ids == array("I")

    async def test_each_read_is_a_new_array(self) -> None:
        described = _described(await _described_state(_MIXED))
        first = described.parameter_type_ids
        first[0] = 0
        assert list(described.parameter_type_ids) == list(_MIXED)


class TestNothingIsBuiltPerParameter:
    """describing and reading the ids build no ``asyncpg.types.Type``; only ``parameter_types`` does."""

    async def test_describing_and_reading_the_ids_build_no_type(self, types_built: list[int]) -> None:
        oids = [_MIXED[at % len(_MIXED)] for at in range(_MOST_PARAMETERS)]
        described = _described(await _described_state(oids))
        assert list(described.parameter_type_ids) == oids
        assert types_built[0] == 0

    async def test_parameter_types_still_builds_them_when_read(self, types_built: list[int]) -> None:
        described = _described(await _described_state(_MIXED))
        assert types_built[0] == 0
        assert [kind.oid for kind in described.parameter_types] == list(_MIXED)
        assert types_built[0] == len(_MIXED)


class TestAnotherLayoutIsRefused:
    """a state whose fields are not where asyncpg 0.32.0 puts them raises, naming the asyncpg version."""

    def test_an_object_that_is_not_a_statement_state_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match=f"asyncpg {asyncpg.__version__}"):
            _described(object()).parameter_type_ids  # noqa: B018 -- the read is what raises
