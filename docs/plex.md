# Plex libraries and remote playback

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
