"""Serial link with the STM32, running in its own QThread.

Protocol (see Core/Src/main.c, process_command):
    PC -> STM32 : "CMD;TARGET;VALUE\\n"   e.g. "PWM;1;50", "LED;2;1", "ADC;0;0", "HALL;0;0"
    STM32 -> PC : "OK:<v>", "OK", "KO", "ADC:<i0>,<i1>", "HALL:<state>", "SPEED:<rpm>"

Test modes (one per GUI tab): only the active mode is polled.
    all  -> overview: "ADC;0;0" + "HALL;0;0" every polling period
    pwm  -> nothing polled, PWM frames sent on slider change
    led  -> nothing polled, LED frames sent on click
    adc  -> "ADC;0;0" every polling period
    hall -> "HALL;0;0" every polling period
"""
import logging
import queue
import threading
import time

import serial
from PyQt5.QtCore import QThread, pyqtSignal

log = logging.getLogger(__name__)

PWM_CHANNELS = 3
LEDS = (1, 2)                      # LEDs known by the firmware
MODES = ("all", "pwm", "led", "adc", "hall")
POLL_COMMANDS = {
    "all": ("ADC;0;0", "HALL;0;0"),
    "adc": ("ADC;0;0",),
    "hall": ("HALL;0;0",),
}


def parse_response(line):
    """Parse one STM32 reply line. Never raises.

    Returns (kind, value) with kind in: "none", "ko", "ok", "adc", "speed",
    "hall", "unknown".
    """
    if not line:
        return ("none", None)
    line = line.strip()
    if line == "KO":
        return ("ko", None)
    if line == "OK":
        return ("ok", None)
    head, sep, body = line.partition(":")
    if not sep:
        return ("unknown", line)
    head = head.strip().upper()
    try:
        if head == "ADC":
            values = [float(v) for v in body.split(",")]
            if len(values) >= 2:
                return ("adc", values)
        elif head == "SPEED":
            return ("speed", int(float(body)))
        elif head == "HALL":
            return ("hall", int(body))
        elif head == "OK":
            return ("ok", int(body))
    except ValueError:
        pass
    return ("unknown", line)


class SerialWorker(QThread):
    connected = pyqtSignal(str)               # port
    connection_failed = pyqtSignal(str)       # error message
    disconnected = pyqtSignal(str, bool)      # reason, unexpected (cable pulled...)
    currents = pyqtSignal(list)               # [Ia, Ib(, Ic)] in A
    hall = pyqtSignal(int)                    # Hall state 0..7
    frame = pyqtSignal(str, str)              # direction (">>", "<<", "!!"), text
    warning = pyqtSignal(str)                 # non-fatal problem (KO, timeout...)

    def __init__(self, port, baudrate, config, mode="all", parent=None):
        super().__init__(parent)
        self.port = port
        self.baudrate = baudrate
        self.timeout_s = float(config["serial"]["timeout_s"])
        self.period_s = max(int(config["polling"]["period_ms"]), 20) / 1000.0
        self.zero_on_disconnect = bool(config["pwm"]["zero_on_disconnect"])

        self._mode = mode if mode in MODES else "all"
        self._running = True
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._pwm_target = [0] * PWM_CHANNELS
        self._pwm_sent = [None] * PWM_CHANNELS   # None = never sent -> send on connect
        self._commands = queue.Queue()
        self._ser = None

    # ---- API called from the GUI thread -------------------------------------
    def set_mode(self, mode):
        if mode in MODES:
            self._mode = mode
            self._wake.set()

    def set_pwm(self, channel, percent):
        with self._lock:
            self._pwm_target[channel - 1] = int(percent)
        self._wake.set()

    def set_led(self, led, on):
        self._commands.put(f"LED;{led};{1 if on else 0}")
        self._wake.set()

    def all_to_zero(self):
        """PWM 0 on every channel and every LED off, whatever the active mode."""
        with self._lock:
            self._pwm_target = [0] * PWM_CHANNELS
            self._pwm_sent = [0] * PWM_CHANNELS      # sent below, no duplicate from _flush_pwm
        for ch in range(1, PWM_CHANNELS + 1):
            self._commands.put(f"PWM;{ch};0")
        for led in LEDS:
            self._commands.put(f"LED;{led};0")
        self._wake.set()

    def send_raw(self, text):
        """Send a frame typed by the user, as-is (the reply shows in the console)."""
        text = text.strip()
        if text:
            self._commands.put(text)
            self._wake.set()

    def stop(self):
        self._running = False
        self._wake.set()

    # ---- worker thread -------------------------------------------------------
    def run(self):
        try:
            self._ser = serial.serial_for_url(
                self.port, baudrate=self.baudrate, timeout=self.timeout_s,
                write_timeout=self.timeout_s)
            self._ser.reset_input_buffer()
        except (serial.SerialException, OSError, ValueError) as exc:
            log.error("Cannot open %s: %s", self.port, exc)
            self.connection_failed.emit(f"Cannot open {self.port}:\n{exc}")
            return

        log.info("Connected to %s @ %d", self.port, self.baudrate)
        self.connected.emit(self.port)

        reason, unexpected = "Disconnected", False
        next_poll = time.monotonic()
        try:
            while self._running:
                self._flush_commands()
                self._flush_pwm()

                now = time.monotonic()
                if now >= next_poll:
                    self._poll()
                    next_poll = now + self.period_s

                self._wake.wait(max(0.0, next_poll - time.monotonic()))
                self._wake.clear()
        except (serial.SerialException, OSError) as exc:
            log.error("Serial error on %s: %s", self.port, exc)
            reason, unexpected = f"Connection lost on {self.port}: {exc}", True
        finally:
            self._shutdown(safe_stop=not unexpected)

        self.disconnected.emit(reason, unexpected)

    def _shutdown(self, safe_stop):
        try:
            if safe_stop and self.zero_on_disconnect and self._ser and self._ser.is_open:
                for ch in range(1, PWM_CHANNELS + 1):
                    self._transact(f"PWM;{ch};0")
                log.info("All PWM channels set to 0 before disconnecting")
        except (serial.SerialException, OSError) as exc:
            log.warning("Could not reset PWM before disconnecting: %s", exc)
        finally:
            if self._ser is not None:
                try:
                    self._ser.close()
                except (serial.SerialException, OSError):
                    pass
            log.info("Disconnected from %s", self.port)

    def _transact(self, cmd):
        """Send one command and return the reply line ('' on timeout)."""
        # Drop late replies from an earlier timeout so request/answer stay in sync.
        if self._ser.in_waiting:
            self._ser.reset_input_buffer()
        self._ser.write((cmd + "\n").encode("ascii", errors="replace"))
        self.frame.emit(">>", cmd)
        reply = self._ser.readline().decode("utf-8", errors="replace").strip()
        log.debug("%s -> %r", cmd, reply)
        if reply:
            self.frame.emit("<<", reply)
        else:
            self.frame.emit("!!", "no reply (timeout)")
            self.warning.emit(f"No reply to '{cmd}' (timeout)")
        return reply

    def _flush_commands(self):
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            kind, value = parse_response(self._transact(cmd))
            if kind == "ko":
                self.warning.emit(f"STM32 rejected '{cmd}'")
            else:
                self._dispatch(kind, value)     # e.g. manual "HALL;0;0" also updates the tab

    def _flush_pwm(self):
        with self._lock:
            targets = list(self._pwm_target)
            pending = [(i, v) for i, v in enumerate(targets) if v != self._pwm_sent[i]]
        for i, value in pending:
            cmd = f"PWM;{i + 1};{value}"
            reply = self._transact(cmd)
            if not reply:
                continue        # timeout: retried on the next loop
            with self._lock:
                self._pwm_sent[i] = value
            if parse_response(reply)[0] == "ko":
                self.warning.emit(f"STM32 rejected '{cmd}'")

    def _poll(self):
        commands = POLL_COMMANDS.get(self._mode)
        if not commands:
            self._check_link()
        for cmd in commands or ():
            self._dispatch(*parse_response(self._transact(cmd)))

    def _check_link(self):
        """PWM/LED tabs send nothing periodically: still touch the port so an
        unplugged cable is detected (in_waiting raises SerialException), and show
        any unsolicited line from the STM32 in the console."""
        if self._ser.in_waiting:
            line = self._ser.readline().decode("utf-8", errors="replace").strip()
            if line:
                self.frame.emit("<<", line)

    def _dispatch(self, kind, value):
        if kind == "adc":
            self.currents.emit(value)
        elif kind == "hall":
            self.hall.emit(value)
