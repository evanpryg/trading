-- Admins may re-parse signals (signals.manage) and manage system settings read-only views.
INSERT OR IGNORE INTO role_permissions(role, permission) VALUES ('admin','signals.manage');
