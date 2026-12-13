"""
de_audax.py – Scraper für deutsche Brevets (Audax Randonneure Allemagne / ARA).

Quelle (Drupal-Matrixtabelle, server-rendered HTML, UTF-8):
  https://audax-randonneure.de/termine/{year}

Struktur der ersten Tabelle:
  Zeile 0 = Header:  ["ARA", "200 km", "300 km", "400 km", "600 km",
                      "1000 km", "1.200 km und mehr"]
  Zeile 1 = Legende (1 Zelle, A/B/BW/... Erklärung) – überspringen.
  Zeile 2+ = eine Region je Zeile:
      Zelle 0 = Startort/Region (oft mit <a> zur Regional-Club-Seite)
      Zelle 1..6 = Distanzspalten; Zellen enthalten ein oder mehrere Daten.
  Eine zweite Tabelle listet Feiertage – wird ignoriert.

Datumsformate in den Zellen (oft OHNE Trenner verkettet!):
  "TT.MM."      → Jahr = Seitenjahr        (z. B. "13.03.")
  "TT.MM.YY"    → explizites Jahr          (z. B. "29.12.26" = Dez 2026)
  Dahinter/dazwischen Markerbuchstaben (A B BW P F O G R) und "*" (= unsicher).
  Beispiele echter Zellen:
    "17.04.09.06.BW25.09.B26.09.B"   (vier Daten, Marker inline, keine Trenner)
    "14.11.2613.03.25.09."           ("14.11.26" + "13.03." + "25.09.")
    "05.06. F 02.10."                (Marker F zwischen zwei Daten)
    "26.06"                          (fehlender End-Punkt)

Jahr-Disambiguierung: Die zwei Ziffern direkt nach "TT.MM." sind nur dann ein
Jahr, wenn ihnen KEIN Punkt folgt (sonst sind sie der Tag des nächsten Datums).

Ausgabe: ein Event je (Region × Distanz × Datum), nur zukünftig (date_iso >= heute).
Konvention wie die übrigen DE-Scraper: fetch(year) -> list[dict], eine Seite
(/termine/{year}) je Aufruf. Der Orchestrator (update_data.py) ruft DE-Quellen
für [laufendes Jahr, Folgejahr] auf.

Die Seite veröffentlicht nur die laufende/kommende Saison: vergangene Jahre
liefern 403 (unveröffentlicht), künftige vor Anlage 404 – beides wird ruhig
übersprungen (leere Liste, kein Fehler).

Bewusste Abweichung von "Fremdjahre verwerfen": Einträge mit explizitem
Vorjahr ("19.12.26" auf der 2027-Seite = Saisonauftakt im Dezember) werden
BEHALTEN. Die Vorjahresseite ist dann bereits unveröffentlicht (403), diese
Termine stehen also nur hier. Steht derselbe Termin auf zwei Jahresseiten,
dedupliziert update_data.py ihn über die eindeutige Event-URL (Anker).
"""
from __future__ import annotations
import re
import time
from datetime import date, datetime

import requests
from bs4 import BeautifulSoup
from _geocode import geocode

TERMINE_URL = "https://audax-randonneure.de/termine/{year}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; bockwurst-events/2.0; +github.com/stefangriessmann/sport-events)",
}
REQUEST_DELAY = 0.6  # Sekunden vor jedem Seitenabruf

# Distanzspalten in Reihenfolge der Header-Zellen (nach der Namensspalte).
DISTANCE_COLUMNS = [200, 300, 400, 600, 1000, 1200]

WDAY_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag",
           "Freitag", "Samstag", "Sonntag"]

# Region → (Startort für Geocoding, LV-Code). Grob je Region (ein Ort für alle
# Brevets der Region) – reicht für Umkreisfilter/Karte. Wo belegt, ist der Ort
# der tatsächliche Club-Startort (abgeglichen mit den rad-net-Einträgen der
# ARA-Clubs, Dez 2026: Minden, Haltern am See, Treuchtlingen, Kevelaer, Warberg)
# statt der namensgebenden Großstadt (die lag dort 35–72 km daneben).
REGION_INFO: dict[str, tuple[str, str]] = {
    "berlin / brandenburg":  ("Berlin", "BER"),
    "breisgau":              ("Freiburg im Breisgau", "BAD"),
    "bremen":                ("Bremen", "BRE"),
    "dresden":               ("Dresden", "SAC"),
    "emsland":               ("Lingen (Ems)", "NDS"),
    "hamburg":               ("Hamburg", "HAM"),
    "mittelhessen":          ("Gießen", "HES"),
    "münchen / oberbayern":  ("München", "BAY"),
    "muenchen / oberbayern": ("München", "BAY"),
    "niederrhein":           ("Kevelaer", "NRW"),
    "nordbayern":            ("Treuchtlingen", "BAY"),
    "ostfalen":              ("Warberg", "NDS"),
    "rheinland":             ("Köln", "NRW"),
    "ruhrgebiet":            ("Essen", "NRW"),
    "leipzig":               ("Leipzig", "SAC"),
    "schleswig-holstein":    ("Kiel", "SCH"),
    "schönbuch":             ("Tübingen", "WÜR"),
    "schoenbuch":            ("Tübingen", "WÜR"),
    "weserbergland":         ("Hameln", "NDS"),
    "weser-leinebergland":   ("Minden", "NRW"),
    "westfalen":             ("Haltern am See", "NRW"),
}

# Ein Datum: Tag.Monat, optional .Jahr (2-stellig, NICHT von einem Punkt gefolgt –
# sonst wäre es der Tag des nächsten Datums), optional nachgestellter Punkt.
DATE_RE = re.compile(r"(\d{2})\.(\d{2})(?:\.(\d{2})(?!\.))?\.?")


def _norm(text: str) -> str:
    """Whitespace (inkl. \\xa0) normalisieren."""
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _parse_dates(cell_text: str, page_year: int) -> list[str]:
    """Alle Daten einer Distanz-Zelle als ISO-Strings (YYYY-MM-DD) extrahieren.

    Markerbuchstaben (A/B/BW/P/F/O/G/R) und '*' werden ignoriert; '*' (= unsicher)
    führt NICHT zum Verwerfen. Ungültige Kalenderdaten werden übersprungen.
    """
    out: list[str] = []
    flat = (cell_text or "").replace("\xa0", " ")
    for m in DATE_RE.finditer(flat):
        dd, mm, yy = m.group(1), m.group(2), m.group(3)
        year = 2000 + int(yy) if yy else page_year
        try:
            iso = date(year, int(mm), int(dd)).isoformat()
        except ValueError:
            continue  # z. B. 31.02. – unplausibel, überspringen
        out.append(iso)
    return out


def _region_coords(region: str) -> tuple[dict, str]:
    """(coords, lv) für eine Region. Nutzt REGION_INFO; Fallback: Geocoding des
    ersten Namenssegments. geocode() cached erfolgreiche Treffer in geocache.json."""
    key = _norm(region).lower()
    if key in REGION_INFO:
        city, lv = REGION_INFO[key]
        return geocode(city), lv
    # Fallback: erstes Segment vor '/' oder '-' geocodieren
    first = re.split(r"[/\-]", region)[0].strip()
    return geocode(first or region), ""


def _parse_page(html: str, page_year: int) -> list[dict]:
    """Eine Jahres-Seite parsen → Rohevents (noch ohne Zukunftsfilter)."""
    soup = BeautifulSoup(html, "lxml")
    tables = soup.find_all("table")
    if not tables:
        return []
    table = tables[0]  # erste Tabelle = Brevet-Matrix
    rows = table.find_all("tr")
    if len(rows) < 3:
        return []

    events: list[dict] = []
    coord_cache: dict[str, tuple[dict, str]] = {}  # Region → (coords, lv), 1x je Region

    # Zeile 0 = Header, Zeile 1 = Legende → ab Zeile 2 Regionen.
    for row in rows[2:]:
        cells = row.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        name_cell = cells[0]
        region = _norm(name_cell.get_text(" "))
        if not region:
            continue
        # "Feiertage ..."-Zeilen o. Ä. abfangen
        if "feiertag" in region.lower():
            continue

        a = name_cell.find("a")
        region_link = a.get("href") if a and a.get("href") else None

        if region not in coord_cache:
            coord_cache[region] = _region_coords(region)
        coords, lv = coord_cache[region]

        # Distanzspalten
        for idx, dist in enumerate(DISTANCE_COLUMNS):
            col = idx + 1  # +1 wegen Namensspalte
            if col >= len(cells):
                break
            # <br> als Trenner sichern (hilft, schadet nie – Regex kommt auch ohne aus)
            cell = cells[col]
            for br in cell.find_all("br"):
                br.replace_with(" ")
            cell_text = cell.get_text(" ")

            for iso in _parse_dates(cell_text, page_year):
                d = datetime.strptime(iso, "%Y-%m-%d").date()
                datum = f"{d.day:02d}.{d.month:02d}.{d.year}"
                wochentag = WDAY_DE[d.weekday()]
                base = region_link or TERMINE_URL.format(year=page_year)
                # Eindeutige URL je Event: verhindert, dass die url-Dedup in
                # update_data alle Brevets einer Region auf eines zusammenfasst,
                # und dedupt zugleich {year}/{year+1}-Doppelungen sauber.
                url = f"{base}#brevet-{dist}km-{iso}"
                events.append({
                    "art":          "Brevet",
                    "datum":        datum,
                    "datum_end":    None,
                    "wochentag":    wochentag,
                    "date_iso":     iso,
                    "date_iso_end": None,
                    "km":           dist,
                    "lat":          coords["lat"],
                    "lon":          coords["lon"],
                    "titel":        f"Brevet {dist} km – {region}",
                    "ort":          region,
                    "plz":          "",
                    "strecken":     f"{dist} km",
                    "verein":       "",
                    "lv":           lv,
                    "country":      "DE",
                    "url":          url,
                    "serie":        "Audax/ARA",
                })
    return events


def fetch(year: int) -> list[dict]:
    """Deutsche Brevets von audax-randonneure.de/termine/{year}.

    Nur zukünftige Events (date_iso >= heute). Robust: ist die Seite nicht
    veröffentlicht (403/404) oder nicht erreichbar, kommt eine leere Liste
    zurück – der Scraper leert nie das radsport-de-Bündel.
    """
    today = date.today().isoformat()
    url = TERMINE_URL.format(year=year)
    print(f"[audax] Fetching Brevets {year} ...")

    time.sleep(REQUEST_DELAY)  # höflich; Orchestrator ruft Jahr + Folgejahr direkt nacheinander
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        # Erwartete Zustände, kein Fehler: vergangene Saisonseiten sind
        # unveröffentlicht (403), künftige noch nicht angelegt (404).
        if r.status_code in (403, 404):
            print(f"  {url}: nicht veröffentlicht (HTTP {r.status_code}) – übersprungen")
            return []
        r.raise_for_status()
        r.encoding = r.encoding or "utf-8"  # Server deklariert UTF-8
        raw = _parse_page(r.text, year)
        print(f"  {url}: {len(raw)} Brevet-Termine (roh)")
    except Exception as e:
        print(f"  Error fetching {url}: {e}")
        return []

    # Zukunftsfilter + Dedup innerhalb der Seite (z. B. "29.05.|29.05.R" =
    # zwei Varianten am selben Tag/derselben Distanz → ein Eintrag).
    seen: set[str] = set()
    events: list[dict] = []
    skipped_no_geo = 0
    for ev in raw:
        if ev["date_iso"] < today:
            continue
        if ev["url"] in seen:
            continue
        seen.add(ev["url"])
        if ev["lat"] is None or ev["lon"] is None:
            skipped_no_geo += 1
        events.append(ev)

    events.sort(key=lambda e: e["date_iso"])
    print(f"  {len(events)} zukünftige Brevets (Germany only)")
    if skipped_no_geo:
        print(f"  {skipped_no_geo} ohne Koordinaten (werden zentral in update_data verworfen)")
    return events


if __name__ == "__main__":
    # Wie der Orchestrator: laufendes Jahr + Folgejahr
    y = date.today().year
    evs = fetch(y) + fetch(y + 1)
    print(f"\nTOTAL: {len(evs)} events")
    for e in evs[:8]:
        print(f"  {e['date_iso']}  {e['titel']:40}  {e['lat']},{e['lon']}  {e['url']}")
