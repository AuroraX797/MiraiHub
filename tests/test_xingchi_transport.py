"""Offline transport contracts. Only the in-process HTTP server accepts requests."""
from __future__ import annotations

import gzip
import http.client
import io
import json
import ssl
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from admin.networking import upstream_http
from admin.platform.xingchi.core import client


@contextmanager
def _serve(monkeypatch, tls=None):
    state = SimpleNamespace(requests=[], response=(200, [], b'{"ok":true}'))
    finish = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            offered = {key.lower(): self.headers.get_all(key)
                       for key in ("Accept", "Accept-Encoding", "Content-Type")}
            state.requests.append((self.path, body, offered))
            if self.path.startswith("/redirect/"):
                self.send_response(int(self.path.rsplit("/", 1)[1]))
                self.send_header("Location", "/unexpected")
                self.end_headers()
                self.wfile.write(b"untrusted redirect body")
            elif self.path in ("/stream", "/chunked"):
                self.send_response(200)
                self.send_header("Content-Type", "Text/Event-Stream; charset=utf-8")
                self.send_header("rEtRy-AfTeR", "13")
                self.send_header("Set-Cookie", "private=synthetic")
                self.send_header("X-Internal", "synthetic")
                if self.path == "/chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"b\r\ndata: first\r\n" if self.path == "/chunked" else b"data: first")
                self.wfile.flush()
                # No newline or EOF until the client has consumed the first bytes.
                if finish.wait(5) and self.path == "/chunked":
                    self.wfile.write(b"2\r\n\n\n\r\n0\r\n\r\n")
            else:
                status, headers, data = state.response
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        if tls:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        scheme = "https" if tls else "http"
        monkeypatch.setattr(client, "BASE", f"{scheme}://127.0.0.1:{server.server_port}")
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            state.finish = finish
            yield state
        finally:
            finish.set()
            server.shutdown()
            worker.join()


@pytest.fixture
def upstream(monkeypatch):
    with _serve(monkeypatch) as state:
        yield state


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("method", ["get", "post", "stream"])
def test_no_follow_or_replay(upstream, status, method):
    path = f"/redirect/{status}"
    with pytest.raises(client.UpstreamError) as raised:
        if method == "get":
            client._get_json(path, "synthetic", timeout=2)
        elif method == "post":
            client.post_json(path, {}, "synthetic", timeout=2)
        else:
            client.open_stream(path, {}, "synthetic", timeout=2)
    assert [request[0] for request in upstream.requests] == [path]
    assert raised.value.status == status
    assert raised.value.body == ""
    assert raised.value.url == client.BASE + path


def test_stream_read1_and_close_do_not_affect_other_requests(upstream):
    body = {"input": [{"text": "中文 hello", "n": i} for i in range(128)]}
    expected = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    with client.open_stream("/stream", body, "synthetic", timeout=2) as response:
        assert dict(response.getheaders()) == {"Content-Type": "text/event-stream", "Retry-After": "13"}
        assert response.read1(65536) == b"data: first"
        assert client.post_json("/echo", body, "synthetic", timeout=2) == {"ok": True}
    assert response.closed
    assert upstream.requests == [
        ("/stream", expected, {"accept": ["text/event-stream"], "accept-encoding": ["identity"],
                               "content-type": ["application/json"]}),
        ("/echo", expected, {"accept": ["application/json"], "accept-encoding": ["gzip"],
                             "content-type": ["application/json"]}),
    ]
    assert len(expected) < len(json.dumps(body, ensure_ascii=False).encode())
    assert json.loads(expected) == body


@pytest.mark.parametrize("limit, read, expected", [(3, 180, 3), (10, 2, 2), (0, 20, 20)])
def test_verified_tls_and_split_timeout(monkeypatch, limit, read, expected):
    monkeypatch.setenv("ADMIN_UPSTREAM_CONNECT_TIMEOUT", str(limit))
    monkeypatch.setenv("ADMIN_UPSTREAM_TRUST_ENV", "1")
    monkeypatch.setattr(urllib.request, "getproxies", lambda: pytest.fail("inherited proxy"))
    observed = []
    sock = Mock()

    def connect(connection):
        observed.append((connection.timeout, connection._context))
        connection.sock = sock
        # The urllib handler would next write the request. Stop before any I/O.

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    sock.sendall.side_effect = OSError("synthetic end of connection")
    monkeypatch.setattr(client, "BASE", "https://127.0.0.1:1")
    with pytest.raises(urllib.error.URLError):
        client.open_stream("/stream", {}, "synthetic", timeout=read)
    context = upstream_http.ssl_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert observed == [(expected, context)]
    if limit:
        sock.settimeout.assert_called_once_with(read)
    sock.close.assert_called_once()


def _test_tls(subject):
    # Generate a disposable certificate with no dependency on the system trust store.
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test.invalid")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([subject]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "server.pem"
        path.write_bytes(pem + key.private_bytes(serialization.Encoding.PEM,
                                                 serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption()))
        context.load_cert_chain(path)
    return context, ssl.create_default_context(cadata=pem.decode("ascii"))


def test_real_tls_rejects_untrusted_certificate_and_wrong_hostname(monkeypatch):
    server, trusted = _test_tls(x509.DNSName("test.invalid"))
    with _serve(monkeypatch, server) as state:
        with pytest.raises(urllib.error.URLError) as untrusted:
            client._get_json("/", "synthetic", timeout=3)
        assert isinstance(untrusted.value.reason, ssl.SSLCertVerificationError)
        monkeypatch.setattr(upstream_http, "ssl_context", lambda: trusted)
        with pytest.raises(urllib.error.URLError) as mismatch:
            client._get_json("/", "synthetic", timeout=3)
        assert isinstance(mismatch.value.reason, ssl.SSLCertVerificationError)
        assert mismatch.value.reason.verify_code != untrusted.value.reason.verify_code
        assert not state.requests


def test_verified_https_gzip_json_and_identity_stream(monkeypatch):
    server, trusted = _test_tls(x509.IPAddress(ip_address("127.0.0.1")))
    monkeypatch.setattr(upstream_http, "ssl_context", lambda: trusted)
    with _serve(monkeypatch, server) as state:
        data = gzip.compress('{"value":"中文"}'.encode())
        state.response = (200, [("Content-Type", "application/example+json; charset=utf-8"),
                                ("Content-Encoding", "GZip"), ("Content-Length", str(len(data)))], data)
        assert client._get_json("/models", "synthetic", timeout=3) == {"value": "中文"}
        assert state.requests[0] == ("/models", b"", {"accept": ["application/json"],
                                                     "accept-encoding": ["gzip"], "content-type": None})
        assert client.post_json("/post", {}, "synthetic", timeout=3) == {"value": "中文"}
        with client.open_stream("/chunked", {}, "synthetic", timeout=3) as response:
            assert response.chunked
            assert response.getheader("Transfer-Encoding") is None
            assert response.fp.raw._sock is not None
            assert response.read1(65536) == b"data: first"
            state.finish.set()
            assert response.read1(65536) == b"\n\n"
            assert response.read1(65536) == b""
        assert response.closed


@pytest.mark.parametrize("media", ["application/json", "APPLICATION/JSON; charset=UTF-8",
                                  "application/problem+json", None])
def test_stream_json_fallback_preserves_bytes(upstream, media):
    data = b'{"ok":true}'
    headers = [("Content-Type", media)] if media else []
    upstream.response = (200, headers + [("Content-Length", str(len(data)))], data)
    with client.open_stream("/fallback", {}, "synthetic", timeout=2) as response:
        assert response.getheader("Content-Type") == ("application/json" if media else None)
        assert response.read() == data


def test_unexpected_gzip_stream_is_rejected_without_retry(upstream):
    data = gzip.compress(b"data: hidden\n\n")
    upstream.response = (200, [("Content-Type", "text/event-stream"), ("Content-Encoding", "gzip")], data)
    with pytest.raises(client.UpstreamError) as raised:
        client.open_stream("/compressed-stream", {}, "synthetic", timeout=2)
    assert raised.value.status == 502 and raised.value.body == ""
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("failure, expected", [(TimeoutError, 504), (ConnectionResetError, 502)])
def test_json_read_failure_closes_response_without_exposing_details(monkeypatch, failure, expected):
    class Response(io.BytesIO):
        headers = {}

        def read(self, n=-1):
            raise failure("synthetic-private")

    response = Response()
    monkeypatch.setattr(client, "_open", lambda *args, **kwargs: response)
    with pytest.raises(client.UpstreamError) as raised:
        client.post_json("/post", {}, "synthetic")
    assert response.closed
    assert raised.value.status == expected and raised.value.body == ""
    assert "synthetic-private" not in str(raised.value)


@pytest.mark.parametrize("case", ["ok", "too_long", "declared_large", "short", "timeout", "chunk"])
def test_bounded_error_read_and_close(monkeypatch, case):
    data = b'{"error":{"code":"synthetic"}}'

    class Response(io.BytesIO):
        length = {"declared_large": 2**30, "short": len(data) + 9}.get(case)

        def read(self, n=-1):
            assert case != "declared_large"
            assert n == 65537
            if case == "timeout":
                raise TimeoutError
            if case == "chunk":
                raise http.client.IncompleteRead(data)
            return super().read(n)

    response = Response(data if case != "too_long" else b"x" * 65537)
    error = urllib.error.HTTPError("synthetic", 429, "", {"Retry-After": "7"}, response)
    opener = Mock()
    opener.open.side_effect = error
    monkeypatch.setattr(client, "_opener", lambda proxy: opener)
    with pytest.raises(client.UpstreamError) as raised:
        client.open_stream("/stream", {}, "synthetic")
    assert raised.value.status == 429 and raised.value.retry_after == "7"
    assert raised.value.body == (data.decode() if case == "ok" else "")
    assert raised.value.body_incomplete == (case != "ok")
    assert response.closed
    opener.open.assert_called_once()


@pytest.mark.parametrize("headers, data", [
    ([("Content-Type", "text/html")], b'{"invalid":"private"}'),
    ([("Content-Type", "application/json")], b'{"invalid":"private"'),
    ([("Content-Length", "20")], b'{"x":1}'),
    ([("Content-Encoding", "br")], b'{"x":1}'),
    ([("Content-Encoding", "gzip"), ("Content-Encoding", "identity")], gzip.compress(b"{}")),
    ([("Content-Encoding", "gzip")], gzip.compress(b"{}")[:-1]),
    ([("Content-Encoding", "gzip")], gzip.compress(b"{}") + b"private"),
    ([("Content-Encoding", "gzip")], gzip.compress(b'{"x":"' + b"x" * 1024 + b'"}')),
])
def test_invalid_json_response_fails_closed(upstream, monkeypatch, headers, data):
    monkeypatch.setattr(client, "_MAX_JSON_BYTES", 512)
    upstream.response = (200, headers, data)
    with pytest.raises(client.UpstreamError) as raised:
        client._get_json("/bad", "synthetic", timeout=2)
    assert raised.value.status == 502 and raised.value.body == ""
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("headers", [
    [("Content-Type", "text/html")],
    [("Content-Encoding", "gzip")],
    [("Content-Encoding", "deflate")],
    [("Content-Type", "text/event-stream"), ("Content-Type", "text/html")],
])
def test_unusable_stream_closed_before_read(monkeypatch, headers):
    response = Mock(headers=http.client.HTTPMessage())
    for name, value in headers:
        response.headers[name] = value
    monkeypatch.setattr(client, "_open", lambda *a, **kw: response)
    with pytest.raises(client.UpstreamError) as raised:
        client.open_stream("/stream", {}, "synthetic")
    assert raised.value.status == 502 and raised.value.body == ""
    response.read.assert_not_called()
    response.read1.assert_not_called()
    response.close.assert_called_once()


@pytest.mark.parametrize("values, expected", [
    (["7"], "7"), (["0"], "0"), (["Sun, 06 Nov 1994 08:49:37 GMT"], "Sun, 06 Nov 1994 08:49:37 GMT"),
    (["Sun Nov  6 08:49:37 1994"], "Sun, 06 Nov 1994 08:49:37 GMT"),
    (["Sunday, 06-Nov-94 08:49:37 GMT"], "Sun, 06 Nov 1994 08:49:37 GMT"),
    (["1", "2"], None), (["1" * 129], None), (["invalid"], None),
])
def test_gzip_http_error_preserves_only_retry_hint(upstream, values, expected):
    data = gzip.compress(b'{"error":{"code":"private"}}')
    headers = [("Content-Encoding", "gzip"), ("Set-Cookie", "private=synthetic")]
    upstream.response = (429, headers + [("retry-AFTER", value) for value in values], data)
    with pytest.raises(client.UpstreamError) as raised:
        client.open_stream("/limited", {}, "synthetic", timeout=2)
    error = raised.value
    assert error.status == 429 and error.retry_after == expected
    assert error.json() == {"error": {"code": "private"}} and not error.body_incomplete
    assert "private" not in str(error) and not hasattr(error, "headers")


def test_corrupt_or_oversized_compressed_error_is_not_an_empty_503(upstream):
    for data in (b"invalid", gzip.compress(b"x" * 65537)):
        upstream.response = (503, [("Content-Encoding", "gzip"), ("Retry-After", "2")], data)
        with pytest.raises(client.UpstreamError) as raised:
            client._get_json("/error", "synthetic", timeout=2)
        assert raised.value.status == 503 and raised.value.retry_after == "2"
        assert raised.value.body_incomplete and raised.value.body == ""
