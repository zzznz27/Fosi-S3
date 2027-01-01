# Fosi Audio 1.5.5 verification

## Playback position

On the S3, `playTime` can return `-1` during a stream change. In 1.5.4
the previous position and timestamp remained visible. For example, a
Spotify Connect to AirPlay switch left Home Assistant reporting 100.57 s
for three consecutive checks.

Version 1.5.5 clears both values on an explicit `-1` or a stream change
without a new position. A new position in the same event batch takes
precedence if it follows the change. A valid zero starts the clock at
the beginning of a track. A temporary read error on the same stream
preserves the last valid sample.

## Physical S3 with Home Assistant

Each run lasted 30 minutes. A read-only monitor compared Home Assistant
Recorder history with live events for all 16 enabled Fosi entities.
A person controlled playback and switched providers during the tests.

| Observation | 1.5.4 | 1.5.5 |
| --- | ---: | ---: |
| Unavailable or missing entities | 0 | 0 |
| Event queue failures | 0 | 0 |
| Failed coordinator updates | 0 | 0 |
| Completed polls | 27 | 29 |
| Polls with a field error | 1 | 0 |
| Direct samples with `playTime = -1` | 7 | 7 |
| Both position and timestamp cleared at `-1` | 0/7 | 7/7 |

The two runs used different sampling intervals. The 1.5.4 poll error
was an `invalid_value` for `play_time`. Five diagnostic snapshots
reflected that single poll.

### 1.5.5 observations

- Playback occupied 10 min 54 s and idle time occupied 18 min 50 s.
  The remaining time included pauses and stream transitions.
- Four direct switches between Spotify Connect and Google Cast
  (reported app `AM Player`) cleared the outgoing position.
- Recorder and the live subscription agreed on all 56 state changes.
  All 61 diagnostic snapshots showed 17 successful reads in the latest
  poll. Multiple snapshots can reflect the same poll.
- The monitor took 900 pairs of readings at two-second intervals.
  The S3 and Home Assistant agreed on player state in 899 pairs. One
  pair straddled a Spotify to Cast switch. The next pair agreed.
- Of 324 comparable positions during playback, the median absolute
  difference was zero. One read caught a track reset before the HA event
  arrived. The monitor received the zero-position event 14.6 ms after
  the pair completed. Three stopped samples showed zero on the S3 and
  an empty position in HA.
- Volume, mute and input matched in all 180 comparisons at ten-second
  intervals. No HA position update carried a timestamp without a
  position or a position without a timestamp.

These observations cover reported state and availability. They cannot
rule out brief network interruptions or audible gaps. The read and write
used for a volume step are separate device operations. A physical control
can change the volume between them.

## Offline comparison

Both versions processed the same 174 earlier device samples through the
event and polling paths separately. This replay used the captured state,
protocol, app and position in order. It did not reproduce network timing.

| Result for each path | 1.5.4 | 1.5.5 |
| --- | ---: | ---: |
| Valid times preserved | 167/167 | 167/167 |
| Unknown positions cleared | 0/7 | 7/7 |

The Spotify Connect to AirPlay case was verified offline for 1.5.5.
The live 1.5.5 run covered Spotify Connect and Google Cast.

## Automated tests

Run each suite in a separate process with Python 3.13 as described in
[Development](README.md#development). The first two use Home Assistant
stubs. The HTTP suite exercises the real client against a local aiohttp
server. Write and disconnect scenarios use simulated hardware.

| Command | Passed |
| --- | ---: |
| `python tests/test_fosi.py` | 263 |
| `python tests/test_stability.py` | 56 |
| `python tests/test_http.py` | 18 |
| **Total** | **337** |

Coverage includes 100 simulated disconnect and recovery cycles, queue
timeout units, field-level command races, position resets, zero values,
malformed data and recovery after a missing path.

## Repeat the stream check

1. Start Spotify Connect and wait for the position to advance.
2. Switch directly to Cast or AirPlay. Inspect `media_position` and
   `media_position_updated_at` on the media player. Both should clear
   until the new stream supplies a position.
3. Switch back to Spotify and verify that a new position and timestamp
   arrive together. Pause, resume and stop.
4. Compare `polls_since_setup` and `events.failures_since_setup` before
   and after the check. Review Recorder history for availability changes.
