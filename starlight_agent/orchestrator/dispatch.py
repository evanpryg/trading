"""Turning a validated (command, params) into work, with permission + confirmation gates.

Used by the Telegram bot (after intent parsing), the dashboard and follow-ups. This is the single
place that decides whether something runs, needs confirmation, or is denied.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from ..core import tasks as taskq
from ..core.activity import activity, audit
from ..core.permissions import User, has_permission
from .registry import get_registry


@dataclass
class DispatchOutcome:
    status: str                  # 'queued' | 'awaiting_confirmation' | 'denied' | 'invalid' | 'unknown'
    message: str
    task_id: int | None = None
    token: str | None = None

    @property
    def buttons(self) -> list[list[dict]] | None:
        if self.status != "awaiting_confirmation" or not self.token:
            return None
        return [[{"text": "✅ Ya, jalankan", "data": f"confirm:{self.token}"},
                 {"text": "✖ Batal", "data": f"reject:{self.token}"}]]


def enqueue_command(user: User, command: str, params: dict[str, Any] | None = None, *,
                    reply_chat_id: int | None = None) -> DispatchOutcome:
    reg = get_registry()
    cmd = reg.get(command)
    if cmd is None:
        return DispatchOutcome("unknown", f"Perintah '{command}' tidak dikenal.")
    if not has_permission(user, cmd.permission):
        audit(user.actor, cmd.permission, "denied", target=command)
        return DispatchOutcome("denied", "Anda tidak punya izin untuk perintah ini.")
    try:
        p = cmd.params_model.model_validate(params or {})
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:3])
        return DispatchOutcome("invalid", f"Parameter tidak valid: {errs}")
    payload = p.model_dump(mode="json")
    task_id = taskq.enqueue(command, cmd.module, payload, requested_by=user.id or None,
                            reply_chat_id=reply_chat_id, needs_confirmation=cmd.destructive)
    audit(user.actor, cmd.permission, "requested", target=command, details={"task_id": task_id})
    if cmd.destructive:
        summary = cmd.confirm_text(p) if cmd.confirm_text else cmd.summary
        token = taskq.create_confirmation(task_id, user.id or None, command, summary)
        activity("core", "confirmation", f"Menunggu konfirmasi task #{task_id}: {summary}", actor=user.actor)
        return DispatchOutcome(
            "awaiting_confirmation",
            f"⚠️ Tindakan ini tidak bisa dibatalkan:\n{summary}\n\n"
            f"Balas *YA {token}* untuk menjalankan, atau *BATAL {token}*. Berlaku {taskq.CONFIRM_TTL_MIN} menit.",
            task_id, token,
        )
    return DispatchOutcome("queued", "", task_id)
