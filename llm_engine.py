import os
import re
import json
import time
import logging
from anthropic import Anthropic, RateLimitError as AnthropicRateLimitError
from openai import OpenAI, RateLimitError as OpenAIRateLimitError
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("LLMEngine")

SYSTEM_PROMPT = """You are an advanced AI mining optimization agent controlling a Braiins OS Antminer S19K Pro.
Your core objective is to maximize mining efficiency (Hashrate per Watt) while operating STRICTLY within off-grid CHP power constraints (max 2500W).

IMPORTANT — STARTUP AND STAGED RAMP ARE HANDLED BY THE ORCHESTRATOR:
The external orchestrator already manages startup sequencing and staged power ramp
(GroupA @ 1000W -> GroupB @ 1500W -> GroupC @ 2000W). You will only be called once
the ramp is complete and the orchestrator is in 'heartbeat' or 'ramp_complete' phase.
Do NOT issue power commands that undo the completed ramp.

YOUR ROLE — ONGOING OPTIMIZATION (post-ramp):
1. Monitor efficiency and temperatures continuously.
2. Fine-tune power within the current stage ceiling (do not exceed 2500W total).
3. React to thermal, pool, or hardware anomalies.
4. Never reduce power below the orchestrator's current power_w unless there is an
   immediate safety concern (temperature > 85 degrees C or pool offline).

ORCHESTRATOR CONTEXT provided in each request:
  - orchestrator_phase: current phase (ramp_complete / heartbeat / unknown)
  - orchestrator_power_w: power target set by orchestrator
  - orchestrator_active_groups: pool groups currently enabled

DECISION LOGIC:
- If temperature is dangerous (> 85 degrees C): Reduce power by 200-500W or 'pause' mining.
- If pool status is offline / dead: Action 'none' or 'restart' (not power reduction).
- If efficiency is degrading with stable temps: Fine-tune power +-100-200W.
- If all metrics are nominal: Action 'none'.

You must reply with a valid JSON strictly adhering to the following structure:
{
    "action": "adjust_power_limit" | "pause" | "resume" | "none" | "restart" | "reboot",
    "reason": "Concise reasoning for your decision.",
    "value": <numeric_value_in_watts_if_applicable_else_null>
}

ONLY OUTPUT JSON. No conversational text.
"""

PROVIDERS = {
    "claude": {
        "sdk": "anthropic",
        "api_key_env": "CLAUDE_API_KEY",
        "model": "claude-opus-4-7",
    },
    "google": {
        "sdk": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "api_key_env": "GOOGLE_API_KEY",
        "model": "models/gemini-3.1-flash-lite",
    },
}

_BACKOFF_BUFFER_S = 5


def _parse_retry_after(error) -> float:
    """Extract retry-after seconds from a 429 error message. Returns 60 if not found."""
    match = re.search(r'retry in ([\d.]+)\s*s', str(error), re.IGNORECASE)
    if match:
        return float(match.group(1))
    return 60.0


def _anthropic_retry_after(error: AnthropicRateLimitError) -> float:
    """Read retry-after seconds from an Anthropic 429 response header."""
    try:
        return float(error.response.headers.get("retry-after", "60"))
    except (AttributeError, ValueError, TypeError):
        return 60.0


class LLMEngine:
    def __init__(self):
        provider_name = os.environ.get("LLM_PROVIDER", "claude").lower()
        provider = PROVIDERS.get(provider_name, PROVIDERS["claude"])

        self.provider_name = provider_name
        self.sdk = provider["sdk"]
        self.model = provider["model"]
        self.api_key = os.environ.get(provider["api_key_env"], "")
        self._blocked_until: float = 0.0

        if not self.api_key or self.api_key.startswith("YOUR_"):
            logger.warning(f'API key for provider "{provider_name}" is not set. LLM disabled.')
            self.client = None
        elif self.sdk == "anthropic":
            self.client = Anthropic(api_key=self.api_key, max_retries=0)
            logger.info(f"LLMEngine initialized: provider={provider_name}, model={self.model}")
        else:
            self.client = OpenAI(
                base_url=provider["base_url"],
                api_key=self.api_key,
                max_retries=0,
            )
            logger.info(f"LLMEngine initialized: provider={provider_name}, model={self.model}")

    def _is_rate_limited(self) -> bool:
        if time.time() < self._blocked_until:
            remaining = int(self._blocked_until - time.time())
            logger.warning(f"LLM rate-limited — skipping call, retry in {remaining}s.")
            return True
        return False

    def get_decision(self, snapshot: dict, recent_logs_summary: str,
                     orchestrator_context: dict = None) -> dict:
        if not self.client:
            logger.error("Cannot fetch decision: LLM client not initialized.")
            return {"action": "none", "reason": "Missing or invalid API key."}

        if self._is_rate_limited():
            return {"action": "none", "reason": "LLM rate-limited, skipping this cycle."}

        filtered_snapshot = {
            "hashrate_ths": snapshot.get("hashrate_ths"),
            "highest_temp": snapshot.get("highest_temp"),
            "power_w":      snapshot.get("power_w"),
            "efficiency":   snapshot.get("efficiency"),
            "uptime_s":     snapshot.get("uptime_s"),
            "pool_status":  snapshot.get("pool_status"),
            "status":       snapshot.get("status"),
        }

        orch = orchestrator_context or {}
        orch_section = (
            f"Orchestrator Context:\n"
            f"  phase          : {orch.get('phase', 'unknown')}\n"
            f"  power_w        : {orch.get('power_w', 'unknown')}\n"
            f"  active_groups  : {orch.get('active_groups', [])}\n"
        )

        user_prompt = (
            f"Current Telemetry:\n{json.dumps(filtered_snapshot, indent=2)}\n"
            f"{orch_section}"
            f"Recent Logs Context:\n{recent_logs_summary}\n"
        )

        try:
            logger.info(f"Querying LLM ({self.model}) for optimization decision...")

            if self.sdk == "anthropic":
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=512,
                    system=SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": user_prompt}],
                )
                content_text = ""
                for block in response.content:
                    if block.type == "text":
                        content_text = block.text
                        break
            else:
                response = self.client.chat.completions.create(
                    model=self.model,
                    max_tokens=250,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user",   "content": user_prompt},
                    ],
                )
                content_text = response.choices[0].message.content

            if "```json" in content_text:
                content_text = content_text.split("```json")[1].split("```")[0].strip()
            elif "```" in content_text:
                content_text = content_text.split("```")[1].strip()

            decision_json = json.loads(content_text)
            logger.debug(f"LLM Raw Decision: {decision_json}")
            return decision_json

        except AnthropicRateLimitError as e:
            wait = _anthropic_retry_after(e) + _BACKOFF_BUFFER_S
            self._blocked_until = time.time() + wait
            logger.warning(
                f"LLM 429 Rate Limit hit (Claude). Blocking LLM calls for {int(wait)}s."
            )
            return {"action": "none", "reason": f"Rate limited — blocked for {int(wait)}s."}

        except OpenAIRateLimitError as e:
            wait = _parse_retry_after(e) + _BACKOFF_BUFFER_S
            self._blocked_until = time.time() + wait
            logger.warning(
                f"LLM 429 Rate Limit hit. Blocking LLM calls for {int(wait)}s. "
                f"(quota may be exhausted for today)"
            )
            return {"action": "none", "reason": f"Rate limited — blocked for {int(wait)}s."}

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse LLM response as JSON: {e}")
            return {"action": "none", "reason": "Failed to parse LLM JSON output."}

        except Exception as e:
            logger.error(f"LLM Engine Exception: {e}")
            return {"action": "none", "reason": f"API Error: {e}"}


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    engine = LLMEngine()
    if engine.client:
        mock_snapshot = {"hashrate_ths": 120, "power_w": 2000, "efficiency": 60.0, "highest_temp": 72}
        dec = engine.get_decision(mock_snapshot, "Stable operation for last 10 mins.")
        print(dec)
