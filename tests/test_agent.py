from datetime import UTC, datetime
import json
import os
from pathlib import Path

import pytest

from apt_upgrade_agent import (
    ANNOUNCE,
    Agent,
    Config,
    load_config,
    overall_percent,
    run_upgrade,
    upgrade_running,
    write_progress,
)

FAKE_APT_GET = str(Path(__file__).with_name("fake_apt_get.py"))
CHANGED = datetime(2026, 12, 13, 3, 17, tzinfo=UTC)
PENDING = {
    "bluez": ["5.82-1", "5.82-1.1+rpt3"],
    "chromium": ["1:155.0-1", "1:156.0-1"],
    "ffmpeg": ["8:7.1.5-0", "8:7.1.6-0"],
}
STATE_TOPIC = "apt-upgrade/pi/state"
COMMAND_TOPIC = "apt-upgrade/pi/command"
UPDATE_KEYS = {
    "installed_version",
    "latest_version",
    "title",
    "release_summary",
    "in_progress",
    "update_percentage",
}


class Host:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = path
        self.published: list[tuple[str, str, bool]] = []
        self.launched: list[tuple[list[str], str]] = []
        self.running = False
        self.completes_upgrades = True
        self.progress_path = path / "run" / "progress.json"
        self.reboot_required = path / "reboot-required"
        self.set_pending(PENDING)
        monkeypatch.setenv("FAKE_APT_STATE", str(path))

    def set_pending(self, pending: dict[str, list[str]]) -> None:
        (self.path / "pending.json").write_text(json.dumps(pending))

    def agent(self, **config) -> Agent:
        return Agent(
            Config(mqtt_host="broker", host="pi", **config),
            lambda topic, payload, retain: self.published.append((topic, payload, retain)),
            apt_get=FAKE_APT_GET,
            launch=self.launch,
            running=lambda: self.running,
            progress_path=self.progress_path,
            changed=lambda: CHANGED,
            reboot_required=self.reboot_required,
        )

    def launch(self, packages: list[str], mode: str) -> None:
        self.launched.append((packages, mode))
        if self.completes_upgrades:
            run_upgrade(FAKE_APT_GET, packages, self.progress_path, mode)

    def calls(self) -> list[str]:
        log = self.path / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def states(self) -> list[dict]:
        return [json.loads(payload) for topic, payload, _ in self.published if topic == STATE_TOPIC]


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(tmp_path, monkeypatch)


def send(agent: Agent, command: object) -> None:
    payload = command if isinstance(command, bytes) else json.dumps(command).encode()
    agent.commands.put(payload)
    agent.step(timeout=0)


def test_first_step_scans_and_publishes_retained_state(host: Host) -> None:
    agent = host.agent()

    agent.step(timeout=0)

    assert host.published[-1][0] == STATE_TOPIC
    assert host.published[-1][2] is True
    state = host.states()[-1]
    assert state["count"] == 3
    assert state["packages"] == {name: new for name, (_, new) in PENDING.items()}
    assert state["status"] == "idle"
    assert state["last_upgrade"] == "2026-12-13T03:17:00+00:00"
    assert state["update"] == {
        "installed_version": "2026-12-13",
        "latest_version": "3 pending",
        "title": "Package upgrades",
        "release_summary": "bluez, chromium, ffmpeg",
        "in_progress": False,
        "update_percentage": None,
    }


def test_update_payload_carries_only_keys_home_assistant_accepts(host: Host) -> None:
    agent = host.agent()
    agent.step(timeout=0)

    assert set(host.states()[-1]["update"]) == UPDATE_KEYS


def test_no_pending_upgrades_reports_equal_versions(host: Host) -> None:
    host.set_pending({})
    agent = host.agent()

    agent.step(timeout=0)

    update = host.states()[-1]["update"]
    assert host.states()[-1]["count"] == 0
    assert update["installed_version"] == update["latest_version"] == "2026-12-13"


def test_scan_repeats_after_interval_and_not_before(host: Host) -> None:
    agent = host.agent(scan_interval=0.5)
    agent.step(timeout=0)
    agent.step(timeout=0)
    assert host.calls() == ["-s -q upgrade", "-s -q autoremove"]

    agent.step(timeout=0.6)
    agent.step(timeout=0)

    assert host.calls() == ["-s -q upgrade", "-s -q autoremove"] * 2


def test_scan_interval_zero_scans_once(host: Host) -> None:
    agent = host.agent(scan_interval=0)

    agent.step(timeout=0)
    agent.step(timeout=0.02)

    assert host.calls() == ["-s -q upgrade", "-s -q autoremove"]


def test_scan_refreshes_package_lists_when_configured(host: Host) -> None:
    agent = host.agent(refresh_package_lists=True)

    agent.step(timeout=0)

    assert host.calls() == ["update -q", "-s -q upgrade", "-s -q autoremove"]
    assert [state["status"] for state in host.states()] == ["fetching", "idle"]


def test_fetch_refreshes_lists_and_rescans(host: Host) -> None:
    agent = host.agent()
    agent.step(timeout=0)
    (host.path / "available.json").write_text(json.dumps({"bluez": ["5.82-1", "5.83-1"]}))

    send(agent, {"action": "fetch"})

    assert host.calls()[-3:] == ["update -q", "-s -q upgrade", "-s -q autoremove"]
    assert host.states()[-1]["count"] == 1
    assert host.states()[-1]["status"] == "idle"


def test_upgrade_all_reports_rising_progress_and_clears_pending(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    agent = host.agent()
    agent.step(timeout=0)

    send(agent, {"action": "upgrade"})
    started = host.states()[-1]
    agent.step(timeout=0)

    assert host.launched == [([], "upgrade")]
    assert started["status"] == "upgrading"
    assert started["update"]["in_progress"] is True
    assert started["update"]["update_percentage"] == 0.0
    upgrade_call = host.calls()[-3]
    assert upgrade_call.endswith(" upgrade")
    assert "--force-confold" in upgrade_call
    final = host.states()[-1]
    assert final["count"] == 0
    assert final["status"] == "idle"
    assert final["update"]["in_progress"] is False
    assert final["update"]["update_percentage"] is None
    assert caplog.messages[-2:] == ["Upgrade started: all packages", "Upgrade finished"]


def test_upgrade_selected_packages_leaves_the_rest(host: Host) -> None:
    agent = host.agent()
    agent.step(timeout=0)

    send(agent, {"action": "upgrade", "packages": ["bluez", "ffmpeg"]})
    agent.step(timeout=0)

    assert host.launched == [(["bluez", "ffmpeg"], "upgrade")]
    assert host.calls()[-3].endswith(" install --only-upgrade bluez ffmpeg")
    assert host.states()[-1]["packages"] == {"chromium": "1:156.0-1"}


def test_full_upgrade_also_installs_held_back_packages(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    (host.path / "held.json").write_text(json.dumps({"linux-image-rpi-2712": ["1", "2"]}))
    agent = host.agent()
    agent.step(timeout=0)

    send(agent, {"action": "full-upgrade"})
    agent.step(timeout=0)

    assert host.launched == [([], "full-upgrade")]
    assert host.calls()[-3].endswith(" full-upgrade")
    assert "--force-confold" in host.calls()[-3]
    assert not (host.path / "held.json").exists()
    assert host.states()[-1]["count"] == 0
    assert host.states()[-1]["status"] == "idle"
    assert "Upgrade started: full upgrade" in caplog.messages


def test_scan_reports_packages_no_longer_needed(host: Host) -> None:
    (host.path / "autoremove.json").write_text(json.dumps(["libcamera0.7", "python3-prctl"]))
    agent = host.agent()

    agent.step(timeout=0)

    assert host.states()[-1]["autoremove"] == ["libcamera0.7", "python3-prctl"]


def test_autoremove_removes_unused_packages(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    (host.path / "autoremove.json").write_text(json.dumps(["python3-prctl"]))
    agent = host.agent()
    agent.step(timeout=0)

    send(agent, {"action": "autoremove"})
    agent.step(timeout=0)

    assert host.launched == [([], "autoremove")]
    assert host.calls()[-3].endswith(" autoremove")
    assert host.states()[-1]["autoremove"] == []
    assert host.states()[-1]["count"] == 3
    assert host.states()[-1]["status"] == "idle"
    assert caplog.messages[-2:] == ["Autoremove started: python3-prctl", "Autoremove finished"]


def test_progress_is_published_while_the_upgrade_runs(host: Host) -> None:
    host.completes_upgrades = False
    agent = host.agent()
    agent.step(timeout=0)
    host.running = True
    send(agent, {"action": "upgrade"})

    write_progress(host.progress_path, 40.0, None)
    agent.step(timeout=0)
    assert host.states()[-1]["update"]["update_percentage"] == 40.0
    assert host.states()[-1]["status"] == "upgrading"

    write_progress(host.progress_path, 90.0, 0)
    agent.step(timeout=0)
    assert host.states()[-1]["status"] == "idle"


def test_commands_during_an_upgrade_are_ignored(host: Host) -> None:
    host.completes_upgrades = False
    agent = host.agent()
    agent.step(timeout=0)
    host.running = True
    send(agent, {"action": "upgrade"})
    calls = host.calls()

    send(agent, {"action": "fetch"})

    assert host.calls() == calls
    assert host.states()[-1]["status"] == "upgrading"


def test_failed_upgrade_reports_failed_and_keeps_pending(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    agent = host.agent()
    agent.step(timeout=0)
    (host.path / "exit_code").write_text("100")

    send(agent, {"action": "upgrade"})
    (host.path / "exit_code").unlink()
    agent.step(timeout=0)

    assert host.states()[-1]["status"] == "failed"
    assert host.states()[-1]["count"] == 3
    assert "Upgrade failed with exit code 100" in caplog.messages


def test_upgrade_that_dies_without_result_reports_failed(host: Host) -> None:
    host.completes_upgrades = False
    agent = host.agent()
    agent.step(timeout=0)

    send(agent, {"action": "upgrade"})
    agent.step(timeout=0)

    assert host.states()[-1]["status"] == "failed"


def test_agent_started_during_an_upgrade_resumes_reporting(host: Host) -> None:
    write_progress(host.progress_path, 55.0, None)
    host.running = True
    agent = host.agent()

    agent.step(timeout=0)

    assert host.calls() == []
    assert host.states()[-1]["status"] == "upgrading"
    assert host.states()[-1]["update"]["update_percentage"] == 55.0


@pytest.mark.parametrize(
    "command",
    [
        b"not json",
        b"\xff",
        [],
        {"action": "reboot"},
        {"action": "upgrade", "packages": "bluez"},
        {"action": "upgrade", "packages": ["bluez; reboot"]},
        {"action": "upgrade", "packages": ["-o=Dpkg::Pre-Invoke::=reboot"]},
        {"action": "upgrade", "packages": ["$(reboot)"]},
        {"action": "upgrade", "packages": ["Bluez"]},
        {"action": "upgrade", "packages": [5]},
        {"action": "fetch", "packages": ["bluez"]},
        {"action": "full-upgrade", "packages": ["bluez"]},
        {"action": "full_upgrade"},
        {"action": "autoremove", "packages": ["bluez"]},
    ],
)
def test_invalid_commands_are_rejected_without_calling_apt(host: Host, command: object) -> None:
    agent = host.agent()
    agent.step(timeout=0)
    calls = host.calls()

    send(agent, command)

    assert host.calls() == calls
    assert host.launched == []
    assert host.states()[-1]["status"] == "idle"


def test_reboot_required_shows_when_idle(host: Host) -> None:
    host.reboot_required.touch()
    agent = host.agent()

    agent.step(timeout=0)

    assert host.states()[-1]["status"] == "reboot_required"


def test_announce_publishes_discovery_availability_and_state(host: Host) -> None:
    agent = host.agent()
    agent.step(timeout=0)
    host.published.clear()

    agent.commands.put(ANNOUNCE)
    agent.step(timeout=0)

    topics = [(topic, retain) for topic, _, retain in host.published]
    assert topics == [
        ("homeassistant/device/apt_upgrade_pi/config", False),
        ("apt-upgrade/pi/availability", True),
        (STATE_TOPIC, True),
    ]
    discovery = json.loads(host.published[0][1])
    assert discovery["dev"] == {"ids": ["apt_upgrade_pi"], "name": "pi"}
    assert discovery["avty_t"] == "apt-upgrade/pi/availability"
    assert discovery["stat_t"] == STATE_TOPIC
    components = discovery["cmps"]
    assert {key: component["p"] for key, component in components.items()} == {
        "update": "update",
        "pending": "sensor",
        "last_upgrade": "sensor",
        "status": "sensor",
        "fetch": "button",
        "apply": "button",
        "full_upgrade": "button",
    }
    assert components["update"]["unique_id"] == "apt_upgrade_pi_update"
    assert components["update"]["cmd_t"] == COMMAND_TOPIC
    assert json.loads(components["update"]["payload_install"]) == {"action": "upgrade"}
    assert json.loads(components["fetch"]["pl_prs"]) == {"action": "fetch"}
    assert json.loads(components["apply"]["pl_prs"]) == {"action": "upgrade"}
    assert json.loads(components["full_upgrade"]["pl_prs"]) == {"action": "full-upgrade"}
    assert all(components[key]["ent_cat"] == "diagnostic" for key in ("pending", "last_upgrade", "status"))
    assert all(
        components[key]["ent_cat"] == "config" for key in ("fetch", "apply", "full_upgrade")
    )


def test_summary_stays_within_home_assistant_limit(host: Host) -> None:
    host.set_pending({f"package-with-a-long-name-{index}": ["1", "2"] for index in range(156)})
    agent = host.agent()

    agent.step(timeout=0)

    summary = host.states()[-1]["update"]["release_summary"]
    assert len(summary) <= 255
    assert summary.startswith("package-with-a-long-name-0, ")
    assert summary.endswith(" more")


@pytest.mark.parametrize(
    ("line", "percent"),
    [
        ("dlstatus:1:0.0000:Retrieving file 1 of 3", 0.0),
        ("dlstatus:3:100.0000:Retrieving file 3 of 3", 25.0),
        ("pmstatus:bluez:0.0000:Preparing bluez (arm64)", 25.0),
        ("pmstatus:libc6:arm64:50.0000:Unpacking libc6:arm64 (arm64)", 62.5),
        ("pmstatus:dpkg-exec:100.0000:Running dpkg", 100.0),
        ("pmerror:bluez:50.0000:failed", None),
        ("Reading package lists...", None),
        ("", None),
    ],
)
def test_overall_percent(line: str, percent: float | None) -> None:
    assert overall_percent(line) == percent


def test_load_config_reads_file_and_applies_defaults(tmp_path: Path) -> None:
    path = tmp_path / "agent.conf"
    path.write_text(
        "[mqtt]\nhost = broker.example\nusername = pi\npassword = 50%off\n"
        "[agent]\nscan_interval_minutes = 30\n"
    )

    config = load_config(path)

    assert config.mqtt_host == "broker.example"
    assert config.mqtt_port == 1883
    assert config.username == "pi"
    assert config.password == "50%off"
    assert config.tls is False
    assert config.scan_interval == 1800
    assert config.refresh_package_lists is False
    assert config.host


def test_shipped_config_example_loads() -> None:
    config = load_config(Path(__file__).parents[1] / "agent" / "apt-upgrade-agent.conf")

    assert config.mqtt_host == "mqtt.example"
    assert config.username == ""
    assert config.scan_interval == 3600


@pytest.mark.parametrize(
    ("output", "code", "running"),
    [
        ("active", 0, True),
        ("activating", 3, True),
        ("deactivating", 3, True),
        ("inactive", 3, False),
        ("failed", 3, False),
        ("", 1, True),
    ],
)
def test_upgrade_running_treats_systemctl_errors_as_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str, code: int, running: bool
) -> None:
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        f"#!/bin/sh\n[ -n '{output}' ] && echo '{output}'\n"
        f"[ -z '{output}' ] && echo 'Failed to retrieve unit state' >&2\nexit {code}\n"
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    assert upgrade_running() is running
