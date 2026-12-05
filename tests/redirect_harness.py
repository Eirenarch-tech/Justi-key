"""Shared test harness: a raw listener that records every connection, and a
loopback server that answers every POST with a redirect. Used to prove that a
redirect target is never contacted."""
import http.server
import socket
import threading


def non_loopback_ip():
    """This machine's outward-facing address, or None if it has none."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") else ip


class Listener:
    """A raw TCP listener that records every connection and every byte."""

    def __init__(self, host):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self.received = b""
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.connections += 1
            conn.settimeout(0.2)
            try:
                self.received += conn.recv(65536)
            except OSError:
                pass
            conn.close()

    def close(self):
        self._stop = True
        self._thread.join(2)
        self.sock.close()


def redirecting_server(status, location_for):
    """A loopback http server that answers every POST with `status` + Location."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            seen.append(dict(self.headers))
            self.send_response(status)
            self.send_header("Location", location_for())
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(status)
            self.send_header("Location", location_for())
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen
