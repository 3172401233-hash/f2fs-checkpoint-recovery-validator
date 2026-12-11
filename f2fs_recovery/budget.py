"""Fixed-budget memory accounting for recovery metadata.

The recovery path is streaming: block devices are read one block at a time and
only metadata records needed for arbitration are retained.  The budget counts
retained parser objects plus transient block buffers.  It is intentionally an
application-level working-set budget; Python runtime/allocator overhead is not
part of the recovery contract.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

MEMORY_BUDGET_BYTES = 2 * 1024 * 1024


class MemoryBudgetExceeded(RuntimeError):
    pass


@dataclass
class MemoryBudget:
    limit_bytes: int = MEMORY_BUDGET_BYTES
    current_bytes: int = 0
    peak_bytes: int = 0

    def charge(self, size: int) -> None:
        if size < 0:
            raise ValueError("memory charge cannot be negative")
        self.current_bytes += size
        if self.current_bytes > self.peak_bytes:
            self.peak_bytes = self.current_bytes
        if self.current_bytes > self.limit_bytes:
            raise MemoryBudgetExceeded(
                f"recovery memory {self.current_bytes} exceeds budget {self.limit_bytes}"
            )

    def release(self, size: int) -> None:
        if size < 0:
            raise ValueError("memory release cannot be negative")
        self.current_bytes = max(0, self.current_bytes - size)

    @contextmanager
    def temporary(self, size: int) -> Iterator[None]:
        self.charge(size)
        try:
            yield
        finally:
            self.release(size)
