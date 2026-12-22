<h1 align="center">Nomad</h1>

<p align="center">
  <b>Your films, shows, music and books on a box the size of your palm.</b><br>
  Watch on your TV, phone or laptop, with or without the internet.
</p>

<p align="center">
  <a href="#install"><b>Install Nomad</b></a> &nbsp;·&nbsp;
  <a href="https://github.com/beastboost/nomad-pi/releases/latest"><b>Get the TV app</b></a> &nbsp;·&nbsp;
  <a href="#guides"><b>Guides</b></a>
</p>

<p align="center">
  <img src="docs/images/library.jpg" width="820" alt="The Nomad film library in a browser">
</p>

Nomad turns a Raspberry Pi, a Radxa board or an old PC into your own media server. Put your files on it, open it in any browser, and carry on watching where you left off. Take it travelling and it makes its own Wi-Fi hotspot, so it still works where there is no signal.

<p align="center">
  <img src="docs/images/phone-home.jpg" width="250" alt="Home screen on a phone, with Continue Watching">
  &nbsp;
  <img src="docs/images/phone-library.jpg" width="250" alt="Film library on a phone">
  &nbsp;
  <img src="docs/images/phone-film.jpg" width="250" alt="A film's page on a phone">
</p>

<p align="center"><sub>Real screens. The films and posters are made up for the demo.</sub></p>

## What it does

- **Plays your library anywhere.** Films, shows, music, books, comics and photos, in a web app that fits your phone.
- **Remembers your place.** Stop on the TV and pick it up on your phone.
- **Works offline.** Posters and details are kept on the box, and it can be its own hotspot.
- **Plays on another screen.** Start a film on the TV from another device, then pause, skip, or move it to a different room.
- **Brings in Plex.** Connect your Plex server and its library shows up next to your own. *(preview)*
- **Gives everyone a profile.** Each person has their own history.
- **Looks after itself.** Updates from the web page, storage tools and a health check in plain English.

## Install

You need a Raspberry Pi (Zero 2 W, 3, 4 or 5), a Radxa board, or any computer with Debian or Ubuntu.

**1. On the box, run:**

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/beastboost/nomad-pi.git ~/nomad-pi
cd ~/nomad-pi && sudo bash setup.sh
```

**2. Open `http://nomadpi.local:8000`** on any device on the same Wi-Fi.

**3. Sign in** with `admin` and `nomad`, then choose your own password.

Now add some films: upload them in the browser, copy them over the network, or plug in a USB drive.

> [!IMPORTANT]
> Nomad is made for your home network. Read [Security](docs/security.md) before you use it anywhere else, and don't open it to the internet with a port forward.

Prefer Docker? See [Nomad in Docker](docs/docker.md).

## Nomad TV

The app for Fire TV and Android TV. It finds Nomad on your network by itself, and updates itself from then on.

**[Download Nomad-TV.apk](https://github.com/beastboost/nomad-pi/releases/latest/download/Nomad-TV.apk)** (Android 7.1 or newer)

On a Fire TV, use the free **Downloader** app and enter that link. You'll be asked to allow installs from Downloader the first time.

## Guides

| | |
| --- | --- |
| [Installing](docs/install.md) | Supported boards, hotspot and Wi-Fi, network folders, updating |
| [Security](docs/security.md) | Passwords to change, and what not to expose |
| [Plex](docs/plex.md) | Connecting your Plex server |
| [VLC and other players](docs/upnp.md) | Sharing the library over UPnP / DLNA |
| [Docker](docs/docker.md) | Running the server in a container |
| [Playback hardware](docs/playback-hardware.md) | How the video hardware is found and tested |
| [Dashboard API](docs/dashboard-api.md) | Showing "now playing" on your own display |
| [Development](docs/development.md) | Tests, and what each folder is |

What's new is in the [changelog](CHANGELOG.md).

## Help and ideas

Something broken, or missing? [Open an issue](https://github.com/beastboost/nomad-pi/issues) and say which board you're using. Pull requests are welcome too.

## Credits

Nomad started as a fork of [Jcorp Nomad](https://github.com/Jstudner/jcorp-nomad) by Jstudner.
