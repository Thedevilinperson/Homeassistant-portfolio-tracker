# Plaatsing 1.8.23 — koersen na een internetstoring

## Gewijzigde bestanden
| Bestand | Wat |
|---|---|
| `portfolio_tracker/market_data.py` | Internetstoring herkennen, faalteller, laatst bekende koers en wisselkoers |
| `portfolio_tracker/belgian_tax.py` | Verouderde en ontbrekende koersen per positie, W/V per rekening |
| `portfolio_tracker/scheduler.py` | Schrijft geen oude koersen weg; bewaart de wisselkoersen |
| `portfolio_tracker/database.py` | Eenmalig terugzetten van de faaltellers |
| `portfolio_tracker/app.py` | Zijbalk |
| `portfolio_tracker/views/common.py`, `dashboard.py`, `portfolio.py`, `assets.py`, `settings.py` | Meldingen en verversknoppen |
| `portfolio_tracker/config.yaml` | Versie 1.8.23 |
| `portfolio_tracker/CHANGELOG.md`, `HANDLEIDING.md` (2×) | Documentatie |

De migratie loopt vanzelf bij de eerste start en wijzigt enkel de faaltellers. Je
transacties, dividenden en koershistoriek blijven ongemoeid.

## Home Assistant
1. Vervang de bestanden in de repository en push naar GitHub.
2. Instellingen → Add-ons → Portfolio Tracker → **Herbouwen** (niet enkel herstarten).

## Na de update nakijken
1. In de log staat eenmalig "Faaltellers van de koersophaling teruggezet voor X activum(s)".
2. Binnen enkele minuten hebben alle posities weer een koers en klopt de waarde. Zo niet:
   💼 Portefeuille → **🔄 Ververs prijzen**.
3. "Sinds je vorige bezoek" kan één keer een te grote stijging tonen, omdat de te lage
   waarde van tijdens de storing nog als vergelijkingspunt bewaard is.

## Windows-versie
Bestanden vervangen en de app herstarten; geen nieuwe pakketten.
