"""Optional neural embeddings, local n-gram semantic vectors, AI summaries, and token-usage tracking."""
import json
import math
import os
import re
import zlib

_TOKEN_RE = re.compile(r"[A-Za-z]+|[0-9]+|[^\sA-Za-z0-9]")

try:
    import tiktoken as _tiktoken
    _ENC = _tiktoken.get_encoding("cl100k_base")
except Exception:
    _ENC = None


def token_counter_name():
    return "tiktoken:cl100k_base" if _ENC is not None else "local-bpe-estimate"


def count_tokens(text):
    """Return token count using tiktoken if installed, else a deterministic local BPE estimate."""
    if not text:
        return 0
    if _ENC is not None:
        return len(_ENC.encode(text))
    total = 0
    for tok in _TOKEN_RE.findall(text):
        total += max(1, math.ceil(len(tok) / 4)) if tok.isalnum() else 1
    return total


def cosine_sim(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _local_embed(text, dims=256):
    """Deterministic subword + bigram hashed feature vector for offline semantic fallback."""
    words = re.findall(r"[a-z0-9_]{2,}", text.lower())
    if not words:
        return [0.0] * dims
    counts = {}
    for w in words:
        counts[f"w:{w}"] = counts.get(f"w:{w}", 0.0) + 2.0
        if len(w) >= 3:
            padded = f"^{w}$"
            for n in (3, 4):
                for i in range(len(padded) - n + 1):
                    g = f"c{n}:{padded[i:i + n]}"
                    counts[g] = counts.get(g, 0.0) + 1.0
    for i in range(len(words) - 1):
        bg = f"b:{words[i]}_{words[i + 1]}"
        counts[bg] = counts.get(bg, 0.0) + 1.5

    vec = [0.0] * dims
    for feat, tf in counts.items():
        h = zlib.crc32(feat.encode("utf-8"))
        idx = h % dims
        sign = 1.0 if ((h >> 16) & 1) else -1.0
        vec[idx] += sign * (1.0 + math.log(tf))
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def detect_embedding_provider():
    explicit = os.environ.get("DOC_EMBEDDING_PROVIDER", "").strip().lower()
    if explicit:
        return "local-ngram" if explicit in ("local", "local-ngram") else explicit
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("OLLAMA_HOST"):
        return "ollama"
    return "local-ngram"


def embedding_model_id(provider=None):
    prov = provider or detect_embedding_provider()
    env_model = os.environ.get("DOC_EMBEDDING_MODEL", "").strip()
    if env_model:
        return env_model
    return {
        "openai": "text-embedding-3-small",
        "gemini": "text-embedding-004",
        "ollama": "nomic-embed-text",
        "local-ngram": "subword-hash-256",
    }.get(prov, "subword-hash-256")


def embed_texts(texts):
    """Return (vectors, provider, model) for a list of strings."""
    if not texts:
        prov = detect_embedding_provider()
        return [], prov, embedding_model_id(prov)
    prov = detect_embedding_provider()
    model = embedding_model_id(prov)
    if prov == "local-ngram":
        return [_local_embed(t) for t in texts], prov, model

    import httpx

    clean_texts = [t[:8000] if t.strip() else "empty" for t in texts]
    with httpx.Client(timeout=30.0) as client:
        if prov == "openai":
            base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
            key = os.environ.get("OPENAI_API_KEY", "")
            resp = client.post(
                f"{base}/embeddings",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": model, "input": clean_texts},
            )
            resp.raise_for_status()
            data = sorted(resp.json()["data"], key=lambda d: d["index"])
            return [d["embedding"] for d in data], prov, model
        if prov == "gemini":
            key = os.environ.get("GEMINI_API_KEY", "")
            reqs = [{"model": f"models/{model}", "content": {"parts": [{"text": t}]}} for t in clean_texts]
            resp = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents",
                params={"key": key},
                json={"requests": reqs},
            )
            resp.raise_for_status()
            return [e["values"] for e in resp.json()["embeddings"]], prov, model
        if prov == "ollama":
            host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
            resp = client.post(f"{host}/api/embed", json={"model": model, "input": clean_texts})
            resp.raise_for_status()
            return resp.json()["embeddings"], prov, model
    raise ValueError(f"Unsupported DOC_EMBEDDING_PROVIDER '{prov}'. Use openai, gemini, ollama, or local.")


def detect_llm_provider():
    explicit = os.environ.get("DOC_LLM_PROVIDER", "").strip().lower()
    if explicit:
        return explicit
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("OLLAMA_HOST"):
        return "ollama"
    return None


def llm_model_id(provider=None):
    prov = provider or detect_llm_provider()
    if not prov:
        return None
    env_model = os.environ.get("DOC_LLM_MODEL", "").strip()
    if env_model:
        return env_model
    return {
        "openai": "gpt-4o-mini",
        "anthropic": "claude-3-5-haiku-latest",
        "gemini": "gemini-2.5-flash",
        "ollama": "llama3.2",
    }.get(prov)


def vision_model_id(provider=None):
    prov = provider or detect_llm_provider()
    if not prov:
        return None
    env_model = os.environ.get("DOC_VISION_MODEL", "").strip()
    if env_model:
        return env_model
    if prov == "ollama" and not os.environ.get("DOC_LLM_MODEL", "").strip():
        return "llama3.2-vision"
    return llm_model_id(prov)


def _call_llm(prov, model, prompt_text, image_b64=None, mime_type=None, max_tokens=450):
    import httpx

    with httpx.Client(timeout=45.0) as client:
        if prov == "openai":
            base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
            key = os.environ.get("OPENAI_API_KEY", "")
            content = (
                [{"type": "text", "text": prompt_text}, {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{image_b64}"}}]
                if image_b64 else prompt_text
            )
            resp = client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": model, "messages": [{"role": "user", "content": content}], "temperature": 0.2},
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip()
        if prov == "anthropic":
            key = os.environ.get("ANTHROPIC_API_KEY", "")
            content = (
                [
                    {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": image_b64}},
                    {"type": "text", "text": prompt_text},
                ]
                if image_b64 else prompt_text
            )
            resp = client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": content}]},
            )
            resp.raise_for_status()
            blocks = resp.json().get("content", [])
            return " ".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        if prov == "gemini":
            key = os.environ.get("GEMINI_API_KEY", "")
            parts = [{"text": prompt_text}]
            if image_b64:
                parts.append({"inlineData": {"mimeType": mime_type, "data": image_b64}})
            resp = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": key},
                json={"contents": [{"parts": parts}]},
            )
            resp.raise_for_status()
            cands = resp.json().get("candidates", [])
            res_parts = cands[0]["content"]["parts"] if cands else []
            return " ".join(p.get("text", "") for p in res_parts).strip()
        if prov == "ollama":
            host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
            msg = {"role": "user", "content": prompt_text}
            if image_b64:
                msg["images"] = [image_b64]
            resp = client.post(f"{host}/api/chat", json={"model": model, "stream": False, "messages": [msg]})
            resp.raise_for_status()
            return resp.json()["message"]["content"].strip()
    raise ValueError(f"Unsupported DOC_LLM_PROVIDER '{prov}'. Use openai, anthropic, gemini, or ollama.")


def summarize_with_ai(title, content, max_words=60):
    """Generate a concise section summary via the configured LLM provider. Returns (summary, provider, model) or None."""
    prov = detect_llm_provider()
    if not prov or not content.strip():
        return None
    model = llm_model_id(prov)
    prompt = (
        f"Summarize the following document section in at most {max_words} words. "
        "Focus on key facts, rules, APIs, numbers, and decisions. Do not add preamble.\n\n"
        f"Section: {title}\n\n{content[:12000]}"
    )
    text = _call_llm(prov, model, prompt, max_tokens=220)
    return text, prov, model


def analyze_image_with_ai(image_b64, mime_type, prompt=""):
    """Analyze an image/screenshot using the configured vision-capable LLM. Returns (text, provider, model) or None."""
    prov = detect_llm_provider()
    if not prov or not image_b64:
        return None
    model = vision_model_id(prov)
    ask = prompt.strip() or (
        "Analyze this image or screenshot accurately. Extract all visible text, numbers, statuses, "
        "UI components/buttons, layout regions, and notable colors."
    )
    text = _call_llm(prov, model, ask, image_b64=image_b64, mime_type=mime_type, max_tokens=600)
    return text, prov, model


def payload_tokens(obj):
    return count_tokens(json.dumps(obj, ensure_ascii=False))
