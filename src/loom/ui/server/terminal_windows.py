"""Windows step execution for the pipeline terminal: a pipe for a PTY, taskkill for killpg.

``terminal.py`` dispatches here on win32, so its Unix code is not involved. Each
``run_*_step`` coroutine mirrors the Unix block of one call site, from "Create PTY" on.
"""

import asyncio
import contextlib
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable

from fastapi import WebSocket

from . import state

TASKKILL_TIMEOUT_SECONDS = 10.0
DRAIN_IDLE_SECONDS = 0.5  # after exit: max wait for more output or EOF
# Bounded reader queue: a full queue blocks the pump thread, which backpressures the child.
READ_QUEUE_CHUNKS = 64

# Live processes by pid. terminate_pid() only acts on pids spawned here and still running.
_live: dict[int, "_WindowsProcess"] = {}

_BARE_LF = re.compile(rb"(?<!\r)\n")


class CrlfConverter:
    """Convert bare ``\\n`` to ``\\r\\n`` across a chunked byte stream (for xterm)."""

    def __init__(self) -> None:
        self._prev_cr = False

    def convert(self, chunk: bytes) -> bytes:
        """Convert one chunk; ``\\r\\n`` split across chunks is not doubled."""
        if not chunk:
            return b""
        data = b"\r" + chunk if self._prev_cr else chunk
        out = _BARE_LF.sub(b"\r\n", data)
        if self._prev_cr:
            out = out[1:]
        self._prev_cr = chunk.endswith(b"\r")
        return out


class _WindowsProcess:
    """Child on a pipe; a daemon thread feeds a bounded queue so read() never blocks."""

    def __init__(self, cmd: list[str]) -> None:
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # A pipe would make Python children encode output as cp1252; xterm expects UTF-8.
            env={"PYTHONIOENCODING": "utf-8", **os.environ, "PYTHONUNBUFFERED": "1"},
            # getattr: the flag exists only on Windows
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        self.pid = self._proc.pid
        self.terminated = False
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=READ_QUEUE_CHUNKS)
        self._eof = False
        self._closed = threading.Event()
        _live[self.pid] = self
        threading.Thread(target=self._pump, daemon=True).start()

    def _put(self, item: bytes) -> bool:
        """Queue ``item``, blocking while full; give up once the process is closed."""
        while not self._closed.is_set():
            try:
                self._queue.put(item, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _pump(self) -> None:
        stdout = self._proc.stdout
        assert stdout is not None
        converter = CrlfConverter()
        try:
            while True:
                chunk = stdout.read1(4096)  # type: ignore[attr-defined]
                if not chunk or not self._put(converter.convert(chunk)):
                    break
            self._put(b"")
        finally:
            stdout.close()

    def read(self) -> bytes | None:
        """Return pending output, ``None`` if nothing is available, ``b""`` at EOF."""
        if self._eof:
            return b""
        try:
            data = self._queue.get_nowait()
        except queue.Empty:
            return None
        self._eof = data == b""
        return data

    def poll(self) -> int | None:
        """Return the exit code, or ``None`` while running."""
        return self._proc.poll()

    def terminate(self) -> None:
        """Kill the process tree; blocks on taskkill. No-op once the process has exited."""
        if self._proc.poll() is not None:  # the pid may already belong to someone else
            return
        self.terminated = True
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(self.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=TASKKILL_TIMEOUT_SECONDS,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._proc.kill()  # taskkill failed: kill at least the direct child

    def close(self) -> None:
        """Forget the process and release the pump thread."""
        _live.pop(self.pid, None)
        self._closed.set()
        if self.terminated:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=TASKKILL_TIMEOUT_SECONDS)
        # The pump closes stdout itself; a grandchild holding the pipe just ends the daemon thread.


def terminate_pid(pid: int | None) -> bool:
    """Kill the process tree led by ``pid``, if this module spawned it and it is running.

    Returns:
        True if the process was killed, False if it was already gone or unknown.
    """
    proc = _live.get(pid or 0)
    if proc is None or proc.poll() is not None:
        return False
    proc.terminate()
    return True


async def _stream(
    proc: _WindowsProcess,
    send: Callable[[bytes], Awaitable[bool]],
    cancelled: Callable[[], bool],
) -> int:
    """Forward output through ``send`` until the process exits; close it, return its exit code.

    The process tree is killed when ``cancelled()`` turns true or ``send`` returns False.
    """
    sending = True
    terminating = False
    idle_deadline: float | None = None
    try:
        while True:
            if not terminating and (not sending or cancelled()):
                terminating = True
                await asyncio.to_thread(proc.terminate)
            data = proc.read()
            if data:
                if sending:
                    sending = await send(data)
                idle_deadline = None
                await asyncio.sleep(0)  # stay responsive while output keeps flowing
                continue
            code = proc.poll()
            if code is not None:
                if data == b"":
                    return code
                # A grandchild can hold the pipe open, so do not wait for EOF forever.
                if idle_deadline is None:
                    idle_deadline = time.monotonic() + DRAIN_IDLE_SECONDS
                elif time.monotonic() > idle_deadline:
                    return code
            await asyncio.sleep(0.01)
    except BaseException:
        proc.terminate()  # cannot await here (e.g. CancelledError)
        raise
    finally:
        proc.close()


def _listen_for_cancel(websocket: WebSocket, on_cancel: Callable[[], None]) -> asyncio.Task[None]:
    """Start a task that calls ``on_cancel`` when the client sends ``__CANCEL__``."""

    async def listen() -> None:
        with contextlib.suppress(Exception):  # socket closed by the client
            while await websocket.receive_text() != "__CANCEL__":
                pass
            on_cancel()

    return asyncio.create_task(listen())


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _status_message(step_name: str, status: str) -> str:
    return json.dumps({"type": "step_status", "step": step_name, "status": status})


def _result(step_name: str, code: int, cancelled: bool) -> tuple[str, str]:
    """Return the terminal line and step status for a finished step."""
    if cancelled:
        return f"\x1b[33m[CANCELLED]\x1b[0m {step_name}\r\n", "cancelled"
    if code == 0:
        return f"\x1b[32m[SUCCESS]\x1b[0m {step_name}\r\n", "completed"
    return f"\x1b[31m[FAILED]\x1b[0m {step_name} (exit code {code})\r\n", "failed"


def _start_failure(step_name: str, error: Exception) -> str:
    return f"\x1b[31m[FAILED]\x1b[0m {step_name} (could not start: {error})\r\n"


async def run_single_step(websocket: WebSocket, step_name: str, cmd: list[str]) -> None:
    """Independent step: a closed socket drops the output but the step keeps running."""

    async def send_text(text: str) -> None:
        with contextlib.suppress(Exception):
            await websocket.send_text(text)

    async def send(data: bytes) -> bool:
        with contextlib.suppress(Exception):
            await websocket.send_bytes(data)
        return True

    try:
        proc = _WindowsProcess(cmd)
    except (OSError, ValueError) as e:
        await send_text(_start_failure(step_name, e))
        await send_text(_status_message(step_name, "failed"))
        return

    state.register_running_step(step_name, proc.pid, -1)  # no PTY fd; nothing reads it
    cancel = asyncio.Event()
    listener = _listen_for_cancel(websocket, cancel.set)
    try:
        code = await _stream(proc, send, cancel.is_set)
    finally:
        await _stop(listener)
        state.unregister_running_step(step_name)

    # proc.terminated: killed through the cancel endpoints rather than this socket
    text, status = _result(step_name, code, cancel.is_set() or proc.terminated)
    await send_text(text)
    await send_text(_status_message(step_name, status))


async def run_parallel_step(
    websocket: WebSocket, step_name: str, cmd: list[str], cancelled_steps: set[str]
) -> tuple[str, bool]:
    """One step of a parallel run, output tagged ``[OUTPUT:name]``; returns (name, success)."""
    prefix = f"[OUTPUT:{step_name}]".encode()

    async def send(data: bytes) -> bool:
        try:
            await websocket.send_bytes(prefix + data)
        except Exception:
            return False
        return True

    async def report(text: str, status: str) -> None:
        if await send(text.encode()):
            with contextlib.suppress(Exception):
                await websocket.send_text(_status_message(step_name, status))

    try:
        proc = _WindowsProcess(cmd)
    except (OSError, ValueError) as e:
        await report(_start_failure(step_name, e), "failed")
        return step_name, False

    code = await _stream(proc, send, lambda: step_name in cancelled_steps)
    text, status = _result(step_name, code, step_name in cancelled_steps or proc.terminated)
    await report(text, status)
    return step_name, status == "completed"


async def run_sequential_step(websocket: WebSocket, step_name: str, cmd: list[str]) -> bool:
    """One step of a sequential run; returns True if the next step should run."""
    try:
        proc = _WindowsProcess(cmd)
    except (OSError, ValueError) as e:
        state.execution_state["status"] = "failed"
        await websocket.send_text(_start_failure(step_name, e))
        await websocket.send_text(_status_message(step_name, "failed"))
        return False

    state.execution_state["pid"] = proc.pid
    cancel = asyncio.Event()

    def on_cancel() -> None:
        cancel.set()
        state.execution_state["status"] = "cancelled"

    async def send(data: bytes) -> bool:
        try:
            await websocket.send_bytes(data)
        except Exception:
            return False
        return True

    listener = _listen_for_cancel(websocket, on_cancel)
    try:
        code = await _stream(proc, send, cancel.is_set)
    finally:
        await _stop(listener)
    state.execution_state["pid"] = None

    text, status = _result(step_name, code, cancel.is_set() or proc.terminated)
    if status == "failed":
        state.execution_state["status"] = "failed"
    await websocket.send_text(text)
    await websocket.send_text(_status_message(step_name, status))
    return status == "completed"
