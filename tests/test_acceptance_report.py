import json
import tempfile
import unittest
from pathlib import Path

from f2fs_recovery.acceptance import run_acceptance
from f2fs_recovery.scenario import CRASH_POINTS


class AcceptanceReportTests(unittest.TestCase):
    def test_seed_one_matrix_writes_green_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report_path = root / "artifacts" / "report.json"
            report = run_acceptance(
                seeds=1,
                report_path=report_path,
                workdir=root / "work",
                run_benchmark=False,
            )
            self.assertTrue(report["pass"])
            self.assertEqual(len(report["runs"]), len(CRASH_POINTS))
            self.assertEqual(len(report["runs"]), 21)
            self.assertTrue(all(run["pass"] for run in report["runs"]))
            self.assertTrue(report_path.exists())
            on_disk = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertTrue(on_disk["pass"])
            self.assertLessEqual(report["slo"]["max_recovery_time_s"], 30.0)
            self.assertLessEqual(
                report["slo"]["max_peak_mem_bytes"], report["slo"]["memory_budget_bytes"]
            )


if __name__ == "__main__":
    unittest.main()
