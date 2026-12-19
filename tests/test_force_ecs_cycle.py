"""Forçage cycle ECS: 5072 = 1 through the BSB-LAN select, no raw MQTT, no reset to 0."""
import ast
import asyncio
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "atlantic_alfea_controller"
DEFAULT = "select.bsb_lan_00_22_dhw_storage_tank_5072_dhw_push"
OPTIONS = ["0 - …", "1 - Recharging", "65535 - ---"]


class HAError(Exception):
    pass


def _load_button(source, calls, fail=False, confirmed=True, temps=None, refreshed=None):
    """Run the real class with stubbed Home Assistant helpers."""
    tree = ast.parse((ROOT / "button.py").read_text(encoding="utf-8"))
    body = [n for n in tree.body
            if (isinstance(n, ast.ClassDef) and n.name == "AlfeaForceEcsCycleButton")
            or (isinstance(n, ast.Assign) and n.targets[0].id.startswith("_DHW_PUSH"))]

    async def write(_hass, _entry, entity_id, option, *, parameter, exact):
        if fail:
            raise RuntimeError("MQTT absent")
        calls.append(("write", entity_id, option, parameter, exact))
        return confirmed

    async def sleep(seconds):
        calls.append(("sleep", seconds))

    temps = dict(temps or {})

    async def poll(_hass, parameters):
        calls.append(("poll", parameters))
        temps.update(refreshed or {})

    scope = {
        "ButtonEntity": object, "HomeAssistant": object, "ConfigEntry": object,
        "DeviceInfo": lambda **k: k, "DOMAIN": "d", "CONF_DHW_PUSH": "dhw_push",
        "STATE_UNAVAILABLE": "unavailable", "HomeAssistantError": HAError,
        "CONF_DHW_TEMPERATURE": "dhw_temperature", "CONF_DHW_NOMINAL_SETPOINT": "dhw_nominal_setpoint",
        "source_entity": lambda _h, _e, key, parameter: source if parameter == 5072 else parameter,
        "state_float": lambda _h, parameter: temps.get(parameter),
        "async_write_circuit_mode_confirmed": write, "async_poll_parameters": poll,
        "MODE_CONFIRM_TIMEOUT_SECONDS": 30.0, "asyncio": SimpleNamespace(sleep=sleep),
        "track_entities": None,
        "persistent_notification": SimpleNamespace(
            async_create=lambda _h, message, title, notification_id: calls.append(("notify", message)),
            async_dismiss=lambda _h, notification_id: None,
        ),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), "button.py", "exec"), scope)
    return scope["AlfeaForceEcsCycleButton"]


def _button(states, source=DEFAULT, fail=False, confirmed=True, temps=None, refreshed=None):
    calls = []
    hass = SimpleNamespace(states=states)
    return _load_button(source, calls, fail, confirmed, temps, refreshed)(hass, SimpleNamespace(entry_id="e")), calls


def _state(value="0 - …", options=OPTIONS):
    return SimpleNamespace(state=value, attributes={"options": options})


class ForceEcsCycleTest(unittest.TestCase):
    def test_press_writes_option_1_with_confirmation(self):
        button, calls = _button({DEFAULT: _state()})
        asyncio.run(button.async_press())
        self.assertEqual(calls, [("write", DEFAULT, "1 - Recharging", 5072, True)])

    def test_stale_1_is_read_again_before_writing(self):
        button, calls = _button({DEFAULT: _state("1 - Recharging")})
        asyncio.run(button.async_press())
        self.assertEqual([c[0] for c in calls], ["poll", "sleep", "write"])

    def test_unconfirmed_command_is_reported(self):
        button, _calls = _button({DEFAULT: _state()}, confirmed=False)
        with self.assertRaisesRegex(HAError, "pas confirmé"):
            asyncio.run(button.async_press())

    def test_hot_tank_is_skipped_with_a_notification(self):
        for temperature in (48.0, 49.1):
            button, calls = _button({DEFAULT: _state()}, temps={8830: temperature, 1610: 48.0})
            asyncio.run(button.async_press())  # une information, pas une erreur
            self.assertEqual(calls[:2], [("poll", (8830, 1610)), ("sleep", 3.0)])
            self.assertEqual([c[0] for c in calls], ["poll", "sleep", "notify"])
            self.assertRegex(calls[2][1], "Non exécuté .*déjà à la température confort .*48,0 °C")

    def test_cold_tank_or_unknown_temperature_is_written(self):
        for temps in ({8830: 44.6, 1610: 48.0}, {8830: 49.1}, {1610: 48.0}):
            button, calls = _button({DEFAULT: _state()}, temps=temps)
            asyncio.run(button.async_press())
            self.assertEqual([c[0] for c in calls], ["write"])

    def test_raised_setpoint_is_read_before_refusing(self):
        button, calls = _button({DEFAULT: _state()}, temps={8830: 49.1, 1610: 48.0}, refreshed={1610: 55.0})
        asyncio.run(button.async_press())
        self.assertEqual([c[0] for c in calls], ["poll", "sleep", "write"])

    def test_falls_back_to_default_select(self):
        for source in (None, "sensor.bsb_lan_00_22_dhw_storage_tank_5072_dhw_push"):
            button, calls = _button({DEFAULT: _state()}, source=source)
            asyncio.run(button.async_press())
            self.assertEqual(calls[0][1], DEFAULT)

    def test_clear_errors(self):
        for states in ({}, {DEFAULT: _state("unavailable")}, {DEFAULT: _state(options=["0 - …"])}):
            button, calls = _button(states)
            with self.assertRaises(HAError):
                asyncio.run(button.async_press())
            self.assertEqual(calls, [])
        button, calls = _button({DEFAULT: _state()}, fail=True)
        with self.assertRaisesRegex(HAError, "MQTT absent"):
            asyncio.run(button.async_press())
        self.assertEqual(calls, [])

    def test_availability(self):
        self.assertFalse(_button({})[0].available)
        self.assertFalse(_button({DEFAULT: _state("unavailable")})[0].available)
        self.assertTrue(_button({DEFAULT: _state("unknown")})[0].available)
        self.assertTrue(_button({DEFAULT: _state()})[0].available)

    def test_only_the_select_is_discovered(self):
        text = (ROOT / "parameters.py").read_text(encoding="utf-8")
        self.assertIn('ParameterSpec(CONF_DHW_PUSH, 5072, False, ("select",), GROUP_COMMANDS)', text)


class DhwPushStatusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "helpers.py").read_text(encoding="utf-8"))
        names = ("dhw_charge_requested", "split_bsb_status", "_BSB_STATUS_RE", "DHW_PUSH_CODES")
        body = [n for n in tree.body if getattr(n, "name", None) in names
                or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in names)]
        scope = {"re": re}
        exec(compile(ast.Module(body=body, type_ignores=[]), "helpers.py", "exec"), scope)
        cls.requested = staticmethod(scope["dhw_charge_requested"])

    def test_push_is_a_charge_request(self):
        for value in ("92 - Push, legionella setpoint", "93 - Push, nominal setpoint", "94 - Push, reduced setpoint"):
            self.assertIs(self.requested(value), True, value)

    def test_other_states_unchanged(self):
        self.assertIs(self.requested("96 - Charging, nominal setpoint "), True)
        for value in ("99 - Charged, nominal temperature", "17 - Overrun active"):
            self.assertIs(self.requested(value), False, value)
        self.assertIsNone(self.requested(None))


if __name__ == "__main__":
    unittest.main()
