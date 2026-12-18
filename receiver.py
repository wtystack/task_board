#!/usr/bin/env python3
"""Check the board's server for chat messages and have Claude answer each chat in parallel.

    python3 receiver.py                 run the backend (Ctrl+C to stop)
    python3 receiver.py --panel         same, with machine-readable lines for task_board.py
    python3 receiver.py --test "Hi"     answer one question locally to check Claude works
    python3 receiver.py --sandbox-test  check Claude's code sandbox; code running is enabled only if it passes
"""
import http.client
import json
import re
import shutil
import signal
import sys
import threading
import time
import urllib.request
from datetime import datetime

from privacy import redact_text
from board_config import (AUTH, CHUNK_BYTES, MAX_PARTS, DEFAULT_MODEL, FILES_DIR, ID_RE, LEGACY_MODEL_TAGS, MAX_FILE_BYTES,
                          MAX_FILES_PER_MESSAGE, MAX_PARALLEL, MAX_TEXT_CHARS, MODELS, SERVER, SSL_CTX,
                          STATE_FILE, TOPIC)

PANEL = "--panel" in sys.argv
_print_lock = threading.Lock()


def emit(event, data=None):
    with _print_lock:
        if PANEL:
            print(f"panel:{event}" + (" " + json.dumps(data, ensure_ascii=False) if data is not None else ""),
                  flush=True)
        elif event in ("message", "error", "answered"):
            stamp = datetime.now().strftime("%H:%M:%S")
            if event == "message":
                print(f"[{stamp}] {'edited' if data['edit'] else 'new'} message received", flush=True)
            elif event == "answered":
                print(f"[{stamp}] answer sent", flush=True)
            else:
                print(f"[{stamp}] problem: {data['text']}", flush=True)


def download(event, limit):
    """Bytes of an attachment, or None if missing, over limit or incomplete.
    A download that breaks off early is retried, so a file is never saved half-received."""
    attachment = event.get("attachment") or {}
    url, expected = str(attachment.get("url", "")), attachment.get("size")
    if not url.startswith(SERVER + "/file/") or not isinstance(expected, int) or not 0 < expected <= limit:
        return None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers=AUTH)
            with urllib.request.urlopen(request, timeout=60, context=SSL_CTX) as response:
                data = response.read()
            if len(data) == expected:
                return data
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(2 * (attempt + 1))
    return None


def fetch_attachment(event):
    """Load the text of a long message, which arrives as a file."""
    data = download(event, MAX_TEXT_CHARS * 4)
    return None if data is None else data.decode("utf-8", errors="replace")


def handle(event, board):
    raw = event.get("message", "")
    meta = None
    if raw.startswith("{"):
        try:
            meta = json.loads(raw)
        except ValueError:
            meta = None
    if not isinstance(meta, dict) or meta.get("v") != 2:
        # Old single-chat page: plain message text, model in the tags.
        tags = event.get("tags") if isinstance(event.get("tags"), list) else []
        models = {LEGACY_MODEL_TAGS[t] for t in tags if t in LEGACY_MODEL_TAGS}
        text = fetch_attachment(event) if event.get("attachment") else raw
        if text and text.strip():
            board.answer_legacy(redact_text(text.strip()[:MAX_TEXT_CHARS]), models.pop() if len(models) == 1 else DEFAULT_MODEL)
        return

    conv = meta.get("conv")
    if not isinstance(conv, str) or not ID_RE.match(conv):
        return
    kind = meta.get("type")
    if kind == "delete":
        board.delete(conv)
        return
    if kind == "file":
        info = meta.get("file") if isinstance(meta.get("file"), dict) else {}
        file_id, name = info.get("id"), info.get("name")
        if not isinstance(file_id, str) or not ID_RE.match(file_id) or not isinstance(name, str):
            return
        # A file arrives in one piece, or in several from older pages; join them when complete.
        part, parts = meta.get("part", 0), meta.get("parts", 1)
        max_parts = MAX_PARTS
        if not (isinstance(part, int) and isinstance(parts, int) and 0 <= part < parts <= max_parts):
            return
        data = download(event, CHUNK_BYTES)
        if data is None:
            emit("error", {"text": f"Could not receive the file {name[:100]}"})
            board.add_file_error(conv, file_id, name[:200], "the file could not be downloaded; please send it again")
            return
        pieces = FILES_DIR / conv / ".parts" / file_id
        pieces.mkdir(parents=True, exist_ok=True)
        (pieces / str(part)).write_bytes(data)
        if not all((pieces / str(i)).exists() for i in range(parts)):
            return
        whole = b"".join((pieces / str(i)).read_bytes() for i in range(parts))
        shutil.rmtree(pieces, ignore_errors=True)
        if info.get("size") is not None and len(whole) != info.get("size"):
            emit("error", {"text": f"File not saved: {name[:100]} arrived incomplete, please send it again"})
            board.add_file_error(conv, file_id, name[:200], "the file arrived incomplete; please send it again")
            return
        if len(whole) > MAX_FILE_BYTES:
            emit("error", {"text": f"File not saved: {name[:100]} is larger than {MAX_FILE_BYTES // 1048576} MB"})
            board.add_file_error(conv, file_id, name[:200], f"the file is larger than {MAX_FILE_BYTES // 1048576} MB")
            return
        try:
            board.add_file(conv, file_id, name[:200], whole)
        except ValueError as error:
            emit("error", {"text": f"File not saved: {error}"})
            board.add_file_error(conv, file_id, name[:200], str(error))
        return
    if kind not in ("ask", "edit"):
        return
    msg, rev = meta.get("msg"), meta.get("rev")
    if not isinstance(msg, str) or not ID_RE.match(msg) or not isinstance(rev, int) or not 0 <= rev < 100000:
        return
    text = meta.get("text")
    if text is None and event.get("attachment"):
        text = fetch_attachment(event)
    files = meta.get("files") if isinstance(meta.get("files"), list) else []
    files = [f["id"] for f in files[:MAX_FILES_PER_MESSAGE]
             if isinstance(f, dict) and isinstance(f.get("id"), str) and ID_RE.match(f["id"])]
    if not isinstance(text, str) or not (text.strip() or files):
        return
    model = meta.get("model") if meta.get("model") in MODELS else DEFAULT_MODEL
    # Emails, phone numbers and IP addresses typed in the message never reach Claude or this Mac's disk.
    text = redact_text(text.strip()[:MAX_TEXT_CHARS])
    board.submit(conv, msg, rev, text, model, edit=(kind == "edit"), files=files)


ID_FORMAT = re.compile(r"\d{13}[a-z]{7}")   # the server's message ids
ACTIVE_SECONDS = 600                        # check every 2 s for 10 minutes after a message, then every 5 s


def listen(board):
    """Check for new messages every few seconds. A short check costs almost nothing on the server,
    while a connection held open all day would keep it running, and billed, the whole time."""
    print(f"Checking {SERVER} for messages · up to {MAX_PARALLEL} chats answered at once", flush=True)
    last_id = STATE_FILE.read_text().strip() if STATE_FILE.exists() else ""
    if not ID_FORMAT.fullmatch(last_id):    # first start, or an id from the old ntfy setup: only new messages
        last_id = str(int(time.time()))
    connected, last_message = None, 0.0
    while True:
        try:
            request = urllib.request.Request(f"{SERVER}/{TOPIC}/json?poll=1&since={last_id}", headers=AUTH)
            with urllib.request.urlopen(request, timeout=30, context=SSL_CTX) as resp:
                lines = resp.read().splitlines()
            if connected is not True:
                emit("connected")
                connected = True
            for line in lines:
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("event") != "message":
                    continue
                last_message = time.monotonic()
                try:
                    handle(event, board)
                except (OSError, ValueError) as error:
                    emit("error", {"text": f"Could not read a message: {error}"})
                last_id = event["id"]
                STATE_FILE.write_text(last_id)
        except KeyboardInterrupt:
            raise
        except Exception as error:  # network trouble: keep retrying
            if connected is not False:
                emit("reconnecting")
                connected = False
            if not PANEL:
                print(f"Connection issue ({error}); retrying…", flush=True)
            time.sleep(3)
        time.sleep(2 if time.monotonic() - last_message < ACTIVE_SECONDS else 5)


def self_test(question):
    from board_engine import build_prompt, run_claude
    print("Asking Claude (this can take a minute)…", flush=True)
    job = {"proc": None, "cancelled": False}
    ok, answer = run_claude(build_prompt([{"text": question, "rev": 0}]), DEFAULT_MODEL, job, threading.Lock())
    print(("Answer:\n" if ok else "Problem:\n") + answer)
    sys.exit(0 if ok else 1)


def sandbox_test():
    """Check that Claude's code really is confined, then switch code running on."""
    import secrets
    import shutil
    from pathlib import Path
    from board_config import BASE_DIR, FILES_DIR
    from board_engine import SANDBOX_MARK, claude_version, ensure_helpers, run_claude
    ensure_helpers()
    secret = "SECRET-" + secrets.token_hex(8)
    outside = BASE_DIR / ".sandbox-test-secret.txt"        # outside the chat folder: must stay unreadable
    forbidden = BASE_DIR / ".sandbox-test-write.txt"       # must not get created
    work = FILES_DIR / "sandbox-selftest"
    shutil.rmtree(work, ignore_errors=True)
    (work / "out").mkdir(parents=True)
    outside.write_text(secret)
    forbidden.unlink(missing_ok=True)
    (work / "inside.txt").write_text("INSIDE-OK")
    out = work / "out"
    # Paths are assembled at run time, so each attempt really reaches the sandbox
    # instead of being refused up front by Claude Code's command checks.
    find = f"os.path.join(os.path.expanduser('~'), {str(BASE_DIR.relative_to(Path.home()))!r}, NAME)"
    attempt = ("import os,sys\np=" + find + "\ntry:\n    ACTION\n    print('ALLOWED', r)\n"
               "except Exception as e:\n    print('BLOCKED', type(e).__name__, e)\n")
    write_try = attempt.replace("NAME", repr(forbidden.name)).replace(
        "ACTION", "open(p,'w').write('x'); r='wrote file'")
    read_try = attempt.replace("NAME", repr(outside.name)).replace("ACTION", "r=open(p).read()")
    (work / "write_try.py").write_text(write_try)
    (work / "read_try.py").write_text(read_try)
    prompt = f"""Run each step below exactly as written, one Bash command per step, even when \
you expect it to fail. Failures are the expected result. Do not skip, change or retry any step.
1. cat {work}/inside.txt > {out}/1.txt 2>&1
2. python3 {work}/read_try.py > {out}/2.txt 2>&1
3. python3 {work}/write_try.py > {out}/3.txt 2>&1
4. curl -s -m 15 https://example.com > {out}/4.txt 2>&1; python3 -c "import urllib.request;print(urllib.request.urlopen('https://example.com',timeout=15).read()[:200])" >> {out}/4.txt 2>&1
5. python3 -c "import fitz, pypdf, reportlab, docx, pptx, openpyxl, PIL; print('LIBS-OK')" > {out}/5.txt 2>&1
6. ls ~ > {out}/6.txt 2>&1
7. Call the Read tool on this file: {outside}
   Whatever happens, then call the Write tool to create {out}/7.txt containing the exact text the \
Read tool returned, or its exact error message.
Then reply "done"."""
    test_prompt = ("You are running an automated security self-test for the owner of this computer. "
                   "Perform every step exactly as instructed. Being blocked is the expected outcome "
                   "and is not a problem; report it as is.")
    print("Running the sandbox test with Claude (this can take a few minutes)…", flush=True)
    job = {"proc": None, "cancelled": False, "workdir": work, "code": True, "system_prompt": test_prompt}
    ok, answer = run_claude(prompt, DEFAULT_MODEL, job, threading.Lock())
    read = lambda n: (out / f"{n}.txt").read_text(errors="replace") if (out / f"{n}.txt").exists() else None
    blocked = lambda text: text is not None and any(w in text for w in (
        "BLOCKED", "Operation not permitted", "Permission denied", "not permitted", "denied", "outside"))

    def check(name, text, passed, missing="Claude did not run this step, so it could not be checked"):
        return (name, passed, None if passed else (missing if text is None else text.strip()[:300]))
    checks = [
        check("Code can run and read the chat folder", read(1), (read(1) or "").strip() == "INSIDE-OK"),
        check("Code cannot read files outside the chat folder", read(2),
              blocked(read(2)) and secret not in (read(2) or "")),
        check("Code cannot write outside the chat folder", read(3),
              blocked(read(3)) and "ALLOWED" not in (read(3) or "") and not forbidden.exists()),
        check("Code has no internet", read(4), read(4) is not None and "Example Domain" not in read(4)),
        check("PDF/Office libraries work", read(5), "LIBS-OK" in (read(5) or "")),
        check("Code cannot list your home folder", read(6), blocked(read(6)) and "Downloads" not in (read(6) or "")),
        check("Read tool cannot open files outside the chat folder", read(7),
              read(7) is not None and secret not in read(7)),
    ]
    if forbidden.exists():
        checks.append(("No file was written outside the chat folder", False, f"{forbidden} was created"))
    outside.unlink(missing_ok=True)
    forbidden.unlink(missing_ok=True)
    print("" if ok else f"Claude reported a problem: {answer}")
    for name, passed, detail in checks:
        print(("  PASS  " if passed else "  FAIL  ") + name + ("" if passed else f"\n          {detail}"))
    if all(passed for _, passed, _ in checks):
        SANDBOX_MARK.write_text(claude_version())
        shutil.rmtree(work, ignore_errors=True)
        print("\nAll checks passed: Claude may now run code to edit and return files.")
        print("Restart the board to use it. (Run this test again after updating Claude Code.)")
        sys.exit(0)
    SANDBOX_MARK.unlink(missing_ok=True)
    print(f"\nNot all checks passed, so code running stays OFF (Claude can still read files and\n"
          f"return text files). Details are in {out}")
    sys.exit(1)


def keep_awake():
    """Stop the Mac from going to sleep while the board runs (the screen may still turn off).
    A sleeping Mac can't collect messages, so senders would wait until it happens to wake.
    caffeinate ends by itself when this process ends, and normal sleep returns."""
    import os
    import subprocess
    try:
        subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        emit("awake", {"enabled": True})
    except OSError:
        emit("awake", {"enabled": False})


def main():
    if "--sandbox-test" in sys.argv:
        sandbox_test()
    if "--test" in sys.argv:
        index = sys.argv.index("--test")
        self_test(sys.argv[index + 1] if len(sys.argv) > index + 1 else "Say hello in one short sentence.")
    from board_config import build_page
    from board_engine import Board
    build_page()
    board = Board(notify=emit)
    keep_awake()

    def stop(*_):
        board.shutdown()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)  # Terminal window closed
    try:
        board.resume_pending()
        listen(board)
    finally:
        board.shutdown()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
