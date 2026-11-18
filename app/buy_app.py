#!/usr/bin/env python3
"""
Crypto Buys - a one-window Mac front end for the post-only buyer.

Enter coins and USD amounts, click Buy. The bot runs as a child process
(main.py) so Stop sends it Ctrl+C and its normal shutdown cancels any open
orders. Every order is post-only.
"""

import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import messagebox, ttk

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / ".last_order.json"
ICON_PNG = ROOT / "app" / "assets" / "icon.png"
COMMON_COINS = ["BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "AVAX", "LINK", "DOT", "LTC", "UNI", "SUI"]
LOG_LINE = re.compile(r"^\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d) \| (\w+) \| [^|]+ \| (.*)$")

COLORS = {
    "bg": "#f5f6f8", "card": "#ffffff", "text": "#1d2129", "muted": "#6b7280",
    "live": "#16a34a", "live_hover": "#15803d", "test": "#2563eb", "test_hover": "#1d4ed8",
    "stop": "#dc2626", "stop_hover": "#b91c1c", "disabled": "#9ca3af",
    "log_bg": "#0f172a", "log_fg": "#e2e8f0", "log_err": "#fca5a5", "log_warn": "#fcd34d",
    "log_ok": "#86efac",
}


# ---------------------------------------------------------------- persistence

def load_initial_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
        if state.get("rows"):
            return state
    except (OSError, ValueError):
        pass
    rows, dry_run = [], True
    try:
        sys.path.insert(0, str(ROOT))
        from config.settings import load_portfolio_config, load_trading_config
        os.chdir(ROOT)
        portfolio = load_portfolio_config()
        rows = [[pid.removesuffix("-USD"), f"{amt:.2f}"] for pid, amt in portfolio.amounts.items()]
        dry_run = load_trading_config()['safety'].dry_run
    except Exception:
        rows = [["BTC", "10.00"]]
    return {"rows": rows, "test_mode": dry_run}


def save_state(rows, test_mode) -> None:
    try:
        STATE_FILE.write_text(json.dumps({"rows": rows, "test_mode": test_mode}, indent=2))
        os.chmod(STATE_FILE, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- widgets

class FlatButton(tk.Label):
    """A colored button (native macOS buttons ignore background colors)."""

    def __init__(self, master, text, color, hover, command, font=("Helvetica", 15, "bold"), **kw):
        super().__init__(master, text=text, bg=color, fg="white", font=font,
                         padx=16, pady=12, cursor="pointinghand", **kw)
        self.color, self.hover, self.command, self.enabled = color, hover, command, True
        self.bind("<Button-1>", lambda e: self.enabled and self.command())
        self.bind("<Enter>", lambda e: self.enabled and self.config(bg=self.hover))
        self.bind("<Leave>", lambda e: self.config(bg=self.color if self.enabled else COLORS["disabled"]))

    def restyle(self, text=None, color=None, hover=None, enabled=True):
        if color:
            self.color, self.hover = color, hover or color
        self.enabled = enabled
        self.config(text=text or self["text"], bg=self.color if enabled else COLORS["disabled"])


class OrderRow:
    def __init__(self, app, coin="", amount=""):
        self.app = app
        self.frame = tk.Frame(app.rows_frame, bg=COLORS["card"])
        self.coin = ttk.Combobox(self.frame, values=COMMON_COINS, width=9, font=("Helvetica", 14))
        self.coin.set(coin)
        self.coin.pack(side="left", padx=(0, 10))
        tk.Label(self.frame, text="$", bg=COLORS["card"], fg=COLORS["muted"],
                 font=("Helvetica", 14)).pack(side="left", padx=(0, 2))
        self.amount = ttk.Entry(self.frame, width=10, font=("Helvetica", 14), justify="right")
        self.amount.insert(0, amount)
        self.amount.pack(side="left")
        self.remove = tk.Label(self.frame, text="✕", bg=COLORS["card"], fg=COLORS["muted"],
                               font=("Helvetica", 14), cursor="pointinghand", padx=8)
        self.remove.pack(side="left", padx=(6, 0))
        self.remove.bind("<Button-1>", lambda e: app.remove_row(self))
        for w in (self.coin, self.amount):
            w.bind("<KeyRelease>", lambda e: app.refresh())
        self.coin.bind("<<ComboboxSelected>>", lambda e: app.refresh())
        self.amount.bind("<FocusOut>", lambda e: self.tidy_amount())
        self.coin.bind("<FocusOut>", lambda e: self.coin.set(self.coin.get().strip().upper()))
        self.frame.pack(fill="x", pady=4)

    def tidy_amount(self):
        try:
            value = Decimal(self.values()[1])
        except InvalidOperation:
            return
        if value == value.quantize(Decimal("0.01")):
            self.amount.delete(0, "end")
            self.amount.insert(0, f"{value:.2f}")

    def values(self):
        return self.coin.get().strip().upper(), self.amount.get().strip().replace("$", "").replace(",", "")

    def set_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        self.coin.config(state=state)
        self.amount.config(state=state)


# ---------------------------------------------------------------- app

class BuyApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.proc = None
        self.lines: queue.Queue = queue.Queue()
        self.tmpdir = None
        self.rows: list[OrderRow] = []
        self.first_error = None

        root.title("Crypto Buys")
        try:
            # Native widgets follow the system's dark mode; this window is designed light
            root.tk.call("::tk::unsupported::MacWindowStyle", "appearance", root, "aqua")
        except tk.TclError:
            pass
        root.configure(bg=COLORS["bg"])
        root.minsize(520, 620)
        if ICON_PNG.exists():
            try:
                self._icon = tk.PhotoImage(file=str(ICON_PNG))
                root.iconphoto(True, self._icon)
            except tk.TclError:
                pass

        outer = tk.Frame(root, bg=COLORS["bg"], padx=20, pady=16)
        outer.pack(fill="both", expand=True)

        tk.Label(outer, text="Crypto Buys", bg=COLORS["bg"], fg=COLORS["text"],
                 font=("Helvetica", 22, "bold")).pack(anchor="w")
        tk.Label(outer, text="Post-only (maker) orders · Coin and USD amount per row",
                 bg=COLORS["bg"], fg=COLORS["muted"], font=("Helvetica", 12)).pack(anchor="w", pady=(0, 12))

        card = tk.Frame(outer, bg=COLORS["card"], padx=16, pady=12,
                        highlightbackground="#e5e7eb", highlightthickness=1)
        card.pack(fill="x")
        self.rows_frame = tk.Frame(card, bg=COLORS["card"])
        self.rows_frame.pack(fill="x")

        footer = tk.Frame(card, bg=COLORS["card"])
        footer.pack(fill="x", pady=(8, 0))
        self.add_btn = tk.Label(footer, text="+ Add coin", bg=COLORS["card"], fg=COLORS["test"],
                                font=("Helvetica", 13, "bold"), cursor="pointinghand")
        self.add_btn.pack(side="left")
        self.add_btn.bind("<Button-1>", lambda e: self.proc is None and self.add_row())
        self.total_label = tk.Label(footer, text="", bg=COLORS["card"], fg=COLORS["text"],
                                    font=("Helvetica", 14, "bold"))
        self.total_label.pack(side="right")

        state = load_initial_state()
        self.test_mode = tk.BooleanVar(value=bool(state.get("test_mode", True)))
        self.test_check = ttk.Checkbutton(outer, text="Test run (simulate — no real orders)",
                                          variable=self.test_mode, command=self.refresh)
        self.test_check.pack(anchor="w", pady=(12, 8))

        self.buy_btn = FlatButton(outer, "Buy", COLORS["live"], COLORS["live_hover"], self.on_buy)
        self.buy_btn.pack(fill="x")

        self.status = tk.Label(outer, text="Ready", bg=COLORS["bg"], fg=COLORS["muted"],
                               font=("Helvetica", 13), anchor="w")
        self.status.pack(fill="x", pady=(10, 6))

        log_frame = tk.Frame(outer, bg=COLORS["log_bg"])
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(log_frame, bg=COLORS["log_bg"], fg=COLORS["log_fg"], font=("Menlo", 11),
                           relief="flat", wrap="word", padx=10, pady=8, height=14,
                           insertbackground=COLORS["log_fg"], state="disabled")
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        for tag in ("err", "warn", "ok"):
            self.log.tag_configure(tag, foreground=COLORS[f"log_{tag}"])
        self.log.tag_configure("hint", foreground="#64748b")
        self.log.config(state="normal")
        self.log.insert("end", "Progress appears here when you click Buy.\n"
                               "Tip: keep \"Test run\" ticked to rehearse with live prices.", "hint")
        self.log.config(state="disabled")

        for coin, amount in state["rows"]:
            self.add_row(coin, amount)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Command-Return>", lambda e: self.on_buy())
        self.refresh()
        self.root.after(100, self.drain_output)

    # ------------------------------------------------------------ rows

    def add_row(self, coin="", amount=""):
        row = OrderRow(self, coin, amount)
        row.tidy_amount()
        self.rows.append(row)
        self.refresh()

    def remove_row(self, row):
        if self.proc is not None or len(self.rows) <= 1:
            return
        row.frame.destroy()
        self.rows.remove(row)
        self.refresh()

    def parse_order(self):
        """Return ({'BTC-USD': Decimal}, [errors])."""
        amounts, errors = {}, []
        for coin, amount in (r.values() for r in self.rows):
            if not coin and not amount:
                continue
            symbol = coin.removesuffix("-USD")
            if not re.fullmatch(r"[A-Z0-9]{1,15}", symbol):
                errors.append(f"'{coin or '(blank)'}' is not a coin symbol")
                continue
            try:
                value = Decimal(amount)
            except InvalidOperation:
                errors.append(f"{symbol}: '{amount or '(blank)'}' is not an amount")
                continue
            if value < 1:
                errors.append(f"{symbol}: minimum is $1.00")
            elif value != value.quantize(Decimal("0.01")):
                errors.append(f"{symbol}: use at most 2 decimals")
            pid = f"{symbol}-USD"
            if pid in amounts:
                errors.append(f"{symbol} is listed twice")
            amounts[pid] = value
        if not amounts and not errors:
            errors.append("Add at least one coin")
        return amounts, errors

    def refresh(self):
        if self.proc is not None:
            return
        amounts, errors = self.parse_order()
        total = sum(amounts.values(), Decimal("0"))
        self.total_label.config(text=f"Total ${total:,.2f}")
        test = self.test_mode.get()
        label = f"{'Test buy' if test else 'Buy'} ${total:,.2f}"
        color, hover = (COLORS["test"], COLORS["test_hover"]) if test else (COLORS["live"], COLORS["live_hover"])
        self.buy_btn.restyle(label, color, hover, enabled=not errors)
        self.status.config(text=errors[0] if errors else ("Test mode — nothing will be bought" if test else "Ready"),
                           fg="#b45309" if errors else COLORS["muted"])

    # ------------------------------------------------------------ run

    def on_buy(self):
        if self.proc is not None:
            return self.on_stop()
        amounts, errors = self.parse_order()
        if errors:
            return
        test = self.test_mode.get()
        total = sum(amounts.values(), Decimal("0"))
        if not test:
            lines = "\n".join(f"  {pid.removesuffix('-USD')}: ${amt:,.2f}" for pid, amt in amounts.items())
            if not messagebox.askyesno(
                "Confirm real purchase",
                f"Buy with real money?\n\n{lines}\n\nTotal: ${total:,.2f}\n\n"
                "Post-only orders: any amount that cannot fill as a maker order "
                "within the time limit is left unbought.",
                icon="warning", default="no",
            ):
                return

        save_state([list(r.values()) for r in self.rows], test)
        self.tmpdir = tempfile.TemporaryDirectory(prefix="cryptobuys-")
        order_file = Path(self.tmpdir.name) / "order.yaml"
        order_file.write_text("amounts:\n" + "".join(f"  {p}: {a}\n" for p, a in amounts.items()))

        self.clear_log()
        self.first_error = None
        cmd = [sys.executable, "-u", "main.py", "--portfolio", str(order_file),
               "--dry-run" if test else "--live"]
        self.proc = subprocess.Popen(
            cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        threading.Thread(target=self._read_output, args=(self.proc,), daemon=True).start()
        self.set_running(True)

    def _read_output(self, proc):
        for line in proc.stdout:
            self.lines.put(line.rstrip("\n"))
        proc.wait()
        self.lines.put(("__exit__", proc.returncode))

    def on_stop(self):
        if self.proc and self.proc.poll() is None:
            self.status.config(text="Stopping — cancelling open orders…", fg=COLORS["stop"])
            self.buy_btn.restyle("Stopping…", enabled=False)
            self.proc.send_signal(signal.SIGINT)

    def set_running(self, running):
        for r in self.rows:
            r.set_enabled(not running)
        self.test_check.config(state="disabled" if running else "normal")
        if running:
            self.buy_btn.restyle("Stop", COLORS["stop"], COLORS["stop_hover"])
            self.status.config(text="Running…", fg=COLORS["text"])

    def drain_output(self):
        try:
            while True:
                item = self.lines.get_nowait()
                if isinstance(item, tuple):
                    self.finish(item[1])
                else:
                    self.append_log(item)
        except queue.Empty:
            pass
        self.root.after(100, self.drain_output)

    def finish(self, code):
        test = self.test_mode.get()
        self.proc = None
        if self.tmpdir:
            self.tmpdir.cleanup()
            self.tmpdir = None
        self.set_running(False)
        self.refresh()
        prefix = "Test run: " if test else ""
        if code == 0:
            msg, color = f"✅ {prefix}All buys complete", COLORS["live"]
        elif code == 2:
            msg, color = f"⚠️ {prefix}Finished — some coins incomplete or stopped (see log)", "#b45309"
        else:
            reason = self.first_error or "see log"
            msg, color = f"❌ {prefix}Failed — {reason}", COLORS["stop"]
        self.status.config(text=msg, fg=color)

    # ------------------------------------------------------------ log

    def clear_log(self):
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.config(state="disabled")

    def append_log(self, line):
        m = LOG_LINE.match(line)
        level, text = (m.group(2), f"{m.group(1)}  {m.group(3).strip()}") if m else ("INFO", line)
        if not text.strip() or set(text.split("  ", 1)[-1].strip()) == {"="}:
            return
        if (level in ("ERROR", "CRITICAL") or "❌" in text) and self.first_error is None:
            self.first_error = re.sub(r"^\d\d:\d\d:\d\d\s+[❌⚠️💥 ]*", "", text)[:90]
        tag = "err" if level in ("ERROR", "CRITICAL") or "❌" in text else \
              "warn" if level == "WARNING" else "ok" if ("✅" in text or "🎯" in text) else None
        self.log.config(state="normal")
        self.log.insert("end", text + "\n", tag)
        self.log.see("end")
        self.log.config(state="disabled")

    # ------------------------------------------------------------ window

    def on_close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askyesno("Buy in progress",
                                       "A buy is running. Stop it (open orders are cancelled) and quit?"):
                return
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
        save_state([list(r.values()) for r in self.rows], self.test_mode.get())
        self.root.destroy()


def main():
    os.chdir(ROOT)
    root = tk.Tk()
    BuyApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
