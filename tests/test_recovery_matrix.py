import tempfile
import unittest
from pathlib import Path

from f2fs_recovery.acceptance import _run_one
from f2fs_recovery.errors import NoTrustedCheckpointError
from f2fs_recovery.recovery import recover_image
from f2fs_recovery.scenario import (
    CRASH_POINTS,
    build_crashed_image,
)


class RecoveryMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.work = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_all_crash_points_seed_one_pass(self):
        for crash_point in CRASH_POINTS:
            with self.subTest(crash_point=crash_point):
                record = _run_one(1, crash_point, self.work)
                self.assertTrue(
                    record["pass"],
                    msg=f"{crash_point}: {record['checks']} {record['details']}",
                )

    def test_checkpoint_arbitration_patterns(self):
        expectations = {
            "no_crash": (2, [2, 1]),
            "after_tail": (2, [2, 1]),
            "after_ssa": (1, [0, 1]),
            "after_orphan": (1, [0, 1]),
            "mid_payload": (1, [1]),
            "after_header": (1, [1]),
            "mid_tail": (1, [1]),
            "torn_header": (1, [1]),
        }
        for crash_point, (version, packs) in expectations.items():
            with self.subTest(crash_point=crash_point):
                build = build_crashed_image(2, crash_point)
                path = self.work / f"{crash_point}.img"
                build.image.write_file(path)
                result = recover_image(path)
                self.assertEqual(result["recovered_version"], version)
                self.assertEqual(result["valid_packs"], packs)
                self.assertEqual(result["lost_blocks"], [])
                self.assertEqual(result["wrong_mappings"], [])
                self.assertEqual(result["ssa_errors"], [])

    def test_recovery_is_deterministic(self):
        build = build_crashed_image(3, "mid_nat")
        path = self.work / "deterministic.img"
        build.image.write_file(path)
        first = recover_image(path)
        second = recover_image(path)
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(first["segment_counts"], second["segment_counts"])

    def test_corrupt_all_packs_refuses_view(self):
        path = self.work / "empty.img"
        path.write_bytes(bytes(4096))
        with self.assertRaises(NoTrustedCheckpointError):
            recover_image(path)

    def test_corrupt_old_duplicate_falls_back_to_other_pack(self):
        build = build_crashed_image(1, "no_checkpoint")
        image = bytearray(build.image.bytes())
        # Slot 1 tail is block 18. Corrupt its JSON body/CRC.
        image[18 * 4096 + 120] ^= 0xFF
        path = self.work / "corrupt-duplicate.img"
        path.write_bytes(image)
        result = recover_image(path)
        self.assertEqual(result["recovered_version"], 1)
        self.assertEqual(result["valid_packs"], [0])
        self.assertEqual(result["wrong_mappings"], [])


if __name__ == "__main__":
    unittest.main()
