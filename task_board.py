#!/usr/bin/env python3
"""Desktop panel: starts the backend, shows what it is doing, serves the web inbox."""
import fcntl
import json
import queue
import subprocess
import sys
import threading
import tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from board_config import BASE_DIR, MAX_PARALLEL, SERVER_KEY, build_page

INBOX_PORT = 8000  # keep fixed: the inbox page's saved history is tied to this address


class InboxPage(BaseHTTPRequestHandler):
    def do_GET(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("localhost", "127.0.0.1"):     # stop other websites reaching this page by DNS tricks
            self.send_error(403)
            return
        if urlsplit(self.path).path not in ("/", "/index.html"):
            self.send_error(404)
            return
        try:
            # Only this copy, served on this Mac, gets the key that reads every sender's questions.
            page = (BASE_DIR / "index.html").read_text(encoding="utf-8").replace(
                'const BOARD_KEY = "";', f"const BOARD_KEY = {json.dumps(SERVER_KEY)};", 1).encode("utf-8")
        except OSError:
            self.send_error(500, "Could not read the Task Board inbox")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)


class TaskBoard:
    def __init__(self, root):
        self.root = root
        self.events = queue.SimpleQueue()
        self.receiver = None
        self.inbox_server = None
        self.inbox_opened = False

        root.title("Task Board")
        root.attributes("-topmost", True)
        root.resizable(False, False)
        root.configure(background="#eef2f7")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Command-w>", lambda _: self.close())

        panel = tk.Frame(root, background="#eef2f7", padx=18, pady=14)
        panel.pack(fill="both", expand=True)
        tk.Label(panel, text="Task Board", font=("Helvetica Neue", 19, "bold"),
                 bg="#eef2f7", fg="#142337", anchor="w").pack(fill="x")

        self.connection = tk.StringVar(value="Backend off")
        self.work = tk.StringVar(value=f"Each chat is answered by its own Claude (up to {MAX_PARALLEL} at once).")
        self.activity = tk.StringVar(value="")
        for variable in (self.connection, self.work, self.activity):
            tk.Label(panel, textvariable=variable, anchor="w", justify="left",
                     wraplength=280, bg="#eef2f7", fg="#374a61").pack(fill="x", pady=(8, 0))
        self.question_title = tk.StringVar(value="Latest received message")
        tk.Label(panel, textvariable=self.question_title, anchor="w",
                 bg="#eef2f7", fg="#142337").pack(fill="x", pady=(12, 4))
        self.preview = tk.Text(panel, width=36, height=5, wrap="word",
                               padx=8, pady=6, relief="flat", bg="#ffffff", fg="#142337")
        self.preview.pack(fill="x")
        self.show_preview("Waiting for a message.")
        self.button = tk.Button(panel, text="Start board", command=self.start)
        self.button.pack(fill="x", pady=(12, 0))
        tk.Button(panel, text="Open web inbox", command=self.open_inbox).pack(fill="x", pady=(6, 0))
        root.after(200, self.update)

    def show_preview(self, text):
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", text)
        self.preview.configure(state="disabled")

    def start(self):
        if self.receiver is not None:
            return
        try:
            self.receiver = subprocess.Popen(
                [sys.executable, str(BASE_DIR / "receiver.py"), "--panel"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            )
        except OSError as error:
            self.receiver = None
            self.connection.set("Could not start the board")
            self.activity.set(str(error))
            return
        self.button.configure(text="Board running", state="disabled")
        self.connection.set("Connecting to the board server…")
        threading.Thread(target=self.read_receiver, args=(self.receiver,), daemon=True).start()
        if not self.inbox_opened:
            self.open_inbox()

    def open_inbox(self):
        """Open a fresh copy of this board's inbox in Chrome."""
        try:
            if self.inbox_server is None:
                try:
                    self.inbox_server = ThreadingHTTPServer(("127.0.0.1", INBOX_PORT), InboxPage)
                except OSError:
                    self.inbox_server = ThreadingHTTPServer(("127.0.0.1", 0), InboxPage)
                threading.Thread(target=self.inbox_server.serve_forever, daemon=True).start()
            port = self.inbox_server.server_port
            url = f"http://localhost:{port}/?inbox&desktop=1"
            result = subprocess.run(["/usr/bin/open", "-a", "Google Chrome", url], capture_output=True)
            if result.returncode != 0:  # Chrome not installed: use the default browser
                subprocess.run(["/usr/bin/open", url], check=True, capture_output=True)
            self.inbox_opened = True
        except (OSError, subprocess.CalledProcessError) as error:
            self.activity.set(f"Could not open the inbox page: {error}")

    def read_receiver(self, process):
        with process.stdout as stream:
            for line in stream:
                if not line.startswith("panel:"):
                    continue
                name, _, payload = line.strip()[6:].partition(" ")
                try:
                    data = json.loads(payload) if payload else None
                except ValueError:
                    data = None
                self.events.put((name, data))
        process.wait()
        self.events.put(("receiver-exited", None))

    def update(self):
        while not self.events.empty():
            event, data = self.events.get_nowait()
            if event == "message" and data:
                self.question_title.set("Latest message · edited" if data.get("edit") else "Latest message")
                self.show_preview(data.get("text", ""))
            elif event == "status" and data:
                answering, waiting = data.get("answering", 0), data.get("waiting", 0)
                text = f"Claude is answering {answering} chat{'s' if answering != 1 else ''}"
                if waiting:
                    text += f" · {waiting} waiting for a free slot"
                self.work.set(text if answering or waiting else "Idle · all chats answered.")
            elif event == "code" and data is not None:
                if data.get("enabled"):
                    self.activity.set("Claude can run code to edit and return files.")
                elif data.get("checking"):
                    self.activity.set("Claude Code was updated: checking the code sandbox (a few minutes). "
                                      "Until then Claude reads files but doesn't run code.")
                elif data.get("failed"):
                    self.activity.set("Code running is off: the sandbox test failed for this Claude Code version. "
                                      "Run python3 receiver.py --sandbox-test to see why.")
                else:
                    self.activity.set("Code running is off until the sandbox test passes "
                                      "(python3 receiver.py --sandbox-test). Text files can still be returned.")
            elif event == "awake" and data is not None:
                self.connection.set(self.connection.get().split(" · ")[0] +
                                    (" · keeping the Mac awake" if data.get("enabled") else " · Mac may sleep"))
            elif event == "answered":
                self.activity.set("Answer sent to the chat page.")
            elif event == "error" and data:
                self.activity.set(f"Problem: {data.get('text', '')}"[:300])
            elif event == "connected":
                self.connection.set("Receiver connected · keeping the Mac awake")
            elif event == "reconnecting":
                self.connection.set("Receiver reconnecting…")
            elif event == "receiver-exited":
                self.receiver = None
                self.connection.set("Backend stopped")
                self.button.configure(text="Restart board", state="normal")
        self.root.after(200, self.update)

    def close(self):
        if self.receiver is not None:
            self.receiver.terminate()
            self.receiver.wait()
        if self.inbox_server is not None:
            self.inbox_server.shutdown()
            self.inbox_server.server_close()
        self.root.destroy()


def main():
    with (BASE_DIR / ".task_board.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Task Board is already open.")
        build_page()
        root = tk.Tk()
        TaskBoard(root)
        root.mainloop()


if __name__ == "__main__":
    main()
