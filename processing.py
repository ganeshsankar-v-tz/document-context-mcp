"""Sectioning, keywords, summaries, BM25 search, comparison."""
import difflib, math, re
from collections import Counter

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
            "keywords": keywords(title + " " + content), "summary": summarize(content), "chars": len(content)}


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


def search(sections, query, top_k=5):
    if top_k <= 0:
        return []
    q_all = tokens(query)
    q = [t for t in q_all if t not in STOP] or q_all
    if not q:
        return []
    docs = [tokens(s["title"]) * 3 + tokens(s["content"]) for s in sections]
    N = len(docs)
    avg = (sum(map(len, docs)) / N) if N else 1
    df = Counter(t for d in docs for t in set(d))
    res = []
    for s, d in zip(sections, docs):
        tf, score = Counter(d), 0.0
        for t in q:
            if tf[t]:
                idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * 2.5 / (tf[t] + 1.5 * (0.25 + 0.75 * len(d) / (avg or 1)))
        if score > 0:
            res.append((score, s))
    res.sort(key=lambda x: -x[0])
    out = []
    for score, s in res[:top_k]:
        low, pos = s["content"].lower(), -1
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
        snip = re.sub(r"\s+", " ", s["content"][start:start + 300]).strip()
        out.append({"section_id": s["id"], "title": s["title"], "pages": s["pages"], "score": round(score, 3),
                    "snippet": snip})
    return out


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
