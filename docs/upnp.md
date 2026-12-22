# Unified UPnP AV / DLNA

The default appliance installation uses MiniDLNA for local files. To expose
Plex and local media in a single **Nomad Pi** server, enable the optional
unified gateway from the checkout as the Nomad service user:

```bash
bash scripts/enable-unified-upnp.sh <nomad-lan-ipv4> <trusted-lan-cidr>
```

Replace the placeholders with actual values, e.g.
`192.168.1.50 192.168.1.0/24`. Stop any manually launched gateway first.
The migration backs up MiniDLNA configuration, restricts its network access
to loopback, preserves its database, and checks both local browsing and the
unified gateway before keeping the change. Nomad manages the gateway's
lifecycle and retries failed startup. The configuration lives in
`~/.config/nomad-pi/upnp.json`; use a stable LAN address or DHCP reservation.

In VLC, open **Local Network → Universal Plug'n'Play → Nomad Pi**.
The gateway uses TCP 8769 and SSDP UDP 1900. Local media is served through
MiniDLNA and Plex originals are relayed without transcoding. Device codec
support still matters. Discovery generally requires a shared multicast LAN.
This is not a full DLNA certification or UPnP renderer implementation.

**Trust boundary:** UPnP does not enforce Nomad login or profile restrictions.
Every device in the chosen subnet can browse the exposed libraries. Enable
only on a trusted LAN, never forward these ports to the internet, and do
not enable for a Plex account or local library containing private material
that other LAN users must not see.

To restore the original standalone MiniDLNA service, use the backup
directory printed by the migration:

```bash
rm -f ~/.config/nomad-pi/upnp.json
sudo cp /path/to/upnp-backup/minidlna.conf /etc/minidlna.conf
sudo rm -f /etc/systemd/system/minidlna.service.d/90-nomad-unified.conf
sudo systemctl daemon-reload
sudo systemctl restart minidlna nomad-pi
```
