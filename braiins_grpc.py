"""
Standalone BraiinsGRPCClient for Braiins OS gRPC API (port 50051).
Extracted from orchestrator.py so the miner agent can share power control.

Uses grpcurl subprocess for:
  - AuthenticationService/Login
  - PerformanceService/SetPowerTarget
  - MinerService/GetMinerStatus
  - ActionsService/ResumeMining / Start
"""
import json
import logging
import re
import subprocess
import time

logger = logging.getLogger("BraiinsGRPC")


class BraiinsGRPCClient:
    SAVE_AND_APPLY = 2
    SAVE_AND_FORCE_APPLY = 3

    def __init__(self, miner_ip: str, username: str, password: str,
                 grpc_port: int = 50051, dry_run: bool = False):
        self._ip = miner_ip
        self._user = username
        self._pass = password
        self._port = grpc_port
        self._dry_run = dry_run
        self._token = None
        self._grpcurl = self._find_grpcurl()

    def _ep(self) -> str:
        return f"{self._ip}:{self._port}"

    @staticmethod
    def _find_grpcurl():
        for candidate in ["grpcurl", "/usr/local/bin/grpcurl", "/usr/bin/grpcurl"]:
            try:
                r = subprocess.run([candidate, "--version"],
                                   capture_output=True, text=True, timeout=5)
                if r.returncode == 0 or "grpcurl" in r.stdout + r.stderr:
                    return candidate
            except (FileNotFoundError, subprocess.TimeoutExpired):
                pass
        return None

    def _run(self, args, timeout=20):
        if not self._grpcurl:
            raise RuntimeError(
                "grpcurl not found on PATH. Install: "
                "go install github.com/fullstorydev/grpcurl/cmd/grpcurl@latest")
        cmd = [self._grpcurl, "-plaintext"] + args
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.stdout, r.stderr, r.returncode
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"grpcurl timed out after {timeout}s")

    def login(self) -> str:
        if self._dry_run:
            logger.info("[DRY-RUN] Skipping gRPC login")
            self._token = "DRY_RUN_TOKEN"
            return self._token
        payload = json.dumps({"username": self._user, "password": self._pass})
        stdout, stderr, rc = self._run([
            "-v", "-d", payload, self._ep(),
            "braiins.bos.v1.AuthenticationService/Login",
        ])
        combined = stdout + stderr
        m = re.search(r'authorization:\s*(\S+)', combined, re.IGNORECASE)
        if not m:
            raise RuntimeError(
                f"gRPC Login: no authorization token in response.\n"
                f"stdout: {stdout[:300]}\nstderr: {stderr[:300]}")
        self._token = m.group(1)
        logger.info("gRPC auth token obtained (endpoint=%s)", self._ep())
        return self._token

    def set_power_target(self, watts: int) -> int:
        if self._dry_run:
            logger.info("[DRY-RUN] Would set gRPC power target to %d W", watts)
            return watts
        if not self._token:
            self.login()
        logger.info("Setting miner power target -> %d W (gRPC PerformanceService) ...", watts)
        payload = json.dumps({
            "power_target": {"watt": str(watts)},
            "save_action": self.SAVE_AND_APPLY,
        })
        for attempt in range(1, 4):
            stdout, stderr, rc = self._run([
                "-H", f"authorization: {self._token}",
                "-d", payload, self._ep(),
                "braiins.bos.v1.PerformanceService/SetPowerTarget",
            ])
            if rc == 0 and stdout.strip():
                try:
                    resp = json.loads(stdout)
                    confirmed = int(resp.get("powerTarget", {}).get("watt", watts))
                    logger.info("  Power target confirmed: %d W", confirmed)
                    return confirmed
                except (json.JSONDecodeError, ValueError):
                    logger.warning("  Could not parse gRPC response: %s", stdout[:200])
                    return watts
            err_low = stderr.lower()
            if attempt == 1 and ("unauthenticated" in err_low or "unauthorized" in err_low):
                logger.warning("  gRPC token expired — re-logging in ...")
                self.login()
                continue
            if attempt <= 2 and "connection refused" in err_low:
                logger.warning("  BOSminer not responding — attempting resume/start ...")
                self.ensure_running()
                time.sleep(3)
                continue
            logger.error("  gRPC SetPowerTarget attempt %d/3 failed (rc=%d): %s",
                         attempt, rc, stderr[:200])
            if attempt < 3:
                time.sleep(5)
        raise RuntimeError(f"Cannot set power target to {watts} W via gRPC")

    def get_power_target(self):
        if self._dry_run:
            return None
        if not self._token:
            try:
                self.login()
            except RuntimeError:
                return None
        try:
            stdout, stderr, rc = self._run([
                "-H", f"authorization: {self._token}",
                "-d", "{}", self._ep(),
                "braiins.bos.v1.MinerService/GetMinerStatus",
            ], timeout=10)
            if rc == 0 and stdout.strip():
                first_obj = stdout.strip().split('\n')[0]
                data = json.loads(first_obj)
                watt = (data.get("bosminerStatus", {})
                            .get("tunerStatus", {})
                            .get("powerTargetWatt"))
                if watt is not None:
                    return int(watt)
        except Exception as exc:
            logger.debug("get_power_target failed: %s", exc)
        return None

    def _authed(self, method, payload="{}", timeout=15):
        if not self._token:
            self.login()
        return self._run([
            "-H", f"authorization: {self._token}",
            "-d", payload, self._ep(), method,
        ], timeout=timeout)

    def get_miner_state(self):
        if self._dry_run:
            return "MINER_STATUS_NORMAL"
        if not self._token:
            try:
                self.login()
            except RuntimeError:
                return None
        if not self._grpcurl:
            return None
        cmd = ["timeout", "3", self._grpcurl, "-plaintext",
               "-H", f"authorization: {self._token}",
               "-d", "{}", self._ep(),
               "braiins.bos.v1.MinerService/GetMinerStatus"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            raw = (r.stdout or "").strip()
            if not raw:
                if "connection refused" in (r.stderr or "").lower():
                    return "MINER_STATUS_NOT_STARTED"
                return None
            first = raw.split('\n\n')[0].split('}\n{')[0]
            if not first.endswith('}'):
                first += '}'
            data = json.loads(first)
            status = data.get("status") or data.get("minerStatus")
            if isinstance(status, str):
                return status.upper()
        except Exception as exc:
            logger.debug("get_miner_state failed: %s", exc)
        return None

    def resume_mining(self) -> bool:
        if self._dry_run:
            logger.info("[DRY-RUN] Would resume mining")
            return True
        logger.info("Resuming BOSminer (gRPC ActionsService/ResumeMining) ...")
        stdout, stderr, rc = self._authed("braiins.bos.v1.ActionsService/ResumeMining")
        if rc == 0:
            logger.info("  Resume OK: %s", (stdout or "").strip()[:100])
            return True
        logger.error("  Resume failed (rc=%d): %s", rc, (stderr or "")[:200])
        return False

    def start_bosminer(self) -> bool:
        if self._dry_run:
            logger.info("[DRY-RUN] Would start BOSminer")
            return True
        logger.info("Starting BOSminer (gRPC ActionsService/Start) ...")
        stdout, stderr, rc = self._authed("braiins.bos.v1.ActionsService/Start", timeout=30)
        if rc == 0:
            logger.info("  Start OK -- waiting 10s for bosminer to come up")
            time.sleep(10)
            return True
        logger.error("  Start failed (rc=%d): %s", rc, (stderr or "")[:200])
        return False

    def ensure_running(self) -> bool:
        if self._dry_run:
            logger.info("[DRY-RUN] Skipping ensure_running")
            return True
        state = self.get_miner_state() or "UNKNOWN"
        logger.info("Miner state: %s", state)
        if "NORMAL" in state:
            return True
        if "NOT_STARTED" in state:
            self.start_bosminer()
            self.resume_mining()
        else:
            self.resume_mining()
            self.start_bosminer()
        time.sleep(3)
        new_state = self.get_miner_state() or "UNKNOWN"
        logger.info("  Miner state after ensure_running: %s", new_state)
        return "NORMAL" in new_state
