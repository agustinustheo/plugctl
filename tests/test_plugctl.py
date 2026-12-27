"""Unit tests for plugctl without network access."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import plugctl  # noqa: E402


SAMPLE_DEVICES = [
    {
        "alias": "plug1",
        "name": "Desk Plug",
        "id": "dev-id-1",
        "key": "0123456789abcdef",
        "mac": "00:00:00:00:00:01",
        "ip": "192.0.2.10",
        "version": "3.5",
    },
    {
        "alias": "plug2",
        "name": "Server Plug",
        "id": "dev-id-2",
        "key": "fedcba9876543210",
        "mac": "00:00:00:00:00:02",
        "ip": "192.0.2.11",
        "version": "3.5",
    },
]


class PlugctlTests(unittest.TestCase):
    def test_select_devices_matches_index_alias_name_ip_and_all(self):
        self.assertEqual(len(plugctl.select_devices(SAMPLE_DEVICES, "all")), 2)
        self.assertEqual(plugctl.select_devices(SAMPLE_DEVICES, "1")[0][1]["id"], "dev-id-1")
        self.assertEqual(plugctl.select_devices(SAMPLE_DEVICES, "plug2")[0][1]["id"], "dev-id-2")
        self.assertEqual(plugctl.select_devices(SAMPLE_DEVICES, "Desk Plug")[0][1]["id"], "dev-id-1")
        self.assertEqual(plugctl.select_devices(SAMPLE_DEVICES, "192.0.2.11")[0][1]["id"], "dev-id-2")
        self.assertEqual(plugctl.select_devices(SAMPLE_DEVICES, "server")[0][1]["id"], "dev-id-2")

    def test_parse_status_scales_dps_correctly(self):
        raw = {
            "dps": {
                "1": True,
                "9": 120,
                "17": 250,
                "18": 150,
                "19": 345,
                "20": 2215,
                "26": 0,
                "38": "memory",
                "39": "relay",
                "40": False,
                "51": False,
            }
        }
        parsed = plugctl.parse_status(1, SAMPLE_DEVICES[0], raw)
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["on"])
        self.assertEqual(parsed["power_w"], 34.5)
        self.assertEqual(parsed["current_ma"], 150)
        self.assertEqual(parsed["voltage_v"], 221.5)
        self.assertEqual(parsed["energy_kwh"], 0.25)
        self.assertEqual(parsed["countdown_s"], 120)
        self.assertEqual(parsed["power_on_state"], "memory")

    def test_parse_duration(self):
        self.assertEqual(plugctl.parse_duration("30m"), 1800.0)
        self.assertEqual(plugctl.parse_duration("2h"), 7200.0)
        self.assertEqual(plugctl.parse_duration("7d"), 604800.0)
        with self.assertRaises(ValueError):
            plugctl.parse_duration("bad")

    def test_sqlite_record_and_usage_integration_with_gap_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "power.db"
            t0 = 1_700_000_000.0
            # Constant 100 W for 1 hour in 60s steps -> 0.1000 kWh
            for step in range(61):
                plugctl.insert_samples(
                    db,
                    [
                        {
                            "ok": True,
                            "id": "dev-id-1",
                            "alias": "plug1",
                            "name": "Desk Plug",
                            "on": True,
                            "power_w": 100.0,
                            "current_ma": 450,
                            "voltage_v": 220.0,
                        }
                    ],
                    ts=t0 + step * 60.0,
                )
            # Add a sample 2 hours later (gap > max_gap_s=180) so it must not inflate kWh
            plugctl.insert_samples(
                db,
                [
                    {
                        "ok": True,
                        "id": "dev-id-1",
                        "alias": "plug1",
                        "name": "Desk Plug",
                        "on": True,
                        "power_w": 100.0,
                        "current_ma": 450,
                        "voltage_v": 220.0,
                    }
                ],
                ts=t0 + 10800.0,
            )

            report = plugctl.query_usage_local(
                db,
                [(1, SAMPLE_DEVICES[0])],
                start_ts=t0,
                end_ts=t0 + 11000.0,
                max_gap_s=180.0,
                rate=1500.0,
                currency="IDR",
            )
            dev = report["devices"][0]
            self.assertEqual(dev["samples"], 62)
            self.assertAlmostEqual(dev["kwh"], 0.1, places=4)
            self.assertAlmostEqual(dev["avg_w"], 100.0, places=2)
            self.assertEqual(dev["covered_seconds"], 3600.0)
            self.assertEqual(dev["on_seconds"], 3600.0)
            self.assertAlmostEqual(dev["cost"], 150.0, places=2)
            self.assertEqual(dev["currency"], "IDR")

    def test_list_never_exposes_local_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "devices.json"
            plugctl.save_devices(cfg, SAMPLE_DEVICES)
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = plugctl.main(["--config", str(cfg), "list", "--json"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn("0123456789abcdef", out)
            self.assertNotIn("fedcba9876543210", out)
            parsed = json.loads(out)
            self.assertEqual(len(parsed), 2)


class FakeTuyaPlug:
    """Answers like tinytuya.OutletDevice for one plug with Tuya firmware."""

    dps = {}
    made = []
    lost_answers = 0

    def __init__(self, **options):
        self.made.append(options)

    def set_socketTimeout(self, seconds):
        pass

    def set_socketRetryLimit(self, limit):
        pass

    def status(self):
        return {"dps": dict(self.dps)}

    def set_value(self, dp, value):
        return self.set_multiple_values({dp: value})

    def set_multiple_values(self, values):
        self.dps.update(values)
        if FakeTuyaPlug.lost_answers:
            FakeTuyaPlug.lost_answers -= 1
            return {"Error": "Timeout Waiting for Device"}
        return {"dps": values}


class TuyaTests(unittest.TestCase):
    def setUp(self):
        FakeTuyaPlug.dps = {"1": True, "9": 0, "17": 1234, "18": 145, "19": 325, "20": 2204, "38": "memory", "39": "relay"}
        FakeTuyaPlug.made = []
        FakeTuyaPlug.lost_answers = 0
        patch = mock.patch.object(plugctl, "tinytuya", types.SimpleNamespace(OutletDevice=FakeTuyaPlug))
        patch.start()
        self.addCleanup(patch.stop)
        self.dev = SAMPLE_DEVICES[0]

    def test_a_plug_without_a_backend_is_read_with_the_tuya_protocol(self):
        self.assertNotIn("backend", self.dev)
        row = plugctl.query_one(1, self.dev, timeout=1.0, retries=1)
        self.assertEqual(FakeTuyaPlug.made, [
            {"dev_id": "dev-id-1", "address": "192.0.2.10", "local_key": "0123456789abcdef", "version": 3.5},
        ])
        self.assertEqual((row["backend"], row["ok"], row["on"]), ("tuya", True, True))
        self.assertEqual((row["power_w"], row["current_ma"], row["voltage_v"], row["energy_kwh"]), (32.5, 145, 220.4, 1.234))

    def test_off_on_and_toggle_change_the_relay(self):
        self.assertFalse(plugctl.set_dps_one(1, self.dev, {plugctl.DP_SWITCH: False}, 1.0, 1)["on"])
        self.assertTrue(plugctl.set_dps_one(1, self.dev, {plugctl.DP_SWITCH: True}, 1.0, 1)["on"])
        self.assertFalse(plugctl.toggle_one(1, self.dev, 1.0, 1)["on"])

    def test_toggle_switches_one_time_when_the_first_answer_is_lost(self):
        FakeTuyaPlug.lost_answers = 1
        self.assertFalse(plugctl.toggle_one(1, self.dev, 1.0, 3)["on"])

    def test_countdown_and_config_reach_the_plug(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            path.write_text(json.dumps([self.dev]))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(plugctl.main(["--config", str(path), "countdown", "plug1", "60"]), 0)
                self.assertEqual(plugctl.main([
                    "--config", str(path), "config", "plug1", "--power-on", "off", "--led", "none", "--child-lock", "on",
                ]), 0)
        self.assertEqual([FakeTuyaPlug.dps[k] for k in ("9", "38", "39", "40")], [60, "off", "none", True])


class ConfigTests(unittest.TestCase):
    def test_an_unknown_backend_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            path.write_text(json.dumps([{**SAMPLE_DEVICES[0], "backend": "esphom"}]))
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit):
                plugctl.load_devices(path)
        self.assertIn("unknown backend 'esphom'", errors.getvalue())

    def test_the_example_shows_one_plug_of_each_backend(self):
        devices = plugctl.load_devices(ROOT / "devices.example.json")
        self.assertEqual([plugctl.backend(d) for d in devices], ["tuya", "esphome"])


class FakeESPHome(http.server.BaseHTTPRequestHandler):
    """Answers like the ESPHome web_server REST API of one plug."""

    state = {}

    def log_message(self, *args):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        from urllib.parse import unquote
        path = unquote(self.path)
        if path in self.state:
            self._send(200, {"id": path.lstrip("/"), "value": self.state[path]})
        else:
            self._send(404, {})

    def do_POST(self):
        from urllib.parse import unquote
        path = unquote(self.path)
        relay = "/switch/Power Outlet"
        actions = {relay + "/turn_on": True, relay + "/turn_off": False}
        if path in actions:
            self.state[relay] = actions[path]
        else:
            self._send(404, {})
            return
        self._send(200, {})


class ESPHomeTests(unittest.TestCase):
    def setUp(self):
        FakeESPHome.state = {
            "/switch/Power Outlet": True,
            "/sensor/Power": 13.04,
            "/sensor/Current": 0.118,
            "/sensor/Voltage": 326.14,
            "/sensor/Energy": 2.6,
            "/select/LED Mode": "Off",
        }
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeESPHome)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.dev = {
            "alias": "plug1",
            "name": "Desk Plug",
            "id": "dev-id-1",
            "ip": f"127.0.0.1:{self.server.server_address[1]}",
            "backend": "esphome",
            "calibrated": False,
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_status_reads_the_sensors_and_marks_the_meter_uncalibrated(self):
        row = plugctl.query_one(1, self.dev, timeout=2.0, retries=1)
        self.assertTrue(row["ok"])
        self.assertTrue(row["on"])
        self.assertEqual(row["power_w"], 13.0)
        self.assertEqual(row["current_ma"], 118)
        self.assertEqual(row["voltage_v"], 326.1)
        self.assertEqual(row["energy_kwh"], 0.003)
        self.assertEqual(row["led_mode"], "Off")
        self.assertEqual(row["backend"], "esphome")
        self.assertFalse(row["calibrated"])

    def test_a_sensor_without_a_reading_gives_an_error_and_no_sample(self):
        FakeESPHome.state["/sensor/Voltage"] = None
        row = plugctl.query_one(1, self.dev, timeout=2.0, retries=1)
        self.assertFalse(row["ok"])
        self.assertIn("voltage", row["error"])

    def test_off_on_and_toggle_change_the_relay(self):
        self.assertFalse(plugctl.set_dps_one(1, self.dev, {plugctl.DP_SWITCH: False}, 2.0, 1)["on"])
        self.assertTrue(plugctl.set_dps_one(1, self.dev, {plugctl.DP_SWITCH: True}, 2.0, 1)["on"])
        self.assertFalse(plugctl.toggle_one(1, self.dev, 2.0, 1)["on"])

    def test_tuya_only_settings_are_refused(self):
        row = plugctl.set_dps_one(1, self.dev, {plugctl.DP_COUNTDOWN: 60}, 2.0, 1)
        self.assertFalse(row["ok"])
        self.assertIn("only with Tuya", row["error"])

    def test_an_unreachable_plug_gives_an_error_row(self):
        self.dev["ip"] = "127.0.0.1:9"
        row = plugctl.query_one(1, self.dev, timeout=1.0, retries=1)
        self.assertFalse(row["ok"])
        self.assertIn("ESPHome request failed", row["error"])


class CalibrationStorageTests(unittest.TestCase):
    def test_an_old_database_gets_the_calibrated_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "power.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, "
                "device_id TEXT NOT NULL, alias TEXT NOT NULL, name TEXT NOT NULL, is_on INTEGER NOT NULL, "
                "power_w REAL NOT NULL, current_ma INTEGER NOT NULL, voltage_v REAL NOT NULL)"
            )
            conn.execute("INSERT INTO samples VALUES (NULL, 1.0, 'dev-id-1', 'plug1', 'Desk Plug', 1, 10.0, 50, 220.0)")
            conn.commit()
            conn.close()
            plugctl.open_db(db).close()
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute("SELECT calibrated FROM samples").fetchall(), [(1,)])
            conn.close()

    def test_usage_counts_the_uncalibrated_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "power.db"
            t0 = 1_700_000_000.0
            for step in range(4):
                plugctl.insert_samples(db, [{
                    "ok": True, "id": "dev-id-1", "alias": "plug1", "name": "Desk Plug", "on": True,
                    "power_w": 10.0, "current_ma": 50, "voltage_v": 220.0, "calibrated": step < 2,
                }], ts=t0 + step * 30.0)
            report = plugctl.query_usage_local(db, [(1, SAMPLE_DEVICES[0])], t0, t0 + 200.0)
            self.assertEqual(report["devices"][0]["samples"], 4)
            self.assertEqual(report["devices"][0]["uncalibrated_samples"], 2)


if __name__ == "__main__":
    unittest.main()
