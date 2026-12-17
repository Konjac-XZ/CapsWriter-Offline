"""Best-effort user audio export, independent of the archive and retry cache."""

from __future__ import annotations

import logging
from pathlib import Path
from subprocess import Popen
from wave import Wave_write

import numpy as np

from src.audio.create_file import create_file
from src.audio.finish_file import finish_file
from src.audio.write_file import write_file
from src.infra.async_submission import run_to_completion
from src.infra.config import config as Config
from src.infra.runtime_logging import log_exception

logger = logging.getLogger("capswriter.audio.recording_copy")


class RecordingCopy:
    """Only expose a complete file. Keep the writer until any in-flight I/O ends."""

    def __init__(self, task_id: str, started_at: float) -> None:
        self._task_id = task_id
        self._started_at = started_at
        self._writer: Popen | Wave_write | None = None
        self._path: Path | None = None
        self._failed = False

    async def write(self, data: np.ndarray) -> None:
        if self._failed or (self._writer is None and not Config.save_audio):
            return
        await run_to_completion(self._write, data)

    def _write(self, data: np.ndarray) -> None:
        try:
            if self._writer is None:
                path, self._writer = create_file(data.shape[1], self._started_at)
                self._path = Path(path)
            write_file(self._writer, data)
        except Exception as exc:
            self._fail(exc)
            self._finish()

    def _fail(self, exc: Exception) -> None:
        self._failed = True
        log_exception(
            logger,
            "WARNING",
            "recording.copy_failed",
            "保存录音副本失败，继续识别",
            exc,
            task_id=self._task_id,
        )

    def _finish(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                finish_file(writer)
            except Exception as exc:
                self._fail(exc)
        if self._failed:
            self._remove()

    def _remove(self) -> None:
        path, self._path = self._path, None
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log_exception(
                logger,
                "WARNING",
                "recording.copy_cleanup_failed",
                "删除未完成的录音副本失败",
                exc,
                task_id=self._task_id,
                path=str(path),
            )

    async def close(self) -> Path | None:
        if self._writer is not None:
            await run_to_completion(self._finish)
        return self._path

    async def discard(self) -> None:
        try:
            await self.close()
        finally:
            if self._path is not None:
                await run_to_completion(self._remove)
