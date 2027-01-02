"""messaging v002: what lists conversations, and since when a conversation counts the same words.

A column that may be empty and indexes, so a pod of the version before goes on working. Idempotent; forward-only.
"""

from __future__ import annotations

from typing import Final

from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = ["list_conversations"]

log = get_logger(__name__)

_LISTED: Final[str] = "packages/messaging/src/threetears/messaging/service/overview.py::Overview"
_PLANS: Final[str] = "packages/messaging/tests/integration/test_index_plans.py"

#: v002's statements, each safe to run twice (FROZEN)
_V002: Final[tuple[str, ...]] = (
    "ALTER TABLE message_conversations ADD COLUMN IF NOT EXISTS date_words TIMESTAMPTZ",
    f"-- purpose: {_LISTED}._all; {_LISTED}._open\n"
    f"-- plan_test: {_PLANS}::test_conversations_are_listed_by_an_index\n"
    "-- reason: a customer's conversations, the last to be written in first, a page at a time\n"
    "CREATE INDEX IF NOT EXISTS idx_message_conversations_last "
    "ON message_conversations (customer_id, date_last DESC, conversation_id DESC)",
    f"-- purpose: {_LISTED}._paused\n"
    f"-- plan_test: {_PLANS}::test_conversations_are_listed_by_an_index\n"
    "-- reason: the few that are paused, however many there are\n"
    "CREATE INDEX IF NOT EXISTS idx_message_conversations_paused "
    "ON message_conversations (customer_id, date_last DESC, conversation_id DESC) "
    "WHERE paused_by IS NOT NULL AND date_closed IS NULL",
    f"-- purpose: {_LISTED}._held\n"
    f"-- plan_test: {_PLANS}::test_conversations_are_listed_by_an_index\n"
    "-- reason: the few whose run is held, however many there are\n"
    "CREATE INDEX IF NOT EXISTS idx_message_conversations_held "
    "ON message_conversations (customer_id, date_last DESC, conversation_id DESC) "
    "WHERE messages > allowed AND date_closed IS NULL",
    f"-- purpose: {_LISTED}._held_with\n"
    f"-- plan_test: {_PLANS}::test_what_waits_for_another_s_run_is_read_by_an_index\n"
    "-- reason: the conversations counted in another's run, which wait when it is held\n"
    "CREATE INDEX IF NOT EXISTS idx_message_conversations_run "
    "ON message_conversations (customer_id, counts_in, conversation_id)",
    "-- purpose: packages/messaging/src/threetears/messaging/conversations.py::Conversations.forget_words\n"
    f"-- plan_test: {_PLANS}::test_old_digests_are_read_by_an_index\n"
    "-- reason: the conversations that count the same words, the longest first, looked for every minute\n"
    "CREATE INDEX IF NOT EXISTS idx_message_conversations_words "
    "ON message_conversations (date_words ASC, customer_id, conversation_id) WHERE date_words IS NOT NULL",
)


async def list_conversations(store: DataStore) -> None:
    """add the column and the indexes (v002).

    :param store: the store bound to the target schema by search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    for statement in _V002:
        await store.execute(statement)
    log.info("messaging v002: conversations can be listed")
