"""Signal intelligence: parse, validate, de-duplicate and analyse trading signals posted in monitored
Telegram groups. Signals are unverified claims, never advice; they only feed local paper simulation.

Entry points: parser.parse_signal / validator.validate (pure), engine.process_message /
engine.expire_signals, analytics.*, worker.SignalsWorker, commands.register.
"""
