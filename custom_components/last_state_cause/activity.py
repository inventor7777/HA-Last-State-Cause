"""Share live and historical Activity attribution across conditions."""

from asyncio import Future, Task, current_task, shield, timeout
from collections import Counter
from datetime import datetime
from logging import getLogger
from math import inf, nextafter
from typing import Any

from homeassistant.components.automation import EVENT_AUTOMATION_TRIGGERED
from homeassistant.components.logbook.const import (
    CONTEXT_ENTITY_ID,
    CONTEXT_EVENT_TYPE,
    CONTEXT_USER_ID,
)
from homeassistant.components.logbook.const import (
    DOMAIN as LOGBOOK_DOMAIN,
)
from homeassistant.components.logbook.helpers import (
    _is_state_filtered,
    async_filter_entities,
)
from homeassistant.components.logbook.models import (
    CONTEXT_ID_BIN_POS,
    CONTEXT_PARENT_ID_BIN_POS,
    TIME_FIRED_TS_POS,
    EventAsRow,
    async_event_to_row,
)
from homeassistant.components.logbook.processor import EventProcessor
from homeassistant.components.logbook.queries.common import (
    apply_states_filters,
    select_events_context_only,
    select_states_context_only,
)
from homeassistant.components.logbook.queries.entities import (
    states_select_for_entity_ids,
)
from homeassistant.components.recorder.db_schema import (
    EventData,
    Events,
    EventTypes,
    States,
)
from homeassistant.components.script import EVENT_SCRIPT_STARTED
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.recorder import get_instance, session_scope
from homeassistant.util import dt as dt_util
from lru import LRU
from sqlalchemy import Row, or_, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

ActivityRow = dict[str, Any]
HISTORY_TIMEOUT = 10
_LOGGER = getLogger(__name__)


class Activity:
    """Track only while conditions have targets, sharing one history seed per entity."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry["Activity"]) -> None:
        self.hass = hass
        self._entry = entry
        self._logbook = hass.data[LOGBOOK_DOMAIN]
        # shortcut: bounded live context cache, backfill missing parents from Recorder.
        self._contexts: LRU[str, Event] = LRU(2048)
        self._watched: Counter[str] = Counter()
        self.rows: dict[str, ActivityRow] = {}
        self._observed: dict[str, float] = {}
        self._seeds: dict[str, Task[None]] = {}
        self._commit: Future[None] | None = None
        self._unsubscribes: list[CALLBACK_TYPE] = []
        self._live = self._processor()

    def _processor(self) -> EventProcessor:
        processor = EventProcessor(
            self.hass, (), timestamp=True, include_entity_name=False
        )
        processor.switch_to_live()
        return processor

    @callback
    def async_update_watches(self, added: set[str], removed: set[str]) -> None:
        """Update watch counts for one condition."""
        for entity_id in removed:
            self._watched[entity_id] -= 1
            if self._watched[entity_id] == 0:
                del self._watched[entity_id]
                self.rows.pop(entity_id, None)
                self._observed.pop(entity_id, None)
                if task := self._seeds.pop(entity_id, None):
                    task.cancel()
        for entity_id in added:
            self._watched[entity_id] += 1
            if self._watched[entity_id] == 1:
                self._async_start_seed(entity_id)
        if self._watched and not self._unsubscribes:
            self._unsubscribes.extend(
                self.hass.bus.async_listen(event_type, self._async_event)
                for event_type in {
                    EVENT_STATE_CHANGED,
                    EVENT_CALL_SERVICE,
                    EVENT_AUTOMATION_TRIGGERED,
                    EVENT_SCRIPT_STARTED,
                    *self._logbook.external_events,
                }
            )
        elif not self._watched:
            self.async_close()

    @callback
    def async_close(self) -> None:
        """Stop observing the bus."""
        for unsubscribe in self._unsubscribes:
            unsubscribe()
        self._unsubscribes.clear()
        self._contexts.clear()

    def seed_tasks(self, entity_ids: set[str]) -> list[Task[None]]:
        """Return shared in-flight seeds for these targets."""
        return [
            task for entity_id in entity_ids if (task := self._seeds.get(entity_id))
        ]

    @callback
    def _async_event(self, event: Event) -> None:
        """Cache raw origins and format only watched, significant transitions."""
        if event.event_type == EVENT_STATE_CHANGED:
            old, new = event.data["old_state"], event.data["new_state"]
            if old is None or new is None or _is_state_filtered(new, old):
                return
        if event.context.id not in self._contexts:
            self._contexts[event.context.id] = event
        if event.event_type != EVENT_STATE_CHANGED:
            return
        entity_id = new.entity_id
        if entity_id not in self._watched or not self._allows(entity_id):
            return
        self._observed[entity_id] = new.last_updated_timestamp
        if row := self._async_format_event(event):
            self.rows[entity_id] = row
        else:
            self.rows.pop(entity_id, None)
            self._async_start_seed(entity_id)

    @callback
    def async_format_transition(self, old: State, new: State) -> ActivityRow | None:
        """Format a state trigger that runs before our event listener."""
        if _is_state_filtered(new, old) or not self._allows(new.entity_id):
            return None
        origin = new.context.origin_event
        if (
            origin is None
            or origin.event_type != EVENT_STATE_CHANGED
            or origin.data["new_state"] is not new
        ):
            origin = Event(
                EVENT_STATE_CHANGED,
                {"entity_id": new.entity_id, "old_state": old, "new_state": new},
                context=new.context,
                time_fired_timestamp=new.last_updated_timestamp,
            )
        return self._async_format_event(origin)

    @callback
    def _async_format_event(self, event: Event) -> ActivityRow | None:
        row = async_event_to_row(event)
        context = event.context
        own = self._contexts.get(context.id)
        if own is None or own is event:
            own = context.origin_event or own
        parent = self._contexts.get(context.parent_id) if context.parent_id else None
        origins: dict[bytes, EventAsRow | Row] = {}
        for source in (own, parent):
            if source is None or (
                source.event_type == EVENT_STATE_CHANGED
                and source.data["new_state"] is None
            ):
                continue
            candidate = async_event_to_row(source)
            origins[candidate.context_id_bin] = candidate
        return self._format(self._live, row, origins)

    @staticmethod
    def _format(
        processor: EventProcessor,
        row: EventAsRow | Row,
        origins: dict[bytes, EventAsRow | Row],
    ) -> ActivityRow | None:
        """Use the same Logbook formatter and context precedence for both paths."""
        lookup = processor.logbook_run.context_lookup
        lookup.update(origins)
        lookup.setdefault(row[CONTEXT_ID_BIN_POS], row)
        try:
            entries = processor.humanify([row])
            if not entries:
                return None
            result = entries[0]
            if (
                (parent_id := row[CONTEXT_PARENT_ID_BIN_POS]) is not None
                and parent_id not in lookup
                and not any(
                    key in result
                    for key in (CONTEXT_USER_ID, CONTEXT_EVENT_TYPE, CONTEXT_ENTITY_ID)
                )
            ):
                return None
            return result
        finally:
            lookup.clear()
            processor.logbook_run.event_cache.clear()

    def _allows(self, entity_id: str) -> bool:
        return self._logbook.entity_filter is None or self._logbook.entity_filter(
            entity_id
        )

    @callback
    def _async_start_seed(self, entity_id: str) -> None:
        if (
            entity_id not in self._seeds
            and self._allows(entity_id)
            and async_filter_entities(self.hass, [entity_id])
        ):
            self._seeds[entity_id] = self._entry.async_create_background_task(
                self.hass,
                self._async_seed(entity_id),
                f"Read last Activity for {entity_id}",
                eager_start=False,
            )

    async def _async_seed(self, entity_id: str) -> None:
        initial = self._observed.get(entity_id, 0)
        try:
            recorder = get_instance(self.hass)
            if not await shield(recorder.async_db_ready):
                return
            async with timeout(HISTORY_TIMEOUT):
                if self._commit is None or self._commit.done():
                    self._commit = recorder.async_get_commit_future()
                if self._commit is not None:
                    await shield(self._commit)
                row = await recorder.async_add_executor_job(
                    self._latest, self._processor(), entity_id, dt_util.utcnow()
                )
                if row and row["when"] >= self._observed.get(entity_id, 0):
                    self.rows.setdefault(entity_id, row)
        except (TimeoutError, SQLAlchemyError) as err:
            _LOGGER.debug("Could not read Activity for %s: %s", entity_id, err)
        finally:
            if self._seeds.get(entity_id) is current_task():
                del self._seeds[entity_id]
                if (
                    entity_id not in self.rows
                    and self._observed.get(entity_id, 0) > initial
                ):
                    self._async_start_seed(entity_id)

    def _latest(
        self, processor: EventProcessor, entity_id: str, end: datetime
    ) -> ActivityRow | None:
        with session_scope(hass=self.hass, read_only=True) as session:
            metadata_id = (
                get_instance(self.hass)
                .states_meta_manager.get_many([entity_id], session, False)
                .get(entity_id)
            )
            if metadata_id is None:
                return None
            query = (
                states_select_for_entity_ids(0, end.timestamp(), (metadata_id,))
                .order_by(States.last_updated_ts.desc(), States.state_id.desc())
                .limit(1)
            )
            if (row := session.execute(query).first()) is None:
                return None
            origins: dict[bytes, EventAsRow | Row] = {}
            for context_id in (row[CONTEXT_ID_BIN_POS], row[CONTEXT_PARENT_ID_BIN_POS]):
                if (
                    context_id is not None
                    and (
                        origin := self._context_origin(
                            session, processor, context_id, row[TIME_FIRED_TS_POS]
                        )
                    )
                    is not None
                ):
                    origins[context_id] = origin
            return self._format(processor, row, origins)

    @staticmethod
    def _context_origin(
        session: Session, processor: EventProcessor, context_id: bytes, when: float
    ) -> Row | None:
        events = (
            select_events_context_only()
            .outerjoin(EventTypes, Events.event_type_id == EventTypes.event_type_id)
            .outerjoin(EventData, Events.data_id == EventData.data_id)
            .where(
                Events.context_id_bin == context_id,
                Events.time_fired_ts <= when,
                or_(
                    EventTypes.event_type.in_(
                        (EVENT_CALL_SERVICE, *processor.logbook_run.external_events)
                    ),
                    Events.context_user_id_bin.is_not(None),
                ),
            )
        )
        states = apply_states_filters(
            select_states_context_only(), 0, nextafter(when, inf)
        ).where(States.context_id_bin == context_id)
        return session.execute(
            union_all(events, states).order_by("time_fired_ts").limit(1)
        ).first()
