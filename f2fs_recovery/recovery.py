"""Crash recovery and canonical-view reconciliation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .budget import MEMORY_BUDGET_BYTES, MemoryBudget
from .errors import NoTrustedCheckpointError
from .layout import (
    BLOCK_SIZE,
    CP_HEADER_MAGIC,
    CP_PAYLOAD_MAGIC,
    CP_TAIL_MAGIC,
    DATA_MAGIC,
    NAT_MAGIC,
    NODE_MAGIC,
    ORPHAN_MAGIC,
    SIT_MAGIC,
    SSA_MAGIC,
    BlockFile,
    Layout,
    parse_data_block,
    parse_metadata_block,
)


def _metadata_object(
    device: BlockFile,
    block: int,
    magic: bytes,
    budget: MemoryBudget,
    expected_version: int | None = None,
) -> tuple[dict[str, Any], int]:
    with budget.temporary(BLOCK_SIZE):
        raw = device.read_block(block)
        parsed = parse_metadata_block(raw, magic)
    budget.charge(len(json.dumps(parsed.obj, sort_keys=True).encode("utf-8")))
    if expected_version is not None and parsed.version != expected_version:
        raise ValueError(
            f"{magic.decode()} block {block} version {parsed.version} != checkpoint {expected_version}"
        )
    return parsed.obj, parsed.version


def _load_pack(
    device: BlockFile,
    layout: Layout,
    slot_index: int,
    budget: MemoryBudget,
) -> dict[str, Any]:
    base = layout.cp_slot_bases[slot_index]
    info: dict[str, Any] = {
        "slot": slot_index,
        "base": base,
        "valid": False,
        "pack_id": None,
        "checkpoint_version": None,
        "payload": None,
        "error": None,
    }
    try:
        with budget.temporary(BLOCK_SIZE):
            header_raw = device.read_block(base)
            header_parsed = parse_metadata_block(header_raw, CP_HEADER_MAGIC)
        header = header_parsed.obj
        payload_block = int(header["payload_block"])
        tail_block = int(header["tail_block"])

        with budget.temporary(BLOCK_SIZE):
            payload_raw = device.read_block(payload_block)
            payload_parsed = parse_metadata_block(payload_raw, CP_PAYLOAD_MAGIC)
        payload = payload_parsed.obj

        with budget.temporary(BLOCK_SIZE):
            tail_raw = device.read_block(tail_block)
            tail_parsed = parse_metadata_block(tail_raw, CP_TAIL_MAGIC)
        tail = tail_parsed.obj

        pack_id = int(header["pack_id"])
        cp_version = int(header["checkpoint_version"])
        if int(tail["pack_id"]) != pack_id:
            raise ValueError("header/tail pack id mismatch")
        if int(tail["checkpoint_version"]) != cp_version:
            raise ValueError("header/tail checkpoint version mismatch")
        if header_parsed.version != cp_version:
            raise ValueError("CP header metadata version mismatch")
        if payload_parsed.version != cp_version:
            raise ValueError("CP payload metadata version mismatch")
        if tail_parsed.version != cp_version:
            raise ValueError("CP tail metadata version mismatch")
        if int(header["payload_crc"]) != payload_parsed.checksum:
            raise ValueError("CP payload CRC mismatch")
        if hashlib.sha256(header_raw).hexdigest() != tail["header_sha256"]:
            raise ValueError("CP header digest mismatch")
        if hashlib.sha256(payload_raw).hexdigest() != tail["payload_sha256"]:
            raise ValueError("CP payload digest mismatch")
        if not bool(tail.get("commit", False)):
            raise ValueError("CP tail is not a commit marker")

        info.update(
            valid=True,
            pack_id=pack_id,
            checkpoint_version=cp_version,
            payload=payload,
        )
    except Exception as exc:  # torn packs are expected at injected crash points
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def _expand_extents(extents: list[list[int]]) -> list[int]:
    blocks: list[int] = []
    for extent in extents:
        if len(extent) != 2:
            raise ValueError(f"invalid extent: {extent!r}")
        start, count = int(extent[0]), int(extent[1])
        if count <= 0 or start < 0:
            raise ValueError(f"invalid extent range: {extent!r}")
        blocks.extend(range(start, start + count))
    return blocks


def recover_image(
    image_path: str | Path,
    budget: MemoryBudget | None = None,
    layout: Layout | None = None,
) -> dict[str, Any]:
    """Recover the unique trusted view from a crashed F2FS validator image."""
    budget = budget or MemoryBudget(MEMORY_BUDGET_BYTES)
    layout = layout or Layout()
    wrong_mappings: list[dict[str, Any]] = []
    lost_blocks: list[dict[str, Any]] = []
    ssa_errors: list[dict[str, Any]] = []
    generation_errors: list[dict[str, Any]] = []

    with BlockFile(image_path) as device:
        packs = [
            _load_pack(device, layout, slot_index, budget)
            for slot_index in range(len(layout.cp_slot_bases))
        ]
        valid_packs = [int(pack["pack_id"]) for pack in packs if pack["valid"]]
        trusted = max(
            (pack for pack in packs if pack["valid"]),
            key=lambda pack: (int(pack["checkpoint_version"]), int(pack["pack_id"])),
            default=None,
        )
        if trusted is None:
            raise NoTrustedCheckpointError(
                "no valid checkpoint pack; refusal to recover a half-committed image"
            )

        payload = trusted["payload"]
        generation = int(payload["checkpoint_version"])
        nat_block = int(payload["nat_block"])
        sit_block = int(payload["sit_block"])
        ssa_block = int(payload["ssa_block"])
        orphan_block = int(payload["orphan_block"])
        segment_blocks = int(payload.get("segment_blocks", layout.segment_blocks))

        nat_obj, nat_version = _metadata_object(
            device, nat_block, NAT_MAGIC, budget, generation
        )
        sit_obj, _ = _metadata_object(device, sit_block, SIT_MAGIC, budget, generation)
        ssa_obj, _ = _metadata_object(device, ssa_block, SSA_MAGIC, budget, generation)
        orphan_obj, _ = _metadata_object(
            device, orphan_block, ORPHAN_MAGIC, budget, generation
        )
        if nat_version != generation:
            generation_errors.append({"block": nat_block, "version": nat_version})

        sit_counts = {
            int(entry["segment"]): int(entry["valid_blocks"])
            for entry in sit_obj.get("segments", [])
        }
        ssa_by_block: dict[int, dict[str, Any]] = {}
        for entry in ssa_obj.get("entries", []):
            start = int(entry["block"])
            count = int(entry.get("count", 1))
            for physical in range(start, start + count):
                ssa_by_block[physical] = entry
        orphan_inos = sorted(int(ino) for ino in orphan_obj.get("orphans", []))
        orphan_set = set(orphan_inos)

        files: list[dict[str, Any]] = []
        owner_by_block: dict[int, int] = {}
        for entry in sorted(nat_obj.get("entries", []), key=lambda item: int(item["ino"])):
            ino = int(entry["ino"])
            node_block = int(entry["node_block"])
            try:
                node_obj, node_version = _metadata_object(
                    device, node_block, NODE_MAGIC, budget, generation
                )
            except Exception as exc:
                lost_blocks.append(
                    {"ino": ino, "node_block": node_block, "reason": str(exc)}
                )
                continue
            if node_version != generation:
                generation_errors.append({"ino": ino, "node_block": node_block})
            if int(node_obj.get("ino", -1)) != ino or int(node_obj.get("nid", -1)) != ino:
                wrong_mappings.append(
                    {
                        "ino": ino,
                        "node_block": node_block,
                        "reason": "NAT/node inode identity mismatch",
                    }
                )

            try:
                mapped_blocks = _expand_extents(node_obj.get("extents", []))
            except ValueError as exc:
                wrong_mappings.append({"ino": ino, "reason": str(exc)})
                mapped_blocks = []

            for logical_index, physical in enumerate(mapped_blocks):
                if physical in owner_by_block and owner_by_block[physical] != ino:
                    wrong_mappings.append(
                        {
                            "physical_block": physical,
                            "owner": ino,
                            "previous_owner": owner_by_block[physical],
                            "reason": "duplicate physical mapping",
                        }
                    )
                owner_by_block[physical] = ino
                try:
                    with budget.temporary(BLOCK_SIZE):
                        raw_data = device.read_block(physical)
                        data = parse_data_block(raw_data)
                except Exception as exc:
                    lost_blocks.append(
                        {
                            "ino": ino,
                            "logical_index": logical_index,
                            "physical_block": physical,
                            "reason": str(exc),
                        }
                    )
                    continue
                if data.version != generation:
                    generation_errors.append(
                        {"ino": ino, "physical_block": physical, "version": data.version}
                    )
                if data.ino != ino:
                    wrong_mappings.append(
                        {
                            "ino": ino,
                            "physical_block": physical,
                            "data_owner": data.ino,
                            "reason": "data block owner mismatch",
                        }
                    )
                if data.logical_index != logical_index:
                    wrong_mappings.append(
                        {
                            "ino": ino,
                            "physical_block": physical,
                            "expected_index": logical_index,
                            "actual_index": data.logical_index,
                            "reason": "data block logical offset mismatch",
                        }
                    )

            files.append(
                {
                    "ino": ino,
                    "name": node_obj.get("name"),
                    "node_block": node_block,
                    "blocks": mapped_blocks,
                    "size": int(node_obj.get("size", len(mapped_blocks) * 4064)),
                    "is_root": ino == 2,
                }
            )

        files_by_ino = {int(file_record["ino"]): file_record for file_record in files}
        cleaned_orphans: list[int] = []
        freed_blocks: list[int] = []
        for orphan_ino in orphan_inos:
            cleaned_orphans.append(orphan_ino)
            orphan_file = files_by_ino.get(orphan_ino)
            if orphan_file is not None:
                freed_blocks.append(int(orphan_file["node_block"]))
                freed_blocks.extend(int(block) for block in orphan_file["blocks"])

        active_files = [
            file_record
            for file_record in files
            if int(file_record["ino"]) not in orphan_set
        ]
        computed_counts: dict[int, int] = {}
        for file_record in active_files:
            counted_blocks = [int(file_record["node_block"])]
            counted_blocks.extend(int(block) for block in file_record["blocks"])
            for block in counted_blocks:
                segment = block // segment_blocks
                computed_counts[segment] = computed_counts.get(segment, 0) + 1
        computed_counts = dict(sorted(computed_counts.items()))

        adjusted_sit = dict(sit_counts)
        for block in freed_blocks:
            segment = block // segment_blocks
            adjusted_sit[segment] = max(0, adjusted_sit.get(segment, 0) - 1)
        adjusted_sit = {
            segment: count for segment, count in sorted(adjusted_sit.items()) if count > 0
        }
        for segment in sorted(set(adjusted_sit) | set(computed_counts)):
            if adjusted_sit.get(segment, 0) != computed_counts.get(segment, 0):
                wrong_mappings.append(
                    {
                        "segment": segment,
                        "sit_valid_blocks": adjusted_sit.get(segment, 0),
                        "recomputed_valid_blocks": computed_counts.get(segment, 0),
                        "reason": "segment count mismatch after orphan reclamation",
                    }
                )

        expected_ssa: dict[int, int] = {}
        for file_record in active_files:
            if file_record["is_root"]:
                continue
            for physical in file_record["blocks"]:
                expected_ssa[int(physical)] = int(file_record["ino"])
        for physical, ino in expected_ssa.items():
            entry = ssa_by_block.get(physical)
            if entry is None:
                ssa_errors.append(
                    {"block": physical, "ino": ino, "reason": "missing SSA entry"}
                )
            elif int(entry.get("ino", -1)) != ino:
                ssa_errors.append(
                    {
                        "block": physical,
                        "expected_owner": ino,
                        "actual_owner": entry.get("ino"),
                        "reason": "SSA owner mismatch",
                    }
                )
        for physical, entry in ssa_by_block.items():
            if int(physical) in expected_ssa:
                continue
            if int(entry.get("ino", -1)) in orphan_set:
                continue
            ssa_errors.append(
                {"block": physical, "entry": entry, "reason": "unreachable SSA entry"}
            )

        wrong_mappings.extend(generation_errors)

        canonical_view = {
            "trusted_pack_id": int(trusted["pack_id"]),
            "checkpoint_version": generation,
            "valid_packs": valid_packs,
            "files": [
                {
                    "ino": file_record["ino"],
                    "name": file_record["name"],
                    "node_block": file_record["node_block"],
                    "blocks": file_record["blocks"],
                }
                for file_record in sorted(active_files, key=lambda item: int(item["ino"]))
            ],
            "cleaned_orphans": cleaned_orphans,
            "segment_counts": computed_counts,
        }
        fingerprint = hashlib.sha256(
            json.dumps(canonical_view, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    return {
        "trusted_pack_id": int(trusted["pack_id"]),
        "recovered_version": generation,
        "valid_packs": valid_packs,
        "fingerprint": fingerprint,
        "files": files,
        "active_files": active_files,
        "orphans": orphan_inos,
        "orphans_cleaned": cleaned_orphans,
        "orphans_remaining": [],
        "lost_blocks": lost_blocks,
        "wrong_mappings": wrong_mappings,
        "ssa_errors": ssa_errors,
        "generation_errors": generation_errors,
        "segment_counts": computed_counts,
        "sit_counts_before_repair": sit_counts,
        "peak_mem_bytes": budget.peak_bytes,
        "pack_errors": [
            {"slot": pack["slot"], "error": pack["error"]}
            for pack in packs
            if not pack["valid"] and pack["error"] is not None
        ],
    }
