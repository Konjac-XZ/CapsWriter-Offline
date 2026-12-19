"""Feed FFmpeg bounded chunks and drain its output pipes."""

import asyncio
from collections.abc import AsyncIterator

from src.infra.async_submission import wait_for_completion

MEDIA_TIMEOUT_SECONDS = 120.0


async def _diagnostics(stream: asyncio.StreamReader) -> bytes:
    """Drain FFmpeg even when a damaged file produces repeated errors."""
    detail = bytearray()
    while chunk := await stream.read(65536):
        detail.extend(chunk[: 4096 - len(detail)])
    return bytes(detail)


async def _stream(
    proc: asyncio.subprocess.Process, chunks: AsyncIterator[bytes]
) -> tuple[bytes, bytes]:
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    assert stdin and stderr
    async with asyncio.TaskGroup() as tasks:
        # A file decoder can redirect stdout straight to its temporary file.
        output = tasks.create_task(stdout.read()) if stdout is not None else None
        errors = tasks.create_task(_diagnostics(stderr))
        try:
            async for data in chunks:
                stdin.write(data)
                await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # Match communicate(): the encoder may reject its input.
        finally:
            stdin.close()
    await proc.wait()
    return output.result() if output is not None else b"", errors.result()


async def _reap(proc: asyncio.subprocess.Process, communication: asyncio.Task) -> None:
    # Drain until EOF after termination, without abandoning a hung pipe.
    done, _ = await asyncio.wait({communication}, timeout=2)
    if not done:
        communication.cancel()
    await asyncio.gather(communication, return_exceptions=True)
    await asyncio.wait_for(proc.wait(), timeout=2)


async def communicate_media(
    proc: asyncio.subprocess.Process, payload: bytes | AsyncIterator[bytes]
) -> tuple[bytes, bytes]:
    communication = asyncio.create_task(
        proc.communicate(input=payload)
        if isinstance(payload, bytes)
        else _stream(proc, payload)
    )
    try:
        async with asyncio.timeout(MEDIA_TIMEOUT_SECONDS):
            return await asyncio.shield(communication)
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        # A concurrent shutdown must not close the decoder's temporary output
        # before the child has released its inherited handle.
        await wait_for_completion(asyncio.create_task(_reap(proc, communication)))
        raise
