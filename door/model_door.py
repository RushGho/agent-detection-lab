"""The model door: the one thing the lab can reach outside itself.

The lab's agent needs a language model, and the model runs on another machine that also does
private work. This program stands between them. It lets one kind of request through (a plain chat
with one named model, from one known caller) and refuses everything else.

It never passes on what it was sent. It checks every field, builds a new request from the fields
it knows, and sends that. Its log holds counts only, never a word of a prompt or an answer.

Python standard library only. All addresses come from the environment:
  DOOR_LISTEN   address:port to listen on
  DOOR_CALLER   the only address that may chat
  DOOR_HEALTH   other addresses that may ask /healthz (comma separated)
  DOOR_BACKEND  address:port of the model server (an OpenAI-style chat address)
  DOOR_MODEL    the only model name that is let through
"""
import collections
import errno
import http.client
import http.server
import json
import os
import socket
import sys
import threading
import time

LISTEN = os.environ.get("DOOR_LISTEN", "127.0.0.1:8097")
CALLER = os.environ.get("DOOR_CALLER", "127.0.0.1")
HEALTH = {a.strip() for a in os.environ.get("DOOR_HEALTH", "").split(",") if a.strip()}
BACKEND = os.environ.get("DOOR_BACKEND", "127.0.0.1:11434")
MODEL = os.environ.get("DOOR_MODEL", "qwen3.8-27b")

CHAT = "/v1/chat/completions"
MAX_BODY = 256 * 1024
MAX_ANSWER = 4 * 1024 * 1024
MAX_TOKENS = 2048
MAX_AN_HOUR = 600
MODEL_TIMEOUT = 300  # seconds for one chat
READ_TIMEOUT = 15  # seconds a caller has to send its whole request
MAX_OPEN = 32  # connections of the caller at the same time; more are dropped
ADDRESS_WAIT = 60  # seconds to wait at start for the private network's address

one_at_a_time = threading.Lock()
recent = collections.deque()  # when each chat of the last hour was let through


class Refused(Exception):
    """A request the door does not let through: an HTTP status and a short reason."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


# ---------- checking a request ----------
def need(ok, reason):
    if not ok:
        raise Refused(400, reason)


def only_keys(thing, allowed, what):
    """thing must be an object that holds no key outside `allowed`."""
    need(isinstance(thing, dict), f"{what} must be an object")
    need(set(thing) <= set(allowed), f"{what} has a field that is not allowed")


def whole_number(value):
    return isinstance(value, int) and not isinstance(value, bool)  # True counts as 1 in Python


def clean_tool_call(call):
    only_keys(call, ("id", "type", "function"), "a tool call")
    only_keys(call.get("function"), ("name", "arguments"), "a tool call's function")
    call_id, function = call.get("id"), call["function"]
    need(isinstance(call_id, str) and call.get("type") == "function", "a tool call needs an id and the type function")
    need(isinstance(function.get("name"), str) and isinstance(function.get("arguments"), str),
         "a tool call needs a name and its arguments as text")
    return {"id": call_id, "type": "function",
            "function": {"name": function["name"], "arguments": function["arguments"]}}


def clean_message(message):
    only_keys(message, ("role", "content", "tool_calls", "tool_call_id", "name"), "a message")
    role, content, calls = message.get("role"), message.get("content"), message.get("tool_calls")
    need(role in ("system", "user", "assistant", "tool"), "a message has an unknown role")
    clean = {"role": role, "content": content}
    if "tool_calls" in message:
        need(role == "assistant" and isinstance(calls, list) and calls, "only an assistant message may call tools")
        clean["tool_calls"] = [clean_tool_call(c) for c in calls]
    # Text only: a list here would be the way to send pictures.
    need(isinstance(content, str) or (content is None and calls), "a message's content must be text")
    for key in ("tool_call_id", "name"):
        if key in message:
            need(isinstance(message[key], str), f"{key} must be text")
            clean[key] = message[key]
    return clean


def clean_tool(tool):
    only_keys(tool, ("type", "function"), "a tool")
    only_keys(tool.get("function"), ("name", "description", "parameters"), "a tool's function")
    function = tool["function"]
    need(tool.get("type") == "function" and isinstance(function.get("name"), str), "a tool needs the type function and a name")
    need(isinstance(function.get("description", ""), str), "a tool's description must be text")
    need(isinstance(function.get("parameters", {}), dict), "a tool's parameters must be an object")
    return {"type": "function", "function": dict(function)}


def clean_request(body):
    """The request to send on, built from scratch. Raises Refused for anything unexpected."""
    def no_constant(_):
        raise ValueError("NaN and Infinity are not JSON")

    try:
        asked = json.loads(body, parse_constant=no_constant)
    except (ValueError, RecursionError):
        raise Refused(400, "the body is not JSON") from None
    only_keys(asked, ("model", "messages", "tools", "temperature", "seed", "max_tokens",
                      "reasoning_effort", "stream"), "the request")
    if asked.get("model") != MODEL:
        raise Refused(403, "this model is not allowed")
    need(asked.get("stream", False) is False, "streaming is not allowed")
    need(isinstance(asked.get("messages"), list) and asked["messages"], "messages must be a list")
    need(asked.get("reasoning_effort", "none") == "none", "reasoning_effort must be none")
    tokens = asked.get("max_tokens", MAX_TOKENS)
    need(whole_number(tokens) and tokens > 0, "max_tokens must be a whole number above 0")
    clean = {"model": MODEL, "stream": False, "reasoning_effort": "none", "max_tokens": min(tokens, MAX_TOKENS),
             "messages": [clean_message(m) for m in asked["messages"]]}
    if "tools" in asked:
        need(isinstance(asked["tools"], list), "tools must be a list")
        clean["tools"] = [clean_tool(t) for t in asked["tools"]]
    if "temperature" in asked:
        warmth = asked["temperature"]
        need((whole_number(warmth) or isinstance(warmth, float)) and 0 <= warmth <= 2, "temperature must be 0 to 2")
        clean["temperature"] = warmth
    if "seed" in asked:
        need(whole_number(asked["seed"]) and abs(asked["seed"]) < 2**31, "seed must be a whole number")
        clean["seed"] = asked["seed"]
    return clean


# ---------- passing it on ----------
def ask_model(request):
    """The model server's answer as bytes. One chat at a time, MAX_AN_HOUR an hour."""
    if not one_at_a_time.acquire(blocking=False):
        raise Refused(429, "another chat is running")
    try:
        now = time.monotonic()
        while recent and now - recent[0] > 3600:
            recent.popleft()
        if len(recent) >= MAX_AN_HOUR:
            raise Refused(429, "too many chats this hour")
        recent.append(now)
        link = http.client.HTTPConnection(BACKEND, timeout=MODEL_TIMEOUT)
        try:
            link.request("POST", CHAT, json.dumps(request), {"Content-Type": "application/json"})
            answer = link.getresponse()
            data = answer.read(MAX_ANSWER + 1)
        except TimeoutError:
            raise Refused(504, "the model took too long") from None
        except (OSError, http.client.HTTPException):
            raise Refused(502, "the model server did not answer") from None
        finally:
            link.close()
        if answer.status != 200 or len(data) > MAX_ANSWER:
            raise Refused(502, f"the model server answered {answer.status}")
        return data
    finally:
        one_at_a_time.release()


# ---------- the web server ----------
class Handler(http.server.BaseHTTPRequestHandler):
    timeout = READ_TIMEOUT
    size_in = 0

    def setup(self):
        super().setup()
        self.began = time.monotonic()
        self.server.sending[self.connection] = self.began + READ_TIMEOUT

    def decide(self):
        """The answer's bytes, or Refused. Who is asking comes first, then what for."""
        caller = self.client_address[0]
        if self.path == "/healthz" and self.command == "GET" and (caller == CALLER or caller in HEALTH):
            return b"ok\n"
        if caller != CALLER:
            raise Refused(403, "unknown caller")
        if self.path not in (CHAT, "/healthz"):
            raise Refused(404, "no such address")
        if self.command != "POST" or self.path != CHAT:
            raise Refused(405, "method not allowed")
        data = self.body()
        self.server.sending.pop(self.connection, None)  # all here: the model may take its time
        return ask_model(clean_request(data))

    def body(self):
        length = self.headers.get("Content-Length", "")
        if not (length.isascii() and length.isdigit()) or self.headers.get("Transfer-Encoding"):
            raise Refused(411, "the body's length is missing")
        length = int(length[:12])
        if length > MAX_BODY:
            # Read a moderate body away first: closing with unread data would cut the caller off before
            # it sees the refusal.
            left = min(length, 4 * MAX_BODY)
            while left > 0 and (piece := self.rfile.read(min(left, 65536))):
                left -= len(piece)
            raise Refused(413, "the body is too big")
        data = self.rfile.read(length)
        self.size_in = len(data)
        need(len(data) == length, "the body is shorter than it said")
        return data

    def respond(self):
        try:
            status, data = 200, self.decide()
        except Refused as no:
            status, data = no.status, json.dumps({"error": {"message": no.reason}}).encode()
        self.answer(status, data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = respond

    def answer(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain" if data == b"ok\n" else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        if data != b"ok\n":  # the health check asks every few minutes; only real requests are worth a line
            took = time.monotonic() - self.began
            print(f"status={status} in={self.size_in} out={len(data)} seconds={took:.1f}", flush=True)

    def send_error(self, code, message=None, explain=None):
        """Python's own refusals (a broken request line, an unknown method) would repeat what was
        sent, in the page and in the log. Answer them like every other refusal instead."""
        self.answer(code, b'{"error": {"message": "bad request"}}')

    def log_message(self, *args):
        """Python's own log line holds the address asked for, which a caller can fill with anything."""

    def version_string(self):
        return "model-door"


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args):
        self.open = set()  # the caller's connections
        self.sending = {}  # connection: when its whole request must have arrived
        super().__init__(*args)

    def verify_request(self, request, client_address):
        # The health checker always gets in, however many connections the lab holds open.
        if client_address[0] in HEALTH:
            return True
        if len(self.open) >= MAX_OPEN:
            return False
        self.open.add(request)
        return True

    def service_actions(self):
        """Runs twice a second. Hangs up on a caller that sends its request a byte at a time: each byte
        would start the socket's own time limit again."""
        now = time.monotonic()
        for link, limit in self.sending.copy().items():
            if now > limit:
                self.sending.pop(link, None)
                try:
                    link.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # it just ended by itself

    def shutdown_request(self, request):
        self.open.discard(request)
        self.sending.pop(request, None)
        super().shutdown_request(request)

    def handle_error(self, request, client_address):
        # The kind of error only: its text could hold part of a request.
        print(f"error={sys.exc_info()[0].__name__}", flush=True)


def make_server(listen=None):
    """Bind, waiting a while for the address: at start-up the private network may not be up yet."""
    host, port = (listen or LISTEN).rsplit(":", 1)
    for left in range(ADDRESS_WAIT, -1, -1):
        try:
            return Server((host, int(port)), Handler)
        except OSError as e:
            if e.errno != errno.EADDRNOTAVAIL or not left:
                raise
            time.sleep(1)


if __name__ == "__main__":
    server = make_server()
    print(f"open on port {server.server_address[1]}", flush=True)
    server.serve_forever()
