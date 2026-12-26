"""Betaflight motor test over MSP (the Motors tab).

Reference: Betaflight Configurator Motors tab. The FC must be in MSP
mode (not 4-way ESC passthrough): sliders send MSP_SET_MOTOR (214,
8 x U16, 1000..2000) and the tab polls MSP_MOTOR (104, current
outputs), MSP_MOTOR_TELEMETRY (139, per-motor RPM / invalid-packet % /
ESC temperature / voltage / current / mAh), MSP_STATUS (101, armed
flag) and MSP_ANALOG (110, battery).

Firmware side: MSP_SET_MOTOR values land in motor_disarmed[], which
the mixer only applies while disarmed, so this cannot drive motors
in armed flight. That is not a substitute for the props-off safety
switch: while disarmed with a battery connected the sliders really
spin the motors.

Safety rules enforced here (not just in the GUI):
- values can only be raised while the safety switch is on;
- turning the switch off resets every value to 1000 and sends the
  stop frame immediately;
- if MSP_STATUS reports armed, the switch is forced off and values
  reset (Betaflight Configurator likewise refuses motor test armed).
"""

import struct

MOTOR_MIN = 1000
MOTOR_MAX = 2000
MAX_MOTORS = 8

MSP_STATUS = 101
MSP_MOTOR = 104
MSP_ANALOG = 110
MSP_MOTOR_CONFIG = 131
MSP_MOTOR_TELEMETRY = 139
MSP_SET_MOTOR = 214


def clamp_motor(value) -> int:
    return max(MOTOR_MIN, min(MOTOR_MAX, int(round(value))))


def build_set_motor_payload(values) -> bytes:
    """MSP_SET_MOTOR payload: always 8 x U16 LE, unused motors 1000."""
    padded = [clamp_motor(v) for v in list(values)[:MAX_MOTORS]]
    padded += [MOTOR_MIN] * (MAX_MOTORS - len(padded))
    return struct.pack("<8H", *padded)


def parse_motor_values(payload: bytes):
    """MSP_MOTOR reply: U16 per motor output."""
    count = len(payload) // 2
    return list(struct.unpack(f"<{count}H", payload[:count * 2]))


def parse_motor_config(payload: bytes) -> dict:
    """MSP_MOTOR_CONFIG (131).

    U16 minthrottle, U16 maxthrottle, U16 mincommand, U8 motor count,
    U8 motor poles, U8 dshot telemetry enabled, U8 esc sensor enabled.
    Newer firmware appends fields; parse what is present.
    """
    cfg = {"min_throttle": 1070, "max_throttle": 2000,
           "min_command": MOTOR_MIN, "motor_count": 0,
           "motor_poles": 0, "dshot_telemetry": False,
           "esc_sensor": False}
    if len(payload) >= 6:
        (cfg["min_throttle"], cfg["max_throttle"],
         cfg["min_command"]) = struct.unpack("<HHH", payload[:6])
    if len(payload) >= 7:
        cfg["motor_count"] = payload[6]
    if len(payload) >= 8:
        cfg["motor_poles"] = payload[7]
    if len(payload) >= 9:
        cfg["dshot_telemetry"] = bool(payload[8])
    if len(payload) >= 10:
        cfg["esc_sensor"] = bool(payload[9])
    return cfg


def parse_status(payload: bytes) -> dict:
    """MSP_STATUS (101): cycle U16, i2c errors U16, sensors U16,
    mode flags U32 (bit 0 = BOXARM), profile U8, cpu load U16."""
    status = {"armed": False, "cpu_load": None}
    if len(payload) >= 10:
        mode_flags = struct.unpack("<I", payload[6:10])[0]
        status["armed"] = bool(mode_flags & 0x01)
    if len(payload) >= 13:
        status["cpu_load"] = struct.unpack("<H", payload[11:13])[0]
    return status


def parse_motor_telemetry(payload: bytes):
    """MSP_MOTOR_TELEMETRY (139): U8 count, then per motor
    U32 rpm, U16 invalid percent x100, U8 temperature (C),
    U16 voltage x100, U16 current x100, U16 consumption mAh."""
    if not payload:
        return []
    count = payload[0]
    out = []
    offset = 1
    for _ in range(count):
        if offset + 13 > len(payload):
            break
        rpm, invalid, temp, volt, curr, mah = struct.unpack(
            "<IHBHHH", payload[offset:offset + 13])
        offset += 13
        out.append({"rpm": rpm, "invalid_percent": invalid / 100.0,
                    "temperature": temp, "voltage": volt / 100.0,
                    "current": curr / 100.0, "consumption_mah": mah})
    return out


def parse_analog(payload: bytes) -> dict:
    """MSP_ANALOG (110): U8 vbat 0.1V, U16 mAh drawn, U16 RSSI,
    S16 current 0.01A, then U16 vbat 0.01V on newer API."""
    analog = {"voltage": None, "current": None, "mah_drawn": None,
              "rssi": None}
    if len(payload) >= 1:
        analog["voltage"] = payload[0] / 10.0
    if len(payload) >= 7:
        mah, rssi, current = struct.unpack("<HHh", payload[1:7])
        analog["mah_drawn"] = mah
        analog["rssi"] = rssi
        analog["current"] = current / 100.0
    if len(payload) >= 9:
        analog["voltage"] = struct.unpack("<H", payload[7:9])[0] / 100.0
    return analog


class MotorSession:
    """Motor-test state on top of an MSP client (request(cmd, payload)).

    The GUI owns sliders and a poll thread; this class owns the
    safety rules so they are unit-testable without hardware.
    """

    def __init__(self, msp, motor_count, log=lambda msg: None):
        self.msp = msp
        self.log = log
        self.motor_count = max(1, min(MAX_MOTORS, motor_count or 4))
        self.values = [MOTOR_MIN] * MAX_MOTORS
        self.safety = False
        self.armed = False
        self.outputs = []
        self.telemetry = []
        self.battery = {}
        self._telemetry_supported = True

    # ----- safety switch / sliders -----
    def set_safety(self, on: bool) -> bool:
        if on:
            if self.armed:
                self.log("motor test refused: FC is ARMED")
                return False
            self.safety = True
            self.log("motor test ENABLED (props must be removed)")
            return True
        was_on = self.safety
        self.safety = False
        self.values = [MOTOR_MIN] * MAX_MOTORS
        if was_on:
            self._send()  # stop frame, best effort by caller handling
            self.log("motor test disabled, motors stopped")
        return True

    def set_value(self, index: int, value) -> bool:
        if not self.safety or self.armed:
            return False
        if 0 <= index < MAX_MOTORS:
            self.values[index] = clamp_motor(value)
            return True
        return False

    def set_master(self, value) -> bool:
        if not self.safety or self.armed:
            return False
        for i in range(self.motor_count):
            self.values[i] = clamp_motor(value)
        return True

    def stop(self):
        """All motors to 1000 and send immediately (any safety state)."""
        self.values = [MOTOR_MIN] * MAX_MOTORS
        self._send()

    def _send(self):
        self.msp.request(MSP_SET_MOTOR,
                         build_set_motor_payload(self.values),
                         timeout=0.5)

    # ----- polling -----
    def tick(self):
        """One poll cycle: status first (armed check), then keepalive
        MSP_SET_MOTOR while the safety switch is on, then telemetry.

        Re-sending the values every cycle matches the configurator's
        continuous update and bounds how long a stale command can
        persist if the GUI stops ticking on newer firmware that
        stops disarmed motor test on link inactivity.
        """
        status = parse_status(self.msp.request(MSP_STATUS, timeout=0.5))
        self.armed = status["armed"]
        if self.armed and self.safety:
            self.safety = False
            self.values = [MOTOR_MIN] * MAX_MOTORS
            self.log("WARNING: FC armed - motor test safety switch "
                     "forced off")
        if self.safety and not self.armed:
            self._send()
        self.outputs = parse_motor_values(
            self.msp.request(MSP_MOTOR, timeout=0.5))
        if self._telemetry_supported:
            try:
                self.telemetry = parse_motor_telemetry(
                    self.msp.request(MSP_MOTOR_TELEMETRY, timeout=0.5))
            except Exception as e:
                self._telemetry_supported = False
                self.telemetry = []
                self.log(f"motor telemetry unavailable ({e}); "
                         "RPM display off")
        try:
            self.battery = parse_analog(
                self.msp.request(MSP_ANALOG, timeout=0.5))
        except Exception:
            self.battery = {}
