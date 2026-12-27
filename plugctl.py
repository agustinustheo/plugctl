#!/usr/bin/env python3
"""plugctl - Local-only smart plug CLI and SQLite power logger (Tuya v3.5 and ESPHome)."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    import tinytuya
except ImportError:  # Allows offline unit tests of storage/usage helpers
    tinytuya = None

BACKENDS = ("tuya", "esphome")  # The firmware of a plug; "tuya" is the default

DEFAULT_CONFIG_PATHS = [
    Path.home() / ".config" / "plugctl" / "devices.json",
    Path(__file__).resolve().parent / "devices.json",
]
DEFAULT_USAGE_ENV_PATH = Path.home() / ".config" / "plugctl" / "usage.env"
DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "plugctl" / "power.db"

# Standard Tuya energy-monitoring outlet DP IDs
DP_SWITCH = "1"
DP_COUNTDOWN = "9"
DP_ENERGY_KWH = "17"      # scale 3 (raw / 1000 = kWh)
DP_CURRENT_MA = "18"      # scale 0 (mA)
DP_POWER_W = "19"         # scale 1 (raw / 10 = W)
DP_VOLTAGE_V = "20"       # scale 1 (raw / 10 = V)
DP_FAULT = "26"
DP_RELAY_STATUS = "38"    # "off" | "on" | "memory"
DP_LIGHT_MODE = "39"      # "relay" | "pos" | "none"
DP_CHILD_LOCK = "40"      # bool
DP_OVERCHARGE = "51"      # bool

# Default entity names of an ESPHome plug with the web_server component.
ESPHOME_ENTITIES = {
    "switch": "Power Outlet",
    "power": "Power",
    "current": "Current",
    "voltage": "Voltage",
    "energy": "Energy",
    "led": "LED Mode",
}
# The small web server of a plug drops a connection that comes directly after the last one. The
# system then tries again after 1 to 3 seconds, so a short wait makes a reading much faster.
ESPHOME_PAUSE_S = 0.04

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    device_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    name TEXT NOT NULL,
    is_on INTEGER NOT NULL,
    power_w REAL NOT NULL,
    current_ma INTEGER NOT NULL,
    voltage_v REAL NOT NULL,
    calibrated INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_samples_dev_ts ON samples (device_id, ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples (ts);
"""


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def resolve_config_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_path = os.environ.get("PLUGCTL_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    for p in DEFAULT_CONFIG_PATHS:
        if p.exists():
            return p
    return DEFAULT_CONFIG_PATHS[0]


def resolve_db_path(explicit: str | None, env_cfg: dict[str, str]) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    val = os.environ.get("PLUGCTL_DB") or env_cfg.get("PLUGCTL_DB")
    if val:
        return Path(val).expanduser()
    return DEFAULT_DB_PATH


def load_devices(config_path: Path) -> list[dict[str, Any]]:
    if not config_path.exists():
        print(f"Error: config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        print(f"Error: no devices defined in {config_path}", file=sys.stderr)
        sys.exit(1)
    for index, dev in enumerate(data, start=1):
        if backend(dev) not in BACKENDS:
            print(
                f"Error: plug {index} in {config_path} has the unknown backend "
                f"'{dev['backend']}'. Use one of: {', '.join(BACKENDS)}",
                file=sys.stderr,
            )
            sys.exit(1)
    return data


def save_devices(config_path: Path, devices: list[dict[str, Any]]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(devices, indent=2) + "\n", encoding="utf-8")
    os.chmod(config_path, 0o600)


def normalize_aliases(dev: dict[str, Any], index: int) -> list[str]:
    aliases: list[str] = [str(index), f"plug{index}", f"smartplug-{index}"]
    if dev.get("alias"):
        aliases.append(str(dev["alias"]))
    for extra in dev.get("aliases", []):
        aliases.append(str(extra))
    seen = set()
    out = []
    for a in aliases:
        k = a.lower()
        if k not in seen:
            seen.add(k)
            out.append(a)
    return out


def select_devices(devices: list[dict[str, Any]], target: str | None) -> list[tuple[int, dict[str, Any]]]:
    indexed = list(enumerate(devices, start=1))
    if not target or target.lower() == "all":
        return indexed

    t = target.strip().lower()
    matches: list[tuple[int, dict[str, Any]]] = []
    for idx, dev in indexed:
        candidates = {
            str(idx),
            str(dev.get("name", "")).lower(),
            str(dev.get("id", "")).lower(),
            str(dev.get("ip", "")).lower(),
            str(dev.get("mac", "")).lower(),
            *(a.lower() for a in normalize_aliases(dev, idx)),
        }
        if t in candidates:
            matches.append((idx, dev))

    if not matches:
        for idx, dev in indexed:
            hay = " ".join([
                str(dev.get("name", "")),
                *normalize_aliases(dev, idx),
            ]).lower()
            if t in hay:
                matches.append((idx, dev))

    if not matches:
        avail = ", ".join(
            f"{idx}:{dev.get('alias') or f'plug{idx}'} ({dev.get('name')})"
            for idx, dev in indexed
        )
        print(f"Error: unknown plug '{target}'. Available: {avail}", file=sys.stderr)
        sys.exit(2)
    return matches


def make_client(dev: dict[str, Any], timeout: float):
    if tinytuya is None:
        raise RuntimeError("tinytuya is not installed")
    client = tinytuya.OutletDevice(
        dev_id=dev["id"],
        address=dev["ip"],
        local_key=dev["key"],
        version=float(dev.get("version", 3.5)),
    )
    client.set_socketTimeout(timeout)
    client.set_socketRetryLimit(1)
    return client


def backend(dev: dict[str, Any]) -> str:
    return str(dev.get("backend", "tuya")).lower()


def is_calibrated(dev: dict[str, Any]) -> bool:
    """False when the meter of the plug is not calibrated (devices.json "calibrated": false)."""
    return bool(dev.get("calibrated", True))


def esphome_request(dev: dict[str, Any], kind: str, entity: str, action: str | None, timeout: float) -> dict[str, Any]:
    """GET (action None) or POST one entity of the ESPHome web_server REST API."""
    path = f"/{kind}/{urllib.parse.quote(entity)}"
    if action:
        path += f"/{action}"
    req = urllib.request.Request(
        f"http://{dev['ip']}{path}",
        method="POST" if action else "GET",
        data=b"" if action else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    finally:
        time.sleep(ESPHOME_PAUSE_S)
    return json.loads(body) if body.strip() else {}


def esphome_status(dev: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Read an ESPHome plug and return the same raw shape as a Tuya status: {"dps": {...}}."""
    names = {**ESPHOME_ENTITIES, **dev.get("entities", {})}
    get = lambda kind, key: esphome_request(dev, kind, names[key], None, timeout).get("value")
    try:
        led = get("select", "led")
    except urllib.error.HTTPError:
        led = ""
    values = {key: get("sensor", key) for key in ("power", "current", "voltage", "energy")}
    # After a restart the meter has no reading yet: the value is missing or NaN.
    # Report an error, so that no false 0 W sample goes into the database.
    missing = [k for k, v in values.items() if not isinstance(v, (int, float)) or v != v]
    if missing:
        return {"Error": f"ESPHome sensors have no reading yet: {', '.join(missing)}"}
    return {
        "dps": {
            DP_SWITCH: bool(get("switch", "switch")),
            DP_POWER_W: round(values["power"] * 10),
            DP_CURRENT_MA: round(values["current"] * 1000),
            DP_VOLTAGE_V: round(values["voltage"] * 10),
            DP_ENERGY_KWH: round(values["energy"]),  # Wh = kWh scale 3
            DP_LIGHT_MODE: led or "",
        }
    }


def esphome_call(fn) -> dict[str, Any]:
    """Run an ESPHome request and turn a network or JSON error into a Tuya-style error."""
    try:
        return fn()
    except (OSError, ValueError) as exc:
        return {"Error": f"ESPHome request failed: {exc}"}


def esphome_switch(dev: dict[str, Any], action: str, timeout: float) -> dict[str, Any]:
    """POST turn_on or turn_off to the relay, then read the plug again."""
    names = {**ESPHOME_ENTITIES, **dev.get("entities", {})}
    esphome_request(dev, "switch", names["switch"], action, timeout)
    return esphome_status(dev, timeout)


def with_retry(fn, retries: int = 3, delay: float = 0.35):
    last_err: Any = None
    for attempt in range(1, retries + 1):
        try:
            res = fn()
            if isinstance(res, dict) and "Error" in res:
                last_err = res
                if attempt < retries:
                    time.sleep(delay * attempt)
                    continue
                return res
            return res
        except Exception as exc:
            last_err = {"Error": str(exc)}
            if attempt < retries:
                time.sleep(delay * attempt)
    return last_err


def parse_status(idx: int, dev: dict[str, Any], raw: Any) -> dict[str, Any]:
    alias = dev.get("alias") or f"plug{idx}"
    base = {
        "index": idx,
        "alias": alias,
        "name": dev.get("name", alias),
        "id": dev["id"],
        "ip": dev["ip"],
        "mac": dev.get("mac", ""),
        "backend": backend(dev),
        "calibrated": is_calibrated(dev),
    }
    if not isinstance(raw, dict) or "dps" not in raw:
        base["ok"] = False
        base["error"] = raw.get("Error", str(raw)) if isinstance(raw, dict) else str(raw)
        return base

    dps = raw["dps"]
    base.update({
        "ok": True,
        "on": bool(dps.get(DP_SWITCH, False)),
        "power_w": round(dps.get(DP_POWER_W, 0) / 10.0, 1),
        "current_ma": int(dps.get(DP_CURRENT_MA, 0)),
        "voltage_v": round(dps.get(DP_VOLTAGE_V, 0) / 10.0, 1),
        "energy_kwh": round(dps.get(DP_ENERGY_KWH, 0) / 1000.0, 3),
        "countdown_s": int(dps.get(DP_COUNTDOWN, 0)),
        "power_on_state": dps.get(DP_RELAY_STATUS, ""),
        "led_mode": dps.get(DP_LIGHT_MODE, ""),
        "child_lock": bool(dps.get(DP_CHILD_LOCK, False)),
        "overcharge_switch": bool(dps.get(DP_OVERCHARGE, False)),
        "fault": int(dps.get(DP_FAULT, 0)),
    })
    return base


def query_one(idx: int, dev: dict[str, Any], timeout: float, retries: int) -> dict[str, Any]:
    def _call():
        if backend(dev) == "esphome":
            return esphome_call(lambda: esphome_status(dev, timeout))
        client = make_client(dev, timeout)
        return client.status()

    raw = with_retry(_call, retries=retries)
    return parse_status(idx, dev, raw)


def set_dps_one(
    idx: int,
    dev: dict[str, Any],
    payload: dict[str, Any],
    timeout: float,
    retries: int,
) -> dict[str, Any]:
    def _call():
        if backend(dev) == "esphome":
            if set(payload) != {DP_SWITCH}:
                return {"Error": "countdown and config work only with Tuya firmware, and this plug has ESPHome"}
            action = "turn_on" if payload[DP_SWITCH] else "turn_off"
            return esphome_call(lambda: esphome_switch(dev, action, timeout))
        client = make_client(dev, timeout)
        res = client.set_multiple_values(payload) if len(payload) > 1 else client.set_value(
            next(iter(payload.keys())), next(iter(payload.values()))
        )
        if isinstance(res, dict) and "Error" in res:
            return res
        return client.status()

    raw = with_retry(_call, retries=retries)
    return parse_status(idx, dev, raw)


def toggle_one(idx: int, dev: dict[str, Any], timeout: float, retries: int) -> dict[str, Any]:
    """Read the plug, then set the opposite state. A retry sets the same state again, so that a
    lost answer cannot switch the plug two times."""
    row = query_one(idx, dev, timeout, retries)
    if not row["ok"]:
        return row
    return set_dps_one(idx, dev, {DP_SWITCH: not row["on"]}, timeout, retries)


def run_parallel(items: list[tuple[int, dict[str, Any]]], worker) -> list[dict[str, Any]]:
    if len(items) == 1:
        idx, dev = items[0]
        return [worker(idx, dev)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        futs = [pool.submit(worker, idx, dev) for idx, dev in items]
        return [f.result() for f in futs]


# --- SQLite power history & usage computation ---

def open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(SCHEMA_SQL)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(samples)")}
    if "calibrated" not in cols:
        conn.execute("ALTER TABLE samples ADD COLUMN calibrated INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    return conn


def insert_samples(db_path: Path, rows: list[dict[str, Any]], ts: float | None = None) -> int:
    stamp = time.time() if ts is None else ts
    ok_rows = [r for r in rows if r.get("ok")]
    if not ok_rows:
        return 0
    conn = open_db(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO samples (ts, device_id, alias, name, is_on, power_w, current_ma, voltage_v, calibrated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    stamp,
                    r["id"],
                    r["alias"],
                    r["name"],
                    1 if r["on"] else 0,
                    float(r["power_w"]),
                    int(r["current_ma"]),
                    float(r["voltage_v"]),
                    1 if r.get("calibrated", True) else 0,
                )
                for r in ok_rows
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return len(ok_rows)


def parse_duration(spec: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*", spec.lower())
    if not m:
        raise ValueError(f"Invalid duration '{spec}'. Use e.g. 30m, 1h, 24h, 7d, 4w.")
    amount = float(m.group(1))
    unit = m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
    return amount * mult


def parse_iso_timestamp(text: str, end_of_day: bool = False) -> float:
    s = text.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        base = dt.datetime.fromisoformat(s)
        if end_of_day:
            base = base + dt.timedelta(days=1)
        return base.astimezone().timestamp()
    parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def compute_window(
    last: str | None,
    today: bool,
    from_str: str | None,
    to_str: str | None,
    now: float | None = None,
) -> tuple[float, float]:
    end_ts = time.time() if now is None else now
    if to_str:
        end_ts = parse_iso_timestamp(to_str, end_of_day=True)

    if from_str:
        start_ts = parse_iso_timestamp(from_str, end_of_day=False)
    elif today:
        local_now = dt.datetime.fromtimestamp(end_ts).astimezone()
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_ts = midnight.timestamp()
    else:
        start_ts = end_ts - parse_duration(last or "24h")

    if start_ts >= end_ts:
        raise ValueError("Start time must be earlier than end time.")
    return start_ts, end_ts


def summarize_device_samples(
    idx: int,
    dev: dict[str, Any],
    samples: list[tuple[float, int, float, int, float]],
    max_gap_s: float = 180.0,
    rate: float | None = None,
    currency: str = "",
) -> dict[str, Any]:
    alias = dev.get("alias") or f"plug{idx}"
    base: dict[str, Any] = {
        "index": idx,
        "alias": alias,
        "name": dev.get("name", alias),
        "id": dev["id"],
        "samples": len(samples),
        "kwh": 0.0,
        "avg_w": 0.0,
        "min_w": 0.0,
        "max_w": 0.0,
        "avg_v": 0.0,
        "on_seconds": 0.0,
        "covered_seconds": 0.0,
        "first_ts": samples[0][0] if samples else None,
        "last_ts": samples[-1][0] if samples else None,
    }
    if not samples:
        if rate is not None:
            base["cost"] = 0.0
            base["currency"] = currency
        return base

    powers = [s[2] for s in samples]
    volts = [s[4] for s in samples]
    wh = 0.0
    covered = 0.0
    on_s = 0.0

    for (t0, on0, w0, _, _), (t1, on1, w1, _, _) in zip(samples, samples[1:]):
        delta = t1 - t0
        if 0 < delta <= max_gap_s:
            wh += ((w0 + w1) / 2.0) * (delta / 3600.0)
            covered += delta
            if on0 and on1:
                on_s += delta
            elif on0 or on1:
                on_s += delta / 2.0

    kwh = wh / 1000.0
    avg_w = (wh / (covered / 3600.0)) if covered > 0 else (sum(powers) / len(powers))
    base.update({
        "kwh": round(kwh, 4),
        "avg_w": round(avg_w, 2),
        "min_w": round(min(powers), 1),
        "max_w": round(max(powers), 1),
        "avg_v": round(sum(volts) / len(volts), 1),
        "on_seconds": round(on_s, 1),
        "covered_seconds": round(covered, 1),
    })
    if rate is not None:
        base["cost"] = round(kwh * rate, 2)
        base["currency"] = currency
    return base


def query_usage_local(
    db_path: Path,
    targets: list[tuple[int, dict[str, Any]]],
    start_ts: float,
    end_ts: float,
    max_gap_s: float = 180.0,
    rate: float | None = None,
    currency: str = "",
) -> dict[str, Any]:
    if not db_path.exists():
        raise FileNotFoundError(f"Power history database not found: {db_path}")

    conn = open_db(db_path)
    results = []
    try:
        for idx, dev in targets:
            cur = conn.execute(
                """
                SELECT ts, is_on, power_w, current_ma, voltage_v
                FROM samples
                WHERE device_id = ? AND ts >= ? AND ts <= ?
                ORDER BY ts ASC
                """,
                (dev["id"], start_ts, end_ts),
            )
            samples = cur.fetchall()
            summary = summarize_device_samples(idx, dev, samples, max_gap_s=max_gap_s, rate=rate, currency=currency)
            summary["uncalibrated_samples"] = conn.execute(
                "SELECT COUNT(*) FROM samples WHERE device_id = ? AND ts >= ? AND ts <= ? AND calibrated = 0",
                (dev["id"], start_ts, end_ts),
            ).fetchone()[0]
            results.append(summary)
    finally:
        conn.close()

    return {
        "source": socket.gethostname(),
        "db": str(db_path),
        "start_ts": start_ts,
        "end_ts": end_ts,
        "devices": results,
    }


def query_usage_remote(hosts: list[str], forward_args: list[str]) -> dict[str, Any]:
    errors = []
    for host in hosts:
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            host,
            "~/.local/bin/plugctl",
            "usage",
            "--local",
            "--json",
            *forward_args,
        ]
        proc = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            data["via_host"] = host
            return data
        err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        errors.append(f"{host}: {err_msg}")
    raise RuntimeError("Could not read usage from any remote host: " + "; ".join(errors))


def format_duration_short(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


def format_cost(amount: float, currency: str) -> str:
    cur = currency.strip()
    if cur.upper() in {"VND", "IDR", "JPY", "KRW"}:
        return f"{amount:,.0f} {cur}".strip()
    return f"{cur} {amount:,.2f}".strip()


def print_usage_report(report: dict[str, Any]) -> None:
    start_s = dt.datetime.fromtimestamp(report["start_ts"]).astimezone().strftime("%Y-%m-%d %H:%M")
    end_s = dt.datetime.fromtimestamp(report["end_ts"]).astimezone().strftime("%Y-%m-%d %H:%M")
    src = report.get("via_host") or report.get("source") or "local"
    print(f"Usage window: {start_s} -> {end_s}  (source: {src})\n")

    devs = report.get("devices", [])
    show_cost = any("cost" in d for d in devs)
    headers = ["#", "Alias", "Name", "Energy", "Avg W", "Min/Max W", "ON Time", "Covered", "Samples"]
    if show_cost:
        headers.append("Est. Cost")

    body = []
    total_kwh = 0.0
    total_cost = 0.0
    currency = ""
    uncalibrated = False
    for d in devs:
        total_kwh += d["kwh"]
        mark = ""
        if d.get("uncalibrated_samples"):
            mark = " *"
            uncalibrated = True
        row = [
            str(d["index"]),
            d["alias"] + mark,
            d["name"],
            f"{d['kwh']:.4f} kWh",
            f"{d['avg_w']:.1f} W",
            f"{d['min_w']:.1f}/{d['max_w']:.1f} W",
            format_duration_short(d["on_seconds"]),
            format_duration_short(d["covered_seconds"]),
            str(d["samples"]),
        ]
        if show_cost:
            currency = d.get("currency", "")
            total_cost += float(d.get("cost", 0.0))
            row.append(format_cost(float(d["cost"]), currency))
        body.append(row)

    widths = [len(h) for h in headers]
    for r in body:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))

    def fmt(r):
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r))

    print(fmt(headers))
    print("  ".join("-" * w for w in widths))
    for r in body:
        print(fmt(r))

    if len(devs) > 1:
        summary = f"\nTotal: {total_kwh:.4f} kWh"
        if show_cost:
            summary += f"  ({format_cost(total_cost, currency)})"
        print(summary)
    if uncalibrated:
        print("\n* Some readings in this window come from an uncalibrated meter.")


# --- Status / list / config display ---

def print_table(rows: list[dict[str, Any]]) -> None:
    headers = ["#", "Alias", "Name", "IP", "State", "Power", "Current", "Voltage", "Power-On", "LED", "Lock"]
    body = []
    uncalibrated = False
    for r in rows:
        if not r.get("ok"):
            body.append([
                str(r["index"]),
                r["alias"],
                r["name"],
                r["ip"],
                "ERR",
                "-",
                "-",
                "-",
                "-",
                "-",
                r.get("error", "unreachable"),
            ])
        else:
            state = "ON" if r["on"] else "OFF"
            if r["countdown_s"] > 0:
                state += f" ({r['countdown_s']}s)"
            mark = ""
            if not r.get("calibrated", True):
                mark = " *"
                uncalibrated = True
            body.append([
                str(r["index"]),
                r["alias"] + mark,
                r["name"],
                r["ip"],
                state,
                f"{r['power_w']:.1f} W",
                f"{r['current_ma']} mA",
                f"{r['voltage_v']:.1f} V",
                str(r["power_on_state"]),
                str(r["led_mode"]),
                "-" if r.get("backend") == "esphome" else ("on" if r["child_lock"] else "off"),
            ])

    widths = [len(h) for h in headers]
    for row in body:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt(row):
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))

    print(fmt(headers))
    print("  ".join("-" * w for w in widths))
    for row in body:
        print(fmt(row))
    if uncalibrated:
        print("\n* Uncalibrated meter: power, current and voltage are not exact.")


def cmd_list(devices: list[dict[str, Any]], as_json: bool) -> int:
    safe = [
        {
            "index": idx,
            "alias": dev.get("alias") or f"plug{idx}",
            "name": dev.get("name", ""),
            "ip": dev.get("ip", ""),
            "mac": dev.get("mac", ""),
            "id": dev.get("id", ""),
            "backend": backend(dev),
            "version": dev.get("version", "3.5") if backend(dev) == "tuya" else "",
            "calibrated": is_calibrated(dev),
        }
        for idx, dev in enumerate(devices, start=1)
    ]
    if as_json:
        print(json.dumps(safe, indent=2))
        return 0
    headers = ["#", "Alias", "Name", "IP", "MAC", "Device ID", "Backend"]
    rows = [[str(d["index"]), d["alias"], d["name"], d["ip"], d["mac"], d["id"], d["backend"]] for d in safe]
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(r[i].ljust(widths[i]) for i in range(len(headers))))
    return 0


def cmd_rename(config_path: Path, devices: list[dict[str, Any]], target: str, new_name: str, alias: str | None) -> int:
    matches = select_devices(devices, target)
    if len(matches) != 1:
        print("Error: rename requires a single plug target.", file=sys.stderr)
        return 2
    idx, dev = matches[0]
    dev["name"] = new_name
    if alias:
        dev["alias"] = alias
    save_devices(config_path, devices)
    print(f"Updated plug #{idx}: name='{dev['name']}', alias='{dev.get('alias') or f'plug{idx}'}' ({dev['ip']})")
    return 0


def cmd_daemon(
    targets: list[tuple[int, dict[str, Any]]],
    db_path: Path,
    interval: float,
    offset: float,
    timeout: float,
    retries: int,
) -> int:
    if interval < 5.0:
        print("Error: --interval must be at least 5 seconds.", file=sys.stderr)
        return 2

    running = True

    def _stop(signum, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    open_db(db_path).close()
    print(
        f"plugctl daemon started: db={db_path} interval={interval:.0f}s offset={offset:.0f}s plugs={len(targets)}",
        flush=True,
    )

    # Record one immediate sample on startup, then align to wall clock
    while running:
        rows = run_parallel(targets, lambda i, d: query_one(i, d, timeout, retries))
        written = insert_samples(db_path, rows)
        failed = [r["alias"] for r in rows if not r.get("ok")]
        if failed:
            print(f"[{time.strftime('%H:%M:%S')}] recorded {written}/{len(rows)}; errors: {', '.join(failed)}", file=sys.stderr, flush=True)

        now = time.time()
        slot = int((now - offset) // interval) + 1
        next_run = slot * interval + offset
        sleep_for = max(1.0, next_run - now)
        end_wait = time.monotonic() + sleep_for
        while running and time.monotonic() < end_wait:
            time.sleep(min(0.5, end_wait - time.monotonic()))

    print("plugctl daemon stopped.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plugctl",
        description="Local-only offline CLI and SQLite power logger for Tuya v3.5 and ESPHome smart plugs.",
    )
    parser.add_argument("--config", help="Path to devices.json (default: ~/.config/plugctl/devices.json)")
    parser.add_argument("--timeout", type=float, default=4.0, help="Per-attempt socket timeout in seconds (default: 4.0)")
    parser.add_argument("--retries", type=int, default=3, help="Retry attempts on transient errors (default: 3)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List configured plugs (offline, no network)")
    p_list.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser("status", help="Read live state and power draw")
    p_status.add_argument("target", nargs="?", default="all", help="Plug index, alias, name, IP, or 'all'")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_on = sub.add_parser("on", help="Turn plug(s) ON")
    p_on.add_argument("target", help="Plug index, alias, name, IP, or 'all'")
    p_on.add_argument("--json", action="store_true", dest="as_json")

    p_off = sub.add_parser("off", help="Turn plug(s) OFF")
    p_off.add_argument("target", help="Plug index, alias, name, IP, or 'all'")
    p_off.add_argument("--json", action="store_true", dest="as_json")

    p_toggle = sub.add_parser("toggle", help="Toggle plug(s) ON/OFF")
    p_toggle.add_argument("target", help="Plug index, alias, name, IP, or 'all'")
    p_toggle.add_argument("--json", action="store_true", dest="as_json")

    p_cd = sub.add_parser("countdown", help="Set hardware countdown timer in seconds, 0 cancels (Tuya firmware only)")
    p_cd.add_argument("target", help="Plug index, alias, name, IP, or 'all'")
    p_cd.add_argument("seconds", type=int, help="Seconds (0 to 86400)")
    p_cd.add_argument("--json", action="store_true", dest="as_json")

    p_cfg = sub.add_parser("config", help="Configure plug hardware settings (Tuya firmware only)")
    p_cfg.add_argument("target", help="Plug index, alias, name, IP, or 'all'")
    p_cfg.add_argument("--power-on", choices=["off", "on", "memory"], help="Relay state after power outage")
    p_cfg.add_argument("--led", choices=["relay", "pos", "none"], help="Indicator LED mode")
    p_cfg.add_argument("--child-lock", choices=["on", "off"], help="Lock/unlock physical button")
    p_cfg.add_argument("--overcharge", choices=["on", "off"], help="Auto-cutoff overcharge switch")
    p_cfg.add_argument("--json", action="store_true", dest="as_json")

    p_watch = sub.add_parser("watch", help="Live-refreshing power & status monitor")
    p_watch.add_argument("target", nargs="?", default="all", help="Plug index, alias, name, IP, or 'all'")
    p_watch.add_argument("-i", "--interval", type=float, default=2.0, help="Refresh interval in seconds (default: 2.0)")

    p_rename = sub.add_parser("rename", help="Rename a plug and/or set its short alias locally")
    p_rename.add_argument("target", help="Plug index, alias, name, or IP")
    p_rename.add_argument("name", help="New display name")
    p_rename.add_argument("--alias", help="Short CLI alias (e.g. desk, lamp, macmini)")

    p_rec = sub.add_parser("record", help="Poll plug(s) once and append sample to SQLite power DB")
    p_rec.add_argument("target", nargs="?", default="all", help="Plug index, alias, name, IP, or 'all'")
    p_rec.add_argument("--db", help="SQLite DB path (default: ~/.local/share/plugctl/power.db)")
    p_rec.add_argument("--json", action="store_true", dest="as_json")

    p_daemon = sub.add_parser("daemon", help="Continuously poll plug(s) into SQLite power DB")
    p_daemon.add_argument("target", nargs="?", default="all", help="Plug index, alias, name, IP, or 'all'")
    p_daemon.add_argument("--interval", type=float, default=30.0, help="Poll interval in seconds (default: 30)")
    p_daemon.add_argument("--offset", type=float, default=0.0, help="Wall-clock stagger offset in seconds (default: 0)")
    p_daemon.add_argument("--db", help="SQLite DB path (default: ~/.local/share/plugctl/power.db)")

    p_usage = sub.add_parser("usage", help="Report energy usage (kWh, W, ON time) over a time window")
    p_usage.add_argument("target", nargs="?", default="all", help="Plug index, alias, name, IP, or 'all'")
    p_usage.add_argument("--last", help="Lookback window (e.g. 30m, 1h, 24h, 7d; default: 24h)")
    p_usage.add_argument("--today", action="store_true", help="From local midnight to now")
    p_usage.add_argument("--from", dest="from_str", help="Start ISO date/timestamp (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)")
    p_usage.add_argument("--to", dest="to_str", help="End ISO date/timestamp")
    p_usage.add_argument("--max-gap", type=float, default=180.0, help="Max gap between samples to integrate (default: 180s)")
    p_usage.add_argument("--rate", type=float, help="Price per kWh for cost estimate")
    p_usage.add_argument("--currency", help="Currency label for cost estimate (e.g. IDR, USD)")
    p_usage.add_argument("--db", help="Local SQLite DB path")
    p_usage.add_argument("--remote", help="Comma-separated SSH host fallback list (e.g. host1,host2)")
    p_usage.add_argument("--local", action="store_true", help="Force reading local SQLite DB only")
    p_usage.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = resolve_config_path(args.config)
    env_cfg = load_env_file(DEFAULT_USAGE_ENV_PATH)

    if args.command == "usage":
        db_path = resolve_db_path(args.db, env_cfg)
        rate = args.rate
        if rate is None:
            raw_rate = os.environ.get("PLUGCTL_RATE") or env_cfg.get("PLUGCTL_RATE")
            if raw_rate:
                rate = float(raw_rate)
        currency = args.currency or os.environ.get("PLUGCTL_CURRENCY") or env_cfg.get("PLUGCTL_CURRENCY") or ""
        remote_spec = args.remote or os.environ.get("PLUGCTL_USAGE_HOSTS") or env_cfg.get("PLUGCTL_USAGE_HOSTS") or ""
        remote_hosts = [h.strip() for h in remote_spec.split(",") if h.strip()]

        use_remote = bool(args.remote) or (not args.local and not db_path.exists() and bool(remote_hosts))
        try:
            if use_remote:
                fwd = [args.target]
                if args.last:
                    fwd += ["--last", args.last]
                if args.today:
                    fwd.append("--today")
                if args.from_str:
                    fwd += ["--from", args.from_str]
                if args.to_str:
                    fwd += ["--to", args.to_str]
                if args.max_gap != 180.0:
                    fwd += ["--max-gap", str(args.max_gap)]
                if rate is not None:
                    fwd += ["--rate", str(rate)]
                if currency:
                    fwd += ["--currency", currency]
                report = query_usage_remote(remote_hosts, fwd)
            else:
                devices = load_devices(config_path)
                targets = select_devices(devices, args.target)
                start_ts, end_ts = compute_window(args.last, args.today, args.from_str, args.to_str)
                report = query_usage_local(
                    db_path, targets, start_ts, end_ts,
                    max_gap_s=args.max_gap, rate=rate, currency=currency,
                )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print_usage_report(report)
        return 0

    devices = load_devices(config_path)

    if args.command == "list":
        return cmd_list(devices, args.as_json)

    if args.command == "rename":
        return cmd_rename(config_path, devices, args.target, args.name, args.alias)

    targets = select_devices(devices, getattr(args, "target", "all"))

    if args.command == "record":
        db_path = resolve_db_path(args.db, env_cfg)
        rows = run_parallel(targets, lambda i, d: query_one(i, d, args.timeout, args.retries))
        written = insert_samples(db_path, rows)
        if args.as_json:
            print(json.dumps({"db": str(db_path), "written": written, "devices": rows}, indent=2))
        else:
            print_table(rows)
            print(f"\nRecorded {written}/{len(rows)} sample(s) to {db_path}")
        return 0 if all(r.get("ok") for r in rows) else 1

    if args.command == "daemon":
        db_path = resolve_db_path(args.db, env_cfg)
        return cmd_daemon(targets, db_path, args.interval, args.offset, args.timeout, args.retries)

    if args.command == "status":
        rows = run_parallel(targets, lambda i, d: query_one(i, d, args.timeout, args.retries))
    elif args.command == "on":
        rows = run_parallel(targets, lambda i, d: set_dps_one(i, d, {DP_SWITCH: True}, args.timeout, args.retries))
    elif args.command == "off":
        rows = run_parallel(targets, lambda i, d: set_dps_one(i, d, {DP_SWITCH: False}, args.timeout, args.retries))
    elif args.command == "toggle":
        rows = run_parallel(targets, lambda i, d: toggle_one(i, d, args.timeout, args.retries))
    elif args.command == "countdown":
        if not 0 <= args.seconds <= 86400:
            print("Error: seconds must be between 0 and 86400", file=sys.stderr)
            return 2
        rows = run_parallel(targets, lambda i, d: set_dps_one(i, d, {DP_COUNTDOWN: args.seconds}, args.timeout, args.retries))
    elif args.command == "config":
        payload: dict[str, Any] = {}
        if args.power_on is not None:
            payload[DP_RELAY_STATUS] = args.power_on
        if args.led is not None:
            payload[DP_LIGHT_MODE] = args.led
        if args.child_lock is not None:
            payload[DP_CHILD_LOCK] = args.child_lock == "on"
        if args.overcharge is not None:
            payload[DP_OVERCHARGE] = args.overcharge == "on"
        if not payload:
            print("Error: specify at least one of --power-on, --led, --child-lock, --overcharge", file=sys.stderr)
            return 2
        rows = run_parallel(targets, lambda i, d: set_dps_one(i, d, payload, args.timeout, args.retries))
    elif args.command == "watch":
        try:
            while True:
                rows = run_parallel(targets, lambda i, d: query_one(i, d, args.timeout, args.retries))
                if sys.stdout.isatty():
                    print("\033[2J\033[H", end="")
                print(f"plugctl watch  ({time.strftime('%H:%M:%S')})  — Ctrl+C to quit\n")
                print_table(rows)
                sys.stdout.flush()
                time.sleep(max(0.5, args.interval))
        except KeyboardInterrupt:
            return 0
    else:
        parser.print_help()
        return 2

    if args.as_json:
        print(json.dumps(rows, indent=2))
    else:
        print_table(rows)

    return 0 if all(r.get("ok") for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
