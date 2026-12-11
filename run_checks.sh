#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"

python3 -m compileall -q f2fs_recovery tests
python3 -m unittest discover -s tests -v

mkdir -p artifacts
SEEDS="${SEEDS:-3}"
BENCH_MIB="${BENCH_MIB:-8}"
python3 -m f2fs_recovery.acceptance \
  --seeds "$SEEDS" \
  --report artifacts/report.json \
  --benchmark-mib "$BENCH_MIB"

mkdir -p reports
cp artifacts/report.json reports/acceptance-report.json

python3 - <<'PY'
import json
from pathlib import Path

report = json.loads(Path("artifacts/report.json").read_text(encoding="utf-8"))
if not report.get("pass"):
    failed = [
        (run["seed"], run["crash_point"])
        for run in report["runs"]
        if not run.get("pass")
    ]
    raise SystemExit(f"acceptance failed for: {failed[:10]}")
slo = report["slo"]
print(
    "checks passed: "
    f"{sum(r['pass'] for r in report['runs'])}/{len(report['runs'])} runs; "
    f"max_recovery={slo['max_recovery_time_s']:.6f}s; "
    f"max_mem={slo['max_peak_mem_bytes']}B; "
    f"read_ratio={slo['read_ratio']:.3f}; write_ratio={slo['write_ratio']:.3f}"
)
PY
