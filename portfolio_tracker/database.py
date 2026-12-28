"""
database.py — SQLite persistence layer voor Portfolio Tracker

Uitbreidingen:
  • account (rekening/oorsprong) per transactie
  • costs / costs_currency / costs_eur (kosten per transactie, apart van TOB)
  • total_amount_eur / fx_rate (alles wordt in EUR bijgehouden)
  • beheerbare rekeningenlijst in settings
"""
import sqlite3
import os
import json
import logging
import shutil
import uuid
from datetime import datetime, date as _date, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

def default_data_dir() -> str:
    """Waar komt de data te staan?

    1. De omgevingsvariabele DATA_DIR wint altijd. Zo zet de Home Assistant add-on
       (via Dockerfile/run.sh) de map op /share/portfolio_tracker, en het Windows-
       startscript op een map naar keuze.
    2. Zonder die variabele hangt de standaard af van het platform. Op Linux blijft
       dat /app/data (het containerpad). Op Windows bestaat dat pad niet, dus valt
       de app terug op de gebruikelijke plek voor programmadata van een gebruiker.
       Zonder deze splitsing zou een directe start op Windows proberen te schrijven
       naar C:\\app\\data, wat afhankelijk van de rechten stilletjes elders belandt
       of botweg faalt.
    """
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "PortfolioTracker", "data")
    return "/app/data"


DATA_DIR = default_data_dir()
DB_PATH = os.path.join(DATA_DIR, "portfolio.db")

DEFAULT_ACCOUNT = "Niet toegewezen"


def _ensure_data_dir():
    Path(DATA_DIR).mkdir(parents=True, exist_ok=True)


def get_connection() -> sqlite3.Connection:
    _ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Create all tables, run migrations and seed default settings."""
    _ensure_data_dir()
    conn = get_connection()
    cur = conn.cursor()

    cur.executescript("""
        CREATE TABLE IF NOT EXISTS assets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT    NOT NULL UNIQUE,
            name        TEXT,
            asset_type  TEXT    DEFAULT 'stock',
            etf_subtype TEXT    DEFAULT 'distributing',
            currency    TEXT    DEFAULT 'EUR',
            exchange    TEXT,
            created_at  TEXT    DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS transactions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker            TEXT    NOT NULL,
            transaction_type  TEXT    NOT NULL CHECK(transaction_type IN ('buy','sell')),
            date              TEXT    NOT NULL,
            quantity          REAL    NOT NULL CHECK(quantity > 0),
            price_per_unit    REAL    NOT NULL CHECK(price_per_unit >= 0),
            total_amount      REAL    NOT NULL,
            currency          TEXT    DEFAULT 'EUR',
            tob_tax           REAL    DEFAULT 0,
            notes             TEXT,
            created_at        TEXT    DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS dividends (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker          TEXT,
            date            TEXT    NOT NULL,
            gross_amount    REAL    NOT NULL CHECK(gross_amount > 0),
            withholding_tax REAL    DEFAULT 0,
            currency        TEXT    DEFAULT 'EUR',
            notes           TEXT,
            created_at      TEXT    DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS price_history (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker    TEXT    NOT NULL,
            timestamp TEXT    NOT NULL,
            price     REAL    NOT NULL,
            currency  TEXT    DEFAULT 'EUR',
            UNIQUE(ticker, timestamp)
        );
        CREATE INDEX IF NOT EXISTS idx_price_ticker_ts ON price_history(ticker, timestamp);

        CREATE TABLE IF NOT EXISTS ai_evaluations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            evaluation_type TEXT    NOT NULL,
            timing          TEXT,
            content         TEXT    NOT NULL,
            tickers         TEXT,
            created_at      TEXT    DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS account_costs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            account     TEXT    NOT NULL,
            date        TEXT    NOT NULL,
            description TEXT,
            amount      REAL    NOT NULL,
            currency    TEXT    DEFAULT 'EUR',
            amount_eur  REAL,
            fx_rate     REAL    DEFAULT 1,
            created_at  TEXT    DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS ai_ratings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id     TEXT    NOT NULL,
            ticker       TEXT    NOT NULL,
            rating       TEXT    NOT NULL,
            price_target REAL,
            currency     TEXT    DEFAULT 'EUR',
            rationale    TEXT,
            model        TEXT,
            created_at   TEXT    DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_ai_ratings_batch ON ai_ratings(batch_id);
        CREATE INDEX IF NOT EXISTS idx_ai_ratings_ticker ON ai_ratings(ticker);

        CREATE TABLE IF NOT EXISTS price_target_history (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker    TEXT    NOT NULL,
            target    REAL    NOT NULL,      -- koersdoel in de native munt
            currency  TEXT    DEFAULT 'EUR',
            source    TEXT    NOT NULL,      -- 'manual' | 'ai'
            note      TEXT,                  -- bv. AI-model of 'via transactie'
            set_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_pth_ticker ON price_target_history(ticker, set_at);

        CREATE TABLE IF NOT EXISTS status_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT    NOT NULL,
            isin        TEXT,
            kind        TEXT    NOT NULL,   -- stale_price|flat_price|ticker_change|split|name_change
            severity    TEXT    DEFAULT 'warning',  -- info|warning|error
            message     TEXT,
            detail      TEXT,               -- JSON met specifieke gegevens
            detected_at TEXT    DEFAULT (datetime('now')),
            updated_at  TEXT    DEFAULT (datetime('now')),
            resolved_at TEXT,               -- gevuld wanneer de toestand niet meer geldt
            acknowledged INTEGER DEFAULT 0  -- door de gebruiker afgevinkt
        );
        CREATE INDEX IF NOT EXISTS idx_status_open ON status_events(ticker, kind, resolved_at);

        CREATE TABLE IF NOT EXISTS ma_cross_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT    NOT NULL,
            isin        TEXT,
            event_type  TEXT    NOT NULL,   -- golden_cross | death_cross
            cross_date  TEXT    NOT NULL,   -- datum (YYYY-MM-DD) van de slotkoers waarop
                                             -- MA50 en MA200 elkaar kruisten
            ma50        REAL,
            ma200       REAL,
            price       REAL,
            detected_at TEXT    DEFAULT (datetime('now')),
            UNIQUE(ticker, event_type, cross_date)
        );
        CREATE INDEX IF NOT EXISTS idx_ma_cross_ticker ON ma_cross_events(ticker, cross_date);

        CREATE TABLE IF NOT EXISTS market_ideas (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id        TEXT    NOT NULL,
            idea_date       TEXT    NOT NULL,   -- YYYY-MM-DD
            bucket          TEXT    NOT NULL,   -- defensive | moderate | speculative
            ticker          TEXT    NOT NULL,   -- Yahoo-symbool (met beurssuffix)
            name            TEXT,
            exchange        TEXT,
            isin            TEXT,
            currency        TEXT    DEFAULT 'EUR',
            rating          TEXT,               -- strong_buy .. strong_sell
            price_at_advice REAL,               -- koers (native) op het moment van het advies
            price_target    REAL,
            dividend_yield  REAL,
            horizon         TEXT,
            rationale       TEXT,
            catalysts       TEXT,
            risks           TEXT,
            model           TEXT,
            created_at      TEXT    DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_market_ideas_date ON market_ideas(idea_date);
        CREATE INDEX IF NOT EXISTS idx_market_ideas_ticker ON market_ideas(ticker);
        CREATE INDEX IF NOT EXISTS idx_market_ideas_batch ON market_ideas(batch_id);

        CREATE TABLE IF NOT EXISTS ai_usage (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            function          TEXT,
            model             TEXT,
            prompt_tokens     INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0,
            cost_usd          REAL    DEFAULT 0,
            created_at        TEXT    DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_ai_usage_created ON ai_usage(created_at);

        CREATE TABLE IF NOT EXISTS splits (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker     TEXT    NOT NULL,
            split_date TEXT    NOT NULL,
            ratio      REAL    NOT NULL,
            created_at TEXT    DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_splits_ticker ON splits(ticker);

        CREATE TABLE IF NOT EXISTS cash_movements (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            account       TEXT    NOT NULL,
            date          TEXT    NOT NULL,
            type          TEXT    NOT NULL,          -- 'deposit' (storting) | 'withdrawal' (opname)
            amount_native REAL    NOT NULL,
            currency      TEXT    DEFAULT 'EUR',
            fx_rate       REAL    DEFAULT 1,
            amount_eur    REAL    NOT NULL,
            note          TEXT,
            created_at    TEXT    DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_cash_account ON cash_movements(account);

        CREATE TABLE IF NOT EXISTS settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now'))
        );

        INSERT OR IGNORE INTO settings (key,value) VALUES
            ('capital_gains_tax_rate',      '0.10'),
            ('annual_exemption',            '10000'),
            ('tob_rate_stocks',             '0.0035'),
            ('tob_rate_etf_distributing',   '0.0012'),
            ('tob_rate_etf_accumulating',   '0.0132'),
            ('tob_max_stocks',              '1600'),
            ('tob_max_etf_distributing',    '1300'),
            ('tob_max_etf_accumulating',    '4000'),
            ('withholding_tax_rate',        '0.30'),
            ('base_currency',               'EUR'),
            ('accounts',                    'Niet toegewezen'),
            ('household_regime',            'single'),
            ('account_profiles',            '{}'),
            ('investment_volume_month',     '0'),
            ('investment_volume_year',      '0'),
            ('openai_price_target_model',   ''),
            ('status_stale_days',           '4'),
            ('sector_list',                 ''),
            ('euronext_aes_key',            ''),
            ('euronext_aes_iv',             ''),
            ('euronext_key_fingerprint',    ''),
            ('euronext_key_checked',        ''),
            ('anthropic_api_key',           ''),
            ('openai_api_key',              '');
    """)

    conn.commit()
    _migrate(conn)
    conn.close()


# ── Migraties ────────────────────────────────────────────────────────────────

def _column_exists(cur, table: str, col: str) -> bool:
    cols = [r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()]
    return col in cols


def _migrate(conn):
    """Voeg ontbrekende kolommen toe (idempotent)."""
    cur = conn.cursor()

    txn_cols = [
        ("account",          f"TEXT DEFAULT '{DEFAULT_ACCOUNT}'"),
        ("costs",            "REAL DEFAULT 0"),
        ("costs_currency",   "TEXT DEFAULT 'EUR'"),
        ("costs_eur",        "REAL DEFAULT 0"),
        ("total_amount_eur", "REAL"),       # NULL bij oude rijen -> backfillen
        ("fx_rate",          "REAL DEFAULT 1"),
        ("price_target",     "REAL"),       # koersdoel (native munt), optioneel
        ("is_performance_share", "INTEGER DEFAULT 0"),  # toegekend (vesting) i.p.v. gekocht
        ("income_tax_eur",       "REAL DEFAULT 0"),     # personenbelasting bij vesting (EUR)
        # Blokkering (bv. werkgeversplannen/FCPE): dit lot is pas VANAF deze datum vrij
        # verhandelbaar. Leeg = nooit geblokkeerd.
        ("lock_until",           "TEXT"),
        # Stockdividend/kapitalisatie: aanwas van stukken zonder cash-uitgave. Aparte
        # vlag naast is_performance_share, zodat de vesting-zienswijzen (personen-
        # belasting als kost/investering) er niet door vervuild raken.
        ("is_stock_dividend",    "INTEGER DEFAULT 0"),
        # Fondstransfer/-fusie (bv. FCPE-klasse-omzetting): economisch dezelfde
        # belegging, geen verkoop. is_transfer markeert BEIDE benen (de 'sell' op
        # het bronfonds en de 'buy' op het bestemmingsfonds) zodat cashberekening,
        # TOB en meerwaardebelasting ze overslaan. transfer_group koppelt alle
        # benen van EEN transfer. origin_date bewaart de ECHTE oorspronkelijke
        # aankoopdatum van het lot (voor de fotomoment-grens van het fiscale
        # regime); de gewone 'date' blijft de transferdatum zelf, zodat FIFO-
        # volgorde en de portefeuille-evolutie chronologisch correct blijven.
        ("is_transfer",          "INTEGER DEFAULT 0"),
        ("transfer_group",       "TEXT"),
        ("origin_date",          "TEXT"),
    ]
    for col, ddl in txn_cols:
        if not _column_exists(cur, "transactions", col):
            cur.execute(f"ALTER TABLE transactions ADD COLUMN {col} {ddl}")

    div_cols = [
        ("fx_rate",          "REAL DEFAULT 1"),
        ("gross_eur",        "REAL"),
        ("withholding_eur",  "REAL"),
        ("foreign_wht_withheld", "INTEGER DEFAULT 0"),  # bronbelasting al ingehouden?
        ("belgian_rv_withheld",  "INTEGER DEFAULT 0"),  # roerende voorheffing al ingehouden?
        ("account",          "TEXT"),                   # rekening waarop het dividend is uitgekeerd
        # Gedetailleerde keten (elk veld optioneel, met eigen munt); netto in EUR
        ("gross_before_wht",     "REAL"),  # A: bruto vóór buitenlandse bronbelasting
        ("gross_before_wht_cur", "TEXT"),
        ("foreign_wht_amt",      "REAL"),  # B: buitenlandse bronbelasting
        ("foreign_wht_cur",      "TEXT"),
        ("gross_after_wht",      "REAL"),  # C: bruto na bronbelasting / vóór Belgische RV
        ("gross_after_wht_cur",  "TEXT"),
        ("belgian_rv_amt",       "REAL"),  # Belgische roerende voorheffing (= C - D)
        ("net_received",         "REAL"),  # D: netto na alle voorheffingen
        ("net_received_cur",     "TEXT"),
        ("net_eur",              "REAL"),  # D in EUR (authoritatief voor totalen)
        ("cash_basis",           "TEXT DEFAULT 'net'"),  # welk veld naar de cashbalans gaat: net/gross_after/gross_before
        ("cash_eur",             "REAL"),                # het gekozen cashbedrag in EUR
        ("kind",                 "TEXT DEFAULT 'dividend'"),  # dividend / interest / securities_lending
        # Eigen wisselkoers: net als bij transacties rekent je broker vaak met zijn
        # eigen koers (soms met auto-FX-marge). Staat dit op 1, dan is fx_rate JOUW
        # koers en mag geen enkele herberekening ze door de marktkoers vervangen.
        ("fx_manual",            "INTEGER DEFAULT 0"),
        # Uitkering in aandelen (stockdividend/kapitalisatie): de fiscale keten geldt
        # zoals bij elk dividend, maar er beweegt geen cash — de tegenwaarde is een
        # AANWAS van stukken (aparte gekoppelde transactie met is_stock_dividend=1).
        ("paid_in_shares",       "INTEGER DEFAULT 0"),
        ("shares_received",      "REAL"),
        # Verwijzing naar de automatisch aangemaakte aanwastransactie. Zonder deze
        # koppeling bleef die transactie als wees achter wanneer het dividend
        # verwijderd werd — en zag je nergens dat de twee bij elkaar horen.
        ("linked_txn_id",        "INTEGER"),
    ]
    new_div_cols = []
    for col, ddl in div_cols:
        if not _column_exists(cur, "dividends", col):
            cur.execute(f"ALTER TABLE dividends ADD COLUMN {col} {ddl}")
            new_div_cols.append(col)
    # Bestaande dividenden zonder rekening toewijzen aan de standaardrekening
    if "account" in new_div_cols:
        cur.execute("UPDATE dividends SET account=? WHERE account IS NULL OR account=''",
                    (DEFAULT_ACCOUNT,))

    # Assets: ISIN-kolom
    if not _column_exists(cur, "assets", "isin"):
        cur.execute("ALTER TABLE assets ADD COLUMN isin TEXT")

    # Assets: land van herkomst (voor buitenlandse bronbelasting op dividenden)
    if not _column_exists(cur, "assets", "country"):
        cur.execute("ALTER TABLE assets ADD COLUMN country TEXT DEFAULT 'BE'")

    # Assets: domein/sector — voor de spreidingsanalyse op de portefeuillepagina.
    # Bewust een VRIJE TEKST met een keuzelijst ernaast (setting 'sector_list') i.p.v.
    # een aparte tabel met vreemde sleutel: zo kan een sector hernoemd of toegevoegd
    # worden zonder migratie, en blijft een activum met een (nog) onbekende sector
    # gewoon bewaard i.p.v. te breken op een ontbrekende verwijzing.
    if not _column_exists(cur, "assets", "sector"):
        cur.execute("ALTER TABLE assets ADD COLUMN sector TEXT")
    # Herkomst van de sector: 'auto' (online bron, bv. Yahoo) of 'manual' (jij).
    # Een handmatige toewijzing wordt nooit door een automatische overschreven.
    if not _column_exists(cur, "assets", "sector_source"):
        cur.execute("ALTER TABLE assets ADD COLUMN sector_source TEXT")

    # Assets: TOB — in België aangeboden/geregistreerd (FSMA)? (1=ja, default ja)
    if not _column_exists(cur, "assets", "belgian_registered"):
        cur.execute("ALTER TABLE assets ADD COLUMN belgian_registered INTEGER DEFAULT 1")

    # Assets: fotomoment (slotkoers 31/12/2025) — native + EUR
    if not _column_exists(cur, "assets", "snapshot_price"):
        cur.execute("ALTER TABLE assets ADD COLUMN snapshot_price REAL")
    if not _column_exists(cur, "assets", "snapshot_price_eur"):
        cur.execute("ALTER TABLE assets ADD COLUMN snapshot_price_eur REAL")
    # Handmatige koers (voor effecten zonder Yahoo-notering, bv. warrants, FCPE)
    if not _column_exists(cur, "assets", "manual_price"):
        cur.execute("ALTER TABLE assets ADD COLUMN manual_price REAL")
    if not _column_exists(cur, "assets", "manual_price_cur"):
        cur.execute("ALTER TABLE assets ADD COLUMN manual_price_cur TEXT")
    # Enkel-handmatig: sla alle onlinebronnen over voor dit activum. Voor effecten die
    # nergens publiek genoteerd zijn (bv. een niet-beursgenoteerde warrant) is elke
    # onlinepoging bij voorbaat zinloos; deze vlag voorkomt 5 mislukte netwerkcalls en
    # even zoveel logregels bij élke koersverversing.
    # Handmatig gecorrigeerd: deze dividendlijn is door jou aangepast in de tabel.
    # De knop 'keten herberekenen' laat zulke lijnen standaard met rust — anders zou
    # een herberekening je eigen correcties (bv. een afwijkend verdragstarief of een
    # bedrag exact zoals de broker het afrekende) stilzwijgend overschrijven.
    if not _column_exists(cur, "dividends", "manual_override"):
        cur.execute("ALTER TABLE dividends ADD COLUMN manual_override INTEGER DEFAULT 0")

    # Waarnemingen en gepubliceerde NAV van FCPE-hefboomfondsen.
    cur.execute("""CREATE TABLE IF NOT EXISTS fcpe_readings (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker       TEXT NOT NULL,
        reading_date TEXT NOT NULL,
        close_price  REAL NOT NULL,
        source       TEXT DEFAULT 'manual',
        note         TEXT,
        UNIQUE(ticker, reading_date)
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS official_nav (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker   TEXT NOT NULL,
        nav_date TEXT NOT NULL,
        nav      REAL NOT NULL,
        currency TEXT DEFAULT 'EUR',
        source   TEXT DEFAULT 'import',
        UNIQUE(ticker, nav_date)
    )""")
    if not _column_exists(cur, "assets", "fcpe_params"):
        cur.execute("ALTER TABLE assets ADD COLUMN fcpe_params TEXT")

    # Dividendkalender: ex-datum, betaaldatum en bedrag per aandeel, zoals de
    # gegevensbron ze publiceert. Puur INFORMATIEF — dit zijn geen boekingen. Een
    # aangekondigd dividend is een verwachting; wat je effectief ontvangt boek je
    # zelf op de dividendenpagina. De twee worden bewust niet automatisch aan elkaar
    # gekoppeld: een bron die een dag naast de betaaldatum zit, mag nooit een
    # boeking in je fiscale keten aanmaken.
    cur.execute("""CREATE TABLE IF NOT EXISTS dividend_calendar (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker     TEXT NOT NULL,
        ex_date    TEXT,               -- YYYY-MM-DD (ex-dividenddatum)
        pay_date   TEXT,               -- YYYY-MM-DD (betaaldatum), indien gekend
        amount     REAL,               -- bruto per aandeel, native munt
        currency   TEXT DEFAULT 'EUR',
        source     TEXT DEFAULT 'yahoo',   -- yahoo | historiek | manual
        note       TEXT,
        updated_at TEXT DEFAULT (datetime('now')),
        UNIQUE(ticker, ex_date)
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_divcal_ticker "
                "ON dividend_calendar(ticker, ex_date)")
    # Handmatige 'geboekt'-markering: naast de automatische detectie (een dividend
    # rond dezelfde datum in de 'dividends'-tabel) kan je een lijn hier zelf als
    # geboekt aanvinken — bv. omdat je ze via een ANDERE weg al verwerkt hebt, of
    # omdat de automatische detectie de boeking niet herkent (bv. een datum die
    # meer dan drie weken afwijkt). Overschrijft de automatische detectie niet:
    # één van beide 'waar' maakt de lijn geboekt (zie views/common.calendar_rows).
    if not _column_exists(cur, "dividend_calendar", "manual_booked"):
        cur.execute("ALTER TABLE dividend_calendar ADD COLUMN manual_booked "
                    "INTEGER DEFAULT 0")

    # Handmatig ingegeven AI-kosten: de werkelijke factuur van OpenAI. De geraamde
    # kost uit ai_usage blijft er BEWUST naast staan in een aparte tabel. Zou een
    # factuurregel als 'oproep' in ai_usage belanden, dan zou ze het gemeten
    # gemiddelde tokengebruik vervuilen (zie get_ai_usage_avg) en daarmee elke
    # raming per oproep — een correctie die de rest van de app minder juist maakt.
    cur.execute("""CREATE TABLE IF NOT EXISTS ai_manual_costs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        date        TEXT NOT NULL,          -- YYYY-MM-DD
        description TEXT,
        amount      REAL NOT NULL,          -- bedrag in de ingegeven munt
        currency    TEXT DEFAULT 'USD',
        amount_usd  REAL,                   -- tegenwaarde in USD (voor de totalen)
        created_at  TEXT DEFAULT (datetime('now'))
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_manual_date ON ai_manual_costs(date)")

    # Prullenbak: elke verwijderde rij wordt hier eerst als JSON bewaard.
    cur.execute("""CREATE TABLE IF NOT EXISTS deleted_records (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        table_name  TEXT NOT NULL,
        record_id   INTEGER,
        payload     TEXT NOT NULL,
        deleted_at  TEXT NOT NULL,
        group_key   TEXT,
        label       TEXT
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_deleted_group ON deleted_records(group_key)")

    # Hangt dit activum aan je werkgever (aandelenplan, FCPE, bonusaandelen)? Dan
    # loopt er meer dan alleen beleggingsrisico: je loon hangt aan dezelfde partij.
    if not _column_exists(cur, "assets", "employer_linked"):
        cur.execute("ALTER TABLE assets ADD COLUMN employer_linked INTEGER DEFAULT 0")

    if not _column_exists(cur, "assets", "manual_only"):
        cur.execute("ALTER TABLE assets ADD COLUMN manual_only INTEGER DEFAULT 0")

    # Sommige fondsen (bv. bepaalde FCPE-werkgeversfondsen) keren in de praktijk
    # gewoon aan Belgische roerende voorheffing onderworpen dividenden uit, ook al
    # is hun 'Type' hierboven ETF/fonds. Standaard tellen enkel 'gewone aandelen'
    # mee voor de 833-vrijstelling en de FBB (zie belgian_tax.dividend_tax_benefit) —
    # dit vinkje laat toe dat per activum te overschrijven voor wie zeker weet dat
    # zijn fonds fiscaal als een gewoon aandeel behandeld wordt.
    if not _column_exists(cur, "assets", "dividend_as_stock"):
        cur.execute("ALTER TABLE assets ADD COLUMN dividend_as_stock INTEGER DEFAULT 0")

    # Sommige fondsen keren NOOIT een dividend uit (bv. de FCPE Multiple-fondsen:
    # het rendement zit volledig in de PHMP-koersformule, niet in een uitkering).
    # Dit vinkje sluit zo'n activum overal uit van de dividendkalender — geen
    # ophaling, geen kalenderlijnen, geen 'nog te boeken'-waarschuwingen — zodat
    # het geen ruis genereert voor een uitkering die nooit komt.
    if not _column_exists(cur, "assets", "no_dividend"):
        cur.execute("ALTER TABLE assets ADD COLUMN no_dividend INTEGER DEFAULT 0")

    # Afgeleide koers — voor effecten zonder eigen (publieke) notering waarvan de
    # waarde een formule op een ONDERLIGGEND activum is, zoals FCPE-werkgeversfondsen
    # (bv. ENGIE Link Classic/Liberty = 1 × ENGIE; Link Multiple = hefboomformule):
    #   koers = basis + multiplicator × (koers onderliggend − referentiekoers)
    # met optionele ondergrens op 'basis' (kapitaalgarantie van hefboomfondsen).
    # Classic/Liberty: basis 0, multiplicator 1, referentie 0 → exact de ENGIE-koers.
    for _col, _ddl in [("pricing_mode",       "TEXT DEFAULT 'auto'"),
                       ("underlying_ticker",  "TEXT"),
                       ("derived_multiplier", "REAL DEFAULT 1"),
                       ("derived_base",       "REAL DEFAULT 0"),
                       ("derived_ref_price",  "REAL DEFAULT 0"),
                       ("derived_floor",      "INTEGER DEFAULT 0")]:
        if not _column_exists(cur, "assets", _col):
            cur.execute(f"ALTER TABLE assets ADD COLUMN {_col} {_ddl}")

    # Aantal opeenvolgende mislukte koersophalingen. Na een grens (10) stopt de app met
    # proberen: blijven vijf bronnen tien keer op rij niets vinden, dan is dat geen
    # tijdelijke storing maar een instrument dat nergens genoteerd staat — en dan zijn
    # verdere pogingen enkel nog verspilde netwerkcalls en logruis.
    if not _column_exists(cur, "assets", "price_fail_count"):
        cur.execute("ALTER TABLE assets ADD COLUMN price_fail_count INTEGER DEFAULT 0")

    # Eenmalig (1.8.23): faaltellers op nul. Vóór deze versie telde een internetstoring mee,
    # waardoor activa met een perfect werkende bron definitief stilgelegd konden zijn. Wat
    # echt nergens genoteerd staat, bereikt de grens vanzelf opnieuw.
    if not cur.execute("SELECT 1 FROM settings WHERE key='migr_price_fail_reset_1823'").fetchone():
        cur.execute("UPDATE assets SET price_fail_count=0 WHERE COALESCE(price_fail_count,0) > 0")
        logger.info("Faaltellers van de koersophaling teruggezet voor %s activum(s).", cur.rowcount)
        cur.execute("INSERT OR REPLACE INTO settings (key,value,updated_at) "
                    "VALUES ('migr_price_fail_reset_1823','1',datetime('now'))")

    # Eigen wisselkoers: je broker hanteert vaak zijn eigen FX-koers (soms met een
    # auto-FX-marge erin verwerkt). Die koers hoort BIJ DE TRANSACTIE en mag nooit
    # overschreven worden door een herberekening met de historische marktkoers.
    if not _column_exists(cur, "transactions", "fx_manual"):
        cur.execute("ALTER TABLE transactions ADD COLUMN fx_manual INTEGER DEFAULT 0")
    # Idem voor een handmatig gecorrigeerde TOB.
    if not _column_exists(cur, "transactions", "tob_manual"):
        cur.execute("ALTER TABLE transactions ADD COLUMN tob_manual INTEGER DEFAULT 0")

    # Yahoo-symbool laatst gevonden VIA de ISIN (cache/weergave). De ISIN blijft de
    # brondata voor koersopzoeking; dit is enkel een gemakskolom zodat je ziet welk
    # concreet symbool daaraan gekoppeld werd, zonder dat de ticker zelf de bron van
    # waarheid is (ambigu bij Yahoo door beurssuffixen en gelijkaardige ISIN's).
    if not _column_exists(cur, "assets", "resolved_symbol"):
        cur.execute("ALTER TABLE assets ADD COLUMN resolved_symbol TEXT")

    # Koersdoel rechtstreeks op het activum (in te vullen bij het toevoegen, i.p.v.
    # pas bij een transactie). Blijft de meest recente transactie-koersdoel bestaan,
    # dan heeft dat voorrang in de weergave; dit is de standaard-/startwaarde.
    if not _column_exists(cur, "assets", "price_target"):
        cur.execute("ALTER TABLE assets ADD COLUMN price_target REAL")
    if not _column_exists(cur, "assets", "price_target_currency"):
        cur.execute("ALTER TABLE assets ADD COLUMN price_target_currency TEXT")

    # Zorg dat oude rijen een rekening hebben
    cur.execute(
        "UPDATE transactions SET account=? WHERE account IS NULL OR account=''",
        (DEFAULT_ACCOUNT,)
    )

    # Versoepel de oude CHECK(price_per_unit > 0) naar >= 0 zodat gratis toekenningen
    # (waarde 0) kunnen worden geregistreerd. SQLite kan een CHECK niet in-place
    # wijzigen, dus de tabel wordt herbouwd met behoud van alle kolommen en data.
    _relax_transactions_price_check(conn, cur)
    _relax_dividends_ticker_notnull(conn, cur)

    # Punt 2: koersdoelen 0 (of negatief) betekenen 'niet bepaald' en horen niet in de
    # historiek of in het gemiddelde. Bestaande rijen eenmalig opruimen.
    try:
        cur.execute("DELETE FROM price_target_history WHERE target IS NULL OR target <= 0")
    except Exception:
        pass

    _backfill_price_targets(conn, cur)
    _backfill_rv_withheld(conn, cur)

    conn.commit()


def _backfill_rv_withheld(conn, cur):
    """Eenmalige herijking van 'dividends.belgian_rv_withheld' (t.e.m. 1.8.18).

    Tot nu toe werd die vlag gezet als "de keten BEREKENDE een RV" — en de keten
    berekent er altijd een zodra het netto ontbreekt, ook voor een dividend waar
    nooit een Belgische instelling aan te pas kwam. Daardoor stond er bij een
    Frans FCPE (Amundi) 30% 'ingehouden' voorheffing die in werkelijkheid nooit
    is afgehouden: het volledige bedrag na Franse bronbelasting kwam op de
    rekening. Gevolg: de aangifte gaf die dividenden op als terug te vorderen
    voorheffing i.p.v. als ZELF aan te geven inkomen — twee fouten in één.

    De cash-boeking is de enige harde aanwijzing die de app heeft: wat werd er
    effectief gecrediteerd? Deze herijking zet de vlag daarop gelijk. Ze draait
    één keer (gemarkeerd in 'settings') zodat een latere handmatige correctie op
    een lijn niet bij elke start opnieuw platgeslagen wordt.
    """
    row = cur.execute("SELECT value FROM settings WHERE key=?",
                      ("migr_rv_withheld_from_cash",)).fetchone()
    if row and str(row["value"]) == "1":
        return
    try:
        cur.execute(f"""
            UPDATE dividends
               SET belgian_rv_withheld = CASE
                     WHEN COALESCE(belgian_rv_amt,
                                   COALESCE(withholding_tax, 0)
                                   - COALESCE(foreign_wht_amt, 0)) <= 0.005 THEN 0
                     WHEN COALESCE(cash_basis, 'net') IN
                          ({','.join('?' * len(GROSS_CASH_BASES))}) THEN 0
                     ELSE 1
                   END
        """, GROSS_CASH_BASES)
        n = cur.rowcount
    except Exception as exc:            # nooit de opstart blokkeren op een migratie
        logger.warning("Herijking belgian_rv_withheld overgeslagen: %s", exc)
        return
    cur.execute(
        "INSERT OR REPLACE INTO settings (key,value,updated_at) "
        "VALUES (?,?,datetime('now'))", ("migr_rv_withheld_from_cash", "1"))
    logger.info("belgian_rv_withheld herijkt op de cash-boeking voor %s dividendlijn(en).", n)


def _backfill_price_targets(conn, cur):
    """Vul de koersdoel-historiek (punt 8) éénmalig met wat er al in de database zit,
    zodat de tijdlijn meteen gevuld is: bestaande AI-koersdoelen (uit ai_ratings, met
    hun eigen datum), koersdoelen die aan transacties hangen (met de transactiedatum),
    en het huidige handmatige koersdoel op elk activum (als 'nu'). Draait enkel als de
    tabel nog leeg is — daarna houdt log_price_target de historiek bij."""
    have = cur.execute("SELECT COUNT(*) c FROM price_target_history").fetchone()
    if have and have["c"]:
        return  # al gevuld

    events = []  # (set_at, ticker, target, currency, source, note)
    # 1) AI-koersdoelen uit ai_ratings
    for r in cur.execute(
        "SELECT ticker, price_target, currency, model, created_at FROM ai_ratings "
        "WHERE price_target IS NOT NULL ORDER BY created_at ASC, id ASC"
    ).fetchall():
        events.append((str(r["created_at"] or ""), r["ticker"], r["price_target"],
                       r["currency"] or "EUR", "ai", r["model"]))
    # 2) Koersdoelen die aan transacties hangen (datum = transactiedatum)
    for r in cur.execute(
        "SELECT ticker, price_target, currency, date FROM transactions "
        "WHERE price_target IS NOT NULL ORDER BY date ASC, id ASC"
    ).fetchall():
        events.append((str(r["date"] or "")[:10] + " 00:00:00", r["ticker"],
                       r["price_target"], r["currency"] or "EUR", "manual", "via transactie"))
    # 3) Het huidige handmatige koersdoel op het activum zelf (als recentste ijkpunt)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:00")
    for r in cur.execute(
        "SELECT ticker, price_target, price_target_currency, currency FROM assets "
        "WHERE price_target IS NOT NULL"
    ).fetchall():
        events.append((now, r["ticker"], r["price_target"],
                       r["price_target_currency"] or r["currency"] or "EUR",
                       "manual", "huidig koersdoel (migratie)"))

    # Sorteer chronologisch en dedup per (ticker, source): enkel echte wijzigingen.
    events.sort(key=lambda e: (e[1], e[4], e[0]))  # ticker, source, set_at
    last_val = {}  # (ticker, source) -> (target, currency)
    to_insert = []
    for set_at, ticker, target, currency, source, note in events:
        try:
            tgt = round(float(target), 6)
        except (TypeError, ValueError):
            continue
        if tgt <= 0:
            continue          # 'niet bepaald' hoort niet in de historiek (punt 2)
        key = (ticker.upper(), source)
        prev = last_val.get(key)
        if prev and abs(prev[0] - tgt) < 1e-6 and prev[1] == (currency or "EUR"):
            continue  # zelfde bron, zelfde waarde na elkaar -> overslaan
        last_val[key] = (tgt, currency or "EUR")
        to_insert.append((ticker.upper(), tgt, currency or "EUR", source, note,
                          set_at or now))

    if to_insert:
        cur.executemany(
            "INSERT INTO price_target_history (ticker,target,currency,source,note,set_at) "
            "VALUES (?,?,?,?,?,?)", to_insert
        )


def _relax_dividends_ticker_notnull(conn, cur):
    """Interest en securities lending zijn niet altijd aan een specifiek activum
    gekoppeld (bv. cash-rekeninginterest). 'ticker' mag daarom leeg zijn — bestaande
    databases met de oude NOT NULL-constraint worden hier herbouwd, net als bij
    price_per_unit hierboven. Whitespace-onafhankelijke regex, want de exacte
    kolomuitlijning in oudere schemaversies kan licht verschillen."""
    import re
    row = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='dividends'"
    ).fetchone()
    sql = row["sql"] if row else None
    if not sql:
        return
    m = re.search(r'(\bticker\s+TEXT)\s+NOT NULL\b', sql)
    if not m:
        return  # nieuw schema (al versoepeld) of onverwachte vorm: niets doen
    new_sql = sql[:m.start()] + m.group(1) + sql[m.end():]
    new_sql = (new_sql.replace("CREATE TABLE IF NOT EXISTS dividends", "CREATE TABLE dividends_new")
                      .replace("CREATE TABLE dividends", "CREATE TABLE dividends_new"))
    cols = [r[1] for r in cur.execute("PRAGMA table_info(dividends)").fetchall()]
    collist = ", ".join(f'"{c}"' for c in cols)
    cur.execute("PRAGMA foreign_keys=off")
    cur.execute(new_sql)
    cur.execute(f"INSERT INTO dividends_new ({collist}) SELECT {collist} FROM dividends")
    cur.execute("DROP TABLE dividends")
    cur.execute("ALTER TABLE dividends_new RENAME TO dividends")
    cur.execute("PRAGMA foreign_keys=on")


def _relax_transactions_price_check(conn, cur):
    row = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='transactions'"
    ).fetchone()
    sql = row["sql"] if row else None
    if not sql or "price_per_unit > 0" not in sql:
        return  # nieuw schema of al versoepeld
    cols = [r[1] for r in cur.execute("PRAGMA table_info(transactions)").fetchall()]
    collist = ", ".join(f'"{c}"' for c in cols)
    new_sql = (sql.replace("price_per_unit > 0", "price_per_unit >= 0")
                  .replace("CREATE TABLE IF NOT EXISTS transactions", "CREATE TABLE transactions_new")
                  .replace("CREATE TABLE transactions", "CREATE TABLE transactions_new"))
    cur.execute("PRAGMA foreign_keys=off")
    cur.execute(new_sql)
    cur.execute(f"INSERT INTO transactions_new ({collist}) SELECT {collist} FROM transactions")
    cur.execute("DROP TABLE transactions")
    cur.execute("ALTER TABLE transactions_new RENAME TO transactions")
    cur.execute("PRAGMA foreign_keys=on")


# ── Settings ────────────────────────────────────────────────────────────────

def get_setting(key: str, default=None) -> str | None:
    conn = get_connection()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key: str, value):
    conn = get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO settings (key,value,updated_at) VALUES (?,?,datetime('now'))",
        (key, str(value))
    )
    conn.commit()
    conn.close()


def get_all_settings() -> dict:
    conn = get_connection()
    rows = conn.execute("SELECT key,value FROM settings").fetchall()
    conn.close()
    return {r["key"]: r["value"] for r in rows}


# ── Rekeningen ───────────────────────────────────────────────────────────────

def set_asset_snapshot(ticker, snapshot_price=None, snapshot_price_eur=None):
    """Bewaar de fotomomentwaarde (slotkoers 31/12/2025) voor een activum."""
    conn = get_connection()
    conn.execute("UPDATE assets SET snapshot_price=?, snapshot_price_eur=? WHERE ticker=?",
                 (snapshot_price, snapshot_price_eur, ticker.upper()))
    conn.commit()
    conn.close()


def set_manual_price(ticker, price=None, currency=None):
    """Bewaar (of wis) een handmatige koers voor een activum zonder Yahoo-notering."""
    conn = get_connection()
    conn.execute("UPDATE assets SET manual_price=?, manual_price_cur=? WHERE ticker=?",
                 (price, currency, ticker.upper()))
    conn.commit()
    conn.close()


def get_manual_price(ticker) -> dict | None:
    """Handmatige koers voor een activum, of None."""
    conn = get_connection()
    row = conn.execute("SELECT manual_price, manual_price_cur, currency FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    if row and row["manual_price"] is not None:
        return {"price": float(row["manual_price"]),
                "currency": row["manual_price_cur"] or row["currency"] or "EUR"}
    return None


def set_derived_pricing(ticker, underlying_ticker, multiplier=1.0, base=0.0,
                        ref_price=0.0, floor=0):
    """Koppel een activum aan een onderliggende waarde (afgeleide koers):
    koers = base + multiplier × (koers onderliggend − ref_price), met optionele
    ondergrens op base. Voor 1:1-fondsen (FCPE Classic/Liberty): multiplier=1,
    base=0, ref_price=0."""
    conn = get_connection()
    conn.execute(
        "UPDATE assets SET pricing_mode='derived', underlying_ticker=?, "
        "derived_multiplier=?, derived_base=?, derived_ref_price=?, derived_floor=? "
        "WHERE ticker=?",
        (underlying_ticker.strip().upper(), float(multiplier or 1.0), float(base or 0.0),
         float(ref_price or 0.0), 1 if floor else 0, ticker.upper()))
    conn.commit()
    conn.close()


def clear_derived_pricing(ticker):
    """Verwijder de afgeleide-koerskoppeling: het activum volgt weer de gewone
    bronnenketen (Yahoo/onvista/Euronext/... of handmatige koers)."""
    conn = get_connection()
    conn.execute("UPDATE assets SET pricing_mode='auto', underlying_ticker=NULL "
                 "WHERE ticker=?", (ticker.upper(),))
    conn.commit()
    conn.close()


def get_derived_pricing(ticker) -> dict | None:
    """Afgeleide-koersconfiguratie voor een activum, of None als het gewoon de
    bronnenketen volgt."""
    conn = get_connection()
    row = conn.execute(
        "SELECT pricing_mode, underlying_ticker, derived_multiplier, derived_base, "
        "derived_ref_price, derived_floor FROM assets WHERE ticker=?",
        (ticker.upper(),)).fetchone()
    conn.close()
    if not row or (row["pricing_mode"] or "auto") != "derived":
        return None
    und = (row["underlying_ticker"] or "").strip().upper()
    if not und:
        return None
    return {"underlying_ticker": und,
            "multiplier": float(row["derived_multiplier"] if row["derived_multiplier"] is not None else 1.0),
            "base":       float(row["derived_base"] or 0.0),
            "ref_price":  float(row["derived_ref_price"] or 0.0),
            "floor":      bool(row["derived_floor"])}


def set_employer_linked(tickers, enabled: bool = True):
    """Markeer activa als verbonden aan je werkgever (aandelenplan, FCPE, bonus).
    Dat is puur informatief: de app gebruikt het om te tonen welk deel van je
    vermogen aan dezelfde partij hangt als je inkomen."""
    if isinstance(tickers, str):
        tickers = [tickers]
    conn = get_connection()
    for t in tickers:
        conn.execute("UPDATE assets SET employer_linked=? WHERE ticker=?",
                     (1 if enabled else 0, t.upper()))
    conn.commit()
    conn.close()


def employer_linked_tickers() -> list[str]:
    conn = get_connection()
    rows = conn.execute("SELECT ticker FROM assets WHERE employer_linked=1 "
                        "ORDER BY ticker").fetchall()
    conn.close()
    return [r["ticker"] for r in rows]


def set_pricing_mode(ticker: str, mode: str):
    """Kies de waarderingsmethode van een activum: 'auto' (bronnenketen),
    'derived' (lineair op een onderliggende waarde) of 'fcpe' (formule van het
    fonds). Er kan er maar één tegelijk gelden."""
    if mode not in ("auto", "derived", "fcpe"):
        raise ValueError(f"onbekende waarderingsmethode: {mode}")
    conn = get_connection()
    conn.execute("UPDATE assets SET pricing_mode=? WHERE ticker=?", (mode, ticker.upper()))
    conn.commit()
    conn.close()


def set_manual_only(ticker, enabled: bool):
    """Zet/wis 'enkel handmatige koers' voor een activum: alle onlinebronnen worden dan
    overgeslagen."""
    conn = get_connection()
    conn.execute("UPDATE assets SET manual_only=? WHERE ticker=?",
                 (1 if enabled else 0, ticker.upper()))
    conn.commit()
    conn.close()


def is_manual_only(ticker) -> bool:
    conn = get_connection()
    row = conn.execute("SELECT manual_only FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    return bool(row and row["manual_only"])


def set_dividend_as_stock(ticker, enabled: bool):
    """Zet/wis de overschrijving 'dividenden tellen als gewoon aandeel' voor een
    activum. Bedoeld voor fondsen (bv. bepaalde FCPE-werkgeversfondsen) die in de
    praktijk gewone, aan Belgische roerende voorheffing onderworpen dividenden
    uitkeren, zodat ze toch meetellen voor de 833-vrijstelling en de FBB."""
    conn = get_connection()
    conn.execute("UPDATE assets SET dividend_as_stock=? WHERE ticker=?",
                 (1 if enabled else 0, ticker.upper()))
    conn.commit()
    conn.close()


def is_dividend_as_stock(ticker) -> bool:
    conn = get_connection()
    row = conn.execute("SELECT dividend_as_stock FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    return bool(row and row["dividend_as_stock"])


def set_no_dividend(ticker, enabled: bool):
    """Zet/wis 'geen dividend' voor een activum (bv. FCPE Multiple-fondsen die
    nooit uitkeren). Sluit het activum uit van de dividendkalender."""
    conn = get_connection()
    conn.execute("UPDATE assets SET no_dividend=? WHERE ticker=?",
                 (1 if enabled else 0, ticker.upper()))
    conn.commit()
    conn.close()


def is_no_dividend(ticker) -> bool:
    conn = get_connection()
    row = conn.execute("SELECT no_dividend FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    return bool(row and row["no_dividend"])


def get_accounts() -> list[str]:
    """Lijst van rekeningnamen (oorsprong van de aandelen)."""
    raw = get_setting("accounts", DEFAULT_ACCOUNT) or DEFAULT_ACCOUNT
    accts = [a.strip() for a in raw.split("|") if a.strip()]
    if DEFAULT_ACCOUNT not in accts:
        accts.append(DEFAULT_ACCOUNT)
    return accts


def set_accounts(accounts: list[str]):
    cleaned = [a.strip() for a in accounts if a.strip()]
    if DEFAULT_ACCOUNT not in cleaned:
        cleaned.append(DEFAULT_ACCOUNT)
    set_setting("accounts", "|".join(dict.fromkeys(cleaned)))


def get_used_accounts() -> list[str]:
    """Rekeningen die daadwerkelijk in transacties voorkomen."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT DISTINCT account FROM transactions WHERE account IS NOT NULL ORDER BY account"
    ).fetchall()
    conn.close()
    return [r["account"] for r in rows]


# ── Rekeningprofielen (beleggingsprofiel per rekening) ───────────────────────

import json as _json

def get_account_profiles() -> dict:
    """{rekening: profielsleutel}."""
    raw = get_setting("account_profiles", "{}") or "{}"
    try:
        return _json.loads(raw)
    except Exception:
        return {}


def set_account_profile(account: str, profile: str):
    profiles = get_account_profiles()
    profiles[account] = profile
    set_setting("account_profiles", _json.dumps(profiles))


def get_account_profile(account: str, default: str = "neutral") -> str:
    return get_account_profiles().get(account, default)


# ── Rekeningkosten (algemene kosten, niet gelinkt aan een aandeel) ───────────

def add_account_cost(account, date, amount, currency="EUR", description=None,
                     fx_rate=1.0, amount_eur=None):
    if amount_eur is None:
        amount_eur = amount * (fx_rate or 1.0)
    conn = get_connection()
    conn.execute(
        """INSERT INTO account_costs
           (account,date,description,amount,currency,amount_eur,fx_rate)
           VALUES (?,?,?,?,?,?,?)""",
        (account, date, description, amount, currency, amount_eur, fx_rate)
    )
    conn.commit()
    conn.close()


def get_account_costs(account=None, year=None) -> list[dict]:
    conn = get_connection()
    q, p, conds = "SELECT * FROM account_costs", [], []
    if account: conds.append("account=?");             p.append(account)
    if year:    conds.append("strftime('%Y',date)=?"); p.append(str(year))
    if conds: q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY date DESC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def total_account_costs_eur(account=None, year=None) -> float:
    return sum(c.get("amount_eur") or 0.0 for c in get_account_costs(account, year))


def update_account_cost(cost_id: int, **fields):
    """Werk een rekeningkost bij (whitelist)."""
    allowed = {"account", "date", "description", "amount", "currency", "amount_eur", "fx_rate"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    vals.append(cost_id)
    conn = get_connection()
    conn.execute(f"UPDATE account_costs SET {','.join(sets)} WHERE id=?", vals)
    conn.commit()
    conn.close()


def delete_account_cost(cost_id: int, group: str | None = None):
    conn = get_connection()
    row = _row_dict(conn, "account_costs", cost_id)
    if row:
        _trash_row(conn, "account_costs", row, group,
                   f"kost {row.get('description') or ''} {row.get('amount')}".strip())
    conn.execute("DELETE FROM account_costs WHERE id=?", (cost_id,))
    conn.commit()
    conn.close()


# ── Cash-grootboek ───────────────────────────────────────────────────────────

def add_cash_movement(account, date, mtype, amount_native, currency="EUR",
                      fx_rate=1.0, amount_eur=None, note=None):
    """mtype = 'deposit' (storting) of 'withdrawal' (opname)."""
    if amount_eur is None:
        amount_eur = amount_native * (fx_rate or 1.0)
    conn = get_connection()
    conn.execute(
        """INSERT INTO cash_movements
           (account,date,type,amount_native,currency,fx_rate,amount_eur,note)
           VALUES (?,?,?,?,?,?,?,?)""",
        (account, date, mtype, amount_native, currency, fx_rate, amount_eur, note))
    conn.commit()
    conn.close()


def get_cash_movements(account=None) -> list[dict]:
    conn = get_connection()
    q, p = "SELECT * FROM cash_movements", []
    if account:
        q += " WHERE account=?"; p.append(account)
    q += " ORDER BY date DESC, id DESC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_cash_movement(mov_id: int):
    conn = get_connection()
    conn.execute("DELETE FROM cash_movements WHERE id=?", (mov_id,))
    conn.commit()
    conn.close()


# ── Bedragen van een dividend (de enige plek waar dit gerekend wordt) ────────
# Deze drie functies zijn de ENIGE bron voor het bruto-, netto- en cashbedrag van
# een dividend. Ze stonden ooit in vier bijna-identieke varianten verspreid over
# database.py en app.py, waarvan er één geen None-waarden opving en één de
# 'geen cash'-regel voor stockdividenden niet kende. Zulke kopieën lopen vroeg of
# laat uiteen, en dan verschilt het cijfer op de ene pagina van dat op de andere.
# Voeg hier dus toe, kopieer niet.

def dividend_gross_eur(d: dict) -> float:
    """Brutobedrag (EUR) vóór alle voorheffingen."""
    g = d.get("gross_eur") if d.get("gross_eur") is not None else d.get("gross_amount")
    return g or 0.0


def dividend_net_eur(d: dict) -> float:
    """Netto ontvangen bedrag (EUR), na alle voorheffingen."""
    if d.get("net_eur") is not None:
        return d["net_eur"] or 0.0
    w = d.get("withholding_eur") if d.get("withholding_eur") is not None else d.get("withholding_tax")
    return dividend_gross_eur(d) - (w or 0.0)


# Velden van de keten en de kolom met hun munt. De Belgische RV heeft geen eigen
# muntkolom: ze wordt op ③ berekend en staat dus altijd in de munt van ③.
DIV_CHAIN_FIELDS = {
    "gross_before_wht": "gross_before_wht_cur",   # ①
    "foreign_wht_amt":  "foreign_wht_cur",        # ②
    "gross_after_wht":  "gross_after_wht_cur",    # ③
    "belgian_rv_amt":   "gross_after_wht_cur",    # 🇧🇪 RV
    "net_received":     "net_received_cur",       # ④
}


def dividend_field_cur(d: dict, field: str) -> str:
    """Munt van één veld van de keten (valt terug op de munt van de lijn)."""
    c = d.get(DIV_CHAIN_FIELDS.get(field, ""))
    return (c or d.get("currency") or "EUR").upper()


def dividend_field_eur(d: dict, field: str) -> float | None:
    """EUR-tegenwaarde van één veld van de keten, in ZIJN EIGEN munt.

    Elk veld kan een andere munt hebben (bv. ① en ② in USD, ③ in EUR). fx_rate op
    de lijn is de koers van de munt van de lijn (= die van het hoofdveld); een veld
    in EUR wordt dus NIET nog eens omgerekend. None = veld leeg, of een tweede
    vreemde munt waarvoor de lijn geen koers heeft — nooit een stille terugval op 1."""
    v = d.get(field)
    if v is None:
        return None
    cur = dividend_field_cur(d, field)
    if cur == "EUR":
        return float(v)
    if cur == (d.get("currency") or "EUR").upper():
        fx = d.get("fx_rate")
        return float(v) * float(fx) if fx else None
    return None


def dividend_cash_eur(d: dict) -> float:
    """Cashbedrag (EUR) voor het cash-grootboek.

    Gebruikt het bij invoer gekozen veld (cash_basis: net/gross_after/gross_before)
    en valt terug op het netto voor oudere rijen. 'none' (uitkering in aandelen —
    stockdividend/kapitalisatie) boekt per definitie GEEN cash."""
    if (d.get("cash_basis") or "") == "none":
        return 0.0
    if d.get("cash_eur") is not None:
        return d["cash_eur"] or 0.0
    return dividend_net_eur(d)


# Cash-boekingen waarbij het BRUTO bedrag op de rekening komt. Kwam er bruto binnen,
# dan is er geen Belgische tussenpersoon geweest die roerende voorheffing inhield.
GROSS_CASH_BASES = ("gross_after", "gross_before")


def rv_withheld_from_cash(cash_basis: str | None, chain_rv) -> int:
    """Is er WERKELIJK Belgische roerende voorheffing ingehouden? (1/0)

    De dividendketen (① bruto → ② bronbelasting → ③ na bronbelasting → 🇧🇪 RV →
    ④ netto) vult een ontbrekend netto aan met het RV-tarief uit de instellingen.
    Dat is een REKENKUNDIGE aanvulling, geen vaststelling: bij een buitenlandse
    betaler zonder Belgische tussenpersoon (bv. een Frans FCPE via Amundi) houdt
    niemand RV in en komt het volledige bedrag na bronbelasting op de rekening.

    Wat er echt gebeurd is, staat in de CASH-boeking. Werd de rekening gecrediteerd
    met ③ of ① in plaats van ④, dan is er geen RV ingehouden — en valt er dus ook
    niets terug te vorderen; het dividend moet integendeel zélf aangegeven worden.

    Dit is de STANDAARDWAARDE. Ze staat als kolom 'belgian_rv_withheld' op de
    dividendlijn en kan daar overschreven worden — bv. voor een broker die bruto
    uitkeert en de voorheffing pas later apart afhoudt.
    """
    try:
        rv = float(chain_rv or 0.0)
    except (TypeError, ValueError):
        rv = 0.0
    if rv <= 0.005:
        return 0
    return 0 if (cash_basis or "net") in GROSS_CASH_BASES else 1


def dividends_net_eur(divs, accounts=None) -> float:
    """Som van de netto dividenden (EUR), optioneel beperkt tot een set rekeningen."""
    total = 0.0
    for d in divs:
        if accounts is not None and (d.get("account") or DEFAULT_ACCOUNT) not in accounts:
            continue
        total += dividend_net_eur(d)
    return total


# Oude interne namen, behouden zodat bestaande aanroepen blijven werken.
_div_net_eur  = dividend_net_eur
_div_cash_eur = dividend_cash_eur


def compute_cash_positions(accounts=None) -> dict:
    """Afgeleide cashpositie per rekening uit alle bewegingen.

    beschikbare cash = stortingen − opnames + verkopen(netto) − aankopen(netto)
                       + dividenden(netto) − rekeningkosten

    Performance shares (toekenningen) kosten geen brokergeld: hun aankoop telt voor €0.
    De personenbelasting erop is geen brokerbeweging (doorgaans via loon) en zit hier
    dus niet in — betaalde je ze tóch vanaf de rekening, boek ze dan als een opname.
    Een fondstransfer (is_transfer) kost evenmin brokergeld: er verhuist geen cash,
    enkel het fonds waarin je al zat verandert van naam/ISIN.
    """
    accs = set(accounts) if accounts else None

    def _use(a):
        return accs is None or (a or DEFAULT_ACCOUNT) in accs

    per = {}
    def _row(a):
        a = a or DEFAULT_ACCOUNT
        return per.setdefault(a, {"deposits": 0.0, "withdrawals": 0.0, "buys": 0.0,
                                  "sells": 0.0, "dividends": 0.0, "costs": 0.0})

    for m in get_cash_movements():
        if not _use(m["account"]):
            continue
        r = _row(m["account"])
        if m["type"] == "deposit":
            r["deposits"] += m["amount_eur"] or 0.0
        else:
            r["withdrawals"] += m["amount_eur"] or 0.0

    for t in get_transactions():
        if not _use(t.get("account")):
            continue
        r = _row(t.get("account"))
        tot = t.get("total_amount_eur") or 0.0
        fees = (t.get("costs_eur") or 0.0) + (t.get("tob_tax") or 0.0)
        if t.get("is_transfer"):
            continue                         # fondstransfer: geen cashbeweging
        if t["transaction_type"] == "buy":
            if t.get("is_performance_share") or t.get("is_stock_dividend"):
                continue                     # toekenning/stockdividend: geen cash-uitgave
            r["buys"] += tot + fees          # cash uit
        else:
            r["sells"] += tot - fees         # cash in

    for d in get_dividends():
        if not _use(d.get("account")):
            continue
        _row(d.get("account"))["dividends"] += _div_cash_eur(d)

    for a in (accs if accs is not None else get_accounts()):
        cost = total_account_costs_eur(account=a)
        if cost:
            _row(a)["costs"] += cost

    totals = {"deposits": 0.0, "withdrawals": 0.0, "buys": 0.0,
              "sells": 0.0, "dividends": 0.0, "costs": 0.0, "available": 0.0}
    for a, r in per.items():
        r["available"] = (r["deposits"] - r["withdrawals"] + r["sells"]
                          - r["buys"] + r["dividends"] - r["costs"])
        for k in totals:
            if k != "available":
                totals[k] += r[k]
    totals["available"] = (totals["deposits"] - totals["withdrawals"] + totals["sells"]
                           - totals["buys"] + totals["dividends"] - totals["costs"])
    return {"per_account": per, "totals": totals}


def cash_ledger(accounts=None) -> list[dict]:
    """Volledig chronologisch cash-grootboek: handmatige stortingen/opnames + de
    afgeleide bewegingen uit aankopen, verkopen, dividenden en rekeningkosten, elk met
    een lopend saldo per rekening. Performance shares verschijnen als €0 (geen cash)."""
    accs = set(accounts) if accounts else None
    def _use(a):
        return accs is None or (a or DEFAULT_ACCOUNT) in accs

    items = []
    for m in get_cash_movements():
        if not _use(m["account"]):
            continue
        delta = (m["amount_eur"] or 0.0) * (1 if m["type"] == "deposit" else -1)
        items.append({"date": m["date"][:10], "account": m["account"] or DEFAULT_ACCOUNT,
                      "label": "Storting" if m["type"] == "deposit" else "Opname",
                      "delta": delta, "desc": m.get("note") or "",
                      "source": "manual", "ref": m["id"]})
    for t in get_transactions():
        if not _use(t.get("account")):
            continue
        tot  = t.get("total_amount_eur") or 0.0
        fees = (t.get("costs_eur") or 0.0) + (t.get("tob_tax") or 0.0)
        acc  = t.get("account") or DEFAULT_ACCOUNT
        desc = f"{t['quantity']:g} × {t['ticker']}"
        if t.get("is_transfer"):
            label = "Transfer uit" if t["transaction_type"] == "sell" else "Transfer naar"
            items.append({"date": t["date"][:10], "account": acc, "label": label,
                          "delta": 0.0, "desc": desc + " (fondstransfer, geen cash)",
                          "source": "txn", "ref": t["id"]})
        elif t["transaction_type"] == "buy":
            if t.get("is_performance_share"):
                items.append({"date": t["date"][:10], "account": acc, "label": "Toekenning",
                              "delta": 0.0, "desc": desc + " (geen cash)", "source": "txn", "ref": t["id"]})
            elif t.get("is_stock_dividend"):
                items.append({"date": t["date"][:10], "account": acc, "label": "Stockdividend",
                              "delta": 0.0, "desc": desc + " (aanwas, geen cash)",
                              "source": "txn", "ref": t["id"]})
            else:
                items.append({"date": t["date"][:10], "account": acc, "label": "Aankoop",
                              "delta": -(tot + fees), "desc": desc, "source": "txn", "ref": t["id"]})
        else:
            items.append({"date": t["date"][:10], "account": acc, "label": "Verkoop",
                          "delta": tot - fees, "desc": desc, "source": "txn", "ref": t["id"]})
    _KIND_LABEL = {"dividend": "Dividend", "interest": "Interest",
                   "securities_lending": "Securities lending"}
    for d in get_dividends():
        if not _use(d.get("account")):
            continue
        items.append({"date": d["date"][:10], "account": d.get("account") or DEFAULT_ACCOUNT,
                      "label": _KIND_LABEL.get(d.get("kind"), "Dividend"),
                      "delta": _div_cash_eur(d),
                      "desc": d["ticker"] or "Algemeen (niet gekoppeld)",
                      "source": "div", "ref": d["id"]})
    for c in get_account_costs():
        if not _use(c.get("account")):
            continue
        items.append({"date": c["date"][:10], "account": c.get("account") or DEFAULT_ACCOUNT,
                      "label": "Rekeningkost", "delta": -(c.get("amount_eur") or 0.0),
                      "desc": c.get("description") or "", "source": "cost", "ref": c["id"]})

    # Chronologisch oplopend; lopend saldo per rekening
    order = {"manual": 0, "txn": 1, "div": 2, "cost": 3}
    items.sort(key=lambda x: (x["date"], order.get(x["source"], 9)))
    bals = {}
    for it in items:
        bals[it["account"]] = bals.get(it["account"], 0.0) + it["delta"]
        it["balance"] = bals[it["account"]]
    return items


# ── AI-ratings (gestructureerde adviezen per ticker) ─────────────────────────

def save_ai_rating(batch_id, ticker, rating, price_target=None,
                   currency="EUR", rationale=None, model=None):
    conn = get_connection()
    conn.execute(
        """INSERT INTO ai_ratings
           (batch_id,ticker,rating,price_target,currency,rationale,model)
           VALUES (?,?,?,?,?,?,?)""",
        (batch_id, ticker.upper(), rating, price_target, currency, rationale, model)
    )
    conn.commit()
    conn.close()
    # Koersdoel-historiek: elk AI-koersdoel mee opnemen (punt 8). Dedup gebeurt in
    # log_price_target zelf (zelfde bron + zelfde waarde na elkaar => niet opnieuw).
    if price_target is not None:
        try:
            log_price_target(ticker, price_target, currency, "ai", note=model)
        except Exception as e:
            logger.warning(f"log_price_target(ai,{ticker}) faalde: {e}")


def get_recent_rating_batches(limit: int = 9) -> list[str]:
    """De meest recente batch-id's (1 batch = 1 AI-advies-ronde)."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT batch_id, MAX(created_at) AS ts, MAX(id) AS mid FROM ai_ratings "
        "GROUP BY batch_id ORDER BY ts DESC, mid DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [r["batch_id"] for r in rows]


def get_ai_ratings(batch_ids: list[str] | None = None,
                   ticker: str | None = None) -> list[dict]:
    conn = get_connection()
    q, p, conds = "SELECT * FROM ai_ratings", [], []
    if batch_ids:
        conds.append(f"batch_id IN ({','.join('?'*len(batch_ids))})")
        p.extend(batch_ids)
    if ticker:
        conds.append("ticker=?"); p.append(ticker.upper())
    if conds: q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY created_at DESC, id DESC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_latest_price_target(ticker: str) -> dict | None:
    """Meest recente AI-koersdoel voor een ticker (uit ai_ratings)."""
    conn = get_connection()
    row = conn.execute(
        "SELECT price_target,currency,created_at FROM ai_ratings "
        "WHERE ticker=? AND price_target IS NOT NULL ORDER BY created_at DESC, id DESC LIMIT 1",
        (ticker.upper(),)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# ── Koersdoel-historiek (punt 8) ─────────────────────────────────────────────

def log_price_target(ticker: str, target, currency: str = "EUR",
                     source: str = "manual", note: str | None = None,
                     set_at: str | None = None) -> bool:
    """Leg een koersdoel vast in de historiek. Bron is 'manual' of 'ai'.

    Dedup: is het laatst gelogde koersdoel VAN DEZELFDE BRON voor deze ticker exact
    hetzelfde (waarde + munt), dan wordt er niets toegevoegd — zo blijft de tijdlijn
    een lijst van ECHTE wijzigingen i.p.v. een herhaling bij elke opslag of AI-ronde.
    Een handmatig doel ná een AI-doel (of omgekeerd) met dezelfde waarde wordt wél
    gelogd, want dat is een betekenisvolle bevestiging vanuit een andere bron.
    Geeft True terug als er effectief een rij is toegevoegd."""
    if target is None:
        return False
    try:
        tgt = round(float(target), 6)
    except (TypeError, ValueError):
        return False
    if tgt <= 0:
        return False   # 0/negatief = 'niet bepaald' -> nooit in de historiek (punt 2)
    cur = (currency or "EUR")
    conn = get_connection()
    last = conn.execute(
        "SELECT target,currency FROM price_target_history "
        "WHERE ticker=? AND source=? ORDER BY set_at DESC, id DESC LIMIT 1",
        (ticker.upper(), source)
    ).fetchone()
    if last and abs((last["target"] or 0) - tgt) < 1e-6 and (last["currency"] or "EUR") == cur:
        conn.close()
        return False
    conn.execute(
        "INSERT INTO price_target_history (ticker,target,currency,source,note,set_at) "
        "VALUES (?,?,?,?,?,COALESCE(?, datetime('now')))",
        (ticker.upper(), tgt, cur, source, note, set_at)
    )
    conn.commit()
    conn.close()
    return True


def get_price_target_history(ticker: str) -> list[dict]:
    """Alle vastgelegde koersdoelen voor een ticker, NIEUWSTE eerst."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT target,currency,source,note,set_at FROM price_target_history "
        "WHERE ticker=? AND target > 0 ORDER BY set_at ASC, id ASC",
        (ticker.upper(),)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def robust_average(values, k: float = 3.0, rel_tol: float = 0.10,
                   hard_rel: float = 0.50, min_n: int = 3) -> dict:
    """Gemiddelde ZONDER uitschieters — de enige plek waar dat gerekend wordt.

    Een AI geeft af en toe een koersdoel dat nergens op slaat: een komma verkeerd,
    een ander aandeel bedoeld, of gewoon een uitschieter. Eén zo'n waarde trekt een
    gewoon gemiddelde over negen bepalingen volledig scheef, en dat gemiddelde staat
    vervolgens als 'het koersdoel' in je tabellen. Daarom wordt er rond de MEDIAAN
    gefilterd: die is per definitie ongevoelig voor een enkele wilde waarde.

    Werkwijze:
      • minder dan 'min_n' waarden -> niets weggooien. Met twee cijfers kan je niet
        uitmaken welk van de twee de uitschieter is; dan is zwijgen beter dan gokken.
      • anders: mediaan m en de MAD (mediaan van de absolute afwijkingen). De grens
        is max(k x 1.4826 x MAD, rel_tol x m) — dus altijd minstens rel_tol rond de
        mediaan, zodat bij een zeer eensgezinde reeks een normale afwijking van 10%
        niet als uitschieter geldt — en nooit meer dan hard_rel x m, zodat een
        waarde die meer dan de helft van de mediaan afwijkt sowieso wegvalt.
      • blijft er niets (of minder dan de helft) over, dan is de reeks gewoon sterk
        gespreid en is er geen enkele uitschieter aan te wijzen: alles telt mee.

    Geeft {'value', 'n', 'kept', 'dropped', 'median'} met 'dropped' als lijst van de
    geweerde waarden, zodat de UI kan tonen wat er buiten beschouwing bleef.
    """
    vals = []
    for v in values or []:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            vals.append(f)
    if not vals:
        return {"value": None, "n": 0, "kept": [], "dropped": [], "median": None}

    def _median(xs):
        s = sorted(xs)
        n = len(s)
        return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2

    med = _median(vals)
    if len(vals) < min_n:
        return {"value": round(sum(vals) / len(vals), 6), "n": len(vals),
                "kept": vals, "dropped": [], "median": med}

    mad = _median([abs(v - med) for v in vals])
    limit = max(k * 1.4826 * mad, rel_tol * med)
    limit = min(limit, hard_rel * med)
    kept = [v for v in vals if abs(v - med) <= limit]
    if len(kept) * 2 < len(vals):     # geen duidelijke uitschieters, enkel spreiding
        kept = list(vals)
    dropped = [v for v in vals if v not in kept] if len(kept) != len(vals) else []
    return {"value": round(sum(kept) / len(kept), 6), "n": len(vals),
            "kept": kept, "dropped": dropped, "median": med}


def get_ai_targets_since(ticker: str, days: int = 30) -> list[dict]:
    """AI-koersdoelen van de afgelopen 'days' dagen (nieuwste eerst), zonder
    nulwaarden — een 0 betekent 'niet bepaald' en telt niet mee."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT price_target,currency,model,created_at FROM ai_ratings "
        "WHERE ticker=? AND price_target IS NOT NULL AND price_target > 0 "
        "AND created_at >= datetime('now', ?) "
        "ORDER BY created_at DESC, id DESC",
        (ticker.upper(), f"-{int(days)} days")
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_ai_target_averages(tickers, days: int = 30) -> dict:
    """Per ticker het GEMIDDELDE AI-koersdoel over de laatste 'days' dagen, met de
    uitschieters eruit (zie robust_average).

    Dit is bewust iets anders dan get_effective_price_target: dat toont het koersdoel
    dat GELDT (waarbij een handmatig doel voorrang heeft). Deze functie toont wat de
    AI de afgelopen periode gemiddeld dacht — ook als je zelf een doel hebt ingesteld.
    Beide naast elkaar zeggen meer dan elk apart.

    Geeft {TICKER: {'value', 'n', 'dropped', 'currency', 'days'}}.
    """
    out = {}
    for tk in {str(t).upper() for t in (tickers or [])}:
        rows = get_ai_targets_since(tk, days)
        if not rows:
            continue
        res = robust_average([r["price_target"] for r in rows])
        if res["value"] is None:
            continue
        out[tk] = {"value": res["value"], "n": res["n"],
                   "dropped": res["dropped"],
                   "currency": rows[0].get("currency") or "EUR",
                   "days": int(days)}
    return out


def get_recent_ai_targets(ticker: str, limit: int = 9) -> list[dict]:
    """De laatste AI-koersdoelbepalingen voor een ticker (nieuwste eerst), zonder
    nulwaarden — een 0 betekent 'niet bepaald' en telt niet mee (punt 2)."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT price_target,currency,model,created_at FROM ai_ratings "
        "WHERE ticker=? AND price_target IS NOT NULL AND price_target > 0 "
        "ORDER BY created_at DESC, id DESC LIMIT ?", (ticker.upper(), int(limit))
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_effective_price_target(ticker: str, limit: int = 9,
                               manual_asset=None, manual_txn=None) -> dict:
    """Het koersdoel zoals het dashboard het moet tonen (punt 1).

    Volgorde:
      1. een HANDMATIG koersdoel heeft altijd voorrang (op het activum, anders het
         laatste transactie-koersdoel);
      2. anders het GEMIDDELDE van de laatste 'limit' AI-bepalingen (of minder als er
         minder zijn).
    Nulwaarden tellen nooit mee: 0 betekent 'niet bepaald' (punt 2).

    Geeft {'value', 'source', 'count', 'currency'} met source in
    'manual' | 'manual_txn' | 'ai_avg' | None.
    'manual_asset'/'manual_txn' kunnen meegegeven worden om extra queries te vermijden
    wanneer de oproeper die gegevens al heeft."""
    def _pos(v):
        try:
            f = float(v)
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    if manual_asset is None or manual_txn is None:
        a = get_asset(ticker) or {}
        if manual_asset is None:
            manual_asset = a.get("price_target")
        cur_default = a.get("price_target_currency") or a.get("currency") or "EUR"
    else:
        cur_default = "EUR"

    m = _pos(manual_asset)
    if m is not None:
        return {"value": m, "source": "manual", "count": 1, "currency": cur_default}
    m = _pos(manual_txn)
    if m is not None:
        return {"value": m, "source": "manual_txn", "count": 1, "currency": cur_default}

    rows = get_recent_ai_targets(ticker, limit)
    vals = [float(r["price_target"]) for r in rows]
    if not vals:
        return {"value": None, "source": None, "count": 0, "currency": cur_default}
    # Uitschieters wegen niet mee: één wilde bepaling zou het gemiddelde — en dus
    # het koersdoel dat overal in de app staat — volledig scheeftrekken.
    res = robust_average(vals)
    return {"value": res["value"], "source": "ai_avg",
            "count": len(res["kept"]), "dropped": len(res["dropped"]),
            "currency": (rows[0].get("currency") or cur_default)}


def get_last_price_changes(tickers: list[str]) -> dict:
    """Punt 3: per ticker het tijdstip waarop de koers VOOR HET LAATST VERANDERDE.

    price_history krijgt bij elke ophaling een rij, ook als de koers identiek blijft
    (bv. in het weekend). Het laatste rij-tijdstip zegt dus enkel 'wanneer keken we',
    niet 'wanneer bewoog de koers'. Deze functie zoekt het BEGIN van de huidige reeks
    identieke koersen: het moment waarop de actuele koers voor het eerst verscheen.

    Geeft {TICKER: {'timestamp', 'price', 'checked'}} — 'checked' is het laatste
    ophaalmoment, zodat de UI beide kan tonen."""
    if not tickers:
        return {}
    conn = get_connection()
    out = {}
    for t in {str(x).upper() for x in tickers}:
        last = conn.execute(
            "SELECT price, timestamp FROM price_history WHERE ticker=? "
            "ORDER BY timestamp DESC, rowid DESC LIMIT 1", (t,)
        ).fetchone()
        if not last:
            continue
        cur_price, checked = last["price"], last["timestamp"]
        # Laatste tijdstip met een ANDERE koers dan de huidige...
        prev = conn.execute(
            "SELECT MAX(timestamp) ts FROM price_history "
            "WHERE ticker=? AND ROUND(price, 6) <> ROUND(?, 6)", (t, cur_price)
        ).fetchone()
        if prev and prev["ts"]:
            # ...en dan de eerste rij daarna: toen kreeg de koers haar huidige waarde.
            row = conn.execute(
                "SELECT MIN(timestamp) ts FROM price_history "
                "WHERE ticker=? AND timestamp > ?", (t, prev["ts"])
            ).fetchone()
            changed = (row["ts"] if row and row["ts"] else checked)
        else:
            # Nooit een andere koers gezien: dan geldt de eerste meting als startpunt.
            row = conn.execute(
                "SELECT MIN(timestamp) ts FROM price_history WHERE ticker=?", (t,)
            ).fetchone()
            changed = (row["ts"] if row and row["ts"] else checked)
        out[t] = {"timestamp": changed, "price": cur_price, "checked": checked}
    conn.close()
    return out


def get_tickers_with_target_history() -> list[str]:
    """Tickers waarvoor minstens één koersdoel is vastgelegd (alfabetisch)."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT DISTINCT ticker FROM price_target_history WHERE target > 0 ORDER BY ticker"
    ).fetchall()
    conn.close()
    return [r["ticker"] for r in rows]


# ── Statusgebeurtenissen / waarschuwingen (punt 2 + 3) ───────────────────────

import json as _json


def record_status_event(ticker: str, kind: str, severity: str, message: str,
                        detail=None, isin: str | None = None) -> bool:
    """Registreer (of werk bij) een openstaande statusgebeurtenis voor (ticker, kind).

    Bestaat er al een OPENSTAANDE (niet-opgeloste) gebeurtenis van dezelfde soort voor
    deze ticker, dan wordt die bijgewerkt (boodschap/detail/tijd) zonder de gebruiker
    opnieuw te alarmeren — het blijft één lopende waarschuwing. Bestaat ze nog niet, dan
    wordt er een nieuwe aangemaakt. Geeft True terug als er een NIEUWE gebeurtenis is
    aangemaakt (voor de teller 'nieuw')."""
    det = _json.dumps(detail, ensure_ascii=False) if detail is not None else None
    conn = get_connection()
    row = conn.execute(
        "SELECT id FROM status_events WHERE ticker=? AND kind=? AND resolved_at IS NULL "
        "ORDER BY id DESC LIMIT 1", (ticker.upper(), kind)
    ).fetchone()
    created = False
    if row:
        conn.execute(
            "UPDATE status_events SET severity=?, message=?, detail=?, isin=COALESCE(?,isin), "
            "updated_at=datetime('now') WHERE id=?",
            (severity, message, det, isin, row["id"])
        )
    else:
        conn.execute(
            "INSERT INTO status_events (ticker,isin,kind,severity,message,detail) "
            "VALUES (?,?,?,?,?,?)", (ticker.upper(), isin, kind, severity, message, det)
        )
        created = True
    conn.commit()
    conn.close()
    return created


def resolve_status_event(ticker: str, kind: str) -> int:
    """Sluit de openstaande gebeurtenis(sen) van (ticker, kind) — de toestand geldt niet
    meer (bv. de koers wordt weer bijgewerkt). Geeft het aantal gesloten rijen terug."""
    conn = get_connection()
    cur = conn.execute(
        "UPDATE status_events SET resolved_at=datetime('now') "
        "WHERE ticker=? AND kind=? AND resolved_at IS NULL", (ticker.upper(), kind)
    )
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n or 0


def acknowledge_status_event(event_id: int) -> None:
    conn = get_connection()
    conn.execute("UPDATE status_events SET acknowledged=1, updated_at=datetime('now') WHERE id=?",
                 (event_id,))
    conn.commit()
    conn.close()


def resolve_status_event_by_id(event_id: int) -> None:
    conn = get_connection()
    conn.execute("UPDATE status_events SET resolved_at=datetime('now') WHERE id=?", (event_id,))
    conn.commit()
    conn.close()


def delete_status_event(event_id: int) -> None:
    conn = get_connection()
    conn.execute("DELETE FROM status_events WHERE id=?", (event_id,))
    conn.commit()
    conn.close()


def get_status_events(include_resolved: bool = False) -> list[dict]:
    """Openstaande statusgebeurtenissen (of alle, incl. opgeloste). Detail wordt naar een
    dict teruggeparset."""
    conn = get_connection()
    q = "SELECT * FROM status_events"
    if not include_resolved:
        q += " WHERE resolved_at IS NULL"
    q += " ORDER BY (severity='error') DESC, (severity='warning') DESC, updated_at DESC, id DESC"
    rows = conn.execute(q).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = _json.loads(d["detail"]) if d.get("detail") else {}
        except (ValueError, TypeError):
            d["detail"] = {}
        out.append(d)
    return out


# ── Beurskalender (sluitingsdagen) ────────────────────────────────────────────
# Waarom dit bestaat: de achtergrondplanner haalt élke 5 minuten koersen op, óók in
# het weekend en op feestdagen. Op zo'n dag levert elke bron netjes dezelfde
# slotkoers terug, en dan lijkt het alsof de koers 'niet beweegt'. Dat is geen
# probleem maar de normale gang van zaken, en het hoort dus geen waarschuwing te
# geven. Deze kalender is bewust OFFLINE berekend (geen netwerk, geen extra
# afhankelijkheid): de vaste feestdagen zijn eenvoudig, en Pasen volgt uit de
# klassieke anonieme Gregoriaanse formule.

def _easter_sunday(year: int) -> _date:
    """Paaszondag volgens de anonieme Gregoriaanse berekening."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return _date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> _date:
    """n-de 'weekday' (0=maandag) van een maand; n=-1 = de laatste."""
    if n > 0:
        d = _date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(days=7 * (n - 1))
    nxt = _date(year + (month == 12), (month % 12) + 1, 1)
    d = nxt - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed_us(d: _date) -> _date:
    """NYSE-regel: valt een vaste feestdag op zaterdag, dan sluit de beurs de
    vrijdag ervoor; op zondag de maandag erna."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _euronext_holidays(year: int) -> set:
    """Euronext (Brussel/Amsterdam/Parijs/Lissabon) en Xetra sluiten op dezelfde
    zes dagen. Valt zo'n dag in het weekend, dan is de beurs sowieso dicht."""
    easter = _easter_sunday(year)
    return {
        _date(year, 1, 1),                    # Nieuwjaar
        easter - timedelta(days=2),           # Goede Vrijdag
        easter + timedelta(days=1),           # Paasmaandag
        _date(year, 5, 1),                    # Dag van de Arbeid
        _date(year, 12, 25),                  # Kerstmis
        _date(year, 12, 26),                  # Tweede kerstdag
    }


def _us_holidays(year: int) -> set:
    """NYSE/Nasdaq-sluitingsdagen."""
    easter = _easter_sunday(year)
    return {
        _observed_us(_date(year, 1, 1)),          # Nieuwjaar
        _nth_weekday(year, 1, 0, 3),              # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),              # Washington's Birthday
        easter - timedelta(days=2),               # Goede Vrijdag
        _nth_weekday(year, 5, 0, -1),             # Memorial Day
        _observed_us(_date(year, 6, 19)),         # Juneteenth
        _observed_us(_date(year, 7, 4)),          # Independence Day
        _nth_weekday(year, 9, 0, 1),              # Labor Day
        _nth_weekday(year, 11, 3, 4),             # Thanksgiving
        _observed_us(_date(year, 12, 25)),        # Kerstmis
    }


_US_EXCHANGES = {"NMS", "NYQ", "NGM", "NCM", "NIM", "PCX", "ASE", "BTS", "PNK",
                 "NASDAQ", "NYSE", "AMEX", "BATS", "ARCA"}

# Munten die op een Europese handelskalender wijzen. GBP hoort er strikt genomen
# niet helemaal bij (Londen heeft eigen bank holidays), maar de Europese kalender
# ligt er veel dichter bij dan de Amerikaanse — en bij twijfel is EU de veilige
# keuze: dan wordt er hooguit één dag te weinig als sluitingsdag gezien.
_EU_CURRENCIES = {"EUR", "GBP", "GBX", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK"}


def market_of(asset: dict | None, ticker: str = "") -> str:
    """'US' of 'EU' — welke beurskalender geldt voor dit activum?

    Een fijnere indeling (Londen, Zürich, Milaan, ...) zou tientallen extra
    feestdagen vergen voor bijzonder weinig winst: de grote breuklijn zit tussen
    de Amerikaanse kalender (Thanksgiving, Labor Day, ...) en de continentaal-
    Europese (Paasmaandag, 1 mei, tweede kerstdag). Bij twijfel geldt EU, want
    dan wordt er hooguit één dag te weinig als sluitingsdag gezien."""
    a = asset or {}
    tk = (ticker or a.get("ticker") or "").upper()
    exch = (a.get("exchange") or "").strip().upper()
    cur = (a.get("currency") or "").strip().upper()
    if exch in _US_EXCHANGES:
        return "US"
    if "." in tk:
        return "EU"                       # .AS/.BR/.PA/.DE/.L/... = Europese notering
    if cur == "USD":
        return "US"
    # Een Europese munt is hard bewijs: dan geldt de Europese kalender, ook zonder
    # beurssuffix of ingevulde beurs. Dat is precies het geval bij effecten die geen
    # Yahoo-ticker hebben en dus onder een zelfgekozen naam staan (werkgeversfondsen/
    # FCPE, warrants, niet-genoteerde stukken). Zonder deze regel belandden die op de
    # Amerikaanse kalender: vals alarm 'geen koersbeweging' op 1 mei of Paasmaandag,
    # en een echt stilstaande koers die op Thanksgiving ten onrechte werd weggelaten.
    if cur in _EU_CURRENCIES:
        return "EU"
    # Geen munt, geen beurs, geen suffix: een kale ticker als AAPL of MSFT is dan de
    # meest waarschijnlijke lezing.
    return "US" if tk and not exch else "EU"


def market_closed_reason(d, market: str = "EU") -> str | None:
    """Waarom was de beurs op die dag dicht? None = gewone handelsdag."""
    if isinstance(d, str):
        try:
            d = datetime.strptime(str(d)[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None
    if d.weekday() >= 5:
        return "weekend"
    hol = _us_holidays(d.year) if market == "US" else _euronext_holidays(d.year)
    return "feestdag" if d in hol else None


def is_trading_day(d, market: str = "EU") -> bool:
    """True als de beurs op die dag open was (geen weekend, geen feestdag)."""
    return market_closed_reason(d, market) is None


def _trading_days_between(start, end, market: str) -> int:
    """Aantal beursdagen (weekend en feestdagen niet meegeteld) na 'start' tot en
    met 'end'. Zo telt een lang kerstweekend niet mee als 'de koers is verouderd'."""
    if isinstance(start, datetime):
        start = start.date()
    if isinstance(end, datetime):
        end = end.date()
    if end <= start:
        return 0
    n, d = 0, start + timedelta(days=1)
    while d <= end and n < 400:
        if is_trading_day(d, market):
            n += 1
        d += timedelta(days=1)
    return n


def detect_stale_prices(tickers: list[str], max_days: float,
                        assets: dict | None = None) -> list[dict]:
    """Tickers waarvan de laatst vastgelegde koers meer dan max_days BEURSDAGEN oud
    is. Puur op basis van price_history — geen netwerk. Tickers zonder enige koers
    worden overgeslagen.

    Beursdagen, niet kalenderdagen: anders zou elk verlengd weekend (Pasen, Kerst,
    1 mei) een golf valse waarschuwingen geven terwijl er gewoon niet gehandeld werd."""
    if not tickers:
        return []
    latest = get_latest_prices(tickers)
    assets = assets or {}
    now = datetime.now()
    out = []
    for t in tickers:
        tk = t.upper()
        row = latest.get(tk)
        if not row or not row.get("timestamp"):
            continue
        try:
            ts = datetime.strptime(str(row["timestamp"])[:19], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        mkt = market_of(assets.get(tk), tk)
        age_days = (now - ts).total_seconds() / 86400.0
        trading_gap = _trading_days_between(ts, now, mkt)
        if trading_gap > max_days:
            out.append({
                "ticker": tk,
                "message": (f"Geen nieuwe koers sinds {ts.strftime('%d/%m %H:%M')} "
                            f"({trading_gap} beursdag(en) geleden, {age_days:.0f} kalenderdagen)."),
                "detail": {"last": row["timestamp"], "age_days": round(age_days, 1),
                           "trading_days": trading_gap, "market": mkt},
            })
    return out


def detect_flat_prices(tickers: list[str], min_measurements: int = 3,
                       assets: dict | None = None) -> list[dict]:
    """Tickers die op hun recentste BEURSDAG geen enkele koersbeweging vertoonden
    (min == max over minstens 'min_measurements' metingen die dag). Puur uit
    price_history — geen netwerk.

    Sluitingsdagen worden overgeslagen. De planner haalt ook in het weekend en op
    feestdagen elke 5 minuten koersen op; die leveren dan uiteraard allemaal
    dezelfde slotkoers op. Dat als 'geen koersbeweging' melden zou elke maandag een
    lijst valse waarschuwingen geven en de échte gevallen (een bron die vastzit op
    een oude koers) onzichtbaar maken. Daarom kijken we enkel naar dagen waarop de
    beurs voor dat activum effectief open was."""
    if not tickers:
        return []
    assets = assets or {}
    conn = get_connection()
    out = []
    for t in [x.upper() for x in tickers]:
        mkt = market_of(assets.get(t), t)
        rows = conn.execute(
            """SELECT date(timestamp) d, COUNT(*) n, MIN(price) mn, MAX(price) mx
               FROM price_history WHERE ticker=?
               GROUP BY date(timestamp) ORDER BY d DESC LIMIT 14""", (t,)
        ).fetchall()
        row = next((r for r in rows if r["d"] and is_trading_day(r["d"], mkt)), None)
        if not row:
            continue
        if (row["n"] or 0) >= min_measurements and row["mn"] is not None \
                and abs((row["mn"] or 0) - (row["mx"] or 0)) < 1e-9:
            out.append({
                "ticker": t,
                "message": (f"Koers bewoog niet op beursdag {row['d']} — {row['n']} "
                            "metingen, allemaal dezelfde waarde."),
                "detail": {"date": row["d"], "n": row["n"], "price": row["mn"],
                           "market": mkt},
            })
    conn.close()
    return out


def run_status_checks(online: bool = True, tickers: list[str] | None = None) -> dict:
    """Voer alle statuscontroles uit en werk de status_events-tabel bij. Bedoeld voor
    de dagelijkse planner (online=True) én de knop op de statuspagina.

    - Altijd (geen netwerk): verouderde koersen en 'geen koersbeweging op een dag'.
    - Online: tickerwijziging/meerdere producten onder één ISIN (met bijwerken van de
      resolved_symbol-kolom), niet-geregistreerde aandelensplits, en naamsafwijkingen.
    Toestanden die niet meer gelden worden automatisch gesloten. Splits worden NIET
    automatisch toegepast (dat zou de kostbasis wijzigen) — enkel gemeld."""
    if tickers is None:
        try:
            import belgian_tax as _bt
            tickers, _ = _bt.open_position_tickers()
        except Exception:
            tickers = [a["ticker"] for a in get_assets()]
    tickers = [t.upper() for t in (tickers or [])]
    assets = {a["ticker"].upper(): a for a in get_assets()}
    summary = {"checked": len(tickers), "new": 0, "resolved": 0, "open": 0,
               "online": online, "errors": 0}

    try:
        stale_days = float(get_setting("status_stale_days", "4") or 4)
    except (ValueError, TypeError):
        stale_days = 4.0

    stale = {f["ticker"]: f for f in detect_stale_prices(tickers, stale_days, assets)}
    flat = {f["ticker"]: f for f in detect_flat_prices(tickers, assets=assets)}

    # Marktbrede terugval. De kalender hierboven vangt weekends en de klassieke
    # feestdagen op, maar niet elke lokale sluitingsdag (bv. 21 juli in Brussel, een
    # halve handelsdag op kerstavond, of een onverwachte sluiting). Bewegen ALLE
    # activa van eenzelfde markt op dezelfde dag niet, dan lag de handel stil — dat
    # is een marktfeit, geen datafout. Vanaf drie activa is dat betekenisvol; bij
    # één of twee posities kan het net zo goed toeval zijn.
    by_market: dict[str, list[str]] = {}
    for t in tickers:
        by_market.setdefault(market_of(assets.get(t), t), []).append(t)
    for mkt, mtickers in by_market.items():
        if len(mtickers) < 3:
            continue
        flat_here = [t for t in mtickers if t in flat]
        if len(flat_here) == len(mtickers):
            dates = {flat[t]["detail"].get("date") for t in flat_here}
            if len(dates) == 1:
                logger.info(f"Statuscontrole: alle {len(mtickers)} activa op markt {mkt} "
                            f"stonden stil op {dates.pop()} — beschouwd als sluitingsdag, "
                            "geen waarschuwing.")
                for t in flat_here:
                    flat.pop(t, None)

    md = None
    if online:
        try:
            import market_data as md  # lazy, defensief
        except Exception as e:
            logger.warning(f"run_status_checks: market_data niet importeerbaar ({e})")
            md = None
        # Euronext-sleutel dagelijks fris houden (goedkoop als hij nog werkt); dit
        # herstelt automatisch een sleutelrotatie en logt/waarschuwt indien nodig.
        if md is not None:
            try:
                kr = md.euronext_rebuild_key()
                if kr.get("rotated"):
                    summary["new"] += 1
            except Exception as e:
                logger.info(f"euronext_rebuild_key in statuscontrole: {e}")

        # Golden cross / death cross (MA50 × MA200): een apart logboek, geen
        # open/opgeloste melding zoals hierboven — een kruising is een gebeurtenis
        # op een vaste datum, geen toestand die weer kan verdwijnen. Draait hier mee
        # omdat ze net als de checks hierboven een koershistoriek nodig heeft.
        try:
            ma_summary = detect_ma_crosses(tickers)
            summary["ma_cross_checked"] = ma_summary.get("checked", 0)
            summary["ma_cross_new"] = ma_summary.get("new", 0)
            summary["errors"] += ma_summary.get("errors", 0)
        except Exception as e:
            logger.warning(f"run_status_checks: MA-cross detectie faalde: {e}")

    for t in tickers:
        a = assets.get(t, {"ticker": t})
        isin = a.get("isin")

        # DB-checks
        if t in stale:
            if record_status_event(t, "stale_price", "warning", stale[t]["message"],
                                   stale[t]["detail"], isin):
                summary["new"] += 1
        else:
            summary["resolved"] += resolve_status_event(t, "stale_price")

        if t in flat:
            if record_status_event(t, "flat_price", "info", flat[t]["message"],
                                   flat[t]["detail"], isin):
                summary["new"] += 1
        else:
            summary["resolved"] += resolve_status_event(t, "flat_price")

        # Netwerk-checks
        # Sla activa over die per definitie geen publieke notering hebben: een
        # AFGELEIDE koers (werkgeversfonds/FCPE — de waarde komt van het onderliggende
        # activum, dat zelf gewoon gecontroleerd wordt) en 'enkel handmatig'. Voor die
        # ISIN's is elke bron bij voorbaat blind, dus zouden de checks enkel netwerk-
        # calls en logruis opleveren — en erger: een 'ticker_change'- of
        # 'name_change'-melding op basis van een toevallige naamgelijkenis.
        _mode = (a.get("pricing_mode") or "auto")
        _derived = (_mode in ("derived", "fcpe")) and (
            a.get("underlying_ticker") or _mode == "fcpe")
        if online and md is not None and not _derived and not a.get("manual_only"):
            try:
                probe = md.asset_status_probe(a, online=True)
            except Exception as e:
                logger.info(f"asset_status_probe({t}): {e}")
                summary["errors"] += 1
                probe = None
            if probe:
                rs = (probe.get("resolved_symbol") or "").strip().upper()
                if rs and rs != (a.get("resolved_symbol") or "").strip().upper():
                    try:
                        update_asset(t, resolved_symbol=rs)
                    except Exception as e:
                        logger.warning(f"resolved_symbol bijwerken ({t}) faalde: {e}")
                evs = {e["kind"]: e for e in probe.get("events", [])}
                for kind in ("ticker_change", "name_change"):
                    if kind in evs:
                        e = evs[kind]
                        if record_status_event(t, kind, e["severity"], e["message"],
                                               e.get("detail"), isin):
                            summary["new"] += 1
                    else:
                        summary["resolved"] += resolve_status_event(t, kind)
                # Splits: enkel nog niet-geregistreerde melden (niet auto-toepassen)
                known = {(s["split_date"], round(float(s["ratio"]), 6)) for s in get_splits(t)}
                new_splits = [(d, r) for (d, r) in probe.get("splits", [])
                              if (d, round(float(r), 6)) not in known]
                if new_splits:
                    d, r = sorted(new_splits)[-1]
                    msg = f"Niet-geregistreerde aandelensplit gedetecteerd: {r:g}-voudig op {d}."
                    if record_status_event(t, "split", "warning", msg,
                                           {"splits": new_splits}, isin):
                        summary["new"] += 1
                else:
                    summary["resolved"] += resolve_status_event(t, "split")
        elif online:
            # Overgeslagen (afgeleid of enkel-handmatig): eerdere netwerkmeldingen
            # sluiten. Anders bleef een oude 'tickerwijziging' eeuwig open staan voor
            # een activum dat niet meer online gecontroleerd wordt.
            for kind in ("ticker_change", "name_change", "split"):
                summary["resolved"] += resolve_status_event(t, kind)

    summary["open"] = len(get_status_events())
    try:
        set_setting("status_last_run", datetime.now().strftime("%Y-%m-%d %H:%M:00"))
    except Exception:
        pass
    return summary


# ── Golden cross / death cross (MA50 × MA200) ────────────────────────────────

def record_ma_cross_event(ticker: str, event_type: str, cross_date: str,
                          ma50: float | None, ma200: float | None,
                          price: float | None, isin: str | None = None) -> bool:
    """Registreer één golden of death cross in het logboek. Anders dan een
    statusgebeurtenis is dit geen open/opgeloste toestand maar een vaststaand feit op
    een vaste datum — het blijft dus gewoon staan. De UNIQUE-constraint op
    (ticker, event_type, cross_date) zorgt ervoor dat eenzelfde kruising bij een
    volgende controle niet dubbel wordt weggeschreven. Geeft True terug bij een
    ECHT nieuwe rij (voor de teller 'nieuw')."""
    conn = get_connection()
    cur = conn.execute(
        "INSERT OR IGNORE INTO ma_cross_events "
        "(ticker, isin, event_type, cross_date, ma50, ma200, price) "
        "VALUES (?,?,?,?,?,?,?)",
        (ticker.upper(), isin, event_type, cross_date, ma50, ma200, price)
    )
    conn.commit()
    n = cur.rowcount
    conn.close()
    return bool(n)


def get_ma_cross_events(ticker: str | None = None, limit: int = 500) -> list[dict]:
    """Logboek van gedetecteerde golden/death crosses, nieuwste kruising eerst."""
    conn = get_connection()
    if ticker:
        rows = conn.execute(
            "SELECT * FROM ma_cross_events WHERE ticker=? "
            "ORDER BY cross_date DESC, detected_at DESC LIMIT ?",
            (ticker.upper(), limit)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM ma_cross_events ORDER BY cross_date DESC, detected_at DESC LIMIT ?",
            (limit,)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def detect_ma_crosses(tickers: list[str] | None = None,
                      lookback_days: int = 900) -> dict:
    """Bereken MA50 en MA200 over de volledige koersreeks van elke ticker en registreer
    elk punt waar de ene lijn de andere kruist: golden cross (MA50 gaat van onder naar
    boven MA200) of death cross (omgekeerd).

    Waarom 900 kalenderdagen: MA200 heeft zelf al ~280 kalenderdagen (200 slotkoersen)
    nodig vóór het eerste bruikbare punt; met 900 dagen blijft er nog ruim anderhalf
    jaar aan berekende MA50/MA200-lijn over om kruisingen in te herkennen. Elke run
    herrekent dat hele venster, maar reeds gekende kruisingen slaan dankzij de
    UNIQUE-constraint niet opnieuw aan — enkel wat nog niet in het logboek stond,
    telt mee als 'nieuw'.

    Gebruikt dezelfde koersreeks als de rest van de app (auto_adjust=False, en voor
    gekoppelde fondsen automatisch de fondsformule via market_data.get_price_series):
    zo blijft een MA50/MA200 voor bv. het ENGIE-FCPE-fonds consistent met de koers die
    elders in de app getoond wordt.

    Standaard enkel de open posities, net als het bestaande MA200-overzicht op
    📈 Evolutie: voor een gesloten positie is een trendsignaal geen beslissings-
    informatie meer, en elke extra ticker kost een koersreeks van bijna drie jaar."""
    import market_data as _md
    if tickers is None:
        try:
            import belgian_tax as _bt
            tickers, _ = _bt.open_position_tickers()
        except Exception:
            tickers = [a["ticker"] for a in get_assets()]
    tickers = sorted({(t or "").upper() for t in (tickers or []) if t})
    assets = {a["ticker"].upper(): a for a in get_assets()}
    summary = {"checked": 0, "new": 0, "errors": 0}
    start = (datetime.now() - timedelta(days=int(lookback_days))).strftime("%Y-%m-%d")

    for t in tickers:
        isin = (assets.get(t) or {}).get("isin")
        try:
            series = _md.get_price_series(t, start, auto_adjust=False)
        except Exception as exc:
            logger.info(f"detect_ma_crosses({t}): reeks niet opgehaald ({exc})")
            summary["errors"] += 1
            continue
        if series is None or len(series) < 201:
            continue  # te weinig historiek voor een betrouwbare MA200
        try:
            s = series.astype(float)
            ma50 = s.rolling(window=50, min_periods=50).mean()
            ma200 = s.rolling(window=200, min_periods=200).mean()
            diff = (ma50 - ma200).dropna()
        except Exception as exc:
            logger.info(f"detect_ma_crosses({t}): berekening faalde ({exc})")
            continue
        if len(diff) < 2:
            continue
        summary["checked"] += 1

        prev_sign = None
        for ts, v in diff.items():
            if v == 0:
                continue  # exact gelijk komt in de praktijk niet voor; puur defensief
            sign = 1 if v > 0 else -1
            if prev_sign is not None and sign != prev_sign:
                d = ts.date().isoformat() if hasattr(ts, "date") else str(ts)[:10]
                event_type = "golden_cross" if sign > 0 else "death_cross"
                try:
                    is_new = record_ma_cross_event(
                        t, event_type, d,
                        round(float(ma50.loc[ts]), 6), round(float(ma200.loc[ts]), 6),
                        round(float(s.loc[ts]), 6), isin)
                except Exception as exc:
                    logger.warning(f"detect_ma_crosses({t}): opslaan kruising op {d} "
                                   f"faalde ({exc})")
                    is_new = False
                if is_new:
                    summary["new"] += 1
            prev_sign = sign
    try:
        set_setting("ma_cross_last_run", datetime.now().strftime("%Y-%m-%d %H:%M:00"))
    except Exception:
        pass
    return summary


# ── AI-gebruik & kosten ───────────────────────────────────────────────────────

def record_ai_usage(function, model, prompt_tokens, completion_tokens, cost_usd):
    conn = get_connection()
    conn.execute(
        """INSERT INTO ai_usage
           (function,model,prompt_tokens,completion_tokens,cost_usd)
           VALUES (?,?,?,?,?)""",
        (function, model, int(prompt_tokens or 0), int(completion_tokens or 0),
         float(cost_usd or 0.0))
    )
    conn.commit()
    conn.close()


def get_ai_usage_avg(function: str) -> dict | None:
    """Gemiddeld tokengebruik per oproep voor één AI-functie (uit de echte historiek).
    Basis voor een realistische kostenraming per model. None als er nog geen oproepen zijn."""
    conn = get_connection()
    row = conn.execute(
        """SELECT COUNT(*) n, AVG(prompt_tokens) pt, AVG(completion_tokens) ct
           FROM ai_usage WHERE function=?""", (function,)
    ).fetchone()
    conn.close()
    if not row or not row["n"]:
        return None
    return {"n": row["n"], "pt": row["pt"] or 0, "ct": row["ct"] or 0}


def get_ai_usage_summary() -> dict:
    """Totale en maandelijkse AI-kosten + uitsplitsing per model."""
    conn = get_connection()
    total = conn.execute(
        "SELECT COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(prompt_tokens),0) pt, "
        "COALESCE(SUM(completion_tokens),0) ct, COUNT(*) n FROM ai_usage"
    ).fetchone()
    month = conn.execute(
        "SELECT COALESCE(SUM(cost_usd),0) c, COUNT(*) n FROM ai_usage "
        "WHERE strftime('%Y-%m',created_at)=strftime('%Y-%m','now')"
    ).fetchone()
    by_model = conn.execute(
        "SELECT model, COUNT(*) n, COALESCE(SUM(prompt_tokens),0) pt, "
        "COALESCE(SUM(completion_tokens),0) ct, COALESCE(SUM(cost_usd),0) c "
        "FROM ai_usage GROUP BY model ORDER BY c DESC"
    ).fetchall()
    by_func = conn.execute(
        "SELECT function, COUNT(*) n, COALESCE(SUM(cost_usd),0) c "
        "FROM ai_usage GROUP BY function ORDER BY c DESC"
    ).fetchall()
    conn.close()
    return {
        "total_cost_usd":  total["c"],
        "total_calls":     total["n"],
        "total_prompt_tokens":     total["pt"],
        "total_completion_tokens": total["ct"],
        "month_cost_usd":  month["c"],
        "month_calls":     month["n"],
        "by_model":        [dict(r) for r in by_model],
        "by_function":     [dict(r) for r in by_func],
    }


# ── Handmatig ingegeven AI-kosten (de werkelijke factuur) ───────────────────
# De kosten in ai_usage zijn een RAMING uit tokengebruik en richtprijzen. Wat OpenAI
# je effectief aanrekent, weet enkel je factuur. Die kan je hier ingeven; ze wordt
# apart bijgehouden en apart getoond, zodat je meteen ziet hoe ver de raming van de
# werkelijkheid af zit — in plaats van beide op één hoop te gooien.

def add_ai_manual_cost(date: str, amount: float, currency: str = "USD",
                       description: str | None = None,
                       amount_usd: float | None = None) -> int:
    conn = get_connection()
    cur = conn.execute(
        "INSERT INTO ai_manual_costs (date,description,amount,currency,amount_usd) "
        "VALUES (?,?,?,?,?)",
        (str(date)[:10], (description or "").strip() or None, float(amount),
         (currency or "USD").upper(),
         float(amount_usd) if amount_usd is not None else None))
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return new_id


def get_ai_manual_costs(year_month: str | None = None) -> list[dict]:
    """Handmatig ingegeven AI-kosten, nieuwste eerst. year_month = 'JJJJ-MM'."""
    conn = get_connection()
    q, p = "SELECT * FROM ai_manual_costs", []
    if year_month:
        q += " WHERE substr(date,1,7)=?"
        p.append(year_month)
    q += " ORDER BY date DESC, id DESC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_ai_manual_cost(cost_id: int):
    conn = get_connection()
    conn.execute("DELETE FROM ai_manual_costs WHERE id=?", (int(cost_id),))
    conn.commit()
    conn.close()


def get_ai_manual_cost_summary() -> dict:
    """Totaal en maandtotaal van de handmatig ingegeven AI-kosten (in USD).

    Een lijn zonder omgerekend bedrag (bv. omdat er bij het ingeven geen wisselkoers
    beschikbaar was) telt niet mee in het USD-totaal: liever een onvolledig totaal
    dan een totaal dat stilzwijgend euro's als dollars optelt.
    """
    conn = get_connection()
    tot = conn.execute(
        "SELECT COALESCE(SUM(amount_usd),0) c, COUNT(*) n, "
        "SUM(CASE WHEN amount_usd IS NULL THEN 1 ELSE 0 END) missing "
        "FROM ai_manual_costs").fetchone()
    mon = conn.execute(
        "SELECT COALESCE(SUM(amount_usd),0) c, COUNT(*) n FROM ai_manual_costs "
        "WHERE substr(date,1,7)=strftime('%Y-%m','now')").fetchone()
    conn.close()
    return {"total_usd": tot["c"], "total_n": tot["n"],
            "missing_fx": tot["missing"] or 0,
            "month_usd": mon["c"], "month_n": mon["n"]}


# ── Dividendkalender (aangekondigde uitkeringen) ─────────────────────────────

def save_dividend_calendar(ticker: str, entries, source: str | None = None) -> int:
    """Bewaar/actualiseer kalenderlijnen voor één activum.

    'entries' is een lijst van {'ex_date', 'pay_date', 'amount', 'currency', 'note'}
    en optioneel 'source'. Geef je 'source' als argument mee, dan geldt die voor alle
    lijnen; anders draagt elke lijn haar eigen bron (bv. 'yahoo' of 'yahoo+fmp').
    De sleutel is (ticker, ex_date): dezelfde ex-datum die opnieuw binnenkomt werkt de
    bestaande lijn bij in plaats van te verdubbelen. Handmatig ingevoerde lijnen
    (source='manual') worden NOOIT door een automatische ophaling overschreven — wat
    je zelf uit de aankondiging van de vennootschap overnam, is betrouwbaarder dan wat
    een gratis gegevensbron ervan maakt.
    """
    t = (ticker or "").strip().upper()
    if not t:
        return 0
    conn = get_connection()
    n = 0
    for e in entries or []:
        ex = str(e.get("ex_date") or "")[:10]
        if not ex:
            continue
        src = source or (e.get("source") or "yahoo")
        existing = conn.execute(
            "SELECT id, source FROM dividend_calendar WHERE ticker=? AND ex_date=?",
            (t, ex)).fetchone()
        if existing and (existing["source"] or "") == "manual" and src != "manual":
            continue
        vals = (str(e.get("pay_date") or "")[:10] or None,
                float(e["amount"]) if e.get("amount") is not None else None,
                (e.get("currency") or "EUR").upper(), src,
                (e.get("note") or None))
        if existing:
            conn.execute(
                "UPDATE dividend_calendar SET pay_date=?, amount=?, currency=?, "
                "source=?, note=?, updated_at=datetime('now') WHERE id=?",
                vals + (existing["id"],))
        else:
            conn.execute(
                "INSERT INTO dividend_calendar (ticker,ex_date,pay_date,amount,"
                "currency,source,note) VALUES (?,?,?,?,?,?,?)", (t, ex) + vals)
        n += 1
    conn.commit()
    conn.close()
    return n


def get_dividend_calendar(tickers=None, since: str | None = None,
                          until: str | None = None) -> list[dict]:
    """Kalenderlijnen, oplopend op ex-datum. 'since'/'until' filteren op de ex-datum."""
    conn = get_connection()
    q, p, conds = "SELECT * FROM dividend_calendar", [], []
    if tickers:
        tl = [str(t).upper() for t in tickers]
        conds.append(f"ticker IN ({','.join('?' * len(tl))})")
        p.extend(tl)
    if since:
        conds.append("ex_date >= ?"); p.append(str(since)[:10])
    if until:
        conds.append("ex_date <= ?"); p.append(str(until)[:10])
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY ex_date ASC, ticker ASC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_dividend_calendar_entry(entry_id: int):
    conn = get_connection()
    conn.execute("DELETE FROM dividend_calendar WHERE id=?", (int(entry_id),))
    conn.commit()
    conn.close()


def set_calendar_manual_booked(entry_id: int, enabled: bool):
    """Handmatige 'geboekt'-markering voor één kalenderlijn (zie migratie hierboven
    voor de achtergrond). Geldt voor de volledige uitkering — dus voor alle
    rekeningen samen — net als de automatische detectie in 'dividend_booked_near'."""
    conn = get_connection()
    conn.execute("UPDATE dividend_calendar SET manual_booked=? WHERE id=?",
                 (1 if enabled else 0, int(entry_id)))
    conn.commit()
    conn.close()


def cleanup_dividend_calendar(keep_days: int = 800):
    """Ruim kalenderlijnen op die ver in het verleden liggen."""
    conn = get_connection()
    conn.execute("DELETE FROM dividend_calendar WHERE ex_date < date('now', ?)",
                 (f"-{int(keep_days)} days",))
    conn.commit()
    conn.close()


def dividend_booked_near(ticker: str, on_date: str, window_days: int = 21) -> bool:
    """Staat er al een dividendboeking voor dit activum rond deze datum?

    Wordt gebruikt om te tonen welke voorbije dividenddatums nog niet ingeboekt zijn.
    Bewust met een ruim venster: de betaaldatum van de bron en de valutadatum van je
    broker lopen vaak enkele dagen uiteen, en een venster dat te strak staat zou
    lijnen als 'ontbrekend' aanmerken die je wel degelijk hebt ingegeven.
    """
    t = (ticker or "").strip().upper()
    if not t or not on_date:
        return False
    conn = get_connection()
    row = conn.execute(
        "SELECT COUNT(*) n FROM dividends WHERE ticker=? "
        "AND date >= date(?, ?) AND date <= date(?, ?)",
        (t, str(on_date)[:10], f"-{int(window_days)} days",
         str(on_date)[:10], f"+{int(window_days)} days")).fetchone()
    conn.close()
    return bool(row and row["n"])


# ── Domeinen / sectoren ──────────────────────────────────────────────────────
# De sectorindeling volgt de gangbare GICS-hoofdsectoren (dezelfde die Yahoo,
# Morningstar en de meeste fondsbeheerders gebruiken), aangevuld met twee rubrieken
# die een particuliere portefeuille nodig heeft maar GICS niet kent: een brede
# indextracker hoort in geen enkele sector thuis, en er moet altijd een restcategorie
# zijn. De lijst is bewust UITBREIDBAAR: je kan er zelf rubrieken aan toevoegen
# (bv. 'Defensie' of 'Waterstof') zonder dat er iets in de code moet veranderen.
DEFAULT_SECTORS = [
    "Informatietechnologie",
    "Communicatiediensten",
    "Gezondheidszorg",
    "Financiële diensten",
    "Consument cyclisch",
    "Consument defensief",
    "Industrie",
    "Energie",
    "Basismaterialen",
    "Nutsbedrijven",
    "Vastgoed",
    "Gediversifieerd (index/fonds)",
    "Overige",
]

# Vertaaltabel van de sectornaam zoals onlinebronnen (Yahoo Finance) ze teruggeven
# naar de Nederlandstalige rubrieken hierboven. Sleutels in kleine letters.
SECTOR_ALIASES = {
    "technology": "Informatietechnologie",
    "information technology": "Informatietechnologie",
    "communication services": "Communicatiediensten",
    "communication": "Communicatiediensten",
    "healthcare": "Gezondheidszorg",
    "health care": "Gezondheidszorg",
    "financial services": "Financiële diensten",
    "financial": "Financiële diensten",
    "financials": "Financiële diensten",
    "consumer cyclical": "Consument cyclisch",
    "consumer discretionary": "Consument cyclisch",
    "consumer defensive": "Consument defensief",
    "consumer staples": "Consument defensief",
    "industrials": "Industrie",
    "industrial": "Industrie",
    "energy": "Energie",
    "basic materials": "Basismaterialen",
    "materials": "Basismaterialen",
    "utilities": "Nutsbedrijven",
    "real estate": "Vastgoed",
    "realestate": "Vastgoed",
}

SECTOR_UNKNOWN = "Niet toegewezen"


def get_sectors() -> list[str]:
    """De beschikbare domeinen/sectoren voor de keuzelijst. Leeg opgeslagen = de
    standaardlijst. Sectoren die al aan een activum hangen maar (nog) niet in de
    lijst staan, worden er automatisch bij gezet: zo verdwijnt een toewijzing nooit
    uit beeld doordat iemand de lijst inkort."""
    raw = get_setting("sector_list", "") or ""
    try:
        lst = json.loads(raw) if raw.strip() else []
    except (ValueError, TypeError):
        lst = []
    if not isinstance(lst, list) or not lst:
        lst = list(DEFAULT_SECTORS)
    out = [str(s).strip() for s in lst if str(s).strip()]
    conn = get_connection()
    try:
        used = [r["sector"] for r in conn.execute(
            "SELECT DISTINCT sector FROM assets WHERE sector IS NOT NULL AND sector<>''"
        ).fetchall()]
    except sqlite3.Error:
        used = []
    conn.close()
    for s in used:
        if s not in out:
            out.append(s)
    return out


def set_sectors(sectors: list[str]):
    """Vervang de volledige keuzelijst. Bestaande toewijzingen op activa blijven
    staan (get_sectors vult ze automatisch weer aan)."""
    clean, seen = [], set()
    for s in sectors or []:
        s = str(s).strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            clean.append(s)
    set_setting("sector_list", json.dumps(clean, ensure_ascii=False))


def add_sector(name: str) -> bool:
    """Voeg één rubriek toe aan de keuzelijst. False = bestond al (of leeg)."""
    name = (name or "").strip()
    if not name:
        return False
    cur = get_sectors()
    if any(name.lower() == s.lower() for s in cur):
        return False
    set_sectors(cur + [name])
    return True


def remove_sector(name: str) -> int:
    """Haal een rubriek uit de keuzelijst. Activa die ze gebruiken behouden hun
    toewijzing — die zou anders stilzwijgend verdwijnen. Geeft terug hoeveel activa
    de rubriek nog gebruiken (0 = veilig verwijderd)."""
    name = (name or "").strip()
    set_sectors([s for s in get_sectors() if s.lower() != name.lower()])
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) c FROM assets WHERE sector=?", (name,)).fetchone()["c"]
    conn.close()
    return int(n or 0)


def rename_sector(old: str, new: str) -> int:
    """Hernoem een rubriek overal: in de keuzelijst én op elk activum dat ze gebruikt.

    Zonder deze functie zou hernoemen betekenen: nieuwe rubriek toevoegen, elk
    activum apart omzetten, oude rubriek verwijderen — met het risico dat er eentje
    achterblijft en de taart plots twee bijna-identieke punten toont. Geeft terug
    hoeveel activa mee omgezet werden."""
    old, new = (old or "").strip(), (new or "").strip()
    if not old or not new or old == new:
        return 0
    conn = get_connection()
    cur = conn.execute("UPDATE assets SET sector=? WHERE sector=?", (new, old))
    n = cur.rowcount or 0
    conn.commit()
    conn.close()
    set_sectors([(new if s.lower() == old.lower() else s) for s in get_sectors()])
    return int(n)


def normalize_sector(raw) -> str | None:
    """Zet een sectornaam uit een onlinebron om naar een rubriek uit de keuzelijst.
    Onbekend maar niet leeg -> de naam zelf (die belandt dan als nieuwe rubriek in
    de lijst); leeg -> None."""
    s = str(raw or "").strip()
    if not s:
        return None
    mapped = SECTOR_ALIASES.get(s.lower())
    if mapped:
        return mapped
    for known in get_sectors():
        if known.lower() == s.lower():
            return known
    return s


def set_asset_sector(ticker: str, sector: str | None, source: str = "manual") -> None:
    """Ken een domein/sector toe aan een activum. sector=None wist de toewijzing.
    Een nieuwe rubriek wordt meteen aan de keuzelijst toegevoegd."""
    s = (sector or "").strip() or None
    if s:
        add_sector(s)
    conn = get_connection()
    conn.execute("UPDATE assets SET sector=?, sector_source=? WHERE ticker=?",
                 (s, (source if s else None), ticker.upper()))
    conn.commit()
    conn.close()


def get_asset_sectors() -> dict:
    """{ticker: sector} voor alle activa met een toewijzing."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT ticker, sector FROM assets WHERE sector IS NOT NULL AND sector<>''"
    ).fetchall()
    conn.close()
    return {r["ticker"]: r["sector"] for r in rows}


# ── Assets ──────────────────────────────────────────────────────────────────

def add_asset(ticker, name, asset_type="stock", etf_subtype="distributing",
              currency="EUR", exchange=None, isin=None, belgian_registered=1,
              country="BE", price_target=None, price_target_currency=None,
              sector=None, sector_source=None):
    conn = get_connection()
    conn.execute(
        """INSERT OR IGNORE INTO assets
           (ticker,name,asset_type,etf_subtype,currency,exchange,isin,belgian_registered,country,
            price_target,price_target_currency,sector,sector_source)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ticker.upper(), name, asset_type, etf_subtype, currency, exchange, isin,
         int(belgian_registered), (country or "BE").upper(),
         price_target, price_target_currency,
         (sector or "").strip() or None,
         (sector_source or ("manual" if sector else None)))
    )
    conn.commit()
    conn.close()
    if sector:
        add_sector(sector)
    if price_target is not None:
        log_price_target(ticker, price_target,
                         price_target_currency or currency or "EUR", "manual")


def update_asset(ticker, name=None, asset_type=None, etf_subtype=None,
                 currency=None, exchange=None, isin=None, belgian_registered=None,
                 country=None, resolved_symbol=None, price_target=None,
                 price_target_currency=None, clear_price_target=False,
                 sector=None, sector_source=None, clear_sector=False):
    conn = get_connection()
    fields, vals = [], []
    if clear_sector:
        fields.append("sector=NULL"); fields.append("sector_source=NULL")
    elif sector is not None:
        fields.append("sector=?");        vals.append(str(sector).strip() or None)
        fields.append("sector_source=?"); vals.append(sector_source or "manual")
    if name        is not None: fields.append("name=?");        vals.append(name)
    if asset_type  is not None: fields.append("asset_type=?");  vals.append(asset_type)
    if etf_subtype is not None: fields.append("etf_subtype=?"); vals.append(etf_subtype)
    if currency    is not None: fields.append("currency=?");    vals.append(currency)
    if exchange    is not None: fields.append("exchange=?");    vals.append(exchange)
    if isin        is not None: fields.append("isin=?");        vals.append(isin)
    if country     is not None: fields.append("country=?");     vals.append(country.upper())
    if belgian_registered is not None:
        fields.append("belgian_registered=?"); vals.append(int(belgian_registered))
    if resolved_symbol is not None:
        fields.append("resolved_symbol=?"); vals.append(resolved_symbol)
    if clear_price_target:
        fields.append("price_target=NULL"); fields.append("price_target_currency=NULL")
    else:
        if price_target is not None:
            fields.append("price_target=?"); vals.append(price_target)
        if price_target_currency is not None:
            fields.append("price_target_currency=?"); vals.append(price_target_currency)
    if fields:
        vals.append(ticker.upper())
        conn.execute(f"UPDATE assets SET {','.join(fields)} WHERE ticker=?", vals)
        conn.commit()
    conn.close()
    if sector and not clear_sector:
        add_sector(str(sector).strip())
    # Koersdoel-historiek: een handmatige wijziging van het koersdoel loggen (punt 8).
    if price_target is not None and not clear_price_target:
        cur = price_target_currency
        if cur is None:
            a = get_asset(ticker)
            cur = (a.get("price_target_currency") or a.get("currency") or "EUR") if a else "EUR"
        log_price_target(ticker, price_target, cur, "manual")


def get_assets() -> list[dict]:
    conn = get_connection()
    rows = conn.execute("SELECT * FROM assets ORDER BY ticker").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_asset(ticker: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM assets WHERE ticker=?", (ticker.upper(),)).fetchone()
    conn.close()
    return dict(row) if row else None


def rename_ticker(old: str, new: str) -> bool:
    """Hernoem een ticker overal (assets + transacties + dividenden +
    koershistoriek + AI-ratings). Geeft False als de nieuwe ticker al bestaat."""
    o, n = old.upper(), new.upper()
    if o == n:
        return True
    conn = get_connection()
    exists = conn.execute("SELECT 1 FROM assets WHERE ticker=?", (n,)).fetchone()
    if exists:
        conn.close()
        return False
    for tbl in ("assets", "transactions", "dividends", "price_history", "ai_ratings"):
        conn.execute(f"UPDATE {tbl} SET ticker=? WHERE ticker=?", (n, o))
    conn.commit()
    conn.close()
    return True


def delete_asset(ticker: str):
    conn = get_connection()
    t = ticker.upper()
    conn.execute("DELETE FROM price_history WHERE ticker=?", (t,))
    conn.execute("DELETE FROM dividends WHERE ticker=?", (t,))
    conn.execute("DELETE FROM transactions WHERE ticker=?", (t,))
    conn.execute("DELETE FROM assets WHERE ticker=?", (t,))
    conn.commit()
    conn.close()


def execute_fund_transfer(source_ticker: str, dest_ticker: str, account: str,
                          quantity: float, transfer_date: str,
                          dest_account: str | None = None,
                          notes: str | None = None) -> dict:
    """Voer een fondstransfer/-fusie uit: 'quantity' stuks van source_ticker
    verhuizen naar dest_ticker, MET BEHOUD van de FIFO-kostbasis én de
    oorspronkelijke aankoopdatum per lot. Fiscaal GEEN belastbaar feit: geen
    beurstaks, geen gerealiseerde meer-/minwaarde, en GEEN cashbeweging (net als
    een toekenning of stockdividend — zie is_transfer in compute_cash_positions()
    en cash_ledger()).

    Werkwijze:
      1. Bepaal — zonder iets te schrijven — welke bestaande loten van
         (source_ticker, account) door deze hoeveelheid worden opgeëist, oudste
         eerst (belgian_tax.plan_transfer_lots()).
      2. Eén 'sell'-transactie op source_ticker (is_transfer=1, tob_tax=0) GEDATEERD
         op de transferdatum, voor de volledige hoeveelheid. Het bedrag is de som
         van de opgeëiste kostbasis (geen marktwaarde nodig): de fiscale motor
         negeert dit bedrag toch voor is_transfer-transacties en boekt altijd 0
         winst/verlies (zie belgian_tax._fifo_core).
      3. Eén 'buy'-transactie PER opgeëist lot op dest_ticker (is_transfer=1,
         tob_tax=0), telkens GEDATEERD op de transferdatum (voor de juiste FIFO-
         volgorde t.o.v. eventuele andere transacties op dest_ticker en voor een
         correcte portefeuille-evolutie) maar met 'origin_date' op de ECHTE
         oorspronkelijke aankoopdatum van dat lot — die telt voor de kostbasis-
         continuïteit en de fotomoment-grens van het regime. Prijs (EUR) en een
         eventuele lock_until worden exact van het bronlot overgenomen.

    dest_account: rekening voor de bestemming; standaard dezelfde rekening als de
    bron (het is dezelfde bewaarplaats, enkel het fonds verandert van naam/ISIN).

    Geeft {"ok": False, "error": ...} bij een probleem (bv. onvoldoende stukken),
    anders {"ok": True, "group", "out_id", "in_ids", "portions", "locked_quantity"}.
    """
    import belgian_tax as _bt
    source_ticker = (source_ticker or "").upper()
    dest_ticker   = (dest_ticker or "").upper()
    account       = account or DEFAULT_ACCOUNT
    dest_account  = dest_account or account
    transfer_date = str(transfer_date)[:10]

    if source_ticker == dest_ticker and account == dest_account:
        return {"ok": False, "error": "Bron en bestemming zijn identiek (zelfde "
                                      "activum, zelfde rekening) — er is niets te transfereren."}
    if not get_asset(dest_ticker):
        return {"ok": False, "error": f"Bestemmingsactivum {dest_ticker} bestaat nog "
                                      "niet — voeg het eerst toe via 🏢 Activa."}

    plan = _bt.plan_transfer_lots(source_ticker, account, quantity)
    if plan.get("error"):
        return {"ok": False, "error": plan["error"]}
    portions = plan["portions"]
    if not portions:
        return {"ok": False, "error": "Geen stukken gevonden om te transfereren."}

    group     = "xfer_" + uuid.uuid4().hex[:10]
    dest_name = (get_asset(dest_ticker) or {}).get("name") or dest_ticker
    src_name  = (get_asset(source_ticker) or {}).get("name") or source_ticker
    total_cost = sum(p["quantity"] * p["price_per_unit"] for p in portions)

    out_id = add_transaction(
        ticker=source_ticker, transaction_type="sell", date=transfer_date,
        quantity=quantity, price_per_unit=(total_cost / quantity if quantity else 0.0),
        total_amount=total_cost, currency="EUR", tob_tax=0.0,
        notes=(notes or f"Transfer naar {dest_name} ({dest_ticker}) — "
                       f"{quantity:g} stuks · groep {group}"),
        account=account, costs=0.0, costs_currency="EUR", fx_rate=1.0,
        total_amount_eur=total_cost, costs_eur=0.0,
        is_transfer=1, transfer_group=group)

    in_ids = []
    for p in portions:
        amt = p["quantity"] * p["price_per_unit"]
        tid = add_transaction(
            ticker=dest_ticker, transaction_type="buy", date=transfer_date,
            quantity=p["quantity"], price_per_unit=p["price_per_unit"],
            total_amount=amt, currency="EUR", tob_tax=0.0,
            notes=(f"Transfer vanuit {src_name} ({source_ticker}) — oorspronkelijk "
                  f"lot van {p['date']} · groep {group}"),
            account=dest_account, costs=0.0, costs_currency="EUR", fx_rate=1.0,
            total_amount_eur=amt, costs_eur=0.0,
            lock_until=p.get("lock_until"),
            is_transfer=1, transfer_group=group, origin_date=p["date"])
        in_ids.append(tid)

    return {"ok": True, "group": group, "out_id": out_id, "in_ids": in_ids,
            "portions": portions, "locked_quantity": plan.get("locked_quantity", 0.0)}


def get_fund_transfers() -> list[dict]:
    """Alle geregistreerde fondstransfers, gegroepeerd per transfer_group.
    Nieuwste eerst. Elke groep bevat de 'out'-transactie (bron) en de 'in'-
    transacties (bestemming, één per meegenomen lot)."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM transactions WHERE is_transfer=1 AND transfer_group IS NOT NULL "
        "ORDER BY transfer_group, transaction_type DESC, date ASC"
    ).fetchall()
    conn.close()
    groups: dict[str, dict] = {}
    for r in rows:
        t = dict(r)
        g = groups.setdefault(t["transfer_group"], {"group": t["transfer_group"],
                                                     "out": None, "ins": []})
        if t["transaction_type"] == "sell":
            g["out"] = t
        else:
            g["ins"].append(t)
    out = list(groups.values())
    out.sort(key=lambda g: (g["out"]["date"] if g["out"] else "", g["group"]), reverse=True)
    return out


# ── Transactions ─────────────────────────────────────────────────────────────

def add_transaction(ticker, transaction_type, date, quantity, price_per_unit,
                    total_amount, currency="EUR", tob_tax=0.0, notes=None,
                    account=DEFAULT_ACCOUNT, costs=0.0, costs_currency="EUR",
                    fx_rate=1.0, total_amount_eur=None, costs_eur=None,
                    price_target=None, is_performance_share=0, income_tax_eur=0.0,
                    fx_manual=0, tob_manual=0, lock_until=None, is_stock_dividend=0,
                    is_transfer=0, transfer_group=None, origin_date=None):
    if total_amount_eur is None:
        total_amount_eur = total_amount * (fx_rate or 1.0)
    if costs_eur is None:
        costs_eur = 0.0
    conn = get_connection()
    cur = conn.execute(
        """INSERT INTO transactions
           (ticker,transaction_type,date,quantity,price_per_unit,total_amount,
            currency,tob_tax,notes,account,costs,costs_currency,costs_eur,
            total_amount_eur,fx_rate,price_target,is_performance_share,income_tax_eur,
            fx_manual,tob_manual,lock_until,is_stock_dividend,is_transfer,
            transfer_group,origin_date)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ticker.upper(), transaction_type, date, quantity, price_per_unit,
         total_amount, currency, tob_tax, notes, account, costs, costs_currency,
         costs_eur, total_amount_eur, fx_rate, price_target,
         int(is_performance_share or 0), income_tax_eur or 0.0,
         int(fx_manual or 0), int(tob_manual or 0),
         (str(lock_until)[:10] if lock_until else None), int(is_stock_dividend or 0),
         int(is_transfer or 0), transfer_group,
         (str(origin_date)[:10] if origin_date else None))
    )
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    if price_target is not None:
        log_price_target(ticker, price_target, currency or "EUR", "manual",
                         note="via transactie", set_at=(str(date)[:10] + " 00:00:00"))
    return new_id


def update_transaction(txn_id: int, **fields):
    """Werk willekeurige velden van een transactie bij (voor correcties)."""
    allowed = {"ticker", "transaction_type", "date", "quantity", "price_per_unit",
               "total_amount", "currency", "tob_tax", "notes", "account", "costs",
               "costs_currency", "costs_eur", "total_amount_eur", "fx_rate",
               "price_target", "is_performance_share", "income_tax_eur",
               "fx_manual", "tob_manual", "lock_until", "is_stock_dividend",
               "is_transfer", "transfer_group", "origin_date"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            vals.append(v.upper() if k == "ticker" and isinstance(v, str) else v)
    if not sets:
        return
    vals.append(txn_id)
    conn = get_connection()
    conn.execute(f"UPDATE transactions SET {', '.join(sets)} WHERE id=?", vals)
    conn.commit()
    # Ticker + munt van deze transactie ophalen voor een eventuele koersdoel-log.
    row = conn.execute("SELECT ticker, currency, date FROM transactions WHERE id=?",
                       (txn_id,)).fetchone()
    conn.close()
    if fields.get("price_target") is not None and row:
        log_price_target(row["ticker"], fields["price_target"],
                         row["currency"] or "EUR", "manual", note="via transactie")


def get_transactions(ticker=None, year=None, txn_type=None, account=None,
                     adjusted=True) -> list[dict]:
    conn = get_connection()
    q, p = "SELECT * FROM transactions", []
    conds = []
    if ticker:   conds.append("ticker=?");              p.append(ticker.upper())
    if year:     conds.append("strftime('%Y',date)=?"); p.append(str(year))
    if txn_type: conds.append("transaction_type=?");    p.append(txn_type)
    if account:  conds.append("account=?");             p.append(account)
    if conds: q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY date ASC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    txns = [dict(r) for r in rows]
    return _apply_splits(txns) if adjusted else txns


# ── Aandelensplitsingen ───────────────────────────────────────────────────────

def add_split(ticker, split_date, ratio):
    conn = get_connection()
    conn.execute("INSERT INTO splits (ticker,split_date,ratio) VALUES (?,?,?)",
                 (ticker.upper(), split_date, float(ratio)))
    conn.commit()
    conn.close()


def get_splits(ticker=None) -> list[dict]:
    conn = get_connection()
    if ticker:
        rows = conn.execute("SELECT * FROM splits WHERE ticker=? ORDER BY split_date",
                            (ticker.upper(),)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM splits ORDER BY ticker, split_date").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_split(split_id: int):
    conn = get_connection()
    conn.execute("DELETE FROM splits WHERE id=?", (split_id,))
    conn.commit()
    conn.close()


def _all_splits_map() -> dict:
    """{ticker: [(split_date, ratio), ...]} — leeg als er geen splits zijn."""
    out: dict[str, list] = {}
    for s in get_splits():
        out.setdefault(s["ticker"], []).append((s["split_date"], float(s["ratio"])))
    return out


def _apply_splits(txns: list[dict]) -> list[dict]:
    """Pas geregistreerde splitsingen toe op transacties die vóór de splitsdatum
    vallen: aantal × ratio, prijs ÷ ratio (kostbasis blijft gelijk). Yahoo-koersen
    zijn al split-gecorrigeerd, dus zo blijven posities en waarde consistent."""
    smap = _all_splits_map()
    if not smap:
        return txns
    for t in txns:
        splits = smap.get(t["ticker"])
        if not splits:
            continue
        factor = 1.0
        tdate = (t.get("date") or "")[:10]
        for sdate, ratio in splits:
            if tdate < sdate[:10] and ratio:      # gekocht/verkocht vóór de splitsing
                factor *= ratio
        if factor != 1.0:
            if t.get("quantity") is not None:
                t["quantity"] = t["quantity"] * factor
            if t.get("price_per_unit") is not None:
                t["price_per_unit"] = t["price_per_unit"] / factor
            if t.get("price_target"):
                t["price_target"] = t["price_target"] / factor
            t["_split_factor"] = factor          # markering voor weergave
    return txns


def update_transaction_account(txn_id: int, account: str):
    conn = get_connection()
    conn.execute("UPDATE transactions SET account=? WHERE id=?", (account, txn_id))
    conn.commit()
    conn.close()


def set_transaction_eur(txn_id: int, fx_rate: float, total_amount_eur: float,
                        costs_eur: float):
    conn = get_connection()
    conn.execute(
        "UPDATE transactions SET fx_rate=?, total_amount_eur=?, costs_eur=? WHERE id=?",
        (fx_rate, total_amount_eur, costs_eur, txn_id)
    )
    conn.commit()
    conn.close()


def delete_transaction(txn_id: int, group: str | None = None):
    conn = get_connection()
    row = _row_dict(conn, "transactions", txn_id)
    if row:
        _trash_row(conn, "transactions", row, group,
                   f"{row.get('transaction_type')} {row.get('quantity')} x "
                   f"{row.get('ticker')} op {str(row.get('date'))[:10]}")
    conn.execute("DELETE FROM transactions WHERE id=?", (txn_id,))
    conn.commit()
    conn.close()


# ── Dividends ────────────────────────────────────────────────────────────────

def add_dividend(ticker, date, gross_amount, withholding_tax=0.0,
                 currency="EUR", notes=None, fx_rate=1.0,
                 gross_eur=None, withholding_eur=None,
                 foreign_wht_withheld=0, belgian_rv_withheld=None,
                 account=None, details=None, fx_manual=0):
    """ticker mag None zijn voor interest/securities lending die niet aan een
    specifiek activum gekoppeld zijn (bv. cash-rekeninginterest).

    belgian_rv_withheld=None (standaard) leidt de vlag af uit de CASH-boeking
    (zie rv_withheld_from_cash). Zo hoeft geen enkele oproeper — invoerformulier,
    bulkimport, herberekening — die regel te herhalen, en kan een oproeper ze nog
    altijd expliciet overschrijven."""
    if gross_eur is None:
        gross_eur = gross_amount * (fx_rate or 1.0)
    if withholding_eur is None:
        withholding_eur = withholding_tax * (fx_rate or 1.0)
    if not account:
        account = DEFAULT_ACCOUNT
    d = details or {}
    if d.get("net_eur") is None:
        d["net_eur"] = gross_eur - withholding_eur
    if d.get("cash_basis") is None:
        d["cash_basis"] = "net"
    if d.get("cash_eur") is None:
        d["cash_eur"] = d["net_eur"]
    if d.get("kind") is None:
        d["kind"] = "dividend"
    if belgian_rv_withheld is None:
        _chain_rv = d.get("belgian_rv_amt")
        if _chain_rv is None:
            # Geen expliciete keten meegegeven: leid de RV af uit de totalen.
            _fx = fx_rate or 1.0
            _chain_rv = withholding_eur - (d.get("foreign_wht_amt") or 0.0) * _fx
        belgian_rv_withheld = rv_withheld_from_cash(d.get("cash_basis"), _chain_rv)
    cols = ["ticker", "date", "gross_amount", "withholding_tax", "currency", "notes",
            "fx_rate", "gross_eur", "withholding_eur",
            "foreign_wht_withheld", "belgian_rv_withheld", "account",
            "gross_before_wht", "gross_before_wht_cur", "foreign_wht_amt",
            "foreign_wht_cur", "gross_after_wht", "gross_after_wht_cur",
            "belgian_rv_amt", "net_received", "net_received_cur", "net_eur",
            "cash_basis", "cash_eur", "kind", "fx_manual",
            "paid_in_shares", "shares_received"]
    vals = [ticker.strip().upper() if ticker else None, date, gross_amount, withholding_tax, currency, notes,
            fx_rate, gross_eur, withholding_eur,
            int(foreign_wht_withheld), int(belgian_rv_withheld), account,
            d.get("gross_before_wht"), d.get("gross_before_wht_cur"),
            d.get("foreign_wht_amt"), d.get("foreign_wht_cur"),
            d.get("gross_after_wht"), d.get("gross_after_wht_cur"),
            d.get("belgian_rv_amt"), d.get("net_received"),
            d.get("net_received_cur"), d.get("net_eur"),
            d.get("cash_basis"), d.get("cash_eur"), d.get("kind"), int(fx_manual),
            int(d.get("paid_in_shares") or 0), d.get("shares_received")]
    conn = get_connection()
    cur = conn.execute(
        f"INSERT INTO dividends ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
        vals)
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return new_id


def get_dividends(ticker=None, year=None, account=None) -> list[dict]:
    conn = get_connection()
    q, p = "SELECT * FROM dividends", []
    conds = []
    if ticker:  conds.append("ticker=?");             p.append(ticker.upper())
    if year:    conds.append("strftime('%Y',date)=?"); p.append(str(year))
    if account: conds.append("account=?");            p.append(account)
    if conds: q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY date DESC"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_dividend_account(div_id: int, account: str):
    conn = get_connection()
    conn.execute("UPDATE dividends SET account=? WHERE id=?", (account, div_id))
    conn.commit()
    conn.close()


_DIV_EDITABLE = {
    "date", "account", "notes", "currency", "gross_amount", "withholding_tax",
    "fx_rate", "gross_eur", "withholding_eur", "net_eur",
    "foreign_wht_withheld", "belgian_rv_withheld",
    "gross_before_wht", "gross_before_wht_cur", "foreign_wht_amt", "foreign_wht_cur",
    "gross_after_wht", "gross_after_wht_cur", "belgian_rv_amt",
    "net_received", "net_received_cur", "cash_basis", "cash_eur", "kind",
    "manual_override", "fx_manual",
}


def update_dividend(div_id: int, **fields):
    """Werk een dividend bij. Enkel toegelaten kolommen (whitelist) worden gewijzigd."""
    sets, vals = [], []
    for k, v in fields.items():
        if k in _DIV_EDITABLE:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    vals.append(div_id)
    conn = get_connection()
    conn.execute(f"UPDATE dividends SET {','.join(sets)} WHERE id=?", vals)
    conn.commit()
    conn.close()


def delete_dividend(div_id: int, with_linked_txn: bool = True,
                    group: str | None = None) -> int:
    """Verwijder een dividend. Hoort er een automatisch aangemaakte aanwastransactie
    bij (stockdividend), dan verdwijnt die standaard mee — anders blijven er stukken
    in je positie staan waarvan de aanleiding weg is.

    Geeft het aantal mee verwijderde transacties terug (0 of 1)."""
    conn = get_connection()
    drow = _row_dict(conn, "dividends", div_id)
    linked = (drow or {}).get("linked_txn_id")
    n = 0
    if with_linked_txn and linked:
        trow = _row_dict(conn, "transactions", linked)
        if trow:
            _trash_row(conn, "transactions", trow, group,
                       f"aanwas {trow.get('quantity')} x {trow.get('ticker')} "
                       "(stockdividend)")
        cur = conn.execute("DELETE FROM transactions WHERE id=?", (linked,))
        n = cur.rowcount or 0
    if drow:
        _trash_row(conn, "dividends", drow, group,
                   f"dividend {drow.get('ticker')} op {str(drow.get('date'))[:10]}")
    conn.execute("DELETE FROM dividends WHERE id=?", (div_id,))
    conn.commit()
    conn.close()
    return n


def add_stock_dividend(txn_kwargs: dict, div_kwargs: dict) -> tuple[int, int]:
    """Boek een stockdividend als ÉÉN geheel: de aanwastransactie en het dividend,
    in dezelfde databasetransactie, met de koppeling erbij.

    Waarom niet gewoon twee losse aanroepen: faalt de tweede, dan blijft de eerste
    achter als wees — een aanwas van stukken zonder dividend, of omgekeerd. Hier
    geldt alles-of-niets, en het dividend weet achteraf welke transactie erbij hoort.

    Geeft (dividend_id, transactie_id) terug.
    """
    # De bestaande functies bouwen de kolomlijsten en de afgeleide velden op; die
    # logica willen we niet dupliceren. We voeren ze uit binnen één verbinding door
    # de commit van beide af te wachten en bij een fout alles terug te draaien.
    txn_id = None
    div_id = None
    try:
        txn_id = add_transaction(**txn_kwargs)
        div_id = add_dividend(**div_kwargs)
        conn = get_connection()
        conn.execute("UPDATE dividends SET linked_txn_id=? WHERE id=?", (txn_id, div_id))
        conn.commit()
        conn.close()
        return div_id, txn_id
    except Exception:
        # Opruimen wat er al stond, zodat er geen halve boeking achterblijft.
        try:
            if div_id is not None:
                delete_dividend(div_id, with_linked_txn=False)
            if txn_id is not None:
                delete_transaction(txn_id)
        except Exception as exc:
            logger.error(f"add_stock_dividend: terugdraaien faalde ({exc}) — "
                         f"controleer transactie {txn_id} en dividend {div_id} handmatig.")
        raise


def set_dividend_eur(div_id: int, fx_rate: float, gross_eur: float,
                     withholding_eur: float):
    conn = get_connection()
    conn.execute(
        "UPDATE dividends SET fx_rate=?, gross_eur=?, withholding_eur=? WHERE id=?",
        (fx_rate, gross_eur, withholding_eur, div_id)
    )
    conn.commit()
    conn.close()


# ── Price history ────────────────────────────────────────────────────────────

def save_price(ticker: str, price: float, currency: str = "EUR"):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:00")
    conn = get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO price_history (ticker,timestamp,price,currency) VALUES (?,?,?,?)",
        (ticker.upper(), ts, price, currency)
    )
    conn.commit()
    conn.close()


def get_latest_price(ticker: str) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        "SELECT price,currency,timestamp FROM price_history WHERE ticker=? ORDER BY timestamp DESC LIMIT 1",
        (ticker.upper(),)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# ── Marktopportuniteiten (luik 2 van het dagelijkse AI-advies) ───────────────

def save_market_idea(batch_id: str, idea_date: str, bucket: str, ticker: str,
                     name=None, exchange=None, isin=None, currency="EUR",
                     rating=None, price_at_advice=None, price_target=None,
                     dividend_yield=None, horizon=None, rationale=None,
                     catalysts=None, risks=None, model=None):
    """Sla één koopidee uit het marktadvies op."""
    conn = get_connection()
    conn.execute(
        """INSERT INTO market_ideas
           (batch_id,idea_date,bucket,ticker,name,exchange,isin,currency,rating,
            price_at_advice,price_target,dividend_yield,horizon,rationale,
            catalysts,risks,model)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (batch_id, idea_date, bucket, ticker.upper(), name, exchange, isin, currency,
         rating, price_at_advice, price_target, dividend_yield, horizon, rationale,
         catalysts, risks, model),
    )
    conn.commit()
    conn.close()


def get_market_ideas(batch_id: str | None = None, since_date: str | None = None,
                     ticker: str | None = None, limit: int | None = None) -> list[dict]:
    """Koopideeën, nieuwste eerst. since_date = 'YYYY-MM-DD' (inclusief)."""
    conn = get_connection()
    q, p, conds = "SELECT * FROM market_ideas", [], []
    if batch_id:
        conds.append("batch_id=?"); p.append(batch_id)
    if since_date:
        conds.append("idea_date>=?"); p.append(since_date)
    if ticker:
        conds.append("ticker=?"); p.append(ticker.upper())
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY idea_date DESC, id ASC"
    if limit:
        q += " LIMIT ?"; p.append(limit)
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_latest_idea_batch() -> str | None:
    """Batch-id van de meest recente ronde marktopportuniteiten."""
    conn = get_connection()
    row = conn.execute(
        "SELECT batch_id FROM market_ideas ORDER BY idea_date DESC, id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    return row["batch_id"] if row else None


def get_idea_tickers_since(since_date: str, limit: int = 200) -> list[str]:
    """Unieke tickers uit de koopideeën sinds een datum — de scheduler volgt hun
    koers op zodat het rendement sinds advies zonder netwerkcalls getoond kan
    worden. Nieuwste ideeën eerst, afgetopt op 'limit'."""
    conn = get_connection()
    rows = conn.execute(
        """SELECT ticker, MAX(idea_date) AS d FROM market_ideas
           WHERE idea_date >= ? GROUP BY ticker ORDER BY d DESC LIMIT ?""",
        (since_date, limit),
    ).fetchall()
    conn.close()
    return [r["ticker"] for r in rows]


def cleanup_old_market_ideas(keep_days: int = 400):
    conn = get_connection()
    conn.execute("DELETE FROM market_ideas WHERE idea_date < date('now', ? || ' days')",
                 (f"-{keep_days}",))
    conn.commit()
    conn.close()


def get_previous_closes(tickers: list[str], before_date: str) -> dict[str, dict]:
    """Laatst opgeslagen koers STRIKT vóór 'before_date' (YYYY-MM-DD), per ticker,
    in één query. Dat is de referentie voor de dagelijkse P/L: de laatste koers van
    de vorige (beurs)dag. Tickers zonder oudere koers ontbreken in het resultaat."""
    if not tickers:
        return {}
    keys = [t.upper() for t in tickers]
    placeholders = ",".join("?" * len(keys))
    conn = get_connection()
    rows = conn.execute(
        f"""SELECT ticker, price, currency, MAX(timestamp) AS timestamp
            FROM price_history
            WHERE ticker IN ({placeholders}) AND timestamp < ?
            GROUP BY ticker""",
        keys + [f"{before_date} 00:00:00"],
    ).fetchall()
    conn.close()
    return {r["ticker"]: dict(r) for r in rows}


def record_price_failure(ticker: str) -> int:
    """Tel één mislukte koersophaling voor dit activum en geef de nieuwe stand terug."""
    conn = get_connection()
    conn.execute("UPDATE assets SET price_fail_count = COALESCE(price_fail_count,0) + 1 "
                 "WHERE ticker=?", (ticker.upper(),))
    conn.commit()
    row = conn.execute("SELECT price_fail_count FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    return int(row["price_fail_count"]) if row and row["price_fail_count"] else 0


def reset_price_failures(ticker: str):
    conn = get_connection()
    conn.execute("UPDATE assets SET price_fail_count=0 WHERE ticker=?", (ticker.upper(),))
    conn.commit()
    conn.close()


def get_price_fail_count(ticker: str) -> int:
    conn = get_connection()
    row = conn.execute("SELECT price_fail_count FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    return int(row["price_fail_count"]) if row and row["price_fail_count"] else 0


def get_latest_prices(tickers: list[str]) -> dict[str, dict]:
    """Recentste opgeslagen koers voor meerdere tickers in EEN query
    (i.p.v. get_latest_price per ticker). Sleutels zijn UPPERCASE tickers;
    waarden dicts met price, currency en timestamp. Tickers zonder opgeslagen
    koers ontbreken in het resultaat."""
    if not tickers:
        return {}
    keys = [t.upper() for t in tickers]
    placeholders = ",".join("?" * len(keys))
    conn = get_connection()
    rows = conn.execute(
        f"""SELECT ticker, price, currency, MAX(timestamp) AS timestamp
            FROM price_history WHERE ticker IN ({placeholders})
            GROUP BY ticker""",
        keys,
    ).fetchall()
    conn.close()
    return {r["ticker"]: dict(r) for r in rows}


def get_price_history(ticker: str, days: int = 30) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """SELECT timestamp,price,currency FROM price_history
           WHERE ticker=? AND timestamp>=datetime('now',? || ' days')
           ORDER BY timestamp ASC""",
        (ticker.upper(), f"-{days}")
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── AI Evaluations ───────────────────────────────────────────────────────────

def save_ai_evaluation(evaluation_type: str, content: str,
                       timing: str = None, tickers: str = None):
    conn = get_connection()
    conn.execute(
        "INSERT INTO ai_evaluations (evaluation_type,timing,content,tickers) VALUES (?,?,?,?)",
        (evaluation_type, timing, content, tickers)
    )
    conn.commit()
    conn.close()


def get_ai_evaluations(evaluation_type: str = None, limit: int = 10) -> list[dict]:
    conn = get_connection()
    q, p = "SELECT * FROM ai_evaluations", []
    if evaluation_type:
        q += " WHERE evaluation_type=?"
        p.append(evaluation_type)
    q += " ORDER BY created_at DESC LIMIT ?"
    p.append(limit)
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def cleanup_old_prices(keep_days: int = 90):
    conn = get_connection()
    conn.execute(
        "DELETE FROM price_history WHERE timestamp < datetime('now', ? || ' days')",
        (f"-{keep_days}",)
    )
    conn.commit()
    conn.close()

# ── Back-up en herstel ────────────────────────────────────────────────────────
# De volledige toestand van de app zit in één SQLite-bestand. Een back-up is dus
# een kopie van dat bestand — maar een RUWE bestandskopie van een draaiende
# database is niet betrouwbaar: met WAL staan de recentste wijzigingen in een
# apart -wal-bestand, en een kopie tijdens een schrijfactie kan halverwege een
# transactie vallen. Daarom gebruiken we 'VACUUM INTO': SQLite schrijft zelf een
# consistente, compacte kopie weg terwijl de app gewoon doordraait. Geen
# aparte -wal/-shm-bestanden nodig, en het resultaat is meteen een geldige
# database die je zo kunt openen.

BACKUP_DIRNAME = "backups"
BACKUP_PREFIX  = "portfolio-"
BACKUP_SUFFIX  = ".db"


def backup_dir() -> str:
    """Map waarin de back-ups staan (naast de database, in de datamap)."""
    return os.path.join(DATA_DIR, BACKUP_DIRNAME)


def _backup_name(tag: str = "auto") -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = "".join(c for c in tag if c.isalnum() or c in "-_") or "auto"
    return f"{BACKUP_PREFIX}{stamp}-{safe}{BACKUP_SUFFIX}"


def _free_backup_path(directory: str, tag: str) -> str:
    """Een nog niet bestaand pad voor een nieuwe back-up.

    De naam bevat de tijd tot op de seconde, maar twee back-ups binnen dezelfde
    seconde zijn best mogelijk (herstellen maakt er zelf één, en een dubbele klik
    op de knop ook). VACUUM INTO weigert te schrijven naar een bestaand bestand —
    het overschrijft nooit, en dat is maar goed ook. Vandaar een oplopend
    volgnummer in plaats van een fout.
    """
    base = _backup_name(tag)
    path = os.path.join(directory, base)
    if not os.path.exists(path):
        return path
    stem = base[:-len(BACKUP_SUFFIX)]
    for i in range(2, 100):
        path = os.path.join(directory, f"{stem}-{i}{BACKUP_SUFFIX}")
        if not os.path.exists(path):
            return path
    raise RuntimeError("Kon geen vrije bestandsnaam voor de back-up vinden.")


def create_backup(tag: str = "auto") -> dict:
    """Maak een consistente back-up van de database. Geeft
    {'path', 'name', 'size', 'created'} terug; gooit bij een fout.

    tag komt in de bestandsnaam terecht ('auto' voor de geplande back-up,
    'handmatig' voor de knop, 'voor-herstel' voor de veiligheidskopie).
    """
    d = backup_dir()
    os.makedirs(d, exist_ok=True)
    path = _free_backup_path(d, tag)
    conn = get_connection()
    try:
        # VACUUM INTO vereist SQLite 3.27+ (Python 3.11 levert ruim nieuwer).
        conn.execute("VACUUM INTO ?", (path,))
    finally:
        conn.close()
    st = os.stat(path)
    logger.info(f"Back-up gemaakt: {path} ({st.st_size} bytes)")
    return {"path": path, "name": os.path.basename(path), "size": st.st_size,
            "created": datetime.fromtimestamp(st.st_mtime)}


def list_backups() -> list[dict]:
    """Alle aanwezige back-ups, nieuwste eerst."""
    d = backup_dir()
    if not os.path.isdir(d):
        return []
    out = []
    for fn in os.listdir(d):
        if not (fn.startswith(BACKUP_PREFIX) and fn.endswith(BACKUP_SUFFIX)):
            continue
        p = os.path.join(d, fn)
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({"path": p, "name": fn, "size": st.st_size,
                    "created": datetime.fromtimestamp(st.st_mtime)})
    return sorted(out, key=lambda b: b["created"], reverse=True)


def delete_backup(name: str) -> bool:
    """Verwijder één back-up op naam. Alleen bestanden uit de back-upmap met het
    verwachte voor- en achtervoegsel — zo kan een verkeerde naam nooit iets anders
    wissen."""
    if not (name.startswith(BACKUP_PREFIX) and name.endswith(BACKUP_SUFFIX)):
        return False
    if os.path.basename(name) != name:      # geen paden, geen '..'
        return False
    p = os.path.join(backup_dir(), name)
    if not os.path.isfile(p):
        return False
    os.remove(p)
    logger.info(f"Back-up verwijderd: {p}")
    return True


def prune_backups(keep: int = 10) -> int:
    """Behoud de 'keep' nieuwste back-ups, verwijder de rest. Geeft het aantal
    verwijderde bestanden terug. Zonder opruimen loopt de datamap vol — een
    portefeuille-database groeit vooral door de koershistoriek."""
    if keep < 1:
        keep = 1
    backups = list_backups()
    removed = 0
    for b in backups[keep:]:
        try:
            os.remove(b["path"])
            removed += 1
        except OSError as exc:
            logger.warning(f"Back-up opruimen faalde ({b['name']}): {exc}")
    if removed:
        logger.info(f"{removed} oude back-up(s) opgeruimd (behouden: {keep}).")
    return removed


def validate_database_file(path: str) -> dict:
    """Is dit een bruikbare portfolio-database? Geeft
    {'ok': bool, 'reason': str, 'tables': [...], 'counts': {...}} terug.

    Wordt gebruikt vóór een herstel: een willekeurig bestand terugzetten zou de
    app onherstelbaar stukmaken. We controleren de SQLite-handtekening, of het
    bestand leesbaar is, en of de kerntabellen aanwezig zijn.
    """
    need = {"assets", "transactions", "dividends", "settings"}
    try:
        with open(path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return {"ok": False, "reason": "Dit is geen SQLite-databasebestand.",
                        "tables": [], "counts": {}}
    except OSError as exc:
        return {"ok": False, "reason": f"Bestand niet leesbaar: {exc}",
                "tables": [], "counts": {}}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        tables = sorted(r["name"] for r in rows)
        missing = need - set(tables)
        counts = {}
        if not missing:
            for t in ("assets", "transactions", "dividends"):
                counts[t] = conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        conn.close()
    except sqlite3.Error as exc:
        return {"ok": False, "reason": f"Kon de database niet lezen: {exc}",
                "tables": [], "counts": {}}
    if missing:
        return {"ok": False,
                "reason": ("Dit lijkt geen portfolio-database: de tabel(len) "
                           + ", ".join(sorted(missing)) + " ontbreken."),
                "tables": tables, "counts": {}}
    return {"ok": True, "reason": "", "tables": tables, "counts": counts}


def restore_backup(source_path: str) -> dict:
    """Zet een back-up terug over de huidige database.

    Werkwijze, in deze volgorde, want elke stap beschermt de vorige:
      1. het bronbestand valideren (geen willekeurig bestand terugzetten),
      2. een veiligheidskopie van de HUIDIGE database maken — die staat gewoon bij
         de andere back-ups, dus een verkeerd herstel is zelf ook terug te draaien,
      3. de WAL samenvoegen en de nieuwe database op zijn plaats zetten,
      4. de losse -wal/-shm-bestanden opruimen: die horen bij de OUDE database en
         zouden na het vervangen niet meer kloppen.

    Belangrijk: draaiende processen (de app in je browser, de achtergrondplanner)
    houden nog verbindingen naar het oude bestand. Na een herstel hoort de add-on
    dan ook herstart te worden; de aanroeper moet dat aan de gebruiker zeggen.
    """
    info = validate_database_file(source_path)
    if not info["ok"]:
        raise ValueError(info["reason"])

    safety = create_backup("voor-herstel")

    # WAL netjes afsluiten zodat er geen wijzigingen in een los bestand blijven
    # hangen die straks over de teruggezette database heen zouden worden gespeeld.
    try:
        conn = get_connection()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    except sqlite3.Error as exc:
        logger.warning(f"wal_checkpoint vóór herstel faalde (niet blokkerend): {exc}")

    shutil.copyfile(source_path, DB_PATH)
    for ext in ("-wal", "-shm"):
        p = DB_PATH + ext
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError as exc:
                logger.warning(f"Opruimen van {p} faalde: {exc}")

    logger.info(f"Database hersteld vanaf {source_path}; veiligheidskopie: {safety['name']}")
    return {"restored_from": source_path, "safety_backup": safety, "counts": info["counts"]}


def database_size() -> int:
    """Grootte van de database in bytes (0 als ze nog niet bestaat)."""
    try:
        total = os.path.getsize(DB_PATH)
    except OSError:
        return 0
    for ext in ("-wal", "-shm"):
        try:
            total += os.path.getsize(DB_PATH + ext)
        except OSError:
            pass
    return total


# ── Prullenbak: verwijderde rijen bewaren zodat ze terug te halen zijn ────────
# Een bevestigingsvraag helpt tegen de verkeerde klik, maar niet tegen de verkeerde
# beslissing: pas nadat de rij weg is, zie je dat het de verkeerde was. Elke
# verwijdering legt daarom eerst een volledige kopie van de rij (alle kolommen, als
# JSON) in deze tabel. Terugzetten is dan een INSERT met dezelfde waarden, inclusief
# het oorspronkelijke id wanneer dat nog vrij is — zo blijven verwijzingen kloppen.

TRASH_KEEP_DAYS = 60


def _trash_row(conn, table: str, row: dict, group: str | None = None,
               label: str | None = None):
    """Leg één rij in de prullenbak. Verwacht een OPEN verbinding, zodat het
    bewaren en het verwijderen in dezelfde databasetransactie gebeuren: er kan geen
    kopie achterblijven van iets dat uiteindelijk niet verwijderd werd, en omgekeerd
    verdwijnt er nooit iets zonder kopie."""
    conn.execute(
        "INSERT INTO deleted_records (table_name, record_id, payload, deleted_at, "
        "group_key, label) VALUES (?,?,?,?,?,?)",
        (table, row.get("id"), json.dumps(row, default=str),
         datetime.now().strftime("%Y-%m-%d %H:%M:%S"), group, label))


def _row_dict(conn, table: str, rec_id) -> dict | None:
    r = conn.execute(f"SELECT * FROM {table} WHERE id=?", (rec_id,)).fetchone()
    return dict(r) if r else None


def list_trash(limit: int = 100) -> list[dict]:
    """Inhoud van de prullenbak, nieuwste eerst."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM deleted_records ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["data"] = json.loads(d["payload"])
        except (TypeError, ValueError):
            d["data"] = {}
        out.append(d)
    return out


def trash_count() -> int:
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) c FROM deleted_records").fetchone()["c"]
    conn.close()
    return int(n)


def restore_trash(trash_ids) -> dict:
    """Zet verwijderde rijen terug. Geeft {"restored", "skipped", "errors"} terug.

    Bestaat het oorspronkelijke id nog niet, dan komt de rij exact terug zoals ze
    was — inclusief id, zodat koppelingen (bv. een stockdividend en zijn
    aanwastransactie) weer kloppen. Is het id intussen door een andere rij ingenomen,
    dan wordt de rij toegevoegd met een nieuw id: liever terug met een ander nummer
    dan helemaal niet terug.
    """
    if isinstance(trash_ids, (int, str)):
        trash_ids = [trash_ids]
    conn = get_connection()
    restored = skipped = 0
    errors = []
    for tid in trash_ids:
        r = conn.execute("SELECT * FROM deleted_records WHERE id=?", (tid,)).fetchone()
        if not r:
            skipped += 1
            continue
        try:
            data = json.loads(r["payload"])
        except (TypeError, ValueError) as exc:
            errors.append(f"#{tid}: onleesbare inhoud ({exc})")
            continue
        table = r["table_name"]
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        # Kolommen die intussen uit het schema verdwenen zijn, laten we vallen.
        data = {k: v for k, v in data.items() if k in cols}
        if "id" in data and data["id"] is not None:
            taken = conn.execute(f"SELECT 1 FROM {table} WHERE id=?",
                                 (data["id"],)).fetchone()
            if taken:
                data.pop("id")
        keys = list(data.keys())
        try:
            conn.execute(f"INSERT INTO {table} ({','.join(keys)}) "
                         f"VALUES ({','.join('?' * len(keys))})",
                         [data[k] for k in keys])
            conn.execute("DELETE FROM deleted_records WHERE id=?", (tid,))
            restored += 1
        except sqlite3.Error as exc:
            errors.append(f"#{tid} ({table}): {exc}")
    conn.commit()
    conn.close()
    return {"restored": restored, "skipped": skipped, "errors": errors}


def purge_trash(trash_ids=None, older_than_days: int | None = None) -> int:
    """Leeg de prullenbak: bepaalde items, alles ouder dan N dagen, of alles."""
    conn = get_connection()
    if trash_ids:
        if isinstance(trash_ids, (int, str)):
            trash_ids = [trash_ids]
        q = f"DELETE FROM deleted_records WHERE id IN ({','.join('?' * len(trash_ids))})"
        cur = conn.execute(q, list(trash_ids))
    elif older_than_days is not None:
        cur = conn.execute("DELETE FROM deleted_records WHERE deleted_at < "
                           "datetime('now', ? || ' days')", (f"-{int(older_than_days)}",))
    else:
        cur = conn.execute("DELETE FROM deleted_records")
    n = cur.rowcount or 0
    conn.commit()
    conn.close()
    return n


def last_trash_group(group: str) -> list[dict]:
    """De items van één verwijderactie (zelfde group_key) — voor de knop
    'Ongedaan maken' meteen na het verwijderen."""
    conn = get_connection()
    rows = conn.execute("SELECT * FROM deleted_records WHERE group_key=? ORDER BY id",
                        (group,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── FCPE-fondsen: waarnemingen, parameters en officiële NAV ───────────────────
# Voor hefboomfondsen waarvan de waarde het GEMIDDELDE van zestig maandelijkse
# waarnemingen volgt (zie fcpe_pricing.py) is één koers niet genoeg: de app moet de
# reeds vastgelegde waarnemingen kennen. Die bewaren we hier als RUWE slotkoersen —
# niet als reeds afgetopte Relevés — zodat ze regel per regel te controleren zijn
# tegen een beursoverzicht. Het aftoppen op de referentieprijs gebeurt pas bij het
# rekenen, waar het thuishoort.

def set_fcpe_params(ticker: str, params: dict | None):
    """Bewaar (of wis, met None) de formuleparameters van een fonds."""
    conn = get_connection()
    conn.execute("UPDATE assets SET fcpe_params=? WHERE ticker=?",
                 (json.dumps(params) if params else None, ticker.upper()))
    conn.commit()
    conn.close()


def get_fcpe_params(ticker: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT fcpe_params FROM assets WHERE ticker=?",
                       (ticker.upper(),)).fetchone()
    conn.close()
    if not row or not row["fcpe_params"]:
        return None
    try:
        return json.loads(row["fcpe_params"])
    except (TypeError, ValueError):
        logger.warning(f"get_fcpe_params({ticker}): onleesbare parameters.")
        return None


def save_fcpe_reading(ticker: str, reading_date: str, close_price: float,
                      source: str = "manual", note: str | None = None):
    """Leg één maandelijkse waarneming vast (of werk ze bij)."""
    conn = get_connection()
    conn.execute(
        "INSERT INTO fcpe_readings (ticker, reading_date, close_price, source, note) "
        "VALUES (?,?,?,?,?) ON CONFLICT(ticker, reading_date) DO UPDATE SET "
        "close_price=excluded.close_price, source=excluded.source, note=excluded.note",
        (ticker.upper(), str(reading_date)[:10], float(close_price), source, note))
    conn.commit()
    conn.close()


def get_fcpe_readings(ticker: str, upto: str | None = None) -> list[dict]:
    """Waarnemingen in chronologische volgorde, eventueel tot en met een datum."""
    conn = get_connection()
    q = "SELECT * FROM fcpe_readings WHERE ticker=?"
    p = [ticker.upper()]
    if upto:
        q += " AND reading_date<=?"
        p.append(str(upto)[:10])
    q += " ORDER BY reading_date"
    rows = conn.execute(q, p).fetchall()
    conn.close()
    return [{"date": r["reading_date"], "close": r["close_price"],
             "source": r["source"], "note": r["note"]} for r in rows]


def delete_fcpe_reading(ticker: str, reading_date: str) -> bool:
    conn = get_connection()
    cur = conn.execute("DELETE FROM fcpe_readings WHERE ticker=? AND reading_date=?",
                       (ticker.upper(), str(reading_date)[:10]))
    n = cur.rowcount or 0
    conn.commit()
    conn.close()
    return n > 0


def save_official_nav(ticker: str, nav_date: str, nav: float,
                      currency: str = "EUR", source: str = "import"):
    """Bewaar een door de beheerder gepubliceerde NAV.

    Dit is de waarheid waartegen elke eigen berekening zich moet verantwoorden. Ze
    staat bewust apart van price_history: die bevat wat de app zelf ophaalt of
    berekent, deze tabel wat de beheerder heeft vastgesteld."""
    conn = get_connection()
    conn.execute(
        "INSERT INTO official_nav (ticker, nav_date, nav, currency, source) "
        "VALUES (?,?,?,?,?) ON CONFLICT(ticker, nav_date) DO UPDATE SET "
        "nav=excluded.nav, currency=excluded.currency, source=excluded.source",
        (ticker.upper(), str(nav_date)[:10], float(nav), currency, source))
    conn.commit()
    conn.close()


def get_official_nav(ticker: str) -> list[dict]:
    conn = get_connection()
    rows = conn.execute("SELECT * FROM official_nav WHERE ticker=? ORDER BY nav_date",
                        (ticker.upper(),)).fetchall()
    conn.close()
    return [{"date": r["nav_date"], "nav": r["nav"], "currency": r["currency"],
             "source": r["source"]} for r in rows]


def delete_official_nav(ticker: str, nav_date: str | None = None) -> int:
    """Wis de ingelezen NAV van een fonds: één datum, of alles.

    Nodig omdat een export van de beheerder vaak MEERDERE fondsen bevat. Werden er
    per ongeluk regels van een ander fonds ingelezen, dan moet je die weer kwijt
    kunnen zonder de hele database terug te zetten.
    """
    conn = get_connection()
    if nav_date:
        cur = conn.execute("DELETE FROM official_nav WHERE ticker=? AND nav_date=?",
                           (ticker.upper(), str(nav_date)[:10]))
    else:
        cur = conn.execute("DELETE FROM official_nav WHERE ticker=?", (ticker.upper(),))
    n = cur.rowcount or 0
    conn.commit()
    conn.close()
    return n


def latest_official_nav(ticker: str) -> dict | None:
    rows = get_official_nav(ticker)
    return rows[-1] if rows else None
