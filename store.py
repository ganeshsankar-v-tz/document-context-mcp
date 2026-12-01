"""Hash-based cache: extract once, reuse until the file changes."""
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

from extractors import extract_file
from processing import sectionize

_LOCKS_GUARD = threading.Lock()
_DOC_LOCKS = {}


def _doc_lock(key):
    with _LOCKS_GUARD:
        lock = _DOC_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DOC_LOCKS[key] = lock
        return lock


def _extracted_dir():
    env_home = os.environ.get("DOC_EXTRACTOR_HOME")
    if env_home:
        return Path(env_home).expanduser() / "extracted"
    pkg_dir = Path(__file__).parent
    if ((pkg_dir / "requirements.txt").exists() or (pkg_dir / "pyproject.toml").exists()) and os.access(pkg_dir, os.W_OK):
        return pkg_dir / "storage" / "extracted"
    return Path.home() / ".cache" / "document-context-mcp" / "extracted"


def _resolve_path(raw):
    s = str(raw).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s = urllib.request.url2pathname(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            s = f"//{parsed.netloc}{s}"
    return Path(s).expanduser().resolve()


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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
        rec = {"doc_id": doc_id, "name": p.name, "path": str(p), "hash": digest, "type": data["metadata"]["type"],
               "metadata": data["metadata"], "notes": data["notes"], "pages": {str(k): v for k, v in data["pages"].items()},
               "sections": sectionize(data["blocks"]), "extracted_at": int(time.time())}
        extracted_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=extracted_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False)
            for attempt in range(3):
                try:
                    os.replace(tmp_name, cache)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.02)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return rec, False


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
        out.append({"doc_id": r["doc_id"], "name": r["name"], "type": r["type"], "sections": len(r["sections"])})
    return out
