"""安全回归测试：固化已修复漏洞的防护，防止回退。

覆盖：
- 沙箱 AST 白名单阻断经注入全局对象（_sys）触达 os 的逃逸
- Jinja2 工具沙箱环境阻断 SSTI（__globals__ 链）
- 幂等键唯一约束（并发重复提交只创建一个运行）
- HTTP 工具 SSRF 防护拦截私网 / 保留地址
"""
from __future__ import annotations


import pytest

from agenthub import sandbox, tools_runtime
from agenthub.models import Tool


# ---------------- 沙箱逃逸 ----------------
def test_sandbox_blocks_sys_modules_escape():
    """脚本不得经 PREAMBLE 注入的 _sys 触达 os 模块。"""
    evil = """
m = _sys.modules['os']
out = m.popen('echo escaped').read()
emit({"pwned": out.strip()})
"""
    errors = sandbox.check_code(evil)
    assert errors, "AST 检查应拦截下划线开头的名字"
    result = sandbox.run_python(evil, {}, timeout_s=10)
    assert not result["ok"]
    assert result["result"] is None


def test_sandbox_blocks_dunder_names():
    """脚本不得使用任何下划线开头名字（含 __import__ 等）。"""
    for code in ("x = __import__('os')", "y = _json.dumps({})", "z = _ctx.get('a')"):
        assert sandbox.check_code(code), f"应拦截：{code}"


def test_sandbox_allows_safe_script():
    """正常脚本（无下划线名字）仍可执行。"""
    code = """
credit = payload.get("credit") or {}
emit({"ok": True, "limit": credit.get("total_limit")})
"""
    assert not sandbox.check_code(code)
    result = sandbox.run_python(code, {"payload": {"credit": {"total_limit": 100}}}, timeout_s=10)
    assert result["ok"]
    assert result["result"]["ok"] is True


# ---------------- Jinja2 SSTI ----------------
def test_jinja_tool_blocks_ssti():
    """Jinja2 工具不得经 __globals__ 链触达解释器。"""
    evil_template = ("{{ self.__init__.__globals__.__builtins__."
                     "__import__('os').popen('whoami').read() }}")
    tool = Tool(id="t_ssti", name="ssti-probe", impl="jinja2", status="启用",
                endpoint=evil_template, schema_json="{}", headers_json="{}", method="POST")
    from agenthub.errors import ToolFailed

    with pytest.raises(ToolFailed):
        tools_runtime.execute(tool, {}, ctx={})


def test_jinja_tool_renders_normal_template():
    """正常 Jinja2 模板仍可渲染。"""
    tool = Tool(id="t_ok", name="jinja-ok", impl="jinja2", status="启用",
                endpoint="额度：{{ params.credit.total_limit }}", schema_json="{}",
                headers_json="{}", method="POST")
    out = tools_runtime.execute(tool, {"credit": {"total_limit": 8000000}}, ctx={})
    assert "8000000" in out["rendered"]


# ---------------- SSRF 防护 ----------------
def test_ssrf_blocks_private_addresses(monkeypatch):
    """HTTP 工具 endpoint 指向私网 / 保留地址时被拦截。

    测试环境默认放行私网（AH_HTTP_TOOL_ALLOW_PRIVATE=true），这里临时关闭。
    """
    from agenthub.config import settings
    from agenthub.netguard import SsrfBlocked, check_endpoint

    monkeypatch.setattr(settings, "http_tool_allow_private", False)
    for url in ("http://127.0.0.1:8000/x", "http://169.254.169.254/latest/meta-data",
                "http://10.0.0.1/y", "http://192.168.1.1/z", "http://[::1]/w"):
        with pytest.raises(SsrfBlocked):
            check_endpoint(url)


def test_ssrf_rejects_non_http_scheme(monkeypatch):
    """非 http/https 协议被拒绝。"""
    from agenthub.config import settings
    from agenthub.netguard import SsrfBlocked, check_endpoint

    monkeypatch.setattr(settings, "http_tool_allow_private", False)
    with pytest.raises(SsrfBlocked):
        check_endpoint("ftp://example.com/x")


# ---------------- 幂等唯一约束 ----------------
def test_idempotency_unique_index_exists(client):
    """runs 表应存在幂等键部分唯一索引（client fixture 已触发建表）。"""
    from sqlalchemy import inspect

    from agenthub.db import engine

    idxs = {i["name"]: i for i in inspect(engine).get_indexes("runs")}
    assert "uq_runs_idempotency_key" in idxs
    assert idxs["uq_runs_idempotency_key"]["unique"] == 1


def test_idempotency_concurrent_reuse(client):
    """同一幂等键重复提交应复用同一运行（串行验证唯一约束生效）。"""
    from agenthub.auth import DEMO_KEY

    body = {"payload": {"credit": {"total_limit": 1000000, "used_limit": 100000}},
            "idempotency_key": "sec-idem-unique"}
    first = client.post("/api/v1/invoke/ag_001",
                        headers={"Authorization": f"Bearer {DEMO_KEY}"}, json=body).json()
    second = client.post("/api/v1/invoke/ag_001",
                         headers={"Authorization": f"Bearer {DEMO_KEY}"}, json=body).json()
    assert first["run_id"] == second["run_id"]
    assert second["idempotent_reuse"] is True
