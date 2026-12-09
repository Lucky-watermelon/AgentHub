"""幂等键唯一约束：并发重复提交同一 Idempotency-Key 时只允许创建一条运行。

此前幂等靠「先查询后插入」，并发下两个请求可同时通过查询各插一行，
导致同一键重复执行。这里把 runs.idempotency_key 改为部分唯一索引
（仅对非空键生效，空字符串不冲突），并在应用层捕获 IntegrityError 兜底。

迁移必须幂等：先判断索引是否存在。
"""
from __future__ import annotations

from sqlalchemy import inspect, text

VERSION = 6
DESCRIPTION = "runs: idempotency_key 部分唯一索引（非空键唯一）"

INDEX_NAME = "uq_runs_idempotency_key"


def up(conn) -> None:
    existing = {idx["name"] for idx in inspect(conn).get_indexes("runs")}
    if INDEX_NAME in existing:
        return
    # SQLite / PostgreSQL 均支持部分唯一索引；空字符串（无幂等键）不参与约束
    conn.execute(text(
        f"CREATE UNIQUE INDEX {INDEX_NAME} ON runs (idempotency_key) "
        "WHERE idempotency_key <> ''"))
