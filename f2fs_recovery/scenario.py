"""Deterministic workload generation and checkpoint write-order injection."""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from dataclasses import asdict
from typing import Any

from .budget import MemoryBudget  # noqa: F401  (re-exported for callers)
from .errors import CrashInjected
from .layout import (
    BLOCK_SIZE,
    DATA_HEADER_SIZE,
    DATA_PAYLOAD_SIZE,
    CP_HEADER_MAGIC,
    CP_PAYLOAD_MAGIC,
    CP_TAIL_MAGIC,
    DATA_MAGIC,
    Layout,
    NAT_MAGIC,
    NODE_MAGIC,
    ORPHAN_MAGIC,
    SB_MAGIC,
    SIT_MAGIC,
    SSA_MAGIC,
    ImageBuffer,
    crc32_bytes,
    encode_data_block,
    encode_metadata_block,
)

ROOT_INO = 2
ORPHAN_V1_INO_BASE = 900

CRASH_POINTS: tuple[str, ...] = (
    "no_checkpoint",
    "no_crash",
    "mid_data",
    "after_data",
    "mid_node",
    "after_node",
    "mid_nat",
    "after_nat",
    "mid_sit",
    "after_sit",
    "mid_ssa",
    "after_ssa",
    "mid_orphan",
    "after_orphan",
    "mid_payload",
    "after_payload",
    "mid_header",
    "after_header",
    "mid_tail",
    "after_tail",
    "torn_header",
)

NO_CHECKPOINT = CRASH_POINTS[0]
NO_CRASH = CRASH_POINTS[1]

COMMITTED_V2_POINTS = frozenset({"no_crash", "after_tail"})


def expected_version_for(crash_point: str) -> int:
    return 2 if crash_point in COMMITTED_V2_POINTS else 1


def is_crashed_point(crash_point: str) -> bool:
    return crash_point != "no_crash"


def deterministic_payload(seed: int, version: int, ino: int, logical_index: int) -> bytes:
    """Return the fixed 4064-byte payload expected at one logical block."""
    prefix = (
        f"f2fs-validator|seed={seed}|gen={version}|ino={ino}|block={logical_index}|"
    ).encode("utf-8")
    chunks: list[bytes] = []
    total = 0
    counter = 0
    while total < DATA_PAYLOAD_SIZE:
        chunk = hashlib.sha256(prefix + counter.to_bytes(4, "little")).digest()
        chunks.append(chunk)
        total += len(chunk)
        counter += 1
    return b"".join(chunks)[:DATA_PAYLOAD_SIZE]


class Allocator:
    def __init__(self, start: int, limit: int):
        self.cursor = start
        self.limit = limit

    def alloc(self, count: int = 1) -> int:
        if count <= 0:
            raise ValueError("allocation count must be positive")
        if self.cursor + count > self.limit:
            raise MemoryError(
                f"region exhausted: cursor={self.cursor} count={count} limit={self.limit}"
            )
        start = self.cursor
        self.cursor += count
        return start


@dataclass
class FileRecord:
    ino: int
    name: str
    node_block: int
    blocks: list[int] = field(default_factory=list)

    @property
    def size(self) -> int:
        return len(self.blocks) * DATA_PAYLOAD_SIZE


@dataclass
class GenerationState:
    version: int
    seed: int
    layout: Layout
    root_node_block: int
    files: dict[int, FileRecord]
    orphans: list[int]
    orphan_nodes: dict[int, int]
    orphan_data: dict[int, list[int]]
    nat_block: int
    sit_block: int
    ssa_block: int
    orphan_block: int

    def regular_files(self) -> list[FileRecord]:
        return [record for ino, record in sorted(self.files.items()) if ino != ROOT_INO]

    def all_node_blocks(self, include_orphans: bool = True) -> list[int]:
        blocks = [self.root_node_block]
        blocks.extend(record.node_block for record in self.regular_files())
        if include_orphans:
            blocks.extend(self.orphan_nodes[ino] for ino in self.orphans)
        return blocks

    def all_data_blocks(self, include_orphans: bool = True) -> list[int]:
        blocks: list[int] = []
        for record in self.regular_files():
            blocks.extend(record.blocks)
        if include_orphans:
            for ino in self.orphans:
                blocks.extend(self.orphan_data[ino])
        return blocks

    def segment_counts(self, include_orphans: bool = True) -> dict[int, int]:
        counts: dict[int, int] = {}
        for block in self.all_node_blocks(include_orphans):
            segment = block // self.layout.segment_blocks
            counts[segment] = counts.get(segment, 0) + 1
        for block in self.all_data_blocks(include_orphans):
            segment = block // self.layout.segment_blocks
            counts[segment] = counts.get(segment, 0) + 1
        return dict(sorted(counts.items()))

    def post_cleanup_segment_counts(self) -> dict[int, int]:
        return self.segment_counts(include_orphans=False)


def plan_generation(
    seed: int,
    version: int,
    layout: Layout,
    large_blocks: int | None = None,
) -> GenerationState:
    """Allocate a deterministic consistent generation in the image."""
    rng = random.Random(seed * 1_000_003 + version * 97)
    data_alloc = Allocator(layout.data_base, layout.data_base + layout.data_blocks)
    node_alloc = Allocator(layout.node_base, layout.node_base + layout.node_blocks)
    if version == 2:
        # Keep the old generation untouched at low offsets while writing a new
        # generation at a high water mark.
        data_alloc.cursor = layout.data_base + 256
        node_alloc.cursor = layout.node_base + 128

    root_node = node_alloc.alloc(1)
    root = FileRecord(ROOT_INO, "/", root_node, [])
    files: dict[int, FileRecord] = {ROOT_INO: root}
    orphans: list[int] = []
    orphan_nodes: dict[int, int] = {}
    orphan_data: dict[int, list[int]] = {}

    if version == 1:
        file_count = 5 + seed
        for index in range(file_count):
            ino = ROOT_INO + 1 + index
            block_count = 1 + ((index * 3 + seed) % 4)
            start = data_alloc.alloc(block_count)
            node_block = node_alloc.alloc(1)
            files[ino] = FileRecord(
                ino,
                f"file-{ino:03d}-v1.dat",
                node_block,
                list(range(start, start + block_count)),
            )
        orphan_ino = ORPHAN_V1_INO_BASE + seed
        orphan_count = 2
        data_start = data_alloc.alloc(orphan_count)
        orphan_data[orphan_ino] = list(range(data_start, data_start + orphan_count))
        orphan_nodes[orphan_ino] = node_alloc.alloc(1)
        orphans.append(orphan_ino)
    else:
        retained_count = 5 + seed
        deleted_ino = ROOT_INO + retained_count
        for index in range(retained_count - 1):
            ino = ROOT_INO + 1 + index
            if large_blocks is not None and index == 0:
                block_count = large_blocks
            else:
                block_count = 1 + ((index * 5 + seed + version) % 5)
            start = data_alloc.alloc(block_count)
            node_block = node_alloc.alloc(1)
            files[ino] = FileRecord(
                ino,
                f"file-{ino:03d}-v2.dat",
                node_block,
                list(range(start, start + block_count)),
            )
        for extra_index in range(2):
            ino = ROOT_INO + retained_count + 1 + extra_index
            block_count = 2 + ((seed + extra_index) % 3)
            start = data_alloc.alloc(block_count)
            node_block = node_alloc.alloc(1)
            files[ino] = FileRecord(
                ino,
                f"new-file-{ino:03d}.dat",
                node_block,
                list(range(start, start + block_count)),
            )
        orphan_count = 3 + (seed % 2)
        data_start = data_alloc.alloc(orphan_count)
        orphan_data[deleted_ino] = list(range(data_start, data_start + orphan_count))
        orphan_nodes[deleted_ino] = node_alloc.alloc(1)
        orphans.append(deleted_ino)

    return GenerationState(
        version=version,
        seed=seed,
        layout=layout,
        root_node_block=root_node,
        files=files,
        orphans=orphans,
        orphan_nodes=orphan_nodes,
        orphan_data=orphan_data,
        nat_block=layout.table_block(layout.nat_base, version),
        sit_block=layout.table_block(layout.sit_base, version),
        ssa_block=layout.table_block(layout.ssa_base, version),
        orphan_block=layout.table_block(layout.orphan_base, version),
    )


def write_superblock(buf: ImageBuffer, layout: Layout, seed: int) -> None:
    obj = {
        "format": "f2fs-checkpoint-recovery-validator",
        "format_version": 1,
        "seed": seed,
        "block_size": BLOCK_SIZE,
        "layout": asdict(layout),
    }
    for block_index in (0, 1):
        buf.write_metadata(block_index, SB_MAGIC, 1, obj)


def write_data_block_for(
    buf: ImageBuffer,
    seed: int,
    version: int,
    ino: int,
    logical_index: int,
    physical_block: int,
) -> None:
    payload = deterministic_payload(seed, version, ino, logical_index)
    buf.write_block(
        physical_block,
        encode_data_block(version, ino, logical_index, payload),
    )


def write_all_data(buf: ImageBuffer, state: GenerationState) -> None:
    for record in state.regular_files():
        for logical_index, physical in enumerate(record.blocks):
            write_data_block_for(
                buf, state.seed, state.version, record.ino, logical_index, physical
            )
    for orphan_ino in state.orphans:
        for logical_index, physical in enumerate(state.orphan_data[orphan_ino]):
            write_data_block_for(
                buf, state.seed, state.version, orphan_ino, logical_index, physical
            )


def node_object(
    ino: int,
    name: str,
    node_block: int,
    blocks: list[int],
    version: int,
) -> dict[str, Any]:
    extents = group_extents(blocks)
    return {
        "nid": ino,
        "ino": ino,
        "name": name,
        "node_block": node_block,
        "generation": version,
        "extents": extents,
        "size": len(blocks) * DATA_PAYLOAD_SIZE,
    }


def group_extents(blocks: list[int]) -> list[list[int]]:
    extents: list[list[int]] = []
    for physical in blocks:
        if extents and physical == extents[-1][0] + extents[-1][1]:
            extents[-1][1] += 1
        else:
            extents.append([physical, 1])
    return extents


def write_all_nodes(buf: ImageBuffer, state: GenerationState) -> None:
    root = state.files[ROOT_INO]
    buf.write_metadata(
        root.node_block,
        NODE_MAGIC,
        state.version,
        node_object(ROOT_INO, "/", root.node_block, [], state.version),
    )
    for record in state.regular_files():
        buf.write_metadata(
            record.node_block,
            NODE_MAGIC,
            state.version,
            node_object(
                record.ino,
                record.name,
                record.node_block,
                record.blocks,
                state.version,
            ),
        )
    for orphan_ino in state.orphans:
        node_block = state.orphan_nodes[orphan_ino]
        buf.write_metadata(
            node_block,
            NODE_MAGIC,
            state.version,
            node_object(
                orphan_ino,
                f"orphan-{orphan_ino}",
                node_block,
                state.orphan_data[orphan_ino],
                state.version,
            ),
        )


def write_nat(buf: ImageBuffer, state: GenerationState) -> None:
    entries = [
        {
            "ino": ROOT_INO,
            "nid": ROOT_INO,
            "node_block": state.root_node_block,
            "generation": state.version,
        }
    ]
    for record in state.regular_files():
        entries.append(
            {
                "ino": record.ino,
                "nid": record.ino,
                "node_block": record.node_block,
                "generation": state.version,
            }
        )
    for orphan_ino in state.orphans:
        entries.append(
            {
                "ino": orphan_ino,
                "nid": orphan_ino,
                "node_block": state.orphan_nodes[orphan_ino],
                "generation": state.version,
                "orphan": True,
            }
        )
    buf.write_metadata(
        state.nat_block, NAT_MAGIC, state.version, {"entries": entries}
    )


def write_sit(buf: ImageBuffer, state: GenerationState) -> None:
    segments = [
        {"segment": segment, "valid_blocks": count}
        for segment, count in state.segment_counts(include_orphans=True).items()
    ]
    buf.write_metadata(state.sit_block, SIT_MAGIC, state.version, {"segments": segments})


def write_ssa(buf: ImageBuffer, state: GenerationState) -> None:
    entries: list[dict[str, int]] = []
    for record in state.regular_files():
        for start, count in group_extents(record.blocks):
            entries.append(
                {"block": start, "count": count, "ino": record.ino, "index": 0}
            )
    for orphan_ino in state.orphans:
        for start, count in group_extents(state.orphan_data[orphan_ino]):
            entries.append(
                {"block": start, "count": count, "ino": orphan_ino, "index": 0}
            )
    buf.write_metadata(state.ssa_block, SSA_MAGIC, state.version, {"entries": entries})


def write_orphan_table(buf: ImageBuffer, state: GenerationState) -> None:
    buf.write_metadata(
        state.orphan_block,
        ORPHAN_MAGIC,
        state.version,
        {"orphans": list(state.orphans)},
    )


def cp_payload_object(state: GenerationState, pack_id: int, cp_version: int) -> dict[str, Any]:
    payload = {
        "format": "f2fs-checkpoint-pack",
        "pack_id": pack_id,
        "checkpoint_version": cp_version,
        "seed": state.seed,
        "generation": state.version,
        "nat_block": state.nat_block,
        "sit_block": state.sit_block,
        "ssa_block": state.ssa_block,
        "orphan_block": state.orphan_block,
        "root_ino": ROOT_INO,
        "root_node_block": state.root_node_block,
        "files": [
            {
                "ino": record.ino,
                "name": record.name,
                "node_block": record.node_block,
                "extents": group_extents(record.blocks),
            }
            for record in state.regular_files()
        ],
        "orphans": list(state.orphans),
        "segment_blocks": state.layout.segment_blocks,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    payload["state_digest"] = digest
    return payload


def write_cp_pack(
    buf: ImageBuffer,
    layout: Layout,
    slot_index: int,
    pack_id: int,
    cp_version: int,
    state: GenerationState,
) -> None:
    base = layout.cp_slot_bases[slot_index]
    payload_block = base + layout.cp_payload_offset
    header_block = base
    tail_block = base + layout.cp_tail_offset

    payload_obj = cp_payload_object(state, pack_id, cp_version)
    payload_bytes = encode_metadata_block(CP_PAYLOAD_MAGIC, cp_version, payload_obj)
    buf.write_block(payload_block, payload_bytes)
    payload_crc = int.from_bytes(payload_bytes[16:20], "little")

    header_obj = {
        "pack_id": pack_id,
        "checkpoint_version": cp_version,
        "payload_block": payload_block,
        "payload_crc": payload_crc,
        "tail_block": tail_block,
        "format": "f2fs-checkpoint-header-v1",
    }
    header_bytes = encode_metadata_block(CP_HEADER_MAGIC, cp_version, header_obj)
    buf.write_block(header_block, header_bytes)

    tail_obj = {
        "pack_id": pack_id,
        "checkpoint_version": cp_version,
        "header_sha256": hashlib.sha256(header_bytes).hexdigest(),
        "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
        "commit": True,
    }
    tail_bytes = encode_metadata_block(CP_TAIL_MAGIC, cp_version, tail_obj)
    buf.write_block(tail_block, tail_bytes)


@dataclass
class BuildResult:
    image: ImageBuffer
    crash_point: str
    expected_version: int
    crashed: bool
    state1: GenerationState | None
    state2: GenerationState | None


def _write_partial_metadata(buf: ImageBuffer, block: int, encoded: bytes, prefix: int) -> None:
    buf.write_partial(block, encoded[: min(prefix, len(encoded))])


def build_crashed_image(
    seed: int,
    crash_point: str,
    layout: Layout | None = None,
    large_blocks: int | None = None,
) -> BuildResult:
    if crash_point not in CRASH_POINTS:
        raise ValueError(f"unknown crash point: {crash_point}")
    layout = layout or Layout()
    buf = ImageBuffer(layout.image_blocks)
    write_superblock(buf, layout, seed)

    state1 = plan_generation(seed, 1, layout)
    write_all_data(buf, state1)
    write_all_nodes(buf, state1)
    write_nat(buf, state1)
    write_sit(buf, state1)
    write_ssa(buf, state1)
    write_orphan_table(buf, state1)
    write_cp_pack(buf, layout, 0, pack_id=0, cp_version=1, state=state1)
    write_cp_pack(buf, layout, 1, pack_id=1, cp_version=1, state=state1)

    if crash_point == "no_checkpoint":
        return BuildResult(buf, crash_point, 1, True, state1, None)

    state2 = plan_generation(seed, 2, layout, large_blocks=large_blocks)
    point = crash_point

    data_tasks: list[tuple[int, int, int]] = []
    for record in state2.regular_files():
        for index, physical in enumerate(record.blocks):
            data_tasks.append((record.ino, index, physical))
    for orphan_ino in state2.orphans:
        for index, physical in enumerate(state2.orphan_data[orphan_ino]):
            data_tasks.append((orphan_ino, index, physical))

    if point == "mid_data":
        half = max(1, len(data_tasks) // 2)
        for ino, index, physical in data_tasks[:half]:
            write_data_block_for(buf, seed, 2, ino, index, physical)
        return BuildResult(buf, point, expected_version_for(point), True, state1, state2)
    for ino, index, physical in data_tasks:
        write_data_block_for(buf, seed, 2, ino, index, physical)
    if point == "after_data":
        return BuildResult(buf, point, 1, True, state1, state2)

    node_tasks: list[tuple[int, str, int, list[int]]] = [
        (ROOT_INO, "/", state2.root_node_block, [])
    ]
    for record in state2.regular_files():
        node_tasks.append((record.ino, record.name, record.node_block, record.blocks))
    for orphan_ino in state2.orphans:
        node_tasks.append(
            (
                orphan_ino,
                f"orphan-{orphan_ino}",
                state2.orphan_nodes[orphan_ino],
                state2.orphan_data[orphan_ino],
            )
        )
    if point == "mid_node":
        half = max(1, len(node_tasks) // 2)
        for ino, name, node_block, blocks in node_tasks[:half]:
            buf.write_metadata(
                node_block,
                NODE_MAGIC,
                2,
                node_object(ino, name, node_block, blocks, 2),
            )
        return BuildResult(buf, point, 1, True, state1, state2)
    for ino, name, node_block, blocks in node_tasks:
        buf.write_metadata(
            node_block,
            NODE_MAGIC,
            2,
            node_object(ino, name, node_block, blocks, 2),
        )
    if point == "after_node":
        return BuildResult(buf, point, 1, True, state1, state2)

    nat_bytes = encode_metadata_block(
        NAT_MAGIC,
        2,
        {
            "entries": [
                {"ino": ROOT_INO, "nid": ROOT_INO, "node_block": state2.root_node_block},
                *[
                    {"ino": record.ino, "nid": record.ino, "node_block": record.node_block}
                    for record in state2.regular_files()
                ],
                *[
                    {
                        "ino": orphan_ino,
                        "nid": orphan_ino,
                        "node_block": state2.orphan_nodes[orphan_ino],
                        "orphan": True,
                    }
                    for orphan_ino in state2.orphans
                ],
            ]
        },
    )
    if point == "mid_nat":
        _write_partial_metadata(buf, state2.nat_block, nat_bytes, 180)
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(state2.nat_block, nat_bytes)
    if point == "after_nat":
        return BuildResult(buf, point, 1, True, state1, state2)

    sit_bytes = encode_metadata_block(
        SIT_MAGIC,
        2,
        {"segments": [
            {"segment": segment, "valid_blocks": count}
            for segment, count in state2.segment_counts(include_orphans=True).items()
        ]},
    )
    if point == "mid_sit":
        _write_partial_metadata(buf, state2.sit_block, sit_bytes, 180)
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(state2.sit_block, sit_bytes)
    if point == "after_sit":
        return BuildResult(buf, point, 1, True, state1, state2)

    ssa_entries: list[dict[str, int]] = []
    for record in state2.regular_files():
        for start, count in group_extents(record.blocks):
            ssa_entries.append(
                {"block": start, "count": count, "ino": record.ino, "index": 0}
            )
    for orphan_ino in state2.orphans:
        for start, count in group_extents(state2.orphan_data[orphan_ino]):
            ssa_entries.append(
                {"block": start, "count": count, "ino": orphan_ino, "index": 0}
            )
    ssa_bytes = encode_metadata_block(SSA_MAGIC, 2, {"entries": ssa_entries})
    if point == "mid_ssa":
        _write_partial_metadata(buf, state2.ssa_block, ssa_bytes, 220)
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(state2.ssa_block, ssa_bytes)
    if point == "after_ssa":
        return BuildResult(buf, point, 1, True, state1, state2)

    orphan_bytes = encode_metadata_block(
        ORPHAN_MAGIC, 2, {"orphans": list(state2.orphans)}
    )
    if point == "mid_orphan":
        _write_partial_metadata(buf, state2.orphan_block, orphan_bytes, 120)
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(state2.orphan_block, orphan_bytes)
    if point == "after_orphan":
        return BuildResult(buf, point, 1, True, state1, state2)

    base = layout.cp_slot_bases[0]
    payload_block = base + layout.cp_payload_offset
    header_block = base
    tail_block = base + layout.cp_tail_offset
    payload_obj = cp_payload_object(state2, pack_id=2, cp_version=2)
    payload_bytes = encode_metadata_block(CP_PAYLOAD_MAGIC, 2, payload_obj)
    if point == "mid_payload":
        _write_partial_metadata(buf, payload_block, payload_bytes, 220)
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(payload_block, payload_bytes)
    if point == "after_payload":
        return BuildResult(buf, point, 1, True, state1, state2)

    payload_crc = int.from_bytes(payload_bytes[16:20], "little")
    header_obj = {
        "pack_id": 2,
        "checkpoint_version": 2,
        "payload_block": payload_block,
        "payload_crc": payload_crc,
        "tail_block": tail_block,
        "format": "f2fs-checkpoint-header-v1",
    }
    header_bytes = bytearray(encode_metadata_block(CP_HEADER_MAGIC, 2, header_obj))
    if point == "mid_header":
        _write_partial_metadata(buf, header_block, bytes(header_bytes), 180)
        return BuildResult(buf, point, 1, True, state1, state2)
    if point == "torn_header":
        header_bytes[120] ^= 0xFF
        buf.write_block(header_block, bytes(header_bytes))
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(header_block, bytes(header_bytes))
    if point == "after_header":
        return BuildResult(buf, point, 1, True, state1, state2)

    tail_obj = {
        "pack_id": 2,
        "checkpoint_version": 2,
        "header_sha256": hashlib.sha256(bytes(header_bytes)).hexdigest(),
        "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
        "commit": True,
    }
    tail_bytes = encode_metadata_block(CP_TAIL_MAGIC, 2, tail_obj)
    if point == "mid_tail":
        _write_partial_metadata(buf, tail_block, tail_bytes, 160)
        return BuildResult(buf, point, 1, True, state1, state2)
    buf.write_block(tail_block, tail_bytes)
    if point == "after_tail":
        return BuildResult(buf, point, 2, True, state1, state2)

    if point == "no_crash":
        return BuildResult(buf, point, 2, False, state1, state2)

    raise CrashInjected(point)
