from pathlib import Path
import tempfile
import unittest

from minner.telemetry import (
    TelemetryError,
    compute_external_vram_mib,
    is_nonzero_hashrate,
    parse_compute_apps_csv,
    parse_gpu_query_csv,
    parse_rigel_hashrate,
    read_nvme_temps,
)


class TestTelemetry(unittest.TestCase):
    def test_reads_nvme_temps_dynamically_by_hwmon_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            other = root / "hwmon0"
            other.mkdir()
            (other / "name").write_text("coretemp\n", encoding="utf-8")
            (other / "temp1_input").write_text("53000\n", encoding="utf-8")

            nvme = root / "hwmon4"
            nvme.mkdir()
            (nvme / "name").write_text("nvme\n", encoding="utf-8")
            (nvme / "temp1_label").write_text("Composite\n", encoding="utf-8")
            (nvme / "temp1_input").write_text("46850\n", encoding="utf-8")
            (nvme / "temp2_label").write_text("Sensor 1\n", encoding="utf-8")
            (nvme / "temp2_input").write_text("78850\n", encoding="utf-8")

            temps = read_nvme_temps(root)
            self.assertAlmostEqual(temps.composite_c, 46.85, places=2)
            self.assertIsNotNone(temps.sensor1_c)
            assert temps.sensor1_c is not None
            self.assertAlmostEqual(temps.sensor1_c, 78.85, places=2)
            self.assertTrue(temps.hwmon_path.endswith("hwmon4"))

    def test_raises_telemetry_error_when_nvme_hwmon_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TelemetryError):
                read_nvme_temps(Path(tmp))

    def test_compute_external_vram_excludes_miner_pid(self) -> None:
        miner_vram, ext_vram = compute_external_vram_mib(
            total_vram_mib=7500,
            compute_apps=[(5001, 5800), (1234, 200)],
            miner_pid=5001,
        )
        self.assertEqual(miner_vram, 5800)
        self.assertEqual(ext_vram, 1700)

    def test_compute_external_vram_detects_heavy_ai_workload(self) -> None:
        miner_vram, ext_vram = compute_external_vram_mib(
            total_vram_mib=10700,
            compute_apps=[(5001, 5800), (9999, 3200), (1234, 200)],
            miner_pid=5001,
        )
        self.assertEqual(miner_vram, 5800)
        self.assertEqual(ext_vram, 4900)

    def test_compute_external_vram_when_miner_not_running(self) -> None:
        miner_vram, ext_vram = compute_external_vram_mib(
            total_vram_mib=1712,
            compute_apps=[(1234, 200)],
            miner_pid=None,
        )
        self.assertEqual(miner_vram, 0)
        self.assertEqual(ext_vram, 1712)

    def test_parses_nvidia_smi_csv_outputs(self) -> None:
        gpu_line = "40, 12.68, 772, 1712, 16311"
        parsed = parse_gpu_query_csv(gpu_line)
        self.assertEqual(parsed, (40.0, 12.68, 772, 1712, 16311))

        apps_csv = "15634, 142\n47019, 183\n"
        self.assertEqual(parse_compute_apps_csv(apps_csv), [(15634, 142), (47019, 183)])
        self.assertEqual(parse_compute_apps_csv(""), [])

    def test_parses_rigel_hashrate_lines(self) -> None:
        lines = [
            "[2026-12-22 15:30:00] Connected to erg-sg.kryptex.network:7021",
            "[2026-12-22 15:30:30] [autolykos2] #0 RTX 5060 Ti: 118.42 MH/s | T:56C P:104W",
            "[2026-12-22 15:31:00] [autolykos2] Total: 119.15 MH/s (112/0)",
        ]
        self.assertEqual(parse_rigel_hashrate(lines), "119.15 MH/s")
        self.assertEqual(
            parse_rigel_hashrate(["[INFO] GPU0 RTX 5060 Ti: 97.6 TH/s | 112W | 54C"]),
            "97.6 TH/s",
        )
        self.assertEqual(
            parse_rigel_hashrate(["[INFO] Quantus total: 393.0 MH/s"]),
            "393.0 MH/s",
        )
        self.assertIsNone(parse_rigel_hashrate(["no metrics yet"]))

    def test_nvme_read_wraps_invalid_int_as_telemetry_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nvme = root / "hwmon1"
            nvme.mkdir()
            (nvme / "name").write_text("nvme\n", encoding="utf-8")
            (nvme / "temp1_label").write_text("Composite\n", encoding="utf-8")
            (nvme / "temp1_input").write_text("not_a_number\n", encoding="utf-8")
            with self.assertRaises(TelemetryError):
                read_nvme_temps(root)

    def test_compute_external_vram_supports_multiple_miner_cgroup_pids(self) -> None:
        miner_vram, ext_vram = compute_external_vram_mib(
            total_vram_mib=8000,
            compute_apps=[(5001, 4000), (5002, 2000), (1234, 300)],
            miner_pids={5001, 5002},
        )
        self.assertEqual(miner_vram, 6000)
        self.assertEqual(ext_vram, 2000)

    def test_parse_compute_apps_raises_on_na_for_miner_pid(self) -> None:
        with self.assertRaises(TelemetryError):
            parse_compute_apps_csv("5001, [N/A]\n1234, 150\n", required_pids={5001})

    def test_is_nonzero_hashrate_handles_all_zero_variants(self) -> None:
        self.assertFalse(is_nonzero_hashrate(None))
        self.assertFalse(is_nonzero_hashrate("0 H/s"))
        self.assertFalse(is_nonzero_hashrate("0.0 MH/s"))
        self.assertFalse(is_nonzero_hashrate("0.00 GH/s"))
        self.assertTrue(is_nonzero_hashrate("28.11 MH/s"))
        self.assertTrue(is_nonzero_hashrate("0.15 kH/s"))


if __name__ == "__main__":
    unittest.main()
