# WiiM DLNA Bridge

A lightweight, experimental Home Assistant app (formerly called an add-on) that makes a WiiM's live audio available to Home Assistant media players via DLNA.

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fnkamphui%2Fha-wiim-dlna-bridge)

**WiiM live input → DLNA → WiiM DLNA Bridge → Home Assistant media player**

The app bridges the WiiM DLNA output to a dedicated Home Assistant media player, including a stereo pair.

Play a CD player connected to the optical input of a WiiM Ultra on Google speakers, for example. The bridge appears as a DLNA output in WiiM Home and starts playback on a configured Home Assistant entity.

## Features

- Automatic playback using standard Home Assistant media player actions. No Music Assistant, MQTT, HACS or custom integration required.
- MP3 (128 or 320 kbps) and FLAC input; stream copy by default, with no lossy re-encoding of FLAC.
- Removes interleaved ICY metadata to prevent periodic audio glitches.
- Optional MP3 192 kbps compatibility mode.
- Optional WiiM-to-target volume control, with a configurable volume ceiling.
- Startup volume protection, including a silent wake-up for idle speakers that do not report their volume.
- Lightweight HTTP status endpoint and optional native Home Assistant dashboard entities.

## Tested setup and limitations

Tested by the project author with a WiiM Ultra (optical input) and a Google Cast stereo pair/group exposed as a native Home Assistant media player. MP3 and FLAC playback, FLAC stream copy, WiiM volume changes and silent startup protection have been exercised in that setup.

Other WiiM devices, inputs and media player integrations are not yet verified. The target must support playing a live HTTP audio URL and, for startup protection, report and accept volume changes. The downstream player may resample or otherwise process the signal; the bridge does not guarantee bit-perfect output at the speaker. Network and player buffering introduce latency, so synchronized playback with the WiiM's own outputs is not guaranteed. One configured target entity per app; a compatible group may be used. Volume synchronization is one-way from WiiM to the target, not a general two-way sync.

This is an independent community project, not affiliated with WiiM, Google or Home Assistant. Feedback and compatibility reports are welcome.

## Requirements

- Home Assistant OS or an installation with Supervisor/app support.
- amd64 or aarch64 host.
- A WiiM device with DLNA output enabled.
- A Home Assistant media player that can play external HTTP URLs.
- WiiM, Home Assistant and the target on a trusted LAN with local connectivity and SSDP multicast discovery. Reserve stable IPv4 addresses for the WiiM and HA host.

## Installation

1. Use the repository badge above, or open Home Assistant → Settings → Apps (Add-ons on older versions) → App store → menu → Repositories.
2. Add `https://github.com/nkamphui/ha-wiim-dlna-bridge`.
3. Install WiiM DLNA Bridge and open its Configuration page.
4. Set `host_ip` to the LAN IPv4 address of Home Assistant and `wiim_ip` to the WiiM's LAN IPv4 address.
5. Set `target_entity` to an existing HA entity, such as `media_player.living_room`. Leave `controller_ip` empty unless an additional trusted DLNA controller is needed.
6. Save and start the app. In WiiM Home, enable DLNA output and choose WiiM DLNA Bridge.
7. Start the audio source. Check the app log and `http://YOUR_HA_IP:8765/status`.

**Migrating from a local development app?** Stop the local instance first to prevent port conflicts and duplicate DLNA renderers. Copy your existing configuration manually into the repository-installed instance; the old app and its configuration are not automatically replaced. Keep the local copy until the new instance is verified.

### Finding your media player entity ID

Open Home Assistant → Settings → Devices & services → Entities, filter for media players and copy the entity ID of the intended speaker or group. Alternatively, in Developer tools → Actions, select the media player volume-set action, choose the entity using the built-in picker, then switch to YAML mode to copy its entity ID. You do not need to run the action.

The app configuration uses an entity ID text field rather than a live dropdown because the standard Supervisor configuration schema does not expose a dynamic HA entity selector.

## Recommended settings

- Start with `input_format: auto` and `output_mode: preserve`.
- In WiiM Home, select FLAC 24-bit / 48 kHz where supported. Try MP3 128 kbps when diagnosing compatibility issues.
- Leave startup protection enabled. The default startup range is 5–15%; choose settings appropriate for your speakers.
- Enable `volume_control` only if desired. Set a conservative `volume_limit` appropriate to your equipment (e.g. 35% as an initial test, not a universal safe level), then reselect the DLNA output in WiiM Home.
- Leave `auto_play_on_uri` disabled unless your source requires it.

See [full configuration and troubleshooting](wiim_dlna_bridge/DOCS.md).

## Optional status entities

The bridge already provides a JSON status endpoint. The optional [native REST package](examples/wiim_dlna_bridge_status.yaml) reads it every 30 seconds in a single request; it does not change the app or require an extra integration beyond HA's built-in REST functionality.

It provides sensors for bridge status, audio format and startup status, plus binary sensors for streaming and errors. The main status sensor has diagnostic attributes.

1. Copy the example and replace the documentation-only IP address with your HA LAN address and correct port.
2. If you already use HA packages, place it in your packages folder (commonly `/config/packages/`). Otherwise, merge the `rest:` section into your existing `configuration.yaml`, keeping only one top-level `rest:` key.
3. Validate the Home Assistant configuration and restart HA.
4. Optionally add the [example dashboard card](examples/dashboard-card.yaml), adjusting entity IDs if HA assigns different ones.

The polling interval is intentional to minimize overhead. Status is near-real-time, not instantaneous. If the bridge is offline, sensors may become unavailable. No status sensors are created unless you install this optional YAML.

## Security and volume protection

Run only on a trusted private network. The app requires host networking for SSDP and Supervisor-provided access to Home Assistant. Its local HTTP endpoints (including diagnostics) are not intended for public access. Do not forward the bridge port to the internet. Use private IPs, and keep logs and full stream URLs private.

Startup protection checks the target's reported volume before playback and blocks real audio if a safe range cannot be confirmed. When enabled, silent wake handles idle targets with missing volume data. This is a software safeguard, not a physical volume limiter: other controllers, individual speaker gains and the target integration can affect actual loudness. Test conservatively.

## Development

From the repository root, with Python 3.12 and FFmpeg installed:

```sh
python -m pip install 'aiohttp==3.14.5' pyyaml
python -m unittest discover -s tests -v
```

The test suite includes synthetic media, simulated WiiM/HA endpoints, ICY handling, UPnP and startup/volume protection tests. Hardware compatibility must still be tested separately.

## License

[MIT](LICENSE). Contributions and constructive bug reports are welcome.
