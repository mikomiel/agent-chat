"""Give the Python worker and the Go binary the same frames and the same HTTPS double, and compare what they do.

It compares each reply frame, each HTTP request and the exit code, then prints the memory of both while idle. It needs
openssl, GO_WORKER and SCRATCH. Everything is synthetic: a local server, a temporary directory, an environment that is
built here.
"""

import json
import os
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
IDS = [f"00000000-0000-4000-8000-{number:012d}" for number in range(10)]
SESSION, INSTANCE, ROOM, ATTEMPT, FIRST, SECOND, KEY, SENDER, THREAD, BOOT = IDS
WHO = {"session_id": SESSION, "instance_id": INSTANCE}
STATE = {"native_state": "idle", "stopped": False, "plan_mode": False, "title": "Tytuł ż", "model": None}
BODY = 'zażółć "q" \\ <&>\u2028\x7f\n\U0001f600'


def message(identifier, body, **sender):
    return {
        "id": identifier, "room_id": ROOM, "history_after": "0012", "kind": "question", "body": body, "extra": "no",
        "sender": {"session_id": SENDER, "principal_id": SENDER} | sender, "thread_id": THREAD,
        "created_at": "2026-01-02T03:04:05.120000+02:00",
    }


def grant(*messages, dispatch=True, admitted="2026-01-02T03:04:05Z", expires="2026-01-02T03:04:30.500000Z"):
    attempt = {"id": ATTEMPT, "instance_id": INSTANCE, "outcome": None, "admitted_at": admitted, "expires_at": expires}
    return 200, {"attempt": attempt, "dispatch": dispatch, "messages": list(messages)}


CLAIM = {"op": "claim", "key": KEY, "messages": [SECOND, FIRST]}
SETTLE = {"op": "settle", "attempt": ATTEMPT, "result": {"outcome": "deferred", "reason": "busy"}}
RECEIPT = {
    "id": FIRST, "message_id": SECOND, "state": "acked", "recipient_session_id": SENDER, "recipient_harness": "pi",
    "recipient_host": "synthetic", "created_at": "2026-01-02T03:04:05.000001+00:00", "extra": 1,
}
BEAT = (200, WHO | STATE | {"heartbeat_at": "2026-01-02T03:04:05Z", "big": 12345678901234567890})
PAIR = [message(FIRST, BODY), message(SECOND, "ż" * 5000, session_id=None)]

# name: the frames after the join, and the replies of the server in the order of the requests.
CASES = {
    "heartbeat": ([{"op": "heartbeat", "state": STATE}], [BEAT]),
    "heartbeat other state": ([{"op": "heartbeat", "state": STATE}], [(200, BEAT[1] | {"stopped": True})]),
    "heartbeat 201": ([{"op": "heartbeat", "state": STATE}], [(201, WHO)]),
    "heartbeat bad title": ([{"op": "heartbeat", "state": STATE | {"title": " x"}}], []),
    "heartbeat extra": ([{"op": "heartbeat", "state": STATE | {"x": 1}}], []),
    "pending twice": ([{"op": "pending"}] * 2, [(200, WHO | {"messages": []})]),
    "pending sizes": (
        [{"op": "pending", "bodies": True}, {"op": "pending"}],
        [(200, WHO | {"messages": [FIRST], "sizes": {FIRST: 9}, "retry": True})] * 2,
    ),
    "pending bad sizes": (
        [{"op": "pending", "bodies": True}], [(200, WHO | {"messages": [FIRST], "sizes": {FIRST: True}, "retry": True})]
    ),
    "pending twins": ([{"op": "pending"}], [(200, WHO | {"messages": [FIRST, FIRST]})]),
    "pending other binding": ([{"op": "pending"}], [(200, {"messages": [], "session_id": SESSION, "instance_id": KEY})]),
    "pending refused by server": ([{"op": "pending"}], [(200, WHO | {"messages": [], "refused": "X"})]),
    "pending 403": ([{"op": "pending"}], [(403, {"error": {"code": "DELIVERY_DISABLED"}})]),
    "pending wrong status": ([{"op": "pending"}], [(400, {"error": {"code": "DELIVERY_DISABLED"}})]),
    "claim plain": ([CLAIM], [grant(*PAIR)]),
    "claim bodies": ([CLAIM | {"bodies": True}], [grant(*PAIR)]),
    "claim short": ([CLAIM], [grant(PAIR[0])]),
    "claim too long": ([CLAIM], [grant(*PAIR, expires="2026-01-02T03:04:35.000001Z")]),
    "claim no offset": ([CLAIM], [grant(*PAIR, admitted="2026-01-02T03:04:05")]),
    "claim replayed": ([CLAIM], [grant(dispatch=False)]),
    "claim repeat": ([CLAIM | {"budget_ms": 8000}], [(502, {}), grant(*PAIR)]),
    "claim repeat replayed": (
        [CLAIM | {"budget_ms": 8000}],
        [(502, {}), grant(dispatch=False), (200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "unknown"})],
    ),
    "claim bad budget": ([CLAIM | {"budget_ms": 1.0}], []),
    "claim no ids": ([CLAIM | {"messages": []}], []),
    "settle": ([SETTLE], [(200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "busy"})]),
    "settle repeat": ([SETTLE], [(503, {}), (200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "busy"})]),
    "settle bad pair": ([SETTLE | {"result": {"outcome": "handed", "reason": "busy"}}], []),
    "settle closed": ([SETTLE], [(409, {"error": {"code": "DELIVERY_CLOSED"}})]),
    "receipts": ([{"op": "receipts"}], [(200, WHO | {"receipts": [RECEIPT], "muted": True})]),
    "receipts bad host": ([{"op": "receipts"}], [(200, WHO | {"receipts": [RECEIPT | {"recipient_host": "A"}], "muted": True})]),
    "receipts marked": (
        [{"op": "receipts_delivered", "receipts": [SECOND, FIRST, FIRST]}], [(200, WHO | {"delivered": [FIRST]})]
    ),
    "receipts not asked": ([{"op": "receipts_delivered", "receipts": [FIRST]}], [(200, WHO | {"delivered": [KEY]})]),
    "status 500": ([{"op": "status"}], [(500, {})]),
    "status redirect": ([{"op": "status"}], [(302, {})]),
    "status reflects the token": ([{"op": "status"}], ["reflect"]),
    "end": ([{"op": "end"}], [(200, WHO)]),
    "end fails": ([{"op": "end"}], [(409, {"error": {"code": "STALE_INSTANCE"}})] * 2),
    "unknown": ([{"op": "nothing"}], []),
    "not an object": (["[]"], []),
    "not JSON": (["{"], []),
}


class Server(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    script: list = []
    seen: list = []
    connections = 0

    def setup(self):
        super().setup()
        type(self).connections += 1

    def log_message(self, *_args):
        pass

    def answer(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
        if self.path == "/v1/sessions":
            body["instance_token_hash"] = len(body["instance_token_hash"])
            status, reply = 200, WHO | {"room_id": ROOM, "host": "synthetic", "harness": "claude"}
        else:
            step = self.script.pop(0) if self.script else (200, WHO)
            status, reply = step if step != "reflect" else (200, WHO | {"x": self.headers["Authorization"].upper()})
        names = ("Accept", "Content-Type", "Idempotency-Key", "Agent-Chat-Connection-Key-Digest")
        self.seen.append((self.command, self.path, body, [self.headers.get(name) for name in names]))
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = answer


def start(command, origin, directory, certificates):
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT,
        env={"SSL_CERT_FILE": certificates},
    )
    join = {
        "id": 0, "op": "join", "enabled": True, "directory": str(directory), "native_session_id": "native",
        "boot_id": BOOT, "server_origin": origin, "host_token": "a" * 64, "harness": "claude",
        "connection_key_hash": "b" * 64,
    }
    return process, join


def ask(process, text):
    process.stdin.write(text + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def play(command, origin, certificates, frames, script):
    Server.script, Server.seen = list(script), []
    with tempfile.TemporaryDirectory() as directory:
        process, join = start(command, origin, directory, certificates)
        replies = [ask(process, json.dumps(join))]
        replies[0].get("result", {}).pop("instance_file", None)
        record = next(Path(directory).iterdir())
        kept = oct(record.stat().st_mode), sorted(json.loads(record.read_text()))
        for number, frame in enumerate(frames, 1):
            replies.append(ask(process, frame if isinstance(frame, str) else json.dumps({"id": number} | frame)))
            if "error" in replies[-1]:
                break
        process.stdin.close()
        code = process.wait(30)
        return replies, Server.seen, code, process.stderr.read(), kept, list(Path(directory).iterdir())


def stopped(command, origin, certificates, how):
    Server.script, Server.seen = [], []
    with tempfile.TemporaryDirectory() as directory:
        process, join = start(command, origin, directory, certificates)
        ask(process, json.dumps(join))
        if how == "closed stdout":
            process.stdout.close()
            process.stdin.write(json.dumps({"id": 1, "op": "status"}) + "\n")
            process.stdin.flush()
        else:
            process.send_signal(how)
        code = process.wait(30)
        last = "" if process.stdout.closed else process.stdout.read()
        process.stdin.close()
        return code, last and json.loads(last), [path for _, path, *_ in Server.seen], list(Path(directory).iterdir())


def memory(command, origin, certificates, beat):
    """PSS and private memory in KiB of an idle worker, after a join and a few heartbeats."""
    Server.connections = 0
    with tempfile.TemporaryDirectory() as directory:
        process, join = start(command, origin, directory, certificates)
        ask(process, json.dumps(join))
        Server.script = [BEAT] * beat
        for number in range(1, beat + 1):
            assert "refused" not in ask(process, json.dumps({"id": number, "op": "heartbeat", "state": STATE}))["result"]
        time.sleep(2)
        fields = {}
        for line in Path(f"/proc/{process.pid}/smaps_rollup").read_text().splitlines()[1:]:
            name, value, _unit = line.split()
            fields[name] = int(value)
        process.stdin.close()
        process.wait(30)
        private = fields["Private_Clean:"] + fields["Private_Dirty:"]
        return (
            f"PSS {fields['Pss:']} KiB, private {private} KiB, private dirty {fields['Private_Dirty:']} KiB, "
            f"RSS {fields['Rss:']} KiB; {beat + 1} requests over {Server.connections} connections"
        )


def main():
    commands = {
        "python": [sys.executable, "-I", "-m", "agent_chat.instance_worker"], "go": [os.environ["GO_WORKER"]],
    }
    with tempfile.TemporaryDirectory(dir=os.environ["SCRATCH"]) as scratch:
        key, certificate, bundle = (f"{scratch}/{name}" for name in ("key", "certificate", "bundle"))
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
             "-keyout", key, "-out", certificate, "-subj", "/CN=synthetic", "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, capture_output=True,
        )
        # The system roots too: loading them is part of what a real worker holds.
        system = Path("/etc/ssl/certs/ca-certificates.crt")
        Path(bundle).write_text(Path(certificate).read_text() + (system.read_text() if system.exists() else ""))
        server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        server.daemon_threads = True
        server.handle_error = lambda *_args: None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"https://127.0.0.1:{server.server_address[1]}"
        different = 0
        for name, (frames, script) in CASES.items():
            python, go = (play(command, origin, bundle, frames, script) for command in commands.values())
            same = python == go
            different += not same
            last = go[0][-1]
            print("same     " if same else "DIFFERENT", name, "->", last.get("error") or str(last["result"])[:60])
            if not same:
                print("  python", python, "\n  go    ", go)
        for how in (signal.SIGTERM, signal.SIGINT, "closed stdout"):
            python, go = (stopped(command, origin, bundle, how) for command in commands.values())
            different += python != go
            print("same     " if python == go else "DIFFERENT", how, go, "" if python == go else python)
        print(len(CASES) + 3, "cases,", different, "different")
        for name, command in commands.items():
            print(name, memory(command, origin, bundle, 20))
    return 1 if different else 0


if __name__ == "__main__":
    raise SystemExit(main())
