#!/usr/bin/env python3
"""
===============================================================================
GUIDA RAPIDA ALL'USO — tools/reset_reports.py
===============================================================================
Utility lato operatore/demo per preparare rapidamente l'ambiente di test:

1. Svuota SOLO la collezione `price_reports` su Firestore (lasciando intatti
   tutti i supermercati in `stores`, sia Cosenza sia Milano):
     python3 tools/reset_reports.py

2. Anteprima di quanti documenti verrebbero eliminati (`--dry-run`):
     python3 tools/reset_reports.py --dry-run

3. (Opzionale — Test Context-Aware "Sei vicino a...")
   Crea un supermercato temporaneo alle coordinate GPS in cui ti trovi ora,
   così il banner Context-Aware della Home diventa subito verde ("Sei vicino a..."):
     python3 tools/reset_reports.py --add-nearby-store 39.3550 16.2260 --name "Conad Campus UNICAL"
     python3 tools/reset_reports.py --add-nearby-store 39.3640 16.2250 --name "Conad Campus UNICAL"

   Per rimuovere il supermercato temporaneo a fine demo:
     python3 tools/reset_reports.py --remove-nearby-store
===============================================================================
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

TEMP_STORE_ID = "cs_demo_nearby_store"


def detect_project_id(explicit_project_id: str | None = None) -> str:
    if explicit_project_id:
        return explicit_project_id.strip()

    options_path = Path("lib/firebase_options.dart")
    if not options_path.exists():
        raise FileNotFoundError(
            "File lib/firebase_options.dart non trovato e --project-id non specificato."
        )

    content = options_path.read_text(encoding="utf-8")
    match = re.search(r'''projectId:\s*['"]([^'"]+)['"]''', content)
    if not match:
        raise ValueError("Impossibile estrarre projectId da lib/firebase_options.dart.")
    return match.group(1)


def delete_all_price_reports(project_id: str, dry_run: bool = False) -> int:
    base_url = (
        f"https://firestore.googleapis.com/v1/projects/{project_id}"
        "/databases/(default)/documents/price_reports"
    )
    total_deleted = 0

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
                print(f"  [DRY-RUN] Eliminerebbe price_reports/{doc_id}")
                total_deleted += 1
                continue

            del_url = f"https://firestore.googleapis.com/v1/{doc_name}"
            del_req = urllib.request.Request(del_url, method="DELETE")
            with urllib.request.urlopen(del_req, timeout=15):
                pass
            total_deleted += 1
            print(f"  [DEL] price_reports/{doc_id}")

        if dry_run:
            break

    return total_deleted


def upsert_nearby_store(project_id: str, lat: float, lng: float, name: str) -> None:
    url = (
        f"https://firestore.googleapis.com/v1/projects/{project_id}"
        f"/databases/(default)/documents/stores/{TEMP_STORE_ID}"
    )
    payload = json.dumps(
        {
            "fields": {
                "name": {"stringValue": name},
                "lat": {"doubleValue": float(lat)},
                "lng": {"doubleValue": float(lng)},
            }
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="PATCH",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15):
        pass
    print(f"[OK] Supermercato demo '{name}' ({lat}, {lng}) salvato in stores/{TEMP_STORE_ID}")


def remove_nearby_store(project_id: str) -> None:
    url = (
        f"https://firestore.googleapis.com/v1/projects/{project_id}"
        f"/databases/(default)/documents/stores/{TEMP_STORE_ID}"
    )
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
        print(f"[OK] Rimosso stores/{TEMP_STORE_ID}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"[INFO] Nessun stores/{TEMP_STORE_ID} da rimuovere.")
        else:
            raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reset pulito di `price_reports` su Firestore (preservando `stores`)."
    )
    parser.add_argument("--project-id", help="Firebase projectId (opzionale)")
    parser.add_argument("--dry-run", action="store_true", help="Mostra cosa verrebbe eliminato")
    parser.add_argument(
        "--add-nearby-store",
        nargs=2,
        type=float,
        metavar=("LAT", "LNG"),
        help="Aggiunge un supermercato temporaneo alle coordinate GPS indicate",
    )
    parser.add_argument(
        "--name",
        default="Supermercato Test Vicino",
        help="Nome del supermercato temporaneo (usato con --add-nearby-store)",
    )
    parser.add_argument(
        "--remove-nearby-store",
        action="store_true",
        help="Rimuove il supermercato temporaneo demo_nearby_store",
    )
    args = parser.parse_args()

    try:
        project_id = detect_project_id(args.project_id)
    except Exception as exc:
        print(f"[ERRORE] {exc}", file=sys.stderr)
        return 1

    if args.add_nearby_store:
        lat, lng = args.add_nearby_store
        upsert_nearby_store(project_id, lat, lng, args.name)
        return 0

    if args.remove_nearby_store:
        remove_nearby_store(project_id)
        return 0

    print(f"Progetto Firebase: {project_id}")
    print("Pulizia collezione `price_reports` in corso (`stores` non verrà toccato)...")
    count = delete_all_price_reports(project_id, dry_run=args.dry_run)
    action = "trovati (dry-run)" if args.dry_run else "eliminati"
    print(f"Completato: {count} documenti {action} in `price_reports`.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
