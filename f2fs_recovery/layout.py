"""Block layout and checksum primitives.

All metadata blocks use a 24-byte little-endian header followed by a UTF-8
JSON body:

    magic[8] | version u64 | crc32(body) u32 | body_len u32

Data blocks use a 32-byte header followed by deterministic payload bytes.
"""

from __future__ import annotations

import json
import os
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import MetadataCorruptError

BLOCK_SIZE = 4096
METADATA_HEADER = struct.Struct("<8sQII")
METADATA_HEADER_SIZE = METADATA_HEADER.size
DATA_HEADER = struct.Struct("<8sQIIII")
DATA_HEADER_SIZE = DATA_HEADER.size
DATA_PAYLOAD_SIZE = BLOCK_SIZE - DATA_HEADER_SIZE

SB_MAGIC = b"F2FSB_SB"
CP_HEADER_MAGIC = b"F2FSCPHD"
CP_PAYLOAD_MAGIC = b"F2FSCPPL"
CP_TAIL_MAGIC = b"F2FSCPTL"
NAT_MAGIC = b"F2FSNATB"
SIT_MAGIC = b"F2FSSITB"
SSA_MAGIC = b"F2FSSSAB"
ORPHAN_MAGIC = b"F2FSORPH"
NODE_MAGIC = b"F2FSNODE"
DATA_MAGIC = b"F2FSDATA"


@dataclass(frozen=True)
class Layout:
    image_blocks: int = 1024
    cp_slot_bases: tuple[int, ...] = (8, 16)
    cp_payload_offset: int = 1
    cp_tail_offset: int = 2
    nat_base: int = 32
    sit_base: int = 48
    ssa_base: int = 64
    orphan_base: int = 80
    data_base: int = 256
    data_blocks: int = 512
    node_base: int = 768
    node_blocks: int = 256
    segment_blocks: int = 64

    @property
    def image_bytes(self) -> int:
        return self.image_blocks * BLOCK_SIZE

    def table_block(self, base: int, generation: int) -> int:
        """Use one block per checkpoint generation, immediately after base."""
        return base + generation - 1

    @classmethod
    def for_throughput(cls, mib: int) -> "Layout":
        data_blocks = mib * 256 + 512
        node_base = 256 + data_blocks
        node_blocks = 1024
        image_blocks = node_base + node_blocks
        return cls(
            image_blocks=image_blocks,
            data_blocks=data_blocks,
            node_base=node_base,
            node_blocks=node_blocks,
        )


def crc32_bytes(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def encode_metadata_block(magic: bytes, version: int, obj: dict[str, Any]) -> bytes:
    body = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(magic) != 8:
        raise ValueError("metadata magic must be exactly 8 bytes")
    if len(body) > BLOCK_SIZE - METADATA_HEADER_SIZE:
        raise MetadataCorruptError(f"metadata body too large: {len(body)}")
    header = METADATA_HEADER.pack(magic, version, crc32_bytes(body), len(body))
    block = bytearray(BLOCK_SIZE)
    block[:METADATA_HEADER_SIZE] = header
    block[METADATA_HEADER_SIZE : METADATA_HEADER_SIZE + len(body)] = body
    return bytes(block)


@dataclass(frozen=True)
class ParsedMetadata:
    magic: bytes
    version: int
    checksum: int
    body_length: int
    obj: dict[str, Any]


def parse_metadata_block(block: bytes, expected_magic: bytes | None = None) -> ParsedMetadata:
    if len(block) != BLOCK_SIZE:
        raise MetadataCorruptError(f"block length is {len(block)}, expected {BLOCK_SIZE}")
    magic = block[:8]
    if expected_magic is not None and magic != expected_magic:
        raise MetadataCorruptError(f"bad magic {magic!r}, expected {expected_magic!r}")
    _magic, version, checksum, body_length = METADATA_HEADER.unpack_from(block, 0)
    if body_length > BLOCK_SIZE - METADATA_HEADER_SIZE:
        raise MetadataCorruptError(f"metadata body length out of range: {body_length}")
    body = block[METADATA_HEADER_SIZE : METADATA_HEADER_SIZE + body_length]
    actual_crc = crc32_bytes(body)
    if actual_crc != checksum:
        raise MetadataCorruptError(
            f"CRC mismatch for {magic!r}: header={checksum:08x} actual={actual_crc:08x}"
        )
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MetadataCorruptError(f"invalid JSON metadata in {magic!r}: {exc}") from exc
    if not isinstance(obj, dict):
        raise MetadataCorruptError(f"metadata body is not a JSON object in {magic!r}")
    return ParsedMetadata(magic, version, checksum, body_length, obj)


def encode_data_block(
    version: int,
    ino: int,
    logical_index: int,
    payload: bytes,
) -> bytes:
    if len(payload) != DATA_PAYLOAD_SIZE:
        raise ValueError(f"data payload must be {DATA_PAYLOAD_SIZE} bytes, got {len(payload)}")
    header = DATA_HEADER.pack(
        DATA_MAGIC,
        version,
        ino & 0xFFFFFFFF,
        logical_index & 0xFFFFFFFF,
        crc32_bytes(payload),
        0,
    )
    block = bytearray(BLOCK_SIZE)
    block[:DATA_HEADER_SIZE] = header
    block[DATA_HEADER_SIZE:] = payload
    return bytes(block)


@dataclass(frozen=True)
class ParsedDataBlock:
    version: int
    ino: int
    logical_index: int
    checksum: int
    payload: bytes


def parse_data_block(block: bytes) -> ParsedDataBlock:
    if len(block) != BLOCK_SIZE:
        raise MetadataCorruptError("data block has wrong length")
    magic, version, ino, logical_index, checksum, _reserved = DATA_HEADER.unpack_from(block, 0)
    if magic != DATA_MAGIC:
        raise MetadataCorruptError(f"bad data magic {magic!r}")
    payload = block[DATA_HEADER_SIZE:]
    if crc32_bytes(payload) != checksum:
        raise MetadataCorruptError("data payload CRC mismatch")
    return ParsedDataBlock(version, ino, logical_index, checksum, payload)


class ImageBuffer:
    """In-memory disk image used by the deterministic crash injector."""

    def __init__(self, image_blocks: int):
        self.image_blocks = image_blocks
        self.data = bytearray(image_blocks * BLOCK_SIZE)

    def write_block(self, block_index: int, block: bytes, offset: int = 0) -> None:
        if len(block) != BLOCK_SIZE:
            raise ValueError("write_block requires a full 4096-byte block")
        start = block_index * BLOCK_SIZE + offset
        end = start + len(block)
        if end > len(self.data):
            raise IndexError(f"block {block_index} write exceeds image")
        self.data[start:end] = block

    def write_partial(self, block_index: int, data: bytes, offset: int = 0) -> None:
        start = block_index * BLOCK_SIZE + offset
        end = start + len(data)
        if end > len(self.data):
            raise IndexError("partial write exceeds image")
        self.data[start:end] = data

    def write_metadata(
        self,
        block_index: int,
        magic: bytes,
        version: int,
        obj: dict[str, Any],
    ) -> None:
        self.write_block(block_index, encode_metadata_block(magic, version, obj))

    def bytes(self) -> bytes:
        return bytes(self.data)

    def write_file(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(self.data)
        os.replace(temporary, path)


class BlockFile:
    """Random-access read-only block device for recovery."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.fd = os.open(self.path, os.O_RDONLY)
        self.size = os.fstat(self.fd).st_size
        self.block_count = self.size // BLOCK_SIZE

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> "BlockFile":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def read_at(self, offset: int, size: int) -> bytes:
        data = os.pread(self.fd, size, offset)
        if len(data) != size:
            raise MetadataCorruptError(
                f"short read at offset {offset}: wanted {size}, got {len(data)}"
            )
        return data

    def read_block(self, block_index: int) -> bytes:
        if block_index < 0 or block_index >= self.block_count:
            raise MetadataCorruptError(f"block index {block_index} out of range")
        return self.read_at(block_index * BLOCK_SIZE, BLOCK_SIZE)
