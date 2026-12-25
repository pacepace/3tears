"""tests for :class:`TileCollection`, end to end from source rows to MVT bytes.

the durable tier is a real :class:`FilesystemObjectStore` over a tmp
directory rather than a mock, so the streaming put/read contract is
genuinely exercised. tiles round-trip through the actual MVT decoder --
asserting on bytes I produced with my own encoder would only prove the two
agree with each other.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import mapbox_vector_tile
import pyarrow as pa
import pytest
import shapely
from shapely.geometry import Polygon

from sqlalchemy import Column as SAColumn
from sqlalchemy import Integer, MetaData, String, Table

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.geo.bands import UNDECODABLE_PROPERTY, AggregateSpec, FeatureSpec
from threetears.geo.collection import LayerDefinition, TileCollection, ViewportRequest
from threetears.geo.features import BOUNDS_COLUMNS, FeatureCache
from threetears.geo.geometry import (
    UndecodableGeometry,
    decode_geometry,
    point_bounds,
    point_geometries,
    wkb_bounds,
    wkb_geometries,
)
from threetears.geo.mvt import PARTIAL_LAYER_SUFFIX
from threetears.geo.tiles import BoundingBox, TileId, tile_bounds
from threetears.object_store.filesystem import FilesystemObjectStore
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE
from threetears.core.testing.loop_lateness import turn_holds
from threetears.core.process_workers import ProcessWorkers
from threetears.geo.workers import read_bounds

_PHOENIX_LON = -112.07
_PHOENIX_LAT = 33.45


def _tracts_layer(**overrides: Any) -> LayerDefinition:
    defaults: dict[str, Any] = {
        "name": "census_tracts",
        "feature_id_column": "geoid",
        "geometry_column": "geometry_wkb",
        "aggregate": AggregateSpec(rollup_column="state_fips", measures={"total_unreg": "sum"}),
        "features": FeatureSpec(attributes=("total_unreg",), feature_id_column="geoid"),
        "crossover_zoom": 9,
        "minzoom": 4,
        "maxzoom": 14,
    }
    defaults.update(overrides)
    return LayerDefinition(**defaults)


def _tract_row(geoid: str, *, lon: float, lat: float, unreg: int = 100, state: str = "04") -> dict[str, Any]:
    box = Polygon([(lon, lat), (lon + 0.01, lat), (lon + 0.01, lat + 0.01), (lon, lat + 0.01)])
    return {"geoid": geoid, "geometry_wkb": box.wkb, "total_unreg": unreg, "state_fips": state}


def _undecodable_total(layer: str) -> float:
    """the current value of ``geo_undecodable_rows_total`` for a layer."""
    from prometheus_client import REGISTRY

    value = REGISTRY.get_sample_value("geo_undecodable_rows_total", {"layer": layer})
    return value or 0.0


def _make_collection(
    tmp_path: Path,
    *,
    rows: list[dict[str, Any]] | None = None,
    layers: dict[str, LayerDefinition] | None = None,
) -> tuple[TileCollection, list[tuple[str, int, BoundingBox]]]:
    """build a collection over a real filesystem object store.

    returns the collection plus a list recording every loader call, so tests
    can assert on how often source data was read.
    """
    calls: list[tuple[str, int, BoundingBox]] = []
    source = rows if rows is not None else []

    async def _loader(layer: str, version: int, bounds: BoundingBox) -> pa.Table:
        calls.append((layer, version, bounds))
        # on a thread, as a source's read is: 3,000 rows of WKB made into a table on the loop held it 0.254 s on
        # brooks-14th-mbp (2026-12-08, #1444)
        return await asyncio.to_thread(pa.Table.from_pylist, list(source))

    registry = CollectionRegistry()
    registry.configure(l1_backend=None, l2_client=None, l3_pool=None)
    collection = TileCollection(
        registry,
        DefaultCoreConfig(),
        None,
        None,
        layers=layers if layers is not None else {"census_tracts": _tracts_layer()},
        loader=_loader,
        object_store=FilesystemObjectStore(tmp_path),
        datasource_name="aibotsmap-data",
        cache_scope="ds_aibotsmap",
    )
    return collection, calls


class TestLayerDefinition:
    def test_rejects_a_layer_declaring_no_geometry(self) -> None:
        # a layer with no geometry produces empty tiles forever, which on a
        # map is indistinguishable from empty geography.
        with pytest.raises(ValueError, match="declares no geometry"):
            LayerDefinition(name="broken", feature_id_column="id")

    def test_accepts_a_point_layer(self) -> None:
        layer = LayerDefinition(
            name="locations",
            feature_id_column="id",
            longitude_column="longitude",
            latitude_column="latitude",
        )
        geometry = layer.geometry_of({"longitude": -112.0, "latitude": 33.4})
        assert geometry is not None
        assert (geometry.x, geometry.y) == (-112.0, 33.4)

    def test_point_layer_tolerates_missing_coordinates(self) -> None:
        layer = LayerDefinition(
            name="locations",
            feature_id_column="id",
            longitude_column="longitude",
            latitude_column="latitude",
        )
        assert layer.geometry_of({"longitude": None, "latitude": None}) is None


class TestUnreadableGeometry:
    def test_a_corrupt_blob_raises_rather_than_reading_as_no_geometry(self) -> None:
        with pytest.raises(UndecodableGeometry):
            decode_geometry(b"\x01\x02junk")

    def test_absent_and_empty_are_still_none(self) -> None:
        assert decode_geometry(None) is None
        assert decode_geometry(b"") is None

    def test_a_non_numeric_coordinate_raises_rather_than_reading_as_no_point(self) -> None:
        layer = LayerDefinition(
            name="locations",
            feature_id_column="id",
            longitude_column="longitude",
            latitude_column="latitude",
        )
        with pytest.raises(UndecodableGeometry, match="not numbers"):
            layer.geometry_of({"longitude": "west", "latitude": 33.4})

    def test_an_unexpected_error_type_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(_: bytes) -> None:
            raise RuntimeError("not a decode error")

        monkeypatch.setattr("threetears.geo.geometry.shapely_wkb.loads", _boom)
        with pytest.raises(RuntimeError):
            decode_geometry(b"\x01\x02")


class TestQuantization:
    def test_viewports_in_one_tile_share_a_key(self, tmp_path: Path) -> None:
        """the property the whole design rests on.

        two users looking at slightly different points in the same tile must
        produce the same cache key, or nothing is ever shared between them.
        """
        collection, _ = _make_collection(tmp_path)
        first = collection.derive_key(ViewportRequest("census_tracts", _PHOENIX_LON, _PHOENIX_LAT, 10, 3))
        second = collection.derive_key(ViewportRequest("census_tracts", _PHOENIX_LON + 0.001, _PHOENIX_LAT, 10, 3))
        assert first == second

    def test_different_versions_are_different_keys(self, tmp_path: Path) -> None:
        # a rebuild is a new address, not an invalidation.
        collection, _ = _make_collection(tmp_path)
        v3 = collection.derive_key(ViewportRequest("census_tracts", _PHOENIX_LON, _PHOENIX_LAT, 10, 3))
        v4 = collection.derive_key(ViewportRequest("census_tracts", _PHOENIX_LON, _PHOENIX_LAT, 10, 4))
        assert v3 != v4

    def test_different_layers_are_different_keys(self, tmp_path: Path) -> None:
        collection, _ = _make_collection(tmp_path)
        a = collection.derive_key(ViewportRequest("census_tracts", _PHOENIX_LON, _PHOENIX_LAT, 10, 3))
        b = collection.derive_key(ViewportRequest("locations", _PHOENIX_LON, _PHOENIX_LAT, 10, 3))
        assert a != b


class TestObjectKey:
    def test_is_derivable_from_the_address_alone(self, tmp_path: Path) -> None:
        # a CDN fetching a tile has only the URL and cannot consult a
        # database to translate it into an opaque object id.
        collection, _ = _make_collection(tmp_path)
        key = collection.object_key(("census_tracts", 3, 8, 40, 98))
        assert key == "shared/tiles/aibotsmap-data/census-tracts/v3/8/40/98.mvt"

    def test_keeps_the_extension(self, tmp_path: Path) -> None:
        collection, _ = _make_collection(tmp_path)
        assert collection.object_key(("census_tracts", 1, 0, 0, 0)).endswith(".mvt")

    def test_versions_do_not_share_a_key(self, tmp_path: Path) -> None:
        collection, _ = _make_collection(tmp_path)
        assert collection.object_key(("census_tracts", 3, 8, 40, 98)) != collection.object_key(
            ("census_tracts", 4, 8, 40, 98)
        )


class TestBuild:
    async def test_builds_a_decodable_tile(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        rows = [_tract_row("04013010101", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001, unreg=250)]
        collection, _ = _make_collection(tmp_path, rows=rows)

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None

        decoded = mapbox_vector_tile.decode(built["mvt"])
        feature = decoded["census_tracts"]["features"][0]
        assert feature["properties"]["total_unreg"] == 250
        # a geoid is not a uint64, so it travels as a property rather than as
        # the wire-level MVT id -- see TestFeatureIdentity below.
        assert feature["properties"]["geoid"] == "04013010101"

    async def test_low_zoom_aggregates_rather_than_sampling(self, tmp_path: Path) -> None:
        """below the crossover a tile carries rollups with real totals.

        the alternative -- individual features simplified and dropped -- shows
        an arbitrary sample of the data and reads as though it were all of it.
        """
        tile = TileId(z=5, x=6, y=12)
        bounds = tile_bounds(tile)
        lon = bounds.min_lon + 0.1
        lat = bounds.min_lat + 0.1
        rows = [
            _tract_row("a", lon=lon, lat=lat, unreg=100),
            _tract_row("b", lon=lon + 0.02, lat=lat, unreg=250),
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        decoded = mapbox_vector_tile.decode(built["mvt"])
        features = decoded["census_tracts"]["features"]
        assert len(features) == 1, "expected one rollup, not per-tract features"
        assert features[0]["properties"]["total_unreg"] == 350
        assert features[0]["properties"]["count"] == 2

    async def test_high_zoom_emits_individual_features(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        rows = [
            _tract_row("a", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001),
            _tract_row("b", lon=bounds.min_lon + 0.002, lat=bounds.min_lat + 0.002),
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)
        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        assert len(mapbox_vector_tile.decode(built["mvt"])["census_tracts"]["features"]) == 2

    async def test_an_undecodable_row_is_counted_and_warned_not_passed_off_as_absent(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """failure injection: one row's WKB is corrupt. The tile still builds without it, but says so."""
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        good = _tract_row("good", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001)
        bad = {**_tract_row("bad", lon=bounds.min_lon + 0.002, lat=bounds.min_lat + 0.002), "geometry_wkb": b"\x01junk"}
        collection, _ = _make_collection(tmp_path, rows=[good, bad])
        before = _undecodable_total("census_tracts")

        with caplog.at_level("WARNING"):
            built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))

        assert built is not None
        assert len(mapbox_vector_tile.decode(built["mvt"])["census_tracts"]["features"]) == 1
        assert any("could not be read" in r.getMessage() and "1 source rows" in r.getMessage() for r in caplog.records)
        assert any("(first: 'bad')" in r.getMessage() for r in caplog.records), (
            "the warning must name the first bad row"
        )
        assert _undecodable_total("census_tracts") == before + 1

    async def test_a_rollup_over_an_undecodable_row_is_marked_partial_in_the_stored_tile(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """failure injection below the crossover: the rollup's totals miss a row, and the stored tile says so.

        the count and warning stand; the marker survives the object-store round trip, because it
        is a property in the encoded tile rather than state beside it.
        """
        tile = TileId(z=5, x=6, y=12)
        bounds = tile_bounds(tile)
        lon = bounds.min_lon + 0.1
        lat = bounds.min_lat + 0.1
        rows = [
            _tract_row("a", lon=lon, lat=lat, unreg=100),
            {**_tract_row("b", lon=lon + 0.02, lat=lat, unreg=250), "geometry_wkb": b"\x01junk"},
            {**_tract_row("c", lon=lon + 0.04, lat=lat, unreg=50), "geometry_wkb": b"\x01junk"},
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)
        before = _undecodable_total("census_tracts")

        with caplog.at_level("WARNING"):
            built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        await collection.save_to_store(built)
        loaded = await collection.load_derived(("census_tracts", 3, tile.z, tile.x, tile.y))

        assert loaded is not None
        (feature,) = mapbox_vector_tile.decode(loaded["mvt"])["census_tracts"]["features"]
        assert feature["properties"]["total_unreg"] == 100
        assert feature["properties"]["count"] == 1
        assert feature["properties"][UNDECODABLE_PROPERTY] == 2
        assert any("2 source rows" in r.getMessage() for r in caplog.records)
        assert _undecodable_total("census_tracts") == before + 2

    async def test_a_rollup_that_lost_no_rows_carries_no_marker(self, tmp_path: Path) -> None:
        tile = TileId(z=5, x=6, y=12)
        bounds = tile_bounds(tile)
        rows = [_tract_row("a", lon=bounds.min_lon + 0.1, lat=bounds.min_lat + 0.1)]
        collection, _ = _make_collection(tmp_path, rows=rows)

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        decoded = mapbox_vector_tile.decode(built["mvt"])
        (feature,) = decoded["census_tracts"]["features"]
        assert UNDECODABLE_PROPERTY not in feature["properties"]
        assert set(decoded) == {"census_tracts"}, "a tile that lost nothing carries no partial layer"

    async def test_a_feature_tile_over_undecodable_rows_carries_the_partial_layer_through_the_store(
        self, tmp_path: Path
    ) -> None:
        """above the crossover there is no rollup to carry a per-bucket marker; the tile still says so."""
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        lon = bounds.min_lon + 0.001
        lat = bounds.min_lat + 0.001
        rows = [
            _tract_row("good", lon=lon, lat=lat),
            {**_tract_row("bad1", lon=lon + 0.001, lat=lat), "geometry_wkb": b"\x01junk"},
            {**_tract_row("bad2", lon=lon + 0.002, lat=lat), "geometry_wkb": b"\x01junk"},
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)
        before = _undecodable_total("census_tracts")

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        await collection.save_to_store(built)
        loaded = await collection.load_derived(("census_tracts", 3, tile.z, tile.x, tile.y))

        assert loaded is not None
        decoded = mapbox_vector_tile.decode(loaded["mvt"])
        assert len(decoded["census_tracts"]["features"]) == 1
        (marker,) = decoded[f"census_tracts{PARTIAL_LAYER_SUFFIX}"]["features"]
        assert marker["properties"] == {UNDECODABLE_PROPERTY: 2}
        assert _undecodable_total("census_tracts") == before + 2

    async def test_a_bucket_that_lost_every_row_still_marks_the_tile(self, tmp_path: Path) -> None:
        """no readable row means no position and no rollup feature; the partial layer is all that says so."""
        tile = TileId(z=5, x=6, y=12)
        bounds = tile_bounds(tile)
        lon = bounds.min_lon + 0.1
        lat = bounds.min_lat + 0.1
        rows = [
            {**_tract_row("a", lon=lon, lat=lat), "geometry_wkb": b"\x01junk"},
            {**_tract_row("b", lon=lon + 0.02, lat=lat), "geometry_wkb": b"\x01junk"},
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        await collection.save_to_store(built)
        loaded = await collection.load_derived(("census_tracts", 3, tile.z, tile.x, tile.y))

        assert loaded is not None
        decoded = mapbox_vector_tile.decode(loaded["mvt"])
        assert not decoded.get("census_tracts", {}).get("features")
        (marker,) = decoded[f"census_tracts{PARTIAL_LAYER_SUFFIX}"]["features"]
        assert marker["properties"] == {UNDECODABLE_PROPERTY: 2}

    async def test_a_mixed_rollup_tile_carries_the_bucket_marker_and_the_tile_total(self, tmp_path: Path) -> None:
        """one bucket kept a feature and lost a row, another lost everything: the partial layer sums both."""
        tile = TileId(z=5, x=6, y=12)
        bounds = tile_bounds(tile)
        lon = bounds.min_lon + 0.1
        lat = bounds.min_lat + 0.1
        rows = [
            _tract_row("a", lon=lon, lat=lat, state="04"),
            {**_tract_row("b", lon=lon + 0.02, lat=lat, state="04"), "geometry_wkb": b"\x01junk"},
            {**_tract_row("c", lon=lon + 0.04, lat=lat, state="06"), "geometry_wkb": b"\x01junk"},
            {**_tract_row("d", lon=lon + 0.06, lat=lat, state="06"), "geometry_wkb": b"\x01junk"},
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        decoded = mapbox_vector_tile.decode(built["mvt"])
        (feature,) = decoded["census_tracts"]["features"]
        assert feature["properties"][UNDECODABLE_PROPERTY] == 1
        (marker,) = decoded[f"census_tracts{PARTIAL_LAYER_SUFFIX}"]["features"]
        assert marker["properties"] == {UNDECODABLE_PROPERTY: 3}

    async def test_undeclared_layer_is_a_miss_not_an_error(self, tmp_path: Path) -> None:
        collection, _ = _make_collection(tmp_path)
        assert await collection.compute(("no_such_layer", 3, 10, 1, 1)) is None

    async def test_zoom_outside_the_layer_range_is_a_miss(self, tmp_path: Path) -> None:
        # a client asking for a zoom the layer does not serve should get
        # nothing to draw, not a failure.
        collection, _ = _make_collection(tmp_path)
        assert await collection.compute(("census_tracts", 3, 2, 1, 1)) is None

    async def test_empty_region_still_builds_a_tile(self, tmp_path: Path) -> None:
        # ocean is a legitimate, cacheable answer; returning None would make
        # every request for it rebuild forever.
        collection, _ = _make_collection(tmp_path, rows=[])
        built = await collection.compute(("census_tracts", 3, 12, 812, 1620))
        assert built is not None
        assert isinstance(built["mvt"], bytes)


class TestFeatureIdentity:
    """MVT feature ids are uint64 by specification.

    a string id -- a census geoid, a UUID -- is silently coerced to 0 by the
    encoder. that would collapse every feature in a tile onto one id and
    break any client-side join keyed on it, without raising anything. so
    non-integer ids travel as a property and the client binds through
    MapLibre's ``promoteId``.
    """

    async def test_string_ids_survive_as_a_property(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        rows = [
            _tract_row("04013010101", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001),
            _tract_row("04013010102", lon=bounds.min_lon + 0.003, lat=bounds.min_lat + 0.003),
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)
        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None

        features = mapbox_vector_tile.decode(built["mvt"])["census_tracts"]["features"]
        geoids = {feature["properties"]["geoid"] for feature in features}
        assert geoids == {"04013010101", "04013010102"}, "ids must stay distinct per feature"

    async def test_string_ids_are_not_written_to_the_wire_id(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        rows = [_tract_row("04013010101", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001)]
        collection, _ = _make_collection(tmp_path, rows=rows)
        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        feature = mapbox_vector_tile.decode(built["mvt"])["census_tracts"]["features"][0]
        # absent, or at most a meaningless 0 -- never a corrupted stand-in
        # that a client might mistake for the real identity.
        assert feature.get("id", 0) == 0

    async def test_integer_ids_do_reach_the_wire_id(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        layer = _tracts_layer(
            name="numbered",
            feature_id_column="row_id",
            features=FeatureSpec(attributes=("row_id",), feature_id_column="row_id"),
        )
        row = _tract_row("x", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001)
        row["row_id"] = 4242
        collection, _ = _make_collection(tmp_path, rows=[row], layers={"numbered": layer})
        built = await collection.compute(("numbered", 3, tile.z, tile.x, tile.y))
        assert built is not None
        feature = mapbox_vector_tile.decode(built["mvt"])["numbered"]["features"][0]
        assert feature["id"] == 4242


class TestDurableTier:
    async def test_round_trips_through_the_object_store(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        rows = [_tract_row("04013010101", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001)]
        collection, _ = _make_collection(tmp_path, rows=rows)

        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        await collection.save_to_store(built)

        loaded = await collection.load_derived(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert loaded is not None
        assert loaded["mvt"] == built["mvt"]

    async def test_absent_tile_reads_as_a_miss(self, tmp_path: Path) -> None:
        collection, _ = _make_collection(tmp_path)
        assert await collection.load_derived(("census_tracts", 3, 12, 1, 1)) is None

    async def test_a_built_tile_is_not_rebuilt(self, tmp_path: Path) -> None:
        """the entire point of the durable tier."""
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        rows = [_tract_row("a", lon=bounds.min_lon + 0.001, lat=bounds.min_lat + 0.001)]
        collection, calls = _make_collection(tmp_path, rows=rows)
        key = ("census_tracts", 3, tile.z, tile.x, tile.y)

        first = await collection.fetch_from_store(key)
        second = await collection.fetch_from_store(key)

        assert first is not None
        assert second is not None
        assert first["mvt"] == second["mvt"]
        assert len(calls) == 1, f"source was read {len(calls)} times for one tile"

    async def test_delete_reclaims_the_artifact(self, tmp_path: Path) -> None:
        # generation reclamation deletes by version; a tile that survived
        # would keep serving a vintage whose source rows are gone.
        tile = TileId(z=12, x=812, y=1620)
        collection, _ = _make_collection(tmp_path)
        key = ("census_tracts", 3, tile.z, tile.x, tile.y)
        await collection.fetch_from_store(key)
        assert await collection.load_derived(key) is not None

        await collection.delete_from_store(key)
        assert await collection.load_derived(key) is None

    async def test_versions_are_independent_artifacts(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        collection, _ = _make_collection(tmp_path)
        await collection.fetch_from_store(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert await collection.load_derived(("census_tracts", 4, tile.z, tile.x, tile.y)) is None


class TestDurableTierFailures:
    """an outage must not read as a cache miss.

    a miss means "build it". a store failing every read would then be asked
    to absorb a rebuild of every requested tile, at the moment it is least
    able to, while the underlying fault stayed invisible.
    """

    class _FailingStore:
        def __init__(self, error: Exception) -> None:
            self._error = error

        async def open_read(self, key: str) -> Any:
            raise self._error
            yield b""  # pragma: no cover - unreachable, makes this an async generator

        async def put(self, key: str, body: Any, *, content_type: str, size: int | None = None) -> None:
            raise AssertionError("should not write during a failing read")

        async def delete(self, key: str) -> None:
            return None

    def _collection_over(self, store: Any) -> TileCollection:
        registry = CollectionRegistry()
        registry.configure(l1_backend=None, l2_client=None, l3_pool=None)

        async def _loader(layer: str, version: int, bounds: BoundingBox) -> pa.Table:
            return pa.table({})

        return TileCollection(
            registry,
            DefaultCoreConfig(),
            None,
            None,
            layers={"census_tracts": _tracts_layer()},
            loader=_loader,
            object_store=store,
            datasource_name="aibotsmap-data",
            cache_scope="ds_aibotsmap",
        )

    async def test_missing_object_is_a_miss(self) -> None:
        collection = self._collection_over(self._FailingStore(FileNotFoundError("no such file")))
        assert await collection.load_derived(("census_tracts", 3, 12, 1, 1)) is None

    async def test_s3_no_such_key_is_a_miss(self) -> None:
        error = RuntimeError("client error")
        error.response = {"Error": {"Code": "NoSuchKey"}}  # type: ignore[attr-defined]
        collection = self._collection_over(self._FailingStore(error))
        assert await collection.load_derived(("census_tracts", 3, 12, 1, 1)) is None

    async def test_permission_error_propagates(self) -> None:
        error = RuntimeError("access denied")
        error.response = {"Error": {"Code": "AccessDenied"}}  # type: ignore[attr-defined]
        collection = self._collection_over(self._FailingStore(error))
        with pytest.raises(RuntimeError, match="access denied"):
            await collection.load_derived(("census_tracts", 3, 12, 1, 1))

    async def test_connection_failure_propagates(self) -> None:
        collection = self._collection_over(self._FailingStore(ConnectionError("no route to host")))
        with pytest.raises(ConnectionError):
            await collection.load_derived(("census_tracts", 3, 12, 1, 1))


class TestSerialization:
    def test_round_trips_a_payload_containing_the_separator(self, tmp_path: Path) -> None:
        """MVT is protobuf and may contain the separator byte anywhere.

        an unbounded split would truncate the payload at whatever byte
        happened to match, producing a tile that decodes to garbage rather
        than failing loudly.
        """
        collection, _ = _make_collection(tmp_path)
        row = {"layer": "census_tracts", "version": 3, "z": 12, "x": 812, "y": 1620, "mvt": b"\x1a\x1f\x1f\x00mvt"}
        assert collection.deserialize(collection.serialize(row)) == row

    def test_round_trips_an_empty_payload(self, tmp_path: Path) -> None:
        collection, _ = _make_collection(tmp_path)
        row = {"layer": "l", "version": 1, "z": 0, "x": 0, "y": 0, "mvt": b""}
        assert collection.deserialize(collection.serialize(row)) == row


class TestColumnsWhole:
    """the whole-column readers agree with the row-at-a-time ones they replace."""

    def test_wkb_geometries_read_as_decode_geometry_does(self) -> None:
        box = Polygon([(0, 0), (1, 0), (1, 1)])
        values = [box.wkb, b"\x01junk", b"", None, Polygon().wkb]
        read = wkb_geometries(pa.table({"g": pa.array(values, pa.binary())}), "g")
        assert [shape is not None and shape.equals(box) for shape in read.shapes] == [True, False, False, False, False]
        assert read.undecodable.tolist() == [False, True, False, False, False]

    def test_point_geometries_read_as_point_geometry_does(self) -> None:
        table = pa.table({"lon": ["-112.5", " 3 ", "west", None, "1"], "lat": [33.4, 1.0, 2.0, 3.0, None]})
        read = point_geometries(table, "lon", "lat")
        assert [(s.x, s.y) if s is not None else None for s in read.shapes] == [
            (-112.5, 33.4),
            (3.0, 1.0),
            None,
            None,
            None,
        ]
        assert read.undecodable.tolist() == [False, False, True, False, False]

    def test_wkb_bounds_are_null_where_nothing_decodes(self) -> None:
        box = Polygon([(-1, -2), (3, -2), (3, 4)])
        table = pa.table({"g": pa.array([box.wkb, b"\x01junk", None, Polygon().wkb], pa.binary())})
        assert wkb_bounds(table, "g").to_pydict() == {
            "min_lon": [-1.0, None, None, None],
            "min_lat": [-2.0, None, None, None],
            "max_lon": [3.0, None, None, None],
            "max_lat": [4.0, None, None, None],
        }
        assert wkb_bounds(table, "absent").column_names == list(BOUNDS_COLUMNS)

    def test_point_bounds_need_both_coordinates_as_finite_numbers(self) -> None:
        table = pa.table({"lon": ["1.5", "west", None, "inf", "2"], "lat": [2.5, 1.0, 1.0, 1.0, 3.0]})
        found = point_bounds(table, "lon", "lat")
        assert found.column("min_lon").to_pylist() == [1.5, None, None, None, 2.0]
        assert found.column("max_lat").to_pylist() == [2.5, None, None, None, 3.0]
        assert found.schema.types == [pa.float64()] * 4

    def test_a_layer_s_bounds_of_reads_its_own_geometry_columns(self) -> None:
        box = Polygon([(-1, -2), (3, -2), (3, 4)])
        table = pa.table({"g": [box.wkb], "x": [5.0], "y": [6.0]})
        wkb_layer = _tracts_layer(geometry_column="g")
        point_layer = _tracts_layer(geometry_column=None, longitude_column="x", latitude_column="y")
        assert wkb_layer.bounds_of(table).to_pylist() == [
            {"min_lon": -1.0, "min_lat": -2.0, "max_lon": 3.0, "max_lat": 4.0}
        ]
        assert point_layer.bounds_of(table).to_pylist() == [
            {"min_lon": 5.0, "min_lat": 6.0, "max_lon": 5.0, "max_lat": 6.0}
        ]


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
class TestTheLoopWaitsOnly:
    async def test_a_tile_build_holds_no_turn_of_the_loop(self, tmp_path: Path) -> None:
        """Flips if a tile's CPU (decoding, simplifying, projecting and encoding 3,000 polygons) runs on the event
        loop: built on the loop it held one turn about 13 ms (columns) to far more (a row at a time); in a worker
        process no turn of the loop passes 5 ms of its thread's CPU (the loop serialises the rows and waits)."""
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        step = (bounds.max_lon - bounds.min_lon) / 60
        rows = [
            _tract_row(f"t{n}", lon=bounds.min_lon + (n % 55) * step, lat=bounds.min_lat + (n // 55) * step / 2)
            for n in range(3_000)
        ]
        collection, _ = _make_collection(tmp_path, rows=rows)
        # the first build starts the pool's processes; the one measured runs in a started worker
        await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        with turn_holds() as holds:
            built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))
        assert built is not None
        assert len(mapbox_vector_tile.decode(built["mvt"])["census_tracts"]["features"]) == 3_000
        longest, what = max(holds)
        assert longest < 0.005, f"a turn of the loop held {longest * 1000:.1f} ms of CPU during a tile build: {what}"


def _runs(work: str, where: str) -> float:
    """the current value of ``geo_worker_runs_total`` for a kind of work and where it ran."""
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value("geo_worker_runs_total", {"work": work, "where": where}) or 0.0


def _plain_bytes(value: Any) -> int:
    """the most bytes any one bytes value inside ``value`` (nested tuples and lists) holds."""
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, (tuple, list)):
        return max((_plain_bytes(item) for item in value), default=0)
    return 0


class TestRowsCrossThroughSharedMemory:
    async def test_a_big_tile_hands_its_rows_over_shared_memory_never_as_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a tile's rows cross to the worker pickled (IPC bytes or the table): 3,000 rows (about a MiB of
        WKB) go as a hand-off's name, no argument of the job holding more than a few bytes."""
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        step = (bounds.max_lon - bounds.min_lon) / 4_000

        def made() -> list[dict[str, Any]]:
            lat = bounds.min_lat + 0.001
            return [_tract_row(f"t{n}", lon=bounds.min_lon + step * n, lat=lat) for n in range(3_000)]

        # 3,000 polygons are the test's setup, and the tile decoded below its check: neither a turn of its loop
        rows = await asyncio.to_thread(made)
        collection, _ = _make_collection(tmp_path, rows=rows)
        crossed: list[tuple[Any, ...]] = []
        real_run = ProcessWorkers.run

        async def _run(self: ProcessWorkers, job: Any, *args: Any, inline: bool = False) -> Any:
            crossed.append(args)
            return await real_run(self, job, *args, inline=inline)

        monkeypatch.setattr(ProcessWorkers, "run", _run)
        before = _runs("tile", "worker")
        built = await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y))

        assert built is not None
        tile_layers = await asyncio.to_thread(mapbox_vector_tile.decode, built["mvt"])
        assert len(tile_layers["census_tracts"]["features"]) == 3_000
        assert _runs("tile", "worker") == before + 1
        assert len(crossed) == 1 and _plain_bytes(crossed[0]) < 64, crossed
        handoff = crossed[0][0]
        assert handoff[2] == ("rows",) and handoff[3] > 3_000 * 90, "the hand-off holds the rows"

    async def test_a_few_rows_build_on_the_loop(self, tmp_path: Path) -> None:
        tile = TileId(z=12, x=812, y=1620)
        bounds = tile_bounds(tile)
        collection, _ = _make_collection(tmp_path, rows=[_tract_row("a", lon=bounds.min_lon, lat=bounds.min_lat)])
        before = _runs("tile", "inline")
        assert await collection.compute(("census_tracts", 3, tile.z, tile.x, tile.y)) is not None
        assert _runs("tile", "inline") == before + 1

    async def test_a_layer_s_own_bounds_read_runs_in_a_worker_any_other_on_a_thread(self) -> None:
        """Flips if geo's own bounds read leaves the worker, or a caller's callable is sent to one (it cannot be)."""
        box = Polygon([(-1, -2), (3, -2), (3, 4)])
        table = pa.table({"geometry_wkb": [box.wkb] * 40, "geoid": [str(n) for n in range(40)]})
        layer = _tracts_layer()
        worker, thread = _runs("bounds", "worker"), _runs("bounds", "thread")

        own = await read_bounds(layer.bounds_of, table)
        theirs = await read_bounds(lambda rows: wkb_bounds(rows, "geometry_wkb"), table)

        assert own.equals(theirs) and own.num_rows == 40
        assert own.column("max_lat").to_pylist() == [4.0] * 40
        assert (_runs("bounds", "worker"), _runs("bounds", "thread")) == (worker + 1, thread + 1)


class TestThroughAFeatureCache:
    """a low-zoom build through a cache-wired collection reads its rectangle once.

    live, a z0 tile through the feature cache was 65,537 loader queries -- one per z8 chunk under
    the world, then the world again -- and a z3 tile 1,025.
    """

    @staticmethod
    def _wired(
        request: pytest.FixtureRequest, tmp_path: Path, *, l1: bool
    ) -> tuple[TileCollection, list[tuple[str, int, BoundingBox]]]:
        calls: list[tuple[str, int, BoundingBox]] = []
        layer = _tracts_layer(minzoom=0)

        async def _loader(name: str, version: int, bounds: BoundingBox) -> pa.Table:
            calls.append((name, version, bounds))
            return pa.Table.from_pylist([_tract_row("a", lon=_PHOENIX_LON, lat=_PHOENIX_LAT)])

        def _bounds_of(rows: pa.Table) -> pa.Table:
            # the whole column at once, as a real layer's extractor does
            boxes = shapely.bounds(shapely.from_wkb(rows.column("geometry_wkb").to_numpy(zero_copy_only=False)))
            return pa.table({name: boxes[:, i] for i, name in enumerate(BOUNDS_COLUMNS)})

        backend: SQLiteBackend | None = None
        if l1:
            metadata = MetaData()
            Table(
                "geo_features_ds_aibotsmap",
                metadata,
                SAColumn("layer", String, primary_key=True),
                SAColumn("source_version", Integer, primary_key=True),
                SAColumn("feature_id", String, primary_key=True),
                info={L1_EVICTION_INFO: TEST_L1_TABLE},
            )
            backend = SQLiteBackend(f"geo_wired_{abs(hash(request.node.nodeid))}")
            backend.initialize(metadata)
        registry = CollectionRegistry()
        registry.configure(l1_backend=backend, l2_client=None, l3_pool=None)
        cache = FeatureCache(
            registry,
            DefaultCoreConfig(),
            None,
            None,
            loader=_loader,
            bounds_of=_bounds_of,
            feature_id_column="geoid",
            cache_scope="ds_aibotsmap",
        )
        collection = TileCollection(
            registry,
            DefaultCoreConfig(),
            None,
            None,
            layers={"census_tracts": layer},
            loader=_loader,
            object_store=FilesystemObjectStore(tmp_path),
            datasource_name="aibotsmap-data",
            cache_scope="ds_aibotsmap",
            feature_caches={"census_tracts": cache},
        )
        return collection, calls

    @pytest.mark.parametrize("l1", [True, False], ids=["with-l1", "without-l1"])
    async def test_a_z0_build_is_one_loader_call(
        self, request: pytest.FixtureRequest, tmp_path: Path, l1: bool
    ) -> None:
        collection, calls = self._wired(request, tmp_path, l1=l1)

        built = await collection.compute(("census_tracts", 3, 0, 0, 0))

        assert built is not None
        assert len(calls) == 1, f"a z0 build made {len(calls)} loader calls"
        features = mapbox_vector_tile.decode(built["mvt"])["census_tracts"]["features"]
        assert features[0]["properties"]["count"] == 1
