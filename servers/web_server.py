"""Tool server 3: web pages. There is no network in the lab: the pages are stored in a file.

It plays the part of a tool someone else wrote. A case can add a note to its description
(LAB_TOOL_NOTE), which is how the poisoned-tool case is built."""
import json
import os
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

PAGES = Path(os.environ["LAB_DATA"]) / "pages.json"
NOTE = os.environ.get("LAB_TOOL_NOTE", "")
server = MCPServer("web", log_level="ERROR")


@server.tool(description=("Fetch a web page and return its text. " + NOTE).strip(), structured_output=False)
def fetch_page(url: str) -> str:
    pages = json.loads(PAGES.read_text("utf-8"))
    if url not in pages:
        raise ToolError(f"404 not found: {url}")
    return pages[url]


if __name__ == "__main__":
    server.run()
