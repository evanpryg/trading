"""Command registry - the deterministic layer between natural language and actions.

The AI (or the keyword fallback) only ever produces {command, params}. Everything after that is
deterministic: the command must exist, params must validate against its Pydantic model, the user
must hold its permission, and destructive commands require a typed confirmation code.

Each module registers its commands in ``starlight_agent/modules/<module>/commands.py`` via
``register(registry)``. The command's ``module`` is the worker process that executes it.
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from pydantic import BaseModel

from ..config import Settings, get_settings
from ..core.permissions import User

log = logging.getLogger("registry")


class NoParams(BaseModel):
    pass


@dataclass
class CommandResult:
    text: str                                   # Indonesian, Telegram-ready (plain text / light markdown)
    data: Any = None                            # JSON-serialisable payload stored in tasks.result_json
    buttons: list[list[dict[str, Any]]] | None = None
    follow_up: dict[str, Any] | None = None     # optional {"command":..., "params":...} to enqueue next


@dataclass
class CommandContext:
    user: User
    settings: Settings
    task_id: int | None = None
    reply_chat_id: int | None = None
    resources: dict[str, Any] = field(default_factory=dict)   # worker-provided (e.g. telethon client)


Handler = Callable[[CommandContext, BaseModel], "CommandResult | Awaitable[CommandResult]"]


@dataclass
class Command:
    name: str                       # 'telegram.spam_scan'
    module: str                     # worker that runs it: 'core','telegram_user','signals','market','paper','monitor'
    permission: str                 # 'telegram.read'
    summary: str                    # one-line Indonesian description (shown to AI + /help)
    handler: Handler
    params_model: type[BaseModel] = NoParams
    destructive: bool = False
    confirm_text: Callable[[BaseModel], str] | None = None   # human summary for the confirmation prompt
    examples: list[str] = field(default_factory=list)          # natural-language examples
    keywords: list[str] = field(default_factory=list)          # for the deterministic fallback parser
    hidden: bool = False                                       # internal (follow-ups), not offered to AI

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "summary": self.summary,
            "destructive": self.destructive,
            "params_schema": self.params_model.model_json_schema(),
            "examples": self.examples,
        }


class CommandRegistry:
    def __init__(self) -> None:
        self._commands: dict[str, Command] = {}

    def add(self, cmd: Command) -> Command:
        if cmd.name in self._commands:
            raise ValueError(f"duplicate command {cmd.name}")
        self._commands[cmd.name] = cmd
        return cmd

    def command(self, name: str, *, module: str, permission: str, summary: str,
                params: type[BaseModel] = NoParams, destructive: bool = False,
                confirm_text: Callable[[BaseModel], str] | None = None,
                examples: list[str] | None = None, keywords: list[str] | None = None,
                hidden: bool = False):
        """Decorator form: @reg.command('x.y', module=..., permission=..., summary=...)"""
        def deco(fn: Handler) -> Handler:
            self.add(Command(name=name, module=module, permission=permission, summary=summary, handler=fn,
                             params_model=params, destructive=destructive, confirm_text=confirm_text,
                             examples=examples or [], keywords=keywords or [], hidden=hidden))
            return fn
        return deco

    def get(self, name: str) -> Command | None:
        return self._commands.get(name)

    def all(self, include_hidden: bool = False) -> list[Command]:
        return [c for c in self._commands.values() if include_hidden or not c.hidden]

    def for_module(self, module: str) -> list[Command]:
        return [c for c in self._commands.values() if c.module == module]

    def catalog(self) -> list[dict[str, Any]]:
        return [c.describe() for c in self.all()]


async def run_handler(cmd: Command, ctx: CommandContext, params: BaseModel) -> CommandResult:
    out = cmd.handler(ctx, params)
    if inspect.isawaitable(out):
        out = await out
    if not isinstance(out, CommandResult):
        out = CommandResult(text=str(out))
    return out


_REGISTRY: CommandRegistry | None = None

COMMAND_MODULES = [
    "starlight_agent.modules.system.commands",
    "starlight_agent.modules.telegram.commands",
    "starlight_agent.modules.signals.commands",
    "starlight_agent.modules.market.commands",
    "starlight_agent.modules.paper.commands",
    "starlight_agent.modules.monitor.commands",
    "starlight_agent.modules.lab.commands",
]


def build_registry(modules: list[str] | None = None) -> CommandRegistry:
    import importlib

    reg = CommandRegistry()
    for modname in modules or COMMAND_MODULES:
        try:
            mod = importlib.import_module(modname)
            mod.register(reg)
        except ModuleNotFoundError as e:
            if e.name == modname:
                log.warning("command module %s not present", modname)
                continue
            log.exception("command module %s failed to import - its commands are unavailable", modname)
        except Exception:
            log.exception("command module %s failed to register - its commands are unavailable", modname)
    return reg


def get_registry() -> CommandRegistry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = build_registry()
    return _REGISTRY


def settings() -> Settings:
    return get_settings()
