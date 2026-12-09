"""HTML 全景分析报告渲染（Jinja2）。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import settings

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_env = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)


def _pct(value, digits: int = 1) -> str:
    """金额/比率格式化：字段缺失或类型异常时降级为「—」，不阻断报告生成。

    注意 Jinja2 的 Undefined 在 float() 时抛的是 UndefinedError 而非 TypeError，
    因此这里按 Exception 兜底。
    """
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.{digits}f}%"
    except Exception:
        return "—"


def _money(value) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):,.2f}"
    except Exception:
        return "—"


def render_report(customer_no: str, payload: dict, features: dict, summary: str = "",
                  evidence: dict | None = None) -> str:
    tpl = _env.get_template("report.html")
    credit = features.get("credit") or {}
    finance = features.get("finance") or {}
    judicial = features.get("judicial") or {}
    flags = list(dict.fromkeys(
        (credit.get("risk_flags") or []) + (finance.get("risk_flags") or [])
        + (credit.get("script_reasons") or []) + (finance.get("script_flags") or [])))
    evidence = evidence or {}
    evidence_map = {item.get("id"): item for item in (evidence.get("items") or [])}
    return tpl.render(
        customer_no=customer_no or "—",
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        summary=summary or "暂无模型结论",
        credit=credit,
        finance=finance,
        judicial=judicial,
        ai=features.get("ai") or {},
        kb=features.get("kb") or {},
        evidence=evidence,
        evidence_map=evidence_map,
        flags=flags,
        payload=payload,
        pct=_pct,
        money=_money,
    )


def save_report(html: str, customer_no: str, run_id: str) -> str:
    """写入 reports/ 目录，返回相对路径。

    先写临时文件再原子重命名，避免并发 / 崩溃时读到半截 HTML。
    """
    settings.reports_path.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in (customer_no or "customer") if c.isalnum() or c in "-_") or "customer"
    name = f"{safe}_{run_id}.html"
    _atomic_write(settings.reports_path / name, html)
    _atomic_write(settings.reports_path / f"{safe}.html", html)
    return f"reports/{name}"


def _atomic_write(path: Path, html: str) -> None:
    tmp = path.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(path)  # 原子重命名（同目录内）
