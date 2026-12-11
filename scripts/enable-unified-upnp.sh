#!/usr/bin/env bash
# Run as Nomad's service user; preserve the existing MiniDLNA database.
set -Eeuo pipefail
cd "$(git rev-parse --show-toplevel)"
bind="${1:?LAN IPv4 required}"
network="${2:?LAN subnet required}"
python=venv/bin/python
"$python" - "$bind" "$network" <<'PY'
import ipaddress,sys
ip=ipaddress.IPv4Address(sys.argv[1])
net=ipaddress.IPv4Network(sys.argv[2],strict=True)
assert ip.is_private and not ip.is_loopback and ip in net and net.prefixlen>=16
PY
sudo -v
cfg="$HOME/.config/nomad-pi/upnp.json"
backup="$HOME/nomad-cedar/upnp-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup" "$(dirname "$cfg")"
sudo cp -p /etc/minidlna.conf "$backup/minidlna.conf"
drop=/etc/systemd/system/minidlna.service.d/90-nomad-unified.conf
test ! -e "$drop" || { echo "Unified MiniDLNA override already exists; remove it using the saved rollback first"; exit 1; }
if test -f "$cfg"; then cp -p "$cfg" "$backup/upnp.json"; fi
rollback() {
    echo "Unified UPnP migration failed; restoring original configuration"
    sudo cp -p "$backup/minidlna.conf" /etc/minidlna.conf
    sudo rm -f "$drop"
    if test -f "$backup/upnp.json"; then cp -p "$backup/upnp.json" "$cfg"; else rm -f "$cfg"; fi
    sudo systemctl daemon-reload
    sudo systemctl restart minidlna nomad-pi || true
}
trap rollback ERR
# Restrict MiniDLNA's SSDP to loopback; its HTTP server is accessed via
# Nomad's gateway. systemd address filtering is additional isolation.
sudo sed -i -E '/^[[:space:]]*network_interface[[:space:]]*=/d' /etc/minidlna.conf
printf '\nnetwork_interface=lo\n' | sudo tee -a /etc/minidlna.conf >/dev/null
sudo mkdir -p "$(dirname "$drop")"
printf '[Service]\nIPAddressDeny=any\nIPAddressAllow=localhost\n' | sudo tee "$drop" >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart minidlna
# Validate the actual local content directory, not just the listening socket.
"$python" - <<'PY'
import time
from app.services.plex_dlna import local_browse
for _ in range(15):
    try:
        d=local_browse("0","BrowseDirectChildren",0,1,"http://127.0.0.1:8200")
        print("MiniDLNA backend OK:",d["NumberReturned"])
        break
    except Exception as e:
        time.sleep(1)
else:
    raise SystemExit("MiniDLNA loopback browse failed")
PY
umask 077
"$python" - "$cfg" "$bind" "$network" <<'PY'
import json,sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps({"bind":sys.argv[2],"network":sys.argv[3],"port":8769}))
PY
sudo systemctl restart nomad-pi
"$python" - "$bind" <<'PY'
import sys,time,urllib.request
from xml.etree import ElementTree as ET
from app.services.plex_dlna import local_browse
base="http://"+sys.argv[1]+":8769"
for _ in range(35):
    try:
        with urllib.request.urlopen(base+"/device.xml",timeout=2) as r:
            assert b"Nomad Pi" in r.read()
        # Verify gateway Browse with both roots.
        body=b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1"><ObjectID>0</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag><Filter>*</Filter><StartingIndex>0</StartingIndex><RequestedCount>10</RequestedCount><SortCriteria></SortCriteria></u:Browse></s:Body></s:Envelope>'
        req=urllib.request.Request(base+"/ContentDirectory/control",data=body,headers={"Content-Type":"text/xml"})
        with urllib.request.urlopen(req,timeout=3) as r:
            text=r.read()
            assert b"Local media" in text and b"Plex" in text
        print("Unified Nomad UPnP root OK")
        break
    except Exception:
        time.sleep(1)
else:
    raise SystemExit("Unified gateway failed")
PY
trap - ERR
echo "Unified Nomad UPnP enabled. Backup: $backup"
echo "MiniDLNA remains active as a local-only backend. No media database deleted."
