"""Forwards the board page's messages to ntfy.sh from a server.

ntfy.sh stopped accepting messages sent by web pages (blog.ntfy.sh, Dec 16, 2026) and
recommends publishing from a backend instead. This relay accepts only the board's own
topic, so it can't be used to send anything else through ntfy.sh.
"""
import json
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NTFY = "https://ntfy.sh"
TOPIC = os.environ["BOARD_TOPIC"]
if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", TOPIC):
    raise SystemExit("BOARD_TOPIC must be 8-40 letters, digits, - or _")
# Our ntfy.sh account's access token. Signed-in requests count against our account's
# daily quota instead of the Cloud Run IP's, which other Google Cloud customers share.
TOKEN = os.environ.get("NTFY_TOKEN", "").strip()
MAX_BODY = 2 * 1024 * 1024          # file pieces are 1.9 MB; ntfy.sh takes at most 2 MB
PASS_HEADERS = ("Filename", "X-Message")
CORS = {"Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, PUT, OPTIONS",
        "Access-Control-Allow-Headers": "Filename, X-Message, Content-Type",
        "Access-Control-Max-Age": "86400"}


class Relay(BaseHTTPRequestHandler):
    def _reply(self, status, body=b"", ctype="application/json"):
        self.send_response(status)
        for key, value in CORS.items():
            self.send_header(key, value)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status, text):
        self._reply(status, json.dumps({"http": status, "error": text}).encode())

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return None
        return self.rfile.read(length)

    def _forward(self, method, url, body, headers):
        if TOKEN:
            headers = {**headers, "Authorization": f"Bearer {TOKEN}"}
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as res:
                status, data = res.status, res.read()
        except urllib.error.HTTPError as err:   # pass ntfy's own error (429, 413...) to the page
            status, data = err.code, err.read()
        except Exception:
            return self._error(502, "relay could not reach ntfy.sh")
        self._reply(status, data)

    def do_OPTIONS(self):
        self._reply(204)

    def do_GET(self):
        if self.path == "/health":
            self._reply(200, b'{"healthy":true}')
        else:
            self._error(404, "not found")

    def do_POST(self):                          # short message: {"topic": ..., "message": ...}
        if self.path not in ("", "/"):
            return self._error(404, "not found")
        body = self._body()
        if body is None:
            return self._error(413, "message too large")
        try:
            topic = json.loads(body).get("topic")
        except Exception:
            return self._error(400, "bad message")
        if topic != TOPIC:
            return self._error(403, "topic not allowed")
        self._forward("POST", NTFY, body, {"Content-Type": "application/json"})

    def do_PUT(self):                           # long message or file piece, sent as attachment
        if self.path != "/" + TOPIC:
            return self._error(403, "topic not allowed")
        body = self._body()
        if body is None:
            return self._error(413, "file piece too large")
        headers = {k: self.headers[k] for k in PASS_HEADERS if self.headers.get(k)}
        self._forward("PUT", f"{NTFY}/{TOPIC}", body, headers)

    def log_message(self, fmt, *args):          # log status only, never message contents
        print(f"{self.command} {self.path.split('?')[0][:20]} {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("", port), Relay).serve_forever()
