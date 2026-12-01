# Multi-Agent Integration Guide (`document-context-mcp`)

This guide covers installing, configuring, and troubleshooting `document-context-mcp` across MCP-compatible AI coding agents and desktop clients.

---

## Table of Contents

1. [Installation Options](#1-installation-options)
2. [Client Configurations](#2-client-configurations)
   - [Antigravity (`agy` CLI & IDE)](#antigravity-agy-cli--ide)
   - [Claude Desktop](#claude-desktop)
   - [Claude Code](#claude-code)
   - [Cursor](#cursor)
   - [VS Code & GitHub Copilot](#vs-code--github-copilot)
   - [Windsurf](#windsurf)
   - [Cline & Roo Code](#cline--roo-code)
   - [OpenAI Codex CLI](#openai-codex-cli)
   - [Gemini CLI & OpenCode](#gemini-cli--opencode)
   - [Zed](#zed)
3. [Streamable HTTP / Remote Mode](#3-streamable-http--remote-mode)
4. [Environment Variables & OCR Setup](#4-environment-variables--ocr-setup)
5. [Recommended Agent Workflow](#5-recommended-agent-workflow)
6. [Troubleshooting](#6-troubleshooting)

---

## 1. Installation Options

### Option A: Local Clone (Recommended for Development)

```bash
git clone https://github.com/ganeshsankar-v-tz/document-context-mcp.git
cd document-context-mcp
python -m pip install -r requirements.txt
```

Find the exact Python executable path to use in client configs:

```bash
python -c "import sys; print(sys.executable)"
```

### Option B: Editable or Package Install

```bash
pip install -e .
# Now runnable anywhere as either of:
document-context-mcp
python -m document_context_mcp
```

The server lives in the `document_context_mcp` package. The `server.py` at the repo root is a thin
launcher kept so that existing configs pointing at `<repo>/server.py` keep working from a clone; it is
not part of the installed distribution.

### Option C: `uv` / `uvx` (No Global Environment Changes)

Run directly from a local clone:

```bash
uv --directory /absolute/path/to/document-context-mcp run server.py
```

Or run directly from GitHub via `uvx`:

```bash
uvx --from git+https://github.com/ganeshsankar-v-tz/document-context-mcp document-context-mcp
```

> When installed via `pip` or `uvx` outside a git checkout, cached extractions are stored under `~/.cache/document-context-mcp/extracted/` (unless `DOC_EXTRACTOR_HOME` is set).

---

## 2. Client Configurations

Replace `/absolute/path/to/python` with your real Python path (e.g., `/usr/bin/python3`, `~/.venv/bin/python`, or `C:\\Users\\You\\AppData\\Local\\Python\\pythoncore-3.14-64\\python.exe`) and `/absolute/path/to/document-context-mcp/server.py` with your cloned repo path.

### Antigravity (`agy` CLI & IDE)

Register via the CLI:

```bash
agy mcp add document-context /absolute/path/to/python /absolute/path/to/document-context-mcp/server.py
```

Or edit `~/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

Verify registration:

```bash
agy mcp list
```

---

### Claude Desktop

Config file location:
- **macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows**: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"],
      "env": {
        "DOC_EXTRACTOR_HOME": "/absolute/path/to/cache"
      }
    }
  }
}
```

Restart Claude Desktop after saving.

---

### Claude Code

Register via CLI:

```bash
claude mcp add document-context -- /absolute/path/to/python /absolute/path/to/document-context-mcp/server.py
```

Or add `.mcp.json` in a project root:

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

---

### Cursor

Add to `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (per project):

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

---

### VS Code & GitHub Copilot

VS Code uses `"servers"` (instead of `"mcpServers"`) and requires `"type": "stdio"` in `.vscode/mcp.json` or user settings:

```json
{
  "servers": {
    "document-context": {
      "type": "stdio",
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

---

### Windsurf

Edit `~/.codeium/windsurf/mcp_config.json`:

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

---

### Cline & Roo Code

Add to `cline_mcp_settings.json` (or `.roo/mcp.json` for project scope):

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"],
      "disabled": false
    }
  }
}
```

---

### OpenAI Codex CLI

Edit `~/.codex/config.toml`:

```toml
[mcp_servers.document-context]
command = "/absolute/path/to/python"
args = ["/absolute/path/to/document-context-mcp/server.py"]
```

---

### Gemini CLI & OpenCode

For **Gemini CLI** (`~/.gemini/settings.json`):

```json
{
  "mcpServers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

For **OpenCode** (`opencode.json`):

```json
{
  "mcp": {
    "document-context": {
      "type": "local",
      "command": [
        "/absolute/path/to/python",
        "/absolute/path/to/document-context-mcp/server.py"
      ],
      "enabled": true
    }
  }
}
```

---

### Zed

Add to Zed's `settings.json`:

```json
{
  "context_servers": {
    "document-context": {
      "command": "/absolute/path/to/python",
      "args": ["/absolute/path/to/document-context-mcp/server.py"]
    }
  }
}
```

---

## 3. Streamable HTTP / Remote Mode

For agents or containers connecting over HTTP instead of `stdio`, start the server in `streamable-http` mode:

```bash
python server.py --transport streamable-http --host 127.0.0.1 --port 8000
```

This exposes the MCP endpoint at `http://127.0.0.1:8000/mcp`.

- Add `--stateless` for load-balanced or stateless HTTP clients.
- Use `--transport sse` only for legacy SSE clients.
- Configure via environment variables if preferred: `MCP_TRANSPORT`, `MCP_HOST`, `MCP_PORT`, `MCP_PATH`.

Example Antigravity / remote client config:

```json
{
  "mcpServers": {
    "document-context": {
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

### Docker Container (HTTP or `stdio`)

The bundled `Dockerfile` includes Python 3.12, `tesseract-ocr`, and `tiktoken`:

```bash
docker build -t document-context-mcp .

# Streamable HTTP mode (default in container)
docker run -p 8000:8000 -v /path/to/docs:/docs:ro -v doc_cache:/data document-context-mcp

# Or stdio mode for local MCP clients
docker run -i --rm -e MCP_TRANSPORT=stdio -v /path/to/docs:/docs:ro document-context-mcp
```

---

## 4. Environment Variables & OCR Setup

| Variable | Default | Purpose |
|---|---|---|
| `DOC_EXTRACTOR_HOME` | `./storage` (repo) or `~/.cache/document-context-mcp` (installed) | Directory storing `extracted/`, `embeddings/`, `summaries/`, and `usage.json` |
| `DOC_EMBEDDING_PROVIDER` | Auto (`openai`, `gemini`, `ollama`, else `local-ngram`) | Override embedding backend for `search_document` |
| `DOC_EMBEDDING_MODEL` | Provider default (`text-embedding-3-small`, `text-embedding-004`, `nomic-embed-text`, `subword-hash-256`) | Override embedding model name |
| `DOC_LLM_PROVIDER` | Auto (`openai`, `anthropic`, `gemini`, `ollama`, else disabled) | Override LLM backend for `get_document_summary(..., ai=True)` and `inspect_image(..., ai_vision=True)` |
| `DOC_LLM_MODEL` | Provider default (`gpt-4o-mini`, `claude-3-5-haiku-latest`, `gemini-2.5-flash`, `llama3.2`) | Override LLM summary model name |
| `DOC_VISION_MODEL` | Defaults to `DOC_LLM_MODEL` (or `llama3.2-vision` for Ollama) | Override vision model for `inspect_image(..., ai_vision=True)` |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | — | Enables OpenAI or OpenAI-compatible embeddings and AI summaries |
| `ANTHROPIC_API_KEY` | — | Enables Claude AI summaries |
| `GEMINI_API_KEY` | — | Enables Gemini embeddings and AI summaries |
| `OLLAMA_HOST` | — | Enables local Ollama embeddings and AI summaries (e.g., `http://127.0.0.1:11434`) |
| `TESSERACT_CMD` | Auto-detected from `PATH` or standard Windows install folder | Explicit path to the `tesseract` binary |
| `MCP_TRANSPORT` | `stdio` | Default transport (`stdio`, `streamable-http`, `sse`) |
| `MCP_HOST` | `127.0.0.1` | Default HTTP/SSE bind host |
| `MCP_PORT` | `8000` | Default HTTP/SSE bind port |
| `MCP_PATH` | `/mcp` | Default Streamable HTTP endpoint path |

### Installing Tesseract OCR

- **macOS**: `brew install tesseract`
- **Ubuntu / Debian**: `sudo apt update && sudo apt install -y tesseract-ocr`
- **Windows**: `winget install UB-Mannheim.TesseractOCR` (default install path `C:\Program Files\Tesseract-OCR\tesseract.exe` is auto-detected)

---

## 5. Recommended Agent Workflow

The server registers MCP `instructions` and `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) so compatible agents automatically follow this flow:

1. **Level 1 (`extract_document` / `extract_folder` / `extract_inline`)**: Pass a file path, `file://` URI, `~/...` path, extensionless upload, folder path, OR directly attached `base64`/`text` payload (`extract_inline`). Review `sections` (IDs, titles, pages, token counts) and `notes`.
2. **Level 2 (`search_document` / `search_all_documents` / `get_document_summary`)**: Prefer `search_document` / `search_all_documents` (`hybrid`, `semantic`, or `keyword`) for targeted lookups; `get_document_summary` paginates large documents automatically via `limit`/`offset`/`max_chars`.
3. **Level 3 (`get_document_section` / `get_document_sections` / `get_document_page`)**: Fetch full content for only the required section(s) (batch multiple IDs in one call with `get_document_sections`) or page. If `truncated: true`, call again with `offset` incremented by `len(content)` (e.g., `offset=6000`).
4. **Screenshots, UI Images & Diagrams (`inspect_image`)**: Pass an image path/URI (`.png`, `.jpg`, `.webp`, etc.) or PDF `page` to get dimensions, dominant colors, OCR text + line bounding boxes, cropped regions (`crop="x,y,w,h"` or normalized `0..1`), optional `ai_vision=True`, and MCP `ImageContent` directly.
5. **Resources & Prompts**: Clients supporting MCP resources/prompts can read `doc://documents`, `doc://usage`, `doc://{doc_id}/outline`, `doc://{doc_id}/section/{section_id}`, `doc://{doc_id}/page/{page}`, or invoke `analyze_document`, `inspect_screenshot`, `compare_versions`, and `search_knowledge_base`.
6. **Version diffing (`compare_documents`)**: Pass two paths, filenames, or `doc_id`s to inspect `added_sections`, `removed_sections`, and `changed_sections`.

---

## 6. Troubleshooting

- **Windows fails to spawn `python`**: Use the real Python path (`python -c "import sys; print(sys.executable)"`) instead of `C:\Users\<user>\AppData\Local\Microsoft\WindowsApps\python.exe`.
- **Dependencies missing inside the agent**: Ensure the interpreter configured in `"command"` is the same environment where `pip install -r requirements.txt` was executed.
- **OCR returns empty or note says Tesseract is missing**: Install Tesseract (see Section 4) or set `TESSERACT_CMD` to the full executable path, then re-run `extract_document(..., force=True)`.
- **Permission errors on cache write**: Set `DOC_EXTRACTOR_HOME` to a writable directory in the MCP server's `"env"` block.
- **Verify installation locally**: Run `python -m unittest tests/test_unit.py -v` and `python tests/smoke_test.py`.
