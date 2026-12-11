"""Stable error types for the F2FS recovery validator."""


class F2FSRecoveryError(Exception):
    """Base class for all validator and recovery errors."""


class MetadataCorruptError(F2FSRecoveryError):
    """A block has a bad magic, length or CRC."""


class CheckpointInvalidError(F2FSRecoveryError):
    """A checkpoint pack is incomplete, torn or internally inconsistent."""


class NoTrustedCheckpointError(CheckpointInvalidError):
    """No complete and checksum-valid checkpoint pack exists."""


class MappingConsistencyError(F2FSRecoveryError):
    """Recovered NAT, node, data or SSA mappings disagree."""


class CrashInjected(Exception):
    """Raised by the deterministic crash injector at a requested write point."""

    def __init__(self, crash_point: str):
        self.crash_point = crash_point
        super().__init__(f"crash injected at {crash_point}")
