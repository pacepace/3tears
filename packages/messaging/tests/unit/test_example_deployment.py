"""the example deployment is one a plain cluster takes: two pods that survive a drained node, no root, nothing written to the image."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from threetears.messaging.service.buckets import BUCKETS
from threetears.messaging.service.settings import ServiceSettings

_FILE = Path(__file__).parents[4] / "services" / "messaging" / "deployment.yaml"


@pytest.fixture(scope="module")
def parts() -> dict[str, Any]:
    """each part by its kind."""
    return {part["kind"]: part for part in yaml.safe_load_all(_FILE.read_text())}


def test_its_parts_are_there_and_name_each_other(parts: dict[str, Any]) -> None:
    assert set(parts) == {"ConfigMap", "Deployment", "PodDisruptionBudget", "Service", "Ingress"}
    spec = parts["Deployment"]["spec"]
    labels = spec["template"]["metadata"]["labels"]
    assert spec["replicas"] == 2
    for selector in (
        spec["selector"]["matchLabels"],
        parts["Service"]["spec"]["selector"],
        parts["PodDisruptionBudget"]["spec"]["selector"]["matchLabels"],
    ):
        assert selector == labels
    assert parts["PodDisruptionBudget"]["spec"]["minAvailable"] < spec["replicas"]
    [rule] = parts["Ingress"]["spec"]["rules"]
    backend = rule["http"]["paths"][0]["backend"]["service"]
    assert backend == {"name": parts["Service"]["metadata"]["name"], "port": {"name": "http"}}
    # no controller, issuer or registry of one cluster's
    assert "ingressClassName" not in parts["Ingress"]["spec"]
    assert "annotations" not in parts["Ingress"]["metadata"]


def test_every_bucket_is_listed_for_who_has_to_grant_it() -> None:
    """by its name, with its stream, its limit and its setting."""
    listed = (_FILE.parent / "README.md").read_text()
    for bucket, made in BUCKETS.items():
        row = f"| `<ns>-{made.name}` | `KV_<ns>-{made.name}` | {made.max_bytes} | `{bucket.upper()}` |"
        assert row in listed
    assert f"{sum(made.max_bytes for made in BUCKETS.values()) / 1024 / 1024:g} MiB" in listed


def test_its_pods_have_no_root_and_keep_to_limits(parts: dict[str, Any]) -> None:
    pod = parts["Deployment"]["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"] is True and pod["securityContext"]["runAsUser"] > 0
    volumes = {volume["name"] for volume in pod["volumes"]}
    [migrate], [serve] = pod["initContainers"], pod["containers"]
    assert migrate["args"][-1] == "migrate" and migrate["image"] == serve["image"]
    for container in (migrate, serve):
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
        assert set(container["resources"]["limits"]) == {"cpu", "memory"}
        assert {mount["name"] for mount in container["volumeMounts"]} <= volumes
    for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
        assert serve[probe]["httpGet"]["port"] == serve["ports"][0]["name"]


def test_its_settings_are_ones_the_service_starts_with(parts: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    given = dict(parts["ConfigMap"]["data"])
    monkeypatch.setenv("A_SECRET", "x" * 32)
    for name in ("THREETEARS_MESSAGING_DATABASE_REF", "THREETEARS_MESSAGING_TOKEN_SECRET_REF"):
        assert given[name].startswith("k8s://messaging/")
        given[name] = "env://A_SECRET"
    settings = ServiceSettings.read(given)
    assert (
        settings.port == parts["Deployment"]["spec"]["template"]["spec"]["containers"][0]["ports"][0]["containerPort"]
    )
    host = parts["Ingress"]["spec"]["rules"][0]["host"]
    assert settings.public_url == f"https://{host}" and parts["Ingress"]["spec"]["tls"][0]["hosts"] == [host]
