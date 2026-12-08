-- Per-group switch for paper auto-open. 0 = signals from this group are still parsed and stored,
-- but the paper worker does not open simulated trades for them.
ALTER TABLE monitored_groups ADD COLUMN paper_auto INTEGER NOT NULL DEFAULT 1;
