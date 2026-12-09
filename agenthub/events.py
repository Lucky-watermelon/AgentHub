"""运行事件层：事件 / 检查点 / 工具记录的批量缓冲与落盘。

从 runner.py 拆出，承担三件事：
1. ``EventBuffer``：一次运行内批量提交事件 / 快照 / 工具记录，按节点边界 flush；
2. 缓冲区按 run_id 注册（不用 contextvar：LangGraph 并行分支在新线程执行）；
3. ``emit`` / ``checkpoint`` / ``record_tool_call``：有缓冲区走批量，否则直写。

拆分动机：runner.py 此前同时承担事件缓冲、节点执行与运行生命周期，
单文件约 750 行；事件层职责相对独立，单独成模块便于测试与复用。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid as _uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal
from .models import Checkpoint, Run, RunEvent, ToolCall

logger = logging.getLogger("agenthub.events")


def uid(prefix: str) -> str:
    return f"{prefix}_{_uuid.uuid4().hex[:10]}"


class EventBuffer:
    """一次运行内批量提交事件 / 快照 / 工具记录。

    压测显示同步吞吐卡在"每条事件一个事务"：一次 10 节点运行约 40 次 commit。
    改为按节点边界 flush 后，事务数降到约 12 次。
    代价是 SSE 从逐条推送变为按节点推送（一帧内含该节点的多条事件）。
    """

    def __init__(self, run_id: str, max_size: int = 12) -> None:
        self.run_id = run_id
        self.max_size = max_size
        self._items: list[tuple] = []
        self._seq = 0
        self._lock = threading.RLock()

    def add_event(self, event: str, data: dict) -> None:
        self._push(("event", event, data))

    def add_checkpoint(self, step: int, node: str, state: dict) -> None:
        self._push(("cp", step, node, state))

    def add_tool_call(self, trace_id: str, tool_name: str, params: dict,
                      status: str, dur_ms: int, error: str) -> None:
        self._push(("tc", trace_id, tool_name, params, status, dur_ms, error))

    def _push(self, item: tuple) -> None:
        with self._lock:
            self._items.append(item)
            full = len(self._items) >= self.max_size
        if full:
            self.flush()

    def flush(self) -> None:
        """把缓冲区内容一次事务写入；瞬时失败重试退避，最终失败才丢弃这一批。"""
        with self._lock:
            if not self._items:
                return
            batch, self._items = self._items, []
        for attempt in range(3):
            try:
                with SessionLocal() as s:
                    if not self._seq:
                        self._seq = (s.query(func.coalesce(func.max(RunEvent.seq), 0))
                                      .filter(RunEvent.run_id == self.run_id).scalar() or 0)
                    for item in batch:
                        kind = item[0]
                        if kind == "event":
                            self._seq += 1
                            s.add(RunEvent(id=uid("ev"), run_id=self.run_id, seq=self._seq,
                                           event=item[1],
                                           data=json.dumps(item[2], ensure_ascii=False, default=str)))
                        elif kind == "cp":
                            s.add(Checkpoint(id=uid("cp"), run_id=self.run_id, step=item[1],
                                             node=item[2],
                                             state_json=json.dumps(item[3], ensure_ascii=False,
                                                                   default=str)[:20000]))
                        else:
                            s.add(ToolCall(id=uid("tc"), tool_name=item[2], trace_id=item[1],
                                           run_id=self.run_id,
                                           params=json.dumps(item[3], ensure_ascii=False,
                                                             default=str)[:1000],
                                           status=item[4], dur_ms=item[5], error=item[6][:200]))
                    s.commit()
                return
            except Exception:
                if attempt == 2:
                    logger.warning("事件批量写入失败（已重试 3 次），丢弃 %s 条 run_id=%s",
                                   len(batch), self.run_id, exc_info=True)
                    return
                time.sleep(0.05 * (2 ** attempt))  # 0.05s / 0.1s 退避


# 缓冲区按 run_id 注册。不用 contextvar：LangGraph 的并行分支在新线程执行，
# 线程池不会传播 contextvars，按 run_id 查表才是线程安全的。
_buffers: dict[str, EventBuffer] = {}
_buffers_lock = threading.Lock()


def buffer_for(run_id: str) -> EventBuffer | None:
    with _buffers_lock:
        return _buffers.get(run_id)


def register_buffer(buffer: EventBuffer) -> None:
    with _buffers_lock:
        _buffers[buffer.run_id] = buffer


def drop_buffer(run_id: str) -> None:
    with _buffers_lock:
        _buffers.pop(run_id, None)


def append_event(run_id: str, event: str, data: dict) -> None:
    """无缓冲区时的直写路径（例如请求线程里记录 api.invoked）。"""
    payload = json.dumps(data, ensure_ascii=False, default=str)
    for attempt in range(2):
        try:
            with SessionLocal() as s:
                seq = (s.query(func.coalesce(func.max(RunEvent.seq), 0))
                        .filter(RunEvent.run_id == run_id).scalar() or 0) + 1
                s.add(RunEvent(id=uid("ev"), run_id=run_id, seq=seq, event=event, data=payload))
                s.commit()
            return
        except Exception:
            if attempt == 1:
                raise
            time.sleep(0.02)


def emit(db: Session, run_id: str, event: str, data: dict) -> None:
    """写一条运行事件：该 run 正在执行时走批量缓冲，否则直写。"""
    from .tracing import current_request_id

    rid = current_request_id()
    if rid and isinstance(data, dict):
        data = {**data, "request_id": rid}
    buffer = buffer_for(run_id)
    if buffer is not None:
        buffer.add_event(event, data)
        return
    append_event(run_id, event, data)


def checkpoint(db: Session, run_id: str, step: int, node: str, state: dict) -> None:
    buffer = buffer_for(run_id)
    if buffer is not None:
        buffer.add_checkpoint(step, node, state)
        return
    with SessionLocal() as s:
        s.add(Checkpoint(id=uid("cp"), run_id=run_id, step=step, node=node,
                         state_json=json.dumps(state, ensure_ascii=False, default=str)[:20000]))
        s.commit()


def record_tool_call(db: Session, run: Run, tool_name: str, params: dict,
                     status: str, dur_ms: int, error: str = "") -> None:
    buffer = buffer_for(run.id)
    if buffer is not None:
        buffer.add_tool_call(run.trace_id, tool_name, params, status, dur_ms, error)
        return
    with SessionLocal() as s:
        s.add(ToolCall(id=uid("tc"), tool_name=tool_name, trace_id=run.trace_id, run_id=run.id,
                       params=json.dumps(params, ensure_ascii=False, default=str)[:1000],
                       status=status, dur_ms=dur_ms, error=error[:200]))
        s.commit()