"""
scheduler.py — APScheduler achtergrondproces
Draait naast de Streamlit-app via run.sh.

Jobs:
  • Elke 5 minuten        → koersen van de portefeuille opslaan in price_history
  • Werkdag 07:45         → LUIK 2: marktopportuniteiten (6 koopideeën wereldwijd)
  • Werkdag 18:00         → LUIK 1: dagelijks portefeuilleadvies (ratings + tekst)
  • Dagelijks 22:30       → koersen van de voorgestelde aandelen opvolgen
  • Dagelijks 22:45       → statuscontrole (verouderde koersen, splits, tickerwijzigingen)
  • Dagelijks 23:40       → dividendkalender (ex-datums, betaaldatums, bedragen)
  • 1e van de maand 07:30 → AI-modelprijzen verversen
  • 1e van de maand 08:00 → belastingoptimalisatieadvies
"""
from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

# ── Zorg dat de map van dit bestand altijd in het Python-pad staat,
#    ongeacht hoe het proces gestart werd (achtergrond via run.sh,
#    direct via CLI, vanuit een andere werkdirectory, enz.)
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED

import database as db
import market_data as md
import belgian_tax as tax
import ai_advisor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("scheduler")

BRUSSELS = ZoneInfo("Europe/Brussels")


# ── Jobs ──────────────────────────────────────────────────────────────────────

def job_track_prices():
    """Sla actuele koersen op voor de activa met een OPEN positie.

    Volledig verkochte posities worden overgeslagen: hun historiek blijft bewaard, maar
    er is geen reden om er elke 5 minuten netwerkcalls aan te besteden. Activa met 10
    mislukte pogingen op rij (zie market_data) krijgen binnenin get_current_price nog
    een poging per dag."""
    if not db.get_assets():
        logger.info("Geen activa geregistreerd — koerstracking overgeslagen.")
        return
    # Dezelfde FIFO-logica als het dashboard (zie belgian_tax.open_position_tickers):
    # geen tweede, afwijkende positieberekening.
    tickers, closed = tax.open_position_tickers()
    if not tickers:
        logger.info("Geen open posities — koerstracking overgeslagen.")
        return
    logger.info(f"📈 Koersen ophalen voor {len(tickers)} ticker(s)...")
    if closed:
        # Namen erbij: zonder die lijst kan je niet controleren of de app terecht
        # denkt dat een positie gesloten is.
        logger.info(f"⏭️  {len(closed)} gesloten positie(s) overgeslagen: {', '.join(closed)}")
    prices = md.get_prices_for_tickers(tickers, allow_stale=False)
    saved, failed = 0, []
    for ticker, info in prices.items():
        if info["price"] is not None:
            db.save_price(ticker, info["price"], info.get("currency", "EUR"))
            saved += 1
        else:
            failed.append(ticker)
    logger.info(f"✅ {saved}/{len(tickers)} koersen opgeslagen")
    # Wisselkoersen mee ophalen: valuation_rate bewaart ze, zodat posities in vreemde munt
    # ook tijdens een storing een (als oud gemarkeerde) waarde houden.
    for cur in sorted({i.get("currency") or "EUR" for i in prices.values()
                       if i["price"] is not None} - {"EUR"}):
        md.valuation_rate(cur)
    if failed:
        logger.warning(f"⚠️ Geen koers gevonden voor: {', '.join(failed)} "
                       "(alle bronnen faalden — zie eventuele voorgaande regels voor detail "
                       "per bron, of zet een handmatige koers in het activaoverzicht).")
    db.cleanup_old_prices(keep_days=90)


def job_daily_advice():
    """LUIK 1 — dagelijks advies over de BESTAANDE portefeuille (ratings + tekst)."""
    logger.info("🤖 Luik 1: dagelijks portefeuilleadvies genereren...")
    res = ai_advisor.generate_daily_portfolio_advice()
    if res.get("error"):
        logger.warning(f"Luik 1 niet gegenereerd: {res['error'][:80]}")
    else:
        logger.info(f"✅ Luik 1 opgeslagen ({res.get('stored', 0)} ratings)")


def job_market_opportunities():
    """LUIK 2 — dagelijkse koopopportuniteiten in de wereldwijde markt: 2 defensieve,
    2 matig speculatieve en 2 sterk speculatieve aandelen, met onderbouwing."""
    logger.info("🌍 Luik 2: marktopportuniteiten zoeken...")
    res = ai_advisor.generate_market_opportunities()
    if res.get("error"):
        logger.warning(f"Luik 2 niet gegenereerd: {res['error'][:80]}")
        return
    pb = res.get("per_bucket", {})
    logger.info(f"✅ Luik 2: {res.get('stored', 0)} koopidee(ën) "
                f"(defensief {pb.get('defensive', 0)}, matig {pb.get('moderate', 0)}, "
                f"speculatief {pb.get('speculative', 0)}) — "
                f"websearch={'ja' if res.get('websearch') else 'nee (trainingskennis)'}")
    # Meteen de koersen van de nieuwe ideeën vastleggen, zodat het rendement sinds
    # advies vanaf dag één opvolgbaar is.
    job_track_idea_prices()


def job_track_idea_prices():
    """Volg de koers op van elk aandeel dat de AI de afgelopen ~100 dagen als
    koopopportuniteit voorstelde. Zo toont de app het rendement sinds advies
    (7 dagen / 1 maand / 3 maanden) rechtstreeks uit de database, zonder netwerkcalls
    tijdens het renderen. Draait één keer per dag (na de Amerikaanse slotbel), niet om
    de 5 minuten: deze aandelen zitten niet in de portefeuille, dus intraday-precisie
    is overbodig en zou nodeloos veel calls kosten."""
    from datetime import timedelta
    since = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d")
    tickers = db.get_idea_tickers_since(since, limit=200)
    if not tickers:
        logger.info("Geen AI-koopideeën om op te volgen — overgeslagen.")
        return
    logger.info(f"🔎 Koersen van {len(tickers)} voorgesteld(e) aande(e)l(en) opvolgen...")
    prices = md.get_prices_for_tickers(tickers, allow_stale=False)
    saved, failed = 0, []
    for ticker, info in prices.items():
        if info["price"] is not None:
            db.save_price(ticker, info["price"], info.get("currency", "EUR"))
            saved += 1
        else:
            failed.append(ticker)
    logger.info(f"✅ {saved}/{len(tickers)} koersen van koopideeën opgeslagen")
    if failed:
        logger.warning(f"⚠️ Geen koers voor voorgestelde aandelen: {', '.join(failed)} "
                       "(ticker mogelijk verkeerd opgegeven door de AI — het rendement sinds "
                       "advies blijft dan leeg voor deze namen).")
    db.cleanup_old_market_ideas(keep_days=400)


def job_fcpe_readings():
    """Vul de maandelijkse waarnemingen van FCPE-fondsen aan.

    De waarnemingsdata liggen vast in het reglement (de 15e, of de beursdag ervoor).
    Deze job draait dagelijks en pikt de nieuwe waarneming op zodra haar datum
    voorbij is; reeds vastgelegde waarnemingen blijft ze af. Zonder deze job zou de
    waarde van zo'n fonds na verloop van tijd stilaan afwijken, omdat er dan te veel
    waarnemingen met de HUIDIGE koers ingevuld blijven worden in plaats van met de
    koers die destijds gold.
    """
    try:
        tickers = [a["ticker"] for a in db.get_assets()
                   if (a.get("pricing_mode") or "auto") == "fcpe"]
    except Exception as exc:
        logger.error(f"job_fcpe_readings: activa ophalen faalde: {exc}")
        return
    for t in tickers:
        try:
            r = md.fcpe_sync_readings(t)
            if r["added"]:
                logger.info(f"📐 {t}: {r['added']} nieuwe waarneming(en) vastgelegd.")
            if r["missing"]:
                db.record_status_event(
                    t, "fcpe_reading_missing", "warning",
                    f"Geen slotkoers gevonden voor {len(r['missing'])} waarnemingsdatum(s) "
                    f"van {t}; vul ze handmatig aan bij 🏢 Activa.",
                    {"dates": r["missing"][:12]})
            else:
                db.resolve_status_event(t, "fcpe_reading_missing")
        except Exception as exc:
            logger.error(f"job_fcpe_readings({t}): {exc}")


def job_dividend_calendar():
    """Ververs dagelijks de dividendkalender van de open posities en de AI-suggesties.

    Draait ná de statuscontrole en na de koersopvolging: de kalender heeft geen
    intraday-precisie nodig — aankondigingen veranderen hoogstens dagen van tevoren,
    niet per minuut. Er wordt NOOIT automatisch een dividend geboekt: de kalender is
    informatie, de boeking blijft een bewuste handeling in de app.
    """
    from datetime import timedelta
    try:
        tickers, _closed = tax.open_position_tickers()
    except Exception as exc:
        logger.error(f"job_dividend_calendar: posities niet bepaald: {exc}")
        return
    try:
        since = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        tickers = sorted(set(tickers) | set(db.get_idea_tickers_since(since, limit=100)))
    except Exception as exc:
        logger.info(f"job_dividend_calendar: suggesties overgeslagen ({exc})")
    if not tickers:
        logger.info("Geen posities of suggesties — dividendkalender overgeslagen.")
        return
    logger.info(f"📅 Dividendkalender ophalen voor {len(tickers)} activum(s)...")
    res = md.refresh_dividend_calendar(tickers)
    logger.info(f"✅ Dividendkalender: {sum(res['updated'].values())} lijn(en) voor "
                f"{len(res['updated'])} activum(s)"
                + (f", geen gegevens voor {len(res['empty'])}" if res["empty"] else "")
                + (f", {len(res['errors'])} fout(en)" if res["errors"] else ""))
    try:
        db.set_setting("divcal_last_refresh", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        db.cleanup_dividend_calendar(keep_days=800)
    except Exception as exc:
        logger.warning(f"job_dividend_calendar: opruimen mislukt ({exc})")


def job_backup():
    """Dagelijkse back-up van de database, met opruiming van de oudste.

    Bewust een echte back-up (VACUUM INTO) en geen bestandskopie: die laatste is bij
    een draaiende database met WAL niet betrouwbaar. Draait 's nachts, wanneer er
    zeker niets ingevoerd wordt, en vóór de koersopruiming van de volgende dag.
    Het aantal te bewaren back-ups staat in de instellingen ('backup_keep').
    """
    if db.get_setting("backup_auto", "1") == "0":
        logger.info("Automatische back-up staat uit — overgeslagen.")
        return
    try:
        keep = int(db.get_setting("backup_keep", "14") or 14)
    except (TypeError, ValueError):
        keep = 14
    try:
        b = db.create_backup("auto")
    except Exception as exc:
        logger.error(f"❌ Automatische back-up MISLUKT: {exc}")
        try:
            db.record_status_event(
                "—", "backup_failed", "warning",
                f"De automatische back-up is mislukt: {exc}",
                {"error": str(exc)})
        except Exception:
            pass
        return
    removed = db.prune_backups(keep)
    logger.info(f"💾 Back-up gemaakt: {b['name']} ({b['size'] / 1_000_000:.1f} MB) — "
                f"{removed} oude opgeruimd, {keep} worden bewaard.")
    try:
        db.set_setting("backup_last_run", datetime.now().strftime("%Y-%m-%d %H:%M:00"))
        db.resolve_status_event("—", "backup_failed")
    except Exception:
        pass


def job_tax_optimization():
    """Genereer en sla het belastingadvies op (maandelijks)."""
    logger.info("💡 Maandelijks belastingadvies genereren...")
    result = ai_advisor.generate_tax_optimization()
    if result.startswith("❌"):
        logger.warning(f"Belastingadvies niet gegenereerd: {result[:80]}")
    else:
        logger.info("✅ Belastingadvies opgeslagen")


def job_refresh_ai_prices():
    """Zoek maandelijks de actuele AI-modelprijzen op en pas ze indien nodig aan."""
    logger.info("💲 AI-modelprijzen verversen...")
    res = ai_advisor.refresh_model_prices()
    if res.get("error"):
        logger.warning(f"Prijsverversing niet gelukt: {res['error']}")
    else:
        logger.info(f"✅ Prijsverversing: {len(res['updated'])} bijgewerkt "
                    f"({', '.join(res['updated']) or 'geen'}), "
                    f"{len(res['unchanged'])} ongewijzigd")


def job_status_checks():
    """Dagelijkse statuscontrole van de portefeuille (punt 2/3): verouderde koersen,
    dagen zonder koersbeweging, tickerwijzigingen / meerdere producten onder één ISIN
    (met bijwerken van de resolved_symbol), niet-geregistreerde aandelensplits en
    naamsafwijkingen. Resultaten komen op de statuspagina in de app."""
    logger.info("🩺 Statuscontrole van de portefeuille...")
    try:
        s = db.run_status_checks(online=True)
    except Exception as exc:
        logger.warning(f"Statuscontrole mislukt (niet kritiek): {exc}")
        return
    logger.info(f"✅ Statuscontrole: {s.get('checked', 0)} activa gecontroleerd — "
                f"{s.get('new', 0)} nieuw(e), {s.get('resolved', 0)} opgelost, "
                f"{s.get('open', 0)} open waarschuwing(en)"
                + (f", {s['errors']} netwerkfout(en)" if s.get('errors') else ""))


def on_job_error(event):
    logger.error(f"❌ Job '{event.job_id}' mislukt: {event.exception}")


def on_job_executed(event):
    logger.debug(f"Job '{event.job_id}' klaar")


# ── Main ──────────────────────────────────────────────────────────────────────

def _next_run(job):
    """Volgende runtijd van een job, ook als die nog 'pending' is.

    Nieuwere APScheduler-versies zetten 'next_run_time' pas na scheduler.start().
    Omdat de jobs hier (BlockingScheduler) vóór start() worden gelogd, valt dat
    attribuut soms weg -> we berekenen de volgende runtijd dan uit de trigger.
    """
    nrt = getattr(job, "next_run_time", None)
    if nrt is not None:
        return nrt
    try:
        return job.trigger.get_next_fire_time(None, datetime.now(BRUSSELS))
    except Exception:
        return "n.t.b."


def main():
    db.init_db()

    scheduler = BlockingScheduler(timezone=BRUSSELS)
    scheduler.add_listener(on_job_error,    EVENT_JOB_ERROR)
    scheduler.add_listener(on_job_executed, EVENT_JOB_EXECUTED)

    # Koerstracking elke 5 minuten (altijd actief)
    scheduler.add_job(
        job_track_prices,
        trigger="interval",
        minutes=5,
        id="price_tracking",
        replace_existing=True,
        misfire_grace_time=60,
    )

    # ── Eén dagelijks portefeuilleadvies: elke werkdag om 18:00 (na EU-slot) ──
    scheduler.add_job(
        job_daily_advice,
        trigger=CronTrigger(day_of_week="mon-fri", hour=18, minute=0, timezone=BRUSSELS),
        id="daily_advice",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── LUIK 2: marktopportuniteiten, elke werkdag om 07:45 (vóór de opening) ──
    scheduler.add_job(
        job_market_opportunities,
        trigger=CronTrigger(day_of_week="mon-fri", hour=7, minute=45, timezone=BRUSSELS),
        id="market_ideas",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Koersopvolging van de voorgestelde aandelen: dagelijks 22:30 (na de VS) ──
    scheduler.add_job(
        job_track_idea_prices,
        trigger=CronTrigger(hour=22, minute=30, timezone=BRUSSELS),
        id="idea_prices",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Maandelijks belastingadvies: 1e van de maand om 08:00 ──
    scheduler.add_job(
        job_tax_optimization,
        trigger=CronTrigger(day=1, hour=8, minute=0, timezone=BRUSSELS),
        id="monthly_tax",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Maandelijkse AI-prijsverversing: 1e van de maand om 07:30 ──
    scheduler.add_job(
        job_refresh_ai_prices,
        trigger=CronTrigger(day=1, hour=7, minute=30, timezone=BRUSSELS),
        id="monthly_ai_prices",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Dagelijkse statuscontrole: 22:45 (na de VS-slotbel + koersopvolging) ──
    scheduler.add_job(
        job_status_checks,
        trigger=CronTrigger(hour=22, minute=45, timezone=BRUSSELS),
        id="status_checks",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # ── Waarnemingen van FCPE-fondsen: dagelijks, kort na de slotkoersen ──
    scheduler.add_job(
        job_fcpe_readings,
        trigger=CronTrigger(hour=23, minute=10, timezone=BRUSSELS),
        id="fcpe_readings",
        replace_existing=True,
        misfire_grace_time=7200,
    )

    # ── Dividendkalender: dagelijks 23:40, na de waarnemingen ──
    scheduler.add_job(
        job_dividend_calendar,
        trigger=CronTrigger(hour=23, minute=40, timezone=BRUSSELS),
        id="dividend_calendar",
        replace_existing=True,
        misfire_grace_time=7200,
    )

    # ── Dagelijkse back-up: 02:30, wanneer er zeker niets ingevoerd wordt ──
    scheduler.add_job(
        job_backup,
        trigger=CronTrigger(hour=2, minute=30, timezone=BRUSSELS),
        id="daily_backup",
        replace_existing=True,
        misfire_grace_time=7200,
    )

    logger.info("🚀 Scheduler gestart. Geplande jobs:")
    for job in scheduler.get_jobs():
        logger.info(f"   • {job.id:<15s} → volgende run: {_next_run(job)}")

    # Initiële koerstracking bij opstart
    try:
        job_track_prices()
    except Exception as exc:
        logger.warning(f"Initiële koerstracking mislukt (niet kritiek): {exc}")

    scheduler.start()


if __name__ == "__main__":
    main()