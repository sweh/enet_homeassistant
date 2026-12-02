# Home Assistant eNet Smart Home Integration

[Home Assistant](https://www.home-assistant.io/) integration for [eNet smart home](https://www.enet-smarthome.com/de/ueber-enet/) devices from Jung/Gira.

This integration allows you to control and monitor:
* Window coverings (blinds/jalousies)
* Lights and dimmers
* Light sensors
* Temperature sensors
* Energy sensors (see [Energy sensors](#energy-sensors-gira-547100-547202-547300))

## Installation

### Via HACS (Recommended)

1. Open HACS in Home Assistant
2. Click on "Custom repositories"
3. Add repository URL: `https://github.com/sweh/enet_homeassistant`
4. Select "Integration" as category
5. Click "Install"
6. Restart Home Assistant

### Manual Installation

1. Copy the `custom_components/enet` folder to your Home Assistant `custom_components` directory
2. Restart Home Assistant

## Configuration

Add your eNet server to Home Assistant:

1. Go to Settings → Devices & Services
2. Click "Create Integration"
3. Select "eNet Smart Home"
4. Enter your eNet server details:
   * Host: IP address or hostname of your eNet server (e.g., `http://10.0.1.12`)
   * Username: eNet server username (default: `admin`)
   * Password: eNet server password

## Supported Devices

### Window Coverings
* Jalousien (blinds)

### Lights
* Switches (Schalten)
* Dimmers (brightness control)

### Sensors
* Light sensors (illuminance)
* Temperature sensors
* Energy sensors (see below)

### Energy sensors (Gira 547100, 547202, 547300)

Channel type `CT_1F19` of the eNet energy sensors (`DVT_ES1M`, `DVT_ES1Z`, `DVT_ES4R`) is an energy meter, not a temperature sensor. Each output function of the channel becomes one sensor:

| Measurement | Protocol function | Protocol unit | Home Assistant | Enabled by default |
|---|---|---|---|---|
| Active energy | `FT_INES.ABAE` | Wh | `energy`, `total_increasing`, Wh | yes |
| Active power | `FT_INES.ACPW` | W | `power`, `measurement`, W | no |
| Reactive power | `FT_INES.REPW` | var | `reactive_power`, `measurement`, var | no |
| Apparent power | `FT_INES.APPW` | VA | `apparent_power`, `measurement`, VA | no |
| Voltage | `FT_INES.VOLT` | mV | `voltage`, `measurement`, shown as V | no |
| Current | `FT_INES.CURR` | mA | `current`, `measurement`, shown as A | no |

**Verification status.** Function identifiers and units come from the eNet server's published type definitions (device function types and value types) and agree with the independent integration [mnordseth/enet-homeassistant](https://github.com/mnordseth/enet-homeassistant). They have **not** been verified against a real Gira 547100 / 547202 by the maintainer, so none of the measurements is hardware-tested yet; support is based on protocol documentation only. Not yet confirmed on real hardware: the actual values and units returned, whether the energy counter is monotonic (the protocol allows negative values; negative energy readings are ignored), meter-reset behaviour, and which functions each model actually reports. The 5473 00 (`DVT_ES4R`) is discovered the same way but is also unverified.

Only the energy sensor is enabled by default (unless a channel has no energy counter, see below), so there is one request per poll as before. Every additional measurement needs its own request (the protocol reads one function at a time), so enable them in the entity settings only if you need them. A response without a usable value, and invalid values (`null`, non-numeric, NaN, infinity, negative energy), are shown as `unknown` and never as `0`, so they cannot look like a meter reset in long-term statistics. Communication and server errors are logged by Home Assistant and keep the last reading instead of inventing one. If a channel provides active power but no active energy, the active power sensor is enabled by default; choices you made in the entity registry are never overridden.

**Upgrading from 2.0.0.** The meter was previously created as a temperature sensor with the unit °C. That unit was incorrect. Its unique ID is unchanged, so Home Assistant keeps the same entity: the entity ID (for example `sensor.temperature_<room>`) and a customised name are preserved, and nothing is deleted. Recorded history and long-term statistics of this entity are **not** converted or deleted automatically, and the old values must not be converted from °C to Wh. Manual options:

* Rename the entity ID to `energy_<room>` if you want (Settings → Entities → entity settings).
* Clear a unit override (°C) that you may have set in the entity settings.
* Because unit and state class changed, Home Assistant is expected to flag the old statistics as incompatible (Developer tools → Statistics). How Home Assistant's statistics tools behave for this case has **not** been tested with this integration. Keep the old statistics, remove them yourself there, or, if the old history is unimportant, delete the entity and let it be re-created (this starts a new history).
* Use the entity in the Energy dashboard only once the statistics situation is settled.

The upgrade behaviour (same registry entry and entity ID, new device class and unit) is covered by an automated test; the statistics handling is not.

**Test status.** All of the above is covered by automated protocol-fixture tests only, not by real devices:

| Model | Device type | Status |
|---|---|---|
| Gira 547100 (1-gang Mini) | `DVT_ES1M` | all six measurements covered by protocol-fixture tests; no real hardware verification |
| Gira 547202 (1-gang intermediate plug) | `DVT_ES1Z` | same as above |
| Gira 547300 (4-gang rail mount) | `DVT_ES4R` | four-channel discovery without ID collisions covered by protocol-fixture tests; no real hardware verification |

## Troubleshooting

### Enable eNet logging

Add the `custom_components.enet` entry to your existing `logger:` configuration (do not add a second `logger:` key; merge it into the one you already have):

```yaml
logger:
  default: warning
  logs:
    custom_components.enet: info
```

At `info` you get one line per outgoing command and per state change. Routine polling, protocol payloads and unchanged states are only logged at `debug`; enable `custom_components.enet: debug` when you need to see the exact requests sent to the eNet server (credentials, tokens and cookies are redacted from logged payloads and error messages on a best-effort basis; invalid values are logged by type only. Please still review logs before sharing them). Failures and timeouts are logged as `warning`.

### Push updates (events) and polling

The integration registers for eNet server events (`registerEventOutputDeviceFunctionCalled`) and receives them through the `requestEvents` long poll. Reported values are applied immediately, so state changes show up without waiting for the next poll.

* **Long polling, not server connections.** The integration always opens the connection to the eNet server; the server never connects to Home Assistant.
* **Requests.** Push *adds* registration requests (one per subscribed function) and a continuous `requestEvents` long poll, and *reduces* per-entity state polling: while events flow, an entity only does a full read every 5 minutes instead of every poll (30 s for lights and sensors, 15 s for covers).
* **Stream health.** Each `requestEvents` call is bounded to 60 s. A valid empty response counts as a heartbeat, so entities do not need to emit events. Real hardware ends an idle long poll after about 30 s with JSON-RPC error `-29999` (service timeout). Observed on one real eNet server (2.1.0-beta.1 hardware test): idle `requestEvents` calls lasted 30.021 s, 30.016 s, 30.016 s and 30.560 s and always ended with `-29999`; this is field evidence, not confirmed by the manufacturer. For `requestEvents` only, this is treated as a normal idle heartbeat (DEBUG log, no fallback, no back-off). Of the two events seen while switching, only `outputDeviceFunctionCalled` (the reported value) is used; `deviceFunctionCalled` is ignored. Push is considered healthy only while a valid response of the current login session is at most 90 s old. Invalid responses, errors, timeouts and re-logins mark push unhealthy, drop all registrations and trigger re-registration with bounded back-off; normal Home Assistant polling resumes automatically (platform intervals: lights and sensors 30 s, covers 15 s; a fixed Home Assistant default, not changed by this integration).
* **Resync after reconnect.** After a stream failure or session change, each entity does one fresh read before it suppresses polling again, so changes missed during an outage (also a stalled stream that recovers without re-login) are recovered without waiting for the 5-minute interval.
* **Pending commands.** An entity with an unconfirmed command keeps polling normally, so the command is confirmed (or expires, 45 s lights / 90 s covers) even if the server sends no event. Once it is confirmed or discarded, push behaviour resumes.
* **Stale polls.** A poll response that was overtaken by a push event during the request is discarded and does not count as a resync.
* **Validation.** Push and polling use the same value validation. Malformed or out-of-range events (`null`, wrong type, NaN, infinity, invalid brightness/position, negative energy) are ignored without changing state or consuming command contexts; other events of the same batch are still processed. An invalid or missing measurement may show as `unknown` but is never converted to `0`, so it cannot look like a meter reset, do not count as a resync, and are logged by type only, never by content. Negative illuminance is invalid. A login only counts as established once it completed fully; registrations of earlier sessions are never reused.

**Hardware status:** an initial real-hardware test of 2.1.0-beta.1 processed push events together with concurrent switching commands without noticeable blocking; broader concurrency testing (many simultaneous commands, long runtimes, re-login under load) is still outstanding.

**Unverified on real hardware:** whether `outputDeviceFunctionCalled` is a confirmed physical state or merely the echo of a call, whether wall switches and app changes produce events, whether events can carry partial values, `valueTypeID` semantics, whether the server serialises requests per session (a long poll could delay commands), and the `-29999` timeout behaviour. Event attribution is as conservative as polling attribution: an event arriving before the HTTP response of its own command is published without a cause. Please report logs (`custom_components.enet: debug`) if you see deviations.

### Outgoing commands vs. incoming state changes

Commands and their results (event or poll) are logged separately:

```text
INFO  Outgoing eNet command: entity=light.light_room_a name='Light Room A' action=turn_off previous_state=on requested_state=off device_function_uid=b9ec1015-... context_id=01J... user_id=3f2a... parent_id=None
INFO  Confirmed eNet state change: entity=light.light_room_a name='Light Room A' previous_state=on new_state=off context_id=01J... user_id=3f2a... parent_id=None confirmation_delay_ms=5800
INFO  Unsolicited eNet state change: entity=light.light_room_a name='Light Room A' previous_state=off new_state=on origin=unknown
WARNING eNet command confirmation timed out: entity=light.light_room_a name='Light Room A' requested_state=off context_id=01J...
WARNING eNet command failed: entity=... error=...
```

* **Outgoing command** – Home Assistant asked the eNet server to change a device. The state is *not* changed optimistically; it only changes once an event or poll shows the device in the new state.
* **Confirmed state change** – an event or poll observed exactly the state requested by one pending command. The state change keeps that command's context.
* **Unsolicited state change** – the state changed and no pending command matches it. It is published without a cause. This does *not* prove that something outside Home Assistant did it; it only means Home Assistant could not tie it to one of its own commands.
* **Ambiguous / unattributed state change** – several pending commands with different contexts match the observation (for example two users sending the same command, or an OFF/ON/OFF sequence with overlapping brightness targets), or the matching request had not been accepted by the server yet when the poll ran. The change is published with a fresh context and the candidates are listed in the log.
* **Failed / cancelled** – the request was rejected or cancelled; its context is discarded and never applied to later changes.
* **Timed out** – the requested state was not observed in time (45 seconds for lights, switches and dimmers, 90 seconds for covers, which need time to travel). Pending commands are checked when the next command or poll runs, not by a timer, so the warning appears at the next poll. At most 10 commands are tracked per entity; discarded ones are logged.

Known limitations: an event arriving before the HTTP response of its own command is published without a cause; physical changes, the eNet app and native eNet automations are never attributed; overlapping identical commands from different contexts stay unattributed; pending commands expire only when the next poll or command is evaluated. Polling-based attribution is an **inference**, not proof. The eNet protocol offers no correlation ID, so a poll showing the requested state cannot prove that the command caused it. Ambiguous cases are left unattributed on purpose: a missing cause is preferred over a wrong one. Intermediate positions of a moving dimmer are published without a cause, but the pending command is kept so the final state is attributed (for covers see the next section).

### Cover movement states (`opening` / `closing`)

Covers report `opening` and `closing` while they travel, so a movement between two partially open positions (for example 55 % to 80 %) appears in the native Activity/Logbook instead of only changing the `current_position` attribute.

**The direction is inferred, not reported.** The eNet server sends no direction, stop or "movement finished" information, only the current position. The integration derives the direction from consecutive position-changing push events (observed on real hardware about every 4.3 s while a blind travels):

* Only push events start a movement. A command alone never does, a poll never does, and no position is ever invented. A movement from a fully closed or fully open position is detected the same way.
* The movement ends immediately when the cover reaches 0 % or 100 % or the target of an unambiguously confirmed command.
* **A cover stopped at a partial position is detected with a delay.** If no position change arrives for 10 seconds, the integration does one confirming read. If that read shows further movement, the cover keeps moving; otherwise the state returns to `open`. This is the only extra request and it only happens after an observed movement, so an idle cover causes no additional traffic, and the 5-minute resync and polling fallback are unchanged. Duplicate values do not extend the 10 seconds.
* A direction reversal switches between `opening` and `closing`. No movement is reported for longer than 90 seconds, whatever events arrive. The 90 seconds count from the first detected movement, also across reversals; further events of the same continuous activity do not start a new movement until the position has been quiet for 10 seconds. A failed or unusable confirming read, a confirming read answered in a different event session (the answer is discarded unused), an unhealthy or recovered event stream, a re-login and removing the entity also clear the movement immediately, so a missed event cannot leave a cover in `opening` or `closing`.
* A cover that is moved by a wall switch or the eNet app shows the same states.

**Attribution** stays conservative. The `opening`/`closing` entry carries the context of a Home Assistant command only if exactly one accepted command, issued while the cover was not already moving, matches the direction. Direction alone is not proof of causality: movements without sufficient evidence, reversals, movements with several or later conflicting commands and the inferred end of a movement (no confirming event) are published without a cause, and commands that did not confirm an ended movement are forgotten. When the cover reaches a command's target, the final state keeps the existing confirmation behaviour (the command's context).

**Known limitation:** a short movement that produces only a single target-confirmation event (or jumps straight to an end position) may never show `opening`/`closing`. This is intended: optimistic movement states are not used.

**Compatibility change:** the cover no longer advertises the *stop* feature, and the Stop button disappears from dashboards. It never worked, because eNet has no stop command. The Logbook shows state changes only, so a stop at a partial position appears as `open` shortly after the movement ended. Enable `custom_components.enet: debug` to see the function types of each blind channel at startup (type IDs only) and the movement decisions.

### Context ID, user ID and parent ID

Every Home Assistant action carries a context:

* `context_id` – unique ID of this action; the same ID appears on the resulting `state_changed` event and in the Logbook. A context ID alone does not tell you *who* acted; it only identifies the action.
* `user_id` – set when a logged-in user (dashboard, app, API token) caused the action. Look it up under *Settings → People / Users*.
* `parent_id` – set when the action was triggered by another one, e.g. an automation or script run. Find the parent's `context_id` in the log or Logbook of the automation/script.

If `user_id` and `parent_id` are both `None`, Home Assistant could not tell the origin (for example a service call from a Python script without context).

### Investigating unexpected switching

1. Find the time of the unexpected change in the Home Assistant Activity/Logbook.
2. Look for an `Outgoing eNet command` shortly before the `Confirmed eNet state change` in the system log (*Settings → System → Logs*). The Logbook entry for the state change shows the same context, so the Logbook text ("triggered by user/automation/script ...") and the `context_id`/`user_id`/`parent_id` in the log describe the same action.
3. If the log only shows `Unsolicited eNet state change` (and no outgoing command), the change most likely came from outside Home Assistant, and the Logbook will say "No cause was recorded". This is expected: wall switches, the eNet app and native eNet automations are invisible to Home Assistant, which only learns the new state by events or polling. It is not proof, though: a command that timed out or could not be matched looks the same.
4. If there is an outgoing command with `user_id=None` and a `parent_id`, follow the `parent_id` to the automation or script run that triggered it.

Because confirmation happens on the next event or poll (polling: lights 30 s, covers 15 s by default in Home Assistant), the state change may be recorded some seconds after the command (see `confirmation_delay_ms`). The original context is kept until then. If a device ends up in a state different from the requested one (for example somebody dimmed it differently meanwhile), the change is reported as unsolicited rather than guessed and the pending command is discarded.

### Running the tests

```bash
pip install -r requirements_test.txt
pytest
```

The tests use the real Home Assistant, Recorder and Logbook components and were run against Home Assistant 2024.1.2 (the declared minimum) and 2026.2.3. On 2024.1 the Recorder tests additionally need `psutil-home-assistant` and `fnv-hash-fast`.

## References

* [eNet Smart Home Documentation](https://www.enet-smarthome.com/de/ueber-enet/)
* [Home Assistant Developer Docs](https://developers.home-assistant.io/)
* Based on [enet-homeassistant](https://github.com/mnordseth/enet-homeassistant)
