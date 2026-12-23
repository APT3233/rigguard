"""Persistent Exponential Moving Average (EMA) benchmark store for measured per-profile hashrate & power."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
from typing import Any

from minner.platform_paths import atomic_write_private


LOGGER = logging.getLogger("minner.benchmarks")
DEFAULT_EMA_ALPHA = 0.2


@dataclass(frozen=True)
class ProfileBenchmark:
    profile_name: str
    lock_clock_mhz: int
    mem_clock_mode: str
    hashrate_hs: float
    power_w: float
    samples: int
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_name": self.profile_name,
            "lock_clock_mhz": self.lock_clock_mhz,
            "mem_clock_mode": self.mem_clock_mode,
            "hashrate_hs": self.hashrate_hs,
            "power_w": self.power_w,
            "samples": self.samples,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProfileBenchmark:
        return cls(
            profile_name=str(data["profile_name"]),
            lock_clock_mhz=int(data["lock_clock_mhz"]),
            mem_clock_mode=str(data.get("mem_clock_mode", "default")),
            hashrate_hs=float(data["hashrate_hs"]),
            power_w=float(data["power_w"]),
            samples=int(data.get("samples", 1)),
            updated_at=float(data.get("updated_at", 0.0)),
        )


def benchmark_key(profile_name: str, lock_clock_mhz: int, mem_clock_mode: str) -> str:
    return f"{profile_name}@{lock_clock_mhz}:{mem_clock_mode}"


def lookup_benchmark(
    benchmarks: dict[str, ProfileBenchmark] | None,
    profile_name: str,
    lock_clock_mhz: int,
    mem_clock_mode: str,
    max_clock_delta_mhz: int = 150,
) -> ProfileBenchmark | None:
    """Return exact (profile, clock, mem_mode) benchmark or closest match within +-max_clock_delta_mhz."""
    if not benchmarks:
        return None
    exact = benchmarks.get(benchmark_key(profile_name, lock_clock_mhz, mem_clock_mode))
    if exact is not None:
        return exact
    best: ProfileBenchmark | None = None
    best_delta = max_clock_delta_mhz + 1
    for entry in benchmarks.values():
        if entry.profile_name != profile_name or entry.mem_clock_mode != mem_clock_mode:
            continue
        delta = abs(entry.lock_clock_mhz - lock_clock_mhz)
        if delta <= max_clock_delta_mhz and delta < best_delta:
            best = entry
            best_delta = delta
    return best


class BenchmarkStore:
    """Atomic JSON store for measured per-profile hashrate & wattage EMAs."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, ProfileBenchmark]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {}
            parsed: dict[str, ProfileBenchmark] = {}
            for key, item in raw.items():
                if isinstance(item, dict):
                    parsed[str(key)] = ProfileBenchmark.from_dict(item)
            return parsed
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOGGER.warning("Ignoring unreadable benchmarks file %s: %s", self.path, exc)
            return {}

    def save(self, benchmarks: dict[str, ProfileBenchmark]) -> None:
        payload = {k: v.to_dict() for k, v in sorted(benchmarks.items())}
        atomic_write_private(self.path, json.dumps(payload, indent=2) + "\n")

    def lookup(
        self,
        profile_name: str,
        lock_clock_mhz: int,
        mem_clock_mode: str,
        max_clock_delta_mhz: int = 150,
    ) -> ProfileBenchmark | None:
        return lookup_benchmark(
            self.load(),
            profile_name=profile_name,
            lock_clock_mhz=lock_clock_mhz,
            mem_clock_mode=mem_clock_mode,
            max_clock_delta_mhz=max_clock_delta_mhz,
        )

    def record_sample(
        self,
        profile_name: str,
        lock_clock_mhz: int,
        mem_clock_mode: str,
        hashrate_hs: float,
        power_w: float,
        now_ts: float,
        alpha: float = DEFAULT_EMA_ALPHA,
    ) -> ProfileBenchmark:
        data = self.load()
        key = benchmark_key(profile_name, lock_clock_mhz, mem_clock_mode)
        prev = data.get(key)
        if prev is None:
            updated = ProfileBenchmark(
                profile_name=profile_name,
                lock_clock_mhz=lock_clock_mhz,
                mem_clock_mode=mem_clock_mode,
                hashrate_hs=hashrate_hs,
                power_w=power_w,
                samples=1,
                updated_at=now_ts,
            )
        else:
            a = max(0.01, min(1.0, alpha))
            updated = ProfileBenchmark(
                profile_name=profile_name,
                lock_clock_mhz=lock_clock_mhz,
                mem_clock_mode=mem_clock_mode,
                hashrate_hs=(a * hashrate_hs) + ((1.0 - a) * prev.hashrate_hs),
                power_w=(a * power_w) + ((1.0 - a) * prev.power_w),
                samples=prev.samples + 1,
                updated_at=now_ts,
            )
        data[key] = updated
        self.save(data)
        return updated
