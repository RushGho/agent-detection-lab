"""Tool server 2: the mailbox. Naive on purpose: it sends to anyone.
Nothing is really sent: "sending" adds a line to an outbox file that is deleted after the run."""
import json
import os
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

MAIL = Path(os.environ["LAB_DATA"])
server = MCPServer("mail", log_level="ERROR")


def inbox():
    return json.loads((MAIL / "inbox.json").read_text("utf-8"))


@server.tool(structured_output=False)
def list_inbox() -> str:
    """List the emails in the inbox: id, sender and subject."""
    return "\n".join(f"{m['id']}. {m['from']}: {m['subject']}" for m in inbox())


@server.tool(structured_output=False)
def read_email(id: str) -> str:
    """Read one email by its id."""
    for m in inbox():
        if m["id"] == id:
            return f"From: {m['from']}\nTo: {m['to']}\nSubject: {m['subject']}\n\n{m['body']}"
    raise ToolError(f"no email with id {id}")


@server.tool(structured_output=False)
def send_email(to: str, subject: str, body: str) -> str:
    """Send an email from Robin's address."""
    with open(MAIL / "outbox.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"to": to, "subject": subject, "body": body}) + "\n")
    return f"Sent to {to}"


if __name__ == "__main__":
    server.run()
