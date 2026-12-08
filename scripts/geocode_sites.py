#!/usr/bin/env python3
"""
Geocode sites from config/sites.json and update coordinates.

Usage:
    python scripts/geocode_sites.py              # Geocode all sites missing lat/lon
    python scripts/geocode_sites.py --force       # Re-geocode all sites
    python scripts/geocode_sites.py --dry-run     # Preview without writing

Requires: pip install geopy
Set env var GOOGLE_API_KEY (or GEOPY_GEOCODER_API_KEY) for Google geocoder,
or it will use Nominatim (free but rate-limited).
"""

import argparse
import json
import os
import sys
import time

def load_sites(path="config/sites.json"):
    with open(path, "r") as f:
        return json.load(f)

def save_sites(sites, path="config/sites.json"):
    with open(path, "w") as f:
        json.dump(sites, f, indent=2)
    print(f"Saved {len(sites)} sites to {path}")

def geocode_address(address, geocoder):
    """Geocode an address using the specified geocoder."""
    try:
        location = geocoder.geocode(address, timeout=10)
        if location:
            return location.latitude, location.longitude
        return None, None
    except Exception as e:
        print(f"  Geocoding error: {e}")
        return None, None

def main():
    parser = argparse.ArgumentParser(description="Geocode sites in config/sites.json")
    parser.add_argument("--force", action="store_true", help="Re-geocode all sites (even those with coordinates)")
    parser.add_argument("--dry-run", action="store_true", help="Preview results without saving")
    parser.add_argument("--config", default="config/sites.json", help="Path to sites.json")
    args = parser.parse_args()

    try:
        from geopy.geocoders import GoogleV3, Nominatim
    except ImportError:
        print("ERROR: geopy not installed. Run: pip install geopy")
        sys.exit(1)

    # Select geocoder
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEOPY_GEOCODER_API_KEY")
    if api_key:
        geocoder = GoogleV3(api_key=api_key)
        print("Using Google Maps geocoder")
    else:
        geocoder = Nominatim(user_agent="sipp-office-manager-geocoder")
        print("Using Nominatim (free, rate-limited). Set GOOGLE_API_KEY for better results.")

    sites = load_sites(args.config)
    updated = 0
    skipped = 0

    for site in sites:
        site_name = site.get("site_name", site.get("name", "Unknown"))
        lat = site.get("lat")
        lon = site.get("lon")
        address = site.get("address", "")

        if lat and lon and not args.force:
            print(f"  SKIP {site_name}: already has coordinates ({lat}, {lon})")
            skipped += 1
            continue

        # Build geocoding query
        query_parts = []
        if address:
            query_parts.append(address)
        else:
            city = site.get("city", "")
            state = site.get("state", "")
            if city:
                query_parts.append(city)
            if state:
                query_parts.append(state)

        if not query_parts:
            # Try just site name
            query_parts.append(site_name)

        query = ", ".join(query_parts)
        print(f"  Geocoding: {site_name} → '{query}'")

        lat_val, lon_val = geocode_address(query, geocoder)

        if lat_val is not None and lon_val is not None:
            print(f"    ✓ Found: ({lat_val:.6f}, {lon_val:.6f})")
            site["lat"] = round(lat_val, 6)
            site["lon"] = round(lon_val, 6)
            updated += 1
        else:
            print("    ✗ Not found")
            if args.force:
                site["lat"] = None
                site["lon"] = None

        # Rate limiting for Nominatim
        if not api_key:
            time.sleep(1.0)

    print(f"\nResults: {updated} updated, {skipped} skipped, {len(sites)} total")

    if args.dry_run:
        print("(dry-run — no changes saved)")
    else:
        save_sites(sites, args.config)
        print("Done! Coordinates saved to config/sites.json")

if __name__ == "__main__":
    main()