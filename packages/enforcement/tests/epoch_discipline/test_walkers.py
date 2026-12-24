"""The epoch-discipline gates, driven by synthesised modules and ledgers.

Each rule has a positive case (a module that violates it is a finding naming file, line and fix)
and a negative case (the sanctioned shape of the same code is not). The ratchet cases are the ways
a ledger could stop shrinking honestly: a site added beside a listed one, a line left behind after
its site was fixed, a waiver without a reason, a primitive that names nothing.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from threetears.core.backends.git.repos import RoutedGitStore
from threetears.core.backends.git.store import GitDurableStore
from threetears.core.backends.protocol import BulkDeletingStore
from threetears.core.backends.sql import SqlL3Backend
from threetears.enforcement.epoch_discipline import (
    RULE_EPOCH_BYPASS,
    RULE_L2_SWALLOW,
    RULE_TTL_SAFETY_NET,
    RULE_WHOLE_DROP,
    RULE_WHOLE_REREAD,
    RULES,
    EpochDisciplineConfig,
    allowlist_path_for,
    epoch_discipline_findings,
    epoch_violation_counts,
)

_MODULE = "src/pkg/mod.py"


def _config(
    tmp_path: Path,
    source: str,
    *,
    allowlists: dict[str, str] | None = None,
    waivers: str = "",
    primitives: dict[str, frozenset[str]] | None = None,
    module: str = _MODULE,
    migration_modules: tuple[str, ...] = (),
) -> EpochDisciplineConfig:
    """write one synthesised module and its ledgers under ``tmp_path``, and configure the gate over them.

    :param tmp_path: pytest temporary directory, used as the repo root
    :ptype tmp_path: Path
    :param source: the module's source
    :ptype source: str
    :param allowlists: rule onto allowlist body
    :ptype allowlists: dict[str, str] | None
    :param waivers: waiver file body
    :ptype waivers: str
    :param primitives: rule onto primitive entries
    :ptype primitives: dict[str, frozenset[str]] | None
    :param module: the module's repo-relative path
    :ptype module: str
    :param migration_modules: the globs of the modules the migration runner runs
    :ptype migration_modules: tuple[str, ...]
    :return: the config
    :rtype: EpochDisciplineConfig
    """
    written = tmp_path / module
    written.parent.mkdir(parents=True, exist_ok=True)
    written.write_text(source, encoding="utf-8")
    ledgers = tmp_path / "tests"
    ledgers.mkdir(exist_ok=True)
    for rule, body in (allowlists or {}).items():
        allowlist_path_for(ledgers, rule).write_text(body, encoding="utf-8")
    (ledgers / "_epoch_waivers.txt").write_text(waivers, encoding="utf-8")
    return EpochDisciplineConfig(
        repo_root=tmp_path,
        src_roots=(tmp_path / "src",),
        ledger_dir=ledgers,
        primitives=primitives or {},
        migration_modules=migration_modules,
    )


def _rule_findings(tmp_path: Path, rule: str, source: str) -> list[str]:
    """the findings of one rule over one module with empty ledgers.

    :param tmp_path: pytest temporary directory
    :ptype tmp_path: Path
    :param rule: the rule
    :ptype rule: str
    :param source: the module's source
    :ptype source: str
    :return: the findings
    :rtype: list[str]
    """
    return epoch_discipline_findings(_config(tmp_path, source), rule)


# ---- positive and negative fixtures, one pair or more per rule ----------------------------------

_VIOLATIONS: dict[str, list[str]] = {
    RULE_WHOLE_DROP: [
        "def gap(registry):\n    registry.drop_table('memories', reason='gap')\n",
        "class C:\n    def reset(self):\n        self._scan_cache.clear()\n",
        "async def wipe(conn):\n    await conn.execute('TRUNCATE memories')\n",
        "async def wipe(conn):\n    await conn.execute('DELETE FROM memories')\n",
        "def on_group(cache):\n    cache.invalidate_all()\n",
        "def first_sight(registrations):\n    for each in registrations:\n        each.on_table_dropped()\n",
    ],
    RULE_L2_SWALLOW: [
        "async def get(kv, log):\n    try:\n        return await kv.get('k')\n"
        "    except KvError as exc:\n        log.warning('l2 down', exc=exc)\n        return None\n",
        "async def get(bucket):\n    try:\n        await bucket.put('k', b'v')\n    except NatsClientError:\n        pass\n",
    ],
    RULE_TTL_SAFETY_NET: [
        "async def open_(client):\n    return await client.kv_bucket(name='rows', ttl=600)\n",
        "class MemoriesCollection:\n    l1_ttl = 300\n",
        "async def put(kv, key, value):\n    await kv.put(key=key, value=value, ttl=60)\n",
        "async def put(kv, key, value):\n    timed = {'ttl': 60}\n    await kv.update(key=key, value=value, **timed)\n",
    ],
    RULE_EPOCH_BYPASS: [
        "async def bump(pool, key):\n    await pool.execute('UPDATE agent_skills SET uses = uses + 1 WHERE id = $1', key)\n",
        "_SQL = 'INSERT INTO memories (id) VALUES ($1)'\n\nasync def add(conn, key):\n    await conn.execute(_SQL, key)\n",
        "class Coll:\n    async def remember(self, key, data):\n        await self._save_to_l2(key, data)\n",
        "async def load(backend, files):\n    await backend.load_files('rows', files)\n",
        "class WidgetCollection:\n    async def stash(self, key, value):\n        kv = await self._ensure_kv()\n"
        "        await kv.put(key=key, value=value)\n",
        "class WidgetCollection:\n    async def fill(self, key, value):\n        await self._kv.update(key=key, value=value, revision=0)\n",
        # a keyed write helper writes the table it is handed, as the SQL it sends would
        "async def bump(pool, key):\n    await update_keyed(pool, 'agent_skills', values={'uses': 1}, by={'id': key})\n",
        "_FIRES = 'wake_fires'\n\nasync def drop(pool, key):\n    await delete_keyed(pool, _FIRES, by={'id': key})\n",
        "async def sweep(conn, t):\n    await delete_before('leases', collection=None, key=['id'], column='at', before=t, page=5)\n",
        "async def land(conn):\n    await apply_stage(conn, 'results', 'staged', key=['id'])\n",
        # a private writer is judged at its callers: called from outside the write path, it is that caller's bypass
        "async def _fenced(pool, table, key):\n    await update_keyed(pool, table, values={'n': 1}, by={'id': key})\n\n"
        "async def bump(pool, key):\n    await _fenced(pool, 'wake_fires', key)\n",
        # ... through a chain of private writers, and from the write path's caller too when one caller is not it
        "async def _write(pool, table, key):\n    await update_keyed(pool, table, values={'n': 1}, by={'id': key})\n\n"
        "async def _fenced(pool, table, key):\n    await _write(pool, table, key)\n\n"
        "class WakeCollection:\n    async def save_to_store(self, key):\n        await _fenced(self.pool, 't', key)\n\n"
        "    async def touch(self, key):\n        await _fenced(self.pool, 't', key)\n",
        # a private writer its module never calls keeps its hit
        "async def _orphan(pool, key):\n    await update_keyed(pool, 'wake_fires', values={'n': 1}, by={'id': key})\n",
        # a store's raw prefix delete: on a receiver other than self, even inside the collection that defines it
        "async def purge(store, conn):\n    await store.delete_prefixes('t', [{'a': 1}], conn=conn)\n",
        "class WidgetCollection:\n    async def delete_prefixes(self, prefixes, *, conn):\n        return 0\n\n"
        "    async def purge(self, store, conn):\n        await store.delete_prefixes('t', [{'a': 1}], conn=conn)\n",
        # self.delete_prefixes in a class that does not define it, or in a class that is not a collection
        "class WidgetCollection:\n    async def purge(self, conn):\n        await self.delete_prefixes([{'a': 1}], conn=conn)\n",
        "class PrefixStore:\n    async def delete_prefixes(self, table, prefixes, *, conn):\n        return 0\n\n"
        "    async def purge(self, conn):\n        await self.delete_prefixes('t', [{'a': 1}], conn=conn)\n",
        # an L3 backend's bulk delete names its table and max_rows, whatever its receiver is called
        "async def purge(backend, keys):\n    await backend.delete_many('t', keys, max_rows=500)\n",
        "async def purge(store, keys, conn):\n    await store.delete_many('t', keys, max_rows=500, conn=conn)\n",
        "async def purge(store, keys):\n    await store.delete_many(keys, max_rows=500)\n",
        "async def purge(store, args):\n    await store.delete_many(*args)\n",
        # delete_many returning the rows it deleted is the same row write
        "async def purge(store, keys, conn):\n    await store.delete_many_returning('t', keys, max_rows=500, conn=conn)\n",
    ],
    RULE_WHOLE_REREAD: [
        "async def all_roles(pool):\n    return await pool.fetch('SELECT id, name FROM roles')\n",
        "class Snap:\n    async def _rebuild_scopes(self, scope):\n        return await self._read_scope(scope)\n",
        "async def warm_cache(pool, table):\n    return await pool.fetch(f'SELECT * FROM {table} WHERE scope = $1', 's')\n",
        "class Coll:\n    async def refill_l2(self):\n        async for page in self.l3_pages(500):\n            yield page\n",
    ],
}

_COMPLIANT: dict[str, list[str]] = {
    RULE_WHOLE_DROP: [
        "def fine(cache, key):\n    cache.pop(key)\n",
        "def local(names):\n    names.clear()\n",
        "async def wipe(conn, announce_change):\n    await conn.execute('TRUNCATE memories')\n"
        "    await announce_change('memories', whole_table=True)\n",
        "async def one(conn, key):\n    await conn.execute('DELETE FROM memories WHERE id = $1', key)\n"
        "    await announce_change('memories', [key])\n",
    ],
    RULE_L2_SWALLOW: [
        "async def get(kv):\n    try:\n        return await kv.get('k')\n"
        "    except KvError as exc:\n        degrade_l2(exc, table='t', op='get', what='reading L3')\n        return None\n",
        "async def get(kv):\n    try:\n        return await kv.get('k')\n    except KvError as exc:\n        raise Refused() from exc\n",
        "async def get(kv):\n    try:\n        return await kv.get('k')\n    except KvKeyNotFoundError:\n        return None\n",
        "async def call(client):\n    try:\n        return await client.request('s', b'')\n    except NatsClientError:\n        return None\n",
    ],
    RULE_TTL_SAFETY_NET: [
        "async def open_(client):\n    return await client.kv_bucket(name='rows')\n",
        "async def open_(client):\n    return await client.kv_bucket(name='rows', ttl=None)\n",
        "def mint(minter):\n    return minter.issue(ttl_seconds=60)\n",
    ],
    RULE_EPOCH_BYPASS: [
        "class Coll:\n    async def save_to_store(self, data):\n        await self.pool.execute('INSERT INTO t (id) VALUES ($1)', data['id'])\n",
        "async def touch(coll, key):\n    async with coll.bypassing_write() as write:\n"
        "        await coll.pool.execute('UPDATE t SET seen = now() WHERE id = $1', key)\n        write.touches(key)\n",
        "async def load(conn, rows):\n    await conn.execute('INSERT INTO t SELECT * FROM unnest($1)', rows)\n"
        "    await announce_change('t', rows)\n",
        "async def read(pool, key):\n    return await pool.fetchrow('SELECT * FROM t WHERE id = $1 FOR UPDATE', key)\n",
        # COPY ... TO STDOUT reads a query's rows out: no write, so no epoch to announce
        "async def dump(conn, sink):\n    await conn.copy_from_query('SELECT id FROM t', output=sink, format='csv')\n",
        # a coordination primitive's own bucket holds no collection's rows
        "class KVLease:\n    async def take(self, key, value):\n        await self._kv.create(key=key, value=value)\n",
        # a keyed write inside the collection's bypassing_write, or announced
        "async def touch(coll, key):\n    async with coll.bypassing_write((key,)):\n"
        "        await update_keyed(coll.l3_pool, 'wake_fires', values={'seen': 1}, by={'id': key})\n",
        "async def drop(pool, key):\n    await delete_keyed(pool, 't', by={'id': key})\n    await announce_change('t', [key])\n",
        # a paged keyed write handed its collection runs each page in its bypassing_write
        "async def sweep(coll, t):\n    await delete_before('leases', collection=coll, key=['id'], column='at', before=t, page=5)\n",
        # a private writer only the collection write path (or an announcing caller) calls is that write path
        "async def _fenced(pool, table, key):\n    await update_keyed(pool, table, values={'n': 1}, by={'id': key})\n\n"
        "class WakeCollection:\n    async def save_to_store(self, key):\n        return await _fenced(self.pool, 't', key)\n",
        "async def _fenced(pool, table, key):\n    await update_keyed(pool, table, values={'n': 1}, by={'id': key})\n\n"
        "async def bump(pool, key):\n    await _fenced(pool, 't', key)\n    await announce_change('t', [key])\n",
        # the collection calling its own delete_prefixes is the epoch-advancing primitive the advice names
        "class WidgetCollection:\n    async def delete_prefixes(self, prefixes, *, conn):\n        return 0\n\n"
        "    async def _delete_replaced(self, replaces, conn):\n        await self.delete_prefixes(replaces, conn=conn)\n",
        # an object store's delete_many(keys) removes objects, not rows: no collection caches them
        "async def prune(store, keys):\n    await store.delete_many(keys)\n",
        "class EncryptedObjectStore:\n    async def delete_many(self, keys):\n        await self._inner.delete_many(keys)\n",
    ],
    RULE_WHOLE_REREAD: [
        "async def one(pool, key):\n    return await pool.fetchrow('SELECT * FROM roles WHERE id = $1', key)\n",
        "async def page(pool):\n    return await pool.fetch('SELECT * FROM roles ORDER BY id LIMIT 100')\n",
        "async def count(pool):\n    return await pool.fetchval('SELECT 1')\n",
        "async def dynamic(pool, where):\n    return await pool.fetch(f'SELECT * FROM roles {where}')\n",
        # a database's own catalog: SQLite's pages (dbstat), bounded by the database as pg_class is
        "async def sizes(pool):\n    return await pool.fetch('SELECT name, sum(pgsize) FROM dbstat GROUP BY name')\n",
    ],
}


@pytest.mark.parametrize(
    ("rule", "source"), [(rule, source) for rule, sources in _VIOLATIONS.items() for source in sources]
)
def test_a_violation_is_a_finding_naming_its_line_and_fix(tmp_path: Path, rule: str, source: str) -> None:
    """each violating shape fails its rule, naming the module, the line and what to do instead."""
    findings = _rule_findings(tmp_path, rule, source)
    assert findings, f"{rule} missed:\n{source}"
    assert all(f"{_MODULE}:" in finding and f"NEW {rule} violation" in finding for finding in findings)


@pytest.mark.parametrize(
    ("rule", "source"), [(rule, source) for rule, sources in _COMPLIANT.items() for source in sources]
)
def test_the_sanctioned_shape_is_not_a_finding(tmp_path: Path, rule: str, source: str) -> None:
    """the shape each rule asks for passes it."""
    assert _rule_findings(tmp_path, rule, source) == []


def test_every_rule_has_both_fixtures() -> None:
    """no rule ships without a case that fails it and a case that passes it."""
    assert set(_VIOLATIONS) == set(RULES) == set(_COMPLIANT)


# ---- the ratchet -------------------------------------------------------------------------------

_TWO_DROPS = "def gap(registry):\n    registry.drop_table('a')\n    registry.drop_table('b')\n"
_LINE = f"{_MODULE} :: gap :: drop_table"
_FIX = "apply the epoch's change set instead of dropping"


def test_a_listed_site_passes_at_its_pinned_count(tmp_path: Path) -> None:
    """an allowlist line pinning exactly the site's hits holds the gate green."""
    config = _config(tmp_path, _TWO_DROPS, allowlists={RULE_WHOLE_DROP: f"{_LINE} :: 2 :: {_FIX}\n"})
    assert epoch_discipline_findings(config, RULE_WHOLE_DROP) == []


def test_a_new_site_beside_a_listed_one_fails(tmp_path: Path) -> None:
    """a hit beyond the pinned count is new, even in a listed function."""
    config = _config(tmp_path, _TWO_DROPS, allowlists={RULE_WHOLE_DROP: f"{_LINE} :: 1 :: {_FIX}\n"})
    findings = epoch_discipline_findings(config, RULE_WHOLE_DROP)
    assert findings and all("NEW whole-drop violation (2 here, 1 allowed)" in finding for finding in findings)


def test_a_line_whose_site_shrank_fails_until_lowered(tmp_path: Path) -> None:
    """a fixed site leaves its count too high, and the gate says to lower it."""
    config = _config(tmp_path, _TWO_DROPS, allowlists={RULE_WHOLE_DROP: f"{_LINE} :: 3 :: {_FIX}\n"})
    assert any("lower the count to 2" in finding for finding in epoch_discipline_findings(config, RULE_WHOLE_DROP))


def test_a_line_whose_site_is_gone_fails_until_deleted(tmp_path: Path) -> None:
    """a line naming a site the code no longer has must go."""
    config = _config(tmp_path, "x = 1\n", allowlists={RULE_WHOLE_DROP: f"{_LINE} :: 1 :: {_FIX}\n"})
    assert any("delete the line" in finding for finding in epoch_discipline_findings(config, RULE_WHOLE_DROP))


def test_a_line_without_a_fix_is_refused(tmp_path: Path) -> None:
    """every allowlist line says which fix removes it."""
    config = _config(tmp_path, _TWO_DROPS, allowlists={RULE_WHOLE_DROP: f"{_LINE} :: 2 :: later\n"})
    assert any("the fix must say" in finding for finding in epoch_discipline_findings(config, RULE_WHOLE_DROP))


def test_a_waiver_with_its_reason_covers_the_site(tmp_path: Path) -> None:
    """a waived site passes; the waiver is pinned like an allowlist line."""
    source = "async def hold(kv):\n    await kv.create(key='lease', value=b'', ttl=30)\n"
    reason = "a lease: the expiry is the lease lapsing when its holder dies"
    waiver = f"{RULE_TTL_SAFETY_NET} :: {_MODULE} :: hold :: create(ttl=) :: 1 :: {reason}\n"
    assert epoch_discipline_findings(_config(tmp_path, source, waivers=waiver), RULE_TTL_SAFETY_NET) == []


def test_a_waiver_without_a_reason_is_refused(tmp_path: Path) -> None:
    """no blanket waivers: the reason must be specific."""
    source = "async def hold(kv):\n    await kv.create(key='lease', value=b'', ttl=30)\n"
    waiver = f"{RULE_TTL_SAFETY_NET} :: {_MODULE} :: hold :: create(ttl=) :: 1 :: fine\n"
    findings = epoch_discipline_findings(_config(tmp_path, source, waivers=waiver), RULE_TTL_SAFETY_NET)
    assert any("the reason must say" in finding for finding in findings)


def test_a_primitive_covers_its_body_and_a_stale_one_fails(tmp_path: Path) -> None:
    """a named primitive's own body is the operation; a primitive naming nothing is a finding."""
    source = "class Registry:\n    def drop_table(self, name):\n        self._l1.drop_cached_table(name)\n"
    live = _config(tmp_path / "a", source, primitives={RULE_WHOLE_DROP: frozenset({f"{_MODULE}::Registry"})})
    assert epoch_discipline_findings(live, RULE_WHOLE_DROP) == []
    stale = _config(tmp_path / "b", source, primitives={RULE_WHOLE_DROP: frozenset({f"{_MODULE}::Gone"})})
    assert any("names no function or class" in finding for finding in epoch_discipline_findings(stale, RULE_WHOLE_DROP))


def test_a_walk_under_its_floor_fails(tmp_path: Path) -> None:
    """a walk that reached too few modules checked nothing, and says so."""
    config = _config(tmp_path, "x = 1\n")
    floored = EpochDisciplineConfig(
        repo_root=config.repo_root, src_roots=config.src_roots, ledger_dir=config.ledger_dir, minimum_files_scanned=5
    )
    assert any("under the floor" in finding for finding in epoch_discipline_findings(floored, RULE_WHOLE_DROP))


def test_counts_measure_an_unadopted_repo_and_ignore_its_ledgers(tmp_path: Path) -> None:
    """a consumer measures every rule before it adopts the gates; a ledger does not hide a hit from the count."""
    config = _config(tmp_path, _TWO_DROPS, allowlists={RULE_WHOLE_DROP: f"{_LINE} :: 2 :: {_FIX}\n"})
    assert epoch_violation_counts(config) == {rule: (2 if rule == RULE_WHOLE_DROP else 0) for rule in RULES}


# ---- a read declared whole by nature (whole_read), judged as no_whole_reads judges it -----------

_RULING = "Pace 2026-11-12: the one full load is a true no-data cold start"

_DECLARED = """from threetears.core.declared import whole_read


async def fill(pool):
    return await whole_read(
        pool.fetch('SELECT id, body FROM items'),
        kind="KIND",
        reason="an empty copy is filled once at its cold start, nothing in L2",
        ruling="RULING",
        proof="tests/test_proof.py::test_fill_only_when_empty",
        speed="tests/test_proof.py::test_fill_speed",
    )


class Coll:
    async def refill_l2(self):
        return await whole_read(
            self.l3_pages(500),
            kind="KIND",
            reason="an empty copy is filled once at its cold start, nothing in L2",
            ruling="RULING",
            proof="tests/test_proof.py::test_fill_only_when_empty",
            speed="tests/test_proof.py::test_fill_speed",
        )
"""

_PROOF = """from threetears.core.testing.calibrate import budget_problem


def test_fill_only_when_empty():
    assert fill and refill_l2


def test_fill_speed():
    assert fill and refill_l2
    budget_problem()
"""


def _declared_findings(tmp_path: Path, source: str, proof: str = _PROOF) -> list[str]:
    """whole-reread findings over a module holding declared reads, with its proof tests written beside it.

    :return: the findings
    :rtype: list[str]
    """
    config = _config(tmp_path, source.replace("RULING", _RULING))
    (tmp_path / "tests" / "test_proof.py").write_text(proof, encoding="utf-8")
    return epoch_discipline_findings(config, RULE_WHOLE_REREAD)


def test_a_sound_declaration_lets_its_whole_select_and_recovery_read_through(tmp_path: Path) -> None:
    """Flips if a whole select or a recovery read wrapped in a sound whole_read of a kind letting it through is
    still a finding (the copy_checkpoint per-reason reads, an L2 refill at a cold start)."""
    assert _declared_findings(tmp_path, _DECLARED.replace("KIND", "cold_start")) == []


def test_a_kind_lets_through_only_its_own_whole_reads(tmp_path: Path) -> None:
    """Flips if an operator reset (which lets through a truncate, never a select or a call reading whole) lets the
    reads it wraps through."""
    findings = _declared_findings(tmp_path, _DECLARED.replace("KIND", "operator_reset"))
    assert len(findings) == 2, findings
    assert any("in fill: SELECT items" in finding for finding in findings)
    assert any("in Coll.refill_l2: recovery read l3_pages" in finding for finding in findings)


@pytest.mark.parametrize(
    ("change", "proof"),
    [
        (("cold_start", "not_a_kind"), _PROOF),
        (("Pace 2026-11-12: ", ""), _PROOF),
        (("cold_start", "cold_start"), _PROOF.replace("test_fill_only_when_empty", "test_elsewhere")),
        (("cold_start", "cold_start"), _PROOF.replace("budget_problem()", "pass")),
    ],
    ids=["unknown kind", "no Pace ruling", "proof names no test", "speed test never calls budget_problem"],
)
def test_an_unsound_declaration_lets_nothing_through(tmp_path: Path, change: tuple[str, str], proof: str) -> None:
    """Flips if a declaration no_whole_reads refuses (its kind, ruling, proof or speed test) lets a read through
    here: both gates judge it by one function."""
    source = _DECLARED.replace("KIND", "cold_start").replace("RULING", _RULING).replace(*change)
    findings = _declared_findings(tmp_path, source, proof)
    assert len(findings) == 2, findings


def test_a_whole_select_beside_the_declared_one_is_still_a_finding(tmp_path: Path) -> None:
    """Flips if a declaration covers more than the read it wraps: a second whole select in the same function, outside
    the wrapped expression, stays a finding."""
    source = _DECLARED.replace("KIND", "cold_start").replace(
        "    return await whole_read(\n        pool.fetch(",
        "    await pool.fetch('SELECT * FROM others')\n    return await whole_read(\n        pool.fetch(",
    )
    findings = _declared_findings(tmp_path, source)
    assert len(findings) == 1 and "in fill: SELECT others" in findings[0], findings


# ---- a migration's stamped write is heard by the runner's announce of its window -------------------------------------

_MIGRATION = "src/pkg/migrations/v011_backfill.py"
_MIGRATIONS = ("src/*/migrations/v*.py",)

#: v011's shape: the stamp drawn from the caller's transaction, carried into the epoch by rising_stamp, the values bound
#: to a name the update is handed
_STAMPED_BY_CALLER = (
    "async def backfill(conn, keys):\n"
    "    stamp = CallerTransaction.stamp_for(conn, 'namespaces')\n"
    "    values = {'owner_id': Fragment('x'), EPOCH_COLUMN: rising_stamp(stamp, '\"epoch\"')}\n"
    "    await update_keyed(conn, 'namespaces', values=values, keys=keys)\n"
)

#: stamp_tables' shape: one next_epoch, inline in the values
_STAMPED_BY_NEXT_EPOCH = (
    "async def backfill(conn, keys):\n"
    "    stamp = next_epoch()\n"
    "    await update_keyed(conn, 'memories', values={EPOCH_COLUMN: stamp}, keys=keys)\n"
)


def _bypasses(tmp_path: Path, source: str, *, module: str = _MIGRATION) -> list[str]:
    """the epoch-bypass findings of one module beside an empty migration, the repo's migrations
    ``src/*/migrations/v*.py``.

    :param tmp_path: pytest temporary directory
    :ptype tmp_path: Path
    :param source: the module's source
    :ptype source: str
    :param module: the module's repo-relative path
    :ptype module: str
    :return: the findings
    :rtype: list[str]
    """
    config = _config(tmp_path, source, module=module, migration_modules=_MIGRATIONS)
    # a migration that writes nothing, so the glob names a module wherever the module under test sits
    empty = tmp_path / "src/pkg/migrations/v001_create.py"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_text("x = 1\n", encoding="utf-8")
    return epoch_discipline_findings(config, RULE_EPOCH_BYPASS)


@pytest.mark.parametrize("source", [_STAMPED_BY_CALLER, _STAMPED_BY_NEXT_EPOCH], ids=["stamp_for", "next_epoch"])
def test_a_migration_write_that_stamps_every_row_is_heard(tmp_path: Path, source: str) -> None:
    """a keyed update in a migration whose epoch is the shared stamp is announced by the runner: no finding."""
    assert _bypasses(tmp_path, source) == []


@pytest.mark.parametrize(
    "source",
    [
        # no epoch at all
        "async def backfill(conn, keys):\n    await update_keyed(conn, 'namespaces', values={'owner_id': 1}, keys=keys)\n",
        # other columns stamped, the epoch not: a stamp under another key
        "async def backfill(conn, keys):\n"
        "    stamp = next_epoch()\n"
        "    await update_keyed(conn, 'namespaces', values={'stamped_at': stamp}, keys=keys)\n",
        # an epoch that is no shared stamp
        "async def backfill(conn, keys, epoch):\n"
        "    await update_keyed(conn, 'namespaces', values={EPOCH_COLUMN: epoch}, keys=keys)\n",
        # rising_stamp of something that is no stamp
        "async def backfill(conn, keys):\n"
        "    await update_keyed(conn, 'namespaces', values={EPOCH_COLUMN: rising_stamp(7)}, keys=keys)\n",
        # a stamp_for of anything but the caller's transaction
        "async def backfill(conn, keys, other):\n"
        "    await update_keyed(conn, 'namespaces', values={EPOCH_COLUMN: other.stamp_for(conn, 't')}, keys=keys)\n",
        # the values rebound after the stamped dict: the walk cannot say which one is written
        "async def backfill(conn, keys):\n"
        "    values = {EPOCH_COLUMN: next_epoch()}\n"
        "    values = {'owner_id': 1}\n"
        "    await update_keyed(conn, 'namespaces', values=values, keys=keys)\n",
        # the values built at run time: the walk cannot see an epoch in them
        "async def backfill(conn, keys, values):\n    await update_keyed(conn, 'namespaces', values=values, keys=keys)\n",
        # a stamped update beside an unstamped raw write: the raw write is still the bypass
        _STAMPED_BY_NEXT_EPOCH + "    await conn.execute('UPDATE memories SET body = 1 WHERE id = $1', 1)\n",
        # a delete stamps nothing
        "async def prune(conn, keys):\n    await delete_keyed(conn, 'namespaces', keys=keys)\n",
    ],
    ids=[
        "no-epoch",
        "stamp-not-on-epoch",
        "epoch-not-a-stamp",
        "rising-not-a-stamp",
        "stamp-for-elsewhere",
        "values-rebound",
        "values-unseen",
        "raw-write-beside",
        "delete",
    ],
)
def test_an_unstamped_migration_write_is_still_a_bypass(tmp_path: Path, source: str) -> None:
    """a migration write that does not stamp every row it writes with the shared stamp is still a finding."""
    assert len(_bypasses(tmp_path, source)) == 1


@pytest.mark.parametrize("source", [_STAMPED_BY_CALLER, _STAMPED_BY_NEXT_EPOCH], ids=["stamp_for", "next_epoch"])
def test_a_stamped_write_outside_a_migration_is_still_a_bypass(tmp_path: Path, source: str) -> None:
    """outside a migration no runner announces the window: a stamped write with no announce is still a finding."""
    assert len(_bypasses(tmp_path, source, module="src/pkg/backfill.py")) == 1
    # a module under migrations/ that the globs do not name (the runner's own helpers) is no migration either
    assert len(_bypasses(tmp_path / "helper", source, module="src/pkg/migrations/stamp_tables.py")) == 1


def test_a_migration_glob_naming_no_module_fails(tmp_path: Path) -> None:
    """a migration glob that matches nothing is stale, and says so."""
    config = _config(tmp_path, "x = 1\n", migration_modules=("src/gone/migrations/v*.py",))
    assert any("matches no module" in finding for finding in epoch_discipline_findings(config, RULE_EPOCH_BYPASS))


def test_a_block_declaration_lets_its_body_through_and_nothing_after_it(tmp_path: Path) -> None:
    """Flips if the statement form (``with whole_read_block(...):``) does not cover a whole select in its body, or
    covers one after it: both gates read it as no_whole_reads reads it."""
    source = (
        _DECLARED.replace("KIND", "cold_start")
        .replace("import whole_read\n", "import whole_read, whole_read_block\n")
        .replace(
            "    return await whole_read(\n        pool.fetch('SELECT id, body FROM items'),\n",
            "    with whole_read_block(\n",
        )
        .replace(
            '        speed="tests/test_proof.py::test_fill_speed",\n    )\n\n\nclass',
            '        speed="tests/test_proof.py::test_fill_speed",\n    ):\n'
            "        rows = await pool.fetch('SELECT id, body FROM items')\n"
            "    await pool.fetch('SELECT * FROM others')\n    return rows\n\n\nclass",
        )
    )
    assert "with whole_read_block(" in source and "SELECT * FROM others" in source, source
    findings = _declared_findings(tmp_path, source)
    assert len(findings) == 1 and "in fill: SELECT others" in findings[0], findings


#: the protocol and the L3 backends whose row ``delete_many`` the object-store exemption tells apart by its shape
_ROW_DELETE_MANY_OWNERS: list[type] = [BulkDeletingStore, SqlL3Backend, GitDurableStore, RoutedGitStore]


@pytest.mark.parametrize("owner", _ROW_DELETE_MANY_OWNERS, ids=lambda owner: owner.__name__)
def test_a_row_delete_many_names_its_table_first_and_requires_max_rows(owner: type) -> None:
    """Flips if an L3 ``delete_many`` stops naming its table first or lets ``max_rows`` default: the epoch-bypass gate
    exempts ``delete_many(<one argument>)`` with no keyword as an object store's (``_object_store_delete``), which is
    sound only while every row delete needs a table and a ``max_rows`` keyword, so a default added later would hide a
    row delete from the gate."""
    # the class's own definition: each one writes its delete_many itself, so an inherited one would be a new shape
    parameters = list(inspect.signature(vars(owner)["delete_many"]).parameters.values())
    assert [each.name for each in parameters[:3]] == ["self", "table", "keys"], parameters
    max_rows = next(each for each in parameters if each.name == "max_rows")
    assert max_rows.kind is inspect.Parameter.KEYWORD_ONLY, max_rows
    assert max_rows.default is inspect.Parameter.empty, max_rows
