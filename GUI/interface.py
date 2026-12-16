"""Padelec microcontroller tester - desktop GUI.

Run:  GUI/.venv/Scripts/python GUI/interface.py   (from any directory)
Settings: GUI/config.json (defaults); the last used port/baud rate are remembered.

Tabs: "All" (default overview: every function on one page, ADC + Hall polled)
then one tab per test mode (PWM, LED, ADC, Hall). Only the active tab's commands
are sent. "TOUT À ZÉRO" and the console's manual frames work whatever the tab.

Each function lives in one panel widget (panel_pwm, panel_led, ...) that is moved
between its own tab and the "All" overview, so there is a single set of controls.
"""
import logging
import sys
from datetime import datetime
from pathlib import Path

from PyQt5 import uic
from PyQt5.QtCore import QSettings, Qt, QTimer
from PyQt5.QtGui import QIntValidator, QKeySequence
from PyQt5.QtWidgets import QApplication, QMainWindow, QMessageBox, QShortcut
from serial.tools import list_ports

from config import load_config
from serial_worker import SerialWorker

HERE = Path(__file__).resolve().parent
UI_FILE = HERE / "UI" / "main.ui"
NO_READING = "--"
TAB_MODES = ("all", "pwm", "led", "adc", "hall")   # same order as the tabs in main.ui
FUNCTIONS = ("pwm", "led", "adc", "hall")

log = logging.getLogger("padelec.gui")


# ---- small widget helpers ----------------------------------------------------
def repolish(widget):
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def set_led_visual(btn, on):
    """LED visual state is stored in the "ledState" property (see main.ui stylesheet)."""
    btn.setProperty("ledState", "on" if on else "off")
    btn.setText("OFF" if on else "ON")   # text = action performed by the next click
    repolish(btn)


def toggle_led(btn):
    on = btn.property("ledState") != "on"
    set_led_visual(btn, on)
    return on


class MainWindow(QMainWindow):
    def __init__(self, config):
        super().__init__()
        uic.loadUi(str(UI_FILE), self)
        self.config = config
        self.settings = QSettings("Padelec", "MicrocontrollerTester")
        self.worker = None
        self.is_connected = False
        self._known_ports = None

        self.sliders = [self.verticalSlider_pwm1, self.verticalSlider_pwm2, self.verticalSlider_pwm3]
        self.pwm_labels = [self.pwm_value1, self.pwm_value2, self.pwm_value3]
        self.led_buttons = {1: self.ledOnButton_1, 2: self.ledOnButton_2}   # supported by firmware

        self._setup_pickers()
        self._setup_controls()
        self._setup_console()
        self.testTabs.currentChanged.connect(self.on_tab_changed)
        self._place_panels(self.current_mode())
        self.clear_readouts()

        self.port_timer = QTimer(self)
        self.port_timer.timeout.connect(self.refresh_ports)
        refresh_ms = int(self.config["ui"]["port_autorefresh_ms"])
        if refresh_ms > 0:
            self.port_timer.start(refresh_ms)

        self.update_ui_state()
        self.statusbar.showMessage("Disconnected - choose a serial port and press Connect")

    # ---- setup --------------------------------------------------------------
    def _setup_pickers(self):
        serial_cfg = self.config["serial"]
        self._preferred_port = self.settings.value("serial/port", serial_cfg["default_port"], type=str)

        self.serial_port_liste.currentIndexChanged.connect(self.update_ui_state)
        self.refreshPortsButton.clicked.connect(lambda: self.refresh_ports(force=True))
        QShortcut(QKeySequence("F5"), self, activated=lambda: self.refresh_ports(force=True))
        self.refresh_ports(force=True)

        self.baudrate_liste.setValidator(QIntValidator(300, 10_000_000, self))
        self.baudrate_liste.addItems([str(b) for b in serial_cfg["baudrates"]])
        baud = self.settings.value("serial/baudrate", serial_cfg["baudrate"], type=int)
        self.baudrate_liste.setCurrentText(str(baud))

        self.connectButton.clicked.connect(self.connect_serial)
        self.disconnectButton.clicked.connect(self.disconnect_serial)
        self.allZeroButton.clicked.connect(self.all_to_zero)
        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self.all_to_zero)

    def _setup_controls(self):
        max_percent = max(0, min(100, int(self.config["pwm"]["max_percent"])))
        for channel, (slider, label) in enumerate(zip(self.sliders, self.pwm_labels), start=1):
            slider.setMaximum(max_percent)
            slider.valueChanged.connect(
                lambda value, ch=channel, lbl=label: self.on_pwm_changed(ch, lbl, value))

        for led, btn in self.led_buttons.items():
            set_led_visual(btn, False)
            btn.clicked.connect(lambda _checked, n=led, b=btn: self.on_led_clicked(n, b))

        # LED 3 has no firmware counterpart: local toggle only (unchanged behaviour).
        set_led_visual(self.ledOnButton_3, False)
        self.ledOnButton_3.clicked.connect(lambda: toggle_led(self.ledOnButton_3))

    def _setup_console(self):
        self.console_output.setMaximumBlockCount(max(100, int(self.config["console"]["max_lines"])))
        self.console_input.returnPressed.connect(self.send_manual_frame)
        self.console_send_button.clicked.connect(self.send_manual_frame)
        self.console_clear_button.clicked.connect(self.console_output.clear)

    # ---- serial ports -------------------------------------------------------
    def selected_port(self):
        return self.serial_port_liste.currentData()

    def selected_baudrate(self):
        try:
            return int(self.baudrate_liste.currentText())
        except ValueError:
            return None

    def current_mode(self):
        return TAB_MODES[self.testTabs.currentIndex()]

    def refresh_ports(self, force=False):
        if self.worker is not None:          # never touch the list while connected
            return
        ports = sorted(list_ports.comports(), key=lambda p: p.device)
        devices = [p.device for p in ports]
        if not force and devices == self._known_ports:
            return
        self._known_ports = devices

        wanted = self.selected_port() or self._preferred_port
        combo = self.serial_port_liste
        combo.blockSignals(True)
        combo.clear()
        if not ports:
            combo.addItem("No serial port found", None)
        for p in ports:
            desc = p.description if p.description and p.description not in ("n/a", p.device) else ""
            combo.addItem(f"{p.device} - {desc}" if desc else p.device, p.device)
            combo.setItemData(combo.count() - 1, p.hwid, Qt.ToolTipRole)
        index = combo.findData(wanted)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)
        self.update_ui_state()

    # ---- connection ---------------------------------------------------------
    def connect_serial(self):
        port, baud = self.selected_port(), self.selected_baudrate()
        if not port:
            QMessageBox.warning(self, "No port", "Select a serial port first.")
            return
        if not baud:
            QMessageBox.warning(self, "Invalid baud rate", "Enter a valid baud rate.")
            return

        self.reset_controls()
        self.clear_readouts()
        self.worker = SerialWorker(port, baud, self.config, mode=self.current_mode())
        self.worker.connected.connect(self.on_connected)
        self.worker.connection_failed.connect(self.on_connection_failed)
        self.worker.disconnected.connect(self.on_disconnected)
        self.worker.currents.connect(self.on_currents)
        self.worker.hall.connect(self.on_hall)
        self.worker.frame.connect(self.append_frame)
        self.worker.warning.connect(lambda msg: self.statusbar.showMessage(msg, 3000))
        self.worker.finished.connect(self.on_worker_finished)
        self.worker.start()

        self.statusbar.showMessage(f"Connecting to {port} @ {baud}...")
        self.update_ui_state()

    def disconnect_serial(self):
        if self.worker is not None:
            self.statusbar.showMessage("Disconnecting...")
            self.worker.stop()

    def on_connected(self, port):
        self.is_connected = True
        self._preferred_port = port
        self.save_settings()
        self.append_info(f"connected to {port} @ {self.worker.baudrate}")
        self.statusbar.showMessage(f"Connected - {port} @ {self.worker.baudrate} baud")
        self.update_ui_state()

    def on_connection_failed(self, message):
        self.statusbar.showMessage("Connection failed")
        self.append_info(message.replace("\n", " "))
        QMessageBox.critical(self, "Connection failed", message)

    def on_disconnected(self, reason, unexpected):
        self.is_connected = False
        self.clear_readouts()
        self.append_info(reason)
        self.statusbar.showMessage(reason)
        if unexpected:
            QMessageBox.warning(self, "Connection lost", reason)

    def on_worker_finished(self):
        self.worker.deleteLater()
        self.worker = None
        self.is_connected = False
        self.reset_controls()
        self.refresh_ports(force=True)
        self.update_ui_state()

    def update_ui_state(self):
        busy = self.worker is not None
        connected = self.is_connected
        for w in (self.serial_port_liste, self.baudrate_liste, self.refreshPortsButton):
            w.setEnabled(not busy)
        self.connectButton.setEnabled(not busy and self.selected_port() is not None)
        self.disconnectButton.setEnabled(busy)
        for w in self.sliders + list(self.led_buttons.values()) + [
                self.allZeroButton, self.console_input, self.console_send_button]:
            w.setEnabled(connected)

    # ---- test modes ---------------------------------------------------------
    def _shows(self, function):
        """True if the active tab displays this function (its own tab or "All")."""
        return self.current_mode() in (function, "all")

    def _place_panels(self, mode):
        """Move the panel(s) shown by `mode` into the visible tab."""
        for function in (FUNCTIONS if mode == "all" else (mode,)):
            panel = getattr(self, f"panel_{function}")
            target = getattr(self, f"layout_all_{function}" if mode == "all" else f"layout_tab_{function}")
            target.addWidget(panel)
            panel.show()

    def on_tab_changed(self, _index):
        mode = self.current_mode()
        self._place_panels(mode)
        if self.worker is not None:
            self.worker.set_mode(mode)
        if not self._shows("adc"):
            self._clear_adc()
        if not self._shows("hall"):
            self._clear_hall()

    def all_to_zero(self):
        if self.worker is None or not self.is_connected:
            return
        self.worker.all_to_zero()
        self.reset_controls()
        self.statusbar.showMessage("All outputs set to 0 (PWM 0 %, LEDs off)", 4000)

    # ---- controls & readouts ------------------------------------------------
    def reset_controls(self):
        """Sliders back to 0 % and LEDs off, without sending anything."""
        for slider, label in zip(self.sliders, self.pwm_labels):
            slider.blockSignals(True)
            slider.setValue(0)
            slider.blockSignals(False)
            label.setText("0%")
        for btn in self.led_buttons.values():
            set_led_visual(btn, False)

    def on_pwm_changed(self, channel, label, value):
        label.setText(f"{value}%")
        if self.worker is not None:
            self.worker.set_pwm(channel, value)

    def on_led_clicked(self, led, btn):
        on = toggle_led(btn)
        if self.worker is not None:
            self.worker.set_led(led, on)

    def _clear_adc(self):
        for lcd in (self.lcdNumber_ia, self.lcdNumber_ib, self.lcdNumber_ic, self.lcdNumber_voltage):
            lcd.display(NO_READING)

    def _clear_hall(self):
        self.hall_state_value.setText(NO_READING)
        self._set_hall_status(None, NO_READING)

    def clear_readouts(self):
        self._clear_adc()
        self._clear_hall()

    def on_currents(self, values):
        if not self._shows("adc"):
            return
        lcds = (self.lcdNumber_ia, self.lcdNumber_ib, self.lcdNumber_ic)
        for lcd, value in zip(lcds, values):
            lcd.display(f"{value:.2f}")   # firmware sends 2 decimals

    def on_hall(self, state):
        if not self._shows("hall"):
            return
        self.hall_state_value.setText(str(state))
        if 1 <= state <= 6:
            self._set_hall_status("ok", f"OK — secteur {state}")
        else:
            self._set_hall_status("fault", f"Défaut capteur ({state})")

    def _set_hall_status(self, state, text):
        self.hall_status.setText(text)
        self.hall_status.setProperty("hallState", state or "")
        repolish(self.hall_status)

    # ---- console ------------------------------------------------------------
    def _console_line(self, text):
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.console_output.appendPlainText(f"{stamp}  {text}")

    def append_frame(self, direction, text):
        self._console_line(f"{direction} {text}")

    def append_info(self, text):
        self._console_line(f"-- {text}")

    def send_manual_frame(self):
        text = self.console_input.text().strip()
        if not text or self.worker is None or not self.is_connected:
            return
        self.worker.send_raw(text)
        self.console_input.clear()

    # ---- persistence & shutdown --------------------------------------------
    def save_settings(self):
        if self._preferred_port:
            self.settings.setValue("serial/port", self._preferred_port)
        baud = self.selected_baudrate()
        if baud:
            self.settings.setValue("serial/baudrate", baud)

    def closeEvent(self, event):
        self.port_timer.stop()
        self.save_settings()
        if self.worker is not None:
            self.worker.stop()                 # sets PWM to 0 then closes the port
            if not self.worker.wait(3000):
                log.warning("Serial worker did not stop in time")
        event.accept()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = QApplication(sys.argv)
    window = MainWindow(load_config())
    window.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
