"""
Geo Clustering Module — DBSCAN with Haversine distance for solar site grouping.

Groups sites by real Earth-surface distance for field service territories,
regional monitoring bundles, and technician assignment.

Uses scikit-learn DBSCAN with metric='haversine' and algorithm='ball_tree'.
Coordinates are converted to radians; eps is expressed as km / Earth radius.
"""

from __future__ import annotations

import structlog

import json
import numpy as np
from sklearn.cluster import DBSCAN

logger = structlog.get_logger(__name__)

# Earth radius in km (standard for haversine calculations)
KMS_PER_RADIAN = 6371.0088

# Default clustering parameters — ~40 mile service radius
DEFAULT_EPS_KM = 64.0  # kilometers (~40 miles)
DEFAULT_MIN_SAMPLES = 2  # isolated sites become noise (-1)

# Path to sites config — local-first (config/sites.json is a CHANGE_ME template)
from core.config_loader import config_path as _config_path

_SITES_PATH = _config_path("sites.json")

def load_sites() -> list[dict]:
    """Load sites from config/sites.json."""
    with open(_SITES_PATH) as f:
        data = json.load(f)
    return data.get("sites", [])

def compute_geo_clusters(
    sites: list[dict],
    eps_km: float = DEFAULT_EPS_KM,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> list[dict]:
    """
    Run DBSCAN with haversine metric on site coordinates.

    Args:
        sites: List of dicts, each with 'id', 'display_name',
               'latitude', 'longitude'. Sites missing coordinates
               are skipped.
        eps_km: Clustering radius in kilometers (default ~40 miles / 64 km).
        min_samples: Minimum sites to form a dense cluster.
                     2+ means isolated sites get cluster_id=-1 (noise).
                     1 forces every site into some cluster.

    Returns:
        List of dicts with:
            site_id, display_name, latitude, longitude,
            cluster_id (int, -1 for noise), cluster_label (str)
    """
    # Filter to sites that have valid coordinates
    geo_sites = [
        s for s in sites
        if s.get("latitude") is not None
        and s.get("longitude") is not None
        and isinstance(s.get("latitude"), (int, float))
        and isinstance(s.get("longitude"), (int, float))
    ]

    if not geo_sites:
        logger.warning("No sites with coordinates found for clustering")
        return []

    # Build coordinate arrays and convert to radians
    coords_deg = np.array(
        [[s["latitude"], s["longitude"]] for s in geo_sites]
    )
    coords_rad = np.radians(coords_deg)

    # Compute eps in radians
    eps = eps_km / KMS_PER_RADIAN

    # Run DBSCAN
    db = DBSCAN(
        eps=eps,
        min_samples=min_samples,
        algorithm="ball_tree",
        metric="haversine",
    ).fit(coords_rad)

    # Build results with human-readable labels
    results = []
    for site, label in zip(geo_sites, db.labels_):
        label_int = int(label)
        if label_int == -1:
            cluster_label = "Isolated"
        else:
            cluster_label = f"Cluster {label_int + 1}"
        results.append(
            {
                "site_id": site["id"],
                "display_name": site.get("display_name", ""),
                "monitoring_system_name": site.get("monitoring_system_name", ""),
                "entity_id": site.get("entity_id", ""),
                "latitude": site["latitude"],
                "longitude": site["longitude"],
                "site_address": site.get("site_address", ""),
                "cluster_id": label_int,
                "cluster_label": cluster_label,
            }
        )

    n_clusters = len(set(db.labels_)) - (1 if -1 in db.labels_ else 0)
    n_noise = list(db.labels_).count(-1)
    logger.info(
        "Geo clustering: %d sites → %d clusters, %d isolated (eps=%.0f km, min_samples=%d)",
        len(geo_sites),
        n_clusters,
        n_noise,
        eps_km,
        min_samples,
    )

    return results

def get_cluster_summary(cluster_results: list[dict]) -> list[dict]:
    """
    Group clustering results by cluster_id and compute summary statistics.

    Returns list sorted by cluster_id (noise/-1 last), each with:
        cluster_id, label, site_count, center_lat, center_lon, sites
    """
    clusters: dict[int, dict] = {}
    for r in cluster_results:
        cid = r["cluster_id"]
        if cid not in clusters:
            clusters[cid] = {
                "id": cid,
                "label": r["cluster_label"],
                "sites": [],
                "lats": [],
                "lons": [],
            }
        clusters[cid]["sites"].append(r)
        clusters[cid]["lats"].append(r["latitude"])
        clusters[cid]["lons"].append(r["longitude"])

    # Sort: real clusters first (by id ascending), then noise (-1) last
    sorted_ids = sorted(
        clusters.keys(),
        key=lambda x: (x == -1, x),
    )

    # Assign synthetic IDs for isolated sites so the frontend can match inverters
    # to their individual cluster cards.  We start from max_real_id + 1 so the IDs
    # don't collide with real DBSCAN cluster IDs.
    max_real_id = max((cid for cid in clusters if cid != -1), default=-1)
    _synthetic_counter = [max_real_id + 1]

    summary = []
    for cid in sorted_ids:
        data = clusters[cid]

        if cid == -1:
            # Isolated sites: one cluster card per site instead of one merged card.
            for site in data["sites"]:
                site_label = _infer_region_name([site]) or site.get("display_name", "Isolated")
                syn_id = _synthetic_counter[0]
                _synthetic_counter[0] += 1
                # Patch the site's cluster_id so the frontend can group it correctly.
                site["cluster_id"] = syn_id
                summary.append(
                    {
                        "cluster_id": syn_id,
                        "label": site_label,
                        "region_hint": site_label,
                        "site_count": 1,
                        "center_lat": round(site["latitude"], 4),
                        "center_lon": round(site["longitude"], 4),
                        "sites": [site],
                    }
                )
        else:
            center_lat = float(np.mean(data["lats"]))
            center_lon = float(np.mean(data["lons"]))
            region_hint = _infer_region_name(data["sites"])
            label = region_hint if region_hint else data["label"]
            summary.append(
                {
                    "cluster_id": cid,
                    "label": label,
                    "region_hint": region_hint,
                    "site_count": len(data["sites"]),
                    "center_lat": round(center_lat, 4),
                    "center_lon": round(center_lon, 4),
                    "sites": data["sites"],
                }
            )

    return summary

def _infer_region_name(sites: list[dict]) -> str:
    """Extract a human-readable region name from site addresses."""
    # Collect city/state from addresses
    cities = set()
    for s in sites:
        addr = s.get("site_address", "")
        if addr:
            # Simple parse: "City, ST" from end of address
            parts = addr.split(",")
            if len(parts) >= 2:
                city = parts[-2].strip()
                state = parts[-1].strip()
                if len(state) <= 3:
                    cities.add(f"{city}, {state}")
                else:
                    cities.add(city)

    if not cities:
        return ""
    if len(cities) == 1:
        return cities.pop()
    # Multiple cities — join with " / "
    return " / ".join(sorted(cities))

def get_site_cluster_map(
    eps_km: float = DEFAULT_EPS_KM,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> dict[str, dict]:
    """
    Build a lookup from site name variants to cluster info.

    Uses get_cluster_summary() so isolated sites (DBSCAN noise, cluster_id=-1)
    each get a unique synthetic cluster_id instead of all sharing -1.

    Returns dict mapping site_id / display_name / monitoring_system_name to:
        {cluster_id, cluster_label}
    """
    sites = load_sites()
    raw_results = compute_geo_clusters(sites, eps_km=eps_km, min_samples=min_samples)
    # get_cluster_summary patches isolated sites with synthetic unique IDs
    summary = get_cluster_summary(raw_results)

    # Build a site_id → patched cluster_id map from the summary
    site_id_to_cluster: dict[str, dict] = {}
    for cl in summary:
        cluster_info = {
            "cluster_id": cl["cluster_id"],
            "cluster_label": cl["label"],
        }
        for site in cl["sites"]:
            site_id_to_cluster[site["site_id"]] = cluster_info

    # Build the full lookup (site_id, display_name, monitoring_system_name)
    lookup: dict[str, dict] = {}
    for r in raw_results:
        cluster_info = site_id_to_cluster.get(r["site_id"], {
            "cluster_id": r["cluster_id"],
            "cluster_label": r["cluster_label"],
        })
        lookup[r["site_id"]] = cluster_info
        if r["display_name"]:
            lookup[r["display_name"]] = cluster_info
        if r.get("monitoring_system_name"):
            lookup[r["monitoring_system_name"]] = cluster_info

    return lookup