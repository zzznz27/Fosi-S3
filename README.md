<img src="https://raw.githubusercontent.com/zzznz27/Fosi-S3/refs/heads/main/custom_components/fosi_audio/brand/icon.png" alt="Fosi Audio logo" title="Fosi Audio" align="right" height="60" />  

# Fosi Audio — Home Assistant integration

[![CI](https://github.com/zzznz27/Fosi-S3/actions/workflows/ci.yml/badge.svg)](https://github.com/zzznz27/Fosi-S3/actions/workflows/ci.yml)
[![hacs](https://img.shields.io/badge/HACS-custom-41BDF5.svg)](https://hacs.xyz)

Local control for the Fosi Audio S3 network streamer over its own HTTP API.

Version 1.5.5 improves recovery from partial reads, idle event handling,
volume steps and playback position when switching streams.
See the [test results and verification steps](STABILITY_REVIEW.md).

The S3 already reaches Home Assistant through Cast and AirPlay, which give you
transport and volume for whatever they are streaming. Neither can **switch the
physical input** — HDMI eARC, optical, line in or Bluetooth. That is the gap
this fills.

Tested on the S3, a StreamUnlimited Stream1832 module running StreamSDK. Other
StreamSDK hardware may work with a different source map.

## Entities

| Entity | What it does |
|---|---|
| `select.<name>_input` | Bluetooth, Line In, HDMI In, Optical In |
| `select.<name>_output_mode` | RCA/XLR Out or Optical Out — the hardware allows one at a time |
| `media_player.<name>` | Source, volume, mute, transport, now-playing |
| `sensor.<name>_streaming_protocol` | How audio is arriving — Google Cast, AirPlay, Spotify Connect |
| `sensor.<name>_streaming_service` | What is playing it — YouTube Music, Spotify, Apple Music |
| `number.<name>_eq_*` | Ten equaliser bands, 31.5 Hz to 16 kHz, −10 to +10 dB |
| `switch.<name>_equalizer` | Turns the equaliser as a whole on or off |

Transport is play/pause, next, previous, stop, and a power button that ends the
streaming session — the device is an amplifier with no standby, so there is no
matching "on". Now-playing gives title, artist, album, artwork and position.
This works for whatever is streaming to the device, notably AirPlay, which Home
Assistant otherwise cannot see at all.

The device reports which of those actions the current source supports and only
those are offered, so HDMI, optical and line in get no transport buttons —
there is no player behind them. Volume and mute likewise appear only if the
device answers on those nodes.

Protocol and service are separate facts, and the device reports both. Casting
Apple Music reads as protocol "Google Cast", service "Apple Music". AirPlay
names no app, so the service is genuinely unknown there while the protocol
still reports.

When the S3 reports an unknown position (`playTime = -1`), Home Assistant
clears both the position and its timestamp. A stream change also clears
the old position until the new stream reports one. Zero is valid.

Cast, AirPlay, Roon and the Connect protocols seize the device when something
streams to them, so they can be reported but not selected. The input select
shows `Network` while one is live; its `selectable_sources` attribute lists the
inputs that can actually be switched to, which is what automations should read.

The ten equaliser bands are the device's own, in 0.5 dB steps — the same
control its web UI offers, so a change here shows up there. With the equaliser
switch off the bands do nothing, which is why that state is exposed too.

**The Fosi app's presets — standard, rock, jazz and the rest — are these same
ten values.** They are not a separate device setting; the app simply writes the
bands. So picking a preset in the app overwrites anything set from Home
Assistant, and vice versa.

**Firmware from late September 2026 made the equaliser stronger.** Fosi
"increased its sensitivity" after reports that it was barely audible, so the
same setting now has a bigger effect. The range, step size and entities are
unchanged, but a curve or scene tuned on older firmware will sound more
pronounced now and may be worth re-tuning. The equaliser applies to both
channels together and to both outputs, optical and RCA/XLR.

Updates are pushed by the device over its event API, so a track change or a
press on the remote appears in a fraction of a second. Polling continues
underneath as a safety net.

### A night mode for bass

Use scenes. Home Assistant already captures and restores a set of values, so
nothing has to be remembered inside the integration — and nothing goes stale
when you change the curve from the Fosi app.

Set the curve how you like it normally and capture that as a scene, then pull
the low bands down and capture that as a second scene:

```yaml
automation:
  - alias: Quiet the bass after 10pm
    triggers:
      - trigger: time
        at: "22:00:00"
    actions:
      - action: scene.turn_on
        target:
          entity_id: scene.eq_night
  - alias: Normal EQ in the morning
    triggers:
      - trigger: time
        at: "08:00:00"
    actions:
      - action: scene.turn_on
        target:
          entity_id: scene.eq_normal
```

The bass bands are `eq_0` (31.5 Hz), `eq_1` (63 Hz) and `eq_2` (125 Hz).

There is deliberately no night-mode switch. One would have to remember a curve
to restore, and that memory goes stale the moment the equaliser is changed from
the app or the front panel.

## Requirements

- Home Assistant 2024.12 or newer
- The device reachable over HTTP on port 80 from wherever HA runs
- No Python dependencies

## Install

### HACS

This is not in the HACS default store, so it has to be added as a custom
repository first. That is a one-off; updates arrive normally afterwards.

You need [HACS](https://hacs.xyz) already installed.

1. Open **HACS** in the Home Assistant sidebar.
2. Click the **⋮** menu, top right, and choose **Custom repositories**.
3. Paste the repository URL:

   ```
   https://github.com/zzznz27/Fosi-S3
   ```

4. Set **Type** (or **Category**) to **Integration**, then click **Add**.
5. Close the dialog. Search HACS for **Fosi Audio** and open it.
6. Click **Download**, accept the version offered, and **restart Home
   Assistant**.

The restart is not optional — Home Assistant only scans for new custom
integrations at startup.

#### Then add the device

After the restart the S3 is usually **discovered automatically**. Look under
**Settings → Devices & Services**; it appears as a discovered device and you
only have to confirm it. No IP to type. Discovery is checked against the
device's own API before it is offered, so other Cast hardware on your network
is never mistaken for a Fosi.

If it does not appear — mDNS does not always cross VLANs or subnets — add it by
hand: **Settings → Devices & Services → Add Integration → Fosi Audio**, and
enter the device's IP.

#### Updating

HACS shows an update on its own dashboard when a new version is released. Open
the integration in HACS, click **Update**, then **restart Home Assistant**
again. Your configuration and entity IDs are preserved.

### Manual

```bash
cp -r custom_components/fosi_audio /config/custom_components/
```

Restart, then **Settings → Devices & Services → Add Integration → Fosi Audio**
and enter the device's IP.

> Copy the `fosi_audio` folder itself. Do not drop loose `.py` files into
> `/config/` — HA puts that directory on `sys.path`, and a stray `select.py`
> there shadows Python's standard-library `select` module, killing the
> interpreter before HA can log anything.

If the device's IP changes, use **Reconfigure** rather than deleting the
integration — that keeps your entity IDs and history.

## Configuration

From **Configure** on the integration card. No YAML.

**Poll interval** (default 60s, 5–600 allowed) — a safety net only, since the
device pushes its own changes. A poll fills in values the event stream has not
supplied; it never overwrites something newer.

**Volume buttons instead of a slider** (default off) — Home Assistant shows one
or the other, never both: it hides the - and + buttons whenever a slider is
available. Turn this on to swap the slider for buttons that step the device's
own volume scale one point at a time. The `volume_up` and `volume_down`
services work either way. Each step reads the current volume from the device.
If that read fails, the command stops without writing a level. Rapid steps
may take longer while the S3 applies the preceding change.

**Source map** — the input list is configuration, so other StreamSDK hardware
can be supported without touching code:

```json
{
  "HDMI In":    {"path": "ui:/hdmi",    "role": "activate", "state": 3},
  "Optical In": {"path": "ui:/spdifin", "role": "activate", "state": 4},
  "Network":    {"state": 0}
}
```

| Key | Meaning |
|---|---|
| `path` | Node to act on. Omit to make the entry report-only. |
| `role` | `activate` to invoke an action node, `value` to write a value. |
| `value` | Payload for `role: value`; optional for `activate`. |
| `state` | What `settings:/custom/lastAudioSource` reads when this input is live. |

Leave the field blank to restore the defaults.

## Troubleshooting

**Entities drop out.** Check `last_poll.failed_keys` and `last_poll.truncated`
in diagnostics. A partial poll keeps the last known values of failed fields
until a later read or event updates them. A poll with no usable readings
and no concurrent updates marks the device unavailable. A valid event or
successful poll restores availability.

If updates lag, check `events.subscribed` and whether
`events.failures_since_setup` keeps increasing. The listener renews its
subscription periodically, so a single sample can catch a normal renewal.
Compare `polls_since_setup.total`, `with_errors` and `failed_updates`
across snapshots to distinguish a partial read from a failed update.

**No log output.** If every line in `home-assistant.log` is WARNING or ERROR,
your instance is filtering INFO:

```yaml
logger:
  logs:
    custom_components.fosi_audio: debug
```

**Reporting a problem.** Download diagnostics from the device page (⋮ →
**Download diagnostics**). Review the file before attaching it to an issue.
It lists the current source's controls and paths the device reported as
missing. The integration omits raw player metadata and custom source
payloads and redacts the serial number, MAC and device name.

## Security

This device ships with `authMode` set to `none`. Every node on it is readable
and writable by anything on your LAN, with no credentials. The integration does
not create that exposure, but you should know about it — put the device on an
IoT VLAN, or set `authMode` to `setData`.

## Development

Run each suite in its own Python process. The first two use Home Assistant
stubs and the standard library. The HTTP tests use aiohttp on loopback
and require no physical player.

```bash
python tests/test_fosi.py
python tests/test_stability.py
python -m pip install aiohttp
python tests/test_http.py
ruff check custom_components tests tools
```

For a read-only check of a physical S3, run the following from the
repository root. Discovery uses local Cast mDNS. If several devices
match, supply the player's local IPv4 address as the first argument.

```bash
python -m pip install zeroconf
python tools/check_s3.py --cycles 3
```

## License

MIT — see [LICENSE](LICENSE).
