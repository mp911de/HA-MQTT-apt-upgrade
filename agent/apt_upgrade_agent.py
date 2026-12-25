"""Publish pending apt upgrades to Home Assistant over MQTT and apply them on request."""

import argparse
import configparser
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import time
from typing import Any, Callable

VERSION = "0.1.0"
URL = "https://github.com/mp911de/HA-MQTT-apt-upgrade"
CONFIG_PATH = Path("/etc/apt-upgrade-agent.conf")
PROGRESS_PATH = Path("/run/apt-upgrade-agent/progress.json")
DPKG_STATUS = Path("/var/lib/dpkg/status")
REBOOT_REQUIRED = Path("/run/reboot-required")
RUN_UNIT = "apt-upgrade-run"
HA_STATUS_TOPIC = "homeassistant/status"
ACTIONS = ("fetch", "upgrade", "full-upgrade", "autoremove")
ANNOUNCE = object()
POLL_SECONDS = 1.0
DOWNLOAD_SHARE = 0.25
SUMMARY_LIMIT = 255
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]+")
INST_LINE = re.compile(r"^Inst (\S+) (?:\[\S+\] )?\((\S+)")
REMV_LINE = re.compile(r"^Remv (\S+)")
STATUS_LINE = re.compile(r"(dlstatus|pmstatus):.*?:(\d+(?:\.\d+)?):")
STATUS_SHARES = {
    "dlstatus": (0.0, DOWNLOAD_SHARE),
    "pmstatus": (100 * DOWNLOAD_SHARE, 1 - DOWNLOAD_SHARE),
}
APT_ENV = {
    "DEBIAN_FRONTEND": "noninteractive",
    "APT_LISTCHANGES_FRONTEND": "none",
    "LC_ALL": "C",
}
UPGRADE_OPTIONS = [
    "-y",
    "-q",
    "-o",
    "DPkg::Lock::Timeout=600",
    "-o",
    "Dpkg::Options::=--force-confdef",
    "-o",
    "Dpkg::Options::=--force-confold",
]

_LOGGER = logging.getLogger("apt-upgrade-agent")

Publish = Callable[[str, str, bool], None]


@dataclass(frozen=True)
class Config:
    mqtt_host: str
    mqtt_port: int = 1883
    username: str = ""
    password: str = ""
    tls: bool = False
    tls_ca: str = ""
    host: str = ""
    scan_interval: float = 3600
    refresh_package_lists: bool = False


def load_config(path: Path) -> Config:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_dict({"mqtt": {}, "agent": {}})
    with path.open() as file:
        parser.read_file(file)
    mqtt, agent = parser["mqtt"], parser["agent"]
    return Config(
        mqtt_host=mqtt["host"],
        mqtt_port=mqtt.getint("port", 1883),
        username=mqtt.get("username", ""),
        password=mqtt.get("password", ""),
        tls=mqtt.getboolean("tls", False),
        tls_ca=mqtt.get("tls_ca", ""),
        host=agent.get("host", "") or socket.gethostname(),
        scan_interval=agent.getfloat("scan_interval_minutes", 60) * 60,
        refresh_package_lists=agent.getboolean("refresh_package_lists", False),
    )


def apt_env() -> dict[str, str]:
    return {**os.environ, **APT_ENV}


def simulate(apt_get: str, action: str) -> list[str]:
    result = subprocess.run(
        [apt_get, "-s", "-q", action],
        env=apt_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def pending_upgrades(apt_get: str) -> dict[str, str]:
    matches = map(INST_LINE.match, simulate(apt_get, "upgrade"))
    return {match[1]: match[2] for match in matches if match}


def autoremovable(apt_get: str) -> list[str]:
    matches = map(REMV_LINE.match, simulate(apt_get, "autoremove"))
    return [match[1] for match in matches if match]


def refresh_package_lists(apt_get: str) -> None:
    subprocess.run([apt_get, "update", "-q"], env=apt_env(), check=True)


def upgrade_command(
    apt_get: str, packages: list[str], status_fd: int, mode: str = "upgrade"
) -> list[str]:
    action = ["install", "--only-upgrade", *packages] if packages else [mode]
    return [apt_get, *UPGRADE_OPTIONS, "-o", f"APT::Status-Fd={status_fd}", *action]


def overall_percent(line: str) -> float | None:
    match = STATUS_LINE.match(line)
    if match is None:
        return None
    offset, share = STATUS_SHARES[match[1]]
    return round(offset + float(match[2]) * share, 1)


def write_progress(path: Path, percent: float, exit_code: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"percent": percent, "exit_code": exit_code}))
    temporary.replace(path)


def read_progress(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {"percent": 0.0, "exit_code": None}


def run_upgrade(
    apt_get: str, packages: list[str], progress_path: Path, mode: str = "upgrade"
) -> int:
    read_fd, write_fd = os.pipe()
    percent = 0.0
    write_progress(progress_path, percent, None)
    try:
        process = subprocess.Popen(
            upgrade_command(apt_get, packages, write_fd, mode),
            env=apt_env(),
            pass_fds=[write_fd],
        )
    finally:
        os.close(write_fd)
    with os.fdopen(read_fd) as status:
        for line in status:
            reported = overall_percent(line)
            if reported is not None and reported > percent:
                percent = reported
                write_progress(progress_path, percent, None)
    exit_code = process.wait()
    write_progress(progress_path, percent, exit_code)
    return exit_code


def launch_upgrade(packages: list[str], mode: str) -> None:
    subprocess.run(
        [
            "systemd-run",
            "--unit",
            RUN_UNIT,
            "--collect",
            "--quiet",
            sys.executable,
            str(Path(__file__).resolve()),
            "run",
            "--mode",
            mode,
            *packages,
        ],
        check=True,
    )


def upgrade_running() -> bool:
    result = subprocess.run(
        ["systemctl", "is-active", RUN_UNIT], capture_output=True, text=True
    )
    return result.stdout.strip() not in ("inactive", "failed")


def last_package_change() -> datetime:
    return datetime.fromtimestamp(DPKG_STATUS.stat().st_mtime, UTC).replace(microsecond=0)


def parse_command(payload: bytes) -> tuple[str, list[str]]:
    command = json.loads(payload)
    if not isinstance(command, dict) or command.get("action") not in ACTIONS:
        raise ValueError("unknown action")
    packages = command.get("packages", [])
    if command["action"] != "upgrade" and packages:
        raise ValueError(f"{command['action']} takes no packages")
    if not isinstance(packages, list) or not all(
        isinstance(name, str) and PACKAGE_NAME.fullmatch(name) for name in packages
    ):
        raise ValueError("invalid package name")
    return command["action"], packages


def summary(packages: dict[str, str]) -> str:
    names = list(packages)
    shown = len(names)
    while True:
        rest = len(names) - shown
        text = ", ".join(names[:shown]) + (f" and {rest} more" if rest else "")
        if len(text) <= SUMMARY_LIMIT or shown == 1:
            return text[:SUMMARY_LIMIT]
        shown -= 1


class Agent:
    def __init__(
        self,
        config: Config,
        publish: Publish,
        *,
        apt_get: str = "apt-get",
        launch: Callable[[list[str], str], None] = launch_upgrade,
        running: Callable[[], bool] = upgrade_running,
        progress_path: Path = PROGRESS_PATH,
        changed: Callable[[], datetime] = last_package_change,
        reboot_required: Path = REBOOT_REQUIRED,
    ) -> None:
        self.config = config
        self.commands: queue.Queue[Any] = queue.Queue()
        self._publish = publish
        self._apt_get = apt_get
        self._launch = launch
        self._running = running
        self._progress_path = progress_path
        self._changed = changed
        self._reboot_required = reboot_required
        self._base = f"apt-upgrade/{config.host}"
        self._packages: dict[str, str] = {}
        self._autoremove: list[str] = []
        self._label = "Upgrade"
        self._status = "upgrading" if running() else "idle"
        self._percent: float | None = None
        self._next_scan = 0.0

    @property
    def command_topic(self) -> str:
        return f"{self._base}/command"

    @property
    def availability_topic(self) -> str:
        return f"{self._base}/availability"

    def discovery(self) -> tuple[str, dict[str, Any]]:
        host = self.config.host

        def component(platform: str, key: str, name: str, **options: Any) -> dict[str, Any]:
            return {
                "p": platform,
                "unique_id": f"apt_upgrade_{host}_{key}",
                "name": name,
                **options,
            }

        def sensor(key: str, name: str, **options: Any) -> dict[str, Any]:
            return component("sensor", key, name, ent_cat="diagnostic", **options)

        def button(key: str, name: str, icon: str, command: dict[str, str]) -> dict[str, Any]:
            return component(
                "button",
                key,
                name,
                ent_cat="config",
                ic=icon,
                cmd_t=self.command_topic,
                pl_prs=json.dumps(command),
            )

        payload = {
            "dev": {"ids": [f"apt_upgrade_{host}"], "name": host},
            "o": {"name": "apt-upgrade-agent", "sw": VERSION, "url": URL},
            "avty_t": self.availability_topic,
            "stat_t": f"{self._base}/state",
            "cmps": {
                "update": component(
                    "update",
                    "update",
                    "Package upgrades",
                    ic="mdi:package-up",
                    val_tpl="{{ value_json['update'] | tojson }}",
                    cmd_t=self.command_topic,
                    payload_install=json.dumps({"action": "upgrade"}),
                ),
                "pending": sensor(
                    "pending",
                    "Pending upgrades",
                    ic="mdi:package-up",
                    stat_cla="measurement",
                    val_tpl="{{ value_json.count }}",
                    json_attr_t=f"{self._base}/state",
                    json_attr_tpl="{{ {'packages': value_json.packages} | tojson }}",
                ),
                "last_upgrade": sensor(
                    "last_upgrade",
                    "Last upgrade",
                    dev_cla="timestamp",
                    val_tpl="{{ value_json.last_upgrade }}",
                ),
                "status": sensor(
                    "status",
                    "Upgrade status",
                    dev_cla="enum",
                    ops=["idle", "fetching", "upgrading", "failed", "reboot_required"],
                    val_tpl="{{ value_json.status }}",
                ),
                "fetch": button(
                    "fetch", "Fetch package lists", "mdi:package-down", {"action": "fetch"}
                ),
                "apply": button(
                    "apply", "Apply upgrades", "mdi:package-up", {"action": "upgrade"}
                ),
                "full_upgrade": button(
                    "full_upgrade",
                    "Full upgrade",
                    "mdi:package-variant-closed",
                    {"action": "full-upgrade"},
                ),
            },
        }
        return f"homeassistant/device/apt_upgrade_{host}/config", payload

    def state(self) -> dict[str, Any]:
        count = len(self._packages)
        changed = self._changed()
        installed = changed.date().isoformat()
        status = self._status
        if status == "idle" and self._reboot_required.exists():
            status = "reboot_required"
        return {
            "count": count,
            "packages": self._packages,
            "autoremove": self._autoremove,
            "status": status,
            "last_upgrade": changed.isoformat(),
            "update": {
                "installed_version": installed,
                "latest_version": f"{count} pending" if count else installed,
                "title": "Package upgrades",
                "release_summary": summary(self._packages),
                "in_progress": self._status == "upgrading",
                "update_percentage": self._percent,
            },
        }

    def announce(self) -> None:
        topic, payload = self.discovery()
        self._publish(topic, json.dumps(payload), False)
        self._publish(self.availability_topic, "online", True)
        self.publish_state()

    def publish_state(self) -> None:
        self._publish(f"{self._base}/state", json.dumps(self.state()), True)

    def step(self, timeout: float = POLL_SECONDS) -> None:
        try:
            item = self.commands.get(timeout=timeout)
        except queue.Empty:
            item = None
        if item is ANNOUNCE:
            self.announce()
        elif self._status == "upgrading":
            if item is not None:
                _LOGGER.warning("Ignored command during upgrade: %r", item)
            self._poll_upgrade()
        elif item is not None:
            self._handle(item)
        elif time.monotonic() >= self._next_scan:
            self.scan(refresh=self.config.refresh_package_lists)

    def scan(self, *, refresh: bool = False, status: str | None = None) -> None:
        interval = self.config.scan_interval
        self._next_scan = time.monotonic() + interval if interval else float("inf")
        try:
            if refresh:
                self._set_status("fetching")
                refresh_package_lists(self._apt_get)
            self._packages = pending_upgrades(self._apt_get)
            self._autoremove = autoremovable(self._apt_get)
        except (OSError, subprocess.CalledProcessError) as ex:
            _LOGGER.error("Scan failed: %s", ex)
            status = "failed"
        if status or self._status == "fetching":
            self._status = status or "idle"
        self.publish_state()

    def _handle(self, payload: bytes) -> None:
        try:
            action, packages = parse_command(payload)
        except ValueError as ex:
            _LOGGER.warning("Rejected command %r: %s", payload, ex)
            return
        if action == "fetch":
            self.scan(refresh=True, status="idle")
            return
        if action == "autoremove":
            self._label = "Autoremove"
            _LOGGER.info("Autoremove started: %s", " ".join(self._autoremove))
        else:
            self._label = "Upgrade"
            target = "full upgrade" if action == "full-upgrade" else " ".join(packages) or "all packages"
            _LOGGER.info("Upgrade started: %s", target)
        self._progress_path.unlink(missing_ok=True)
        self._percent = 0.0
        self._set_status("upgrading")
        try:
            self._launch(packages, action)
        except (OSError, subprocess.CalledProcessError) as ex:
            _LOGGER.error("%s did not start: %s", self._label, ex)
            self._finish("failed")

    def _poll_upgrade(self) -> None:
        progress = read_progress(self._progress_path)
        if progress["exit_code"] is None and not self._running():
            progress = read_progress(self._progress_path)
            if progress["exit_code"] is None:
                progress["exit_code"] = -1
        if progress["exit_code"] == 0:
            _LOGGER.info("%s finished", self._label)
            self._finish("idle")
        elif progress["exit_code"] is not None:
            _LOGGER.error("%s failed with exit code %s", self._label, progress["exit_code"])
            self._finish("failed")
        elif progress["percent"] != self._percent:
            self._percent = progress["percent"]
            self.publish_state()

    def _finish(self, status: str) -> None:
        self._percent = None
        self.scan(status=status)

    def _set_status(self, status: str) -> None:
        self._status = status
        self.publish_state()


def serve(config: Config) -> None:
    import paho.mqtt.client as mqtt

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2, client_id=f"apt-upgrade-{config.host}"
    )
    agent = Agent(
        config,
        lambda topic, payload, retain: client.publish(topic, payload, qos=1, retain=retain),
    )

    def on_connect(client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            _LOGGER.error("MQTT connection refused: %s", reason_code)
            return
        _LOGGER.info("Connected to %s:%s", config.mqtt_host, config.mqtt_port)
        client.subscribe([(agent.command_topic, 1), (HA_STATUS_TOPIC, 0)])
        agent.commands.put(ANNOUNCE)

    def on_connect_fail(client, userdata) -> None:
        _LOGGER.error("Cannot reach MQTT broker %s:%s", config.mqtt_host, config.mqtt_port)

    def on_disconnect(client, userdata, flags, reason_code, properties) -> None:
        _LOGGER.warning("Disconnected from MQTT broker: %s", reason_code)

    def on_message(client, userdata, message) -> None:
        if message.topic != HA_STATUS_TOPIC:
            agent.commands.put(message.payload)
        elif message.payload == b"online":
            agent.commands.put(ANNOUNCE)

    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    if config.username:
        client.username_pw_set(config.username, config.password or None)
    if config.tls or config.tls_ca:
        client.tls_set(ca_certs=config.tls_ca or None)
    client.will_set(agent.availability_topic, "offline", qos=1, retain=True)
    agent.step(timeout=0)
    client.connect_async(config.mqtt_host, config.mqtt_port)
    client.loop_start()
    while True:
        agent.step()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    commands = parser.add_subparsers(dest="command")
    run = commands.add_parser("run")
    run.add_argument("--mode", choices=ACTIONS[1:], default="upgrade")
    run.add_argument("packages", nargs="*")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if arguments.command == "run":
        return run_upgrade("apt-get", arguments.packages, PROGRESS_PATH, arguments.mode)
    serve(load_config(arguments.config))
    return 0


if __name__ == "__main__":
    sys.exit(main())
