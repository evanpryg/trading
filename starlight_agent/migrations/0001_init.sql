-- STARLIGHT AI Agent - initial schema (SQLite, WAL mode)
-- All timestamps are UTC ISO-8601 strings ('YYYY-MM-DDTHH:MM:SS.ffffff+00:00') unless named *_ms.

CREATE TABLE users (
    id                INTEGER PRIMARY KEY,
    telegram_user_id  INTEGER UNIQUE,
    username          TEXT,
    display_name      TEXT,
    role              TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('owner','admin','viewer')),
    is_active         INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL
);

CREATE TABLE role_permissions (
    role        TEXT NOT NULL CHECK (role IN ('owner','admin','viewer')),
    permission  TEXT NOT NULL,           -- e.g. 'telegram.read', 'telegram.delete', '*'
    PRIMARY KEY (role, permission)
);

CREATE TABLE modules (
    name         TEXT PRIMARY KEY,       -- 'core','telegram_bot','telegram_user','signals','market','paper','monitor','dashboard','whatsapp'
    enabled      INTEGER NOT NULL DEFAULT 1,
    description  TEXT NOT NULL DEFAULT '',
    config_json  TEXT NOT NULL DEFAULT '{}',
    updated_at   TEXT NOT NULL,
    updated_by   TEXT
);

CREATE TABLE workers (
    name          TEXT PRIMARY KEY,
    pid           INTEGER,
    status        TEXT NOT NULL DEFAULT 'stopped'
                  CHECK (status IN ('starting','running','stopping','stopped','crashed','crashloop','disabled')),
    started_at    TEXT,
    heartbeat_at  TEXT,
    restarts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    info_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE tasks (
    id             INTEGER PRIMARY KEY,
    kind           TEXT NOT NULL,         -- command name, e.g. 'telegram.delete_chats'
    module         TEXT NOT NULL,         -- worker that must execute it
    payload_json   TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('awaiting_confirmation','queued','running','done','failed','cancelled')),
    priority       INTEGER NOT NULL DEFAULT 0,
    attempts       INTEGER NOT NULL DEFAULT 0,
    max_attempts   INTEGER NOT NULL DEFAULT 3,
    run_after      TEXT,
    locked_by      TEXT,
    locked_at      TEXT,
    result_json    TEXT,
    error          TEXT,
    requested_by   INTEGER REFERENCES users(id),
    reply_chat_id  INTEGER,               -- where to report the result (Telegram chat), NULL = owners
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX tasks_claim ON tasks(module, status, priority DESC, id);

CREATE TABLE confirmations (
    id           INTEGER PRIMARY KEY,
    token        TEXT NOT NULL UNIQUE,
    task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id      INTEGER REFERENCES users(id),
    action       TEXT NOT NULL,
    summary      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed','rejected','expired')),
    expires_at   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    decided_at   TEXT
);

CREATE TABLE notifications (
    id          INTEGER PRIMARY KEY,
    channel     TEXT NOT NULL DEFAULT 'telegram',
    chat_id     INTEGER,                  -- NULL = all owners
    text        TEXT NOT NULL,
    buttons_json TEXT,                    -- optional [[{"text":..,"data":..}]]
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);
CREATE INDEX notifications_pending ON notifications(status, id);

CREATE TABLE activity_logs (
    id         INTEGER PRIMARY KEY,
    ts         TEXT NOT NULL,
    level      TEXT NOT NULL DEFAULT 'info' CHECK (level IN ('debug','info','warning','error')),
    module     TEXT NOT NULL,
    action     TEXT NOT NULL,
    message    TEXT NOT NULL,
    actor      TEXT,
    data_json  TEXT
);
CREATE INDEX activity_ts ON activity_logs(ts);

CREATE TABLE audit_logs (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,            -- 'tg:<id>', 'dashboard', 'system'
    action      TEXT NOT NULL,
    target      TEXT,
    outcome     TEXT NOT NULL CHECK (outcome IN ('allowed','denied','success','failure','requested')),
    details_json TEXT
);
CREATE INDEX audit_ts ON audit_logs(ts);

CREATE TABLE telegram_chats (
    chat_id              INTEGER PRIMARY KEY,
    type                 TEXT NOT NULL CHECK (type IN ('user','bot','group','supergroup','channel')),
    title                TEXT,
    username             TEXT,
    is_contact           INTEGER NOT NULL DEFAULT 0,
    unread_count         INTEGER NOT NULL DEFAULT 0,
    message_count_hint   INTEGER,
    last_message_at      TEXT,
    last_message_preview TEXT,
    category             TEXT,            -- 'personal','group','channel','bot','spam_candidate','inactive', ...
    spam_score           REAL NOT NULL DEFAULT 0,
    spam_reasons         TEXT,            -- JSON array of strings
    is_monitored         INTEGER NOT NULL DEFAULT 0,
    is_deleted           INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL
);

CREATE TABLE telegram_messages (
    id           INTEGER PRIMARY KEY,
    chat_id      INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    sender_id    INTEGER,
    sender_name  TEXT,
    date         TEXT NOT NULL,
    text         TEXT,
    edit_date    TEXT,
    is_deleted   INTEGER NOT NULL DEFAULT 0,
    deleted_at   TEXT,
    signal_checked INTEGER NOT NULL DEFAULT 0,   -- 0 = signals worker has not looked at it yet
    has_signal   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX tg_msg_date ON telegram_messages(date);
CREATE INDEX tg_msg_unchecked ON telegram_messages(signal_checked, id);

CREATE TABLE monitored_groups (
    chat_id        INTEGER PRIMARY KEY,
    title          TEXT,
    enabled        INTEGER NOT NULL DEFAULT 1,
    parse_signals  INTEGER NOT NULL DEFAULT 1,
    added_by       TEXT,
    added_at       TEXT NOT NULL,
    notes          TEXT
);

CREATE TABLE trading_signals (
    id                 INTEGER PRIMARY KEY,
    source_chat_id     INTEGER NOT NULL,
    source_title       TEXT,
    message_id         INTEGER NOT NULL,
    sender_id          INTEGER,
    sender_name        TEXT,
    received_at        TEXT NOT NULL,     -- message timestamp
    pair               TEXT NOT NULL,     -- normalised e.g. 'BTCUSDT'
    direction          TEXT NOT NULL CHECK (direction IN ('long','short')),
    entry_low          REAL,
    entry_high         REAL,
    stop_loss          REAL,
    take_profits_json  TEXT NOT NULL DEFAULT '[]',
    leverage           REAL,
    confidence         REAL NOT NULL DEFAULT 0,   -- 0..1, parser+validator confidence (NOT trade quality)
    status             TEXT NOT NULL DEFAULT 'new'
                       CHECK (status IN ('new','valid','invalid','duplicate','conflicting','expired','active','closed')),
    validation_errors  TEXT,              -- JSON array
    parser             TEXT NOT NULL CHECK (parser IN ('regex','ai','manual')),
    raw_text           TEXT NOT NULL,
    fingerprint        TEXT NOT NULL,
    duplicate_of       INTEGER REFERENCES trading_signals(id),
    conflicts_with     TEXT,              -- JSON array of signal ids
    expires_at         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE (source_chat_id, message_id)
);
CREATE INDEX signals_pair_time ON trading_signals(pair, received_at);
CREATE INDEX signals_status ON trading_signals(status);
CREATE INDEX signals_fp ON trading_signals(fingerprint);

CREATE TABLE market_snapshots (
    id                    INTEGER PRIMARY KEY,
    source                TEXT NOT NULL,       -- 'bybit'
    category              TEXT NOT NULL,       -- 'linear','spot'
    symbol                TEXT NOT NULL,
    ts                    TEXT NOT NULL,
    last_price            REAL,
    mark_price            REAL,
    index_price           REAL,
    price_change_24h_pct  REAL,
    high_24h              REAL,
    low_24h               REAL,
    volume_24h            REAL,
    turnover_24h          REAL,
    open_interest         REAL,
    funding_rate          REAL,
    next_funding_at       TEXT,
    trend                 TEXT                 -- 'up','down','sideways' (derived)
);
CREATE INDEX snapshots_symbol_ts ON market_snapshots(symbol, ts);

CREATE TABLE market_klines (
    source      TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    interval    TEXT NOT NULL,                 -- bybit intervals: '1','5','15','60','240','D'
    open_time_ms INTEGER NOT NULL,
    open        REAL NOT NULL,
    high        REAL NOT NULL,
    low         REAL NOT NULL,
    close       REAL NOT NULL,
    volume      REAL,
    turnover    REAL,
    PRIMARY KEY (source, symbol, interval, open_time_ms)
);

CREATE TABLE paper_trades (
    id                 INTEGER PRIMARY KEY,
    signal_id          INTEGER REFERENCES trading_signals(id),
    source_chat_id     INTEGER,
    symbol             TEXT NOT NULL,
    direction          TEXT NOT NULL CHECK (direction IN ('long','short')),
    status             TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','open','closed','cancelled','expired')),
    entry_low          REAL,
    entry_high         REAL,
    fill_price         REAL,
    qty                REAL,
    notional           REAL,
    leverage           REAL NOT NULL DEFAULT 1,
    stop_loss          REAL,
    take_profits_json  TEXT NOT NULL DEFAULT '[]',
    tp_hit             INTEGER NOT NULL DEFAULT 0,  -- how many TPs already hit (partial closes)
    remaining_qty      REAL,
    risk_pct           REAL,
    fee_bps            REAL NOT NULL,
    slippage_bps       REAL NOT NULL,
    unrealized_pnl     REAL NOT NULL DEFAULT 0,
    realized_pnl       REAL NOT NULL DEFAULT 0,
    last_price         REAL,
    mode               TEXT NOT NULL DEFAULT 'live_sim' CHECK (mode IN ('live_sim','backtest')),
    backtest_run       TEXT,
    created_at         TEXT NOT NULL,
    opened_at          TEXT,
    closed_at          TEXT,
    expires_at         TEXT,
    updated_at         TEXT NOT NULL
);
CREATE INDEX paper_status ON paper_trades(status);

CREATE TABLE paper_trade_results (
    id              INTEGER PRIMARY KEY,
    paper_trade_id  INTEGER NOT NULL UNIQUE REFERENCES paper_trades(id) ON DELETE CASCADE,
    exit_price      REAL,
    exit_reason     TEXT NOT NULL CHECK (exit_reason IN ('tp','sl','sl_after_tp','expired','manual','not_filled')),
    gross_pnl       REAL NOT NULL,
    fees            REAL NOT NULL,
    net_pnl         REAL NOT NULL,
    r_multiple      REAL,
    duration_sec    INTEGER,
    closed_at       TEXT NOT NULL
);

CREATE TABLE system_settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT
);

-- seed: roles
INSERT INTO role_permissions(role, permission) VALUES
  ('owner','*'),
  ('admin','system.read'),('admin','telegram.read'),('admin','telegram.manage'),('admin','signals.read'),
  ('admin','market.read'),('admin','paper.read'),('admin','paper.manage'),('admin','robot.read'),
  ('viewer','system.read'),('viewer','signals.read'),('viewer','market.read'),('viewer','paper.read');
