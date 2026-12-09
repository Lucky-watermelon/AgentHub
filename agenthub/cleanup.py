"""数据生命周期清理：终态运行超过保留期后清理事件 / 检查点 / 工具记录与报告。

``AH_RETENTION_DAYS=0``（默认）表示不清理；设为正整数后，应用启动时异步执行一次，
之后每天定时执行。清理范围仅限终态运行（COMPLETED / FAILED / REJECTED / INTERRUPTED），
进行中的运行与断点状态不受影响。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal
from .models import Checkpoint, Run, RunEvent, ToolCall
from .states import RunStatus

logger = logging.getLogger("agenthub.cleanup")

_terminal = RunStatus.TERMINAL


def cleanup_once() -> dict:
    """执行一次清理，返回各类删除数量。"""
    if settings.retention_days <= 0:
        return {"skipped": True, "reason": "retention_days=0"}

    cutoff = datetime.now() - timedelta(days=settings.retention_days)
    db: Session = SessionLocal()
    removed = {"runs": 0, "events": 0, "checkpoints": 0, "tool_calls": 0, "reports": 0}
    try:
        runs = (db.query(Run)
                  .filter(Run.status.in_(_terminal), Run.finished_at < cutoff)
                  .all())
        run_ids = [r.id for r in runs]
        if not run_ids:
            return {"skipped": True, "reason": "无过期运行", "cutoff": cutoff.isoformat()}

        removed["events"] = db.query(RunEvent).filter(RunEvent.run_id.in_(run_ids)).delete(
            synchronize_session=False)
        removed["checkpoints"] = db.query(Checkpoint).filter(
            Checkpoint.run_id.in_(run_ids)).delete(synchronize_session=False)
        removed["tool_calls"] = db.query(ToolCall).filter(
            ToolCall.run_id.in_(run_ids)).delete(synchronize_session=False)

        # 报告文件：删除文件名含 run_id 的 HTML（运行专属报告）
        report_dir = settings.reports_path
        if report_dir.exists():
            for run in runs:
                for f in report_dir.glob(f"*{run.id}*.html"):
                    f.unlink(missing_ok=True)
                    removed["reports"] += 1

        for run in runs:
            db.delete(run)
            removed["runs"] += 1
        db.commit()
        logger.info("数据清理完成 cutoff=%s 统计=%s", cutoff.isoformat(), removed)
        return {"skipped": False, "cutoff": cutoff.isoformat(), **removed}
    except Exception:
        db.rollback()
        logger.exception("数据清理失败")
        return {"skipped": False, "error": "清理异常，已回滚"}
    finally:
        db.close()


def start_periodic_cleanup() -> None:
    """启动定时清理线程：启动时执行一次，之后每 24 小时一次。"""
    if settings.retention_days <= 0:
        return

    def loop():
        while True:
            try:
                cleanup_once()
            except Exception:
                logger.exception("定时清理异常")
            time.sleep(24 * 3600)

    t = threading.Thread(target=loop, name="ah-cleanup", daemon=True)
    t.start()
