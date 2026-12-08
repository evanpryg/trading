"""Thin wrapper over the Anthropic SDK for structured extraction.

Rules enforced here (single choke point for everything that leaves the machine to the AI):
* Only the text passed in is sent - callers must never pass credentials/session data.
* Daily call quota (STARLIGHT_AI_MAX_CALLS_PER_DAY) across all processes.
* Output is a validated Pydantic model or None (refusal, quota, error, AI disabled). Callers MUST
  have a deterministic fallback and MUST re-validate business rules on the result.
"""
from __future__ import annotations

import logging
from typing import TypeVar

from pydantic import BaseModel

from ..config import Settings, get_settings
from ..core.activity import activity
from ..core.logging_setup import redact
from ..core.ratelimit import daily_quota

log = logging.getLogger("ai")
M = TypeVar("M", bound=BaseModel)

_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AIClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self._client = None

    @property
    def available(self) -> bool:
        return self.settings.ai_enabled

    def _get_client(self):
        if self._client is None:
            import anthropic  # imported lazily: workers without AI never load the SDK

            kwargs = {"timeout": 60.0, "max_retries": 2}
            if self.settings.anthropic_api_key:
                kwargs["api_key"] = self.settings.anthropic_api_key
            self._client = anthropic.AsyncAnthropic(**kwargs)
        return self._client

    async def parse(self, *, system: str, user_text: str, output_model: type[M], purpose: str,
                    effort: str = "low", max_tokens: int = 4000) -> M | None:
        if not self.available:
            return None
        if not daily_quota("ai_calls", self.settings.ai_max_calls_per_day):
            activity("ai", "quota", f"Kuota AI harian habis ({purpose})", level="warning")
            return None
        import anthropic

        try:
            resp = await self._get_client().beta.messages.parse(
                model=self.settings.ai_model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user_text}],
                output_format=output_model,
                output_config={"effort": effort},
                # Server-side fallback: if the primary model declines, the API reroutes the same
                # request by refusal category (no model list to maintain).
                betas=[_FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.AuthenticationError:
            log.error("AI authentication failed - check ANTHROPIC_API_KEY / `ant auth login`")
            return None
        except anthropic.RateLimitError:
            log.warning("AI rate limited after retries (%s)", purpose)
            return None
        except anthropic.BadRequestError as e:
            log.error("AI bad request (%s): %s", purpose, redact(str(e.message)))
            return None
        except anthropic.APIStatusError as e:
            log.error("AI API error %s (%s)", e.status_code, purpose)
            return None
        except anthropic.APIConnectionError:
            log.warning("AI unreachable (%s)", purpose)
            return None
        if resp.stop_reason == "refusal":
            log.info("AI declined (%s)", purpose)
            return None
        return resp.parsed_output
