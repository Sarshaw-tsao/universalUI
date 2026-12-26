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
        self.geometry("760x560")
        self.client = None
        self.transport = None
        self.layout = None
        self.esc_count = 0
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
                          ("Flash firmware...", self.flash),
                          ("Backup settings", self.backup_settings),
                          ("Restore settings...", self.restore_settings)]:
            ttk.Button(mid, text=label, command=lambda f=fn: self.run_bg(f)).pack(
                side="left", padx=4)

        self.info = tk.Text(self, height=8, state="disabled")
        self.info.pack(fill="x", padx=8)
        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.pack(fill="x", padx=8, pady=4)
        self.log_text = tk.Text(self, height=14, state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=8, pady=(0, 8))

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
        lines = [
            f"ESC {esc_idx + 1}  signature 0x{info['signature']:04X}  "
            f"pin_code 0x{info['pin_code']:02X}  {proto}",
            f"file name: {name or '(empty)'}",
            f"layout ({self.layout['source']}): firmware 0x{self.layout['firmware_start']:X} "
            f"filename 0x{self.layout['filename_start']:X} "
            f"eeprom 0x{self.layout['eeprom_start']:X} shift {self.layout['address_shift']}",
        ]
        self.set_info("\n".join(lines))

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
        data = esc_mod.read_settings(client, 256)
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
        if not messagebox.askyesno("Restore settings",
                                   f"Write {len(data)} settings bytes to "
                                   f"ESC {self.esc_var.get()}?"):
            return
        client.init_flash(self._esc_index())
        esc_mod.write_settings(client, data, progress=self._progress)
        self.log("settings restored")


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
