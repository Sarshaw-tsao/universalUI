"""Serial transport. pyserial is imported lazily so protocol code and
tests run without it; the GUI/CLI need it (pip install pyserial)."""


class SerialTransport:
    def __init__(self, port: str, baud: int):
        try:
            import serial
        except ImportError as e:
            raise RuntimeError("pyserial not installed: pip install pyserial") from e
        self.ser = serial.Serial(port, baud, timeout=0.1)

    def write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def read(self, n: int, timeout: float) -> bytes:
        self.ser.timeout = timeout
        return self.ser.read(n)

    def reset_input(self):
        self.ser.reset_input_buffer()

    def close(self):
        self.ser.close()


def list_ports():
    try:
        from serial.tools import list_ports as lp
        return [(p.device, p.description) for p in lp.comports()]
    except Exception:
        return []
