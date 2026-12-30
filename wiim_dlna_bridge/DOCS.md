# WiiM DLNA Bridge

## Configuration

| Option | Description |
|---|---|
| `name` | DLNA renderer name shown in WiiM Home. |
| `host_ip` | Private LAN IPv4 address of Home Assistant (not the container address). |
| `wiim_ip` | Private LAN IPv4 address of the WiiM. |
| `controller_ip` | Optional additional trusted DLNA controller; normally leave blank. |
| `target_entity` | Existing HA media player entity ID, e.g. `media_player.living_room`. Native Cast or a compatible Music Assistant entity may be used. |
| `http_port` | Local renderer HTTP port, default 8765. |
| `input_format` | `auto` recommended; raw PCM overrides are available for troubleshooting. |
| `output_mode` | `preserve` copies supported MP3/FLAC streams; `mp3_192` re-encodes for compatibility. |
| `sample_rate` | Fallback rate for raw PCM, default 44100. |
| `auto_play_on_uri` | Optionally start when a URI arrives before an explicit WiiM Play. Default off. |
| `volume_control` | Optional one-way WiiM volume control. In WiiM Home, reselect the DLNA output after enabling. Default off. |
| `volume_limit` | Maximum incoming WiiM volume request (default 60%); choose a suitable conservative value. |
| `startup_protection` | Enabled by default. Verify a safe target volume before releasing actual audio; block playback on failure. |
| `startup_volume` | Startup ceiling, default 15%. A known level within the startup range is retained. Incoming WiiM volume changes during the first five seconds are capped at the confirmed startup level. |
| `startup_min_volume` | Startup floor, default 5%; also used when the current volume is unknown. Use 0% to retain an existing zero volume. The floor is limited to the effective ceiling, and does not apply to subsequent manual volume changes. |
| `startup_wake_silence` | Enabled by default. When an idle target has no reported volume, first request finite silent MP3 audio, confirm the minimum volume, then verify the volume again before sending real audio. Failure blocks the real stream. |

Volume writes from WiiM require an active audio client; they are ignored in idle. The configured volume limit does not constrain volume changes made outside the bridge, or the physical gain of individual speakers. Test at low volume.

## Troubleshooting

- **Renderer not discovered:** Verify the WiiM and HA host addresses, same LAN, multicast discovery and that the app is running. Refresh WiiM's DLNA output page.
- **No audio:** Check the selected entity ID and app logs. Verify that HA can play a live HTTP URL on the target. Try WiiM's MP3 128 kbps mode and the bridge's MP3 compatibility mode.
- **Startup protection refuses playback:** In HA Developer tools → Template, check `{{ state_attr('media_player.living_room', 'volume_level') }}` with your entity ID. An idle device may return null. Check whether silent wake is enabled and whether the target supports reporting and setting its volume. Do not bypass the guard simply to make a failing target play.
- **Volume controls do not respond:** Check that volume control is enabled, the bridge has an active streaming client, and the target supports HA volume actions.
- **Diagnostics:** Open `http://YOUR_HA_IP:8765/status` locally. Check input/output bytes, active clients, errors, decoder warnings and startup status. Sanitize diagnostic reports before sharing them.

This app uses standard Home Assistant media player actions and does not require Music Assistant. Use only on a trusted LAN; do not expose its HTTP endpoint to the internet.
