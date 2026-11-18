#!/usr/bin/env python3
"""
Crypto Buys - a one-window Mac front end for the post-only buyer.

Enter coins with either dollar amounts or percentages of a total, click Buy.
The bot runs as a child process (main.py) so Stop sends it Ctrl+C and its
normal shutdown cancels any open orders. Every order is post-only.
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
import time
import tkinter as tk
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import messagebox, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))
from order_math import (  # noqa: E402
    CENT, HUNDRED, MIN_ORDER, even_percents, parse_money, parse_percent,
    percents_from_amounts, split_total, validate_total,
)

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / ".last_order.json"
ICON_PNG = ROOT / "app" / "assets" / "icon.png"
COMMON_COINS = ["BTC", "ETH", "SOL"]  # your holdings; the box also accepts any other symbol
LOG_LINE = re.compile(r"^\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d) \| (\w+) \| [^|]+ \| (.*)$")
USD, PCT = "usd", "pct"
PERCENT_TOLERANCE = Decimal("0.1")  # 33.33 x 3 = 99.99 is accepted

COLORS = {
    "bg": "#f5f6f8", "card": "#ffffff", "text": "#1d2129", "muted": "#6b7280", "warn": "#b45309",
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
        rows = [["BTC", "10.00"], ["ETH", "10.00"], ["SOL", "10.00"]]
    return {"rows": rows, "test_mode": dry_run, "mode": USD, "total": ""}


def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2))
        os.chmod(STATE_FILE, 0o600)
    except OSError:
        pass


def fmt_number(value: Decimal) -> str:
    """2-decimal string without a trailing '.00' for whole percentages."""
    return f"{value:.2f}".removesuffix(".00")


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


def link(master, text, command, color=None):
    lbl = tk.Label(master, text=text, bg=COLORS["card"], fg=color or COLORS["test"],
                   font=("Helvetica", 13, "bold"), cursor="pointinghand")
    lbl.bind("<Button-1>", lambda e: command())
    return lbl


class OrderRow:
    def __init__(self, app, coin="", value=""):
        self.app = app
        self.frame = tk.Frame(app.rows_frame, bg=COLORS["card"])
        label = dict(bg=COLORS["card"], fg=COLORS["muted"], font=("Helvetica", 14))

        self.coin = ttk.Combobox(self.frame, values=COMMON_COINS, width=9, font=("Helvetica", 14))
        self.coin.set(coin)
        self.coin.pack(side="left", padx=(0, 10))
        self.prefix = tk.Label(self.frame, text="$", width=1, **label)
        self.prefix.pack(side="left", padx=(0, 2))
        self.entry = ttk.Entry(self.frame, width=10, font=("Helvetica", 14), justify="right")
        self.entry.insert(0, value)
        self.entry.pack(side="left")
        self.suffix = tk.Label(self.frame, text="", width=1, **label)
        self.suffix.pack(side="left", padx=(2, 0))
        self.remove = tk.Label(self.frame, text="✕", cursor="pointinghand", padx=8, **label)
        self.remove.pack(side="left", padx=(4, 0))
        self.preview = tk.Label(self.frame, text="", anchor="w", **label)
        self.preview.pack(side="left", padx=(8, 0))

        self.remove.bind("<Button-1>", lambda e: app.remove_row(self))
        for w in (self.coin, self.entry):
            w.bind("<KeyRelease>", lambda e: app.refresh())
        self.coin.bind("<<ComboboxSelected>>", lambda e: app.refresh())
        self.entry.bind("<FocusOut>", lambda e: (self.tidy(), app.refresh()))
        self.coin.bind("<FocusOut>", lambda e: self.coin.set(self.coin.get().strip().upper()))
        self.frame.pack(fill="x", pady=4)
        self.set_mode(app.mode.get())

    def set_mode(self, mode):
        self.prefix.config(text="$" if mode == USD else "")
        self.suffix.config(text="%" if mode == PCT else "")
        self.preview.config(text="")

    def tidy(self):
        """Show dollar amounts with 2 decimals (3.5 -> 3.50)."""
        if self.app.mode.get() != USD:
            return
        try:
            value = parse_money(self.entry.get())
        except InvalidOperation:
            return
        if value == value.quantize(CENT):
            self.set_value(f"{value:.2f}")

    def set_value(self, text):
        self.entry.delete(0, "end")
        self.entry.insert(0, text)

    def values(self):
        return self.coin.get().strip().upper(), self.entry.get().strip()

    def set_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        self.coin.config(state=state)
        self.entry.config(state=state)


# ---------------------------------------------------------------- app

class BuyApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.proc = None
        self.lines: queue.Queue = queue.Queue()
        self.tmpdir = None
        self.rows: list[OrderRow] = []
        self.first_error = None
        self.started_at = 0.0
        self.available = None      # Coinbase USD balance in the key's portfolio
        self.spendable = None      # what can be spent after the maker fee
        self.fee_rate = Decimal("0")
        self.balance_loaded_once = False
        state = load_initial_state()

        root.title("Crypto Buys")
        try:
            # Native widgets follow the system's dark mode; this window is designed light
            root.tk.call("::tk::unsupported::MacWindowStyle", "appearance", root, "aqua")
        except tk.TclError:
            pass
        root.configure(bg=COLORS["bg"])
        root.minsize(560, 660)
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
        tk.Label(outer, text="Post-only (maker) orders · Enter dollar amounts or percentages",
                 bg=COLORS["bg"], fg=COLORS["muted"], font=("Helvetica", 12)).pack(anchor="w", pady=(0, 12))

        balance_bar = tk.Frame(outer, bg=COLORS["bg"])
        balance_bar.pack(fill="x", pady=(0, 8))
        self.balance_label = tk.Label(balance_bar, text="Available to buy: checking…", bg=COLORS["bg"],
                                      fg=COLORS["text"], font=("Helvetica", 15, "bold"))
        self.balance_label.pack(side="left")
        self.balance_note = tk.Label(balance_bar, text="", bg=COLORS["bg"], fg=COLORS["muted"],
                                     font=("Helvetica", 12))
        self.balance_note.pack(side="left", padx=(8, 0))
        for text, cmd in (("↻ Refresh", self.fetch_balance), ("Use all", self.use_all)):
            lbl = tk.Label(balance_bar, text=text, bg=COLORS["bg"], fg=COLORS["test"],
                           font=("Helvetica", 13, "bold"), cursor="pointinghand")
            lbl.bind("<Button-1>", lambda e, c=cmd: self.proc is None and c())
            lbl.pack(side="right", padx=(12, 0))

        card = tk.Frame(outer, bg=COLORS["card"], padx=16, pady=12,
                        highlightbackground="#e5e7eb", highlightthickness=1)
        card.pack(fill="x")

        # Mode switch + total (percentage mode)
        modebar = tk.Frame(card, bg=COLORS["card"])
        modebar.pack(fill="x", pady=(0, 8))
        self.mode = tk.StringVar(value=state.get("mode") if state.get("mode") in (USD, PCT) else USD)
        self._shown_mode = self.mode.get()
        self.mode_buttons = []
        for text, value in (("Dollar amounts", USD), ("Percentages", PCT)):
            rb = ttk.Radiobutton(modebar, text=text, value=value, variable=self.mode,
                                 command=self.on_mode_change)
            rb.pack(side="left", padx=(0, 14))
            self.mode_buttons.append(rb)
        self.total_frame = tk.Frame(modebar, bg=COLORS["card"])
        tk.Label(self.total_frame, text="Total to spend  $", bg=COLORS["card"], fg=COLORS["text"],
                 font=("Helvetica", 14, "bold")).pack(side="left")
        self.total_entry = ttk.Entry(self.total_frame, width=10, font=("Helvetica", 14), justify="right")
        self.total_entry.insert(0, state.get("total", ""))
        self.total_entry.pack(side="left")
        self.total_entry.bind("<KeyRelease>", lambda e: self.refresh())
        self.total_entry.bind("<FocusOut>", lambda e: self._tidy_total())

        self.rows_frame = tk.Frame(card, bg=COLORS["card"])
        self.rows_frame.pack(fill="x")

        footer = tk.Frame(card, bg=COLORS["card"])
        footer.pack(fill="x", pady=(8, 0))
        self.add_btn = link(footer, "+ Add coin", lambda: self.proc is None and self.add_row())
        self.add_btn.pack(side="left")
        self.split_btn = link(footer, "Split evenly", lambda: self.proc is None and self.split_evenly())
        self.total_label = tk.Label(footer, text="", bg=COLORS["card"], fg=COLORS["text"],
                                    font=("Helvetica", 14, "bold"))
        self.total_label.pack(side="right")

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
                           relief="flat", wrap="word", padx=10, pady=8, height=12,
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

        for coin, value in state["rows"]:
            self.add_row(coin, value)
        self._apply_mode_layout()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Command-Return>", lambda e: self.on_buy())
        self.refresh()
        self.root.after(100, self.drain_output)
        self.fetch_balance()

    # ------------------------------------------------------------ balance

    def fetch_balance(self):
        """Ask the bot (main.py --balance) for the USD available to this API key."""
        self.balance_label.config(text="Available to buy: checking…", fg=COLORS["text"])

        def worker():
            try:
                out = subprocess.run([sys.executable, "-u", "main.py", "--balance"], cwd=ROOT,
                                     capture_output=True, text=True, timeout=30)
                lines = [l for l in out.stdout.splitlines() if l.startswith("{")]
                data = json.loads(lines[-1]) if lines else {"error": "no answer from Coinbase"}
            except Exception as e:  # timeout, bad JSON, missing venv...
                data = {"error": type(e).__name__}
            self.lines.put(("__balance__", data))

        threading.Thread(target=worker, daemon=True).start()

    def on_balance(self, data: dict):
        if "error" in data:
            self.available = self.spendable = None
            self.balance_label.config(text="Available to buy: unknown", fg=COLORS["warn"])
            self.balance_note.config(text=f"({data['error'][:60]})")
            self.refresh()
            return
        self.available = Decimal(data["usd_available"])
        self.fee_rate = Decimal(data["maker_fee_rate"]) if data.get("maker_fee_rate") else Decimal("0")
        # Coinbase adds the maker fee on top of each buy, so leave room for it
        self.spendable = (self.available / (1 + self.fee_rate)).quantize(CENT, rounding="ROUND_DOWN")
        self.balance_label.config(text=f"Available to buy: ${self.spendable:,.2f}",
                                  fg=COLORS["text"] if self.spendable >= MIN_ORDER else COLORS["warn"])
        note = f"USD balance ${self.available:,.2f}"
        if self.fee_rate:
            note += f" · {self.fee_rate * 100:.2f}% maker fee reserved"
        self.balance_note.config(text=note)
        if not self.balance_loaded_once and self.mode.get() == PCT and self.spendable >= MIN_ORDER:
            self._set_total(self.spendable)  # percentage mode starts from the real balance
        self.balance_loaded_once = True
        self.refresh()

    def use_all(self):
        if self.spendable is None or self.spendable < MIN_ORDER:
            return
        if self.mode.get() != PCT:
            self.mode.set(PCT)
            self.on_mode_change()
        self._set_total(self.spendable)
        self.refresh()

    def _set_total(self, value: Decimal):
        self.total_entry.delete(0, "end")
        self.total_entry.insert(0, f"{value:.2f}")

    # ------------------------------------------------------------ rows & modes

    def add_row(self, coin="", value=""):
        row = OrderRow(self, coin, value)
        row.tidy()
        self.rows.append(row)
        self.refresh()

    def remove_row(self, row):
        if self.proc is not None or len(self.rows) <= 1:
            return
        row.frame.destroy()
        self.rows.remove(row)
        self.refresh()

    def _apply_mode_layout(self):
        pct = self.mode.get() == PCT
        if pct:
            self.total_frame.pack(side="right")
            self.split_btn.pack(side="left", padx=(16, 0))
        else:
            self.total_frame.pack_forget()
            self.split_btn.pack_forget()
        for row in self.rows:
            row.set_mode(self.mode.get())

    def _tidy_total(self):
        total, err = validate_total(self.total_entry.get())
        if not err:
            self.total_entry.delete(0, "end")
            self.total_entry.insert(0, f"{total:.2f}")
        self.refresh()

    def on_mode_change(self):
        """Convert what was typed so switching modes keeps the same order."""
        old, new = self._shown_mode, self.mode.get()
        if old == new:
            return
        if new == PCT:
            parsed = []
            for row in self.rows:
                try:
                    parsed.append((row, parse_money(row.values()[1])))
                except InvalidOperation:
                    pass
            amounts = [a for _, a in parsed]
            if amounts and sum(amounts) > 0:
                for (row, _), pct in zip(parsed, percents_from_amounts(amounts)):
                    row.set_value(fmt_number(pct))
                self.total_entry.delete(0, "end")
                self.total_entry.insert(0, f"{sum(amounts):.2f}")
        else:
            amounts = self._percent_amounts()
            for row in self.rows:
                if row in amounts:
                    row.set_value(f"{amounts[row]:.2f}")
        self._shown_mode = new
        self._apply_mode_layout()
        self.refresh()

    def _percent_amounts(self) -> dict:
        """Row -> dollar amount for the current percentages (best effort, for previews/conversion)."""
        total, err = validate_total(self.total_entry.get())
        if err:
            return {}
        rows, pcts = [], []
        for row in self.rows:
            try:
                pct = parse_percent(row.values()[1])
            except InvalidOperation:
                continue
            if pct > 0:
                rows.append(row)
                pcts.append(pct)
        if not rows:
            return {}
        pct_sum = sum(pcts)
        if abs(pct_sum - HUNDRED) <= PERCENT_TOLERANCE:
            # Normalise e.g. 33.33 x 3 to exactly 100% so the whole total is spent
            return dict(zip(rows, split_total(total, [p * HUNDRED / pct_sum for p in pcts])))
        return {r: (total * p / HUNDRED).quantize(CENT) for r, p in zip(rows, pcts)}

    def split_evenly(self):
        if self.mode.get() != PCT:
            return
        rows = [r for r in self.rows if r.values()[0]] or self.rows
        for row, pct in zip(rows, even_percents(len(rows))):
            row.set_value(fmt_number(pct))
        self.refresh()

    # ------------------------------------------------------------ parsing

    def parse_order(self):
        """Return ({'BTC-USD': Decimal amount}, [errors])."""
        amounts, errors = self._parse_entries()
        total = sum(amounts.values(), Decimal("0"))
        if not errors and self.spendable is not None and total > self.spendable:
            errors.append(f"${total:,.2f} is more than the ${self.spendable:,.2f} available to buy "
                          "— add USD to the portfolio or lower the amounts")
        return amounts, errors

    def _parse_entries(self):
        pct_mode = self.mode.get() == PCT
        entries, errors, seen = [], [], set()
        for row in self.rows:
            coin, raw = row.values()
            if not coin and not raw:
                continue
            symbol = coin.removesuffix("-USD")
            if not re.fullmatch(r"[A-Z0-9]{1,15}", symbol):
                errors.append(f"'{coin or '(blank)'}' is not a coin symbol")
                continue
            if symbol in seen:
                errors.append(f"{symbol} is listed twice")
            seen.add(symbol)
            try:
                value = parse_percent(raw) if pct_mode else parse_money(raw)
            except InvalidOperation:
                errors.append(f"{symbol}: '{raw or '(blank)'}' is not a {'percentage' if pct_mode else 'amount'}")
                continue
            if value != value.quantize(CENT):
                errors.append(f"{symbol}: use at most 2 decimals")
            elif value <= 0:
                errors.append(f"{symbol}: must be more than 0")
            elif not pct_mode and value < MIN_ORDER:
                errors.append(f"{symbol}: minimum is ${MIN_ORDER} per coin "
                              "(Coinbase's $1 minimum + a cent for rounding)")
            entries.append((row, f"{symbol}-USD", value))

        if not entries and not errors:
            errors.append("Add at least one coin")
        if errors or not pct_mode:
            return {pid: v for _, pid, v in entries}, errors

        total, err = validate_total(self.total_entry.get())
        if err:
            return {}, [err]
        pct_sum = sum(v for _, _, v in entries)
        if abs(pct_sum - HUNDRED) > PERCENT_TOLERANCE:
            return {}, [f"Percentages add up to {fmt_number(pct_sum)}% — they need to total 100%"]
        amounts = self._percent_amounts()
        result = {}
        for row, pid, pct in entries:
            amt = amounts[row]
            if amt < MIN_ORDER:
                errors.append(f"{pid.removesuffix('-USD')}: {fmt_number(pct)}% of ${total:.2f} "
                              f"is ${amt:.2f} — minimum is ${MIN_ORDER} per coin")
            result[pid] = amt
        return result, errors

    def refresh(self):
        if self.proc is not None:
            return
        amounts, errors = self.parse_order()
        pct_mode = self.mode.get() == PCT

        previews = self._percent_amounts() if pct_mode else {}
        for row in self.rows:
            row.preview.config(text=f"= ${previews[row]:,.2f}" if row in previews else "")

        if pct_mode:
            pct_sum = Decimal("0")
            for row in self.rows:
                try:
                    pct_sum += parse_percent(row.values()[1])
                except InvalidOperation:
                    pass
            ok = abs(pct_sum - HUNDRED) <= PERCENT_TOLERANCE
            self.total_label.config(text=f"{fmt_number(pct_sum)}% of 100%",
                                    fg=COLORS["text"] if ok else COLORS["warn"])
        else:
            total = sum(amounts.values(), Decimal("0"))
            self.total_label.config(text=f"Total ${total:,.2f}", fg=COLORS["text"])

        total = sum(amounts.values(), Decimal("0"))
        test = self.test_mode.get()
        label = f"{'Test buy' if test else 'Buy'} ${total:,.2f}"
        color, hover = (COLORS["test"], COLORS["test_hover"]) if test else (COLORS["live"], COLORS["live_hover"])
        self.buy_btn.restyle(label, color, hover, enabled=not errors)
        self.status.config(text=errors[0] if errors else ("Test mode — nothing will be bought" if test else "Ready"),
                           fg=COLORS["warn"] if errors else COLORS["muted"])

    # ------------------------------------------------------------ run

    def current_state(self) -> dict:
        return {"rows": [list(r.values()) for r in self.rows], "test_mode": self.test_mode.get(),
                "mode": self.mode.get(), "total": self.total_entry.get().strip()}

    def on_buy(self):
        if self.proc is not None:
            # A fast double-click on Buy must not immediately stop the run it just started
            if time.time() - self.started_at < 2:
                return
            return self.on_stop()
        amounts, errors = self.parse_order()
        if errors:
            return
        test = self.test_mode.get()
        total = sum(amounts.values(), Decimal("0"))
        if not test:
            lines = "\n".join(
                f"  {pid.removesuffix('-USD')}: ${amt:,.2f}"
                + (f"  ({fmt_number(amt / total * HUNDRED)}%)" if self.mode.get() == PCT else "")
                for pid, amt in amounts.items()
            )
            if not messagebox.askyesno(
                "Confirm real purchase",
                f"Buy with real money?\n\n{lines}\n\nTotal: ${total:,.2f}\n\n"
                "Post-only orders: any amount that cannot fill as a maker order "
                "within the time limit is left unbought.",
                icon="warning", default="no",
            ):
                return

        save_state(self.current_state())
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
        self.started_at = time.time()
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
        state = "disabled" if running else "normal"
        for r in self.rows:
            r.set_enabled(not running)
        for w in (self.test_check, self.total_entry, *self.mode_buttons):
            w.config(state=state)
        if running:
            self.buy_btn.restyle("Stop", COLORS["stop"], COLORS["stop_hover"])
            self.status.config(text="Running…", fg=COLORS["text"])

    def drain_output(self):
        try:
            while True:
                item = self.lines.get_nowait()
                if isinstance(item, tuple) and item[0] == "__balance__":
                    self.on_balance(item[1])
                elif isinstance(item, tuple):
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
            msg, color = f"⚠️ {prefix}Finished — some coins incomplete or stopped (see log)", COLORS["warn"]
        else:
            reason = self.first_error or "see log"
            msg, color = f"❌ {prefix}Failed — {reason}", COLORS["stop"]
        self.status.config(text=msg, fg=color)
        self.fetch_balance()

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
        save_state(self.current_state())
        self.root.destroy()


def main():
    os.chdir(ROOT)
    root = tk.Tk()
    BuyApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
