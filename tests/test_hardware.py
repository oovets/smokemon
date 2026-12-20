"""Linux and Jetson sysfs fixtures, wire bounds and historical hardware views."""

import json

import pytest
from dashboard_js import run_module

from smokemon import config, hardwareapi, heartbeat, schema
from smokemon.probes import hardware, host


@pytest.fixture
def sensors(monkeypatch, tmp_path):
    monkeypatch.setattr(hardware, "_SYS", tmp_path)
    monkeypatch.setattr(hardware, "_NVP", tmp_path / "nvpmodel")
    monkeypatch.setattr(host, "_LAST", {})

    def write(path, **entries):
        p = tmp_path / path
        p.mkdir(parents=True, exist_ok=True)
        for key, value in entries.items():
            (p / key).write_text(str(value) + "\n")

    return write


def test_tegra_metrics_units_and_rail_selection(sensors):
    host.last()["zones"] = {"CPU-therm": 49, "GPU-therm": 38, "Tboard": 56}
    sensors("class/devfreq/17000000.gpu", cur_freq=625000000)
    sensors("class/devfreq/17000000.gpu/device", load=415)
    sensors("devices/system/cpu/cpufreq/policy0", scaling_cur_freq=1000000)
    sensors("devices/system/cpu/cpufreq/policy4", scaling_cur_freq=1420800)
    sensors("class/hwmon/hwmon0", name="ina3221", in1_label="VDD_IN", in1_input=5000, curr1_input=1600,
            in2_label="VDD_CPU_GPU", power2_input=2750000)
    sensors("class/hwmon/hwmon1", name="pwm-fan", fan1_input=0)
    sensors("", nvpmodel="pm:3")
    result = hardware.snapshot()
    assert result["power_w"] == 8 and result["power_mode"] == "nvpmodel 3"
    assert result["rails"] == [{"name": "VDD_IN", "watts": 8}, {"name": "VDD_CPU_GPU", "watts": 2.75}]
    assert (result["cpu_temp_c"], result["gpu_temp_c"]) == (49, 38)
    assert (result["cpu_mhz"], result["gpu_mhz"], result["gpu_pct"]) == (1420.8, 625, 41.5)
    assert result["fan_rpm"] == 0
    assert result["temperatures"][0] == {"name": "Tboard", "temp_c": 56}
    assert hardware.normalize(json.dumps(result)) == result


def test_no_total_inferred_from_legacy_jetson_rails(sensors):
    sensors("bus/i2c/drivers/ina3221x/0-0040/iio:device0", rail_name_0="VDD_CPU", in_power0_input=1320,
            rail_name_1="VDD_GPU", in_voltage1_input=900, in_current1_input=1000)
    data = hardware.snapshot()
    assert "power_w" not in data
    assert data["rails"] == [{"name": "VDD_CPU", "watts": 1.32}, {"name": "VDD_GPU", "watts": 0.9}]


def test_cpu_gpu_cooling_request_does_not_count_fans(sensors):
    sensors("class/thermal/cooling_device0", type="pwm-fan", cur_state=2)
    assert "cooling_requests" not in hardware.snapshot()
    sensors("class/thermal/cooling_device1", type="cpufreq-cooling-0", cur_state=0)
    assert hardware.snapshot()["cooling_requests"] == 0
    sensors("class/thermal/cooling_device2", type="gpu-balanced", cur_state=3)
    assert hardware.snapshot()["cooling_requests"] == 1


def test_generic_linux_cpu_gpu_and_fan_readings(sensors):
    sensors("class/hwmon/hwmon0", name="amdgpu", temp1_input=62000, temp1_label="edge", freq1_input=345000000)
    sensors("class/hwmon/hwmon1", name="coretemp", temp1_input=44000, temp1_label="Package id 0",
            fan1_input=1450, fan1_label="rear")
    sensors("class/drm/card1/device", gpu_busy_percent=12)
    sensors("firmware/acpi", platform_profile="balanced")
    host.last()["throttle_count"] = 542
    result = hardware.snapshot()
    assert (result["cpu_temp_c"], result["gpu_temp_c"], result["gpu_pct"]) == (44, 62, 12)
    assert result["gpu_mhz"] == 345 and result["fans"] == [{"name": "rear", "rpm": 1450}]
    assert result["throttle_count"] == 542 and result["power_mode"] == "balanced"


def test_invalid_or_missing_sensors_are_absent(sensors):
    assert hardware.snapshot() == {}
    sensors("class/hwmon/hwmon0", name="coretemp", temp1_input=-273150, fan1_input=-1)
    sensors("devices/system/cpu/cpufreq/policy0", scaling_cur_freq="unknown")
    sensors("class/devfreq/17000000.gpu", cur_freq=-400000)
    sensors("class/devfreq/17000000.gpu/device", load=1010)
    sensors("", nvpmodel="unknown contents")
    host.last()["zones"] = {"Board": 62.5}
    assert hardware.snapshot() == {"temperatures": [{"name": "Board", "temp_c": 62.5}]}


def test_only_valid_and_bounded_sensor_fields():
    raw = {"cpu_mhz": float("inf"), "gpu_pct": False, "gpu_temp_c": float("nan"), "power_mode": "a\nb",
           "throttle_bits": 1.2, "fan_rpm": -1, "throttle_count": 0, "power_w": 1e6,
           "rails": [{"name": "in", "watts": 5, "extra": "private"}] * 1000, "extra": "private"}
    assert hardware.normalize(raw) == {"rails": [{"name": "in", "watts": 5}] * 6, "throttle_count": 0}
    for obj in (b"{}", "{", "[]", " " * 4097, '["a"]', "[" * 2000 + "]" * 2000, None):
        assert hardware.normalize(obj) == {}


def test_heartbeat_summary_keeps_only_the_hottest_zones_and_three_rails(sensors):
    host.last()["zones"] = {f"Zone {i}": 38 + i for i in range(10)}
    sensors("class/hwmon/hwmon0", name="pwm-fan", fan1_input=1200)
    sample = hardware.snapshot()
    sample["rails"] = [{"name": f"rail {i}", "watts": i} for i in range(6)]
    summary = hardware.summary(sample)
    assert [r["temp_c"] for r in summary["temperatures"]] == [47, 46, 45]
    assert len(summary["rails"]) == 3 and summary["fan_rpm"] == 1200
    assert "fans" not in summary and sample["fans"] and len(sample["temperatures"]) == 8
    assert hardware.summary({}) == {}


def test_heartbeat_sparse_hardware_can_be_disabled(node_db, sensors, monkeypatch):
    host.last().update(zones={"cpu-thermal": 53.5}, pi_bits=0x10000)
    for enabled in (True, False):
        monkeypatch.setattr(config, "HARDWARE_ENABLED", enabled)
        heartbeat.collect(node_db)
    rows = node_db.execute("SELECT hardware_json FROM heartbeats ORDER BY id").fetchall()
    assert hardware.normalize(rows[0][0])["throttle_bits"] == 0x10000
    assert hardware.normalize(rows[0][0])["cpu_temp_c"] == 53.5
    assert rows[1][0] is None


def test_fleet_respects_time_and_mixed_agent_versions(seed):
    now = 1800000000
    seed.heartbeat("pi", now - 1, site="One", temp_c=48, throttle_bits=4)
    seed.heartbeat("old", now - 8000, temp_c=85)
    seed.heartbeat("server", now, temp_c=45, hardware_json='{"gpu_temp_c":62,"gpu_pct":44}')
    seed.heartbeat("future", now + 20)
    seed.heartbeat("server", now + 10, hardware_json='{"gpu_temp_c":70}')
    schema.insert(seed.conn, "device_facts", [dict(ts=now - 100, key="model", value="Old model"),
                                             dict(ts=now + 5, key="model", value="New model"),
                                             dict(ts=now - 100, key="unrelated", value="private")], node="server")
    rows = hardwareapi.overview(seed.conn, now, replay=True)["nodes"]
    assert [r["node"] for r in rows] == ["server", "pi", "old"]
    assert rows[0]["hottest_c"] == 62 and rows[0]["inventory"] == {"model": "Old model"}
    assert rows[1]["site"] == "One" and rows[1]["sensors"] == {"throttle_bits": 4}
    assert rows[2]["liveness"] == "dead"
    assert hardwareapi.overview(seed.conn, now+50)["nodes"][0]["inventory"]["model"] == "New model"


def test_incident_hardware_is_escaped_and_preserves_zeroes():
    rendered = run_module("""
      import { HardwareEvidence } from "@/js/hardware.mjs";
      import { toHTML } from "@render";
      console.log(JSON.stringify(toHTML(HardwareEvidence({data: input}))));
    """, {"gpu_pct": 0, "throttle_bits": 4, "rails": [{"name": "<img>", "watts": 6.25}]})
    assert "0%" in rendered and "Throttled" in rendered and "6.25 W" in rendered
    assert "<img>" not in rendered and "&lt;img&gt;" in rendered
