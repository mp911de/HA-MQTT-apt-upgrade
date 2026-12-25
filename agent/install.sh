#!/bin/sh
set -eu

cd "$(dirname "$0")"
apt-get install -y python3-paho-mqtt
install -D -m 0644 apt_upgrade_agent.py /usr/local/lib/apt-upgrade-agent/apt_upgrade_agent.py
install -m 0644 apt-upgrade-agent.service /etc/systemd/system/apt-upgrade-agent.service
if [ ! -e /etc/apt-upgrade-agent.conf ]; then
    install -m 0600 apt-upgrade-agent.conf /etc/apt-upgrade-agent.conf
    echo "Edit /etc/apt-upgrade-agent.conf, then run: systemctl enable --now apt-upgrade-agent"
    exit 0
fi
systemctl daemon-reload
systemctl enable apt-upgrade-agent
systemctl restart apt-upgrade-agent
