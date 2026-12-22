# Installing Nomad

The short version is on the [front page](../README.md#install). This page has the details.

## Supported hardware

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

## What the installer does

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

## Memory and swap

Setup no longer blindly forces Pi-Zero tuning onto every host. Current defaults are:

- under 768 MB RAM: **tiny**, target 1 GB swap;
- 768–1535 MB RAM: **low**, target 1 GB swap;
- 1.5–4 GB RAM: **standard**, target 512 MB swap;
- 4 GB+ RAM: **high**, no extra Nomad swap requirement.

Existing swap counts toward the target. If a low-memory host needs extra swap and `dphys-swapfile` is unavailable, Nomad creates a persistent `/var/swap.nomad` file rather than a temporary swap file that disappears on reboot.

## Updating

Use **Update from GitHub** in the web page, or run:

```bash
cd ~/nomad-pi
./update.sh
```

The updater uses the same platform detection and memory policy as setup, moves the checkout to `origin/main`, updates dependencies and the database, refreshes browser assets and restarts Nomad.

## Wi-Fi and network access

When a Wi-Fi adapter exists, Nomad can create a fallback hotspot:

- **Hotspot Name**: `NomadPi`
- **Password**: `nomadpassword`
- **Access URL**: `http://10.42.0.1:8000` when connected to the hotspot
- **mDNS**: `http://nomadpi.local:8000` on the LAN

Setup leaves an already-active Wi-Fi connection alone. If `HOME_SSID` and `HOME_PASS` are present in `/etc/nomadpi.env`, they can be used when no Wi-Fi connection is active. Hosts without a Wi-Fi interface simply skip hotspot setup.

To switch between hotspot and home Wi-Fi by hand, run `bash scripts/network_config.sh`.

## Getting files onto it

- **Web Upload**: Upload files from the browser.
- **Samba (SMB)**: `\\nomadpi.local\data`
  - **Username**: the Linux account that owns/runs the Nomad installation
  - **Default Samba password**: `nomad` unless `SAMBA_PASSWORD` is configured
- **USB / external media**: Mount and index external drives from Storage Management.
- **Storage failover**: Configure a secondary mounted volume and a free-space safety threshold for new persistent media writes.
