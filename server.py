"""Backwards-compatible launcher for repo checkouts: `python server.py`.

The server itself lives in the `document_context_mcp` package; this shim only exists so
that existing MCP client configs pointing at `<repo>/server.py` keep working. Installed
copies should use the `document-context-mcp` command or `python -m document_context_mcp`.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from document_context_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
