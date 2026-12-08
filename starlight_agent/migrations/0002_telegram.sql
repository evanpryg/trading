-- 0002 telegram module: outbox delivery bookkeeping + chat management extras.
-- (no trailing comments after ';' - the migration splitter is line based)

-- Outbox: delivered_to = JSON array of chat ids already sent (owner broadcast progress, no duplicate
-- sends on retry); next_attempt_at = UTC ISO retry time (NULL = now).
ALTER TABLE notifications ADD COLUMN delivered_to TEXT;
ALTER TABLE notifications ADD COLUMN next_attempt_at TEXT;

-- Chat management: last_message_out = last message was sent by us; spam_ignored = owner said "not spam".
ALTER TABLE telegram_chats ADD COLUMN last_message_out INTEGER NOT NULL DEFAULT 0;
ALTER TABLE telegram_chats ADD COLUMN spam_ignored INTEGER NOT NULL DEFAULT 0;
ALTER TABLE telegram_chats ADD COLUMN deleted_at TEXT;
ALTER TABLE telegram_chats ADD COLUMN first_seen_at TEXT;
ALTER TABLE telegram_chats ADD COLUMN last_synced_at TEXT;

CREATE INDEX IF NOT EXISTS tg_chats_category ON telegram_chats(category, is_deleted);
CREATE INDEX IF NOT EXISTS tg_msg_chat_date ON telegram_messages(chat_id, date);
CREATE INDEX IF NOT EXISTS tg_msg_msgid ON telegram_messages(message_id);
