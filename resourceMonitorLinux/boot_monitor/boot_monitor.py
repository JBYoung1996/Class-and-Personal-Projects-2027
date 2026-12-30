#!/usr/bin/env python3
"""Monitor mounts, RAM, and GPU usage with ANSI bars and live refresh."""

import argparse
import os
import select
import shutil
import subprocess
import sys
import termios
import time
import tty
from datetime import datetime

DEFAULT_PATHS = ("/boot", "/boot/efi", "/mnt/newvolume", "/")


class Palette:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.reset = "\033[0m" if enabled else ""
        self.bold = "\033[1m" if enabled else ""
        self.dim = "\033[2m" if enabled else ""
        self.cyan = "\033[36m" if enabled else ""
        self.green = "\033[32m" if enabled else ""
        self.yellow = "\033[33m" if enabled else ""
        self.red = "\033[31m" if enabled else ""

    def level_color(self, pct: float, warn_pct: float) -> str:
        if not self.enabled:
            return ""
        if pct >= max(warn_pct, 90.0):
            return self.red
        if pct >= warn_pct:
            return self.yellow
        return self.green


def format_bytes(num_bytes: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(num_bytes)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f}{unit}"
        value /= 1024.0
    return f"{num_bytes}B"


def make_bar(pct: float, width: int = 12) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = round((clamped / 100.0) * width)
    return "█" * filled + "░" * (width - filled)


def collect_usage(paths: list[str]) -> list[dict]:
    rows = []
    for path in paths:
        if not os.path.exists(path):
            rows.append({"path": path, "status": "MISSING"})
            continue
        try:
            usage = shutil.disk_usage(path)
        except OSError as exc:
            rows.append({"path": path, "status": f"ERR({exc.errno})"})
            continue
        used_pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
        rows.append(
            {
                "path": path,
                "status": "OK",
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "used_pct": used_pct,
            }
        )
    return rows


def collect_ram() -> dict | None:
    meminfo = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    key = parts[0].strip()
                    val = parts[1].strip().split()[0]
                    meminfo[key] = int(val) * 1024
    except OSError:
        return None

    total = meminfo.get("MemTotal", 0)
    if not total:
        return None
    avail = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
    used = max(0, total - avail)
    used_pct = (used / total) * 100.0
    return {"total": total, "used": used, "avail": avail, "used_pct": used_pct}


def collect_gpus() -> list[dict]:
    if not shutil.which("nvidia-smi"):
        return [{"status": "nvidia-smi not found"}]
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except OSError:
        return [{"status": "query failed"}]

    if proc.returncode != 0 or not proc.stdout.strip():
        return [{"status": "unavailable"}]

    gpus = []
    for line in proc.stdout.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 4:
            name, util_s, mem_used_s, mem_total_s = cols[:4]
            try:
                util = float(util_s)
                mem_used = float(mem_used_s)
                mem_total = float(mem_total_s)
                mem_pct = (mem_used / mem_total * 100.0) if mem_total else 0.0
            except ValueError:
                gpus.append({"status": f"{name}: {util_s}% | {mem_used_s}/{mem_total_s} MiB"})
                continue
            short_name = name.replace("NVIDIA GeForce ", "").replace("Laptop GPU", "Laptop").strip()
            gpus.append(
                {
                    "status": "OK",
                    "name": short_name,
                    "util": util,
                    "mem_used": mem_used,
                    "mem_total": mem_total,
                    "mem_pct": mem_pct,
                }
            )
    return gpus or [{"status": "unavailable"}]


def strip_ansi(text: str) -> str:
    out = []
    i = 0
    while i < len(text):
        if text[i] == "\033" and i + 1 < len(text) and text[i + 1] == "[":
            end = text.find("m", i + 2)
            if end != -1:
                i = end + 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def render_snapshot(
        rows: list[dict], warn_pct: float, interval_sec: float, pal: Palette
) -> tuple[str, bool]:
    ts = datetime.now().strftime("%H:%M:%S")
    alert = False

    header = (
        f"{pal.bold}{pal.cyan}SYS MONITOR <3{pal.reset} "
        f"{pal.dim}{ts} (warn>={warn_pct:.0f}%){pal.reset}"
    )
    lines = [header, f"{pal.dim}{'─' * 82}{pal.reset}"]

    for r in rows:
        label = f"{r['path']:<14}"
        if r["status"] != "OK":
            lines.append(f" {label} {pal.red}{r['status']}{pal.reset}")
            continue
        pct = r["used_pct"]
        warn = pct >= warn_pct
        if warn:
            alert = True
        color = pal.level_color(pct, warn_pct)
        badge = f"{pal.yellow}WARN{pal.reset}" if warn else f"{pal.green} OK {pal.reset}"
        bar = f"{color}{make_bar(pct, 10)}{pal.reset}"
        lines.append(
            f" {label} {badge} {bar} {color}{pct:5.1f}%{pal.reset} "
            f"{pal.dim}{format_bytes(r['free'])} free{pal.reset}"
        )

    ram = collect_ram()
    if ram:
        pct = ram["used_pct"]
        warn = pct >= warn_pct
        if warn:
            alert = True
        color = pal.level_color(pct, warn_pct)
        badge = f"{pal.yellow}WARN{pal.reset}" if warn else f"{pal.green} OK {pal.reset}"
        bar = f"{color}{make_bar(pct, 10)}{pal.reset}"
        lines.append(
            f" {'RAM':<14} {badge} {bar} {color}{pct:5.1f}%{pal.reset} "
            f"{pal.dim}{format_bytes(ram['used'])}/{format_bytes(ram['total'])}{pal.reset}"
        )
    else:
        lines.append(f" {'RAM':<14} {pal.red}ERR{pal.reset}")

    for gpu in collect_gpus():
        if gpu.get("status") != "OK":
            lines.append(f" {'GPU':<14} {pal.dim}{gpu['status']}{pal.reset}")
            continue
        util = gpu["util"]
        warn = util >= warn_pct
        if warn:
            alert = True
        color = pal.level_color(util, warn_pct)
        badge = f"{pal.yellow}WARN{pal.reset}" if warn else f"{pal.green} OK {pal.reset}"
        bar = f"{color}{make_bar(util, 10)}{pal.reset}"
        lines.append(
            f" {gpu['name'][:14]:<14} {badge} {bar} {color}{util:5.1f}%{pal.reset} "
            f"{pal.dim}VRAM {gpu['mem_used']:.0f}/{gpu['mem_total']:.0f}MiB{pal.reset}"
        )

    if interval_sec > 0:
        lines.append(f"{pal.dim}{'─' * 82}{pal.reset}")
        lines.append(
            f" {pal.dim}Every {interval_sec / 60:.0f}m  •  [r/Enter] refresh  •  [q] quit{pal.reset}"
        )

    return "\n".join(lines), alert


def clear_screen() -> None:
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def wait_for_action(timeout_sec: float) -> str:
    if not sys.stdin.isatty():
        time.sleep(timeout_sec)
        return "refresh"

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    deadline = time.monotonic() + timeout_sec

    try:
        tty.setcbreak(fd)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "refresh"
            ready, _, _ = select.select([fd], [], [], min(remaining, 0.5))
            if not ready:
                continue
            ch = sys.stdin.read(1).lower()
            if ch in ("r", "\n", "\r"):
                return "refresh"
            if ch == "q":
                return "quit"
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor mounts, RAM, and GPU usage.")
    parser.add_argument("paths", nargs="*", default=list(DEFAULT_PATHS))
    parser.add_argument("--warn", type=float, default=80.0)
    parser.add_argument("--interval", type=float, default=900.0)
    parser.add_argument("--log", type=str, default="")
    parser.add_argument("--no-color", action="store_true")
    args = parser.parse_args()

    use_color = (
            not args.no_color
            and os.environ.get("NO_COLOR") is None
            and sys.stdout.isatty()
    )
    pal = Palette(use_color)

    last_alert = False
    while True:
        rows = collect_usage(args.paths)
        output, alert = render_snapshot(rows, args.warn, args.interval, pal)
        last_alert = alert

        if args.interval > 0:
            clear_screen()
        print(output, flush=True)

        if args.log:
            try:
                with open(args.log, "a", encoding="utf-8") as fh:
                    fh.write(strip_ansi(output) + "\n")
            except OSError as exc:
                print(f"Log write failed ({args.log}): {exc}", file=sys.stderr)

        if args.interval <= 0:
            return 1 if alert else 0

        try:
            action = wait_for_action(args.interval)
        except KeyboardInterrupt:
            print("\nStopped.")
            return 1 if last_alert else 0

        if action == "quit":
            print("\nStopped.")
            return 1 if last_alert else 0


if __name__ == "__main__":
    raise SystemExit(main())
