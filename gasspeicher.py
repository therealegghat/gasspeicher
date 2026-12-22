#!/usr/bin/env python3
"""
Gasspeicher-Crawler Deutschland
===============================

Holt die täglichen Füllstände der deutschen Gasspeicher von AGSI+ (Gas
Infrastructure Europe, https://agsi.gie.eu) – dieselbe Quelle, die auch die
Bundesnetzagentur nutzt – speichert sie lokal als CSV und erzeugt einen
HTML-Bericht mit dem Vergleich zum Vorjahr und zum Durchschnitt der Vorjahre.

Voraussetzung: kostenloser API-Key von https://agsi.gie.eu/account
(registrieren, dann unter "Account" den Key kopieren). Den Key entweder
  - als Umgebungsvariable AGSI_API_KEY setzen, oder
  - in eine Datei ".env" neben diesem Skript schreiben:  AGSI_API_KEY=dein_key

Ohne Key nutzt das Skript automatisch frei verfügbare Daten:
  - Bundesnetzagentur (CSV-Export): laufendes + voriges Speicherjahr → Vorjahresvergleich
  - NDR-Grafik (Datawrapper): Durchschnitt 2017–2021
Damit reichen die Daten nur bis April des Vorjahres zurück, und es gibt keine TWh-Werte.

Aufruf:
  python3 gasspeicher.py                 # Daten aktualisieren + Bericht
  python3 gasspeicher.py --source frei   # freie Quellen erzwingen (ohne Key)
  python3 gasspeicher.py --ref 2010-2020 # anderer fester Vergleichszeitraum (Standard 2017–2021)
  python3 gasspeicher.py --ref gleitend --years 5   # Durchschnitt der letzten 5 Jahre
  python3 gasspeicher.py --no-fetch      # nur Bericht aus vorhandener CSV
  python3 gasspeicher.py --demo          # Testlauf mit synthetischen Daten

Nur Python-Standardbibliothek; für neue Tagestemperaturen zusätzlich: pip install -r requirements.txt
(ohne die Pakete nutzt das Skript die Werte aus gasspeicher_dwd_tag.csv).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

API_URL = "https://agsi.gie.eu/api"
COUNTRY = "DE"
BASE_DIR = Path(__file__).resolve().parent
CSV_FILE = BASE_DIR / "gasspeicher_de.csv"
HTML_FILE = BASE_DIR / "gasspeicher_bericht.html"
NDR_CSV_FILE = BASE_DIR / "gasspeicher_ndr.csv"
NDR_CHART = "QURq1"  # Datawrapper-Grafik "So voll sind die deutschen Gasspeicher" auf ndr.de
BNETZA_CSV_FILE = BASE_DIR / "gasspeicher_bnetza.csv"
DWD_CSV_FILE = BASE_DIR / "gasspeicher_dwd.csv"
DWD_DAY_CSV_FILE = BASE_DIR / "gasspeicher_dwd_tag.csv"
DWD_DAY_URL = ("https://opendata.dwd.de/climate_environment/CDC/grids_germany/daily/hyras_de/"
               "air_temperature_mean/tas_hyras_1_{y}_v6-1_de.nc")
DWD_DAY_SINCE = dt.date(2015, 10, 1)  # erster Vergleichswinter
DWD_URL = ("https://opendata.dwd.de/climate_environment/CDC/regional_averages_DE/monthly/"
           "air_temperature_mean/regional_averages_tm_{m:02d}.txt")
BNETZA_CSV_URL = ("https://www.bundesnetzagentur.de/SiteGlobals/Functions/SVG/_functions/"
                  "csv_export.html?view=renderCSV&id=870304")  # Grafik "Speicherfüllstand"
DEFAULT_SINCE = dt.date(2015, 1, 1)
FIELDS = ["date", "full", "gasInStorage", "workingGasVolume", "injection", "withdrawal"]


# --------------------------------------------------------------------------- #
# Konfiguration
# --------------------------------------------------------------------------- #
def load_api_key() -> str | None:
    key = os.environ.get("AGSI_API_KEY")
    if key:
        return key.strip()
    env = BASE_DIR / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("AGSI_API_KEY") and "=" in line:
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


# --------------------------------------------------------------------------- #
# Crawler
# --------------------------------------------------------------------------- #
def _num(v) -> float | None:
    if v in (None, "", "-", "n/a"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_page(key: str, start: dt.date, end: dt.date, page: int) -> dict:
    params = {
        "country": COUNTRY,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "page": page,
        "size": 300,
    }
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"x-key": key, "User-Agent": "gasspeicher-crawler/1.0"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if payload.get("error"):
                msg = f"AGSI-Fehler: {payload.get('error')} – {payload.get('message')}"
                # ungültiger Key → sofort abbrechen; sonstige Serverfehler (z. B. "Try/Catch error") wiederholen
                if "denied" in str(payload.get("error")).lower() or attempt == 5:
                    raise RuntimeError(msg)
                wait = 2 ** attempt * 2
                print(f"  {msg}, neuer Versuch in {wait}s …", file=sys.stderr)
                time.sleep(wait)
                continue
            return payload
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                wait = 2 ** attempt * 2
                print(f"  HTTP {e.code}, neuer Versuch in {wait}s …", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except urllib.error.URLError as e:
            wait = 2 ** attempt * 2
            print(f"  Netzwerkfehler ({e.reason}), neuer Versuch in {wait}s …", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError("AGSI-API nicht erreichbar (zu viele Fehlversuche).")


def fetch_range(key: str, start: dt.date, end: dt.date) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    page, last_page = 1, 1
    while page <= last_page:
        payload = fetch_page(key, start, end, page)
        last_page = int(payload.get("last_page") or 1)
        for item in payload.get("data", []):
            day = item.get("gasDayStart")
            if not day:
                continue
            rows[day] = {
                "date": day,
                "full": _num(item.get("full")),
                "gasInStorage": _num(item.get("gasInStorage")),
                "workingGasVolume": _num(item.get("workingGasVolume")),
                "injection": _num(item.get("injection")),
                "withdrawal": _num(item.get("withdrawal")),
            }
        print(f"  Seite {page}/{last_page} geladen ({len(rows)} Tage)")
        page += 1
        time.sleep(1.1)  # API-Limit: max. 60 Anfragen/Minute
    return rows


def load_csv() -> dict[str, dict]:
    if not CSV_FILE.exists():
        return {}
    with CSV_FILE.open(encoding="utf-8") as f:
        return {
            r["date"]: {k: (r[k] if k == "date" else _num(r[k])) for k in FIELDS}
            for r in csv.DictReader(f)
        }


def save_csv(rows: dict[str, dict]) -> None:
    with CSV_FILE.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for day in sorted(rows):
            w.writerow({k: ("" if rows[day][k] is None else rows[day][k]) for k in FIELDS})


def update_data(key: str, since: dt.date) -> dict[str, dict]:
    rows = load_csv()
    today = dt.date.today()
    if rows:
        # die letzten 10 Tage neu laden – AGSI korrigiert Werte nachträglich
        start = max(since, dt.date.fromisoformat(max(rows)) - dt.timedelta(days=10))
    else:
        start = since
    print(f"Lade AGSI+-Daten für {COUNTRY} von {start} bis {today} …")
    # in Jahresblöcken abfragen, damit einzelne Abfragen klein bleiben
    cur = start
    while cur <= today:
        block_end = min(dt.date(cur.year, 12, 31), today)
        rows.update(fetch_range(key, cur, block_end))
        cur = block_end + dt.timedelta(days=1)
    save_csv(rows)
    print(f"{len(rows)} Tage in {CSV_FILE.name} gespeichert.")
    return rows


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (gasspeicher-crawler/1.0)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8")


def fetch_ndr(fetch: bool = True) -> tuple[list[dict], list[int]]:
    """Holt die Daten hinter der NDR-Grafik (Datawrapper, kein API-Key nötig).

    Enthält nur das laufende Jahr und den Durchschnitt 2017–2021 in Prozent –
    keine Vorjahreswerte und keine TWh.
    """
    get = _get
    base = f"https://datawrapper.dwcdn.net/{NDR_CHART}/"
    try:
        if not fetch:
            raise RuntimeError("--no-fetch")
        # die Basis-URL leitet per Meta-Refresh auf die neueste Version um
        m = re.search(rf"{NDR_CHART}/(\d+)/", get(base))
        version = m.group(1) if m else None
        if not version:
            raise RuntimeError("Version der NDR-Grafik nicht gefunden.")
        print(f"Lade NDR-Grafikdaten (Datawrapper {NDR_CHART}, Version {version}) …")
        text = get(f"{base}{version}/dataset.csv")
        NDR_CSV_FILE.write_text(text, encoding="utf-8")
    except (OSError, RuntimeError) as e:
        if not NDR_CSV_FILE.exists():
            raise SystemExit(f"NDR-Daten nicht abrufbar: {e}")
        print(f"NDR-Daten nicht abrufbar ({e}), nutze zwischengespeicherte {NDR_CSV_FILE.name}.", file=sys.stderr)
        text = NDR_CSV_FILE.read_text(encoding="utf-8")

    reader = csv.reader(text.splitlines())
    header = next(reader)
    years = re.search(r"(\d{4})\s*[-–]\s*(\d{4})", header[2])
    ref_years = list(range(int(years.group(1)), int(years.group(2)) + 1)) if years else []
    rows = [{"date": r[0], "full": _num(r[1]), "avg": _num(r[2]),
             "avgSmooth": _num(r[3]) if len(r) > 3 else None} for r in reader if r and r[0]]
    return rows, ref_years


def fetch_dwd(fetch: bool = True) -> dict[tuple[int, int], float]:
    """Monatsmittel der Lufttemperatur für Deutschland (DWD, Gebietsmittel, frei verfügbar).

    Gibt {(Jahr, Monat): °C} zurück. Bei Netzproblemen wird der Zwischenspeicher genutzt.
    """
    temps: dict[tuple[int, int], float] = {}
    if fetch:
        try:
            print("Lade Monatstemperaturen des DWD …")
            for m in range(1, 13):
                raw = urllib.request.urlopen(urllib.request.Request(
                    DWD_URL.format(m=m), headers={"User-Agent": "Mozilla/5.0 (gasspeicher-crawler/1.0)"}),
                    timeout=60).read().decode("latin-1")
                lines = [l for l in raw.splitlines() if ";" in l]
                hdr = [h.strip() for h in lines[0].split(";")]
                ci = hdr.index("Deutschland")
                for l in lines[1:]:
                    parts = l.split(";")
                    if len(parts) > ci and parts[ci].strip():
                        temps[(int(parts[0]), int(parts[1]))] = float(parts[ci])
            with DWD_CSV_FILE.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["jahr", "monat", "temperatur_de"])
                for (y, m), t in sorted(temps.items()):
                    w.writerow([y, m, t])
            return temps
        except Exception as e:  # noqa: BLE001
            print(f"  DWD nicht erreichbar ({e}) – nutze Zwischenspeicher.", file=sys.stderr)
    if DWD_CSV_FILE.exists():
        with DWD_CSV_FILE.open(encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                temps[(int(r["jahr"]), int(r["monat"]))] = float(r["temperatur_de"])
    return temps


def read_hyras(path: Path, year: int, wanted: set[dt.date]) -> dict[dt.date, float]:
    """Mittelt das HYRAS-Raster (1 km, Tagesmittel) über Deutschland, nur für die gewünschten Tage."""
    import h5py  # nur hier nötig
    import numpy as np

    out: dict[dt.date, float] = {}
    with h5py.File(path, "r") as f:
        tas, time_ = f["tas"], f["time"]
        unit = time_.attrs["units"]
        unit = unit.decode() if isinstance(unit, bytes) else str(unit)
        if not unit.startswith("hours since "):
            raise ValueError(f"unerwartete Zeiteinheit: {unit}")
        base = dt.datetime.fromisoformat(unit[12:22])
        # je nach Jahr als Zehntelgrad (int, mit scale_factor) oder direkt in °C (float) gespeichert
        fill = tas.attrs["_FillValue"][0]
        scale = float(tas.attrs["scale_factor"][0]) if "scale_factor" in tas.attrs else 1.0
        offset = float(tas.attrs["add_offset"][0]) if "add_offset" in tas.attrs else 0.0
        days = [(base + dt.timedelta(hours=float(h))).date() for h in time_[:]]
        idx = [i for i, d in enumerate(days) if d in wanted and d.year == year]
        step = tas.chunks[0] if tas.chunks else 40  # blockweise lesen, sonst wird jeder Block mehrfach entpackt
        for b in sorted({i // step for i in idx}):
            block = tas[b * step:(b + 1) * step]
            for i in (i for i in idx if i // step == b):
                x = block[i - b * step]
                x = x[x != fill]
                if x.size:
                    out[days[i]] = round(float(np.mean(x, dtype="f8")) * scale + offset, 2)
    return out


def fetch_dwd_daily(fetch: bool = True) -> dict[dt.date, float]:
    """Tagesmittel der Lufttemperatur für Deutschland (DWD, HYRAS-DE-TAS), ab Oktober 2015.

    Je Kalenderjahr gibt es eine Datei (gut 60 MB), geladen werden nur Jahre mit fehlenden Tagen.
    Die letzten 50 vorhandenen Tage werden dabei neu berechnet: Der DWD ersetzt am Anfang und in der
    Mitte eines Monats den ganzen Vormonat durch geprüfte Werte.
    """
    temps: dict[dt.date, float] = {}
    if DWD_DAY_CSV_FILE.exists():
        with DWD_DAY_CSV_FILE.open(encoding="utf-8") as fh:
            temps = {dt.date.fromisoformat(r["datum"]): float(r["temperatur_de"]) for r in csv.DictReader(fh)}
    if not fetch:
        return temps
    yesterday = dt.date.today() - dt.timedelta(days=1)
    every = [DWD_DAY_SINCE + dt.timedelta(days=i) for i in range((yesterday - DWD_DAY_SINCE).days + 1)]
    years = sorted({d.year for d in every if d not in temps})
    if not years:
        return temps
    try:
        import h5py  # noqa: F401
    except ImportError:
        print("  Tagestemperaturen: h5py fehlt (pip install -r requirements.txt) – nutze Zwischenspeicher.", file=sys.stderr)
        return temps
    redo = set(sorted(temps)[-50:])
    for y in years:
        print(f"Lade Tagestemperaturen des DWD {y} …")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "tas.nc"
                req = urllib.request.Request(DWD_DAY_URL.format(y=y),
                                             headers={"User-Agent": "Mozilla/5.0 (gasspeicher-crawler/1.0)"})
                with urllib.request.urlopen(req, timeout=60) as resp, path.open("wb") as fh:
                    shutil.copyfileobj(resp, fh, 1 << 20)
                temps.update(read_hyras(path, y, {d for d in every if d not in temps or d in redo}))
        except Exception as e:  # noqa: BLE001 – Tageswerte sind eine Zugabe, der Bericht läuft auch ohne
            print(f"  DWD-Tageswerte {y} nicht verfügbar ({e}) – nutze Zwischenspeicher.", file=sys.stderr)
    with DWD_DAY_CSV_FILE.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["datum", "temperatur_de"])
        w.writerows([d.isoformat(), t] for d, t in sorted(temps.items()))
    return temps


MON = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]


def monthly_norm(temps: dict[tuple[int, int], float]) -> dict[int, float]:
    """Normalwert je Kalendermonat: Mittel 1991–2020."""
    return {m: sum(temps[(y, m)] for y in range(1991, 2021)) / 30 for m in range(1, 13)}


def day_norm(norm: dict[int, float], d: dt.date) -> float:
    """Normalwert für einen Tag, zwischen den Monatsmitten linear interpoliert (Näherung)."""
    mid = d.replace(day=15)
    other = (mid - dt.timedelta(days=30) if d < mid else mid + dt.timedelta(days=30)).replace(day=15)
    w = abs((d - mid).days) / abs((other - mid).days)
    return norm[d.month] * (1 - w) + norm[other.month] * w


def climate_daily(valid: dict[str, dict], daily: dict[dt.date, float],
                  temps: dict[tuple[int, int], float]) -> dict | None:
    """Laufender Winter Tag für Tag: Temperatur, Ausspeicherung und die nach dem Wetter erwartete Ausspeicherung.

    Erwartung: Heizgrenzen-Modell aus den Tageswerten der Winter ab 2022/23 – oberhalb einer
    Grenztemperatur ein fester Sockel, darunter je Grad gleich viel mehr (GWh/Tag). Nur aus demselben Kalenderabschnitt (1. Oktober bis heute), weil im Herbst bei gleicher Temperatur
    anders ausgespeichert wird als im Hochwinter. Als übliche Streuung dient, wie weit jeder dieser
    Winter von der Erwartung aus den jeweils anderen abwich.
    """
    both = [d for d in daily if valid.get(d.isoformat(), {}).get("withdrawal") is not None]
    if not both or not temps:
        return None
    norm = monthly_norm(temps)
    sy = storage_year(max(both))
    a0, n_all = dt.date(sy, 10, 1), 182  # bis 31. März
    n = min((max(both) - a0).days + 1, n_all)

    def series(y: int, cnt: int) -> list[tuple[float | None, float | None]]:
        out = []
        for i in range(cnt):
            d = a0 + dt.timedelta(days=i)
            d = _shift(d, d.year - sy + y)
            out.append((daily.get(d), (valid.get(d.isoformat()) or {}).get("withdrawal")))
        return out

    def pairs(y: int) -> list[tuple[float, float]]:
        return [(t, w) for t, w in series(y, n) if t is not None and w is not None]

    def fit(pts):
        """(Sockel, GWh je Grad unter der Grenze, Grenztemperatur) mit den kleinsten Fehlerquadraten."""
        best = None
        my = sum(w for _, w in pts) / len(pts)
        for lim in (x / 2 for x in range(8, 37)):  # 4 bis 18 °C
            hs = [max(0.0, lim - t) for t, _ in pts]
            mh = sum(hs) / len(hs)
            shh = sum((h - mh) ** 2 for h in hs)
            if not shh:
                continue
            k = sum((h - mh) * (w - my) for h, (_, w) in zip(hs, pts)) / shh
            base = my - k * mh
            err = sum((w - base - k * h) ** 2 for h, (_, w) in zip(hs, pts))
            if best is None or err < best[0]:
                best = (err, base, k, lim)
        return best[1:]

    def excess(pts, mod) -> float:  # tatsächliche minus erwartete Ausspeicherung in TWh
        return sum(w - (mod[0] + mod[1] * max(0.0, mod[2] - t)) for t, w in pts) / 1000

    first = storage_year(min(both))
    past = [y for y in range(first, sy) if len(pairs(y)) >= 0.95 * n]
    ref = {y: pairs(y) for y in past if y >= 2022}
    cur = series(sy, n)
    cur_pts = [(t, w) for t, w in cur if t is not None and w is not None]
    model = None
    if n >= 14 and len(ref) >= 3:
        mod = fit([p for v in ref.values() for p in v])
        spread = [excess(v, fit([p for y2, v2 in ref.items() if y2 != y for p in v2])) for y, v in ref.items()]
        model = {
            "base": round(mod[0], 1), "slope": round(mod[1], 2), "limit": mod[2], "from": sy_label(min(ref)), "to": sy_label(max(ref)),
            "actualTwh": round(sum(w for _, w in cur_pts) / 1000, 1),
            "expectedTwh": round(sum(w for _, w in cur_pts) / 1000 - excess(cur_pts, mod), 1),
            "excessTwh": round(excess(cur_pts, mod), 1),
            "spreadMin": round(min(spread), 1), "spreadMax": round(max(spread), 1),
        }
    full = {y: series(y, n_all) for y in past}
    band = []
    for i in range(n_all):
        v = [full[y][i][0] for y in past if full[y][i][0] is not None]
        band.append([min(v), max(v)] if v else None)
    days = [a0 + dt.timedelta(days=i) for i in range(n_all)]
    t_days = [(d, t) for d, (t, _) in zip(days, cur) if t is not None]
    return {
        "label": sy_label(sy), "start": a0.isoformat(), "days": n_all, "bis": max(d for d, _ in t_days).isoformat(),
        "temp": [t for t, _ in cur], "wd": [w for _, w in cur],
        "norm": [round(day_norm(norm, d), 2) for d in days], "band": band,
        "bandFrom": sy_label(min(past)) if past else None,
        "avgTemp": round(sum(t for _, t in t_days) / len(t_days), 2),
        "avgDev": round(sum(t - day_norm(norm, d) for d, t in t_days) / len(t_days), 2),
        "past": [{"label": sy_label(y), "pts": v} for y, v in ref.items()], "model": model,
    }


def climate_winters(valid: dict[str, dict], temps: dict[tuple[int, int], float],
                    daily: dict[dt.date, float] | None = None) -> dict | None:
    """Je Winter (Oktober–März): Ø-Temperatur (DWD) und Ein-/Ausspeicherung (AGSI+, TWh)."""
    if not temps:
        return None
    daily = daily or {}
    norm = monthly_norm(temps)
    first = min(int(k[:4]) for k in valid)
    out = []
    current = None
    for y in range(first, max(int(k[:4]) for k in valid) + 1):
        months = [(y, 10), (y, 11), (y, 12), (y + 1, 1), (y + 1, 2), (y + 1, 3)]
        start, end = dt.date(y, 10, 1), dt.date(y + 1, 3, 31)
        days = [valid.get((start + dt.timedelta(days=i)).isoformat()) for i in range((end - start).days + 1)]
        days = [d for d in days if d and d.get("withdrawal") is not None and d.get("injection") is not None]
        have_t = [m for m in months if m in temps]
        complete = len(have_t) == 6 and len(days) >= 175
        if not complete:
            # laufender Winter: vorläufig, sobald Oktober und November vorliegen. Amtliche Monatsmittel,
            # soweit vorhanden, danach Tageswerte (HYRAS); gewichtet nach Anzahl der Tage
            n_t = next((i for i, m in enumerate(months) if m not in temps), 6)
            part = months[:n_t]
            d0 = dt.date(*months[n_t], 1) if n_t < 6 else end + dt.timedelta(days=1)
            extra, d = [], d0
            while d in daily and d <= end:
                extra.append(d)
                d += dt.timedelta(days=1)
            if d > dt.date(y, 11, 30) and days and (y + 1, 4) not in temps:
                span = [((dt.date(m[0] + m[1] // 12, m[1] % 12 + 1, 1) - dt.date(*m, 1)).days, m) for m in part]
                cnt = sum(c for c, _ in span) + len(extra)
                t = (sum(c * temps[m] for c, m in span) + sum(daily[e] for e in extra)) / cnt
                n = (sum(c * norm[m[1]] for c, m in span) + sum(day_norm(norm, e) for e in extra)) / cnt
                inj = sum(d["injection"] for d in days) / 1000
                wd = sum(d["withdrawal"] for d in days) / 1000
                current = {
                    "label": f"{y}/{str(y + 1)[2:]}", "year": y,
                    "temp": round(t, 2), "dev": round(t - n, 2),
                    "injTwh": round(inj, 1), "wdTwh": round(wd, 1), "netTwh": round(inj - wd, 1),
                    "startTwh": round(days[0]["gasInStorage"], 1) if days[0].get("gasInStorage") is not None else None,
                    "tempMonths": (f"Okt–{MON[part[-1][1] - 1]}" if n_t > 1 else MON[part[0][1] - 1]) if part else None,
                    "dailyFrom": extra[0].isoformat() if extra else None,
                    "dailyBis": extra[-1].isoformat() if extra else None,
                    "gasBis": max(k for k in valid if str(start) <= k <= str(end)),
                }
            continue
        t = sum(temps[m] for m in months) / 6
        n = sum(norm[m[1]] for m in months) / 6
        inj = sum(d["injection"] for d in days) / 1000
        wd = sum(d["withdrawal"] for d in days) / 1000
        out.append({
            "label": f"{y}/{str(y + 1)[2:]}", "year": y,
            "temp": round(t, 2), "dev": round(t - n, 2),
            "injTwh": round(inj, 1), "wdTwh": round(wd, 1), "netTwh": round(inj - wd, 1),
            "startTwh": round(days[0]["gasInStorage"], 1) if days[0].get("gasInStorage") is not None else None,
            # russisches Pipelinegas floss bis Sommer 2022 → Winter bis 2021/22 = „vorher“
            "era": "vor" if y <= 2021 else "nach",
        })
    if not out:
        return None
    last = max(temps)
    return {"winters": out, "current": current, "norm": round(sum(norm[m] for m in (10, 11, 12, 1, 2, 3)) / 6, 2),
            "dwdBis": f"{last[1]:02d}/{last[0]}"}


def fetch_bnetza(fetch: bool = True) -> dict[str, float]:
    """Holt den CSV-Export der Bundesnetzagentur (kein API-Key nötig).

    Enthält den Füllstand in % für das laufende und das vorige Speicherjahr
    (jeweils 1. April bis 31. März), Quelle ebenfalls AGSI+.
    Rückgabe: {"YYYY-MM-DD": füllstand}
    """
    try:
        if not fetch:
            raise RuntimeError("--no-fetch")
        print("Lade Daten der Bundesnetzagentur (CSV-Export) …")
        text = _get(BNETZA_CSV_URL)
        if not text.lstrip().startswith(".") and ";" not in text[:200]:
            raise RuntimeError("unerwartetes Format")
        BNETZA_CSV_FILE.write_text(text, encoding="utf-8")
    except (OSError, RuntimeError) as e:
        if not BNETZA_CSV_FILE.exists():
            print(f"Bundesnetzagentur-Daten nicht abrufbar ({e}) – Vorjahresvergleich entfällt.", file=sys.stderr)
            return {}
        print(f"Bundesnetzagentur nicht abrufbar ({e}), nutze {BNETZA_CSV_FILE.name}.", file=sys.stderr)
        text = BNETZA_CSV_FILE.read_text(encoding="utf-8")

    lines = [l for l in text.splitlines() if l.strip()]
    header = [h.strip() for h in lines[0].split(";")]
    # Spaltenköpfe wie "04/2025-03/2026" → Startjahr des Speicherjahres
    start_years = []
    for h in header[1:]:
        m = re.match(r"\d{2}/(\d{4})", h)
        start_years.append(int(m.group(1)) if m else None)
    out: dict[str, float] = {}
    for line in lines[1:]:
        cells = [c.strip() for c in line.split(";")]
        m = re.match(r"(\d{2})\.(\d{2})\.", cells[0])
        if not m:
            continue
        day, month = int(m.group(1)), int(m.group(2))
        for y0, cell in zip(start_years, cells[1:]):
            val = _num(cell.replace(",", "."))
            if y0 is None or val is None:
                continue
            year = y0 if month >= 4 else y0 + 1
            try:
                out[dt.date(year, month, day).isoformat()] = val
            except ValueError:  # 29.02. in Nicht-Schaltjahr
                pass
    return out


def analyse_free(rows: list[dict], ref_years: list[int], bnetza: dict[str, float]) -> dict:
    """Auswertung ohne API-Key: NDR (Ø 2017–2021) + Bundesnetzagentur (Vorjahr)."""
    # Bundesnetzagentur hat zwei Nachkommastellen → bevorzugen, NDR als Ergänzung
    full = {r["date"]: r["full"] for r in rows if r["full"] is not None}
    full.update(bnetza)
    if not full:
        raise SystemExit("Keine Füllstände gefunden.")
    latest = dt.date.fromisoformat(max(full))
    cur_year = storage_year(latest)
    axis = AXIS
    by_year: dict[int, dict[str, float]] = {}  # nach Speicherjahr (Okt–Sep)
    for k, v in full.items():
        d = dt.date.fromisoformat(k)
        by_year.setdefault(storage_year(d), {})[md(d)] = v
    avg_md = {md(dt.date.fromisoformat(r["date"])): r["avg"] for r in rows}
    smooth_md = {md(dt.date.fromisoformat(r["date"])): r.get("avgSmooth") for r in rows}

    cur = [by_year.get(cur_year, {}).get(a) for a in axis]
    prev = [by_year.get(cur_year - 1, {}).get(a) for a in axis]
    avg = [avg_md.get(a) for a in axis]
    none = [None] * len(axis)

    def diff(a, b):
        return None if a is None or b is None else round(a - b, 2)

    def rel(a, b):
        return None if a is None or not b else round((a - b) / b * 100, 1)

    t = md(latest)
    c, p, a = by_year[cur_year][t], by_year.get(cur_year - 1, {}).get(t), avg_md.get(t)
    kpi = {
        "date": latest.isoformat(), "full": c, "twh": None, "wgv": None,
        "prevFull": p, "prevTwh": None, "avgFull": a, "avgTwh": None,
        "minFull": None, "maxFull": None,
        "dPrevPp": diff(c, p), "dPrevTwh": None, "dPrevRel": rel(c, p),
        "dAvgPp": diff(c, a), "dAvgTwh": None, "dAvgRel": rel(c, a),
        "rank": None, "rankOf": None,
    }
    history = [{"year": y, "full": by_year[y][t], "twh": None}
               for y in sorted(by_year, reverse=True) if t in by_year[y]]
    return {
        "axis": axis, "curYear": cur_year, "refYears": ref_years,
        "cur": cur, "prev": prev,
        "stats": {"avg": avg, "avgSmooth": [smooth_md.get(a) for a in axis], "min": none, "max": none, "avgTwh": none},
        "diffPrev": [diff(x, y) for x, y in zip(cur, prev)],
        "diffAvg": [diff(x, y) for x, y in zip(cur, avg)],
        "kpi": kpi, "history": history,
        "days": day_table(full),
        "firstDate": min(full),
    }


def demo_data(since: dt.date) -> dict[str, dict]:
    """Synthetische, realistisch geformte Daten – nur zum Testen der Darstellung."""
    rng = random.Random(42)
    rows = {}
    day = since
    today = dt.date.today() - dt.timedelta(days=1)
    level = {}
    while day <= today:
        y = day.year
        if y not in level:
            level[y] = rng.uniform(-12, 8)
        doy = day.timetuple().tm_yday
        base = 60 - 32 * math.cos(2 * math.pi * (doy - 75) / 365)
        offset = level[y] * (1 - abs(doy - 270) / 270)
        full = max(5, min(99, base + offset + rng.uniform(-0.4, 0.4)))
        wgv = 230 + (y - 2015) * 2.0
        rows[day.isoformat()] = {
            "date": day.isoformat(), "full": round(full, 2),
            "gasInStorage": round(full / 100 * wgv, 2), "workingGasVolume": wgv,
            "injection": None, "withdrawal": None,
        }
        day += dt.timedelta(days=1)
    return rows


# --------------------------------------------------------------------------- #
# Auswertung
# --------------------------------------------------------------------------- #
def md(d: dt.date) -> str:
    """Kalendertag ohne Jahr; 29.02. wird auf 28.02. abgebildet."""
    return "02-28" if (d.month, d.day) == (2, 29) else d.strftime("%m-%d")


def storage_year(d: dt.date) -> int:
    """Speicherjahr Oktober–September, benannt nach dem Startjahr (Okt. 2026–Sep. 2027 → 2026)."""
    return d.year if d.month >= 10 else d.year - 1


def sy_label(y: int) -> str:
    return f"{y}/{str(y + 1)[2:]}"


# Achse eines Speicherjahres: 1. Oktober bis 30. September (365 Tage, ohne 29.02.)
AXIS = [(dt.date(2022, 10, 1) + dt.timedelta(days=i)).strftime("%m-%d") for i in range(365)]


def analyse(rows: dict[str, dict], n_years: int, fixed: tuple[int, int] | None = None) -> dict:
    valid = {k: v for k, v in rows.items() if v["full"] is not None}
    if not valid:
        raise SystemExit("Keine Daten vorhanden.")
    latest = dt.date.fromisoformat(max(valid))
    cur_year = storage_year(latest)
    # Durchschnitt über Kalenderjahre wie beim NDR: fester Zeitraum (2017–2021) oder die letzten n Jahre
    ref_years = list(range(fixed[0], fixed[1] + 1)) if fixed else list(range(latest.year - n_years, latest.year))

    by_year: dict[int, dict[str, dict]] = {}  # nach Speicherjahr (Okt–Sep), für Kurven, Rang, Tabelle
    by_cal: dict[int, dict[str, dict]] = {}   # nach Kalenderjahr, für den Durchschnitt
    for k, v in valid.items():
        d = dt.date.fromisoformat(k)
        by_year.setdefault(storage_year(d), {})[md(d)] = v
        by_cal.setdefault(d.year, {})[md(d)] = v
    ref_years = [y for y in ref_years if y in by_cal]

    axis = AXIS

    def series(year: int, field: str = "full"):
        return [by_year.get(year, {}).get(a, {}).get(field) for a in axis]

    stats = {"avg": [], "min": [], "max": [], "avgTwh": []}
    for a in axis:
        vals = [by_cal[y][a]["full"] for y in ref_years if a in by_cal[y]]
        twh = [by_cal[y][a]["gasInStorage"] for y in ref_years
               if a in by_cal[y] and by_cal[y][a]["gasInStorage"] is not None]
        stats["avg"].append(round(sum(vals) / len(vals), 2) if vals else None)
        stats["min"].append(min(vals) if vals else None)
        stats["max"].append(max(vals) if vals else None)
        stats["avgTwh"].append(round(sum(twh) / len(twh), 2) if twh else None)

    cur = by_year[cur_year][md(latest)]
    prev = by_year.get(cur_year - 1, {}).get(md(latest))
    idx = axis.index(md(latest))

    def diff(a, b):
        return None if a is None or b is None else round(a - b, 2)

    def rel(a, b):
        return None if a is None or not b else round((a - b) / b * 100, 1)

    kpi = {
        "date": latest.isoformat(),
        "full": cur["full"],
        "twh": cur["gasInStorage"],
        "wgv": cur["workingGasVolume"],
        "prevFull": prev["full"] if prev else None,
        "prevTwh": prev["gasInStorage"] if prev else None,
        "avgFull": stats["avg"][idx],
        "avgTwh": stats["avgTwh"][idx],
        "minFull": stats["min"][idx],
        "maxFull": stats["max"][idx],
    }
    kpi["dPrevPp"] = diff(kpi["full"], kpi["prevFull"])
    kpi["dPrevTwh"] = diff(kpi["twh"], kpi["prevTwh"])
    kpi["dPrevRel"] = rel(kpi["twh"], kpi["prevTwh"])
    kpi["dAvgPp"] = diff(kpi["full"], kpi["avgFull"])
    kpi["dAvgTwh"] = diff(kpi["twh"], kpi["avgTwh"])
    kpi["dAvgRel"] = rel(kpi["twh"], kpi["avgTwh"])

    # Rang des aktuellen Werts unter allen Jahren am selben Tag
    same_day = sorted(
        ((y, by_year[y][md(latest)]["full"]) for y in by_year if md(latest) in by_year[y]),
        key=lambda t: t[1],
    )
    kpi["rank"] = [y for y, _ in same_day].index(cur_year) + 1
    kpi["rankOf"] = len(same_day)

    cur_series = series(cur_year)
    prev_series = series(cur_year - 1)
    diff_prev = [diff(c, p) for c, p in zip(cur_series, prev_series)]
    diff_avg = [diff(c, a) for c, a in zip(cur_series, stats["avg"])]

    # Werte am selben Tag in allen Jahren (Tabelle)
    history = [
        {"year": y, "full": by_year[y][md(latest)]["full"], "twh": by_year[y][md(latest)]["gasInStorage"]}
        for y in sorted(by_year, reverse=True) if md(latest) in by_year[y]
    ]

    return {
        "axis": axis, "curYear": cur_year, "refYears": ref_years,
        "cur": cur_series, "prev": prev_series, "stats": stats,
        "diffPrev": diff_prev, "diffAvg": diff_avg,
        "kpi": kpi, "history": history,
        "days": day_table({k: v["full"] for k, v in valid.items()}, {k: v["gasInStorage"] for k, v in valid.items()}),
        "scenario": winter_scenarios(valid, latest),
    }


def day_table(full: dict[str, float], twh: dict[str, float | None] | None = None,
              temp: dict[dt.date, float] | None = None) -> dict:
    """Alle Gastage lückenlos als Spalten – für die blätterbare Tabelle im Bericht."""
    first, last = dt.date.fromisoformat(min(full)), dt.date.fromisoformat(max(full))
    days = [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]
    r1 = lambda v: None if v is None else round(v, 1)  # noqa: E731
    return {"start": first.isoformat(), "full": [full.get(d.isoformat()) for d in days],
            "twh": [r1(twh.get(d.isoformat())) for d in days] if twh else None,
            "temp": [r1(temp.get(d)) for d in days] if temp else None}


def _shift(d: dt.date, year: int) -> dt.date:
    """Gleicher Kalendertag in einem anderen Jahr (29.02. → 28.02.)."""
    return dt.date(year, d.month, min(d.day, 28) if d.month == 2 and d.day == 29 else d.day)


def winter_scenarios(valid: dict[str, dict], latest: dt.date) -> dict | None:
    """Was wäre, wenn ab heute so viel Gas entnommen wird wie in früheren Wintern?

    Für jeden früheren Winter: Verlauf des Speicherinhalts (TWh) vom 1. Oktober bis Ende Mai,
    so verschoben, dass er heute durch den heutigen Inhalt geht. Der Teil nach heute ist das
    Szenario, der Teil davor zeigt, wie der Winter bis zum selben Tag verlaufen war.
    In TWh gerechnet, weil sich die Speicherkapazität über die Jahre verändert hat;
    Prozent beziehen sich auf die heutige Kapazität.
    """
    cur = valid[latest.isoformat()]
    if cur.get("gasInStorage") is None or not cur.get("workingGasVolume"):
        return None
    cur_twh, wgv = cur["gasInStorage"], cur["workingGasVolume"]
    cur_pct = cur["full"]  # offizieller Füllstand; Szenarien = dieser Wert ± Veränderung in TWh
    sy = storage_year(latest)
    a0, end = dt.date(sy, 10, 1), dt.date(sy + 1, 5, 31)
    if latest > end:
        return None  # Juni–September: Entnahmesaison vorbei
    n_all = (end - a0).days + 1
    today = (latest - a0).days
    feb1 = dt.date(sy + 1, 2, 1)
    i_feb1 = (feb1 - a0).days if feb1 > latest else None
    first_sy = storage_year(dt.date.fromisoformat(min(valid)))
    winters = []
    for y in range(first_sy, sy):
        h0 = dt.date(y, 10, 1)
        # Index i ↔ gleicher Kalendertag; im Schaltjahr fällt der 29.02. weg bzw. wird doppelt genutzt
        def hist(i):
            d = a0 + dt.timedelta(days=i)
            row = valid.get(_shift(d, d.year - sy + y).isoformat())
            return row.get("gasInStorage") if row else None
        s_twh = hist(today)
        if s_twh is None:
            continue
        path, low, raw = [], None, []
        for i in range(n_all):
            v = hist(i)
            raw.append(round(v, 2) if v is not None else None)
            if v is None:
                path.append(None)
                continue
            path.append(round(cur_pct + (v - s_twh) / wgv * 100, 2))
            if i >= today and (low is None or v < low[1]):
                low = (i, v)
        future = path[today:]
        if low is None or sum(p is not None for p in future) < len(future) * 0.9:
            continue  # Winter unvollständig
        draw = s_twh - low[1]
        land = cur_twh - draw
        empty = next((today + j for j, p in enumerate(future) if p is not None and p <= 0), None)
        low_d = a0 + dt.timedelta(days=low[0])
        winters.append({
            "label": sy_label(y),
            "startTwh": round(s_twh, 1), "lowTwh": round(low[1], 1),
            "lowDate": _shift(low_d, low_d.year - sy + y).isoformat(),
            "drawTwh": round(draw, 1), "landTwh": round(land, 1), "landPct": round(cur_pct - draw / wgv * 100, 1),
            "emptyDate": (a0 + dt.timedelta(days=empty)).isoformat() if empty is not None else None,
            "feb1Pct": path[i_feb1] if i_feb1 is not None else None,
            "hist": raw,  # Speicherinhalt (TWh) des Winters, 1. Oktober bis 31. Mai – für die Animation
        })
    if not winters:
        return None
    # tatsächlicher Verlauf seit 1. Oktober
    actual, actual_pct = [], []
    for i in range(today + 1):
        row = valid.get((a0 + dt.timedelta(days=i)).isoformat())
        v = row.get("gasInStorage") if row else None
        actual.append(round(v, 2) if v is not None else None)
        actual_pct.append(row["full"] if row and v is not None else None)
    return {
        "axisStart": a0.isoformat(), "start": latest.isoformat(), "end": end.isoformat(), "todayIdx": today,
        "curTwh": round(cur_twh, 1), "wgv": round(wgv, 1),
        "feb1": feb1.isoformat() if i_feb1 is not None else None, "winters": winters, "actualTwh": actual, "actualPct": actual_pct,
    }


def fmt(v, digits=1, sign=False, unit=""):
    if v is None:
        return "–"
    s = f"{v:+.{digits}f}" if sign else f"{v:.{digits}f}"
    return s.replace(".", ",") + unit


def print_summary(r: dict) -> None:
    k = r["kpi"]
    d = dt.date.fromisoformat(k["date"]).strftime("%d.%m.%Y")
    yrs = f"{r['refYears'][0]}–{r['refYears'][-1]}" if r["refYears"] else "–"
    print()
    print(f"Gasspeicher Deutschland, Stand {d}")
    twh = f"  ({fmt(k['twh'], 1, unit=' TWh')})" if k["twh"] is not None else ""
    print(f"  Füllstand:            {fmt(k['full'], 2, unit=' %')}{twh}")
    if k["prevFull"] is not None:
        twh = f" / {fmt(k['dPrevTwh'], 1, True, ' TWh')}" if k["dPrevTwh"] is not None else ""
        print(f"  Vorjahr ({sy_label(r['curYear'] - 1)}):    {fmt(k['prevFull'], 2, unit=' %')}  "
              f"→ Differenz {fmt(k['dPrevPp'], 1, True, ' Pp')}{twh} ({fmt(k['dPrevRel'], 1, True, ' %')})")
    else:
        print("  Vorjahr:              nicht verfügbar")
    twh = f" / {fmt(k['dAvgTwh'], 1, True, ' TWh')}" if k["dAvgTwh"] is not None else ""
    print(f"  Ø {yrs}:          {fmt(k['avgFull'], 2, unit=' %')}  "
          f"→ Differenz {fmt(k['dAvgPp'], 1, True, ' Pp')}{twh} ({fmt(k['dAvgRel'], 1, True, ' %')})")
    if k["rank"] is not None:
        print(f"  Rang am selben Tag:   {k['rankOf'] - k['rank'] + 1}. von {k['rankOf']} Jahren (1 = höchster Stand)")
    sc = r.get("scenario")
    if sc:
        w = max(sc["winters"], key=lambda w: w["drawTwh"])
        leer = (f", leer ab {dt.date.fromisoformat(w['emptyDate']).strftime('%d.%m.%Y')}"
                if w["emptyDate"] else "")
        print(f"  Höchste Entnahme ab {d[:6]}: {fmt(w['drawTwh'], 1, unit=' TWh')} im Winter {w['label']}"
              f" → wir lägen im Tief bei {fmt(w['landTwh'], 1, unit=' TWh')} ({fmt(w['landPct'], 1, unit=' %')}){leer}")
    print()


# --------------------------------------------------------------------------- #
# HTML-Bericht
# --------------------------------------------------------------------------- #
HTML_TEMPLATE = r"""<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Gasspeicher Deutschland</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/d3/7.9.0/d3.min.js"></script>
<style>
:root {
  color-scheme: light;
  --surface: #f7f6f3; --card: #fcfcfb; --border: #e4e2dc;
  --text-primary: #0b0b0b; --text-secondary: #52514e; --text-muted: #7a7974;
  --grid: #e4e2dc; --axis: #b9b7b0;
  --cur: #2a78d6; --prev: #c98500; --avg: #52514e; --band: rgba(82,81,78,.10);
  --gap: #d03b34; --gap-fill: rgba(208,59,52,.13);
  --neg: #c4372f; --pos: #1f7a3a;
  --era1: #7650c8; --era2: #00937a;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --surface: #121211; --card: #1a1a19; --border: #2e2d2a;
    --text-primary: #f0efec; --text-secondary: #c3c2b7; --text-muted: #8f8e86;
    --grid: #2e2d2a; --axis: #4a4945;
    --cur: #3987e5; --prev: #eda100; --avg: #c3c2b7; --band: rgba(195,194,183,.10);
    --gap: #ef7a72; --gap-fill: rgba(239,122,114,.16);
    --neg: #ef7a72; --pos: #5fc27a;
    --era1: #9378e6; --era2: #25a898;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --surface: #121211; --card: #1a1a19; --border: #2e2d2a;
  --text-primary: #f0efec; --text-secondary: #c3c2b7; --text-muted: #8f8e86;
  --grid: #2e2d2a; --axis: #4a4945;
  --cur: #3987e5; --prev: #eda100; --avg: #c3c2b7; --band: rgba(195,194,183,.10);
  --gap: #ef7a72; --gap-fill: rgba(239,122,114,.16);
  --neg: #ef7a72; --pos: #5fc27a;
  --era1: #9378e6; --era2: #25a898;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--surface); color: var(--text-primary);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width: 1100px; margin: 0 auto; padding: 28px 16px 48px; }
h1 { font-size: 26px; margin: 0 0 4px; letter-spacing: -.01em; }
.sub { color: var(--text-secondary); margin: 0 0 24px; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 20px; }
.kpi { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; }
.kpi .label { color: var(--text-secondary); font-size: 13px; display: flex; align-items: center; gap: 8px; }
.kpi .value { font-size: 32px; font-weight: 650; letter-spacing: -.02em; margin: 4px 0 2px; font-variant-numeric: tabular-nums; }
.kpi .detail { color: var(--text-secondary); font-size: 13px; font-variant-numeric: tabular-nums; }
.neg { color: var(--neg); } .pos { color: var(--pos); }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 20px; }
.card h2 { font-size: 18px; margin: 0 0 6px; }
.card h3 { font-size: 15px; margin: 18px 0 6px; }
.card p.note { color: var(--text-secondary); font-size: 13px; margin: 0 0 10px; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 18px; font-size: 13px; color: var(--text-secondary); margin-bottom: 6px; }
.legend span { display: inline-flex; align-items: center; gap: 6px; }
.chart { position: relative; width: 100%; }
.chart svg { display: block; overflow: visible; }
.chart text { font-family: inherit; }
.axis text { fill: var(--text-muted); font-size: 12px; }
.tip { position: absolute; pointer-events: none; background: var(--card); border: 1px solid var(--border);
  border-radius: 8px; padding: 8px 10px; font-size: 13px; line-height: 1.45; color: var(--text-primary);
  box-shadow: 0 4px 14px rgba(0,0,0,.12); white-space: nowrap; display: none; font-variant-numeric: tabular-nums; z-index: 2; }
.tip b { font-weight: 650; }
.tip .row { display: flex; align-items: center; gap: 6px; }
.tip .muted { color: var(--text-secondary); }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
.grid2 > * { min-width: 0; }  /* sonst drückt eine breite Tabelle die ganze Seite auf */
@media (max-width: 760px) { .grid2 { grid-template-columns: 1fr; } }
table { width: 100%; border-collapse: collapse; font-size: 14px; font-variant-numeric: tabular-nums; }
th, td { text-align: right; padding: 6px 8px; border-bottom: 1px solid var(--border); }
th:first-child, td:first-child { text-align: left; }
th { color: var(--text-secondary); font-weight: 500; }
tr.current td { font-weight: 650; }
.source { color: var(--text-muted); font-size: 12px; margin-top: 8px; }
.controls { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; margin: 2px 0 10px; }
.seg { display: inline-flex; background: var(--surface); border: 1px solid var(--border); border-radius: 9px; padding: 2px; }
.seg button { font: inherit; font-size: 13px; color: var(--text-secondary); background: none; border: 0; border-radius: 7px;
  padding: 4px 11px; cursor: pointer; }
.seg button[aria-pressed="true"] { background: var(--card); color: var(--text-primary); font-weight: 600;
  box-shadow: 0 1px 3px rgba(0,0,0,.12); }
.player { display: flex; align-items: center; gap: 10px; margin-top: 8px; font-size: 13px; color: var(--text-secondary); }
.player button { font: inherit; font-size: 13px; width: 34px; height: 30px; border-radius: 8px; border: 1px solid var(--border);
  background: var(--surface); color: var(--text-primary); cursor: pointer; }
.player button:focus-visible, .player input:focus-visible { outline: 2px solid var(--cur); outline-offset: 1px; }
.player input { flex: 1; min-width: 0; accent-color: var(--cur); }
.player span { min-width: 92px; font-variant-numeric: tabular-nums; }
@media (max-width: 480px) { #days { font-size: 13px; } #days th, #days td { padding: 6px 3px; } }
.pager { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 12px; }
.pager button, .pager input { font: inherit; font-size: 13px; height: 30px; padding: 0 10px; border-radius: 8px;
  border: 1px solid var(--border); background: var(--surface); color: var(--text-primary); }
.pager button { cursor: pointer; }
.pager button:disabled { opacity: .4; cursor: default; }
.pager button:focus-visible, .pager input:focus-visible { outline: 2px solid var(--cur); outline-offset: 1px; }
.seg button:focus-visible { outline: 2px solid var(--cur); outline-offset: 1px; }
.ctl-label { font-size: 12px; color: var(--text-muted); margin-right: 2px; }
.tip .big { font-size: 17px; font-weight: 700; }
.lead { font-size: 16px; margin: 4px 0 8px; }
.lead b { font-variant-numeric: tabular-nums; }
tr.hl td { font-weight: 650; }
tr.prov td { color: var(--text-secondary); font-style: italic; }
.scroll { overflow-x: auto; }
#days td, #days th, #scenTable td, #scenTable th, #climTable td, #climTable th { white-space: nowrap; }
footer { color: var(--text-muted); font-size: 12px; }
footer a, .source a, .sub a { color: inherit; }
</style>
</head>
<body>
<main>
  <h1>Gasspeicher Deutschland</h1>
  <p class="sub" id="sub"></p>

  <section class="kpis" id="kpis"></section>

  <section class="card">
    <h2 id="mainTitle">So voll sind die Gasspeicher</h2>
    <div class="controls">
      <span><span class="ctl-label">Ansicht</span>
        <span class="seg" id="viewSeg" role="group" aria-label="Ansicht">
          <button type="button" data-v="combo">Kombiniert</button>
          <button type="button" data-v="level">Füllstand</button>
          <button type="button" data-v="stack">Lücke</button>
          <button type="button" data-v="diff">Abweichung</button>
        </span></span>
      <span id="refWrap"><span class="ctl-label">Vergleich mit</span>
        <span class="seg" id="refSeg" role="group" aria-label="Vergleich mit">
          <button type="button" data-r="avg">Durchschnitt</button>
          <button type="button" data-r="prev">Vorjahr</button>
        </span></span>
    </div>
    <p class="note" id="mainNote" hidden></p>
    <div class="legend" id="legend1"></div>
    <div class="chart" id="main"></div>
    <div class="source" id="source1"></div>
  </section>

  <section class="card" id="scenCard" hidden>
    <h2>Wie weit reicht das Gas?</h2>
    <p class="lead" id="scenLead"></p>
    <p class="note">Szenario, keine Prognose: Jede Linie zeigt, wie sich der heutige Speicherinhalt entwickeln würde, wenn ab heute
      genauso viel Gas entnommen (und eingespeichert) würde wie im jeweiligen Winter ab demselben Kalendertag. Gerechnet in TWh,
      Prozent bezogen auf die heutige Kapazität. Unter 0 % heißt: Diese Menge müsste aus Importen oder durch Einsparungen kommen.
      Links von heute (blass): wie dieselben Winter bis zu diesem Tag verlaufen waren, auf den heutigen Stand verschoben.</p>
    <div class="legend" id="legendScen"></div>
    <div class="chart" id="scen"></div>
    <div class="player" id="scenPlayer">
      <button type="button" id="scenPlay" aria-label="Abspielen">▶</button>
      <input type="range" id="scenSlider" min="0" value="0" aria-label="Stichtag">
      <span id="scenDay"></span>
    </div>
    <table id="scenTable" style="margin-top:14px"></table>
    <p class="note" id="scenGif" hidden><a href="szenario.gif" download="gasspeicher-szenario.gif">Animation als GIF herunterladen</a> (wird täglich neu erzeugt)</p>
  </section>

  <section class="card" id="climCard" hidden>
    <h2>Wetter und Ausspeicherung</h2>
    <p class="lead" id="climLead"></p>
    <p class="note" id="climNote"></p>
    <div class="legend" id="legendClim"></div>
    <div class="chart" id="clim"></div>
    <div class="scroll"><table id="climTable" style="margin-top:14px"></table></div>
    <p class="note" id="climProv" style="margin-top:8px" hidden></p>
  </section>

  <section class="card" id="dayCard" hidden>
    <h2 id="dayTitle"></h2>
    <p class="lead" id="dayLead"></p>
    <p class="note" id="dayNote"></p>
    <div class="legend" id="legendDay"></div>
    <div class="chart" id="day"></div>
    <div id="dayScatBox">
      <h3>Ausspeicherung bei gleicher Temperatur</h3>
      <div class="legend" id="legendDayScat"></div>
      <div class="chart" id="dayScat"></div>
    </div>
  </section>

  <section class="card">
    <h2>Abstand im Jahresverlauf</h2>
    <p class="note">Differenz des aktuellen Füllstands in Prozentpunkten. Unter 0 heißt: weniger Gas als zum Vergleichszeitpunkt.</p>
    <div class="legend" id="legend2"></div>
    <div class="chart" id="gap"></div>
  </section>

  <div class="grid2">
    <section class="card">
      <h2 id="histTitle">Stand am selben Tag</h2>
      <p class="note">Füllstand am gleichen Kalendertag in früheren Jahren</p>
      <table id="hist"></table>
    </section>
    <section class="card">
      <h2 id="daysTitle">Letzte 14 Tage</h2>
      <p class="note">Positive Tagesänderung = Einspeicherung<span id="daysTemp" hidden>. Gastag: 6 Uhr bis 6 Uhr am Folgetag; Temperatur: 1 Uhr bis 1 Uhr (DWD; im Sommer 2 Uhr)</span></p>
      <div class="scroll"><table id="days"></table></div>
      <div class="pager">
        <button type="button" id="daysOld">‹ Älter</button>
        <input type="date" id="daysDate" aria-label="Zu einem Gastag springen">
        <button type="button" id="daysNew">Neuer ›</button>
        <button type="button" id="daysLast">Neueste</button>
      </div>
    </section>
  </div>

  <footer id="footer"></footer>
</main>

<script>
const R = __DATA__;
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const de = (v, d = 1, sign = false, unit = "") => v == null ? "–" :
  (sign && v > 0 ? "+" : "") + v.toLocaleString("de-DE", {minimumFractionDigits: d, maximumFractionDigits: d}).replace("-", "−") + unit;
const dDate = iso => new Date(iso + "T00:00:00").toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit", year: "numeric"});
const cls = v => v == null ? "" : v < 0 ? "neg" : "pos";
const k = R.kpi, Y = R.curYear;  // Startjahr des Speicherjahres (Okt–Sep)
const syl = y => `${y}/${String(y + 1).slice(2)}`;
const YL = syl(Y), PL = syl(Y - 1);
const yrs = R.refYears.length ? `${R.refYears[0]}–${R.refYears[R.refYears.length - 1]}` : "Vorjahre";
const refLabel = `Ø ${yrs}`;
const isFree = R.source === "frei";
const hasPrev = R.prev.some(v => v != null);
const hasBand = R.stats.min.some(v => v != null);
const hasTwh = k.twh != null;
const avgLine = (R.stats.avgSmooth && R.stats.avgSmooth.some(v => v != null)) ? R.stats.avgSmooth : R.stats.avg;
const dates = R.axis.map(a => { const mo = +a.slice(0, 2); return new Date(mo >= 10 ? Y : Y + 1, mo - 1, +a.slice(3)); });
const lastIdx = R.cur.reduce((acc, v, i) => v != null ? i : acc, -1);
const MONTHS = ["Jan", "Feb", "März", "Apr", "Mai", "Juni", "Juli", "Aug", "Sep", "Okt", "Nov", "Dez"];

/* ---------- Kopf & Kennzahlen ---------- */
const AGSI_LINK = `<a href="https://agsi.gie.eu">AGSI+</a>`;
const sourceName = isFree ? `Bundesnetzagentur und NDR (beide auf Basis ${AGSI_LINK})` : `${AGSI_LINK} (Gas Infrastructure Europe)`;
document.getElementById("sub").innerHTML =
  `Stand ${dDate(k.date)} · Quelle: ${sourceName}` + (R.demo ? " · DEMODATEN, keine echten Werte" : "");

document.getElementById("kpis").innerHTML = `
  <div class="kpi"><div class="label">Füllstand aktuell</div>
    <div class="value">${de(k.full, 1, false, " %")}</div>
    <div class="detail">${hasTwh ? `${de(k.twh, 1, false, " TWh")} von ${de(k.wgv, 1, false, " TWh")} Kapazität` : "Anteil der Speicherkapazität"}</div></div>` +
  (k.prevFull != null ? `
  <div class="kpi"><div class="label">vs. Vorjahr (${PL})</div>
    <div class="value ${cls(k.dPrevPp)}">${de(k.dPrevPp, 1, true, " Pp")}</div>
    <div class="detail">${k.dPrevTwh != null ? de(k.dPrevTwh, 1, true, " TWh") + " · " : ""}${de(k.dPrevRel, 1, true, " %")} · Vorjahr ${de(k.prevFull, 1, false, " %")}</div></div>` : "") + `
  <div class="kpi"><div class="label">vs. ${refLabel}</div>
    <div class="value ${cls(k.dAvgPp)}">${de(k.dAvgPp, 1, true, " Pp")}</div>
    <div class="detail">${k.dAvgTwh != null ? de(k.dAvgTwh, 1, true, " TWh") + " · " : ""}${de(k.dAvgRel, 1, true, " %")} · Ø ${de(k.avgFull, 1, false, " %")}</div></div>` +
  (k.rank != null ? `
  <div class="kpi"><div class="label">Einordnung</div>
    <div class="value">${k.rankOf - k.rank + 1}. <span style="font-size:18px;font-weight:500">von ${k.rankOf}</span></div>
    <div class="detail">${k.rank === 1 ? "niedrigster" : k.rank === k.rankOf ? "höchster" : "Rang vom höchsten"} Stand an diesem Tag seit ${syl(R.history[R.history.length - 1].year)}</div></div>` : "");

/* ---------- Legenden ---------- */
const lg = (style, text) => `<span><svg width="22" height="10" aria-hidden="true">${style}</svg>${text}</span>`;
const lgLine = (color, w = 3, dash = "") =>
  `<line x1="1" y1="5" x2="21" y2="5" stroke="var(${color})" stroke-width="${w}" stroke-linecap="round" ${dash ? `stroke-dasharray="${dash}"` : ""}/>`;
const legendLevel =
  lg(lgLine("--cur") + `<circle cx="11" cy="5" r="3.5" fill="var(--card)" stroke="var(--cur)" stroke-width="2"/>`, `aktueller Füllstand ${YL}`) +
  (hasPrev ? lg(lgLine("--prev", 1.75), `Vorjahr ${PL}`) : "") +
  lg(lgLine("--avg", 2, "0.1 4.5"), `Durchschnitt ${yrs}`) +
  lg(`<rect x="1" y="0" width="20" height="10" rx="2" fill="var(--gap-fill)"/>`, "Abstand zum Durchschnitt") +
  (hasBand ? lg(`<rect x="1" y="0" width="20" height="10" rx="2" fill="var(--band)"/>`, `Min–Max ${yrs}`) : "");
document.getElementById("legend2").innerHTML =
  lg(lgLine("--gap", 2.5) , `vs. Durchschnitt ${yrs}`) + (hasPrev ? lg(lgLine("--prev", 2), `vs. Vorjahr ${PL}`) : "");
document.getElementById("source1").innerHTML = isFree
  ? `Durchschnitt: geglätteter Mittelwert ${yrs} (NDR). Vorjahr nur so weit, wie die Bundesnetzagentur Daten liefert (zwei Speicherjahre April–März). Gastag beginnt um 6 Uhr.`
  : `Gastag beginnt um 6 Uhr.`;

/* ---------- gemeinsame Diagramm-Bausteine ---------- */
function frame(el, height, right) {
  el.innerHTML = "";
  const W = el.clientWidth, narrow = W < 600;
  const H = height(narrow);
  const m = {top: 14, right: right ? right(narrow) : (narrow ? 50 : 64), bottom: 28, left: 38};
  const svg = d3.select(el).append("svg").attr("width", W).attr("height", H)
    .attr("role", "img");
  const x = d3.scaleTime().domain([new Date(Y, 9, 1), new Date(Y + 1, 8, 30)]).range([m.left, W - m.right]);
  return {svg, W, H, m, x, narrow};
}

function xAxis(f) {
  const {svg, H, m, x, narrow} = f;
  const ticks = d3.timeMonth.range(new Date(Y, 9, 1), new Date(Y + 1, 9, 1), narrow ? 3 : 1);
  const g = svg.append("g").attr("class", "axis");
  g.append("line").attr("x1", x.range()[0]).attr("x2", x.range()[1])
    .attr("y1", H - m.bottom).attr("y2", H - m.bottom).attr("stroke", css("--axis"));
  ticks.forEach(t => {
    g.append("line").attr("x1", x(t)).attr("x2", x(t)).attr("y1", H - m.bottom).attr("y2", H - m.bottom + 5)
      .attr("stroke", css("--axis"));
    g.append("text").attr("x", x(t)).attr("y", H - m.bottom + 19).attr("text-anchor", t.getMonth() === 0 ? "start" : "middle")
      .text(MONTHS[t.getMonth()] + (t.getMonth() === 0 ? ` '${String(Y + 1).slice(2)}` : ""));
  });
}

function hover(f, el, values, markers, snap) {
  const {svg, H, m, x} = f;
  const tip = d3.select(el).append("div").attr("class", "tip");
  const rule = svg.append("line").attr("y1", m.top).attr("y2", H - m.bottom)
    .attr("stroke", css("--text-muted")).attr("stroke-width", 1).style("display", "none");
  const dots = svg.append("g").style("display", "none");
  const valid = d => d.y != null;
  svg.append("rect").attr("x", m.left).attr("y", m.top).attr("width", x.range()[1] - m.left).attr("height", H - m.top - m.bottom)
    .attr("fill", "transparent")
    .on("pointermove", ev => {
      const [px] = d3.pointer(ev);
      let i = Math.max(0, Math.min(dates.length - 1, d3.bisector(d => d).center(dates, x.invert(px))));
      if (snap) i = snap(i);
      const html = i == null ? null : values(i);
      if (!html) { rule.style("display", "none"); dots.style("display", "none"); tip.style("display", "none"); return; }
      rule.style("display", null).attr("x1", x(dates[i])).attr("x2", x(dates[i]));
      dots.style("display", null).selectAll("circle").data(markers(i).filter(valid)).join("circle")
        .attr("cx", x(dates[i])).attr("cy", d => d.y).attr("r", 4)
        .attr("fill", d => d.color).attr("stroke", css("--card")).attr("stroke-width", 2);
      tip.style("display", "block").html(html);
      const tw = tip.node().offsetWidth;
      const left = x(dates[i]) + 14 + tw > f.W ? x(dates[i]) - tw - 14 : x(dates[i]) + 14;
      tip.style("left", left + "px").style("top", m.top + 6 + "px");
    })
    .on("pointerleave", () => { rule.style("display", "none"); dots.style("display", "none"); tip.style("display", "none"); });
}

const dot = c => `<svg width="10" height="10"><circle cx="5" cy="5" r="4" fill="var(${c})"/></svg>`;
function tipHtml(i) {
  const c = R.cur[i], p = R.prev[i], a = avgLine[i];
  if (c == null && p == null && a == null) return null;
  const day = dates[i].toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit"});
  const rows = [];
  if (c != null) rows.push(`<div class="row">${dot("--cur")}${YL}: <b>${de(c, 1, false, " %")}</b></div>`);
  if (p != null) rows.push(`<div class="row">${dot("--prev")}${PL}: ${de(p, 1, false, " %")}` +
    (c != null ? ` <span class="${cls(c - p)}">(${de(c - p, 1, true, " Pp")})</span>` : "") + `</div>`);
  if (a != null) rows.push(`<div class="row">${dot("--avg")}${refLabel}: ${de(a, 1, false, " %")}` +
    (c != null ? ` <span class="${cls(c - a)}">(${de(c - a, 1, true, " Pp")})</span>` : "") + `</div>`);
  return `<div class="muted">${day}</div>` + rows.join("");
}

/* ---------- Ansichtswahl ---------- */
let view = "combo", ref = "avg";
try { view = localStorage.getItem("gs-view") || view; ref = localStorage.getItem("gs-ref") || ref; } catch (e) {}
if (!["combo", "level", "stack", "diff"].includes(view)) view = "combo";
if (ref === "prev" && !hasPrev) ref = "avg";

const refArr = () => ref === "prev" ? R.prev : avgLine;
const diffArr = () => ref === "prev" ? R.diffPrev : R.diffAvg;
const refName = () => ref === "prev" ? `Vorjahr ${PL}` : `Durchschnitt ${yrs}`;
const refShort = () => ref === "prev" ? "Vorjahr" : `Ø ${yrs}`;
// Wochenbalken: jeder 7. Tag, rückwärts vom aktuellen Stand, damit der letzte Balken „heute“ ist
const barIdx = () => { const out = [];
  for (let i = lastIdx; i >= 0; i -= 7) if (R.cur[i] != null && diffArr()[i] != null && refArr()[i] != null) out.unshift(i);
  return out; };
const snapTo = bars => i => { let best = null, bd = Infinity;
  bars.forEach(b => { const d = Math.abs(b - i); if (d < bd) { bd = d; best = b; } });
  return bd <= 4 ? best : null; };

function tipDiff(i) {
  const d = diffArr()[i], c = R.cur[i], r = refArr()[i];
  if (d == null) return null;
  const day = dates[i].toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit"});
  const other = ref === "prev" ? R.diffAvg[i] : (hasPrev ? R.diffPrev[i] : null);
  return `<div class="muted">${day}</div>` +
    `<div><span class="big ${cls(d)}">${de(d, 1, true, " Pp")}</span> zum ${refShort()}</div>` +
    `<div class="muted">${YL}: ${de(c, 1, false, " %")} · ${refShort()}: ${de(r, 1, false, " %")}</div>` +
    (other != null ? `<div class="muted">zum ${ref === "prev" ? `Ø ${yrs}` : "Vorjahr"}: ${de(other, 1, true, " Pp")}</div>` : "");
}

// Balken mit abgerundetem Ende weg von der Grundlinie
function barPath(x0, w, yBase, yEnd, r = 4) {
  const h = Math.abs(yEnd - yBase); r = Math.min(r, w / 2, h);
  if (h < 0.5) return "";
  return yEnd < yBase
    ? `M${x0},${yBase}V${yEnd + r}Q${x0},${yEnd} ${x0 + r},${yEnd}H${x0 + w - r}Q${x0 + w},${yEnd} ${x0 + w},${yEnd + r}V${yBase}Z`
    : `M${x0},${yBase}V${yEnd - r}Q${x0},${yEnd} ${x0 + r},${yEnd}H${x0 + w - r}Q${x0 + w},${yEnd} ${x0 + w},${yEnd - r}V${yBase}Z`;
}

function updateControls() {
  document.querySelectorAll("#viewSeg button").forEach(b => b.setAttribute("aria-pressed", b.dataset.v === view));
  document.querySelectorAll("#refSeg button").forEach(b => b.setAttribute("aria-pressed", b.dataset.r === ref));
  document.getElementById("refWrap").hidden = view === "level" || !hasPrev;
  const title = {combo: ref === "prev" ? "Füllstand und Abstand zum Vorjahr" : "Füllstand und Abstand zum Durchschnitt",
    level: "So voll sind die Gasspeicher",
    stack: ref === "prev" ? "So viel fehlt zum Vorjahr" : "So viel fehlt zum Durchschnitt",
    diff: ref === "prev" ? "Abweichung vom Vorjahr" : "Abweichung vom Durchschnitt"}[view];
  document.getElementById("mainTitle").textContent = title;
  const note = document.getElementById("mainNote");
  note.hidden = view === "level";
  note.textContent = view === "combo"
    ? `Über der Nulllinie: Füllstand ${YL} (blau) und was zum ${refName()} fehlt (hellrot). Unter der Nulllinie steht dieselbe Lücke noch einmal als roter Balken, im gleichen Maßstab. Wochenwerte.`
    : view === "stack"
    ? `Jeder Balken ist so hoch wie der Vergleichswert (${refName()}). Blau ist das Gas, das ${YL} im Speicher ist; rot ist, was dazu fehlt. Wochenwerte.`
    : `Die Nulllinie ist der Vergleichswert (${refName()}). Jeder Balken zeigt den Abstand in Prozentpunkten. Wochenwerte.`;
  const anyAbove = barIdx().some(i => diffArr()[i] > 0);
  const sw = c => `<rect x="1" y="0" width="20" height="10" rx="2" fill="${c}"/>`;
  document.getElementById("legend1").innerHTML = view === "level" ? legendLevel
    : view === "combo"
      ? lg(sw("var(--cur)"), `Füllstand ${YL}`) + lg(lgLine("--avg", 2, "0.1 4.5"), refName()) +
        lg(`<rect x="1" y="0" width="9" height="10" rx="2" fill="var(--gap)" opacity=".38"/><rect x="12" y="0" width="9" height="10" rx="2" fill="var(--gap)"/>`,
           `fehlt zum ${refShort()} (oben hell, unten als Balken)`) +
        (anyAbove ? lg(sw("var(--pos)"), `über ${refShort()}`) : "")
    : view === "stack"
      ? lg(sw("var(--cur)").replace("<rect", `<rect opacity=".35"`), `Füllstand ${YL}`) + lg(sw("var(--gap)"), `fehlt zum ${refShort()}`) +
        (anyAbove ? lg(sw("var(--pos)"), `über ${refShort()}`) : "")
      : lg(sw("var(--gap)"), `unter ${refShort()}`) + (anyAbove ? lg(sw("var(--pos)"), `über ${refShort()}`) : "");
}

document.getElementById("viewSeg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  view = b.dataset.v; try { localStorage.setItem("gs-view", view); } catch (err) {}
  updateControls(); drawMain();
});
document.getElementById("refSeg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  ref = b.dataset.r; try { localStorage.setItem("gs-ref", ref); } catch (err) {}
  updateControls(); drawMain();
});
updateControls();

/* ---------- Ansicht „Lücke“: gestapelte Wochenbalken bis zum Vergleichswert ---------- */
function drawStack() {
  const el = document.getElementById("main");
  const f = frame(el, n => n ? 330 : 440, n => n ? 92 : 128);
  const {svg, W, m, x, narrow} = f, H = f.H;
  const y = d3.scaleLinear().domain([0, 100]).range([H - m.bottom, m.top]);
  svg.attr("aria-label", `Füllstand ${YL} und fehlende Menge bis zum ${refName()}, wöchentlich`);
  const g = svg.append("g").attr("class", "axis");
  [0, 25, 50, 75, 100].forEach(v => {
    if (v > 0) g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v)).attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text(v === 100 ? "100 %" : v);
  });
  xAxis(f);
  const bars = barIdx(), RA = refArr(), D = diffArr();
  const bw = Math.max(2, (x(new Date(Y, 0, 8)) - x(new Date(Y, 0, 1))) - 2);
  const gp = 2; // Abstand zwischen den Segmenten
  bars.forEach(i => {
    const x0 = x(dates[i]) - bw / 2, c = R.cur[i], r = RA[i];
    const lo = Math.min(c, r), hi = Math.max(c, r);
    svg.append("path").attr("fill", css("--cur")).attr("opacity", .35)
      .attr("d", barPath(x0, bw, y(0), y(lo), c >= r ? 0 : 0));
    if (hi - lo > 0.05) svg.append("path").attr("fill", c < r ? css("--gap") : css("--pos"))
      .attr("d", barPath(x0, bw, y(lo) - gp, y(hi)));
  });
  // Vergleichslinie zur Orientierung
  svg.append("path").attr("fill", "none").attr("stroke", css("--avg")).attr("stroke-width", 1.5).attr("stroke-dasharray", "0.1 4")
    .attr("stroke-linecap", "round")
    .attr("d", d3.line().defined(i => RA[i] != null).x(i => x(dates[i])).y(i => y(RA[i])).curve(d3.curveMonotoneX)(d3.range(dates.length)));
  // Beschriftung am aktuellen Balken
  const li = bars[bars.length - 1];
  if (li != null) {
    const lx = x(dates[li]) + bw / 2, ym = (y(R.cur[li]) + y(RA[li])) / 2, labelX = x.range()[1] + 14;
    svg.append("path").attr("fill", "none").attr("stroke", css("--gap")).attr("stroke-width", 1).attr("opacity", .7)
      .attr("d", `M${lx + 3},${ym} L${labelX - 4},${ym}`);
    const t = svg.append("text");
    t.append("tspan").attr("x", labelX).attr("y", ym + 2).attr("font-size", narrow ? 15 : 17).attr("font-weight", 700)
      .attr("fill", D[li] < 0 ? css("--gap") : css("--pos")).text(de(D[li], 1, true, " Pp"));
    t.append("tspan").attr("x", labelX).attr("y", ym + 17).attr("font-size", 12).attr("fill", css("--text-secondary")).text(`zum ${refShort()}`);
  }
  hover(f, el, tipDiff, i => [
    {y: y(R.cur[i]), color: css("--cur")}, {y: y(RA[i]), color: css("--avg")},
  ], snapTo(bars));
}

/* ---------- Ansicht „Abweichung“: Balken ab der Nulllinie ---------- */
function drawDiff() {
  const el = document.getElementById("main");
  const f = frame(el, n => n ? 330 : 440, n => n ? 92 : 128);
  const {svg, W, H, m, x, narrow} = f;
  const bars = barIdx(), D = diffArr();
  const vals = bars.map(i => D[i]);
  const lo = Math.min(-5, d3.min(vals) ?? 0), hi = Math.max(5, d3.max(vals) ?? 0), pad = (hi - lo) * .1;
  const y = d3.scaleLinear().domain([lo < -5 ? lo - pad : lo, hi > 5 ? hi + pad : hi]).nice().range([H - m.bottom, m.top]);
  svg.attr("aria-label", `Abstand des Füllstands ${YL} zum ${refName()} in Prozentpunkten, wöchentlich`);
  const g = svg.append("g").attr("class", "axis");
  y.ticks(narrow ? 5 : 8).forEach(v => {
    if (v !== 0) g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v)).attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text((v > 0 ? "+" : "") + v);
  });
  xAxis(f);
  const bw = Math.max(2, (x(new Date(Y, 0, 8)) - x(new Date(Y, 0, 1))) - 2);
  bars.forEach(i => {
    svg.append("path").attr("fill", D[i] < 0 ? css("--gap") : css("--pos"))
      .attr("d", barPath(x(dates[i]) - bw / 2, bw, y(0), y(D[i])));
  });
  // Nulllinie = Vergleichswert
  svg.append("line").attr("x1", m.left).attr("x2", W - m.right + 6).attr("y1", y(0)).attr("y2", y(0))
    .attr("stroke", css("--text-secondary")).attr("stroke-width", 1.5);
  svg.append("text").attr("x", W - m.right + 10).attr("y", y(0) + 4).attr("font-size", 12).attr("fill", css("--text-secondary"))
    .text(`= ${refShort()}`);
  // Aktueller Wert und größter Abstand
  const li = bars[bars.length - 1];
  if (li != null) {
    const lab = (i, txt, color, weight, size) => {
      const v = D[i], yy = v < 0 ? y(v) + 16 : y(v) - 7;
      svg.append("text").attr("x", x(dates[i])).attr("y", yy).attr("text-anchor", "middle")
        .attr("font-size", size).attr("font-weight", weight).attr("fill", color).text(txt);
    };
    const mi = bars.reduce((a, i) => Math.abs(D[i]) > Math.abs(D[a]) ? i : a, bars[0]);
    if (mi !== li && Math.abs(x(dates[mi]) - x(dates[li])) > 60)
      lab(mi, `${de(D[mi], 1, true)} (max.)`, css("--text-secondary"), 500, 12);
    svg.append("text").attr("x", x(dates[li]) + bw / 2 + 6).attr("y", y(D[li]) + (D[li] < 0 ? 0 : 12))
      .attr("font-size", narrow ? 14 : 16).attr("font-weight", 700).attr("fill", D[li] < 0 ? css("--gap") : css("--pos"))
      .text(de(D[li], 1, true, " Pp"));
  }
  hover(f, el, tipDiff, i => [{y: y(D[i]), color: D[i] < 0 ? css("--gap") : css("--pos")}], snapTo(bars));
}

/* ---------- Ansicht „Kombiniert“: Füllstand oben, Abstand unten, gleicher Maßstab ---------- */
function drawCombo() {
  const el = document.getElementById("main");
  const f = frame(el, n => n ? 380 : 500, n => n ? 92 : 128);
  const {svg, W, H, m, x, narrow} = f;
  const bars = barIdx(), RA = refArr(), D = diffArr();
  const vals = bars.map(i => D[i]);
  const dMin = Math.min(-10, d3.min(vals) ?? 0), dMax = Math.max(0, d3.max(vals) ?? 0);
  const lowLo = Math.floor((dMin - 4) / 10) * 10;                 // unteres Ende, auf 10 gerundet
  const lowHi = dMax > 0 ? Math.ceil((dMax + 2) / 5) * 5 : 0;      // nur falls Werte über dem Vergleich liegen
  const sep = lowHi > 0 ? 14 : 0;                                  // Abstand zwischen den Feldern, wenn nötig
  const units = 100 + (lowHi - lowLo);
  const plotH = H - m.top - m.bottom - sep;
  const u = plotH / units;                                         // Pixel je Prozentpunkt – oben und unten gleich
  const y0 = m.top + 100 * u;                                      // Nulllinie
  const yTop = v => y0 - v * u;                                    // Füllstand
  const zLow = y0 + sep + lowHi * u;                               // Null des Abstandsfelds
  const yLow = v => zLow - v * u;
  svg.attr("aria-label", `Füllstand ${YL} oberhalb der Nulllinie, Abstand zum ${refName()} unterhalb, wöchentlich`);

  const g = svg.append("g").attr("class", "axis");
  [25, 50, 75, 100].forEach(v => {
    g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", yTop(v)).attr("y2", yTop(v)).attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", yTop(v) + 4).attr("text-anchor", "end").text(v === 100 ? "100 %" : v);
  });
  const lowTicks = d3.range(lowLo, lowHi + 0.1, 10).filter(v => v !== 0);
  lowTicks.forEach(v => {
    g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", yLow(v)).attr("y2", yLow(v)).attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", yLow(v) + 4).attr("text-anchor", "end").text((v > 0 ? "+" : "−") + Math.abs(v) + (v === lowLo ? " Pp" : ""));
  });
  g.append("text").attr("x", m.left - 8).attr("y", y0 + 4).attr("text-anchor", "end").text("0");
  // x-Achse unten
  xAxis(f);

  const bw = Math.max(2, (x(new Date(Y, 0, 8)) - x(new Date(Y, 0, 1))) - 2);
  const lightOp = .38;
  bars.forEach(i => {
    const x0 = x(dates[i]) - bw / 2, c = R.cur[i], r = RA[i], col = D[i] < 0 ? css("--gap") : css("--pos");
    // oben: Füllstand bis zum kleineren Wert, darüber die Lücke bzw. der Überschuss in heller Farbe
    svg.append("path").attr("fill", css("--cur")).attr("opacity", .85)
      .attr("d", barPath(x0, bw, y0 - 1, yTop(Math.min(c, r)), c > r ? 0 : 4));
    if (Math.abs(c - r) > 0.05) svg.append("path").attr("fill", col).attr("opacity", lightOp)
      .attr("d", barPath(x0, bw, yTop(Math.min(c, r)) - 2, yTop(Math.max(c, r))));
    // unten: dieselbe Strecke als kräftiger Balken
    svg.append("path").attr("fill", col)
      .attr("d", barPath(x0, bw, D[i] < 0 ? zLow + 1 : zLow - 1, yLow(D[i])));
  });
  // Stelle mit dem kleinsten Abstand: oben und unten denselben Wert nennen
  const sm = bars.reduce((a, i) => Math.abs(D[i]) < Math.abs(D[a]) ? i : a, bars[0]);
  if (sm != null && sm !== bars[bars.length - 1] && Math.abs(x(dates[sm]) - x(dates[bars[bars.length - 1]])) > 70) {
    const sx = x(dates[sm]), col = D[sm] < 0 ? css("--gap") : css("--pos"), txt = de(D[sm], 1, true, " Pp");
    const yA = yTop(Math.max(R.cur[sm], RA[sm])), yB = yTop(Math.min(R.cur[sm], RA[sm]));
    const ann = svg.append("g").attr("pointer-events", "none");
    // Klammer links neben der oberen Lücke
    const kx = sx - bw / 2 - 4;
    ann.append("path").attr("fill", "none").attr("stroke", col).attr("stroke-width", 1.5)
      .attr("d", `M${kx + 3},${yA} H${kx} V${yB - 2} H${kx + 3}`);
    ann.append("path").attr("fill", "none").attr("stroke", col).attr("stroke-width", 1.5)
      .attr("d", `M${kx + 3},${zLow + 1} H${kx} V${yLow(D[sm])} H${kx + 3}`);
    const halo = sel => sel.attr("paint-order", "stroke").attr("stroke", css("--card")).attr("stroke-width", 4).attr("stroke-linejoin", "round");
    const top = ann.append("text").attr("x", sx).attr("y", yA - 22).attr("text-anchor", "middle").call(halo);
    top.append("tspan").attr("x", sx).attr("font-size", 11).attr("fill", css("--text-secondary")).text("kleinster Abstand");
    top.append("tspan").attr("x", sx).attr("dy", 15).attr("font-size", narrow ? 13 : 14).attr("font-weight", 700).attr("fill", col).text(txt);
    // unter die längsten Nachbarbalken setzen, damit die Zahl frei steht
    const near = bars.filter(i => Math.abs(x(dates[i]) - sx) < 34).map(i => D[i]);
    const yLab = D[sm] < 0 ? yLow(Math.min(...near)) + 16 : yLow(Math.max(...near)) - 6;
    ann.append("path").attr("fill", "none").attr("stroke", col).attr("stroke-width", 1).attr("opacity", .7)
      .attr("d", `M${sx},${yLow(D[sm]) + 3} V${yLab - 12}`);
    ann.append("text").attr("x", sx).attr("y", yLab).attr("text-anchor", "middle").call(halo)
      .attr("font-size", narrow ? 13 : 14).attr("font-weight", 700).attr("fill", col).text(txt);
  }
  // Vergleichswert als gepunktete Linie im oberen Feld
  svg.append("path").attr("fill", "none").attr("stroke", css("--avg")).attr("stroke-width", 2).attr("stroke-dasharray", "0.1 4.5")
    .attr("stroke-linecap", "round")
    .attr("d", d3.line().defined(i => RA[i] != null).x(i => x(dates[i])).y(i => yTop(RA[i])).curve(d3.curveMonotoneX)(d3.range(dates.length)));
  // Nulllinie(n)
  svg.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y0).attr("y2", y0)
    .attr("stroke", css("--text-secondary")).attr("stroke-width", 1.5);
  if (sep) svg.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", zLow).attr("y2", zLow)
    .attr("stroke", css("--text-secondary")).attr("stroke-width", 1.5);

  // Werte am aktuellen Balken
  const li = bars[bars.length - 1];
  if (li != null) {
    const lx = x(dates[li]) + bw / 2 + 6;
    const t1 = svg.append("text").attr("x", lx).attr("y", yTop(R.cur[li]) + 5).attr("font-size", narrow ? 14 : 16)
      .attr("font-weight", 650).attr("fill", css("--cur")).text(de(R.cur[li], 1, false, " %"));
    const ra = svg.append("text").attr("x", lx).attr("y", yTop(RA[li]) + 4).attr("font-size", 12)
      .attr("fill", css("--text-secondary")).text(`${refShort()}: ${de(RA[li], 1, false, " %")}`);
    if (Math.abs(yTop(RA[li]) - yTop(R.cur[li])) < 18) ra.attr("y", yTop(R.cur[li]) - 14);
    const kx = x(dates[li]) + bw / 2 + 3, colL = D[li] < 0 ? css("--gap") : css("--pos");
    [[yTop(Math.max(R.cur[li], RA[li])), yTop(Math.min(R.cur[li], RA[li])) - 2], [zLow + 1, yLow(D[li])]].forEach(([a, b]) =>
      svg.append("path").attr("fill", "none").attr("stroke", colL).attr("stroke-width", 1.5)
        .attr("d", `M${kx - 3},${a} H${kx} V${b} H${kx - 3}`));
    const t = svg.append("text");
    t.append("tspan").attr("x", lx).attr("y", yLow(D[li]) + (D[li] < 0 ? 0 : 12)).attr("font-size", narrow ? 15 : 17)
      .attr("font-weight", 700).attr("fill", D[li] < 0 ? css("--gap") : css("--pos")).text(de(D[li], 1, true, " Pp"));
    t.append("tspan").attr("x", lx).attr("y", yLow(D[li]) + (D[li] < 0 ? 15 : 27)).attr("font-size", 12)
      .attr("fill", css("--text-secondary")).text(`zum ${refShort()}`);
  }
  hover(f, el, tipDiff, i => [
    {y: yTop(R.cur[i]), color: css("--cur")}, {y: yTop(RA[i]), color: css("--avg")},
    {y: yLow(D[i]), color: D[i] < 0 ? css("--gap") : css("--pos")},
  ], snapTo(bars));
}

/* ---------- Hauptdiagramm ---------- */
function drawMain() {
  if (view === "combo") return drawCombo();
  if (view === "stack") return drawStack();
  if (view === "diff") return drawDiff();
  const el = document.getElementById("main");
  const f = frame(el, n => n ? 330 : 440, n => n ? 92 : 128);
  const {svg, W, H, m, x, narrow} = f;
  const y = d3.scaleLinear().domain([0, 100]).range([H - m.bottom, m.top]);
  svg.attr("aria-label", `Füllstand ${YL} im Vergleich zu Vorjahr und Durchschnitt`);

  // Gitter
  const g = svg.append("g").attr("class", "axis");
  [0, 25, 50, 75, 100].forEach(v => {
    if (v > 0) g.append("line").attr("x1", m.left).attr("x2", W - m.right + (narrow ? 0 : 20)).attr("y1", y(v)).attr("y2", y(v))
      .attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text(v === 100 ? "100 %" : v);
  });
  xAxis(f);

  const X = i => x(dates[i]);
  const has = arr => i => arr[i] != null;
  const idx = d3.range(dates.length);

  if (hasBand) svg.append("path").attr("fill", css("--band"))
    .attr("d", d3.area().defined(i => R.stats.min[i] != null && R.stats.max[i] != null).x(X)
      .y0(i => y(R.stats.min[i])).y1(i => y(R.stats.max[i])).curve(d3.curveMonotoneX)(idx));

  // Lücke zwischen aktuellem Stand und Durchschnitt
  svg.append("path").attr("fill", css("--gap-fill"))
    .attr("d", d3.area().defined(i => R.cur[i] != null && avgLine[i] != null).x(X)
      .y0(i => y(avgLine[i])).y1(i => y(R.cur[i])).curve(d3.curveMonotoneX)(idx));

  const line = (arr, color, w, dash) => svg.append("path").attr("fill", "none").attr("stroke", color)
    .attr("stroke-width", w).attr("stroke-linecap", "round").attr("stroke-linejoin", "round")
    .attr("stroke-dasharray", dash || null)
    .attr("d", d3.line().defined(has(arr)).x(X).y(i => y(arr[i])).curve(d3.curveMonotoneX)(idx));

  line(avgLine, css("--avg"), 2.2, "0.1 4.5");
  if (hasPrev) line(R.prev, css("--prev"), 1.75);
  line(R.cur, css("--cur"), 3.2);

  // Annotation am letzten Datentag
  if (lastIdx >= 0) {
    const lx = X(lastIdx), yc = y(R.cur[lastIdx]);
    const ya = avgLine[lastIdx] != null ? y(avgLine[lastIdx]) : null;
    const yp = hasPrev && R.prev[lastIdx] != null ? y(R.prev[lastIdx]) : null;
    const ann = svg.append("g");
    const bx = lx; // Klammer genau am letzten Tag
    const bracket = (y1, y2, color) => {
      ann.append("line").attr("x1", bx).attr("x2", bx).attr("y1", y1).attr("y2", y2)
        .attr("stroke", color).attr("stroke-width", 1.5);
      [y1, y2].forEach(yy => ann.append("line").attr("x1", bx - 4).attr("x2", bx + 4).attr("y1", yy).attr("y2", yy)
        .attr("stroke", color).attr("stroke-width", 1.5));
    };
    const labels = [];
    if (ya != null) { bracket(yc, ya, css("--gap"));
      labels.push({y: (yc + ya) / 2, color: css("--gap"), big: de(k.dAvgPp, 1, true, " Pp"), small: `zum Ø ${yrs}`}); }
    if (yp != null) {
      ann.append("circle").attr("cx", lx).attr("cy", yp).attr("r", 3.5).attr("fill", css("--prev"));
      labels.push({y: (yc + yp) / 2, color: css("--prev"), big: de(k.dPrevPp, 1, true, " Pp"), small: `zum Vorjahr`});
    }
    // Beschriftungen rechts neben dem Diagramm, mit Hilfslinie zur Klammer
    const labelX = x.range()[1] + 14;
    labels.forEach(l => { l.y0 = l.y; });
    labels.sort((a, b) => a.y - b.y);
    for (let i = 1; i < labels.length; i++) if (labels[i].y - labels[i - 1].y < 38) labels[i].y = labels[i - 1].y + 38;
    // nicht mit dem Wert am Endpunkt kollidieren
    const clash = labels.find(l => Math.abs(l.y - yc) < 30);
    if (clash) { const shift = clash.y - yc < 0 ? yc - 30 - clash.y : yc + 30 - clash.y; labels.forEach(l => { l.y += shift; }); }
    labels.forEach(l => {
      ann.append("path").attr("fill", "none").attr("stroke", l.color).attr("stroke-width", 1).attr("opacity", .7)
        .attr("d", `M${bx + 6},${l.y0} L${labelX - 12},${l.y0} L${labelX - 4},${l.y - 4}`);
      const t = ann.append("text").attr("text-anchor", "start");
      t.append("tspan").attr("x", labelX).attr("y", l.y).attr("font-size", narrow ? 15 : 17).attr("font-weight", 700)
        .attr("fill", l.color).text(l.big);
      t.append("tspan").attr("x", labelX).attr("y", l.y + 15).attr("font-size", 12).attr("fill", css("--text-secondary")).text(l.small);
    });
    // Endpunkt wie beim NDR
    ann.append("circle").attr("cx", lx).attr("cy", yc).attr("r", 5.5).attr("fill", css("--card"))
      .attr("stroke", css("--cur")).attr("stroke-width", 3);
    ann.append("text").attr("x", lx + 10).attr("y", yc + 5).attr("font-size", narrow ? 14 : 16).attr("font-weight", 600)
      .attr("fill", css("--cur")).text(de(R.cur[lastIdx], 1, false, " %"));
  }

  hover(f, el, tipHtml, i => [
    {y: R.cur[i] != null ? y(R.cur[i]) : null, color: css("--cur")},
    {y: hasPrev && R.prev[i] != null ? y(R.prev[i]) : null, color: css("--prev")},
    {y: avgLine[i] != null ? y(avgLine[i]) : null, color: css("--avg")},
  ]);
}

/* ---------- Abstandsdiagramm ---------- */
function drawGap() {
  const el = document.getElementById("gap");
  const f = frame(el, n => n ? 230 : 280);
  const {svg, W, H, m, x, narrow} = f;
  svg.attr("aria-label", "Abstand zum Vorjahr und zum Durchschnitt in Prozentpunkten");
  const vals = R.diffAvg.concat(R.diffPrev).filter(v => v != null);
  const y = d3.scaleLinear().domain([Math.min(-5, d3.min(vals)), Math.max(5, d3.max(vals))]).nice().range([H - m.bottom, m.top]);
  const g = svg.append("g").attr("class", "axis");
  y.ticks(narrow ? 4 : 6).forEach(v => {
    g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v))
      .attr("stroke", v === 0 ? css("--text-muted") : css("--grid")).attr("stroke-width", v === 0 ? 1.2 : 1);
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text((v > 0 ? "+" : "") + v);
  });
  xAxis(f);
  const X = i => x(dates[i]);
  const idx = d3.range(lastIdx + 1);
  svg.append("path").attr("fill", css("--gap-fill"))
    .attr("d", d3.area().defined(i => R.diffAvg[i] != null).x(X).y0(y(0)).y1(i => y(R.diffAvg[i])).curve(d3.curveMonotoneX)(idx));
  const line = (arr, color, w) => svg.append("path").attr("fill", "none").attr("stroke", color).attr("stroke-width", w)
    .attr("stroke-linejoin", "round").attr("stroke-linecap", "round")
    .attr("d", d3.line().defined(i => arr[i] != null).x(X).y(i => y(arr[i])).curve(d3.curveMonotoneX)(idx));
  line(R.diffAvg, css("--gap"), 2.5);
  if (hasPrev) line(R.diffPrev, css("--prev"), 2);
  // Endwerte
  const ends = [{v: R.diffAvg[lastIdx], c: css("--gap")}, {v: hasPrev ? R.diffPrev[lastIdx] : null, c: css("--prev")}]
    .filter(e => e.v != null).map(e => ({...e, y: y(e.v)})).sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 16) ends[i].y = ends[i - 1].y + 16;
  ends.forEach(e => {
    svg.append("circle").attr("cx", X(lastIdx)).attr("cy", y(e.v)).attr("r", 4).attr("fill", e.c);
    svg.append("text").attr("x", X(lastIdx) + 9).attr("y", e.y + 4).attr("font-size", 13).attr("font-weight", 650)
      .attr("fill", e.c).text(de(e.v, 1, true));
  });
  hover(f, el, i => {
    if (i > lastIdx) return null;
    const day = dates[i].toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit"});
    return `<div class="muted">${day}</div>` +
      (R.diffAvg[i] != null ? `<div class="row">${dot("--gap")}vs. Ø: <b>${de(R.diffAvg[i], 1, true, " Pp")}</b></div>` : "") +
      (hasPrev && R.diffPrev[i] != null ? `<div class="row">${dot("--prev")}vs. Vorjahr: <b>${de(R.diffPrev[i], 1, true, " Pp")}</b></div>` : "");
  }, i => [
    {y: i <= lastIdx && R.diffAvg[i] != null ? y(R.diffAvg[i]) : null, color: css("--gap")},
    {y: i <= lastIdx && hasPrev && R.diffPrev[i] != null ? y(R.diffPrev[i]) : null, color: css("--prev")},
  ]);
}


/* ---------- Szenario: Wie weit reicht das Gas? ---------- */
const S = R.scenario;
const dLong = iso => new Date(iso + "T00:00:00").toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit", year: "numeric"});
const dShort = iso => new Date(iso + "T00:00:00").toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit"});
if (S) {
  document.getElementById("scenCard").hidden = false;
  const worst = S.winters.reduce((a, w) => w.drawTwh > a.drawTwh ? w : a);
  const nEmpty = S.winters.filter(w => w.emptyDate).length;
  document.getElementById("scenLead").innerHTML =
    `Die bisher höchste Entnahme ab dem ${dShort(S.start)} gab es im Winter <b>${worst.label}</b>: <b>${de(worst.drawTwh, 1, false, " TWh")}</b>. ` +
    `Ginge heute genauso viel aus den Speichern, lägen wir im Tief bei <b class="${cls(worst.landTwh)}">${de(worst.landPct, 1, false, " %")}</b> ` +
    `(${de(worst.landTwh, 1, false, " TWh")})` + (worst.emptyDate ? ` – rechnerisch wären die Speicher am <b>${dLong(worst.emptyDate)}</b> leer.` : ".") +
    ` In ${nEmpty} von ${S.winters.length} Wintern würde das heutige Gas nicht reichen.`;
  document.getElementById("legendScen").innerHTML =
    lg(`<circle cx="11" cy="5" r="4" fill="var(--cur)"/>`, `heute ${de(k.full, 1, false, " %")}`) +
    lg(lgLine("--cur", 2), `bisher ${YL}`) +
    lg(lgLine("--gap", 2.5), `höchste Entnahme (${worst.label})`) +
    lg(`<line x1="1" y1="5" x2="21" y2="5" stroke="var(--text-muted)" stroke-width="1.5" opacity=".55"/>`, "andere Winter") +
    (S.feb1 ? lg(`<circle cx="11" cy="5" r="3.5" fill="none" stroke="var(--text-secondary)" stroke-width="1.5"/>`, "Vorgabe 1. Februar: 30 %") : "");

  const rows = [...S.winters].sort((a, b) => b.drawTwh - a.drawTwh);
  document.getElementById("scenTable").outerHTML = `<div class="scroll"><table id="scenTable" style="margin-top:14px">` +
    `<tr><th>Winter</th><th>Entnahme ab ${dShort(S.start)}</th><th>Tiefpunkt damals</th><th>wir im Tief</th>` +
    (S.feb1 ? `<th>am 01.02.</th>` : "") + `<th>leer ab</th></tr>` +
    rows.map(w => `<tr class="${w === worst ? "hl" : ""}"><td>${w.label}</td><td>${de(w.drawTwh, 1, false, " TWh")}</td>` +
      `<td>${dShort(w.lowDate)}${w.lowDate.slice(2, 4)}</td>` +
      `<td class="${w.landTwh < 0 ? "neg" : ""}">${de(w.landPct, 1, false, " %")} <span class="muted" style="color:var(--text-secondary)">(${de(w.landTwh, 0, false, " TWh")})</span></td>` +
      (S.feb1 ? `<td class="${w.feb1Pct != null && w.feb1Pct < 30 ? "neg" : ""}">${de(w.feb1Pct, 1, false, " %")}</td>` : "") +
      `<td>${w.emptyDate ? dLong(w.emptyDate) : "–"}</td></tr>`).join("") + `</table></div>`;
}

// Szenario für einen beliebigen Stichtag (Index ab 1. Oktober) – Grundlage der Animation
function scenFrame(ti) {
  // Prozent = offizieller Füllstand des Stichtags ± Veränderung in TWh (wie in Python)
  const A = S.actualTwh, P = S.actualPct, wgv = S.wgv;
  let cur = A[ti], pct = P[ti], j = ti;
  while (cur == null && j > 0) { cur = A[--j]; pct = P[j]; }
  const winters = S.winters.map(w => {
    const s0 = w.hist[ti];
    if (s0 == null || cur == null) return null;
    const path = w.hist.map(v => v == null ? null : +(pct + (v - s0) / wgv * 100).toFixed(2));
    const lowV = d3.min(w.hist.slice(ti).filter(v => v != null));
    const draw = s0 - lowV, land = cur - draw;
    return {label: w.label, path, drawTwh: draw, landTwh: land, landPct: pct - draw / wgv * 100};
  }).filter(Boolean);
  const worst = winters.reduce((a, w) => w.drawTwh > a.drawTwh ? w : a, winters[0]);
  return {ti, curPct: pct, winters, worst, actual: P.slice(0, ti + 1),
          isToday: ti === S.todayIdx};
}
let scenTi = S ? S.todayIdx : 0;

function drawScen() {
  if (!S) return;
  const f = scenFrame(scenTi);
  const el = document.getElementById("scen");
  el.innerHTML = "";
  const W = el.clientWidth, narrow = W < 600, H = narrow ? 320 : 400;
  const m = {top: 14, right: narrow ? 70 : 96, bottom: 28, left: 38};
  const svg = d3.select(el).append("svg").attr("width", W).attr("height", H).attr("role", "img")
    .attr("aria-label", "Szenarien für den Speicherfüllstand bis Ende Mai, wenn so viel entnommen wird wie in früheren Wintern");
  // feste Zeitachse 1. Oktober – 31. Mai; heute ist der gemeinsame Ankerpunkt aller Linien
  const t0 = new Date(S.axisStart + "T00:00:00"), t1 = new Date(S.end + "T00:00:00"), ti = f.ti;
  const n = S.winters[0].hist.length;
  const sd = d3.range(n).map(i => d3.timeDay.offset(t0, i));
  const tn = sd[ti];
  const x = d3.scaleTime().domain([t0, t1]).range([m.left, W - m.right]);
  // feste y-Achse (−40 bis 100 %), damit Bilder verschiedener Tage vergleichbar bleiben (Animation)
  const y = d3.scaleLinear().domain([-40, 100]).range([H - m.bottom, m.top]).clamp(true);
  const worst = f.worst;

  // Bereich unter 0 = fehlendes Gas
  svg.append("rect").attr("x", m.left).attr("width", x.range()[1] - m.left).attr("y", y(0)).attr("height", y.range()[0] - y(0))
    .attr("fill", css("--gap-fill"));
  const g = svg.append("g").attr("class", "axis");
  y.ticks(narrow ? 5 : 7).forEach(v => {
    if (v !== 0) g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v)).attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text(v === 0 ? "0 %" : v);
  });
  g.append("line").attr("x1", m.left).attr("x2", x.range()[1]).attr("y1", H - m.bottom).attr("y2", H - m.bottom).attr("stroke", css("--axis"));
  d3.timeMonth.range(d3.timeMonth.ceil(t0), t1, narrow ? 2 : 1).forEach(t => {
    g.append("line").attr("x1", x(t)).attr("x2", x(t)).attr("y1", H - m.bottom).attr("y2", H - m.bottom + 5).attr("stroke", css("--axis"));
    g.append("text").attr("x", x(t)).attr("y", H - m.bottom + 19).attr("text-anchor", "middle")
      .text(MONTHS[t.getMonth()] + (t.getMonth() === 0 ? ` '${String(t.getFullYear()).slice(2)}` : ""));
  });
  svg.append("line").attr("x1", m.left).attr("x2", x.range()[1]).attr("y1", y(0)).attr("y2", y(0))
    .attr("stroke", css("--text-secondary")).attr("stroke-width", 1.5);


  // Vergangenheit (links von heute) leicht abgedeckt
  svg.append("rect").attr("x", m.left).attr("y", m.top).attr("width", x(tn) - m.left).attr("height", H - m.top - m.bottom)
    .attr("fill", css("--card")).attr("opacity", .45);
  svg.append("text").attr("x", x(tn) - 6).attr("y", m.top + 12).attr("text-anchor", "end").attr("font-size", 11)
    .attr("fill", css("--text-muted")).text(ti > 20 ? "bisher" : "");
  svg.append("text").attr("x", x(tn) + 6).attr("y", m.top + 12).attr("font-size", 11)
    .attr("fill", css("--text-secondary")).text("Szenario →");
  svg.append("line").attr("x1", x(tn)).attr("x2", x(tn)).attr("y1", m.top).attr("y2", H - m.bottom)
    .attr("stroke", css("--cur")).attr("stroke-width", 1.5).attr("stroke-opacity", .6);

  svg.append("text").attr("x", x(tn) + 6).attr("y", y(0) + 16).attr("font-size", 12).attr("fill", css("--text-secondary"))
    .attr("paint-order", "stroke").attr("stroke", css("--card")).attr("stroke-width", 4).attr("stroke-opacity", .85)
    .text("Speicher leer – darunter fehlt Gas");
  // Pfade in zwei Teilen: bis heute blass, ab heute kräftig
  const line = d3.line().defined(d => d.v != null).x(d => x(sd[d.i])).y(d => y(d.v)).curve(d3.curveMonotoneX);
  const past = p => p.slice(0, ti + 1).map((v, i) => ({v, i}));
  const fut = p => p.slice(ti).map((v, j) => ({v, i: ti + j}));
  const others = f.winters.filter(w => w !== worst);
  others.forEach(w => svg.append("path").attr("fill", "none")
    .attr("stroke", css("--text-muted")).attr("stroke-opacity", .22).attr("stroke-width", 1.3).attr("d", line(past(w.path))));
  svg.append("path").attr("fill", "none").attr("stroke", css("--gap")).attr("stroke-opacity", .35).attr("stroke-width", 2)
    .attr("d", line(past(worst.path)));
  svg.append("path").attr("fill", "none").attr("stroke", css("--cur")).attr("stroke-width", 2.5)
    .attr("d", line(f.actual.map((v, i) => ({v, i}))));
  others.forEach(w => svg.append("path").attr("fill", "none")
    .attr("stroke", css("--text-muted")).attr("stroke-opacity", .55).attr("stroke-width", 1.5).attr("d", line(fut(w.path))));
  svg.append("path").attr("fill", "none").attr("stroke", css("--gap")).attr("stroke-width", 2.8).attr("d", line(fut(worst.path)));

  // Vorgabe 1. Februar
  if (S.feb1) {
    const fx = x(new Date(S.feb1 + "T00:00:00"));
    svg.append("line").attr("x1", fx).attr("x2", fx).attr("y1", m.top).attr("y2", H - m.bottom)
      .attr("stroke", css("--text-muted")).attr("stroke-dasharray", "3 3");
    svg.append("circle").attr("cx", fx).attr("cy", y(30)).attr("r", 4.5).attr("fill", css("--card"))
      .attr("stroke", css("--text-secondary")).attr("stroke-width", 1.8);
    svg.append("text").attr("x", fx + 8).attr("y", y(30) - 8).attr("font-size", 12).attr("fill", css("--text-secondary"))
      .attr("paint-order", "stroke").attr("stroke", css("--card")).attr("stroke-width", 4).text("Vorgabe 1.2.: 30 %");
  }
  // Start
  svg.append("circle").attr("cx", x(tn)).attr("cy", y(f.curPct)).attr("r", 6).attr("fill", css("--cur"))
    .attr("stroke", css("--card")).attr("stroke-width", 2);
  svg.append("text").attr("x", x(tn) + 10).attr("y", y(f.curPct) - 10).attr("font-size", narrow ? 13 : 14).attr("font-weight", 650)
    .attr("fill", css("--cur")).attr("paint-order", "stroke").attr("stroke", css("--card")).attr("stroke-width", 4)
    .text(`${f.isToday ? "heute" : tn.toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit"}) + ":"} ${de(f.curPct, 1, false, " %")}`);
  // Tiefpunkt der höchsten Entnahme beschriften
  const li = worst.path.reduce((a, v, i) => i >= ti && v != null && (a < 0 || v < worst.path[a]) ? i : a, -1);
  if (li >= 0) {
    svg.append("circle").attr("cx", x(sd[li])).attr("cy", y(worst.path[li])).attr("r", 4).attr("fill", css("--gap"));
    const lt = svg.append("text").attr("x", x(sd[li])).attr("y", y(worst.path[li]) + 20).attr("text-anchor", "middle")
      .attr("paint-order", "stroke").attr("stroke", css("--card")).attr("stroke-width", 4);
    lt.append("tspan").attr("font-size", narrow ? 13 : 15).attr("font-weight", 700).attr("fill", css("--gap"))
      .text(`${de(worst.landPct, 1, false, " %")} wie ${worst.label}`);
  }
  // Endwerte rechts: nur die höchste Entnahme und Spannweite
  svg.append("text").attr("x", x.range()[1] + 8).attr("y", y(worst.path[n - 1] ?? 0) + 4).attr("font-size", 12)
    .attr("fill", css("--gap")).attr("font-weight", 650).text(worst.label);

  // Hover
  const tip = d3.select(el).append("div").attr("class", "tip");
  const rule = svg.append("line").attr("y1", m.top).attr("y2", H - m.bottom).attr("stroke", css("--text-muted")).style("display", "none");
  svg.append("rect").attr("x", m.left).attr("y", m.top).attr("width", x.range()[1] - m.left).attr("height", H - m.top - m.bottom)
    .attr("fill", "transparent")
    .on("pointermove", ev => {
      const [px] = d3.pointer(ev);
      const i = Math.max(0, Math.min(n - 1, d3.bisector(d => d).center(sd, x.invert(px))));
      const list = f.winters.map(w => ({w, v: w.path[i]})).filter(o => o.v != null).sort((a, b) => a.v - b.v);
      const act = i <= ti ? f.actual[i] : null;
      rule.style("display", null).attr("x1", x(sd[i])).attr("x2", x(sd[i]));
      tip.style("display", "block").html(
        (i < ti ? `<div class="muted">${sd[i].toLocaleDateString("de-DE")} – Winter auf ${f.isToday ? "heute" : "den Stichtag"} verschoben</div>` +
                  (act != null ? `<div class="row" style="font-weight:650">${YL} tatsächlich: ${de(act, 1, false, " %")}</div>` : "")
                : `<div class="muted">${sd[i].toLocaleDateString("de-DE")} – wenn es läuft wie …</div>`) +
        list.map(o => `<div class="row"${o.w === worst ? ' style="font-weight:650"' : ""}>${o.w.label}: ` +
          `<span class="${o.v < 0 ? "neg" : ""}">${de(o.v, 1, false, " %")}</span></div>`).join(""));
      const tw = tip.node().offsetWidth;
      tip.style("left", (x(sd[i]) + 14 + tw > W ? x(sd[i]) - tw - 14 : x(sd[i]) + 14) + "px").style("top", m.top + "px");
    })
    .on("pointerleave", () => { rule.style("display", "none"); tip.style("display", "none"); });
}

/* ---------- Animation: Stichtag vom 1. Oktober bis heute ---------- */
if (S) {
  const btn = document.getElementById("scenPlay"), sl = document.getElementById("scenSlider"), lab = document.getElementById("scenDay");
  const t0 = new Date(S.axisStart + "T00:00:00");
  sl.max = S.todayIdx; sl.value = S.todayIdx;
  let timer = null;
  const show = i => {
    scenTi = i; sl.value = i;
    const d = d3.timeDay.offset(t0, i);
    lab.textContent = i === S.todayIdx ? `heute (${d.toLocaleDateString("de-DE")})` : d.toLocaleDateString("de-DE");
    drawScen();
  };
  const stop = () => { clearInterval(timer); timer = null; btn.textContent = "▶"; btn.setAttribute("aria-label", "Abspielen"); };
  btn.addEventListener("click", () => {
    if (timer) return stop();
    let i = scenTi >= S.todayIdx ? 0 : scenTi;
    btn.textContent = "❚❚"; btn.setAttribute("aria-label", "Anhalten");
    show(i);
    timer = setInterval(() => { if (++i > S.todayIdx) return stop(); show(i); }, Math.max(40, 6000 / S.todayIdx));
  });
  sl.addEventListener("input", () => { stop(); show(+sl.value); });
  show(S.todayIdx);
  // Link nur zeigen, wenn das GIF neben der Seite liegt (GitHub Pages)
  if (location.protocol.startsWith("http"))
    fetch("szenario.gif", {method: "HEAD"}).then(r => { if (r.ok) document.getElementById("scenGif").hidden = false; }).catch(() => {});
}

/* ---------- Wetter und Ausspeicherung ---------- */
const C = R.climate;
const fitLine = pts => {
  if (pts.length < 2) return null;
  const mx = d3.mean(pts, p => p.temp), my = d3.mean(pts, p => p.wdTwh);
  const sxx = d3.sum(pts, p => (p.temp - mx) ** 2);
  if (!sxx) return null;
  const b = d3.sum(pts, p => (p.temp - mx) * (p.wdTwh - my)) / sxx;
  return {a: my - b * mx, b};
};
if (C) {
  document.getElementById("climCard").hidden = false;
  const pre = C.winters.filter(w => w.era === "vor"), post = C.winters.filter(w => w.era === "nach");
  const fPre = fitLine(pre);
  const xs = C.winters.map(w => w.temp), ys = C.winters.map(w => w.wdTwh);
  const mx = d3.mean(xs), my = d3.mean(ys);
  const r = d3.sum(C.winters, w => (w.temp - mx) * (w.wdTwh - my)) /
    Math.sqrt(d3.sum(xs, x => (x - mx) ** 2) * d3.sum(ys, y => (y - my) ** 2));
  const extra = fPre ? post.map(w => w.wdTwh - (fPre.a + fPre.b * w.temp)) : [];
  document.getElementById("climLead").innerHTML =
    (fPre ? `Bis 2021/22 galt grob: <b>jedes Grad kälter ≈ ${de(-fPre.b, 0, false, " TWh")}</b> mehr Ausspeicherung. ` : "") +
    (extra.length ? `Seit 2022/23 lag die Entnahme im Mittel <b>${de(d3.mean(extra), 0, true, " TWh")}</b> über dem, was die Temperatur nach dem alten Muster erwarten ließe.` : "");
  document.getElementById("climNote").textContent =
    `Jeder Punkt ist ein Winter (Oktober–März): Ø-Temperatur in Deutschland (DWD, Gebietsmittel; Normalwert 1991–2020: ${de(C.norm, 1, false, " °C")}) ` +
    `gegen die Ausspeicherung aus den deutschen Speichern (AGSI+, ohne gleichzeitige Einspeicherung). Korrelation r = ${de(r, 2)}. ` +
    `Bis Sommer 2022 floss russisches Pipelinegas, danach vor allem Norwegen und LNG. Wenige Winter – eine Tendenz, kein Beweis.`;
  const shape = era => era === "vor"
    ? `<circle cx="11" cy="5" r="4.5" fill="var(--era1)"/>`
    : `<rect x="6.5" y="0.5" width="9" height="9" rx="1.5" fill="var(--era2)"/>`;
  document.getElementById("legendClim").innerHTML =
    lg(shape("vor"), "Winter bis 2021/22 (mit russischem Pipelinegas)") +
    lg(shape("nach"), "Winter ab 2022/23 (Norwegen, LNG)") +
    lg(`<line x1="1" y1="5" x2="21" y2="5" stroke="var(--text-muted)" stroke-width="1.5" stroke-dasharray="4 3"/>`, "Trend je Zeitraum");
  document.getElementById("climTable").innerHTML =
    `<tr><th>Winter</th><th>Ø Temp. Okt–Mär</th><th>zur Norm</th><th>Einspeich.</th><th>Ausspeich.</th><th>Saldo</th><th>Start</th></tr>` +
    (C.current ? (w => `<tr class="prov"><td>${w.label}*</td><td>${de(w.temp, 1, false, " °C")}*</td>` +
      `<td>${de(w.dev, 1, true, " °C")}*</td><td>${de(w.injTwh, 0, false, " TWh")}</td><td>${de(w.wdTwh, 0, false, " TWh")}</td>` +
      `<td>${de(w.netTwh, 0, true, " TWh")}</td><td>${de(w.startTwh, 0, false, " TWh")}</td></tr>`)(C.current) : "") +
    [...C.winters].reverse().map(w => `<tr><td>${w.label}</td><td>${de(w.temp, 1, false, " °C")}</td>` +
      `<td>${de(w.dev, 1, true, " °C")}</td><td>${de(w.injTwh, 0, false, " TWh")}</td><td>${de(w.wdTwh, 0, false, " TWh")}</td>` +
      `<td>${de(w.netTwh, 0, true, " TWh")}</td><td>${de(w.startTwh, 0, false, " TWh")}</td></tr>`).join("");
}

if (C && C.current) {
  const w = C.current, pv = document.getElementById("climProv");
  pv.hidden = false;
  const src = [w.tempMonths && `${w.tempMonths} amtliche Monatsmittel`,
    w.dailyFrom && `${dDate(w.dailyFrom)}–${dDate(w.dailyBis)} Tageswerte`].filter(Boolean).join(", ");
  pv.textContent = `* Winter ${w.label} vorläufig: Temperatur ${src} (DWD), ` +
    `Abweichung zur Norm desselben Zeitraums; Ein- und Ausspeicherung bis Gastag ${dDate(w.gasBis)}. ` +
    `Noch nicht im Diagramm, weil ein halber Winter nicht mit ganzen vergleichbar ist.`;
}

function drawClim() {
  if (!C) return;
  const el = document.getElementById("clim");
  el.innerHTML = "";
  const W = el.clientWidth, narrow = W < 600, H = narrow ? 320 : 380;
  const m = {top: 16, right: 24, bottom: 44, left: 52};
  const svg = d3.select(el).append("svg").attr("width", W).attr("height", H).attr("role", "img")
    .attr("aria-label", "Streudiagramm: Wintertemperatur gegen Ausspeicherung, vor und nach 2022");
  const xe = d3.extent(C.winters, w => w.temp), ye = d3.extent(C.winters, w => w.wdTwh);
  const x = d3.scaleLinear().domain([xe[0] - 0.4, xe[1] + 0.4]).nice().range([m.left, W - m.right]);
  const y = d3.scaleLinear().domain([Math.max(0, ye[0] - 30), ye[1] + 20]).nice().range([H - m.bottom, m.top]);
  const g = svg.append("g").attr("class", "axis");
  y.ticks(5).forEach(v => {
    g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v)).attr("stroke", css("--grid"));
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text(v);
  });
  x.ticks(narrow ? 5 : 8).forEach(v => {
    g.append("line").attr("x1", x(v)).attr("x2", x(v)).attr("y1", H - m.bottom).attr("y2", H - m.bottom + 5).attr("stroke", css("--axis"));
    g.append("text").attr("x", x(v)).attr("y", H - m.bottom + 19).attr("text-anchor", "middle").text(de(v, 1));
  });
  g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", H - m.bottom).attr("y2", H - m.bottom).attr("stroke", css("--axis"));
  g.append("text").attr("x", W - m.right).attr("y", H - 6).attr("text-anchor", "end").text("Ø Temperatur Oktober–März (°C) → wärmer");
  g.append("text").attr("transform", `translate(14,${(m.top + H - m.bottom) / 2}) rotate(-90)`).attr("text-anchor", "middle")
    .text("Ausspeicherung (TWh)");
  // Normalwert
  if (C.norm >= x.domain()[0] && C.norm <= x.domain()[1]) {
    svg.append("line").attr("x1", x(C.norm)).attr("x2", x(C.norm)).attr("y1", m.top).attr("y2", H - m.bottom)
      .attr("stroke", css("--text-muted")).attr("stroke-dasharray", "2 3");
    svg.append("text").attr("x", x(C.norm) + 4).attr("y", m.top + 10).attr("font-size", 11).attr("fill", css("--text-secondary"))
      .text("Normalwert");
  }
  // Trendlinien
  [["vor", "--era1"], ["nach", "--era2"]].forEach(([era, col]) => {
    const pts = C.winters.filter(w => w.era === era), f = fitLine(pts);
    if (!f) return;
    const [x0, x1] = d3.extent(pts, w => w.temp);
    svg.append("line").attr("x1", x(x0 - .15)).attr("x2", x(x1 + .15))
      .attr("y1", y(f.a + f.b * (x0 - .15))).attr("y2", y(f.a + f.b * (x1 + .15)))
      .attr("stroke", css(col)).attr("stroke-width", 1.8).attr("stroke-dasharray", "5 4").attr("opacity", .8);
  });
  // Punkte + Beschriftung
  const tip = d3.select(el).append("div").attr("class", "tip");
  // Beschriftungen ohne Überlappung: rechts, links, oben oder unten neben dem Punkt
  const boxes = C.winters.map(w => ({x0: x(w.temp) - 8, x1: x(w.temp) + 8, y0: y(w.wdTwh) - 8, y1: y(w.wdTwh) + 8}));
  const hit = (a, b) => a.x0 < b.x1 && a.x1 > b.x0 && a.y0 < b.y1 && a.y1 > b.y0;
  const place = {};
  [...C.winters].sort((a, b) => a.temp - b.temp).forEach(w => {
    const cx = x(w.temp), cy = y(w.wdTwh), tw = w.label.length * 6.8, th = 14;
    const cand = [
      {x: cx + 11, y: cy + 4, a: "start", b: {x0: cx + 10, x1: cx + 11 + tw, y0: cy - 7, y1: cy + 7}},
      {x: cx - 11, y: cy + 4, a: "end", b: {x0: cx - 11 - tw, x1: cx - 10, y0: cy - 7, y1: cy + 7}},
      {x: cx, y: cy - 13, a: "middle", b: {x0: cx - tw / 2, x1: cx + tw / 2, y0: cy - 13 - th + 3, y1: cy - 10}},
      {x: cx, y: cy + 23, a: "middle", b: {x0: cx - tw / 2, x1: cx + tw / 2, y0: cy + 11, y1: cy + 24}},
    ].filter(c => c.b.x0 >= m.left - 4 && c.b.x1 <= W);
    if (!cand.length) cand.push({x: cx + 11, y: cy + 4, a: "start", b: {x0: cx, x1: cx, y0: cy, y1: cy}});
    const ok = cand.find(c => !boxes.some(bx => hit(c.b, bx))) || cand[0];
    boxes.push(ok.b);
    place[w.label] = ok;
  });
  C.winters.forEach(w => {
    const cx = x(w.temp), cy = y(w.wdTwh), col = css(w.era === "vor" ? "--era1" : "--era2");
    const mark = w.era === "vor"
      ? svg.append("circle").attr("cx", cx).attr("cy", cy).attr("r", 6.5)
      : svg.append("rect").attr("x", cx - 6).attr("y", cy - 6).attr("width", 12).attr("height", 12).attr("rx", 2);
    mark.attr("fill", col).attr("stroke", css("--card")).attr("stroke-width", 2);
    const pl = place[w.label];
    svg.append("text").attr("x", pl.x).attr("y", pl.y).attr("text-anchor", pl.a).attr("font-size", 12).attr("fill", css("--text-secondary"))
      .attr("paint-order", "stroke").attr("stroke", css("--card")).attr("stroke-width", 3).text(w.label);
    svg.append("circle").attr("cx", cx).attr("cy", cy).attr("r", 16).attr("fill", "transparent")
      .on("pointerenter", () => {
        tip.style("display", "block").html(`<b>Winter ${w.label}</b>` +
          `<div>Ø ${de(w.temp, 1, false, " °C")} <span class="muted">(${de(w.dev, 1, true, " °C")} zur Norm)</span></div>` +
          `<div>Ausspeicherung: <b>${de(w.wdTwh, 0, false, " TWh")}</b></div>` +
          `<div class="muted">Einspeicherung ${de(w.injTwh, 0, false, " TWh")} · Saldo ${de(w.netTwh, 0, true, " TWh")}</div>` +
          `<div class="muted">Start 1.10.: ${de(w.startTwh, 0, false, " TWh")}</div>`);
        const tw = tip.node().offsetWidth;
        tip.style("left", (cx + 18 + tw > W ? cx - tw - 18 : cx + 18) + "px").style("top", Math.max(0, cy - 40) + "px");
      })
      .on("pointerleave", () => tip.style("display", "none"));
  });
}

/* ---------- Temperatur und Ausspeicherung pro Tag ---------- */
const D = R.climateDaily;
const dayExp = t => D.model && t != null ? D.model.base + D.model.slope * Math.max(0, D.model.limit - t) : null;
if (D) {
  const M = D.model;
  document.getElementById("dayCard").hidden = false;
  document.getElementById("dayTitle").textContent = `Temperatur und Ausspeicherung pro Tag, Winter ${D.label}`;
  const usual = M && M.excessTwh >= M.spreadMin && M.excessTwh <= M.spreadMax;
  document.getElementById("dayLead").innerHTML =
    `Bis ${dDate(D.bis)} im Schnitt <b>${de(D.avgTemp, 1, false, " °C")}</b> (${de(D.avgDev, 1, true, " °C")} zur Norm). ` +
    (M ? `Ausgespeichert wurden <b>${de(M.actualTwh, 0, false, " TWh")}</b>, nach dem Wetter wären etwa <b>${de(M.expectedTwh, 0, false, " TWh")}</b> zu erwarten. ` +
      (usual ? `Der Unterschied (${de(M.excessTwh, 1, true, " TWh")}) liegt im üblichen Rahmen.`
             : `Der Unterschied (${de(M.excessTwh, 1, true, " TWh")}) ist größer als in jedem Vergleichswinter.`) : "");
  document.getElementById("dayNote").textContent =
    `Tagesmittel für Deutschland (DWD, HYRAS-Raster, vorläufig) und Ausspeicherung je Gastag (AGSI+, ohne gleichzeitige Einspeicherung). ` +
    (M ? `„Nach dem Wetter“: aus den Wintern ${M.from} bis ${M.to}, jeweils derselbe Zeitraum ab 1. Oktober: unter ${de(M.limit, 1, false, " °C")} je Grad kälter etwa ${de(M.slope, 0, false, " GWh")} pro Tag mehr. ` +
      `Diese Winter wichen selbst um ${de(M.spreadMin, 0, true)} bis ${de(M.spreadMax, 0, true, " TWh")} von so einer Erwartung ab. ` +
      `Preise, Wind und Importe sind nicht berücksichtigt.` : "");
  const line = (c, extra = "") => `<line x1="1" y1="5" x2="21" y2="5" stroke="var(${c})" stroke-width="2" ${extra}/>`;
  document.getElementById("legendDay").innerHTML =
    lg(line("--cur"), `Temperatur ${D.label}`) +
    (D.bandFrom ? lg(`<rect x="1" y="0" width="20" height="10" fill="var(--band)"/>`, `Spanne seit ${D.bandFrom}`) : "") +
    lg(line("--text-muted", `stroke-dasharray="3 3"`), "Norm 1991–2020") +
    lg(`<rect x="7" y="0" width="8" height="10" rx="1.5" fill="var(--cur)" opacity=".55"/>`, "Ausspeicherung") +
    (M ? lg(line("--gap"), "nach dem Wetter erwartet") : "");
  document.getElementById("dayScatBox").hidden = !M;
  if (M) document.getElementById("legendDayScat").innerHTML =
    lg(`<circle cx="11" cy="5" r="4.5" fill="var(--cur)"/>`, `Tage ${D.label}`) +
    lg(`<circle cx="11" cy="5" r="3" fill="var(--text-muted)" opacity=".5"/>`, `Tage ${M.from}–${M.to}, gleicher Zeitraum`) +
    lg(line("--gap"), "Zusammenhang dieser Winter");
}
const placeTip = (tip, px, py, W) => {
  const tw = tip.node().offsetWidth;
  tip.style("left", Math.max(0, px + 14 + tw > W ? px - tw - 14 : px + 14) + "px").style("top", Math.max(0, py) + "px");
};

function drawDay() {
  if (!D) return;
  const el = document.getElementById("day");
  el.innerHTML = "";
  const W = el.clientWidth;
  if (W < 120) return;
  const narrow = W < 600, m = {top: 22, right: 12, bottom: 26, left: 48}, h1 = narrow ? 150 : 180, h2 = narrow ? 150 : 180, gap = 38;
  const H = m.top + h1 + gap + h2 + m.bottom, top2 = m.top + h1 + gap;
  const t0 = new Date(D.start + "T00:00:00"), day = i => d3.timeDay.offset(t0, i);
  const x = d3.scaleTime().domain([t0, day(D.days)]).range([m.left, W - m.right]);
  const bw = (W - m.left - m.right) / D.days, mid = i => x(day(i)) + bw / 2;
  const tv = [...D.temp, ...D.norm, ...D.band.flatMap(b => b || [])].filter(v => v != null);
  const yT = d3.scaleLinear().domain(d3.extent(tv)).nice().range([m.top + h1, m.top]);
  const exp = D.temp.map(dayExp);
  const yW = d3.scaleLinear().domain([0, d3.max([...D.wd, ...exp].filter(v => v != null))]).nice().range([top2 + h2, top2]);
  const svg = d3.select(el).append("svg").attr("width", W).attr("height", H).attr("role", "img")
    .attr("aria-label", `Tagestemperatur und tägliche Ausspeicherung im Winter ${D.label}`);
  const g = svg.append("g").attr("class", "axis");
  const grid = (y, ticks, txt, ty) => {
    y.ticks(ticks).forEach(v => {
      g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v))
        .attr("stroke", css(v === 0 ? "--axis" : "--grid"));
      g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text(de(v, 0));
    });
    g.append("text").attr("x", m.left).attr("y", ty).text(txt);
  };
  grid(yT, 5, "Tagesmittel (°C)", m.top - 9);
  grid(yW, 4, "Ausspeicherung (GWh pro Tag)", top2 - 9);
  d3.timeMonth.range(t0, day(D.days)).forEach(d =>
    g.append("text").attr("x", x(d)).attr("y", H - 8).text(MONTHS[d.getMonth()] + (d.getMonth() ? "" : ` '${String(d.getFullYear()).slice(2)}`)));
  svg.append("path").datum(D.band).attr("fill", css("--band"))
    .attr("d", d3.area().defined(b => b).x((b, i) => mid(i)).y0(b => yT(b[0])).y1(b => yT(b[1])));
  const ln = (data, y, col, w, dash) => svg.append("path").datum(data).attr("fill", "none").attr("stroke", css(col))
    .attr("stroke-width", w).attr("stroke-dasharray", dash).attr("stroke-linejoin", "round")
    .attr("d", d3.line().defined(v => v != null).x((v, i) => mid(i)).y(y));
  ln(D.norm, yT, "--text-muted", 1.5, "3 3");
  ln(D.temp, yT, "--cur", 2, null);
  svg.append("g").selectAll("rect").data(D.wd).join("rect").attr("x", (v, i) => x(day(i)) + Math.min(1, bw * .15))
    .attr("width", Math.max(1, bw - Math.min(2, bw * .3))).attr("y", v => yW(v || 0)).attr("height", v => yW(0) - yW(v || 0))
    .attr("fill", css("--cur")).attr("opacity", .55);
  if (D.model) ln(exp, yW, "--gap", 2, null);
  const rule = svg.append("line").attr("y1", m.top).attr("y2", top2 + h2).attr("stroke", css("--axis")).style("display", "none");
  const tip = d3.select(el).append("div").attr("class", "tip");
  svg.append("rect").attr("x", m.left).attr("y", m.top).attr("width", W - m.left - m.right).attr("height", top2 + h2 - m.top)
    .attr("fill", "transparent").style("touch-action", "pan-y")
    .on("pointermove", ev => {
      const i = Math.max(0, Math.min(D.temp.length - 1, Math.floor((d3.pointer(ev)[0] - m.left) / bw)));
      rule.style("display", null).attr("x1", mid(i)).attr("x2", mid(i));
      tip.style("display", "block").html(`<b>${day(i).toLocaleDateString("de-DE")}</b>` +
        `<div>Temperatur: <b>${de(D.temp[i], 1, false, " °C")}</b> <span class="muted">(Norm ${de(D.norm[i], 1, false, " °C")})</span></div>` +
        `<div>Ausspeicherung: <b>${de(D.wd[i], 0, false, " GWh")}</b></div>` +
        (exp[i] != null ? `<div class="muted">nach dem Wetter erwartet: ${de(exp[i], 0, false, " GWh")}</div>` : ""));
      placeTip(tip, mid(i), m.top, W);
    })
    .on("pointerleave", () => { rule.style("display", "none"); tip.style("display", "none"); });
}

function drawDayScat() {
  if (!D || !D.model) return;
  const el = document.getElementById("dayScat");
  el.innerHTML = "";
  const W = el.clientWidth;
  if (W < 120) return;
  const narrow = W < 600, H = narrow ? 300 : 340, m = {top: 24, right: 16, bottom: 44, left: 52};
  const t0 = new Date(D.start + "T00:00:00");
  const past = D.past.flatMap(p => p.pts.map(([t, w]) => ({t, w})));
  const cur = D.temp.map((t, i) => ({t, w: D.wd[i], d: d3.timeDay.offset(t0, i)})).filter(p => p.t != null && p.w != null);
  const all = [...past, ...cur];
  const x = d3.scaleLinear().domain(d3.extent(all, p => p.t)).nice().range([m.left, W - m.right]);
  const y = d3.scaleLinear().domain([0, d3.max(all, p => p.w)]).nice().range([H - m.bottom, m.top]);
  const svg = d3.select(el).append("svg").attr("width", W).attr("height", H).attr("role", "img")
    .attr("aria-label", "Streudiagramm: Tagestemperatur gegen tägliche Ausspeicherung");
  const g = svg.append("g").attr("class", "axis");
  y.ticks(5).forEach(v => {
    g.append("line").attr("x1", m.left).attr("x2", W - m.right).attr("y1", y(v)).attr("y2", y(v)).attr("stroke", css(v ? "--grid" : "--axis"));
    g.append("text").attr("x", m.left - 8).attr("y", y(v) + 4).attr("text-anchor", "end").text(de(v, 0));
  });
  x.ticks(narrow ? 5 : 8).forEach(v =>
    g.append("text").attr("x", x(v)).attr("y", H - m.bottom + 19).attr("text-anchor", "middle").text(de(v, 0)));
  g.append("text").attr("x", m.left).attr("y", 12).text("Ausspeicherung (GWh pro Tag)");
  g.append("text").attr("x", W - m.right).attr("y", H - 6).attr("text-anchor", "end").text("Tagesmittel (°C) → wärmer");
  svg.append("g").selectAll("circle").data(past).join("circle").attr("cx", p => x(p.t)).attr("cy", p => y(p.w)).attr("r", 2.5)
    .attr("fill", css("--text-muted")).attr("opacity", .4);
  svg.append("path").datum(d3.range(...x.domain(), .25).concat(x.domain()[1])).attr("fill", "none").attr("stroke", css("--gap")).attr("stroke-width", 2)
    .attr("d", d3.line().x(t => x(t)).y(t => y(dayExp(t))));
  const tip = d3.select(el).append("div").attr("class", "tip");
  svg.append("g").selectAll("circle").data(cur).join("circle").attr("cx", p => x(p.t)).attr("cy", p => y(p.w)).attr("r", 4.5)
    .attr("fill", css("--cur")).attr("stroke", css("--card")).attr("stroke-width", 1.5)
    .on("pointerenter", (ev, p) => {
      tip.style("display", "block").html(`<b>${p.d.toLocaleDateString("de-DE")}</b><div>${de(p.t, 1, false, " °C")} · <b>${de(p.w, 0, false, " GWh")}</b></div>` +
        `<div class="muted">erwartet: ${de(dayExp(p.t), 0, false, " GWh")}</div>`);
      placeTip(tip, x(p.t), y(p.w) - 40, W);
    })
    .on("pointerleave", () => tip.style("display", "none"));
}

function drawAll() { drawMain(); drawScen(); drawClim(); drawDay(); drawDayScat(); drawGap(); }
drawAll();
let rt; addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(drawAll, 120); });
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", drawAll);

/* ---------- Tabellen ---------- */
if (R.history.length < 2) document.getElementById("hist").closest(".card").style.display = "none";
document.getElementById("histTitle").textContent = `Stand am ${dDate(k.date).slice(0, 6)}`;
document.getElementById("hist").innerHTML =
  `<tr><th>Speicherjahr</th><th>Füllstand</th>${hasTwh ? "<th>TWh</th>" : ""}<th>Δ zu ${YL}</th></tr>` +
  R.history.map(h => { const d = h.year === Y ? null : k.full - h.full;
    return `<tr class="${h.year === Y ? "current" : ""}"><td>${syl(h.year)}</td><td>${de(h.full, 1, false, " %")}</td>
      ${hasTwh ? `<td>${de(h.twh, 1)}</td>` : ""}<td class="${d == null ? "" : cls(d)}">${d == null ? "" : de(d, 1, true, " Pp")}</td></tr>`; }).join("");

const T = R.days, PAGE = 14, nDays = T.full.length;
const hasTemp = !!T.temp && T.temp.some(v => v != null);
document.getElementById("daysTemp").hidden = !hasTemp;
const dayIso = i => d3.timeFormat("%Y-%m-%d")(d3.timeDay.offset(new Date(T.start + "T00:00:00"), i));
let daysEnd = nDays - 1;  // Index des obersten (neuesten) angezeigten Gastags
function showDays(end) {
  daysEnd = Math.min(nDays - 1, Math.max(Math.min(PAGE, nDays) - 1, end));
  const el = id => document.getElementById(id), last = daysEnd === nDays - 1;
  el("daysTitle").textContent = last ? "Letzte 14 Tage" : `14 Tage bis ${dDate(dayIso(daysEnd))}`;
  el("days").innerHTML =
    `<tr><th>Gastag</th><th>Füllstand</th>${hasTwh ? "<th>TWh</th>" : ""}<th>Δ Tag</th>${hasTemp ? "<th>Ø Temp.</th>" : ""}</tr>` +
    d3.range(daysEnd, Math.max(-1, daysEnd - PAGE), -1).map(i => {
      const v = T.full[i], p = T.full[i - 1], ch = v != null && p != null ? v - p : null;
      return `<tr><td>${dDate(dayIso(i))}</td><td>${de(v, 2, false, " %")}</td>${hasTwh ? `<td>${de(T.twh && T.twh[i], 1)}</td>` : ""}
        <td class="${cls(ch)}">${ch == null ? "" : de(ch, 2, true, " Pp")}</td>${hasTemp ? `<td>${de(T.temp[i], 1, false, " °C")}</td>` : ""}</tr>`;
    }).join("");
  el("daysDate").value = dayIso(daysEnd);
  el("daysOld").disabled = daysEnd < PAGE;
  el("daysNew").disabled = el("daysLast").disabled = last;
}
document.getElementById("daysDate").min = dayIso(0);
document.getElementById("daysDate").max = dayIso(nDays - 1);
document.getElementById("daysOld").addEventListener("click", () => showDays(daysEnd - PAGE));
document.getElementById("daysNew").addEventListener("click", () => showDays(daysEnd + PAGE));
document.getElementById("daysLast").addEventListener("click", () => showDays(nDays - 1));
document.getElementById("daysDate").addEventListener("change", ev => {
  if (ev.target.value) showDays(d3.timeDay.count(new Date(T.start + "T00:00:00"), new Date(ev.target.value + "T00:00:00")));
});
showDays(nDays - 1);

document.getElementById("footer").innerHTML =
  `Erzeugt ${new Date(R.generated).toLocaleString("de-DE")} · Daten: ` +
  (isFree ? `<a href="https://www.bundesnetzagentur.de/DE/Gasversorgung/aktuelle_gasversorgung/_svg/Gasspeicher_Fuellstand/Speicherfuellstand.html">Bundesnetzagentur</a> (Füllstand ${YL} und ${PL}), ` +
            `<a href="https://www.ndr.de/nachrichten/info/Gasspeicher-in-Deutschland-So-steht-es-um-die-Fuellstaende,gasspeicher120.html">NDR</a> (Durchschnitt ${yrs}); Basis jeweils <a href="https://agsi.gie.eu">AGSI+ / GIE</a>. `
          : `<a href="https://agsi.gie.eu">AGSI+ / GIE</a>. `) +
  `Speicherjahr = Oktober bis September (2026/27 = 1.10.2026–30.9.2027). Vergleich jeweils am gleichen Kalendertag; 29.02. wird wie 28.02. behandelt. Pp = Prozentpunkte.<br>` +
  (isFree
    ? `Aktualität: Alle Quellen beruhen auf AGSI+, das den Füllstand eines Gastags am Folgeabend veröffentlicht (19:30/23:00 Uhr). ` +
      `NDR übernimmt ihn gegen 04:30 Uhr, die Bundesnetzagentur werktags gegen 9 Uhr – neue Werte erscheinen hier also rund zwei Tage später. `
    : `Aktualität: AGSI+ veröffentlicht den Füllstand eines Gastags am Folgeabend (19:30, Nachlieferungen 23:00 Uhr). ` +
      `Durchschnitt ${yrs} selbst berechnet; er stimmt mit dem des NDR auf ±0,05 Pp überein. ` +
      (R.climate ? `Temperaturen: <a href="https://opendata.dwd.de/climate_environment/CDC/regional_averages_DE/monthly/air_temperature_mean/">Deutscher Wetterdienst</a> (Monatsmittel bis ${R.climate.dwdBis}` +
        (D ? `, <a href="https://opendata.dwd.de/climate_environment/CDC/grids_germany/daily/hyras_de/air_temperature_mean/">Tageswerte</a> bis ${dDate(D.bis)}` : "") + `). ` : "")) +
  `<a href="https://github.com/therealegghat/gasspeicher/blob/main/DATENQUELLEN.md">Datenquellen im Vergleich</a>`;
</script>
</body>
</html>
"""


def write_html(r: dict, demo: bool) -> None:
    data = {**r, "demo": demo, "generated": dt.datetime.now().isoformat(timespec="seconds")}
    HTML_FILE.write_text(HTML_TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False)), encoding="utf-8")
    print(f"Bericht geschrieben: {HTML_FILE}")


# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description="Gasspeicher-Füllstände Deutschland (AGSI+) crawlen und visualisieren")
    ap.add_argument("--ref", default="2017-2021",
                    help="Vergleichszeitraum für den Durchschnitt (AGSI): z. B. 2017-2021 (Standard, wie NDR) "
                         "oder 'gleitend' für die letzten --years Jahre")
    ap.add_argument("--years", type=int, default=5, help="Anzahl Vorjahre bei --ref gleitend (Standard: 5)")
    ap.add_argument("--since", type=dt.date.fromisoformat, default=DEFAULT_SINCE,
                    help=f"Startdatum für den ersten Download (Standard: {DEFAULT_SINCE})")
    ap.add_argument("--no-fetch", action="store_true", help="nichts herunterladen, nur vorhandene CSV auswerten")
    ap.add_argument("--source", choices=["auto", "agsi", "frei"], default="auto",
                    help="Datenquelle: agsi (API-Key nötig, Historie ab 2015, TWh), "
                         "frei (ohne Key: Bundesnetzagentur für das Vorjahr + NDR für Ø 2017–2021), "
                         "auto = agsi wenn ein Key vorhanden ist, sonst frei (Standard)")
    ap.add_argument("--demo", action="store_true", help="synthetische Testdaten statt API verwenden")
    ap.add_argument("--open", action="store_true", help="Bericht danach im Browser öffnen")
    args = ap.parse_args()

    source = "demo" if args.demo else args.source
    auto = source == "auto"
    key = load_api_key() if source in ("auto", "agsi") and not args.no_fetch else None
    if source == "auto":
        if key or args.no_fetch:
            source = "agsi"
        else:
            source = "frei"
            print("Kein AGSI-API-Key gefunden – nutze Bundesnetzagentur + NDR (ohne Key).\n"
                  "Für längere Historie und TWh: Key von https://agsi.gie.eu/account in .env als AGSI_API_KEY=… eintragen.\n")

    result = None
    if source == "agsi" and auto and key:
        # automatischer Modus: fällt AGSI aus, auf die freien Quellen ausweichen statt abzubrechen
        try:
            rows = update_data(key, args.since)
        except Exception as e:  # noqa: BLE001 – jede Störung soll den Rückfall auslösen
            print(f"\nAGSI+ nicht erreichbar ({e}) – weiche auf Bundesnetzagentur + NDR aus.\n")
            source = "frei"
    if source == "frei":
        result = analyse_free(*fetch_ndr(not args.no_fetch), fetch_bnetza(not args.no_fetch))
    else:
        if source == "demo":
            rows = demo_data(args.since)
        elif args.no_fetch:
            rows = load_csv()
        else:
            if not key:
                sys.exit("Kein API-Key gefunden. Kostenlos registrieren auf https://agsi.gie.eu/account und dann\n"
                         "  AGSI_API_KEY=dein_key  in die Datei .env neben diesem Skript schreiben.")
            if not (auto and key):
                rows = update_data(key, args.since)
        fixed = None
        if args.ref != "gleitend":
            try:
                a, b = (int(x) for x in args.ref.split("-"))
            except ValueError:
                raise SystemExit("--ref erwartet z. B. 2017-2021 oder 'gleitend'.")
            fixed = (min(a, b), max(a, b))
        result = analyse(rows, args.years, fixed)
        if source == "agsi":
            valid = {k: v for k, v in rows.items() if v["full"] is not None}
            temps = fetch_dwd(fetch=not args.no_fetch)
            daily = fetch_dwd_daily(fetch=not args.no_fetch)
            result["climate"] = climate_winters(valid, temps, daily)
            result["climateDaily"] = climate_daily(valid, daily, temps)
            result["days"] = day_table({k: v["full"] for k, v in valid.items()},
                                       {k: v["gasInStorage"] for k, v in valid.items()}, daily)

    result["source"] = source
    for key in ("dPrevPp", "dPrevTwh", "dPrevRel", "dAvgPp", "dAvgTwh", "dAvgRel"):
        if result["kpi"].get(key) is not None:
            v = result["kpi"][key]  # kaufmännisch runden wie im Browser (Terminal = Bericht)
            result["kpi"][key] = math.copysign(math.floor(abs(v) * 10 + 0.5 + 1e-6) / 10, v)
    print_summary(result)
    write_html(result, source == "demo")
    if args.open:
        webbrowser.open(HTML_FILE.as_uri())


if __name__ == "__main__":
    main()
