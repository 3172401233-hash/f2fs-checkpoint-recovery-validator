"""Paired sequential read/write throughput comparison.

The benchmark alternates baseline and recovered paths inside the same process
and short time window.  Reporting paired ratios (rather than two independent
medians taken at different times) prevents unrelated host scheduling noise from
being mistaken for a recovery regression.
"""

from __future__ import annotations

import os
import shutil
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from .layout import BLOCK_SIZE, Layout
from .recovery import recover_image
from .scenario import NO_CRASH, build_crashed_image

CHUNK_SIZE = 1024 * 1024
PATTERN = (b"f2fs-checkpoint-recovery-sequential-benchmark-pattern-0123456789-" * 40_000)[
    :CHUNK_SIZE
]


def _write_pass(fd: int, mib: int) -> float:
    started = time.perf_counter()
    for index in range(mib):
        os.pwrite(fd, PATTERN, index * CHUNK_SIZE)
    elapsed = time.perf_counter() - started
    return mib / elapsed if elapsed > 0 else float("inf")


def _read_pass(fd: int, offset: int, size_bytes: int) -> float:
    chunks = size_bytes // CHUNK_SIZE
    checksum = 0
    started = time.perf_counter()
    for index in range(chunks):
        data = os.pread(fd, CHUNK_SIZE, offset + index * CHUNK_SIZE)
        checksum = (checksum + len(data) + data[0]) & 0xFFFFFFFF
    elapsed = time.perf_counter() - started
    return (size_bytes / (1024 * 1024)) / elapsed if elapsed > 0 else float("inf")


def _temporary_file(workdir: Path, prefix: str) -> tuple[int, str]:
    path = tempfile.mktemp(prefix=prefix, dir=str(workdir))
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    return fd, path


def _close_and_unlink(fd: int, path: str) -> None:
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def run_throughput_benchmark(
    workdir: str | Path | None = None,
    mib: int = 16,
    rounds: int = 15,
    seed: int = 1,
) -> dict[str, Any]:
    if mib <= 0 or rounds <= 0:
        raise ValueError("benchmark size and rounds must be positive")

    owns_workdir = workdir is None
    work_path = Path(workdir) if workdir is not None else Path(
        tempfile.mkdtemp(prefix="f2fs-bench-")
    )
    work_path.mkdir(parents=True, exist_ok=True)

    baseline_data_path = work_path / "baseline-sequential.bin"
    baseline_fd = os.open(
        baseline_data_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600
    )
    try:
        for index in range(mib):
            os.pwrite(baseline_fd, PATTERN, index * CHUNK_SIZE)
    finally:
        os.close(baseline_fd)

    layout = Layout.for_throughput(mib)
    large_blocks = mib * (CHUNK_SIZE // BLOCK_SIZE)
    build = build_crashed_image(
        seed=seed,
        crash_point=NO_CRASH,
        layout=layout,
        large_blocks=large_blocks,
    )
    image_path = work_path / "recovered-benchmark.img"
    build.image.write_file(image_path)
    recovery = recover_image(image_path)
    large_file = max(recovery["active_files"], key=lambda item: len(item["blocks"]))
    extent_offset = int(large_file["blocks"][0]) * BLOCK_SIZE
    extent_size = len(large_file["blocks"]) * BLOCK_SIZE

    base_write_fd, base_write_path = _temporary_file(work_path, "baseline-write-")
    post_write_fd, post_write_path = _temporary_file(work_path, "post-write-")
    try:
        _write_pass(base_write_fd, mib)
        _write_pass(post_write_fd, mib)
        baseline_write_rates: list[float] = []
        post_write_rates: list[float] = []
        for round_index in range(rounds):
            if round_index % 2 == 0:
                baseline_rate = _write_pass(base_write_fd, mib)
                post_rate = _write_pass(post_write_fd, mib)
            else:
                post_rate = _write_pass(post_write_fd, mib)
                baseline_rate = _write_pass(base_write_fd, mib)
            baseline_write_rates.append(baseline_rate)
            post_write_rates.append(post_rate)
    finally:
        _close_and_unlink(base_write_fd, base_write_path)
        _close_and_unlink(post_write_fd, post_write_path)

    baseline_read_fd = os.open(baseline_data_path, os.O_RDONLY)
    image_read_fd = os.open(image_path, os.O_RDONLY)
    try:
        _read_pass(baseline_read_fd, 0, mib * CHUNK_SIZE)
        _read_pass(image_read_fd, extent_offset, extent_size)
        baseline_read_rates: list[float] = []
        post_read_rates: list[float] = []
        for round_index in range(rounds):
            if round_index % 2 == 0:
                baseline_rate = _read_pass(
                    baseline_read_fd, 0, mib * CHUNK_SIZE
                )
                post_rate = _read_pass(image_read_fd, extent_offset, extent_size)
            else:
                post_rate = _read_pass(image_read_fd, extent_offset, extent_size)
                baseline_rate = _read_pass(
                    baseline_read_fd, 0, mib * CHUNK_SIZE
                )
            baseline_read_rates.append(baseline_rate)
            post_read_rates.append(post_rate)
    finally:
        os.close(baseline_read_fd)
        os.close(image_read_fd)

    write_ratio = statistics.median(
        [post / baseline for baseline, post in zip(baseline_write_rates, post_write_rates)]
    )
    read_ratio = statistics.median(
        [post / baseline for baseline, post in zip(baseline_read_rates, post_read_rates)]
    )
    result = {
        "bytes_mib": mib,
        "rounds": rounds,
        "sampling": "paired-interleaved-median",
        "large_file_ino": large_file["ino"],
        "large_extent_blocks": len(large_file["blocks"]),
        "baseline_throughput": {
            "write_mibs": round(statistics.median(baseline_write_rates), 1),
            "read_mibs": round(statistics.median(baseline_read_rates), 1),
        },
        "post_recovery_throughput": {
            "write_mibs": round(statistics.median(post_write_rates), 1),
            "read_mibs": round(statistics.median(post_read_rates), 1),
        },
        "write_ratio": round(write_ratio, 4),
        "read_ratio": round(read_ratio, 4),
        "throughput_ok": write_ratio >= 0.8 and read_ratio >= 0.8,
    }
    if owns_workdir:
        shutil.rmtree(work_path, ignore_errors=True)
    return result
