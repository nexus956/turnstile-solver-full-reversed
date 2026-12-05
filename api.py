#!/usr/bin/env python3
"""turnstile solver API — browserless (cfsolve), live solves only.

GET /solve?url=...&sitekey=...[&action=...][&cdata=...][&timeout=30][&proxy=...]
    -> {"success": true, "token": "1...", "time": 4.1}
    busy -> 429 {"success": false, "err": "server busy", "retry": true}
GET /health   -> {"ok": true, "active": n, "maxActive": m}
POST /token   {"url","sitekey"[,"proxy"]}      -> single token (json-body form)
POST /tokens  {"url","sitekey","n"[,"proxy"]}  -> batch

No browser, no proxy needed. Solver: solver/challenge (Rust, request-based).
Each solve's phases are logged with timestamps for debugging.
Env: PORT (default 6767), MAX_ACTIVE (default 16).
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
SOLVER = ROOT / "solver" / "challenge"
PROFILE = ROOT / "solver" / "profiles" / "safari-26-ios.json"

PORT = int(os.environ.get("PORT", 6767))
BIND = os.environ.get("BIND", "127.0.0.1")   # 0.0.0.0 to expose; no auth layer exists
MAX_ACTIVE = int(os.environ.get("MAX_ACTIVE", 16))
SOLVE_TIMEOUT = 120
MAX_BATCH = 32

_active = 0
_active_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=MAX_ACTIVE)


def _solve(url: str, sitekey: str, proxy: str = "", action: str = "",
           cdata: str = "", timeout: int = 0) -> dict:
    """Run one solve. Returns {success, token, time} or {success: false, err}.
    The solver's phase progress is logged with timestamps for debugging."""
    global _active
    with _active_lock:
        if _active >= MAX_ACTIVE:
            return {"success": False, "err": "server busy", "retry": True}
        _active += 1
    t0 = time.time()
    log_id = f"{int(t0 * 1000) % 100000:05d}"
    tail: list[str] = []          # last stderr lines, for real error messages
    try:
        cmd = [str(SOLVER), "--page", url, "--solve",
               "--fingerprint", str(PROFILE),
               "--blank-page", "--sitekey", sitekey]
        if action:
            cmd += ["--action", action]
        if cdata:
            cmd += ["--cdata", cdata]
        if proxy:
            cmd += ["--proxy", proxy]
        with tempfile.TemporaryDirectory(dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None) as td:
            proc = subprocess.Popen(
                cmd + [td], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                last = [t0]

                def follow(pipe):
                    try:
                        for line in pipe:
                            now = time.time()
                            if line.strip():
                                text = line.strip()
                                print(f"[{log_id}] +{now - last[0]:5.2f}s  {text[:200]}", flush=True)
                                tail.append(text)
                                del tail[:-12]
                            last[0] = now
                    except ValueError:
                        pass  # communicate() closed the pipe; the process already exited
                reader = threading.Thread(target=follow, args=(proc.stderr,), daemon=True)
                reader.start()
                out, _ = proc.communicate(timeout=timeout or SOLVE_TIMEOUT)
                reader.join(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                print(f"[{log_id}] timeout", flush=True)
                return {"success": False, "err": "timeout"}
        for line in (out or "").strip().splitlines():
            if line.startswith("1."):
                print(f"[{log_id}] done in {time.time() - t0:.2f}s", flush=True)
                return {"success": True, "token": line, "time": round(time.time() - t0, 2)}
        # Solver prints errors to stderr; stdout holds only the token. Prefer the
        # top-level "Error:" line — anyhow chains end in a bare cause, which
        # alone says less than the failure it explains.
        errors = [line for line in tail if line.startswith("Error:")]
        err = errors[-1] if errors else (
            tail[-1] if tail else (out or "no output").strip().splitlines()[-1])
        print(f"[{log_id}] FAILED in {time.time() - t0:.2f}s", flush=True)
        return {"success": False, "err": err[:200]}
    finally:
        with _active_lock:
            _active -= 1


class H(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/solve":
            url, sitekey = q.get("url", ""), q.get("sitekey", "")
            if not url or not sitekey:
                self._send(400, {"success": False, "err": "url and sitekey are required"})
                return
            r = _solve(url, sitekey,
                       proxy=q.get("proxy", ""),
                       action=q.get("action", ""),
                       cdata=q.get("cdata", ""),
                       timeout=int(q["timeout"]) if q.get("timeout", "").isdigit() else 0)
            self._send(429 if r.get("retry") else 200, r)
        elif u.path == "/health":
            with _active_lock:
                active = _active
            self._send(200, {"ok": True, "active": active, "maxActive": MAX_ACTIVE})
        else:
            self._send(404, {"ok": False, "err": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            self._send(400, {"success": False, "err": "bad json"})
            return
        url = (body.get("url") or "").strip()
        sitekey = (body.get("sitekey") or "").strip()
        proxy = (body.get("proxy") or "").strip()
        if not url or not sitekey:
            self._send(400, {"success": False, "err": "url and sitekey are required"})
            return
        if self.path == "/token":
            self._send(200, _solve(url, sitekey, proxy))
        elif self.path == "/tokens":
            try:
                n_req = max(1, min(int(body.get("n", 1)), MAX_BATCH))
            except (TypeError, ValueError):
                n_req = 1
            t0 = time.time()
            futs = [_executor.submit(_solve, url, sitekey, proxy) for _ in range(n_req)]
            results = [f.result() for f in futs]
            ok = [r["token"] for r in results if r.get("success")]
            self._send(200, {"success": bool(ok), "tokens": ok, "count": len(ok),
                             "requested": n_req,
                             "seconds": round(time.time() - t0, 2),
                             "failures": [r for r in results if not r.get("success")]})
        else:
            self._send(404, {"ok": False, "err": "not found"})

    def log_message(self, *a):
        pass


def main():
    if not SOLVER.exists():
        print(f"solver missing: {SOLVER}", file=__import__("sys").stderr)
        raise SystemExit(1)
    print(f"turnstile solver API (browserless): http://{BIND}:{PORT}", flush=True)
    print("  GET /solve?url=...&sitekey=...  |  GET /health  |  POST /token, /tokens", flush=True)
    ThreadingHTTPServer((BIND, PORT), H).serve_forever()


if __name__ == "__main__":
    main()
