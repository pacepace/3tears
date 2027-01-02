"""
the ``conversation_requests`` migration package.

its own package, separate from ``conversations``, because it is placed by the
consumer: an app registers it in its agent schema, a hub in its platform
schema, which has no ``conversations`` table. so it declares no ``depends_on``
and its tables carry ``conversation_id`` as a plain column, not a foreign key.

version history:

- v001 -- create ``conversation_requests``, ``conversation_request_answers``
  and ``conversation_request_deliveries``, each keyed on ``customer_id`` first,
  plus the open-requests, due-requests and claimed-deliveries indexes. every
  statement is ``IF NOT EXISTS`` and search-path-relative, so a replay is a
  no-op and a multi-schema host never crosses schemas.
- v002 -- a request's life after it settles: ``revision`` (bumped by a
  reopen; an answer names the revision it answers, so the one-answer-per-answerer
  key holds per revision), ``closers`` (who besides the asker and the addressees
  may close it) and the close stamp ``closed_by`` / ``date_closed`` /
  ``close_note``; on answers, ``revision`` and ``details`` (the app's own part
  of an answer). additive and defaulted, so every v001 row reads as revision 0,
  never closed, with no answer details.
- v003 -- the indexes the store's listings read through: a tenant's requests by
  status (``addressed_to``), the deliveries no sender has taken yet, oldest first
  (``pending_deliveries``), and one recipient's sent rows (``unread_deliveries``).
- v004 -- ``dedupe_key`` on requests (nullable, so every earlier row has none)
  and the partial unique index ``uq_conv_requests_pending_dedupe`` on
  ``(customer_id, dedupe_key)`` over pending rows with a key: no two requests
  with one key are pending in a tenant at once, however close the two inserts.
  a request that settles, expires or is withdrawn leaves the index and frees
  the key. additive: a column and an index, both ``IF NOT EXISTS``.
- v005 -- a closed request frees its key too. a close leaves the request
  ``pending`` (it never expires, and nobody answers it), so v004's index kept
  its key held for good. ``uq_conv_requests_unclosed_dedupe`` is v004's index
  with ``closed_by IS NULL`` added to its predicate; it is built first and
  v004's dropped after, so one pending request per key is refused at every
  moment of the run. its rows are a subset of v004's, so building it can find
  no duplicate v004 let in. both statements are guarded (``IF NOT EXISTS``,
  ``IF EXISTS``), so a second runner, or a rerun, changes nothing.
- v006 -- deliveries handed over in order and confirmed. ``conversation_id`` is the
  request's, copied beside its deliveries so one recipient's waiting rows are read and
  held in order without reading each request; rows already there are left without one.
  ``handover`` counts a
  row's claims for a receiver that confirms and ``confirm_by`` is when such a claim
  lapses. ``idx_conv_request_deliveries_waiting`` holds waiting rows alone, by recipient
  in recorded order. additive: an older pod's rows read as hand-over 0 with no
  conversation, so they are delivered, each on its own.
- v007 -- inboxes several agents work. on deliveries, ``taken_by`` is the agent that has an inbox's message,
  ``recipient_customer_id`` the recipient's tenant and ``needs_answer`` whether an answer is expected, so questions and
  plain messages are counted apart; on requests, ``asker_inbox`` is the inbox the asker spoke as.
  ``idx_conv_request_deliveries_taken`` holds what an inbox's agents have and have not read,
  ``idx_conv_request_deliveries_takers`` who last took each of its conversations. additive and nullable: a row
  written before it, or by an older pod, was taken by nobody, its recipient is in the request's tenant, and it is
  taken to need an answer. an app
  with no inboxes never puts a row in either index. ``attempts`` counts a row's hand-overs, a repeat to the same
  receiver included. ``look_at`` is when a silent row is looked at next and ``told`` what its asker was last told of it;
  ``idx_conv_request_deliveries_silent`` holds the rows to look at, none for a broker that looks at none.
  ``idx_conv_requests_asked`` holds what each asker still waits for. ``date_words_gone`` is when a settled request's
  words were taken away, and ``idx_conv_requests_words`` holds the settled ones that still have them.
- v008 -- ``idx_conv_requests_in_conversation``: one conversation's requests in the order they were recorded.

Forward-only: 3tears migrations do not declare downgrades.
"""

from __future__ import annotations

from typing import Final

from threetears.core.data.migrations import MigrationRunner, MigrationScope, PackageMigrations
from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = [
    "register_requests",
]

log = get_logger(__name__)

#: the migration package's name.
_REQUESTS_PACKAGE_NAME = "conversation_requests"

_CREATE_REQUESTS_SQL = """
CREATE TABLE IF NOT EXISTS conversation_requests (
    customer_id UUID NOT NULL,
    request_id UUID NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    conversation_id UUID,
    interrupt_id TEXT,
    asker TEXT NOT NULL,
    to_addresses JSONB NOT NULL,
    recipients JSONB NOT NULL,
    policy TEXT NOT NULL,
    policy_args JSONB NOT NULL,
    allow_agent_approvers BOOLEAN NOT NULL,
    never_skippable BOOLEAN NOT NULL,
    answer_shape JSONB NOT NULL,
    payload JSONB NOT NULL,
    details JSONB,
    held BOOLEAN NOT NULL,
    made_against JSONB,
    outcome JSONB,
    auto_approved BOOLEAN NOT NULL,
    yolo_by TEXT,
    expires_at TIMESTAMPTZ,
    on_timeout TEXT NOT NULL,
    settled_by TEXT,
    date_settled TIMESTAMPTZ,
    date_created TIMESTAMPTZ NOT NULL,
    date_updated TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (customer_id, request_id)
)
"""

_CREATE_REQUESTS_OPEN_IDX_SQL = (
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.open_requests\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_requests_open\n"
    "-- reason: the only index serving CollectionRequestStore.open_requests's read by "
    "(customer_id, conversation_id, status)\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_requests_open ON conversation_requests (customer_id, conversation_id, status)"
)

_CREATE_REQUESTS_DUE_IDX_SQL = (
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.due\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_requests_due\n"
    "-- reason: the only index serving CollectionRequestStore.due's read by (status) ordered by expires_at\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_requests_due ON conversation_requests (status, expires_at)"
)

_CREATE_ANSWERS_SQL = """
CREATE TABLE IF NOT EXISTS conversation_request_answers (
    customer_id UUID NOT NULL,
    request_id UUID NOT NULL,
    answer_id UUID NOT NULL,
    answerer TEXT NOT NULL,
    fills TEXT NOT NULL,
    proved_by TEXT NOT NULL,
    decisions JSONB,
    value JSONB,
    text TEXT,
    date_created TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (customer_id, request_id, answer_id)
)
"""

_CREATE_DELIVERIES_SQL = """
CREATE TABLE IF NOT EXISTS conversation_request_deliveries (
    customer_id UUID NOT NULL,
    request_id UUID NOT NULL,
    recipient TEXT NOT NULL,
    status TEXT NOT NULL,
    claimed_by TEXT,
    channel TEXT,
    date_claimed TIMESTAMPTZ,
    date_sent TIMESTAMPTZ,
    date_read TIMESTAMPTZ,
    failure TEXT,
    date_created TIMESTAMPTZ NOT NULL,
    date_updated TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (customer_id, request_id, recipient)
)
"""

_CREATE_DELIVERIES_CLAIMED_IDX_SQL = (
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.claims_of\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_request_deliveries_claimed\n"
    "-- reason: the only index serving CollectionRequestStore.claims_of's read by (status, claimed_by)\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_claimed "
    "ON conversation_request_deliveries (status, claimed_by)"
)


_ADD_LIFE_SQL: tuple[str, ...] = (
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS closers JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS closed_by TEXT",
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS date_closed TIMESTAMPTZ",
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS close_note TEXT",
    "ALTER TABLE conversation_request_answers ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE conversation_request_answers ADD COLUMN IF NOT EXISTS details JSONB",
)


async def _add_request_life(store: DataStore) -> None:
    """
    add the revision, closers and close-stamp columns (v002).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v002: adding revision, closers and the close stamp")
    for sql in _ADD_LIFE_SQL:
        await store.execute(sql)
    log.info("conversation_requests v002: complete")


_ADD_LISTING_INDEXES_SQL: tuple[str, ...] = (
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.addressed_to; packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.open_requests\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_requests_addressed\n"
    "-- reason: the only index serving CollectionRequestStore.addressed_to and CollectionRequestStore.open_requests's "
    "read by (customer_id, status) ordered by date_created\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_requests_addressed "
    "ON conversation_requests (customer_id, status, date_created, request_id)",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.pending_deliveries\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_request_deliveries_pending\n"
    "-- reason: the only index serving CollectionRequestStore.pending_deliveries's read by (status) ordered by "
    "date_updated, across every recipient\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_pending "
    "ON conversation_request_deliveries (status, date_updated)",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.unread_deliveries; packages/messaging/src/threetears/messaging/service/reading.py::Reading._page\n"
    "-- plan_test: tests/integration/test_index_plans_generated.py::test_idx_conv_request_deliveries_unread\n"
    "-- reason: the only index serving CollectionRequestStore.unread_deliveries's read of one recipient's sent rows "
    "ordered by date_sent\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_unread "
    "ON conversation_request_deliveries (customer_id, recipient, status, date_sent)",
)


async def _add_listing_indexes(store: DataStore) -> None:
    """
    add the indexes the store's listings read through (v003).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v003: adding the listing indexes")
    for sql in _ADD_LISTING_INDEXES_SQL:
        await store.execute(sql)
    log.info("conversation_requests v003: complete")


_ADD_PENDING_DEDUPE_SQL: tuple[str, ...] = (
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS dedupe_key TEXT",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.pending_with_key\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_within.py::test_uq_conv_requests_pending_dedupe\n"
    "-- reason: one request per dedupe key is pending in a tenant at once: the database refuses the second, "
    "however close the two inserts, and the pending one is read back through it to be named\n"
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_requests_pending_dedupe "
    "ON conversation_requests (customer_id, dedupe_key) "
    "WHERE status = 'pending' AND dedupe_key IS NOT NULL",
)


async def _add_pending_dedupe(store: DataStore) -> None:
    """
    add ``dedupe_key`` and the index that keeps one pending request per key (v004).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v004: adding dedupe_key and its pending-unique index")
    for sql in _ADD_PENDING_DEDUPE_SQL:
        await store.execute(sql)
    log.info("conversation_requests v004: complete")


_UNCLOSED_DEDUPE_SQL: tuple[str, ...] = (
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.pending_with_key\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_within.py::test_uq_conv_requests_unclosed_dedupe\n"
    "-- reason: one request per dedupe key is pending and unclosed in a tenant at once: the database refuses the "
    "second, however close the two writes, and the one holding the key is read back through it to be named\n"
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_requests_unclosed_dedupe "
    "ON conversation_requests (customer_id, dedupe_key) "
    "WHERE status = 'pending' AND dedupe_key IS NOT NULL AND closed_by IS NULL",
    "DROP INDEX IF EXISTS uq_conv_requests_pending_dedupe",
)


async def _free_the_key_on_close(store: DataStore) -> None:
    """
    build the pending-key index without closed requests, then drop v004's (v005).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v005: a closed request frees its dedupe key")
    for sql in _UNCLOSED_DEDUPE_SQL:
        await store.execute(sql)
    log.info("conversation_requests v005: complete")


_HAND_OVER_IN_ORDER_SQL: tuple[str, ...] = (
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS conversation_id UUID",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS handover INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS confirm_by TIMESTAMPTZ",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.ready_deliveries\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_ready_deliveries.py::test_idx_conv_request_deliveries_waiting\n"
    "-- reason: one recipient's waiting rows in recorded order, read each time its stream looks, without the rows "
    "that already went\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_waiting "
    "ON conversation_request_deliveries (recipient, date_created, customer_id, request_id) "
    "WHERE status IN ('pending', 'claimed')",
)


async def _hand_over_in_order(store: DataStore) -> None:
    """
    add what an ordered, confirmed hand-over needs to the deliveries (v006).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v006: deliveries are handed over in order and confirmed")
    for sql in _HAND_OVER_IN_ORDER_SQL:
        await store.execute(sql)
    log.info("conversation_requests v006: complete")


_SHARE_INBOXES_SQL: tuple[str, ...] = (
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS asker_inbox TEXT",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS taken_by TEXT",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS recipient_customer_id UUID",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS needs_answer BOOLEAN",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS attempts INTEGER",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS look_at TIMESTAMPTZ",
    "ALTER TABLE conversation_request_deliveries ADD COLUMN IF NOT EXISTS told TEXT",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.silent_deliveries\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_inboxes.py::test_idx_conv_request_deliveries_silent\n"
    "-- reason: the few rows that were silent too long, earliest first, looked for every minute without reading the rest\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_silent "
    "ON conversation_request_deliveries (look_at ASC, customer_id, request_id, recipient) WHERE look_at IS NOT NULL",
    "ALTER TABLE conversation_requests ADD COLUMN IF NOT EXISTS date_words_gone TIMESTAMPTZ",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore._with_words\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_words.py::test_idx_conv_requests_words\n"
    "-- reason: the requests whose words are still there, the longest settled first, looked for every minute without "
    "reading those whose words went\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_requests_words "
    "ON conversation_requests (date_settled ASC, customer_id, request_id) "
    "WHERE date_settled IS NOT NULL AND date_words_gone IS NULL",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.asked_by\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_inboxes.py::test_idx_conv_requests_asked\n"
    "-- reason: what one agent still waits for, read at each of its turns, without the tenant's other open requests\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_requests_asked "
    "ON conversation_requests (customer_id, asker, date_created, request_id) WHERE status = 'pending'",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.taken_deliveries; packages/messaging/src/threetears/messaging/service/reading.py::Reading._page\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_inboxes.py::test_idx_conv_request_deliveries_taken\n"
    "-- reason: what an inbox's agents have and have not read, read each time one of them looks, without the inbox's "
    "waiting rows or its history\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_taken "
    "ON conversation_request_deliveries (recipient, date_created, customer_id, request_id) "
    "WHERE taken_by IS NOT NULL AND status IN ('claimed', 'sent')",
    "-- purpose: packages/conversations/src/threetears/conversations/requests/collections.py::CollectionRequestStore.takers\n"
    "-- plan_test: packages/conversations/tests/integration/test_requests_inboxes.py::test_idx_conv_request_deliveries_takers\n"
    "-- reason: the agent that last took each of an inbox's conversations, so the next message goes to it, without "
    "reading the inbox's other conversations\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_request_deliveries_takers "
    "ON conversation_request_deliveries (recipient, conversation_id, date_sent) "
    "WHERE taken_by IS NOT NULL AND date_sent IS NOT NULL",
)


async def _share_inboxes(store: DataStore) -> None:
    """
    add what an inbox several agents work needs to the requests and deliveries (v007).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v007: an inbox's messages are each taken by one of its agents")
    for sql in _SHARE_INBOXES_SQL:
        await store.execute(sql)
    log.info("conversation_requests v007: complete")


_READ_A_CONVERSATION_SQL: Final[str] = (
    "-- purpose: packages/messaging/src/threetears/messaging/service/overview.py::Overview.messages\n"
    "-- plan_test: packages/messaging/tests/integration/test_service_reads_by_index.py::test_a_conversation_is_read_in_order\n"
    "-- reason: one conversation's messages in the order they were sent, a page at a time, without sorting them all\n"
    "CREATE INDEX IF NOT EXISTS idx_conv_requests_in_conversation "
    "ON conversation_requests (customer_id, conversation_id, date_created, request_id)"
)


async def _read_a_conversation(store: DataStore) -> None:
    """
    add the index that reads a conversation in order (v008).

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v008: a conversation is read in order")
    await store.execute(_READ_A_CONVERSATION_SQL)
    log.info("conversation_requests v008: complete")


async def _create_conversation_request_tables(store: DataStore) -> None:
    """
    create the three request tables and their indexes.

    :param store: DataStore bound to the target schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    log.info("conversation_requests v001: creating the request, answer and delivery tables")
    await store.execute(_CREATE_REQUESTS_SQL)
    await store.execute(_CREATE_REQUESTS_OPEN_IDX_SQL)
    await store.execute(_CREATE_REQUESTS_DUE_IDX_SQL)
    await store.execute(_CREATE_ANSWERS_SQL)
    await store.execute(_CREATE_DELIVERIES_SQL)
    await store.execute(_CREATE_DELIVERIES_CLAIMED_IDX_SQL)
    log.info("conversation_requests v001: complete")


def register_requests(runner: MigrationRunner, *, scope: MigrationScope = MigrationScope.AGENT) -> PackageMigrations:
    """
    register the request tables' migrations with the runner, in the scope the consumer chooses.

    :param runner: the canonical migration runner
    :ptype runner: MigrationRunner
    :param scope: ``AGENT`` for an app's own schema (the default), ``PLATFORM`` for a hub's shared schema
    :ptype scope: MigrationScope
    :return: the populated package registration
    :rtype: PackageMigrations
    """
    pkg = PackageMigrations(name=_REQUESTS_PACKAGE_NAME, scope=scope)
    pkg.version(1)(_create_conversation_request_tables)
    pkg.version(2)(_add_request_life)
    pkg.version(3)(_add_listing_indexes)
    pkg.version(4)(_add_pending_dedupe)
    pkg.version(5)(_free_the_key_on_close)
    pkg.version(6)(_hand_over_in_order)
    pkg.version(7)(_share_inboxes)
    pkg.version(8)(_read_a_conversation)
    runner.register(pkg)
    return pkg
