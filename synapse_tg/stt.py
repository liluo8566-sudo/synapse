"""Speech-to-text for inbound voice messages: runs a user-configured command."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_STDERR_TAIL = 300
_NEWLINE_RUN = re.compile(r"\s*\n\s*")


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the child's process group, then reap it. The wait is bounded:
    a grandchild that left the group can keep the pipes open."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), 5)


async def transcribe(audio: Path, command: list[str], timeout: float) -> str | None:
    """Run `command` on `audio`. Text = first *.txt in {output_dir}, else stdout;
    stripped, newlines collapsed. "" = no text; None = timeout, non-zero exit
    or any other error."""
    out_dir = Path(tempfile.mkdtemp(prefix="synapse-stt-"))
    proc = None
    try:
        argv = [
            a.replace("{input}", str(audio)).replace("{output_dir}", str(out_dir)) for a in command
        ]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            await _kill_group(proc)
            logger.warning("stt: timed out after %.1fs", timeout)
            return None
        if proc.returncode != 0:
            tail = err.decode(errors="replace")[-_STDERR_TAIL:]
            logger.warning("stt: exit %s: %s", proc.returncode, tail)
            return None
        txts = sorted(out_dir.glob("*.txt"))
        raw = (txts[0].read_text(encoding="utf-8", errors="replace") if txts
               else out.decode(errors="replace"))
        return _NEWLINE_RUN.sub(" ", raw.strip())
    except Exception as e:
        logger.warning("stt: failed: %s", e)
        return None
    finally:
        if proc is not None and proc.returncode is None:
            await _kill_group(proc)
        shutil.rmtree(out_dir, ignore_errors=True)


def voice_line(duration: int | None, text: str | None, audio: Path | None) -> str:
    """Buffered line for one voice message. text None = failed, "" = no words;
    audio None = not downloaded, so no path is shown."""
    dur = "?" if duration is None else duration
    where = f"; audio: {audio}" if audio is not None else ""
    if text is None:
        return f"[voice message, {dur}s; speech-to-text failed{where}]"
    if not text:
        return f"[voice message, {dur}s; speech-to-text heard no words{where}]"
    return f'[voice message, {dur}s, speech-to-text: "{text}"{where}]'
