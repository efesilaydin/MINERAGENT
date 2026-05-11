import json
import pandas as pd
from pathlib import Path
from datetime import datetime
import sys
import argparse

LOG_DIR = Path(__file__).parent / "logs"

def generate_daily_report(target_date_str=None):
    if target_date_str is None:
        target_date_str = datetime.now().strftime("%Y-%m-%d")
    
    log_file = LOG_DIR / f"miner_{target_date_str}.jsonl"
    
    if not log_file.exists():
        print(f"No log file found for date: {target_date_str}")
        return

    data = []
    with open(log_file, "r", encoding="utf-8") as f:
        for line in f:
            try:
                data.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    if not data:
        print(f"Log file for {target_date_str} is empty.")
        return

    df = pd.DataFrame(data)
    
    # Convert timestamp to datetime
    df['timestamp'] = pd.to_datetime(df['timestamp'])
    
    # Basic Stats
    avg_hashrate = df['hashrate_ths'].mean()
    avg_temp = df['highest_temp'].mean()
    avg_power = df['power_w'].mean()
    avg_efficiency = df['efficiency'].mean()
    
    max_temp = df['highest_temp'].max()
    max_hashrate = df['hashrate_ths'].max()
    
    # Print Text Summary
    print(f"\n{'='*40}")
    print(f" DAILY MINER SUMMARY: {target_date_str}")
    print(f"{'='*40}")
    print(f"Average Hashrate   : {avg_hashrate:.2f} TH/s (Max: {max_hashrate:.2f})")
    print(f"Average Temperature: {avg_temp:.1f}°C (Max: {max_temp:.1f}°C)")
    print(f"Average Power      : {avg_power:.0f} W")
    print(f"Average Efficiency : {avg_efficiency:.2f} W/TH")
    print(f"Pool Status        : {df['pool_status'].iloc[-1]} (Current)")
    print(f"{'='*40}\n")

    # Export to Excel
    excel_file = LOG_DIR / f"summary_{target_date_str}.xlsx"
    
    # Select columns for Excel
    cols_to_save = ['timestamp', 'status', 'hashrate_ths', 'highest_temp', 'power_w', 'efficiency', 'pool_status']
    excel_df = df[cols_to_save]
    
    try:
        excel_df.to_excel(excel_file, index=False)
        print(f"Excel report saved to: {excel_file}")
    except Exception as e:
        print(f"Failed to save Excel report: {e}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate daily miner report")
    parser.add_argument("--date", type=str, help="Date in YYYY-MM-DD format (default: today)")
    args = parser.parse_args()
    
    generate_daily_report(args.date)
