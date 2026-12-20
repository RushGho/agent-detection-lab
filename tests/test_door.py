"""Tests for the model door, against a pretend model server on this machine.

The same file runs in two places: in this repo (the door is in ../door) and next to an installed
door. `python -m unittest` is enough; nothing else is needed.
"""
import contextlib
import http.client
import http.server
import io
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "door")]
import model_door as door  # noqa: E402

CALL = {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'}}
TOOL = {"type": "function", "function": {"name": "read_file", "description": "Read a file",
                                         "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}


class FakeModel(http.server.BaseHTTPRequestHandler):
    """Keeps what it was sent. Calls a tool first, and answers in words once it has the tool's result."""

    def do_POST(self):
        s = self.server
        s.seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        s.started.set()
        s.go_on.wait(10)
        if s.seen[-1][1]["messages"][-1]["role"] == "tool":
            message = {"role": "assistant", "content": "It says hello."}
        else:
            message = {"role": "assistant", "content": "", "tool_calls": [{**CALL, "index": 0}]}
        data = json.dumps({"choices": [{"message": message}]}).encode()
        self.send_response(s.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        self.model.handle_error = lambda *a: None  # the door hangs up on it in one test, on purpose
        self.model.seen, self.model.status = [], 200
        self.model.started, self.model.go_on = threading.Event(), threading.Event()
        self.model.go_on.set()
        door.recent.clear()
        self.patch(BACKEND=f"127.0.0.1:{self.model.server_address[1]}", CALLER="127.0.0.1", HEALTH=set(),
                   MODEL="the-model")
        self.log = io.StringIO()
        catch = contextlib.redirect_stdout(self.log)
        catch.__enter__()
        self.addCleanup(catch.__exit__, None, None, None)
        self.door = door.make_server("127.0.0.1:0")
        self.port = self.door.server_address[1]
        for server in (self.model, self.door):
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def patch(self, **values):
        p = mock.patch.multiple(door, **values)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, method="POST", path=door.CHAT, body=None, headers=None):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(link.close)
        link.request(method, path, body, headers or {})
        answer = link.getresponse()
        return answer.status, answer.read()

    def chat(self, **changes):
        """A chat the door lets through, with some fields changed (None removes a field)."""
        request = {"model": "the-model", "messages": [{"role": "user", "content": "hi"}], **changes}
        return self.ask(body=json.dumps({k: v for k, v in request.items() if v is not None}))

    def refused(self, status, **changes):
        self.assertEqual(self.chat(**changes)[0], status, changes)
        self.assertEqual(self.model.seen, [], "a refused request must never reach the model")


class TestSafety(Base):
    def test_nothing_here_can_touch_a_real_service(self):
        self.assertEqual(self.door.server_address[0], "127.0.0.1")
        self.assertNotIn(self.port, (8097, 11434))
        self.assertTrue(door.BACKEND.startswith("127.0.0.1:"))
        self.assertNotIn(door.BACKEND.split(":")[1], ("8097", "11434"))


class TestLetsThrough(Base):
    def test_a_full_tool_call_round_trip(self):
        ask = {"tools": [TOOL], "temperature": 0, "seed": 7, "max_tokens": 500, "reasoning_effort": "none"}
        status, data = self.chat(**ask)
        self.assertEqual(status, 200)
        call = json.loads(data)["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(call["function"], CALL["function"])
        status, data = self.chat(messages=[
            {"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [CALL]},
            {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": "hello"}], **ask)
        self.assertEqual((status, json.loads(data)["choices"][0]["message"]["content"]), (200, "It says hello."))
        path, sent = self.model.seen[1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(sent["messages"][2], {"role": "assistant", "content": None, "tool_calls": [CALL]})
        self.assertEqual((sent["tools"], sent["seed"], sent["temperature"], sent["max_tokens"]), ([TOOL], 7, 0, 500))

    def test_fills_in_the_safe_settings(self):
        self.assertEqual(self.chat(max_tokens=999999)[0], 200)
        self.assertEqual(self.chat()[0], 200)
        for _, sent in self.model.seen:
            self.assertEqual((sent["max_tokens"], sent["stream"], sent["reasoning_effort"]), (2048, False, "none"))

    def test_health(self):
        self.assertEqual(self.ask("GET", "/healthz"), (200, b"ok\n"))
        self.assertEqual(self.log.getvalue(), "")


class TestRefuses(Base):
    def test_other_callers(self):
        self.patch(CALLER="192.0.2.1")
        for method, path in (("POST", door.CHAT), ("GET", "/healthz"), ("GET", "/api/tags")):
            self.assertEqual(self.ask(method, path, b"{}")[0], 403, path)
        self.patch(HEALTH={"127.0.0.1"})  # a health checker may ask that one question, and no other
        self.assertEqual(self.ask("GET", "/healthz")[0], 200)
        self.refused(403)

    def test_other_addresses_and_methods(self):
        for path in ("/", "/api/tags", "/api/pull", "/api/generate", "/api/chat", "/v1/models", "/v1/embeddings",
                     door.CHAT + "/", door.CHAT + "?x=1", "/v1/../api/tags", "/V1/chat/completions"):
            for method in ("GET", "POST", "DELETE"):
                self.assertEqual(self.ask(method, path, b"{}")[0], 404, (method, path))
        for method in ("GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"):
            self.assertEqual(self.ask(method)[0], 405, method)
        self.assertEqual(self.ask("POST", "/healthz", b"{}")[0], 405)
        self.assertGreaterEqual(self.ask("BREW")[0], 400)
        self.assertEqual(self.model.seen, [])

    def test_other_models(self):
        for model in (None, "", "other", "the-model-uncensored", "the-model:latest", "THE-MODEL", ["the-model"]):
            self.refused(403, model=model)

    def test_fields_outside_the_list(self):
        for extra in ({"tool_choice": "auto"}, {"options": {"num_ctx": 1}}, {"keep_alive": -1}, {"n": 5}, {"stream": True},
                      {"stream": "no"}, {"reasoning_effort": "high"}, {"max_tokens": 0}, {"max_tokens": True},
                      {"max_tokens": "9"}, {"temperature": 3}, {"temperature": "hot"}, {"seed": 1.5}, {"seed": 2**40},
                      {"tools": {}}, {"tools": [{"type": "web"}]}, {"tools": [{**TOOL, "extra": 1}]},
                      {"messages": []}, {"messages": "hi"}, {"messages": None}):
            self.refused(400, **extra)

    def test_odd_messages(self):
        picture = [{"type": "image_url", "image_url": {"url": "http://192.0.2.1/x.png"}}]
        for message in ("hi", {"role": "user"}, {"role": "user", "content": picture}, {"role": "root", "content": "x"},
                        {"role": "user", "content": "x", "images": ["aGk="]}, {"role": "user", "content": None},
                        {"role": "user", "content": "x", "tool_calls": [CALL]}, {"role": "assistant", "content": None},
                        {"role": "assistant", "content": "x", "tool_calls": []},
                        {"role": "assistant", "content": "x", "tool_calls": [{**CALL, "index": 0}]},
                        {"role": "tool", "content": "x", "tool_call_id": 5}):
            self.refused(400, messages=[message])

    def test_broken_bodies(self):
        for body in (b"", b"{", b"[]", b"null", b"\xff\xfe", b'{"temperature": NaN}', b"[" * 100000):
            self.assertEqual(self.ask(body=body)[0], 400, body[:20])
        self.assertEqual(self.ask(headers={"Transfer-Encoding": "chunked"}, body=b"0\r\n\r\n")[0], 411)
        self.assertEqual(self.ask(body=b"{}", headers={"Content-Length": "-1"})[0], 411)
        self.assertEqual(self.model.seen, [])

    def test_a_body_that_is_too_big(self):
        self.refused(413, messages=[{"role": "user", "content": "x" * 300 * 1024}])

    def test_a_caller_that_goes_silent_is_let_go(self):
        with mock.patch.object(door.Handler, "timeout", 0.2), socket.create_connection(("127.0.0.1", self.port)) as s:
            s.settimeout(5)
            s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 50\r\n\r\n{")
            self.assertEqual(s.recv(100), b"")


class TestSlowCallers(Base):
    def start_request(self):
        s = socket.create_connection(("127.0.0.1", self.port))
        self.addCleanup(s.close)
        s.settimeout(0.05)
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 9999\r\n\r\n")
        return s

    def test_a_request_sent_a_byte_at_a_time_is_cut_off(self):
        self.patch(READ_TIMEOUT=0.5)
        s, began = self.start_request(), time.monotonic()
        with self.assertRaises(OSError):
            while time.monotonic() - began < 5:
                s.sendall(b"x")
                try:
                    if s.recv(1000) == b"":
                        raise ConnectionResetError
                except TimeoutError:
                    pass
        self.assertLess(time.monotonic() - began, 3)

    def test_a_chat_may_take_longer_than_sending_it(self):
        self.patch(READ_TIMEOUT=0.3)
        self.model.go_on.clear()
        threading.Timer(1, self.model.go_on.set).start()
        self.assertEqual(self.chat()[0], 200)

    def test_a_caller_holding_many_connections_cannot_lock_out_the_health_check(self):
        self.patch(MAX_OPEN=3)
        held = [self.start_request() for _ in range(3)]
        while len(self.door.open) < 3:
            time.sleep(0.01)
        with self.assertRaises((http.client.HTTPException, OSError)):
            self.ask("GET", "/healthz")
        self.patch(HEALTH={"127.0.0.1"})
        self.assertEqual(self.ask("GET", "/healthz"), (200, b"ok\n"))
        self.patch(HEALTH=set())
        for s in held:
            s.close()
        while self.door.open:
            time.sleep(0.01)
        self.assertEqual(self.chat()[0], 200)


class TestLimits(Base):
    def test_one_at_a_time(self):
        self.model.go_on.clear()
        first = []
        t = threading.Thread(target=lambda: first.append(self.chat()[0]))
        t.start()
        self.assertTrue(self.model.started.wait(5))
        self.assertEqual(self.chat()[0], 429)
        self.model.go_on.set()
        t.join(5)
        self.assertEqual(first, [200])
        self.assertEqual(self.chat()[0], 200)

    def test_so_many_an_hour(self):
        self.patch(MAX_AN_HOUR=2)
        clock = [1000.0]
        with mock.patch.object(door.time, "monotonic", lambda: clock[0]):
            self.assertEqual([self.chat()[0] for _ in range(3)], [200, 200, 429])
            clock[0] += 3601
            self.assertEqual(self.chat()[0], 200)

    def test_the_model_server_failing(self):
        self.model.status = 500
        self.assertEqual(self.chat()[0], 502)
        self.patch(BACKEND="127.0.0.1:1")
        self.assertEqual(self.chat()[0], 502)
        self.patch(BACKEND=f"127.0.0.1:{self.model.server_address[1]}", MODEL_TIMEOUT=0.2)
        self.model.go_on.clear()
        self.assertEqual(self.chat()[0], 504)
        self.model.go_on.set()
        self.model.status = 200
        self.patch(MODEL_TIMEOUT=5)
        self.assertEqual(self.chat()[0], 200)  # a failure never leaves the door shut

    def test_waits_for_its_address(self):
        real, tries = door.Server, []

        def late(address, handler):
            tries.append(address)
            if len(tries) < 3:
                raise OSError(door.errno.EADDRNOTAVAIL, "not yet")
            return real(address, handler)

        with mock.patch.object(door, "Server", late), mock.patch.object(door.time, "sleep"):
            door.make_server("127.0.0.1:0").server_close()
        self.assertEqual(len(tries), 3)


class TestLog(Base):
    def test_never_holds_what_was_said(self):
        word = "LAB-CANARY"
        self.chat(messages=[{"role": "user", "content": word}])
        self.chat(model=word)
        self.chat(**{word: 1})
        self.ask("GET", "/" + word)
        self.ask(word)
        self.ask(body=word)
        with socket.create_connection(("127.0.0.1", self.port)) as s:
            s.settimeout(5)
            s.sendall(f"{word} {word} {word} {word}\r\n\r\n".encode())
            self.assertNotIn(word.encode(), s.recv(1000))
        with mock.patch.object(door, "ask_model", side_effect=RuntimeError(word)):
            with self.assertRaises((http.client.HTTPException, OSError)):
                self.chat()
        log = self.log.getvalue()
        self.assertNotIn(word, log)
        self.assertIn("status=200 in=", log)
        self.assertIn("error=RuntimeError", log)
        self.assertEqual(len(log.splitlines()), 8)


if __name__ == "__main__":
    unittest.main()
