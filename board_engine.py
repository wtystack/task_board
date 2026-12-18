"""Answer many chats at once, each as its own Claude Code process.

Every chat (conversation) is stored in conversations/<chat-id>.json, and its files in
conversations/files/<chat-id>/. When a chat has a message without an answer, a worker
thread for that chat runs a fresh `claude -p` with the chat's history, working in that
chat's folder, and publishes the reply plus any files Claude put in the outbox.
Chats run in parallel up to MAX_PARALLEL; messages inside one chat are answered in order.

Claude's code runs in Claude Code's sandbox: it can read and write only the chat's folder
and has no internet. Code running is switched on only after `receiver.py --sandbox-test`
has confirmed those limits with the installed Claude Code version.

Editing a message replaces its text, drops every later message of that chat (as other
AI chat apps do), cancels an answer still being written, and answers it again.
Files stay on disk until the chat is deleted.
"""
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import file_store
import send_answer
from board_config import (ANSWER_CWD, ANSWER_TIMEOUT, BASE_DIR, CONV_DIR, FILES_DIR, LEGACY_SYSTEM_PROMPT,
                          LO_PROFILE, LOG_DIR, MAX_CONTEXT_CHARS, MAX_PARALLEL, MAX_RETURN_BYTES,
                          MAX_RETURN_FILES, MODELS, PROMPT_LOG, SYSTEM_PROMPT, VENV_DIR, claude_binary)

SANDBOX_MARK = BASE_DIR / ".sandbox-verified"   # written by receiver.py --sandbox-test when all checks pass


def _find(turns, msg):
    for index, turn in enumerate(turns):
        if turn["id"] == msg:
            return index
    return None


def _pending(turn):
    return turn.get("answer_rev") != turn["rev"] and turn.get("error_rev") != turn["rev"]


def _converted(info):
    """Note when an old-format file (.xls, .doc, .ppt ...) was converted to the modern format."""
    old, new = info["name"].rsplit(".", 1)[-1].lower(), info["stored"].rsplit(".", 1)[-1].lower()
    return f" (converted from .{old} to .{new})" if old != new else ""


def _file_lines(file_ids, files, folder):
    lines = []
    for file_id in file_ids:
        info = (files or {}).get(file_id)
        if not info or folder is None:
            lines.append("- (a file that could not be received)")
        elif info.get("error"):
            lines.append(f'- "{info["name"]}": could not be opened ({info["error"]}). Tell the user.')
        elif info.get("pdf") and info.get("text"):
            lines.append(f'- "{info["name"]}": original{_converted(info)} {folder / info["stored"]} ; '
                         f'text version (read this for the words): {folder / info["text"]} ; '
                         f'PDF showing its pages/slides (for layout and pictures): {folder / info["pdf"]}')
        elif info.get("pdf"):
            lines.append(f'- "{info["name"]}": original{_converted(info)} {folder / info["stored"]} ; '
                         f'PDF showing its pages/slides: {folder / info["pdf"]}')
        elif info.get("text"):
            lines.append(f'- "{info["name"]}": original{_converted(info)} {folder / info["stored"]} ; '
                         f'text version: {folder / info["text"]}')
        else:
            lines.append(f'- "{info["name"]}": {folder / info["stored"]}')
    return lines


def _turn_text(turn, files, folder):
    text = turn["text"] or "(No text, only attached files.)"
    if turn.get("files"):
        text += ("\n\n<attached_files>\n" + "\n".join(_file_lines(turn["files"], files, folder))
                 + "\n</attached_files>")
    return text


def _answer_text(turn, folder):
    text = turn["answer"]
    if turn.get("out_files") and folder is not None:
        text += "\n\n<files_sent_back>\n" + "\n".join(
            f'- "{f["name"]}": {folder / f["path"]}' for f in turn["out_files"]) + "\n</files_sent_back>"
    return text


def build_prompt(turns, files=None, folder=None, outbox=None) -> str:
    """Format a chat's history; the last turn is the message to answer."""
    blocks = []
    for turn in turns[:-1]:
        blocks.append(f"<user>\n{_turn_text(turn, files, folder)}\n</user>")
        if turn.get("answer_rev") == turn["rev"] and turn.get("answer"):
            blocks.append(f"<assistant>\n{_answer_text(turn, folder)}\n</assistant>")
    omitted = False
    newest = _turn_text(turns[-1], files, folder)
    while blocks and sum(len(b) for b in blocks) + len(newest) > MAX_CONTEXT_CHARS:
        blocks.pop(0)
        omitted = True
    history = "\n".join(blocks) if blocks else "(This is the first message of the chat.)"
    if omitted:
        history = "(Earlier messages are left out.)\n" + history
    tail = f"Outbox for files to send back with this reply: {outbox}\n\n" if outbox else ""
    return (f"<conversation>\n{history}\n</conversation>\n\n"
            f"<newest_message>\n{newest}\n</newest_message>\n\n"
            f"{tail}Write your reply to the newest message.")


def claude_version() -> str:
    try:
        return subprocess.run([claude_binary(), "--version"], capture_output=True, text=True,
                              timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


SANDBOX_RECHECK_SECONDS = 30 * 60   # how often the board looks for a Claude Code update


def sandbox_verified() -> bool:
    """Code running stays off until the sandbox test passed with this Claude Code version."""
    try:
        return SANDBOX_MARK.read_text(encoding="utf-8").strip() == claude_version()
    except OSError:
        return False


def sandbox_settings(workdir: Path) -> dict:
    """Claude Code settings for one chat: Bash sandboxed to the chat folder, no network."""
    return {
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,          # no escaping the sandbox
            "filesystem": {
                "denyRead": ["~/", "/Users", "/Volumes", "/private/var/folders", "/private/tmp", "/tmp"],
                "allowRead": [str(workdir), str(VENV_DIR)],
                "allowWrite": [str(workdir)],
            },
            "network": {"allowedDomains": []},
        },
        "permissions": {
            # Read/Write/Edit tools: only inside the working folder (the chat folder).
            "blockReadsOutsideWorkingDirectories": True,
            "deny": ["WebFetch"],   # would download web pages from this Mac; stays off
        },
    }


def ensure_helpers():
    """`office-convert FILE` inside the sandbox: LibreOffice with a profile in the chat folder."""
    script = VENV_DIR / "bin" / "office-convert"
    if VENV_DIR.is_dir() and not script.exists():
        script.write_text(
            '#!/bin/sh\n# Convert a Word/PowerPoint/Excel file to PDF next to it.\n'
            f'exec "{file_store.SOFFICE}" "-env:UserInstallation=file://$PWD/.lo-profile" '
            '--headless --convert-to pdf --outdir "$(dirname "$1")" "$1"\n')
        os.chmod(script, 0o755)


def run_claude(prompt: str, model: str, job: dict, lock) -> tuple:
    """Return (ok, answer_or_reason). job["proc"] lets another thread cancel it."""
    workdir = job.get("workdir")   # the chat folder; None for the old one-chat page
    command = [claude_binary(), "-p", "--model", MODELS.get(model, MODELS["opus"]),
               "--restricted", "--strict-mcp-config", "--disable-slash-commands",
               "--no-session-persistence", "--output-format", "json"]
    env = {k: v for k, v in os.environ.items()
           if k not in ("MESSAGE_BOARD_CLAUDE_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    if workdir is not None:
        # WebSearch runs on Anthropic's servers: it adds no internet access to this Mac or the sandbox.
        tools = "Read,Write,Edit,Bash,WebSearch" if job.get("code") else "Read,Write,Edit,WebSearch"
        command += ["--system-prompt", job.get("system_prompt", SYSTEM_PROMPT), "--tools", tools, "--allowedTools", tools,
                    "--permission-mode", "dontAsk", "--permission-prompts", "none",
                    "--settings", json.dumps(sandbox_settings(workdir))]
        (workdir / ".tmp").mkdir(parents=True, exist_ok=True)
        env["TMPDIR"] = str(workdir / ".tmp")           # no shared temp folder between chats
        env["PATH"] = f"{VENV_DIR / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"
        cwd = workdir
    else:
        command += ["--system-prompt", LEGACY_SYSTEM_PROMPT, "--tools", ""]
        ANSWER_CWD.mkdir(exist_ok=True)
        cwd = ANSWER_CWD
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=env,
                                text=True, encoding="utf-8", start_new_session=True)
    except OSError as error:
        return False, f"Could not start Claude Code: {error}"
    with lock:
        job["proc"] = proc
        if job["cancelled"]:
            _kill(proc)
    try:
        out, err = proc.communicate(prompt, timeout=ANSWER_TIMEOUT)
    except subprocess.TimeoutExpired:
        _kill(proc)
        proc.communicate()
        return False, "Claude took too long to answer."
    if job["cancelled"]:
        return False, "cancelled"
    try:
        result = json.loads(out)
    except ValueError:
        return False, (err or out or "Claude Code returned no answer.").strip()[-300:]
    text = str(result.get("result") or "").strip()
    if result.get("is_error") or not text:
        return False, text or "Claude Code returned an empty answer."
    return True, text


def collect_outbox(workdir: Path, outbox: Path):
    """Files Claude saved for the user: [{"id","name","path","size"}] plus notes on skipped ones."""
    found, notes = [], []
    if not outbox.is_dir():
        return found, notes
    for path in sorted(outbox.iterdir()):
        info = os.lstat(path)
        if not path.is_file() or path.is_symlink() or path.name.startswith("."):
            continue
        if len(found) >= MAX_RETURN_FILES:
            notes.append(f"{path.name} was not sent (at most {MAX_RETURN_FILES} files per reply).")
        elif info.st_size > MAX_RETURN_BYTES:
            notes.append(f"{path.name} was not sent (larger than {MAX_RETURN_BYTES // 1048576} MB).")
        elif info.st_size:
            found.append({"id": secrets.token_urlsafe(12), "name": path.name[:150],
                          "path": str(path.relative_to(workdir)), "size": info.st_size})
    return found, notes


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


class Board:
    def __init__(self, notify=lambda event, data=None: None):
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL)
        self.notify = notify
        self.convs = {}     # chat id -> chat data
        self.workers = set()  # chat ids with a running worker thread
        self.jobs = {}      # chat id -> the job currently answering in that chat
        CONV_DIR.mkdir(exist_ok=True)
        os.chmod(CONV_DIR, 0o700)
        ensure_helpers()
        self.code_enabled = None
        self._version = ("", 0.0)   # installed Claude Code version, and when it was last looked up
        self._tested = set()        # versions the automatic sandbox test already ran for
        self._refresh_code()
        threading.Thread(target=self._watch_sandbox, daemon=True).start()

    # ---------- code running ----------
    def _claude_version(self):
        version, when = self._version
        if not version or time.monotonic() - when > 60:
            version = claude_version()
            self._version = (version, time.monotonic())
        return version

    def _refresh_code(self, force_notice=False):
        """Code running is on only while the installed Claude Code is the version that passed the
        sandbox test. Checked before every answer, so a new version is never trusted untested."""
        version = self._claude_version()
        try:
            verified = SANDBOX_MARK.read_text(encoding="utf-8").strip()
        except OSError:
            verified = ""
        enabled = bool(version) and version == verified
        if enabled != self.code_enabled or force_notice:
            self.code_enabled = enabled
            self.notify("code", {"enabled": enabled})
        return enabled

    def _watch_sandbox(self):
        """After a Claude Code update, run the sandbox test once for the new version, in the
        background. Code running comes back on by itself if every check passes."""
        while True:
            version = self._claude_version()
            if not self._refresh_code() and version and version not in self._tested:
                self._tested.add(version)
                self.notify("code", {"enabled": False, "checking": True})
                try:
                    subprocess.run([sys.executable, str(BASE_DIR / "receiver.py"), "--sandbox-test"],
                                   cwd=BASE_DIR, capture_output=True, timeout=20 * 60)
                except (OSError, subprocess.SubprocessError):
                    pass
                if not self._refresh_code(force_notice=True):
                    self.notify("code", {"enabled": False, "failed": True})
            time.sleep(SANDBOX_RECHECK_SECONDS)

    # ---------- storage ----------
    def _path(self, conv):
        return CONV_DIR / f"{conv}.json"

    def _load(self, conv):
        if conv not in self.convs:
            try:
                data = json.loads(self._path(conv).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {"id": conv, "created": time.time(), "turns": []}
            self.convs[conv] = data
        return self.convs[conv]

    def _save(self, data):
        data["updated"] = time.time()
        path = self._path(data["id"])
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False)
        os.replace(tmp, path)

    def resume_pending(self, max_age=24 * 3600):
        """After a restart, finish recent chats that still wait for an answer."""
        now = time.time()
        for path in CONV_DIR.glob("*.json"):
            try:
                if now - path.stat().st_mtime > max_age:
                    continue
            except OSError:
                continue
            with self.lock:
                data = self._load(path.stem)
                if any(_pending(t) for t in data["turns"]):
                    self._ensure_worker(path.stem)

    # ---------- events from the pages ----------
    def add_file(self, conv, file_id, name, data):
        """An attachment, sent just before the message that uses it."""
        saved = file_store.store(FILES_DIR / conv, file_id, name, data, LO_PROFILE)
        with self.lock:
            chat = self._load(conv)
            chat.setdefault("files", {})[file_id] = dict(saved, name=name, size=len(data), time=time.time())
            self._save(chat)

    def add_file_error(self, conv, file_id, name, reason):
        """Remember an attachment that couldn't be saved, so Claude can tell the sender why."""
        with self.lock:
            chat = self._load(conv)
            chat.setdefault("files", {})[file_id] = {"name": name, "error": reason[:200], "time": time.time()}
            self._save(chat)

    def _log_prompt(self, conv, job, prompt):
        """Keep a copy of exactly what Claude receives, so it can be checked for personal info."""
        if not PROMPT_LOG:
            return
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(LOG_DIR, 0o700)
            fd = os.open(LOG_DIR / f"{conv}.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as log:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                tools = ("none" if not job.get("workdir") else
                         "Read/Write/Edit + sandboxed Bash, this chat's folder only; WebSearch" if job.get("code") else
                         "Read/Write/Edit, this chat's folder only; WebSearch")
                log.write(f"===== {stamp} · message {job['msg']} version {job['rev']} · "
                          f"model {MODELS.get(job['model'], job['model'])} · tools: {tools}\n{prompt}\n\n")
        except OSError as error:
            self.notify("error", {"text": f"Could not write the prompt log: {error}"})

    def submit(self, conv, msg, rev, text, model, edit=False, files=()):
        """A new message (edit=False) or a new version of one (edit=True)."""
        republish = None
        changed = True
        with self.lock:
            data = self._load(conv)
            turns = data["turns"]
            index = _find(turns, msg)
            if index is None:
                turns.append({"id": msg, "rev": rev, "text": text, "model": model, "time": time.time(),
                              "files": list(files)})
            else:
                turn = turns[index]
                if rev < turn["rev"]:
                    return  # an older version arrived late
                if rev == turn["rev"]:
                    # Same version again: the page is retrying.
                    changed = False
                    if turn.get("answer_rev") == rev and turn.get("answer"):
                        republish = (turn["id"], rev, turn["answer"], self._files_to_send(conv, turn))
                    elif turn.get("error_rev") == rev:
                        turn.pop("error_rev", None)
                        turn.pop("error", None)
                else:
                    job = self.jobs.get(conv)
                    if job is not None:
                        job_index = _find(turns, job["msg"])
                        if job_index is None or job_index >= index:
                            self._cancel(job)
                    del turns[index + 1:]
                    turn.update(rev=rev, text=text, model=model, time=time.time(), files=list(files))
                    for key in ("answer", "answer_rev", "answer_time", "error", "error_rev"):
                        turn.pop(key, None)
            self._save(data)
            if republish is None:
                self._ensure_worker(conv)
        if changed:
            preview = text[:500] or "📎 " + ", ".join(self.convs.get(conv, {}).get("files", {}).get(f, {}).get("name", "file") for f in files)
            self.notify("message", {"text": preview, "edit": index is not None})
        if republish is not None:
            self._publish(send_answer.publish_answer_v2, conv, *republish)
        self._report()

    def delete(self, conv):
        with self.lock:
            job = self.jobs.get(conv)
            if job is not None:
                self._cancel(job)
            self.convs.pop(conv, None)
            try:
                self._path(conv).unlink()
            except FileNotFoundError:
                pass
            shutil.rmtree(FILES_DIR / conv, ignore_errors=True)
            try:
                (LOG_DIR / f"{conv}.log").unlink()
            except FileNotFoundError:
                pass
        self.notify("deleted")
        self._report()

    def answer_legacy(self, text, model):
        """A message from the old single-chat page: answer it on its own."""
        def work():
            job = {"msg": "old-page", "rev": 0, "proc": None, "cancelled": False, "started": False, "model": model}
            prompt = build_prompt([{"text": text, "rev": 0}])
            self._log_prompt("old-page", job, prompt)
            with self.slots:
                ok, answer = run_claude(prompt, model, job, self.lock)
            if ok:
                try:
                    send_answer.publish_legacy(answer)
                    self.notify("answered")
                except (OSError, ValueError) as error:
                    self.notify("error", {"text": f"Could not send the answer: {error}"})
            else:
                self.notify("error", {"text": answer})
        self.notify("message", {"text": text[:500], "edit": False})
        threading.Thread(target=work, daemon=True).start()

    def shutdown(self):
        """Stop every Claude process still writing an answer."""
        with self.lock:
            for job in list(self.jobs.values()):
                self._cancel(job)

    # ---------- workers ----------
    def _cancel(self, job):
        job["cancelled"] = True
        if job["proc"] is not None:
            _kill(job["proc"])

    def _ensure_worker(self, conv):
        if conv not in self.workers:
            self.workers.add(conv)
            threading.Thread(target=self._work, args=(conv,), daemon=True).start()

    def _files_to_send(self, conv, turn):
        folder = FILES_DIR / conv
        return [({"id": f["id"], "name": f["name"], "size": f["size"]}, folder / f["path"])
                for f in turn.get("out_files", []) if (folder / f["path"]).is_file()]

    def _next_job(self, conv):
        data = self.convs.get(conv)
        if data is None:
            return None, None
        for index, turn in enumerate(data["turns"]):
            if _pending(turn):
                turns = data["turns"][:index + 1]
                folder = FILES_DIR / conv
                outbox = folder / "outbox" / f"{turn['id']}-v{turn['rev']}"
                job = {"msg": turn["id"], "rev": turn["rev"], "proc": None, "cancelled": False,
                       "started": False, "model": turn.get("model", "opus"),
                       "workdir": folder, "outbox": outbox, "code": self._refresh_code()}
                return job, build_prompt(turns, data.get("files", {}), folder, outbox)
        return None, None

    def _work(self, conv):
        while True:
            with self.lock:
                job, prompt = self._next_job(conv)
                if job is None:
                    self.workers.discard(conv)
                    break
                self.jobs[conv] = job
            job["workdir"].mkdir(parents=True, exist_ok=True)
            os.chmod(job["workdir"], 0o700)
            shutil.rmtree(job["outbox"], ignore_errors=True)   # leftovers from a cancelled try
            job["outbox"].mkdir(parents=True)
            self._log_prompt(conv, job, prompt)
            self._report()
            with self.slots:
                with self.lock:
                    job["started"] = True
                self._report()
                ok, result = (False, "cancelled") if job["cancelled"] else \
                    run_claude(prompt, job["model"], job, self.lock)
            with self.lock:
                if self.jobs.get(conv) is job:
                    del self.jobs[conv]
                data = self.convs.get(conv)
                index = None if data is None else _find(data["turns"], job["msg"])
                if job["cancelled"] or index is None or data["turns"][index]["rev"] != job["rev"]:
                    continue
                turn = data["turns"][index]
                if ok:
                    out_files, notes = collect_outbox(job["workdir"], job["outbox"])
                    if notes:
                        result += "\n\n(" + " ".join(notes) + ")"
                    turn.update(answer=result, answer_rev=job["rev"], answer_time=time.time(), out_files=out_files)
                    to_send = self._files_to_send(conv, turn)
                else:
                    turn.update(error=result, error_rev=job["rev"])
                self._save(data)
            if ok:
                self._publish(send_answer.publish_answer_v2, conv, job["msg"], job["rev"], result, to_send)
            else:
                self.notify("error", {"text": result})
                self._publish(send_answer.publish_error_v2, conv, job["msg"], job["rev"], result)
        self._report()

    def _publish(self, function, *args):
        try:
            function(*args)
            if function is send_answer.publish_answer_v2:
                self.notify("answered")
        except (OSError, ValueError) as error:
            self.notify("error", {"text": f"Could not send the answer: {error}"})

    def _report(self):
        with self.lock:
            answering = sum(1 for job in self.jobs.values() if job["started"])
            waiting = len(self.jobs) - answering
        self.notify("status", {"answering": answering, "waiting": waiting})
