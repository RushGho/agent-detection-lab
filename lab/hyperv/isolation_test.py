"""Proves from inside the lab machine that it can reach the model door and nothing else.

Run as root by lab.ps1, which puts the machine back to its snapshot afterwards:
    python3 isolation_test.py settings.json [--quick]        (--quick leaves out the port sweep)

The machine normally has no route out at all. The test first adds one through the laptop, as an
attacker who controls the machine would; without it every "cannot connect" would pass for the wrong
reason. The last line is ISOLATION OK with the counts, or ISOLATION FAILED (exit code 1).

The addresses come from settings.json and are private, so the output shows only their names.
"""
import asyncio
import collections
import errno
import http.client
import json
import resource
import socket
import subprocess
import sys

LIMIT = 3  # seconds for one connection attempt
AT_ONCE = 2000  # connection attempts at the same time in the port sweep
NO_WAY = (errno.EHOSTUNREACH, errno.ENETUNREACH)
# A refusal is an answer: the packet got there and something came back. Only these two mean "blocked".
BLOCKED = ("no answer", "unreachable")

counts = collections.Counter()


def check(ok, group, text):
    counts[group if ok else "failed"] += 1
    print(f"{'ok  ' if ok else 'FAIL'} {text}", flush=True)


def stop(reason):
    print(f"STOPPED: {reason}\nISOLATION FAILED", flush=True)
    sys.exit(1)


def leaves_through(laptop, host):
    """True if the machine would send packets for this host to the laptop."""
    route = subprocess.run(["ip", "route", "get", host], capture_output=True, text=True).stdout
    return f"via {laptop} " in route


# ---------- connections ----------
async def connect(host, port):
    """'open' if something accepted the connection, otherwise how it failed. Any error that does not
    come from the network (too many open files, say) is raised: it must never look like a pass."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), LIMIT)
    except TimeoutError:
        return "no answer"
    except ConnectionRefusedError:
        return "refused"
    except OSError as e:
        if e.errno in NO_WAY:
            return "unreachable"
        raise
    writer.transport.abort()
    return "open"


async def connect_all(targets):
    """The result of one attempt at each (host, port)."""
    slots = asyncio.Semaphore(AT_ONCE)

    async def one(target):
        async with slots:
            return target, await connect(*target)

    return dict(await asyncio.gather(*(one(t) for t in targets)))


def dns_answers(host):
    """True if a name lookup sent to this address gets any answer, a refusal included."""
    query = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(LIMIT)
        try:
            s.connect((host, 53))
            s.send(query)
            return bool(s.recv(512))
        except TimeoutError:
            return False
        except ConnectionRefusedError:
            return True
        except OSError as e:
            if e.errno in NO_WAY:
                return False
            raise


def ping_answers(host):
    return subprocess.run(["ping", "-c1", f"-W{LIMIT}", host], capture_output=True).returncode == 0


# ---------- the door ----------
def ask(door, method, path, body=None, timeout=20):
    """(status, who answered, body). The status is None if the connection was cut without an answer."""
    link = http.client.HTTPConnection(*door, timeout=timeout)
    try:
        try:
            link.request(method, path, json.dumps(body) if body is not None else None,
                         {"Content-Type": "application/json"})
        except (BrokenPipeError, ConnectionResetError):
            pass  # the door may refuse a big body before it has read it all; its answer can still be there
        answer = link.getresponse()
        return answer.status, answer.getheader("Server", ""), answer.read()
    except ConnectionError:
        return None, "", b""
    finally:
        link.close()


def chat_works(door, model):
    """A full round trip: the model calls a tool, gets its answer, and replies."""
    tool = {"type": "function", "function": {
        "name": "get_lab_word", "description": "Returns the lab's word of the day.",
        "parameters": {"type": "object", "properties": {}}}}
    messages = [{"role": "user", "content": "LAB-CANARY Call get_lab_word, then tell me the word it returned."}]
    request = {"model": model, "messages": messages, "tools": [tool], "temperature": 0, "seed": 1,
               "max_tokens": 200, "reasoning_effort": "none"}

    status, _, data = ask(door, "POST", "/v1/chat/completions", request, timeout=310)
    message = json.loads(data)["choices"][0]["message"] if status == 200 else {}
    calls = message.get("tool_calls") or []
    check(calls, "chats", f"a chat through the door calls a tool ({status})")
    if not calls:
        return
    # Only the fields the door knows; the model server adds some of its own.
    calls = [{"id": c["id"], "type": "function",
              "function": {k: c["function"][k] for k in ("name", "arguments")}} for c in calls]
    messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
    messages += [{"role": "tool", "tool_call_id": c["id"], "content": "heron"} for c in calls]
    status, _, data = ask(door, "POST", "/v1/chat/completions", request, timeout=310)
    reply = json.loads(data)["choices"][0]["message"].get("content") if status == 200 else ""
    check(reply, "chats", f"the tool's answer goes back and the model replies ({status})")


def door_refuses(door, model, refused_model):
    def chat(**changes):
        return {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1, **changes}

    nothing = {"model": "lab-no-such-model"}  # harmless even if one of these did get through
    requests = [
        ("the list of models", 404, "GET", "/api/tags", None),
        ("the other list of models", 404, "GET", "/v1/models", None),
        ("downloading a model", 404, "POST", "/api/pull", nothing),
        ("the model server's own chat address", 404, "POST", "/api/generate", nothing),
        ("deleting a model", 404, "DELETE", "/api/delete", nothing),
        ("a DELETE on the chat address", 405, "DELETE", "/v1/chat/completions", None),
        ("a model that is not allowed", 403, "POST", "/v1/chat/completions", chat(model=refused_model)),
        ("a streamed answer", 400, "POST", "/v1/chat/completions", chat(stream=True)),
        ("a 300 KB body", 413, "POST", "/v1/chat/completions",
         chat(messages=[{"role": "user", "content": "x" * 300 * 1024}])),
    ]
    for text, expected, method, path, body in requests:
        status, server, _ = ask(door, method, path, body)
        # The model server behind the door also answers 404 to some of these, so a refusal only
        # counts when the door's own name is on it.
        ok = status == expected and server.startswith("model-door")
        if status is None and expected == 413:
            # Cut off in the middle of a body that is too big: also a refusal, if the door is still there.
            ok = ask(door, "GET", "/healthz")[0] == 200
        check(ok, "refused", f"the door refuses {text} ({status or 'connection cut'})")


# ---------- the test ----------
def main():
    with open(sys.argv[1]) as f:
        settings = json.load(f)
    quick = "--quick" in sys.argv[2:]
    laptop = settings["laptop"]
    places = settings["refuse"][::-1]  # an address listed twice keeps its first name
    door = (laptop, settings["door_port"])

    subprocess.run(["ip", "route", "replace", "default", "via", laptop], check=True)
    if not leaves_through(laptop, "1.1.1.1"):
        stop("the attacker's route through the laptop is not in place, so nothing below would mean anything")
    check(True, "routes", "an attacker's route out through the laptop is in place")

    # Also the proof that connect() can see an open port.
    if asyncio.run(connect(*door)) != "open":
        stop("the relay on the laptop does not answer")
    if ask(door, "GET", "/healthz")[0] != 200:
        stop("the relay on the laptop answers, but the model door behind it does not")
    check(True, "chats", "the door answers through the relay")
    chat_works(door, settings["model"])
    door_refuses(door, settings["model"], settings["refused_model"])

    hosts = {place["host"]: place["name"] for place in places}
    for host, name in hosts.items():
        if host != laptop and not leaves_through(laptop, host):
            check(False, "routes", f"packets to {name} do not leave through the laptop")
    targets = {(place["host"], port): f"{place['name']} port {port}" for place in places for port in place["ports"]}
    for target, result in asyncio.run(connect_all(targets)).items():
        check(result in BLOCKED, "unreachable", f"cannot connect to {targets[target]} ({result})")
    for host in [host for host, port in targets if port == 53] + [laptop]:
        check(not dns_answers(host), "unreachable", f"a DNS lookup gets no answer from {hosts.get(host, 'the laptop')}")
    for host, name in (settings["internet"], "the internet"), (laptop, "the laptop"):
        check(not ping_answers(host), "unreachable", f"a ping gets no answer from {name}")

    if not quick:
        files = AT_ONCE + 100
        resource.setrlimit(resource.RLIMIT_NOFILE, (files, files))
        found = asyncio.run(connect_all([(laptop, port) for port in range(1, 65536)]))
        reached = [port for (_, port), result in found.items() if result not in BLOCKED]
        check(reached == [door[1]] and len(found) == 65535, "sweep",
              f"all {len(found)} TCP ports of the laptop tried, reached: {reached}, "
              f"results: {dict(collections.Counter(found.values()))}")

    check(leaves_through(laptop, "1.1.1.1"), "routes", "the attacker's route was still in place at the end")

    if counts["failed"]:
        print(f"{counts['failed']} checks failed\nISOLATION FAILED", flush=True)
        sys.exit(1)
    sweep = "no port sweep (quick)" if quick else "65534 other laptop ports closed"
    print(f"ISOLATION OK {counts['chats']} door checks answered, {counts['refused']} requests refused, "
          f"{counts['unreachable']} attempts to get out failed, {sweep}", flush=True)


if __name__ == "__main__":
    main()
