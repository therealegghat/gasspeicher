# Gasspeicher Deutschland

Crawler und Bericht zu den Füllständen der deutschen Gasspeicher – mit Abstand zum Vorjahr und zum Durchschnitt 2017–2021.

- Ohne Key: Vorjahr von der Bundesnetzagentur, Durchschnitt aus der NDR-Grafik (beide auf Basis AGSI+/GIE).
- Mit AGSI-Key (`AGSI_API_KEY` in `.env` bzw. als Repository-Secret): Daten direkt von AGSI+ ab 2015.

Wann welche Quelle aktualisiert und wie gut sie übereinstimmen: [DATENQUELLEN.md](DATENQUELLEN.md).

Lokal:

```bash
python3 gasspeicher.py --open
```

Die GitHub Action `.github/workflows/pages.yml` erzeugt den Bericht täglich neu und veröffentlicht ihn auf GitHub Pages, dazu ein GIF der Szenario-Grafik (`szenario.gif`, auf der Seite verlinkt).

GIF lokal erzeugen (braucht Chrome und ffmpeg, nutzt den zuletzt erzeugten Bericht):

```bash
python3 szenario_gif.py
```
