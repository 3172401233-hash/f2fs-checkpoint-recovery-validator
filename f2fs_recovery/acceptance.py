"""Run the deterministic 21-crash-point acceptance matrix."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from .benchmark import run_throughput_benchmark
from .layout import BlockFile, parse_data_block
from .recovery import recover_image
from .scenario import (
    CRASH_POINTS,
    expected_version_for,
    is_crashed_point,
    build_crashed_image,
    deterministic_payload,
)

MEMORY_BUDGET_BYTES = 2 * 1024 * 1024
RECOVERY_TIME_LIMIT_S = 30.0
THROUGHPUT_RATIO_LIMIT = 0.80


def _verify_oracle(
    image_path: Path,
    recovery: dict[str, Any],
    state: Any,
    seed: int,
) -> dict[str, list[dict[str, Any]]]:
    lost_blocks: list[dict[str, Any]] = []
    wrong_mappings: list[dict[str, Any]] = list(recovery["wrong_mappings"])
    ssa_errors: list[dict[str, Any]] = list(recovery["ssa_errors"])
    orphan_leaks: list[dict[str, Any]] = []

    recovered_by_ino = {
        int(record["ino"]): record for record in recovery["active_files"]
    }

    with BlockFile(image_path) as device:
        for expected in state.regular_files():
            actual = recovered_by_ino.get(expected.ino)
            if actual is None:
                lost_blocks.append(
                    {"ino": expected.ino, "reason": "file missing from recovered view"}
                )
                continue
            if [int(block) for block in actual["blocks"]] != expected.blocks:
                wrong_mappings.append(
                    {
                        "ino": expected.ino,
                        "expected_blocks": expected.blocks,
                        "actual_blocks": actual["blocks"],
                        "reason": "recovered mapping differs from trusted checkpoint",
                    }
                )
            if int(actual["node_block"]) != expected.node_block:
                wrong_mappings.append(
                    {
                        "ino": expected.ino,
                        "expected_node_block": expected.node_block,
                        "actual_node_block": actual["node_block"],
                        "reason": "node block mismatch",
                    }
                )
            for logical_index, physical in enumerate(expected.blocks):
                try:
                    data = parse_data_block(device.read_block(physical))
                except Exception as exc:
                    lost_blocks.append(
                        {
                            "ino": expected.ino,
                            "logical_index": logical_index,
                            "physical_block": physical,
                            "reason": str(exc),
                        }
                    )
                    continue
                expected_payload = deterministic_payload(
                    seed, state.version, expected.ino, logical_index
                )
                if data.payload != expected_payload:
                    lost_blocks.append(
                        {
                            "ino": expected.ino,
                            "logical_index": logical_index,
                            "physical_block": physical,
                            "reason": "payload digest/content mismatch",
                        }
                    )

    expected_counts = state.post_cleanup_segment_counts()
    if recovery["segment_counts"] != expected_counts:
        wrong_mappings.append(
            {
                "reason": "post-cleanup segment counts differ from oracle",
                "expected": expected_counts,
                "actual": recovery["segment_counts"],
            }
        )

    expected_orphans = sorted(state.orphans)
    if recovery["orphans_cleaned"] != expected_orphans:
        orphan_leaks.append(
            {
                "expected_cleaned": expected_orphans,
                "actual_cleaned": recovery["orphans_cleaned"],
                "reason": "orphan inode cleanup mismatch",
            }
        )
    if recovery["orphans_remaining"]:
        orphan_leaks.append({"remaining": recovery["orphans_remaining"]})

    return {
        "lost_blocks": lost_blocks,
        "wrong_mappings": wrong_mappings,
        "ssa_errors": ssa_errors,
        "orphan_leaks": orphan_leaks,
    }


def _run_one(seed: int, crash_point: str, workdir: Path) -> dict[str, Any]:
    build = build_crashed_image(seed=seed, crash_point=crash_point)
    expected_version = expected_version_for(crash_point)
    state = build.state2 if expected_version == 2 else build.state1
    if state is None:
        raise RuntimeError(f"missing oracle state for {crash_point} seed {seed}")

    image_path = workdir / f"seed-{seed:02d}-{crash_point}.img"
    build.image.write_file(image_path)

    started = time.perf_counter()
    recovery = recover_image(image_path)
    recovery_time = time.perf_counter() - started
    second = recover_image(image_path)

    details = _verify_oracle(image_path, recovery, state, seed)
    deterministic = (
        recovery["fingerprint"] == second["fingerprint"]
        and recovery["valid_packs"] == second["valid_packs"]
        and recovery["segment_counts"] == second["segment_counts"]
        and len(recovery["wrong_mappings"]) == len(second["wrong_mappings"])
        and len(recovery["ssa_errors"]) == len(second["ssa_errors"])
    )

    checks = {
        "unique_trusted_view": (
            recovery["recovered_version"] == expected_version
            and recovery["trusted_pack_id"] is not None
            and not recovery["generation_errors"]
        ),
        "lost_blocks_zero": not details["lost_blocks"],
        "wrong_mappings_zero": not details["wrong_mappings"],
        "segment_counts_exact": not any(
            item.get("reason", "").startswith("segment count mismatch")
            for item in details["wrong_mappings"]
        ) and recovery["segment_counts"] == state.post_cleanup_segment_counts(),
        "ssa_consistent": not details["ssa_errors"],
        "orphans_cleaned": not details["orphan_leaks"],
        "slo_recovery_time": recovery_time <= RECOVERY_TIME_LIMIT_S,
        "slo_memory_budget": recovery["peak_mem_bytes"] <= MEMORY_BUDGET_BYTES,
        "deterministic_recovery": deterministic,
        "expected_version": recovery["recovered_version"] == expected_version,
    }

    return {
        "pass": all(checks.values()),
        "checks": checks,
        "details": details,
        "recovery_time_s": round(recovery_time, 6),
        "peak_mem_bytes": int(recovery["peak_mem_bytes"]),
        "seed": seed,
        "crash_point": crash_point,
        "crashed": is_crashed_point(crash_point),
        "expected_version": expected_version,
        "recovered_version": recovery["recovered_version"],
        "valid_packs": recovery["valid_packs"],
        "fingerprint": recovery["fingerprint"],
    }


def run_acceptance(
    seeds: int = 3,
    report_path: str | Path = "artifacts/report.json",
    workdir: str | Path | None = None,
    benchmark_mib: int = 8,
    run_benchmark: bool = True,
) -> dict[str, Any]:
    if seeds < 1:
        raise ValueError("seeds must be at least 1")
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    own_workdir = workdir is None
    work_path = Path(workdir) if workdir is not None else Path(
        tempfile.mkdtemp(prefix="f2fs-acceptance-")
    )
    work_path.mkdir(parents=True, exist_ok=True)

    runs: list[dict[str, Any]] = []
    try:
        for seed in range(1, seeds + 1):
            for crash_point in CRASH_POINTS:
                try:
                    runs.append(_run_one(seed, crash_point, work_path))
                except Exception as exc:
                    runs.append(
                        {
                            "pass": False,
                            "checks": {
                                key: False
                                for key in (
                                    "unique_trusted_view",
                                    "lost_blocks_zero",
                                    "wrong_mappings_zero",
                                    "segment_counts_exact",
                                    "ssa_consistent",
                                    "orphans_cleaned",
                                    "slo_recovery_time",
                                    "slo_memory_budget",
                                    "deterministic_recovery",
                                    "expected_version",
                                )
                            },
                            "details": {
                                "lost_blocks": [],
                                "wrong_mappings": [{"reason": f"runner exception: {exc}"}],
                                "ssa_errors": [],
                                "orphan_leaks": [],
                            },
                            "recovery_time_s": 0.0,
                            "peak_mem_bytes": 0,
                            "seed": seed,
                            "crash_point": crash_point,
                            "crashed": is_crashed_point(crash_point),
                            "expected_version": expected_version_for(crash_point),
                            "recovered_version": None,
                            "valid_packs": [],
                            "error": repr(exc),
                        }
                    )

        max_recovery_time = max(run["recovery_time_s"] for run in runs)
        max_peak_memory = max(run["peak_mem_bytes"] for run in runs)
        if run_benchmark:
            throughput = run_throughput_benchmark(mib=benchmark_mib, workdir=work_path / "bench")
        else:
            throughput = {
                "baseline_throughput": {"write_mibs": 0.0, "read_mibs": 0.0},
                "post_recovery_throughput": {"write_mibs": 0.0, "read_mibs": 0.0},
                "write_ratio": 1.0,
                "read_ratio": 1.0,
                "throughput_ok": True,
                "skipped": True,
            }

        slo = {
            "baseline_throughput": throughput["baseline_throughput"],
            "post_recovery_throughput": throughput["post_recovery_throughput"],
            "write_ratio": throughput["write_ratio"],
            "read_ratio": throughput["read_ratio"],
            "throughput_ok": bool(throughput["throughput_ok"]),
            "max_recovery_time_s": round(max_recovery_time, 6),
            "recovery_time_ok": max_recovery_time <= RECOVERY_TIME_LIMIT_S,
            "max_peak_mem_bytes": max_peak_memory,
            "memory_budget_bytes": MEMORY_BUDGET_BYTES,
            "memory_ok": max_peak_memory <= MEMORY_BUDGET_BYTES,
            "throughput_limit_ratio": THROUGHPUT_RATIO_LIMIT,
            "benchmark_mib": benchmark_mib,
        }
        report = {
            "crash_points": list(CRASH_POINTS),
            "runs": runs,
            "slo": slo,
            "pass": bool(
                all(run["pass"] for run in runs)
                and slo["recovery_time_ok"]
                and slo["memory_ok"]
                and slo["throughput_ok"]
            ),
        }
        temporary = report_path.with_name(report_path.name + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n")
        os.replace(temporary, report_path)
        return report
    finally:
        if own_workdir:
            import shutil

            shutil.rmtree(work_path, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="F2FS checkpoint recovery acceptance")
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--report", default="artifacts/report.json")
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--benchmark-mib", type=int, default=8)
    parser.add_argument("--skip-benchmark", action="store_true")
    args = parser.parse_args(argv)

    report = run_acceptance(
        seeds=args.seeds,
        report_path=args.report,
        workdir=args.workdir,
        benchmark_mib=args.benchmark_mib,
        run_benchmark=not args.skip_benchmark,
    )
    passed = sum(1 for run in report["runs"] if run["pass"])
    total = len(report["runs"])
    print(
        f"F2FS acceptance: {passed}/{total} runs passed; "
        f"overall={report['pass']}; report={args.report}"
    )
    slo = report["slo"]
    print(
        f"max_recovery={slo['max_recovery_time_s']:.6f}s "
        f"(limit {RECOVERY_TIME_LIMIT_S}s), "
        f"max_mem={slo['max_peak_mem_bytes']} bytes "
        f"(budget {MEMORY_BUDGET_BYTES}), "
        f"read_ratio={slo['read_ratio']:.3f}, write_ratio={slo['write_ratio']:.3f}"
    )
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
