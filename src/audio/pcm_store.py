"""Spill long microphone captures to a private, auto-deleted mapping."""

import logging
import mmap
import tempfile
from collections.abc import Iterable
from typing import BinaryIO, cast

import numpy as np

from src.infra.async_submission import run_to_completion

_MEMORY_LIMIT = 32 * 1024 * 1024
_LOGGER = logging.getLogger("capswriter.audio.pcm_store")


class PcmStore:
    def __init__(self) -> None:
        self._memory = bytearray()
        self._file: BinaryIO | None = None
        self._disk_unavailable = False
        self.size = 0

    async def append(self, data: np.ndarray) -> None:
        chunk = data.data.cast("B")
        if self._disk_unavailable or self.size + len(chunk) <= _MEMORY_LIMIT:
            self._append(chunk)
        else:
            await run_to_completion(self._append, chunk)

    def _append(self, chunk: memoryview) -> None:
        if self._disk_unavailable or self.size + len(chunk) <= _MEMORY_LIMIT:
            self._memory.extend(chunk)
        else:
            self._write(chunk)
        self.size += len(chunk)

    @classmethod
    def assemble(cls, blocks: Iterable[np.ndarray], channels: int) -> np.ndarray:
        """Collect converted blocks in a worker, spilling under the capture limit."""
        store = cls()
        try:
            for block in blocks:
                if block.size:
                    data = np.ascontiguousarray(block, dtype=np.float32)
                    store._append(data.data.cast("B"))
            if store._file is not None:
                return store._map(channels)
            return np.frombuffer(store._memory, dtype=np.float32).reshape(-1, channels)
        finally:
            store.close()

    def _write(self, chunk: memoryview) -> None:
        try:
            if self._file is None:
                self._file = cast(
                    BinaryIO, tempfile.TemporaryFile(mode="w+b", buffering=0)
                )
                if self._file.write(self._memory) != self.size:
                    raise OSError("Incomplete recording spool initialization")
                self._memory.clear()
            if self._file.write(chunk) != len(chunk):
                raise OSError("Short recording spool write")
        except OSError:
            _LOGGER.warning("录音临时文件不可用，改用内存", exc_info=True)
            self._disk_unavailable = True
            if self._file is not None and not self._memory:
                self._file.seek(0)
                self._memory = bytearray(self._file.read(self.size))
                if len(self._memory) != self.size:
                    raise OSError("Cannot recover recording spool")
            self.close()
            self._memory.extend(chunk)

    async def samples(self, channels: int) -> np.ndarray:
        if self._file is None:
            return np.frombuffer(self._memory, dtype=np.float32).reshape(-1, channels)
        return await run_to_completion(self._map, channels)

    def _map(self, channels: int) -> np.ndarray:
        assert self._file is not None
        # The ndarray owns the mapping through its base memoryview, including
        # while detached archive workers are still reading the recording.
        try:
            view = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
            samples = np.frombuffer(view, dtype=np.float32)
        except OSError:
            self._file.seek(0)
            samples = np.frombuffer(self._file.read(), dtype=np.float32)
        if samples.nbytes != self.size:
            raise OSError("Incomplete recording spool")
        return samples.reshape(-1, channels)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
