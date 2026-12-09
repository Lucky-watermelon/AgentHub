"""对外调用鉴权：AppKey / PAT，含管理面角色校验。

- 凭证只存 sha256 摘要，日志与响应体不出现明文。
- ``AH_AUTH_REQUIRED=true``（默认）时强制校验 ``/api/v1`` 与 `/v1`；
  显式关闭时允许匿名调用并记录调用方（仅建议本地演示）。
- 管理面接口（凭证 / 配额 / 智能体 / 技能 / 工具等写操作）要求 ``role=admin``；
  未配置任何 admin 凭证时管理面自动放行（本地开发形态），并在响应头提示。
- 支持三种携带方式：``Authorization: Bearer <key>``、``X-API-Key``、``?access_token=``
  （最后一种为 SSE / EventSource 等无法自定义请求头的场景准备）。
"""
from __future__ import annotations

import hashlib
from datetime import date

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .errors import ApiError, AuthRequired
from .models import AppKey
from .states import KeyRole, KeyStatus

DEMO_KEY = "ah_pat_demo_local_dev"


def digest(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def extract_token(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return (request.headers.get("x-api-key")
            or request.query_params.get("access_token")
            or "").strip()


def authenticate(db: Session, token: str) -> AppKey:
    if not token:
        raise AuthRequired("缺少凭证：请求头需带 Authorization: Bearer <AppKey>")
    key = db.query(AppKey).filter(AppKey.digest == digest(token)).first()
    if not key:
        raise AuthRequired("凭证无效")
    if key.status != KeyStatus.ENABLED:
        raise AuthRequired(f"凭证已{key.status}")
    if key.expires_at:
        try:
            expired = date.fromisoformat(key.expires_at[:10]) < date.today()
        except ValueError:
            # 无法解析的过期时间按 fail-closed 处理，避免非法数据绕过有效期
            expired = True
        if expired:
            raise AuthRequired(f"凭证已于 {key.expires_at} 过期")
    return key


def optional_key(request: Request, db: Session = Depends(get_db)) -> AppKey | None:
    """对外接口的调用方归因：未开启强制鉴权时允许匿名，但能识别出凭证。"""
    token = extract_token(request)
    if not token:
        if settings.auth_required:
            raise AuthRequired("缺少凭证：请求头需带 Authorization: Bearer <AppKey>")
        return None
    return authenticate(db, token)


def require_admin(request: Request, db: Session = Depends(get_db)) -> AppKey | None:
    """管理面接口闸门。

    - 库里存在任何 admin 凭证时：必须携带有效 admin 凭证，否则 403；
    - 不存在 admin 凭证时：放行（本地开发 / 演示形态），保证首次启动可用。
    """
    has_admin = db.query(AppKey).filter(AppKey.role == KeyRole.ADMIN).count() > 0
    if not has_admin:
        return None
    token = extract_token(request)
    if not token:
        raise AuthRequired("管理面接口需要凭证：Authorization: Bearer <AppKey>")
    key = authenticate(db, token)
    if key.role != KeyRole.ADMIN:
        raise ApiError("该凭证无管理面权限（需要 admin 角色）",
                       code="AH-AUTH-403", status_code=403)
    return key


def key_label(key: AppKey | None) -> str:
    return f"{key.app}/{key.prefix}" if key else "anonymous"
