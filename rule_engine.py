import time
import logging
from collections import deque
from typing import List, Dict, Any, Optional

logger = logging.getLogger("RuleEngine")

def send_telegram_alert(message: str):
    """
    [PLACEHOLDER] Phase 4: Telegram Bot
    This function will be implemented in Phase 4 using python-telegram-bot.
    For now, it simply logs the alert.
    """
    logger.critical(f"[TELEGRAM ALERT] {message}")

class TelemetryHistory:
    def __init__(self, retention_seconds: int = 1800): # 30 minutes by default
        self.retention_seconds = retention_seconds
        # Stores tuples of (timestamp_unix, hashrate_ths)
        self.hashrates = deque()
        # Stores tuples of (timestamp_unix, board_id, hw_errors)
        self.hw_errors_history = deque()

    def add_hashrate(self, ts: float, ths: float):
        if ths is not None:
            self.hashrates.append((ts, ths))
        self._prune(ts)

    def add_hw_error(self, ts: float, board_id: int, errors: int):
        self.hw_errors_history.append((ts, board_id, errors))

    def _prune(self, current_ts: float):
        # Remove old hashrates
        while self.hashrates and (current_ts - self.hashrates[0][0]) > self.retention_seconds:
            self.hashrates.popleft()
        
        # Remove old hw errors
        while self.hw_errors_history and (current_ts - self.hw_errors_history[0][0]) > self.retention_seconds:
            self.hw_errors_history.popleft()

    def get_30_min_hashrate_avg(self) -> Optional[float]:
        if not self.hashrates:
            return None
        total = sum([hr[1] for hr in self.hashrates])
        return total / len(self.hashrates)
        
    def get_hw_errors_5_min_ago(self, board_id: int, current_ts: float) -> Optional[int]:
        """Gets the hardware error count roughly 5 minutes ago."""
        target_ts = current_ts - 300
        # Find the reading closest to 5 minutes ago (within a reasonable 1-minute window)
        closest_reading = None
        min_diff = float('inf')
        
        for ts, bid, errors in self.hw_errors_history:
            if bid == board_id:
                diff = abs(ts - target_ts)
                if diff < min_diff and diff <= 60: # Max 60 seconds off from exactly 5 min ago
                    min_diff = diff
                    closest_reading = errors
        return closest_reading


class RuleEngine:
    def __init__(self, action_callback):
        """
        action_callback is a function that takes an action keyword and arguments.
        Example: callback("pause"), callback("switchpool", pool_url="...")
        """
        self.history = TelemetryHistory()
        self.action_callback = action_callback
        
        # State tracking for duration-based rules
        self.pool_offline_since: Optional[float] = None
        self.is_paused = False # Assume it's mining initially

    def evaluate(self, snapshot: Dict[str, Any]) -> None:
        """Evaluates a telemetry snapshot against the rules."""
        if self.is_paused:
            # Maybe evaluate rules to resume, but for now we focus on emergency actions
            return

        current_ts = time.time()
        
        total_ths = snapshot.get("hashrate_ths")
        highest_temp = snapshot.get("highest_temp")
        fans = snapshot.get("fans", [])
        pool_status = (snapshot.get("pool_status") or "").lower()
        boards = snapshot.get("boards", [])
        
        # Update History
        self.history.add_hashrate(current_ts, total_ths)
        for b in boards:
             self.history.add_hw_error(current_ts, b["id"], b.get("hw_errors", 0))

        # --- Rule 1: Overheat guard ---
        # if chip temp >= 90C -> pause mining, alert
        if highest_temp is not None and highest_temp >= 90.0:
            msg = f"Overheat Guard Triggered! Chip temp is {highest_temp}°C (>= 90°C)."
            send_telegram_alert(msg)
            self._trigger_action("pause")
            self.is_paused = True
            return # Block other rules since we stopped

        # --- Rule 2: Fan failure detection ---
        # Only trigger if mining (power > 0) and fans had time to spin up (uptime > 60s)
        uptime_s = snapshot.get("uptime_s", 0)
        power_w = snapshot.get("power_w", 0)
        
        if uptime_s is not None and power_w is not None and uptime_s > 60 and power_w > 0:
            for fan in fans:
                if fan.get("rpm", 0) == 0:
                    msg = f"Fan Failure! Fan {fan.get('id')} RPM is 0 (Power: {power_w}W, Uptime: {uptime_s}s)."
                    send_telegram_alert(msg)
                    self._trigger_action("pause")
                    self.is_paused = True
                    return

        # --- Rule 3: Hashrate anomaly ---
        # if total TH/s drops >20% from 30-minute rolling average -> log warning, consider restart
        if total_ths is not None:
            avg_ths = self.history.get_30_min_hashrate_avg()
            if avg_ths is not None and avg_ths > 0:
                drop_pct = ((avg_ths - total_ths) / avg_ths) * 100
                if drop_pct > 20:
                    msg = f"Hashrate Anomaly! Current {total_ths} TH/s is dropped {drop_pct:.1f}% from 30m avg {avg_ths:.1f} TH/s."
                    logger.warning(msg)
                    # The rule says: log warning, consider restart. We don't have restart action yet.
                    send_telegram_alert(msg)

        # --- Rule 4: Pool disconnection ---
        # if pool_status not "alive" for > 5 min -> try switchpool, then alert
        is_alive = "alive" in pool_status or "active" in pool_status
        if not is_alive:
            if self.pool_offline_since is None:
                self.pool_offline_since = current_ts
            else:
                downtime = current_ts - self.pool_offline_since
                if downtime > 300: # 5 minutes
                    msg = f"Pool Disconnected! Status has not been alive for {downtime:.0f} seconds."
                    send_telegram_alert(msg)
                    self._trigger_action("switchpool", pool_url="fallback_pool_url_here") # Requires actual pool logic
                    # Reset so it doesn't spam every tick
                    self.pool_offline_since = current_ts
        else:
            self.pool_offline_since = None

        # --- Rule 5: HW error spike ---
        # if hw_error_count rises sharply on a board -> flag that board
        for b in boards:
            current_errors = b.get("hw_errors", 0)
            past_errors = self.history.get_hw_errors_5_min_ago(b["id"], current_ts)
            
            if past_errors is not None:
                delta = current_errors - past_errors
                # Configurable threshold: e.g. > 50 errors in 5 minutes
                if delta > 50:
                    msg = f"HW Error Spike! Board {b['id']} had {delta} new errors in the last 5 minutes."
                    logger.warning(msg)
                    send_telegram_alert(msg)

    def _trigger_action(self, action_name: str, **kwargs):
        logger.info(f"RuleEngine triggering action: {action_name}")
        if self.action_callback:
            self.action_callback(action_name, **kwargs)
