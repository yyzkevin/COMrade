"""
A stand-in for a 5250 terminal's relay (doc/SCREEN.md, "Terminals with fields") with a small system behind it: a sign-on, a
main menu with a command line, a prompt, a list of three pages. Nothing of IBM's: the screens are made up.
"""

import json
import os
import re
import socket
import threading
import time

COLS = 80
PNG = None


class Relay:
    def __init__(self, path, delay=0.15, can=("text", "keys", "picture", "fields")):
        self.path, self.delay, self.can = str(path), delay, list(can)
        self.seq, self.session, self.locked, self.error = 1, True, False, None
        self.cursor, self.insert, self.sysreq = [1, 1], False, None
        self.got, self.sent, self.libs = [], [], {}
        self.text, self.fields, self.name, self.page = [], [], "", 0
        self.lock = threading.RLock()
        self.show("signon")
        self.s = socket.socket(socket.AF_UNIX)
        self.s.bind(self.path)
        self.s.listen(5)
        threading.Thread(target=self.run, daemon=True).start()

    # -- the system behind it
    def put(self, name, rows, fields):
        """rows: {row: text}; fields: (row, col, length, label, kind) with kind "", "hidden" or "numeric"."""
        self.name = name
        self.text = [rows.get(r + 1, "").ljust(COLS) for r in range(24)]
        self.fields = [{"n": n, "row": r, "col": c, "length": w, "label": label, "value": "", "hidden": kind == "hidden",
                        "numeric": kind == "numeric", "changed": False} for n, (r, c, w, label, kind) in enumerate(fields, 1)]
        self.cursor = [self.fields[0]["row"], self.fields[0]["col"]] if self.fields else [1, 1]
        self.seq += 1

    def show(self, name, say=""):
        if name == "signon":
            self.put(name, {1: "Sign On".center(80), 6: "   User  . . . . . :", 7: "   Password  . . . :", 24: say},
                     [(6, 24, 10, "User", ""), (7, 24, 10, "Password", "hidden")])
        elif name == "menu":
            self.put(name, {1: " MAIN           Main Menu", 19: " Selection or command", 20: " ===>", 24: say},
                     [(20, 7, 153, "===>", "")])
        elif name == "crtlib":
            self.put(name, {1: "Create Library (CRTLIB)".center(80), 5: " Library  . . . . . . .", 6: " Library type . . . . .", 7: " Copies . . . . . . . .",
                            8: " Source file  . . . . .", 9: "   Library  . . . . . .", 24: say},
                     [(5, 30, 10, "Library", ""), (6, 30, 10, "Library type", ""), (7, 30, 3, "Copies", "numeric"),
                      (8, 30, 10, "Source file", ""), (9, 32, 10, "Library", "")])
        elif name == "list":
            first = self.page * 3
            rows = {1: "Work with Things".center(80), 3: " Opt  Thing      Text"}
            fs = []
            for i in range(3):
                rows[4 + i] = f"      THING{first + i:02d}    number {first + i}"
                fs.append((4 + i, 2, 2, "Opt", ""))
            rows[8] = ("More..." if self.page < 2 else "Bottom").rjust(78)
            rows[23] = " F3=Exit"
            self.put(name, rows, fs)

    def value(self, label):
        return next(f["value"] for f in self.fields if f["label"] == label)

    def host(self, key):
        """What the system makes of a key: the screen after it."""
        n = self.name
        self.sent.append((n, key, {f["n"]: f["value"] for f in self.fields if f["changed"]}))
        if n == "signon" and key == "enter":
            return self.show("menu") if self.value("User") else self.show(n, "User is needed.")
        if n == "menu":
            said = self.value("===>").strip().upper()
            if key == "enter" and said.startswith("CRTLIB"):
                return self.show("crtlib")
            if key == "enter" and said == "WRKTHING":
                self.page = 0
                return self.show("list")
            if key == "enter" and said == "HANG":
                return self.show("menu", "Done.")
            if key == "enter" and said == "LOAD":       # a program of the machine itself: no fields, and not locked while it works
                self.put("load", {1: "LOADING"}, [])
                threading.Timer(1.5, lambda: self.put("load", {1: "LOADED. PRESS ENTER"}, [])).start()
                return
            if key == "enter" and said == "SIGNOFF":
                return self.show("signon")
            if key == "enter" and said == "PWRDWNSYS":
                self.put("off", {24: "System not available"}, [])
                self.session = False
                return
            return self.show(n, f"Command {said} not found.") if said else self.show(n)
        if key in ("f3", "f12"):
            return self.show("menu")
        if n == "crtlib" and key == "enter":
            self.libs[self.value("Library")] = self.value("Library type")
            return self.show("menu", f"Library {self.value('Library')} created.")
        if n == "list" and key in ("pagedown", "pageup"):
            self.page = max(0, min(2, self.page + (1 if key == "pagedown" else -1)))
            return self.show("list")
        self.seq += 1

    # -- the terminal
    def here(self):
        return next((f for f in self.fields if f["row"] == self.cursor[0] and f["col"] <= self.cursor[1] < f["col"] + f["length"]), None)

    def refuse(self, words):
        self.error = words
        self.seq += 1
        raise ValueError(words)

    def ready(self):
        if not self.session:
            raise ValueError("The machine's console isn't there")
        if self.error:
            raise ValueError(self.error + ". Press Reset first")
        if self.locked:
            raise ValueError("The keyboard is locked: the system is working")

    def chars(self, text):
        for ch in text:
            self.ready()
            f = self.here()
            if f is None:
                self.refuse("0005: The cursor is not in an input field")
            if f["numeric"] and not ch.isdigit():
                self.refuse("0009: This field takes numbers only")
            at = self.cursor[1] - f["col"]
            f["value"] = (f["value"].ljust(at)[:at] + ch + f["value"][at + 1:])
            f["changed"] = True
            self.cursor[1] += 1

    def key(self, k):
        if k == "reset":
            self.error, self.insert, self.sysreq = None, False, None
        elif k in ("attn", "sysreq"):
            self.sysreq = {"text": ""} if k == "sysreq" else None
        else:
            self.ready()
            if k == "tab":
                after = [f for f in self.fields if [f["row"], f["col"]] > self.cursor] or self.fields
                self.cursor = [after[0]["row"], after[0]["col"]]
            elif re.fullmatch(r"enter|f\d+|page(up|down)|help|clear|print", k):
                self.locked = True

                hang = self.name == "menu" and self.value("===>") == "HANG"

                def answer():
                    time.sleep(3 if hang else self.delay)
                    with self.lock:
                        self.host(k)
                        self.locked = False
                        self.seq += 1
                threading.Thread(target=answer, daemon=True).start()
        self.seq += 1

    def screen(self):
        text = [list(r) for r in self.text]
        for f in self.fields:
            if not f["hidden"]:
                a = f["col"] - 1
                text[f["row"] - 1][a:a + len(f["value"])] = f["value"]
        return {"seq": self.seq, "rows": 24, "cols": COLS, "text": ["".join(r)[:COLS] for r in text], "attrs": [[[80, "green", ""]]] * 24,
                "cursor": list(self.cursor), "fields": [{**f, "value": None if f["hidden"] else f["value"]} for f in self.fields],
                "locked": self.locked or bool(self.error) or not self.session, "error": self.error, "insert": self.insert, "waiting": False,
                "session": self.session, "sysreq": self.sysreq}

    def answer(self, q):
        op = q["op"]
        if op == "hello":
            return {"name": "5250 3477-FC", "version": 1, "can": self.can, "system": "IBM 9402 A02"}
        if op == "screen":
            return {"screen": self.screen()}
        if op == "text":
            return {"lines": self.screen()["text"]}
        if op == "picture":
            return {"png": PNG}
        self.got.append({k: v for k, v in q.items() if k != "id"})
        if op == "cursor":
            self.cursor = [q["row"], q["col"]]
        elif op == "type":
            self.chars(q["text"])
        elif op == "fill":
            self.ready()
            for x in q["fields"]:
                f = self.fields[x["field"] - 1]
                f.update(value=x["value"], changed=True)
                self.cursor = [f["row"], f["col"] + len(x["value"])]
        elif op == "key5250":
            self.key(q["key"])
            return {}
        elif op != "keys":
            raise ValueError(f'There is no request "{op}"')
        self.seq += 1
        return {}

    def run(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.client, args=(c,), daemon=True).start()

    def client(self, c):
        with c:
            for line in c.makefile("rb"):
                q = json.loads(line)
                with self.lock:
                    try:
                        r = {"id": q["id"], "ok": True, **self.answer(q)}
                    except ValueError as exc:
                        r = {"id": q["id"], "ok": False, "error": str(exc)}
                try:
                    c.sendall(json.dumps(r).encode() + b"\n")
                except OSError:
                    return

    def close(self):
        self.s.close()
        os.unlink(self.path)
