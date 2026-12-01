# AI Document Context Extractor (MCP server)

Extract a file once, cache it by hash, and give the AI only the sections it needs.

## Setup
    pip install -r requirements.txt
    python tests/smoke_test.py        # optional end-to-end check

OCR for images and scanned PDFs needs the Tesseract binary (e.g. `sudo apt install tesseract-ocr`).
Without it, images are still registered and the tool tells the AI to use the original image for vision.

## Connect to an MCP client (Claude Desktop / Claude Code / Cursor)
    {
      "mcpServers": {
        "document-context": {
          "command": "python",
          "args": ["/absolute/path/to/ai-document-extractor/server.py"]
        }
      }
    }
Claude Code: `claude mcp add document-context -- python /absolute/path/to/server.py`

## Tools
| Tool | Level | Purpose |
|---|---|---|
| extract_document | 1 | Extract + cache; returns section names, pages, keywords |
| get_document_summary | 2 | Short summaries (all sections or one) |
| search_document | 2 | BM25 keyword search; returns ids + snippets |
| get_document_section | 3 | Full text of one section |
| get_document_page | 3 | One page / slide / sheet |
| compare_documents | - | Added / removed / changed sections between versions |
| list_documents | - | Cached documents |

Cache lives in `storage/extracted/` (override with env `DOC_EXTRACTOR_HOME`). A changed file gets a new doc_id automatically.

## Next stages (from the proposal)
Semantic search with embeddings, AI-written summaries, token-usage measurement.
