"""the ``messaging`` migration package: the directory's tables.

Registered beside ``agent_acl``'s, in the schema that holds the access tables: one command writes both in one transaction.
Each table is keyed on ``customer_id`` first. Ids of namespaces, groups and people are plain columns, as no foreign key
may reach a host's own tables.

- v001: ``message_customers``, ``message_spaces``, ``message_names``, ``message_inboxes``, ``message_agents``,
  ``message_agent_keys``, ``message_person_keys``, ``message_claims``, ``message_conversations``,
  and the two indexes that find a person's space and their agents.
- v002: what a person's key is for, and which agents were added for sessions.
- v003: the indexes that list conversations, and since when one counts the same words.
"""

from __future__ import annotations

from threetears.core.data.migrations import MigrationRunner, MigrationScope, PackageMigrations
from threetears.messaging.migrations.v001_create_directory import create_directory_tables
from threetears.messaging.migrations.v002_key_purposes import add_key_purposes
from threetears.messaging.migrations.v003_list_conversations import list_conversations

__all__ = ["register_messaging"]


def register_messaging(
    runner: MigrationRunner, *, scope: MigrationScope = MigrationScope.PLATFORM
) -> PackageMigrations:
    """register the directory's tables with the runner, in the scope that holds ``agent_acl``'s.

    :param runner: the migration runner
    :ptype runner: MigrationRunner
    :param scope: the scope ``agent_acl`` was registered in
    :ptype scope: MigrationScope
    :return: the package's registration
    :rtype: PackageMigrations
    """
    package = PackageMigrations(name="messaging", scope=scope)
    package.version(1)(create_directory_tables)
    package.version(2)(add_key_purposes)
    package.version(3)(list_conversations)
    runner.register(package)
    return package
