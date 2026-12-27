"""Serve invented JSON replies to the installed downloader over local HTTPS."""

import json
import os
import select
import shutil
import socket
import ssl
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass


class Origin(Handler):
    def do_GET(self):
        self.server.calls.append(self.path)
        if self.headers.get("Host") != "localhost" or self.path not in self.server.replies:
            self.send_error(404)
            return
        status, data = self.server.replies[self.path]
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


class Proxy(Handler):
    def do_CONNECT(self):
        self.close_connection = True
        if self.path != "localhost:443":
            self.send_error(403)
            return
        # The downloader requires HTTPS on port 443. Forward only to our own listener.
        with socket.create_connection(self.server.origin, timeout=self.timeout) as peer:
            self.send_response_only(200, "Connection Established")
            self.end_headers()
            links = {peer: self.connection, self.connection: peer}
            while True:
                readable, _, _ = select.select(list(links), [], [], self.timeout)
                if not readable:
                    return
                for source in readable:
                    data = source.recv(16384)
                    if not data:
                        return
                    links[source].sendall(data)


def certificates(folder):
    binary = shutil.which("openssl")
    if not binary and os.name == "nt" and (git := shutil.which("git")):
        # Git for Windows can put only its cmd directory on PATH.
        root = Path(git).resolve().parent.parent
        for tree in ("mingw64", "usr"):
            if binary := shutil.which("openssl", path=str(root / tree / "bin")):
                break
    if not binary:
        raise RuntimeError("The local HTTPS trial requires OpenSSL on PATH or Git for Windows.")

    def openssl(*args):
        subprocess.run(
            [binary, *args], cwd=folder, timeout=10, check=True,
            env={**os.environ, "RANDFILE": str(folder / ".rnd")},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        )

    # Use a config file: the openssl supplied with macOS need not support -addext.
    (folder / "test.cnf").write_text(
        "[req]\ndistinguished_name=dn\n[dn]\n"
        "[root]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n"
        "[leaf]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
        "extendedKeyUsage=serverAuth\n",
        encoding="ascii",
    )
    req = ["req", "-config", "test.cnf", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256"]
    openssl(*req, "-x509", "-days", "1", "-extensions", "root", "-subj", "/CN=Test root",
            "-keyout", "root.key", "-out", "root.pem")
    openssl(*req, "-subj", "/CN=localhost", "-keyout", "leaf.key", "-out", "leaf.csr")
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "root.pem", "-CAkey", "root.key",
            "-days", "1", "-sha256", "-set_serial", "2", "-extfile", "test.cnf",
            "-extensions", "leaf", "-out", "leaf.pem")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(folder / "leaf.pem", folder / "leaf.key")
    return tls


@contextmanager
def running(listener):
    thread = Thread(target=listener.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        listener.shutdown()
        thread.join()


@contextmanager
def server(replies):
    """Capture GET paths while routing the installed client's requests over loopback."""
    bind = ("127.0.0.1", 0)
    with (
        TemporaryDirectory() as tmp,
        TCPServer(bind, Origin) as origin,
        TCPServer(bind, Proxy) as proxy,
    ):
        folder = Path(tmp).resolve()
        tls = certificates(folder)
        # Defer the handshake until the handler has set its socket timeout.
        origin.socket = tls.wrap_socket(
            origin.socket, server_side=True, do_handshake_on_connect=False
        )
        origin.calls = []
        origin.replies = replies
        proxy.origin = origin.server_address
        certs = {"SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"}
        env = {
            k: v for k, v in os.environ.items()
            if not k.upper().endswith("_PROXY") and k.upper() not in certs
        }
        env["HTTPS_PROXY"] = f"http://127.0.0.1:{proxy.server_address[1]}"
        env["SSL_CERT_FILE"] = str(folder / "root.pem")
        with patch.dict(os.environ, env, clear=True), running(origin), running(proxy):
            yield origin.calls
