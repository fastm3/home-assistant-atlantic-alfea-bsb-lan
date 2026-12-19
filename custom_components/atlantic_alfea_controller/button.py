"""Control buttons for Atlantic Alfea BSB-LAN."""

from __future__ import annotations

import asyncio
from datetime import datetime

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .clock import async_sync_pac_clock, clock_expected, clock_is_writable, clock_source_ids, clock_write_state
from .const import CONF_DHW_NOMINAL_SETPOINT, CONF_DHW_PUSH, CONF_DHW_TEMPERATURE, DOMAIN
from .helpers import (
    MODE_CONFIRM_TIMEOUT_SECONDS,
    async_select_option,
    async_write_circuit_mode_confirmed,
    source_entity,
    state_float,
    track_entities,
)
from .polling import async_poll_parameters
from .weekly_programs import PROGRAMS


_OVERRIDE = {
    1: ("override_c1", 701, 8741),
    2: ("override_c2", 1001, 8771),
}


_DHW_PUSH_PARAMETER = 5072
_DHW_PUSH_REFRESH_SECONDS = 3.0
_DHW_PUSH_TEMPERATURE_PARAMETERS = (8830, 1610)  # température du ballon, consigne confort
# Nom donné par la découverte automatique BSB-LAN, si la recherche par numéro échoue
_DHW_PUSH_DEFAULT_ENTITY = "select.bsb_lan_00_22_dhw_storage_tank_5072_dhw_push"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up clock and native-override control buttons."""
    entities: list[ButtonEntity] = [
        AlfeaRefreshWeeklyProgramsButton(hass, entry),
        AlfeaForceEcsCycleButton(hass, entry),
    ]

    if clock_expected(hass, entry):
        entities.append(AlfeaSyncClockButton(hass, entry))

    # Only expose a cancel button when BSB-LAN discovered the native override
    # parameter as a writable select entity. The validated bus command for
    # cancelling an override is value 1 on 701 (CC1) / 1001 (CC2).
    for circuit, (key, parameter, _effective_parameter) in _OVERRIDE.items():
        entity_id = source_entity(hass, entry, key, parameter)
        if entity_id and entity_id.startswith("select."):
            entities.append(AlfeaCancelOverrideButton(hass, entry, circuit))

    if entities:
        async_add_entities(entities)


class AlfeaRefreshWeeklyProgramsButton(ButtonEntity):
    """Explicit read-only refresh of the PAC's three native weekly schedules."""

    _attr_has_entity_name = True
    _attr_name = "Programmes natifs - Actualiser"
    _attr_icon = "mdi:calendar-refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_refresh_weekly_programs"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    def _importer(self):
        return self.hass.data.get(DOMAIN, {}).get("weekly_programs", {}).get(self._entry.entry_id)

    @property
    def available(self) -> bool:
        importer = self._importer()
        return importer is not None and importer.configured

    async def async_press(self) -> None:
        importer = self._importer()
        if importer is None or not importer.configured:
            raise HomeAssistantError("Configurer l'adresse BSB-LAN JSON dans les options.")
        errors = await importer.async_refresh_all()
        if errors:
            details = "; ".join(f"{PROGRAMS[key][0]} : {error}" for key, error in errors.items())
            raise HomeAssistantError(f"Importation partielle des programmes : {details}")


class AlfeaForceEcsCycleButton(ButtonEntity):
    """Start a forced DHW charge (BSB 5072 « DHW push »).

    The controller resets 5072 to 0 by itself at the end of the charge.
    """

    _attr_has_entity_name = True
    _attr_name = "Forçage cycle ECS"
    _attr_icon = "mdi:flash"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_force_ecs_cycle"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    def _source_id(self) -> str:
        entity_id = source_entity(self.hass, self._entry, CONF_DHW_PUSH, _DHW_PUSH_PARAMETER)
        if entity_id and entity_id.startswith("select."):
            return entity_id
        return _DHW_PUSH_DEFAULT_ENTITY

    @property
    def available(self) -> bool:
        """Return whether the BSB-LAN select can receive the command.

        ``unknown`` is accepted: the select stays in that state after a restart
        until BSB-LAN publishes 5072, but it already takes commands.
        """
        state = self.hass.states.get(self._source_id())
        return state is not None and state.state != STATE_UNAVAILABLE

    def _push_option(self, entity_id: str) -> str:
        """Return the select option that corresponds to BSB value 1."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state == STATE_UNAVAILABLE:
            raise HomeAssistantError(
                f"Forçage ECS impossible : l’entité BSB-LAN {entity_id} (paramètre 5072) "
                "est introuvable ou indisponible."
            )
        options = state.attributes.get("options") or []
        for option in options:
            text = str(option).strip()
            if text == "1" or text.startswith("1 -"):
                return str(option)
        raise HomeAssistantError(
            f"Forçage ECS impossible : l’option BSB 1 n’est pas disponible sur "
            f"{entity_id}. Options reçues : {options!r}."
        )

    def _already_hot(self) -> tuple[float, float] | None:
        """Return (tank temperature, comfort setpoint) when the tank is already hot."""
        temperature = state_float(
            self.hass, source_entity(self.hass, self._entry, CONF_DHW_TEMPERATURE, 8830)
        )
        setpoint = state_float(
            self.hass, source_entity(self.hass, self._entry, CONF_DHW_NOMINAL_SETPOINT, 1610)
        )
        if temperature is None or setpoint is None or temperature < setpoint:
            return None
        return temperature, setpoint

    async def _async_skip_if_hot(self) -> bool:
        """Skip the push, with a plain notification, when the tank is already hot.

        Seen on 2026-12-19 (49.1 °C for 48 °C): the controller accepts 5072 = 1
        then goes back to 0 within a second, without any charge. This is not a
        failure: raising would show « Échec de l'exécution » in Home Assistant.
        """
        notification_id = f"{self._attr_unique_id}_hot"
        if self._already_hot() is None:
            persistent_notification.async_dismiss(self.hass, notification_id)
            return False
        # La consigne est rarement republiée : relire avant de refuser.
        await async_poll_parameters(self.hass, _DHW_PUSH_TEMPERATURE_PARAMETERS)
        await asyncio.sleep(_DHW_PUSH_REFRESH_SECONDS)
        hot = self._already_hot()
        if hot is None:
            persistent_notification.async_dismiss(self.hass, notification_id)
            return False
        temperature, setpoint = (f"{value:.1f}".replace(".", ",") for value in hot)
        persistent_notification.async_create(
            self.hass,
            f"Non exécuté : le ballon est déjà à la température confort "
            f"({temperature} °C pour une consigne de {setpoint} °C).",
            title="Forçage cycle ECS",
            notification_id=notification_id,
        )
        return True

    async def async_press(self) -> None:
        """Write 5072 = 1 through the BSB-LAN select and wait for the read-back.

        BSB-LAN can receive an MQTT command without applying it (seen on
        2026-12-19): without confirmation, the value is sent again over HTTP.
        """
        entity_id = self._source_id()
        option = self._push_option(entity_id)
        if await self._async_skip_if_hot():
            return
        if self.hass.states.get(entity_id).state == option:
            # « 1 » peut dater de la charge précédente et confirmerait à tort l'écriture.
            await async_poll_parameters(self.hass, (_DHW_PUSH_PARAMETER,))
            await asyncio.sleep(_DHW_PUSH_REFRESH_SECONDS)
        try:
            confirmed = await async_write_circuit_mode_confirmed(
                self.hass, self._entry, entity_id, option,
                parameter=_DHW_PUSH_PARAMETER, exact=True,
            )
        except Exception as err:
            raise HomeAssistantError(f"Forçage ECS impossible : {err}") from err
        if not confirmed:
            raise HomeAssistantError(
                "Forçage ECS : la PAC n’a pas confirmé la commande (5072 = 1) après "
                f"{MODE_CONFIRM_TIMEOUT_SECONDS:.0f} secondes."
            )

    async def async_added_to_hass(self) -> None:
        """Track the BSB select so availability stays current."""
        self.async_on_remove(
            track_entities(self.hass, [self._source_id()], self.async_write_ha_state)
        )


class AlfeaSyncClockButton(ButtonEntity):
    """Synchronize the heat-pump clock with Home Assistant local time."""

    _attr_has_entity_name = True
    _attr_name = "Horloge PAC - Synchroniser"
    _attr_icon = "mdi:clock-sync-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        self._last_sync: datetime | None = None
        self._last_result: str | None = None
        self._attr_unique_id = f"{entry.entry_id}_sync_pac_clock"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def available(self) -> bool:
        """Return whether a write of the clock parameter can be attempted."""
        return clock_is_writable(self.hass, self._entry)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Expose the last synchronization attempt (method, outcome)."""
        attributes: dict[str, str] = {}
        if self._last_sync is not None:
            attributes["derniere_synchronisation"] = self._last_sync.isoformat()
        state = clock_write_state(self.hass, self._entry)
        if state:
            attributes.update({k: str(v) for k, v in state.items()})
        elif self._last_result is not None:
            attributes["resultat"] = self._last_result
        return attributes or None

    async def async_press(self) -> None:
        """Write Home Assistant local date/time to BSB parameter 0."""
        try:
            self._last_sync = await async_sync_pac_clock(self.hass, self._entry)
        except HomeAssistantError:
            self._last_result = "échec"
            self.async_write_ha_state()
            raise
        except Exception as err:  # Defensive conversion to a user-visible HA error.
            self._last_result = "échec"
            self.async_write_ha_state()
            raise HomeAssistantError(
                f"La synchronisation de l’horloge PAC a échoué : {err}"
            ) from err

        self._last_result = (clock_write_state(self.hass, self._entry) or {}).get("resultat", "commande envoyée")
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Track source availability so the button state stays current."""
        self.async_on_remove(
            track_entities(
                self.hass,
                list(clock_source_ids(self.hass, self._entry)),
                self.async_write_ha_state,
            )
        )


class AlfeaCancelOverrideButton(ButtonEntity):
    """Cancel the native temporary override for one hydraulic circuit."""

    _attr_has_entity_name = True
    _attr_entity_category = None
    _attr_icon = "mdi:timer-remove-outline"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, circuit: int) -> None:
        self.hass = hass
        self._entry = entry
        self._circuit = circuit
        self._attr_name = f"C{circuit} - Annuler dérogation"
        self._attr_unique_id = f"{entry.entry_id}_cancel_override_circuit_{circuit}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    def _source_id(self) -> str | None:
        key, parameter, _effective_parameter = _OVERRIDE[self._circuit]
        return source_entity(self.hass, self._entry, key, parameter)

    @property
    def available(self) -> bool:
        """Return whether the native override parameter is writable."""
        entity_id = self._source_id()
        if not entity_id or not entity_id.startswith("select."):
            return False
        state = self.hass.states.get(entity_id)
        return bool(
            state
            and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        )

    def _normal_program_option(self) -> str:
        """Return the select option that corresponds to BSB value 1."""
        entity_id = self._source_id()
        if not entity_id:
            raise HomeAssistantError(
                f"Paramètre de dérogation du circuit {self._circuit} introuvable."
            )

        state = self.hass.states.get(entity_id)
        if state is None:
            raise HomeAssistantError(
                f"Entité BSB de dérogation du circuit {self._circuit} indisponible."
            )

        options = state.attributes.get("options") or []
        for option in options:
            text = str(option).strip()
            if text == "1" or text.startswith("1 -"):
                return str(option)

        raise HomeAssistantError(
            f"L’option BSB 1 permettant d’annuler la dérogation n’est pas "
            f"disponible sur {entity_id}. Options reçues : {options!r}."
        )

    async def async_press(self) -> None:
        """Return 701/1001 to value 1, restoring the PAC's normal program."""
        entity_id = self._source_id()
        if not entity_id or not entity_id.startswith("select."):
            raise HomeAssistantError(
                f"Le paramètre de dérogation du circuit {self._circuit} "
                "n’est pas disponible comme commande BSB-LAN modifiable."
            )

        option = self._normal_program_option()
        try:
            await async_select_option(self.hass, entity_id, option)
        except Exception as err:
            raise HomeAssistantError(
                f"Impossible d’annuler la dérogation du circuit {self._circuit} : {err}"
            ) from err

        # Ask BSB-LAN for an immediate confirmation of both the override state
        # and the resulting effective room setpoint.
        _key, parameter, effective_parameter = _OVERRIDE[self._circuit]
        await async_poll_parameters(self.hass, (parameter, effective_parameter))

    async def async_added_to_hass(self) -> None:
        """Track the BSB override source so availability stays current."""
        entity_id = self._source_id()
        if entity_id:
            self.async_on_remove(
                track_entities(self.hass, [entity_id], self.async_write_ha_state)
            )
