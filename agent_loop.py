import time
import logging
import sys
import os
import argparse
from dotenv import load_dotenv

load_dotenv()

from braiins_api import BraiinsAPIClient
from rule_engine import RuleEngine
from llm_engine import LLMEngine
from safety_validator import SafetyValidator
from orchestrator_state import read_state, is_ramping
import miner_telemetry

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("AgentLoop")


class MinerAgent:
    def __init__(self, ip: str, simulate: bool = True):
        self.api_client = BraiinsAPIClient(ip, simulate=simulate)
        self.rule_engine = RuleEngine(action_callback=self.handle_action)
        self.llm_engine = LLMEngine()

        self.llm_interval = int(os.environ.get("LLM_INTERVAL", 300))
        self.last_llm_run = 0.0

    def setup(self) -> bool:
        logger.info("Setting up Miner Agent...")
        if not self.api_client.login():
            logger.error("Failed to login to Braiins REST API. Check credentials or network.")
            return False
        logger.info("Miner Agent setup complete. IP: %s (Simulate: %s)",
                    self.api_client.ip, self.api_client.simulate)
        return True

    def handle_action(self, action_name: str, **kwargs):
        """Maps an action from Rule Engine or LLM to the Braiins API."""
        if action_name == "pause":
            self.api_client.pause_mining()
        elif action_name == "resume":
            self.api_client.resume_mining()
        elif action_name == "restart":
            logger.info("Executing: Restarting Miner Service")
            self.api_client.restart_miner()
        elif action_name == "reboot":
            logger.info("Executing: Rebooting Miner OS")
            self.api_client.reboot_miner()
        elif action_name == "switchpool":
            pool_url = kwargs.get("pool_url")
            if pool_url:
                self.api_client.switch_pool(pool_url)
            else:
                logger.error("switchpool action triggered but no pool_url provided.")
        elif action_name == "adjust_power_limit":
            value = kwargs.get("value")
            if value:
                self.api_client.adjust_power_limit(int(value))
            else:
                logger.error("adjust_power_limit triggered but no value provided.")
        elif action_name == "none":
            pass
        else:
            logger.warning("Unknown action requested: %s", action_name)

    def run_loop(self, interval: int = 10):
        logger.info("Starting Agent Loop... Polling every %ds, LLM every %ds.",
                    interval, self.llm_interval)
        try:
            while True:
                current_time = time.time()

                # 0. Check orchestrator phase
                orch_state = read_state()
                orch_phase = orch_state.get("phase", "unknown")
                ramping = orch_phase == "ramping"

                if ramping:
                    logger.info(
                        "[ORCHESTRATOR] Ramp in progress (power=%sW, groups=%s) — "
                        "LLM optimization paused, safety rules active.",
                        orch_state.get("power_w"), orch_state.get("active_groups"))
                elif orch_phase != "unknown":
                    logger.debug("[ORCHESTRATOR] Phase: %s | power=%sW | groups=%s",
                                 orch_phase, orch_state.get("power_w"),
                                 orch_state.get("active_groups"))

                # 1. Collect telemetry
                snapshot = miner_telemetry.collect_all()

                if "_error" in snapshot:
                    logger.error("Telemetry Collection Error: %s", snapshot["_error"])
                else:
                    total_ths = snapshot.get("hashrate_ths") or 0.0
                    hw_errs = sum(b.get("hw_errors", 0) for b in snapshot.get("boards", []))
                    logger.info(
                        "Telemetry: %.2f TH/s | Temp: %s°C | HW Errors: %d | Pool: %s",
                        total_ths,
                        snapshot.get("highest_temp", "N/A"),
                        hw_errs,
                        snapshot.get("pool_status", "unknown"))

                    try:
                        miner_telemetry.save_to_log(snapshot)
                    except Exception as e:
                        logger.warning("Failed to save log: %s", e)

                    # 2. TIER-1: Deterministic Safety Rules (always active, even during ramp)
                    self.rule_engine.evaluate(snapshot)

                    # 3. TIER-2: LLM Optimization (skipped during orchestrator ramp)
                    if ramping:
                        pass  # orchestrator owns power decisions during ramp
                    elif (current_time - self.last_llm_run) >= self.llm_interval:
                        self.last_llm_run = current_time

                        recent_logs_summary = (
                            f"Average 30-min TH/s: "
                            f"{self.rule_engine.history.get_30_min_hashrate_avg()} TH/s. "
                            f"Pool was stable."
                        )

                        llm_decision = self.llm_engine.get_decision(
                            snapshot, recent_logs_summary,
                            orchestrator_context=orch_state)

                        validated_decision = SafetyValidator.validate_action(llm_decision)

                        v_action = validated_decision.get("action")
                        if v_action and v_action != "none":
                            logger.info("AI Action: %s | Reason: %s",
                                        v_action, validated_decision.get("reason"))
                            self.handle_action(v_action, value=validated_decision.get("value"))

                time.sleep(interval)

        except KeyboardInterrupt:
            logger.info("Agent Loop stopped by user.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Miner Agent Daemon")
    parser.add_argument("--ip",
                        default=os.environ.get("MINER_IP", "YOUR_MINER_IP"),
                        help="IP address of the Miner")
    parser.add_argument("--real", action="store_true",
                        default=os.environ.get("SIMULATE_MODE", "True").lower() == "false",
                        help="Execute real actions on the miner instead of simulating")
    parser.add_argument("--interval", type=int,
                        default=int(os.environ.get("POLLING_INTERVAL", 10)),
                        help="Polling interval in seconds")

    args = parser.parse_args()
    agent = MinerAgent(args.ip, simulate=not args.real)
    if agent.setup():
        agent.run_loop(args.interval)
