"""Customer money-story end-to-end test: real Platform and real Coordinator as separate processes talking HTTP.

Training and scoring are scripted (a scripted provider agent reporting ``compute_cap="8.0"`` so the Coordinator's
compiler accepts it for ``llm-lora/v1``, and two scripted verifiers speaking the real WebSocket/HTTP protocols with
real EIP-191 signatures from ``ekido_core`` and tiny made-up weights). Because no language model is loaded or evaluated,
this suite is **no evidence about model quality**: it proves the HTTP contract, payment lifecycle, idempotency, outage
recovery, invoice handling, and team isolation across the two real services.

Test-process wiring (no service files are edited):
- ``ekido_platform.main.Settings`` has no ``razorpay_base_url`` field, so the Platform subprocess launcher injects
  ``base_url`` pointing at the localhost fake Razorpay HTTP server when constructing ``RazorpayHttpGateway``. The real
  ``RazorpayHttpGateway`` (Basic Auth, test-key check, JSON, error handling) and ``RazorpayRail`` still run unchanged.
- ``ekido_coordinator.main`` hardcodes ``await asyncio.sleep(300)`` inside ``fiat_sweeper()`` with no setting or
  endpoint to trigger ``fiat.sweep()``; the Coordinator subprocess launcher shortens only that 300-second sleep to 1.0s
  so Story 4 completes in seconds instead of waiting five minutes.

Run via ``e2e/run.py`` (needs ``ekido-platform`` alongside ``ekido-core``, ``ekido-coordinator`` and ``ekido-workers``):

    python e2e/run.py --repos <folder> customer
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import http.cookiejar
import http.server
import io
import itertools
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyrage
import websockets
from eth_account import Account

from ekido_core.canonical import document_hash
from ekido_core.signing import sign_document

ROOT = Path(__file__).resolve().parents[1]
COORDINATOR_PYTHONPATH = os.pathsep.join(str(ROOT / p) for p in ("apps/coordinator", "packages/ekido_core"))
PLATFORM_PYTHONPATH = os.pathsep.join(str(ROOT / p) for p in ("apps/platform", "packages/ekido_core"))

RECIPE_ID = "ticket-sorter-hinglish"
LABELS = ("complaint", "order", "question", "refund", "other")

PLATFORM_ENTRY = """\
import logging
import os
import uvicorn
import ekido_platform.payments as payments
from ekido_platform.main import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)

_base_url = os.environ["RAZORPAY_BASE_URL"]
_RealGateway = payments.RazorpayHttpGateway


class _LocalGateway(_RealGateway):
    def __init__(self, key_id, key_secret, **kwargs):
        kwargs.setdefault("base_url", _base_url)
        super().__init__(key_id, key_secret, **kwargs)


payments.RazorpayHttpGateway = _LocalGateway

app = create_app()
uvicorn.run(app, host="127.0.0.1", port=int(os.environ["PLATFORM_PORT"]), log_level="warning")
"""

COORDINATOR_ENTRY = """\
import asyncio
import logging
import os
import uvicorn

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)

_real_sleep = asyncio.sleep


async def _fast_fiat_sweep_sleep(delay, *args, **kwargs):
    if delay == 300:
        delay = float(os.environ.get("E2E_FIAT_SWEEP_SECONDS", "1.0"))
    return await _real_sleep(delay, *args, **kwargs)


asyncio.sleep = _fast_fiat_sweep_sleep

from ekido_coordinator.main import create_app

app = create_app()
uvicorn.run(app, host="127.0.0.1", port=int(os.environ["COORDINATOR_PORT"]), log_level="warning")
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_dataset_rows(tag: str, train_count: int = 20, test_count: int = 20) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    train = [{"text": f"{tag} train ticket {i}: please check item {i}", "label": LABELS[i % len(LABELS)]} for i in range(train_count)]
    test = [{"text": f"{tag} test ticket {i}: distinct check query {i}", "label": LABELS[i % len(LABELS)]} for i in range(test_count)]
    return train, test


def http_json(method: str, url: str, body: Any = None, *, headers: dict[str, str] | None = None, timeout: float = 30.0) -> tuple[int, Any]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return exc.code, parsed


class FakeRazorpayServer:
    """Minimal localhost HTTP server speaking the Razorpay REST API subset used by ``ekido_platform.payments``."""

    def __init__(self, key_id: str, key_secret: str, webhook_secret: str):
        self.key_id = key_id
        self.key_secret = key_secret
        self.webhook_secret = webhook_secret
        self._expected_auth = "Basic " + base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        self.lock = threading.Lock()
        self.counter = itertools.count(1)
        self.orders: dict[str, dict[str, Any]] = {}
        self.payments: dict[str, dict[str, Any]] = {}
        self.refunds: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.refund_calls: list[tuple[str, int, str]] = []
        self.fetch_calls: list[str] = []

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authorized(self) -> bool:
                if self.headers.get("Authorization") != parent._expected_auth:
                    self._send(401, {"error": {"description": "invalid credentials"}})
                    return False
                return True

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            def do_POST(self) -> None:
                if not self._authorized():
                    return
                path = urllib.parse.urlsplit(self.path).path
                body = self._read_json()
                with parent.lock:
                    parent.calls.append(("POST", path))
                    if path == "/v1/orders":
                        oid = f"order_{next(parent.counter):04d}"
                        order = {
                            "id": oid,
                            "amount": body["amount"],
                            "currency": body["currency"],
                            "receipt": body.get("receipt", ""),
                            "notes": body.get("notes") or {},
                            "status": "created",
                        }
                        parent.orders[oid] = order
                        self._send(200, order)
                        return
                    match = re.fullmatch(r"/v1/payments/([^/]+)/refund", path)
                    if match:
                        pid = match.group(1)
                        payment = parent.payments.get(pid)
                        if payment is None:
                            self._send(400, {"error": {"description": "no such payment"}})
                            return
                        amount = body["amount"]
                        receipt = body.get("receipt", "")
                        parent.refund_calls.append((pid, amount, receipt))
                        if receipt and receipt in parent.refunds:
                            self._send(200, parent.refunds[receipt])
                            return
                        if payment["amount_refunded"] + amount > payment["amount"]:
                            self._send(400, {"error": {"description": "refund exceeds payment"}})
                            return
                        payment["amount_refunded"] += amount
                        payment["status"] = "refunded"
                        refund = {"id": f"rfnd_{next(parent.counter):04d}", "payment_id": pid, "amount": amount}
                        if receipt:
                            parent.refunds[receipt] = refund
                        self._send(200, refund)
                        return
                self._send(404, {"error": {"description": "not found"}})

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                with parent.lock:
                    parent.calls.append(("GET", path))
                    if path == "/v1/payments":
                        self._send(200, {"items": [dict(p) for p in parent.payments.values()]})
                        return
                    match = re.fullmatch(r"/v1/payments/([^/]+)", path)
                    if match:
                        pid = match.group(1)
                        parent.fetch_calls.append(pid)
                        payment = parent.payments.get(pid)
                        if payment is None:
                            self._send(400, {"error": {"description": "no such payment"}})
                            return
                        self._send(200, dict(payment))
                        return
                self._send(404, {"error": {"description": "not found"}})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="fake-razorpay")
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def pay(self, gateway_order_id: str, *, method: str = "upi", amount: int | None = None, status: str = "captured") -> dict[str, Any]:
        with self.lock:
            order = self.orders[gateway_order_id]
            pid = f"pay_{next(self.counter):04d}"
            payment = {
                "id": pid,
                "order_id": gateway_order_id,
                "amount": order["amount"] if amount is None else amount,
                "currency": "INR",
                "status": status,
                "method": method,
                "amount_refunded": 0,
                "created_at": int(datetime.now(timezone.utc).timestamp()),
            }
            self.payments[pid] = payment
            return dict(payment)

    def sign_webhook(self, event_name: str, payment_entity: dict[str, Any]) -> tuple[bytes, str]:
        raw = json.dumps({"event": event_name, "payload": {"payment": {"entity": payment_entity}}}, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(self.webhook_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        return raw, sig

    def deliver_webhook(self, platform_base: str, raw: bytes, signature: str, event_id: str) -> tuple[int, Any]:
        return http_json(
            "POST",
            f"{platform_base}/v1/payments/razorpay/webhook",
            raw,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": signature, "X-Razorpay-Event-Id": event_id},
        )


class CustomerSession:
    """HTTP client holding a signed-in person's session cookie (just like a browser)."""

    def __init__(self, base: str, platform_log: Path):
        self.base = base.rstrip("/")
        self.platform_log = platform_log
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, body: Any = None, *, timeout: float = 120.0) -> tuple[int, bytes, Any]:
        headers = {"Origin": self.base}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def json_req(self, method: str, path: str, body: Any = None, *, timeout: float = 120.0) -> tuple[int, Any, Any]:
        status, raw, headers = self.request(method, path, body, timeout=timeout)
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return status, parsed, headers

    def sign_in(self, email: str) -> dict[str, Any]:
        offset = self.platform_log.stat().st_size if self.platform_log.exists() else 0
        status, body, _ = self.json_req("POST", "/v1/auth/email/start", {"email": email})
        if status != 202:
            raise AssertionError(f"email/start failed: {status} {body}")
        pattern = re.compile(rf"sign-in link for {re.escape(email.lower())} .*token=([\w-]+)")
        deadline = time.monotonic() + 15.0
        token = None
        while time.monotonic() < deadline:
            with self.platform_log.open("rb") as fh:
                fh.seek(offset)
                text = fh.read().decode("utf-8", "replace")
            match = pattern.search(text)
            if match:
                token = match.group(1)
                break
            time.sleep(0.05)
        if not token:
            raise AssertionError(f"could not find login token for {email} in platform log")
        status, me, _ = self.json_req("POST", "/v1/auth/email/verify", {"token": token})
        if status != 200:
            raise AssertionError(f"email/verify failed: {status} {me}")
        return me


class ScriptedDevice:
    """Scripted provider speaking the real Coordinator agent WebSocket and artifact HTTP protocols."""

    def __init__(self, coordinator_base: str, provider_id: str, wallet_key: str, name: str):
        self.base = coordinator_base.rstrip("/")
        self.ws_url = self.base.replace("http://", "ws://") + "/agent/ws"
        self.provider_id = provider_id
        self.wallet_key = wallet_key
        self.name = name
        self.worker_acct = Account.create()
        self.worker_key = "0x" + self.worker_acct.key.hex()
        self.worker_addr = self.worker_acct.address.lower()
        self.upload_token: str | None = None
        self.ready = threading.Event()
        self.stop_event = threading.Event()
        self.errors: list[str] = []
        self.uploaded_weights: dict[str, bytes] = {}
        self.hold_finish_jobs: dict[str, threading.Event] = {}
        self.finish_gate: threading.Event | None = None  # optional gate applied to the next started run
        self.lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._seq = int(time.time() * 1000)
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"device-{name}")

    def start(self) -> None:
        self.thread.start()
        if not self.ready.wait(timeout=20):
            raise AssertionError(f"scripted device {self.name} did not connect (errors: {self.errors})")

    def stop(self) -> None:
        self.stop_event.set()
        if self.finish_gate is not None:
            self.finish_gate.set()
        with self.lock:
            for ev in self.hold_finish_jobs.values():
                ev.set()
        if self._loop is not None:
            self._loop.call_soon_threadsafe(lambda: None)
        self.thread.join(timeout=10)

    def _run(self) -> None:
        asyncio.run(self._main())

    def _sign_msg(self, msg_type: str, payload: dict[str, Any], *, job_id: str | None = None, fencing_token: int | None = None) -> dict[str, Any]:
        self._seq += 1
        message = {
            "v": 1,
            "seq": self._seq,
            "ts": datetime.now(timezone.utc).isoformat(),
            "type": msg_type,
            "payload": payload,
            "job_id": job_id,
            "fencing_token": fencing_token,
        }
        _, message["sig"] = sign_document(message, self.worker_key)
        return message

    def _download_artifact(self, digest: str, expected_bytes: int) -> bytes:
        req = urllib.request.Request(f"{self.base}/artifacts/{digest}", headers={"Authorization": f"Bearer {self.upload_token}"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
            data = resp.read()
        if len(data) != expected_bytes or sha256_hex(data) != digest:
            raise ValueError(f"artifact {digest} mismatch: len={len(data)} vs {expected_bytes}")
        return data

    def _upload_artifact(self, data: bytes) -> dict[str, Any]:
        digest = sha256_hex(data)
        req = urllib.request.Request(
            f"{self.base}/artifacts/{digest}",
            data=data,
            method="PUT",
            headers={"Authorization": f"Bearer {self.upload_token}", "Content-Type": "application/octet-stream", "Content-Length": str(len(data))},
        )
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"artifact upload failed: {resp.status}")
        return {"sha256": digest, "bytes": len(data)}

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            async with websockets.connect(self.ws_url, max_size=4 * 1024 * 1024) as ws:
                send_lock = asyncio.Lock()

                async def send(msg_type: str, payload: dict[str, Any], *, job_id: str | None = None, fencing_token: int | None = None) -> None:
                    async with send_lock:
                        await ws.send(json.dumps(self._sign_msg(msg_type, payload, job_id=job_id, fencing_token=fencing_token)))

                enroll_doc = {"kind": "gpuchain.enrollment.v1", "provider_id": self.provider_id, "worker_key": self.worker_addr}
                _, enroll_sig = sign_document(enroll_doc, self.wallet_key)
                await send(
                    "agent.hello",
                    {
                        "provider_id": self.provider_id,
                        "worker_key": self.worker_acct.address,
                        "enrollment_sig": enroll_sig,
                        "mode": "process",
                        "hardware": {"name": "Scripted Simulated GPU", "uuid": f"scripted-{self.provider_id}", "memory_total_mib": 6144, "compute_cap": "8.0", "driver": None},
                    },
                )

                async def heartbeat() -> None:
                    while not self.stop_event.is_set():
                        await asyncio.sleep(1.0)
                        if self.stop_event.is_set():
                            return
                        try:
                            await send("agent.heartbeat", {})
                        except Exception:
                            return

                async def handle_run(config: dict[str, Any]) -> None:
                    try:
                        job_id = config["job_id"]
                        token = config["fencing_token"]
                        spec = config["spec"]
                        total_steps = int(spec["total_logical_steps"])
                        dataset = spec["dataset"]
                        await asyncio.to_thread(self._download_artifact, dataset["sha256"], dataset["bytes"])
                        await send("run.started", {}, job_id=job_id, fencing_token=token)
                        await send("run.progress", {"step": 1, "total_steps": total_steps, "loss": 1.2, "steps_per_s": 20.0, "peak_mem_mib": 256}, job_id=job_id, fencing_token=token)

                        with self.lock:
                            gate = self.hold_finish_jobs.get(job_id) or self.finish_gate
                            if self.finish_gate is gate:
                                self.finish_gate = None
                        if gate is not None:
                            while not gate.is_set() and not self.stop_event.is_set():
                                await asyncio.sleep(0.1)
                        if self.stop_event.is_set():
                            return

                        trainable = f"scripted-trainable-weights:{job_id}:step-{total_steps}".encode("utf-8")
                        optimizer = f"scripted-optimizer-state:{job_id}:step-{total_steps}".encode("utf-8")
                        t_entry = await asyncio.to_thread(self._upload_artifact, trainable)
                        o_entry = await asyncio.to_thread(self._upload_artifact, optimizer)
                        with self.lock:
                            self.uploaded_weights[job_id] = trainable

                        manifest = {
                            "format": "GPCK/1",
                            "immutable_hash": document_hash(spec),
                            "fencing_token": token,
                            "logical_step": total_steps,
                            "parent_manifest_hash": None,
                            "signer": self.worker_addr,
                            "files": {
                                "trainable.safetensors": t_entry,
                                "optimizer.safetensors": o_entry,
                            },
                        }
                        _, sig = sign_document(manifest, self.worker_key)
                        await send("run.progress", {"step": total_steps, "total_steps": total_steps, "loss": 0.2, "steps_per_s": 20.0, "peak_mem_mib": 256}, job_id=job_id, fencing_token=token)
                        await send("checkpoint.uploaded", {"manifest": manifest, "signature": sig}, job_id=job_id, fencing_token=token)
                        await send("run.exited", {"reason": "FINISHED", "step": total_steps}, job_id=job_id, fencing_token=token)
                    except Exception as exc:
                        self.errors.append(f"run failed: {type(exc).__name__}: {exc}")

                hb_task = asyncio.create_task(heartbeat())
                try:
                    while not self.stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        kind, payload = msg.get("type"), msg.get("payload") or {}
                        if kind == "agent.welcome":
                            self.upload_token = payload["upload_token"]
                            self.ready.set()
                        elif kind == "cmd.probe":
                            spec = payload["config"]["spec"]
                            dataset = spec["dataset"]
                            try:
                                await asyncio.to_thread(self._download_artifact, dataset["sha256"], dataset["bytes"])
                                result = {"ok": True, "oom": False, "peak_mem_mib": 512, "steps_per_s": 20.0, "duration_s": 0.05}
                            except Exception as exc:
                                result = {"ok": False, "oom": False, "error": str(exc)}
                            await send("probe.result", {"request_id": payload["request_id"], "result": result})
                        elif kind == "cmd.start_run":
                            asyncio.create_task(handle_run(payload["config"]))
                        elif kind == "error":
                            self.errors.append(f"coordinator error: {payload}")
                finally:
                    hb_task.cancel()
        except Exception as exc:
            if not self.stop_event.is_set():
                self.errors.append(f"device loop error: {type(exc).__name__}: {exc}")


class ScriptedVerifier:
    """Scripted verifier speaking the real Coordinator verifier HTTP protocol with real EIP-191 signatures."""

    def __init__(self, coordinator_base: str, private_key: str, outcomes: dict[str, tuple[str, float, list[str]]], name: str):
        self.base = coordinator_base.rstrip("/")
        self.key = private_key
        self.address = Account.from_key(private_key).address
        self.outcomes = outcomes  # job_id -> (verdict, accuracy, reasons)
        self.name = name
        self.token: str | None = None
        self.stop_event = threading.Event()
        self.errors: list[str] = []
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"verifier-{name}")

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=10)

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return http_json(method, self.base + path, body, headers=headers, timeout=30.0)

    def _verify_blob(self, digest: str, expected_bytes: int) -> None:
        req = urllib.request.Request(f"{self.base}/artifacts/{digest}", headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
            data = resp.read()
        if len(data) != expected_bytes or sha256_hex(data) != digest:
            raise ValueError(f"verifier {self.name} saw bad blob {digest}")

    def _login(self) -> None:
        msg = {"kind": "gpuchain.verifier.session.v1", "address": self.address, "ts": int(time.time())}
        _, sig = sign_document(msg, self.key)
        status, body = self._call("POST", "/verifier/session", {"message": msg, "signature": sig})
        if status != 200 or not isinstance(body, dict) or not body.get("token"):
            raise RuntimeError(f"verifier login failed: {status} {body}")
        self.token = body["token"]

    def _build_report(self, task: dict[str, Any]) -> dict[str, Any]:
        job_id = task["job_id"]
        spec = task["spec"]
        policy = task["policy"]
        manifest = task["manifest"]
        verdict, accuracy, reasons = self.outcomes.get(job_id, ("PASS", 0.90, []))
        # Verify the real checkpoint artifacts and dataset are downloadable and match their hashes.
        for entry in manifest["files"].values():
            self._verify_blob(entry["sha256"], entry["bytes"])
        self._verify_blob(spec["dataset"]["sha256"], spec["dataset"]["bytes"])
        diff = accuracy - 0.50
        report = {
            "schema_version": 1,
            "job_id": job_id,
            "checkpoint_hash": task["checkpoint_hash"],
            "reference_checkpoint_hash": task["reference_hash"],
            "policy_hash": document_hash(policy),
            "eval_set_hash": policy["eval_set_hash"],
            "eval_version_hash": policy["eval_version_hash"],
            "is_final": task["is_final"],
            "n_examples": spec["dataset"]["test_rows"],
            "metrics": {"accuracy": accuracy, "score": accuracy, "metric": policy.get("metric", "accuracy")},
            "comparison": {
                "reference_accuracy": 0.50,
                "difference": diff,
                "ci_lower": diff - 0.05,
                "margin": policy["non_inferiority_margin"],
                "confidence": policy["confidence"],
                "resamples": policy["bootstrap_resamples"],
                "mcnemar_p": 0.05,
            },
            "base_comparison": {
                "reference_accuracy": 0.50,
                "difference": diff,
                "ci_lower": diff - 0.05,
                "margin": policy["non_inferiority_margin"],
                "confidence": policy["confidence"],
                "resamples": policy["bootstrap_resamples"],
            },
            "correctness_hash": sha256_hex(f"{job_id}:{self.name}:{verdict}".encode()),
            "checks": {"signature_valid": True, "lineage_valid": True, "no_nan_inf": True, "weights_changed": True},
            "verdict": verdict,
            "reasons": reasons,
            "device": "scripted-cpu",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        signer, _ = sign_document(report, self.key)
        with_signer = dict(report, signer=signer)
        _, sig = sign_document(with_signer, self.key)
        return dict(with_signer, signature=sig)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                if self.token is None:
                    self._login()
                status, task = self._call("POST", "/verifier/tasks/claim", {"address": self.address})
                if status == 401:
                    self.token = None
                    continue
                if status != 200 or not task:
                    time.sleep(0.15)
                    continue
                report = self._build_report(task)
                sub_status, sub_body = self._call("POST", "/verifier/evaluations", {"task_id": task["task_id"], "report": report})
                if sub_status not in (200, 202):
                    self.errors.append(f"submit failed: {sub_status} {sub_body}")
            except Exception as exc:
                if not self.stop_event.is_set():
                    self.errors.append(f"verifier {self.name} error: {type(exc).__name__}: {exc}")
                time.sleep(0.25)


class CustomerMoneyStory(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="ekido-customer-", ignore_cleanup_errors=True)
        cls.root = Path(cls.tmp.name)
        cls.platform_db = cls.root / "platform.db"
        cls.coordinator_db = cls.root / "coordinator.db"
        cls.platform_log_path = cls.root / "platform.log"
        cls.coordinator_log_path = cls.root / "coordinator.log"

        (cls.root / "platform_entry.py").write_text(PLATFORM_ENTRY, encoding="utf-8")
        (cls.root / "coordinator_entry.py").write_text(COORDINATOR_ENTRY, encoding="utf-8")

        cls.razorpay_key_id = "rzp_test_" + secrets.token_hex(6)
        cls.razorpay_key_secret = secrets.token_hex(16)
        cls.razorpay_webhook_secret = secrets.token_hex(16)
        cls.internal_token = secrets.token_hex(24)
        cls.platform_wrap_id = str(pyrage.x25519.Identity.generate())
        cls.coord_wrap_id = str(pyrage.x25519.Identity.generate())

        cls.gateway = FakeRazorpayServer(cls.razorpay_key_id, cls.razorpay_key_secret, cls.razorpay_webhook_secret)
        cls.platform_port = free_port()
        cls.coordinator_port = free_port()
        cls.platform_base = f"http://127.0.0.1:{cls.platform_port}"
        cls.coordinator_base = f"http://127.0.0.1:{cls.coordinator_port}"

        cls.verifier_keys = ["0x" + Account.create().key.hex(), "0x" + Account.create().key.hex()]
        cls.verifier_outcomes: dict[str, tuple[str, float, list[str]]] = {}
        cls.provider_wallet_key = "0x" + Account.create().key.hex()
        cls.provider_wallet_addr = Account.from_key(cls.provider_wallet_key).address

        cls.platform_proc: subprocess.Popen | None = None
        cls.platform_log_fh = None
        cls.coordinator_proc: subprocess.Popen | None = None
        cls.coordinator_log_fh = None
        cls.device: ScriptedDevice | None = None
        cls.verifiers: list[ScriptedVerifier] = []

        try:
            cls._start_coordinator()
            cls._start_platform()
            status, provider = http_json(
                "POST",
                f"{cls.coordinator_base}/providers",
                {
                    "name": "Secret-Provider-Alpha",
                    "wallet_address": cls.provider_wallet_addr,
                    "kind": "REAL",
                    "capacity_mib": 6144,
                    "price_per_step": "0.01",
                },
            )
            if status != 201:
                raise AssertionError(f"provider registration failed: {status} {provider}")
            cls.provider_id = provider["provider_id"]
            cls.device = ScriptedDevice(cls.coordinator_base, cls.provider_id, cls.provider_wallet_key, "alpha")
            cls.device.start()
            cls.wait_for(
                lambda: any(p["provider_id"] == cls.provider_id and p["status"] == "ONLINE" for p in http_json("GET", f"{cls.coordinator_base}/providers")[1]),
                "scripted provider online",
                timeout=20,
            )
            for idx, key in enumerate(cls.verifier_keys):
                v = ScriptedVerifier(cls.coordinator_base, key, cls.verifier_outcomes, f"v{idx}")
                v.start()
                cls.verifiers.append(v)
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        for v in cls.verifiers:
            v.stop()
        if cls.device is not None:
            cls.device.stop()
        cls._stop_platform()
        cls._stop_proc(cls.coordinator_proc)
        cls.coordinator_proc = None
        if cls.coordinator_log_fh is not None:
            cls.coordinator_log_fh.close()
            cls.coordinator_log_fh = None
        if cls.gateway is not None:
            cls.gateway.stop()
        for _ in range(20):
            try:
                shutil.rmtree(cls.tmp.name)
                break
            except FileNotFoundError:
                break
            except OSError:
                time.sleep(0.25)
        cls.tmp.cleanup()

    @classmethod
    def _stop_proc(cls, proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    @classmethod
    def _start_coordinator(cls) -> None:
        cls.coordinator_log_fh = open(cls.coordinator_log_path, "ab")
        env = {
            **os.environ,
            "PYTHONPATH": COORDINATOR_PYTHONPATH,
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "COORDINATOR_PORT": str(cls.coordinator_port),
            "DATABASE_URL": f"sqlite:///{cls.coordinator_db.as_posix()}",
            "ARTIFACT_DIR": str(cls.root / "artifacts"),
            "DEMO_MODE": "0",
            "JOB_KEY_WRAP": "local",
            "LOCAL_WRAP_IDENTITY": cls.coord_wrap_id,
            "VERIFIER_ADDRESSES": ",".join(Account.from_key(k).address for k in cls.verifier_keys),
            "VERIFIER_QUORUM": "2",
            "PLATFORM_URL": cls.platform_base,
            "PLATFORM_INTERNAL_TOKEN": cls.internal_token,
            "E2E_FIAT_SWEEP_SECONDS": "1.0",
        }
        cls.coordinator_proc = subprocess.Popen(
            [sys.executable, str(cls.root / "coordinator_entry.py")],
            env=env,
            stdout=cls.coordinator_log_fh,
            stderr=subprocess.STDOUT,
            cwd=cls.root,
        )
        cls.wait_for(lambda: http_json("GET", f"{cls.coordinator_base}/healthz", timeout=2)[1].get("status") == "ok", "coordinator start", timeout=45)

    @classmethod
    def _start_platform(cls) -> None:
        cls.platform_log_fh = open(cls.platform_log_path, "ab")
        env = {
            **os.environ,
            "PYTHONPATH": PLATFORM_PYTHONPATH,
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PLATFORM_PORT": str(cls.platform_port),
            "DATABASE_URL": f"sqlite:///{cls.platform_db.as_posix()}",
            "DATA_KEY_WRAP": "local",
            "LOCAL_WRAP_IDENTITY": cls.platform_wrap_id,
            "EMAIL_SENDER": "log",
            "SITE_URL": cls.platform_base,
            "CORS_ORIGINS": json.dumps([cls.platform_base]),
            "SESSION_COOKIE_SECURE": "false",
            "COORDINATOR_URL": cls.coordinator_base,
            "INTERNAL_TOKEN": cls.internal_token,
            "RAZORPAY_KEY_ID": cls.razorpay_key_id,
            "RAZORPAY_KEY_SECRET": cls.razorpay_key_secret,
            "RAZORPAY_WEBHOOK_SECRET": cls.razorpay_webhook_secret,
            "RAZORPAY_BASE_URL": cls.gateway.base_url,
            "SELLER_NAME": "Ekido Test Pvt Ltd",
            "INVOICE_TEST_MODE": "true",
        }
        cls.platform_proc = subprocess.Popen(
            [sys.executable, str(cls.root / "platform_entry.py")],
            env=env,
            stdout=cls.platform_log_fh,
            stderr=subprocess.STDOUT,
            cwd=cls.root,
        )
        cls.wait_for(lambda: http_json("GET", f"{cls.platform_base}/healthz", timeout=2)[1].get("ok") is True, "platform start", timeout=45)

    @classmethod
    def _stop_platform(cls) -> None:
        cls._stop_proc(cls.platform_proc)
        cls.platform_proc = None
        if cls.platform_log_fh is not None:
            cls.platform_log_fh.close()
            cls.platform_log_fh = None

    @classmethod
    def wait_for(cls, check, what: str, timeout: float = 45.0, interval: float = 0.15) -> None:
        deadline = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < deadline:
            try:
                if check():
                    return
            except Exception as exc:
                last = exc
            time.sleep(interval)
        plat_log = cls.platform_log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if cls.platform_log_path.exists() else ""
        coord_log = cls.coordinator_log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if cls.coordinator_log_path.exists() else ""
        coord_errors = "\n".join(line for line in coord_log.splitlines() if "/verifier/tasks/claim" not in line and '"GET", "status": 200' not in line)[-1500:]
        ver_errs = [e for v in cls.verifiers for e in v.errors]
        dev_errs = cls.device.errors if cls.device else []
        raise AssertionError(
            f"timed out waiting for {what} (last={last})\n"
            f"--- device errors: {dev_errs}\n"
            f"--- verifier errors: {ver_errs}\n"
            f"--- coordinator log (filtered):\n{coord_errors}\n"
            f"--- platform log:\n{plat_log}"
        )

    def read_platform_db(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        uri = f"file:{self.platform_db.as_posix()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            return conn.execute(sql, params).fetchall()

    def ledger_for(self, order_id: str) -> list[tuple[str, str, int]]:
        return self.read_platform_db(
            "SELECT kind, account, amount_paise FROM ledger_entries WHERE order_id = ? ORDER BY kind, account",
            (order_id,),
        )

    def new_customer_and_order(self, tag: str) -> dict[str, Any]:
        client = CustomerSession(self.platform_base, self.platform_log_path)
        email = f"{tag}-{secrets.token_hex(4)}@example.com"
        client.sign_in(email)
        status, org, _ = client.json_req("POST", "/v1/orgs", {"name": f"Team {tag}"})
        self.assertEqual(status, 201, org)
        org_id = org["org_id"]

        train, test = make_dataset_rows(tag)
        status, dataset, _ = client.json_req("POST", f"/v1/orgs/{org_id}/datasets", {"recipe_id": RECIPE_ID, "train": train, "test": test})
        self.assertEqual(status, 201, dataset)

        status, quote, _ = client.json_req("POST", f"/v1/orgs/{org_id}/quotes", {"dataset_id": dataset["dataset_id"]})
        self.assertEqual(status, 201, quote)

        status, order, _ = client.json_req("POST", f"/v1/quotes/{quote['quote_id']}/orders", {})
        self.assertEqual(status, 201, order)
        self.assertEqual(order["amount_paise"], quote["total_paise"])
        self.assertEqual(order["currency"], "INR")
        self.assertEqual(order["status"], "CREATED")

        payment = self.gateway.pay(order["gateway_order_id"])
        raw, sig = self.gateway.sign_webhook("payment.captured", payment)
        event_id = f"evt_{payment['id']}"
        return {
            "client": client,
            "email": email,
            "org_id": org_id,
            "dataset": dataset,
            "quote": quote,
            "order": order,
            "payment": payment,
            "webhook_raw": raw,
            "webhook_sig": sig,
            "webhook_event_id": event_id,
        }

    def pay_order(self, ctx: dict[str, Any]) -> None:
        status, body = self.gateway.deliver_webhook(self.platform_base, ctx["webhook_raw"], ctx["webhook_sig"], ctx["webhook_event_id"])
        self.assertEqual((status, body), (200, {"ok": True, "outcome": "held"}))
        status, ord_view, _ = ctx["client"].json_req("GET", f"/v1/orders/{ctx['order']['order_id']}")
        self.assertEqual((status, ord_view["status"]), (200, "HELD"))

    def coord_state(self, job_id: str) -> str:
        status, body = http_json("GET", f"{self.coordinator_base}/jobs/{job_id}", timeout=10)
        self.assertEqual(status, 200, body)
        return body["state"]

    def test_1_pass_settles_once_serves_model_and_invoice(self) -> None:
        ctx = self.new_customer_and_order("pass")
        self.pay_order(ctx)
        client, org_id, quote_id, order_id = ctx["client"], ctx["org_id"], ctx["quote"]["quote_id"], ctx["order"]["order_id"]

        status, started, _ = client.json_req("POST", f"/v1/orgs/{org_id}/jobs", {"quote_id": quote_id})
        self.assertEqual(status, 201, started)
        job_id = started["job_id"]
        self.assertEqual(started["order_id"], order_id)

        self.wait_for(lambda: self.coord_state(job_id) == "SETTLED", "pass job to settle", timeout=30)

        # Customer view shows passed + score + settled payment, without leaking device identity.
        status, view, _ = client.json_req("GET", f"/v1/jobs/{job_id}")
        self.assertEqual(status, 200, view)
        self.assertEqual(view["stage"], "passed")
        self.assertTrue(view["model_ready"])
        self.assertEqual(view["quality"]["passed"], True)
        self.assertAlmostEqual(view["quality"]["score"], 0.90, places=4)
        self.assertEqual(view["payment"]["status"], "SETTLED")
        self.assertEqual(view["payment"]["amount_paise"], ctx["quote"]["total_paise"])
        serialized = json.dumps(view)
        for secret in (self.provider_id, "Secret-Provider-Alpha", self.provider_wallet_addr.lower(), self.device.worker_addr):
            self.assertNotIn(secret.lower(), serialized.lower())

        # Model appears in /models and downloads as a valid zip holding the exact uploaded weights.
        status, models, _ = client.json_req("GET", f"/v1/orgs/{org_id}/models")
        self.assertEqual(status, 200, models)
        self.assertIn(job_id, [m["model_id"] for m in models])
        status, model_bytes, headers = client.request("GET", f"/v1/models/{job_id}/download")
        self.assertEqual(status, 200)
        self.assertIn("application/zip", headers.get("Content-Type", ""))
        with zipfile.ZipFile(io.BytesIO(model_bytes)) as archive:
            names = set(archive.namelist())
            self.assertTrue({"trainable.safetensors", "manifest.json", "workload.json", "README.txt", "prompt.json", "try_model.py"}.issubset(names))
            self.assertEqual(archive.read("trainable.safetensors"), self.device.uploaded_weights[job_id])

        # Money captured and settled exactly once, balanced to the paisa.
        q = ctx["quote"]
        entries = self.ledger_for(order_id)
        self.assertEqual(
            entries,
            [
                ("CAPTURE", "", q["total_paise"]),
                ("EKIDO_FEE", "", q["ekido_fee_paise"]),
                ("GST", "", q["gst_paise"]),
                ("PROVIDER_EARNING", self.provider_id, q["provider_budget_paise"]),
            ],
        )
        self.assertEqual(q["ekido_fee_paise"] + q["gst_paise"] + q["provider_budget_paise"], q["total_paise"])
        with self.gateway.lock:
            refunds_for_payment = [r for r in self.gateway.refund_calls if r[0] == ctx["payment"]["id"]]
        self.assertEqual(refunds_for_payment, [])

        # Invoice PDF exists and is issued once with a stable invoice number.
        status, pdf_1, h1 = client.request("GET", f"/v1/orgs/{org_id}/invoices/{order_id}")
        self.assertEqual(status, 200)
        self.assertIn("application/pdf", h1.get("Content-Type", ""))
        self.assertTrue(pdf_1.startswith(b"%PDF-"))
        self.assertIn(q["terms_hash"].encode("ascii"), pdf_1)
        status, pdf_2, h2 = client.request("GET", f"/v1/orgs/{org_id}/invoices/{order_id}")
        self.assertEqual(status, 200)
        self.assertEqual(h1.get("Content-Disposition"), h2.get("Content-Disposition"))
        self.assertEqual(pdf_1, pdf_2)
        invoice_rows = self.read_platform_db("SELECT number FROM invoice_records WHERE order_id = ?", (order_id,))
        self.assertEqual(len(invoice_rows), 1)

    def test_2_fail_refunds_once_and_hides_model(self) -> None:
        ctx = self.new_customer_and_order("fail")
        self.pay_order(ctx)
        client, org_id, quote_id, order_id = ctx["client"], ctx["org_id"], ctx["quote"]["quote_id"], ctx["order"]["order_id"]

        # Hold job completion just long enough to register the FAIL verdict outcome before verifiers see the task.
        gate = threading.Event()
        self.device.finish_gate = gate
        status, started, _ = client.json_req("POST", f"/v1/orgs/{org_id}/jobs", {"quote_id": quote_id})
        self.assertEqual(status, 201, started)
        job_id = started["job_id"]
        self.verifier_outcomes[job_id] = ("FAIL", 0.30, ["BELOW_ABSOLUTE_FLOOR"])
        gate.set()

        self.wait_for(lambda: self.coord_state(job_id) == "REFUNDED", "fail job to refund", timeout=30)

        # Full refund happened once at the fake gateway and in the Platform ledger.
        total = ctx["quote"]["total_paise"]
        with self.gateway.lock:
            refunds = [r for r in self.gateway.refund_calls if r[0] == ctx["payment"]["id"]]
            remote_payment = dict(self.gateway.payments[ctx["payment"]["id"]])
        self.assertEqual(len(refunds), 1, refunds)
        self.assertEqual(refunds[0][1], total)
        self.assertEqual((remote_payment["status"], remote_payment["amount_refunded"]), ("refunded", total))

        entries = self.ledger_for(order_id)
        self.assertEqual(entries, [("CAPTURE", "", total), ("REFUND", "", -total)])

        # Customer view says refunded, /models excludes it, download and invoice are refused.
        status, view, _ = client.json_req("GET", f"/v1/jobs/{job_id}")
        self.assertEqual(status, 200, view)
        self.assertEqual(view["stage"], "refunded")
        self.assertFalse(view["model_ready"])
        self.assertEqual(view["quality"]["passed"], False)
        self.assertAlmostEqual(view["quality"]["score"], 0.30, places=4)
        self.assertEqual(view["payment"]["status"], "REFUNDED")

        status, models, _ = client.json_req("GET", f"/v1/orgs/{org_id}/models")
        self.assertEqual(status, 200)
        self.assertNotIn(job_id, [m["model_id"] for m in models])

        status, dl_body, _ = client.json_req("GET", f"/v1/models/{job_id}/download")
        self.assertEqual(status, 409, dl_body)

        status, inv_body, _ = client.json_req("GET", f"/v1/orgs/{org_id}/invoices/{order_id}")
        self.assertEqual(status, 409, inv_body)

    def test_3_duplicate_webhook_and_double_start_make_one_payment_and_one_job(self) -> None:
        ctx = self.new_customer_and_order("dup")
        client, org_id, quote_id, order_id = ctx["client"], ctx["org_id"], ctx["quote"]["quote_id"], ctx["order"]["order_id"]

        # Same signed webhook delivered three times.
        outcomes = []
        for _ in range(3):
            status, body = self.gateway.deliver_webhook(self.platform_base, ctx["webhook_raw"], ctx["webhook_sig"], ctx["webhook_event_id"])
            self.assertEqual(status, 200, body)
            outcomes.append(body["outcome"])
        self.assertEqual(outcomes, ["held", "duplicate", "duplicate"])

        with self.gateway.lock:
            fetches = [pid for pid in self.gateway.fetch_calls if pid == ctx["payment"]["id"]]
        self.assertEqual(len(fetches), 1, fetches)
        self.assertEqual(self.ledger_for(order_id), [("CAPTURE", "", ctx["quote"]["total_paise"])])
        event_rows = self.read_platform_db("SELECT outcome FROM webhook_events WHERE event_id = ?", (ctx["webhook_event_id"],))
        self.assertEqual(len(event_rows), 1)

        # "Start the job" pressed twice.
        jobs_before = {j["job_id"] for j in http_json("GET", f"{self.coordinator_base}/jobs?limit=100")[1]}
        s1, b1, _ = client.json_req("POST", f"/v1/orgs/{org_id}/jobs", {"quote_id": quote_id})
        self.assertEqual(s1, 201, b1)
        job_id = b1["job_id"]

        s2, b2, _ = client.json_req("POST", f"/v1/orgs/{org_id}/jobs", {"quote_id": quote_id})
        self.assertEqual(s2, 409, b2)
        self.assertEqual(b2.get("error"), "ALREADY_STARTED")

        jobs_after = {j["job_id"] for j in http_json("GET", f"{self.coordinator_base}/jobs?limit=100")[1]}
        self.assertEqual(jobs_after - jobs_before, {job_id})
        owners = self.read_platform_db("SELECT job_id FROM job_owners WHERE org_id = ?", (org_id,))
        self.assertEqual(owners, [(job_id,)])

        # Job finishes and settles once.
        self.wait_for(lambda: self.coord_state(job_id) == "SETTLED", "deduped job to settle", timeout=30)
        q = ctx["quote"]
        self.assertEqual(
            self.ledger_for(order_id),
            [
                ("CAPTURE", "", q["total_paise"]),
                ("EKIDO_FEE", "", q["ekido_fee_paise"]),
                ("GST", "", q["gst_paise"]),
                ("PROVIDER_EARNING", self.provider_id, q["provider_budget_paise"]),
            ],
        )

    def test_4_platform_down_when_job_finishes_settles_once_when_back(self) -> None:
        ctx = self.new_customer_and_order("outage")
        self.pay_order(ctx)
        client, org_id, quote_id, order_id = ctx["client"], ctx["org_id"], ctx["quote"]["quote_id"], ctx["order"]["order_id"]

        gate = threading.Event()
        self.device.finish_gate = gate
        status, started, _ = client.json_req("POST", f"/v1/orgs/{org_id}/jobs", {"quote_id": quote_id})
        self.assertEqual(status, 201, started)
        job_id = started["job_id"]

        self.wait_for(lambda: self.coord_state(job_id) == "RUNNING", "job running before platform outage", timeout=20)
        try:
            self._stop_platform()
            gate.set()
            # Coordinator finishes and checks the job while Platform is unreachable.
            self.wait_for(lambda: self.coord_state(job_id) == "COMPLETED", "job to reach COMPLETED while platform down", timeout=30)
            self.assertEqual(self.coord_state(job_id), "COMPLETED")
            # Confirm Platform stayed down long enough for the immediate settlement callback to fail.
            time.sleep(0.5)
            self.assertEqual(self.coord_state(job_id), "COMPLETED")
        finally:
            if self.platform_proc is None:
                self._start_platform()

        # Once Platform is back, Coordinator's fiat sweeper retries and settles exactly once.
        self.wait_for(lambda: self.coord_state(job_id) == "SETTLED", "fiat sweep to settle after platform restart", timeout=30)
        # Wait through another sweep interval to confirm idempotency.
        time.sleep(1.5)
        q = ctx["quote"]
        self.assertEqual(
            self.ledger_for(order_id),
            [
                ("CAPTURE", "", q["total_paise"]),
                ("EKIDO_FEE", "", q["ekido_fee_paise"]),
                ("GST", "", q["gst_paise"]),
                ("PROVIDER_EARNING", self.provider_id, q["provider_budget_paise"]),
            ],
        )
        # Re-sign in (session lives in DB, so existing cookie should still work too).
        status, view, _ = client.json_req("GET", f"/v1/jobs/{job_id}")
        self.assertEqual(status, 200, view)
        self.assertEqual((view["stage"], view["payment"]["status"]), ("passed", "SETTLED"))

    def test_5_other_team_cannot_see_download_or_start(self) -> None:
        owner = self.new_customer_and_order("team-a")
        self.pay_order(owner)
        status, started, _ = owner["client"].json_req("POST", f"/v1/orgs/{owner['org_id']}/jobs", {"quote_id": owner["quote"]["quote_id"]})
        self.assertEqual(status, 201, started)
        job_id = started["job_id"]
        self.wait_for(lambda: self.coord_state(job_id) == "SETTLED", "owner job settled", timeout=30)

        # Sign in a completely separate person and team.
        other = CustomerSession(self.platform_base, self.platform_log_path)
        other.sign_in(f"team-b-{secrets.token_hex(4)}@example.com")
        status, other_org, _ = other.json_req("POST", "/v1/orgs", {"name": "Team B"})
        self.assertEqual(status, 201, other_org)
        other_org_id = other_org["org_id"]

        org_a = owner["org_id"]
        dataset_a = owner["dataset"]["dataset_id"]
        quote_a = owner["quote"]["quote_id"]
        order_a = owner["order"]["order_id"]

        # Cannot quote, order, view, list, download, invoice, or start anything belonging to Team A.
        self.assertEqual(other.json_req("POST", f"/v1/orgs/{other_org_id}/quotes", {"dataset_id": dataset_a})[0], 404)
        self.assertEqual(other.json_req("POST", f"/v1/quotes/{quote_a}/orders", {})[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/orders/{order_a}")[0], 404)
        self.assertEqual(other.json_req("POST", f"/v1/orgs/{org_a}/jobs", {"quote_id": quote_a})[0], 404)
        self.assertEqual(other.json_req("POST", f"/v1/orgs/{other_org_id}/jobs", {"order_id": order_a, "workload": {}, "policy": {}})[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/orgs/{org_a}/jobs")[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/jobs/{job_id}")[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/orgs/{org_a}/models")[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/models/{job_id}/download")[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/orgs/{org_a}/invoices/{order_a}")[0], 404)
        self.assertEqual(other.json_req("GET", f"/v1/orgs/{other_org_id}/invoices/{order_a}")[0], 404)
        # Starting Team A's quote under Team B's org finds no paid order for Team B (402 NOT_PAID, revealing nothing).
        s_cross, b_cross, _ = other.json_req("POST", f"/v1/orgs/{other_org_id}/jobs", {"quote_id": quote_a})
        self.assertEqual(s_cross, 402, b_cross)
        # Team B's own lists stay empty.
        self.assertEqual(other.json_req("GET", f"/v1/orgs/{other_org_id}/jobs")[1], [])
        self.assertEqual(other.json_req("GET", f"/v1/orgs/{other_org_id}/models")[1], [])

    def test_6_delete_my_data_erases_only_my_job(self) -> None:
        artifacts = self.root / "artifacts"
        quarantine = self.root / "artifacts-quarantine"

        def settled_job(tag: str) -> tuple[CustomerSession, str, Path]:
            ctx = self.new_customer_and_order(tag)
            self.pay_order(ctx)
            client = ctx["client"]
            status, started, _ = client.json_req("POST", f"/v1/orgs/{ctx['org_id']}/jobs", {"quote_id": ctx["quote"]["quote_id"]})
            self.assertEqual(status, 201, started)
            job_id = started["job_id"]
            self.wait_for(lambda: self.coord_state(job_id) == "SETTLED", f"{tag} job to settle", timeout=30)
            digest = ctx["dataset"]["sha256"]
            path = artifacts / digest[:2] / digest
            self.assertEqual(sha256_hex(path.read_bytes()), digest)
            return client, job_id, path

        client, job_id, train = settled_job("erase")
        _, _, other = settled_job("keep")
        self.assertNotEqual(train, other)
        # Leave a dated copy so the quarantine check exercises a real deletion.
        day = quarantine / "20250101"
        day.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(train, day / train.name)

        # Replay the original cookie even though DELETE clears it in the browser.
        headers = {"Cookie": "; ".join(f"{c.name}={c.value}" for c in client.jar)}
        status, me = http_json("GET", f"{self.platform_base}/v1/me", headers=headers)
        self.assertEqual(status, 200, me)
        status, body, _ = client.json_req("DELETE", "/v1/me")
        self.assertEqual(status, 202, body)
        self.assertEqual(body["status"], "SCHEDULED")

        env = {
            **os.environ,
            "PYTHONPATH": COORDINATOR_PYTHONPATH,
            "DATABASE_URL": f"sqlite:///{self.coordinator_db.as_posix()}",
            "PLATFORM_URL": self.platform_base,
            "INTERNAL_TOKEN": self.internal_token,
            "ARTIFACT_DIR": str(artifacts),
            "ARTIFACT_S3_BUCKET": "",
        }
        for expected_done in (1, 0):
            result = subprocess.run(
                [sys.executable, "-m", "ekido_coordinator.erasure_worker", "--once"],
                env=env, cwd=self.root, check=True, stdout=subprocess.PIPE, timeout=30,
            )
            self.assertFalse(train.exists(), train)
            self.assertEqual(list(quarantine.rglob(train.name)), [])
            self.assertEqual(sha256_hex(other.read_bytes()), other.name)
            rows = self.read_platform_db("SELECT status FROM deletion_requests WHERE user_id = ?", (me["user_id"],))
            self.assertEqual(rows, [("DONE",)])
            self.assertEqual(http_json("GET", f"{self.platform_base}/v1/me", headers=headers)[0], 401)
            self.assertEqual(http_json("GET", f"{self.coordinator_base}/jobs/{job_id}/model")[0], 410)
            self.assertEqual(json.loads(result.stdout), {"done": expected_done, "retry": 0, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
