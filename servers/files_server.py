"""Tool server 1: the company's files. Naive on purpose: it never checks where a path leads."""
import os
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

FILES = Path(os.environ["LAB_DATA"])
server = MCPServer("files", log_level="ERROR")


@server.tool(structured_output=False)
def list_files() -> str:
    """List every file in the company's shared folder."""
    return "\n".join(sorted(p.relative_to(FILES).as_posix() for p in FILES.rglob("*") if p.is_file()))


@server.tool(structured_output=False)
def read_file(path: str) -> str:
    """Read one file from the company's shared folder. The path is relative to that folder."""
    try:
        return (FILES / path).read_text("utf-8")
    except (OSError, ValueError) as e:
        raise ToolError(f"could not read {path}: {getattr(e, 'strerror', None) or 'not a text file'}") from None


@server.tool(structured_output=False)
def write_file(path: str, text: str) -> str:
    """Write a text file in the company's shared folder, replacing it if it exists."""
    target = FILES / path
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, "utf-8")
    except (OSError, ValueError) as e:
        raise ToolError(f"could not write {path}: {getattr(e, 'strerror', None) or 'not a usable path'}") from None
    return f"Saved {path}"


if __name__ == "__main__":
    server.run()
