"""the names access is matched on."""

from __future__ import annotations

from uuid import UUID

from threetears.core.namespaces import namespace_contains
from threetears.messaging import stored_name

_SPACE = UUID("01930000-0000-7000-8000-000000000001")
_INBOX = UUID("01930000-0000-7000-8000-000000000002")


def test_an_inbox_is_beneath_its_space_and_no_other() -> None:
    """a grant on a space and everything beneath it reaches its inboxes, by name."""
    assert namespace_contains(stored_name(_SPACE), stored_name(_SPACE, _INBOX))
    assert not namespace_contains(stored_name(_INBOX), stored_name(_SPACE, _INBOX))
    assert stored_name(_SPACE, _INBOX) == f"messages.{_SPACE.hex}.{_INBOX.hex}"
