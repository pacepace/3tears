"""The 3tears family's shared Protocols and vocabulary, in one package that depends on nothing.

One module per domain:

- :mod:`threetears.interfaces.access` -- the identity and authorization vocabulary
  ``3tears-iam`` (who a caller is) and ``3tears-agent-acl`` (what they may do) both name.
- :mod:`threetears.interfaces.media` -- the media capability Protocols shared by media
  providers (``3tears-models``, ``3tears-object-store``) and consumers (``3tears-agent-tools``).
- :mod:`threetears.interfaces.confirmation` -- a gated tool's confirmation rule, which
  ``3tears-agent-tools`` declares on a tool and ``3tears-conversations`` reads.
- :mod:`threetears.interfaces.negotiation` -- request-settings negotiation: what a model takes, learned from what
  its provider publishes and refuses, applied to a request's settings or its whole body. The one implementation
  ``3tears-models`` (every chat model it builds) and ``3tears-evals`` (its completion client) share, here because
  both depend on this package and on no other in common (the owner's 2026-11-11 ruling that evals depends on this
  package alone, recorded where it was given effect, in ``packages/evals/pyproject.toml``'s dependency comment, and
  not in ``.prawduct/owner-rulings.md``), with the process's one store of
  learned facts.
- :mod:`threetears.interfaces.message_text` -- the text of a chat message's reply, its text blocks only, read
  by every package that parses or shows a model's answer.
- :mod:`threetears.interfaces.errors` -- an error that crosses a process boundary as itself. Its
  mixin, :class:`PicklesWhole`, is defined here: the search leaf's floor (D24,
  ``packages/search/tests/test_import_cost.py``) permits this ``__init__`` and the media tree, both of
  which mix it in (``MediaSizeLimitExceeded``, ``SearchFailure``), and not ``errors``.

The rule: Protocols, the value types and enums that cross them, and pure helpers over those
types. No implementations, no third-party imports, no dependencies. A package that speaks
the vocabulary or implements a Protocol never inherits another feature package's closure by
doing so. The workspace's ``tests/enforcement/`` enforces it: every module-top import here
must be the stdlib or ``threetears.interfaces`` itself.
"""

from __future__ import annotations

from typing import Any, cast

# Version derived from package metadata so the metadata is the single source of truth: a
# release that bumps pyproject cannot drift the runtime ``__version__``. ``importlib.metadata``
# is stdlib, so the dependency-free floor is untouched.
from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _version

try:
    __version__ = _version("3tears-interfaces")
except _PackageNotFoundError:  # pragma: no cover - dev fallback
    __version__ = "unknown"


def _rebuilt_error(kind: type[BaseException], args: tuple[Any, ...], state: dict[str, Any]) -> BaseException:
    """an error rebuilt from its type, ``args`` and attributes, never by its ``__init__``: the unpickling half of
    :class:`PicklesWhole`.

    :param kind: the error's type
    :ptype kind: type[BaseException]
    :param args: its ``args``, as it held them
    :ptype args: tuple[Any, ...]
    :param state: its attributes
    :ptype state: dict[str, Any]
    :return: the error
    :rtype: BaseException
    """
    error = kind.__new__(kind, *args)
    error.args = args
    error.__dict__.update(state)
    return error


class PicklesWhole:
    """mixed into an error whose ``__init__`` does not take its own ``args`` back (the docstring of
    :mod:`threetears.interfaces.errors`): it pickles as its type, ``args`` and attributes, rebuilt by
    :func:`_rebuilt_error`. Put it first among the bases."""

    __slots__ = ()

    def __reduce__(self) -> tuple[Any, ...]:
        """how the error pickles: :func:`_rebuilt_error` over its type, ``args`` and attributes.

        :return: the reduction
        :rtype: tuple
        """
        held = cast(BaseException, self)  # a mixin of errors only
        return _rebuilt_error, (type(held), held.args, dict(vars(held)))


__all__ = ["PicklesWhole", "__version__"]
