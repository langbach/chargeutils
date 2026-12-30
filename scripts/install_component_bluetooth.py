"""Install the Bluetooth dependency expected by the component fixtures."""

import re
import subprocess
import sys
from importlib.metadata import distribution


def bluetooth_pin(constraints: str) -> str:
    pins = [
        line.strip()
        for line in constraints.splitlines()
        if re.match(r"habluetooth\b", line.strip(), re.IGNORECASE)
    ]
    if len(pins) != 1 or not re.fullmatch(r"habluetooth==[0-9]+(?:\.[0-9]+)+", pins[0]):
        raise ValueError("Expected one exact habluetooth pin from Home Assistant")
    return pins[0]


if __name__ == "__main__":
    core = distribution("homeassistant")
    path = core.locate_file("homeassistant/package_constraints.txt")
    pin = bluetooth_pin(path.read_text(encoding="utf-8"))
    print(f"Home Assistant {core.version} requires {pin}", flush=True)
    subprocess.run([sys.executable, "-m", "pip", "install", pin], check=True)
