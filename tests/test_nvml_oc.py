import unittest
from unittest.mock import patch

from minner.nvml_oc import (
    OC_FEATURE_ENABLED,
    SAFE_CORE_OFFSET_MAX_MHZ,
    SAFE_CORE_OFFSET_MIN_MHZ,
    SAFE_MEM_OFFSET_MAX_MHZ,
    SAFE_MEM_OFFSET_MIN_MHZ,
    get_oc_presets_for_gpu,
    is_oc_feature_enabled,
    resolve_target_oc_offsets,
    validate_oc_offsets,
)
from minner.telemetry import GpuHardwareInfo


class TestNvmlOc(unittest.TestCase):
    def test_validate_oc_offsets_enforces_safe_bounds(self) -> None:
        self.assertEqual(validate_oc_offsets(0, 0), [])
        self.assertEqual(validate_oc_offsets(200, 1000), [])
        self.assertEqual(validate_oc_offsets(SAFE_CORE_OFFSET_MIN_MHZ, SAFE_MEM_OFFSET_MIN_MHZ), [])
        self.assertEqual(validate_oc_offsets(SAFE_CORE_OFFSET_MAX_MHZ, SAFE_MEM_OFFSET_MAX_MHZ), [])

        bad_core = validate_oc_offsets(500, 500)
        self.assertTrue(any("core" in e.lower() for e in bad_core))
        bad_mem = validate_oc_offsets(100, 3000)
        self.assertTrue(any("mem" in e.lower() for e in bad_mem))

    def test_gpu_matched_oc_presets_differ_for_rtx5060ti_and_rtx3060(self) -> None:
        hw_5060 = GpuHardwareInfo("NVIDIA GeForce RTX 5060 Ti", 150, 180, 198, 3090, 16311)
        hw_3060 = GpuHardwareInfo("NVIDIA GeForce RTX 3060", 100, 170, 185, 2100, 12288)
        p5060 = get_oc_presets_for_gpu(hw_5060)
        p3060 = get_oc_presets_for_gpu(hw_3060)

        self.assertEqual(len(p5060), 3)
        self.assertEqual(len(p3060), 3)
        self.assertEqual((p5060[0].core_offset_mhz, p5060[0].mem_offset_mhz), (150, 500))
        self.assertEqual((p5060[1].core_offset_mhz, p5060[1].mem_offset_mhz), (200, 1000))
        self.assertEqual((p5060[2].core_offset_mhz, p5060[2].mem_offset_mhz), (225, 1500))
        self.assertEqual((p3060[0].core_offset_mhz, p3060[0].mem_offset_mhz), (100, 300))
        self.assertLess(p3060[2].mem_offset_mhz, p5060[2].mem_offset_mhz)

    def test_resolve_target_oc_offsets_disables_on_off_step_down_and_low_mem_lock(self) -> None:
        from pathlib import Path
        import tempfile
        from minner.config import load_config

        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                (repo / "config" / "config.example.toml")
                .read_text(encoding="utf-8")
                .replace("oc_offset_enabled = false", "oc_offset_enabled = true")
                .replace("core_clock_offset_mhz = 0", "core_clock_offset_mhz = 200")
                .replace("mem_clock_offset_mhz = 0", "mem_clock_offset_mhz = 1000"),
                encoding="utf-8",
            )
            sec = Path(tmp) / "secrets.env"
            sec.write_text("MINER_WALLET=krx9a8b7c6d\nWORKER_NAME=rig1\n", encoding="utf-8")
            cfg_on = load_config(cfg_path, sec)

            # By default OC feature is temporarily disabled -> always returns (0, 0)
            self.assertFalse(OC_FEATURE_ENABLED)
            self.assertFalse(is_oc_feature_enabled())
            self.assertEqual(resolve_target_oc_offsets(cfg_on, thermal_step_offset=0, lock_mem_clock_mhz=None), (0, 0))

            with patch("minner.nvml_oc.OC_FEATURE_ENABLED", True):
                # Active on Pearl (no low mem lock) -> full (+200, +1000)
                self.assertEqual(resolve_target_oc_offsets(cfg_on, thermal_step_offset=0, lock_mem_clock_mhz=None), (200, 1000))
                # On Quantus (locked 810 MHz VRAM) -> keep core offset +200, force mem offset = 0!
                self.assertEqual(resolve_target_oc_offsets(cfg_on, thermal_step_offset=0, lock_mem_clock_mhz=810), (200, 0))
                # During dynamic thermal step-down -> drop BOTH offsets to (0, 0) for thermal stability!
                self.assertEqual(resolve_target_oc_offsets(cfg_on, thermal_step_offset=-1, lock_mem_clock_mhz=None), (0, 0))

                # When disabled in config -> always (0, 0)
                cfg_off = load_config(repo / "config" / "config.example.toml", sec)
                self.assertEqual(resolve_target_oc_offsets(cfg_off, thermal_step_offset=0, lock_mem_clock_mhz=None), (0, 0))


if __name__ == "__main__":
    unittest.main()
