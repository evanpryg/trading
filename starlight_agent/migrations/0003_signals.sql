-- Signals module: indexes for history/analytics queries (no schema changes to 0001 tables).
CREATE INDEX IF NOT EXISTS signals_received ON trading_signals(received_at);
CREATE INDEX IF NOT EXISTS signals_source_time ON trading_signals(source_chat_id, received_at);
CREATE INDEX IF NOT EXISTS signals_duplicate_of ON trading_signals(duplicate_of);
