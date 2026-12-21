# Datenquellen im Vergleich

Stand der Prüfung: 01.12.2026. Alle drei Quellen beruhen letztlich auf **AGSI+** (Gas Infrastructure Europe). Die Speicherbetreiber melden dort täglich, Bundesnetzagentur und NDR bereiten diese Meldungen nur auf.

## Überblick

| | AGSI+ | NDR (Datawrapper-Grafik) | Bundesnetzagentur |
|---|---|---|---|
| **Herkunft** | Meldungen der Speicherbetreiber (Pflicht unter REMIT seit 7.4.2016) | AGSI+ | AGSI+ (laut eigener Angabe) |
| **Gastag D verfügbar** | D+1 um 19:30 Uhr, zweiter Lauf 23:00 Uhr | D+2 gegen 04:36 Uhr | D+2 gegen 09:00 Uhr |
| **Wochenende** | ja | ja | nein, nur werktags, wird montags nachgeholt |
| **Inhalt** | Füllstand %, Gas im Speicher (TWh), Kapazität, Ein-/Ausspeisung; je Land, Betreiber und Speicher | Füllstand % des laufenden Jahres, Durchschnitt 2017–2021 (roh und geglättet) | Füllstand % des laufenden und des vorigen Speicherjahres (April–März) |
| **Genauigkeit** | 2 Nachkommastellen | 1 Nachkommastelle | 2 Nachkommastellen |
| **Zeitraum** | ab 2011, vollständig ab April 2016 | nur laufendes Jahr | nur 2 Speicherjahre |
| **Bezugsgröße** | Arbeitsgasvolumen (maximale technische, langfristig vermarktbare Kapazität) | wie AGSI+ | Arbeitsgas, ohne Kissengas |
| **Rückwirkende Korrekturen** | möglich (Nachmeldungen) | übernimmt den Stand zum Abrufzeitpunkt | „können sich durch Nachmeldungen rückwirkend ändern“ |
| **Zugang** | API mit kostenlosem Key (Registrierung) | frei, aber keine offizielle Schnittstelle, nur die Daten einer Grafik | frei, CSV-Export einer Webseite |
| **Stabilität** | offizielle API | kann sich jederzeit ändern oder verschwinden | Exportformat kann sich ändern |

Ein **Gastag** läuft von 06:00 bis 06:00 Uhr (MEZ; 05:00–05:00 UTC). Der Wert „Gastag 29.11.“ ist also der Füllstand am Morgen des 30.11.

## Stimmen die Werte überein?

Abgleich Bundesnetzagentur gegen NDR, 333 gemeinsame Tage (01.01.–29.11.2026):

- 306 Tage identisch auf eine Nachkommastelle gerundet
- größte Abweichung **0,07 Pp**, an fünf Tagen im Januar und Februar, vermutlich nachträgliche Korrekturen nach dem Abruf durch eine der beiden Quellen
- inhaltlich also dieselben Daten

## Was das Skript nutzt

| Modus | aktueller Füllstand | Vorjahr | Durchschnitt |
|---|---|---|---|
| `agsi` (mit Key, **derzeit aktiv**) | AGSI+ | AGSI+ | AGSI+, selbst berechnet: fest 2017–2021 (Standard, wie NDR), mit `--ref` änderbar |
| `frei` (ohne Key, und automatischer Rückfall, wenn AGSI+ nicht erreichbar ist) | Bundesnetzagentur, für den neuesten Tag ggf. NDR | Bundesnetzagentur (ab April des Vorjahres) | NDR, 2017–2021 |

**Speicherjahr:** Der Bericht zeigt Oktober bis September (2026/27 = 1.10.2026–30.9.2027), damit ein Winter nicht am Jahreswechsel zerschnitten wird. Verglichen wird trotzdem immer derselbe Kalendertag. Der Durchschnitt 2017–2021 bleibt wie beim NDR ein Mittel über die Kalenderjahre 2017 bis 2021 je Kalendertag; die Speicherjahre 2017/18–2021/22 würden sonst Januar bis September 2022 (Gaskrise) einschließen. Die Bundesnetzagentur rechnet dagegen in Speicherjahren April–März.

Wie der NDR vergleicht das Skript standardmäßig mit dem **festen** Zeitraum 2017–2021, also der Zeit vor der Gaskrise. Mit `--ref gleitend --years 5` lässt sich stattdessen der Durchschnitt der letzten fünf Jahre nutzen.

### Abgleich AGSI+ gegen die anderen Quellen (01.12.2026)

- **Durchschnitt 2017–2021**, selbst aus AGSI+ berechnet, gegen den Rohwert des NDR: an allen 365 Tagen höchstens **0,05 Pp** Unterschied (Mittel 0,026 Pp). Der NDR rechnet also genau so und rundet nur auf eine Stelle.
- **Füllstand** AGSI+ gegen Bundesnetzagentur: 608 gemeinsame Tage, 576 davon identisch auf zwei Stellen, größte Abweichung **0,04 Pp**, vermutlich Nachmeldungen.
- Die Vergleichsjahre 2017–2021 sind in AGSI+ lückenlos vorhanden.

## Szenario „Wie weit reicht das Gas?“ (nur mit AGSI+)

Für jeden früheren Winter seit 2015/16 nimmt das Skript die Veränderung des Speicherinhalts in **TWh** vom selben Kalendertag an bis Ende Mai und überträgt sie auf den heutigen Inhalt. Es rechnet in TWh, weil sich die Speicherkapazität über die Jahre verändert hat. Prozentwerte beziehen sich auf die heutige Kapazität.

Die Grafik hat eine feste Zeitachse vom 1. Oktober bis 31. Mai. Alle Linien gehen heute durch den heutigen Füllstand. Links davon (blass) steht, wie dieselben Winter bis zu diesem Tag verlaufen waren, auf den heutigen Stand verschoben, dazu der tatsächliche Verlauf seit 1. Oktober. Von Juni bis September entfällt das Szenario. Mit ▶ oder dem Schieberegler lässt sich der Stichtag vom 1. Oktober bis heute verschieben; die Szenarien werden dabei im Browser für jeden Tag neu berechnet, Text und Tabelle bleiben auf dem heutigen Stand. Dieselbe Animation erzeugt `szenario_gif.py` bei jedem Lauf der Action als GIF (ein Bild je Tag, Endstand 3,5 s), komplett neu, weil Nachmeldungen auch frühere Tage ändern können.

Gemessen wird die **Netto-Entnahme aus den Speichern** (Ausspeicherung minus Einspeicherung), nicht der gesamte Gasverbrauch in Deutschland. Der größte Teil des Verbrauchs wird laufend über Importe gedeckt. Die Entnahme hängt außerdem vom Wetter, von Importen und Preisen und vom Füllstand selbst ab: Volle Speicher geben mehr ab. Das Szenario ist deshalb keine Prognose, sondern eine Einordnung.

## Wetterdaten: Deutscher Wetterdienst

- **Quelle:** DWD Climate Data Center, Gebietsmittel der Lufttemperatur für Deutschland, monatlich: https://opendata.dwd.de/climate_environment/CDC/regional_averages_DE/monthly/air_temperature_mean/
- **Zugang:** frei, ohne Key, zwölf Textdateien (eine je Kalendermonat), Zeitreihe ab 1881.
- **Aktualität:** monatlich, der Vormonat kommt Anfang des Folgemonats dazu.
- **Verwendung:** Ø-Temperatur Oktober–März je Winter, verglichen mit der Ausspeicherung aus AGSI+ (Abschnitt „Wetter und Ausspeicherung“ im Bericht). Normalwert: Mittel 1991–2020.
- **Laufender Winter:** Sobald Oktober und November vorliegen, erscheint er in der Tabelle als vorläufige Zeile (kursiv, mit *): amtliche Monatsmittel, soweit vorhanden, danach Tageswerte (siehe unten), nach Tagen gewichtet; Normabweichung für denselben Zeitraum, Ein- und Ausspeicherung bis zum neuesten Gastag. Im Diagramm erscheint er erst, wenn der Winter vollständig ist (ab April).
- **Einschränkung:** Ein Monatsmittel ist ein grobes Maß; kalte Einzelwochen, Wind und Gaskraftwerke bei Dunkelflaute bildet es nicht ab.

### Tageswerte (HYRAS)

- **Quelle:** DWD, HYRAS-DE-TAS v6.1, Tagesmittel der Lufttemperatur auf einem 1-km-Raster: https://opendata.dwd.de/climate_environment/CDC/grids_germany/daily/hyras_de/air_temperature_mean/
- **Berechnung:** Mittel über alle Rasterpunkte in Deutschland, gespeichert in `gasspeicher_dwd_tag.csv` (ab 1.10.2015). Je Kalenderjahr gibt es eine NetCDF-Datei (gut 60 MB); geladen wird nur, wenn Tage fehlen. Dabei werden die letzten 50 Tage neu berechnet, weil der DWD am Anfang und in der Mitte eines Monats den ganzen Vormonat durch geprüfte Werte ersetzt.
- **Aktualität:** Am 21.12.2026 war der Vortag um 8:55 Uhr enthalten. Der Lauf um 23:15 Uhr hat damit Temperatur und Gasdaten bis zum Vortag.
- **Abgleich:** In allen 134 Monaten von Oktober 2015 bis November 2026 liegt das Monatsmittel aus Tageswerten 0,01 bis 0,09 °C unter dem amtlichen Gebietsmittel (im Schnitt 0,06 °C). Das wird nicht korrigiert.
- **Gastag und Temperaturtag:** Der DWD mittelt von 0 bis 24 Uhr UTC, im Winter also 1 bis 1 Uhr MEZ; der Gastag läuft von 6 bis 6 Uhr. Beide tragen dasselbe Datum und überlappen im Winter 19 von 24 Stunden. Die Zuordnung passt: In den Wintern 2015/16–2025/26 hängt die Ausspeicherung am stärksten mit der Temperatur desselben Datums zusammen (r = −0,81; Vortag −0,78, Folgetag −0,76). Eine Umrechnung auf den Gastag (Mischung mit dem Folgetag) brächte praktisch nichts (−0,81).
- **Tagesnorm:** zwischen den Monatsmitteln 1991–2020 linear interpoliert, also eine Näherung.
- **„Nach dem Wetter erwartet“:** Heizgrenzen-Modell aus den Tageswerten der Winter ab 2022/23, jeweils nur derselbe Zeitraum ab 1. Oktober: oberhalb einer Grenztemperatur ein fester Sockel, darunter je Grad gleich viel mehr. Als üblich gilt eine Abweichung, die nicht größer ist als die der Vergleichswinter, wenn man jeden aus den jeweils anderen schätzt. Es sind nur vier Winter; Preise, Wind, Importe und Wochentage bleiben unberücksichtigt.

## Zeitplan der automatischen Aktualisierung

Die GitHub Action läuft täglich zweimal (Zeiten MEZ, im Sommer eine Stunde später):

- **23:15 Uhr**: nach dem zweiten AGSI-Lauf um 23:00 Uhr. Bringt den Vortag rund sechs Stunden früher als NDR und Bundesnetzagentur.
- **05:15 Uhr**: Sicherheitslauf. Holt Nachmeldungen und nutzt bei einem AGSI-Ausfall die freien Quellen nach dem NDR-Update.

Der AGSI-Key liegt als Repository-Secret `AGSI_API_KEY` auf GitHub und lokal in `.env`.

## Quellen

- AGSI+, Datendefinition und Veröffentlichungszeiten: https://agsi.gie.eu/data-definition
- AGSI+ API und Registrierung: https://agsi.gie.eu/account
- Bundesnetzagentur, Speicherfüllstände: https://www.bundesnetzagentur.de/DE/Gasversorgung/aktuelle_gasversorgung/_svg/Gasspeicher_Fuellstand/Speicherfuellstand.html
- NDR, Gasspeicher in Deutschland: https://www.ndr.de/nachrichten/info/Gasspeicher-in-Deutschland-So-steht-es-um-die-Fuellstaende,gasspeicher120.html
- Datawrapper-Grafik des NDR: https://datawrapper.dwcdn.net/QURq1/
- Deutscher Wetterdienst, Gebietsmittel: https://opendata.dwd.de/climate_environment/CDC/regional_averages_DE/monthly/air_temperature_mean/

Die Uhrzeiten von NDR (Zeitstempel der Versionen 69–72) und Bundesnetzagentur („Letzte Aktualisierung 01.12.2026, 08:56“) sind Beobachtungen, keine zugesicherten Zeiten.
