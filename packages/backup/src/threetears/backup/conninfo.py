"""libpq connection strings as the dump and restore tools read them: their pairs, and their password.

Both forms libpq takes are read: a URI (``postgresql://`` or ``postgres://``) and ``key=value`` pairs. The
dump and restore tools are handed a connection string on their command line, which any process on the host
can read (``ps``, ``/proc/<pid>/cmdline``), so :func:`without_password` takes the password out of one, and the
caller hands it to the tool as ``PGPASSWORD`` instead (:mod:`threetears.backup.process`), which only the
tool's own user can read.
"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit, urlunsplit

__all__ = ["URI_SCHEMES", "conninfo_pairs", "without_password"]

#: the schemes libpq reads a connection string as a URI under
URI_SCHEMES = ("postgresql://", "postgres://")


def conninfo_pairs(conninfo: str) -> dict[str, str]:
    """Parse ``key=value`` conninfo as libpq does: optional spaces around ``=``, single-quoted
    values, and backslash escapes for a quote or a backslash. A later key wins over an earlier one.

    :param conninfo: the key=value connection string
    :ptype conninfo: str
    :return: each keyword's value, up to the first part that is not key=value
    :rtype: dict[str, str]
    """
    pairs, _ = _parsed(conninfo)
    return pairs


def without_password(dsn: str) -> tuple[str, str | None]:
    """``dsn`` with its password taken out, and the password.

    A URI's password is taken from its user info (``user:password@``) and from a ``password`` query
    parameter, the query's winning where both are given, as libpq applies the query last; each is
    percent-decoded, never ``+``-decoded, as libpq decodes. Every other part of the URI is kept as
    written. A key=value string is written again without its ``password`` pair, every other pair
    single-quoted; one libpq cannot read whole is returned as given, since the tool refuses it before
    it connects.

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
    password = pairs.pop("password")
    return " ".join(f"{key}={_quoted(value)}" for key, value in pairs.items()), password


def _uri_without_password(uri: str) -> tuple[str, str | None]:
    """A URI's password taken out of its user info and its query (:func:`without_password`).

    :param uri: the URI
    :ptype uri: str
    :return: the URI without a password, and the password, or None
    :rtype: tuple[str, str | None]
    """
    parts = urlsplit(uri)
    password: str | None = None
    netloc = parts.netloc
    if "@" in netloc:
        # user info holds no unescaped "@", so the last one ends it; a host list may follow
        userinfo, hosts = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, written = userinfo.split(":", 1)
            password = unquote(written)
            netloc = f"{user}@{hosts}"
    kept: list[str] = []  # function-local: the query's parameters but the password, as written
    for parameter in parts.query.split("&") if parts.query else ():
        key, _, value = parameter.partition("=")
        if unquote(key) == "password":
            password = unquote(value)
        else:
            kept.append(parameter)
    if password is None:
        return uri, None
    return urlunsplit((parts.scheme, netloc, parts.path, "&".join(kept), parts.fragment)), password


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
    """The pairs of ``conninfo`` (:func:`conninfo_pairs`), and whether it was key=value to its end.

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
