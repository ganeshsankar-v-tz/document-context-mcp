# Document Context MCP (`document-context-mcp`)

[![CI](https://github.com/ganeshsankar-v-tz/document-context-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/ganeshsankar-v-tz/document-context-mcp/actions/workflows/ci.yml)

An MCP (Model Context Protocol) server that gives AI coding agents **progressive 3-level document reading** across PDF, Word, Excel, PowerPoint, images, CSV, JSON, Markdown, and plain text files.

Instead of dumping an entire document into the LLM context window, the server extracts a file once, caches it by SHA-256 hash, and lets the agent retrieve only the outline, search hits, summaries, or exact sections/pages it needs.

---

## Supported Formats

| Category | Extensions | Notes |
|---|---|---|
| PDF | `.pdf` | TOC-aware + font/numbering sectioning, Markdown table extraction, OCR fallback for scanned pages |
| Word | `.docx` | Headings (`Title`, `Heading 1..9`), paragraphs, Markdown tables with merged-cell deduplication |
| Spreadsheets | `.xlsx`, `.xlsm`, `.csv` | Sheet/CSV Markdown tables (capped at `1000` rows per sheet/CSV with truncation notes) |
| Presentations | `.pptx` | Slide titles, text shapes, tables, speaker notes (1 slide = 1 page) |
| Images | `.png`, `.jpg`, `.jpeg`, `.bmp`, `.tiff`, `.tif`, `.webp` | OCR via Tesseract when installed; otherwise guides the AI agent to inspect the image with vision |
| Text / Data | `.md`, `.txt`, `.json` | Code-fence-aware Markdown headings, pretty-printed JSON (UTF-8 / UTF-8 BOM) |

---

## Quick Start

```bash
git clone https://github.com/ganeshsankar-v-tz/document-context-mcp.git
cd document-context-mcp
pip install -r requirements.txt
```

Or install as a package (exposes the `document-context-mcp` command):

```bash
pip install -e .
```

Run tests:

```bash
python -m unittest tests/test_unit.py -v
python tests/smoke_test.py
```

### Optional OCR Setup (Tesseract)

OCR for images and scanned PDFs uses `pytesseract` with the system `tesseract` binary:
- **macOS**: `brew install tesseract`
- **Ubuntu / Debian**: `sudo apt install tesseract-ocr`
- **Windows**: `winget install UB-Mannheim.TesseractOCR` (or set `TESSERACT_CMD` to `tesseract.exe`)

Without Tesseract, digital files still extract normally and image/scanned-page results include a note advising the agent to use vision on the original file.

---

## Connect to AI Agents

Works with **Antigravity (`agy` / IDE)**, **Claude Desktop**, **Claude Code**, **Cursor**, **VS Code / GitHub Copilot**, **Windsurf**, **Cline / Roo Code**, **OpenAI Codex CLI**, **Gemini CLI**, **OpenCode**, **Zed**, and any Streamable HTTP MCP client.

See the full **[Multi-Agent Integration Guide](docs/INTEGRATION.md)** for ready-to-copy configurations for each client.

### Minimal `stdio` Config (Claude Desktop / Cursor / Antigravity / Windsurf)

After `pip install document-context-mcp`:

```json
{
  "mcpServers": {
    "document-context": {
      "command": "document-context-mcp"
    }
  }
}
```

From a clone, point at the launcher script (or use `python -m document_context_mcp`):

```json
{
  "mcpServers": {
    "document-context": {
      "command": "python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

> **Windows tip:** Point `"command"` to your full `python.exe` path (from `python -c "import sys; print(sys.executable)"`) rather than the `WindowsApps\python.exe` store shim.

### Streamable HTTP / Remote Mode

```bash
document-context-mcp --transport streamable-http --host 127.0.0.1 --port 8000
# From a clone, without installing: python server.py --transport streamable-http ...
# Endpoint: http://127.0.0.1:8000/mcp
```

> **⚠️ HTTP mode has no authentication and no path sandbox.** Any client that can reach the endpoint can read
> any file the server process can read. Keep the bind address on `127.0.0.1` (the default), or put it behind
> an authenticating reverse proxy. The Docker image binds `0.0.0.0` because a container has to — publish the
> port only to trusted networks.

CLI options: `--transport {stdio,streamable-http,sse}`, `--host`, `--port`, `--path`, `--stateless` (also configurable via `MCP_TRANSPORT`, `MCP_HOST`, `MCP_PORT`, `MCP_PATH`).

---

## Tools

| Tool | Level | Purpose | Key Parameters |
|---|---|---|---|
| `extract_document` | 1 | Extract + cache by SHA-256 hash; return section outline, pages, token counts, keywords, notes | `path` (path, `file://` URI, `~/...`, or extensionless file), `force=False`, `embed=False` |
| `extract_inline` | 1 | Decode & extract directly attached/pasted base64 bytes or inline text | `data`, `encoding="base64"`, `filename=""`, `mime_type=""`, `force=False`, `embed=False` |
| `extract_folder` | 1 | Batch-extract supported files in a directory for multi-doc workflows | `folder`, `recursive=True`, `extensions=[]`, `force=False`, `embed=False`, `max_files=100` |
| `get_document_summary` | 2 | Extractive or cached AI-written section summaries (paginated) | `doc`, `section_id=""`, `ai=False`, `limit=25`, `offset=0`, `max_chars=4000` |
| `search_document` | 2 | Hybrid BM25 + embedding search (`hybrid`, `semantic`, `keyword`) | `doc`, `query`, `top_k=5`, `mode="hybrid"` |
| `search_all_documents` | 2 | Global BM25 + embedding search across all (or selected) cached docs | `query`, `docs=[]`, `top_k=10`, `mode="hybrid"` |
| `get_document_section` | 3 | Full text of one section (by ID or title), paginated | `doc`, `section_id`, `max_chars=6000`, `offset=0` |
| `get_document_sections` | 3 | Batch-fetch multiple sections in one call within a shared budget | `doc`, `section_ids`, `max_chars=6000` |
| `get_document_page` | 3 | Text of one page / slide / sheet (1-based), paginated | `doc`, `page`, `max_chars=6000`, `offset=0` |
| `inspect_image` | 3 | Inspect screenshot/image/PDF page: dimensions, dominant colors, OCR text + bounds, optional AI vision, and MCP `ImageContent` | `target`, `page=1`, `prompt=""`, `crop=""`, `max_dim=1280`, `include_image=True`, `ai_vision=False` |
| `compare_documents` | — | Added, removed, and changed sections with line diffs | `doc_a`, `doc_b` |
| `list_documents` | — | List cached documents (`count` and `documents`) | — |
| `get_token_usage` | — | Report delivered tokens vs full-document baseline & savings (`%`) | `doc=""`, `reset=False` |

---

## MCP Resources & Prompts

- **Resources**:
  - `doc://documents` — JSON index of cached documents
  - `doc://usage` — Live token-usage & savings metrics
  - `doc://{doc_id}/outline` — Level 1 metadata and section outline
  - `doc://{doc_id}/section/{section_id}` — Markdown section text
  - `doc://{doc_id}/page/{page}` — 1-based page/slide/sheet text
- **Prompts**:
  - `analyze_document(path, focus="")` — Guided 3-level progressive extraction workflow
  - `inspect_screenshot(path, focus="")` — Screenshot/UI inspection workflow using `inspect_image`
  - `compare_versions(doc_a, doc_b)` — Section-by-section version diffing workflow
  - `search_knowledge_base(question, folder="")` — Multi-document extraction + cited search workflow

---

## Configuration & AI Providers

- **Cache directory**: Defaults to `storage/` (`extracted/`, `embeddings/`, `summaries/`, `usage.json`) in a repo checkout, or `~/.cache/document-context-mcp/` when installed as a package. Override with `DOC_EXTRACTOR_HOME`.
- **Automatic invalidation**: Document IDs include an 8-character SHA-256 prefix (`<slug>-<hash8>`), so modifying a file creates a fresh cache entry automatically.
- **Embeddings (semantic & hybrid search)**:
  - Works offline out of the box using deterministic subword + bigram feature vectors (`local-ngram`).
  - Automatically upgrades to neural embeddings when `OPENAI_API_KEY`, `GEMINI_API_KEY`, or `OLLAMA_HOST` is set (or explicitly via `DOC_EMBEDDING_PROVIDER` and `DOC_EMBEDDING_MODEL`).
- **AI-written summaries (`ai=True`)**:
  - Uses `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, or `OLLAMA_HOST` (override with `DOC_LLM_PROVIDER` and `DOC_LLM_MODEL`), caches results per section/model, and falls back cleanly to extractive summaries if unconfigured.
- **Token-usage measurement**:
  - Uses `tiktoken` (`cl100k_base`) if installed (`pip install -e ".[tokens]"`), otherwise falls back to a deterministic local BPE estimator.
- **Tesseract path override**: Set `TESSERACT_CMD` if `tesseract` is outside `PATH`.

---

## Docker (Includes Tesseract OCR & `tiktoken`)

```bash
docker build -t document-context-mcp .
# Streamable HTTP on http://127.0.0.1:8000/mcp
docker run -p 8000:8000 -v /path/to/docs:/docs:ro -v doc_cache:/data document-context-mcp
```

---

## License

This project is [MIT](LICENSE) licensed.

> **⚠️ PDF support depends on AGPL-3.0 software.** [PyMuPDF](https://pymupdf.readthedocs.io) is dual-licensed
> (AGPL-3.0 **or** a commercial Artifex license). It is a separate PyPI package, not bundled here, and this
> project's own code stays MIT — but AGPL §13 extends source disclosure to software offered to users *over a
> network*. Since this server is explicitly documented for network deployment (Docker, `--transport
> streamable-http`), **hosting it for other users, or redistributing an image that bundles PyMuPDF, puts that
> combination under the AGPL** unless you hold a commercial PyMuPDF license. Running it locally over `stdio`
> for yourself carries no such obligation. If you need a fully permissive stack, install without `pymupdf` —
> every other format (DOCX, XLSX, PPTX, CSV, JSON, Markdown, text, images) works without it; only PDF
> extraction requires it. See [NOTICE](NOTICE) for the full dependency license inventory.
