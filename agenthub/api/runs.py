"""运行接口：触发运行、SSE 事件、Checkpoint、审批、Trace 与统计。"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Security
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from .. import runner as runner_mod
from ..auth import require_admin
from ..config import settings
from ..db import SessionLocal, get_db
from ..errors import NotFound
from ..models import Agent, AppKey, Checkpoint, Run, RunEvent, ToolCall
from ..runner import uid
from ..schemas import ApproveRequest, RunCreate, checkpoint_out, run_out

router = APIRouter()

TERMINAL = ("COMPLETED", "FAILED", "REJECTED", "CANCELLED")


def _get_run(db: Session, run_id: str) -> Run:
    run = db.get(Run, run_id)
    if not run:
        raise NotFound(f"运行不存在：{run_id}")
    return run


@router.get("/runs")
def list_runs(limit: int = 50, agent_id: str | None = None, status: str | None = None,
              db: Session = Depends(get_db)):
    query = db.query(Run)
    if agent_id:
        query = query.filter(Run.agent_id == agent_id)
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        if statuses:
            query = query.filter(Run.status.in_(statuses))
    rows = query.order_by(Run.created_at.desc()).limit(max(1, min(500, limit))).all()
    return [run_out(r) for r in rows]


@router.post("/runs", status_code=201)
def create_run(body: RunCreate, db: Session = Depends(get_db)):
    agent = db.get(Agent, body.agent_id)
    if not agent:
        raise NotFound(f"智能体不存在：{body.agent_id}")
    customer_no = body.customer_no or (body.payload.get("customer_no") or "C-DEMO")
    run = runner_mod.create_run(db, agent, body.payload, customer_no,
                                async_mode=body.async_mode,
                                idempotency_key=body.idempotency_key)
    return run_out(run)


@router.get("/runs/{run_id}")
def get_run(run_id: str, db: Session = Depends(get_db)):
    run = _get_run(db, run_id)
    events = (db.query(RunEvent).filter(RunEvent.run_id == run_id)
                .order_by(RunEvent.seq).all())
    cps = (db.query(Checkpoint).filter(Checkpoint.run_id == run_id)
             .order_by(Checkpoint.step).all())
    data = run_out(run)
    data["events"] = [{"seq": e.seq, "event": e.event,
                       "data": json.loads(e.data or "{}"),
                       "time": e.created_at.strftime("%H:%M:%S")} for e in events]
    data["checkpoints"] = [checkpoint_out(c) for c in cps]
    return data


@router.get("/runs/{run_id}/events")
async def stream_events(run_id: str, request_offset: int = 0, db: Session = Depends(get_db)):
    """SSE 事件流；支持从指定 seq 之后继续（等价 Last-Event-ID）。"""
    run = db.get(Run, run_id)
    if not run:
        raise NotFound(f"运行不存在：{run_id}")

    async def gen():
        last = max(0, request_offset)
        deadline = time.time() + settings.run_timeout_s
        idle = 0
        # 复用单个会话轮询，避免每 0.2s 新建 / 关闭连接占用连接池
        db = SessionLocal()
        try:
            while True:
                rows, status = [], "UNKNOWN"
                run = db.get(Run, run_id)
                status = run.status if run else "UNKNOWN"
                events = (db.query(RunEvent)
                            .filter(RunEvent.run_id == run_id, RunEvent.seq > last)
                            .order_by(RunEvent.seq).all())
                for e in events:
                    rows.append((e.seq, e.event, e.data or "{}"))
                db.expunge_all()  # 释放 ORM 对象，避免长会话内存累积

                for seq, event, data in rows:
                    last = seq
                    payload = json.dumps({"seq": seq, "event": event, "data": json.loads(data)},
                                         ensure_ascii=False)
                    yield f"id: {seq}\nevent: {event}\ndata: {payload}\n\n"

                if status in TERMINAL and not rows:
                    idle += 1
                    if idle >= 2:
                        yield f"event: stream.closed\ndata: {json.dumps({'status': status})}\n\n"
                        return
                if time.time() > deadline:
                    yield "event: stream.timeout\ndata: {}\n\n"
                    return
                await asyncio.sleep(0.2)
        finally:
            db.close()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/runs/{run_id}/checkpoints")
def list_checkpoints(run_id: str, db: Session = Depends(get_db)):
    _get_run(db, run_id)
    rows = (db.query(Checkpoint).filter(Checkpoint.run_id == run_id)
              .order_by(Checkpoint.step).all())
    return [checkpoint_out(c) for c in rows]


@router.post("/runs/{run_id}/approve")
def approve_run(run_id: str, body: ApproveRequest, db: Session = Depends(get_db),
                _admin: AppKey | None = Security(require_admin)):
    _get_run(db, run_id)
    run = runner_mod.approve(db, run_id, body.decision, body.comment)
    return run_out(run)


@router.post("/runs/{run_id}/replay")
def replay_run(run_id: str, payload: dict | None = None, db: Session = Depends(get_db)):
    _get_run(db, run_id)
    run = runner_mod.replay(db, run_id, (payload or {}).get("checkpoint_id", ""))
    return run_out(run)


# ---------------- 运行监控 ----------------
def _spans(db: Session, run: Run) -> list[dict]:
    calls = (db.query(ToolCall).filter(ToolCall.run_id == run.id)
               .order_by(ToolCall.created_at).all())
    events = (db.query(RunEvent).filter(RunEvent.run_id == run.id)
                .order_by(RunEvent.seq).all())
    spans = [
        {"n": "agenthub.request", "k": "网关", "d": run.dur_ms, "depth": 0,
         "a": f"POST /api/v1/runs agent={run.agent_id} v{run.agent_version}"},
        {"n": "agenthub.run", "k": "运行时", "d": run.dur_ms, "depth": 1,
         "a": f"thread={run.thread_id} status={run.status}"},
    ]
    steps = [e for e in events if e.event in ("node.start", "node.result", "tool.result",
                                             "message.delta", "node.skipped")]
    pending: dict[str, list[dict]] = {}
    current_node = ""
    for e in steps:
        data = json.loads(e.data or "{}")
        if e.event == "node.start":
            current_node = data.get("node_id") or ""
            span = {"n": f"node:{current_node}", "k": "节点", "d": 0, "depth": 2,
                    "node": current_node, "level": "DEFAULT",
                    "a": f"{data.get('node')} step={data.get('step')}"}
            spans.append(span)
            pending.setdefault(current_node, []).append(span)
        elif e.event == "node.result":
            node_id = data.get("node") or current_node
            queue = pending.get(node_id or "")
            if queue:
                span = queue.pop(0)
                span["d"] = data.get("dur_ms", 0)
                if data.get("error") or data.get("status") == "FAIL":
                    span["level"] = "ERROR"
        elif e.event == "tool.result":
            failed = data.get("status") not in ("OK", None)
            spans.append({"n": f"tool:{data.get('tool')}", "k": "工具",
                          "d": data.get("dur_ms", 0), "depth": 3, "node": current_node,
                          "level": "ERROR" if failed else "DEFAULT",
                          "a": f"status={data.get('status')}"})
        elif e.event == "message.delta":
            spans.append({"n": "gen_ai.chat", "k": "模型", "d": data.get("dur_ms", 0),
                          "depth": 3, "node": current_node, "level": "DEFAULT",
                          "a": f"model={data.get('model')} alias={data.get('alias')}"})
    # 用工具调用记录补全耗时（更准确）
    by_name = {}
    for c in calls:
        by_name.setdefault(c.tool_name, []).append(c.dur_ms)
    for s in spans:
        if s["n"].startswith("tool:") and not s["d"]:
            durs = by_name.get(s["n"][5:], [])
            if durs:
                s["d"] = durs[-1]
    return spans


@router.get("/traces")
def list_traces(limit: int = 50, offset: int = 0, status: str | None = None,
                agent_id: str | None = None, q: str | None = None,
                db: Session = Depends(get_db)):
    query = db.query(Run)
    if status and status != "全部":
        query = query.filter(Run.status == status)
    if agent_id:
        query = query.filter(Run.agent_id == agent_id)
    if q:
        query = query.filter((Run.trace_id.contains(q)) | (Run.customer_no.contains(q))
                             | (Run.agent_name.contains(q)))
    rows = (query.order_by(Run.created_at.desc()).offset(max(0, offset))
                 .limit(max(1, min(200, limit))).all())
    return [{"id": r.trace_id or r.id, "run_id": r.id, "agent": r.agent_name,
             "agent_id": r.agent_id, "v": r.agent_version, "customer": r.customer_no,
             "status": r.status, "dur": r.dur_ms, "tokens": r.tokens,
             "at": r.created_at.strftime("%Y-%m-%d %H:%M:%S")} for r in rows]


@router.get("/traces/{trace_id}")
def get_trace(trace_id: str, db: Session = Depends(get_db)):
    run = (db.query(Run).filter(Run.trace_id == trace_id).first()
           or db.query(Run).filter(Run.id == trace_id).first())
    if not run:
        raise NotFound("Trace 不存在")
    return {"id": run.trace_id or run.id, "run_id": run.id, "agent": run.agent_name,
            "agent_id": run.agent_id, "customer": run.customer_no, "status": run.status,
            "dur": run.dur_ms, "tokens": run.tokens, "error": run.error,
            "report_path": run.report_path,
            "start": run.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "finished": run.finished_at.strftime("%Y-%m-%d %H:%M:%S") if run.finished_at else "",
            "spans": _spans(db, run)}


def _percentile(values: list[int], p: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return int(ordered[idx])


@router.get("/stats")
def get_stats(days: int = 0, db: Session = Depends(get_db)):
    """运行与工具统计。``days`` 为 0 表示全部（上限 365 天），7/30 等表示最近 N 天。

    聚合全部下推到 SQL（group_by + 条件聚合），不再全量加载运行记录到内存；
    工具成功率用单次条件聚合，消除 N+1 查询。
    """
    days = min(days, 365) if days else 0
    since = datetime.now() - timedelta(days=days) if days > 0 else None

    run_q = db.query(Run)
    call_q = db.query(ToolCall)
    if since:
        run_q = run_q.filter(Run.created_at >= since)
        call_q = call_q.filter(ToolCall.created_at >= since)

    # 状态分布 + 完成时延聚合（单次扫描）
    status_rows = (run_q.with_entities(Run.status, func.count(Run.id),
                                       func.avg(Run.dur_ms))
                        .group_by(Run.status).all())
    by_status = {status: count for status, count, _ in status_rows}
    total = sum(by_status.values())
    completed = by_status.get("COMPLETED", 0)
    failed = by_status.get("FAILED", 0)
    rejected = by_status.get("REJECTED", 0)
    interrupted = by_status.get("INTERRUPTED", 0)
    waiting = by_status.get("WAITING_APPROVAL", 0)
    terminal = completed + failed + rejected + interrupted
    avg_completed = next((int(avg or 0) for status, _, avg in status_rows
                          if status == "COMPLETED"), 0)

    # P50 / P95：仅取完成运行的时延列（SQLite 无百分位函数，按行计算）
    durations = [r.dur_ms for r in run_q.with_entities(Run.dur_ms)
                 .filter(Run.status == "COMPLETED", Run.dur_ms > 0).all()]

    # 工具统计：名称 / 调用数 / 成功数 / 平均时延，单次条件聚合
    tool_rows = (call_q.with_entities(
                     ToolCall.tool_name,
                     func.count(ToolCall.id),
                     func.sum(case((ToolCall.status == "成功", 1), else_=0)),
                     func.avg(ToolCall.dur_ms))
                  .group_by(ToolCall.tool_name).all())
    tools = []
    for name, count, ok, avg_ms in tool_rows:
        ok = int(ok or 0)
        tools.append({"name": name, "calls": count, "ok": ok, "fail": count - ok,
                      "success_rate": round(ok / count, 4) if count else 0,
                      "avg": int(avg_ms or 0)})
    tools.sort(key=lambda t: t["calls"], reverse=True)

    failures = (call_q.filter(ToolCall.status != "成功")
                      .order_by(ToolCall.created_at.desc()).limit(10).all())

    # 按智能体聚合（单次 group_by，条件聚合出完成数 / 失败数 / 完成均时延）
    completed_flag = case((Run.status == "COMPLETED", 1), else_=0)
    failed_flag = case((Run.status.in_(("FAILED", "REJECTED", "INTERRUPTED")), 1), else_=0)
    agent_rows_raw = (run_q.with_entities(
                          Run.agent_id, Run.agent_name,
                          func.count(Run.id),
                          func.sum(completed_flag),
                          func.sum(failed_flag),
                          func.avg(case((Run.status == "COMPLETED", Run.dur_ms))))
                       .group_by(Run.agent_id, Run.agent_name).all())
    agent_rows = []
    for agent_id, agent_name, runs_n, done_n, failed_n, avg_dur in agent_rows_raw:
        done_n = int(done_n or 0)
        agent_rows.append({"id": agent_id, "name": agent_name, "runs": runs_n,
                           "completed": done_n, "failed": int(failed_n or 0),
                           "avg_dur": int(avg_dur or 0),
                           "success_rate": round(done_n / runs_n, 4) if runs_n else 0})
    agent_rows.sort(key=lambda a: a["runs"], reverse=True)

    return {
        "runs": total, "completed": completed, "failed": failed, "waiting": waiting,
        "rejected": rejected, "interrupted": interrupted, "terminal": terminal,
        "success_rate": round(completed / terminal, 4) if terminal else 0,
        "avg_dur": avg_completed,
        "p50": _percentile(durations, 0.5), "p95": _percentile(durations, 0.95),
        "tools": tools, "agents": agent_rows,
        "failures": [{"tool": c.tool_name, "error": c.error, "dur_ms": c.dur_ms,
                      "run_id": c.run_id,
                      "time": c.created_at.strftime("%m-%d %H:%M:%S")} for c in failures],
        "range_days": days, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
