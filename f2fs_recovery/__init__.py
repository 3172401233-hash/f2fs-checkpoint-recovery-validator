"""Deterministic F2FS checkpoint crash-recovery validator.

The package models the small on-disk protocol used by the acceptance harness:
checkpoint packs, NAT, SIT, SSA, node blocks, data blocks and orphan lists.
Recovery never promotes a torn or checksum-invalid checkpoint pack.
"""

from .budget import MemoryBudget, MEMORY_BUDGET_BYTES
from .errors import (
    F2FSRecoveryError,
    CheckpointInvalidError,
    MetadataCorruptError,
    CrashInjected,
)
from .recovery import recover_image

__version__ = "1.0.0"
__all__ = [
    "MemoryBudget",
    "MEMORY_BUDGET_BYTES",
    "F2FSRecoveryError",
    "CheckpointInvalidError",
    "MetadataCorruptError",
    "CrashInjected",
    "recover_image",
    "__version__",
]


def __getattr__(name: str):
    if name == "run_acceptance":
        from .acceptance import run_acceptance

        return run_acceptance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
