"""The board's own message service: stores messages in Firestore and files in Cloud Storage.

It replaces ntfy.sh and speaks the small part of ntfy's API the board uses, so the page
and the Mac keep the same message format:

  POST /                     {"topic": ..., "message": ...}       send a message
  PUT  /<topic>              body = file, headers Filename, X-Message   send a file
  GET  /<t1,t2,...>/json?poll=1&since=all|<unix seconds>|<message id>   read messages
  GET  /file/<id>/<name>     download a file
  GET  /health

Who may do what:
  - Anyone with the page may send to the board's topic, and read the answers of a chat
    if they know its id (each chat's answers have their own topic: <topic>-c-<chat id>).
  - Only the Mac (header X-Board-Key) may read the board's topic, where every sender's
    questions arrive, and send answers.
Messages and files are deleted after 7 days (Firestore TTL, bucket lifecycle rule).
"""
import hmac
import json
import os
import re
import secrets
import string
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from google.cloud import firestore, storage

TOPIC = os.environ["BOARD_TOPIC"]
BOARD_KEY = os.environ["BOARD_KEY"].strip()
BUCKET = os.environ["BOARD_BUCKET"]
if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", TOPIC) or len(BOARD_KEY) < 24:
    raise SystemExit("BOARD_TOPIC must be 8-40 letters, digits, - or _, and BOARD_KEY at least 24 characters")

REPLY_RE = re.compile(re.escape(TOPIC) + r"-c-[A-Za-z0-9_-]{8,40}")
LEGACY_REPLY = TOPIC + "-replies"           # answers to copies of the old single-chat page
KEEP_SECONDS = 7 * 24 * 3600
MAX_BODY = 2 * 1024 * 1024                  # the page and the Mac send files in 1.9 MB pieces
MAX_MESSAGE = 4096                          # the same limit ntfy has; longer text goes as a file
MAX_TOPICS = 40
CACHE_SECONDS = 60
CORS = {"Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, PUT, OPTIONS",
        "Access-Control-Allow-Headers": "Filename, X-Message, X-Board-Key, Content-Type",
        "Access-Control-Max-Age": "86400"}

db = firestore.Client()
events = db.collection("events")
bucket = storage.Client().bucket(BUCKET)


def new_id() -> str:
    """Message ids sort by time: 13 digits of milliseconds, then 7 random letters."""
    return f"{time.time_ns() // 1_000_000:013d}" + "".join(secrets.choice(string.ascii_lowercase) for _ in range(7))


class Latest:
    """The newest message id per topic, as far as this instance knows.
    A check with nothing new then needs no database read. Entries are trusted for only
    60 seconds, in case another instance wrote in the meantime."""

    def __init__(self):
        self.lock = threading.Lock()
        self.known = {}                     # topic -> (newest id, when learned)

    def nothing_after(self, topics, since) -> bool:
        now = time.monotonic()
        with self.lock:
            return all(t in self.known and now - self.known[t][1] < CACHE_SECONDS and self.known[t][0] <= since
                       for t in topics)

    def learn(self, topic, newest):
        with self.lock:
            old = self.known.get(topic)
            fresh = old is not None and time.monotonic() - old[1] < CACHE_SECONDS
            self.known[topic] = (max(newest, old[0]) if fresh else newest, time.monotonic())

    def wrote(self, topic, event_id):
        with self.lock:
            self.known[topic] = (event_id, time.monotonic())


latest = Latest()


def since_to_id(since: str) -> str:
    if since in ("", "all"):
        return ""
    if since.isdigit() and len(since) <= 11:            # unix seconds
        return f"{int(since) * 1000:013d}"
    if re.fullmatch(r"\d{13}[a-z]{7}", since):          # a message id
        return since
    raise ValueError("bad since")


def public_event(doc: dict, base: str) -> dict:
    event = {"id": doc["id"], "time": doc["time"], "expires": doc["time"] + KEEP_SECONDS,
             "event": "message", "topic": doc["topic"], "message": doc.get("message", "")}
    if doc.get("file"):
        f = doc["file"]
        event["attachment"] = {"name": f["name"], "type": f.get("type", "application/octet-stream"),
                               "size": f["size"], "expires": event["expires"],
                               "url": f"{base}/file/{doc['id']}/{urllib.parse.quote(f['name'])}"}
    return event


class Relay(BaseHTTPRequestHandler):

    # ----------------------------------------------------------------- helpers
    def _reply(self, status, body=b"", ctype="application/json"):
        self.send_response(status)
        for key, value in CORS.items():
            self.send_header(key, value)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        for i in range(0, len(body), 65536):
            self.wfile.write(body[i:i + 65536])

    def _error(self, status, text):
        self._reply(status, json.dumps({"http": status, "error": text}).encode())

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return None
        return self.rfile.read(length)

    def _is_mac(self) -> bool:
        return hmac.compare_digest(self.headers.get("X-Board-Key", ""), BOARD_KEY)

    def _base(self) -> str:
        return "https://" + self.headers.get("Host", "")

    def _may_send(self, topic) -> bool:
        if topic == TOPIC:
            return True                                 # questions from the page
        return self._is_mac() and (REPLY_RE.fullmatch(topic) is not None or topic == LEGACY_REPLY)

    def _may_read(self, topic) -> bool:
        if REPLY_RE.fullmatch(topic):
            return True                                 # a chat's own answers: knowing the chat id is the key
        return topic == TOPIC and self._is_mac()

    def _store(self, topic, message, file=None, event_id=None):
        event_id, now = event_id or new_id(), int(time.time())
        doc = {"id": event_id, "topic": topic, "time": now, "message": message,
               "expire_at": datetime.fromtimestamp(now + KEEP_SECONDS, timezone.utc)}   # Firestore TTL deletes it
        if file:
            doc["file"] = file
        events.document(event_id).set(doc)
        latest.wrote(topic, event_id)
        return public_event(doc, self._base())

    # ----------------------------------------------------------------- routes
    def do_OPTIONS(self):
        self._reply(204)

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path not in ("", "/"):
            return self._error(404, "not found")
        body = self._body()
        if body is None:
            return self._error(413, "message too large")
        try:
            data = json.loads(body)
            topic, message = data.get("topic"), data.get("message")
        except Exception:
            return self._error(400, "bad message")
        if not isinstance(topic, str) or not isinstance(message, str):
            return self._error(400, "bad message")
        if not self._may_send(topic):
            return self._error(403, "not allowed")
        if len(message.encode("utf-8")) > MAX_MESSAGE:
            return self._error(413, "message too large; send long text as a file")
        self._reply(200, json.dumps(self._store(topic, message)).encode())

    def do_PUT(self):
        topic = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path.lstrip("/"))
        if not self._may_send(topic):
            return self._error(403, "not allowed")
        body = self._body()
        if body is None:
            return self._error(413, "file piece too large")
        name = re.sub(r"[^A-Za-z0-9._-]", "_", self.headers.get("Filename", "") or "file.bin")[:100] or "file.bin"
        message = self.headers.get("X-Message", "")
        if len(message.encode("utf-8")) > MAX_MESSAGE:
            return self._error(413, "message too large")
        event_id = new_id()                             # the file is stored under its message id
        blob = bucket.blob(f"{event_id}/{name}")
        ctype = (self.headers.get("Content-Type") or "application/octet-stream").split(";")[0][:100]
        blob.upload_from_string(body, content_type=ctype)
        file = {"name": name, "size": len(body), "type": ctype, "path": blob.name}
        self._reply(200, json.dumps(self._store(topic, message, file, event_id)).encode())

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == "/health":
            return self._reply(200, b'{"healthy":true}')
        if path.startswith("/file/"):
            return self._file(path[len("/file/"):])
        match = re.fullmatch(r"/([A-Za-z0-9_,-]+)/json", path)
        if not match:
            return self._error(404, "not found")
        topics = sorted(set(match.group(1).split(",")))
        if not 0 < len(topics) <= MAX_TOPICS or not all(self._may_read(t) for t in topics):
            return self._error(403, "not allowed")
        try:
            since = since_to_id(urllib.parse.parse_qs(parts.query).get("since", ["all"])[0])
        except ValueError:
            return self._error(400, "bad since")
        self._reply(200, self._read(topics, since), "application/x-ndjson")

    def _read(self, topics, since) -> bytes:
        if latest.nothing_after(topics, since):
            return b""
        found = []
        for i in range(0, len(topics), 30):            # Firestore takes at most 30 values in one "in"
            chunk = topics[i:i + 30]
            query = (events.where(filter=firestore.FieldFilter("topic", "in", chunk))
                     .where(filter=firestore.FieldFilter("id", ">", since))
                     .order_by("id").limit(500))
            found.extend(d.to_dict() for d in query.stream())
        found.sort(key=lambda d: d["id"])
        newest = {}
        for d in found:
            newest[d["topic"]] = d["id"]
        for t in topics:
            latest.learn(t, newest.get(t, since))
        base = self._base()
        return b"".join(json.dumps(public_event(d, base), ensure_ascii=False).encode("utf-8") + b"\n" for d in found)

    def _file(self, rest):
        event_id = rest.split("/", 1)[0]
        if not re.fullmatch(r"\d{13}[a-z]{7}", event_id):
            return self._error(404, "not found")
        snap = events.document(event_id).get()
        doc = snap.to_dict() if snap.exists else None
        if not doc or not doc.get("file"):
            return self._error(404, "not found")
        # Files of the board's topic are senders' uploads: only the Mac may download them.
        if doc["topic"] == TOPIC and not self._is_mac():
            return self._error(403, "not allowed")
        try:
            data = bucket.blob(doc["file"]["path"]).download_as_bytes()
        except Exception:
            return self._error(404, "file expired")
        self._reply(200, data, doc["file"].get("type") or "application/octet-stream")

    def log_message(self, fmt, *args):                  # status only, never contents or keys
        print(f"{self.command} {self.path.split('?')[0][:24]} {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("", port), Relay).serve_forever()
