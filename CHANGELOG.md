# Changelog

## [Unreleased]

### Added
- Play a film or episode on another of the household's devices, and see who is watching what (`/api/playback/remote`): Nomad's own files first, then the connected Plex server. Nomad TV 0.6.0 and later registers itself while it is open.
- Who is watching names the series, episode and IMDb ID of what was started on the device itself, and gives the position as it is now.
- The remote can also seek, skip, change audio and subtitles, go to the next or previous episode, and move what is playing to another device (`/move`). `/continue` lists what is half watched.
- `gpu_percent` in the dashboard statistics, on boards whose graphics driver reports it.
- Trailers for a wall panel (`/api/playback/remote/trailer`), found at Plex and sent as pictures a small chip can decode. Needs ffmpeg and the Plex connection.
- Whole films and episodes on a wall panel (`/api/playback/remote/watch`), from any position, with sound tracks, subtitles and progress. Plex makes its films small first; without Plex Pass that is the PC's processor, so a 1080p copy is taken before a 4K one.
- `/api/playback/remote/devices` says when each device was last seen (`last_seen`), so that Media Mount can leave out the ones no longer used.
- The read-only catalogues that Nomad TV uses (`/api/tv`), until now added by hand on the server.
- Plex movie/TV shelves, server configuration, original Range proxy and HLS.js compatible playback using Plex-side transcoding.
- Quality requests, automatic direct-play fallback, account-level watch progress and Continue Watching.
- Opt-in unified UPnP gateway, combining the existing MiniDLNA index with remote Plex media.
- Experimental verified A733 CedarC hardware encoding and finite fMP4 VOD with native seeking.

### Improved
- Expire abandoned Cedar and Plex playback sessions; preserve direct play for compatible files.
- Native copy/remux preparation, offline playback recovery and hardware diagnostics.
- Preserve MiniDLNA isolation on appliance upgrades; document migration, rollback and trust boundaries.

### Fixed
- An update no longer blocks the next one: the scripts that Nomad makes executable are not counted as local changes. An installation that already says "Update blocked: local tracked changes need review" needs `git config core.fileMode false` once, in its folder.
- Updates can replace the bundled icons, fonts and players again after a setup that ran as root, and a failed download no longer removes the working Hls.js.
- An update started over SSH no longer says that OpenSSH is missing.
- The Update button finishes again. Since the web page's admin rights were narrowed it stopped at 54%, with the new code in place but without the database migration and the restart. If it may not finish, it now stops before changing anything and says what to do.

### Changed
- New front page with screenshots; the longer guides are now in `docs/`.
- Removed scripts nothing used any more. `network_config.sh` is now in `scripts/`.

### Validation
- User-tested A733 H.264/HEVC playback, Plex HLS.js streaming and combined UPnP browsing. Full CI and remaining integration tests are not yet verified.

## [1.3.7] - 2026-07-14

### Added
- **Convert to MP4 (📱 button)**: Rewraps MKV/TS/AVI files to iOS-friendly MP4 on the Pi without re-encoding video (`ffmpeg -c copy`). Incompatible audio (AC3/DTS/TrueHD) is converted to AAC. Playback continues during conversion and swaps over at the same position. Results cached for 7 days.
- **Health Check panel (Admin)**: One-click diagnostics with plain-English results — port-53/Pi-hole conflict, disk space, memory, CPU temperature, hotspot state, internet reachability, ffmpeg presence, and uptime.
- **Desktop sidebar layout**: Fixed left navigation sidebar on screens ≥1025px; iPads now get the mobile drawer menu instead of the cramped horizontal nav.
- **Video stall auto-reconnect**: If a stream stalls for 10s, the player reconnects automatically and resumes from the same position (up to 8 attempts).
- **WiFi switch warning**: Connecting to a new network now warns that hotspot users will be disconnected during the switch.

### Fixed
- **Pi-hole port 53 conflict**: The system dnsmasq service is now disabled and masked during setup — it was hijacking DNS on the home LAN. NetworkManager's own dnsmasq still serves the hotspot.
- **Stale UI after updates**: Service worker now matches cached assets by exact URL and evicts old versions; `setup.sh`/`update.sh` stamp asset versions with the git commit automatically.
- **Offline icons**: FontAwesome webfonts are pre-cached, so icons render offline instead of showing empty boxes.
- **Mobile menu invisible**: Drawer CSS now targets the nav in its new position outside the header.
- **Sleep timer toast spam**: "Sleep timer cancelled" only shows when a timer was actually running.
- **SSID validation**: Networks with special characters (`!@#$&` etc.) can now be joined from the Admin panel.
- **OS-image service**: `nomad-pi.service` in the OS builder used a wrong module path/working directory and could not start; keep-alive raised to 300s for long streams (also in setup.sh).
- **NomadTransferTool**: Debrid queue shows items immediately with live progress; multi-file torrents download all files; cancelled downloads are no longer counted as successful; still-downloading items survive "Start Processing".

### Removed
- Stale debug session notes, one-off analysis docs, unreferenced screenshots, and debug probe artifacts from the repository root.

## [1.1.8] - 2026-03-14

### Added
- **PWA Install**: Install button now works; captures `beforeinstallprompt` on Android and shows "Add to Home Screen" on iOS with in-app instructions modal.
- **iOS Add to Home Screen**: Dedicated modal with step-by-step instructions (Share → Add to Home Screen) when using the app on iPhone/iPad.

### Changed
- **README**: Documented Radxa/Cubie and other SBCs; noted that Tailscale requires systemd on non-RPi boards.

### Fixed
- **Tailscale VPN status**: Status now displays correctly when the API returns an error or non-Linux response.
  - Front-end checks `res.ok` and shows API error message (e.g. "Tailscale only available on Linux", "Status check timed out") instead of a broken/undefined state.
  - Backend error and exception responses now include a `message` field for consistent UI display.
  - Admin panel shows Tailscale API error messages and displays `status.message` when present.
- **Interface**: Critical fetch calls now check `res.ok` before parsing JSON (post-update check, changelog, stats, Tailscale connect) to avoid rendering error bodies as data.
- **Admin API errors**: `apiCall` now parses error response body and throws with `detail`/`message` so notifications show the real API error.

### Technical
- Removed obsolete `RELEASE_NOTES_v1.7.0.md`.
- Added `logs/` to `.gitignore`.

## [1.1.7] - 2026-02-01

### Added
- **Captive Portal**: Auto-detection for Android/iOS/Windows devices when connecting to hotspot
  - Redirects to setup page automatically when devices check for internet connectivity
  - Routes: `/generate_204`, `/gen_204` (Android), `/hotspot-detect.html` (iOS), `/connecttest.txt` (Windows)
- **Setup Welcome Page** (`/setup.html`): Beautiful onboarding experience
  - One-click IP address copy for easy bookmarking
  - Platform-specific "Use Without Internet" instructions for hotspot mode
  - Add to Home Screen instructions for iOS/Android
  - Gradient glassmorphism design
- **Dark Mode Toggle**: 3-state theme switcher in header
  - Default Dark → Light → Extra Dark themes
  - Persistent preference in localStorage
  - Smooth animated transitions between themes
  - Dynamic icon changes (moon/sun/adjust)
- **Public System Info API**: New `/api/system/info` endpoint for IP detection

### Changed
- **UI Overhaul - Admin Panel**: Complete modernization
  - Modern card-based layout with hover effects and shadows
  - Section headers with accent-colored icons and underlines
  - Responsive button grid system (`.button-grid`)
  - Enhanced spacing and visual hierarchy
- **UI Overhaul - Button System**: Professional redesign
  - Gradient backgrounds for all button types
  - Elevation hover animations with shadow enhancement
  - New `.success` button variant (green gradient)
  - Icon integration in all buttons
  - Size variants: `.small`, `.large`
- **UI Overhaul - Form System**: Modern input styling
  - Form groups with icon labels
  - Help text system with contextual information
  - Validation states (error/success) with visual feedback
  - Custom select dropdowns with styled arrows
  - Focus glow effects on all inputs
  - Textarea support with consistent styling
- **UI Overhaul - Sections**: Modernized layouts
  - System Control: Grid layout with color-coded actions
  - File Upload: Redesigned drop zone with large icons
  - User Management: Streamlined inline form grid
  - Library Tools: Organized button groups
  - WiFi Controls: Better status indicators
  - Settings: Clean form layouts with icons

### Fixed
- **CRITICAL**: DNS configuration issue (empty `/etc/resolv.conf` preventing package installation)
- **CRITICAL**: CBR/RAR extraction tools missing (installed 7zip, unrar, unar, libarchive-tools)
- **CBR Comics**: Replaced deprecated `p7zip-full` with `7zip` for Ubuntu 24.04+ compatibility

### Technical
- Light theme CSS variables for accessibility
- Form validation CSS classes
- Help text component styling
- Enhanced admin panel card system
- Responsive grid utilities

## [1.1.6] - 2026-01-14

### Added
- **Mobile**: Close button to media player to stop playback and hide the bar
- **Admin**: Format drive functionality (ext4) in Storage Management
- **System**: Persistent drive mounting (mounts survive reboots via `mounts.json`)

### Fixed
- **Admin**: Drive size display now correctly formats GB/MB (robust handling of string/number types)
- **System**: Auto-mount logic ensures drives are accessible after formatting

## [1.1.5] - 2026-01-11

### Fixed
- NomadTransferTool: server scan now authenticates (no more “scan unauthorized” after transfer)
- NomadTransferTool: remote logs and restart now work after login

## [1.1.4] - 2026-01-09

### Fixed
- **CRITICAL**: PWA service worker serving stale CSS (music player buttons still squished after update)
  - Updated cache name from v3.1 to v1.1.4 to force cache invalidation
  - This ensures all PWA clients get the new CSS with proper button spacing
- **CRITICAL**: Changelog popup not appearing after manual updates (git pull/merge)
  - Now tracks both pre-update version and last-seen version in localStorage
  - Works with any update method, not just the "Update from GitHub" button

## [1.1.3] - 2026-01-09

### Fixed
- **CRITICAL**: Music player controls overlapping/clipping on mobile
  - Increased gap between buttons (24-28px depending on orientation)
  - Fixed button sizing conflicts with proper padding and flex properties
  - Added horizontal padding to title and progress bar
  - Improved overall spacing and breathing room

## [1.1.2] - 2026-01-09

### Fixed
- **CRITICAL**: Changelog popup not appearing after updates (VERSION was hardcoded instead of reading from file)

## [1.1.1] - 2026-01-09

### Fixed
- Music player orientation-specific spacing (portrait vs landscape optimizations)

## [1.1.0] - 2026-01-09

### Added
- Welcome screen with feature tutorial for first-time users
- System diagnostics endpoint (`/system/diagnostics`) for health checks
- Better error messages for comic book viewer with installation instructions
- Hotspot credentials and network info in README

### Fixed
- **CRITICAL**: Mobile menu navigation now works properly
  - Backdrop no longer interferes with menu button clicks
  - Menu items navigate correctly and close menu after selection
- **CRITICAL**: Bottom navigation bar no longer clips into page content
  - Proper safe-area padding for notched devices
  - Content padding adjusted to prevent overlap
- **CRITICAL**: Music player bar now only appears when music is playing
  - Fixed permanent bar visibility issue on mobile
  - Player properly positioned above bottom nav (90px in portrait, 70px in landscape)
  - Orientation-specific spacing for optimal experience
  - Content padding adjusts automatically when player is visible
- Comic book viewer (CBR) extraction with detailed troubleshooting
- MiniDLNA sudo permissions now persist after system updates
- Duplicate scan no longer deletes TV show episodes (excluded series from detection)
- Movie download button now works with proper Content-Disposition headers
- Mobile menu backdrop now only covers left side, leaving menu fully interactive

### Changed
- **UI Overhaul**: Complete modernization of the interface
  - Modern input fields with focus glow effects
  - Gradient primary buttons with shine animation
  - Color-coded button variants (success, warning, danger)
  - Enhanced media cards with better shadows and hover effects
  - Improved mobile responsiveness across all components
  - Glassmorphic bottom navigation with modern design
  - Active state indicators on navigation items
  - Better touch targets (minimum 48px) throughout
- Media grid is now more responsive (120px-160px based on screen size)
- Improved animations with smooth cubic-bezier easing
- Better contrast and visual hierarchy throughout the UI

### Security
- Added sudoers syntax validation before installation (prevents breaking sudo)
- Fixed Content-Disposition header encoding vulnerability

## [1.0.0] - 2026-01-09

### Added
- Initial release
- Modern glassmorphism UI
- Support for Movies, TV Shows, Music, Books, and Gallery
- Automatic metadata fetching and caching
- Wi-Fi hotspot fallback mode
- MiniDLNA integration for smart TV streaming
- Samba file sharing
- Web-based file uploads
- Resume playback support
- Subtitle support
- Comic book reader (CBZ/CBR)
- System management and monitoring
- One-click GitHub updates
