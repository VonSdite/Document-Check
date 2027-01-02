"""本地 HTTP 和 HTTPS 提供商与流式推理演示。证书和私钥仅供隔离测试。"""

import argparse
import ipaddress
import json
import os
import secrets
import ssl
import tempfile
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _certificate(folder: Path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Local model fixture")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = folder / "demo.pem"
    private = folder / "demo.key"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(pem, private)
    return pem, tls


class DemoService:
    def __init__(self):
        self.sessions = {}
        self.calls = []
        self.barrier = None
        self.waiting = threading.Event()
        self.release = threading.Event()
        self.responses = {}
        self.lock = threading.Lock()
        self.expire = set()
        self.ttl = 3600

    def requests(self, path):
        return [body for target, body in self.calls if target == path]

    def handle(self, path, headers, payload):
        with self.lock:
            self.calls.append((path, payload))
        if path == "/session":
            account = payload["account"]
            if payload["password"] == "wrong":
                return 401, {
                    "error": {
                        "code": "BAD_PASSWORD",
                        "message": "password=wrong private-response",
                    }
                }
            token = "private-token-" + secrets.token_hex(12)
            self.sessions[token] = account
            return 200, {
                "access_token": token,
                "ttl": self.ttl,
                "route": payload["region"],
            }
        if path == "/workspaces":
            return 200, ["workspace-vision"]
        if path == "/warmup":
            return 200, {"ok": True}
        if path == "/v1/models":
            return 200, {"data": [{"id": "compatible"}]}
        if path in ("/catalog", "/chat/east", "/chat/west"):
            token = headers.get("X-Session")
            account = self.sessions.get(token)
            if account is None or token in self.expire:
                return 401, {
                    "error": {"code": "SESSION_STALE", "message": "private-response"}
                }
            if path == "/catalog":
                if account == "empty":
                    return 200, {"groups": []}
                if account == "offline":
                    return 503, {"error": "private-response"}
                if account == "slow":
                    self.waiting.set()
                    self.release.wait(10)
                return 200, {
                    "groups": [
                        {
                            "routes": [
                                {
                                    "ids": ["vision-a", "vision-b"],
                                    "allowed": True,
                                    "title": "图文模型",
                                    "vision": True,
                                    "context": 8192,
                                    "input": 6144,
                                    "output": 2048,
                                    "efforts": ["low", "high"],
                                    "disable": True,
                                },
                                {
                                    "ids": ["text-only"],
                                    "allowed": True,
                                    "vision": False,
                                    "efforts": [],
                                    "disable": False,
                                },
                                {"ids": ["vision-a"], "allowed": True},
                                {"ids": ["hidden"], "allowed": False},
                            ]
                        }
                    ]
                }
            if payload.get("routing") != [headers["X-Region"]]:
                return 400, {"error": "routing mismatch"}
        if path not in (
            "/workspace/chat",
            "/chat/east",
            "/chat/west",
            "/v1/chat/completions",
        ):
            return 404, {"error": {"message": "private-response"}}
        model = payload["model"]
        if model == "forbidden":
            return 403, {"error": {"message": "private-response"}}
        if model == "busy":
            return 429, {"error": {"message": "private-response"}}
        if model == "missing":
            return 404, {"error": {"message": "private-response"}}
        if model == "redirect":
            return 307, {"error": "private-response"}
        if (
            model == "expired"
            or model == "expire-once"
            and sum(body.get("model") == model for _, body in self.calls) == 1
        ):
            return 401, {
                "error": {"code": "SESSION_STALE", "message": "private-response"}
            }
        if model == "wait":
            self.waiting.set()
            self.release.wait(10)
        if not payload.get("stream"):
            return 200, {"choices": [{"message": {"content": "OK"}}]}
        if model == "blank":
            return 200, [{"choices": [{"delta": {"content": ""}}]}]
        if model == "bad-login":
            return 200, [
                {
                    "error": {
                        "code": "INVALID_CREDENTIALS",
                        "message": "private-response",
                    }
                }
            ]
        if (
            model == "token-expired"
            and sum(body.get("model") == model for _, body in self.calls) == 1
        ):
            return 200, [{"error": {"message": "Access token has expired"}}]
        if model == "partial-expired":
            return 200, [
                {"choices": [{"delta": {"content": "partial"}}]},
                {"error": {"code": "SESSION_STALE"}},
            ]
        if model == "thinking" and payload.get("enable_thinking") is not False:
            return 200, [{"choices": [{"delta": {"reasoning": "分析"}}]}]
        result = self.responses.get(model, '{"summary":"演示检查通过","items":[]}')
        if callable(result):
            result = result(payload)
        return 200, [
            {"choices": [{"delta": {"content": result[:3]}}]},
            {"choices": [{"delta": {"content": result[3:]}, "finish_reason": "stop"}]},
        ]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        status, data = self.server.service.handle(
            self.path, self.headers, json.loads(body) if body else {}
        )
        stream = isinstance(data, list) and self.path != "/workspaces"
        if stream:
            text = "".join(
                f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in data
            )
            content = (text + "data: [DONE]\n\n").encode()
        else:
            content = json.dumps(data, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/redirect-target")
            self.send_header(
                "Content-Type", "text/event-stream" if stream else "application/json"
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except (ConnectionError, ssl.SSLError):
            pass

    do_GET = do_POST


@contextmanager
def demo_server(folder: Path | None, port=0):
    with ThreadingHTTPServer(("127.0.0.1", port), _Handler) as server:
        env = {"NO_PROXY": "127.0.0.1,localhost"}
        scheme = "http"
        if folder is not None:
            folder.mkdir(parents=True, exist_ok=True)
            pem, tls = _certificate(folder)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            env["REQUESTS_CA_BUNDLE"] = str(pem)
            scheme = "https"
        server.service = DemoService()
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        worker.start()
        env["DOCUMENTCHECK_DEMO_ORIGIN"] = f"{scheme}://127.0.0.1:{server.server_port}"
        with patch.dict(os.environ, env):
            try:
                yield server.service
            finally:
                server.service.release.set()
                server.shutdown()
                worker.join(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9347)
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[2] / "tmp"
    root.mkdir(exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=root) as folder,
        demo_server(Path(folder), options.port),
    ):
        print("演示地址", os.environ["DOCUMENTCHECK_DEMO_ORIGIN"])
        print("演示证书", os.environ["REQUESTS_CA_BUNDLE"], flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
