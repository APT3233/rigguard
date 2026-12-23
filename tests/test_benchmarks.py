from pathlib import Path
import tempfile
import unittest

from minner.benchmarks import BenchmarkStore, ProfileBenchmark


class TestBenchmarks(unittest.TestCase):
    def test_benchmark_store_ema_convergence_and_atomic_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "benchmarks.json"
            store = BenchmarkStore(path)
            self.assertEqual(store.load(), {})

            # First sample initializes exact values
            b1 = store.record_sample(
                profile_name="kryptex_prl_sg",
                lock_clock_mhz=2400,
                mem_clock_mode="low",
                hashrate_hs=90.0e12,
                power_w=95.0,
                now_ts=1000.0,
            )
            self.assertEqual(b1.samples, 1)
            self.assertAlmostEqual(b1.hashrate_hs, 90.0e12, delta=1e9)
            self.assertAlmostEqual(b1.power_w, 95.0, places=3)

            # Second sample applies EMA (alpha=0.2)
            b2 = store.record_sample(
                profile_name="kryptex_prl_sg",
                lock_clock_mhz=2400,
                mem_clock_mode="low",
                hashrate_hs=100.0e12,
                power_w=105.0,
                now_ts=1060.0,
                alpha=0.2,
            )
            self.assertEqual(b2.samples, 2)
            self.assertAlmostEqual(b2.hashrate_hs, 92.0e12, delta=1e9)
            self.assertAlmostEqual(b2.power_w, 97.0, places=3)

            # Exact lookup + close-clock fallback (within +-150 MHz) + distant miss
            exact = store.lookup("kryptex_prl_sg", 2400, "low")
            self.assertIsNotNone(exact)
            assert exact is not None
            self.assertAlmostEqual(exact.power_w, 97.0, places=3)

            near = store.lookup("kryptex_prl_sg", 2500, "low")
            self.assertIsNotNone(near)
            assert near is not None
            self.assertIsInstance(near, ProfileBenchmark)

            far = store.lookup("kryptex_prl_sg", 1800, "low")
            self.assertIsNone(far)

            # Corrupt JSON recovers cleanly to empty dict
            path.write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(store.load(), {})


if __name__ == "__main__":
    unittest.main()
