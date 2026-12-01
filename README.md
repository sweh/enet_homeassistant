# Home Assistant eNet Smart Home Integration

[Home Assistant](https://www.home-assistant.io/) integration for [eNet smart home](https://www.enet-smarthome.com/de/ueber-enet/) devices from Jung/Gira.

This integration allows you to control and monitor:
* Window coverings (blinds/jalousies)
* Lights and dimmers
* Light sensors
* Temperature sensors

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

## Troubleshooting

### Enable eNet logging

Add the `custom_components.enet` entry to your existing `logger:` configuration (do not add a second `logger:` key; merge it into the one you already have):

```yaml
logger:
  default: warning
  logs:
    custom_components.enet: info
```

At `info` you get one line per outgoing command and per state change. Routine polling, protocol payloads and unchanged states are only logged at `debug`; enable `custom_components.enet: debug` when you need to see the exact requests sent to the eNet server (credentials are never logged). Failures and timeouts are logged as `warning`.

### Outgoing commands vs. incoming state changes

eNet devices are polled, so a command and its result are logged separately:

```text
INFO  Outgoing eNet command: entity=light.light_room_a name='Light Room A' action=turn_off previous_state=on requested_state=off device_function_uid=b9ec1015-... context_id=01J... user_id=3f2a... parent_id=None
INFO  Confirmed eNet state change: entity=light.light_room_a name='Light Room A' previous_state=on new_state=off context_id=01J... user_id=3f2a... parent_id=None confirmation_delay_ms=5800
INFO  Unsolicited eNet state change: entity=light.light_room_a name='Light Room A' previous_state=off new_state=on origin=unknown
WARNING eNet command confirmation timed out: entity=light.light_room_a name='Light Room A' requested_state=off context_id=01J...
WARNING eNet command failed: entity=... error=...
```

* **Outgoing command** – Home Assistant asked the eNet server to change a device. The state is *not* changed optimistically; it only changes once a poll sees the device in the new state.
* **Confirmed state change** – a poll observed exactly the state requested by one pending command. The state change keeps that command's context.
* **Unsolicited state change** – the state changed and no pending command matches it. It is published without a cause. This does *not* prove that something outside Home Assistant did it; it only means Home Assistant could not tie it to one of its own commands.
* **Ambiguous / unattributed state change** – several pending commands with different contexts match the observation (for example two users sending the same command, or an OFF/ON/OFF sequence with overlapping brightness targets), or the matching request had not been accepted by the server yet when the poll ran. The change is published with a fresh context and the candidates are listed in the log.
* **Failed / cancelled** – the request was rejected or cancelled; its context is discarded and never applied to later changes.
* **Timed out** – the requested state was not observed in time (45 seconds for lights, switches and dimmers, 90 seconds for covers, which need time to travel). Pending commands are checked when the next command or poll runs, not by a timer, so the warning appears at the next poll. At most 10 commands are tracked per entity; discarded ones are logged.

Polling-based attribution is an **inference**, not proof. The eNet protocol offers no correlation ID, so a poll showing the requested state cannot prove that the command caused it. Ambiguous cases are left unattributed on purpose: a missing cause is preferred over a wrong one. Intermediate positions of a moving cover or dimmer are published without a cause, but the pending command is kept so the final state is attributed.

### Context ID, user ID and parent ID

Every Home Assistant action carries a context:

* `context_id` – unique ID of this action; the same ID appears on the resulting `state_changed` event and in the Logbook. A context ID alone does not tell you *who* acted; it only identifies the action.
* `user_id` – set when a logged-in user (dashboard, app, API token) caused the action. Look it up under *Settings → People / Users*.
* `parent_id` – set when the action was triggered by another one, e.g. an automation or script run. Find the parent's `context_id` in the log or Logbook of the automation/script.

If `user_id` and `parent_id` are both `None`, Home Assistant could not tell the origin (for example a service call from a Python script without context).

### Investigating unexpected switching

1. Find the time of the unexpected change in the Home Assistant Activity/Logbook.
2. Look for an `Outgoing eNet command` shortly before the `Confirmed eNet state change` in the system log (*Settings → System → Logs*). The Logbook entry for the state change shows the same context, so the Logbook text ("triggered by user/automation/script ...") and the `context_id`/`user_id`/`parent_id` in the log describe the same action.
3. If the log only shows `Unsolicited eNet state change` (and no outgoing command), the change most likely came from outside Home Assistant, and the Logbook will say "No cause was recorded". This is expected: wall switches, the eNet app and native eNet automations are invisible to Home Assistant, which only learns the new state by polling. It is not proof, though: a command that timed out or could not be matched looks the same.
4. If there is an outgoing command with `user_id=None` and a `parent_id`, follow the `parent_id` to the automation or script run that triggered it.

Because confirmation happens on the next poll (lights 30 s, covers 15 s by default in Home Assistant), the state change may be recorded some seconds after the command (see `confirmation_delay_ms`). The original context is kept until then. If a device ends up in a state different from the requested one (for example somebody dimmed it differently meanwhile), the change is reported as unsolicited rather than guessed and the pending command is discarded.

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
