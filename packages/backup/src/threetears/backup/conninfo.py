"""libpq connection strings as the dump and restore tools read them: their pairs, database and password.

Both forms libpq takes are read: a URI (``postgresql://`` or ``postgres://``) and ``key=value`` pairs. A URI is
split by libpq's own rules (``conninfo_uri_parse_options``), never by the general URL grammar of
:mod:`urllib.parse`: libpq ends the user info at the first ``@`` met before any ``/``, so a password may hold
``?``, ``#``, ``[`` or ``]`` unencoded, where :func:`urllib.parse.urlsplit` cuts it into a query or fragment or
raises on the bracket. The dump and restore tools are handed a connection string on their command line, which
any process on the host can read (``ps``, ``/proc/<pid>/cmdline``), so :func:`without_password` takes the
password out of one, and the caller hands it to the tool as ``PGPASSWORD`` instead
(:mod:`threetears.backup.process`), which only the tool's own user can read.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote

__all__ = ["URI_SCHEMES", "dsn_database", "without_password"]

#: the schemes libpq reads a connection string as a URI under
URI_SCHEMES = ("postgresql://", "postgres://")


def without_password(dsn: str) -> tuple[str, str | None]:
    """``dsn`` with its password taken out, and the password.

    A URI's password is taken from its user info (``user:password@``) and from a ``password`` query
    parameter, the query's winning where both are given, as libpq applies the query last; each is
    percent-decoded, never ``+``-decoded, as libpq decodes. Every other part of the URI is kept as
    written. A key=value string is written again without its ``password`` pair, every other pair
    single-quoted; one libpq cannot read whole is returned as given, since the tool refuses it before
    it connects.

    An empty password hands the tool nothing, so what it reads stays what it read before. libpq skips an
    empty user-info password (and then reads ``PGPASSWORD``): that string is returned as given. libpq takes
    an empty ``password`` pair or parameter, the one it applies last, as set: the string is written again
    with that empty password kept and every other password taken out, and None is returned for it.

    :param dsn: the connection string
    :ptype dsn: str
    :return: the connection string without a password, and the password, or None when it names none
    :rtype: tuple[str, str | None]
    """
    if dsn.startswith(URI_SCHEMES):
        return _uri_without_password(dsn)
    pairs, whole = _parsed(dsn)
    if not whole or "password" not in pairs:
        return dsn, None
    password = pairs["password"]
    if password:
        del pairs["password"]
    # an empty pair is kept, as set: a later key wins, so the pairs hold no earlier password
    return " ".join(f"{key}={_quoted(value)}" for key, value in pairs.items()), password or None


def dsn_database(dsn: str) -> str | None:
    """The database a libpq connection string names, or None when it names none.

    A URI's path names the database and its ``dbname`` query parameter overrides it (libpq applies the
    query after the path), each percent-decoded; a key=value string's ``dbname`` pair names it. The value
    is returned as written, never expanded as a connection string itself.

    :param dsn: the connection string
    :ptype dsn: str
    :return: the database name, or None
    :rtype: str | None
    """
    if not dsn.startswith(URI_SCHEMES):
        return _parsed(dsn)[0].get("dbname") or None
    uri = _split_uri(dsn)
    database = unquote(uri.path[1:]) if uri.path.startswith("/") else ""
    for parameter in uri.parameters:
        key, _, value = parameter.partition("=")
        if unquote(key) == "dbname":
            database = unquote(value)
    return database or None


@dataclass(frozen=True, slots=True)
class _Uri:
    """A libpq URI cut into its parts, each as written.

    :ivar scheme: the scheme and its ``://``
    :ivar userinfo: what stands before the ``@`` that ends the user info, or None when there is none
    :ivar hosts: the host list, ports and brackets as written
    :ivar path: ``/`` and the database as written, or empty
    :ivar parameters: the query's ``key=value`` parameters, as written
    """

    scheme: str
    userinfo: str | None
    hosts: str
    path: str
    parameters: tuple[str, ...]

    def written(self, userinfo: str | None, parameters: tuple[str, ...]) -> str:
        """The URI again, with ``userinfo`` and ``parameters`` in place of its own.

        :param userinfo: the user info, or None for none
        :ptype userinfo: str | None
        :param parameters: the query's parameters
        :ptype parameters: tuple[str, ...]
        :return: the URI
        :rtype: str
        """
        user = "" if userinfo is None else f"{userinfo}@"
        query = f"?{'&'.join(parameters)}" if parameters else ""
        return f"{self.scheme}{user}{self.hosts}{self.path}{query}"


def _split_uri(uri: str) -> _Uri:
    """``uri`` cut by libpq's rules (``conninfo_uri_parse_options``).

    The user info is what stands before the first ``@`` when no ``/`` comes before it. The host list runs
    to the first ``/`` or ``?`` outside a bracketed IPv6 address, a bracket opening one only as a host's
    first character, as libpq reads it; the path to the first ``?``; the query to the end, ``&``-separated.
    ``#`` is nothing special to libpq, so it stays in whatever part holds it.

    :param uri: a connection string that starts with one of :data:`URI_SCHEMES`
    :ptype uri: str
    :return: its parts
    :rtype: _Uri
    """
    scheme = next(prefix for prefix in URI_SCHEMES if uri.startswith(prefix))
    rest = uri[len(scheme) :]
    userinfo: str | None = None
    at, slash = rest.find("@"), rest.find("/")
    if at != -1 and (slash == -1 or at < slash):
        userinfo, rest = rest[:at], rest[at + 1 :]
    end, bracketed, host_starts = len(rest), False, True
    for index, char in enumerate(rest):
        if bracketed:
            bracketed = char != "]"
            continue
        if char == "[" and host_starts:
            bracketed = True
        elif char in "/?":
            end = index
            break
        host_starts = char == ","
    hosts, rest = rest[:end], rest[end:]
    path, _, query = rest.partition("?")
    parameters = tuple(parameter for parameter in query.split("&") if parameter) if query else ()
    return _Uri(scheme=scheme, userinfo=userinfo, hosts=hosts, path=path, parameters=parameters)


def _uri_without_password(dsn: str) -> tuple[str, str | None]:
    """A URI's password taken out of its user info and its query (:func:`without_password`).

    :param dsn: the URI
    :ptype dsn: str
    :return: the URI without a password, and the password, or None
    :rtype: tuple[str, str | None]
    """
    uri = _split_uri(dsn)
    password: str | None = None
    userinfo = uri.userinfo
    if userinfo is not None:
        user, colon, written = userinfo.partition(":")
        if colon and written:
            password = unquote(written)
            userinfo = user
    kept: list[str] = []  # function-local: the query's parameters but the password, as written
    asked: str | None = None  # the last password parameter libpq applies, decoded
    for parameter in uri.parameters:
        key, _, value = parameter.partition("=")
        if unquote(key) == "password":
            asked = unquote(value)
        else:
            kept.append(parameter)
    if asked is not None:
        password = asked
    if password is None:
        return dsn, None
    if not password:
        # libpq applies the empty parameter last, as set: it is kept, and the user info's password goes
        return uri.written(userinfo, (*kept, "password=")), None
    return uri.written(userinfo, tuple(kept)), password


def _quoted(value: str) -> str:
    """``value`` as a single-quoted conninfo value, its quotes and backslashes escaped.

    :param value: the value
    :ptype value: str
    :return: the quoted value
    :rtype: str
    """
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _parsed(conninfo: str) -> tuple[dict[str, str], bool]:
    """``key=value`` conninfo parsed as libpq parses it, and whether it was key=value to its end: optional
    spaces around ``=``, single-quoted values, and backslash escapes for a quote or a backslash. A later key
    wins over an earlier one; the pairs run up to the first part that is not key=value.

    :param conninfo: the key=value connection string
    :ptype conninfo: str
    :return: each keyword's value, and whether every part was read
    :rtype: tuple[dict[str, str], bool]
    """
    pairs: dict[str, str] = {}
    i, end = 0, len(conninfo)
    while i < end:
        while i < end and conninfo[i].isspace():
            i += 1
        if i >= end:
            break
        start = i
        while i < end and conninfo[i] != "=" and not conninfo[i].isspace():
            i += 1
        key = conninfo[start:i]
        while i < end and conninfo[i].isspace():
            i += 1
        if not key or i >= end or conninfo[i] != "=":
            # not key=value at all; libpq refuses it, and the dump tool will say so in its own words
            return pairs, False
        i += 1
        while i < end and conninfo[i].isspace():
            i += 1
        value: list[str] = []
        quoted = i < end and conninfo[i] == "'"
        if quoted:
            i += 1
        closed = not quoted
        while i < end:
            char = conninfo[i]
            if char == "\\" and i + 1 < end:
                value.append(conninfo[i + 1])
                i += 2
                continue
            if (quoted and char == "'") or (not quoted and char.isspace()):
                closed = True
                i += 1
                break
            value.append(char)
            i += 1
        pairs[key] = "".join(value)
        if not closed:
            # an unterminated quoted value: libpq refuses the string
            return pairs, False
    return pairs, True
