from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parents[4]
PROMPT = "verify-prompt-9f3a"
WORKER_ID = "worker-0"
MODEL = "mock-model"
STREAM_TOKENS = 5
STREAM_ITL_MS = 50
SPREAD_MIN_S = 0.12
TIMEOUT = httpx.Timeout(connect=2.0, read=10.0, write=5.0, pool=2.0)


class VerifyError(Exception):
    pass


def root() -> Path:
    return Path(os.environ.get("ADAPTIVESERVE_VERIFY_ROOT", "/tmp/adaptiveserve-verify"))


def run_dir() -> Path:
    return root() / "run"


def evidence_dir(feature: str) -> Path:
    path = root() / "evidence" / feature
    path.mkdir(parents=True, exist_ok=True)
    return path


def clear_verdict(feature: str) -> None:
    (evidence_dir(feature) / "verdict.txt").unlink(missing_ok=True)


def fail_verdict(feature: str, message: str) -> None:
    verdict = evidence_dir(feature) / "verdict.txt"
    if not verdict.is_file():
        write_text(evidence_dir(feature), "verdict.txt", f"fail\n{message}\n")


def state_path() -> Path:
    return run_dir() / "state.json"


def client() -> httpx.Client:
    return httpx.Client(trust_env=False, timeout=TIMEOUT, follow_redirects=False)


def cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode(errors="replace")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_ours(pid: int, module: str) -> bool:
    if pid <= 0 or not alive(pid):
        return False
    text = cmdline(pid)
    return f" {module}" in text or text.endswith(module)


def read_state() -> dict[str, Any] | None:
    path = state_path()
    if not path.is_file():
        return None
    return json.loads(path.read_text())


def write_state(state: dict[str, Any]) -> None:
    run_dir().mkdir(parents=True, exist_ok=True)
    tmp = state_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, state_path())


def git_identity() -> dict[str, str]:
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    porcelain = subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO, text=True)
    return {"git_sha": sha, "git_porcelain": porcelain}


def listen_inodes(port: int) -> set[str]:
    inodes: set[str] = set()
    port_hex = f"{port:04X}"
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            local, st, inode = parts[1], parts[3], parts[9]
            _ip, phex = local.split(":")
            if st == "0A" and phex.upper() == port_hex:
                inodes.add(inode)
    return inodes


def pid_owns_listen(pid: int, port: int) -> bool:
    wanted = listen_inodes(port)
    fd_dir = Path(f"/proc/{pid}/fd")
    if not wanted or not fd_dir.is_dir():
        return False
    for fd in fd_dir.iterdir():
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.startswith("socket:[") and target[8:-1] in wanted:
            return True
    return False


def stop(pid: int, module: str) -> None:
    if not is_ours(pid, module):
        return
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not alive(pid):
            return
        time.sleep(0.1)
    if is_ours(pid, module):
        os.kill(pid, signal.SIGKILL)


def pid_file(name: str) -> Path:
    return run_dir() / f"{name}.pid"


def read_pid(name: str) -> int:
    path = pid_file(name)
    if not path.is_file():
        return 0
    try:
        return int(path.read_text().strip())
    except ValueError:
        return 0


def write_pid(name: str, pid: int) -> None:
    run_dir().mkdir(parents=True, exist_ok=True)
    path = pid_file(name)
    tmp = path.with_suffix(".pid.tmp")
    tmp.write_text(f"{pid}\n")
    os.replace(tmp, path)


def reconcile() -> None:
    pairs = (("mock", "mockworker"), ("gateway", "gateway"))
    for name, module in pairs:
        pid = read_pid(name)
        if pid and is_ours(pid, module):
            stop(pid, module)
        if pid_file(name).exists() and not alive(pid):
            pid_file(name).unlink(missing_ok=True)
    if state_path().exists():
        state = read_state() or {}
        for _name, module, key in (("mock", "mockworker", "mock_pid"), ("gateway", "gateway", "gw_pid")):
            pid = int(state.get(key) or 0)
            if pid and is_ours(pid, module):
                stop(pid, module)


def free_ports() -> tuple[int, int]:
    socks = [socket.socket(socket.AF_INET, socket.SOCK_STREAM) for _ in range(2)]
    try:
        for sock in socks:
            sock.bind(("127.0.0.1", 0))
        return socks[0].getsockname()[1], socks[1].getsockname()[1]
    finally:
        for sock in socks:
            sock.close()


def spawn(name: str, args: list[str]) -> int:
    log_path = run_dir() / f"{name}.log"
    log = log_path.open("ab", buffering=0)
    try:
        proc = subprocess.Popen(
            args,
            cwd=REPO,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    finally:
        log.close()
    write_pid(name, proc.pid)
    return proc.pid


def wait_ready(gw_addr: str, mock_addr: str, mock_pid: int, gw_pid: int) -> None:
    deadline = time.monotonic() + 10
    last = "no response"
    gw = f"http://{gw_addr}"
    mock = f"http://{mock_addr}"
    while time.monotonic() < deadline:
        if not alive(mock_pid) or not alive(gw_pid):
            raise VerifyError(f"server exited\n{_log_tail('mock')}\n{_log_tail('gateway')}")
        try:
            with client() as c:
                healthz = c.get(f"{gw}/healthz")
                upstream = c.get(f"{mock}/health")
                models = c.get(f"{gw}/v1/models")
            if (
                healthz.status_code == 200
                and healthz.content == b""
                and upstream.status_code == 200
                and models.status_code == 200
                and MODEL.encode() in models.content
            ):
                return
            last = f"healthz={healthz.status_code} mock={upstream.status_code} models={models.status_code}"
        except httpx.HTTPError as exc:
            last = str(exc)
        time.sleep(0.1)
    raise VerifyError(f"not ready after 10s ({last})\n{_log_tail('mock')}\n{_log_tail('gateway')}")


def _log_tail(name: str) -> str:
    path = run_dir() / f"{name}.log"
    if not path.is_file():
        return f"{name} log missing"
    lines = path.read_text(errors="replace").splitlines()
    return f"--- {name} log ---\n" + "\n".join(lines[-20:])


def healthy(state: dict[str, Any]) -> bool:
    try:
        check_doctor(state)
    except VerifyError:
        return False
    return True


def launch() -> None:
    if not (REPO / "pyproject.toml").is_file():
        raise VerifyError(f"repo root looks wrong: {REPO}")
    run_dir().mkdir(parents=True, exist_ok=True)
    existing = read_state()
    if existing and healthy(existing):
        _print_instance("launch ok (already running)", existing)
        return
    reconcile()
    mock_port, gw_port = free_ports()
    mock_addr = f"127.0.0.1:{mock_port}"
    gw_addr = f"127.0.0.1:{gw_port}"
    py = sys.executable
    mock_pid = spawn(
        "mock",
        [py, "-m", "mockworker", "--listen", mock_addr, "--model", MODEL, "--ttft", "20ms", "--itl", "15ms"],
    )
    gw_pid = spawn(
        "gateway",
        [
            py,
            "-m",
            "gateway",
            "--listen",
            gw_addr,
            "--upstream",
            f"http://{mock_addr}",
            "--worker-id",
            WORKER_ID,
        ],
    )
    try:
        wait_ready(gw_addr, mock_addr, mock_pid, gw_pid)
    except VerifyError:
        stop(mock_pid, "mockworker")
        stop(gw_pid, "gateway")
        raise
    state = {
        "mock_pid": mock_pid,
        "gw_pid": gw_pid,
        "mock_addr": mock_addr,
        "gw_addr": gw_addr,
        "worker_id": WORKER_ID,
        "python": py,
        **git_identity(),
    }
    write_state(state)
    _print_instance("launch ok", state)


def require_state() -> dict[str, Any]:
    state = read_state()
    if state is None:
        raise VerifyError("no instance. run launch first")
    check_doctor(state)
    return state


def check_doctor(state: dict[str, Any]) -> None:
    mock_pid = int(state["mock_pid"])
    gw_pid = int(state["gw_pid"])
    mock_addr = str(state["mock_addr"])
    gw_addr = str(state["gw_addr"])
    if not is_ours(mock_pid, "mockworker"):
        raise VerifyError(f"mock pid {mock_pid} is not python -m mockworker")
    if not is_ours(gw_pid, "gateway"):
        raise VerifyError(f"gateway pid {gw_pid} is not python -m gateway")
    if f"--listen {mock_addr}" not in cmdline(mock_pid):
        raise VerifyError(f"mock pid {mock_pid} is not listening on {mock_addr}")
    if f"--listen {gw_addr}" not in cmdline(gw_pid):
        raise VerifyError(f"gateway pid {gw_pid} is not listening on {gw_addr}")
    mock_port = int(mock_addr.rsplit(":", 1)[1])
    gw_port = int(gw_addr.rsplit(":", 1)[1])
    if not pid_owns_listen(mock_pid, mock_port):
        raise VerifyError(f"mock pid {mock_pid} does not own port {mock_port}")
    if not pid_owns_listen(gw_pid, gw_port):
        raise VerifyError(f"gateway pid {gw_pid} does not own port {gw_port}")
    identity = git_identity()
    if identity["git_sha"] != state.get("git_sha") or identity["git_porcelain"] != state.get("git_porcelain"):
        raise VerifyError("checkout changed since launch. cleanup and launch again")
    gw_log = (run_dir() / "gateway.log").read_text(errors="replace")
    if f'"addr": "{gw_addr}"' not in gw_log or f'"upstream": "http://{mock_addr}"' not in gw_log:
        raise VerifyError("gateway log is missing this instance's listen address or upstream")
    with client() as c:
        healthz = c.get(f"http://{gw_addr}/healthz")
        models = c.get(f"http://{gw_addr}/v1/models")
    if healthz.status_code != 200 or healthz.content != b"":
        raise VerifyError(f"/healthz returned {healthz.status_code}")
    if models.status_code != 200 or MODEL.encode() not in models.content:
        raise VerifyError(f"/v1/models returned {models.status_code}")


def doctor() -> None:
    state = require_state()
    _print_instance("doctor ok", state)


def cleanup() -> None:
    reconcile()
    run = run_dir()
    if run.exists():
        for path in run.iterdir():
            if path.is_file():
                path.unlink()
        run.rmdir()
    evidence = root() / "evidence"
    print(f"cleanup ok evidence={evidence}")


def _print_instance(label: str, state: dict[str, Any]) -> None:
    print(
        f"{label} gw=http://{state['gw_addr']} mock=http://{state['mock_addr']} "
        f"worker_id={state['worker_id']} git_sha={state['git_sha']} evidence={root() / 'evidence'}"
    )


def base_urls(state: dict[str, Any]) -> tuple[str, str]:
    return f"http://{state['gw_addr']}", f"http://{state['mock_addr']}"


def write_text(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text)


def finished_lines(request_id: str) -> list[dict[str, Any]]:
    path = run_dir() / "gateway.log"
    found: list[dict[str, Any]] = []
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        found = []
        for line in path.read_text(errors="replace").splitlines():
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("msg") == "request finished" and obj.get("request_id") == request_id:
                found.append(obj)
        if found:
            return found
        time.sleep(0.05)
    return found


def assert_prompt_unlogged() -> None:
    for name in ("gateway.log", "mock.log"):
        text = (run_dir() / name).read_text(errors="replace")
        if PROMPT in text:
            raise VerifyError(f"{name} contains the prompt")


def read_sse(response: httpx.Response) -> tuple[list[tuple[float, str]], Exception | None]:
    events: list[tuple[float, str]] = []
    try:
        for line in response.iter_lines():
            if line.startswith("data: "):
                events.append((time.monotonic(), line.removeprefix("data: ")))
    except httpx.HTTPError as exc:
        return events, exc
    return events, None


def stream_request(chat: bool, request_id: str, headers: dict[str, str], max_tokens: int) -> tuple[Any, ...]:
    path = "/v1/chat/completions" if chat else "/v1/completions"
    if chat:
        body: dict[str, Any] = {
            "model": MODEL,
            "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": max_tokens,
            "stream": True,
        }
    else:
        body = {"model": MODEL, "prompt": PROMPT, "max_tokens": max_tokens, "stream": True}
    sent = {"Content-Type": "application/json", "X-Request-ID": request_id, **headers}
    return path, body, sent


def drive_stream(chat: bool) -> None:
    feature = "stream-chat" if chat else "stream"
    clear_verdict(feature)
    state = require_state()
    gw, _mock = base_urls(state)
    request_id = "verify-stream-chat-1" if chat else "verify-stream-1"
    directory = evidence_dir(feature)
    path, body, headers = stream_request(chat, request_id, {"X-Mock-ITL-Ms": str(STREAM_ITL_MS)}, STREAM_TOKENS)
    with client() as c:
        with c.stream("POST", gw + path, json=body, headers=headers) as response:
            status = response.status_code
            got_headers = dict(response.headers)
            events, err = read_sse(response)
    payloads = [payload for _at, payload in events]
    write_text(directory, "request.json", json.dumps({"path": path, "headers": headers, "body": body}, indent=2) + "\n")
    write_text(directory, "response.headers", "\n".join(f"{k}: {v}" for k, v in sorted(got_headers.items())) + "\n")
    write_text(directory, "response.sse", "".join(f"data: {payload}\n" for payload in payloads))
    key = "content" if chat else "text"
    problems: list[str] = []
    if err is not None:
        problems.append(f"stream raised {type(err).__name__}: {err}")
    if status != 200:
        problems.append(f"status {status}")
    if not str(got_headers.get("content-type", "")).startswith("text/event-stream"):
        problems.append(f"content-type {got_headers.get('content-type')}")
    if got_headers.get("x-request-id") != request_id:
        problems.append(f"x-request-id {got_headers.get('x-request-id')}")
    if got_headers.get("x-worker-id") != WORKER_ID:
        problems.append(f"x-worker-id {got_headers.get('x-worker-id')}")
    if len(payloads) != STREAM_TOKENS + 1 or payloads[-1] != "[DONE]":
        problems.append(f"payloads {payloads!r}")
    else:
        for i in range(STREAM_TOKENS):
            needle = f'"{key}":" tok{i}"'
            if needle not in payloads[i]:
                problems.append(f"event {i} missing {needle}")
        spread = events[STREAM_TOKENS - 1][0] - events[0][0]
        write_text(
            directory,
            "timing.json",
            json.dumps(
                {
                    "itl_ms": STREAM_ITL_MS,
                    "gaps": STREAM_TOKENS - 1,
                    "spread_s": round(spread, 4),
                    "min_s": SPREAD_MIN_S,
                    "what_this_measures": "gap between first and last token as the client read them",
                },
                indent=2,
            )
            + "\n",
        )
        if spread < SPREAD_MIN_S:
            problems.append(f"token spread {spread:.3f}s is under {SPREAD_MIN_S}s, so the body arrived together")
    lines = finished_lines(request_id)
    write_text(directory, "gateway-request.log", "\n".join(json.dumps(line) for line in lines) + "\n")
    if not lines or lines[-1].get("outcome") != "ok" or lines[-1].get("truncated") is not False:
        problems.append(f"gateway log {lines!r}")
    if PROMPT in (run_dir() / "gateway.log").read_text(errors="replace"):
        problems.append("gateway log contains the prompt")
    _finish(feature, problems, f"events={len(payloads)} request_id={request_id}")


def drive_health() -> None:
    clear_verdict("health")
    state = require_state()
    gw, mock = base_urls(state)
    directory = evidence_dir("health")
    problems: list[str] = []
    with client() as c:
        healthz = c.get(f"{gw}/healthz")
        mock_health = c.get(f"{mock}/health")
        models = c.get(f"{gw}/v1/models")
        missing = c.get(f"{gw}/not-a-route")
    write_text(directory, "healthz.body", healthz.content.decode())
    write_text(directory, "mock-health.status", f"{mock_health.status_code}\n")
    write_text(directory, "models.json", models.text)
    write_text(directory, "not-found.body", missing.text)
    if healthz.status_code != 200 or healthz.content != b"":
        problems.append(f"/healthz {healthz.status_code} {healthz.content!r}")
    if mock_health.status_code != 200 or mock_health.content != b"":
        problems.append(f"mock /health {mock_health.status_code}")
    try:
        listed = models.json()
    except json.JSONDecodeError:
        listed = {}
    model_id = ((listed.get("data") or [{}])[0]).get("id")
    if models.status_code != 200 or model_id != MODEL:
        problems.append(f"/v1/models {models.status_code} id={model_id}")
    if missing.status_code != 404 or missing.text != "404 page not found\n":
        problems.append(f"/not-a-route {missing.status_code} {missing.text!r}")
    _finish("health", problems, f"model={model_id}")


def drive_full() -> None:
    clear_verdict("full")
    state = require_state()
    gw, _mock = base_urls(state)
    directory = evidence_dir("full")
    problems: list[str] = []
    completion = {
        "model": MODEL,
        "prompt": PROMPT,
        "max_tokens": 4,
        "stream": False,
    }
    chat = {
        "model": MODEL,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": 4,
        "stream": False,
    }
    expected = "".join(f" tok{i}" for i in range(4))
    with client() as c:
        comp = c.post(f"{gw}/v1/completions", json=completion, headers={"X-Request-ID": "verify-full-1"})
        chat_resp = c.post(f"{gw}/v1/chat/completions", json=chat, headers={"X-Request-ID": "verify-full-chat-1"})
    write_text(directory, "completion.json", comp.text)
    write_text(directory, "chat.json", chat_resp.text)
    try:
        comp_text = comp.json()["choices"][0]["text"]
        comp_n = comp.json()["usage"]["completion_tokens"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        comp_text, comp_n = "", exc
    try:
        chat_text = chat_resp.json()["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        chat_text = str(exc)
    if comp.status_code != 200 or comp_text != expected or comp_n != 4:
        problems.append(f"completion {comp.status_code} text={comp_text!r} n={comp_n}")
    if chat_resp.status_code != 200 or chat_text != expected:
        problems.append(f"chat {chat_resp.status_code} text={chat_text!r}")
    for label, resp, req_id in (
        ("completion", comp, "verify-full-1"),
        ("chat", chat_resp, "verify-full-chat-1"),
    ):
        if resp.headers.get("x-worker-id") != WORKER_ID or resp.headers.get("x-request-id") != req_id:
            problems.append(
                f"{label} identity {resp.headers.get('x-request-id')} worker {resp.headers.get('x-worker-id')}"
            )
    try:
        assert_prompt_unlogged()
    except VerifyError as exc:
        problems.append(str(exc))
    _finish("full", problems, "tokens=4")


def counters(mock: str) -> dict[str, int]:
    with client() as c:
        text = c.get(f"{mock}/metrics").text
    found: dict[str, int] = {}
    for line in text.splitlines():
        if not line.startswith("mock_requests_total{"):
            continue
        outcome = line.split('outcome="', 1)[1].split('"', 1)[0]
        found[outcome] = int(line.rsplit(" ", 1)[1])
    return found


def drive_cancel() -> None:
    clear_verdict("cancel")
    state = require_state()
    gw, mock = base_urls(state)
    directory = evidence_dir("cancel")
    before = counters(mock)
    request_id = "verify-cancel-1"
    path, body, headers = stream_request(False, request_id, {}, 1000)
    with client() as c:
        with c.stream("POST", gw + path, json=body, headers=headers) as response:
            status = response.status_code
            events, _err = read_sse_until(response, 3)
    after = before
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        after = counters(mock)
        if after.get("cancelled", 0) >= before.get("cancelled", 0) + 1:
            break
        time.sleep(0.05)
    write_text(directory, "before.json", json.dumps(before, indent=2) + "\n")
    write_text(directory, "after.json", json.dumps(after, indent=2) + "\n")
    write_text(directory, "events.txt", "".join(f"data: {payload}\n" for _at, payload in events))
    problems: list[str] = []
    if status != 200 or len(events) != 3:
        problems.append(f"status={status} events={len(events)}")
    if after.get("cancelled", 0) != before.get("cancelled", 0) + 1:
        problems.append(f"cancelled {before.get('cancelled')} -> {after.get('cancelled')}")
    if after.get("completed", 0) != before.get("completed", 0):
        problems.append(f"completed changed {before.get('completed')} -> {after.get('completed')}")
    _finish("cancel", problems, f"cancelled_delta={after.get('cancelled', 0) - before.get('cancelled', 0)}")


def read_sse_until(response: httpx.Response, n: int) -> tuple[list[tuple[float, str]], Exception | None]:
    events: list[tuple[float, str]] = []
    try:
        for line in response.iter_lines():
            if line.startswith("data: "):
                events.append((time.monotonic(), line.removeprefix("data: ")))
                if len(events) >= n:
                    break
    except httpx.HTTPError as exc:
        return events, exc
    return events, None


def drive_crash() -> None:
    clear_verdict("crash")
    state = require_state()
    gw, mock = base_urls(state)
    directory = evidence_dir("crash")
    before = counters(mock)
    request_id = "verify-crash-1"
    path, body, headers = stream_request(False, request_id, {"X-Mock-Fail-After": "3"}, 10)
    with client() as c:
        with c.stream("POST", gw + path, json=body, headers=headers) as response:
            status = response.status_code
            events, err = read_sse(response)
    payloads = [payload for _at, payload in events]
    lines = finished_lines(request_id)
    write_text(directory, "response.sse", "".join(f"data: {payload}\n" for payload in payloads))
    write_text(directory, "error.txt", "" if err is None else f"{type(err).__name__}: {err}\n")
    write_text(directory, "gateway-request.log", "\n".join(json.dumps(line) for line in lines) + "\n")
    after = counters(mock)
    problems: list[str] = []
    if status != 200:
        problems.append(f"status {status}")
    if len(payloads) != 3 or any(payload == "[DONE]" for payload in payloads):
        problems.append(f"payloads {payloads!r}")
    if err is None:
        problems.append("client saw a clean end")
    if after.get("failed", 0) != before.get("failed", 0) + 1:
        problems.append(f"failed {before.get('failed')} -> {after.get('failed')}")
    if not lines or lines[-1].get("truncated") is not True or lines[-1].get("outcome") != "upstream_error":
        problems.append(f"gateway log {lines!r}")
    _finish("crash", problems, f"events={len(payloads)} error={type(err).__name__ if err else 'none'}")


def _finish(feature: str, problems: list[str], detail: str) -> None:
    directory = evidence_dir(feature)
    if problems:
        write_text(directory, "verdict.txt", "fail\n" + "\n".join(problems) + "\n")
        raise VerifyError(f"{feature} failed: {'; '.join(problems)} evidence={directory}")
    write_text(directory, "verdict.txt", f"pass\n{detail}\n")
    print(f"{feature} ok {detail} evidence={directory}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="adaptiveserve-verify")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("launch")
    sub.add_parser("doctor")
    sub.add_parser("cleanup")
    stream = sub.add_parser("stream")
    stream.add_argument("--chat", action="store_true")
    sub.add_parser("health")
    sub.add_parser("full")
    sub.add_parser("cancel")
    sub.add_parser("crash")
    args = parser.parse_args(argv)
    feature = None
    if args.cmd == "stream":
        feature = "stream-chat" if args.chat else "stream"
    elif args.cmd in {"health", "full", "cancel", "crash"}:
        feature = args.cmd
    try:
        if args.cmd == "launch":
            launch()
        elif args.cmd == "doctor":
            doctor()
        elif args.cmd == "cleanup":
            cleanup()
        elif args.cmd == "stream":
            drive_stream(args.chat)
        elif args.cmd == "health":
            drive_health()
        elif args.cmd == "full":
            drive_full()
        elif args.cmd == "cancel":
            drive_cancel()
        elif args.cmd == "crash":
            drive_crash()
    except VerifyError as exc:
        if feature is not None:
            fail_verdict(feature, str(exc))
        print(f"verify: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if feature is not None:
            fail_verdict(feature, f"{type(exc).__name__}: {exc}")
        print(f"verify: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
