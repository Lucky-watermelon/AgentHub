"""测试环境：数据目录指向临时目录，避免污染本地 data/。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(tempfile.mkdtemp(prefix="agenthub_test_"))
os.environ["AH_DATA_DIR"] = str(_ROOT / "data")
os.environ["AH_REPORTS_DIR"] = str(_ROOT / "reports")
os.environ["AH_LLM_MOCK"] = "true"
os.environ["AH_SEED_DEMO"] = "true"
# 测试套件沿用本地演示形态：不强制鉴权（凭证仍会被校验），
# 且禁用 SSRF 私网拦截（部分用例使用本地回环地址的 HTTP 工具）。
os.environ["AH_AUTH_REQUIRED"] = "false"
os.environ["AH_HTTP_TOOL_ALLOW_PRIVATE"] = "true"


@pytest.fixture(scope="session")
def admin_headers():
    """管理面接口需要 admin 凭证；DEMO_KEY 在 seed 中即为 admin。"""
    from agenthub.auth import DEMO_KEY

    return {"Authorization": f"Bearer {DEMO_KEY}"}


@pytest.fixture(scope="session")
def client(admin_headers):
    """共享 TestClient：默认携带 admin 鉴权头，管理面接口可直接调用。"""
    from agenthub.main import app

    with TestClient(app, headers=admin_headers) as c:
        yield c


def wait_for_run(client, run_id: str, timeout: float = 30.0) -> dict:
    """轮询等待运行到达终态（审批异步恢复后需要）。返回运行详情。"""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail["status"] in ("COMPLETED", "FAILED", "REJECTED", "INTERRUPTED"):
            return detail
        time.sleep(0.3)
    raise TimeoutError(f"运行 {run_id} 在 {timeout}s 内未到达终态")


@pytest.fixture(autouse=True)
def _drain_run_queue():
    """每个用例结束后等待运行执行器队列排空。

    前面的用例会提交大量 async 运行；若队列（AH_RUN_QUEUE_SIZE，默认 32）未排空，
    后续用例的 async 提交会被 AH-RUNTIME-429 拒绝，造成跨文件串扰。
    """
    yield
    import time

    from agenthub.executor import pool_stats

    for _ in range(100):  # 最多等 20 秒
        stats = pool_stats()
        if stats.get("pending", 0) == 0 and stats.get("running", 0) == 0:
            break
        time.sleep(0.2)
