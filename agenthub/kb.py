"""知识库：文本切分、轻量向量化、检索。

裁剪后只保留单库最小闭环：无多租户 ACL、无密级。
向量用字符 bigram 哈希到 64 维，离线可跑；后续可替换为真实 embedding。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading

from sqlalchemy.orm import Session

from .models import KbChunk, KbDoc

DIM = 64

# 切片向量解析缓存：{chunk_id: (vector_json, parsed_vector)}。
# 检索是热路径（每次运行都会触发），避免重复 json.loads；索引重建时失效。
_vec_cache: dict[str, list[float]] = {}
_vec_cache_lock = threading.Lock()
_vec_cache_raw: dict[str, str] = {}


def _cached_vector(chunk_id: str, vector_json: str) -> list[float]:
    with _vec_cache_lock:
        if _vec_cache_raw.get(chunk_id) == vector_json and chunk_id in _vec_cache:
            return _vec_cache[chunk_id]
    vec = json.loads(vector_json or "[]")
    with _vec_cache_lock:
        _vec_cache[chunk_id] = vec
        _vec_cache_raw[chunk_id] = vector_json
    return vec


def _invalidate_cache(doc_id: str | None = None) -> None:
    with _vec_cache_lock:
        if doc_id is None:
            _vec_cache.clear()
            _vec_cache_raw.clear()
            return
        prefix = f"{doc_id}_"
        for key in [k for k in _vec_cache if k.startswith(prefix)]:
            _vec_cache.pop(key, None)
            _vec_cache_raw.pop(key, None)


def split_text(text: str, size: int = 500) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    parts = re.split(r"\n{2,}|(?<=[。！？；])", text)
    chunks: list[str] = []
    buf = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(buf) + len(part) <= size:
            buf += part
        else:
            if buf:
                chunks.append(buf)
            buf = part if len(part) <= size else part[:size]
    if buf:
        chunks.append(buf)
    return chunks or [text[:size]]


def vectorize(text: str) -> list[float]:
    vec = [0.0] * DIM
    clean = re.sub(r"\s+", "", text or "")
    for i in range(len(clean) - 1):
        gram = clean[i:i + 2]
        digest = hashlib.md5(gram.encode("utf-8")).digest()
        vec[int.from_bytes(digest[:2], "big") % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    return [round(v / norm, 6) for v in vec] if norm else vec


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def index_document(db: Session, doc: KbDoc, size: int = 500) -> int:
    db.query(KbChunk).filter(KbChunk.doc_id == doc.id).delete()
    _invalidate_cache(doc.id)  # 切片重建，失效该文档的向量缓存
    chunks = split_text(doc.content, size)
    for i, text in enumerate(chunks):
        db.add(KbChunk(
            id=f"{doc.id}_c{i:03d}", doc_id=doc.id, idx=i + 1,
            text=text, vector_json=json.dumps(vectorize(text)),
        ))
    doc.chunks = len(chunks)
    doc.status = "已索引"
    db.commit()
    return len(chunks)


def retrieve(db: Session, query: str, top_k: int = 4, mode: str = "hybrid") -> list[dict]:
    """检索切片。

    ``mode=hybrid``（默认）向量相似度 0.6 + 关键词命中率 0.4；
    ``mode=vector`` 只用向量相似度排序，便于对照两种召回效果。
    """
    q = (query or "").strip()
    if not q:
        return []
    mode = "vector" if str(mode).lower() == "vector" else "hybrid"
    qvec = vectorize(q)
    terms = [t for t in re.split(r"[\s,，、；;]+", q) if t]
    rows = db.query(KbChunk).all()
    doc_names = {d.id: d.name for d in db.query(KbDoc).all()}
    scored: list[dict] = []
    for row in rows:
        vec = _cached_vector(row.id, row.vector_json or "[]")
        sim = cosine(qvec, vec)
        hit = sum(1 for t in terms if t in row.text) / max(1, len(terms))
        score = sim if mode == "vector" else 0.6 * sim + 0.4 * hit
        scored.append({"row": row, "score": score, "sim": sim, "hit": hit})
    scored.sort(key=lambda x: x["score"], reverse=True)
    out = []
    for item in scored[:max(1, top_k)]:
        row = item["row"]
        out.append({
            "id": row.id, "doc": row.doc_id, "doc_name": doc_names.get(row.doc_id, row.doc_id),
            "idx": row.idx, "text": row.text,
            "score": round(item["score"], 4),
            "vec": round(item["sim"], 4),
            "hit": round(item["hit"], 4),
        })
    return out
