"""
market_data.py — yfinance wrapper met in-memory cache
Haalt koersen, wisselkoersen (actueel + historisch) en basisbedrijfsinfo op.
"""
import time
import logging
import threading
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import yfinance as yf

import fcpe_pricing as fcpe

logger = logging.getLogger(__name__)

# ── In-memory cache (5 minuten TTL) ─────────────────────────────────────────
_CACHE: dict[str, tuple[float, float, str]] = {}  # ticker -> (epoch, price, currency)
CACHE_TTL = 300  # seconden

# Aparte cache voor historische reeksen (1 uur TTL)
_HIST_CACHE: dict[str, tuple[float, object]] = {}
HIST_TTL = 3600


def _cached(ticker: str) -> tuple[float, str] | tuple[None, None]:
    entry = _CACHE.get(ticker)
    if entry and (time.time() - entry[0]) < CACHE_TTL:
        return entry[1], entry[2]
    return None, None


def _store(ticker: str, price: float, currency: str):
    _CACHE[ticker] = (time.time(), price, currency)


# ── Internetstoring herkennen ────────────────────────────────────────────────
# "Geen koers" kan twee dingen betekenen: dit effect staat nergens genoteerd, of er is
# op dit moment geen internet. Enkel het eerste zegt iets over het activum. Zonder dat
# onderscheid duwt een storing van een uur ELK activum over de faalgrens, waarna de
# koersophaling ook na het herstel gestopt blijft.
_NET_HOSTS = ("query1.finance.yahoo.com", "live.euronext.com", "api.onvista.de")
_NET_TTL = 60        # zo lang (s) geldt een vaststelling "geen internet"
_NET_OK_TTL = 120    # zo lang (s) geldt een vaststelling "internet werkt"
_NET_STATE = {"ts": 0.0, "ok": True}
_NET_LOCK = threading.Lock()


def _net_mark_ok():
    _NET_STATE.update(ts=time.time(), ok=True)


def _net_known_offline() -> bool:
    """Werd zonet vastgesteld dat er geen internet is? Doet zelf geen netwerkcall."""
    return not _NET_STATE["ok"] and (time.time() - _NET_STATE["ts"]) < _NET_TTL


def _internet_ok() -> bool:
    """Is minstens een van de koersbronnen bereikbaar? Kort gecachet, zodat acht
    parallelle ophalingen samen maar een keer controleren."""
    with _NET_LOCK:
        age = time.time() - _NET_STATE["ts"]
        if age < (_NET_OK_TTL if _NET_STATE["ok"] else _NET_TTL):
            return _NET_STATE["ok"]
        import socket
        ok = False
        for host in _NET_HOSTS:
            try:
                socket.create_connection((host, 443), timeout=3).close()
                ok = True
                break
            except OSError:
                continue
        if not ok:
            logger.warning("Geen enkele koersbron bereikbaar (internetstoring?) — koersen "
                           "worden niet ververst en de faaltellers blijven ongemoeid.")
        _NET_STATE.update(ts=time.time(), ok=ok)
        return ok


def reset_fetch_state():
    """Vergeet alle tijdelijke 'niet proberen'-toestanden, zodat de volgende ophaling
    echt alles opnieuw probeert (knop 'Ververs prijzen')."""
    _CACHE.clear()
    _FAIL_CACHE.clear()
    _FX_FAIL.clear()
    _GIVEN_UP_LOGGED.clear()
    _NET_STATE.update(ts=0.0, ok=True)


def _manual_fallback(ticker: str) -> dict | None:
    """Handmatige koers als laatste redmiddel, behalve tijdens een internetstoring als er
    een eerder opgehaalde koers is: een handmatige koers van maanden geleden mag de koers
    van vanmorgen niet verdringen. De oproeper valt dan terug op die laatste koers."""
    try:
        import database as _db
        mp = _db.get_manual_price(ticker)
        if mp and _net_known_offline() and _db.get_latest_price(ticker):
            return None
        return mp
    except Exception:
        return None


# ── Afgeleide koers (FCPE/werkgeversfondsen) ─────────────────────────────────
# Effecten zonder eigen publieke notering (bv. ENGIE Link Classic/Liberty/Multiple
# via Amundi — QS-ISIN's die op geen enkele koersbron staan) waarvan de waarde een
# formule op een ONDERLIGGEND activum is:
#   koers = basis + multiplicator × (koers onderliggend − referentiekoers)
# optioneel met een ondergrens op 'basis' (kapitaalgarantie van hefboomfondsen).
# 1:1-fondsen: basis 0, multiplicator 1, referentie 0 → exact de onderliggende koers.
# Maximale ketendiepte: een afgeleid activum mag op zijn beurt naar een afgeleid
# activum verwijzen, maar na 3 stappen stoppen we — dat vangt ook circulaire
# verwijzingen af zonder dat er iets kan blijven hangen.
_DERIVED_MAX_DEPTH = 3


def _derived_cfg(ticker: str) -> dict | None:
    try:
        import database as _db
        return _db.get_derived_pricing(ticker)
    except Exception:
        return None


def derived_value(underlying_price: float, cfg: dict) -> float:
    """Pas de afgeleide-koersformule toe op de koers van de onderliggende waarde."""
    base = float(cfg.get("base") or 0.0)
    mult = float(cfg.get("multiplier") if cfg.get("multiplier") is not None else 1.0)
    ref  = float(cfg.get("ref_price") or 0.0)
    p = base + mult * (float(underlying_price) - ref)
    if cfg.get("floor"):
        p = max(base, p)
    return round(p, 6)


# ── Publieke API ─────────────────────────────────────────────────────────────

def _lookup_isin(tkr, info: dict, ticker: str) -> str:
    """Best-effort ISIN-opzoeking. Yahoo geeft de ISIN voor Europese listings (.BR/.DE)
    vaak niet mee via het gewone info-object; we proberen daarom meerdere bronnen."""
    def _ok(v):
        return isinstance(v, str) and len(v) >= 10 and v not in ("-", "0", "None", "")

    # 1) Rechtstreeks in het info-object
    for key in ("isin", "isinCode"):
        v = info.get(key)
        if _ok(v):
            return v
    # 2) yfinance .isin (interne Yahoo-zoekopdracht)
    try:
        raw = tkr.isin
        if _ok(raw):
            return raw
    except Exception:
        pass
    # 3) Yahoo search-endpoint — bevat voor heel wat Europese effecten wél de ISIN
    try:
        import requests
        resp = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": ticker, "quotesCount": 6, "newsCount": 0, "enableFuzzyQuery": False},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if resp.ok:
            quotes = resp.json().get("quotes", [])
            for q in quotes:  # eerst exacte symboolmatch
                if q.get("symbol", "").upper() == ticker.upper() and _ok(q.get("isin", "")):
                    return q["isin"]
            for q in quotes:  # anders de eerste met een geldige ISIN
                if _ok(q.get("isin", "")):
                    return q["isin"]
    except Exception:
        pass
    return ""


def get_stock_info(ticker: str) -> dict:
    cand = (ticker or "").strip().upper()
    # Een ISIN rechtstreeks aan yf.Ticker geven gooit een exception zodra Yahoo de
    # ISIN niet kent ("Invalid ISIN number"). Los een ISIN daarom eerst op naar een
    # verhandelbaar Yahoo-symbool via het search-endpoint; lukt dat niet, geef dan
    # meteen found=False terug zodat de ISIN-only-flow (externe bronnen) het overneemt.
    if _isin_valid(cand):
        sym = _yahoo_symbol_for_isin(cand)
        if not sym:
            return {"found": False, "name": ticker, "currency": "EUR",
                    "exchange": "", "type": "stock", "isin": cand}
        try:
            tkr  = yf.Ticker(sym)
            info = tkr.info or {}
            qt = info.get("quoteType", "").lower()
            if info.get("longName") or info.get("shortName") or info.get("regularMarketPrice") is not None:
                return {
                    "found":    True,
                    "name":     info.get("longName") or info.get("shortName") or ticker,
                    "currency": info.get("currency", "EUR"),
                    "exchange": info.get("exchange", ""),
                    "type":     "etf" if qt == "etf" else "stock",
                    "isin":     cand,
                    "symbol":   sym,
                    "sector":   info.get("sector") or "",
                    "industry": info.get("industry") or "",
                }
        except Exception as e:
            logger.warning(f"get_stock_info({ticker}) via ISIN-symbool {sym}: {e}")
        return {"found": False, "name": ticker, "currency": "EUR",
                "exchange": "", "type": "stock", "isin": cand}
    try:
        tkr  = yf.Ticker(ticker)
        info = tkr.info or {}
        qt = info.get("quoteType", "").lower()
        # Bepaal of Yahoo écht iets gevonden heeft (geldige ticker)
        found = bool(
            info.get("longName") or info.get("shortName")
            or info.get("regularMarketPrice") is not None
            or info.get("currentPrice") is not None
            or info.get("previousClose") is not None
        )
        if not found:
            return {"found": False, "name": ticker, "currency": "EUR",
                    "exchange": "", "type": "stock", "isin": ""}
        return {
            "found":    True,
            "name":     info.get("longName") or info.get("shortName") or ticker,
            "currency": info.get("currency", "EUR"),
            "exchange": info.get("exchange", ""),
            "type":     "etf" if qt == "etf" else "stock",
            "isin":     _lookup_isin(tkr, info, ticker),
            # Domein/sector zoals Yahoo Finance het classificeert (GICS-achtig).
            # Wordt in de app vertaald naar de Nederlandstalige rubriekenlijst.
            "sector":   info.get("sector") or "",
            "industry": info.get("industry") or "",
        }
    except Exception as e:
        logger.warning(f"get_stock_info({ticker}): {e}")
        return {"found": False, "name": ticker, "currency": "EUR",
                "exchange": "", "type": "stock", "isin": ""}


def get_sector_info(ticker: str, isin: str | None = None) -> dict:
    """Domein/sector van één effect opzoeken bij Yahoo Finance.

    Geeft {'found': bool, 'sector': str, 'industry': str, 'bron': str}. Lukt het via
    het ticker niet, dan wordt de ISIN geprobeerd (die lost vaak wél op naar een
    verhandelbaar symbool, bv. bij .BR-noteringen). Fondsen en trackers hebben bij
    Yahoo meestal géén sector — dat is geen fout, een brede indextracker zit nu
    eenmaal in alle sectoren tegelijk."""
    out = {"found": False, "sector": "", "industry": "", "bron": ""}
    cands = []
    tk = (ticker or "").strip().upper()
    if tk and not _isin_valid(tk):
        cands.append((tk, "Yahoo (ticker)"))
    for cand in ([isin] if isin else []) + ([tk] if _isin_valid(tk) else []):
        sym = _yahoo_symbol_for_isin(str(cand).strip().upper())
        if sym:
            cands.append((sym, f"Yahoo (via ISIN {str(cand).strip().upper()})"))
    for sym, bron in cands:
        try:
            info = yf.Ticker(sym).info or {}
        except Exception as e:
            logger.info(f"get_sector_info({sym}): {e}")
            continue
        sec = (info.get("sector") or "").strip()
        if sec:
            return {"found": True, "sector": sec,
                    "industry": (info.get("industry") or "").strip(), "bron": bron}
        if info.get("quoteType", "").lower() in ("etf", "mutualfund"):
            out["bron"] = bron
    return out


# ── Koersbronnen (ticker → ISIN-symbool → externe bronnen → handmatig) ──────────
# Volgorde bij het ophalen van een actuele koers:
#   1) Yahoo Finance op het ticker zelf
#   2) Yahoo Finance via een symbool dat we uit de ISIN afleiden
#   3) Externe (niet-Yahoo) bronnen op basis van de ISIN (Tradegate, Börse Frankfurt)
#   4) Handmatige koers — enkel als álle onlinebronnen falen (laatste redmiddel)
# Zo werken ook effecten zonder Yahoo-notering (bv. ING-warrants met enkel een ISIN)
# zonder dat je manueel koersen moet bijhouden.

def _isin_valid(isin) -> bool:
    return isinstance(isin, str) and len(isin) == 12 and isin[:2].isalpha()


def _to_float(v) -> float | None:
    if v is None:
        return None
    try:
        return float(str(v).replace("\u202f", "").replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def _price_from_yahoo_symbol(symbol: str) -> tuple[float | None, str | None]:
    """(prijs, munt) via Yahoo voor één concreet symbool, of (None, None)."""
    try:
        tkr = yf.Ticker(symbol)
        info = tkr.info or {}
        price = (info.get("regularMarketPrice")
                 or info.get("currentPrice")
                 or info.get("previousClose"))
        currency = info.get("currency") or "EUR"
        if price is None:
            hist = tkr.history(period="1d", auto_adjust=True)
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])
        if price is not None:
            return float(price), currency
    except Exception as e:
        logger.warning(f"_price_from_yahoo_symbol({symbol}): {e}")
    return None, None


_ISIN_SYMBOL_CACHE: dict[str, str] = {}
_ISIN_QUOTE_CACHE: dict[str, dict] = {}
_ISIN_QUOTES_CACHE: dict[str, list] = {}   # alle kandidaten per ISIN (punt 2/3)


def _yahoo_isin_quote(isin: str) -> dict:
    """Volledige Yahoo-zoekresultaat voor een ISIN (symbol, shortname/longname, ...),
    of {}. Wordt gecachet zodat _yahoo_symbol_for_isin en de naamopzoeking in
    probe_isin_meta dezelfde ene netwerkcall hergebruiken — Yahoo's zoekresultaat
    bevat vaak al een naam, ook voor effecten zonder live Yahoo-koers."""
    if not _isin_valid(isin):
        return {}
    if isin in _ISIN_QUOTE_CACHE:
        return _ISIN_QUOTE_CACHE[isin]
    quote = {}
    try:
        import requests
        resp = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": isin, "quotesCount": 6, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if resp.ok:
            quotes = resp.json().get("quotes", [])
            if quotes:
                quote = quotes[0]
            # Enkel een ECHT antwoord onthouden (ook een leeg). Een netwerkfout is geen
            # bewijs dat Yahoo deze ISIN niet kent, en deze cache leeft tot de herstart.
            _ISIN_QUOTE_CACHE[isin] = quote
    except Exception as e:
        logger.warning(f"_yahoo_isin_quote({isin}): {e}")
    return quote


def _yahoo_symbol_for_isin(isin: str) -> str | None:
    """Zoek via het Yahoo search-endpoint een verhandelbaar symbool voor een ISIN."""
    if not _isin_valid(isin):
        return None
    if isin in _ISIN_SYMBOL_CACHE:
        return _ISIN_SYMBOL_CACHE[isin] or None
    sym = _yahoo_isin_quote(isin).get("symbol") or ""
    if sym or isin in _ISIN_QUOTE_CACHE:      # niet onthouden na een netwerkfout
        _ISIN_SYMBOL_CACHE[isin] = sym
    return sym or None


# ── Statuscontrole: tickerwijziging, meerdere producten, splits, naam (punt 2/3) ──

def _yahoo_isin_candidates(isin: str) -> list[dict]:
    """ALLE Yahoo-zoekresultaten voor een ISIN (niet enkel de eerste). Elk item:
    {'symbol','name','quoteType','exchange'}. Basis voor het opsporen van een
    tickerwijziging of van meerdere producten onder dezelfde ISIN (bv. SK Hynix, waar
    het oude symbool blijft bestaan maar niet meer beweegt naast het nieuwe)."""
    if not _isin_valid(isin):
        return []
    if isin in _ISIN_QUOTES_CACHE:
        return _ISIN_QUOTES_CACHE[isin]
    out = []
    try:
        import requests
        resp = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": isin, "quotesCount": 8, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if resp.ok:
            for q in resp.json().get("quotes", []):
                sym = (q.get("symbol") or "").strip()
                if not sym:
                    continue
                out.append({
                    "symbol":    sym,
                    "name":      q.get("longname") or q.get("shortname") or "",
                    "quoteType": (q.get("quoteType") or "").upper(),
                    "exchange":  q.get("exchDisp") or q.get("exchange") or "",
                })
            _ISIN_QUOTES_CACHE[isin] = out    # niet na een netwerkfout
    except Exception as e:
        logger.warning(f"_yahoo_isin_candidates({isin}): {e}")
    return out


# Munt per Yahoo-symbool. De munt van een notering verandert niet, dus één keer per
# proces opvragen volstaat (scheelt een netwerkcall bij elke koersverversing).
_SYMBOL_CURRENCY: dict[str, str] = {}


def _norm_currency(cur) -> str:
    """Muntcode om te vergelijken. 'GBp'/'GBX' (pence) blijft BEWUST verschillend van
    'GBP' (pond): het is een factor 100, geen synoniem."""
    c = (cur or "").strip()
    if c in ("GBp", "GBX", "GBx"):
        return "GBX"
    return c.upper()


def _currency_eq(a, b) -> bool:
    return bool(_norm_currency(a)) and _norm_currency(a) == _norm_currency(b)


def _yahoo_symbol_meta(symbol: str) -> tuple[float | None, float | None, str | None]:
    """(koers, epoch laatste noteringstijd, munt) voor een Yahoo-symbool via het lichte
    chart-endpoint, of (None, None, None)."""
    if not symbol:
        return None, None, None
    try:
        import requests
        resp = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params={"range": "5d", "interval": "1d"},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if resp.ok:
            results = (resp.json().get("chart", {}) or {}).get("result") or []
            if results:
                meta = results[0].get("meta", {}) or {}
                price = _to_float(meta.get("regularMarketPrice"))
                t = meta.get("regularMarketTime")
                cur = (meta.get("currency") or "").strip() or None
                if cur:
                    _SYMBOL_CURRENCY[symbol.upper()] = cur
                return price, (float(t) if t else None), cur
    except Exception as e:
        logger.info(f"_yahoo_symbol_meta({symbol}): {e}")
    return None, None, None


def _yahoo_symbol_activity(symbol: str) -> tuple[float | None, float | None]:
    """(koers, epoch van de laatste noteringstijd) voor een Yahoo-symbool, of (None,None).
    De noteringstijd (regularMarketTime) onderscheidt een nog-verhandeld symbool van een
    'bevroren' oud symbool dat wel nog een (oude) slotkoers teruggeeft."""
    price, t, _cur = _yahoo_symbol_meta(symbol)
    return price, t


def _yahoo_symbol_currency(symbol: str) -> str | None:
    """Munt waarin Yahoo dit symbool noteert (gecachet per proces)."""
    if not symbol:
        return None
    key = symbol.upper()
    if key not in _SYMBOL_CURRENCY:
        _yahoo_symbol_meta(symbol)
    return _SYMBOL_CURRENCY.get(key)


def resolve_active_symbol(isin: str, want_currency: str | None = None) -> dict:
    """Kies uit de Yahoo-kandidaten voor een ISIN het symbool dat het RECENTST verhandeld
    werd (hoogste regularMarketTime). Zo wint bij een tickerwijziging het nieuwe, actieve
    symbool van het oude, bevroren symbool.

    Met want_currency (de munt van het activum) tellen EERST enkel de noteringen in die
    munt mee. Eén ISIN noteert vaak op meerdere beurzen in verschillende munten (bv. een
    UCITS-ETF op Londen in USD én op Milaan/Xetra in EUR); Yahoo's eerste zoekresultaat is
    dan willekeurig de verkeerde. Bestaat er geen notering in die munt, dan valt de keuze
    terug op alle kandidaten en is currency_match False.
    Geeft {'symbol','candidates','multiple','currency_match'}."""
    cands = _yahoo_isin_candidates(isin)
    if not cands:
        return {"symbol": None, "candidates": [], "multiple": False, "currency_match": False}
    for c in cands[:8]:   # begrens netwerkcalls; Yahoo sorteert op relevantie
        price, t, cur = _yahoo_symbol_meta(c["symbol"])
        c["price"] = price
        c["market_time"] = t
        c["currency"] = cur

    def _best(pool):
        best_sym, best_t = None, -1.0
        for c in pool:
            t = c.get("market_time")
            if t is not None and t > best_t:
                best_t, best_sym = t, c["symbol"]
        if best_sym is None:
            with_price = [c for c in pool if c.get("price") is not None]
            best_sym = (with_price[0]["symbol"] if with_price else
                        (pool[0]["symbol"] if pool else None))
        return best_sym

    checked = [c for c in cands if "market_time" in c]
    matching = ([c for c in checked if _currency_eq(c.get("currency"), want_currency)]
                if want_currency else [])
    sym = _best(matching) if matching else _best(cands)
    return {"symbol": sym, "candidates": cands,
            "multiple": len({c["symbol"].upper() for c in cands}) > 1,
            "currency_match": bool(matching) if want_currency else True}


_NAME_NOISE = ("inc", "inc.", "incorporated", "corp", "corp.", "corporation", "co",
               "co.", "ltd", "ltd.", "limited", "plc", "ag", "nv", "n.v.", "sa",
               "s.a.", "se", "the", "holding", "holdings", "group", "adr",
               "american", "depositary", "shares", "class", "when", "issued")


def _norm_name(s: str) -> str:
    import re
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    toks = [w for w in s.split() if w and w not in _NAME_NOISE]
    return " ".join(toks)


def _name_differs(stored: str, yahoo: str) -> bool:
    """True als twee namen duidelijk verschillen (na normalisatie: hoofdletters,
    leestekens en veelvoorkomende suffixen weg). Conservatief, om ruis te vermijden:
    is de ene naam een deel van de andere, dan tellen ze als gelijk."""
    a, b = _norm_name(stored), _norm_name(yahoo)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return False
    aw, bw = set(a.split()), set(b.split())
    overlap = len(aw & bw) / max(1, len(aw | bw))
    return overlap < 0.34


def asset_status_probe(asset: dict, online: bool = True) -> dict:
    """Netwerk-gebaseerde statuscontrole voor één activum. Geeft:
      {'resolved_symbol': str|None, 'events': [{kind,severity,message,detail}, ...],
       'splits': [(datum, ratio), ...]}
    Volledig defensief: bij offline of netwerkfouten geen events en geen crash.

    Checks: (1) tickerwijziging / meerdere producten onder één ISIN — kiest meteen het
    actieve symbool, (2) uitgevoerde aandelensplits via yfinance, (3) een naam die bij de
    bron afwijkt (mogelijke rebranding/fusie-indicatie)."""
    ticker = (asset.get("ticker") or "").upper()
    isin = (asset.get("isin") or "").strip().upper()
    stored_sym = (asset.get("resolved_symbol") or "").strip().upper() or None
    events, detected_splits, new_sym = [], [], None

    if not online:
        return {"resolved_symbol": stored_sym, "events": [], "splits": []}

    # 1) Tickerwijziging / meerdere producten onder dezelfde ISIN
    if _isin_valid(isin):
        try:
            want = (asset.get("currency") or "").strip() or None
            res = resolve_active_symbol(isin, want_currency=want)
            new_sym = (res.get("symbol") or "").upper() or None
            if want and not res.get("currency_match"):
                # Geen notering in de munt van het activum: het onthouden symbool niet
                # vervangen door een notering in een andere munt (de koersketen valt dan
                # terug op andere bronnen in de juiste munt).
                new_sym = stored_sym
            cand_syms = sorted({c["symbol"].upper() for c in res.get("candidates", [])})
            old_cur = next((c.get("currency") for c in res.get("candidates", [])
                            if c["symbol"].upper() == (stored_sym or "")), None)
            if (new_sym and stored_sym and new_sym != stored_sym and want
                    and old_cur and not _currency_eq(old_cur, want)):
                # Geen tickerwijziging: het oude symbool noteerde in een andere munt dan
                # het activum en wordt vervangen door de notering in de juiste munt.
                events.append({
                    "kind": "ticker_change", "severity": "info",
                    "message": (f"Notering aangepast aan de munt van het activum ({want}): "
                                f"{stored_sym} ({old_cur}) → {new_sym}."),
                    "detail": {"old": stored_sym, "new": new_sym, "candidates": cand_syms},
                })
            elif new_sym and stored_sym and new_sym != stored_sym:
                events.append({
                    "kind": "ticker_change", "severity": "warning",
                    "message": f"Actief Yahoo-symbool gewijzigd: {stored_sym} → {new_sym}.",
                    "detail": {"old": stored_sym, "new": new_sym, "candidates": cand_syms},
                })
            elif len(cand_syms) > 1:
                events.append({
                    "kind": "ticker_change", "severity": "info",
                    "message": (f"Meerdere producten op Yahoo voor deze ISIN "
                                f"({', '.join(cand_syms)}); actief gekozen: {new_sym}."),
                    "detail": {"new": new_sym, "candidates": cand_syms},
                })
        except Exception as e:
            logger.info(f"asset_status_probe/ticker({ticker}): {e}")

    probe_sym = new_sym or stored_sym or (ticker if not _isin_valid(ticker) else None)

    # 2) Uitgevoerde aandelensplits
    if probe_sym:
        try:
            spl = yf.Ticker(probe_sym).splits
            if spl is not None and len(spl):
                for dt, ratio in spl.items():
                    d = dt.strftime("%Y-%m-%d") if hasattr(dt, "strftime") else str(dt)[:10]
                    r = float(ratio)
                    if r and abs(r - 1.0) > 1e-9:
                        detected_splits.append((d, r))
        except Exception as e:
            logger.info(f"asset_status_probe/splits({probe_sym}): {e}")

    # 3) Naamsafwijking (rebranding/fusie-indicatie)
    if probe_sym:
        try:
            info = yf.Ticker(probe_sym).info or {}
            yname = (info.get("longName") or info.get("shortName") or "").strip()
            stored_name = (asset.get("name") or "").strip()
            if yname and stored_name and _name_differs(stored_name, yname):
                events.append({
                    "kind": "name_change", "severity": "info",
                    "message": f"Naam bij de bron wijkt af: '{stored_name}' ↔ '{yname}'.",
                    "detail": {"stored": stored_name, "yahoo": yname},
                })
        except Exception as e:
            logger.info(f"asset_status_probe/name({probe_sym}): {e}")

    return {"resolved_symbol": (new_sym or stored_sym), "events": events,
            "splits": detected_splits}


def _price_tradegate(isin: str) -> tuple[float | None, str | None]:
    """(prijs, munt) via Tradegate — dekt veel warrants, turbos en ETP's die niet
    op Yahoo staan. Geen sleutel nodig."""
    if not _isin_valid(isin):
        return None, None
    try:
        import requests
        resp = requests.get("https://www.tradegate.de/refresh.php",
                            params={"isin": isin},
                            headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if resp.ok:
            try:
                data = resp.json()
            except ValueError:
                # Geen JSON terug: Tradegate kent deze ISIN wellicht niet (bv. een
                # certificaat dat er niet noteert). Geen fout, gewoon volgende bron.
                logger.info(f"_price_tradegate({isin}): geen notering op Tradegate")
                return None, None
            price = _to_float(data.get("last") or data.get("bid") or data.get("ask"))
            if price:
                return price, (data.get("currency") or "EUR")
    except Exception as e:
        logger.warning(f"_price_tradegate({isin}): {e}")
    return None, None


_DBG_SALT_CACHE: dict = {"salt": None, "ts": 0.0, "source": None}
# Fallback-salt (uit een oudere JS-bundle). Wordt enkel gebruikt als het dynamisch
# ophalen faalt; de salt kan wijzigen, daarom halen we ze bij voorkeur live op.
_DBG_SALT_FALLBACK = "w4icATTGtnjAZMbkL3kJwxMfEAKDa3MN"

_DBG_SESSION = None
_DBG_BLOCK = {"until": 0.0, "last_force": 0.0, "fails": 0}


def _dbg_urlencode(params: dict) -> str:
    """Canonieke, deterministische query-string voor de trace-id-hash. De server
    herrekent de hash over de URL die hij ontvangt; de gehashte string moet dus
    byte-identiek zijn aan wat effectief verstuurd wordt. Daarom: percent-encoding
    (quote, dus %20 i.p.v. '+', zodat geen enkele HTTP-client iets hernormaliseert),
    JS-stijl booleans ('true'/'false' i.p.v. Pythons 'True'/'False') en een vaste
    (insertie-)volgorde van de parameters."""
    import urllib.parse
    norm = []
    for k, v in params.items():
        if isinstance(v, bool):
            v = "true" if v else "false"
        norm.append((k, v))
    return urllib.parse.urlencode(norm, quote_via=urllib.parse.quote)

# Volwaardige browserheaders: de WAF van boerse-frankfurt.de weigert kale clients.
_DBG_BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    # Bewust GEEN 'br': requests pakt Brotli alleen uit als het brotli-pakket is
    # geïnstalleerd; anders krijg je gecomprimeerde bytes als 'tekst' terug en
    # vindt de salt-detectie niets in de homepage.
    "Accept-Encoding": "gzip, deflate",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    "Origin":  "https://www.boerse-frankfurt.de",
    "Referer": "https://www.boerse-frankfurt.de/",
}


def _dbg_session():
    """Eén gedeelde sessie voor alle Börse-Frankfurt-verkeer. Bij voorkeur via
    curl_cffi met Chrome-imitatie: hun WAF blokkeert clients op TLS-vingerafdruk,
    en de standaard Python-requests-handdruk wordt als bot herkend (403 met leeg
    antwoord, ondanks correcte salt en headers). curl_cffi zit al in de container
    (dependency van yfinance). Terugval: gewone requests.Session. De sessie bezoekt
    eerst de homepage zodat WAF-cookies verzameld worden."""
    global _DBG_SESSION
    if _DBG_SESSION is None:
        s = None
        try:
            from curl_cffi import requests as curl_requests
            s = curl_requests.Session(impersonate="chrome")
            # curl_cffi zet zelf consistente Chrome-headers (UA, sec-ch-ua, encoding);
            # enkel context toevoegen, de imitatie niet overschrijven.
            s.headers.update({
                "Origin":  "https://www.boerse-frankfurt.de",
                "Referer": "https://www.boerse-frankfurt.de/",
                "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
            })
            logger.info("_dbg_session: curl_cffi met Chrome-imitatie actief")
        except Exception as e:
            logger.warning(f"_dbg_session: curl_cffi niet bruikbaar ({e}); terugval op requests "
                           "(kans op 403 door TLS-vingerafdruk)")
            import requests
            s = requests.Session()
            s.headers.update(_DBG_BROWSER_HEADERS)
        _DBG_SESSION = s
    return _DBG_SESSION


def _dbg_salt(force: bool = False) -> str:
    """Haal de (wisselende) salt van boerse-frankfurt.de dynamisch op. De salt zit in
    een JS-bundle waarvan de naam per build/framework verandert (main.HASH.js,
    main-HASH.js, index-HASH.js, chunks...). Daarom generiek: eerst de homepage-HTML
    zelf doorzoeken, daarna álle script-/preload-bundles (main-achtige eerst).
    ~24u gecachet; bij falen terugval op een bekende salt. Logt altijd de bron en bij
    falen wélke bundles er gevonden werden, zodat de add-on-log de diagnose toont."""
    import time
    now = time.time()
    if not force and _DBG_SALT_CACHE["salt"] and (now - _DBG_SALT_CACHE["ts"] < 86400):
        return _DBG_SALT_CACHE["salt"]
    salt, why = None, ""
    SALT_RE = r'salt\s*[:=]\s*["\'](\w{8,})["\']'
    try:
        import re
        s = _dbg_session()
        resp = s.get("https://www.boerse-frankfurt.de/", timeout=8)
        if not resp.ok:
            why = f"homepage HTTP {resp.status_code}"
        else:
            html = resp.text or ""
            # Vangnet: sommige CDN's sturen toch Brotli; pak uit als het pakket er is.
            enc = (getattr(resp, "headers", {}) or {}).get("Content-Encoding", "").lower()
            if "br" in enc and "<" not in html[:200]:
                try:
                    import brotli
                    html = brotli.decompress(resp.content).decode("utf-8", "replace")
                except Exception:
                    pass
            # 1) Salt soms rechtstreeks in de HTML (inline config)
            m = re.search(SALT_RE, html)
            if m:
                salt = m.group(1)
            else:
                # 2) Alle JS-bundles verzamelen: <script src=...>, <link href=...>,
                #    beide quotestijlen, absolute en relatieve paden.
                srcs = re.findall(r'(?:src|href)=["\']([^"\']+\.js(?:\?[^"\']*)?)["\']', html)
                seen, ordered = set(), []
                for f in srcs:
                    if f not in seen:
                        seen.add(f)
                        ordered.append(f)
                # main-achtige eerst, dan index/chunk, dan de rest; max 6 downloads
                ordered.sort(key=lambda f: (0 if "main" in f else (1 if ("index" in f or "chunk" in f) else 2)))
                if not ordered:
                    why = f"geen script-bundles in homepage; begin: {html[:120]!r}"
                salt_context = None
                for f in ordered[:6]:
                    url = f if f.startswith("http") else "https://www.boerse-frankfurt.de/" + f.lstrip("/")
                    try:
                        js = s.get(url, timeout=10).text
                    except Exception:
                        continue
                    m = re.search(SALT_RE, js)
                    if m:
                        salt = m.group(1)
                        break
                    # Diagnose: komt het woord 'salt' voor maar matcht het patroon
                    # niet, bewaar dan de context — dat verraadt de nieuwe vorm
                    # (hernoemd, geobfusceerd of in een groter config-object).
                    if salt_context is None:
                        i = js.lower().find("salt")
                        if i >= 0:
                            salt_context = js[max(0, i - 20):i + 60]
                if ordered and not salt:
                    names = ", ".join(x.split("/")[-1].split("?")[0] for x in ordered[:4])
                    why = f"salt niet gevonden in {len(ordered)} bundle(s): {names}"
                    if salt_context:
                        why += f" | context rond 'salt': {salt_context!r}"
    except Exception as e:
        why = str(e)
    if salt:
        logger.info(f"_dbg_salt: dynamisch opgehaald ({salt[:6]}...)")
        _DBG_SALT_CACHE.update(salt=salt, ts=now, source="dynamisch")
    else:
        logger.warning(f"_dbg_salt: TERUGVAL-salt gebruikt (dynamisch ophalen mislukt: {why}). "
                       "Als Deutsche Börse Live 403 blijft geven, is deze salt wellicht verouderd.")
        _DBG_SALT_CACHE.update(salt=_DBG_SALT_FALLBACK, ts=now, source="terugval")
    return _DBG_SALT_CACHE["salt"]


def _frankfurt_now():
    """Huidige tijd in Frankfurt (Europe/Berlin), ook zonder tzdata in de container:
    val dan terug op een handmatige CET/CEST-berekening (laatste zondag van maart
    t.e.m. laatste zondag van oktober = zomertijd, UTC+2; anders UTC+1)."""
    import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Europe/Berlin"))
    except Exception:
        utc = datetime.datetime.now(datetime.timezone.utc)
        year = utc.year
        # laatste zondag van maart, 01:00 UTC -> zomertijd aan; laatste zondag oktober, 01:00 UTC -> uit
        def last_sunday(month):
            d = datetime.datetime(year, month + 1, 1, 1, tzinfo=datetime.timezone.utc) - datetime.timedelta(days=1)
            return d - datetime.timedelta(days=(d.weekday() + 1) % 7)
        dst = last_sunday(3) <= utc < last_sunday(10)
        return utc + datetime.timedelta(hours=2 if dst else 1)


def _dbg_headers(url: str) -> dict:
    """Vereiste Börse-Frankfurt-headers: Client-Date (UTC ISO), X-Client-TraceId
    (md5 van datum+URL+salt) en X-Security (md5 van de Frankfurt-tijd JJJJMMDDUUMM).
    Algoritme geverifieerd tegen het gedocumenteerde voorbeeld en tegen bf4py."""
    import hashlib
    import datetime
    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    client_date = now_utc.isoformat(timespec="milliseconds") + "Z"
    salt = _dbg_salt()
    return {
        "client-date":      client_date,
        "x-client-traceid": hashlib.md5((client_date + url + salt).encode()).hexdigest(),
        "x-security":       hashlib.md5(_frankfurt_now().strftime("%Y%m%d%H%M").encode()).hexdigest(),
        "accept":           "application/json, text/plain, */*",
    }


_DBG_LOCK = threading.Lock()  # gedeelde BF-sessie + salt-/blok-status zijn niet
                             # thread-safe; koersen worden sinds 0.30.0 parallel
                             # opgehaald, dus BF-calls verlopen een voor een


def _dbg_request(function: str, params: dict, _retry: bool = True):
    """GET naar https://api.boerse-frankfurt.de/v1/data/<function>?<params> via de
    gedeelde sessie met de vereiste headers. Bij een 403 wordt eenmalig de salt vers
    opgehaald en opnieuw geprobeerd (de salt roteert af en toe). Blijft het 403, dan
    pauzeert de provider met exponentiële backoff (30s, 60s, 120s, ... max 10 min)
    zodat een tijdelijke weigering de interactieve app niet lang blokkeert; een
    geslaagde call reset de backoff. Logt status én een stukje van het antwoord.
    Deze functie is geserialiseerd met een lock (zie _DBG_LOCK)."""
    import time
    import urllib.parse
    with _DBG_LOCK:
        return _dbg_request_locked(function, params, _retry)


def _dbg_request_locked(function: str, params: dict, _retry: bool = True):
    import time
    import urllib.parse
    if time.time() < _DBG_BLOCK["until"]:
        return None  # recent geblokkeerd (403): even niet opnieuw proberen
    url = "https://api.boerse-frankfurt.de/v1/data/" + function + "?" + _dbg_urlencode(params)
    try:
        s = _dbg_session()
        resp = s.get(url, headers=_dbg_headers(url), timeout=(3.5, 10))
        if resp.status_code == 403 and _retry and time.time() - _DBG_BLOCK["last_force"] > 300:
            # Salt mogelijk geroteerd of cookies verlopen: vers ophalen en 1x opnieuw.
            logger.info(f"_dbg_request({function}): 403 — salt/cookies verversen en opnieuw proberen")
            _DBG_BLOCK["last_force"] = time.time()
            _dbg_salt(force=True)
            return _dbg_request_locked(function, params, _retry=False)
        if resp.status_code == 403:
            _DBG_BLOCK["fails"] = min(_DBG_BLOCK["fails"] + 1, 6)
            pause = min(600, 30 * (2 ** (_DBG_BLOCK["fails"] - 1)))  # 30,60,120,240,480,600
            _DBG_BLOCK["until"] = time.time() + pause
            body = (resp.text or "")[:120].replace("\n", " ")
            logger.warning(f"_dbg_request({function}): HTTP 403 blijft na verse salt "
                           f"(salt={_DBG_SALT_CACHE.get('source')}) | {body} — "
                           f"Deutsche Börse Live {pause}s gepauzeerd (poging {_DBG_BLOCK['fails']})")
            return None
        if not resp.ok or not resp.text:
            body = (resp.text or "")[:120].replace("\n", " ")
            logger.warning(f"_dbg_request({function}): HTTP {resp.status_code} "
                           f"(salt={_DBG_SALT_CACHE.get('source')}) | {body}")
            return None
        data = resp.json()
        if isinstance(data, dict) and data.get("messages"):
            logger.warning(f"_dbg_request({function}): geweigerd: {data['messages']}")
            return None
        _DBG_BLOCK["fails"] = 0  # succes: backoff resetten
        return data
    except Exception as e:
        logger.warning(f"_dbg_request({function}): {e}")
        return None


# Handelsplaatsen (MIC) die we proberen als het instrument ze niet zelf meldt.
# Warrants/certificaten (bv. ING Markets) noteren doorgaans op XFRA (Börse
# Frankfurt Zertifikate) of XSC1/XSCO (Scoach); aandelen/ETF's op XETR.
_DBG_MICS = ["XFRA", "XSC1", "XSCO", "XETR", "XSTU"]


def _dbg_available_mics(isin: str) -> list:
    """Vraag de handelsplaatsen van dit instrument op via instrument_information;
    val terug op de standaardlijst als dat niet lukt."""
    data = _dbg_request("instrument_information", {"isin": isin})
    mics = []
    try:
        def _collect(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k in ("mic", "micCode") and isinstance(v, str) and len(v) == 4:
                        mics.append(v.upper())
                    else:
                        _collect(v)
            elif isinstance(obj, list):
                for it in obj:
                    _collect(it)
        _collect(data)
    except Exception:
        pass
    seen, ordered = set(), []
    for m in mics + _DBG_MICS:
        if m not in seen:
            seen.add(m)
            ordered.append(m)
    return ordered


def _price_deutsche_boerse(isin: str) -> tuple[float | None, str | None]:
    """(prijs, munt) via Deutsche Börse Live (live.deutsche-boerse.com) — dezelfde
    officiële databron als Xetra/Börse Frankfurt (api.boerse-frankfurt.de). Vervangt de
    vroegere aparte 'Börse Frankfurt'- en 'Lang & Schwarz'-bronnen door één bron.

    Per handelsplaats (MIC) in volgorde: (1) de kop-koers zoals de live-site die toont
    (quote_box/single — één call), (2) de recentste bied/laat (dekt illiquide
    certificaten zonder recente trade), (3) de laatste EOD-slotkoers van de afgelopen
    14 dagen. Werkt ook voor warrants en certificaten. Alles defensief: elk afwijkend
    antwoord levert (None, None) op zodat de volgende bron het overneemt."""
    if not _isin_valid(isin):
        return None, None
    import datetime
    for mic in _dbg_available_mics(isin)[:6]:
        # 1) Kop-koers zoals op live.deutsche-boerse.com (last price van de dag)
        q = _dbg_request("quote_box/single", {"isin": isin, "mic": mic})
        if isinstance(q, dict):
            price = _to_float(q.get("lastPrice") or q.get("last") or q.get("price")
                              or q.get("value"))
            if price:
                return price, (q.get("currency") or "EUR")
        # 2) Recentste bied/laat (dekt illiquide certificaten zonder recente trade)
        now = datetime.datetime.now(datetime.timezone.utc)
        frm = (now - datetime.timedelta(days=5)).isoformat(timespec="seconds").replace("+00:00", "Z")
        to  = now.isoformat(timespec="seconds").replace("+00:00", "Z")
        data = _dbg_request("bid_ask_history",
                           {"limit": 1, "offset": 0, "isin": isin, "mic": mic,
                            "from": frm, "to": to})
        if isinstance(data, dict) and data.get("data"):
            row = data["data"][0]
            price = _to_float(row.get("bidPrice") or row.get("askPrice")
                              or row.get("bidLimit") or row.get("askLimit"))
            if price:
                return price, "EUR"
        # 3) Laatste EOD-slotkoers (afgelopen 14 dagen)
        today = datetime.date.today()
        data = _dbg_request("price_history",
                           {"isin": isin, "mic": mic, "limit": 20, "offset": 0,
                            "minDate": (today - datetime.timedelta(days=14)).isoformat(),
                            "maxDate": today.isoformat(),
                            "cleanSplit": False, "cleanPayout": False,
                            "cleanSubscription": False})
        if isinstance(data, dict) and data.get("data"):
            rows = sorted(data["data"], key=lambda r: r.get("date") or "", reverse=True)
            for r in rows:
                price = _to_float(r.get("close") or r.get("last"))
                if price:
                    return price, "EUR"
    return None, None


_ONVISTA_TYPE_PATH = {
    "STOCK": "stocks", "FUND": "funds", "BOND": "bonds", "DERIVATIVE": "derivatives",
    "INDEX": "indices", "ETF": "etfs", "CURRENCY": "currencies",
}

_ONVISTA_HEADERS_BASE = {
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.onvista.de/",
}


def _onvista_headers() -> dict:
    h = dict(_ONVISTA_HEADERS_BASE)
    h["User-Agent"] = _DBG_BROWSER_HEADERS["User-Agent"]
    return h


def _onvista_search(isin: str) -> dict | None:
    """Zoek een instrument op ISIN via de open onvista-API. Geeft het gevonden
    item terug (met o.a. entityType, entityValue en name), of None."""
    if not _isin_valid(isin):
        return None
    import requests
    try:
        resp = requests.get("https://api.onvista.de/api/v1/instruments/search/facet",
                            params={"perType": 10, "searchValue": isin},
                            headers=_onvista_headers(), timeout=8)
        if not resp.ok:
            logger.info(f"_onvista_search({isin}): HTTP {resp.status_code}")
            return None
        for facet in (resp.json() or {}).get("facets", []):
            for it in facet.get("results", []) or []:
                if (it.get("isin") or "").upper() == isin:
                    return it
        logger.info(f"_onvista_search({isin}): geen instrument gevonden")
    except Exception as e:
        logger.warning(f"_onvista_search({isin}): {e}")
    return None


def _onvista_snapshot(isin: str, etype: str) -> dict | None:
    """Snapshot van een instrument (quote + noteringen), of None."""
    import requests
    for p in [_ONVISTA_TYPE_PATH.get(etype, (etype or "").lower() + "s"), etype]:
        if not p:
            continue
        try:
            resp = requests.get(f"https://api.onvista.de/api/v1/{p}/ISIN:{isin}/snapshot",
                                headers=_onvista_headers(), timeout=8)
            if resp.ok:
                return resp.json() or {}
        except Exception as e:
            logger.warning(f"_onvista_snapshot({isin},{p}): {e}")
    return None


def _price_onvista(isin: str) -> tuple[float | None, str | None]:
    """(prijs, munt) via de open onvista-API (api.onvista.de) — geen salt of
    TLS-verdediging, dekt ook derivaten zoals warrants/certificaten. Werkwijze
    (zelfde patroon als het pyOnvista-project): instrument zoeken op ISIN,
    daarna een snapshot en de koers uit quote.last (terugval: bid/laat, daarna
    quoteList-noteringen)."""
    it = _onvista_search(isin)
    if not it:
        return None, None
    snap = _onvista_snapshot(isin, it.get("entityType") or "")
    if snap is None:
        logger.info(f"_price_onvista({isin}): geen snapshot (type {it.get('entityType')})")
        return None, None
    quotes = [snap.get("quote") or {}]
    quotes += ((snap.get("quoteList") or {}).get("list") or [])
    for q in quotes:
        price = _to_float(q.get("last") or q.get("bid") or q.get("ask"))
        if price:
            cur = q.get("isoCurrency") or (snap.get("instrument") or {}).get("isoCurrency") or "EUR"
            return price, cur
    logger.info(f"_price_onvista({isin}): snapshot zonder bruikbare koers")
    return None, None


def _onvista_close_on_date(isin: str, on_date: str) -> float | None:
    """Slotkoers op of vlak vóór 'YYYY-MM-DD' via onvista chart_history — voor
    effecten zonder Yahoo-notering (bv. warrants, fotomomentwaarde 31/12)."""
    import requests
    from datetime import datetime as _dt, timedelta as _td
    it = _onvista_search(isin)
    if not it:
        return None
    etype, uid = it.get("entityType"), it.get("entityValue")
    snap = _onvista_snapshot(isin, etype or "")
    if not snap or not uid:
        return None
    notations = ((snap.get("quoteList") or {}).get("list") or [])
    id_notation = None
    for n in notations:
        id_notation = ((n.get("market") or {}).get("idNotation")) or n.get("idNotation")
        if id_notation:
            break
    if not id_notation:
        logger.info(f"_onvista_close_on_date({isin}): geen notering (idNotation) gevonden")
        return None
    try:
        d = _dt.strptime(on_date[:10], "%Y-%m-%d")
        resp = requests.get(
            f"https://api.onvista.de/api/v1/instruments/{etype}/{uid}/chart_history",
            params={"idNotation": id_notation, "resolution": "1D",
                    "startDate": (d - _td(days=10)).strftime("%Y-%m-%d"),
                    "endDate": (d + _td(days=1)).strftime("%Y-%m-%d")},
            headers=_onvista_headers(), timeout=8)
        if not resp.ok:
            logger.info(f"_onvista_close_on_date({isin}): chart-HTTP {resp.status_code}")
            return None
        data = resp.json() or {}
        lasts = data.get("last") or []
        if lasts:
            price = _to_float(lasts[-1])
            if price:
                return round(price, 4)
        logger.info(f"_onvista_close_on_date({isin}): geen datapunten in venster")
    except Exception as e:
        logger.warning(f"_onvista_close_on_date({isin}): {e}")
    return None


# ── Euronext Live ────────────────────────────────────────────────────────────
# live.euronext.com heeft sleutelloze JSON-endpoints (dezelfde die de site zelf
# gebruikt, en die ook door meerdere open-sourceprojecten worden aangesproken).
# Dit is DE bron voor effecten die enkel op Euronext noteren en die de Duitse
# platformen (onvista/Tradegate/L&S/Boerse Frankfurt) niet kennen - zoals de
# ING Markets-warrants (bv. NL0015002RI2) op Euronext Amsterdam, maar evengoed
# illiquide fondsen op Euronext Brussel.

_EURONEXT_MIC_CACHE: dict[str, str] = {}   # isin -> werkende MIC (bv. XAMS)

# Kandidaat-handelsplaatsen per ISIN-landcode. Wordt afgetast als het zoek-endpoint
# niets teruggeeft (dat gebeurt o.a. voor gestructureerde producten/warrants, die niet
# in de gewone instrumentenzoeker zitten). Volgorde = meest waarschijnlijk eerst.
_EURONEXT_MIC_CANDIDATES = {
    "NL": ["XAMS", "TNLA", "ALXA", "MTAA"],
    "BE": ["XBRU", "ALXB", "MLXB", "TNLB"],
    "FR": ["XPAR", "ALXP", "XMLI"],
    "PT": ["XLIS", "ALXL"],
    "IE": ["XMSM", "XESM"],
    "NO": ["XOSL", "MERK"],
    "IT": ["MTAA", "ETLX"],
    "DE": ["XAMS", "XPAR"],   # DE-ISIN's van emittenten die op Euronext noteren
    "LU": ["XAMS", "XPAR"],
}
_EURONEXT_DEFAULT_MICS = ["XAMS", "XBRU", "XPAR"]


def _euronext_mic_candidates(isin: str) -> list[str]:
    seen, out = set(), []
    for m in _EURONEXT_MIC_CANDIDATES.get(isin[:2], []) + _EURONEXT_DEFAULT_MICS:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _euronext_headers() -> dict:
    return {"User-Agent": _DBG_BROWSER_HEADERS["User-Agent"],
            "Accept": "*/*",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://live.euronext.com/"}


# ── Euronext-ontsleuteling (punt 6, optie 3) ─────────────────────────────────
# Euronext Live versleutelt zijn AJAX-antwoorden via de Drupal-module 'ajax_secure',
# die het CryptoJS-AES-JSON-formaat van brainfoolong gebruikt:
#     {"ct": "<base64>", "iv": "<hex>", "s": "<hex salt>"}
# Dat is CryptoJS.AES.encrypt(JSON.stringify(waarde), WACHTWOORD): per antwoord wordt
# een willekeurige salt gekozen en worden sleutel (32 B) + IV (16 B) daaruit afgeleid
# met OpenSSL's EVP_BytesToKey (MD5, 1 iteratie). Er is dus GEEN vaste sleutel/IV — enkel
# een vast WACHTWOORD, dat in de pagina staat als drupalSettings.ajax_secure.kye met
# '24ayqVo7yJma' als ingebouwde terugval. De ontsleutelde tekst is JSON.stringify'd en
# moet dus nog één keer door json.loads.
# Het wachtwoord kan roteren; daarom:
#   • bewaren we het in de instellingen (handmatig instelbaar én automatisch),
#   • kan de app het HERGEBRUIKEN uit de live pagina (zelfherstellend), gevalideerd
#     tegen een echt versleuteld staal,
#   • detecteren en loggen we een wijziging, met een statuswaarschuwing.

# Referentie-ISIN (liquide Euronext-Brussel-aandeel) om een vers versleuteld staal op te
# halen waartegen we kandidaat-wachtwoorden valideren.
_EURONEXT_KEY_REF = ("BE0003796134", "XBRU")   # Colruyt op Euronext Brussel

# Terugval-wachtwoord zoals het in de Euronext-JS staat (ajax_secure).
_EURONEXT_FALLBACK_PW = "24ayqVo7yJma"


def _euronext_is_ct(text: str) -> bool:
    b = (text or "").lstrip()
    return b.startswith("{") and '"ct"' in b[:48]


def _evp_bytes_to_key(password: bytes, salt: bytes, key_len: int = 32,
                      iv_len: int = 16) -> tuple[bytes, bytes]:
    """OpenSSL EVP_BytesToKey (MD5, 1 iteratie) — de sleutelafleiding die CryptoJS
    gebruikt bij AES.encrypt(data, 'wachtwoord')."""
    import hashlib
    d = b""
    out = b""
    while len(out) < key_len + iv_len:
        d = hashlib.md5(d + password + salt).digest()
        out += d
    return out[:key_len], out[key_len:key_len + iv_len]


def _cryptojs_decrypt(envelope: str, password: str):
    """Ontsleutel een CryptoJS-AES-JSON-envelope {"ct","iv","s"} met een wachtwoord.
    Geeft de ontsleutelde (JSON-geparste) waarde terug, of None bij een fout wachtwoord
    of een onverwachte vorm."""
    import base64
    import json
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    try:
        j = json.loads(envelope)
        ct = base64.b64decode(j["ct"])
        if not ct or len(ct) % 16:
            return None
        salt = bytes.fromhex(j["s"]) if j.get("s") else b""
        key, iv_derived = _evp_bytes_to_key(password.encode("utf-8"), salt)
        iv = bytes.fromhex(j["iv"]) if j.get("iv") else iv_derived
        if len(iv) != 16:
            return None
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        pt = dec.update(ct) + dec.finalize()
        pad = pt[-1] if pt else 0
        if not (1 <= pad <= 16) or pt[-pad:] != bytes([pad]) * pad:
            return None          # verkeerd wachtwoord -> onzinnige opvulling
        # De payload is JSON.stringify'd voor het versleutelen.
        return json.loads(pt[:-pad].decode("utf-8"))
    except Exception:
        return None


def _euronext_payload_ok(pt) -> bool:
    """Herkent of een ontsleutelde payload een geldige Euronext-payload is (HTML-fragment,
    JSON-structuur, of het ISIN-MIC-DNA). Zo weten we of een kandidaat-wachtwoord klopt."""
    if pt is None:
        return False
    if isinstance(pt, (dict, list)):
        return True
    s = str(pt).lstrip()[:400].lower()
    if not s:
        return False
    return ("<tr" in s or "<table" in s or "<div" in s or s.startswith("{")
            or s.startswith("[")
            or bool(__import__("re").search(r"[a-z]{2}[a-z0-9]{9,10}-[a-z0-9]{4}", s)))


def _euronext_password() -> str:
    """Het huidige ajax_secure-wachtwoord: uit de instellingen, anders de terugval."""
    try:
        import database as db
        pw = (db.get_setting("euronext_aes_key", "") or "").strip()
        if pw:
            return pw
    except Exception:
        pass
    return _EURONEXT_FALLBACK_PW


def euronext_decrypt_body(text: str) -> tuple[str | None, str]:
    """Geeft (bruikbare_body, status) voor een Euronext-antwoord.
    status: 'plain' (niet versleuteld), 'decrypted' (ok), 'failed' (wachtwoord werkt niet
    — mogelijk gewijzigd)."""
    if not _euronext_is_ct(text):
        return text, "plain"
    val = _cryptojs_decrypt(text, _euronext_password())
    if _euronext_payload_ok(val):
        import json
        return (val if isinstance(val, str) else json.dumps(val)), "decrypted"
    return None, "failed"


def _euronext_fetch(url: str, params: dict | None = None):
    import requests
    return requests.get(url, params=params, headers=_euronext_headers(), timeout=10)


def _euronext_fetch_sample() -> str | None:
    """Haal een VERS versleuteld staal ({"ct","iv","s"}) op voor een liquide referentie-ISIN,
    om kandidaat-wachtwoorden tegen te valideren."""
    isin, mic = _EURONEXT_KEY_REF
    try:
        r = _euronext_fetch("https://live.euronext.com/en/intraday_chart/"
                            f"getDetailedQuoteAjax/{isin}-{mic}/full")
        if r.ok and _euronext_is_ct(r.text):
            return r.text
    except Exception as e:
        logger.info(f"_euronext_fetch_sample: {e}")
    return None


def _euronext_password_candidates() -> list[str]:
    """Kandidaat-wachtwoorden voor ajax_secure, in volgorde van betrouwbaarheid:
    (1) drupalSettings.ajax_secure.kye uit een live pagina — dat is de bron van waarheid,
    (2) de hardgecodeerde terugval uit hun JS ('24ayqVo7yJma'),
    (3) losse 'kye'-achtige toewijzingen elders in de HTML/JS."""
    import re
    cands: list[str] = []

    def _add(v):
        v = (v or "").strip()
        if v and v not in cands:
            cands.append(v)

    for url in ("https://live.euronext.com/en",
                "https://live.euronext.com/en/product/equities/"
                f"{_EURONEXT_KEY_REF[0]}-{_EURONEXT_KEY_REF[1]}/market-information"):
        try:
            r = _euronext_fetch(url)
            if not r.ok:
                continue
            html = r.text or ""
            # drupalSettings staat als JSON in de pagina: ..."ajax_secure":{"kye":"XXXX"}...
            for m in re.finditer(r'"ajax_secure"\s*:\s*\{[^}]*?"kye"\s*:\s*"([^"]+)"', html):
                _add(m.group(1))
            for m in re.finditer(r'\bkye\b["\']?\s*[:=]\s*["\']([A-Za-z0-9+/=_\-]{6,64})["\']',
                                 html):
                _add(m.group(1))
        except Exception as e:
            logger.info(f"_euronext_password_candidates({url}): {e}")
    _add(_EURONEXT_FALLBACK_PW)
    return cands


def euronext_rebuild_key(sample: str | None = None) -> dict:
    """Bepaal het werkende ajax_secure-wachtwoord en valideer het tegen een vers versleuteld
    staal. Bewaart een werkend wachtwoord in de instellingen, detecteert wijziging en
    logt/waarschuwt. Geeft een rapport terug voor de UI."""
    import hashlib
    import database as db
    rep = {"ok": False, "message": "", "fingerprint": None, "rotated": False,
           "candidates": 0, "bundles": 0}
    env = sample or _euronext_fetch_sample()
    if not env:
        rep["message"] = ("Geen versleuteld staal kunnen ophalen bij Euronext "
                          "(geen netwerk of endpoint gewijzigd).")
        return rep

    # Werkt het HUIDIGE wachtwoord nog?
    cur = _euronext_password()
    if _euronext_payload_ok(_cryptojs_decrypt(env, cur)):
        fp = hashlib.sha256(cur.encode("utf-8")).hexdigest()[:12]
        db.set_setting("euronext_aes_key", cur)
        db.set_setting("euronext_key_fingerprint", fp)
        db.set_setting("euronext_key_checked", datetime.now().strftime("%Y-%m-%d %H:%M:00"))
        rep.update(ok=True, fingerprint=fp,
                   message=f"Huidige wachtwoord werkt (afdruk {fp}).")
        try:
            db.resolve_status_event("EURONEXT", "euronext_key")
        except Exception:
            pass
        return rep

    # Anders: kandidaten uit de live pagina halen en valideren
    cands = _euronext_password_candidates()
    rep["candidates"] = len(cands)
    found = next((c for c in cands if _euronext_payload_ok(_cryptojs_decrypt(env, c))), None)
    if not found:
        rep["message"] = (f"Geen werkend wachtwoord gevonden ({len(cands)} kandidaten "
                          "geprobeerd). Stel het desnoods handmatig in — zie de uitleg "
                          "op deze pagina.")
        return rep

    old_fp = db.get_setting("euronext_key_fingerprint", "")
    new_fp = hashlib.sha256(found.encode("utf-8")).hexdigest()[:12]
    db.set_setting("euronext_aes_key", found)
    db.set_setting("euronext_key_fingerprint", new_fp)
    db.set_setting("euronext_key_checked", datetime.now().strftime("%Y-%m-%d %H:%M:00"))
    rotated = bool(old_fp and old_fp != new_fp)
    rep.update(ok=True, fingerprint=new_fp, rotated=rotated,
               message=(f"Werkend Euronext-wachtwoord gevonden en gevalideerd "
                        f"(afdruk {new_fp})."
                        + (f" Let op: het wachtwoord is GEWIJZIGD (was {old_fp})."
                           if rotated else "")))
    logger.info(f"Euronext-wachtwoord bepaald: {new_fp}"
                + (f" (wijziging, was {old_fp})" if rotated else ""))
    try:
        if rotated:
            db.record_status_event("EURONEXT", "euronext_key", "info",
                                   f"Het Euronext-wachtwoord is gewijzigd en automatisch "
                                   f"bijgewerkt (afdruk {old_fp} → {new_fp}).",
                                   {"old": old_fp, "new": new_fp})
        else:
            db.resolve_status_event("EURONEXT", "euronext_key")
    except Exception:
        pass
    return rep


def euronext_key_status() -> dict:
    """Beknopte toestand van het Euronext-wachtwoord voor de statuspagina."""
    import database as db
    pw = (db.get_setting("euronext_aes_key", "") or "").strip()
    fp = db.get_setting("euronext_key_fingerprint", "")
    return {"has_key": bool(pw), "fingerprint": fp or None,
            "checked": db.get_setting("euronext_key_checked", "") or None,
            "using_fallback": (not pw)}


def _euronext_note_key_problem(status: str, ctx: str) -> None:
    """Log + statuswaarschuwing wanneer Euronext versleuteld antwoordt en de sleutel
    ontbreekt of niet meer werkt. Eén lopende waarschuwing (deduped)."""
    import database as db
    msg = ("Het Euronext-wachtwoord werkt niet meer (mogelijk gewijzigd). Bouw het opnieuw "
           "op via de statuspagina — knop 'Wachtwoord opnieuw bepalen'.")
    logger.warning(f"Euronext [{ctx}]: {msg}")
    try:
        db.record_status_event("EURONEXT", "euronext_key", "warning", msg, {"reason": status})
    except Exception:
        pass


def _euronext_search_mic(isin: str) -> str | None:
    """Handelsplaats (MIC) via het zoek-endpoint van Euronext Live.

    Het antwoord verschilt per instrumenttype (soms JSON, soms HTML-fragment, en de
    sleutelnamen wisselen). Daarom zoeken we niet naar vaste sleutels maar naar het
    'DNA' dat Euronext overal gebruikt: de tekst ISIN-MIC (bv. NL0011794037-XAMS).
    Dat werkt ongeacht de vorm van het antwoord. Niets gevonden -> None."""
    import re
    import requests
    try:
        resp = requests.get("https://live.euronext.com/en/instrumentSearch/searchJSON",
                            params={"q": isin}, headers=_euronext_headers(), timeout=8)
        if not resp.ok:
            logger.info(f"_euronext_search_mic({isin}): HTTP {resp.status_code}")
            return None
        body, dstat = euronext_decrypt_body(resp.text or "")
        if dstat == "failed":
            _euronext_note_key_problem(dstat, f"search {isin}")
            return None
        m = re.search(rf"{re.escape(isin)}-([A-Z0-9]{{4}})", body or "")
        if m:
            return m.group(1)
        logger.info(f"_euronext_search_mic({isin}): niet gevonden in de zoeker "
                    f"(antwoord {len(body or '')} tekens) — handelsplaatsen worden afgetast")
    except Exception as e:
        logger.warning(f"_euronext_search_mic({isin}): {e}")
    return None


def _euronext_num(txt: str) -> float | None:
    """Getal uit een cel van Euronext Live. We vragen de ENGELSE pagina op, dus daar geldt
    '1,234.56' (komma = duizendtal). Maar de cel kan ook '12,34' bevatten als Euronext
    lokaliseert. Regel: staan er zowel een komma als een punt in, dan is de LAATSTE het
    decimaalteken. Staat er enkel een komma en volgen er exact drie cijfers na, dan is het
    een duizendtalscheiding (1,234); anders is het het decimaalteken (12,34)."""
    import re
    if not txt:
        return None
    t = re.sub(r"[^0-9,.\-]", "", txt.replace("\u202f", "").replace("\u00a0", ""))
    if not re.search(r"\d", t):
        return None
    if "," in t and "." in t:
        dec = "," if t.rindex(",") > t.rindex(".") else "."
        t = t.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in t:
        frac = t.split(",")[-1]
        t = t.replace(",", "" if (len(frac) == 3 and t.count(",") >= 1) else ".")
    try:
        return float(t)
    except ValueError:
        return None


def _euronext_table(html: str) -> dict[str, str]:
    """Het detailed-quote-fragment van Euronext is een HTML-TABEL (label | waarde | tijdstip).
    We parsen ze generiek naar {label_in_kleine_letters: waarde} in plaats van met vaste
    regexes per label: de opmaak van de labelcel varieert (soms <td>, soms <th>, soms met
    <strong> errond), en dat deed de vorige, positionele regex stilzwijgend falen — de reden
    dat 'bestaat (HTTP 200) maar geeft geen koers terug' in je log verscheen."""
    import html as _html
    import re
    out: dict[str, str] = {}

    def _clean(cell: str) -> str:
        txt = re.sub(r"<[^>]+>", " ", cell)
        return re.sub(r"\s+", " ", _html.unescape(txt)).strip()

    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html or "", re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)
        if len(cells) < 2:
            continue
        key, val = _clean(cells[0]).lower(), _clean(cells[1])
        if key and key not in out:
            out[key] = val
    return out


# Labels waarin een bruikbare koers kan staan, in volgorde van voorkeur. Voor een illiquide
# product (warrant zonder trade vandaag) is de laatste koers vaak leeg en moeten we terugvallen
# op de waarderings-/slotkoers of op bied/laat.
_EURONEXT_LIVE_LABELS = ("last traded price", "last price", "laatste koers", "dernier cours")
_EURONEXT_PRICE_LABELS = [
    "last traded price", "last price", "laatste koers", "dernier cours",
    "valuation price", "valuation close", "closing price", "previous close",
    "vorige slotkoers", "clôture précédente", "bid", "ask", "bied", "laat",
]


def _euronext_price_from_table(tbl: dict[str, str]) -> tuple[float | None, str | None, str | None]:
    """(prijs, munt, gebruikt_label) uit de geparste tabel. Zoekt eerst op exact label,
    daarna op deellabel (Euronext varieert: 'Last traded price' vs 'Last traded price *')."""
    cur = None
    for k in ("currency", "valuta", "devise"):
        if tbl.get(k):
            import re
            m = re.search(r"[A-Z]{3}", tbl[k])
            if m:
                cur = m.group(0)
                break
    for lbl in _EURONEXT_PRICE_LABELS:
        raw = tbl.get(lbl)
        if raw is None:
            match = next((v for k, v in tbl.items() if lbl in k), None)
            raw = match
        if raw is None:
            continue
        price = _euronext_num(raw)
        if price:
            if not cur:
                if "€" in raw or "EUR" in raw.upper():
                    cur = "EUR"
                elif "$" in raw:
                    cur = "USD"
            return price, cur or "EUR", lbl
    return None, cur, None


def _euronext_quote(isin: str, mic: str) -> tuple[float | None, str | None, int]:
    """(prijs, munt, http-status) via het detailed-quote-fragment van Euronext Live.
    Endpoint: /en/intraday_chart/getDetailedQuoteAjax/<ISIN>-<MIC>/full (GET).

    Een onbekend instrument geeft 404 OF een 200 zonder tabel; daarom telt hier enkel een
    ECHTE tabel als bewijs dat het instrument bestaat (zie _euronext_quote_table)."""
    price, cur, status, _tbl = _euronext_quote_table(isin, mic)
    return price, cur, status


def _euronext_quote_table(isin: str, mic: str):
    """Zoals _euronext_quote, maar geeft ook de geparste tabel terug — nodig om (a) te weten
    of het instrument echt bestaat en (b) te loggen WELKE labels Euronext teruggeeft wanneer
    er geen koers uit te halen valt."""
    import requests
    url = ("https://live.euronext.com/en/intraday_chart/getDetailedQuoteAjax/"
           f"{isin}-{mic}/full")
    try:
        resp = requests.get(url, headers=_euronext_headers(), timeout=8)
        if not resp.ok:
            return None, None, resp.status_code, {}
        body, dstat = euronext_decrypt_body(resp.text or "")
        if dstat == "failed":
            _euronext_note_key_problem(dstat, f"quote {isin}-{mic}")
            return None, None, resp.status_code, {}
        tbl = _euronext_table(body or "")
        price, cur, lbl = _euronext_price_from_table(tbl)
        if price:
            logger.info(f"_euronext_quote({isin},{mic}): koers {price} {cur} via label '{lbl}'")
        return price, cur, resp.status_code, tbl
    except Exception as e:
        logger.warning(f"_euronext_quote({isin},{mic}): {e}")
        return None, None, 0, {}


def _euronext_chart_last(isin: str, mic: str, period: str) -> float | None:
    """Recentste koerspunt uit de chartdata van Euronext Live ('intraday' voor vandaag,
    'max' voor de volledige daghistoriek). Geeft None bij lege data."""
    import requests
    try:
        resp = requests.get(f"https://live.euronext.com/intraday_chart/getChartData/"
                            f"{isin}-{mic}/{period}",
                            headers=_euronext_headers(), timeout=8)
        if not resp.ok:
            return None
        body, dstat = euronext_decrypt_body(resp.text or "")
        if dstat == "failed":
            return None
        try:
            import json as _json
            pts = _json.loads(body)
        except (ValueError, TypeError):
            return None
        if isinstance(pts, dict):
            pts = pts.get("data") or []
        if isinstance(pts, list) and pts:
            last = pts[-1]
            if isinstance(last, dict):
                return _to_float(last.get("price") or last.get("close") or last.get("last")
                                 or last.get("value"))
            if isinstance(last, (list, tuple)) and len(last) > 1:
                return _to_float(last[1])
    except Exception as e:
        logger.warning(f"_euronext_chart_last({isin},{mic},{period}): {e}")
    return None


# ── FSMA-lijsten: in België openbaar aangeboden ICB's (punt 9, tweede bron) ──
# De FSMA publiceert de officiële lijsten van openbare ICB's (fondsen) en hun
# compartimenten, naar Belgisch én buitenlands recht. Dat is DE bron voor "wordt dit
# fonds in België openbaar aangeboden?" — precies wat de TOB bepaalt.
# Belangrijke beperking: die lijsten bevatten GEEN ISIN's, enkel NAMEN. Koppelen kan dus
# alleen op naam, en dat is per definitie onzeker. Daarom levert deze bron een
# ADVIES met een score, dat jij bevestigt — ze zet nooit zelf een fiscale vlag om.
_FSMA_LISTS = {
    "buitenlandse compartimenten":
        "https://www.fsma.be/sites/default/files/media/files/replacement_files/ccp2_li_NL.pdf",
    "buitenlandse ICB's":
        "https://www.fsma.be/sites/default/files/media/files/replacement_files/icb2_li_NL.pdf",
    "Belgische compartimenten":
        "https://www.fsma.be/sites/default/files/media/files/replacement_files/ccp1_li_NL.pdf",
    "Belgische ICB's":
        "https://www.fsma.be/sites/default/files/media/files/replacement_files/icb1_li_NL.pdf",
}

_FSMA_SKIP = ("compartimenten", "geen compartiment", "beheerd door", "toestand op",
              "lijst van", "artikel", "wijzigingen in de lijst", "i.1.", "i.2.",
              "ii.1.", "ii.2.", "beleggingsfondsen", "beleggingsvennootschappen",
              "belegging naar", "buitenlands recht", "belgisch recht",
              "openbare instelling", "voldoet aan de voorwaarden", "richtlijn",
              "alternatieve instelling", "financiële instrumenten", "liquide middelen",
              "deze wijziging", "vastgoedbeleggingsvennootschap", "startersfonds",
              "niet-genoteerde vennootschappen")


def _fsma_cache_path() -> str:
    import os
    import database as _db
    return os.path.join(_db.default_data_dir(), "fsma_index.json")


# Landkoppen in de FSMA-lijsten (die zijn geen fondsnamen).
_FSMA_COUNTRIES = {
    "duitsland", "frankrijk", "ierland", "luxemburg", "nederland", "belgie", "belgië",
    "oostenrijk", "spanje", "italie", "italië", "zwitserland", "verenigd koninkrijk",
    "denemarken", "zweden", "noorwegen", "finland", "portugal", "liechtenstein",
    "malta", "jersey", "guernsey", "polen", "tsjechie", "tsjechië", "griekenland",
}

# Tekens waarmee een lijstitem kan beginnen. pypdf geeft de opsommingstekens niet altijd
# als '■'/'•' terug (soms een ander glyph, soms helemaal niets) — daarom worden ze enkel
# afgepeld, niet vereist.
_FSMA_BULLETS = "\u25a0\u25aa\u25cf\u2022\u25e6\u00b7\u2219\u2023\u2043\uf0a7\uf0b7-*o "


def _fsma_parse_names(text: str) -> list[str]:
    """Haal fonds- en compartimentsnamen uit de tekst van een FSMA-lijst.

    De lijsten gebruiken '\u25a0' voor een instelling en '\u2022' voor een compartiment, maar
    hoe die tekens uit de PDF komen hangt af van de tekstextractie: soms blijven ze
    staan, soms worden ze een ander glyph, soms verdwijnen ze. Daarom mag een naam
    beginnen met of zonder opsommingsteken en filteren we op INHOUD: kop-, voetnoot-,
    land-, adres- en beheerderregels vallen weg."""
    import re
    out = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        name = line.lstrip(_FSMA_BULLETS).strip(" .\t")
        if len(name) < 3:
            continue
        low = name.lower()
        if any(sk in low for sk in _FSMA_SKIP):
            continue
        if low in _FSMA_COUNTRIES:
            continue
        # Sectienummering (I., I.1., II.2., 1., a)) en voetnoten ((1) Artikel ...)
        if re.match(r"^\(?\d+\)?[.)]?$", name) or re.match(r"^[IVXivx]+\.[\d.]*$", name):
            continue
        if re.match(r"^\(\d+\)", name):
            continue
        # Adresregels: postcode, huisnummer, postbus, of typische straataanduidingen
        if re.search(r"\b\d{4,5}\b", name) or re.search(r"\bP\.?O\.? ?Box\b", name, re.I):
            continue
        if re.match(r"^(rue|avenue|boulevard|place|square|str(aat|asse)|weg|allee|road|"
                    r"street|via|calle|kai|ring|quai|chauss)", low):
            continue
        if re.search(r"\d", name) and not re.search(r"[A-Za-z]{3}", name):
            continue
        # 'X, afgekort Y' -> beide namen bruikbaar maken
        parts = [name]
        m = re.match(r"(.+?),\s*afgekort\s+(.+)$", name, re.I)
        if m:
            parts = [m.group(1).strip(), m.group(2).strip()]
        for pnm in parts:
            if len(pnm) >= 3:
                out.append(pnm)
    return out


def _fsma_pdf_text(content: bytes) -> tuple[str, int]:
    """Tekst uit een FSMA-PDF halen. Levert de standaardextractie te weinig op, dan wordt
    de layout-modus geprobeerd (die behoudt de opmaak beter). Geeft (tekst, #paginas)."""
    import io
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(content))
    pages = len(reader.pages)
    text = "\n".join((p.extract_text() or "") for p in reader.pages)
    if len(text) < 200 * max(1, pages):
        try:
            alt = "\n".join((p.extract_text(extraction_mode="layout") or "")
                             for p in reader.pages)
            if len(alt) > len(text):
                text = alt
        except Exception:
            pass
    return text, pages


def fsma_build_index(force: bool = False, max_age_days: int = 7) -> dict:
    """Download de FSMA-lijsten, haal de namen eruit en cache ze op schijf.
    Geeft {'names': [...], 'built': 'JJJJ-MM-DD UU:MM', 'sources': {naam: aantal},
    'errors': [...]}. Bestaat er een verse cache, dan wordt die hergebruikt."""
    import json
    import os
    path = _fsma_cache_path()
    if not force and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                idx = json.load(f)
            built = datetime.strptime(idx.get("built", "")[:16], "%Y-%m-%d %H:%M")
            if (datetime.now() - built).days < max_age_days and idx.get("names"):
                return idx
        except Exception:
            pass

    import io
    import requests
    names, sources, errors, diag = [], {}, [], {}
    for label, url in _FSMA_LISTS.items():
        try:
            r = requests.get(url, timeout=30,
                             headers={"User-Agent": _DBG_BROWSER_HEADERS["User-Agent"]})
            if not r.ok:
                errors.append(f"{label}: HTTP {r.status_code}")
                continue
            text, pages = _fsma_pdf_text(r.content)
            got = _fsma_parse_names(text)
            sources[label] = len(got)
            diag[label] = {"paginas": pages, "tekens": len(text), "namen": len(got),
                           "staal": " | ".join(text.split("\n")[:12])[:400]}
            logger.info(f"FSMA {label}: {pages} pagina's, {len(text)} tekens, "
                        f"{len(got)} namen")
            if not got:
                logger.warning(f"FSMA {label}: GEEN namen herkend uit {len(text)} tekens "
                               f"- staal: {diag[label]['staal'][:200]}")
            names += got
        except Exception as e:
            errors.append(f"{label}: {e}")
            logger.warning(f"fsma_build_index({label}): {e}")

    uniq = sorted(set(names))
    idx = {"names": uniq, "built": datetime.now().strftime("%Y-%m-%d %H:%M:00"),
           "sources": sources, "errors": errors, "diag": diag}
    if uniq:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(idx, f, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"FSMA-index niet kunnen bewaren: {e}")
    return idx


def _fsma_norm(s: str) -> str:
    import re
    import unicodedata
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    # ruis die de vergelijking vertroebelt: rechtsvorm, aandelenklasse, munt, type
    s = re.sub(r"\b(ucits|etf|sicav|bevek|icbe|fcp|plc|nv|sa|ag|dis|dist|distributing|"
               r"acc|accumulating|inc|cap|eur|usd|gbp|chf|class|klasse|share[s]?|"
               r"hedged|index|fund|fonds|compartiment)\b", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return " ".join(s.split())


def fsma_lookup(name: str, index: dict | None = None, top: int = 3) -> list[dict]:
    """Zoek de beste overeenkomsten voor een fondsnaam in de FSMA-lijsten.
    Geeft [{'naam', 'score'}] gesorteerd (score 0-100). Enkel een ADVIES: door het
    ontbreken van ISIN's in de lijsten is naamkoppeling nooit sluitend."""
    from difflib import SequenceMatcher
    idx = index if index is not None else fsma_build_index()
    target = _fsma_norm(name)
    if not target or not idx.get("names"):
        return []
    tset = set(target.split())
    scored = []
    for cand in idx["names"]:
        c = _fsma_norm(cand)
        if not c:
            continue
        ratio = SequenceMatcher(None, target, c).ratio()
        cset = set(c.split())
        overlap = len(tset & cset) / max(1, len(tset | cset))
        score = 100 * (0.6 * ratio + 0.4 * overlap)
        if c == target:
            score = 100.0
        if score >= 45:
            scored.append({"naam": cand, "score": round(score)})
    scored.sort(key=lambda x: -x["score"])
    return scored[:top]


def belgian_listing_probe(isin: str) -> dict:
    """Punt 9: noteert dit effect op de Belgische gereglementeerde markt (Euronext Brussel,
    MIC XBRU)? Gebruikt de bestaande Euronext-resolutie (gecachet).

    Geeft {'ok', 'mic', 'xbru'}:
      ok    = Euronext kent het instrument
      mic   = de gevonden handelsplaats (XBRU, XAMS, XPAR, ...)
      xbru  = True als het op Euronext Brussel noteert

    LET OP bij de interpretatie: XBRU-notering is een BEWIJS dat het effect in België op
    de gereglementeerde markt verhandeld wordt, maar het ontbreken ervan bewijst NIET dat
    een fonds niet in België wordt aangeboden. Veel in België geregistreerde ETF's noteren
    in Amsterdam of Parijs (bv. IWDA op XAMS). Daarom wordt deze uitslag enkel gebruikt om
    de vlag positief te BEVESTIGEN, nooit om ze automatisch af te zetten."""
    out = {"ok": False, "mic": None, "xbru": False}
    if not _isin_valid(isin):
        return out
    try:
        mic = _euronext_resolve(isin)
    except Exception as e:
        logger.info(f"belgian_listing_probe({isin}): {e}")
        return out
    if mic:
        out.update(ok=True, mic=mic, xbru=(mic.upper() == "XBRU"))
    return out


def _euronext_resolve(isin: str) -> str | None:
    """De werkende handelsplaats (MIC) voor een ISIN, of None als Euronext het
    instrument niet kent. Eerst de zoeker; levert die niets op (typisch voor warrants
    en andere gestructureerde producten), dan worden de kandidaat-MIC's van het land
    ECHT AFGETAST tegen het quote-endpoint. Het resultaat wordt gecachet — ook een
    negatief resultaat, zodat we niet elke 5 minuten opnieuw 4 beurzen aftasten."""
    if isin in _EURONEXT_MIC_CACHE:
        return _EURONEXT_MIC_CACHE[isin] or None
    mic = _euronext_search_mic(isin)
    if mic:
        _EURONEXT_MIC_CACHE[isin] = mic
        logger.info(f"_euronext_resolve({isin}): handelsplaats {mic} (via de zoeker)")
        return mic
    # Aftasten. HTTP 200 alleen is GEEN bewijs: Euronext geeft ook 200 op een leeg fragment.
    # Enkel een echt geparste tabel (>= 3 rijen) telt als "dit instrument bestaat hier".
    best = None
    answered = True       # gaf elke handelsplaats een echt antwoord?
    for cand in _euronext_mic_candidates(isin):
        price, _cur, status, tbl = _euronext_quote_table(isin, cand)
        if not status or status == 429 or status >= 500:
            answered = False
        if status == 200 and len(tbl) >= 3:
            _EURONEXT_MIC_CACHE[isin] = cand
            logger.info(f"_euronext_resolve({isin}): handelsplaats {cand} (afgetast, "
                        f"{len(tbl)} tabelrijen"
                        + (f", koers {price}" if price else ", nog geen koers")
                        + ")")
            return cand
        if status == 200 and best is None:
            best = cand
    if not answered:
        # Storing of overbelasting: geen bewijs dat Euronext dit instrument niet kent.
        # Onthouden zou het effect zonder koers zetten tot de volgende herstart.
        logger.info(f"_euronext_resolve({isin}): geen volledig antwoord van Euronext — "
                    "wordt later opnieuw geprobeerd.")
        return None
    _EURONEXT_MIC_CACHE[isin] = ""
    if best:
        logger.info(f"_euronext_resolve({isin}): {best} gaf wel HTTP 200 maar een LEEG fragment "
                    "(geen instrumenttabel) — Euronext kent dit instrument dus niet.")
    else:
        logger.info(f"_euronext_resolve({isin}): Euronext kent dit instrument niet "
                    f"(geen van {', '.join(_euronext_mic_candidates(isin))} gaf een tabel)")
    return None


def _price_euronext(isin: str) -> tuple[float | None, str | None]:
    """(prijs, munt) via Euronext Live — de bron voor effecten die enkel op Euronext
    noteren en die de Duitse platformen niet kennen. Werkwijze: handelsplaats bepalen
    (zoeker of aftasten), dan de detailed quote (dekt ook illiquide producten zonder
    trade vandaag via de bied-/laat-/vorige koers), en als terugval de chartdata."""
    if not _isin_valid(isin):
        return None, None
    mic = _euronext_resolve(isin)
    if not mic:
        return None, None
    price, currency, status, tbl = _euronext_quote_table(isin, mic)
    if price:
        return price, currency or "EUR"
    for period in ("intraday", "max"):
        p = _euronext_chart_last(isin, mic, period)
        if p:
            logger.info(f"_price_euronext({isin}): koers {p} via de chartdata ({period})")
            return p, currency or "EUR"
    # Geen koers gevonden: log WELKE labels Euronext wél teruggaf. Zo is meteen zichtbaar of
    # het label anders heet (dan kan het aan _EURONEXT_PRICE_LABELS worden toegevoegd) of dat
    # alle koersvelden gewoon leeg staan (dan is er echt geen notering).
    if tbl:
        preview = "; ".join(f"{k}={v!r}" for k, v in list(tbl.items())[:14])
        logger.info(f"_price_euronext({isin}): {isin}-{mic} bestaat (HTTP {status}) maar geen "
                    f"koers uit de tabel. Labels van Euronext: {preview}")
    else:
        logger.info(f"_price_euronext({isin}): {isin}-{mic} gaf HTTP {status} zonder tabel.")
    return None, None


def euronext_raw_probe(isin: str, mic: str | None = None) -> dict:
    """Diagnose (punt 6): haal de RUWE Euronext-respons op zoals de add-on die ziet, om
    zichtbaar te maken waarom er geen koers uit komt. Geeft per endpoint de HTTP-status,
    het content-type, de lengte en het begin van de body terug, plus wat _euronext_table
    eruit haalt. Puur diagnostisch — verandert niets aan de koersophaling."""
    import requests
    isin = (isin or "").strip().upper()
    out = {"isin": isin, "mic": mic, "endpoints": []}
    if not _isin_valid(isin):
        out["error"] = "Ongeldige ISIN"
        return out
    resolved = mic or _euronext_resolve(isin) or "XBRU"
    out["mic"] = resolved
    hdrs = _euronext_headers()
    out["request_headers"] = hdrs
    endpoints = [
        ("getDetailedQuoteAjax",
         f"https://live.euronext.com/en/intraday_chart/getDetailedQuoteAjax/{isin}-{resolved}/full"),
        ("getChartData/intraday",
         f"https://live.euronext.com/intraday_chart/getChartData/{isin}-{resolved}/intraday"),
    ]
    for name, url in endpoints:
        rec = {"name": name, "url": url}
        try:
            r = requests.get(url, headers=hdrs, timeout=10)
            body = r.text or ""
            rec.update(status=r.status_code,
                       content_type=r.headers.get("Content-Type", ""),
                       length=len(body),
                       body_head=body[:1500],
                       body_tail=(body[-600:] if len(body) > 2100 else ""),
                       envelope_fields=(list(__import__("json").loads(body).keys())
                                        if _euronext_is_ct(body) else []))
            if _euronext_is_ct(body):
                dec, dstat = euronext_decrypt_body(body)
                rec["decrypt_status"] = dstat
                if dec:
                    rec["decrypted_head"] = dec[:1200]
                    body = dec
            if name == "getDetailedQuoteAjax":
                try:
                    tbl = _euronext_table(body)
                    rec["parsed_rows"] = len(tbl)
                    rec["parsed_labels"] = list(tbl.keys())[:25]
                except Exception as e:
                    rec["parse_error"] = str(e)
        except Exception as e:
            rec["error"] = str(e)
        out["endpoints"].append(rec)
    return out


# Externe ISIN-bronnen, in volgorde geprobeerd na Yahoo. Uitbreidbaar met extra
# bronnen door een functie (isin)->(prijs,munt) toe te voegen aan deze lijst.
# onvista eerst: open API zonder salt/TLS-verdediging die ook derivaten dekt.
# Deutsche Börse Live (live.deutsche-boerse.com) staat nu LAATST: het gebruikt de
# officiële api.boerse-frankfurt.de-backend, waarvan de WAF ondanks dynamische salt en
# Chrome-TLS-imitatie af en toe 403 geeft, en elke poging kost door de salt-/cookie-/
# retry-afhandeling merkbaar meer tijd dan de andere bronnen. Zo kosten activa die toch
# al bij geen enkele bron gevonden worden (bv. heel illiquide warrants) niet nodeloos de
# traagste poging eerst. Deze ene bron vervangt de vroegere aparte 'Börse Frankfurt'- en
# 'Lang & Schwarz'-bronnen.
# Euronext staat direct na onvista: snel (2 kleine calls), sleutelloos, en het
# dekt precies het gat van de Duitse platformen - producten die enkel op
# Euronext noteren (ING Markets-warrants, illiquide Brusselse fondsen, ...).
_ISIN_PROVIDERS = [_price_onvista, _price_euronext, _price_tradegate,
                   _price_deutsche_boerse]


def probe_isin_meta(isin: str) -> dict:
    """Zoek naam/type/beurs voor een ISIN die niet op Yahoo staat, zodat het
    activaformulier ook 'Naam' en 'Beurs' kan voorinvullen. Probeert eerst het
    Yahoo-zoekresultaat (dat vaak al een naam bevat, ook zonder live Yahoo-koers —
    en die zoekopdracht gebeurt toch al elders in de flow, dus dit kost geen extra
    netwerkcall), dan onvista (geeft ook type terug), dan de instrument_information
    van Börse Frankfurt. Geeft {} terug als niets gevonden wordt."""
    if not _isin_valid(isin):
        return {}
    yq = _yahoo_isin_quote(isin)
    yname = yq.get("longname") or yq.get("shortname")
    ytype_map = {"EQUITY": "stock", "ETF": "etf", "MUTUALFUND": "etf", "BOND": "bond"}
    if yname:
        return {"name": yname, "type": ytype_map.get((yq.get("quoteType") or "").upper(), "stock"),
               "exchange": yq.get("exchDisp") or ""}
    it = _onvista_search(isin)
    if it:
        etype = (it.get("entityType") or "").upper()
        type_map = {"STOCK": "stock", "FUND": "etf", "ETF": "etf", "DERIVATIVE": "stock",
                   "BOND": "bond"}
        return {"name": it.get("name") or "", "type": type_map.get(etype, "stock"),
               "exchange": ""}
    data = _dbg_request("instrument_information", {"isin": isin})
    if isinstance(data, dict):
        name = None
        def _find_name(obj):
            nonlocal name
            if name or not isinstance(obj, dict):
                return
            for key in ("name", "instrumentName", "shortName"):
                v = obj.get(key)
                if isinstance(v, str) and v:
                    name = v
                    return
            for v in obj.values():
                _find_name(v)
        _find_name(data)
        if name:
            return {"name": name, "type": "stock", "exchange": "Frankfurt"}
    return {}


def probe_isin(isin: str) -> tuple[float | None, str | None, str | None]:
    """Test of een ISIN op een externe bron (Yahoo-symbool of niet-Yahoo-bron)
    verhandeld wordt. Geeft (prijs, munt, bronnaam) terug, of (None, None, None).
    Handig bij het toevoegen van een effect zonder Yahoo-ticker (bv. een warrant):
    zo kunnen we de munt voorinvullen en bevestigen dat er automatisch een koers
    beschikbaar is."""
    if not _isin_valid(isin):
        return None, None, None
    sym = _yahoo_symbol_for_isin(isin)
    if sym:
        p, c = _price_from_yahoo_symbol(sym)
        if p is not None:
            return p, c, f"Yahoo ({sym})"
    names = {"_price_tradegate": "Tradegate", "_price_deutsche_boerse": "Deutsche Börse Live",
             "_price_onvista": "onvista", "_price_euronext": "Euronext"}
    for provider in _ISIN_PROVIDERS:
        p, c = provider(isin)
        if p is not None:
            return p, c, names.get(provider.__name__, provider.__name__)
    return None, None, None


def diagnose_isin(isin: str, want_currency: str | None = None) -> list[dict]:
    """Diagnose per koersbron voor één ISIN: wat antwoordt elke bron precies?

    Geeft een lijst van {bron, ok, koers, munt, detail} terug. Bedoeld voor de knop
    'Bronnen diagnose' in het activaoverzicht: zo zie je zwart op wit of een effect
    ergens gekend is, in plaats van enkel 'alle bronnen faalden'. Vindt GEEN ENKELE
    bron het instrument (ook Euronext niet), dan is het vrijwel zeker niet publiek
    genoteerd en is een handmatige koers het juiste antwoord — geen codeprobleem.

    Met want_currency (munt van het activum) worden ALLE Yahoo-noteringen getoond met
    hun munt, en wordt aangeduid welke de app kiest en welke bronnen in een andere munt
    noteren dan het activum."""
    out: list[dict] = []
    if not _isin_valid(isin):
        return [{"bron": "—", "ok": False, "koers": None, "munt": None,
                 "detail": "Geen geldige ISIN (12 tekens, begint met 2 letters)."}]

    def _cur_note(c) -> str:
        if want_currency and c and not _currency_eq(c, want_currency):
            return f" ⚠️ Andere munt dan het activum ({want_currency}) — enkel noodoplossing."
        return ""

    # 1) Yahoo via de ISIN — alle noteringen, met munt
    if want_currency:
        res = resolve_active_symbol(isin, want_currency=want_currency)
        chosen = (res.get("symbol") or "").upper() if res.get("currency_match") else ""
        for c in res.get("candidates", [])[:8]:
            p, cur = c.get("price"), c.get("currency")
            is_chosen = c["symbol"].upper() == chosen
            out.append({"bron": f"Yahoo ({c['symbol']})", "ok": p is not None,
                        "koers": p, "munt": cur,
                        "detail": (("👉 Gekozen door de app (notering in de munt van het "
                                    "activum, recentst verhandeld)." if is_chosen else
                                    f"Notering op {c.get('exchange') or '?'}.")
                                   if p is not None else
                                   "Symbool gevonden, maar Yahoo geeft geen koers.")
                                  + ("" if is_chosen else _cur_note(cur))})
        if not res.get("candidates"):
            out.append({"bron": "Yahoo", "ok": False, "koers": None, "munt": None,
                        "detail": "Yahoo kent deze ISIN niet (geen verhandelbaar symbool)."})
        elif not chosen:
            out.append({"bron": "Yahoo", "ok": False, "koers": None, "munt": None,
                        "detail": f"Geen Yahoo-notering in {want_currency}: de app gebruikt "
                                  "eerst de andere bronnen in die munt."})
    else:
        sym = _yahoo_symbol_for_isin(isin)
        if sym:
            p, c = _price_from_yahoo_symbol(sym)
            out.append({"bron": f"Yahoo ({sym})", "ok": p is not None, "koers": p, "munt": c,
                        "detail": ("Symbool gevonden en koers opgehaald." if p is not None
                                   else "Symbool gevonden, maar Yahoo geeft geen koers.")})
        else:
            out.append({"bron": "Yahoo", "ok": False, "koers": None, "munt": None,
                        "detail": "Yahoo kent deze ISIN niet (geen verhandelbaar symbool)."})

    # 2) Euronext — met de handelsplaats erbij, want die is het kernprobleem bij warrants
    mic = _euronext_resolve(isin)
    if mic:
        p, c, status, tbl = _euronext_quote_table(isin, mic)
        if p is None:
            keys = ", ".join(list(tbl)[:10]) or "(geen tabel)"
            detail = (f"Instrument gekend op {mic} (HTTP {status}, {len(tbl)} velden), maar geen "
                      f"koersveld met een waarde. Velden: {keys}")
        else:
            _p2, _c2, lbl = _euronext_price_from_table(tbl)
            detail = f"Instrument gekend op {mic} (HTTP {status}); koers uit veld '{lbl}'."
            if lbl and lbl not in _EURONEXT_LIVE_LABELS:
                detail += (" ⚠️ Dat is GEEN live koers maar een slot-/referentiekoers. "
                           "Velden van Euronext: " + "; ".join(
                               f"{k}={v}" for k, v in list(tbl.items())[:16]))
            detail += _cur_note(c)
        out.append({"bron": f"Euronext ({mic})", "ok": p is not None, "koers": p, "munt": c,
                    "detail": detail})
    else:
        cands = ", ".join(_euronext_mic_candidates(isin))
        out.append({"bron": "Euronext", "ok": False, "koers": None, "munt": None,
                    "detail": f"Onbekend instrument: geen enkele handelsplaats ({cands}) "
                              "geeft een geldig antwoord."})

    # 3) De overige externe bronnen
    names = {"_price_onvista": "onvista", "_price_tradegate": "Tradegate",
             "_price_deutsche_boerse": "Deutsche Börse Live"}
    for provider in _ISIN_PROVIDERS:
        if provider.__name__ == "_price_euronext":
            continue  # hierboven al, uitgebreider
        p, c = provider(isin)
        out.append({"bron": names.get(provider.__name__, provider.__name__),
                    "ok": p is not None, "koers": p, "munt": c,
                    "detail": ("Koers gevonden." + _cur_note(c) if p is not None
                               else "Instrument niet gekend of geen koers (zie de log voor detail).")})
    return out


def _asset_isin(ticker: str) -> str:
    try:
        import database as _db
        a = _db.get_asset(ticker) or {}
        return (a.get("isin") or "").strip().upper()
    except Exception:
        return ""


def _resolved_symbol(ticker: str) -> str | None:
    """Laatst gevonden Yahoo-symbool voor de ISIN van dit activum (gemakskolom,
    NIET de bron van waarheid — dat is de ISIN zelf)."""
    try:
        import database as _db
        a = _db.get_asset(ticker) or {}
        return (a.get("resolved_symbol") or "").strip().upper() or None
    except Exception:
        return None


def _remember_resolved_symbol(ticker: str, symbol: str) -> None:
    try:
        import database as _db
        _db.update_asset(ticker, resolved_symbol=symbol)
    except Exception as e:
        logger.warning(f"_remember_resolved_symbol({ticker},{symbol}): {e}")


def _asset_currency(ticker: str) -> str:
    """Munt van het activum zoals ingesteld in de app ('' als onbekend / geen activum).
    Dat is de munt waarin je het effect gekocht hebt en waarin de app het waardeert —
    en dus de munt waarin de koers opgehaald moet worden."""
    try:
        import database as _db
        a = _db.get_asset(ticker) or {}
        return (a.get("currency") or "").strip()
    except Exception:
        return ""


# (isin, munt) -> (epoch, symbool of '') — uitkomst van de zoektocht naar een Yahoo-
# notering in de munt van het activum. Ook een NEGATIEF resultaat wordt even onthouden,
# anders zou elke koersverversing (om de 5 min) alle kandidaten opnieuw aftasten voor
# een effect dat in die munt gewoon niet op Yahoo staat.
_ASSET_SYMBOL_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
ASSET_SYMBOL_TTL = 6 * 3600


def _asset_yahoo_symbol(ticker: str) -> tuple[str | None, bool]:
    """HET Yahoo-symbool voor een activum, voor koers, historiek, fotomoment, dividenden
    en marktstatus. Eén keuze voor de hele app, zodat koers en historiek nooit van een
    andere notering (en munt) komen.

    Geeft (symbool, munt_klopt). Regels:
      • De ISIN is de bron van waarheid voor WELK effect het is; de MUNT van het activum
        bepaalt WELKE notering ervan. Een UCITS-ETF als Global X Genomics (IE00BM8R0N95)
        staat op Londen in USD (GNOM.L) én op Milaan in EUR (GNOM.MI); wie in EUR kocht,
        moet de EUR-notering volgen, niet Yahoo's toevallig eerste zoekresultaat.
      • Eerst het onthouden symbool (resolved_symbol) — maar enkel als het in de juiste
        munt noteert. Een eerder (verkeerd) gekozen symbool corrigeert zich zo vanzelf.
      • Geen Yahoo-notering in die munt: (oud symbool, False). De oproeper beslist dan:
        eerst andere bronnen in de juiste munt, anders omrekenen — nooit stilzwijgend
        een koers in een andere munt als koers in de activamunt behandelen.
      • Geen activum/ISIN: het ticker zelf (gedrag zoals vroeger)."""
    cand = (ticker or "").strip().upper()
    isin = _asset_isin(ticker)
    if not _isin_valid(isin) and _isin_valid(cand):
        isin = cand
    explicit = None if _isin_valid(cand) else (ticker or None)
    if not _isin_valid(isin):
        return explicit, True

    want = _asset_currency(ticker)
    cached = _resolved_symbol(ticker)
    legacy = cached or _yahoo_symbol_for_isin(isin) or explicit
    if not want:
        return legacy, True

    if cached and _currency_eq(_yahoo_symbol_currency(cached), want):
        return cached, True

    key = (isin, _norm_currency(want))
    hit = _ASSET_SYMBOL_CACHE.get(key)
    if hit and (time.time() - hit[0]) < ASSET_SYMBOL_TTL:
        sym = hit[1] or None
    else:
        sym, informed = None, False
        try:
            res = resolve_active_symbol(isin, want_currency=want)
            if res.get("currency_match"):
                sym = res.get("symbol")
            # Enkel onthouden als we de munten echt konden vaststellen. Bij een
            # netwerkhapering kennen we geen enkele munt — dat is geen bewijs dat er
            # geen notering in de juiste munt bestaat.
            informed = any(c.get("currency") for c in res.get("candidates", []))
        except Exception as e:
            logger.info(f"_asset_yahoo_symbol({ticker}): {e}")
        # Expliciet ingevulde Yahoo-ticker in de juiste munt als laatste kans (de ISIN-
        # zoeker van Yahoo geeft niet altijd elke beurs terug).
        if not sym and explicit and _currency_eq(_yahoo_symbol_currency(explicit), want):
            sym = explicit
        if sym or informed:
            _ASSET_SYMBOL_CACHE[key] = (time.time(), sym or "")
        if sym:
            if cached and cached != sym.upper():
                logger.info(f"_asset_yahoo_symbol({ticker}): {cached} noteert in "
                            f"{_yahoo_symbol_currency(cached)}, activum in {want} — "
                            f"overgeschakeld naar {sym}.")
        else:
            logger.info(f"_asset_yahoo_symbol({ticker}): geen Yahoo-notering in {want} "
                        f"voor {isin} — andere bronnen of omrekening nodig.")
    if sym:
        if not cached or cached != sym.upper():
            _remember_resolved_symbol(ticker, sym.upper())
        return sym, True
    return legacy, False


def _yf_symbol(ticker: str) -> str | None:
    """Yahoo-veilig symbool voor een ticker. Is het een activum met ISIN, dan de notering
    in de munt van het activum (zie _asset_yahoo_symbol). Is het ticker een ISIN, dan wordt
    eerst een verhandelbaar symbool opgezocht (rauwe ISIN's laten yfinance een exception
    gooien zodra Yahoo ze niet kent). Geen symbool -> None."""
    sym, _ok = _asset_yahoo_symbol(ticker)
    if sym:
        return sym
    cand = (ticker or "").strip().upper()
    if _isin_valid(cand):
        return _yahoo_symbol_for_isin(cand)
    return ticker


# Na zoveel ECHTE mislukte pogingen op rij (met werkend internet) schakelt de app voor een
# activum over op een poging per dag. Nooit definitief stoppen: dan zou een activum na een
# lange storing bij een bron zonder koers blijven tot iemand het merkt.
MAX_PRICE_FAILURES = 10
GIVEN_UP_RETRY = 24 * 3600
_GIVEN_UP_LOGGED: set[str] = set()   # één waarschuwing per proces, geen logspam
_CURRENCY_MISMATCH_LOGGED: set[str] = set()

_FAIL_CACHE: dict[str, float] = {}   # ticker -> epoch van laatste volledige mislukking
FAIL_CACHE_TTL = 1800  # 30 min — genoeg om herhaling elke 5 min te vermijden,
                       # kort genoeg om een terugkerende bron snel op te pikken



# ── FCPE-fondsen met de formule van het fonds ────────────────────────────────
# Naast de lineaire afgeleide koers hierboven kent de app een tweede methode voor
# werkgeversfondsen: de formule uit het fondsreglement zelf, waarbij de waarde het
# GEMIDDELDE van zestig maandelijkse waarnemingen volgt in plaats van de spotkoers.
# Zie fcpe_pricing.py voor de formule en waarom een lineair model haar niet kan
# nabootsen. Hier staat alleen de aansluiting: parameters ophalen, waarnemingen
# aanvullen, en de waarde teruggeven aan dezelfde koersketen als elk ander activum.

def _fcpe_cfg(ticker: str) -> dict | None:
    """Parameters van een fonds dat op de fondsformule gewaardeerd wordt."""
    try:
        import database as _db
        row = _db.get_asset(ticker)
        if not row or (row.get("pricing_mode") or "auto") != "fcpe":
            return None
        par = _db.get_fcpe_params(ticker)
        if not par or not (par.get("underlying_ticker") or row.get("underlying_ticker")):
            return None
        par.setdefault("underlying_ticker", row.get("underlying_ticker"))
        return par
    except Exception as exc:
        logger.warning(f"_fcpe_cfg({ticker}): {exc}")
        return None


def fcpe_reading_dates(cfg: dict) -> list[str]:
    """Alle waarnemingsdata van dit fonds, van de eerste tot de laatste."""
    return fcpe.reading_dates(
        int(cfg.get("n_readings") or 60),
        day_of_month=int(cfg.get("reading_day") or 15),
        first_month=cfg.get("first_reading_month") or cfg.get("first_reading"))


FCPE_CLOSE_HOUR = 18        # Euronext sluit om 17u30 Parijse tijd, slotveiling tot 17u35


def fcpe_reading_is_final(d: str, now=None) -> bool:
    """Is de waarneming van datum d definitief, of moet de beurs nog sluiten?

    Een Relevé is per reglement de SLOTKOERS van die dag. Haalt de app hem op
    terwijl de beurs nog open is, dan legt ze een intraday-koers vast als de
    officiële waarneming — en omdat een bewaarde waarneming daarna niet meer
    overschreven wordt, blijft die fout er voorgoed in zitten. Een waarneming
    telt dus pas mee vanaf FCPE_CLOSE_HOUR op de dag zelf; alles van vóór
    vandaag is sowieso definitief.
    """
    try:
        now = now or datetime.now(ZoneInfo("Europe/Paris"))
    except Exception:                       # geen tijdzonedatabank (Windows zonder tzdata)
        now = now or datetime.now()
    today = now.date().isoformat()
    d = str(d)[:10]
    if d < today:
        return True
    if d > today:
        return False
    return now.hour >= FCPE_CLOSE_HOUR


def fcpe_sync_readings(ticker: str, cfg: dict | None = None,
                       force: bool = False, verify: bool = False) -> dict:
    """Vul de maandelijkse waarnemingen aan met de werkelijke slotkoersen van de
    onderliggende waarde.

    Dit is de reden dat de formule bruikbaar is zonder handwerk: de app kent de
    waarnemingsdata uit het reglement en haalt de slotkoers van elke voorbije datum
    zelf op, ook voor jaren waarin ze zelf nog geen koersen bewaarde. Er wordt
    bewust met auto_adjust=False gewerkt: het reglement spreekt over de WERKELIJKE
    slotkoers, niet over een voor dividenden gecorrigeerde reeks.

    Reeds bewaarde waarnemingen worden niet overschreven (tenzij force=True): een
    vastgelegde waarneming hoort niet meer te bewegen, en een handmatige correctie
    mag niet stilzwijgend ongedaan gemaakt worden.

    Een waarnemingsdatum telt pas mee zodra de beurs die dag gesloten is (zie
    fcpe_reading_is_final): anders zou de waarneming van de 15e worden vastgelegd
    op de koers van dat moment in plaats van op de slotkoers.

    verify=True doet er een controlepas bij: waarnemingen die de app zélf ophaalde
    (source 'auto:…') worden opnieuw tegen de historische slotkoers gelegd en
    bijgewerkt als ze afwijken. Zo verdwijnt een eerder vastgelegde intraday-koers
    alsnog. HANDMATIG ingevoerde of gecorrigeerde waarnemingen blijven ook dan
    onaangeroerd — beschermd tegen overschrijven, maar niet uitgesloten van
    controle. Deze pas hoort bij de knop in de interface, niet bij de automatische
    koersverversing: ze haalt telkens de volledige reeks opnieuw op.
    """
    import database as _db
    cfg = cfg or _fcpe_cfg(ticker)
    out = {"added": 0, "corrected": 0, "skipped": 0, "missing": [],
           "pending": None, "underlying": None}
    if not cfg:
        return out
    und = cfg["underlying_ticker"]
    out["underlying"] = und
    all_dates = fcpe_reading_dates(cfg)
    dates = [d for d in all_dates if fcpe_reading_is_final(d)]
    _pending = [d for d in all_dates if d not in dates]
    out["pending"] = _pending[0] if _pending else None
    if not dates:
        return out

    existing = {r["date"]: r for r in _db.get_fcpe_readings(ticker)}
    if force:
        todo = list(dates)
    else:
        todo = [d for d in dates if d not in existing]
        if verify:
            todo += [d for d in dates if d in existing
                     and str(existing[d].get("source") or "").startswith("auto:")]
            todo = sorted(set(todo))
    out["skipped"] = len(dates) - len(todo)
    if not todo:
        return out

    # Eén reeks ophalen voor het hele bereik in plaats van een verzoek per datum.
    series = None
    try:
        sym = _yf_symbol(und) or und
        start = (datetime.strptime(min(todo), "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
        end = (datetime.strptime(max(todo), "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d")
        hist = yf.Ticker(sym).history(start=start, end=end, auto_adjust=False)
        if not hist.empty:
            series = hist["Close"].copy()
            series.index = series.index.tz_localize(None).normalize()
    except Exception as exc:
        logger.warning(f"fcpe_sync_readings({ticker}): reeks ophalen faalde: {exc}")

    for d in todo:
        close = None
        if series is not None:
            try:
                import pandas as _pd
                upto = series[series.index <= _pd.Timestamp(d)]
                if len(upto):
                    close = float(upto.iloc[-1])
            except Exception:
                close = None
        if close is None:
            close = get_close_on_date(und, d)      # terugval: bron per datum
        if close is None:
            out["missing"].append(d)
            continue
        close = round(close, 4)
        prev = existing.get(d)
        if prev is not None and abs(float(prev.get("close") or 0.0) - close) < 5e-5:
            out["skipped"] += 1                 # stond er al en klopt nog steeds
            continue
        _db.save_fcpe_reading(ticker, d, close, source=f"auto:{und}")
        if prev is None:
            out["added"] += 1
        else:
            out["corrected"] += 1
            logger.info(f"fcpe_sync_readings({ticker}): waarneming {d} bijgewerkt van "
                        f"{prev.get('close')} naar {close}.")
    if out["missing"]:
        logger.warning(f"fcpe_sync_readings({ticker}): geen slotkoers voor "
                       f"{len(out['missing'])} datum(s), o.a. {out['missing'][:3]}")
    return out


def _fcpe_formula_params(cfg: dict) -> dict:
    """De parameters van de fondsformule uit de opgeslagen configuratie.

    Bewust op één plaats: de actuele waarde (fcpe_value) en de historische reeks
    (get_price_series) moeten met exact dezelfde parameters rekenen, anders zou de
    grafiek een ander fonds tonen dan het dashboard.
    """
    return {
        "n_readings":         int(cfg.get("n_readings") or 60),
        "reference_price":    float(cfg.get("reference_price") or 0.0),
        "alpha":              float(cfg.get("alpha") or 0.0),
        "subscription_price": float(cfg.get("subscription_price") or 0.0),
        "start_date":         cfg.get("start_date"),
        "annual_rate":        float(cfg.get("annual_rate", fcpe.DEFAULT_ANNUAL_RATE)),
        "maturity_date":      cfg.get("maturity_date"),
        "maturity_return":    cfg.get("maturity_return"),
        "md_entries":         cfg.get("md_entries"),
    }


def fcpe_value(ticker: str, cfg: dict | None = None, on_date: str | None = None,
               spot: float | None = None, spot_currency: str | None = None,
               auto_sync: bool = True) -> tuple[dict | None, str | None]:
    """Waarde van één deelbewijs volgens de fondsformule, met alle tussenstappen."""
    import database as _db
    cfg = cfg or _fcpe_cfg(ticker)
    if not cfg:
        return None, None
    und = cfg["underlying_ticker"]
    if spot is None:
        spot, spot_currency = (get_close_on_date(und, on_date), cfg.get("currency", "EUR")) \
            if on_date else get_current_price(und)
    if auto_sync:
        try:
            fcpe_sync_readings(ticker, cfg)
        except Exception as exc:
            logger.warning(f"fcpe_value({ticker}): aanvullen waarnemingen faalde: {exc}")
    readings = _db.get_fcpe_readings(ticker, upto=on_date)
    res = fcpe.part_value(readings, spot=spot, on_date=on_date,
                          **_fcpe_formula_params(cfg))
    return res, (spot_currency or "EUR")


def _fail_limit_reached(ticker: str) -> bool:
    try:
        import database as _db
        return _db.get_price_fail_count(ticker) >= MAX_PRICE_FAILURES
    except Exception:
        return False


def get_current_price(ticker: str, _depth: int = 0) -> tuple[float | None, str | None]:
    """Actuele koers + munt. De ISIN is de bron van waarheid voor koersopzoeking
    (uniek en ondubbelzinnig, i.t.t. een Yahoo-ticker met beurssuffix). Volgorde:
    1) ISIN → (gecachet) Yahoo-symbool, 2) ISIN → externe niet-Yahoo-bronnen,
    3) de opgeslagen ticker rechtstreeks op Yahoo (enkel als er géén ISIN is, of de
    ISIN niets oplevert), 4) handmatige koers als allerlaatste redmiddel.

    Faalden zonet nog ALLE online bronnen voor dit ticker, dan worden ze de
    eerstvolgende 30 minuten overgeslagen (rechtstreeks naar de handmatige koers) —
    dat scheelt 4+ netwerkcalls en flink wat logregels bij elke koersverversing
    (om de 5 min) voor een effect dat toch bij geen enkele bron gevonden wordt."""
    cached_price, cached_cur = _cached(ticker)
    if cached_price is not None:
        return cached_price, cached_cur

    # Afgeleide koers: dit activum (bv. een FCPE-werkgeversfonds met een QS-ISIN)
    # heeft géén eigen notering; zijn waarde is een formule op een onderliggend
    # activum. De hele bronnenketen overslaan is hier correct én essentieel — elke
    # onlinepoging voor zo'n ISIN is bij voorbaat zinloos, en de faalteller van dit
    # activum mag niet oplopen door iets wat geen fout is. Faalt de ONDERLIGGENDE
    # koers, dan blijft die fout bij het onderliggende activum (eigen teller/log).
    # Fondsformule (FCPE): waarde uit het gemiddelde van de maandelijkse waarnemingen.
    # Staat vóór de lineaire afgeleide koers: een fonds kan maar één methode hebben, en
    # deze is de nauwkeurigste wanneer ze ingesteld is.
    fcfg = _fcpe_cfg(ticker)
    if fcfg:
        res, cur = fcpe_value(ticker, fcfg)
        if res is not None:
            _store(ticker, res["value"], cur or "EUR")
            return res["value"], cur or "EUR"
        mp = _manual_fallback(ticker)
        if mp:
            return mp["price"], mp["currency"]
        logger.warning(f"get_current_price({ticker}): fondsformule kon niet gerekend "
                       "worden (geen koers voor de onderliggende waarde of parameters "
                       "onvolledig).")
        return None, None

    dcfg = _derived_cfg(ticker)
    if dcfg:
        if _depth >= _DERIVED_MAX_DEPTH:
            logger.warning(f"get_current_price({ticker}): afgeleide-koersketen dieper dan "
                           f"{_DERIVED_MAX_DEPTH} stappen (mogelijk circulair) — gestopt.")
            return None, None
        up, ucur = get_current_price(dcfg["underlying_ticker"], _depth=_depth + 1)
        if up is not None:
            p = derived_value(up, dcfg)
            _store(ticker, p, ucur or "EUR")
            return p, ucur or "EUR"
        # Onderliggende zonder koers: laatste redmiddel = handmatige koers. NOOIT
        # stilzwijgend een oude of verzonnen waarde (de laatst bekende koers wordt pas in
        # get_prices_for_tickers gebruikt, en daar altijd als 'oud' gemarkeerd).
        mp = _manual_fallback(ticker)
        if mp:
            return mp["price"], mp["currency"]
        logger.warning(f"get_current_price({ticker}): geen koers voor onderliggende waarde "
                       f"{dcfg['underlying_ticker']} en geen handmatige koers.")
        return None, None

    # Enkel-handmatig: dit effect is nergens publiek genoteerd (bv. een niet-beursgenoteerde
    # warrant). Sla álle onlinebronnen over — anders kost elke koersverversing vijf mislukte
    # netwerkcalls en evenveel foutregels in de log, voor een koers die er toch niet is.
    try:
        import database as _db
        if _db.is_manual_only(ticker):
            mp = _db.get_manual_price(ticker)
            if mp:
                _store(ticker, mp["price"], mp["currency"])
                return mp["price"], mp["currency"]
            logger.info(f"get_current_price({ticker}): staat op 'enkel handmatig', maar er is "
                        "geen handmatige koers ingesteld.")
            return None, None

        n_fail = _db.get_price_fail_count(ticker)
        # Teller op nul terwijl dit proces het activum nog overslaat: het andere proces
        # (app of planner) vond intussen wel een koers, of je heractiveerde het.
        if n_fail == 0 and ticker in _FAIL_CACHE and _db.get_asset(ticker):
            _FAIL_CACHE.pop(ticker, None)

        # Faalgrens: tien keer op rij niets gevonden bij álle bronnen, met werkend
        # internet. Dan nog maar een poging per dag: genoeg om vanzelf te herstellen,
        # weinig genoeg om geen netwerkcalls en logregels te verspillen.
        if (n_fail >= MAX_PRICE_FAILURES
                and (time.time() - _FAIL_CACHE.get(ticker, 0)) < GIVEN_UP_RETRY):
            mp = _db.get_manual_price(ticker)
            if mp:
                _store(ticker, mp["price"], mp["currency"])
                return mp["price"], mp["currency"]
            if ticker not in _GIVEN_UP_LOGGED:
                _GIVEN_UP_LOGGED.add(ticker)
                logger.warning(
                    f"get_current_price({ticker}): {MAX_PRICE_FAILURES}x na elkaar geen koers "
                    "gevonden bij geen enkele bron — nog een poging per dag voor dit activum. "
                    "Zet een handmatige koers, of heractiveer het ophalen op de Activa-pagina.")
            return None, None
    except Exception as exc:
        logger.warning(f"get_current_price({ticker}): status-check faalde ({exc})")

    recently_failed = ((time.time() - _FAIL_CACHE.get(ticker, 0)) < FAIL_CACHE_TTL
                       or _net_known_offline())

    isin = _asset_isin(ticker)
    ticker_is_isin = _isin_valid(ticker.strip().upper())
    if not _isin_valid(isin) and ticker_is_isin:
        isin = ticker.strip().upper()

    price, currency = None, None
    want = _asset_currency(ticker)
    # Een koers in een ANDERE munt dan die van het activum is enkel een noodoplossing:
    # ze wordt bijgehouden en pas gebruikt als geen enkele bron de juiste munt levert.
    # (Ze blijft dan wel correct gelabeld met haar eigen munt, zodat de omrekening
    # naar EUR klopt — maar je ziet dan bv. de Londense USD-notering i.p.v. de
    # EUR-notering waarop je kocht.)
    fallback: tuple[float, str, str] | None = None

    def _fits(cur) -> bool:
        return (not want) or _currency_eq(cur or "EUR", want)

    if not recently_failed:
        # 1) ISIN → Yahoo-notering in de munt van het activum (onthouden symbool
        #    eerst, zie _asset_yahoo_symbol)
        yahoo_ok = False
        if _isin_valid(isin):
            sym, yahoo_ok = _asset_yahoo_symbol(ticker)
            if sym and yahoo_ok:
                p, c = _price_from_yahoo_symbol(sym)
                if p is not None:
                    if _fits(c):
                        price, currency = p, c
                    else:
                        fallback = (p, c, f"Yahoo {sym}")

        # 2) Externe (niet-Yahoo) bronnen op basis van de ISIN — de eerste die in de
        #    juiste munt antwoordt, wint
        if price is None and _isin_valid(isin):
            for provider in _ISIN_PROVIDERS:
                p, c = provider(isin)
                if p is None:
                    continue
                if _fits(c):
                    price, currency = p, c
                    break
                if fallback is None:
                    fallback = (p, c, provider.__name__)

        # 3) De opgeslagen ticker rechtstreeks op Yahoo — enkel als terugval (geen
        #    ISIN, of de ISIN leverde niets op). Niet bij een ISIN-als-ticker:
        #    yfinance gooit dan een exception zodra Yahoo de ISIN niet kent
        #    ("Invalid ISIN number").
        if price is None and not ticker_is_isin:
            p, c = _price_from_yahoo_symbol(ticker)
            if p is not None:
                if _fits(c):
                    price, currency = p, c
                elif fallback is None:
                    fallback = (p, c, f"Yahoo {ticker}")

        # 3b) Yahoo-notering in een andere munt (vroeger gedrag) — enkel als er nog
        #     helemaal niets gevonden is
        if price is None and fallback is None and _isin_valid(isin) and not yahoo_ok:
            legacy = _resolved_symbol(ticker) or _yahoo_symbol_for_isin(isin)
            if legacy:
                p, c = _price_from_yahoo_symbol(legacy)
                if p is not None:
                    fallback = (p, c, f"Yahoo {legacy}")

        if price is None and fallback is not None:
            price, currency, src = fallback
            if ticker not in _CURRENCY_MISMATCH_LOGGED:
                _CURRENCY_MISMATCH_LOGGED.add(ticker)
                logger.warning(
                    f"get_current_price({ticker}): geen enkele bron levert een koers in "
                    f"{want} (de munt van het activum) — koers in {currency} via {src} "
                    "gebruikt en omgerekend. Controleer de munt van het activum.")

    # Niets gevonden: ligt het aan het activum of aan de verbinding? (Vóór de handmatige
    # koers, want die hangt van dit antwoord af.)
    offline = price is None and (_net_known_offline()
                                 or (not recently_failed and not _internet_ok()))

    # 4) Handmatige koers — laatste redmiddel
    if price is None:
        mp = _manual_fallback(ticker)
        if mp:
            # Voorbij de faalgrens: de volgende poging pas over een dag.
            if ticker in _GIVEN_UP_LOGGED or _fail_limit_reached(ticker):
                if not offline:
                    _FAIL_CACHE[ticker] = time.time()
            else:
                _FAIL_CACHE.pop(ticker, None)
            return mp["price"], mp["currency"]

    if price is not None:
        _net_mark_ok()
        price = float(price)
        currency = currency or "EUR"
        _store(ticker, price, currency)
        _FAIL_CACHE.pop(ticker, None)
        # Gelukt: de faalteller terug op nul. Een tijdelijke storing mag een activum niet
        # stilaan naar de faalgrens duwen.
        try:
            import database as _db
            if _db.get_price_fail_count(ticker):
                _db.reset_price_failures(ticker)
                _GIVEN_UP_LOGGED.discard(ticker)
        except Exception:
            pass
        return price, currency

    # Geen internet, of de bronnen werden daarnet al geprobeerd: dit was geen echte poging
    # en telt dus niet mee. (Vroeger telde elke ronde van 5 minuten, ook tijdens de 30
    # minuten waarin de bronnen bewust overgeslagen werden: tien tellen waren zo op na
    # drie kwartier in plaats van na tien pogingen.)
    if offline or recently_failed:
        return None, None
    _FAIL_CACHE[ticker] = time.time()
    try:
        import database as _db
        n = _db.record_price_failure(ticker)
        if n == MAX_PRICE_FAILURES:
            logger.warning(
                f"get_current_price({ticker}): {n}e mislukte poging op rij — koersophaling "
                "wordt voor dit activum beperkt tot een poging per dag. Zet een handmatige "
                "koers, of heractiveer het ophalen op de Activa-pagina.")
        elif n and n % 3 == 0:
            logger.info(f"get_current_price({ticker}): {n}/{MAX_PRICE_FAILURES} mislukte "
                        "pogingen op rij.")
    except Exception:
        pass
    return None, None


def get_prices_for_tickers(tickers: list[str], max_stale_minutes: int | None = None,
                           allow_stale: bool = True) -> dict[str, dict]:
    """Koersen voor een lijst tickers.

    allow_stale=True: vindt geen enkele bron een koers, dan komt de LAATST BEKENDE koers
    uit price_history terug, gemarkeerd met 'stale': True en 'as_of' (het tijdstip). Een
    positie zonder koers telt anders voor nul mee, waardoor de portefeuille bij een
    internetstoring lijkt in te storten. Wie koersen WEGSCHRIJFT, geeft allow_stale=False
    mee: een oude koers mag nooit met een nieuw tijdstip in de historiek belanden.

    max_stale_minutes=None (standaard, gedrag van de scheduler): alles live
    ophalen, maar nu PARALLEL i.p.v. een voor een - de totale duur wordt zo
    ongeveer die van het traagste effect i.p.v. de som van allemaal.

    max_stale_minutes=<n> (gebruikt door de app): lees eerst de recentste
    opgeslagen koers uit price_history (die de scheduler elke 5 minuten al
    bijwerkt in een apart proces). Is die jonger dan n minuten, dan is er GEEN
    enkele netwerkcall nodig en laadt de pagina vrijwel meteen. Enkel tickers
    zonder (verse) opgeslagen koers worden nog live (parallel) opgehaald."""
    result: dict[str, dict] = {}
    remaining = list(tickers)

    if max_stale_minutes is not None and remaining:
        try:
            import database as _db
            from datetime import datetime as _dt
            stored = _db.get_latest_prices(remaining)
            now = _dt.now()
            fresh_remaining = []
            for t in remaining:
                row = stored.get(t.upper())
                age_ok = False
                if row:
                    try:
                        ts = _dt.strptime(row["timestamp"][:19], "%Y-%m-%d %H:%M:%S")
                        age_ok = (now - ts).total_seconds() < max_stale_minutes * 60
                    except (ValueError, TypeError):
                        age_ok = False
                if row and age_ok:
                    cur = row.get("currency") or "EUR"
                    result[t] = {"price": row["price"], "currency": cur}
                    # Ook in de in-memory cache: losse get_current_price-aanroepen
                    # elders in de app (detailweergaves e.d.) zijn dan even snel.
                    _store(t, float(row["price"]), cur)
                else:
                    fresh_remaining.append(t)
            remaining = fresh_remaining
        except Exception as e:
            logger.warning(f"get_prices_for_tickers: opgeslagen koersen lezen faalde ({e}) "
                           "- terugval op live ophalen")

    if remaining:
        from concurrent.futures import ThreadPoolExecutor
        # Eén snelle controle vooraf: zonder internet hoeft niet elk activum eerst op elke
        # bron te wachten.
        _internet_ok()
        workers = min(8, len(remaining))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for ticker, (price, currency) in zip(remaining, ex.map(get_current_price, remaining)):
                result[ticker] = {"price": price, "currency": currency}

    missing = [t for t in result if result[t]["price"] is None]
    if allow_stale and missing:
        try:
            import database as _db
            last = _db.get_latest_prices(missing)
            for t in missing:
                row = last.get(t.upper())
                if row and row.get("price") is not None:
                    result[t] = {"price": float(row["price"]),
                                 "currency": row.get("currency") or "EUR",
                                 "stale": True, "as_of": row["timestamp"]}
        except Exception as e:
            logger.warning(f"get_prices_for_tickers: laatst bekende koersen lezen faalde ({e})")
    return result


def get_exchange_rate(from_currency: str, to_currency: str = "EUR") -> float | None:
    """Actuele wisselkoers from_currency → to_currency."""
    if from_currency == to_currency:
        return 1.0
    pair = f"{from_currency}{to_currency}=X"
    cached_price, _ = _cached(pair)
    if cached_price is not None:
        return cached_price
    if _net_known_offline():
        return None
    try:
        tkr = yf.Ticker(pair)
        info = tkr.info
        rate = info.get("regularMarketPrice")
        if rate is None:
            hist = tkr.history(period="1d")
            if not hist.empty:
                rate = float(hist["Close"].iloc[-1])
        if rate:
            rate = float(rate)
            _store(pair, rate, to_currency)
            _remember_fx(pair, rate)
            return rate
    except Exception as e:
        logger.warning(f"get_exchange_rate({from_currency}/{to_currency}): {e}")
    return None


def _remember_fx(pair: str, rate: float):
    """Bewaar de laatst opgehaalde wisselkoers, voor de waardering tijdens een storing."""
    try:
        import json
        import database as _db
        _db.set_setting(f"fx_last_{pair}", json.dumps(
            {"rate": rate, "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}))
    except Exception as e:
        logger.info(f"_remember_fx({pair}): {e}")


_FX_FAIL: dict[str, float] = {}   # munt -> epoch van de laatste mislukte ophaling


def valuation_rate(currency: str) -> tuple[float | None, str | None]:
    """(wisselkoers naar EUR, tijdstip) om een POSITIE te waarderen. Het tijdstip is None
    bij een actuele koers; lukt ophalen niet, dan komt de laatst bekende koers terug met
    het tijdstip erbij.

    Bewust gescheiden van get_exchange_rate: die wordt ook gebruikt om transacties en
    dividenden te BOEKEN, en daar mag nooit ongemerkt een oude koers in terechtkomen."""
    if currency == "EUR":
        return 1.0, None
    # Na een mislukking een minuut wachten: anders doet elke positie in die munt opnieuw
    # een trage, mislukkende netwerkcall.
    if (time.time() - _FX_FAIL.get(currency, 0)) >= 60:
        rate = get_exchange_rate(currency, "EUR")
        if rate:
            _FX_FAIL.pop(currency, None)
            return rate, None
        _FX_FAIL[currency] = time.time()
    try:
        import json
        import database as _db
        last = json.loads(_db.get_setting(f"fx_last_{currency}EUR=X") or "{}")
        if last.get("rate"):
            return float(last["rate"]), last.get("ts")
    except Exception as e:
        logger.warning(f"valuation_rate({currency}): {e}")
    return None, None


def convert_to_eur(amount: float, currency: str) -> float | None:
    rate, _as_of = valuation_rate(currency)
    return amount * rate if rate else None


# ── Historische data ─────────────────────────────────────────────────────────

def get_close_on_date(ticker: str, on_date: str, _depth: int = 0) -> float | None:
    """Slotkoers (in de munt van het activum) op of vlak vóór 'YYYY-MM-DD'. Voor het fotomoment
    (31/12/2025). auto_adjust=False zodat de koers de werkelijke slotkoers van die
    dag is (zonder latere split-/dividendcorrectie). Is het ticker een ISIN zonder
    Yahoo-notering (bv. een warrant), dan wordt eerst een Yahoo-symbool opgezocht,
    anders teruggevallen op onvista of Börse Frankfurt (beide echte HISTORISCHE
    koersen) — geen rauwe ISIN naar yfinance (dat gooit een 'Invalid ISIN number'-
    exception), en bewust GEEN actuele koers als terugval: dat zou een foutieve
    (want niet-historische) fotomomentwaarde in de belastingberekening kunnen
    invoeren. Geen resultaat betekent meestal gewoon dat dit effect op 31/12/2025
    nog niet bestond of niet verhandeld werd (bv. een pas in 2026 uitgegeven
    warrant) — dan is er sowieso geen fotomomentwaarde nodig."""
    # Fondsformule: de historische waarde is de formule toegepast op de waarnemingen
    # die op die datum al bestonden, plus de slotkoers van die dag voor de rest. Zo
    # klopt ook het fotomoment (31/12/2025) voor deze fondsen.
    fcfg = _fcpe_cfg(ticker)
    if fcfg:
        res, _ = fcpe_value(ticker, fcfg, on_date=on_date[:10])
        return res["value"] if res else None

    # Afgeleid activum: de historische slotkoers is per definitie de formule toegepast
    # op de historische slotkoers van de ONDERLIGGENDE waarde.
    dcfg = _derived_cfg(ticker)
    if dcfg:
        if _depth >= _DERIVED_MAX_DEPTH:
            logger.warning(f"get_close_on_date({ticker}): afgeleide-koersketen te diep "
                           "(mogelijk circulair) — gestopt.")
            return None
        up = get_close_on_date(dcfg["underlying_ticker"], on_date, _depth=_depth + 1)
        return derived_value(up, dcfg) if up is not None else None
    def _yahoo_close(sym: str) -> float | None:
        try:
            d = datetime.strptime(on_date[:10], "%Y-%m-%d")
            start = (d - timedelta(days=10)).strftime("%Y-%m-%d")
            end = (d + timedelta(days=1)).strftime("%Y-%m-%d")
            hist = yf.Ticker(sym).history(start=start, end=end, auto_adjust=False)
            if not hist.empty:
                return round(float(hist["Close"].iloc[-1]), 4)
        except Exception as e:
            logger.warning(f"get_close_on_date({ticker},{on_date}) via {sym}: {e}")
        return None

    cand = (ticker or "").strip().upper()
    isin = _asset_isin(ticker) or (cand if _isin_valid(cand) else "")
    want = _asset_currency(ticker)
    # Zelfde notering als de actuele koers: die in de munt van het activum.
    sym, cur_ok = _asset_yahoo_symbol(ticker)
    if sym and cur_ok:
        p = _yahoo_close(sym)
        if p is not None:
            return p
    # Geen Yahoo-notering in de juiste munt: onvista / Börse Frankfurt noteren de
    # Europese plaatsen in EUR — enkel bruikbaar als het activum in EUR staat.
    if _isin_valid(isin) and (not want or want == "EUR"):
        price = _onvista_close_on_date(isin, on_date)
        if price is not None:
            return price
        price = _dbg_close_on_date(isin, on_date)
        if price is not None:
            return price
    # Laatste mogelijkheid: de notering in een andere munt, omgerekend met de
    # wisselkoers van DIE dag (nooit 1,0).
    if sym and not cur_ok:
        p = _yahoo_close(sym)
        src = _yahoo_symbol_currency(sym)
        if p is not None and want:
            if _iso_currency(src) and _iso_currency(want):
                r_from = get_historical_exchange_rate(src, on_date[:10]) if src != "EUR" else 1.0
                r_to = get_historical_exchange_rate(want, on_date[:10]) if want != "EUR" else 1.0
                if r_from and r_to:
                    return round(p * r_from / r_to, 4)
            logger.warning(f"get_close_on_date({ticker},{on_date}): enkel een koers in {src} "
                           f"via {sym}, niet om te rekenen naar {want}.")
            return None
        return p
    return None


def _dbg_close_on_date(isin: str, on_date: str) -> float | None:
    """Echte historische slotkoers via Börse Frankfurt (price_history), voor het
    fotomoment. Anders dan _price_deutsche_boerse (actuele koers) wordt hier
    specifiek rond on_date gezocht, niet vandaag."""
    try:
        d = datetime.strptime(on_date[:10], "%Y-%m-%d")
    except Exception:
        return None
    for mic in _dbg_available_mics(isin)[:6]:
        data = _dbg_request("price_history",
                           {"isin": isin, "mic": mic, "limit": 30, "offset": 0,
                            "minDate": (d - timedelta(days=10)).strftime("%Y-%m-%d"),
                            "maxDate": (d + timedelta(days=1)).strftime("%Y-%m-%d"),
                            "cleanSplit": False, "cleanPayout": False,
                            "cleanSubscription": False})
        if isinstance(data, dict) and data.get("data"):
            rows = sorted(data["data"], key=lambda r: r.get("date") or "", reverse=True)
            for r in rows:
                price = _to_float(r.get("close") or r.get("last"))
                if price:
                    return round(price, 4)
    return None


_FX_HIST_CACHE: dict[tuple, float] = {}


def get_historical_exchange_rate(from_currency: str, on_date: str,
                                 to_currency: str = "EUR") -> float | None:
    """
    Wisselkoers from→to op (of vlak vóór) een specifieke datum 'YYYY-MM-DD'.
    Gebruikt voor het correct omrekenen van transacties op hun eigen datum.

    Permanent gecachet per (from, to, datum): een AFGESLOTEN handelsdag heeft een
    vaste slotkoers die niet meer verandert. Zonder deze cache leverde elke aparte
    aanroep (bv. één keer voor de TOB-preview, één keer bij het opslaan) een eigen
    netwerkcall op — bij een tijdelijke hapering viel die aparte call terug op de
    ACTUELE koers, waardoor TOB en het opgeslagen EUR-bedrag op een net iets andere
    koers gebaseerd konden zijn. Met deze cache geeft dezelfde (munt, datum)-combinatie
    binnen één sessie altijd exact dezelfde koers terug. De terugval-op-actuele-koers
    wordt bewust NIET gecachet, zodat een latere aanroep alsnog de echte historische
    koers kan ophalen zodra die (weer) beschikbaar is.
    """
    if from_currency == to_currency:
        return 1.0
    key = (from_currency, to_currency, str(on_date)[:10])
    if key in _FX_HIST_CACHE:
        return _FX_HIST_CACHE[key]
    pair = f"{from_currency}{to_currency}=X"
    try:
        d = datetime.strptime(on_date[:10], "%Y-%m-%d")
        start = (d - timedelta(days=7)).strftime("%Y-%m-%d")
        end = (d + timedelta(days=1)).strftime("%Y-%m-%d")
        hist = yf.Ticker(pair).history(start=start, end=end)
        if not hist.empty:
            rate = float(hist["Close"].iloc[-1])
            _FX_HIST_CACHE[key] = rate
            return rate
    except Exception as e:
        logger.warning(f"get_historical_exchange_rate({pair},{on_date}): {e}")
    # Val terug op de actuele koers als historisch niet lukt (bewust niet gecachet)
    return get_exchange_rate(from_currency, to_currency)


def get_dividend_history(ticker: str, start: str | None = None) -> list[dict]:
    """Uitgekeerde dividenden PER AANDEEL van de onderliggende waarde, oudste eerst.

    Bedoeld om de majorations van een FCPE-fonds voor te stellen. De datum is de
    ex-datum zoals Yahoo ze levert; die kan een dag verschillen van de betaaldatum
    die de beheerder in zijn afrekening zet. Daarom is het resultaat een VOORSTEL dat
    de gebruiker bevestigt, en geen automatische invulling.

    Voor een gekoppeld activum heeft de vraag geen betekenis: een fonds keert zelf
    geen dividend per aandeel uit. We volgen dan de onderliggende waarde.
    """
    fcfg = _fcpe_cfg(ticker)
    if fcfg:
        return get_dividend_history(fcfg["underlying_ticker"], start)
    dcfg = _derived_cfg(ticker)
    if dcfg:
        return get_dividend_history(dcfg["underlying_ticker"], start)

    sym = _yf_symbol(ticker) or ticker
    key = f"div:{sym}:{start}"
    entry = _HIST_CACHE.get(key)
    if entry and (time.time() - entry[0]) < HIST_TTL:
        return entry[1]
    try:
        ser = yf.Ticker(sym).dividends
    except Exception as exc:
        logger.warning(f"get_dividend_history({ticker}): {exc}")
        return []
    if ser is None or not len(ser):
        return []
    out = []
    lo = (start or "")[:10]
    for ts, val in ser.items():
        try:
            d = ts.date().isoformat()
            amount = float(val)
        except Exception:
            continue
        if amount > 0 and (not lo or d >= lo):
            out.append({"date": d, "amount": amount})
    out.sort(key=lambda r: r["date"])
    _HIST_CACHE[key] = (time.time(), out)
    return out


def _as_date(v) -> str | None:
    """Wat een gegevensbron als datum teruggeeft, omzetten naar 'JJJJ-MM-DD'.

    Yahoo levert die datums in minstens drie gedaanten: een unix-tijdstempel, een
    datetime/date, of gewoon een tekst. Ze elk apart afhandelen op de plek waar ze
    toevallig opduiken, is vragen om een stille fout — vandaar één omzetting.
    """
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            # Yahoo gebruikt seconden sinds 1970; alles onder 1e11 is dus geen ms.
            if v <= 0:
                return None
            return datetime.fromtimestamp(float(v), tz=timezone.utc).date().isoformat()
        if hasattr(v, "date") and not isinstance(v, str):
            return v.date().isoformat()
        if isinstance(v, date_cls):
            return v.isoformat()
        s = str(v).strip()[:10]
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            datetime.strptime(s, "%Y-%m-%d")
            return s
    except Exception:
        return None
    return None


def _divcal_yahoo(sym: str, history_years: int, base_ticker: str) -> tuple[list[dict], str]:
    """Yahoo als basisbron: de volledige uitkeringshistoriek plus de eerstvolgende
    aankondiging. Geeft (rijen, munt).

    De historiek bevat ELKE uitkering apart, dus ook een interimdividend (acompte)
    naast het saldodividend — die staan er gewoon als twee lijnen met hun eigen
    ex-datum. Wat Yahoo NIET geeft, is de betaaldatum van voorbije uitkeringen: die
    kent het enkel voor de eerstvolgende. Die blijft dus leeg in plaats van geraden.
    """
    rows: dict[str, dict] = {}
    currency = "EUR"
    try:
        tkr = yf.Ticker(sym)
    except Exception as exc:
        logger.warning(f"_divcal_yahoo({sym}): {exc}")
        return [], currency

    start = (datetime.now() - timedelta(days=int(history_years) * 366)).strftime("%Y-%m-%d")
    for h in get_dividend_history(base_ticker, start):
        rows[h["date"]] = {"ex_date": h["date"], "pay_date": None,
                           "amount": h["amount"], "currency": currency,
                           "source": "yahoo", "note": None}

    info = {}
    try:
        info = tkr.info or {}
    except Exception as exc:
        logger.info(f"_divcal_yahoo({sym}): info niet beschikbaar ({exc})")
    currency = (info.get("currency") or currency).upper()
    for r in rows.values():
        r["currency"] = currency

    cal = {}
    try:
        cal = tkr.calendar or {}
    except Exception as exc:
        logger.info(f"_divcal_yahoo({sym}): calendar niet beschikbaar ({exc})")
    if not isinstance(cal, dict):
        cal = {}

    ex = _as_date(cal.get("Ex-Dividend Date")) or _as_date(info.get("exDividendDate"))
    pay = _as_date(cal.get("Dividend Date")) or _as_date(info.get("dividendDate"))
    # Enkel 'lastDividendValue' is een bedrag PER UITKERING. 'dividendRate' is het
    # jaarbedrag: bij een kwartaaldividend zou dat vier keer te hoog staan, en bij een
    # aandeel met een acompte en een saldo klopt geen van beide. Een kalender die een
    # verkeerd bedrag aankondigt is erger dan een kalender zonder bedrag.
    try:
        amount = float(info["lastDividendValue"]) if info.get("lastDividendValue") else None
    except (TypeError, ValueError):
        amount = None
    if amount is not None and amount <= 0:
        amount = None
    if ex:
        cur = rows.get(ex, {})
        rows[ex] = {"ex_date": ex,
                    "pay_date": pay or cur.get("pay_date"),
                    "amount": cur.get("amount") or amount,
                    "currency": currency,
                    "source": "yahoo",
                    "note": ("aangekondigd" if ex >= datetime.now().strftime("%Y-%m-%d")
                             else None)}
    return list(rows.values()), currency


FMP_BASE = "https://financialmodelingprep.com/stable"


def fmp_key() -> str:
    """API-sleutel voor Financial Modeling Prep, of "" als er geen ingesteld is."""
    try:
        import database as _db
        return (_db.get_setting("fmp_api_key", "") or "").strip()
    except Exception:
        return ""


def _divcal_fmp(symbol: str) -> list[dict]:
    """Financial Modeling Prep als tweede bron — enkel als er een sleutel ingesteld is.

    Waarom deze bron erbij: Yahoo kent van voorbije uitkeringen alleen de ex-datum.
    FMP geeft per uitkering ook de BETAALDATUM (paymentDate) en de frequentie, en
    zet een acompte en een saldo als aparte lijnen met elk hun eigen datums. Dat is
    precies wat een kalender op betaaldatum nodig heeft.

    Let op: op het gratis plan van FMP zitten alleen Amerikaanse noteringen; voor
    Euronext-namen heb je een betalend plan nodig. Zonder sleutel wordt deze bron
    gewoon overgeslagen en blijft alles werken op Yahoo alleen.
    """
    key = fmp_key()
    if not key or not symbol:
        return []
    import requests
    try:
        resp = requests.get(f"{FMP_BASE}/dividends",
                            params={"symbol": symbol, "apikey": key}, timeout=12)
    except Exception as exc:
        logger.info(f"_divcal_fmp({symbol}): {exc}")
        return []
    if resp.status_code != 200:
        logger.info(f"_divcal_fmp({symbol}): HTTP {resp.status_code}")
        return []
    try:
        data = resp.json()
    except Exception as exc:
        logger.info(f"_divcal_fmp({symbol}): antwoord niet leesbaar ({exc})")
        return []
    if isinstance(data, dict):
        data = data.get("historical") or []          # ouder antwoordformaat
    if not isinstance(data, list):
        return []
    out = []
    for d in data:
        if not isinstance(d, dict):
            continue
        ex = _as_date(d.get("date"))
        if not ex:
            continue
        try:
            amt = float(d.get("dividend")) if d.get("dividend") is not None else None
        except (TypeError, ValueError):
            amt = None
        _freq = (d.get("frequency") or "").strip()
        out.append({"ex_date": ex,
                    "pay_date": _as_date(d.get("paymentDate")),
                    "amount": amt if (amt and amt > 0) else None,
                    "currency": None,     # FMP geeft geen munt; die komt van Yahoo
                    "source": "fmp",
                    "note": _freq or None})
    return out


def get_dividend_calendar(ticker: str, history_years: int = 3) -> list[dict]:
    """Uitkeringen van één activum: ex-datum, BETAALDATUM en bruto bedrag per aandeel.

    Levert lijnen {'ex_date', 'pay_date', 'amount', 'currency', 'source', 'note'},
    oplopend op ex-datum. Elke uitkering staat apart, dus een interimdividend
    (acompte) en het saldodividend zijn twee lijnen met elk hun eigen datums en
    bedrag — precies zoals ze ook uitbetaald worden.

    Twee bronnen, in deze volgorde:
      1. Yahoo — altijd. Volledige historiek van ex-datums en bedragen, plus de
         eerstevolgende aankondiging met haar betaaldatum.
      2. Financial Modeling Prep — enkel met een ingestelde sleutel. Vult vooral de
         BETAALDATUMS aan, die Yahoo van voorbije uitkeringen niet geeft.
    De bedragen van Yahoo krijgen voorrang (dat zijn de effectief uitgekeerde
    bedragen in de munt van de notering); FMP vult enkel aan wat ontbreekt.

    Dit is INFORMATIE, geen boeking: brutobedragen per aandeel vóór eender welke
    voorheffing, en een aankondiging kan nog wijzigen. Wat je effectief ontvangt,
    boek je zelf in — al kan dat met één klik vanuit de kalender.

    Een gekoppeld fonds (FCPE/afgeleid) keert zelf niets uit: dan volgen we de
    onderliggende waarde, net zoals get_dividend_history doet.
    """
    fcfg = _fcpe_cfg(ticker)
    if fcfg:
        return get_dividend_calendar(fcfg["underlying_ticker"], history_years)
    dcfg = _derived_cfg(ticker)
    if dcfg:
        return get_dividend_calendar(dcfg["underlying_ticker"], history_years)

    sym = _yf_symbol(ticker)
    if not sym:
        return []
    key = f"divcal:{sym}:{history_years}:{'k' if fmp_key() else '0'}"
    entry = _HIST_CACHE.get(key)
    if entry and (time.time() - entry[0]) < HIST_TTL:
        return entry[1]

    rows, currency = _divcal_yahoo(sym, history_years, ticker)
    by_ex = {r["ex_date"]: r for r in rows}

    _lo = (datetime.now() - timedelta(days=int(history_years) * 366)).strftime("%Y-%m-%d")
    for f in _divcal_fmp(sym):
        if f["ex_date"] < _lo:
            continue
        cur = by_ex.get(f["ex_date"])
        if cur is None:
            by_ex[f["ex_date"]] = {**f, "currency": currency}
            continue
        # Aanvullen, niet overschrijven: een betaaldatum die Yahoo niet heeft, is pure
        # winst; een bedrag dat Yahoo wél heeft, is het effectief uitgekeerde bedrag.
        if not cur.get("pay_date") and f.get("pay_date"):
            cur["pay_date"] = f["pay_date"]
            cur["source"] = "yahoo+fmp" if cur.get("source") == "yahoo" else cur["source"]
        if cur.get("amount") is None and f.get("amount") is not None:
            cur["amount"] = f["amount"]
        if not cur.get("note") and f.get("note"):
            cur["note"] = f["note"]

    out = sorted(by_ex.values(), key=lambda r: r["ex_date"])
    _HIST_CACHE[key] = (time.time(), out)
    return out


def refresh_dividend_calendar(tickers) -> dict:
    """Haal de dividendkalender op voor een reeks activa en bewaar ze.

    Geeft {'updated': {ticker: n}, 'empty': [...], 'errors': {ticker: melding}} terug.
    Een activum zonder gegevens is geen fout: lang niet elk aandeel keert uit, en een
    tracker die kapitaliseert al helemaal niet.
    """
    import database as _db
    res = {"updated": {}, "empty": [], "errors": {}}
    for t in tickers or []:
        try:
            rows = get_dividend_calendar(t)
        except Exception as exc:
            logger.warning(f"refresh_dividend_calendar({t}): {exc}")
            res["errors"][t] = str(exc)
            continue
        if not rows:
            res["empty"].append(t)
            continue
        res["updated"][t] = _db.save_dividend_calendar(t, rows)
    return res


# ── Voortschrijdend gemiddelde (200 dagen) ───────────────────────────────────

def get_moving_average(ticker: str, window: int = 200) -> dict | None:
    """Voortschrijdend gemiddelde over 'window' BEURSDAGEN, plus de verhouding van
    de huidige koers tot dat gemiddelde.

    Waarom beursdagen en geen kalenderdagen: het 200-daags gemiddelde is per afspraak
    200 slotkoersen, niet 200 dagen op de kalender. Er wordt daarom ruim opgehaald
    (ongeveer anderhalf jaar) en dan pas afgeteld.

    auto_adjust=False: de reeks moet de WERKELIJKE slotkoersen bevatten. Een
    dividendgecorrigeerde reeks ligt in het verleden lager, waardoor het gemiddelde
    te laag uitkomt en de verhouding te rooskleurig — precies de fout die je bij een
    signaallijn niet wil maken.

    Geeft None als er te weinig historiek is. Er wordt NOOIT met een korter venster
    gerekend zonder dat te zeggen: 'n' vermeldt op hoeveel slotkoersen het gemiddelde
    berust, en 'volledig' of dat er 'window' waren.
    """
    try:
        w = max(2, int(window))
    except (TypeError, ValueError):
        return None
    start = (datetime.now() - timedelta(days=int(w * 1.9) + 40)).strftime("%Y-%m-%d")
    try:
        series = get_price_series(ticker, start, auto_adjust=False)
    except Exception as exc:
        logger.warning(f"get_moving_average({ticker}): {exc}")
        return None
    if series is None or not len(series):
        return None
    try:
        vals = [float(v) for v in series.values if v == v]
    except Exception:
        return None
    if len(vals) < 2:
        return None
    used = vals[-w:]
    ma = sum(used) / len(used)
    if ma <= 0:
        return None
    last = vals[-1]
    return {
        "ticker": (ticker or "").upper(),
        "ma": round(ma, 6),
        "price": round(last, 6),
        "ratio": round(last / ma, 6),
        "ratio_pct": round((last / ma - 1) * 100, 4),
        "n": len(used),
        "window": w,
        "volledig": len(used) >= w,
        "laatste_datum": (series.index[-1].date().isoformat()
                          if hasattr(series.index[-1], "date") else None),
    }


def moving_average_map(tickers, window: int = 200) -> dict:
    """{TICKER: get_moving_average(...)} voor een reeks activa; stille overslag bij
    activa zonder bruikbare historiek."""
    out = {}
    for t in tickers or []:
        try:
            r = get_moving_average(t, window)
        except Exception as exc:
            logger.info(f"moving_average_map({t}): {exc}")
            continue
        if r:
            out[str(t).upper()] = r
    return out


def fcpe_spots(ticker: str, dates, cfg: dict | None = None) -> dict:
    """Slotkoers van de onderliggende waarde op elk van deze datums.

    Nodig om te kunnen kalibreren tegen de gepubliceerde NAV. De waarnemingen zelf
    dekken maar twaalf datums per jaar, en de beheerder publiceert zijn NAV niet
    noodzakelijk op diezelfde dagen — het ene fonds wordt op de 15e gewaardeerd, het
    andere op de 25e. Vroeger werden alleen de waarnemingsdata gebruikt, waardoor er
    voor zo'n fonds geen enkel bruikbaar punt overbleef en de kalibratie afhaakte met
    de melding dat er geen waarnemingen waren — terwijl die er wel degelijk stonden.

    De reeds vastgelegde waarnemingen krijgen voorrang: die zijn gecontroleerd. Voor
    de overige datums wordt de koershistoriek van de onderliggende waarde gebruikt,
    zonder dividendcorrectie, met de laatste slotkoers op of vóór die datum (zodat een
    NAV-datum die op een feestdag valt niet wegvalt).
    """
    import database as _db
    cfg = cfg or _fcpe_cfg(ticker) or {}
    und = cfg.get("underlying_ticker")
    want = sorted({str(d)[:10] for d in (dates or [])})
    out = {r["date"]: float(r["close"]) for r in _db.get_fcpe_readings(ticker)
           if r["date"] in want}
    missing = [d for d in want if d not in out]
    if not missing or not und:
        return out
    series = get_price_series(und, min(missing), None, auto_adjust=False)
    if series is None or not len(series):
        return out
    try:
        idx = [ts.date().isoformat() for ts in series.index]
        vals = [float(v) for v in series.values]
    except Exception as exc:
        logger.warning(f"fcpe_spots({ticker}): reeks onbruikbaar: {exc}")
        return out
    for d in missing:
        prev = [v for k, v in zip(idx, vals) if k <= d and v == v]
        if prev:
            out[d] = prev[-1]
    return out


def get_price_series(ticker: str, start: str, end: str | None = None,
                     auto_adjust: bool = True, _depth: int = 0):
    """
    Dagelijkse slotkoersen (native valuta) als pandas Series, geïndexeerd op datum.
    Cache: 1 uur. Geeft None bij fout. Is het ticker een ISIN zonder Yahoo-notering
    (bv. een warrant), dan wordt eerst een Yahoo-symbool opgezocht — geen rauwe ISIN
    naar yfinance (dat gooit een 'Invalid ISIN number'-exception).

    Voor een GEKOPPELD activum bestaat er geen reeks om op te halen: zijn waarde is
    een formule op een onderliggend activum. De reeks wordt dan gerekend in plaats van
    opgevraagd, met dezelfde formule en dezelfde parameters als de actuele koers. Zo
    verschijnen werkgeversfondsen ook in de gereconstrueerde historiek van 📈 Evolutie;
    daarvóór vielen ze daar weg omdat hun QS-ISIN bij Yahoo geen notering heeft.

    De onderliggende reeks wordt daarvoor ZONDER dividendcorrectie opgehaald
    (auto_adjust=False). Dat is geen detail: een gecorrigeerde reeks ligt in het
    verleden lager dan de werkelijke slotkoersen, en met een hefboom van 16 zou dat
    verschil de historische waarde van het fonds ver naast de werkelijkheid zetten.
    De formules van het reglement rekenen op de werkelijke slotkoers, niet op een
    herrekende.
    """
    # ── Fondsformule ────────────────────────────────────────────────────────
    # Per dag opnieuw: de waarnemingen die op DIE dag al bestonden, plus de slotkoers
    # van die dag voor alles wat toen nog openstond. Rekenen met waarnemingen die pas
    # later gebeurd zijn, zou de grafiek achteraf gelijk geven met kennis die er toen
    # niet was.
    # Gerekende reeksen worden bewust niet apart gecachet: de onderliggende reeks zit
    # al een uur in de cache en de berekening zelf is verwaarloosbaar. Zo werkt een
    # gewijzigde parameter of een gecorrigeerde waarneming meteen door in de grafiek
    # in plaats van pas een uur later.
    fcfg = _fcpe_cfg(ticker)
    if fcfg and _depth < _DERIVED_MAX_DEPTH:
        und = get_price_series(fcfg["underlying_ticker"], start, end,
                               auto_adjust=False, _depth=_depth + 1)
        if und is None or not len(und):
            return None
        try:
            import database as _db
            import pandas as _pd
            spots = {ts.date().isoformat(): float(v) for ts, v in und.items()
                     if v == v}
            rows = fcpe.value_series(_db.get_fcpe_readings(ticker), sorted(spots),
                                     spots=spots, **_fcpe_formula_params(fcfg))
            if not rows:
                return None
            return _pd.Series([r["value"] for r in rows],
                              index=_pd.to_datetime([r["date"] for r in rows]))
        except Exception as exc:
            logger.warning(f"get_price_series({ticker}): fondsformule faalde: {exc}")
            return None

    # ── Lineaire afgeleide koers ────────────────────────────────────────────
    dcfg = _derived_cfg(ticker)
    if dcfg:
        if _depth >= _DERIVED_MAX_DEPTH:
            logger.warning(f"get_price_series({ticker}): afgeleide-koersketen te diep "
                           "(mogelijk circulair) — gestopt.")
            return None
        und = get_price_series(dcfg["underlying_ticker"], start, end,
                               auto_adjust=False, _depth=_depth + 1)
        if und is None or not len(und):
            return None
        return und.map(lambda p: derived_value(p, dcfg))

    # Zelfde notering als de actuele koers (munt van het activum), zie _asset_yahoo_symbol.
    yf_ticker, cur_ok = _asset_yahoo_symbol(ticker)
    if not yf_ticker:
        return None  # geen Yahoo-notering voor deze ISIN; geen historische reeks beschikbaar
    key = f"series:{ticker}:{yf_ticker}:{start}:{end}:{int(bool(auto_adjust))}"
    entry = _HIST_CACHE.get(key)
    if entry and (time.time() - entry[0]) < HIST_TTL:
        return entry[1]
    try:
        end = end or (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        hist = yf.Ticker(yf_ticker).history(start=start, end=end, auto_adjust=auto_adjust)
        if hist.empty:
            return None
        series = hist["Close"].copy()
        series.index = series.index.tz_localize(None).normalize()
        if not cur_ok:
            # Enkel een notering in een andere munt beschikbaar: omrekenen naar de munt
            # van het activum. De rest van de app (📈 Evolutie, MA200, fotomoment) gaat
            # er immers van uit dat de reeks in de munt van het activum staat.
            series = _convert_series(series, _yahoo_symbol_currency(yf_ticker),
                                     _asset_currency(ticker), start, end)
            if series is None:
                return None
        _HIST_CACHE[key] = (time.time(), series)
        return series
    except Exception as e:
        logger.warning(f"get_price_series({ticker}): {e}")
        return None


def _iso_currency(cur) -> bool:
    c = (cur or "").strip()
    return len(c) == 3 and c.isalpha() and c.isupper() and c != "GBX"


def _convert_series(series, from_cur, to_cur, start: str, end: str | None = None):
    """Reeks van from_cur naar to_cur omrekenen met de DAGELIJKSE wisselkoers (via EUR).
    Geen bruikbare wisselkoers -> None: liever geen reeks dan een reeks in de verkeerde
    munt (nooit een stilzwijgende koers van 1,0)."""
    if _currency_eq(from_cur, to_cur):
        return series
    if not (_iso_currency(from_cur) and _iso_currency(to_cur)):
        logger.warning(f"_convert_series: kan {from_cur!r} → {to_cur!r} niet omrekenen.")
        return None
    try:
        factor = None
        idx = series.index
        for cur, sign in ((from_cur, 1), (to_cur, -1)):
            if cur == "EUR":
                continue
            fx = get_fx_series(cur, start, end)
            if fx is None or not len(fx):
                logger.warning(f"_convert_series: geen wisselkoersreeks {cur}/EUR.")
                return None
            fx = fx.reindex(fx.index.union(idx)).sort_index().ffill().bfill().reindex(idx)
            factor = (fx if sign > 0 else 1.0 / fx) if factor is None else \
                     (factor * fx if sign > 0 else factor / fx)
        return series if factor is None else (series * factor).dropna()
    except Exception as e:
        logger.warning(f"_convert_series({from_cur}->{to_cur}): {e}")
        return None


def get_fx_series(from_currency: str, start: str, end: str | None = None):
    """Dagelijkse wisselkoers from→EUR als pandas Series. None=1.0 (EUR)."""
    if from_currency == "EUR":
        return None
    return get_price_series(f"{from_currency}EUR=X", start, end)


# ── Beurstijden ──────────────────────────────────────────────────────────────

EXCHANGE_HOURS = {
    "ENX":   (9, 0,  17, 35, "Europe/Brussels"),
    "AMS":   (9, 0,  17, 35, "Europe/Amsterdam"),
    "EPA":   (9, 0,  17, 35, "Europe/Paris"),
    "EBR":   (9, 0,  17, 35, "Europe/Brussels"),
    "XETR":  (9, 0,  17, 35, "Europe/Berlin"),
    "NMS":   (15, 30, 22, 0, "US/Eastern"),
    "NYQ":   (15, 30, 22, 0, "US/Eastern"),
    "NGM":   (15, 30, 22, 0, "US/Eastern"),
}


def is_market_open(exchange: str) -> bool:
    now_brussels = datetime.now(ZoneInfo("Europe/Brussels"))
    if now_brussels.weekday() >= 5:
        return False
    hours = EXCHANGE_HOURS.get(exchange)
    if not hours:
        return False
    oh, om, ch, cm = hours[:4]
    tz = hours[4]
    now_local = datetime.now(ZoneInfo(tz))
    open_mins  = oh * 60 + om
    close_mins = ch * 60 + cm
    current_mins = now_local.hour * 60 + now_local.minute
    return open_mins <= current_mins < close_mins


def get_market_state(ticker: str, _depth: int = 0) -> str:
    # Afgeleid activum: de 'markt' van een FCPE is die van zijn onderliggende waarde
    # (bv. ENGIE op Euronext). Zo blijven de valse-vlakke-koersalarmen correct.
    fcfg = _fcpe_cfg(ticker)
    if fcfg and _depth < _DERIVED_MAX_DEPTH:
        return get_market_state(fcfg["underlying_ticker"], _depth=_depth + 1)
    dcfg = _derived_cfg(ticker)
    if dcfg and _depth < _DERIVED_MAX_DEPTH:
        return get_market_state(dcfg["underlying_ticker"], _depth=_depth + 1)
    sym = _yf_symbol(ticker)
    if not sym:
        return "UNKNOWN"
    try:
        info = yf.Ticker(sym).info
        return info.get("marketState", "CLOSED")
    except Exception:
        return "UNKNOWN"