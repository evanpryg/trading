-- Result of telegram.personal_scan for private (user) chats:
--   'deleted_account' : the other account is deleted ("Deleted Account")
--   'no_interaction'  : no real message at all, only service messages (e.g. "X joined Telegram")
--   'interaction'     : at least one real message exists (never a cleanup candidate)
ALTER TABLE telegram_chats ADD COLUMN personal_status TEXT;
ALTER TABLE telegram_chats ADD COLUMN personal_checked_at TEXT;
