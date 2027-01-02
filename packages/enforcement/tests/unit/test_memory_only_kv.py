"""the memory-only KV walker, run against sources built to break it.

A gate asserted only against a clean tree proves nothing about what it would catch, and this one
guards a reflex rather than a mistake -- it has to be known-good against the exact shape somebody
reaches for when they want durability in a hurry.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from threetears.enforcement.memory_only_kv import (
    MemoryOnlyKvConfig,
    file_backed_kv_calls,
    run_memory_only_kv_enforcement,
    scan_for_file_backed_kv,
    source_files,
)


class TestTheWalkerCatchesWhatItMust:
    def test_a_file_backed_open_is_caught(self, tmp_path: Path) -> None:
        source = tmp_path / "opener.py"
        source.write_text('async def go(nc):\n    return await nc.kv_bucket(name="x", storage="file")\n')
        assert file_backed_kv_calls(source) == [(2, "kv_bucket")]

    @pytest.mark.parametrize("callee", ["kv_bucket", "open_kv_stream", "build_kv_stream_config"])
    def test_every_opening_call_shape_is_watched(self, tmp_path: Path, callee: str) -> None:
        """the bucket can be created through any of three names in this estate."""
        source = tmp_path / "shapes.py"
        source.write_text(f'def go(js):\n    return {callee}(js, storage="file")\n')
        assert file_backed_kv_calls(source) == [(2, callee)]

    @pytest.mark.parametrize(
        "callee",
        [
            "nc.ensure_kv_bucket",
            "nc.ensure_jetstream_stream",
            "ensure_replicated_jetstream_stream",
            "nc.ensure_object_store",
            "PersistedCopyBucket",
            "NatsKvBucket.open",
            "StreamConfig",
        ],
    )
    def test_streams_object_stores_and_every_bucket_opener_are_watched(self, tmp_path: Path, callee: str) -> None:
        """2026-11-15: six streams and buckets on file storage on cobalt, opened through names this gate missed."""
        source = tmp_path / "streams.py"
        source.write_text(f'def go(nc):\n    return {callee}(name="x", storage="file")\n')
        assert [line for line, _name in file_backed_kv_calls(source)] == [2]

    def test_the_storage_type_constant_is_caught_like_the_literal(self, tmp_path: Path) -> None:
        source = tmp_path / "typed.py"
        source.write_text("def go():\n    return StreamConfig(name='x', storage=StorageType.FILE)\n")
        assert file_backed_kv_calls(source) == [(2, "StreamConfig")]

    def test_a_storage_parameter_defaulting_to_file_is_caught(self, tmp_path: Path) -> None:
        """every caller that names no storage gets the default: two catalogs were file-backed so."""
        source = tmp_path / "default.py"
        source.write_text(
            'class Owner:\n    def __init__(self, *, bucket: str, storage: str = "file") -> None:\n        pass\n'
        )
        assert file_backed_kv_calls(source) == [(2, "__init__(storage default)")]

    @pytest.mark.parametrize("value", ["cfg.storage", "storage", "'fi' + 'le'", "'file' if cfg.disk else 'memory'"])
    def test_a_storage_that_is_not_a_literal_is_caught(self, tmp_path: Path, value: str) -> None:
        """a setting said ``file`` and the gate, which looked for the word, let it by."""
        source = tmp_path / "computed.py"
        source.write_text(
            f'async def go(nc, cfg, storage):\n    return await nc.kv_bucket(name="x", storage={value})\n'
        )
        assert file_backed_kv_calls(source) == [(2, "kv_bucket(storage is not a literal)")]

    @pytest.mark.parametrize("keyword", ["replicas", "num_replicas"])
    def test_a_store_declared_on_fewer_than_three_servers_is_caught(self, tmp_path: Path, keyword: str) -> None:
        source = tmp_path / "r1.py"
        source.write_text(f'async def go(nc):\n    await nc.ensure_jetstream_stream(name="x", {keyword}=1)\n')
        assert file_backed_kv_calls(source) == [(2, f"ensure_jetstream_stream({keyword}=1)")]

    def test_a_file_that_is_not_valid_utf8_is_still_read(self, tmp_path: Path) -> None:
        """the shared parse cache refuses invalid utf-8; the walker falls back to a lenient read."""
        source = tmp_path / "latin1.py"
        source.write_bytes(b'# caf\xe9\nasync def go(nc):\n    return await nc.kv_bucket(name="x", storage="file")\n')
        assert file_backed_kv_calls(source) == [(3, "kv_bucket")]

    def test_several_opens_in_one_module_are_all_reported(self, tmp_path: Path) -> None:
        source = tmp_path / "many.py"
        source.write_text(
            "async def go(nc):\n"
            '    await nc.kv_bucket(name="a", storage="file")\n'
            '    await nc.kv_bucket(name="b", storage="memory")\n'
            '    await nc.kv_bucket(name="c", storage="file")\n'
        )
        assert file_backed_kv_calls(source) == [(2, "kv_bucket"), (4, "kv_bucket")]


class TestTheWalkerLeavesTheCompliantAlone:
    def test_memory_and_the_default_both_pass(self, tmp_path: Path) -> None:
        """the default is memory, so an absent keyword is always compliant."""
        source = tmp_path / "fine.py"
        source.write_text(
            'async def go(nc):\n    await nc.kv_bucket(name="a", storage="memory")\n    await nc.kv_bucket(name="b")\n'
        )
        assert file_backed_kv_calls(source) == []

    def test_three_replicas_a_computed_count_and_a_plain_open_pass(self, tmp_path: Path) -> None:
        source = tmp_path / "r3.py"
        source.write_text(
            "async def go(nc, config, path):\n"
            '    await nc.ensure_jetstream_stream(name="a", replicas=3)\n'
            '    await nc.ensure_jetstream_stream(name="b", replicas=config.nats.replicas)\n'
            "    open(path)\n"
            "    path.open()\n"
        )
        assert file_backed_kv_calls(source) == []

    def test_an_unrelated_storage_keyword_is_not_caught(self, tmp_path: Path) -> None:
        """``storage="file"`` on something that is not a KV open means nothing here."""
        source = tmp_path / "unrelated.py"
        source.write_text('def go(x):\n    return configure_blobs(x, storage="file")\n')
        assert file_backed_kv_calls(source) == []

    def test_an_opener_hands_on_the_storage_it_was_given(self, tmp_path: Path) -> None:
        """each call of the opener is looked at, so its own body need not say the value."""
        source = tmp_path / "opener.py"
        source.write_text(
            "class Client:\n"
            '    async def ensure_kv_bucket(self, *, name, storage="memory"):\n'
            "        return await NatsKvBucket.open(self, name=name, storage=storage)\n"
        )
        assert file_backed_kv_calls(source) == []

    def test_the_memory_constant_passes_like_the_literal(self, tmp_path: Path) -> None:
        source = tmp_path / "typed.py"
        source.write_text("def go():\n    return StreamConfig(name='x', storage=StorageType.MEMORY)\n")
        assert file_backed_kv_calls(source) == []

    def test_an_unparseable_module_is_skipped_rather_than_crashing_the_gate(self, tmp_path: Path) -> None:
        source = tmp_path / "broken.py"
        source.write_text("def go(:\n")
        assert file_backed_kv_calls(source) == []


class TestTheScanReachesEveryLayout:
    def test_a_nested_package_family_is_scanned(self, tmp_path: Path) -> None:
        """the gap that read green for months.

        The agent packages live at ``packages/agent/tools/src``, which a single ``packages/*/src``
        glob does not match -- so every one of them went unscanned while the gate passed.
        """
        nested = tmp_path / "packages" / "agent" / "tools" / "src" / "pkg"
        nested.mkdir(parents=True)
        (nested / "mod.py").write_text('async def go(nc):\n    await nc.kv_bucket(name="x", storage="file")\n')
        config = MemoryOnlyKvConfig(repo_root=tmp_path)

        assert (nested / "mod.py") in source_files(config)
        with pytest.raises(pytest.fail.Exception, match="packages/agent/tools/src/pkg/mod.py:2"):
            run_memory_only_kv_enforcement(config)

    def test_a_flat_package_and_a_plain_src_layout_are_both_scanned(self, tmp_path: Path) -> None:
        flat = tmp_path / "packages" / "nats" / "src" / "pkg"
        flat.mkdir(parents=True)
        (flat / "mod.py").write_text('async def go(nc):\n    await nc.kv_bucket(name="x", storage="file")\n')
        plain = tmp_path / "src" / "app"
        plain.mkdir(parents=True)
        (plain / "mod.py").write_text('async def go(nc):\n    await nc.kv_bucket(name="y", storage="file")\n')

        found = scan_for_file_backed_kv(source_files(MemoryOnlyKvConfig(repo_root=tmp_path)))
        assert {call.path.name for call in found} == {"mod.py"}
        assert len(found) == 2, "one of the two layouts was not scanned"

    def test_a_clean_tree_passes(self, tmp_path: Path) -> None:
        clean = tmp_path / "src" / "app"
        clean.mkdir(parents=True)
        (clean / "mod.py").write_text('async def go(nc):\n    await nc.kv_bucket(name="x")\n')
        run_memory_only_kv_enforcement(MemoryOnlyKvConfig(repo_root=tmp_path))


class TestTheGateRefusesToPassByScanningNothing:
    def test_globs_that_match_no_file_fail(self, tmp_path: Path) -> None:
        """a gate that scanned nothing passes, which is how a misconfigured consumer reads green."""
        with pytest.raises(pytest.fail.Exception, match="no source files matched"):
            run_memory_only_kv_enforcement(MemoryOnlyKvConfig(repo_root=tmp_path))


class TestThereIsNoExemptionMechanism:
    def test_the_config_carries_no_exemptions_path(self) -> None:
        """the escape hatch went with the work it was holding open.

        Each of the four file-backed buckets this rule removed carried a specific, honest
        rationale naming the work that would remove it, and that is how they stayed for months.
        A future reader adding one back has to add the mechanism first, in the open.
        """
        assert not any("exempt" in name for name in MemoryOnlyKvConfig.__dataclass_fields__)
