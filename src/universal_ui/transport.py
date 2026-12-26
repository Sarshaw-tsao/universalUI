"""Serial transport. pyserial is imported lazily so protocol code and
tests run without it; the GUI/CLI need it (pip install pyserial)."""

import time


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

    def write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def read(self, n: int, timeout: float) -> bytes:
        self.ser.timeout = timeout
        return self.ser.read(n)

    def reset_input(self):
        self.ser.reset_input_buffer()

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
