"""Match the Activity cause of an entity's most recent state change."""

from asyncio import wait
from collections.abc import Mapping
from typing import Unpack

import probatio
from homeassistant.components.automation import EVENT_AUTOMATION_TRIGGERED
from homeassistant.components.logbook.const import (
    CONTEXT_DOMAIN,
    CONTEXT_ENTITY_ID,
    CONTEXT_EVENT_TYPE,
    CONTEXT_NAME,
    CONTEXT_STATE,
    CONTEXT_USER_ID,
    LOGBOOK_ENTRY_STATE,
)
from homeassistant.components.script import EVENT_SCRIPT_STARTED
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import (
    CONF_OPTIONS,
    CONF_TARGET,
    EVENT_CALL_SERVICE,
)
from homeassistant.core import CoreState, HomeAssistant, State, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.condition import (
    Condition,
    ConditionCheckParams,
    ConditionConfig,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.target import (
    TargetSelection,
    async_track_target_selector_state_change_event,
)
from homeassistant.helpers.typing import ConfigType

from . import DOMAIN
from .activity import HISTORY_TIMEOUT, Activity, ActivityRow

CAUSES = (
    "user",
    "automation",
    "script",
    "integration",
    "other",
    "state_change",
    "action",
    "unattributed",
)
SOURCE_DOMAINS = {"people": "person", "automations": "automation"}
SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_TARGET): cv.TARGET_FIELDS,
        probatio.Required(CONF_OPTIONS): {
            probatio.Required("comparison", default="is"): probatio.In(
                ("is", "is_not")
            ),
            probatio.Required("causes"): probatio.All(
                [probatio.In(CAUSES)], probatio.Length(min=1)
            ),
            probatio.Optional("to_states"): [str],
            probatio.Optional("people"): [cv.entity_id_or_uuid],
            probatio.Optional("automations"): [cv.entity_id_or_uuid],
        },
    }
)


def _cause(hass: HomeAssistant, row: ActivityRow) -> str:
    """Use the run-first precedence and person grouping from Activity."""
    event_type = row.get(CONTEXT_EVENT_TYPE)
    if event_type == EVENT_AUTOMATION_TRIGGERED:
        return "automation"
    if event_type == EVENT_SCRIPT_STARTED:
        return "script"
    if user_id := row.get(CONTEXT_USER_ID):
        if any(
            person.attributes.get("user_id") == user_id
            for person in hass.states.async_all("person")
        ):
            return "user"
        return "integration"
    if event_type == EVENT_CALL_SERVICE and row.get(CONTEXT_DOMAIN):
        return "action"
    if row.get(CONTEXT_STATE) and row.get(CONTEXT_ENTITY_ID):
        return "state_change"
    if row.get(CONTEXT_NAME):
        return "integration"
    return "unattributed"


class LastStateCauseCondition(Condition):
    """Check the last visible transition for a selected entity."""

    @classmethod
    async def async_validate_config(
        cls, hass: HomeAssistant, config: ConfigType
    ) -> ConfigType:
        config = SCHEMA(config)
        if not TargetSelection(config[CONF_TARGET]).has_any_target:
            raise probatio.Invalid("Select at least one target", path=[CONF_TARGET])
        options = config[CONF_OPTIONS]
        for field, domain in SOURCE_DOMAINS.items():
            if not (sources := options.get(field)):
                continue
            sources = er.async_validate_entity_ids(er.async_get(hass), sources)
            if any(not entity_id.startswith(f"{domain}.") for entity_id in sources):
                raise probatio.Invalid(
                    f"Select {domain} entities for this cause",
                    path=[CONF_OPTIONS, field],
                )
            options[field] = sources
        return config

    def __init__(self, hass: HomeAssistant, config: ConditionConfig) -> None:
        super().__init__(hass, config)
        assert config.options is not None and config.target is not None
        self._target = config.target
        self._comparison = config.options["comparison"]
        self._causes = frozenset(config.options["causes"])
        self._to_states = frozenset(config.options.get("to_states", []))
        self._people = config.options.get("people", [])
        self._automations = config.options.get("automations", [])
        self._entities: set[str] = set()
        self._activity: Activity | None = None
        self._unsubscribe_target = None
        self._unsubscribe_entries = None

    async def _async_setup(self) -> None:
        self._unsubscribe_entries = async_dispatcher_connect(
            self._hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._async_entry_changed
        )
        self._async_bind()
        self._unsubscribe_target = await async_track_target_selector_state_change_event(
            self._hass,
            self._target,
            lambda _: None,
            on_entities_update=self._async_entities_updated,
            primary_entities_only=False,
        )
        if (
            self._hass.state is CoreState.running
            and self._activity is not None
            and (tasks := self._activity.seed_tasks(self._entities))
        ):
            await wait(tasks, timeout=HISTORY_TIMEOUT)

    @callback
    def _async_entry_changed(
        self, change: ConfigEntryChange, entry: ConfigEntry
    ) -> None:
        if entry.domain == DOMAIN:
            self._async_bind()

    @callback
    def _async_bind(self) -> None:
        entries = self._hass.config_entries.async_loaded_entries(DOMAIN)
        activity = entries[0].runtime_data if entries else None
        if activity is self._activity:
            return
        if self._activity is not None:
            self._activity.async_update_watches(set(), self._entities)
        self._activity = activity
        if activity is not None:
            activity.async_update_watches(self._entities, set())

    @callback
    def _async_entities_updated(
        self, added: set[str], removed: set[str], states: Mapping[str, State | None]
    ) -> None:
        self._entities = set(states)
        if self._activity is not None:
            self._activity.async_update_watches(added, removed)

    def _async_unload(self) -> None:
        if self._unsubscribe_entries is not None:
            self._unsubscribe_entries()
        if self._unsubscribe_target is not None:
            self._unsubscribe_target()
        if self._activity is not None:
            self._activity.async_update_watches(set(), self._entities)

    def _async_check(self, **kwargs: Unpack[ConditionCheckParams]) -> bool:
        if self._activity is None or not self._entities:
            return False
        trigger = (kwargs.get("variables") or {}).get("trigger")
        return all(
            self._matches_entity(self._activity, entity_id, trigger)
            for entity_id in self._entities
        )

    def _matches_entity(
        self, activity: Activity, entity_id: str, trigger: object
    ) -> bool:
        if (current := self._hass.states.get(entity_id)) is None:
            return False
        row = activity.rows.get(entity_id)
        if (
            isinstance(trigger, Mapping)
            and (new := trigger.get("to_state")) is current
            and isinstance(old := trigger.get("from_state"), State)
            and old.state != new.state
            and (row is None or row["when"] < new.last_changed_timestamp)
        ):
            row = activity.async_format_transition(old, new)
        if row is None:
            return False
        cause = _cause(self._hass, row)
        matches = (
            not self._to_states or row[LOGBOOK_ENTRY_STATE] in self._to_states
        ) and (
            cause in self._causes
            or (
                "other" in self._causes
                and cause in ("state_change", "action", "unattributed")
            )
        )
        if matches and cause == "user" and self._people:
            user_ids = {
                person.attributes.get("user_id")
                if (person := self._hass.states.get(entity_id)) is not None
                else None
                for entity_id in self._people
            }
            matches = row[CONTEXT_USER_ID] in user_ids
            if not matches and None in user_ids:
                return False
        if matches and cause == "automation" and self._automations:
            if (entity_id := row.get(CONTEXT_ENTITY_ID)) is None:
                return False
            matches = entity_id in self._automations
        return matches == (self._comparison == "is")


async def async_get_conditions(hass: HomeAssistant) -> dict[str, type[Condition]]:
    """Register the condition with the automation editor."""
    return {"matches": LastStateCauseCondition}
