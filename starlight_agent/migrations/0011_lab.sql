-- Strategy Lab: daily bars read from purbayasadewa.id chart pages, strategy signals and run snapshots.
-- SIMULATION ONLY - nothing here places an order anywhere.
CREATE TABLE lab_assets (
    symbol       TEXT PRIMARY KEY,            -- 'crypto:BTC', 'stock:BBCA', 'commodity:emas'
    kind         TEXT NOT NULL,               -- crypto | stock | index | commodity
    code         TEXT NOT NULL,
    name         TEXT,
    path         TEXT NOT NULL,               -- path under https://purbayasadewa.id/idx/
    bars         INTEGER NOT NULL DEFAULT 0,
    last_bar_ms  INTEGER,
    fetched_at   TEXT,
    error        TEXT
);

CREATE TABLE lab_bars (
    symbol  TEXT NOT NULL,
    ts_ms   INTEGER NOT NULL,                 -- bar open time (UTC ms); the site stamps daily bars at 17:00 UTC = 00:00 WIB
    open    REAL NOT NULL,
    high    REAL NOT NULL,
    low     REAL NOT NULL,
    close   REAL NOT NULL,
    volume  REAL,
    PRIMARY KEY (symbol, ts_ms)
) WITHOUT ROWID;

-- Backtest results and forward-test snapshots (summary_json).
CREATE TABLE lab_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,              -- backtest | forward
    created_at    TEXT NOT NULL,
    summary_json  TEXT NOT NULL
);

-- One row per (closed bar, strategy, asset, action); UNIQUE makes the daily digest idempotent.
CREATE TABLE lab_signals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bar_ms      INTEGER NOT NULL,
    strategy    TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    action      TEXT NOT NULL,                -- enter | exit
    price       REAL,                         -- last close when the signal was produced
    stop        REAL,
    created_at  TEXT NOT NULL,
    notified    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (bar_ms, strategy, symbol, action)
);
CREATE INDEX idx_lab_signals_bar ON lab_signals(bar_ms);
