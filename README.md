# Nomad Pi ✨

A portable, offline-first media server for **Debian-family Linux SBCs and small servers**, with first-class support for Raspberry Pi and Radxa/Allwinner hardware. Turn a low-power device into a self-contained movies, shows, music, books and file hub with a mobile-friendly PWA.

> **Note:** This project is a fork of [Jcorp Nomad](https://github.com/Jstudner/jcorp-nomad) by Jstudner, with substantial playback, mobile UX, PWA, storage and appliance-management work.

## 🚀 Key Features

- **Responsive PWA UI**: Mobile-first interface designed to work locally and offline.
- **Platform-aware runtime**: Detects board family, architecture, RAM class, FFmpeg capabilities and available hardware video paths.
- **Offline-First**: Can operate as a standalone Wi-Fi hotspot when no home network is available.
- **Auto-Organization**: Intelligent media ingestion for Movies and TV Shows.
- **Advanced Metadata**: Local poster and metadata caching for offline use.
- **One-Click Updates**: Integrated update flow pulls `main`, refreshes dependencies and restarts the service.
- **Universal Storage**: Mount/manage external drives, scan external libraries and configure storage failover.
- **Playback engine**: Direct Play, remux HLS, audio/video transcode, adaptive HLS, track selection and browser compatibility planning.
- **Plex media provider (preview)**: Browse remote movies and TV alongside local media, resume playback, request compatible H.264/AAC streaming from Plex and avoid storing remote films on Nomad.
- **Unified UPnP AV (opt-in preview)**: Expose local and Plex media through one LAN gateway for VLC and compatible devices.
- **Multi-Media Support**:
  - 🎬 **Movies & Shows**: Resume playback, subtitle/audio selection, episode tracking and media management.
  - 🎵 **Music**: Indexed library and web player.
  - 📚 **Books**: PDF, EPUB and comic readers.
  - 🖼️ **Gallery**: Image/video browsing.
- **🩺 Diagnostics**: Playback diagnostics report actual board identity, RAM, encoder candidates and runtime-validated hardware encoder paths.

## 🛠️ Hardware Support

Nomad's **runtime** is Linux-platform aware. The appliance installer currently targets Debian-family distributions using `apt` and `systemd`.

- **Radxa / Allwinner**: Cubie A7Z/A7-class A733 (`sun60iw2`) and other Debian-based Radxa systems.
- **Radxa / Rockchip**: Rock 4/5-class systems and other Rockchip boards where the OS exposes the relevant media stack.
- **Raspberry Pi**: Zero 2W, 3, 4 and 5. Raspberry-Pi firmware tuning is gated to actual Raspberry Pi hardware and overclocking is opt-in.
- **Other ARM SBCs**: Debian/Ubuntu/Armbian-style systemd hosts are supported by the generic ARM path.
- **x86-64**: Debian-family systemd hosts use the generic x86/server path.

The installer detects the device before tuning it. A typical Cubie A7Z reports something similar to:

```text
Detected platform:
  Board:        Allwinner A733 (sun60iw2)
  Family:       allwinner-a733
  Architecture: aarch64
  RAM:          ~959 MB (low)
```

Memory-constrained systems receive conservative Git/pip/swap policy based on **detected RAM**, not a hard-coded Raspberry Pi model.

## 📥 Installation

### 1. Install Git (fresh OS only)

```bash
sudo apt update
sudo apt install -y git
```

### 2. Clone & Setup

```bash
cd ~
git clone https://github.com/beastboost/nomad-pi.git
cd nomad-pi
chmod +x setup.sh
sudo ./setup.sh
```

The installer will:

- identify the board/SoC family, distro, architecture, CPU count, RAM and swap;
- select a RAM-appropriate installation profile;
- install Debian-family dependencies (`ffmpeg`, `minidlna`, `samba`, NetworkManager, etc.);
- create/repair the Python virtual environment as the real service user;
- configure the `nomad-pi` systemd service;
- preserve existing `/etc/nomadpi.env` settings on reruns;
- configure Samba and MiniDLNA;
- create a `NomadPi` fallback hotspot only when a Wi-Fi interface exists;
- install Tailscale when available;
- stamp the PWA/app modules with the deployed Git commit so clients fetch the matching frontend code.

### Memory / swap policy

Setup no longer blindly forces Pi-Zero tuning onto every host. Current defaults are:

- under 768 MB RAM: **tiny**, target 1 GB swap;
- 768–1535 MB RAM: **low**, target 1 GB swap;
- 1.5–4 GB RAM: **standard**, target 512 MB swap;
- 4 GB+ RAM: **high**, no extra Nomad swap requirement.

Existing swap counts toward the target. If a low-memory host needs extra swap and `dphys-swapfile` is unavailable, Nomad creates a persistent `/var/swap.nomad` file rather than a temporary swap file that disappears on reboot.

## 🔄 Updating

Use **Update from GitHub** in the web UI, or run:

```bash
cd ~/nomad-pi
./update.sh
```

The updater uses the same platform detector and memory policy as setup, refreshes the checkout to `origin/main`, updates dependencies/migrations, refreshes browser assets and restarts Nomad.

## 🧠 Smart Media Management

- **Duplicate Detection**: Identify identical/alternate media versions.
- **Unified Playback**: Consistent metadata, track and playback planning across entry points.
- **Library Organization**: Tools for grouping movies and shows into standard layouts.
- **Rename/Delete**: Manage movies, whole shows and individual episodes from the UI.

## 📡 Wi-Fi & Network Access

When a Wi-Fi adapter exists, Nomad can create a fallback hotspot:

- **Hotspot Name**: `NomadPi`
- **Password**: `nomadpassword`
- **Access URL**: `http://10.42.0.1:8000` when connected to the hotspot
- **mDNS**: `http://nomadpi.local:8000` on the LAN

Setup leaves an already-active Wi-Fi connection alone. If `HOME_SSID` and `HOME_PASS` are present in `/etc/nomadpi.env`, they can be used when no Wi-Fi connection is active. Hosts without a Wi-Fi interface simply skip hotspot setup.

## 📂 File Transfer

- **Web Upload**: Upload files from the browser.
- **Samba (SMB)**: `\\nomadpi.local\data`
  - **Username**: the Linux account that owns/runs the Nomad installation
  - **Default Samba password**: `nomad` unless `SAMBA_PASSWORD` is configured
- **USB / external media**: Mount and index external drives from Storage Management.
- **Storage failover**: Configure a secondary mounted volume and a free-space safety threshold for new persistent media writes.

## 🔐 Security & First Login

`setup.sh` preserves an existing `ADMIN_PASSWORD` from `/etc/nomadpi.env`. If no password exists and none is supplied through the environment, the compatibility default is currently:

```text
admin / nomad
```

Change the password after first login. Setup reruns no longer truncate unrelated values such as Wi-Fi/Tailscale settings from `/etc/nomadpi.env`.

The appliance web UI performs privileged host operations such as updates, mounts, networking and service control. The current appliance install therefore configures passwordless sudo for the Nomad service account. Use the server/container runtime instead if you do not want host-management privileges exposed to the application.

## ⚠️ Security before using Nomad outside a trusted LAN

Nomad is a self-hosted appliance with privileged system controls. Its factory
hotspot password (`nomadpassword`), provisional admin login (`admin / nomad`)
and legacy Samba password (`nomad`) are **publicly known**, not private
credentials. Change the admin password at first login and set unique
`NOMAD_HOTSPOT_PASSWORD` and `SAMBA_PASSWORD` values before taking the
device into an untrusted environment. Re-run `sudo ./setup.sh` to apply
network or Samba settings; preserve any existing values in `/etc/nomadpi.env`.

Keep the web service behind a trusted LAN or correctly configured Tailscale
connection, not an unprotected internet port forward. Media URL tickets grant
access to media paths for a limited time; treat them as private links.
The Samba media share now vetoes application DBs, secrets and backups; it
does not replace unique Samba credentials.

## 🎞️ Playback Hardware Detection

Nomad does not treat `ffmpeg -encoders` as proof that an SBC VPU works. Playback diagnostics now distinguish:

1. an encoder wrapper advertised by FFmpeg;
2. the selected hardware candidate;
3. a **runtime-validated** encoder that successfully processes a real test frame;
4. software fallback (`libx264`/`libx265`) when the hardware path is unavailable.

For Allwinner A733 systems, `sun60iw2` is recognised as the A733 platform identifier. Nomad can report V4L2 M2M and OpenMAX separately instead of misidentifying the board as generic Linux.

## Plex libraries and remote playback

Open **Server → Plex connection settings** in Nomad. Enter the Plex Media
Server origin (for example `http://192.168.1.50:32400`) and a Plex token
for your account, then select **Test and save**. The token is stored in
the Nomad service user's `~/.config/nomad-pi/plex.json` with private file
permissions; it is not sent to the browser or included in the repository.

- Open the Plex shelves under Movies or TV shows, or select Plex on Home.
- Auto playback conservatively attempts compatible H.264/AAC MP4 originals
  and falls back to Plex-side HLS conversion. Force compatible is available.
- Quality requests: 720p at 2/4 Mbps or 1080p at 8/12 Mbps.
  Plex may negotiate a lower resolution.
- HLS.js is the default compatible player, including on supported modern iOS.
  Nomad relays segments; Plex performs the transcoding. No complete movie
  copy is required on Nomad.
- Continue Watching reads Plex's saved positions. Progress is reported
  back to the connected Plex account, not to individual Plex managed users.
- For travel, configure a reachable, trusted HTTPS Plex origin or Tailscale
  address. Both devices need network connectivity. Automatic Plex account
  discovery and remote connection selection are not implemented.

The integration is admin-only and unavailable to restricted Nomad profiles.
Plex-side transcoding depends on server capabilities, resources and account
permissions. Local playback and offline media remain independent of Plex.
HLS.js should be vendored using `scripts/vendor-assets.sh`; a CDN fallback
requires internet access.

## Unified UPnP AV / DLNA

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

## Experimental native A733 playback

On a Cubie A7Z running the vendor media stack, the optional CedarC backend
can produce finite fMP4 HLS on demand, with continuous timestamps and
native timeline seeking. Tested on a 1 GB A7Z with 1080p H.264 and HEVC
samples, using software decode and native H.264 encoding. OpenMAX decoding
is experimental, not the default.

The native executable is not bundled or installed automatically. The service
user needs a separately built and verified `~/nomad-cedar/nomad-cedar-high`
and matching `.live-verified` marker. Finite VOD additionally requires
`~/nomad-cedar/.vod-preview-enabled`. It is limited to supported 8-bit
sources up to 1080p, AAC-LC audio and default track selections. Temporary
audio and video segments need free storage. The built-in direct-play and
remux paths remain preferred for compatible media. This is not a claim of
general 4K/Main10 hardware support.

## Validation and development

```bash
python -m pip install -r requirements.txt pytest
ALLOW_INSECURE_DEFAULT=true python -m pytest tests/ -q
ALLOW_INSECURE_DEFAULT=true python scripts/playback-selftest.py --smoke-hls --smoke-abr
node --check app/static/js/plex-preview.js
node --check app/static/js/plex-library.js
bash -n scripts/enable-unified-upnp.sh
```

The GitHub workflow is retained for CI when runners are available.
Hardware validation requires the target board; synthetic tests do not
prove real-world video playback or DLNA interoperability. Tested separately:
A733 finite browser playback, Plex 4K HEVC to H.264/AAC via HLS.js, and
combined local/Plex UPnP browsing. Automatic gateway migration, quality
selection and progress synchronisation need further device validation.

## 🤝 Contributing

Contributions are welcome. Please test changes on real target hardware where possible, particularly playback, storage and network-management changes.

---
*Portable by design; hardware-specific only where the hardware actually requires it.*
