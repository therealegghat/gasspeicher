#!/usr/bin/env python3
"""Erzeugt aus dem fertigen Bericht ein GIF der animierten Szenario-Grafik.

Je Stichtag vom 1. Oktober bis heute ein Bild: Headless-Chrome öffnet den Bericht,
stellt den Regler auf den Tag und macht einen Screenshot; ffmpeg setzt die Bilder
zu einem GIF in Endlosschleife zusammen. Alle Bilder werden jedes Mal neu erzeugt,
weil sich auch frühere Tage ändern können (Nachmeldungen bei AGSI+, Stand im Kopf).

    python3 szenario_gif.py                  # gasspeicher_bericht.html -> gasspeicher_szenario.gif
    python3 szenario_gif.py --out x.gif

Braucht Google Chrome/Chromium (oder Umgebungsvariable CHROME) und ffmpeg.
Ohne Szenario (Juni bis September) entsteht kein GIF.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WIDTH = 800
FRAME_S, FIRST_S, LAST_S = 0.1, 1.0, 3.5  # Anzeigedauer je Bild, erstes Bild, Endstand

# Nur Kopf und Szenario-Karte zeigen; Abspielknopf, Erklärtext und Tabelle ausblenden.
CSS = """<style>
.kpis, #footer, .card:not(#scenCard), #scenCard .note, #scenCard .lead, #scenCard .scroll, #scenTable, #scenPlay
  { display: none !important; }
#scenCard { margin-bottom: 0 !important; }
</style></head>"""

# #ti=N stellt den Regler auf Tag N; die Unterkante der Karte landet in data-h (für den Zuschnitt).
JS = """
(function () {
  const m = location.hash.match(/ti=(\\d+)/); if (!m) return;
  const sl = document.getElementById("scenSlider");
  sl.value = m[1]; sl.dispatchEvent(new Event("input"));
  document.body.dataset.h = Math.ceil(document.getElementById("scenCard").getBoundingClientRect().bottom + 12);
})();
</script>"""


def find_chrome() -> str:
    cands = [os.environ.get("CHROME"), "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
             "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    for c in cands:
        if c and (shutil.which(c) or Path(c).exists()):
            return shutil.which(c) or c
    sys.exit("Chrome/Chromium nicht gefunden (Umgebungsvariable CHROME setzen).")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--html", type=Path, default=Path("gasspeicher_bericht.html"))
    ap.add_argument("--out", type=Path, default=Path("gasspeicher_szenario.gif"))
    args = ap.parse_args()

    html = args.html.read_text(encoding="utf-8")
    m = re.search(r'"todayIdx":\s*(\d+)', html)
    if not m:
        print("Kein Szenario im Bericht (Juni bis September) – kein GIF erzeugt.")
        return
    today = int(m.group(1))
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg nicht gefunden.")
    chrome = find_chrome()

    page = html.replace("</head>", CSS, 1)
    i = page.rfind("</script>")
    page = page[:i] + JS + page[i + len("</script>"):]

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "cap.html").write_text(page, encoding="utf-8")
        url = (tmp / "cap.html").as_uri()
        base = [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                "--blink-settings=preferredColorScheme=1",  # helles Design
                "--virtual-time-budget=5000", f"--window-size={WIDTH},1000"]
        if sys.platform.startswith("linux"):
            base.append("--no-sandbox")

        # Höhe der Karte ermitteln (am Endstand, die Höhe ist für alle Tage gleich)
        dom = subprocess.run(base + ["--dump-dom", f"{url}#ti={today}"], capture_output=True, text=True, timeout=120).stdout
        h = re.search(r'data-h="(\d+)"', dom)
        height = int(h.group(1)) if h else 640
        height += height % 2

        def shot(n: int) -> None:
            subprocess.run(base + [f"--screenshot={tmp / f'{n:03d}.png'}", f"{url}#ti={n}"],
                           capture_output=True, timeout=120, check=True)

        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(shot, range(today + 1)))

        lines = []
        for n in range(today + 1):
            d = FIRST_S if n == 0 else LAST_S if n == today else FRAME_S
            lines += [f"file '{n:03d}.png'", f"duration {d}"]
        lines.append(f"file '{today:03d}.png'")  # concat übernimmt die letzte Dauer nur mit Wiederholung
        (tmp / "list.txt").write_text("\n".join(lines) + "\n")

        vf = (f"crop={WIDTH}:{height}:0:0,split[a][b];[a]palettegen=stats_mode=diff:max_colors=128[p];"
              "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
                        "-vf", vf, "-fps_mode", "vfr", "-loop", "0", str(args.out.resolve())], check=True)

    print(f"GIF geschrieben: {args.out} ({today + 1} Tage, {args.out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
