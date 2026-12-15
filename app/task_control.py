"""Cooperative per-execution cancellation, pause, and subprocess cleanup."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
from typing import Literal

StopReason = Literal["paused", "deleted"]


class TaskInterrupted(Exception):
    """Raised at safe checkpoints when a running task is paused or deleted."""

    def __init__(self, reason: StopReason) -> None:
        self.reason = reason
        super().__init__(f"Task {reason}")


def terminate_process_tree(process: subprocess.Popen) -> None:
    """Best-effort cross-platform termination of a subprocess and its children."""
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
        else:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    process.kill()
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


class ExecutionHandle:
    """State for one concrete execution generation of a task."""

    def __init__(self, task_id: str, generation: int) -> None:
        self.task_id = task_id
        self.generation = generation
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._reason: StopReason | None = None
        self._processes: set[subprocess.Popen] = set()

    @property
    def reason(self) -> StopReason | None:
        with self._lock:
            return self._reason

    def is_stopped(self) -> bool:
        return self._event.is_set()

    def raise_if_stopped(self) -> None:
        reason = self.reason
        if reason is not None:
            raise TaskInterrupted(reason)

    def stop(self, reason: StopReason) -> None:
        with self._lock:
            # Deletion strictly overrides pause.
            if self._reason != "deleted":
                self._reason = reason
            self._event.set()
            procs = list(self._processes)
        for proc in procs:
            terminate_process_tree(proc)

    def register_process(self, process: subprocess.Popen) -> None:
        should_kill = False
        with self._lock:
            if self._event.is_set():
                should_kill = True
            else:
                self._processes.add(process)
        if should_kill:
            terminate_process_tree(process)

    def unregister_process(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.discard(process)

    def wait_stop(self, timeout: float) -> bool:
        return self._event.wait(timeout)


class ExecutionRegistry:
    """Thread-safe map of active task execution handles."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, ExecutionHandle] = {}
        self._pre_stopped: dict[str, tuple[int | None, StopReason]] = {}
        self._local = threading.local()

    def begin(self, task_id: str, generation: int) -> ExecutionHandle:
        handle = ExecutionHandle(task_id, generation)
        with self._lock:
            pending = self._pre_stopped.get(task_id)
            if pending is not None:
                pre_gen, pending_reason = pending
                if pre_gen is None or pre_gen >= generation:
                    self._pre_stopped.pop(task_id, None)
                    handle.stop(pending_reason)
                else:
                    self._pre_stopped.pop(task_id, None)
            self._active[task_id] = handle
        self._local.handle = handle
        return handle

    def end(self, handle: ExecutionHandle) -> None:
        if getattr(self._local, "handle", None) is handle:
            self._local.handle = None
        with self._lock:
            if self._active.get(handle.task_id) is handle:
                self._active.pop(handle.task_id, None)

    def current_handle(self, task_id: str) -> ExecutionHandle | None:
        local_handle = getattr(self._local, "handle", None)
        if local_handle is not None and local_handle.task_id == task_id:
            return local_handle
        return self.get(task_id)

    def current_generation(self, task_id: str) -> int | None:
        local_handle = getattr(self._local, "handle", None)
        if local_handle is not None and local_handle.task_id == task_id:
            return local_handle.generation
        return None

    def get(self, task_id: str) -> ExecutionHandle | None:
        with self._lock:
            return self._active.get(task_id)

    def request_stop(self, task_id: str, reason: StopReason, *, generation: int | None = None) -> ExecutionHandle | None:
        with self._lock:
            handle = self._active.get(task_id)
            if handle is None:
                prev = self._pre_stopped.get(task_id)
                if prev is None or prev[1] != "deleted":
                    self._pre_stopped[task_id] = (generation, reason)
                return None
        if generation is None or handle.generation <= generation:
            handle.stop(reason)
        return handle

    def clear_pre_stop(self, task_id: str) -> None:
        with self._lock:
            self._pre_stopped.pop(task_id, None)

    def is_stopped(self, task_id: str) -> bool:
        handle = self.current_handle(task_id)
        return bool(handle and handle.is_stopped())

    def raise_if_stopped(self, task_id: str) -> None:
        handle = self.current_handle(task_id)
        if handle is not None:
            handle.raise_if_stopped()

    def register_process(self, task_id: str, process: subprocess.Popen) -> None:
        handle = self.current_handle(task_id)
        if handle is not None:
            handle.register_process(process)

    def unregister_process(self, task_id: str, process: subprocess.Popen) -> None:
        handle = self.current_handle(task_id)
        if handle is not None:
            handle.unregister_process(process)


execution_registry = ExecutionRegistry()

_IO_LOCKS = [threading.RLock() for _ in range(64)]


def task_io_lock(task_id: str) -> threading.RLock:
    """Serialize final result file publication against task deletion for the same task_id."""
    return _IO_LOCKS[hash(task_id) % len(_IO_LOCKS)]
