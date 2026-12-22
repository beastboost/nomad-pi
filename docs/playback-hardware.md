# Playback hardware

## How playback hardware is detected

Nomad does not treat `ffmpeg -encoders` as proof that an SBC VPU works. Playback diagnostics now distinguish:

1. an encoder wrapper advertised by FFmpeg;
2. the selected hardware candidate;
3. a **runtime-validated** encoder that successfully processes a real test frame;
4. software fallback (`libx264`/`libx265`) when the hardware path is unavailable.

For Allwinner A733 systems, `sun60iw2` is recognised as the A733 platform identifier. Nomad can report V4L2 M2M and OpenMAX separately instead of misidentifying the board as generic Linux.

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
