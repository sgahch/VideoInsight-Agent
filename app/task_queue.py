"""长任务的执行载体：有界线程池 + 重启对账。

**为什么要换掉 FastAPI 的 `BackgroundTasks`**

1. 它把同步任务丢进 anyio 的默认线程池，而**所有同步端点共用同一个池**
   （默认 40 个工人）。一个视频任务动辄十几分钟，几个并发任务就能把池子占满，
   连 `GET /tasks` 都不再响应。
2. 没有并发上限：N 次提交 = N 路同时下载 + 转写，打满带宽、磁盘和 ASR 配额。
3. 进程重启后，库里停在 `queued` / `running` 的任务永远没人管 —— 既不会跑完，
   也不会失败，只会作为僵尸记录一直躺在历史列表里。

这里用一个**专用**的有界 `ThreadPoolExecutor` 解决前两条（业务是 IO 与子进程
密集型，GIL 不是瓶颈），再用 `reconcile_interrupted_tasks` 解决第三条。
"""
from __future__ import annotations

import logging
import traceback
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Condition, RLock
from typing import Callable

from app.config import Settings
from app.account_auth import task_account_scope
from app.schemas import AnalyzeRequest, TaskStatus
from app.task_control import execution_registry
from app.task_store import SQLiteTaskStore

LOGGER = logging.getLogger(__name__)

UPLOAD_URL_PREFIX = "upload://"
INTERRUPTED_MESSAGE = "服务重启导致任务中断，请重新提交。"
MISSING_UPLOAD_MESSAGE = "服务重启后未找到已上传的文件，请重新上传。"


class TaskQueueFull(RuntimeError):
    """The running slots and bounded waiting queue are both occupied."""


class TaskRunning(RuntimeError):
    """An executing task cannot be removed safely."""


@dataclass
class _Work:
    task_id: str
    store: SQLiteTaskStore
    target: Callable[..., None]
    args: tuple[object, ...]
    generation: int = 0


class TaskQueue:
    """Core execution slots, a bounded FIFO queue, and overflow execution slots."""

    def __init__(
        self, max_workers: int, name: str = "videoinsight-task", *,
        core_workers: int | None = None, queue_capacity: int = 32,
    ) -> None:
        self.max_workers = max(1, max_workers)
        self.core_workers = min(self.max_workers, max(1, core_workers or self.max_workers))
        self.queue_capacity = max(1, queue_capacity)
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers, thread_name_prefix=name
        )
        self._condition = Condition(RLock())
        self._pending: deque[_Work] = deque()
        self._active: dict[str, _Work] = {}
        self._closed = False
        self._drain = False
        self._accepted = 0
        self._completed = 0
        self._rejected = 0

    def submit(
        self,
        task_id: str,
        store: SQLiteTaskStore,
        target: Callable[..., None],
        *args: object,
        generation: int | None = None,
    ) -> None:
        """非阻塞入队；容量耗尽时抛出 TaskQueueFull，由入口回滚本次提交。

        store 按次传入而不是构造时持有：队列是进程级单例，而 store 在测试里
        会被替换。持有旧引用会让"入队失败"的兜底写到错误的库上，任务就此停在
        queued 再也不动 —— 这正是这个参数存在的原因。
        """
        with self._condition:
            if self._closed:
                store.set_failed(task_id, "服务正在关闭，任务未执行。", generation=generation)
                return
            existing = store.get(task_id)
            if existing is None:
                return
            work_gen = existing.run_generation if generation is None else generation
            work = _Work(task_id, store, target, args, generation=work_gen)
            if any(item.task_id == task_id for item in self._pending):
                raise ValueError("Task is already in the queue")
            active_work = self._active.get(task_id)
            if active_work is not None and work_gen <= active_work.generation:
                raise ValueError("Task is already in the queue")
            # Never dispatch a new generation while an old worker for the same task_id is still unwinding.
            if active_work is not None:
                if len(self._pending) >= self.queue_capacity:
                    self._rejected += 1
                    raise TaskQueueFull("处理队列已满，请稍后重试。")
                self._pending.append(work)
            elif len(self._active) < self.core_workers:
                self._dispatch(work)
            elif len(self._pending) < self.queue_capacity:
                self._pending.append(work)
            elif len(self._active) < self.max_workers:
                # Keep FIFO order when opening an overflow execution slot.
                self._pending.append(work)
                self._dispatch_next_eligible()
            else:
                self._rejected += 1
                raise TaskQueueFull("处理队列已满，请稍后重试。")
            self._accepted += 1

    def _dispatch_next_eligible(self) -> None:
        for index, item in enumerate(self._pending):
            if item.task_id not in self._active:
                del self._pending[index]
                self._dispatch(item)
                return

    def _dispatch(self, work: _Work) -> None:
        self._active[work.task_id] = work
        try:
            future = self._executor.submit(self._execute, work)
        except RuntimeError as exc:
            if self._active.get(work.task_id) is work:
                self._active.pop(work.task_id, None)
            work.store.set_failed(work.task_id, f"任务入队失败：{exc}", generation=work.generation)
            return
        future.add_done_callback(lambda done: self._finished(work, done))

    def _execute(self, work: _Work) -> None:
        # Register the completion callback before even an immediate target can finish.
        with self._condition:
            pass
        task = work.store.get(work.task_id)
        if task is None or task.status == TaskStatus.paused or task.run_generation != work.generation:
            return
        handle = execution_registry.begin(work.task_id, work.generation)
        try:
            with task_account_scope(task.request.client_id):
                work.target(*work.args)
        finally:
            execution_registry.end(handle)

    def _finished(self, work: _Work, future: Future) -> None:
        try:
            if not future.cancelled():
                self._on_done(work.store, work.task_id, work.generation, future)
        finally:
            with self._condition:
                if self._active.get(work.task_id) is work:
                    self._active.pop(work.task_id, None)
                self._completed += 1
                if self._pending and (not self._closed or self._drain):
                    self._dispatch_next_eligible()
                self._condition.notify_all()

    def snapshot(self) -> dict[str, object]:
        with self._condition:
            return {
                "core_workers": self.core_workers,
                "max_workers": self.max_workers,
                "queue_capacity": self.queue_capacity,
                "active_workers": len(self._active),
                "queued": len(self._pending),
                "accepted": self._accepted,
                "completed": self._completed,
                "rejected": self._rejected,
                "closed": self._closed,
                "active_task_ids": list(self._active),
                "queued_task_ids": [item.task_id for item in self._pending],
            }

    def cancel_pending(self, task_id: str, store: SQLiteTaskStore | None = None) -> bool:
        with self._condition:
            if task_id in self._active:
                raise TaskRunning("任务正在处理，不能删除。")
            removed = False
            for item in self._pending:
                if item.task_id == task_id:
                    self._pending.remove(item)
                    removed = True
                    break
            if store is not None:
                store.delete(task_id)
            self._condition.notify_all()
            return removed

    def pause_task(self, task_id: str, store: SQLiteTaskStore, *, generation: int | None = None) -> bool:
        """Pause a queued or running task, preserving any downloaded/transcribed checkpoints."""
        with self._condition:
            removed_gen: int | None = None
            for item in list(self._pending):
                if item.task_id == task_id and (generation is None or item.generation <= generation):
                    self._pending.remove(item)
                    removed_gen = item.generation
                    break
            active_work = self._active.get(task_id)
            if generation is not None:
                target_gen: int | None = generation
            elif removed_gen is not None:
                target_gen = removed_gen
            elif active_work is not None:
                target_gen = active_work.generation
            else:
                snap = store.get(task_id)
                target_gen = snap.run_generation if snap is not None else None
        if active_work is not None and (target_gen is None or active_work.generation <= target_gen):
            execution_registry.request_stop(task_id, "paused", generation=target_gen)
        updated = store.set_paused(
            task_id, "任务已暂停，已完成进度已保留，点击继续即可恢复。", generation=target_gen,
        )
        with self._condition:
            self._condition.notify_all()
        return updated

    def delete_task(self, task_id: str, store: SQLiteTaskStore) -> bool:
        """Cancel (if queued or running) and delete a task cleanly without raising TaskRunning."""
        with self._condition:
            for item in list(self._pending):
                if item.task_id == task_id:
                    self._pending.remove(item)
                    break
            active_work = self._active.get(task_id)
        if active_work is not None:
            execution_registry.request_stop(task_id, "deleted")
        deleted = store.delete(task_id)
        with self._condition:
            self._condition.notify_all()
        return deleted

    def clear_stop(self, task_id: str) -> None:
        execution_registry.clear_pre_stop(task_id)

    def is_active(self, task_id: str) -> bool:
        with self._condition:
            return task_id in self._active

    def _on_done(self, store: SQLiteTaskStore, task_id: str, generation: int, future: Future) -> None:
        exc = future.exception()
        if exc is None:
            return
        LOGGER.error("任务 %s 的执行体抛出未捕获异常：%s", task_id, exc, exc_info=exc)
        try:
            current = store.get(task_id)
            if current is None or current.run_generation != generation or current.status not in (
                TaskStatus.queued,
                TaskStatus.running,
            ):
                return
            store.set_failed(
                task_id,
                f"任务执行异常（{type(exc).__name__}）：{exc} · "
                + " | ".join(traceback.format_exception_only(type(exc), exc)).strip()[:300],
                generation=generation,
            )
        except Exception:  # noqa: BLE001 - 已经是最后一道兜底
            LOGGER.exception("标记任务 %s 失败时再次失败", task_id)

    def shutdown(self, wait: bool = False) -> None:
        """wait=True drains admitted work; otherwise leave queued DB rows for recovery."""
        with self._condition:
            self._closed = True
            self._drain = wait
            if wait:
                self._condition.wait_for(lambda: not self._pending and not self._active)
            else:
                self._pending.clear()
        self._executor.shutdown(wait=wait, cancel_futures=True)


@dataclass
class PendingTask:
    """重启后需要重新入队的任务。media_path 非空表示这是上传型任务。"""

    task_id: str
    request: AnalyzeRequest
    media_path: Path | None = None


@dataclass
class ReconciliationReport:
    pending: list[PendingTask] = field(default_factory=list)
    marked_failed: int = 0


def _recover_uploaded_file(settings: Settings, task_id: str) -> Path | None:
    """找回上传型任务的原始文件（正常情况下该目录下就一个文件）。"""
    directory = settings.media_dir / task_id
    if not directory.is_dir():
        return None
    candidates = sorted(path for path in directory.iterdir() if path.is_file())
    return candidates[0] if candidates else None


def reconcile_interrupted_tasks(
    store: SQLiteTaskStore,
    settings: Settings,
) -> ReconciliationReport:
    """进程重启后对账，把僵尸任务收敛掉。

    两类处理刻意不同：

    - `running`：进程死了，任务必然被中断，而链路**没有断点续传** —— 磁盘上
      的半成品不可信。标记失败、让用户明确重试，比伪装成"还在跑"诚实。
    - `queued`：从未开始，没有部分状态，提交意图明确 → 重新入队。上传型任务
      需要原始文件还在，否则只能失败。
    """
    report = ReconciliationReport()

    for task_id in store.task_ids_with_status(TaskStatus.running):
        store.set_failed(task_id, INTERRUPTED_MESSAGE)
        report.marked_failed += 1

    for task in store.queued_for_recovery():
        task_id = task.task_id
        if str(task.request.url).startswith(UPLOAD_URL_PREFIX):
            media_path = _recover_uploaded_file(settings, task_id)
            if media_path is None:
                store.set_failed(task_id, MISSING_UPLOAD_MESSAGE)
                report.marked_failed += 1
                continue
            report.pending.append(PendingTask(task_id, task.request, media_path))
        else:
            report.pending.append(PendingTask(task_id, task.request))

    if report.pending or report.marked_failed:
        LOGGER.info(
            "重启对账：重新入队 %s 条，标记失败 %s 条",
            len(report.pending),
            report.marked_failed,
        )
    return report
