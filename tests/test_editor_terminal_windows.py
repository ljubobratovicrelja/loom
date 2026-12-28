"""Tests for loom.ui.server.terminal_windows.

The entry points run against a fake process and socket on every platform; the tests
that spawn real processes are Windows only.
"""

import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from loom.ui.server import state
from loom.ui.server import terminal_windows as tw

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows pipe and taskkill")

terminal_windows: Any = tw  # the fakes stand in for the socket and the process


class FakeProc:
    """In-memory process: scripted output; exits at once unless ``running``."""

    pid = 4321

    def __init__(
        self, out: tuple[bytes, ...] = (), code: int = 0, running: bool = False, eof: bool = True
    ) -> None:
        self.out = list(out)
        self.code = code
        self.running = running
        self.eof = eof
        self.terminated = False
        self.closed = False

    def read(self) -> bytes | None:
        if self.out:
            return self.out.pop(0)
        return b"" if self.eof and not self.running else None

    def poll(self) -> int | None:
        return None if self.running else self.code

    def terminate(self) -> None:
        if self.running:
            self.terminated, self.running, self.code = True, False, 1

    def close(self) -> None:
        self.closed = True


class FakeSocket:
    """Records what is sent; ``receive_text`` returns ``incoming`` and then waits forever."""

    def __init__(self, *incoming: str, closed: bool = False) -> None:
        self.incoming = list(incoming)
        self.closed = closed
        self.texts: list[str] = []
        self.data = b""

    async def receive_text(self) -> str:
        if self.closed:
            raise RuntimeError("closed")
        if self.incoming:
            return self.incoming.pop(0)
        await asyncio.Event().wait()
        raise AssertionError

    async def send_text(self, text: str) -> None:
        if self.closed:
            raise RuntimeError("closed")
        self.texts.append(text)

    async def send_bytes(self, data: bytes) -> None:
        if self.closed:
            raise RuntimeError("closed")
        self.data += data

    @property
    def statuses(self) -> list[str]:
        return [json.loads(t)["status"] for t in self.texts if t.startswith("{")]


@pytest.fixture(autouse=True)
def clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "running_steps", {})
    monkeypatch.setattr(
        state,
        "execution_state",
        {"status": "running", "current_step": None, "pid": None, "master_fd": None},
    )


Install = Callable[[FakeProc | Exception], None]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Install:
    """Make the module spawn the given FakeProc (or raise the given error)."""

    def install(proc: FakeProc | Exception) -> None:
        def spawn(cmd: list[str]) -> FakeProc:
            if isinstance(proc, Exception):
                raise proc
            return proc

        monkeypatch.setattr(tw, "_WindowsProcess", spawn)

    return install


async def _run_parallel(ws: FakeSocket, cancelled: set[str]) -> bool:
    name, ok = await terminal_windows.run_parallel_step(ws, "s", ["x"], cancelled)
    assert name == "s"
    return bool(ok)


@pytest.mark.parametrize(
    ("code", "status", "line"),
    [(0, "completed", "[SUCCESS]"), (3, "failed", "(exit code 3)")],
)
async def test_single_step_result(fake: Install, code: int, status: str, line: str) -> None:
    proc = FakeProc(out=(b"hi",), code=code)
    fake(proc)
    ws = FakeSocket()
    await terminal_windows.run_single_step(ws, "s", ["x"])
    assert ws.data == b"hi"
    assert ws.statuses == [status]
    assert line in ws.texts[0]
    assert proc.closed and not state.running_steps


async def test_single_step_cancel(fake: Install) -> None:
    proc = FakeProc(running=True)
    fake(proc)
    ws = FakeSocket("__CANCEL__")
    await terminal_windows.run_single_step(ws, "s", ["x"])
    assert proc.terminated and ws.statuses == ["cancelled"]


async def test_single_step_keeps_running_without_a_client(fake: Install) -> None:
    proc = FakeProc(out=(b"a", b"b"))
    fake(proc)
    await terminal_windows.run_single_step(FakeSocket(closed=True), "s", ["x"])
    assert not proc.terminated and not proc.out and proc.closed


@pytest.mark.parametrize(
    ("code", "cancelled", "status"),
    [(0, set(), "completed"), (2, set(), "failed"), (0, {"s"}, "cancelled")],
)
async def test_parallel_step_result(
    fake: Install, code: int, cancelled: set[str], status: str
) -> None:
    fake(FakeProc(out=(b"hi",), code=code, running=bool(cancelled)))
    ws = FakeSocket()
    assert await _run_parallel(ws, cancelled) is (status == "completed")
    assert ws.statuses == [status]
    assert ws.data.startswith(b"[OUTPUT:s]hi[OUTPUT:s]")


async def test_parallel_step_terminates_when_the_socket_closes(fake: Install) -> None:
    proc = FakeProc(out=(b"a",), running=True)
    fake(proc)
    await _run_parallel(FakeSocket(closed=True), set())
    assert proc.terminated and proc.closed


@pytest.mark.parametrize(
    ("code", "status", "run_status"),
    [(0, "completed", "running"), (1, "failed", "failed")],
)
async def test_sequential_step_result(
    fake: Install, code: int, status: str, run_status: str
) -> None:
    fake(FakeProc(code=code))
    ws = FakeSocket()
    assert await terminal_windows.run_sequential_step(ws, "s", ["x"]) is (status == "completed")
    assert ws.statuses == [status]
    assert state.execution_state["status"] == run_status
    assert state.execution_state["pid"] is None


async def test_sequential_step_cancel(fake: Install) -> None:
    fake(FakeProc(running=True))
    ws = FakeSocket("__CANCEL__")
    assert await terminal_windows.run_sequential_step(ws, "s", ["x"]) is False
    assert ws.statuses == ["cancelled"]
    assert state.execution_state["status"] == "cancelled"


async def test_spawn_failure_is_a_failed_step(fake: Install) -> None:
    fake(FileNotFoundError("nope"))
    ws = FakeSocket()
    await terminal_windows.run_single_step(ws, "s", ["x"])
    assert await _run_parallel(ws, set()) is False
    assert await terminal_windows.run_sequential_step(ws, "s", ["x"]) is False
    assert ws.statuses == ["failed"] * 3
    assert state.execution_state["status"] == "failed"
    assert not state.running_steps


async def test_drain_is_bounded_when_eof_never_comes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tw, "DRAIN_IDLE_SECONDS", 0.05)
    proc = FakeProc(out=(b"tail",), eof=False)
    ws = FakeSocket()

    async def send(data: bytes) -> bool:
        await ws.send_bytes(data)
        return True

    assert await asyncio.wait_for(terminal_windows._stream(proc, send, lambda: False), 2) == 0
    assert ws.data == b"tail" and proc.closed


async def test_stream_error_terminates_and_reraises() -> None:
    proc = FakeProc(out=(b"a",), running=True)

    async def send(data: bytes) -> bool:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await terminal_windows._stream(proc, send, lambda: False)
    assert proc.terminated and proc.closed


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([b"a\nb\n"], b"a\r\nb\r\n"),
        ([b"a\r\nb\r\n"], b"a\r\nb\r\n"),
        ([b"a\r", b"\n", b"\nb\n"], b"a\r\n\r\nb\r\n"),
        ([b"a\r", b"\nb\n"], b"a\r\nb\r\n"),
        ([b"a\r", b"\n"], b"a\r\n"),
        ([b"\n", b"\n"], b"\r\n\r\n"),
        ([b"a\r", b"b"], b"a\rb"),
        ([b"a\r"], b"a\r"),
        ([b"\r", b"\r", b"\n"], b"\r\r\n"),
        ([b""], b""),
    ],
)
def test_crlf_converter(chunks: list[bytes], expected: bytes) -> None:
    conv = tw.CrlfConverter()
    assert b"".join(conv.convert(c) for c in chunks) == expected


# Real processes (Windows)

_SLEEPER = "import time; print('ready', flush=True); time.sleep(60)"


def _spawn(code: str) -> "tw._WindowsProcess":
    return tw._WindowsProcess([sys.executable, "-c", code])


def _read_until(proc: Any, marker: bytes) -> bytes:
    out = b""
    deadline = time.monotonic() + 15
    while marker not in out and time.monotonic() < deadline:
        out += proc.read() or b""
        time.sleep(0.01)
    assert marker in out
    return out


async def _collect(proc: Any) -> tuple[bytes, int]:
    out = bytearray()

    async def send(data: bytes) -> bool:
        out.extend(data)
        return True

    code = await asyncio.wait_for(terminal_windows._stream(proc, send, lambda: False), 15)
    return bytes(out), code


def _alive(pid: int) -> bool:
    res = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True, errors="replace"
    )
    return str(pid) in res.stdout


@windows_only
async def test_output_is_crlf_and_exit_code_is_kept() -> None:
    code = "import sys; sys.stdout.buffer.write(b'a\\nb\\r\\n'); sys.exit(3)"
    assert await _collect(_spawn(code)) == (b"a\r\nb\r\n", 3)


@windows_only
def test_terminate_pid_kills_the_tree() -> None:
    code = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(g.pid, 'ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = _spawn(code)
    grandchild = int(_read_until(proc, b"ready").split()[0])
    assert tw.terminate_pid(proc.pid) is True
    assert proc.terminated
    proc.close()
    assert proc.poll() is not None
    deadline = time.monotonic() + 10
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(grandchild)
    assert tw.terminate_pid(proc.pid) is False


@windows_only
def test_cancel_endpoints_kill_the_process() -> None:
    from loom.ui.server.endpoints import cancel_run

    proc = _spawn(_SLEEPER)
    state.execution_state["pid"] = proc.pid
    assert cancel_run() == {"status": "cancelled"}
    proc.close()
    state.execution_state["status"] = "running"
    assert cancel_run() == {"status": "not_found"}
    assert state.stop_all_processes() == []


@windows_only
def test_terminate_after_exit_is_a_no_op() -> None:
    proc = _spawn("pass")
    proc._proc.wait(timeout=15)
    proc.terminate()
    assert not proc.terminated and proc.poll() == 0
    proc.close()


@windows_only
def test_terminate_pid_ignores_unknown_pid() -> None:
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert tw.terminate_pid(other.pid) is False
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


@windows_only
async def test_grandchild_holding_the_pipe_does_not_stall() -> None:
    code = (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(g.pid, flush=True)\n"
    )
    start = time.monotonic()
    out, exit_code = await _collect(_spawn(code))
    try:
        assert exit_code == 0
        assert time.monotonic() - start < 5
    finally:
        subprocess.run(["taskkill", "/PID", str(int(out.split()[0])), "/F"], capture_output=True)


@windows_only
@pytest.mark.parametrize(
    ("mode", "parallel"), [("step", False), ("all", False), ("all", True), ("parallel", False)]
)
async def test_terminal_websocket_dispatches_every_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, parallel: bool
) -> None:
    from loom.ui.server.terminal import terminal_websocket

    (tmp_path / "hello.py").write_text("print('hello from step')\n")
    config = tmp_path / "pipeline.yml"
    config.write_text(
        f"execution:\n  parallel: {str(parallel).lower()}\n"
        "pipeline:\n  - name: hello\n    task: hello.py\n"
    )
    monkeypatch.setattr(state, "config_path", config)

    request: dict = {"mode": mode}
    if mode == "step":
        request["step_name"] = "hello"
    if mode == "parallel":
        request["step_names"] = ["hello"]

    class Socket(FakeSocket):
        async def accept(self) -> None:
            pass

        async def receive_json(self) -> dict:
            return request

    ws: Any = Socket()
    await asyncio.wait_for(terminal_websocket(ws), 15)

    assert b"hello from step" in ws.data
    assert ws.statuses[-1] == "completed"
    assert not any("[ERROR]" in text for text in ws.texts)
