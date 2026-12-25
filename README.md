<img src="logo.svg" alt="" width="96" align="right">

# APT Upgrade

Shows pending apt package upgrades of Debian hosts in Home Assistant and installs them with one click.

## What it does

A small agent runs on each host, for example a Raspberry Pi. It connects to your MQTT broker and announces itself through MQTT discovery. Home Assistant then shows one device per host with:

| Entity | Category | Purpose |
|---|---|---|
| Package upgrades | update | Appears under **Settings > Updates**. Install applies all upgrades and shows the progress. |
| Pending upgrades | diagnostic | Number of upgradable packages. The `packages` attribute lists names and new versions. |
| Last upgrade | diagnostic | When the package database last changed. |
| Upgrade status | diagnostic | `idle`, `fetching`, `upgrading`, `failed` or `reboot_required`. |
| Fetch package lists | config | Runs `apt-get update` and scans again. |
| Apply upgrades | config | Runs `apt-get upgrade`. |
| Full upgrade | config | Runs `apt-get full-upgrade`. |

The optional Home Assistant integration adds:

- The action `apt_upgrade.upgrade`, which upgrades selected packages on selected hosts.
- A repair for each host with packages that are no longer needed. Fixing it runs `apt-get autoremove`.

Apply upgrades and Install run `apt-get upgrade`, so they never remove packages and never install new ones. Upgrades that need either are held back and do not count as pending, for example a new kernel. Full upgrade also installs and removes packages to apply those. Changed configuration files are kept. It never reboots. When a package asks for a reboot, the status shows `reboot_required`.

## Requirements

- A Debian based host with systemd and Python 3.13 or later.
- An MQTT broker that Home Assistant uses, with MQTT discovery enabled.
- Home Assistant 2026.12.0 or later.

## Installation

### Agent

On each host:

1. Copy the `agent` directory to the host.
2. Run `sudo agent/install.sh`. It installs `python3-paho-mqtt` and the systemd service.
3. Edit `/etc/apt-upgrade-agent.conf` and set the broker.
4. Run `sudo systemctl enable --now apt-upgrade-agent`.

The host appears in Home Assistant under the MQTT integration. Run `install.sh` again to update the agent. It keeps your configuration.

### Configuration

```ini
[mqtt]
host = mqtt.example
port = 1883
username = apt-upgrade
password = secret
tls = false
tls_ca =

[agent]
host =
scan_interval_minutes = 60
refresh_package_lists = false
```

- `host` in `[agent]` names the device and the MQTT topics. It defaults to the host name.
- `scan_interval_minutes` sets how often the agent looks for upgrades. `0` scans only at start and after each command.
- `refresh_package_lists` runs `apt-get update` before each scan. Leave it off when `unattended-upgrades` or `apt-daily.timer` already refreshes the lists.
- `tls_ca` points to a CA file and turns on TLS.

### Action

1. In HACS, add `https://github.com/mp911de/HA-MQTT-apt-upgrade` as a custom repository of type Integration.
2. Install APT Upgrade.
3. Restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration** and select **APT Upgrade**.

There are no fields to fill in. The update entity, sensors and buttons work without this integration. The integration needs MQTT to be set up.

## Usage

### Upgrade selected packages

```yaml
action: apt_upgrade.upgrade
data:
  device_id: "{{ device_id('update.touchpi_package_upgrades') }}"
  packages:
    - chromium
    - chromium-common
```

### Upgrade every night

```yaml
alias: Nightly package upgrades
triggers:
  - trigger: time
    at: "03:30:00"
actions:
  - action: update.install
    target:
      entity_id: update.touchpi_package_upgrades
```

## MQTT topics

| Topic | Direction | Payload |
|---|---|---|
| `homeassistant/device/apt_upgrade_<host>/config` | agent to Home Assistant | Discovery |
| `apt-upgrade/<host>/availability` | agent to Home Assistant, retained | `online` or `offline` |
| `apt-upgrade/<host>/state` | agent to Home Assistant, retained | JSON state |
| `apt-upgrade/<host>/command` | Home Assistant to agent | `{"action": "fetch"}`, `{"action": "upgrade"}`, `{"action": "upgrade", "packages": ["name"]}`, `{"action": "full-upgrade"}`, `{"action": "autoremove"}` |

## Security

The agent runs as root, and anyone who can publish to `apt-upgrade/<host>/command` can start an upgrade. Commands are fixed. Package names must match the Debian name pattern and are passed to `apt-get` as arguments, never through a shell. Give the agent its own broker user and restrict which clients may publish to its command topic.

## Limitations

- Upgrades run one at a time per host. Commands that arrive during an upgrade are ignored.
- The update summary in Home Assistant is limited to 255 characters. It lists as many package names as fit.
- An upgrade waits up to 10 minutes for the dpkg lock, for example while `unattended-upgrades` runs.

## License

This project is licensed under the [Apache License 2.0](LICENSE).
