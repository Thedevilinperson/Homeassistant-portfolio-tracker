"""
views/dividends.py — pagina 'Dividenden'.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from datetime import datetime
from datetime import timedelta

import pandas as pd
import streamlit as st

import belgian_tax as tax_mod
import database as db
import market_data as md

from views.common import (
    _cell_eq, _date_or_none, _div_fx_widget, _recompute_dividend_chain,
    _section_radio, _short_ts, asset_label, asset_name_map, clear_cache,
    compute_eur, dividend_amount_columns, dividend_chain_fields, dividend_gross_eur,
    dividend_net_eur, eur, multiselect_delete, resolve_div_chain, show_df
)
from views.common import calendar_rows as common_calendar_rows

logger = logging.getLogger("app.dividends")


# ── Bedrag met munt in één tabelcel ─────────────────────────────────────────
_CUR_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}


def _amt_txt(v, cur) -> str:
    """'8.45 USD' — bedrag met zijn eigen munt, voor een tabelcel. Leeg = ''."""
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    s = f"{float(v):.6f}".rstrip("0").rstrip(".")
    return f"{s} {(cur or 'EUR').upper()}"


def _parse_amt(text, default_cur: str) -> tuple[float | None, str]:
    """Lees '8.45 USD', 'USD 8.45', '€ 6,64', '1.234,50 EUR' of gewoon '6.64'.

    Zonder munt blijft default_cur (de munt die de cel al had). Leeg = (None, munt).
    Gooit ValueError bij iets wat geen bedrag is — liever een duidelijke melding
    dan een stil verkeerd getal."""
    cur = (default_cur or "EUR").upper()
    if text is None:
        return None, cur
    if isinstance(text, (int, float)):
        if pd.isna(text):
            return None, cur
        return float(text), cur
    s = str(text).strip()
    if not s:
        return None, cur
    for sym, code in _CUR_SYMBOLS.items():
        if sym in s:
            cur = code
            s = s.replace(sym, " ")
    m = re.search(r"[A-Za-z]{3}", s)
    if m:
        cur = m.group(0).upper()
        s = (s[:m.start()] + " " + s[m.end():])
    if re.search(r"[A-Za-z]", s):
        raise ValueError(f"'{text}' is geen bedrag")
    num = s.replace(" ", "").replace("\u00a0", "")
    if "," in num and "." in num:
        # Het laatste scheidingsteken is het decimale; het andere is duizendtallen.
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    else:
        num = num.replace(",", ".")
    try:
        v = float(num)
    except ValueError:
        raise ValueError(f"'{text}' is geen bedrag") from None
    if v < 0:
        raise ValueError("een bedrag kan niet negatief zijn")
    return v, cur


# ── PAGINA: Dividenden ────────────────────────────────────────────────────────

# ── Dividendkalender ─────────────────────────────────────────────────────────

def _calendar_section(assets):
    """Overzicht van de uitkeringen per activum: betaaldatum, bedrag en ex-datum.

    De kalender is INFORMATIE en geen boekhouding. Ze wordt daarom nooit automatisch
    in je dividenden geschreven: een bron die een dag naast de betaaldatum zit of een
    aangekondigd bedrag dat nog wijzigt, zou anders stilzwijgend in je fiscale keten
    belanden. Boeken doe je met de knop onderaan, waarna je in het gewone formuier
    alles nog kan nakijken.
    """
    st.subheader("📅 Dividendkalender")
    st.caption(
        "Per activum de uitkeringen met hun **betaaldatum** (de dag waarop het geld "
        "op je rekening komt — dat is ook de datum waarop een dividend geboekt hoort "
        "te worden), het brutobedrag per aandeel en de **ex-datum**. Vanaf de "
        "ex-datum noteert het aandeel zonder recht op die uitkering: koop je óp of "
        "ná die dag, dan krijg je ze niet meer. Elke uitkering staat apart, dus een "
        "interimdividend (acompte) en het saldo zijn twee lijnen met elk hun eigen "
        "datums en bedrag.")

    _open, _ = tax_mod.open_position_tickers()
    names = asset_name_map()

    cc1, cc2 = st.columns([1, 2])
    with cc1:
        if st.button("🔄 Kalender ophalen", type="primary", key="divcal_refresh"):
            _since = (date.today() - timedelta(days=30)).isoformat()
            _idea = []
            try:
                _idea = db.get_idea_tickers_since(_since, limit=100)
            except Exception as exc:
                logger.info(f"kalender: suggesties niet opgehaald ({exc})")
            _targets = sorted(t for t in (set(_open) | set(_idea))
                              if not db.is_no_dividend(t))
            if not _targets:
                st.warning("Geen open posities of AI-suggesties om op te halen "
                           "(of alles staat op 'Geen dividend').")
            else:
                with st.spinner(f"Dividendgegevens ophalen voor {len(_targets)} activum(s)..."):
                    res = md.refresh_dividend_calendar(_targets)
                db.set_setting("divcal_last_refresh",
                               datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                st.success(f"✅ {sum(res['updated'].values())} lijn(en) bijgewerkt voor "
                           f"{len(res['updated'])} activum(s).")
                if res["empty"]:
                    st.info("Geen dividendgegevens gevonden voor: "
                            + ", ".join(res["empty"])
                            + ". Dat is normaal voor kapitaliserende trackers en voor "
                              "aandelen die niet uitkeren.")
                if res["errors"]:
                    st.warning("Ophalen mislukt voor: " + ", ".join(res["errors"]))
                st.rerun()
    with cc2:
        _last = db.get_setting("divcal_last_refresh", "")
        st.caption((f"Laatst opgehaald: {_short_ts(_last)}. " if _last else
                    "Nog niet opgehaald. ")
                   + "De planner ververst dit ook dagelijks om 23:40.")
        if not md.fmp_key():
            st.caption("ℹ️ Enkel Yahoo als bron: die kent van **voorbije** uitkeringen "
                       "alleen de ex-datum, niet de betaaldatum. Wil je ook die, stel "
                       "dan een sleutel van Financial Modeling Prep in bij "
                       "⚙️ Instellingen → 📊 Gegevensbronnen. Voor Euronext-namen heb "
                       "je daar een betalend plan voor nodig; zonder sleutel blijft "
                       "alles gewoon werken.")

    v1, v2 = st.columns([2, 2])
    _scope = v1.radio("Welke activa", ["In portefeuille", "Alles (ook suggesties)"],
                      horizontal=True, key="divcal_scope")
    _period = v2.radio("Periode", ["Komende", "Voorbije", "Alles"],
                       horizontal=True, key="divcal_period")

    _tickers = sorted(_open) if _scope == "In portefeuille" else None
    # 'In portefeuille' toont enkel lijnen waarvoor je op de ex-datum ook effectief
    # stukken aanhield — dus geen activa zonder open positie en geen uitkeringen
    # van vóór je eerste aankoop. 'Alles (ook suggesties)' laat dat filter bewust
    # weg: die scope bestaat net om uitkeringen te tonen van activa die je (nog)
    # niet aanhoudt.
    _only_held = (_scope == "In portefeuille")
    _today = date.today().isoformat()
    if _period == "Komende":
        rows = common_calendar_rows(_tickers, since=_today, only_held=_only_held)
    elif _period == "Voorbije":
        rows = common_calendar_rows(_tickers, until=_today, only_held=_only_held)
    else:
        rows = common_calendar_rows(_tickers, only_held=_only_held)

    if not rows:
        st.info("Nog geen kalendergegevens voor deze selectie. Klik op "
                "'🔄 Kalender ophalen' of voeg hieronder zelf een lijn toe.")
    else:
        if _period == "Voorbije":
            rows = list(reversed(rows))
        SRC = {"yahoo": "Yahoo", "yahoo+fmp": "Yahoo + FMP", "fmp": "FMP",
               "manual": "✍️ Zelf ingevoerd"}
        show_df(pd.DataFrame([{
            "ID":        r["id"],
            "Activum":   asset_label(r["ticker"], names),
            "Rekening":  r.get("account") or "—",
            "Datum":     r["datum"] + (" (ex)" if r["datum_is_ex"] else ""),
            "Ex-datum":  r["ex_date"],
            "Per aandeel": r.get("amount"),
            "Munt":      r.get("currency") or "",
            "Aantal":    r["aantal"] or None,
            "Bruto (geschat)": r["bruto_geschat"],
            "Geboekt":   "✅" if r["geboekt"] else ("⏳" if r["datum"] > _today else "—"),
            "Bron":      SRC.get(r.get("source") or "", r.get("source") or ""),
        } for r in rows]), width="stretch", hide_index=True, column_config={
            "ID":          st.column_config.NumberColumn(format="%d", width="small"),
            "Rekening":    st.column_config.TextColumn(
                help="Had je dit activum op meerdere rekeningen, dan staat elke "
                     "rekening op haar eigen lijn met haar eigen aantal — een "
                     "uitkering wordt altijd op één rekening gestort."),
            "Datum":       st.column_config.TextColumn(
                help="De BETAALDATUM: wanneer het geld op je rekening komt. Staat er "
                     "'(ex)' bij, dan is de betaaldatum niet gekend en toont de "
                     "kalender bij benadering de ex-datum."),
            "Ex-datum":    st.column_config.TextColumn(
                help="Vanaf deze dag noteert het aandeel zonder recht op deze "
                     "uitkering. Wie op of ná deze dag koopt, krijgt ze niet."),
            "Per aandeel": st.column_config.NumberColumn(
                format="%.10g",
                help="BRUTO per aandeel, vóór eender welke voorheffing. Een "
                     "aangekondigd bedrag kan nog wijzigen."),
            "Aantal":      st.column_config.NumberColumn(
                format="%.10g",
                help="Wat je op de ex-datum aanhield op DEZE rekening (FIFO)."),
            "Bruto (geschat)": st.column_config.NumberColumn(
                format="%.10g",
                help="Aantal x bedrag per aandeel, in de munt van het aandeel. Een "
                     "raming: je broker rekent af op zijn eigen datums en koersen."),
            "Geboekt":     st.column_config.TextColumn(
                help="✅ = er staat al een dividend van dit activum rond die datum, "
                     "of je hebt de lijn zelf als geboekt aangevinkt. ⏳ = nog te "
                     "ontvangen. — = voorbij én nog niet geboekt."),
        })

        with st.expander("✅ Manueel markeren als geboekt / niet geboekt"):
            st.caption(
                "Detecteert de app een boeking niet automatisch — bv. omdat je ze "
                "meer dan drie weken naast deze datum ingaf, of op een andere manier "
                "ontving — dan zet je dat hier zelf recht. Dit vinkje komt BOVENOP de "
                "automatische detectie: één van beide 'waar' volstaat om een lijn als "
                "geboekt te tonen. Het geldt voor de volledige uitkering (alle "
                "rekeningen samen), net als de automatische detectie hierboven.")
            _mopts = {r["row_key"]: (
                f"{r['datum']} · {asset_label(r['ticker'], names)}"
                + (f" · {r['account']}" if r.get("account") else "")
                + ("  ✅ al geboekt" if r["geboekt"] else "")) for r in rows}
            if not _mopts:
                st.caption("Geen lijnen in deze selectie.")
            else:
                _msel = st.multiselect("Lijn(en)", list(_mopts.keys()),
                                       format_func=lambda k: _mopts.get(k, k),
                                       key="divcal_manual_ms")
                mb1, mb2 = st.columns(2)
                if mb1.button("✅ Markeer als geboekt", key="divcal_manual_set",
                             disabled=not _msel):
                    for k in _msel:
                        db.set_calendar_manual_booked(int(k.split("::")[0]), True)
                    st.success(f"✅ {len(_msel)} lijn(en) gemarkeerd als geboekt.")
                    st.rerun()
                if mb2.button("↩️ Zet terug als niet geboekt", key="divcal_manual_unset",
                             disabled=not _msel):
                    for k in _msel:
                        db.set_calendar_manual_booked(int(k.split("::")[0]), False)
                    st.success(f"✅ {len(_msel)} lijn(en) teruggezet.")
                    st.rerun()

        # ── Boeken: één lijn omzetten in een dividend ────────────────────────
        st.markdown("##### 📥 Een uitkering boeken")
        st.caption(
            "Zet een kalenderlijn om in een dividend. Er wordt niets rechtstreeks "
            "weggeschreven: het gewone dividendformulier wordt ingevuld met het "
            "activum, de rekening, de **betaaldatum** en het geschatte brutobedrag "
            "(aantal x bedrag per aandeel), waarna jij het nakijkt en opslaat. Zo "
            "blijft de fiscale keten — bronbelasting, roerende voorheffing, "
            "wisselkoers — onder jouw controle, want wat je broker effectief "
            "afrekende, weet alleen je afrekening.")
        _boekbaar = [r for r in rows if r["aantal"] and r.get("amount")]
        if not _boekbaar:
            st.caption("Geen lijn met zowel een positie op de ex-datum als een bedrag "
                       "per aandeel. Vul zo nodig het bedrag zelf aan hieronder.")
        else:
            _opts = {}
            for r in _boekbaar:
                _opts[r["row_key"]] = (
                    f"{r['datum']} · {asset_label(r['ticker'], names)}"
                    + (f" · {r['account']}" if r.get("account") else "") + " · "
                    f"{r['aantal']:g} x {r['amount']:g} "
                    f"{r.get('currency') or ''} = "
                    f"{r['bruto_geschat']:,.2f} bruto"
                    + ("  ✅ al geboekt" if r["geboekt"] else ""))
            b1, b2 = st.columns([3, 2])
            _bpick = b1.selectbox("Welke uitkering?", list(_opts.keys()),
                                  format_func=lambda i: _opts.get(i, str(i)),
                                  key="divcal_book_pick")
            _brow = next((r for r in _boekbaar if r["row_key"] == _bpick), None)
            # Elke lijn is nu al één specifieke rekening — de keuzelijst hieronder
            # bevat dus normaal maar één optie, tenzij je account-informatie ontbreekt.
            _accs = list((_brow or {}).get("per_rekening") or {}) or db.get_accounts()
            _bacct = b2.selectbox("Op welke rekening?", _accs, key="divcal_book_acct",
                                  help="De rekening waarop deze uitkering is gestort. "
                                       "Had je het aandeel op meerdere rekeningen, boek "
                                       "dan een lijn per rekening — elk met haar eigen "
                                       "aantal.")
            if _brow:
                _qty = (_brow["per_rekening"] or {}).get(_bacct, _brow["aantal"])
                _bruto = round(_qty * _brow["amount"], 4)
                st.caption(f"➡️ {_qty:g} stuk(s) x {_brow['amount']:g} "
                           f"{_brow.get('currency') or ''} = **{_brow.get('currency') or ''} "
                           f"{_bruto:,.2f} bruto** op {_brow['datum']}"
                           + ("  ·  ⚠️ de betaaldatum is niet gekend; de ex-datum wordt "
                              "als datum voorgesteld — pas ze aan naar de datum van je "
                              "afrekening." if _brow["datum_is_ex"] else ""))
                if _brow["geboekt"]:
                    st.warning("⚠️ Er staat al een dividend van dit activum rond deze "
                               "datum. Boek je opnieuw, dan telt het dividend dubbel — "
                               "kijk eerst het 📋 Overzicht na.")
                # Een uitkering die nog moet komen, valt niet te boeken: het geld staat
                # nog niet op je rekening, en een dividend met een datum in de toekomst
                # zou je cashsaldo en je fiscale keten vooruitlopen op de werkelijkheid.
                # (Het datumveld van het formulier gaat om diezelfde reden niet verder
                # dan vandaag — zonder deze controle werd de betaaldatum daar
                # stilzwijgend naar vandaag teruggezet.)
                _toekomst = _brow["datum"] > date.today().isoformat()
                if _toekomst:
                    st.info(f"⏳ Deze uitkering is pas betaalbaar op **{_brow['datum']}**. "
                            "Boeken kan zodra ze op je rekening staat — een dividend "
                            "met een datum in de toekomst zou je cashsaldo en je "
                            "aangifte vooruitlopen op de feiten.")
                if st.button("📥 Boek dit dividend", type="primary",
                             key="divcal_book_go", disabled=_toekomst):
                    _ctry = ((db.get_asset(_brow["ticker"]) or {}).get("country")
                             or "BE").upper()
                    # Buitenlands aandeel: het brutobedrag is ① (vóór bronbelasting).
                    # Belgisch: er is geen bronbelasting, dus begint de keten bij ③.
                    _pre = {"rv_pct": 30.0}
                    if _ctry != "BE":
                        _pre["A"] = _bruto
                    else:
                        _pre["C"] = _bruto
                    st.session_state["div_prefill"] = _pre
                    st.session_state["div_book_prefill"] = {
                        "ticker": _brow["ticker"],
                        "account": _bacct,
                        "datum": _brow["datum"],
                        "_note": (f"Uit de kalender: {asset_label(_brow['ticker'], names)} "
                                  f"· {_qty:g} x {_brow['amount']:g} "
                                  f"{_brow.get('currency') or ''} = "
                                  f"{_bruto:,.2f} bruto op {_brow['datum']}."),
                    }
                    st.session_state["div_amt_nonce"] = \
                        st.session_state.get("div_amt_nonce", 0) + 1
                    st.session_state["div_goto_section"] = "📝 Dividend toevoegen"
                    st.rerun()

    # ── Zelf een lijn toevoegen of verwijderen ───────────────────────────────
    with st.expander("✍️ Zelf een uitkering toevoegen of corrigeren"):
        st.caption(
            "Wat je hier zelf invoert, wordt door een automatische ophaling **nooit "
            "overschreven**: een aankondiging die je uit het persbericht van de "
            "vennootschap overneemt, is betrouwbaarder dan wat een gratis "
            "gegevensbron ervan maakt. Bestaat er al een lijn met dezelfde ex-datum, "
            "dan wordt die bijgewerkt.")
        _tk_opts = [a["ticker"] for a in assets]
        if not _tk_opts:
            st.caption("Voeg eerst activa toe via 🏢 Activa.")
        else:
            mc1, mc2, mc3 = st.columns(3)
            _mtk = mc1.selectbox("Activum *", _tk_opts, key="divcal_m_tkr",
                                 format_func=lambda t: asset_label(t, names))
            if db.is_no_dividend(_mtk):
                st.info(f"ℹ️ {asset_label(_mtk, names)} staat op 🏢 Activa gemarkeerd "
                        "met **Geen dividend** — een lijn die je hier toch toevoegt, "
                        "verschijnt daarom nergens in de kalender. Zet dat vinkje eerst "
                        "uit als dit activum toch een uitkering doet.")
            _mex = mc2.date_input("Ex-datum *", value=date.today(),
                                  min_value=date(2000, 1, 1), max_value=date(2100, 12, 31),
                                  key="divcal_m_ex")
            _mpay = mc3.date_input("Betaaldatum", value=date.today(),
                                   min_value=date(2000, 1, 1), max_value=date(2100, 12, 31),
                                   key="divcal_m_pay")
            mc4, mc5, mc6 = st.columns(3)
            _mamt = mc4.number_input("Bruto per aandeel *", min_value=0.0, step=0.01,
                                     format="%.10g", value=None, key="divcal_m_amt")
            _mcur = mc5.selectbox("Munt", ["EUR", "USD", "GBP", "CHF"], key="divcal_m_cur")
            _mnote = mc6.text_input("Notitie", key="divcal_m_note",
                                    placeholder="bv. acompte / saldo")
            if st.button("✅ Lijn bewaren", key="divcal_m_save"):
                if not _mamt or _mamt <= 0:
                    st.error("Vul een brutobedrag per aandeel in.")
                else:
                    db.save_dividend_calendar(_mtk, [{
                        "ex_date": str(_mex), "pay_date": str(_mpay),
                        "amount": float(_mamt), "currency": _mcur,
                        "note": _mnote or None}], source="manual")
                    st.success(f"✅ Lijn bewaard voor {asset_label(_mtk, names)}.")
                    st.rerun()

        _all = db.get_dividend_calendar()
        if _all:
            _dopts = {r["id"]: (f"#{r['id']} · {asset_label(r['ticker'], names)} · ex "
                                f"{r['ex_date']}"
                                + (f" · betaald {r['pay_date']}" if r.get("pay_date") else "")
                                + (f" · {r['amount']:g} {r.get('currency') or ''}"
                                   if r.get("amount") else ""))
                      for r in _all}
            _sel = st.multiselect("Lijnen verwijderen", list(_dopts.keys()),
                                  format_func=lambda i: _dopts.get(i, str(i)),
                                  key="divcal_del_pick")
            if _sel and st.checkbox(f"Ja, verwijder {len(_sel)} lijn(en)",
                                    key="divcal_del_conf"):
                if st.button("🗑️ Verwijderen", key="divcal_del_go"):
                    for i in _sel:
                        db.delete_dividend_calendar_entry(i)
                    st.success(f"✅ {len(_sel)} lijn(en) verwijderd.")
                    st.rerun()


def page_dividends():
    st.title("💰 Dividenden")

    assets = db.get_assets()

    # Sprong vanuit de kalender ("boek dit dividend"). Een widget-key mag pas gezet
    # worden VÓÓR de widget bestaat — vandaar via een vlag en een rerun, en niet
    # rechtstreeks vanuit de knop zelf.
    _goto = st.session_state.pop("div_goto_section", None)
    if _goto:
        st.session_state["div_section"] = _goto

    _div_section = _section_radio(
        "div_section", ["📝 Dividend toevoegen", "📋 Overzicht", "📅 Kalender"])

    if _div_section == "📝 Dividend toevoegen":
        tickers = [a["ticker"] for a in assets]
        div_names = {a["ticker"]: (a.get("name") or a["ticker"]) for a in assets}
        amap = {a["ticker"]: a for a in assets}
        if not tickers:
            st.warning("Voeg eerst activa toe via 🏢 Activa.")
        else:
            if st.session_state.get("div_added_msg"):
                st.success(st.session_state.pop("div_added_msg"))

            # ── Invulling vanuit de kalender ("boek dit dividend") ───────────
            # Zet de stabiele velden (activum, datum, rekening) klaar VOOR de widgets
            # bestaan; de bedragen lopen via 'div_prefill' en de nonce, net als bij
            # de knop 'Vul lege velden in'.
            _bp = st.session_state.pop("div_book_prefill", None)
            if _bp:
                _accs = db.get_accounts()
                if _bp.get("ticker") in [a["ticker"] for a in assets]:
                    st.session_state["div_stable_tkr"] = _bp["ticker"]
                if _bp.get("account") in _accs:
                    st.session_state["div_stable_acct"] = _bp["account"]
                try:
                    st.session_state["div_stable_date"] = date.fromisoformat(
                        str(_bp["datum"])[:10])
                except (KeyError, TypeError, ValueError):
                    pass
                st.session_state["div_stable_kind"] = "dividend"
                st.session_state["div_book_note"] = _bp.get("_note", "")

            dn = st.session_state.get("div_amt_nonce", 0)
            dk = lambda s: f"div_{s}_{dn}"
            # Stabiele keys (géén nonce): activum/datum/rekening/soort/munt/cash-keuze
            # mogen NIET resetten wanneer 'Vul lege velden in' de bedragvelden ververst
            # — enkel de bedragvelden zelf (A/B/C/D, RV%, eenvoudige bruto/ingehouden)
            # gebruiken de nonce-key, zodat ze via 'pre' opnieuw ingevuld kunnen worden.
            sk = lambda s: f"div_stable_{s}"
            CURS = ["EUR", "USD", "GBP", "CHF"]

            if st.session_state.get("div_book_note"):
                st.info("📅 " + st.session_state.pop("div_book_note")
                        + "  \nKijk de bedragen na en pas aan wat je broker effectief "
                          "afrekende; er is nog niets opgeslagen.")

            # ── Overnemen van een eerder dividend ────────────────────────────
            # Een dividend van hetzelfde aandeel verschilt meestal alleen in datum en
            # bedrag van de vorige keer. Alles opnieuw intikken — rekening, munt,
            # soort, cash-boeking, RV-tarief — is overbodig werk en elke keer opnieuw
            # een kans om je te vergissen. Net als bij de transacties staat dit
            # bewust IN het formulier: een knop die van sectie wisselt, botst met de
            # manier waarop Streamlit widgetwaarden vasthoudt.
            _recent_divs = [d for d in db.get_dividends()[:200]
                            if (d.get("kind") or "dividend") == "dividend"]
            if _recent_divs:
                with st.expander("📄 Overnemen van een eerder dividend"):
                    st.caption(
                        "Vult het formulier hieronder in met de gegevens van het gekozen "
                        "dividend: activum, rekening, munt, RV-tarief, de keten ①-④ en de "
                        "cash-boeking. De datum wordt vandaag en notities worden niet "
                        "overgenomen. Bedragen mag je uiteraard aanpassen — er wordt niets "
                        "opgeslagen tot je onderaan op toevoegen klikt.")
                    _dopts = {}
                    for d in _recent_divs:
                        _dopts[d["id"]] = (
                            f"#{d['id']} · {d['date'][:10]} · "
                            f"{asset_label(d['ticker'], div_names)} · "
                            f"netto {eur(dividend_net_eur(d))} · "
                            f"{d.get('account') or db.DEFAULT_ACCOUNT}")
                    oc1, oc2 = st.columns([3, 1])
                    _opick = oc1.selectbox("Welk dividend?", list(_dopts.keys()),
                                           format_func=lambda i: _dopts.get(i, str(i)),
                                           key="div_dup_pick")
                    with oc2:
                        st.write("")
                        _keep_amt = st.checkbox("Bedragen ook", value=True,
                                                key="div_dup_amt",
                                                help="Uit: enkel activum, rekening, munt en "
                                                     "instellingen worden overgenomen; de "
                                                     "bedragen blijven leeg.")
                    if st.button("📄 Overnemen", key="div_dup_go"):
                        _src = next((d for d in _recent_divs if d["id"] == _opick), None)
                        if _src:
                            _pre = {"rv_pct": 30.0}
                            _rv = _src.get("belgian_rv_amt")
                            _c = _src.get("gross_after_wht")
                            if _rv and _c:
                                # Het effectief toegepaste RV-tarief overnemen (bv.
                                # VVPR-bis 15%) in plaats van blind 30% te zetten.
                                _pre["rv_pct"] = round(_rv / _c * 100, 4)
                            if _keep_amt:
                                _pre.update({"A": _src.get("gross_before_wht"),
                                             "B": _src.get("foreign_wht_amt"),
                                             "C": _src.get("gross_after_wht"),
                                             "D": _src.get("net_received")})
                            # Ook de munt per veld: bij Degiro staat ③ vaak al in
                            # EUR terwijl ① en ② in USD staan.
                            _sf = dividend_chain_fields(_src)
                            _pre["curs"] = {K: _sf[k][1] for K, k in
                                            (("A", "a"), ("B", "b"), ("C", "c"), ("D", "d"))}
                            _cb = {"gross_before": "① Bruto vóór bronbelasting",
                                   "gross_after": "③ Bruto na bronbelasting",
                                   "net": "④ Netto"}.get(_src.get("cash_basis") or "net")
                            if _cb:
                                _pre["cash_basis"] = _cb
                            st.session_state["div_prefill"] = _pre
                            st.session_state["div_book_prefill"] = {
                                "ticker": _src.get("ticker"),
                                "account": _src.get("account") or db.DEFAULT_ACCOUNT,
                                "datum": str(date.today()),
                                "_note": (f"Overgenomen van dividend #{_src['id']} "
                                          f"({_src['date'][:10]} · "
                                          f"{asset_label(_src.get('ticker'), div_names)})."),
                            }
                            st.session_state["div_amt_nonce"] = dn + 1
                            st.rerun()

            _KIND_LBL = {"dividend": "💰 Dividend", "interest": "🏦 Interest",
                         "securities_lending": "🔁 Securities lending"}
            _kinds = list(_KIND_LBL.keys())
            d_kind = st.radio("Soort inkomst", _kinds, horizontal=True, key=sk("kind"),
                              format_func=lambda k: _KIND_LBL[k],
                              help="Dividend telt mee voor de vrijstelling van €833 p.p.; interest en "
                                   "securities lending niet (die hebben hun eigen fiscale regels).")

            # Interest is meestal cash-rekeninginterest (niet aan één specifiek
            # activum gekoppeld); securities lending is dat niet noodzakelijk
            # (kan een vergoeding voor de hele portefeuille zijn). Dividend blijft
            # altijd aan een activum gekoppeld — dat IS letterlijk waarvoor het
            # uitgekeerd wordt.
            if d_kind != "dividend":
                _no_asset = st.checkbox(
                    "Niet gekoppeld aan een specifiek activum (bv. algemene "
                    "cash-rekeninginterest)", value=True, key=sk("no_asset"),
                    help="Standaard aan voor interest/securities lending, aangezien dit meestal "
                         "een algemene rekeningvergoeding is. Vink uit als dit bedrag wél bij één "
                         "specifiek activum hoort (bv. securities-lendingvergoeding voor een "
                         "uitgeleende positie).")
            else:
                _no_asset = False

            cc1, cc2, cc3 = st.columns(3)
            if _no_asset:
                cc1.text_input("Activum", value="— Algemeen (niet gekoppeld) —", disabled=True,
                               key=sk("tkr_disabled"))
                d_ticker = None
            else:
                d_ticker = cc1.selectbox("Activum *", tickers, key=sk("tkr"),
                                         format_func=lambda t: asset_label(t, div_names))
            d_date    = cc2.date_input("Datum *", value=date.today(), min_value=date(2000,1,1), max_value=date.today(), key=sk("date"))
            d_account = cc3.selectbox("Rekening *", db.get_accounts(), key=sk("acct"),
                                      help="De rekening waarop dit bedrag is uitgekeerd. "
                                           "Hetzelfde bedrag op een andere rekening voer je als een aparte lijn in.")
            asset_cur = amap.get(d_ticker, {}).get("currency", "EUR") if d_ticker else "EUR"
            cur_opts  = CURS if asset_cur in CURS else CURS + [asset_cur]

            # ── Uitkering in aandelen (stockdividend / kapitalisatie) ─────────
            # Bv. FCPE-werkgeversfondsen: het dividend van de onderliggende aandelen
            # wordt niet uitbetaald maar als extra deelbewijzen toegekend. Fiscaal is
            # en blijft dit een dividend (RV, €833-vrijstelling), maar er beweegt
            # GEEN cash — de tegenwaarde is een aanwas van stukken, die als een
            # gekoppelde transactie zonder cash-effect wordt geboekt.
            d_stock, d_shares, d_shareval, d_stock_lock = False, None, None, None
            if d_kind == "dividend" and d_ticker:
                d_stock = st.checkbox(
                    "📦 Uitgekeerd in aandelen (aanwas — geen cash)", key=sk("stockdiv"),
                    help="Voor kapitalisaties/stockdividenden (bv. FCPE-fondsen): het bruto "
                         "dividend = aantal toegekende stukken × waarde per stuk. De fiscale "
                         "keten (bronbelasting, RV, €833-vrijstelling) geldt zoals bij elk "
                         "dividend, maar er wordt niets in het cash-grootboek geboekt. "
                         "Tegelijk wordt automatisch een gekoppelde AANKOOP zonder "
                         "cash-effect en zonder TOB aangemaakt, zodat de nieuwe stukken "
                         "met hun brutowaarde als kostbasis in je positie zitten.")
                if d_stock:
                    _lastp = db.get_latest_price(d_ticker)
                    sdc1, sdc2, sdc3 = st.columns(3)
                    d_shares = sdc1.number_input(
                        "Aantal toegekende stukken *", min_value=0.0, step=0.0001,
                        format="%.10g", value=None, key=dk("stk_qty"))
                    d_shareval = sdc2.number_input(
                        f"Waarde per stuk * ({asset_cur})", min_value=0.0, step=0.0001,
                        format="%.10g", value=None, key=dk("stk_val"),
                        help=("De waarde waartegen de stukken zijn toegekend (uit je "
                              "afrekening). Ter info, de laatst gekende koers: "
                              f"{_lastp['price']:g} {_lastp.get('currency') or 'EUR'}."
                              if _lastp else
                              "De waarde waartegen de stukken zijn toegekend (uit je afrekening)."))
                    with sdc3:
                        if st.checkbox("🔒 Nieuwe stukken geblokkeerd", key=sk("stk_lock_chk"),
                                       help="Bij werkgeversplannen zijn ook de aangegroeide "
                                            "stukken vaak nog een tijd geblokkeerd."):
                            d_stock_lock = st.date_input(
                                "🔓 Vrij vanaf", value=date.today(),
                                min_value=date(2000, 1, 1), max_value=date(2100, 12, 31),
                                key=sk("stk_lock_date"))
                    if d_shares and d_shareval:
                        st.caption(f"➡️ Bruto dividend = {d_shares:g} × {d_shareval:g} = "
                                   f"**{asset_cur} {d_shares * d_shareval:,.2f}** — "
                                   "cash-boeking: geen (aanwas van stukken).")

            def _stock_txn_kwargs(fx_override):
                """Bouw de argumenten voor de gekoppelde aanwastransactie (aankoop
                zonder cash, zonder TOB) van een stockdividend. Kostbasis = brutowaarde
                van de toegekende stukken. Geeft None terug (en toont een fout) als er
                geen wisselkoers is — NOOIT stilzwijgend naar koers 1,0 terugvallen."""
                _tot = float(d_shares) * float(d_shareval)
                _fx, _tot_eur = compute_eur(_tot, asset_cur, d_date, fx_override)
                if _fx is None or _tot_eur is None:
                    st.error(f"Geen wisselkoers beschikbaar voor {asset_cur} op {d_date}. "
                             "Vink '💱 Eigen wisselkoers gebruiken' aan en vul de koers in — "
                             "zonder koers zou de kostbasis van de nieuwe stukken fout zijn.")
                    return None
                return {
                    "ticker": d_ticker, "transaction_type": "buy", "date": str(d_date),
                    "quantity": float(d_shares), "price_per_unit": float(d_shareval),
                    "total_amount": _tot, "currency": asset_cur, "tob_tax": 0.0,
                    "notes": "Stockdividend / kapitalisatie in aandelen (automatisch gekoppeld)",
                    "account": d_account, "costs": 0.0, "costs_currency": "EUR",
                    "fx_rate": _fx, "total_amount_eur": _tot_eur, "costs_eur": 0.0,
                    "is_stock_dividend": 1, "fx_manual": int(bool(fx_override)),
                    "lock_until": (str(d_stock_lock) if d_stock_lock else None),
                }

            a_country = (amap.get(d_ticker, {}).get("country") or "BE").upper()
            wht_pct_default = tax_mod.get_wht_rates(tax_mod.year_of(str(d_date))).get(a_country, 0.0)
            is_foreign = a_country != "BE"
            cname = tax_mod.COUNTRY_NAMES.get(a_country, a_country)
            st.caption(f"Vul in wat je weet — lege velden worden automatisch berekend en ingevuld. "
                       f"Land van dit activum: **{cname}**"
                       + (f" (bronbelasting {wht_pct_default:g}%)." if is_foreign else " (geen buitenlandse bronbelasting)."))

            # Prefill (gezet door de aanvul-knop) — nonce zorgt voor verse widgets
            pre = st.session_state.pop("div_prefill", {})
            # Munten uit de prefill (aanvullen of overnemen) vóór de widgets bestaan:
            # een afgeleid ④ bij een ③ in EUR staat zelf ook in EUR.
            for _k, _c in (pre.get("curs") or {}).items():
                if _c and _c in cur_opts:
                    st.session_state[sk(f"{_k}cur_{d_ticker}")] = _c
            rv_pct = st.number_input(
                "🇧🇪 Roerende voorheffing (%)", min_value=0.0, max_value=100.0,
                value=float(pre.get("rv_pct", 30.0)), step=0.5, key=dk("rvpct"),
                help="Belgische roerende voorheffing op dividenden — standaard 30%. Pas aan bij "
                     "een afwijkend tarief (bv. VVPR-bis 15%). Gebruikt om ④ uit ③ te berekenen "
                     "(of omgekeerd) wanneer een van beide leeg is.")

            # Munt-widgets keyen op het activum: bij een ander activum verschijnen
            # verse muntvelden met de juiste standaardmunt.
            def cur_box_t(col, keyname):
                return col.selectbox("Munt", cur_opts, index=cur_opts.index(asset_cur),
                                     key=sk(f"{keyname}_{d_ticker}"), label_visibility="collapsed")

            r1a, r1b = st.columns([3, 1])
            A = r1a.number_input("① Bruto dividend (vóór buitenlandse bronbelasting)",
                                 min_value=0.0, step=0.01, format="%.10g",
                                 value=pre.get("A"), key=dk("A"),
                                 help="Het brutobedrag vóór eender welke inhouding. Enkel invullen "
                                      "bij een BUITENLANDS activum (bv. VS, Nederland, Frankrijk); "
                                      "voor Belgische aandelen laat je dit leeg en start je bij ③.")
            A_cur = cur_box_t(r1b, "Acur")
            r2a, r2b = st.columns([3, 1])
            B = r2a.number_input("② Buitenlandse bronbelasting",
                                 min_value=0.0, step=0.01, format="%.10g",
                                 value=pre.get("B"), key=dk("B"),
                                 help="Wordt automatisch berekend uit ① × het heffingstarief van het "
                                      f"land van het activum ({cname}: {wht_pct_default:g}% — zie ⚙️ "
                                      "Instellingen). Klopt het ingehouden bedrag niet (bv. ander "
                                      "verdragstarief), pas het hier aan.")
            B_cur = cur_box_t(r2b, "Bcur")
            r3a, r3b = st.columns([3, 1])
            C = r3a.number_input("③ Bruto na bronbelasting / vóór Belgische RV",
                                 min_value=0.0, step=0.01, format="%.10g",
                                 value=pre.get("C"), key=dk("C"),
                                 help="Het bedrag waarop de Belgische roerende voorheffing wordt "
                                      "berekend. Voor BELGISCHE aandelen is dit het brutodividend: "
                                      "vul het hier in en laat ① en ② leeg.")
            C_cur = cur_box_t(r3b, "Ccur")
            r4a, r4b = st.columns([3, 1])
            D = r4a.number_input("④ Netto dividend (na alle voorheffingen)",
                                 min_value=0.0, step=0.01, format="%.10g",
                                 value=pre.get("D"), key=dk("D"),
                                 help="Wat er uiteindelijk overblijft na ALLE belastingen: eventuele "
                                      "buitenlandse bronbelasting én de Belgische roerende voorheffing. "
                                      "Dit is doorgaans wat je broker daadwerkelijk uitkeert.")
            D_cur = cur_box_t(r4b, "Dcur")
            notes = st.text_area("Notities (optioneel)", height=60, key=dk("d_notes"))

            # Eén eigen koers voor de hele lijn. De velden ①-④ kunnen elk een eigen
            # munt hebben, maar in de praktijk gaat het om één vreemde munt die je
            # broker tegen één koers omrekent; die koers geldt dan voor elk veld dat
            # niet al in euro staat.
            _fx_curs = sorted({c for c, v in ((A_cur, A), (B_cur, B), (C_cur, C), (D_cur, D))
                               if v is not None and c != "EUR"})
            d_fx_manual, d_fx_override = 0, None
            if _fx_curs:
                if len(_fx_curs) > 1:
                    st.warning("⚠️ Je gebruikt meer dan één vreemde munt in deze keten "
                               f"({', '.join(_fx_curs)}). Eén eigen koers kan er maar voor "
                               "één gelden — voer zulke gevallen beter als aparte lijnen in, "
                               "of laat de marktkoersen hun werk doen.")
                else:
                    d_fx_manual, d_fx_override = _div_fx_widget(
                        _fx_curs[0], d_date, key_prefix=dk("d"), context="deze keten")

            # Keten aanvullen met de tarieven (land + RV%)
            # Stockdividend: is de keten leeg, veranker ze dan op stukken × waarde
            # (bij een buitenlands activum als ① bruto, anders als ③).
            if d_stock and d_shares and d_shareval and all(v is None for v in (A, B, C, D)):
                _anchor = round(float(d_shares) * float(d_shareval), 2)
                if is_foreign:
                    A = _anchor
                else:
                    C = _anchor
                st.caption(f"📦 Keten verankerd op de aandelenuitkering: "
                           f"{'①' if is_foreign else '③'} = {d_shares:g} × {d_shareval:g} "
                           f"= {asset_cur} {_anchor:,.2f}.")
            res = resolve_div_chain(
                {"a": (A, A_cur), "b": (B, B_cur), "c": (C, C_cur), "d": (D, D_cur)},
                d_date, fx_override=(d_fx_override if d_fx_manual else None),
                rv_rate=(rv_pct / 100.0),
                wht_rate=(wht_pct_default / 100.0) if (is_foreign and d_kind == "dividend") else 0.0)
            rA, rB, rC, rD, rRV = res["a"], res["b"], res["c"], res["d"], res["rv"]
            rcur = res["cur"]
            def _f(k):
                v = res.get(k)
                return "—" if v is None else f"{rcur.get(k) or ''} {v:,.2f}"
            st.markdown(
                f"**Afgeleide keten:** ① {_f('a')}  →  ② bronbelasting {_f('b')}  →  "
                f"③ {_f('c')}  →  🇧🇪 RV {_f('rv')}  →  ④ netto {_f('d')}")
            if res["error"]:
                st.error("⚠️ " + res["error"])
            elif res["mixed"]:
                _X = res["foreign_cur"]
                _src_txt = {"eigen": "je eigen koers",
                            "afgeleid": "de koers die je broker gebruikte, afgeleid uit je bedragen",
                            "markt": "de marktkoers van die dag"}[res["fx_source"]]
                st.caption(f"💱 Gemengde munten ({_X} en EUR): de keten is in EUR "
                           f"nagerekend met {_src_txt}: 1 {_X} = {res['fx']:.6g} EUR.")
            for _w in res["warnings"]:
                st.warning("⚠️ " + _w)

            # Omgekeerde controle (④ → ③ → ② → ①) met tolerantie voor afronding
            filled = [v for v in (A, B, C, D) if v is not None]
            if len(filled) >= 2:
                issues = res["issues"]
                if issues:
                    for i in issues:
                        st.warning("⚠️ Controle (④→③→②→①): " + i)
                else:
                    st.caption("✅ Omgekeerde controle (④→③→②→①) klopt binnen de afrondingstolerantie (± €0,02).")

            bc1, bc2 = st.columns([1, 2])
            if bc1.button("🪄 Vul lege velden in", key=dk("fill"),
                          help="Zet de automatisch berekende bedragen in de lege invoervelden, "
                               "zodat je ze kunt nakijken en zo nodig aanpassen vóór het opslaan."):
                st.session_state["div_prefill"] = {
                    "A": rA, "B": rB, "C": rC, "D": rD, "rv_pct": rv_pct,
                    "curs": {"A": rcur.get("a"), "B": rcur.get("b"),
                             "C": rcur.get("c"), "D": rcur.get("d")},
                    "cash_basis": st.session_state.get(sk("cashbasis"), "④ Netto"),
                }
                st.session_state["div_amt_nonce"] = dn + 1
                st.rerun()

            if d_stock:
                cash_choice = "📦 Geen (uitkering in aandelen)"
                bc2.caption("💶 **Cash-boeking: geen** — dit dividend wordt in aandelen "
                            "uitgekeerd; er beweegt niets in het cash-grootboek. De "
                            "tegenwaarde wordt als aanwastransactie geboekt.")
            else:
                cash_choice = bc2.radio(
                    "Cash-boeking op basis van", ["④ Netto", "③ Bruto na bronbelasting", "① Bruto vóór bronbelasting"],
                    horizontal=True, key=sk("cashbasis"),
                    index=["④ Netto", "③ Bruto na bronbelasting", "① Bruto vóór bronbelasting"].index(pre["cash_basis"]) if pre.get("cash_basis") in ("④ Netto", "③ Bruto na bronbelasting", "① Bruto vóór bronbelasting") else 0,
                    help="Welk bedrag als dividend in het cash-grootboek (💶 Cash) geboekt wordt. "
                         "Standaard het netto (④) — wat je broker effectief stort. Kies ③ of ① als je "
                         "broker bruto uitkeert en de belasting later apart afhoudt. Er kan er maar één "
                         "gekozen worden.")

            if st.button("✅ Dividend toevoegen", type="primary", key=dk("d_submit")):
                if d_stock:
                    _cbk = "none"
                elif cash_choice.startswith("①"):
                    _cbk = "gross_before"
                elif cash_choice.startswith("③"):
                    _cbk = "gross_after"
                else:
                    _cbk = "net"
                cols = None if res["error"] else dividend_amount_columns(res, _cbk)
                if d_stock and (not d_shares or not d_shareval):
                    st.error("Vul het aantal toegekende stukken én de waarde per stuk in.")
                elif res["error"]:
                    st.error(res["error"])
                elif cols is None:
                    st.error("Geef minstens een bruto- én een nettowaarde in (of voldoende velden om ze te berekenen).")
                else:
                    net_eur = cols["net_eur"]
                    # Elk veld in zijn eigen munt, EUR-bedragen en cash-boeking: één
                    # gedeelde functie (ook voor de tabel en de herberekening).
                    details = {k: cols[k] for k in (
                        "gross_before_wht", "gross_before_wht_cur", "foreign_wht_amt",
                        "foreign_wht_cur", "gross_after_wht", "gross_after_wht_cur",
                        "belgian_rv_amt", "net_received", "net_received_cur",
                        "net_eur", "cash_basis", "cash_eur")}
                    details["kind"] = d_kind
                    _own = res["fx_source"] == "eigen"
                    _div_kwargs = dict(
                        ticker=d_ticker, date=str(d_date), gross_amount=cols["gross_amount"],
                        withholding_tax=cols["withholding_tax"], currency=cols["currency"],
                        notes=notes or None,
                        fx_rate=cols["fx_rate"], gross_eur=cols["gross_eur"],
                        withholding_eur=cols["withholding_eur"],
                        foreign_wht_withheld=cols["foreign_wht_withheld"],
                        belgian_rv_withheld=db.rv_withheld_from_cash(_cbk, rRV),
                        account=d_account, details=details,
                        fx_manual=int(_own))
                    if d_stock:
                        details["paid_in_shares"] = 1
                        details["shares_received"] = float(d_shares)
                        _stk_fx_ov = d_fx_override if (d_fx_manual and asset_cur in _fx_curs) else None
                        _txn_kwargs = _stock_txn_kwargs(_stk_fx_ov)
                        if _txn_kwargs is None:
                            st.stop()
                        db.add_stock_dividend(_txn_kwargs, _div_kwargs)
                    else:
                        db.add_dividend(**_div_kwargs)
                    clear_cache()
                    st.session_state["div_amt_nonce"] = dn + 1
                    _lbl = d_ticker or "algemeen (niet gekoppeld)"
                    if d_stock:
                        st.session_state["div_added_msg"] = (
                            f"✅ Stockdividend voor {_lbl} op {d_account} toegevoegd: "
                            f"{d_shares:g} stuk(s) à {asset_cur} {d_shareval:g} "
                            f"(netto ≈ {eur(net_eur)}) — geen cash-boeking, wel een gekoppelde "
                            "aanwastransactie (zonder cash en zonder TOB).")
                    else:
                        st.session_state["div_added_msg"] = (
                            f"✅ Dividend voor {_lbl} op {d_account} toegevoegd (netto ≈ {eur(net_eur)}; "
                            f"cash-boeking: {cash_choice}).")
                    st.rerun()

    elif _div_section == "📅 Kalender":
        _calendar_section(assets)

    else:  # 📋 Overzicht
        st.session_state.pop("edit_div", None)  # oude bewerkstaat opruimen
        fcol1, fcol2 = st.columns(2)
        f_year = fcol1.selectbox("Jaar:", ["Alle"] + [str(y) for y in range(datetime.now().year, 2019, -1)],
                                 key="div_year")
        f_acct = fcol2.selectbox("Rekening:", ["Alle rekeningen"] + db.get_accounts(), key="div_acct")
        divs = db.get_dividends(
            year=int(f_year) if f_year != "Alle" else None,
            account=(f_acct if f_acct != "Alle rekeningen" else None))

        for _n in st.session_state.pop("div_save_notes", None) or []:
            st.warning("⚠️ Opgeslagen, maar kijk dit na — " + _n)
        if not divs:
            st.info("Geen dividenden gevonden.")
            return

        # Geen eigen berekening: dit zijn dezelfde functies als overal elders.
        _geur, _neur = dividend_gross_eur, dividend_net_eur
        total_gross = sum(_geur(d) for d in divs)
        total_net   = sum(_neur(d) for d in divs)
        total_wh    = total_gross - total_net

        c1, c2, c3 = st.columns(3)
        c1.metric("Bruto (EUR)", eur(total_gross))
        c2.metric("Ingehouden voorheffingen", eur(total_wh))
        c3.metric("Netto ontvangen", eur(total_net))

        # Fiscaal recupereerbaar (833-vrijstelling + FBB) voor de huidige selectie
        _acc = (f_acct if f_acct != "Alle rekeningen" else None)
        _ben = tax_mod.dividend_tax_benefit(int(f_year) if f_year != "Alle" else None, _acc)
        if _ben["total_benefit"] > 0:
            st.success(f"💡 Fiscaal recupereerbaar via de aangifte: **{eur(_ben['total_benefit'])}** "
                       f"(RV-vrijstelling {eur(_ben['total_reclaimable_rv'])}"
                       + (f" + FBB {eur(_ben['total_fbb'])}" if _ben["total_fbb"] else "")
                       + "). Volledige uitwerking op de **🧾 Belgische Belasting**-pagina.")

        # Netto per rekening (EUR) — handig wanneer eenzelfde activum op meerdere rekeningen uitkeert
        if f_acct == "Alle rekeningen":
            per_acct = {}
            for d in divs:
                a = d.get("account") or db.DEFAULT_ACCOUNT
                per_acct[a] = per_acct.get(a, 0.0) + _neur(d)
            if len(per_acct) > 1:
                st.caption("**Netto per rekening:** " +
                           "  ·  ".join(f"{a}: {eur(v)}" for a, v in sorted(per_acct.items())))
        st.divider()

        names_map = asset_name_map()
        a_by_tk   = {a["ticker"]: a for a in db.get_assets()}
        CASH_LBL  = {"net": "④ Netto", "gross_after": "③ Bruto na", "gross_before": "① Bruto vóór",
                     "none": "📦 In aandelen (geen cash)"}
        CASH_KEY  = {v: k for k, v in CASH_LBL.items()}
        KIND_LBL  = {"dividend": "Dividend", "interest": "Interest", "securities_lending": "Securities lending"}
        KIND_KEY  = {v: k for k, v in KIND_LBL.items()}
        accounts_all = db.get_accounts()
        rows = []
        # De bedragen ①-④ en de RV staan elk met hun EIGEN munt in de cel
        # ("8.45 USD", "6.64 EUR"): een lijn kan ① en ② in USD hebben en ③ en ④ in
        # EUR. Eén kolom 'Munt' voor de hele lijn deed alsof alles in dezelfde munt
        # stond — en bij opslaan werden alle velden ook effectief in die munt gezet.
        for d in divs:
            _f = dividend_chain_fields(d)
            _net = d.get("net_received")
            if _net is None:
                _net = round(d["gross_amount"] - d["withholding_tax"], 2)
            rows.append({
                "ID":       d["id"],
                "Datum":    d["date"][:10],
                "Activum":  asset_label(d["ticker"], names_map),
                "Soort":    KIND_LBL.get(d.get("kind") or "dividend", "Dividend"),
                "Rekening": d.get("account") or db.DEFAULT_ACCOUNT,
                "① Bruto":  _amt_txt(d.get("gross_before_wht"), _f["a"][1]),
                "② Bronbel.": _amt_txt(d.get("foreign_wht_amt"), _f["b"][1]),
                "③ Na bronbel.": _amt_txt(d.get("gross_after_wht"), _f["c"][1]),
                "🇧🇪 RV":   _amt_txt(d.get("belgian_rv_amt"),
                                     db.dividend_field_cur(d, "belgian_rv_amt")),
                "④ Netto":  _amt_txt(_net, _f["d"][1]),
                "FX-koers": round(float(d.get("fx_rate") or 1.0), 6),
                "FX eigen": bool(d.get("fx_manual")),
                "Cash":     CASH_LBL.get(d.get("cash_basis") or "net", "④ Netto"),
                "🇧🇪 RV ingeh.": bool(d.get("belgian_rv_withheld")),
                "Netto €":  round(_neur(d), 2),
                "🔒 Handmatig": bool(d.get("manual_override")),
                "Notities": d.get("notes") or "",
            })
        cc = st.column_config
        CUR_OPTS = sorted({"EUR", "USD", "GBP", "CHF"}
                          | {(a.get("currency") or "EUR").upper() for a in a_by_tk.values()}
                          | {(d.get("currency") or "EUR").upper() for d in divs})
        _amt_help = (" Typ het bedrag met zijn munt, bv. `8.45 USD` of `6,64 EUR`. "
                     "Zonder munt blijft de munt van de cel behouden.")
        edited = st.data_editor(
            pd.DataFrame(rows), width="stretch", hide_index=True, key="div_editor",
            num_rows="fixed",
            column_config={
                "ID":            cc.NumberColumn(disabled=True, format="%d", width="small",
                                                 help="Uniek dividend-ID — handig om een lijn te selecteren voor verwijdering."),
                "Datum":         cc.TextColumn(help="JJJJ-MM-DD"),
                "Activum":       cc.TextColumn(disabled=True),
                "Soort":         cc.SelectboxColumn(options=list(KIND_LBL.values()),
                                                    help="Dividend telt mee voor de 833-vrijstelling; "
                                                         "interest en securities lending niet."),
                "Rekening":      cc.SelectboxColumn(options=accounts_all),
                "① Bruto":       cc.TextColumn(
                    help="Bruto vóór buitenlandse bronbelasting (enkel buitenlandse aandelen)."
                         + _amt_help),
                "② Bronbel.":    cc.TextColumn(
                    help="Laat leeg om automatisch te berekenen uit het land." + _amt_help),
                "③ Na bronbel.": cc.TextColumn(
                    help="Grondslag Belgische RV. Voor Belgische aandelen begin je hier. "
                         "Rekende je broker zelf om naar EUR, typ dan het EUR-bedrag: de "
                         "app leidt er de koers van je broker uit af." + _amt_help),
                "🇧🇪 RV":        cc.TextColumn(disabled=True,
                                               help="Belgische roerende voorheffing (berekend, "
                                                    "in de munt van ③)."),
                "④ Netto":       cc.TextColumn(
                    help="Laat leeg om automatisch te berekenen (③ × (1 − RV%))." + _amt_help),
                "FX-koers":      cc.NumberColumn(
                    format="%.10g",
                    help="1 eenheid van de vreemde munt van deze lijn in EUR. Staan ① en ② in "
                         "vreemde munt en ③ in EUR, dan is dit de koers die je broker "
                         "gebruikte (③ ÷ (① − ②)). Vink 'FX eigen' aan om je EIGEN koers "
                         "te bewaren; ze wordt dan nooit overschreven door een herberekening "
                         "met de marktkoers."),
                "FX eigen":      cc.CheckboxColumn(
                    help="Aan = de koers hiernaast is JOUW koers en blijft voorgoed bij deze "
                         "lijn. Pas je de koers aan, dan wordt dit vinkje automatisch gezet. "
                         "Vink af om weer met de historische marktkoers (of de uit je "
                         "bedragen afgeleide brokerkoers) te rekenen."),
                "Cash":          cc.SelectboxColumn(options=list(CASH_LBL.values()),
                                                    help="Welk veld naar het cash-grootboek gaat."),
                "🇧🇪 RV ingeh.": cc.CheckboxColumn(
                    help="Is er WERKELIJK Belgische roerende voorheffing afgehouden? "
                         "Standaard afgeleid uit de cash-boeking hiernaast: kwam het bruto "
                         "(③ of ①) op je rekening, dan hield niemand iets in — zoals bij een "
                         "Frans FCPE via Amundi. Dit bepaalt of het dividend in de aangifte "
                         "bij de TERUG TE VORDEREN voorheffing komt of bij de ZELF AAN TE "
                         "GEVEN inkomsten (30% verschuldigd). Vink zelf aan wanneer je broker "
                         "bruto uitkeert en de voorheffing pas later apart afhoudt; de lijn "
                         "wordt dan als handmatig gecorrigeerd (🔒) gemarkeerd."),
                "Netto €":       cc.NumberColumn(disabled=True, format="%.10g"),
                "🔒 Handmatig":  cc.CheckboxColumn(
                    help="Deze lijn is door jou handmatig gecorrigeerd. De knop 'keten "
                         "herberekenen' laat ze dan met rust. Wordt automatisch aangevinkt zodra "
                         "je een bedrag (①-④) aanpast; vink af om de lijn weer automatisch te "
                         "laten herberekenen."),
                "Notities":      cc.TextColumn(),
            })
        st.caption("✏️ Bewerk rechtstreeks in de tabel. Elk bedrag staat met zijn eigen munt "
                   "(bv. `8.45 USD`); typ je een bedrag zonder munt, dan blijft de munt van de "
                   "cel behouden. Laat ② en ④ leeg om ze automatisch te laten berekenen "
                   "(bronbelasting uit het land van het activum, RV uit de instellingen). "
                   "De keten, RV, EUR-bedragen en cash-boeking worden bij het opslaan "
                   "herberekend en gecontroleerd.")

        _rvrate = float(db.get_setting("withholding_tax_rate", "0.30"))
        _AMT_COLS = (("a", "① Bruto"), ("b", "② Bronbel."), ("c", "③ Na bronbel."),
                     ("d", "④ Netto"))
        if st.button("💾 Wijzigingen opslaan", type="primary", key="div_save_inline"):
            n_upd, problems, notes_out = 0, [], []
            try:
                for i, d in enumerate(divs):
                    r = edited.iloc[i]
                    orig = rows[i]
                    if all(_cell_eq(r[k] if r[k] != "" else None,
                                    orig[k] if orig[k] != "" else None)
                           for k in ("Datum", "Soort", "Rekening", "① Bruto", "② Bronbel.",
                                     "③ Na bronbel.", "④ Netto", "Cash", "🇧🇪 RV ingeh.",
                                     "Notities", "🔒 Handmatig", "FX-koers", "FX eigen")):
                        continue
                    nd = _date_or_none(str(r["Datum"]))
                    if nd is None:
                        problems.append(f"#{d['id']}: datum '{r['Datum']}' ongeldig (JJJJ-MM-DD).")
                        continue
                    # Bedragen met hun munt uit de cellen lezen
                    stored = dividend_chain_fields(d)
                    fields, bad = {}, None
                    for k, col in _AMT_COLS:
                        try:
                            v, c = _parse_amt(r[col], stored[k][1])
                        except ValueError as exc:
                            bad = f"{col}: {exc}"
                            break
                        if c not in CUR_OPTS:
                            bad = f"{col}: onbekende munt '{c}'"
                            break
                        fields[k] = (v, c)
                    if bad:
                        problems.append(f"#{d['id']}: {bad} — niet opgeslagen.")
                        continue
                    kind   = KIND_KEY.get(str(r["Soort"]), "dividend")
                    # Tarieven toepassen: bronbelasting uit het land, RV uit de instellingen
                    ctry = (a_by_tk.get(d["ticker"], {}).get("country") or "BE").upper()
                    _wht = (tax_mod.get_wht_rate(ctry, tax_mod.year_of(d["date"]))
                            if (kind == "dividend" and ctry != "BE") else 0.0)

                    # ── Wisselkoers ──────────────────────────────────────────
                    # Zelf ingevulde koers (of 'FX eigen' aangevinkt) = die van je broker:
                    # die blijft bij de lijn en wordt nooit door de marktkoers vervangen.
                    _foreign = {c for v, c in fields.values() if v is not None and c != "EUR"}
                    fx_edited = not _cell_eq(r["FX-koers"], orig["FX-koers"])
                    fx_man = int(bool(r["FX eigen"]) or fx_edited)
                    fx_ov = None
                    if fx_man and _foreign:
                        try:
                            fx_ov = float(r["FX-koers"])
                        except (TypeError, ValueError):
                            fx_ov = None
                        if not fx_ov or fx_ov <= 0:
                            problems.append(f"#{d['id']}: 'FX eigen' staat aan maar de FX-koers "
                                            "is leeg of 0.")
                            continue
                    if not _foreign:
                        fx_man, fx_ov = 0, None

                    res = resolve_div_chain(fields, nd, fx_override=fx_ov,
                                            rv_rate=_rvrate, wht_rate=_wht)
                    if res["error"]:
                        problems.append(f"#{d['id']}: {res['error']} — niet opgeslagen.")
                        continue
                    if res["issues"]:
                        _hint = (" Bij gemengde munten volgt de koers anders uit je bedragen: "
                                 "vink 'FX eigen' af, of pas ③ aan."
                                 if (res["mixed"] and res["fx_source"] == "eigen") else "")
                        problems.append(f"#{d['id']}: " + "; ".join(res["issues"])
                                        + " — niet opgeslagen." + _hint)
                        continue
                    cbk = CASH_KEY.get(str(r["Cash"]), "net")
                    cols = dividend_amount_columns(res, cbk)
                    if cols is None:
                        problems.append(f"#{d['id']}: minstens een bruto- en nettowaarde nodig.")
                        continue
                    for _w in res["warnings"]:
                        notes_out.append(f"#{d['id']}: {_w}")
                    rRV = res["rv"]
                    # Is er ECHT Belgische RV ingehouden? Standaard uit de cash-boeking;
                    # heb je het vinkje zelf omgezet, dan telt jouw keuze. Zonder RV in
                    # de keten kan het vinkje niet aan staan — er is dan niets om in te
                    # houden, en een 'ja' zou een onbestaand bedrag terugvorderbaar maken.
                    _rv_flag_edited = not _cell_eq(bool(r["🇧🇪 RV ingeh."]),
                                                   bool(orig["🇧🇪 RV ingeh."]))
                    if _rv_flag_edited:
                        rv_flag = (1 if (bool(r["🇧🇪 RV ingeh."]) and rRV and rRV > 0.005)
                                   else 0)
                    else:
                        rv_flag = db.rv_withheld_from_cash(cbk, rRV)
                    _amt_changed = any(
                        not _cell_eq(fields[k][0], stored[k][0])
                        or (fields[k][0] is not None and fields[k][1] != stored[k][1])
                        for k, _ in _AMT_COLS)
                    db.update_dividend(
                        d["id"], date=str(nd), account=str(r["Rekening"]),
                        notes=(str(r["Notities"]) or None) if not pd.isna(r["Notities"]) else None,
                        **cols,
                        fx_manual=fx_man,
                        belgian_rv_withheld=rv_flag, kind=kind,
                        # Bedragen zelf aangepast? Dan is dit een HANDMATIGE CORRECTIE en
                        # laat de knop 'keten herberekenen' deze lijn voortaan met rust.
                        # (Enkel de datum/rekening/notities wijzigen telt niet als correctie.)
                        manual_override=1 if (_rv_flag_edited or _amt_changed)
                        else (1 if bool(r["🔒 Handmatig"]) else 0))
                    n_upd += 1
            except Exception as exc:
                problems.append(f"Onverwachte fout: {exc}")
            for p in problems:
                st.warning("⚠️ " + p)
            if n_upd:
                clear_cache()
                # Waarschuwingen (geen fouten) overleven de herlading
                st.session_state["div_save_notes"] = notes_out
                st.success(f"✅ {n_upd} lijn(en) bijgewerkt.")
                st.rerun()
            elif not problems:
                st.info("Geen wijzigingen gevonden.")

        # ── Keten herberekenen: eerst tonen wát er zou wijzigen, dan pas uitvoeren ──
        st.divider()
        st.markdown("#### 🔄 Keten herberekenen")
        st.caption("Herbouwt de keten vanaf ① bruto met de bronbelasting van het **land** van het "
                   "activum **en van het jaar van het dividend**, plus de RV uit de instellingen "
                   "(inclusief EUR-bedragen en cash-boeking). Lijnen die al kloppen blijven "
                   "ongemoeid. **Handmatig gecorrigeerde lijnen (🔒) worden standaard niet "
                   "aangeraakt** — je ziet hieronder eerst wat er precies zou wijzigen.  \n"
                   "💱 **Lijnen met een eigen wisselkoers behouden jouw koers**: enkel de "
                   "bedragen en hun EUR-tegenwaarde worden herrekend, de koers zelf blijft "
                   "staan zoals je broker ze afrekende.  \n"
                   "🔀 **Lijnen met gemengde munten** (bv. ① en ② in USD, ③ in EUR) houden "
                   "①-③ zoals ingevoerd — ③ in EUR is wat je broker werkelijk crediteerde. "
                   "Enkel ④, de RV en de EUR-bedragen worden herrekend.")

        _n_manual = sum(1 for d in divs
                        if d.get("manual_override") and (d.get("kind") or "dividend") == "dividend")
        RC_SAFE = "🔒 Handmatig gecorrigeerde lijnen overslaan (aanbevolen)"
        RC_ALL  = "⚠️ Ook handmatig gecorrigeerde lijnen overschrijven"
        rc_scope = st.radio("Bereik", [RC_SAFE, RC_ALL], key="div_rc_scope",
                            index=0, label_visibility="collapsed",
                            help="Bij 'overschrijven' worden ook je eigen correcties vervangen door "
                                 "de theoretisch berekende waarden. Dat kan zinvol zijn na een "
                                 "tariefcorrectie, maar je verliest dan de handmatige waarden.")
        _incl = rc_scope == RC_ALL
        if _n_manual:
            st.caption(f"🔒 **{_n_manual}** lijn(en) staan als handmatig gecorrigeerd gemarkeerd."
                       + ("  Die worden nu **wél** overschreven." if _incl
                          else "  Die blijven ongemoeid."))

        _preview = _recompute_dividend_chain(divs, _rvrate, include_manual=_incl, dry_run=True)
        if not _preview:
            st.success("✅ Alle lijnen kloppen al met de tarieven — er valt niets te herberekenen.")
        else:
            _dnet = sum((c["nieuw_netto_eur"] or 0) - (c["oud_netto_eur"] or 0) for c in _preview)
            _nman = sum(1 for c in _preview if c["handmatig"])
            st.warning(f"**{len(_preview)} lijn(en)** zouden wijzigen"
                       + (f", waarvan **{_nman} handmatig gecorrigeerd**" if _nman else "")
                       + f". Impact op het totale netto: **{eur(_dnet)}**.")
            show_df(pd.DataFrame([{
                "": ("🔒" if c["handmatig"] else "") + ("💱" if c.get("eigen_fx") else ""),
                "ID":        c["id"],
                "Datum":     c["datum"],
                "Activum":   asset_label(c["ticker"], names_map),
                "Land/jaar": f"{c['land']} {c['jaar']} ({c['wht_pct']:g}%)",
                "② Bronbel. nu":  _amt_txt(c["oud_wht"], c["oud_wht_cur"]),
                "② wordt":        _amt_txt(c["nieuw_wht"], c["nieuw_wht_cur"]),
                "④ Netto nu":     _amt_txt(c["oud_netto"], c["oud_netto_cur"]),
                "④ wordt":        _amt_txt(c["nieuw_netto"], c["nieuw_netto_cur"]),
                "Δ netto €":      (c["nieuw_netto_eur"] or 0) - (c["oud_netto_eur"] or 0),
            } for c in _preview]), width="stretch", hide_index=True, column_config={
                "ID":            st.column_config.NumberColumn(format="%d", width="small"),
                "Δ netto €":     st.column_config.NumberColumn(format="€ %+.10g"),
            })
            _neigen = sum(1 for c in _preview if c.get("eigen_fx"))
            if _neigen:
                st.caption(f"💱 **{_neigen}** lijn(en) hebben een eigen wisselkoers. Die koers "
                           "blijft behouden; enkel de bedragen en hun EUR-tegenwaarde worden "
                           "herrekend.")
            _conf_lbl = ("Ja, overschrijf ook mijn handmatige correcties" if (_incl and _nman)
                         else "Ja, voer deze herberekening uit")
            # Zelfde valkuil als bij de TOB: een widget-key mag niet overschreven worden
            # nadat de widget is aangemaakt. Nonce in de key i.p.v. de waarde resetten.
            _divn = st.session_state.get("div_rc_nonce", 0)
            if st.checkbox(_conf_lbl, key=f"div_rc_confirm_{_divn}"):
                if st.button("🔄 Herberekening uitvoeren", type="primary", key="div_recompute"):
                    done = _recompute_dividend_chain(divs, _rvrate, include_manual=_incl)
                    clear_cache()
                    st.session_state["div_rc_nonce"] = _divn + 1   # geen widget-key
                    st.success(f"✅ {len(done)} lijn(en) herberekend.")
                    st.rerun()

        # Verwijderen (meerdere tegelijk, met bevestiging)
        st.divider()
        del_opts = {d["id"]: f"#{d['id']} · {d['date'][:10]} · {asset_label(d['ticker'], names_map)} "
                             f"· netto {eur(_neur(d))}"
                             + (" · 📦 met gekoppelde aanwastransactie" if d.get("linked_txn_id") else "")
                    for d in divs}
        if any(d.get("linked_txn_id") for d in divs):
            st.caption("📦 Bij een stockdividend verdwijnt de automatisch aangemaakte "
                       "aanwastransactie mee — anders blijven er stukken in je positie "
                       "staan waarvan de aanleiding weg is.")
        multiselect_delete("confirm_del_div", del_opts,
                           lambda i, group=None: db.delete_dividend(i, group=group),
                           noun="dividend")
