"""Hash-based cache: extract once, reuse until the file changes."""
import base64
import binascii
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from document_context_mcp.ai_features import (
    count_tokens,
    detect_embedding_provider,
    detect_llm_provider,
    embed_texts,
    embedding_model_id,
    llm_model_id,
    payload_tokens,
    summarize_with_ai,
    token_counter_name,
)
from document_context_mcp.extractors import EXT_ALIASES, HANDLERS, extract_file, sniff_extension
from document_context_mcp.processing import sectionize

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache", "storage"}

_LOCKS_GUARD = threading.Lock()
_DOC_LOCKS = {}


def _doc_lock(key):
    with _LOCKS_GUARD:
        lock = _DOC_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DOC_LOCKS[key] = lock
        return lock


def _base_dir():
    env_home = os.environ.get("DOC_EXTRACTOR_HOME")
    if env_home:
        return Path(env_home).expanduser()
    repo_dir = Path(__file__).resolve().parent.parent
    if ((repo_dir / "requirements.txt").exists() or (repo_dir / "pyproject.toml").exists()) and os.access(repo_dir, os.W_OK):
        return repo_dir / "storage"
    return Path.home() / ".cache" / "document-context-mcp"


def _extracted_dir():
    return _base_dir() / "extracted"


def _atomic_write_json(target: Path, obj):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        for attempt in range(3):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _resolve_path(raw):
    s = str(raw).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s = urllib.request.url2pathname(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            s = f"//{parsed.netloc}{s}"
    p = Path(s).expanduser()
    candidates = [p]
    if not p.is_absolute():
        candidates.append(Path.home() / p)
    for cand in list(candidates):
        alias = EXT_ALIASES.get(cand.suffix.lower())
        if alias:
            candidates.append(cand.with_suffix(alias))
    for cand in candidates:
        if cand.exists():
            return cand.resolve()
    return p.resolve()


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def section_tokens(sec):
    return sec.get("tokens") if "tokens" in sec else count_tokens(sec.get("content", ""))


def doc_total_tokens(rec):
    if "total_tokens" in rec.get("metadata", {}):
        return rec["metadata"]["total_tokens"]
    return sum(section_tokens(s) for s in rec.get("sections", []))


def extract(path, force=False):
    """Return (record, cached). Re-extracts only if the file content changed."""
    p = _resolve_path(path)
    if p.is_dir():
        raise IsADirectoryError(f"Expected a file path, got a directory: {p}")
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {p}")
    digest = _sha256(p)
    slug = re.sub(r"[^a-z0-9]+", "-", p.stem.lower()).strip("-")[:40] or "doc"
    doc_id = f"{slug}-{digest[:8]}"
    extracted_dir = _extracted_dir()
    cache = extracted_dir / f"{doc_id}.json"
    with _doc_lock(str(cache)):
        if cache.exists() and not force:
            return json.loads(cache.read_text(encoding="utf-8")), True
        data = extract_file(p)
        sections = sectionize(data["blocks"])
        metadata = dict(data["metadata"])
        metadata["total_tokens"] = sum(section_tokens(s) for s in sections)
        rec = {"doc_id": doc_id, "name": p.name, "path": str(p), "hash": digest, "type": metadata["type"],
               "metadata": metadata, "notes": data["notes"], "pages": {str(k): v for k, v in data["pages"].items()},
               "sections": sections, "extracted_at": int(time.time())}
        _atomic_write_json(cache, rec)
        return rec, False


def extract_inline(data, encoding="base64", filename="", mime_type="", force=False):
    """Decode base64 or inline text attachment, stage by SHA-256, and extract/cache it."""
    if not data or not str(data).strip():
        raise ValueError("Inline data must not be empty.")
    enc = (encoding or "base64").strip().lower()
    if enc == "base64":
        raw_str = str(data).strip()
        if raw_str.startswith("data:") and "," in raw_str:
            header, raw_str = raw_str.split(",", 1)
            if not mime_type and ";" in header:
                mime_type = header[5:].split(";", 1)[0].strip()
        try:
            raw_bytes = base64.b64decode(raw_str, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"Invalid base64 payload: {exc}") from exc
    elif enc in ("text", "utf-8", "utf8"):
        raw_bytes = str(data).encode("utf-8")
    else:
        raise ValueError("encoding must be 'base64' or 'text'.")

    ext = sniff_extension(raw_bytes, filename=filename, mime_type=mime_type)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw_name = Path(filename).name if filename else f"attachment{ext}"
    stem = Path(raw_name).stem or "attachment"
    clean_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip() or "attachment"
    staged_dir = _base_dir() / "uploads" / digest[:12]
    staged_path = staged_dir / f"{clean_stem}{ext}"
    with _doc_lock(str(staged_path)):
        if not staged_path.exists():
            staged_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=staged_dir, suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw_bytes)
                os.replace(tmp_name, staged_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
    return extract(staged_path, force=force)


def get_embeddings(rec):
    """Return (vectors, provider, model), caching embeddings per document + provider/model."""
    secs = rec.get("sections", [])
    prov = detect_embedding_provider()
    model = embedding_model_id(prov)
    if not secs:
        return [], prov, model

    emb_path = _base_dir() / "embeddings" / f"{rec['doc_id']}.json"
    with _doc_lock(str(emb_path)):
        if emb_path.exists():
            cached = json.loads(emb_path.read_text(encoding="utf-8"))
            if cached.get("provider") == prov and cached.get("model") == model and len(cached.get("vectors", [])) == len(secs):
                return cached["vectors"], prov, model

        texts = [f"{s['title']}\n{s['content']}".strip() for s in secs]
        vecs, used_prov, used_model = embed_texts(texts)
        _atomic_write_json(emb_path, {"doc_id": rec["doc_id"], "provider": used_prov, "model": used_model, "vectors": vecs})
        return vecs, used_prov, used_model


def get_summaries(rec, secs, ai=False):
    """Return (summary_items, info_dict) with optional cached LLM summaries and extractive fallback."""
    if not ai:
        return [
            {"id": s["id"], "title": s["title"], "pages": s["pages"], "summary": s["summary"], "tokens": section_tokens(s)}
            for s in secs
        ], {"summary_type": "extractive"}

    prov = detect_llm_provider()
    if not prov:
        return [
            {"id": s["id"], "title": s["title"], "pages": s["pages"], "summary": s["summary"], "tokens": section_tokens(s)}
            for s in secs
        ], {
            "summary_type": "extractive",
            "note": "No LLM provider configured (set OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, or OLLAMA_HOST); returned extractive summaries.",
        }

    model = llm_model_id(prov)
    sum_path = _base_dir() / "summaries" / f"{rec['doc_id']}.json"
    key = f"{prov}:{model}"
    out = []
    notes = []
    with _doc_lock(str(sum_path)):
        cache = json.loads(sum_path.read_text(encoding="utf-8")) if sum_path.exists() else {}
        bucket = cache.setdefault(key, {})
        dirty = False
        for s in secs:
            sid = s["id"]
            if sid not in bucket:
                if not s["content"].strip():
                    bucket[sid] = s["summary"]
                else:
                    try:
                        res = summarize_with_ai(s["title"], s["content"])
                        bucket[sid] = res[0] if res else s["summary"]
                        dirty = True
                    except Exception as exc:
                        notes.append(f"{sid}: AI summary failed ({exc}); used extractive fallback")
                        out.append({"id": sid, "title": s["title"], "pages": s["pages"], "summary": s["summary"], "tokens": section_tokens(s)})
                        continue
            out.append({"id": sid, "title": s["title"], "pages": s["pages"], "summary": bucket[sid], "tokens": section_tokens(s)})
        if dirty:
            _atomic_write_json(sum_path, cache)
    info = {"summary_type": "ai" if len(notes) < len(secs) or not secs else "extractive", "provider": prov, "model": model}
    if notes:
        info["notes"] = notes
    return out, info


def record_usage(tool, docs, payload):
    """Record delivered tokens vs baseline full-document tokens in usage.json."""
    delivered = payload_tokens(payload)
    usage_path = _base_dir() / "usage.json"
    with _doc_lock(str(usage_path)):
        data = json.loads(usage_path.read_text(encoding="utf-8")) if usage_path.exists() else {
            "total_calls": 0, "tokens_delivered": 0, "by_tool": {}, "by_doc": {},
        }
        data["total_calls"] += 1
        data["tokens_delivered"] += delivered
        t_entry = data["by_tool"].setdefault(tool, {"calls": 0, "tokens_delivered": 0})
        t_entry["calls"] += 1
        t_entry["tokens_delivered"] += delivered

        seen_ids = set()
        for rec in docs:
            did = rec["doc_id"]
            if did in seen_ids:
                continue
            seen_ids.add(did)
            d_entry = data["by_doc"].setdefault(did, {
                "name": rec["name"], "full_tokens": doc_total_tokens(rec), "calls": 0, "tokens_delivered": 0,
            })
            d_entry["full_tokens"] = doc_total_tokens(rec)
            d_entry["calls"] += 1
            d_entry["tokens_delivered"] += delivered

        _atomic_write_json(usage_path, data)
    return delivered


def get_usage(doc_ref="", reset=False):
    usage_path = _base_dir() / "usage.json"
    with _doc_lock(str(usage_path)):
        if reset:
            if usage_path.exists():
                usage_path.unlink()
            return {"reset": True, "token_counter": token_counter_name(), "total_calls": 0,
                    "baseline_full_tokens": 0, "tokens_delivered": 0, "tokens_saved": 0, "savings_percent": 0.0,
                    "by_tool": {}, "by_doc": {}}
        data = json.loads(usage_path.read_text(encoding="utf-8")) if usage_path.exists() else {
            "total_calls": 0, "tokens_delivered": 0, "by_tool": {}, "by_doc": {},
        }

    if doc_ref:
        rec = load(doc_ref)
        did = rec["doc_id"]
        entry = data["by_doc"].get(did, {"name": rec["name"], "full_tokens": doc_total_tokens(rec), "calls": 0, "tokens_delivered": 0})
        full_t = entry["full_tokens"]
        deliv_t = entry["tokens_delivered"]
        saved = max(0, full_t - deliv_t) if entry["calls"] else 0
        pct = round(100.0 * (full_t - deliv_t) / full_t, 1) if (full_t > 0 and entry["calls"]) else 0.0
        out = {"doc_id": did, "name": entry["name"], "token_counter": token_counter_name(),
               "calls": entry["calls"], "baseline_full_tokens": full_t, "tokens_delivered": deliv_t,
               "tokens_saved": saved, "savings_percent": pct}
        if pct < 0:
            out["efficiency_tip"] = "Delivered tokens exceeded document size. Use search_document + get_document_section(s) for targeted lookups instead of summarizing all sections."
        return out

    baseline = sum(d["full_tokens"] for d in data["by_doc"].values())
    delivered = data["tokens_delivered"]
    saved = max(0, baseline - delivered) if data["total_calls"] else 0
    pct = round(100.0 * (baseline - delivered) / baseline, 1) if (baseline > 0 and data["total_calls"]) else 0.0
    out = {"token_counter": token_counter_name(), "total_calls": data["total_calls"],
           "baseline_full_tokens": baseline, "tokens_delivered": delivered,
           "tokens_saved": saved, "savings_percent": pct,
           "by_tool": data["by_tool"], "by_doc": data["by_doc"]}
    if pct < 0:
        out["efficiency_tip"] = "Delivered tokens exceeded document size. Use search_document + get_document_section(s) for targeted lookups instead of summarizing all sections."
    return out


def load(ref):
    """ref = doc_id, file name, or a file path (extracted/cached on demand)."""
    if not ref or not str(ref).strip():
        raise ValueError("Document reference must not be empty.")
    try:
        resolved = _resolve_path(ref)
        if resolved.is_file():
            return extract(resolved)[0]
    except (OSError, ValueError):
        pass
    extracted_dir = _extracted_dir()
    f = extracted_dir / f"{ref}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    matches = sorted(extracted_dir.glob("*.json"), key=lambda x: -x.stat().st_mtime) if extracted_dir.exists() else []
    for m in matches:
        rec = json.loads(m.read_text(encoding="utf-8"))
        if rec["name"] == ref:
            return rec
    raise ValueError(f"Unknown document '{ref}'. Call extract_document with the file path first.")


def list_docs():
    extracted_dir = _extracted_dir()
    if not extracted_dir.exists():
        return []
    out = []
    for m in sorted(extracted_dir.glob("*.json")):
        r = json.loads(m.read_text(encoding="utf-8"))
        out.append({"doc_id": r["doc_id"], "name": r["name"], "type": r["type"],
                    "sections": len(r["sections"]), "total_tokens": doc_total_tokens(r)})
    return out


def resolve_folder(raw):
    p = _resolve_path(raw)
    if not p.exists():
        raise FileNotFoundError(f"Directory not found: {p}")
    if not p.is_dir():
        raise NotADirectoryError(f"Expected a directory path, got a file: {p}")
    return p


def resolve_source_path(target):
    """Resolve an image or PDF path from a file path, file:// URI, doc_id, or cached filename."""
    if not target or not str(target).strip():
        raise ValueError("Target path or document reference must not be empty.")
    try:
        p = _resolve_path(target)
        if p.is_dir():
            raise IsADirectoryError(f"Expected a file path, got a directory: {p}")
        if p.is_file():
            return p
    except (OSError, ValueError):
        pass
    rec = load(target)
    p = Path(rec["path"])
    if not p.is_file():
        raise FileNotFoundError(f"Original file no longer exists on disk: {p}")
    return p


def iter_supported_files(folder, recursive=True, extensions=None, max_files=100):
    """Return (selected_paths, total_matching) for supported files under folder."""
    if max_files <= 0:
        raise ValueError("max_files must be positive.")
    if extensions:
        allowed = set()
        for ext in extensions:
            norm = ext.lower().strip()
            if not norm:
                continue
            if not norm.startswith("."):
                norm = f".{norm}"
            if norm not in HANDLERS:
                raise ValueError(f"Unsupported extension '{norm}'. Supported: {', '.join(sorted(HANDLERS))}")
            allowed.add(norm)
        if not allowed:
            allowed = set(HANDLERS)
    else:
        allowed = set(HANDLERS)

    candidates = folder.rglob("*") if recursive else folder.glob("*")
    matched = []
    for p in candidates:
        if not p.is_file() or p.suffix.lower() not in allowed:
            continue
        rel_parts = p.relative_to(folder).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel_parts):
            continue
        matched.append(p)
    matched.sort(key=lambda item: str(item.relative_to(folder)).lower())
    return matched[:max_files], len(matched)


def load_all_docs(refs=None):
    """Load target document records (all cached docs if refs is empty/None)."""
    if refs:
        recs, seen = [], set()
        for ref in refs:
            rec = load(ref)
            if rec["doc_id"] not in seen:
                seen.add(rec["doc_id"])
                recs.append(rec)
        return recs
    extracted_dir = _extracted_dir()
    if not extracted_dir.exists():
        return []
    return [json.loads(m.read_text(encoding="utf-8")) for m in sorted(extracted_dir.glob("*.json"))]
