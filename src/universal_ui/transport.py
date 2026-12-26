"""Serial transport. pyserial is imported lazily so protocol code and
tests run without it; the GUI/CLI need it (pip install pyserial)."""

import time


class TransportClosed(ConnectionError):
    """Raised when an operation runs after the port was closed
    (e.g. user pressed Disconnect while a scan was in progress).
    Bench 2026-12-26: without this, remaining scan channels hit
    AttributeError: 'NoneType' object has no attribute
    'reset_input_buffer'."""


class SerialTransport:
    def __init__(self, port: str, baud: int):
        try:
            import serial
        except ImportError as e:
            raise RuntimeError("pyserial not installed: pip install pyserial") from e
        self.port = port
        self.ser = None
        try:
            self.ser = serial.Serial(port, baud, timeout=0.1,
                                     write_timeout=2.0)
        except Exception as e:
            # Windows raises PermissionError(13) when another process (or a
            # leaked handle in this process) already has the COM port open.
            raise RuntimeError(
                f"could not open port {port!r}: {e}. Close Betaflight/"
                "AM32 configurator or any serial monitor using this port, "
                "then reconnect.") from e
        # USB-CDC FCs can need a moment after open (DTR change / enumeration)
        # before MSP replies; drain anything stale from a previous session.
        time.sleep(0.25)
        try:
            self.ser.reset_input_buffer()
            self.ser.reset_output_buffer()
        except Exception:
            pass

    def _require_open(self):
        ser = self.ser
        if ser is None:
            raise TransportClosed(
                "disconnected: serial port was closed during the "
                "operation; reconnect and try again")
        return ser

    def write(self, data: bytes):
        ser = self._require_open()
        ser.write(data)
        ser.flush()

    def read(self, n: int, timeout: float) -> bytes:
        ser = self._require_open()
        # Wait for the first byte, then drain only what has already
        # arrived. read(512) with a long timeout can sit on a short
        # reply (e.g. 17-byte deviceInfo) until the timeout expires
        # on Windows, which made every attempt look like it took the
        # full timeout and pushed retries past the FC's answer.
        ser.timeout = timeout
        first = ser.read(1)
        if not first or n <= 1:
            return first
        waiting = 0
        try:
            waiting = ser.in_waiting
        except Exception:
            waiting = 0
        if waiting > 0:
            ser.timeout = 0
            return first + ser.read(min(n - 1, waiting))
        return first

    def reset_input(self):
        self._require_open().reset_input_buffer()

    def close(self):
        # Idempotent: safe to call from every failure/disconnect path.
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def list_ports():
    try:
        from serial.tools import list_ports as lp
        return [(p.device, p.description) for p in lp.comports()]
    except Exception:
        return []
