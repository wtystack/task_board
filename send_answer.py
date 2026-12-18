#!/usr/bin/env python3
"""Publish answers to the chat pages through the board's server (relay/).

Run directly to resend the latest answer of one chat:
    python3 send_answer.py <chat-id>
"""
import json
import sys
import time
import urllib.request

from board_config import AUTH, CHUNK_BYTES, CONV_DIR, ID_RE, LEGACY_REPLY_TOPIC, SERVER, SSL_CTX, reply_topic

INLINE_LIMIT = 3800  # the server takes plain messages up to 4096 bytes; bigger text goes as a file


def _send(request: urllib.request.Request) -> None:
    for key, value in AUTH.items():
        request.add_header(key, value)
    with urllib.request.urlopen(request, timeout=30, context=SSL_CTX) as response:
        if json.load(response).get("event") != "message":
            raise ValueError("the server did not confirm the message.")


def publish(topic: str, meta: dict, text=None) -> None:
    """Send meta (plus text) as one message; large text becomes an attachment."""
    body = json.dumps(meta if text is None else dict(meta, text=text), ensure_ascii=False)
    if len(body.encode("utf-8")) <= INLINE_LIMIT:
        payload = json.dumps({"topic": topic, "message": body}, ensure_ascii=False)
        _send(urllib.request.Request(SERVER, data=payload.encode("utf-8"),
                                     headers={"Content-Type": "application/json"}))
        return
    _send(urllib.request.Request(
        f"{SERVER}/{topic}", data=text.encode("utf-8"), method="PUT",
        headers={"Filename": "answer.txt", "Content-Type": "text/plain; charset=utf-8",
                 "X-Message": json.dumps(meta, ensure_ascii=True)},
    ))


def publish_with_retry(topic: str, meta: dict, text=None, attempts: int = 4) -> None:
    for attempt in range(attempts):
        try:
            publish(topic, meta, text)
            return
        except (OSError, ValueError):
            if attempt == attempts - 1:
                raise
            time.sleep(2 * (attempt + 1))


def publish_file(topic: str, meta: dict, path) -> None:
    """Send a file Claude made, in pieces of at most 2 MB.
    Its real name travels in the metadata (headers are ASCII only)."""
    data = path.read_bytes()
    pieces = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
    for index, piece in enumerate(pieces):
        part_meta = dict(meta, part=index, parts=len(pieces))
        for attempt in range(4):
            try:
                _send(urllib.request.Request(
                    f"{SERVER}/{topic}", data=piece, method="PUT",
                    headers={"Filename": f"part{index}.bin", "X-Message": json.dumps(part_meta, ensure_ascii=True)},
                ))
                break
            except (OSError, ValueError):
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))


def publish_answer_v2(conv: str, msg: str, rev: int, text: str, files=()) -> None:
    """files: [(file meta {"id","name","size"}, path)]. Files go first, then the answer listing them."""
    topic = reply_topic(conv)
    for meta, path in files:
        publish_file(topic, {"v": 2, "type": "answer-file", "conv": conv, "msg": msg, "rev": rev, "file": meta}, path)
    meta = {"v": 2, "type": "answer", "conv": conv, "msg": msg, "rev": rev}
    if files:
        meta["files"] = [m for m, _ in files]
    publish_with_retry(topic, meta, text)


def publish_error_v2(conv: str, msg: str, rev: int, reason: str) -> None:
    publish_with_retry(reply_topic(conv), {"v": 2, "type": "error", "conv": conv, "msg": msg, "rev": rev,
                                           "error": reason[:300]})


def publish_legacy(answer: str) -> None:
    """Reply format understood by copies of the old single-chat index.html."""
    body = answer.encode("utf-8")
    if len(body) <= 4096:
        payload = json.dumps({"topic": LEGACY_REPLY_TOPIC, "message": answer}, ensure_ascii=False)
        request = urllib.request.Request(SERVER, data=payload.encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
    else:
        request = urllib.request.Request(
            f"{SERVER}/{LEGACY_REPLY_TOPIC}", data=body, method="PUT",
            headers={"Filename": "answer.txt", "Content-Type": "text/plain; charset=utf-8"},
        )
    _send(request)


def main() -> None:
    if len(sys.argv) != 2 or not ID_RE.match(sys.argv[1]):
        raise SystemExit("Usage: python3 send_answer.py <chat-id>   (chat ids are the file names in conversations/)")
    conv = sys.argv[1]
    try:
        data = json.loads((CONV_DIR / f"{conv}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"Could not read that chat: {error}") from error
    answered = [t for t in data.get("turns", []) if t.get("answer_rev") == t.get("rev") and t.get("answer")]
    if not answered:
        raise SystemExit("That chat has no answer to resend.")
    turn = answered[-1]
    folder = CONV_DIR / "files" / conv
    files = [({"id": f["id"], "name": f["name"], "size": f["size"]}, folder / f["path"])
             for f in turn.get("out_files", []) if (folder / f["path"]).is_file()]
    try:
        publish_answer_v2(conv, turn["id"], turn["rev"], turn["answer"], files)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Could not send reply: {error}") from error
    print("Reply accepted by the server.")


if __name__ == "__main__":
    main()
