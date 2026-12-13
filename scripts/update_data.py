#!/usr/bin/env python3
"""
update_data.py – Writes event data as external JSON files instead of
                 injecting into index.html.

Usage:
    python scripts/update_data.py [--year YYYY] [--dry-run]

Outputs:
    data/radsport-de.json   – Radsport events (rad-net + radsport-events.de + Audax-Brevets)
    data/triathlon-de.json  – Triathlon events (triathlondeutschland.de)
    data/laufen-de.json     – Laufen events (laufen.run + mammutmarsch)
    data/swim-de.json       – Schwimmen events (manually curated)
    data/meta.json          – {"stand": "DD.MM.YYYY", "counts": {...}}

Adding a new source:
    1. Create  scripts/scrapers/<cc>_<source>.py  with  fetch(year) -> list[dict].
    2. Add it to SOURCES below.  Done.
"""

import sys
import json
import argparse
import pathlib
from datetime import date

# ── Source registry ────────────────────────────────────────────────────────────
# Each entry: (module_path_or_list, output_filename, sport_key)
# module_path may be a string or list – multiple scrapers are merged + deduped.
SOURCES = [
    (["scrapers.de_radnet", "scrapers.de_radsport_events", "scrapers.de_audax"], "radsport-de.json", "rad"),
    ("scrapers.de_triathlonde",                             "triathlon-de.json", "tri"),
    (["scrapers.de_laufen", "scrapers.de_mammutmarsch"],    "laufen-de.json",   "lauf"),
    (["scrapers.gb_cyclinguk", "scrapers.gb_sportive"],     "radsport-gb.json", "rad_gb"),
    # swim-de.json is manually curated – not auto-updated by scrapers
]

# ── Paths ──────────────────────────────────────────────────────────────────────
SCRIPT_DIR    = pathlib.Path(__file__).resolve().parent
DATA_DIR      = SCRIPT_DIR.parent / "data"
APPROVED_PATH = DATA_DIR / "approved_events.json"
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR / "scrapers"))  # _geocode.py lives here


# ── Helpers ────────────────────────────────────────────────────────────────────

def load_existing(filename: str) -> list:
    """Load existing JSON file, return empty list if missing or invalid."""
    path = DATA_DIR / filename
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  WARNING: Could not read {filename}: {e}")
        return []


def dedup(events: list) -> list:
    seen_urls: set = set()
    seen_titledate: set = set()
    result = []
    for ev in events:
        key_url = ev.get("url", "")
        key_td  = (ev.get("titel", ""), ev.get("date_iso", ""))
        if key_url and key_url in seen_urls:
            continue
        if key_td in seen_titledate:
            continue
        if key_url:
            seen_urls.add(key_url)
        seen_titledate.add(key_td)
        result.append(ev)
    return result


def _norm_pc(pc):
    return (pc or "").replace(" ", "").upper()


def _title_tokens(t):
    import re as _re
    stop = {"2026", "2027", "the", "and", "sportive", "ride", "challenge", "event", "events"}
    return set(w for w in _re.findall(r"[a-z0-9]+", (t or "").lower()) if len(w) > 2 and w not in stop)


def dedup_fuzzy(events: list) -> list:
    """Exakte Dedup + quellenuebergreifende Near-Dups (gleiches Datum + Postcode + Titel-Ueberlappung)."""
    base = dedup(events)
    out = []
    removed = 0
    for ev in base:
        is_dup = False
        for kept in out:
            if ev.get("date_iso") != kept.get("date_iso"):
                continue
            pc1, pc2 = _norm_pc(ev.get("plz")), _norm_pc(kept.get("plz"))
            if not pc1 or pc1 != pc2:
                continue
            t1, t2 = _title_tokens(ev.get("titel")), _title_tokens(kept.get("titel"))
            if not t1 or not t2:
                continue
            union = len(t1 | t2)
            jacc = len(t1 & t2) / union if union else 0
            if jacc >= 0.5 or t1 <= t2 or t2 <= t1:
                is_dup = True
                removed += 1
                break
        if not is_dup:
            out.append(ev)
    if removed:
        print(f"  fuzzy-dedup: {removed} quellenuebergreifende Near-Duplicate entfernt")
    return out


AUDAX_SERIE = "Audax/ARA"   # Markierung der Events aus scrapers/de_audax.py


def _haversine_km(a: dict, b: dict) -> float:
    import math
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp, dl = p2 - p1, math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def _event_distances(ev: dict) -> list:
    """Distanzen (km) eines Events aus km/strecken (Fallback: titel)."""
    import re as _re
    out = []
    if isinstance(ev.get("km"), (int, float)):
        out.append(float(ev["km"]))
    for field in ("strecken", "titel"):
        txt = _re.sub(r"(?<=\d)\.(?=\d{3}\b)", "", str(ev.get(field) or ""))  # "1.200" → "1200"
        txt = _re.sub(r"[\d\s/.,+–-]+\s*hm\b", " ", txt, flags=_re.I)       # Höhenmeter ignorieren
        out += [float(n) for n in _re.findall(r"\d+", txt) if 50 <= int(n) <= 2000]
        if out:
            break
    return out


def dedup_brevets(events: list, radius_km: float = 75.0) -> list:
    """Audax-Brevets verwerfen, die eine andere DE-Quelle schon fuehrt.

    rad-net / radsport-events listen viele ARA-Brevets bereits (eigene Titel/URLs,
    daher greift dedup() nicht). Gleiches Datum + gleiche Distanzklasse
    (Nominal -5 %/+15 %) + Start im Umkreis + art "Brevet" ⇒ dasselbe Event.
    Die Fremdquelle gewinnt (konkreter Startort, PLZ, Detail-/Anmelde-URL,
    Eventname); Audax fuellt nur die Luecken (z. B. Berlin).
    Zuordnung 1:1, naechstgelegenes Paar zuerst: so verdraengen sich zwei
    benachbarte Regionen am selben Tag (Rheinland/Ruhrgebiet) nicht gegenseitig.
    """
    audax = [e for e in events if e.get("serie") == AUDAX_SERIE
             and e.get("lat") is not None and isinstance(e.get("km"), (int, float))]
    others = [e for e in events if e.get("serie") != AUDAX_SERIE
              and e.get("art") == "Brevet" and e.get("lat") is not None and e.get("lon") is not None]
    if not audax or not others:
        return events

    by_date: dict = {}
    for a in audax:
        by_date.setdefault(a.get("date_iso"), []).append(a)

    pairs = []
    for o in others:
        dists = _event_distances(o)
        for a in by_date.get(o.get("date_iso"), []):
            nominal = float(a["km"])
            if not any(0.95 * nominal <= d <= 1.15 * nominal for d in dists):
                continue
            gap = _haversine_km(a, o)
            if gap <= radius_km:
                pairs.append((gap, id(o), id(a)))

    used_o, dropped = set(), set()
    for gap, oid, aid in sorted(pairs):
        if oid in used_o or aid in dropped:
            continue
        used_o.add(oid)
        dropped.add(aid)

    if dropped:
        print(f"  brevet-dedup: {len(dropped)} Audax-Brevet(s) bereits aus anderer Quelle vorhanden → verworfen")
    return [e for e in events if id(e) not in dropped]


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--year",      type=int, default=date.today().year)
    parser.add_argument("--dry-run",   action="store_true")
    parser.add_argument("--no-scrape", action="store_true",
                        help="Skip scrapers – only inject approved_events.json into existing data files.")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    today_fmt = date.today().strftime("%d.%m.%Y")
    today_iso = date.today().isoformat()

    import importlib

    # ── Phase 1: Scraper-Daten sammeln ─────────────────────────────────────────
    # scraped_data: filename → list[dict]
    scraped_data: dict = {}

    if args.no_scrape:
        print("\n── --no-scrape: Scraper übersprungen, nur approved_events.json wird eingemischt ──")
        for _, filename, _ in SOURCES:
            # Bestehende Daten als Basis laden, damit Phase 2 die Freigaben anhängt
            # und der MIN_EVENTS-Guard in Phase 3 nicht blockt.
            scraped_data[filename] = load_existing(filename)
    else:
        for module_path, filename, sport_key in SOURCES:
            modules = [module_path] if isinstance(module_path, str) else module_path

            # Die DE-Scraper sind jahr-gebunden: fetch(year) filtert aufs Zieljahr
            # und verwirft Fremdjahre. Damit die kommende Saison (Folgejahr) jetzt
            # erscheint, rufen wir die DE-Quellen fuer [laufendes Jahr, Folgejahr]
            # (ganzjaehrig, kein Saison-Umschalter) auf und mergen/deduplizieren.
            # GB-Scraper nehmen ohnehin alle Zukunft -> nur einmal (args.year).
            is_de = filename.endswith("-de.json")
            years = [args.year, args.year + 1] if is_de else [args.year]
            print(f"\n── {', '.join(modules)} → {filename}  (Jahre: {', '.join(map(str, years))}) ──────────────────")

            all_events = []
            for mp in modules:
                for yr in years:
                    try:
                        mod   = importlib.import_module(mp)
                        batch = mod.fetch(yr)
                        print(f"  {mp} [{yr}]: {len(batch)} events")
                        all_events.extend(batch)
                    except Exception as e:
                        print(f"  SCRAPER ERROR ({mp} [{yr}]): {e}")

            events = dedup(sorted(all_events, key=lambda e: e.get("date_iso", "")))
            if filename == "radsport-gb.json":
                events = dedup_fuzzy(events)
            scraped_data[filename] = events

    # ── Phase 2: Manuell freigegebene Events einmischen ────────────────────────
    if APPROVED_PATH.exists():
        try:
            approved_raw = json.loads(APPROVED_PATH.read_text(encoding="utf-8"))
            added = 0
            updated = 0

            # Map sport_key → filename
            sport_to_file = {sk: fn for (_, fn, sk) in SOURCES}
            # Also support direct _snapshot key
            snap_to_file = {
                "SNAPSHOT":      "radsport-de.json",
                "TRI_SNAPSHOT":  "triathlon-de.json",
                "LAUF_SNAPSHOT": "laufen-de.json",
                "SWIM_SNAPSHOT": "swim-de.json",
            }

            for ev in approved_raw:
                # Determine target file
                snap    = ev.get("_snapshot", "SNAPSHOT")
                sport   = ev.get("_sport", "")
                filename = sport_to_file.get(sport) or snap_to_file.get(snap, "radsport-de.json")

                ev_iso = ev.get("date_iso", "")
                if ev_iso < today_iso:
                    continue  # skip past events

                ev_clean = {k: v for k, v in ev.items() if not k.startswith("_")}

                # Geocode if ort/plz is set but lat/lon are missing
                if not ev_clean.get("lat") and (ev_clean.get("plz") or ev_clean.get("ort")):
                    try:
                        from _geocode import geocode_plz as _gp, geocode as _gc
                        _coords = _gp(ev_clean["plz"]) if ev_clean.get("plz") else {"lat": None, "lon": None}
                        if _coords["lat"] is None and ev_clean.get("ort"):
                            _coords = _gc(ev_clean["ort"])
                        if _coords["lat"] is not None:
                            ev_clean["lat"] = _coords["lat"]
                            ev_clean["lon"] = _coords["lon"]
                    except Exception as _ge:
                        print(f"  [geocode approved] {ev_clean.get('titel','?')}: {_ge}")

                events_list = scraped_data.setdefault(filename, [])
                url = ev_clean.get("url", "")
                td  = (ev_clean.get("titel", ""), ev_clean.get("date_iso", ""))
                match = next((e for e in events_list
                              if (url and e.get("url") == url)
                              or (e.get("titel"), e.get("date_iso")) == td), None)
                if match is None:
                    events_list.append(ev_clean)
                    added += 1
                else:
                    # Manuell gepflegte (freigegebene) Werte sind maßgeblich:
                    # nicht-leere Felder aus approved_events.json überschreiben den
                    # bestehenden (ggf. gescrapten) Eintrag. So wirkt Nachbearbeiten
                    # per approved_events.json / erneuter Freigabe auch auf bereits
                    # vorhandene Events.
                    for _k, _v in ev_clean.items():
                        if _v not in (None, "", []):
                            match[_k] = _v
                    updated += 1

            if added or updated:
                print(f"\n── Manuell freigegebene Events: {added} neu, {updated} aktualisiert ──")
                # Re-sort after adding
                for fn in scraped_data:
                    scraped_data[fn].sort(key=lambda e: e.get("date_iso", ""))
        except Exception as e:
            print(f"\n  WARNING: approved_events.json konnte nicht geladen werden: {e}")

    # ── Phase 3: Schwellenwert-Schutz & Ausgabe ────────────────────────────────
    MIN_EVENTS = {
        "radsport-de.json":  50,
        "triathlon-de.json": 20,
        "laufen-de.json":    20,
        "radsport-gb.json":  15,
        "swim-de.json":       0,  # manually curated, no minimum
    }

    counts = {}
    changed_files = []

    for _, filename, sport_key in SOURCES:
        events = scraped_data.get(filename, [])
        existing = load_existing(filename)
        is_de = filename.endswith("-de.json")

        # DE saisontauglich: nur zukuenftige Termine behalten UND die bereits
        # erfassten Zukunfts-Events der bestehenden Datei hineinmischen (dedupe).
        # Damit (a) blaeht sich die Datei nicht mit Alt-Terminen auf – sonst
        # blockt der 70%-Schutz unten die saisonale Schrumpfung dauerhaft und
        # neue Jahrgaenge (z. B. 2027) kommen nie hinein – und (b) gehen bereits
        # erfasste Zukunfts-Termine nicht verloren, wenn ein Scraper sie in
        # diesem Lauf mal nicht liefert (z. B. rad-net = 0). Vergleichsbasis fuer
        # den Ausfall-Schutz sind dann die Zukunfts-Events der bestehenden Datei
        # (nicht die aufgeblaehte Gesamtzahl). GB bleibt unveraendert
        # (GB-Scraper nehmen ohnehin alle Zukunft).
        if is_de:
            existing_future = [e for e in existing
                               if (e.get("date_iso") or "") >= today_iso]
            events = dedup(sorted(
                [e for e in events if (e.get("date_iso") or "") >= today_iso] + existing_future,
                key=lambda e: e.get("date_iso", "")))
            guard_base = len(existing_future)
        else:
            guard_base = len(existing)

        # Audax-Brevets, die rad-net/radsport-events schon fuehren, verwerfen.
        # Bewusst NACH dem existing_future-Merge: so kommt ein Duplikat auch dann
        # nicht zurueck, wenn eine Quelle einen Termin mal einen Lauf nicht liefert.
        if filename == "radsport-de.json":
            events = dedup_brevets(events)

        # Datenqualität (zentral, alle Quellen): Events ohne Koordinaten oder
        # ohne Ort verwerfen. Ein ortsbasierter Guide (Umkreisfilter, Karte)
        # kann sie nicht nutzen, und die E2E-Daten-Vollständigkeitstests
        # verlangen lückenlose lat/lon und ort. Fängt ungeocodebare Ausreißer
        # aus JEDEM Scraper ab (nicht nur radsport-events.de).
        _before_geo = len(events)
        events = [e for e in events
                  if e.get("lat") is not None and e.get("lon") is not None
                  and (e.get("ort") or "").strip()]
        if len(events) < _before_geo:
            print(f"  {filename}: {_before_geo - len(events)} Event(s) ohne Koordinaten/Ort verworfen.")

        min_req = MIN_EVENTS.get(filename, 10)

        if len(events) < min_req:
            print(f"\n  {filename}: Nur {len(events)} Events (min {min_req}) – bestehende Daten bleiben.")
            counts[sport_key] = len(existing)
            continue

        # 70%-Schutz gegen Scraper-Ausfaelle (DE: Zukunft-zu-Zukunft verglichen).
        if guard_base >= min_req and len(events) < 0.70 * guard_base:
            print(f"\n  ⚠️  {filename}: Neuer Count {len(events)} < 70% der Vergleichsbasis {guard_base} → NICHT überschrieben.")
            counts[sport_key] = len(existing)
            continue

        counts[sport_key] = len(events)
        print(f"\n  {filename}: {len(events)} Events")

        if not args.dry_run:
            (DATA_DIR / filename).write_text(
                json.dumps(events, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8"
            )
            changed_files.append(filename)

    # ── Phase 4: Vergangene Events aus ALLEN Dateien entfernen ─────────────────
    # Unabhaengig vom Scraper-Erfolg: ein ortsbasierter, zukunftsgerichteter Guide
    # zeigt keine vergangenen Termine. Das haelt auch eingefrorene Dateien sauber
    # (z. B. radsport-de, wenn die Scraper mal nichts liefern und Phase 3 die
    # bestehende Datei behaelt) und erfuellt den E2E-Test „Keine Events in der
    # Vergangenheit". Setzt zugleich die finalen counts je Datei.
    all_files = [fn for (_, fn, _) in SOURCES] + ["swim-de.json"]
    file_to_sport = {fn: sk for (_, fn, sk) in SOURCES}
    file_to_sport["swim-de.json"] = "swim"
    for filename in all_files:
        current = load_existing(filename)
        future = [e for e in current if e.get("date_iso", "9999") >= today_iso]
        counts[file_to_sport[filename]] = len(future)
        if len(future) < len(current):
            print(f"\n  {filename}: {len(current) - len(future)} vergangene(s) Event(s) entfernt.")
            if not args.dry_run:
                (DATA_DIR / filename).write_text(
                    json.dumps(future, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8"
                )
                if filename not in changed_files:
                    changed_files.append(filename)

    # ── Phase 5: meta.json schreiben ──────────────────────────────────────────
    meta = {
        "stand": today_fmt,
        "stand_iso": today_iso,
        "counts": counts,
    }

    if not args.dry_run:
        (DATA_DIR / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )
        changed_files.append("meta.json")

    if args.dry_run:
        print(f"\n[dry-run] Würde schreiben: {', '.join(changed_files or ['(nichts)'])}")
        print(f"[dry-run] meta: {meta}")
    else:
        print(f"\nGeschrieben: {', '.join(changed_files) if changed_files else '(nichts geändert)'}")
        print(f"Stand: {today_fmt}")


if __name__ == "__main__":
    main()
