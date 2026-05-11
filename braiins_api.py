import os
import requests
import logging
from typing import Optional

from braiins_grpc import BraiinsGRPCClient
from orchestrator_state import is_ramping

logger = logging.getLogger("BraiinsAPI")


class BraiinsAPIClient:
    def __init__(self, ip: str, username: str = "root", password: str = "",
                 simulate: bool = True):
        self.ip = ip
        self.username = username
        self.password = password
        self.simulate = simulate
        self.base_url = f"http://{ip}"
        self.token: Optional[str] = None

        self._grpc = BraiinsGRPCClient(ip, username, password, dry_run=simulate)
        if simulate:
            logger.info("BraiinsAPIClient initialized in SIMULATION mode for IP %s", ip)

    def login(self) -> bool:
        if self.simulate:
            logger.info("[SIMULATION] Login successful, using dummy token.")
            self.token = "dummy_simulated_token"
            return True
        url = f"{self.base_url}/api/v1/auth/login"
        try:
            r = requests.post(url,
                              json={"username": self.username, "password": self.password},
                              timeout=10)
            if r.status_code == 200:
                self.token = r.json().get("token")
                return True
            logger.error("Login failed: HTTP %d - %s", r.status_code, r.text)
            return False
        except Exception as e:
            logger.error("Login exception: %s", e)
            return False

    def _execute_action(self, action_name: str, payload: dict) -> bool:
        if not self.token and not self.simulate:
            if not self.login():
                return False
        if self.simulate:
            logger.warning("[SIMULATION] Action '%s' payload=%s", action_name, payload)
            return True
        url = f"{self.base_url}/api/v1/actions/{action_name}"
        try:
            r = requests.put(url, json=payload,
                             headers={"Authorization": self.token}, timeout=10)
            if r.status_code in (200, 204):
                logger.info("Action '%s' executed successfully.", action_name)
                return True
            if r.status_code == 401:
                logger.warning("Token expired. Re-authenticating...")
                if self.login():
                    r = requests.put(url, json=payload,
                                     headers={"Authorization": self.token}, timeout=10)
                    return r.status_code in (200, 204)
            logger.error("Action '%s' failed: HTTP %d - %s", action_name, r.status_code, r.text)
            return False
        except Exception as e:
            logger.error("Action exception '%s': %s", action_name, e)
            return False

    def pause_mining(self) -> bool:
        return self._execute_action("pause", {"action": "pause"})

    def resume_mining(self) -> bool:
        return self._execute_action("resume", {"action": "resume"})

    def restart_miner(self) -> bool:
        return self._execute_action("restart", {"action": "restart"})

    def reboot_miner(self) -> bool:
        return self._execute_action("reboot", {"action": "reboot"})

    def switch_pool(self, pool_url: str) -> bool:
        return self._execute_action("switchpool",
                                    {"action": "switchpool", "pool_url": pool_url})

    def adjust_power_limit(self, target_w: int) -> bool:
        """
        Set power target via gRPC (authoritative). Falls back to REST if grpcurl
        is unavailable. Blocked during orchestrator ramp to prevent power conflicts.
        """
        if is_ramping():
            logger.warning(
                "Power adjustment to %dW blocked: orchestrator is executing staged ramp. "
                "Action will be applied after ramp completes.", target_w)
            return False

        if self.simulate:
            logger.warning("[SIMULATION] Adjusting Power Limit to %dW", target_w)
            return True

        # Prefer gRPC (same method the orchestrator uses)
        if self._grpc._grpcurl:
            try:
                if not self._grpc._token:
                    self._grpc.login()
                self._grpc.set_power_target(target_w)
                return True
            except RuntimeError as exc:
                logger.warning("gRPC power set failed (%s), falling back to REST", exc)

        # REST fallback
        if not self.token:
            if not self.login():
                return False
        url = f"{self.base_url}/api/v1/performance/mode"
        payload = {"tunermode": {"power_target": target_w}}
        try:
            r = requests.put(url, json=payload,
                             headers={"Authorization": self.token}, timeout=10)
            if r.status_code in (200, 204):
                logger.info("Power limit adjusted to %dW via REST", target_w)
                return True
            if r.status_code == 401:
                logger.warning("Token expired. Re-authenticating...")
                if self.login():
                    r = requests.put(url, json=payload,
                                     headers={"Authorization": self.token}, timeout=10)
                    return r.status_code in (200, 204)
            logger.error("Failed to adjust power limit: HTTP %d - %s", r.status_code, r.text)
            return False
        except Exception as e:
            logger.error("Power adjustment exception: %s", e)
            return False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    client = BraiinsAPIClient(os.environ.get("MINER_IP", "YOUR_MINER_IP"), simulate=True)
    client.login()
    client.pause_mining()
