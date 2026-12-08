-- Phase 5: market intelligence + paper trading (simulation only).
-- paper_trades gets the full engine state so the simulation can resume exactly after a restart.

ALTER TABLE paper_trades ADD COLUMN state_json TEXT;
ALTER TABLE paper_trades ADD COLUMN last_eval_ms INTEGER;
ALTER TABLE paper_trades ADD COLUMN initial_stop_loss REAL;
ALTER TABLE paper_trades ADD COLUMN note TEXT;

CREATE INDEX paper_trades_signal ON paper_trades(signal_id, mode);
CREATE INDEX paper_trades_mode_status ON paper_trades(mode, status);
CREATE INDEX market_klines_interval_time ON market_klines(interval, open_time_ms);

CREATE TABLE paper_backtest_runs (
    id            TEXT PRIMARY KEY,          -- 'bt-YYYYmmddHHMMSS-xxxx'
    created_at    TEXT NOT NULL,
    finished_at   TEXT,
    days          INTEGER,
    group_chat_id INTEGER,
    data_source   TEXT,                      -- 'db' | 'bybit' | 'memory'
    status        TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running','done','failed')),
    params_json   TEXT NOT NULL DEFAULT '{}',
    summary_json  TEXT,
    error         TEXT
);
