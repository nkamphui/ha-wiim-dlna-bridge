# Changelog

## 0.2.0
- First community repository package for Home Assistant apps.
- English documentation, original icon and logo, optional native REST status entities and automated test workflow.
- Clarifies that Music Assistant is optional.
- Audio relay and volume safety logic unchanged from 0.1.6.

## 0.1.6
- Optionally wake an idle target with a finite silent MP3 when HA has no volume level.
- Confirm the safe volume after wake and re-check on the first actual audio GET.
- Keep fail-closed behavior on wake or volume verification failure.
- Preserve direct FLAC/MP3 stream copy.

## 0.1.5
- Configurable startup minimum volume, default 5%.
- Preserve known values in the startup range; use minimum when HA volume is unknown.
- During the first five seconds, cap WiiM volume requests at the confirmed startup level.
- Preserve fail-closed startup verification and stream behavior.

## 0.1.4
- Optional startup volume ceiling enabled by default (15%).
- Verify fresh HA volume before requesting playback; fail closed if verification fails.
- Preserve lower known volume and apply startup cap to incoming WiiM commands for five seconds.
- No changes to FLAC/MP3 stream handling.

## 0.1.3
- Original app icon and logo.
- Experimental optional DLNA volume control mapped to the configured Music Assistant entity.
- Configurable maximum for incoming volume commands; writes only during active playback.
- Preserves audio and autoplay behavior of 0.1.2.

## 0.1.2
- Native MP3/FLAC stream-copy, with MP3 compatibility mode.

## 0.1.1
- ICY metadata removal and stream diagnostics.

## 0.1.0
- Initial local DLNA renderer and Music Assistant relay.
