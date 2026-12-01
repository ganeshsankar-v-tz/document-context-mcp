"""Sectioning, keywords, summaries, BM25 / hybrid semantic search, comparison."""
import difflib
import math
import re
from collections import Counter

from document_context_mcp.ai_features import cosine_sim, count_tokens

STOP = set("""the and for with that this from are was were will have has not but you your can all any may must should
shall into than then them they their there which when what where who how its also use used using each per via one two
would could about after before between because while these those such other more most some only over under
is be to of in on at by as or an if no so do we he my me""".split())


def tokens(text):
    return re.findall(r"[a-z0-9_]{2,}", text.lower())


def keywords(text, n=8):
    c = Counter(t for t in tokens(text) if len(t) > 3 and t not in STOP and not t.isdigit())
    return [w for w, _ in c.most_common(n)]


def summarize(text, limit=300):
    flat = re.sub(r"\s+", " ", text).strip()
    out = ""
    for s in re.split(r"(?<=[.!?])\s+", flat):
        sep = 1 if out else 0
        if len(out) + sep + len(s) > limit and out:
            break
        out += (" " if out else "") + s
    return out[:limit] + ("..." if len(out) > limit else "")


def _make(idx, title, level, parts, pages):
    content = "\n".join(parts).strip()
    return {"id": f"s{idx}", "title": title, "level": level, "pages": sorted(pages), "content": content,
            "keywords": keywords(title + " " + content), "summary": summarize(content),
            "chars": len(content), "tokens": count_tokens(content)}


def sectionize(blocks, chunk_chars=2500):
    secs, title, level, parts, pages = [], None, 1, [], set()
    head_page, cur_items, first_items = None, [], []

    def close():
        nonlocal parts, pages, cur_items, first_items
        if parts or title:
            if not secs:
                first_items = cur_items
            secs.append(_make(len(secs) + 1, title or "Introduction", level, parts, pages))
        parts, pages, cur_items = [], set(), []

    for b in blocks:
        if b["kind"] == "heading":
            close()
            title, level = b["text"], b["level"]
            if not secs:
                head_page = b["page"]
            if b["page"]:
                pages.add(b["page"])
        else:
            parts.append(b["text"])
            for ln in b["text"].split("\n"):
                cur_items.append((ln, b["page"]))
            if b["page"]:
                pages.add(b["page"])
    close()
    # no structure found: split long text into parts while preserving per-chunk pages
    if len(secs) == 1 and secs[0]["chars"] > chunk_chars * 1.5:
        s, out, buf, bp = secs[0], [], [], set()
        if head_page:
            bp.add(head_page)
        base = s["title"]
        for para, pg in first_items:
            buf.append(para)
            if pg:
                bp.add(pg)
            if sum(map(len, buf)) >= chunk_chars:
                out.append(_make(len(out) + 1, f"{base} (part {len(out) + 1})", 1, buf, bp))
                buf, bp = [], set()
        if buf:
            out.append(_make(len(out) + 1, f"{base} (part {len(out) + 1})", 1, buf, bp))
        return out
    return secs


def _query_tokens(query):
    q_all = tokens(query)
    return [t for t in q_all if t not in STOP] or q_all


def _bm25_scores(sections, q):
    if not q or not sections:
        return {}
    docs = [tokens(s["title"]) * 3 + tokens(s["content"]) for s in sections]
    N = len(docs)
    avg = (sum(map(len, docs)) / N) if N else 1
    df = Counter(t for d in docs for t in set(d))
    scores = {}
    for idx, d in enumerate(docs):
        tf, score = Counter(d), 0.0
        for t in q:
            if tf[t]:
                idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * 2.5 / (tf[t] + 1.5 * (0.25 + 0.75 * len(d) / (avg or 1)))
        if score > 0:
            scores[idx] = score
    return scores


def _snippet(content, q):
    low, pos = content.lower(), -1
    for t in q:
        m = re.search(rf"\b{re.escape(t)}\b", low)
        if m:
            pos = m.start()
            break
    if pos < 0:
        for t in q:
            pos = low.find(t)
            if pos >= 0:
                break
    start = max(0, pos - 80) if pos >= 0 else 0
    return re.sub(r"\s+", " ", content[start:start + 300]).strip()


def search(sections, query, top_k=5):
    if top_k <= 0:
        return []
    q = _query_tokens(query)
    if not q:
        return []
    scores = _bm25_scores(sections, q)
    ranked = sorted(((scores[idx], sections[idx]) for idx in scores), key=lambda x: -x[0])
    return [{"section_id": s["id"], "title": s["title"], "pages": s["pages"], "score": round(score, 3),
             "snippet": _snippet(s["content"], q)} for score, s in ranked[:top_k]]


def hybrid_search(sections, query, sec_vecs=None, query_vec=None, top_k=5, mode="hybrid", provider="local-ngram", extra_fields=None):
    """Search sections using keyword (BM25), semantic (cosine), or hybrid fusion."""
    if mode not in ("hybrid", "semantic", "keyword"):
        raise ValueError("mode must be 'hybrid', 'semantic', or 'keyword'.")
    if top_k <= 0 or not sections or not query or not query.strip():
        return []
    if mode == "keyword":
        q = _query_tokens(query)
        if not q:
            return []
        scores = _bm25_scores(sections, q)
        ranked_kw = sorted(((scores[idx], idx, sections[idx]) for idx in scores), key=lambda x: -x[0])
        return [
            {**(extra_fields[idx] if extra_fields else {}), "section_id": s["id"], "title": s["title"],
             "pages": s["pages"], "score": round(score, 3), "match_type": "keyword",
             "snippet": _snippet(s["content"], q)}
            for score, idx, s in ranked_kw[:top_k]
        ]

    q = _query_tokens(query)
    bm = _bm25_scores(sections, q) if mode == "hybrid" else {}
    max_bm = max(bm.values(), default=0.0)
    min_sim = 0.22 if provider == "local-ngram" else 0.25

    ranked = []
    for idx, s in enumerate(sections):
        b_score = bm.get(idx, 0.0)
        sim = cosine_sim(query_vec, sec_vecs[idx]) if (query_vec and sec_vecs and idx < len(sec_vecs)) else 0.0
        if mode == "semantic":
            if sim >= min_sim:
                ranked.append((sim, "semantic", idx, s))
        else:
            if b_score > 0 or sim >= min_sim:
                norm_bm = (b_score / max_bm) if max_bm > 0 else 0.0
                fused = (0.6 * norm_bm + 0.4 * max(0.0, sim)) if max_bm > 0 else sim
                mtype = "hybrid" if (b_score > 0 and sim >= min_sim) else ("keyword" if b_score > 0 else "semantic")
                ranked.append((fused, mtype, idx, s))

    ranked.sort(key=lambda item: -item[0])
    return [{**(extra_fields[idx] if extra_fields else {}), "section_id": s["id"], "title": s["title"],
             "pages": s["pages"], "score": round(score, 3), "match_type": mtype,
             "snippet": _snippet(s["content"], q)}
            for score, mtype, idx, s in ranked[:top_k]]


def _index_sections(secs):
    counts = Counter()
    indexed = {}
    for s in secs:
        norm = re.sub(r"\W+", " ", s["title"].lower()).strip()
        idx = counts[norm]
        counts[norm] += 1
        indexed[(norm, idx)] = s
    return indexed


def compare(a, b, max_diff_lines=12):
    A, B = _index_sections(a), _index_sections(b)
    changed = []
    common = [k for k in B if k in A]
    for k in common:
        ratio = difflib.SequenceMatcher(None, A[k]["content"], B[k]["content"]).ratio()
        if ratio < 1:
            diff = [l for l in difflib.unified_diff(A[k]["content"].splitlines(), B[k]["content"].splitlines(),
                                                    lineterm="", n=0) if l[:1] in "+-" and l[:3] not in ("+++", "---")]
            changed.append({"title": B[k]["title"], "similarity": round(ratio, 3), "diff": diff[:max_diff_lines],
                            "diff_truncated": len(diff) > max_diff_lines})
    return {"added_sections": [B[k]["title"] for k in B if k not in A],
            "removed_sections": [A[k]["title"] for k in A if k not in B],
            "changed_sections": changed,
            "unchanged_count": len(common) - len(changed)}
