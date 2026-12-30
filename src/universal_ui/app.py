"""Aeroprobing Inc. - offline ESC configurator (Windows PC).

AM32-compatible ESC configuration/flashing tool.

GUI: tkinter (stdlib, no extra GUI dependency) + pyserial.
Two connection modes:
  FC passthrough: USB to Betaflight/iNav FC (MSP -> 4-way), ESCs 0..7;
                  Motors tab switches the same link back to MSP for
                  Betaflight-style motor test (MSP_SET_MOTOR)
  Direct:         USB-UART adapter on ESC signal wire, 19200 baud
No network access is used anywhere; firmware/settings are local files.
"""

import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import boards as boards_mod
from . import ed25519 as ed_mod
from . import esc as esc_mod
from . import motors as motors_mod
from . import settings as settings_mod
from .direct import DirectClient
from .fourway import FourWayClient
from .hexfile import load_firmware_segments
from .msp import MspClient
from .transport import SerialTransport, list_ports

APP_NAME = "Aeroprobing Inc."
BAUD_FC = 115200
BAUD_DIRECT = 19200


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} - ESC Configurator (offline)")
        self.geometry("1280x800")
        self.minsize(1100, 640)
        self.client = None
        self.transport = None
        self.layout = None
        self.signature = None
        self.esc_count = 0
        self.settings_buffer = None   # 192 bytes as read off the ESC
        self.settings_values = {}
        self._field_vars = {}         # key -> (spec, var, initial display)
        self._field_widgets = {}
        self._connecting = False
        # FC link state: None (not connected / Direct), "passthrough"
        # (4-way ESC link) or "msp" (Motors tab motor test). The two
        # FC modes share one serial port and are mutually exclusive:
        # ESC operations need passthrough, MSP_SET_MOTOR needs MSP.
        self.fc_link = None
        self.motor_session = None
        self._motor_poll_stop = threading.Event()
        self._motor_thread = None
        self._msp_lock = threading.Lock()
        # tkinter is not thread-safe: the motor poll thread must not
        # call after()/widgets directly (RuntimeError: main thread is
        # not in main loop). It enqueues UI work; a main-thread pump
        # scheduled with after() drains it.
        self._ui_queue = queue.Queue()
        # One serial operation at a time. Connect auto-reads the ESC;
        # pressing Read/Flash during that scan used to run a second
        # scan on the same port, the two interleaving frames and
        # discarding each other's replies -> "no response" on every
        # channel (bench 2026-12-26 log shows two scans interleaved).
        # The official configurator serializes via a command queue.
        self._op_lock = threading.Lock()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._apply_style()
        self._build()

    # ---------- UI ----------
    # Sunset-neon settings-menu theme: sunset
    # gradient header with palm silhouettes, deep-purple panels,
    # neon pink / cyan / orange accents, bold-italic uppercase
    # menu tabs. Original artwork drawn on a canvas; no game assets.
    # ttk "clam" is the theme that honours these colours on both
    # Windows and Linux; the native Windows theme ignores most.
    BG = "#150e24"          # deep purple-black page background
    PANEL = "#221638"       # card / panel
    PANEL_ALT = "#2b1c47"   # raised panel, hover
    INPUT_BG = "#180f2e"    # entry / combobox field
    BORDER = "#4a2f73"
    TEXT = "#f5eefc"
    MUTED = "#b8a8d9"
    ACCENT = "#ff2e88"      # neon pink (primary)
    ACCENT_HOT = "#ff5aa5"
    CYAN = "#2ee6d6"        # neon teal
    ORANGE = "#ff9a3d"      # sunset orange
    CARD_BG = BG
    HEADER_BG = "#2a1454"

    def _apply_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        base = ("Segoe UI", 10)
        style.configure(".", font=base, background=self.BG,
                        foreground=self.TEXT,
                        bordercolor=self.BORDER,
                        darkcolor=self.BG, lightcolor=self.PANEL_ALT,
                        troughcolor=self.INPUT_BG,
                        selectbackground=self.ACCENT,
                        selectforeground="#ffffff",
                        fieldbackground=self.INPUT_BG,
                        insertcolor=self.CYAN)
        style.configure("TFrame", background=self.BG)
        style.configure("TLabel", background=self.BG,
                        foreground=self.TEXT)
        style.configure("Card.TFrame", background=self.PANEL,
                        relief="solid", borderwidth=1,
                        bordercolor=self.BORDER)
        style.configure("Card.TLabel", background=self.PANEL,
                        foreground=self.TEXT)
        style.configure("Field.TLabel", background=self.PANEL,
                        foreground=self.MUTED, font=("Segoe UI", 9))
        style.configure("Group.TLabelframe", background=self.PANEL,
                        bordercolor=self.BORDER, relief="solid",
                        borderwidth=1)
        style.configure("Group.TLabelframe.Label",
                        background=self.PANEL, foreground=self.CYAN,
                        font=("Segoe UI", 10, "bold italic"))
        style.configure("TButton", padding=(12, 6),
                        background=self.PANEL_ALT,
                        foreground=self.TEXT,
                        bordercolor=self.BORDER,
                        font=("Segoe UI", 10, "bold"))
        style.map("TButton",
                  background=[("active", "#3d2566"),
                              ("pressed", self.ACCENT),
                              ("disabled", "#1d1332")],
                  foreground=[("active", "#ffffff"),
                              ("disabled", "#6f5f96")])
        style.configure("Accent.TButton", background=self.ACCENT,
                        foreground="#ffffff",
                        font=("Segoe UI", 10, "bold italic"),
                        bordercolor=self.ACCENT_HOT)
        style.map("Accent.TButton",
                  background=[("active", self.ACCENT_HOT),
                              ("pressed", "#d91e6e"),
                              ("disabled", "#5c2444")],
                  foreground=[("disabled", "#c9a3bc")])
        style.configure("Danger.TButton", background="#c21847",
                        foreground="#ffffff",
                        font=("Segoe UI", 10, "bold italic"),
                        bordercolor="#ff5a76")
        style.map("Danger.TButton",
                  background=[("active", "#e0245e"),
                              ("pressed", "#8f0f34")])
        # Menu tabs like a game settings screen: uppercase,
        # bold italic, selected tab filled neon pink.
        style.configure("TNotebook", background=self.BG,
                        borderwidth=0, tabmargins=(2, 6, 2, 0))
        style.configure("TNotebook.Tab", padding=(22, 9),
                        font=("Segoe UI", 11, "bold italic"),
                        background=self.PANEL,
                        foreground=self.MUTED,
                        bordercolor=self.BORDER)
        style.map("TNotebook.Tab",
                  background=[("selected", self.ACCENT),
                              ("active", self.PANEL_ALT)],
                  foreground=[("selected", "#ffffff"),
                              ("active", self.CYAN)])
        style.configure("Horizontal.TProgressbar",
                        background=self.ACCENT,
                        troughcolor=self.INPUT_BG,
                        bordercolor=self.BORDER,
                        borderwidth=1, thickness=10)
        style.configure("Status.TLabel", background="#1d1236",
                        foreground=self.CYAN,
                        font=("Segoe UI", 9, "bold"),
                        padding=(10, 5))
        style.configure("MotorValue.TLabel", background=self.PANEL,
                        font=("Segoe UI", 15, "bold italic"),
                        foreground=self.ACCENT_HOT)
        style.configure("MotorTitle.TLabel", background=self.PANEL,
                        foreground=self.TEXT,
                        font=("Segoe UI", 10, "bold italic"))
        style.configure("Telemetry.TLabel", background=self.PANEL,
                        font=("Consolas", 9), foreground=self.CYAN)
        style.configure("TCheckbutton", background=self.PANEL,
                        foreground=self.TEXT,
                        indicatorbackground=self.INPUT_BG,
                        indicatorforeground=self.ACCENT)
        style.map("TCheckbutton",
                  background=[("active", self.PANEL)],
                  indicatorbackground=[("selected", self.ACCENT)])
        style.configure("TRadiobutton", background=self.PANEL,
                        foreground=self.TEXT,
                        indicatorbackground=self.INPUT_BG,
                        indicatorforeground=self.ACCENT)
        style.map("TRadiobutton",
                  background=[("active", self.PANEL)],
                  indicatorbackground=[("selected", self.ACCENT)])
        for cls in ("TCombobox", "TSpinbox", "TEntry"):
            style.configure(cls, fieldbackground=self.INPUT_BG,
                            foreground=self.TEXT,
                            bordercolor=self.BORDER,
                            arrowcolor=self.ACCENT_HOT,
                            insertcolor=self.CYAN,
                            selectbackground=self.ACCENT,
                            selectforeground="#ffffff")
            style.map(cls,
                      fieldbackground=[("readonly", self.INPUT_BG),
                                       ("disabled", "#1d1332")],
                      foreground=[("disabled", "#6f5f96")])
        style.configure("Vertical.TScrollbar",
                        background=self.PANEL_ALT,
                        troughcolor=self.INPUT_BG,
                        bordercolor=self.BORDER,
                        arrowcolor=self.ACCENT_HOT)
        style.map("Vertical.TScrollbar",
                  background=[("active", self.ACCENT)])
        style.configure("Warning.TLabel", background="#3d1030",
                        foreground="#ffb3c8",
                        font=("Segoe UI", 10, "bold"),
                        padding=(10, 7))
        self.configure(background=self.BG)

    # Sunset header: vertical purple -> magenta -> orange gradient,
    # pale sun disc, dark palm silhouettes, italic display title.
    _SUNSET = ("#1d0b3d", "#341261", "#571b7d", "#8a1c7c",
               "#c22174", "#ff2e72", "#ff6a4d", "#ff9a3d")

    def _draw_header(self, event=None):
        canvas = self._header_canvas
        w = max(canvas.winfo_width(), 200)
        h = 88
        canvas.delete("all")
        # Smooth-interpolated sunset gradient (24 bands).
        stops = [tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))
                 for c in self._SUNSET]
        bands = 24
        for i in range(bands):
            t = i / (bands - 1) * (len(stops) - 1)
            lo = int(t)
            hi = min(lo + 1, len(stops) - 1)
            f = t - lo
            rgb = tuple(round(stops[lo][k] + (stops[hi][k] - stops[lo][k]) * f)
                        for k in range(3))
            y0 = h * i // bands
            y1 = h * (i + 1) // bands + 1
            canvas.create_rectangle(0, y0, w, y1,
                                    fill="#%02x%02x%02x" % rgb, width=0)
        # Sun disc, low on the horizon, right of centre, with
        # retro horizontal slits across its lower half.
        sx, sy, r = w - 210, 58, 34
        canvas.create_oval(sx - r, sy - r, sx + r, sy + r,
                           fill="#ffd9a0", width=0)
        for j, slit_y in enumerate(range(sy + 4, sy + r, 7)):
            canvas.create_rectangle(sx - r, slit_y, sx + r,
                                    slit_y + 2 + j,
                                    fill="#ff6a4d", width=0)
        canvas.create_oval(sx - r, sy - r, sx + r, sy + r,
                           outline="#fff3d6", width=2)
        # Horizon glow line.
        canvas.create_rectangle(0, h - 4, w, h, fill="#2ee6d6", width=0)
        self._draw_palm(canvas, w - 96, h, 1.0)
        self._draw_palm(canvas, w - 52, h, 0.72)
        # Title with neon shadow.
        canvas.create_text(23, 33, anchor="w", text=APP_NAME,
                           fill="#2ee6d6",
                           font=("Segoe UI", 26, "bold italic"))
        canvas.create_text(20, 30, anchor="w", text=APP_NAME,
                           fill="#ffffff",
                           font=("Segoe UI", 26, "bold italic"))
        canvas.create_text(
            22, 62, anchor="w",
            text="E S C   C O N F I G U R A T O R   ·   O F F L I N E",
            fill="#ffe3f1", font=("Segoe UI", 10, "bold"))

    @staticmethod
    def _draw_palm(canvas, x, ground, scale):
        """Dark palm silhouette: curved trunk + drooping fronds."""
        ink = "#120826"
        top_x = x + 16 * scale
        top_y = ground - 62 * scale
        canvas.create_line(x, ground, x + 4 * scale, ground - 30 * scale,
                           top_x, top_y, fill=ink,
                           width=max(2, int(5 * scale)), smooth=True,
                           capstyle="round")
        for dx, dy, cx, cy in ((-34, 12, -20, -16), (-26, 22, -18, -8),
                               (-8, 28, -8, -14), (12, 28, 6, -14),
                               (30, 20, 20, -10), (38, 6, 24, -16),
                               (24, -8, 14, -18), (-20, -10, -14, -18)):
            canvas.create_line(
                top_x, top_y,
                top_x + cx * scale, top_y + cy * scale,
                top_x + dx * scale, top_y + dy * scale,
                fill=ink, width=max(2, int(3.5 * scale)),
                smooth=True, capstyle="round")

    def _set_status(self, text):
        self.after(0, lambda: self.status_var.set(text))

    def _build(self):
        self._header_canvas = tk.Canvas(self, height=88,
                                        highlightthickness=0,
                                        bg=self.HEADER_BG)
        self._header_canvas.pack(fill="x")
        self._header_canvas.bind("<Configure>", self._draw_header)
        self.after(0, self._draw_header)
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(body, width=300)
        right.pack(side="right", fill="y", padx=(0, 8), pady=(8, 8))
        right.pack_propagate(False)
        self._build_board_panel(right)
        top = ttk.Frame(left, style="Card.TFrame", padding=8)
        top.pack(fill="x", padx=8, pady=(8, 0))
        ttk.Label(top, text="Port:", style="Card.TLabel").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(top, textvariable=self.port_var, width=28)
        self.port_box.pack(side="left", padx=4)
        ttk.Button(top, text="Refresh", command=self.refresh_ports).pack(side="left")
        self.mode_var = tk.StringVar(value="fc")
        ttk.Radiobutton(top, text="FC passthrough", variable=self.mode_var,
                        value="fc").pack(side="left", padx=(12, 2))
        ttk.Radiobutton(top, text="Direct 19200", variable=self.mode_var,
                        value="direct").pack(side="left")
        self.connect_btn = ttk.Button(top, text="Connect",
                                      style="Accent.TButton",
                                      command=self.toggle_connect)
        self.connect_btn.pack(side="left", padx=12)
        self.refresh_ports()

        mid = ttk.Frame(left, style="Card.TFrame", padding=8)
        mid.pack(fill="x", padx=8, pady=(6, 0))
        ttk.Label(mid, text="ESC:", style="Card.TLabel").pack(side="left")
        # Display ESC 1..N like official configurators; the 4-way
        # channel param is 0-based (ESC 1 = channel 0).
        self.esc_var = tk.IntVar(value=1)
        self.esc_box = ttk.Combobox(mid, textvariable=self.esc_var, width=6,
                                    values=list(range(1, 9)), state="readonly")
        self.esc_box.pack(side="left", padx=4)
        for label, fn in [("Read ESC", self.read_esc),
                          ("Save settings", self.save_settings),
                          ("Flash firmware...", self.flash),
                          ("Backup settings", self.backup_settings),
                          ("Restore settings...", self.restore_settings)]:
            ttk.Button(mid, text=label, command=lambda f=fn: self.run_bg(f)).pack(
                side="left", padx=4)
        ttk.Button(mid, text="Load defaults",
                   command=self.load_defaults).pack(side="left", padx=4)

        self.info = tk.Text(left, height=4, state="disabled",
                            font=("Consolas", 10), bg=self.PANEL,
                            fg=self.TEXT,
                            insertbackground=self.CYAN, relief="solid", borderwidth=1,
                            highlightthickness=0, padx=8, pady=6)
        self.info.pack(fill="x", padx=8, pady=(6, 0))
        self.progress = ttk.Progressbar(left, mode="determinate")
        self.progress.pack(fill="x", padx=8, pady=4)

        self.status_var = tk.StringVar(value="Not connected")
        ttk.Label(left, textvariable=self.status_var,
                  style="Status.TLabel").pack(fill="x", side="bottom",
                                               padx=8, pady=(0, 8))
        # Same split as the official configurator: Base settings + Tune,
        # plus a Betaflight-style Motors tab for FC motor output test.
        notebook = ttk.Notebook(left)
        notebook.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        settings_tab = ttk.Frame(notebook)
        tune_tab = ttk.Frame(notebook)
        self.motors_tab = ttk.Frame(notebook)
        notebook.add(settings_tab, text="SETTINGS")
        notebook.add(tune_tab, text="TUNE")
        notebook.add(self.motors_tab, text="MOTORS")
        self.notebook = notebook
        notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self._build_settings_tab(settings_tab)
        self._build_tune_tab(tune_tab)
        self._build_motors_tab(self.motors_tab)
        ttk.Label(right, text="LOG", style="Group.TLabelframe.Label").pack(anchor="w", pady=(8, 2))
        self.log_text = tk.Text(right, height=14, state="disabled", wrap="word",
                                font=("Consolas", 10), bg="#0d0820",
                                fg="#a5f3fc", insertbackground=self.CYAN,
                                relief="flat", padx=8, pady=6)
        self.log_text.pack(fill="both", expand=True)
        self.after(100, self._pump_ui_queue)

    # Right column: board photo + model/version (always visible),
    # Log below it (always on top, no tab).
    def _build_board_panel(self, parent):
        card = ttk.Frame(parent, style="Card.TFrame", padding=8)
        card.pack(fill="x")
        self.board_canvas = tk.Canvas(card, width=268, height=190,
                                      bg="#0d0820", highlightthickness=1,
                                      highlightbackground=self.BORDER,
                                      cursor="hand2")
        self.board_canvas.pack(fill="x")
        self.board_canvas.bind("<Button-1>", self._choose_board_photo)
        self._board_photo = None
        self._draw_board_placeholder()
        self.board_model_var = tk.StringVar(value="Model: -")
        self.board_hw_var = tk.StringVar(value="Hardware: -")
        self.board_version_var = tk.StringVar(value="Firmware: -")
        ttk.Label(card, textvariable=self.board_model_var,
                  style="MotorTitle.TLabel").pack(anchor="w", pady=(6, 0))
        ttk.Label(card, textvariable=self.board_hw_var,
                  style="Card.TLabel", wraplength=238).pack(anchor="w")
        ttk.Label(card, textvariable=self.board_version_var,
                  style="Card.TLabel", wraplength=238).pack(anchor="w")

    def _draw_board_placeholder(self):
        c = self.board_canvas
        c.delete("all")
        # Stylised PCB placeholder until a real board photo is set
        # (click the panel; PNG/GIF, JPG if Pillow is installed).
        c.create_rectangle(24, 24, 244, 150, fill="#14532d",
                           outline="#2ee6d6", width=2)
        for x in range(40, 240, 28):
            c.create_line(x, 24, x, 150, fill="#1b6b3a")
        for y in range(42, 150, 24):
            c.create_line(24, y, 244, y, fill="#1b6b3a")
        c.create_rectangle(104, 58, 164, 118, fill="#111827",
                           outline="#9ca3af")
        c.create_text(134, 88, text="ESC", fill="#f5eefc",
                      font=("Segoe UI", 13, "bold italic"))
        for x in (44, 70, 198, 224):
            c.create_oval(x - 7, 36, x + 7, 50, fill="#d4af37", width=0)
            c.create_oval(x - 7, 124, x + 7, 138, fill="#d4af37", width=0)
        c.create_text(134, 170, text="Click to set board photo",
                      fill=self.MUTED, font=("Segoe UI", 9, "italic"))

    def _choose_board_photo(self, _event=None):
        path = filedialog.askopenfilename(
            title="Select board photo",
            filetypes=[("Images", "*.png *.gif *.jpg *.jpeg"),
                       ("All files", "*.*")])
        if not path:
            return
        try:
            try:
                from PIL import Image, ImageTk
                img = Image.open(path)
                img.thumbnail((268, 190))
                photo = ImageTk.PhotoImage(img)
            except ImportError:
                photo = tk.PhotoImage(file=path)
                while photo.width() > 268 or photo.height() > 190:
                    photo = photo.subsample(2, 2)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Cannot load photo: {e}")
            return
        self._board_photo = photo
        c = self.board_canvas
        c.delete("all")
        c.create_image(134, 95, image=photo)
        self.log(f"board photo set: {path}")

    def _show_board_photo(self, board_key):
        """Show the detected board's embedded photo (main thread)."""
        data = boards_mod.board_photo_png_base64(board_key)
        if not data:
            self._draw_board_placeholder()
            return
        try:
            photo = tk.PhotoImage(data=data)
        except Exception:
            self._draw_board_placeholder()
            return
        self._board_photo = photo
        c = self.board_canvas
        c.delete("all")
        c.create_image(134, 95, image=photo)

    def _set_board_info(self, model, version, hardware="-",
                        board_key=None):
        def _set():
            self.board_model_var.set(f"Model: {model}")
            self.board_hw_var.set(f"Hardware: {hardware}")
            self.board_version_var.set(version)
            self._show_board_photo(board_key)
        self.after(0, _set)


    def _pump_ui_queue(self):
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._append(self.log_text, str(payload) + "\n")
                elif kind == "motor_ui":
                    self._update_motor_ui(payload)
                elif kind == "motor_lost":
                    self._motor_link_lost()
        except queue.Empty:
            pass
        self.after(100, self._pump_ui_queue)

    def _queue_log(self, msg):
        self._ui_queue.put(("log", msg))

    def _build_settings_tab(self, parent):
        canvas = tk.Canvas(parent, highlightthickness=0, bg=self.BG)
        scrollbar = ttk.Scrollbar(parent, orient="vertical",
                                  command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self.settings_frame = ttk.Frame(canvas, padding=8,
                                        style="Card.TFrame")
        window = canvas.create_window((0, 0), window=self.settings_frame,
                                      anchor="nw")
        self.settings_frame.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(window, width=e.width))
        ttk.Label(self.settings_frame,
                  text="Connect and Read ESC to load settings.").pack(
                      anchor="w")

    def _build_tune_tab(self, parent):
        frame = ttk.Frame(parent, padding=8)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Startup tune (RTTTL). Empty = default "
                              "beeps. Save settings writes it.").pack(
                                  anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="Preset:").pack(side="left")
        self.tune_preset_var = tk.StringVar()
        preset = ttk.Combobox(
            row, textvariable=self.tune_preset_var, width=32,
            values=list(settings_mod.TUNE_PRESETS), state="readonly")
        preset.pack(side="left", padx=4)
        preset.bind("<<ComboboxSelected>>", self._apply_tune_preset)
        ttk.Button(row, text="Clear tune",
                   command=lambda: self._set_tune_text("")).pack(side="left")
        self.tune_text = tk.Text(frame, height=6,
                                 font=("Consolas", 11), bg=self.INPUT_BG, fg=self.TEXT,
                                 insertbackground=self.CYAN,
                                 relief="solid", borderwidth=1,
                                 highlightthickness=0, padx=8, pady=6)
        self.tune_text.pack(fill="x")
        ttk.Label(frame, text="Example: Tune:d=4,o=5,b=120:c,e,g,c6  "
                              "(d=default duration, o=octave, b=bpm; "
                              "p=pause, #=sharp, .=dotted)").pack(
                                  anchor="w", pady=4)
        self._tune_initial = ""

    def _build_motors_tab(self, parent):
        frame = ttk.Frame(parent, padding=8)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, style="Warning.TLabel",
                  text="WARNING: motor test spins real motors. Remove "
                       "props before enabling. FC must be disarmed; "
                       "battery power is required for motors to turn."
                  ).pack(fill="x")
        row = ttk.Frame(frame, style="Card.TFrame", padding=6)
        row.pack(fill="x", pady=6)
        self.motor_mode_btn = ttk.Button(
            row, text="Switch FC to motor mode (MSP)",
            command=lambda: self.run_bg(self.switch_to_motor_mode))
        self.motor_mode_btn.pack(side="left")
        self.passthrough_btn = ttk.Button(
            row, text="Back to ESC passthrough",
            command=lambda: self.run_bg(self.switch_to_passthrough),
            state="disabled")
        self.passthrough_btn.pack(side="left", padx=6)
        self.motor_status = ttk.Label(
            row, style="Card.TLabel",
            text="Connect in FC passthrough mode first, then "
                      "switch here for motor test.")
        self.motor_status.pack(side="left", padx=6)

        safety_row = ttk.Frame(frame, style="Card.TFrame", padding=6)
        safety_row.pack(fill="x", pady=4)
        self.motor_safety_var = tk.BooleanVar(value=False)
        self.motor_safety_btn = ttk.Checkbutton(
            safety_row,
            text="I understand the risks - props removed, enable "
                 "motor test",
            variable=self.motor_safety_var,
            command=self._on_motor_safety, state="disabled")
        self.motor_safety_btn.pack(side="left")
        ttk.Button(safety_row, text="STOP all motors",
                   style="Danger.TButton",
                   command=self._on_motor_stop).pack(side="left", padx=12)
        self.motor_battery = ttk.Label(safety_row, text="",
                                       style="Card.TLabel")
        self.motor_battery.pack(side="left", padx=6)

        # Sliders are (re)built when the FC reports its motor count.
        self.motor_sliders_frame = ttk.Frame(frame)
        self.motor_sliders_frame.pack(fill="both", expand=True, pady=6)
        self._motor_slider_vars = []
        self._motor_value_labels = []
        self._motor_telemetry_labels = []
        self._build_motor_sliders(4)

    def _build_motor_sliders(self, motor_count):
        for child in self.motor_sliders_frame.winfo_children():
            child.destroy()
        self._motor_slider_vars = []
        self._motor_value_labels = []
        self._motor_telemetry_labels = []

        def add_slider(column, title, on_change):
            cell = ttk.Frame(self.motor_sliders_frame, padding=8,
                             style="Card.TFrame")
            cell.grid(row=0, column=column, sticky="n", padx=6)
            ttk.Label(cell, text=title,
                      style="MotorTitle.TLabel").pack()
            var = tk.IntVar(value=motors_mod.MOTOR_MIN)
            scale = tk.Scale(cell, from_=motors_mod.MOTOR_MAX,
                             to=motors_mod.MOTOR_MIN, resolution=1,
                             orient="vertical", length=190,
                             variable=var, showvalue=False,
                             troughcolor="#33204f",
                             bg=self.PANEL, fg=self.TEXT,
                             highlightthickness=0, sliderrelief="flat",
                             activebackground=self.ACCENT,
                             state="disabled",
                             command=lambda _v, f=on_change: f())
            scale.pack()
            value = ttk.Label(cell, text=str(motors_mod.MOTOR_MIN),
                              style="MotorValue.TLabel")
            value.pack()
            telemetry = ttk.Label(cell, text="", justify="center",
                                  style="Telemetry.TLabel")
            telemetry.pack()
            return var, scale, value, telemetry

        (self._master_var, self._master_scale,
         self._master_value_label, _t) = add_slider(
            0, "Master", self._on_master_slider)
        for i in range(motor_count):
            var, scale, value, telemetry = add_slider(
                i + 1, f"Motor {i + 1}",
                lambda i=i: self._on_motor_slider(i))
            self._motor_slider_vars.append(var)
            self._motor_value_labels.append(value)
            self._motor_telemetry_labels.append(telemetry)
            if not hasattr(self, "_motor_scales"):
                self._motor_scales = []
            if i == 0:
                self._motor_scales = []
            self._motor_scales.append(scale)

    def _set_motor_sliders_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        self._master_scale.configure(state=state)
        for scale in getattr(self, "_motor_scales", []):
            scale.configure(state=state)

    def _reset_motor_sliders(self):
        self._master_var.set(motors_mod.MOTOR_MIN)
        self._master_value_label.configure(text=str(motors_mod.MOTOR_MIN))
        for var, label in zip(self._motor_slider_vars,
                              self._motor_value_labels):
            var.set(motors_mod.MOTOR_MIN)
            label.configure(text=str(motors_mod.MOTOR_MIN))

    def _on_motor_slider(self, index):
        value = self._motor_slider_vars[index].get()
        self._motor_value_labels[index].configure(text=str(value))
        if self.motor_session is not None:
            self.motor_session.set_value(index, value)

    def _on_master_slider(self):
        value = self._master_var.get()
        self._master_value_label.configure(text=str(value))
        for var, label in zip(self._motor_slider_vars,
                              self._motor_value_labels):
            var.set(value)
            label.configure(text=str(value))
        if self.motor_session is not None:
            self.motor_session.set_master(value)

    def _on_motor_safety(self):
        on = self.motor_safety_var.get()
        session = self.motor_session
        if session is None:
            self.motor_safety_var.set(False)
            return
        if on:
            if not session.set_safety(True):
                self.motor_safety_var.set(False)
                messagebox.showwarning(
                    APP_NAME,
                    "FC is ARMED. Disarm before motor test.")
                return
            self._set_motor_sliders_enabled(True)
        else:
            self._set_motor_sliders_enabled(False)
            self._reset_motor_sliders()
            # Sending the stop frame must not race the poll thread.
            def _stop():
                with self._msp_lock:
                    try:
                        session.set_safety(False)
                    except Exception as e:
                        self._queue_log(f"motor stop send failed: {e}")
            threading.Thread(target=_stop, daemon=True).start()

    def _on_motor_stop(self):
        self._reset_motor_sliders()
        session = self.motor_session
        if session is None:
            return
        def _stop():
            with self._msp_lock:
                try:
                    session.stop()
                    self._queue_log("motors stopped (all 1000)")
                except Exception as e:
                    self._queue_log(f"motor stop send failed: {e}")
        threading.Thread(target=_stop, daemon=True).start()

    def _on_tab_changed(self, _event=None):
        # Like Betaflight Configurator, leaving the Motors tab ends
        # the motor test: safety switch off, sliders reset, stop sent.
        try:
            current = self.notebook.select()
        except tk.TclError:
            return
        if current != str(self.motors_tab) \
                and self.motor_safety_var.get():
            self.motor_safety_var.set(False)
            self._on_motor_safety()
            self.log("left Motors tab: motor test disabled")

    # ---------- motor mode switching ----------
    def switch_to_motor_mode(self):
        if self.transport is None or self.fc_link != "passthrough":
            raise RuntimeError(
                "Connect in FC passthrough mode first, then switch "
                "to motor mode")
        msp = MspClient(self.transport, self.log)
        with self._msp_lock:
            msp.exit_passthrough()
            try:
                config = motors_mod.parse_motor_config(
                    msp.request(motors_mod.MSP_MOTOR_CONFIG, timeout=1.0))
            except Exception as e:
                config = {"motor_count": 0}
                self.log(f"MSP_MOTOR_CONFIG unavailable ({e}); "
                         "assuming ESC count motors")
            motor_count = config.get("motor_count") or self.esc_count or 4
            session = motors_mod.MotorSession(msp, motor_count,
                                      self._queue_log)
            session.tick()  # first status/outputs/telemetry read
        self.motor_session = session
        self.fc_link = "msp"
        self._motor_poll_stop.clear()
        self._motor_thread = threading.Thread(
            target=self._motor_poll_loop, daemon=True)
        self._motor_thread.start()

        def _ui():
            self._build_motor_sliders(session.motor_count)
            self.motor_safety_var.set(False)
            self.motor_safety_btn.configure(state="normal")
            self.motor_mode_btn.configure(state="disabled")
            self.passthrough_btn.configure(state="normal")
            self.motor_status.configure(
                text=f"Motor mode (MSP): {session.motor_count} motors, "
                     f"minthrottle {config.get('min_throttle')} "
                     f"maxthrottle {config.get('max_throttle')} "
                     f"mincommand {config.get('min_command')}"
                     + (" - ARMED, disarm to test" if session.armed
                        else " - disarmed"))
        self.after(0, _ui)
        self._set_status("Motor mode (MSP) - ESC settings unavailable")
        self.log("FC switched to MSP motor mode; ESC Read/Save/Flash "
                 "are unavailable until switching back to passthrough")

    def switch_to_passthrough(self):
        if self.transport is None or self.fc_link != "msp":
            raise RuntimeError("FC is not in MSP motor mode")
        self._stop_motor_polling()
        session, self.motor_session = self.motor_session, None
        if session is not None and session.safety:
            try:
                session.set_safety(False)
            except Exception as e:
                self._queue_log(f"motor stop send failed: {e}")
        msp = MspClient(self.transport, self.log)
        with self._msp_lock:
            self.esc_count = msp.enter_passthrough() or self.esc_count
        self.client = FourWayClient(self.transport, self.log)
        self.fc_link = "passthrough"

        def _ui():
            self.motor_safety_var.set(False)
            self.motor_safety_btn.configure(state="disabled")
            self._set_motor_sliders_enabled(False)
            self._reset_motor_sliders()
            self.motor_mode_btn.configure(state="normal")
            self.passthrough_btn.configure(state="disabled")
            self.motor_status.configure(
                text="ESC passthrough mode. Power-cycle the ESC, "
                     "then Read.")
        self.after(0, _ui)
        self._set_status("ESC passthrough - power-cycle ESC, then Read")
        self.log(f"back to ESC passthrough, ESC count {self.esc_count}; "
                 "power-cycle the ESC before Read if its bootloader "
                 "window has passed")

    def _stop_motor_polling(self):
        self._motor_poll_stop.set()
        thread, self._motor_thread = self._motor_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    def _motor_poll_loop(self):
        while not self._motor_poll_stop.is_set():
            session = self.motor_session
            if session is None or self.fc_link != "msp":
                return
            try:
                with self._msp_lock:
                    session.tick()
            except Exception as e:
                self._queue_log(f"motor poll failed: {e}; "
                                "motor test disabled")
                self._ui_queue.put(("motor_lost", None))
                return
            self._ui_queue.put(("motor_ui", session))
            self._motor_poll_stop.wait(0.2)

    def _motor_link_lost(self):
        self.motor_safety_var.set(False)
        self._set_motor_sliders_enabled(False)
        self._reset_motor_sliders()
        if self.motor_session is not None:
            self.motor_session.safety = False
            self.motor_session.values = [motors_mod.MOTOR_MIN] * \
                motors_mod.MAX_MOTORS
        self.motor_status.configure(
            text="Motor link lost. Switch back to passthrough or "
                 "disconnect/reconnect.")

    def _update_motor_ui(self, session):
        if session is not self.motor_session:
            return
        if session.armed and self.motor_safety_var.get():
            self.motor_safety_var.set(False)
            self._set_motor_sliders_enabled(False)
            self._reset_motor_sliders()
        battery = session.battery or {}
        parts = ["ARMED" if session.armed else "disarmed"]
        if battery.get("voltage") is not None:
            parts.append(f"{battery['voltage']:.2f} V")
        if battery.get("current") is not None:
            parts.append(f"{battery['current']:.2f} A")
        if battery.get("mah_drawn") is not None:
            parts.append(f"{battery['mah_drawn']} mAh")
        self.motor_battery.configure(text="  ".join(parts))
        for i, label in enumerate(self._motor_telemetry_labels):
            lines = []
            if i < len(session.outputs):
                lines.append(f"out {session.outputs[i]}")
            if i < len(session.telemetry):
                t = session.telemetry[i]
                lines.append(f"R {t['rpm']} rpm")
                lines.append(f"E {t['invalid_percent']:.2f}%")
                if t["temperature"]:
                    lines.append(f"T {t['temperature']} C")
                if t["voltage"]:
                    lines.append(f"{t['voltage']:.2f} V "
                                 f"{t['current']:.2f} A")
            label.configure(text="\n".join(lines))

    def _set_tune_text(self, text):
        self.tune_text.delete("1.0", "end")
        self.tune_text.insert("1.0", text)

    def _apply_tune_preset(self, _event=None):
        self._set_tune_text(
            settings_mod.TUNE_PRESETS.get(self.tune_preset_var.get(), ""))

    def _populate_settings(self, buffer):
        """Rebuild the settings form from a 192-byte block (UI thread)."""
        values = settings_mod.parse_settings(buffer)
        self.settings_buffer = bytes(buffer)
        self.settings_values = values
        layout_version = values.get("LAYOUT_REVISION", 0)
        fw = (values.get("MAIN_REVISION", 0), values.get("SUB_REVISION", 0))
        specs = settings_mod.field_specs(layout_version, fw)
        for child in self.settings_frame.winfo_children():
            child.destroy()
        self._field_vars = {}
        self._field_widgets = {}
        groups = {}
        for spec in specs:
            if spec.group not in groups:
                group = ttk.LabelFrame(self.settings_frame,
                                       text=spec.group, padding=8,
                                       style="Group.TLabelframe")
                group.pack(fill="x", pady=4)
                for col in range(3):
                    group.columnconfigure(col, weight=1, uniform="col")
                groups[spec.group] = [group, 0]
            group, count = groups[spec.group]
            row, col = divmod(count, 3)
            groups[spec.group][1] = count + 1
            cell = ttk.Frame(group, padding=2, style="Card.TFrame")
            cell.grid(row=row, column=col, sticky="w", padx=6, pady=2)
            raw = values.get(spec.key, settings_mod.DEFAULT_RAW.get(spec.key, 0))
            display = spec.to_display(raw)
            if spec.kind == "bool":
                var = tk.BooleanVar(value=bool(raw))
                widget = ttk.Checkbutton(cell, text=spec.label, variable=var,
                                         command=self._refresh_dependencies)
                widget.pack(anchor="w")
                initial = bool(raw)
            elif spec.kind == "select":
                labels = [label for _r, label in spec.options]
                current = next((label for r, label in spec.options
                                if r == raw), labels[0] if labels else "")
                var = tk.StringVar(value=current)
                ttk.Label(cell, text=spec.label,
                          style="Field.TLabel").pack(anchor="w")
                widget = ttk.Combobox(cell, textvariable=var, values=labels,
                                      state="readonly", width=34)
                widget.pack(anchor="w")
                widget.bind("<<ComboboxSelected>>",
                            lambda _e: self._refresh_dependencies())
                initial = current
            else:
                # StringVar, not DoubleVar: the text is the exact
                # decimal at the field's resolution (16.0, 3.05,
                # 15.9375). A DoubleVar + fixed spinbox format
                # either truncates decimals (5.5 shown as 6) or
                # pads them (16.00).
                clamped = min(max(display, spec.minimum), spec.maximum)
                initial = spec.format_value(clamped, fixed=True)
                var = tk.StringVar(value=initial)
                ttk.Label(cell, text=spec.label,
                          style="Field.TLabel").pack(anchor="w")
                widget = ttk.Spinbox(
                    cell, textvariable=var, from_=spec.minimum,
                    to=spec.maximum, increment=spec.step, width=14,
                    format=f"%.{spec.decimals}f")
                widget.pack(side="left")
                widget.bind("<FocusOut>",
                            lambda _e, sp=spec, v=var:
                            self._snap_numeric(sp, v))
                widget.bind("<Return>",
                            lambda _e, sp=spec, v=var:
                            self._snap_numeric(sp, v))
                if spec.unit:
                    ttk.Label(cell, text=spec.unit,
                              style="Field.TLabel").pack(side="left",
                                                          padx=2)
            self._field_vars[spec.key] = (spec, var, initial)
            self._field_widgets[spec.key] = widget
        tune = settings_mod.melody_to_rtttl(
            values.get("STARTUP_MELODY", bytes(128)))
        self._set_tune_text(tune)
        self._tune_initial = tune
        self._refresh_dependencies()

    def _snap_numeric(self, spec, var):
        """Reformat a numeric field to the nearest value the ESC
        can actually hold, at exact decimal resolution. Invalid
        text is left alone so Save reports it instead of silently
        reverting the user's edit."""
        try:
            display = float(var.get())
        except (TypeError, ValueError):
            return
        clamped = min(max(display, spec.minimum), spec.maximum)
        snapped = spec.to_display(spec.to_raw(clamped))
        var.set(spec.format_value(snapped, fixed=True))

    def _refresh_dependencies(self):
        def raw_of(key):
            entry = self._field_vars.get(key)
            if not entry:
                return None
            spec, var, _initial = entry
            try:
                return self._var_to_raw(spec, var)
            except Exception:
                return None

        disabled = set()
        if raw_of("AUTO_ADVANCE"):
            disabled.add("TIMING_ADVANCE")
        if (raw_of("VARIABLE_PWM_FREQUENCY") or 0) > 1:
            disabled.add("PWM_FREQUENCY")
        if not raw_of("SINUSOIDAL_STARTUP") or raw_of("RC_CAR_REVERSING"):
            disabled.update(("SINE_MODE_RANGE", "SINE_MODE_POWER"))
        if not raw_of("BRAKE_ON_STOP") or raw_of("RC_CAR_REVERSING"):
            disabled.add("BRAKE_STRENGTH")
        if raw_of("RC_CAR_REVERSING"):
            disabled.add("RUNNING_BRAKE_LEVEL")
        if raw_of("BRAKE_ON_STOP") != 2:
            disabled.add("ACTIVE_BRAKE_POWER")
        if not raw_of("LOW_VOLTAGE_CUTOFF"):
            disabled.add("LOW_VOLTAGE_THRESHOLD")
        if raw_of("LOW_VOLTAGE_CUTOFF") != 2:
            disabled.add("ABSOLUTE_VOLTAGE_CUTOFF")
        for key, widget in self._field_widgets.items():
            try:
                widget.configure(
                    state="disabled" if key in disabled else
                    ("readonly" if isinstance(widget, ttk.Combobox)
                     else "normal"))
            except tk.TclError:
                pass

    @staticmethod
    def _var_to_raw(spec, var):
        if spec.kind == "bool":
            return 1 if var.get() else 0
        if spec.kind == "select":
            for raw, label in spec.options:
                if label == var.get():
                    return raw
            raise settings_mod.SettingsError(
                f"{spec.label}: unknown option {var.get()!r}")
        try:
            display = float(var.get())
        except (TypeError, ValueError):
            raise settings_mod.SettingsError(
                f"{spec.label}: {var.get()!r} is not a number") from None
        if not spec.minimum - 1e-9 <= display <= spec.maximum + 1e-9:
            raise settings_mod.SettingsError(
                f"{spec.label}: {display} outside "
                f"{spec.minimum}..{spec.maximum}")
        return spec.to_raw(display)

    def _collect_changes(self):
        """(changes dict, human-readable lines) vs the read buffer."""
        changes, lines = {}, []
        for key, (spec, var, initial) in self._field_vars.items():
            if var.get() == initial:
                continue
            raw = self._var_to_raw(spec, var)
            old_raw = self.settings_values.get(key)
            if raw == old_raw:
                continue
            changes[key] = raw
            old = spec.format_display(spec.to_display(old_raw)) \
                if old_raw is not None else "?"
            new = spec.format_display(spec.to_display(raw))
            lines.append(f"{spec.label}: {old} -> {new}")
        tune_text = self.tune_text.get("1.0", "end").strip()
        if tune_text != self._tune_initial.strip():
            changes["STARTUP_MELODY"] = settings_mod.rtttl_to_melody(tune_text)
            lines.append("Startup tune: "
                         + (tune_text or "(default beeps)"))
        return changes, lines

    def load_defaults(self):
        if self.settings_buffer is None:
            messagebox.showwarning(APP_NAME,
                                   "Read ESC first, then load defaults")
            return
        layout_version = self.settings_values.get("LAYOUT_REVISION", 0)
        for key, (spec, var, _initial) in self._field_vars.items():
            raw = settings_mod.DEFAULT_RAW.get(key)
            if raw is None:
                continue
            if key == "TIMING_ADVANCE" and layout_version \
                    and layout_version < 3:
                raw = 2  # old 4-step format: 15 degrees
            if spec.kind == "bool":
                var.set(bool(raw))
            elif spec.kind == "select":
                var.set(next((label for r, label in spec.options
                              if r == raw), var.get()))
            else:
                var.set(spec.format_value(
                    min(max(spec.to_display(raw), spec.minimum),
                        spec.maximum), fixed=True))
        self._refresh_dependencies()
        self.log("defaults loaded into editor (not written until "
                 "Save settings)")

    def refresh_ports(self):
        ports = list_ports()
        self.port_box["values"] = [p for p, _ in ports]
        if ports and not self.port_var.get():
            self.port_var.set(ports[0][0])

    def log(self, msg):
        self.after(0, self._append, self.log_text, str(msg) + "\n")

    def set_info(self, text):
        def _set():
            self.info.configure(state="normal")
            self.info.delete("1.0", "end")
            self.info.insert("end", text)
            self.info.configure(state="disabled")
        self.after(0, _set)

    @staticmethod
    def _append(widget, text):
        widget.configure(state="normal")
        widget.insert("end", text)
        widget.see("end")
        widget.configure(state="disabled")

    def run_bg(self, fn):
        threading.Thread(target=self._guard, args=(fn,), daemon=True).start()

    def _guard(self, fn):
        if not self._op_lock.acquire(blocking=False):
            self.log("busy: another operation is running, ignored")
            return
        try:
            fn()
        except Exception as e:
            self.log(f"ERROR: {e}")
            self.after(0, lambda e=e: messagebox.showerror(APP_NAME, str(e)))
        finally:
            self._op_lock.release()

    def _progress(self, done, total):
        self.after(0, lambda: self.progress.configure(
            maximum=total, value=done))

    # ---------- connection ----------
    def _on_close(self):
        self._disconnect()
        self.destroy()

    def _disconnect(self):
        if self.fc_link == "msp":
            # Stop motors before dropping the link; older Betaflight
            # keeps the last motor_disarmed values if USB just goes
            # away, so never close the port with sliders raised.
            self._stop_motor_polling()
            session, self.motor_session = self.motor_session, None
            if session is not None and session.safety:
                try:
                    with self._msp_lock:
                        session.set_safety(False)
                except Exception:
                    pass
        elif self.client is not None:
            try:
                self.client.exit()
            except Exception:
                pass
        if self.transport is not None:
            self.transport.close()
        self.client = self.transport = None
        self.fc_link = None
        self.motor_session = None
        self.layout = None
        self.signature = None
        self.settings_buffer = None
        self.connect_btn.configure(text="Connect", state="normal")
        self.motor_safety_var.set(False)
        self.motor_safety_btn.configure(state="disabled")
        self._set_motor_sliders_enabled(False)
        self._reset_motor_sliders()
        self.motor_mode_btn.configure(state="normal")
        self.passthrough_btn.configure(state="disabled")
        self.motor_status.configure(
            text="Connect in FC passthrough mode first, then "
                 "switch here for motor test.")
        self.status_var.set("Not connected")
        self._set_board_info("-", "Firmware: -")

    def toggle_connect(self):
        if self._connecting:
            return
        if self.client is not None or self.transport is not None:
            self._disconnect()
            self.log("disconnected")
            return
        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning(APP_NAME, "Select a serial port first")
            return
        self.run_bg(lambda: self._connect(port))

    def _connect(self, port):
        mode = self.mode_var.get()
        baud = BAUD_FC if mode == "fc" else BAUD_DIRECT
        self._connecting = True
        self.after(0, lambda: self.connect_btn.configure(
            text="Connecting...", state="disabled"))
        transport = None
        try:
            transport = SerialTransport(port, baud)
            if mode == "fc":
                info = MspClient(transport, self.log).handshake()
                self.esc_count = info["esc_count"] or 4
                client = FourWayClient(transport, self.log)
                self.fc_link = "passthrough"
                self.log(f"4-way ready, ESC count {self.esc_count}")
                self.after(0, lambda: self.esc_box.configure(
                    values=list(range(1, self.esc_count + 1))))
            else:
                self.esc_count = 1
                client = DirectClient(transport, self.log)
                self.fc_link = None
                self.log("direct mode ready (19200); Motors tab "
                         "needs an FC connection")
        except Exception:
            # Critical: release the COM port on any open/handshake failure.
            # Leaving it open makes every later Connect fail with
            # PermissionError from this same process.
            if transport is not None:
                transport.close()
            self.client = self.transport = None
            self.fc_link = None
            self.after(0, lambda: self.connect_btn.configure(
                text="Connect", state="normal"))
            raise
        finally:
            self._connecting = False
        self.transport = transport
        self.client = client
        self.after(0, lambda: self.connect_btn.configure(
            text="Disconnect", state="normal"))
        self._set_status(f"Connected {port} "
                         f"({'FC passthrough' if mode == 'fc' else 'Direct 19200'})")
        self.read_esc()

    def _esc_index(self):
        """0-based 4-way channel for the displayed ESC number."""
        return max(0, self.esc_var.get() - 1)

    def _require_client(self):
        if self.fc_link == "msp":
            raise RuntimeError(
                "FC is in MSP motor mode; switch back to ESC "
                "passthrough (Motors tab) before Read/Save/Flash")
        if self.client is None:
            raise RuntimeError("not connected")
        return self.client

    # ---------- operations ----------
    def read_esc(self):
        client = self._require_client()
        esc_idx = self._esc_index()
        self.log(f"sending cmd_DeviceInitFlash (ESC {esc_idx + 1}, "
                 f"channel {esc_idx})...")
        esc_idx, data = esc_mod.init_flash_scan(
            client, esc_idx, self.esc_count or 1, log=self.log)
        self.after(0, lambda: self.esc_var.set(esc_idx + 1))
        info = esc_mod.parse_device_info(data)
        # 4-way InitFlash reply has no protocol version (4-byte
        # condensed form); Direct/devinfo form does.
        proto = (f"protocol v{info['protocol_version']}"
                 if info["protocol_version"] is not None
                 else f"interface mode {info['interface_mode']}")
        self.log(f"deviceInfo {data.hex()} signature 0x{info['signature']:04X} "
                 f"pin 0x{info['pin_code']:02X} {proto}")
        self.signature = info["signature"]
        self.layout = esc_mod.read_devinfo(client, info["signature"])
        name = ""
        try:
            name = esc_mod.read_file_name(client)
        except Exception as e:
            self.log(f"file name read failed: {e}")
        buffer = esc_mod.read_settings(client, settings_mod.EEPROM_SIZE)
        values = settings_mod.parse_settings(buffer)
        self.after(0, lambda: self._populate_settings(buffer))
        if settings_mod.is_empty_settings(buffer):
            self.log("WARNING: settings block is empty (all 0xFF/0x00); "
                     "editor shows sanitized values - Load defaults, "
                     "review, then Save settings to initialise")
        fw = f"{values.get('MAIN_REVISION', 0)}.{values.get('SUB_REVISION', 0):02d}"
        lines = [
            f"ESC {esc_idx + 1}  signature 0x{info['signature']:04X}  "
            f"pin_code 0x{info['pin_code']:02X}  {proto}",
            f"file name: {name or '(empty)'}  firmware v{fw}  "
            f"EEPROM layout v{values.get('LAYOUT_REVISION', 0)}  "
            f"bootloader rev {values.get('BOOT_LOADER_REVISION', 0)}  "
            f"boot byte {values.get('BOOT_BYTE', 0)}",
            f"layout ({self.layout['source']}): firmware 0x{self.layout['firmware_start']:X} "
            f"filename 0x{self.layout['filename_start']:X} "
            f"eeprom 0x{self.layout['eeprom_start']:X} shift {self.layout['address_shift']}",
        ]
        self.set_info("\n".join(lines))
        board_key = boards_mod.detect_board(
            name, info["pin_code"], info["signature"])
        board = boards_mod.BOARDS.get(board_key, {})
        if board_key:
            self.log(f"board detected: {board['model']} "
                     f"({board['hardware']})")
        self._set_board_info(
            board.get("model") or name
            or f"signature 0x{info['signature']:04X}",
            f"Firmware v{fw}  ·  bootloader rev "
            f"{values.get('BOOT_LOADER_REVISION', 0)}  ·  "
            f"EEPROM layout v{values.get('LAYOUT_REVISION', 0)}",
            hardware=board.get("hardware", "-"),
            board_key=board_key)
        self._set_status(f"ESC {esc_idx + 1} read - {name or 'AM32'} "
                         f"firmware v{fw}")
        self.log(f"settings read ({len(buffer)} bytes), firmware v{fw}, "
                 f"EEPROM layout v{values.get('LAYOUT_REVISION', 0)}")

    def save_settings(self):
        client = self._require_client()
        if self.settings_buffer is None:
            raise RuntimeError("Read ESC first, then Save settings")
        changes, lines = self._collect_changes()
        if not changes:
            self.log("no changed settings")
            return
        if not messagebox.askyesno(
                "Save settings",
                f"Write to ESC {self.esc_var.get()}?\n\n"
                + "\n".join(lines)):
            return
        if self.layout is None:
            self.read_esc()
        new_buffer = settings_mod.encode_settings(
            self.settings_buffer, changes)
        client.init_flash(self._esc_index())
        back = esc_mod.write_settings(
            client, new_buffer, progress=self._progress,
            layout=self.layout, verify=True, log=self.log)
        self.after(0, lambda: self._populate_settings(back))
        self.log(f"settings saved to ESC {self.esc_var.get()} "
                 f"({len(changes)} field(s) changed)")

    def flash(self):
        client = self._require_client()
        path = filedialog.askopenfilename(
            title="Select AM32 firmware (.hex/.bin)",
            filetypes=[("Firmware", "*.hex *.ihx *.bin"), ("All", "*.*")])
        if not path:
            return
        if self.layout is None:
            self.read_esc()
        segments = load_firmware_segments(
            path,
            bin_base=self.layout["firmware_start"] >> self.layout["address_shift"],
            address_shift=self.layout["address_shift"])
        total = sum(len(d) for _s, d in segments)
        ranges = ", ".join(f"0x{s:X}..0x{s + len(d):X}" for s, d in segments)
        # Ed25519 trailer recognition + verify (bootloader
        # 12b08c0a): signed images flash as-is; unsigned/invalid
        # on a verifying bootloader (0x1806) warns that the app
        # will not start. Verify-only, no private key here.
        report = ed_mod.inspect_segments(
            segments, self.layout, getattr(self, "signature", None))
        self.log(ed_mod.format_report(report))
        warn = ""
        if report["requires_signature"] and report["status"] != "signed":
            warn = ("\n\nWARNING: this bootloader verifies Ed25519 "
                    "and the image is " + report["status"] +
                    "; the app will NOT start after flashing "
                    "(ESC stays in bootloader). Flash anyway only "
                    "for recovery/bring-up.")
        if not messagebox.askyesno(
                "Flash firmware",
                f"Flash {total} bytes ({ranges}) to ESC {self.esc_var.get()}?\n"
                + ed_mod.format_report(report) + warn +
                "\nProps off / motor power as required. "
                "This overwrites app firmware."):
            return
        # Re-init the selected ESC right before flashing.
        client.init_flash(self._esc_index())
        esc_mod.flash_segments(client, segments, self.layout,
                               progress=self._progress, verify=True, log=self.log)
        self.log("flash complete")

    def backup_settings(self):
        client = self._require_client()
        client.init_flash(self._esc_index())
        data = esc_mod.read_settings(client, settings_mod.EEPROM_SIZE)
        path = filedialog.asksaveasfilename(
            title="Save settings backup", defaultextension=".bin",
            initialfile=f"esc{self.esc_var.get()}-settings.bin")
        if path:
            with open(path, "wb") as f:
                f.write(data)
            self.log(f"settings saved to {path} ({len(data)} bytes)")

    def restore_settings(self):
        client = self._require_client()
        path = filedialog.askopenfilename(title="Select settings backup (.bin)")
        if not path:
            return
        with open(path, "rb") as f:
            data = f.read()
        if len(data) > settings_mod.EEPROM_SIZE:
            self.log(f"backup is {len(data)} bytes; only the first "
                     f"{settings_mod.EEPROM_SIZE} (settings+tune+CAN) "
                     "will be written")
            data = data[:settings_mod.EEPROM_SIZE]
        if not messagebox.askyesno("Restore settings",
                                   f"Write {len(data)} settings bytes to "
                                   f"ESC {self.esc_var.get()}?"):
            return
        if self.layout is None:
            self.read_esc()
        client.init_flash(self._esc_index())
        back = esc_mod.write_settings(
            client, data, progress=self._progress, layout=self.layout,
            verify=True, log=self.log)
        if len(back) == settings_mod.EEPROM_SIZE:
            self.after(0, lambda: self._populate_settings(back))
        self.log("settings restored")


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
