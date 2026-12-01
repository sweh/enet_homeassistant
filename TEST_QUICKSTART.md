# eNet Home Assistant Integration - Testing & Development

## ✅ Quick Start

### 1. Run Automated Tests (Fastest Way)
```bash
python3 test_integration.py
```
All 12 tests should pass ✓

### 2. Test with Mock eNet Server
```bash
# Terminal 1: Start mock server
python3 mock_enet_server.py
# Server runs on http://localhost:5000

# Terminal 2: Test client connection
python3 -c "
from custom_components.enet.enet import EnetClient
client = EnetClient('http://localhost:5000', 'admin', 'password')
client.simple_login()
devices = client.get_devices()
print(f'✓ Connected! Found {len(devices)} mock devices')
for d in devices:
    print(f'  - {d.name} ({d.device_type})')
"
```

### 3. Full Home Assistant Setup (Production Test)

See **[TESTING.md](TESTING.md)** for detailed instructions on:
- Installing Home Assistant (Docker/Native)
- Setting up with HACS
- Manual installation for development
- Debugging tips
- Performance testing

## 📁 Files Added

| File | Purpose |
|------|---------|
| `custom_components/enet/__init__.py` | Integration entry point |
| `custom_components/enet/config_flow.py` | Setup wizard |
| `custom_components/enet/cover.py` | Window covering (blind) support |
| `custom_components/enet/light.py` | Light/dimmer support |
| `custom_components/enet/sensor.py` | Sensor support (light, temp) |
| `custom_components/enet/enet.py` | eNet client library (incl. event stream) |
| `custom_components/enet/push.py` | Push (event) handling shared by all entities |
| `custom_components/enet/manifest.json` | HA integration metadata |
| `custom_components/enet/hacs.json` | HACS compatibility |
| `test_integration.py` | Automated validation tests |
| `mock_enet_server.py` | Mock server for dev testing |
| `TESTING.md` | Comprehensive testing guide |

## 🧪 What Gets Tested

### Automated Tests (`test_integration.py`)
```
✓ Manifest JSON validation
✓ HACS JSON validation
✓ All required files exist
✓ __init__.py structure
✓ Config flow structure
✓ Cover entity structure
✓ Light entity structure
✓ Sensor entity structure
✓ eNet client exists
✓ README updated
✓ Requirements updated
✓ HomeKit files removed
```

### Integration Features (Manual Testing)
- ✅ Config Flow UI
- ✅ Cover controls (open/close/position)
- ✅ Light controls (on/off/brightness)
- ✅ Sensor readings (illuminance, temperature)
- ⚠️ Push events (`requestEvents`): protocol-fixture tests only (stream health, re-login, resync, invalid events, Logbook attribution); event semantics for wall switches/app changes, echo vs. physical state and request serialisation are not verified on real hardware
- ⚠️ Energy sensor readings: covered by automated protocol-fixture tests (DVT_ES1M, DVT_ES1Z, DVT_ES4R) only; not verified on real Gira hardware
- ✅ Entity discovery
- ✅ State persistence

## 🐛 Debugging

### Check Integration Logs
```bash
# In Home Assistant UI:
# Settings → System → Logs → Search "enet"
```

### Enable Debug Mode
Add to Home Assistant `configuration.yaml`:
```yaml
logger:
  logs:
    custom_components.enet: debug
```

### Mock Server Response
```bash
# Terminal 2 while mock server is running:
curl -X POST http://localhost:5000/jsonrpc/management \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"getAccount","params":{},"id":"1"}'
```

## 📋 Supported Devices

| Type | Model | Channel Type | Entity |
|------|-------|--------------|--------|
| Blind Actuator | DVT_SJA1, etc | CT_1F03 | Cover |
| Dimmer | DVT_DA1M, etc | CT_1F02 | Light (brightness) |
| Switch | DVT_SJA1, etc | CT_1F01 | Light |
| Light Sensor | DVT_SF1S | CT_1F18 | Sensor (illuminance) |
| Temp Sensor | DVT_TADO | CT_TADO_* | Sensor (temperature) |
| Energy Sensor (protocol docs only, not hardware-tested) | DVT_ES1M (547100), DVT_ES1Z (547202), DVT_ES4R | CT_1F19 | Sensors: energy (default), power, reactive power, apparent power, voltage, current (disabled by default) |

## 🚀 Deployment

The integration is ready for deployment to HACS:

1. ✅ All files in place
2. ✅ manifest.json configured
3. ✅ hacs.json configured
4. ✅ Automated tests passing
5. ✅ Documentation complete

## 📚 References

- [Home Assistant Developer Docs](https://developers.home-assistant.io/)
- [HACS Development](https://hacs.xyz/)
- [PR #2](https://github.com/sweh/enet_homekit/pull/2)

---

**Next Steps:**
1. Run `python3 test_integration.py` ✓
2. Review `TESTING.md` for full setup options
3. Test with mock server or real Home Assistant instance
4. All set for production use! 🎉
