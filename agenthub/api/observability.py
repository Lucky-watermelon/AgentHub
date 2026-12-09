"""可观测性接口：Langfuse 旁路配置与连通性测试。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Security
from sqlalchemy.orm import Session

from ..auth import require_admin
from ..db import get_db
from ..models import AppKey
from ..observability import config_view, send_test_event, update_config
from ..schemas import LangfuseUpdate

router = APIRouter()


@router.get("/observability/langfuse")
def get_langfuse(db: Session = Depends(get_db)):
    return config_view(db)


@router.post("/observability/langfuse")
def set_langfuse(body: LangfuseUpdate, db: Session = Depends(get_db),
                 _admin: AppKey | None = Security(require_admin)):
    return update_config(db, enabled=body.enabled, sampling=body.sampling, host=body.host)


@router.post("/observability/langfuse/test")
def test_langfuse(_admin: AppKey | None = Security(require_admin)):
    return send_test_event()
