# Plaatsing 1.8.22 — dividenden in vreemde munt én EUR, stelsel per dividend

## Gewijzigde bestanden
| Bestand | Wat |
|---|---|
| `portfolio_tracker/belgian_tax.py` | Keten met munt per veld (`resolve_dividend_chain_fx`), ③ in eigen munt in `dividend_rv_split`, stelsel per dividend |
| `portfolio_tracker/database.py` | `dividend_field_cur` / `dividend_field_eur` |
| `portfolio_tracker/views/common.py` | Gedeelde ketenfuncties; herberekening en EUR-backfill per munt |
| `portfolio_tracker/views/dividends.py` | Bedragen met munt in de tabel, kolom *Munt* weg, formulier met gemengde munten |
| `portfolio_tracker/views/tax.py` | Tabel "Onderworpen dividenden en hun stelsel" |
| `portfolio_tracker/config.yaml` | Versie 1.8.22 |
| `portfolio_tracker/CHANGELOG.md`, `HANDLEIDING.md` (2×) | Documentatie |

Geen databasemigratie nodig.

## Home Assistant
1. Vervang de bestanden in de repository en push naar GitHub.
2. Instellingen → Add-ons → Portfolio Tracker → **Herbouwen** (niet enkel herstarten).

## Na de update: IBM-dividend van 11/09/2026 nakijken
1. 🧾 Aangifte → "Waar komt … vandaan?": IBM toont nu **Na bronbel. € 6,64**.
2. 💰 Dividenden → Overzicht: de lijn toont `8.45 USD`, `1.27 USD`, `6.64 EUR`. ④ staat
   nog op `5.026 EUR` (oude rekenwijze: (8,45 − 1,27) × 70%, in USD).
3. Zet dat recht met **🔄 Keten herberekenen** (het voorbeeld toont ④ → `4.648 EUR`),
   of maak ④ leeg in de tabel en klik **💾 Wijzigingen opslaan**. Staat de lijn als
   🔒 handmatig gemarkeerd, gebruik dan de tweede manier.
4. Daarna is FX-koers 0,924791: de koers die uit 6,64 ÷ (8,45 − 1,27) volgt. De app
   waarschuwt dat die 7,4% boven de marktkoers ligt — kijk op je Degiro-afschrift na
   of ③ echt € 6,64 is.

## Windows-versie
Bestanden vervangen en de app herstarten; geen nieuwe pakketten.
