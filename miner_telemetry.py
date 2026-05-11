"""
Braiins OS Telemetry - S19K Antminer
======================================
Uses the BOSminer API: TCP port 4028, JSON commands

Usage:
    python miner_telemetry.py              # single read
    python miner_telemetry.py --watch 10   # refresh every 10 seconds
    python miner_telemetry.py --save       # save to logs/ directory
    python miner_telemetry.py --json       # processed JSON output
    python miner_telemetry.py --raw        # all raw API responses
"""

import socket
import json
import time
import argparse
import sys
import os
from datetime import datetime
from pathlib import Path

# ── SETTINGS ───────────────────────────────────────────────────────────────────
MINER_IP   = os.environ.get("MINER_IP", "YOUR_MINER_IP")
MINER_PORT = 4028
TIMEOUT    = 10
LOG_DIR    = Path(__file__).resolve().parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
# ───────────────────────────────────────────────────────────────────────────────


# ── BOSminer API Request via TCP ───────────────────────────────────────────────

def send_command(command: str) -> dict:
    """
    Sends a JSON command to the BOSminer API over TCP.
    Equivalent to: echo '{"command":"pools"}' | nc MINER_IP 4028
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(TIMEOUT)
        sock.connect((MINER_IP, MINER_PORT))
        payload = json.dumps({"command": command}) + "\n"
        sock.sendall(payload.encode("utf-8"))

        # Collect response (loop handles large payloads)
        chunks = []
        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                # BOSminer responses terminate with a null byte
                if b"\x00" in chunk:
                    break
            except socket.timeout:
                break
        sock.close()

        raw = b"".join(chunks).rstrip(b"\x00").decode("utf-8", errors="replace").strip()
        if not raw:
            return {"_error": "Empty response"}
        return json.loads(raw)

    except ConnectionRefusedError:
        return {"_error": f"Connection refused — port {MINER_PORT} closed or BOSminer not running"}
    except socket.timeout:
        return {"_error": f"Timeout ({TIMEOUT}s) — {MINER_IP}:{MINER_PORT}"}
    except json.JSONDecodeError as e:
        return {"_error": f"JSON parse error: {e}"}
    except Exception as e:
        return {"_error": str(e)}


# ── Data Collection ────────────────────────────────────────────────────────────

def collect_all() -> dict:
    ts = datetime.now().isoformat(timespec="seconds")

    # Fetch all data from the API
    r_summary     = send_command("summary")
    r_temps       = send_command("temps")
    r_fans        = send_command("fans")
    r_pools       = send_command("pools")
    r_tunerstatus = send_command("tunerstatus")
    r_devs        = send_command("devs")
    r_version     = send_command("version")

    # ── Version / identity ─────────────────────────────────────────────────
    bos_version = None
    if "VERSION" in r_version:
        v = r_version["VERSION"][0] if r_version["VERSION"] else {}
        bos_version = v.get("BOSminer+") or v.get("BOSminer") or v.get("Description")

    # ── Summary: hashrate, uptime, status ─────────────────────────────────
    total_ths  = None
    uptime_s   = None
    status_str = "Unknown"

    if "SUMMARY" in r_summary:
        s = r_summary["SUMMARY"][0] if r_summary["SUMMARY"] else {}

        # Hashrate: BOSminer may return GHS or MHS
        ghs_5s  = s.get("GHS 5s")
        ghs_avg = s.get("GHS av")
        mhs_5s  = s.get("MHS 5s")
        mhs_avg = s.get("MHS av")
        if ghs_5s is not None:
            total_ths = round(float(ghs_5s) / 1000, 2)
        elif ghs_avg is not None:
            total_ths = round(float(ghs_avg) / 1000, 2)
        elif mhs_5s is not None:
            total_ths = round(float(mhs_5s) / 1_000_000, 2)
        elif mhs_avg is not None:
            total_ths = round(float(mhs_avg) / 1_000_000, 2)

        uptime_s = s.get("Elapsed")
        found_blocks = s.get("Found Blocks", 0)
        hw_errors    = s.get("Hardware Errors", 0)

        if total_ths == 0 and uptime_s and uptime_s > 30:
            status_str = "Stopped/No Hashing"
        elif hw_errors:
            status_str = f"HW Err: {hw_errors}"
        else:
            status_str = "Normal"

    # ── Temperatures ───────────────────────────────────────────────────────
    # TEMPS: [{"Board": 81.875, "Chip": 104.625, "ID": 6, "TEMP": 0}, ...]
    boards_temp = []
    highest_chip  = None

    if "TEMPS" in r_temps:
        for t in r_temps["TEMPS"]:
            board_t = t.get("Board")
            chip_t  = t.get("Chip")
            bid     = t.get("ID", t.get("TEMP", "?"))
            boards_temp.append({
                "id":         bid,
                "temp_board": float(board_t) if board_t is not None else None,
                "temp_chip":  float(chip_t)  if chip_t  is not None else None,
            })
            if chip_t is not None:
                if highest_chip is None or float(chip_t) > highest_chip:
                    highest_chip = float(chip_t)

    # ── Fans ───────────────────────────────────────────────────────────────
    # FANS: [{"FAN": 0, "ID": 1, "RPM": 2400, "Percent": 30}, ...]
    fans = []
    if "FANS" in r_fans:
        for f in r_fans["FANS"]:
            fans.append({
                "id":  f.get("ID", f.get("FAN", "?")),
                "rpm": int(f.get("RPM", 0)),
                "pct": int(f.get("Percent", 0)),
            })

    # ── Pools ──────────────────────────────────────────────────────────────
    # POOLS: [{"URL": "...", "User": "...", "Status": "Alive", "Priority": 0, ...}]
    active_pool   = None
    pool_user     = None
    pool_status   = "unknown"
    pool_accepted = 0
    pool_rejected = 0

    if "POOLS" in r_pools:
        all_pools = r_pools["POOLS"]
        chosen = None
        # Prefer lowest-priority alive/active pool
        alive_pools = [p for p in all_pools if p.get("Status", "").lower() in ("alive", "active")]
        if alive_pools:
            chosen = min(alive_pools, key=lambda x: x.get("Priority", 99))
        if not chosen:
            # Fall back to lowest-priority pool regardless of status
            chosen = min(all_pools, key=lambda x: x.get("Priority", 99)) if all_pools else None
        if chosen:
            active_pool   = chosen.get("URL", "—")
            pool_user     = chosen.get("User", "")
            pool_status   = chosen.get("Status", "unknown")
            pool_accepted = chosen.get("Accepted", 0)
            pool_rejected = chosen.get("Rejected", 0)

    # ── Tuner: power consumption ───────────────────────────────────────────
    # TUNERSTATUS: [{"ApproximateMinerPowerConsumption": 1419, ...}]
    power_w      = None
    tuner_status = None
    chain_power  = []

    if "TUNERSTATUS" in r_tunerstatus:
        t = r_tunerstatus["TUNERSTATUS"][0] if r_tunerstatus["TUNERSTATUS"] else {}
        power_w      = t.get("ApproximateMinerPowerConsumption")
        tuner_status = t.get("DynamicPowerScaling")
        for chain in (t.get("TunerChainStatus") or []):
            chain_power.append({
                "id":    chain.get("HashchainIndex"),
                "power": chain.get("ApproximatePowerConsumptionWatt"),
                "state": chain.get("Status"),
            })

    # ── DEVS: hashrate per board ───────────────────────────────────────────
    # DEVS: [{"ASC": 0, "MHS 5s": 120000000, "Hardware Errors": 0, ...}]
    boards_hr = []
    if "DEVS" in r_devs:
        for d in r_devs["DEVS"]:
            mhs = d.get("MHS 5s") or d.get("MHS av") or 0
            ths = round(float(mhs) / 1_000_000, 2) if mhs else None
            boards_hr.append({
                "id":           d.get("ASC", d.get("ID", "?")),
                "hashrate_ths": ths,
                "hw_errors":    d.get("Hardware Errors", 0),
                "enabled":      d.get("Enabled", "Y") == "Y",
                "status":       d.get("Status", "?"),
            })

    # ── Merge board data ───────────────────────────────────────────────────
    boards = []
    max_id = max(
        max((b["id"] for b in boards_temp), default=-1),
        max((b["id"] for b in boards_hr),   default=-1),
    )
    for i in range(max_id + 1):
        temp_info = next((b for b in boards_temp if b["id"] == i), {})
        hr_info   = next((b for b in boards_hr   if b["id"] == i), {})
        # Tuner chain IDs may differ; match by index
        pwr_info  = chain_power[i] if i < len(chain_power) else {}
        boards.append({
            "id":           i,
            "enabled":      hr_info.get("enabled", True),
            "status":       hr_info.get("status", "?"),
            "hashrate_ths": hr_info.get("hashrate_ths"),
            "temp_chip":    temp_info.get("temp_chip"),
            "temp_board":   temp_info.get("temp_board"),
            "hw_errors":    hr_info.get("hw_errors", 0),
            "power_w":      pwr_info.get("power"),
            "tuner_state":  pwr_info.get("state"),
        })

    # ── Calculate efficiency ───────────────────────────────────────────────
    efficiency = None
    if power_w and total_ths and total_ths > 0:
        efficiency = round(power_w / total_ths, 2)  # W/TH

    return {
        "timestamp":     ts,
        "miner_ip":      MINER_IP,
        "bos_version":   bos_version,
        "status":        status_str,
        "uptime_s":      uptime_s,
        "hashrate_ths":  total_ths,
        "highest_temp":  highest_chip,
        "power_w":       power_w,
        "efficiency":    efficiency,
        "fans":          fans,
        "active_pool":   active_pool,
        "pool_user":     pool_user,
        "pool_status":   pool_status,
        "pool_accepted": pool_accepted,
        "pool_rejected": pool_rejected,
        "boards":        boards,
        # Raw API responses (for agent/debug use)
        "_raw": {
            "summary":     r_summary,
            "temps":       r_temps,
            "fans":        r_fans,
            "pools":       r_pools,
            "tunerstatus": r_tunerstatus,
            "devs":        r_devs,
            "version":     r_version,
        }
    }


# ── Terminal Output ────────────────────────────────────────────────────────────

def supports_color():
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleMode(
                ctypes.windll.kernel32.GetStdHandle(-11), 7)
            return True
        except Exception:
            return False
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

USE_COLOR = supports_color()
def cc(t, code): return f"\033[{code}m{t}\033[0m" if USE_COLOR else t
def green(t):    return cc(t, "32")
def yellow(t):   return cc(t, "33")
def red(t):      return cc(t, "31")
def cyan(t):     return cc(t, "36")
def bold(t):     return cc(t, "1")
def dim(t):      return cc(t, "2")

def fmt_temp(v):
    if v is None: return dim("—")
    s = f"{v:.1f}°C"
    if v >= 100: return red(s + " !!!")
    if v >= 90:  return red(s + " ▲")
    if v >= 80:  return yellow(s)
    return green(s)

def fmt_hr(ths):
    if ths is None: return dim("—")
    s = f"{ths:.2f} TH/s"
    if ths >= 110: return green(s)
    if ths >= 80:  return yellow(s)
    return red(s + " ⚠")

def fmt_uptime(s):
    if not s: return "—"
    s = int(s)
    d, r = divmod(s, 86400)
    h, r = divmod(r, 3600)
    m    = r // 60
    if d:  return f"{d}d {h}h {m}m"
    if h:  return f"{h}h {m}m"
    return f"{m}m"

def fmt_pool(url):
    if not url or url == "—": return "—"
    return url.replace("stratum+tcp://", "").replace("stratum2+tcp://", "")


def print_telemetry(data: dict):
    W = 68

    ts   = data["timestamp"]
    ip   = data["miner_ip"]
    ver  = data.get("bos_version") or "?"
    stat = data.get("status") or "?"
    up   = fmt_uptime(data.get("uptime_s"))

    fans   = data.get("fans") or []
    pool   = fmt_pool(data.get("active_pool"))
    puser  = data.get("pool_user") or ""
    pstat  = (data.get("pool_status") or "?").lower()
    pacc   = data.get("pool_accepted", 0)
    prej   = data.get("pool_rejected", 0)
    boards = data.get("boards") or []

    print()
    print(bold(cyan("═" * W)))
    print(bold(cyan(f"  ⛏  Antminer S19K Pro  │  {ip}  │  BOSminer")))
    print(bold(cyan(f"  {ts}  │  v{ver}")))
    print(bold(cyan("═" * W)))

    stat_c = green(stat) if "normal" in stat.lower() else yellow(stat) if "warn" in stat.lower() else red(stat)
    print(f"  {bold('Status')}         : {stat_c}   Uptime: {bold(up)}")
    print(f"  {bold('Total Hashrate')} : {fmt_hr(data.get('hashrate_ths'))}")

    pw = data.get("power_w")
    ef = data.get("efficiency")
    pw_str = f"{pw:,} W" if pw else dim("—")
    ef_str = f"{ef} W/TH" if ef else dim("—")
    print(f"  {bold('Power')}          : {pw_str}   Efficiency: {ef_str}")
    print(f"  {bold('Max Chip Temp')}  : {fmt_temp(data.get('highest_temp'))}")

    if fans:
        fan_parts = [f"Fan{f['id']}: {f['rpm']:,}RPM/{f['pct']}%" for f in fans]
        print(f"  {bold('Fans')}           : {'  '.join(fan_parts)}")

    pstat_c = green(pstat) if "alive" in pstat or "active" in pstat else yellow(pstat)
    print(f"  {bold('Pool')}           : {pool}")
    if puser:
        print(f"  {bold('Worker')}         : {puser}")
    print(f"  {bold('Pool Status')}    : {pstat_c}   "
          f"Accepted: {green(str(pacc))}  Rejected: {(red if prej > 0 else dim)(str(prej))}")

    if boards:
        print(f"\n  {bold('Hash Board Detail:')}")
        print(f"  {'ID':<5} {'Active':<7} {'Hashrate':>10}  {'Chip':>9}  {'PCB':>9}  {'Power':>8}  {'HW Err':>6}  Tuner")
        print(f"  {'─' * 70}")
        for b in boards:
            en    = green("✓") if b.get("enabled") else red("✗")
            hr    = fmt_hr(b.get("hashrate_ths")) if b.get("hashrate_ths") else dim("—")
            tc    = fmt_temp(b.get("temp_chip"))
            tb    = fmt_temp(b.get("temp_board"))
            pw_b  = f"{b['power_w']}W" if b.get("power_w") else dim("—")
            hwe   = red(str(b["hw_errors"])) if b.get("hw_errors") else green("0")
            tstat = dim(b.get("tuner_state") or "—")
            print(f"  {b['id']:<5} {en:<7} {hr:>10}  {tc:>9}  {tb:>9}  {pw_b:>8}  {hwe:>6}  {tstat}")

    warns = []
    if data.get("highest_temp") and data["highest_temp"] >= 100:
        warns.append(red("🔥 CRITICAL: Chip temperature above 100°C!"))
    elif data.get("highest_temp") and data["highest_temp"] >= 90:
        warns.append(yellow("⚠  Chip temperature high (≥90°C)"))
    if data.get("hashrate_ths") and data["hashrate_ths"] < 80:
        warns.append(yellow("⚠  Hashrate below expected threshold (<80 TH/s)"))
    if prej > 0:
        rej_pct = round(prej / (pacc + prej) * 100, 1) if (pacc + prej) > 0 else 100
        warns.append(yellow(f"⚠  Pool rejection rate: {rej_pct}%"))
    if "unknown" in pstat or "dead" in pstat:
        warns.append(red("✗  Pool disconnected — DNS or network error"))
    if warns:
        print()
        for w in warns:
            print(f"  {w}")

    print()
    print(bold(cyan("─" * W)))


def save_to_log(data: dict):
    # Exclude _raw from logs (too large)
    log_data = {k: v for k, v in data.items() if k != "_raw"}
    log_file = LOG_DIR / f"miner_{datetime.now().strftime('%Y-%m-%d')}.jsonl"
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(log_data, ensure_ascii=False) + "\n")
    return log_file


def main():
    parser = argparse.ArgumentParser(description="BOSminer API S19K Telemetry (TCP:4028)")
    parser.add_argument("--watch", "-w", type=int, metavar="SECONDS",
                        help="Refresh interval in seconds")
    parser.add_argument("--save",  "-s", action="store_true",
                        help="Save snapshot to log file")
    parser.add_argument("--json",  "-j", action="store_true",
                        help="Output processed JSON")
    parser.add_argument("--raw",   "-r", action="store_true",
                        help="Output raw API responses")
    args = parser.parse_args()

    print(f"\n  Connecting to {bold(MINER_IP)}:{MINER_PORT} (BOSminer API) ...")
    test = send_command("version")
    if "_error" in test:
        print(f"  {red('✗')} {test['_error']}")
        sys.exit(1)
    ver_info = test.get("VERSION", [{}])[0] if test.get("VERSION") else {}
    ver_str  = ver_info.get("BOSminer+") or ver_info.get("BOSminer") or "?"
    print(f"  {green('✓')} Connected successfully  │  BOSminer: {bold(ver_str)}")

    def run_once():
        data = collect_all()
        if args.raw:
            print(json.dumps(data["_raw"], indent=2, ensure_ascii=False))
            return
        if args.json:
            out = {k: v for k, v in data.items() if k != "_raw"}
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return
        print_telemetry(data)
        if args.save:
            lp = save_to_log(data)
            print(f"  Log: {lp}")

    if args.watch:
        print(f"  Watching (every {args.watch}s) — Press Ctrl+C to stop\n")
        try:
            while True:
                os.system("cls" if sys.platform == "win32" else "clear")
                run_once()
                time.sleep(args.watch)
        except KeyboardInterrupt:
            print("\n  Stopped.")
    else:
        run_once()


if __name__ == "__main__":
    main()
