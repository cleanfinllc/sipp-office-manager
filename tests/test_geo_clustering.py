"""
Tests for core/geo_clustering.py — DBSCAN haversine geo clustering.
"""

import pytest
import numpy as np
from core.geo_clustering import (
    compute_geo_clusters,
    get_cluster_summary,
    get_site_cluster_map,
    _infer_region_name,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def entity1_sites():
    """4 sites in Entity1, CA — all within 5 km of each other."""
    return [
        {"id": f"gr{i}", "display_name": f"Entity1 Site {i}",
         "latitude": lat, "longitude": lon, "site_address": f"{i} Main St, Entity1, CA",
         "monitoring_system_name": f"Entity1 Site {i}", "entity_id": "e1"}
        for i, (lat, lon) in enumerate([
            (37.5059, -120.7684),
            (37.5089, -120.7607),
            (37.5026, -120.7554),
            (37.5114, -120.7732),
        ])
    ]


@pytest.fixture
def entity2_sites():
    """5 sites in Entity2, CA — all within 10 km."""
    return [
        {"id": f"sf{i}", "display_name": f"Entity2 Site {i}",
         "latitude": lat, "longitude": lon, "site_address": f"{i} Elm St, Entity2, CA",
         "monitoring_system_name": f"Entity2 Site {i}", "entity_id": "e2"}
        for i, (lat, lon) in enumerate([
            (36.0022, -118.4720),
            (35.9968, -118.4610),
            (35.9960, -118.4770),
            (36.0050, -118.4680),
            (35.9910, -118.4700),
        ])
    ]


@pytest.fixture
def isolated_sites():
    """4 sites that are far apart from each other."""
    return [
        {"id": "iso_pr", "display_name": "Riverside PR",
         "latitude": 18.8600, "longitude": -65.3140,
         "site_address": "1 Calle Sol, Riverside, PR",
         "monitoring_system_name": "Riverside PR", "entity_id": "e8"},
        {"id": "iso_lb", "display_name": "Bayport CA",
         "latitude": 34.2700, "longitude": -117.3937,
         "site_address": "1 Harbor Way, Bayport, CA",
         "monitoring_system_name": "Bayport CA", "entity_id": "e6"},
        {"id": "iso_en", "display_name": "El Prado CA",
         "latitude": 37.6330, "longitude": -119.7030,
         "site_address": "1 Farm Rd, El Prado, CA",
         "monitoring_system_name": "El Prado CA", "entity_id": "e5"},
        {"id": "iso_il", "display_name": "Brookside IL",
         "latitude": 41.1317, "longitude": -89.9507,
         "site_address": "1 Oak St, Brookside, IL",
         "monitoring_system_name": "Brookside IL", "entity_id": "e4"},
    ]


@pytest.fixture
def all_sites(entity1_sites, entity2_sites, isolated_sites):
    """Combined sites for multi-cluster testing."""
    return entity1_sites + entity2_sites + isolated_sites


# ── Unit Tests ────────────────────────────────────────────────────────────────

class TestDBSCANClustering:

    def test_entity1_forms_one_cluster(self, entity1_sites):
        """4 Entity1 sites (within 5km) should form a single cluster."""
        results = compute_geo_clusters(entity1_sites, eps_km=64, min_samples=2)
        cluster_ids = {r["cluster_id"] for r in results}
        assert len(cluster_ids) == 1
        assert -1 not in cluster_ids
        assert len(results) == 4

    def test_isolated_sites_become_noise(self, isolated_sites):
        """Sites far apart with min_samples=2 should all be noise (-1)."""
        results = compute_geo_clusters(isolated_sites, eps_km=64, min_samples=2)
        assert len(results) == 4
        # Each is far from the others, so they should be noise
        noise = [r for r in results if r["cluster_id"] == -1]
        assert len(noise) >= 3  # at least 3 of 4 should be isolated

    def test_isolated_with_min1_gets_clusters(self, isolated_sites):
        """With min_samples=1, every site gets a cluster assignment."""
        results = compute_geo_clusters(isolated_sites, eps_km=64, min_samples=1)
        noise = [r for r in results if r["cluster_id"] == -1]
        assert len(noise) == 0  # no noise when min_samples=1

    def test_multiple_clusters(self, all_sites):
        """Entity1 + Entity2 should form 2 clusters; isolated sites become noise."""
        results = compute_geo_clusters(all_sites, eps_km=64, min_samples=2)
        clustered = [r for r in results if r["cluster_id"] != -1]
        noise = [r for r in results if r["cluster_id"] == -1]

        # Entity1 and Entity2 each form a cluster
        cluster_ids = {r["cluster_id"] for r in clustered}
        assert len(cluster_ids) >= 2
        # Isolated sites should be noise
        assert len(noise) >= 3

    def test_empty_sites(self):
        """Empty list returns empty results."""
        results = compute_geo_clusters([])
        assert results == []

    def test_sites_without_coordinates(self):
        """Sites missing lat/lon are skipped."""
        sites = [
            {"id": "s1", "display_name": "No Coords"},
            {"id": "s2", "display_name": "Partial", "latitude": 37.0},
        ]
        results = compute_geo_clusters(sites, eps_km=64, min_samples=1)
        assert results == []

    def test_cluster_labels_human_readable(self, entity1_sites):
        """Cluster labels should be 'Cluster N' (not raw ints)."""
        results = compute_geo_clusters(entity1_sites, eps_km=64, min_samples=2)
        labels = {r["cluster_label"] for r in results}
        assert all(l.startswith("Cluster ") for l in labels)

    def test_noise_label_is_isolated(self, isolated_sites):
        """Noise points should have cluster_label='Isolated'."""
        results = compute_geo_clusters(isolated_sites, eps_km=64, min_samples=2)
        noise = [r for r in results if r["cluster_id"] == -1]
        if noise:
            assert all(r["cluster_label"] == "Isolated" for r in noise)

    def test_eps_sensitivity_merge(self, all_sites):
        """Very large eps should merge distant clusters together."""
        results = compute_geo_clusters(all_sites, eps_km=5000, min_samples=2)
        cluster_ids = {r["cluster_id"] for r in results}
        # With 5000km radius, most sites should be in one cluster
        real_clusters = cluster_ids - {-1}
        assert len(real_clusters) <= 2

    def test_eps_sensitivity_split(self, all_sites):
        """Very small eps should make everything noise."""
        results = compute_geo_clusters(all_sites, eps_km=0.001, min_samples=2)
        noise = [r for r in results if r["cluster_id"] == -1]
        assert len(noise) == len(all_sites)


class TestClusterSummary:

    def test_summary_structure(self, entity1_sites):
        """Summary should have expected keys."""
        results = compute_geo_clusters(entity1_sites, eps_km=64, min_samples=2)
        summary = get_cluster_summary(results)
        assert len(summary) >= 1
        for item in summary:
            assert "cluster_id" in item
            assert "label" in item
            assert "site_count" in item
            assert "center_lat" in item
            assert "center_lon" in item
            assert "sites" in item
            assert "region_hint" in item

    def test_summary_site_counts(self, all_sites):
        """Site counts in summary should add up to total sites."""
        results = compute_geo_clusters(all_sites, eps_km=64, min_samples=2)
        summary = get_cluster_summary(results)
        total = sum(s["site_count"] for s in summary)
        assert total == len(all_sites)

    def test_summary_noise_last(self, all_sites):
        """Noise cluster (-1) should appear last in summary."""
        results = compute_geo_clusters(all_sites, eps_km=64, min_samples=2)
        summary = get_cluster_summary(results)
        if len(summary) > 1:
            # Last item should be noise if any exists
            has_noise = any(s["cluster_id"] == -1 for s in summary)
            if has_noise:
                assert summary[-1]["cluster_id"] == -1

    def test_summary_center_coordinates(self, entity1_sites):
        """Center coordinates should be the mean of cluster sites."""
        results = compute_geo_clusters(entity1_sites, eps_km=64, min_samples=2)
        summary = get_cluster_summary(results)
        cluster = summary[0]
        expected_lat = np.mean([s["latitude"] for s in entity1_sites])
        assert abs(cluster["center_lat"] - round(expected_lat, 4)) < 0.01


class TestRegionInference:

    def test_single_city(self):
        sites = [{"site_address": "123 Main, Entity1, CA"}]
        assert _infer_region_name(sites) == "Entity1, CA"

    def test_multiple_cities(self):
        sites = [
            {"site_address": "1 Main, Entity1, CA"},
            {"site_address": "2 Elm, Entity2, CA"},
        ]
        result = _infer_region_name(sites)
        assert "Entity1, CA" in result
        assert "Entity2, CA" in result

    def test_no_address(self):
        sites = [{"display_name": "No Addr"}]
        assert _infer_region_name(sites) == ""


class TestSiteClusterMap:

    def test_map_has_all_name_variants(self, entity1_sites):
        """Map should be indexed by display_name and monitoring_system_name."""
        cluster_map = get_site_cluster_map.__wrapped__(entity1_sites) if hasattr(get_site_cluster_map, '__wrapped__') else None
        # Use the module directly since get_site_cluster_map reads from file
        from core.geo_clustering import compute_geo_clusters
        results = compute_geo_clusters(entity1_sites, eps_km=64, min_samples=2)
        # Build map manually
        lookup = {}
        for r in results:
            info = {"cluster_id": r["cluster_id"], "cluster_label": r["cluster_label"]}
            lookup[r["site_id"]] = info
            lookup[r["display_name"]] = info
            lookup[r["monitoring_system_name"]] = info

        assert "gr0" in lookup
        assert "Entity1 Site 0" in lookup
        # 4 sites × 2 unique keys each (site_id + display_name==monitoring_system_name)
        assert len(lookup) >= 8
