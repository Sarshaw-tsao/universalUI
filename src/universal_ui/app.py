"""universalUI - offline AM32 configurator (Windows PC).

GUI: tkinter (stdlib, no extra GUI dependency) + pyserial.
Two connection modes:
  FC passthrough: USB to Betaflight/iNav FC (MSP -> 4-way), ESCs 0..7
  Direct:         USB-UART adapter on ESC signal wire, 19200 baud
No network access is used anywhere; firmware/settings are local files.
"""

import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import esc as esc_mod
from . import settings as settings_mod
from .direct import DirectClient
from .fourway import FourWayClient
from .hexfile import load_firmware_segments
from .msp import MspClient
from .transport import SerialTransport, list_ports

BAUD_FC = 115200
BAUD_DIRECT = 19200


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("universalUI - AM32 Configurator (offline)")
        self.geometry("980x720")
        self.client = None
        self.transport = None
        self.layout = None
        self.esc_count = 0
        self.settings_buffer = None   # 192 bytes as read off the ESC
        self.settings_values = {}
        self._field_vars = {}         # key -> (spec, var, initial display)
        self._field_widgets = {}
        self._connecting = False
        # One serial operation at a time. Connect auto-reads the ESC;
        # pressing Read/Flash during that scan used to run a second
        # scan on the same port, the two interleaving frames and
        # discarding each other's replies -> "no response" on every
        # channel (bench 2026-12-26 log shows two scans interleaved).
        # The official configurator serializes via a command queue.
        self._op_lock = threading.Lock()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build()

    # ---------- UI ----------
    def _build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Port:").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(top, textvariable=self.port_var, width=28)
        self.port_box.pack(side="left", padx=4)
        ttk.Button(top, text="Refresh", command=self.refresh_ports).pack(side="left")
        self.mode_var = tk.StringVar(value="fc")
        ttk.Radiobutton(top, text="FC passthrough", variable=self.mode_var,
                        value="fc").pack(side="left", padx=(12, 2))
        ttk.Radiobutton(top, text="Direct 19200", variable=self.mode_var,
                        value="direct").pack(side="left")
        self.connect_btn = ttk.Button(top, text="Connect", command=self.toggle_connect)
        self.connect_btn.pack(side="left", padx=12)
        self.refresh_ports()

        mid = ttk.Frame(self, padding=8)
        mid.pack(fill="x")
        ttk.Label(mid, text="ESC:").pack(side="left")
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

        self.info = tk.Text(self, height=4, state="disabled")
        self.info.pack(fill="x", padx=8)
        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=8, pady=4)

        # Same split as the official configurator: Base settings + Tune.
        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        settings_tab = ttk.Frame(notebook)
        tune_tab = ttk.Frame(notebook)
        log_tab = ttk.Frame(notebook)
        notebook.add(settings_tab, text="Settings")
        notebook.add(tune_tab, text="Tune")
        notebook.add(log_tab, text="Log")
        self._build_settings_tab(settings_tab)
        self._build_tune_tab(tune_tab)
        self.log_text = tk.Text(log_tab, height=14, state="disabled")
        self.log_text.pack(fill="both", expand=True)

    def _build_settings_tab(self, parent):
        canvas = tk.Canvas(parent, highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical",
                                  command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self.settings_frame = ttk.Frame(canvas, padding=8)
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
        self.tune_text = tk.Text(frame, height=6)
        self.tune_text.pack(fill="x")
        ttk.Label(frame, text="Example: Tune:d=4,o=5,b=120:c,e,g,c6  "
                              "(d=default duration, o=octave, b=bpm; "
                              "p=pause, #=sharp, .=dotted)").pack(
                                  anchor="w", pady=4)
        self._tune_initial = ""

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
                                       text=spec.group, padding=6)
                group.pack(fill="x", pady=4)
                groups[spec.group] = [group, 0]
            group, count = groups[spec.group]
            row, col = divmod(count, 3)
            groups[spec.group][1] = count + 1
            cell = ttk.Frame(group, padding=2)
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
                ttk.Label(cell, text=spec.label).pack(anchor="w")
                widget = ttk.Combobox(cell, textvariable=var, values=labels,
                                      state="readonly", width=34)
                widget.pack(anchor="w")
                widget.bind("<<ComboboxSelected>>",
                            lambda _e: self._refresh_dependencies())
                initial = current
            else:
                clamped = min(max(display, spec.minimum), spec.maximum)
                var = tk.DoubleVar(value=clamped)
                ttk.Label(cell, text=spec.label).pack(anchor="w")
                widget = ttk.Spinbox(
                    cell, textvariable=var, from_=spec.minimum,
                    to=spec.maximum, increment=spec.step, width=14,
                    format="%.2f" if spec.step < 1 else "%.0f")
                widget.pack(side="left")
                if spec.unit:
                    ttk.Label(cell, text=spec.unit).pack(side="left", padx=2)
                initial = clamped
            self._field_vars[spec.key] = (spec, var, initial)
            self._field_widgets[spec.key] = widget
        tune = settings_mod.melody_to_rtttl(
            values.get("STARTUP_MELODY", bytes(128)))
        self._set_tune_text(tune)
        self._tune_initial = tune
        self._refresh_dependencies()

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
        display = float(var.get())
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
            messagebox.showwarning("universalUI",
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
                var.set(min(max(spec.to_display(raw), spec.minimum),
                            spec.maximum))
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
            self.after(0, lambda e=e: messagebox.showerror("universalUI", str(e)))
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
        if self.client is not None:
            try:
                self.client.exit()
            except Exception:
                pass
        if self.transport is not None:
            self.transport.close()
        self.client = self.transport = None
        self.layout = None
        self.settings_buffer = None
        self.connect_btn.configure(text="Connect", state="normal")

    def toggle_connect(self):
        if self._connecting:
            return
        if self.client is not None or self.transport is not None:
            self._disconnect()
            self.log("disconnected")
            return
        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning("universalUI", "Select a serial port first")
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
                self.log(f"4-way ready, ESC count {self.esc_count}")
                self.after(0, lambda: self.esc_box.configure(
                    values=list(range(1, self.esc_count + 1))))
            else:
                self.esc_count = 1
                client = DirectClient(transport, self.log)
                self.log("direct mode ready (19200)")
        except Exception:
            # Critical: release the COM port on any open/handshake failure.
            # Leaving it open makes every later Connect fail with
            # PermissionError from this same process.
            if transport is not None:
                transport.close()
            self.client = self.transport = None
            self.after(0, lambda: self.connect_btn.configure(
                text="Connect", state="normal"))
            raise
        finally:
            self._connecting = False
        self.transport = transport
        self.client = client
        self.after(0, lambda: self.connect_btn.configure(
            text="Disconnect", state="normal"))
        self.read_esc()

    def _esc_index(self):
        """0-based 4-way channel for the displayed ESC number."""
        return max(0, self.esc_var.get() - 1)

    def _require_client(self):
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
        self.layout = esc_mod.read_devinfo(client)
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
            path, bin_base=self.layout["firmware_start"] >> self.layout["address_shift"])
        total = sum(len(d) for _s, d in segments)
        ranges = ", ".join(f"0x{s:X}..0x{s + len(d):X}" for s, d in segments)
        if not messagebox.askyesno(
                "Flash firmware",
                f"Flash {total} bytes ({ranges}) to ESC {self.esc_var.get()}?\n"
                "Props off / motor power as required. This overwrites app firmware."):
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
