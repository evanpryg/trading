-- Perpetual-swap funding rates (Gate.io USDT futures, public endpoint) used to charge/credit simulated short and
-- long/short positions. rate > 0 means longs pay shorts for that 8h interval.
CREATE TABLE lab_funding (
    code   TEXT NOT NULL,                -- 'BTC'
    ts_ms  INTEGER NOT NULL,             -- funding timestamp (UTC ms)
    rate   REAL NOT NULL,
    PRIMARY KEY (code, ts_ms)
) WITHOUT ROWID;
