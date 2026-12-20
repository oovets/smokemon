"""Small hardware snapshots, carried with a heartbeat or an incident transition.

Reuse the host probe's thermal and throttle samples. The other sensors are
optional read-only sysfs attributes. No shell, root helper or sampling loop.
"""

from __future__ import annotations

import json
import re
from itertools import islice
from pathlib import Path

_SYS = Path("/sys")
_NVP = Path("/var/lib/nvpmodel/status")
# A physical input channel measures board power. Summing CPU/GPU rails would
# double count on boards that expose both the input and the downstream rails.
_INPUTS = {"VDD_IN", "POM_5V_IN", "VDD_5V_IN", "VDD_IN_5V"}
_LIMITS = {
    "cpu_temp_c": (-60, 200), "gpu_temp_c": (-60, 200), "gpu_pct": (0, 100),
    "cpu_mhz": (0, 20000), "gpu_mhz": (0, 20000), "power_w": (0, 10000),
    "fan_rpm": (0, 100000), "throttle_count": (0, 2**53 - 1), "throttle_bits": (0, 0xFFFFFFFF),
    "cooling_requests": (0, 32),
}
_GROUPS = {"temperatures": ("temp_c", "cpu_temp_c", 8), "fans": ("rpm", "fan_rpm", 4), "rails": ("watts", "power_w", 6)}


def _number(key, n):
    lo, hi = _LIMITS[key]
    if key in ("throttle_bits", "throttle_count", "cooling_requests") and type(n) is not int:
        return False
    return type(n) in (float, int) and lo <= n <= hi


def _label(text):
    return text if isinstance(text, str) and 0 < len(text) <= 48 and text.isascii() and text.isprintable() else None


def normalize(raw) -> dict:
    """Whitelist the fields and ranges that can reach the dashboard and rollups."""
    if isinstance(raw, str) and len(raw) <= 4096:
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {k: raw[k] for k in _LIMITS if _number(k, raw.get(k))}
    if mode := _label(raw.get("power_mode")):
        out["power_mode"] = mode
    for group, (field, key, limit) in _GROUPS.items():
        values = raw.get(group)
        if isinstance(values, list):
            rows = [{"name": r["name"], field: r[field]} for r in values[:limit]
                    if isinstance(r, dict) and _label(r.get("name")) and _number(key, r.get(field))]
            if rows:
                out[group] = rows
    return out


def summary(data: dict) -> dict:
    """Keep the periodic report small. Full sensor detail stays on the incident."""
    out = {k: v for k, v in data.items() if k not in _GROUPS}
    for key in ("temperatures", "rails"):
        if data.get(key):
            out[key] = data[key][:3]
    return out


def _read(path):
    try:
        with path.open("rb") as f:
            return f.read(128).decode("ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _value(path, divisor=1):
    try:
        value = int(_read(path))
        return value if divisor == 1 else round(value / divisor, 3)
    except (ValueError, OverflowError):
        return None


def _paths(folder, pattern, limit):
    try:
        return sorted(islice(folder.glob(pattern), limit))
    except OSError:
        return []


def _clocks(out):
    root = _SYS / "devices/system/cpu"
    policies = _paths(root, "cpufreq/policy*/scaling_cur_freq", 32) or _paths(root, "cpu*/cpufreq/scaling_cur_freq", 32)
    clocks = [_value(path, 1000) for path in policies]
    out["cpu_mhz"] = max((v for v in clocks if _number("cpu_mhz", v)), default=None)

    for dev in _paths(_SYS, "class/devfreq/*gpu*", 4):
        # Tegra devfreq uses Hz and the nvgpu load sensor reports per mille.
        out["gpu_mhz"] = _value(dev / "cur_freq", 1_000_000)
        out["gpu_pct"] = _value(dev / "device/load", 10)
        if out["gpu_mhz"] is not None or out["gpu_pct"] is not None:
            return
    for dev in _paths(_SYS, "class/drm/card[0-9]*/device", 8):
        if (busy := _value(dev / "gpu_busy_percent")) is not None:
            out["gpu_pct"] = busy
            return


def _rail(rails, name, watts):
    if _label(name) and _number("power_w", watts):
        rails.append({"name": name, "watts": round(watts, 3)})


def _sensors(zones, fans, rails, out):
    for chip in _paths(_SYS, "class/hwmon/hwmon*", 24):
        name = _read(chip / "name") or chip.name
        if name in ("coretemp", "k10temp", "amdgpu", "i915", "nouveau", "zenpower"):
            for path in _paths(chip, "temp*_input", 8):
                label = _read(chip / path.name.replace("_input", "_label")) or path.name.split("_")[0]
                value = _value(path, 1000)
                if _number("cpu_temp_c", value):
                    kind = "GPU" if name in ("amdgpu", "i915", "nouveau") else "CPU"
                    zones.setdefault(f"{kind} {label}", value)
            if name in ("amdgpu", "i915", "nouveau") and not out.get("gpu_mhz"):
                out["gpu_mhz"] = _value(chip / "freq1_input", 1_000_000)
        for path in _paths(chip, "fan*_input", 4):
            rpm = _value(path)
            if _number("fan_rpm", rpm):
                label = _read(chip / path.name.replace("_input", "_label")) or f"{name} {path.name.split('_')[0]}"
                fans.append({"name": label, "rpm": rpm})
        if name.startswith("ina3221"):
            for i in range(1, 4):
                label = _read(chip / f"in{i}_label") or f"{chip.name} rail {i}"
                watts = _value(chip / f"power{i}_input", 1_000_000)
                if watts is None:
                    mv, ma = _value(chip / f"in{i}_input"), _value(chip / f"curr{i}_input")
                    if mv is not None and ma is not None:
                        watts = mv * ma / 1_000_000
                _rail(rails, label, watts)
    if not fans:
        rpm = _value(_SYS / "devices/platform/pwm-fan/rpm_measured")
        if _number("fan_rpm", rpm):
            fans.append({"name": "PWM fan", "rpm": rpm})
    if not rails:
        # Legacy JetPack exports INA3221 channels via IIO instead of hwmon.
        for dev in _paths(_SYS, "bus/i2c/drivers/ina3221*/*/iio:device*", 4):
            for i in range(3):
                label = _read(dev / f"rail_name_{i}") or f"{dev.name} rail {i}"
                watts = _value(dev / f"in_power{i}_input", 1000)
                if watts is None:
                    mv, ma = _value(dev / f"in_voltage{i}_input"), _value(dev / f"in_current{i}_input")
                    if mv is not None and ma is not None:
                        watts = mv * ma / 1_000_000
                _rail(rails, label, watts)


def _power_mode():
    status = _read(_NVP)
    match = re.search(r"^pm\s*:\s*(\d{1,4})\s*$", status, re.I | re.M)
    if match:
        return "nvpmodel " + match[1]
    return _read(_SYS / "firmware/acpi/platform_profile")


def _cooling_requests():
    # A nonzero thermal cooling state is a kernel request, not proof of a
    # clock reduction. Exclude fans and never infer throttling from clock speed.
    states = []
    for dev in _paths(_SYS, "class/thermal/cooling_device*", 32):
        name = _read(dev / "type").lower()
        if "fan" in name or not name.startswith(("cpufreq", "cpu-balanced", "gpu-balanced", "devfreq-gpu")):
            continue
        state = _value(dev / "cur_state")
        if state is not None and 0 <= state < 2**31:
            states.append(state)
    return sum(s > 0 for s in states) if states else None


def snapshot() -> dict:
    from . import host

    cached = host.last()
    zones = {k: v for k, v in (cached.get("zones") or {}).items() if _number("cpu_temp_c", v)}
    fans, rails = [], []
    out = {"throttle_count": cached.get("throttle_count"), "throttle_bits": cached.get("pi_bits")}
    _clocks(out)
    _sensors(zones, fans, rails, out)
    for kind, prefix in (("cpu", ("cpu", "x86_pkg_temp")), ("gpu", ("gpu",))):
        out[f"{kind}_temp_c"] = max((v for k, v in zones.items() if k.lower().startswith(prefix)), default=None)
    out["temperatures"] = [{"name": k, "temp_c": v} for k, v in sorted(zones.items(), key=lambda p: -p[1])[:8]]
    rails.sort(key=lambda r: r["name"].upper() not in _INPUTS)
    out["fans"], out["rails"] = fans, rails
    out["fan_rpm"] = max((f["rpm"] for f in fans), default=None)
    out["power_w"] = next((r["watts"] for r in rails if r["name"].upper() in _INPUTS), None)
    out["power_mode"] = _power_mode()
    out["cooling_requests"] = _cooling_requests()
    return normalize(out)
