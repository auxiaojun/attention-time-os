"""Tkinter overlay UI for the Windows agent (runs in Charlie's session).

Three windows, all topmost:
1. Countdown — small bottom-right box: "剩余 42:15" (+ "熄屏听" button that
   powers all displays off; audio keeps playing, metering pauses).
2. Warning — centred popup at 15 / 5 / 1 min remaining, auto-dismisses.
3. Lock screen — full-screen, cannot be closed with Alt+F4 / the X button
   (the service also re-locks via Win+L if it is somehow dismissed).
   It asks for the parent PIN. Charlie's own PIN does not work here.
   A correct parent PIN starts temporary parent mode (banner shown,
   auto re-lock on lock / switch user / 2-3 min idle).

This module is only imported on Windows (agent.py guards the import);
on Linux it is never loaded, so tests do not need a display.
"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import ttk

from core import format_remaining


class CountdownOverlay:
    def __init__(self, on_screen_off, on_parent_mode_request):
        self.root = tk.Tk()
        self.root.title("Attention Time")
        self.root.attributes("-topmost", True)
        self.root.overrideredirect(True)  # no title bar / close button
        self.root.configure(bg="#1f2937")
        w, h = 220, 64
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{sw - w - 16}+{sh - h - 48}")
        self.label = tk.Label(self.root, text="剩余 --:--", fg="white",
                              bg="#1f2937", font=("Segoe UI", 16, "bold"))
        self.label.pack(pady=(6, 0))
        btn_row = tk.Frame(self.root, bg="#1f2937")
        btn_row.pack()
        tk.Button(btn_row, text="熄屏听", command=on_screen_off,
                  bg="#374151", fg="white", font=("Segoe UI", 9)).pack(side="left", padx=4)
        tk.Button(btn_row, text="家长", command=on_parent_mode_request,
                  bg="#374151", fg="white", font=("Segoe UI", 9)).pack(side="left", padx=4)
        self._stop = threading.Event()

    def set_remaining(self, seconds: int) -> None:
        text = f"剩余 {format_remaining(seconds)}"
        self.root.after(0, lambda: self.label.config(text=text))

    def show_lock(self, on_pin) -> None:
        """Open the full-screen lock window (in its own thread)."""
        from overlay import LockScreen
        lock = LockScreen(on_pin)
        threading.Thread(target=lock.run, daemon=True).start()

    def warn(self, seconds: int) -> None:
        top = tk.Toplevel(self.root)
        top.title("时间提醒")
        top.attributes("-topmost", True)
        top.geometry("320x120+{}+{}".format(
            (self.root.winfo_screenwidth() - 320) // 2,
            (self.root.winfo_screenheight() - 120) // 2))
        tk.Label(top, text=f"还剩 {seconds // 60} 分钟", font=("Segoe UI", 16, "bold")).pack(pady=16)
        tk.Label(top, text="时间用完后电脑会自动锁屏", font=("Segoe UI", 10)).pack()
        top.after(15000, top.destroy)  # auto-dismiss after 15 s

    def run(self) -> None:
        self.root.mainloop()


class LockScreen:
    """Full-screen lock. Returns the entered PIN via callback; never exits
    on its own. The service (SYSTEM) also enforces Win+L + re-lock, so
    killing this window does not free the session."""

    def __init__(self, on_pin):
        self.on_pin = on_pin
        self.root = tk.Tk()
        self.root.title("时间用完了")
        self.root.attributes("-topmost", True)
        self.root.attributes("-fullscreen", True)
        self.root.configure(bg="#111827")
        self.root.protocol("WM_DELETE_WINDOW", lambda: None)
        self.root.bind("<Alt-F4>", lambda e: "break")
        frame = tk.Frame(self.root, bg="#111827")
        frame.place(relx=0.5, rely=0.45, anchor="center")
        tk.Label(frame, text="今天的时间用完了", fg="white", bg="#111827",
                 font=("Segoe UI", 28, "bold")).pack(pady=12)
        tk.Label(frame, text="电脑已锁定。明天 0 点自动恢复，或请家长加时 / 输入家长 PIN。",
                 fg="#d1d5db", bg="#111827", font=("Segoe UI", 12)).pack(pady=8)
        self.entry = tk.Entry(frame, show="•", font=("Segoe UI", 18), width=12,
                              justify="center")
        self.entry.pack(pady=12)
        self.entry.bind("<Return>", lambda e: self._submit())
        tk.Button(frame, text="家长解锁", command=self._submit,
                  font=("Segoe UI", 14), bg="#2563eb", fg="white").pack(pady=8)
        self.msg = tk.Label(frame, text="", fg="#f87171", bg="#111827",
                            font=("Segoe UI", 11))
        self.msg.pack()

    def _submit(self) -> None:
        pin = self.entry.get().strip()
        self.entry.delete(0, "end")
        if self.on_pin(pin):
            self.root.destroy()
        else:
            self.msg.config(text="家长 PIN 不正确，请重试。")

    def run(self) -> None:
        self.root.mainloop()


def run_overlay_thread(remaining_getter, on_screen_off, on_parent_mode_request):
    """Start the countdown overlay in its own thread; returns the object."""
    overlay = CountdownOverlay(on_screen_off, on_parent_mode_request)
    t = threading.Thread(target=overlay.run, daemon=True)
    t.start()
    return overlay
