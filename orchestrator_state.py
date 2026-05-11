"""
Shared state coordination between orchestrator and miner agent.

The orchestrator writes its current phase to STATE_FILE at each transition.
The miner agent reads this before taking power actions to avoid conflicts
during the staged ramp-up sequence.

Phase values: "ramping" | "ramp_complete" | "heartbeat" | "shutdown"
"""
import json
import logging
import os
from pathlib import Path

STATE_FILE = Path("/tmp/mining_state.json")
logger = logging.getLogger("OrchestratorState")


def read_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text())
    except Exception as exc:
        logger.debug("Could not read orchestrator state: %s", exc)
    return {}


def is_ramping() -> bool:
    """True while the orchestrator is executing the staged power ramp."""
    return read_state().get("phase") == "ramping"


def write_state(phase: str, power_w: int = 0, active_groups: list = None):
    state = {
        "phase": phase,
        "power_w": power_w,
        "active_groups": active_groups or [],
        "pid": os.getpid(),
    }
    try:
        STATE_FILE.write_text(json.dumps(state))
        logger.debug("Orchestrator state written: %s", state)
    except Exception as exc:
        logger.warning("Could not write orchestrator state: %s", exc)


def clear_state():
    try:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
    except Exception:
        pass
