import unittest

from f2fs_recovery.budget import MemoryBudget, MemoryBudgetExceeded
from f2fs_recovery.layout import (
    BLOCK_SIZE,
    DATA_PAYLOAD_SIZE,
    NAT_MAGIC,
    encode_data_block,
    encode_metadata_block,
    parse_data_block,
    parse_metadata_block,
)
from f2fs_recovery.errors import MetadataCorruptError


class LayoutTests(unittest.TestCase):
    def test_metadata_roundtrip_and_crc(self):
        block = encode_metadata_block(NAT_MAGIC, 7, {"entries": [{"ino": 3}]})
        parsed = parse_metadata_block(block, NAT_MAGIC)
        self.assertEqual(parsed.version, 7)
        self.assertEqual(parsed.obj["entries"][0]["ino"], 3)

    def test_metadata_corruption_is_rejected(self):
        block = bytearray(encode_metadata_block(NAT_MAGIC, 1, {"ok": True}))
        block[24] ^= 0xFF
        with self.assertRaises(MetadataCorruptError):
            parse_metadata_block(bytes(block), NAT_MAGIC)

    def test_data_block_roundtrip(self):
        payload = bytes((index * 17 + 3) & 0xFF for index in range(DATA_PAYLOAD_SIZE))
        block = encode_data_block(2, 42, 3, payload)
        parsed = parse_data_block(block)
        self.assertEqual(parsed.version, 2)
        self.assertEqual(parsed.ino, 42)
        self.assertEqual(parsed.logical_index, 3)
        self.assertEqual(parsed.payload, payload)
        self.assertEqual(len(block), BLOCK_SIZE)

    def test_budget_peak_and_limit(self):
        budget = MemoryBudget(limit_bytes=100)
        budget.charge(40)
        budget.charge(30)
        self.assertEqual(budget.peak_bytes, 70)
        budget.release(30)
        self.assertEqual(budget.current_bytes, 40)
        with self.assertRaises(MemoryBudgetExceeded):
            budget.charge(100)


if __name__ == "__main__":
    unittest.main()
