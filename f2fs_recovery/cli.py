"""Command-line entry point for the F2FS recovery validator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from .acceptance import main as acceptance_main
from .benchmark import run_throughput_benchmark
from .recovery import recover_image


def _command_recover(args: argparse.Namespace) -> int:
    result = recover_image(args.image)
    if args.summary:
        summary = {
            "image": str(args.image),
            "trusted_pack_id": result["trusted_pack_id"],
            "recovered_version": result["recovered_version"],
            "valid_packs": result["valid_packs"],
            "fingerprint": result["fingerprint"],
            "file_count": len(result["active_files"]),
            "orphans_cleaned": result["orphans_cleaned"],
            "lost_blocks": result["lost_blocks"],
            "wrong_mappings": result["wrong_mappings"],
            "ssa_errors": result["ssa_errors"],
            "segment_counts": result["segment_counts"],
            "peak_mem_bytes": result["peak_mem_bytes"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    ok = not (
        result["lost_blocks"]
        or result["wrong_mappings"]
        or result["ssa_errors"]
        or result["orphans_remaining"]
    )
    return 0 if ok else 1


def _command_benchmark(args: argparse.Namespace) -> int:
    result = run_throughput_benchmark(mib=args.mib, rounds=args.rounds)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["throughput_ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m f2fs_recovery",
        description="F2FS checkpoint crash-recovery validator",
    )
    subparsers = parser.add_subparsers(dest="command")

    matrix = subparsers.add_parser("matrix", help="run the crash-point acceptance matrix")
    matrix.add_argument("--seeds", type=int, default=3)
    matrix.add_argument("--report", default="artifacts/report.json")
    matrix.add_argument("--workdir", default=None)
    matrix.add_argument("--benchmark-mib", type=int, default=16)
    matrix.add_argument("--skip-benchmark", action="store_true")
    matrix.set_defaults(handler=lambda args: acceptance_main(
        [
            "--seeds", str(args.seeds),
            "--report", args.report,
            *([] if args.workdir is None else ["--workdir", args.workdir]),
            "--benchmark-mib", str(args.benchmark_mib),
            *(["--skip-benchmark"] if args.skip_benchmark else []),
        ]
    ))

    recover = subparsers.add_parser("recover", help="recover one validator image")
    recover.add_argument("image", type=Path)
    recover.add_argument("--summary", action="store_true")
    recover.set_defaults(handler=_command_recover)

    benchmark = subparsers.add_parser("benchmark", help="run sequential throughput benchmark")
    benchmark.add_argument("--mib", type=int, default=16)
    benchmark.add_argument("--rounds", type=int, default=5)
    benchmark.set_defaults(handler=_command_benchmark)

    parser.set_defaults(handler=lambda _args: acceptance_main([]))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))
