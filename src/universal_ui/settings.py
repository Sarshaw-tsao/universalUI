"""AM32 ESC settings (EEPROM) model + startup-tune (RTTTL) conversion.

Layout mirrors the official AM32 configurator `src/eeprom.ts` and the
firmware `EEprom_t` (Inc/eeprom.h): 48 setting bytes, a 128-byte
startup tune at 0x30 and a 16-byte CAN block at 0xB0 -- 192 bytes
total. Field ranges / display conversions mirror the official
configurator UI (`pages/configurator.vue`, `components/EscView.vue`):
display = raw * display_factor + offset.

Saving starts from the buffer read off the ESC and overwrites only
fields the user actually changed, so header bytes (boot byte, layout
/ bootloader / firmware revisions), reserved bytes and the CAN block
pass through untouched -- the official tool rebuilds the block from
known fields over 0xFF, which loses anything it does not model.

RTTTL <-> Bluejay startup-melody conversion follows the MIT-licensed
bluejay-rtttl-parse library the official configurator uses
(bird-sanctuary/bluejay-rtttl-parse, (c) 2021 Dinesh Manajipet):
header [bpm hi, bpm lo, default octave, default duration], then
(Temp4=pulse count, Temp3=pulse width) pairs; Temp3 = 0 is a pause
whose Temp4 is milliseconds.
"""

import math
import re
from dataclasses import dataclass, field as dc_field

EEPROM_SIZE = 192
TUNE_OFFSET = 0x30
TUNE_SIZE = 128
CAN_OFFSET = 0xB0


class SettingsError(Exception):
    pass


# offset, size, min_eeprom_version (None = all), sanitize fn or None.
# Sanitize rules are the firmware's loadEEpromSettings() rewrites, via
# official eeprom.ts, so the UI shows what the ESC actually runs.
def _sanitize_map():
    return {
        "BRAKE_ON_ZERO_THROTTLE": lambda v: 0 if v > 9 else v,
        "DEMAG_COMPENSATION": lambda v: 0 if v > 4 else v,
        "SINE_MODE_RANGE": lambda v: 5 if v < 5 or v > 25 else v,
        "BRAKE_STRENGTH": lambda v: 10 if v == 0 or v > 10 else v,
        "RUNNING_BRAKE_LEVEL": lambda v: 10 if v == 0 or v > 9 else v,
        "TEMPERATURE_LIMIT": lambda v: 255 if v < 70 or v > 140 else v,
        "SINE_MODE_POWER": lambda v: 5 if v == 0 or v > 10 else v,
    }


# key: (offset, size, min_eeprom_version)
LAYOUT = {
    "BOOT_BYTE": (0x00, 1, None),
    "LAYOUT_REVISION": (0x01, 1, None),
    "BOOT_LOADER_REVISION": (0x02, 1, None),
    "MAIN_REVISION": (0x03, 1, None),
    "SUB_REVISION": (0x04, 1, None),
    "MAX_RAMP": (0x05, 1, 3),
    "MINIMUM_DUTY_CYCLE": (0x06, 1, 3),
    "DISABLE_STICK_CALIBRATION": (0x07, 1, 3),
    "ABSOLUTE_VOLTAGE_CUTOFF": (0x08, 1, 3),
    "CURRENT_P": (0x09, 1, 3),
    "CURRENT_I": (0x0A, 1, 3),
    "CURRENT_D": (0x0B, 1, 3),
    "ACTIVE_BRAKE_POWER": (0x0C, 1, 3),
    "BRAKE_ON_ZERO_THROTTLE": (0x0D, 1, 4),
    "DEMAG_COMPENSATION": (0x0E, 1, 4),
    "MOTOR_DIRECTION": (0x11, 1, None),
    "BIDIRECTIONAL_MODE": (0x12, 1, None),
    "SINUSOIDAL_STARTUP": (0x13, 1, None),
    "COMPLEMENTARY_PWM": (0x14, 1, None),
    "VARIABLE_PWM_FREQUENCY": (0x15, 1, None),
    "STUCK_ROTOR_PROTECTION": (0x16, 1, None),
    "TIMING_ADVANCE": (0x17, 1, None),
    "PWM_FREQUENCY": (0x18, 1, None),
    "STARTUP_POWER": (0x19, 1, None),
    "MOTOR_KV": (0x1A, 1, None),
    "MOTOR_POLES": (0x1B, 1, None),
    "BRAKE_ON_STOP": (0x1C, 1, None),
    "STALL_PROTECTION": (0x1D, 1, None),
    "BEEP_VOLUME": (0x1E, 1, None),
    "INTERVAL_TELEMETRY": (0x1F, 1, None),
    "SERVO_LOW_THRESHOLD": (0x20, 1, None),
    "SERVO_HIGH_THRESHOLD": (0x21, 1, None),
    "SERVO_NEUTRAL": (0x22, 1, None),
    "SERVO_DEAD_BAND": (0x23, 1, None),
    "LOW_VOLTAGE_CUTOFF": (0x24, 1, None),
    "LOW_VOLTAGE_THRESHOLD": (0x25, 1, None),
    "RC_CAR_REVERSING": (0x26, 1, None),
    "USE_HALL_SENSORS": (0x27, 1, None),
    "SINE_MODE_RANGE": (0x28, 1, None),
    "BRAKE_STRENGTH": (0x29, 1, None),
    "RUNNING_BRAKE_LEVEL": (0x2A, 1, None),
    "TEMPERATURE_LIMIT": (0x2B, 1, None),
    "CURRENT_LIMIT": (0x2C, 1, None),
    "SINE_MODE_POWER": (0x2D, 1, None),
    "ESC_PROTOCOL": (0x2E, 1, None),
    "AUTO_ADVANCE": (0x2F, 1, None),
    "STARTUP_MELODY": (TUNE_OFFSET, TUNE_SIZE, None),
    "CAN_SETTINGS": (CAN_OFFSET, 16, None),
}

HEADER_KEYS = ("BOOT_BYTE", "LAYOUT_REVISION", "BOOT_LOADER_REVISION",
               "MAIN_REVISION", "SUB_REVISION")


@dataclass
class Field:
    key: str
    label: str
    group: str
    kind: str = "number"          # bool | select | number
    minimum: float = 0
    maximum: float = 255
    step: float = 1
    display_factor: float = 1     # display = raw * factor + offset
    offset: float = 0
    unit: str = ""
    options: list = dc_field(default_factory=list)  # [(raw, label)]
    min_eeprom: int = 0
    min_fw: tuple = None          # (major, minor) inclusive
    max_fw: tuple = None
    # Decimal places the real-world value needs. The editor shows
    # exactly this resolution (e.g. ramp 16.0, threshold 3.05 V);
    # trim_decimals drops trailing zeros for values like timing
    # advance whose exact step is 0.9375 degrees (15, 15.9375, ...).
    decimals: int = 0
    trim_decimals: bool = False
    help: str = ""

    def to_display(self, raw):
        return raw * self.display_factor + self.offset

    def to_raw(self, display):
        return int(round((display - self.offset) / self.display_factor))

    def format_display(self, display):
        if self.kind == "bool":
            return "On" if display else "Off"
        if self.kind == "select":
            for raw, label in self.options:
                if raw == display:
                    return label
            return str(display)
        return f"{self.format_value(display)} {self.unit}".strip()

    def format_value(self, display, fixed=False):
        """Exact decimal text for a display value, no rounding
        beyond the field's own resolution. fixed=True keeps the
        trailing zeros that show the resolution (16.0, 3.10);
        otherwise they are trimmed (16, 3.1)."""
        text = f"{display:.{self.decimals}f}"
        if self.decimals and (self.trim_decimals or not fixed):
            text = text.rstrip("0").rstrip(".")
        return text


def _bool(key, label, group, **kw):
    return Field(key, label, group, kind="bool", minimum=0, maximum=1, **kw)


def _num(key, label, group, lo, hi, **kw):
    return Field(key, label, group, kind="number", minimum=lo, maximum=hi, **kw)


def _sel(key, label, group, options, **kw):
    return Field(key, label, group, kind="select", options=options, **kw)


def field_specs(layout_version=0, fw=(0, 0)):
    """All official-configurator settings, version-gated like the UI.

    layout_version is EEPROM byte 1, fw is (MAIN_REVISION,
    SUB_REVISION). Unknown/0 versions show everything (the ESC on
    the bench may be a fresh board whose header is not written yet);
    fields the layout cannot hold are still only written if changed.
    """
    v3 = layout_version == 0 or layout_version >= 3
    specs = [
        # EscView checkboxes + Essentials
        _bool("MOTOR_DIRECTION", "Reversed", "Essentials"),
        _bool("BIDIRECTIONAL_MODE", "3D mode", "Essentials"),
        _bool("DISABLE_STICK_CALIBRATION", "Disable stick calibration",
              "Essentials", min_eeprom=3, min_fw=(2, 19)),
        _sel("ESC_PROTOCOL", "Protocol", "Essentials", [
            (0, "Auto"), (1, "DShot"), (2, "Servo"), (3, "Serial"),
            (4, "EDT ARM"), (5, "DroneCAN (CAN ESCs only)")]),
        # Motor
        _bool("STUCK_ROTOR_PROTECTION", "Stuck rotor protection", "Motor"),
        _bool("STALL_PROTECTION", "Stall protection", "Motor"),
        _bool("USE_HALL_SENSORS", "Use hall sensors", "Motor"),
        _bool("INTERVAL_TELEMETRY", "30ms interval telemetry", "Motor"),
        _sel("VARIABLE_PWM_FREQUENCY", "PWM Type", "Motor", [
            (0, "Fixed"), (1, "Variable"), (2, "by RPM")]),
        _bool("COMPLEMENTARY_PWM", "Complementary PWM", "Motor"),
        _bool("AUTO_ADVANCE", "Auto timing advance", "Motor",
              min_fw=(2, 16)),
    ]
    if v3:
        # raw 10..42 -> degrees = (raw - 10) * 0.9375, i.e. the
        # official 0..32 slider shown as real degrees (raw 26 = 15
        # degrees, raw 27 = 15.9375), not as the slider integer.
        specs.append(_num("TIMING_ADVANCE", "Timing advance", "Motor",
                          0, 30, step=0.9375, display_factor=0.9375,
                          offset=-9.375, unit="°", decimals=4,
                          trim_decimals=True))
    else:
        specs.append(_num("TIMING_ADVANCE", "Timing advance", "Motor",
                          0, 22.5, step=7.5, display_factor=7.5,
                          unit="°", decimals=1))
    specs += [
        _num("STARTUP_POWER", "Startup power", "Motor", 50, 150, unit="%"),
        _num("MOTOR_KV", "Motor KV", "Motor", 20, 10220, step=40,
             display_factor=40, offset=20),
        _num("MOTOR_POLES", "Motor poles", "Motor", 2, 36, step=2),
        _num("BEEP_VOLUME", "Beeper volume", "Motor", 0, 11),
        _num("PWM_FREQUENCY", "PWM Frequency", "Motor", 8,
             144 if v3 else 48, unit="kHz"),
        _sel("DEMAG_COMPENSATION", "Missed ZC / demag compensation",
             "Motor", [(0, "Off"), (1, "Coast only"),
                       (2, "1/32 power cut"), (3, "1/16 power cut"),
                       (4, "1/8 power cut")],
             min_eeprom=4, min_fw=(2, 22),
             help="What the ESC does after a missed zero crossing or "
                  "a long demagnetization."),
        # Extended settings (eeprom v3+)
        _num("MAX_RAMP", "Ramp rate", "Extended settings", 0.1, 25,
             step=0.1, display_factor=0.1, unit="% duty cycle per ms",
             decimals=1, min_eeprom=3),
        _num("MINIMUM_DUTY_CYCLE", "Minimum duty cycle",
             "Extended settings", 0, 25, step=0.5, display_factor=0.5,
             unit="%", decimals=1, min_eeprom=3),
        # Limits
        _sel("LOW_VOLTAGE_CUTOFF", "Low voltage cut off", "Limits", [
            (0, "Off"), (1, "Cell based"), (2, "Absolute")]),
        _num("TEMPERATURE_LIMIT", "Temperature limit", "Limits", 70, 141,
             unit="°C (141 = disabled)"),
        _num("CURRENT_LIMIT", "Current limit", "Limits", 2, 202, step=2,
             display_factor=2, unit="A (202 = disabled)"),
        # raw 0..100 -> 2.50..3.50 V per cell in 0.01 V steps,
        # shown as volts (raw 55 = 3.05), not as 250..350.
        _num("LOW_VOLTAGE_THRESHOLD", "Low voltage cut off threshold",
             "Limits", 2.5, 3.5, step=0.01, display_factor=0.01,
             offset=2.5, unit="V per cell", decimals=2),
        _num("ABSOLUTE_VOLTAGE_CUTOFF", "Absolute voltage cutoff",
             "Limits", 1, 100, step=0.5, display_factor=0.5,
             unit="V", decimals=1, min_eeprom=3),
        # Current control (eeprom v3+)
        _num("CURRENT_P", "Current P", "Current control", 0, 510, step=2,
             display_factor=2, min_eeprom=3),
        _num("CURRENT_I", "Current I", "Current control", 0, 255,
             min_eeprom=3),
        _num("CURRENT_D", "Current D", "Current control", 0, 510, step=2,
             display_factor=2, min_eeprom=3),
        # Sinusoidal Startup
        _bool("SINUSOIDAL_STARTUP", "Sinusoidal startup",
              "Sinusoidal Startup"),
        _num("SINE_MODE_RANGE", "Sine Mode Range", "Sinusoidal Startup",
             5, 25),
        _num("SINE_MODE_POWER", "Sine Mode Power", "Sinusoidal Startup",
             1, 10),
        # Brake
        _sel("BRAKE_ON_STOP", "Brake on stop", "Brake", [
            (0, "Off"), (1, "Brake on stop"), (2, "Active brake")]),
        _bool("RC_CAR_REVERSING", "Car type reverse braking", "Brake"),
        _sel("BRAKE_ON_ZERO_THROTTLE", "Brake on zero throttle", "Brake",
             [(0, "Default (follows complementary PWM)"), (1, "Coast"),
              (2, "Brake")] +
             [(s + 2, f"Brake on stop after {s} s") for s in range(1, 8)],
             min_eeprom=4,
             help="What the ESC does when throttle drops to zero while "
                  "the motor is still spinning."),
        _num("BRAKE_STRENGTH", "Brake strength", "Brake", 1, 10),
        _num("RUNNING_BRAKE_LEVEL", "Running brake level", "Brake", 1, 10),
        _num("ACTIVE_BRAKE_POWER", "Active brake power", "Brake", 0, 5,
             step=0.5, display_factor=0.5, unit="% duty cycle",
             decimals=1, min_eeprom=3),
        # Servo settings
        _num("SERVO_LOW_THRESHOLD", "Low threshold", "Servo settings",
             750, 1260, step=2, display_factor=2, offset=750, unit="µs"),
        _num("SERVO_HIGH_THRESHOLD", "High threshold", "Servo settings",
             1750, 2260, step=2, display_factor=2, offset=1750, unit="µs"),
        _num("SERVO_NEUTRAL", "Neutral", "Servo settings", 1374, 1629,
             offset=1374, unit="µs"),
        _num("SERVO_DEAD_BAND", "Dead band", "Servo settings", 0, 100,
             unit="µs"),
    ]
    return [s for s in specs if _eligible(s, layout_version, fw)]


def _eligible(spec, layout_version, fw):
    if layout_version and spec.min_eeprom and layout_version < spec.min_eeprom:
        return False
    if fw != (0, 0):
        if spec.min_fw and fw < spec.min_fw:
            return False
        if spec.max_fw and fw > spec.max_fw:
            return False
    return True


# Sane editor defaults (firmware loadEEpromSettings migration values
# where they exist, otherwise the values a fresh AM32 ESC ships
# with). Loaded into the editor only; nothing is written until Save.
DEFAULT_RAW = {
    "MOTOR_DIRECTION": 0, "BIDIRECTIONAL_MODE": 0,
    "DISABLE_STICK_CALIBRATION": 0, "ESC_PROTOCOL": 0,
    "STUCK_ROTOR_PROTECTION": 1, "STALL_PROTECTION": 0,
    "USE_HALL_SENSORS": 0, "INTERVAL_TELEMETRY": 0,
    "VARIABLE_PWM_FREQUENCY": 1, "COMPLEMENTARY_PWM": 1,
    "AUTO_ADVANCE": 0, "TIMING_ADVANCE": 26, "STARTUP_POWER": 100,
    "MOTOR_KV": 49, "MOTOR_POLES": 14, "BEEP_VOLUME": 5,
    "PWM_FREQUENCY": 24, "DEMAG_COMPENSATION": 0,
    "MAX_RAMP": 160, "MINIMUM_DUTY_CYCLE": 1,
    "LOW_VOLTAGE_CUTOFF": 0, "TEMPERATURE_LIMIT": 255,
    "CURRENT_LIMIT": 0, "LOW_VOLTAGE_THRESHOLD": 50,
    "ABSOLUTE_VOLTAGE_CUTOFF": 10,
    "CURRENT_P": 100, "CURRENT_I": 0, "CURRENT_D": 100,
    "SINUSOIDAL_STARTUP": 0, "SINE_MODE_RANGE": 5,
    "SINE_MODE_POWER": 5,
    "BRAKE_ON_STOP": 0, "RC_CAR_REVERSING": 0,
    "BRAKE_ON_ZERO_THROTTLE": 0, "BRAKE_STRENGTH": 10,
    "RUNNING_BRAKE_LEVEL": 10, "ACTIVE_BRAKE_POWER": 0,
    "SERVO_LOW_THRESHOLD": 125, "SERVO_HIGH_THRESHOLD": 125,
    "SERVO_NEUTRAL": 126, "SERVO_DEAD_BAND": 0,
}


def parse_settings(buffer: bytes) -> dict:
    """Raw (sanitized) values for every layout field present."""
    if len(buffer) < EEPROM_SIZE:
        raise SettingsError(
            f"settings block too short: {len(buffer)} < {EEPROM_SIZE} bytes")
    sanitize = _sanitize_map()
    layout_version = buffer[LAYOUT["LAYOUT_REVISION"][0]]
    values = {}
    for key, (offset, size, min_ver) in LAYOUT.items():
        if min_ver and layout_version and layout_version < min_ver:
            continue
        if size == 1:
            value = buffer[offset]
            if key in sanitize:
                value = sanitize[key](value)
            values[key] = value
        else:
            values[key] = bytes(buffer[offset:offset + size])
    return values


def is_empty_settings(buffer: bytes) -> bool:
    return all(b == 0xFF for b in buffer) or all(b == 0 for b in buffer)


def encode_settings(original: bytes, changes: dict) -> bytes:
    """Original buffer with only `changes` (key -> raw int / tune
    bytes) overwritten. Header, reserved and CAN bytes survive."""
    if len(original) < EEPROM_SIZE:
        raise SettingsError("original settings block too short")
    out = bytearray(original[:EEPROM_SIZE])
    for key, value in changes.items():
        if key not in LAYOUT:
            raise SettingsError(f"unknown settings field {key}")
        offset, size, _min_ver = LAYOUT[key]
        if size == 1:
            if not 0 <= int(value) <= 255:
                raise SettingsError(f"{key} raw value {value} out of byte range")
            out[offset] = int(value)
        else:
            data = bytes(value)
            if len(data) > size:
                raise SettingsError(f"{key} is {len(data)} bytes, max {size}")
            pad = 0x00 if key == "STARTUP_MELODY" else 0xFF
            out[offset:offset + size] = data + bytes([pad]) * (size - len(data))
    return bytes(out)


# ---------------- RTTTL / startup tune ----------------

_NOTE_ORDER = ["c", "c#", "d", "d#", "e", "f", "f#", "g", "g#", "a",
               "a#", "b"]
_C4 = 261.63
_NOTE_RE = re.compile(
    r"^(1|2|4|8|16|32|64)?([a-gh]#?|p)(\.*)([1-8]?)(\.*)$")


def _frequency(note, octave):
    if note == "p":
        return 0.0
    semitones = _NOTE_ORDER.index(note) + (octave - 4) * 12
    return round(_C4 * (2 ** (1 / 12)) ** semitones * 10) / 10


def _temp3_from_frequency(freq):
    return 0 if freq == 0 else round(1000000 / (freq * 24.72)
                                     - 399.3 / 24.72)


def _frequency_from_temp3(temp3):
    return 0.0 if temp3 == 0 else 1000000 / (24.72 * temp3 + 399.3)


def parse_rtttl(rtttl: str):
    """-> (name, defaults dict, [(duration_ms, frequency_hz), ...])"""
    sections = rtttl.strip().split(":")
    if len(sections) != 3:
        raise SettingsError(
            "invalid RTTTL: expected name:defaults:notes, e.g. "
            "Tune:d=4,o=5,b=120:c,e,g")
    name = sections[0].strip() or "Unknown"
    defaults = {"duration": 4, "octave": 6, "bpm": 63}
    for part in sections[1].split(","):
        part = part.strip().lower()
        if not part:
            continue
        if "=" not in part:
            raise SettingsError(f"invalid RTTTL default {part!r}")
        key, val = part.split("=", 1)
        try:
            value = int(val)
        except ValueError:
            raise SettingsError(f"invalid RTTTL default {part!r}") from None
        if key == "d":
            if value not in (1, 2, 4, 8, 16, 32):
                raise SettingsError(f"invalid RTTTL duration {value}")
            defaults["duration"] = value
        elif key == "o":
            defaults["octave"] = value
        elif key == "b":
            if value <= 0:
                raise SettingsError(f"invalid RTTTL bpm {value}")
            defaults["bpm"] = value
        else:
            raise SettingsError(f"unknown RTTTL default {key!r}")
    notes = []
    beat_ms = 60000 / defaults["bpm"]
    for token in sections[2].split(","):
        token = token.strip().lower()
        if not token:
            continue
        m = _NOTE_RE.match(token)
        if not m:
            raise SettingsError(f"invalid RTTTL note {token!r}")
        dur = int(m.group(1)) if m.group(1) else defaults["duration"]
        note = "b" if m.group(2) == "h" else m.group(2)
        octave = int(m.group(4)) if m.group(4) else defaults["octave"]
        dots = len(m.group(3)) or len(m.group(5))
        multiplier = {0: 1, 1: 1.5, 2: 1.75, 3: 1.875}.get(dots, 1.9375)
        notes.append(((beat_ms * 4) / dur * multiplier,
                      _frequency(note, octave)))
    if not notes:
        raise SettingsError("RTTTL has no notes")
    return name, defaults, notes


def rtttl_to_melody(rtttl: str) -> bytes:
    """128-byte Bluejay/AM32 startup melody. Raises if a note does
    not fit (the official tool silently truncates; here the user
    is told instead of saving half a tune)."""
    if not rtttl.strip():
        return bytes([0xFF]) * TUNE_SIZE  # cleared = default beeps
    _name, defaults, notes = parse_rtttl(rtttl)
    result = bytearray(TUNE_SIZE)
    bpm = defaults["bpm"] % 65536
    result[0], result[1] = bpm >> 8, bpm & 0xFF
    result[2] = defaults["octave"] % 256
    result[3] = defaults["duration"] % 256
    index = 4
    for duration_ms, freq in notes:
        if freq:
            temp3 = _temp3_from_frequency(freq)
            if not 0 < temp3 < 256:
                raise SettingsError(
                    f"note at {freq:.0f} Hz is outside the ESC tune range")
            pulses = round(duration_ms / (1000 / freq))
            while pulses > 0:
                if index + 1 >= TUNE_SIZE:
                    raise SettingsError(
                        "tune too long for the 128-byte startup melody; "
                        "shorten it or raise the bpm")
                chunk = min(pulses, 255)
                result[index], result[index + 1] = chunk, temp3
                index += 2
                pulses -= chunk
        else:
            duration = round(duration_ms)
            while duration > 0:
                if index + 1 >= TUNE_SIZE:
                    raise SettingsError(
                        "tune too long for the 128-byte startup melody; "
                        "shorten it or raise the bpm")
                chunk = min(duration, 255)
                result[index], result[index + 1] = chunk, 0
                index += 2
                duration -= chunk
    return bytes(result)


def melody_to_rtttl(data: bytes) -> str:
    """128-byte melody -> RTTTL text; '' for a cleared/default tune."""
    data = bytes(data[:TUNE_SIZE])
    if len(data) < 4 or all(b == 0xFF for b in data) \
            or all(b == 0 for b in data):
        return ""
    # Official UI truncates at the first double 0x00 / 0xFF pair.
    end = len(data)
    for i in range(len(data) - 1):
        if data[i] == data[i + 1] and data[i] in (0x00, 0xFF):
            end = i
            break
    data = data[:end]
    if len(data) < 4:
        return ""
    bpm = (data[0] << 8) + data[1]
    octave, duration = data[2], data[3]
    if bpm == 0 or duration == 0:
        return ""
    notes = []  # [duration_ms, frequency]
    for i in range(4, len(data) - 1, 2):
        pulses, temp3 = data[i], data[i + 1]
        if pulses == 0:
            break
        freq = _frequency_from_temp3(temp3)
        if freq == 0:
            dur = float(pulses)
        else:
            name, octv = _note_name_octave(freq)
            dur = (1000 / _frequency(name, octv)) * pulses
        if notes and abs(notes[-1][1] - freq) < 0.01 \
                and i >= 6 and data[i - 2] == 255:
            notes[-1][0] += dur
        else:
            notes.append([dur, freq])
    if not notes:
        return ""
    full_ms = 4 * 60000 / bpm
    smallest = full_ms / 64
    parts = []
    for dur, freq in notes:
        name, octv = _note_name_octave(freq)
        musical = round(dur / smallest) * smallest / full_ms
        while musical > 1 / 64:
            current = min(1.5, musical)
            rtttl_dur = int(2 ** -math.floor(math.log2(current)))
            dotted = current * rtttl_dur > 1
            parts.append(
                ("" if rtttl_dur == duration else str(rtttl_dur)) + name +
                ("" if octv in (octave, 0) else str(octv)) +
                ("." if dotted else ""))
            musical -= current
    return (f"Melody:b={bpm},o={octave},d={duration}:"
            + ",".join(parts))


def _note_name_octave(freq):
    if freq == 0:
        return "p", 0
    semitones = round(12 * math.log2(freq / _C4))
    return _NOTE_ORDER[semitones % 12], 4 + semitones // 12


# Original short presets (official UI ships none, just the textarea).
TUNE_PRESETS = {
    "(default beeps - clear tune)": "",
    "Rising": "Rising:d=8,o=5,b=180:c,e,g,c6",
    "Chirp": "Chirp:d=16,o=6,b=200:c,e,g,e,c",
    "Two tone": "TwoTone:d=4,o=5,b=120:c,g",
}
