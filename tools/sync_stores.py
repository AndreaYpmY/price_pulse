#!/usr/bin/env python3
"""
===============================================================================
GUIDA RAPIDA ALL'USO — tools/sync_stores.py
===============================================================================
Sincronizza l'anagrafica dei supermercati reali da OpenStreetMap (Overpass API
con fallback automatico su Photon) nella collezione `stores` di Firestore,
assegnando ID leggibili con prefisso città (`cs_001`, `rm_001`, `mi_001`, ...).

NOTA SUI DUPLICATI (IDEMPOTENZA):
Lo script ordina alfabeticamente i punti vendita prima di numerarli e usa
richieste HTTP PATCH su `stores/{prefisso}_{numero}`: eseguirlo più volte
sulla stessa città NON crea duplicati, ma aggiorna gli stessi documenti.

COMANDI PRINCIPALI:
1. Import standard Cosenza (cs_001..cs_040, senza cancellare il resto):
     python3 tools/sync_stores.py --city cosenza

2. Reset completo di `stores` + import pulito di Cosenza:
     python3 tools/sync_stores.py --clear --city cosenza

3. Aggiungere altre città (es. Roma -> rm_001..., Milano -> mi_001...):
     python3 tools/sync_stores.py --city roma --limit 25
     python3 tools/sync_stores.py --city milano --limit 25

4. Città personalizzata con coordinate e prefisso su misura:
     python3 tools/sync_stores.py --city rende --prefix rnd --lat 39.365 --lng 16.225 --radius 5000

5. Anteprima a vuoto senza scrivere su Firestore (`--dry-run`):
     python3 tools/sync_stores.py --city cosenza --dry-run

6. Svuotare completamente la collezione `stores` senza reimportare:
     python3 tools/sync_stores.py --clear-only
===============================================================================
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]

PHOTON_API_URL = "https://photon.komoot.io/api/"

CITY_PRESETS: dict[str, dict[str, float | str]] = {
    "cosenza": {"prefix": "cs", "lat": 39.3350, "lng": 16.2450},
    "cs":      {"prefix": "cs", "lat": 39.3350, "lng": 16.2450},
    "roma":    {"prefix": "rm", "lat": 41.9028, "lng": 12.4964},
    "rm":      {"prefix": "rm", "lat": 41.9028, "lng": 12.4964},
    "ro":      {"prefix": "rm", "lat": 41.9028, "lng": 12.4964},
    "milano":  {"prefix": "mi", "lat": 45.4642, "lng": 9.1900},
    "mi":      {"prefix": "mi", "lat": 45.4642, "lng": 9.1900},
    "napoli":  {"prefix": "na", "lat": 40.8518, "lng": 14.2681},
    "torino":  {"prefix": "to", "lat": 45.0703, "lng": 7.6869},
    "bologna": {"prefix": "bo", "lat": 44.4949, "lng": 11.3426},
    "firenze": {"prefix": "fi", "lat": 43.7696, "lng": 11.2558},
}

DEFAULT_RADIUS_M = 15000


def detect_firebase_project_id() -> str:
    """Estrae automaticamente il projectId da lib/firebase_options.dart."""
    candidates = [
        Path("lib/firebase_options.dart"),
        Path(__file__).resolve().parent.parent / "lib" / "firebase_options.dart",
    ]
    for path in candidates:
        if path.is_file():
            content = path.read_text(encoding="utf-8")
            match = re.search(r"projectId:\s*['\"]([^'\"]+)['\"]", content)
            if match:
                return match.group(1)

    raise FileNotFoundError(
        "Impossibile trovare 'projectId' in lib/firebase_options.dart. "
        "Esegui lo script dalla radice del progetto oppure passa --project-id."
    )


def clear_all_stores(project_id: str, dry_run: bool = False) -> int:
    """Elimina tutti i documenti dalla collezione `stores` su Firestore."""
    base_url = (
        f"https://firestore.googleapis.com/v1/projects/{project_id}"
        "/databases/(default)/documents/stores"
    )
    deleted = 0

    while True:
        req = urllib.request.Request(f"{base_url}?pageSize=200", method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        docs = data.get("documents", [])
        if not docs:
            break

        for doc in docs:
            doc_name = doc.get("name", "")
            doc_id = doc_name.split("/")[-1]
            if dry_run:
                print(f"  [DRY-RUN] Eliminerebbe stores/{doc_id}")
                deleted += 1
                continue

            del_url = f"https://firestore.googleapis.com/v1/{doc_name}"
            del_req = urllib.request.Request(del_url, method="DELETE")
            with urllib.request.urlopen(del_req, timeout=15):
                pass
            deleted += 1
            print(f"  [DEL] stores/{doc_id}")

        if dry_run:
            break

    return deleted


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calcola la distanza in metri tra due coordinate GPS."""
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_bounding_box(lat: float, lng: float, radius_m: int) -> tuple[float, float, float, float]:
    """Converte centro + raggio in (south, west, north, east) per query spaziali veloci."""
    lat_delta = radius_m / 111320.0
    lng_delta = radius_m / (111320.0 * max(math.cos(math.radians(lat)), 0.1))
    return (lat - lat_delta, lng - lng_delta, lat + lat_delta, lng + lng_delta)


def fetch_from_overpass(lat: float, lng: float, radius_m: int) -> list[dict]:
    """Interroga Overpass API usando un Bounding Box rapido su node e way."""
    south, west, north, east = compute_bounding_box(lat, lng, radius_m)
    overpass_query = (
        f"[out:json][timeout:15];"
        f"("
        f'node["shop"="supermarket"]({south:.5f},{west:.5f},{north:.5f},{east:.5f});'
        f'way["shop"="supermarket"]({south:.5f},{west:.5f},{north:.5f},{east:.5f});'
        f");"
        f"out center tags;"
    )
    encoded_data = urllib.parse.urlencode({"data": overpass_query}).encode("utf-8")

    raw_data = None
    for endpoint in OVERPASS_ENDPOINTS:
        print(f"  -> Overpass: {endpoint} ...")
        req = urllib.request.Request(
            endpoint,
            data=encoded_data,
            headers={
                "User-Agent": "PricePulse-StoreSync/1.3 (academic-project)",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_data = json.loads(resp.read().decode("utf-8"))
                break
        except Exception as exc:
            print(f"     Non disponibile ({exc})")
            time.sleep(0.5)

    if raw_data is None:
        return []

    seen_coords: set[tuple[str, float, float]] = set()
    stores: list[dict] = []
    for element in raw_data.get("elements", []):
        tags = element.get("tags", {})
        base_name = (tags.get("name") or tags.get("brand") or "").strip()
        if not base_name:
            continue

        el_lat = element.get("lat") or element.get("center", {}).get("lat")
        el_lng = element.get("lon") or element.get("center", {}).get("lon")
        if el_lat is None or el_lng is None:
            continue

        f_lat, f_lng = float(el_lat), float(el_lng)
        if haversine_meters(lat, lng, f_lat, f_lng) > radius_m:
            continue

        street = (tags.get("addr:street") or "").strip()
        display_name = (
            f"{base_name} - {street}"
            if street and street.lower() not in base_name.lower()
            else base_name
        )

        dedup_key = (display_name.lower(), round(f_lat, 4), round(f_lng, 4))
        if dedup_key in seen_coords:
            continue
        seen_coords.add(dedup_key)

        stores.append(
            {
                "name": display_name,
                "lat": f_lat,
                "lng": f_lng,
            }
        )

    return stores


def fetch_from_photon(lat: float, lng: float, radius_m: int) -> list[dict]:
    """Fallback veloce su Photon (indice OSM Komoot) se Overpass è congestionato."""
    print("  -> Fallback su Photon OpenStreetMap API ...")
    search_terms = [
        "supermarket",
        "Conad",
        "Lidl",
        "Eurospin",
        "MD",
        "Coop",
        "Carrefour",
        "Despar",
        "Crai",
        "Penny",
    ]
    seen_ids: set[str] = set()
    stores: list[dict] = []

    for term in search_terms:
        params = urllib.parse.urlencode(
            {
                "q": term,
                "lat": f"{lat:.5f}",
                "lon": f"{lng:.5f}",
                "limit": 30,
            }
        )
        req = urllib.request.Request(
            f"{PHOTON_API_URL}?{params}",
            headers={"User-Agent": "PricePulse-StoreSync/1.3 (academic-project)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            print(f"     Errore Photon per '{term}': {exc}")
            continue

        for feature in data.get("features", []):
            props = feature.get("properties", {})
            coords = feature.get("geometry", {}).get("coordinates", [])
            if len(coords) < 2:
                continue

            if props.get("osm_value") != "supermarket":
                continue

            el_lng, el_lat = float(coords[0]), float(coords[1])
            if haversine_meters(lat, lng, el_lat, el_lng) > radius_m:
                continue

            osm_id = props.get("osm_id")
            base_name = (props.get("name") or "").strip()
            if not osm_id or not base_name:
                continue

            raw_key = f"{props.get('osm_type', 'N')}_{osm_id}"
            if raw_key in seen_ids:
                continue
            seen_ids.add(raw_key)

            street = (props.get("street") or "").strip()
            display_name = (
                f"{base_name} - {street}"
                if street and street.lower() not in base_name.lower()
                else base_name
            )

            stores.append(
                {
                    "name": display_name,
                    "lat": el_lat,
                    "lng": el_lng,
                }
            )

    return stores


def upsert_store_to_firestore(project_id: str, store: dict) -> None:
    """Crea o aggiorna (PATCH idempotente) un documento nella collezione `stores`."""
    url = (
        f"https://firestore.googleapis.com/v1/projects/{project_id}"
        f"/databases/(default)/documents/stores/{store['id']}"
    )
    payload = json.dumps(
        {
            "fields": {
                "name": {"stringValue": store["name"]},
                "lat": {"doubleValue": store["lat"]},
                "lng": {"doubleValue": store["lng"]},
            }
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=payload,
        method="PATCH",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15):
        pass


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sincronizza i supermercati reali da OpenStreetMap su Firebase Firestore con ID leggibili."
    )
    parser.add_argument(
        "--city",
        type=str,
        default="cosenza",
        help="Città preset (es. cosenza, roma, milano, napoli, torino, bologna, firenze) [default: cosenza]",
    )
    parser.add_argument(
        "--prefix",
        type=str,
        default=None,
        help="Prefisso personalizzato per gli ID (es. cs, rm, mi). Se omesso usa quello della città.",
    )
    parser.add_argument("--lat", type=float, default=None, help="Latitudine centro ricerca (sovrascrive --city)")
    parser.add_argument("--lng", type=float, default=None, help="Longitudine centro ricerca (sovrascrive --city)")
    parser.add_argument("--radius", type=int, default=DEFAULT_RADIUS_M, help="Raggio in metri (default: 15000)")
    parser.add_argument("--limit", type=int, default=40, help="Numero massimo di supermercati da importare (default: 40)")
    parser.add_argument("--project-id", type=str, default=None, help="ID progetto Firebase (opzionale)")
    parser.add_argument("--clear", action="store_true", help="Elimina prima tutti i documenti esistenti in `stores`")
    parser.add_argument("--clear-only", action="store_true", help="Elimina tutti i documenti in `stores` ed esce senza importare")
    parser.add_argument("--dry-run", action="store_true", help="Mostra i risultati senza scrivere/cancellare su Firestore")
    args = parser.parse_args()

    try:
        project_id = args.project_id or detect_firebase_project_id()
    except FileNotFoundError as exc:
        print(f"[ERRORE] {exc}", file=sys.stderr)
        return 1

    print(f"Progetto Firebase : {project_id}")

    if args.clear or args.clear_only:
        print("Pulizia collezione `stores` su Firestore in corso...")
        deleted = clear_all_stores(project_id, dry_run=args.dry_run)
        label = "trovati (dry-run)" if args.dry_run else "eliminati"
        print(f"Collezione `stores`: {deleted} documenti {label}.\n")
        if args.clear_only:
            return 0

    city_key = args.city.strip().lower()
    preset = CITY_PRESETS.get(city_key)

    if preset:
        lat = args.lat if args.lat is not None else float(preset["lat"])
        lng = args.lng if args.lng is not None else float(preset["lng"])
        prefix = (args.prefix or str(preset["prefix"])).strip().lower()
    else:
        if args.lat is None or args.lng is None:
            print(
                f"[ERRORE] Città '{args.city}' non nei preset ({', '.join(CITY_PRESETS)}). "
                "Specifica anche --lat e --lng.",
                file=sys.stderr,
            )
            return 1
        lat = args.lat
        lng = args.lng
        prefix = (args.prefix or re.sub(r"[^a-z]", "", city_key)[:2] or "st").lower()

    print(f"Città / Prefisso  : {args.city} -> '{prefix}_001', '{prefix}_002', ...")
    print(f"Area di ricerca   : ({lat}, {lng}) — raggio {args.radius} m")
    print("Ricerca supermercati OpenStreetMap in corso...")

    stores = fetch_from_overpass(lat, lng, args.radius)
    if not stores:
        stores = fetch_from_photon(lat, lng, args.radius)

    if not stores:
        print("[ERRORE] Nessun supermercato recuperato.", file=sys.stderr)
        return 1

    # Ordina alfabeticamente prima di numerare, così cs_001, cs_002... sono ordinati e stabili
    stores.sort(key=lambda s: (s["name"].lower(), s["lat"], s["lng"]))
    if args.limit > 0:
        stores = stores[: args.limit]

    for idx, store in enumerate(stores, start=1):
        store["id"] = f"{prefix}_{idx:03d}"

    print(f"\nTrovati {len(stores)} punti vendita. Sincronizzazione con Firestore:\n")

    synced = 0
    for store in stores:
        if args.dry_run:
            print(f"  [DRY-RUN] {store['id']} -> {store['name']} ({store['lat']:.5f}, {store['lng']:.5f})")
            synced += 1
            continue

        try:
            upsert_store_to_firestore(project_id, store)
            print(f"  [OK] {store['id']} -> {store['name']} ({store['lat']:.5f}, {store['lng']:.5f})")
            synced += 1
        except urllib.error.URLError as exc:
            print(f"  [ERRORE] {store['id']} ({store['name']}): {exc}", file=sys.stderr)

    mode = "anteprima completata" if args.dry_run else "sincronizzati su Firestore"
    print(f"\nRiepilogo: {synced}/{len(stores)} supermercati {mode}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
