"""Unit tests for plugctl without network access."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
