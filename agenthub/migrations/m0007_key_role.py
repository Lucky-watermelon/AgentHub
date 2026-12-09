"""app_keys 增加 role 字段：区分管理面凭证（admin）与对外调用凭证（call）。

管理面接口（凭证/配额/智能体/技能/工具等写操作）要求 role=admin；
对外调用（/invoke、/v1）任意启用凭证即可。旧库默认回填 call。

迁移必须幂等：先判断列是否存在。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

VERSION = 7
DESCRIPTION = "app_keys: role 字段（admin / call），旧数据回填 call"


def up(conn) -> None:
    existing = {column["name"] for column in inspect(conn).get_columns("app_keys")}
    if "role" not in existing:
        conn.execute(text("ALTER TABLE app_keys ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'call'"))
