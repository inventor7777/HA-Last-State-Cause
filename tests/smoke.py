"""Run with Home Assistant 2026.12 installed. Uses a temporary config and database."""

import asyncio
import logging
import socket
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from homeassistant import bootstrap, loader
from homeassistant.components.automation import (
    EVENT_AUTOMATION_TRIGGERED,
    automations_with_entity,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.script import EVENT_SCRIPT_STARTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry, condition, entity_registry, translation

DOMAIN = "last_state_cause"
KEY = f"{DOMAIN}.matches"
ENTITY = "input_boolean.subject"
RELATED_ONLY = "input_boolean.related_only"
USER_ID = "a" * 32


async def make_condition(
    hass, *causes, comparison="is", entity=ENTITY, target=None, **filters
):
    target = target or {"entity_id": entity}
    config = await condition.async_validate_condition_config(
        hass,
        {
            "condition": KEY,
            "target": target,
            "options": {
                "causes": list(causes),
                "comparison": comparison,
                **filters,
            },
        },
    )
    return await condition.async_from_config(hass, config)


async def check(config_dir):
    custom = Path(config_dir, "custom_components")
    custom.mkdir()
    source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    (custom / DOMAIN).symlink_to(source, target_is_directory=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    hass = HomeAssistant(config_dir)
    loader.async_setup(hass)
    configured = await bootstrap.async_from_config_dict(
        {
            "http": {"server_host": "127.0.0.1", "server_port": port},
            "logbook": {},
            "recorder": {"commit_interval": 30},
            "script": {},
            "input_boolean": {
                "subject": {},
                "matched": {},
                "related_only": {},
                "history_subject": {},
            },
        },
        hass,
    )
    await hass.async_start()
    try:
        assert configured is hass, "Home Assistant bootstrap failed"
        assert "logbook" in hass.config.components, "Logbook failed to initialize"
        await get_instance(hass).async_block_till_done()
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert flow["type"] == "form", flow
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()
        assert result["result"].state is ConfigEntryState.LOADED
        assert not result["result"].runtime_data._unsubscribes
        duplicate = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert duplicate["type"] == "abort"

        editor = (await condition.async_get_all_descriptions(hass))[KEY]
        assert editor["target"]["entity"]
        assert "entity_id" not in editor["fields"]
        assert editor["fields"]["comparison"]["selector"]["select"]["mode"] == "list"
        cause_selector = editor["fields"]["causes"]["selector"]["select"]
        assert cause_selector["multiple"] and len(cause_selector["options"]) == 8
        action_field = editor["fields"]["to_states"]
        assert action_field["context"]["filter_target"] == "target"
        assert action_field["selector"]["state"]["multiple"]
        for field, domain in (("people", "person"), ("automations", "automation")):
            selector = editor["fields"][field]["selector"]["entity"]
            assert selector["multiple"] and selector["filter"][0]["domain"] == [domain]
        strings = await translation.async_get_translations(
            hass, "en", "conditions", [DOMAIN]
        )
        assert (
            strings[f"component.{DOMAIN}.conditions.matches.name"] == "Last state cause"
        )

        hass.states.async_set("person.tester", "home", {"user_id": USER_ID})
        auto = await make_condition(hass, "automation")
        not_auto = await make_condition(hass, "automation", comparison="is_not")
        user = await make_condition(hass, "user")
        person = await make_condition(hass, "user", people=["person.tester"])
        not_person = await make_condition(
            hass, "user", comparison="is_not", people=["person.tester"]
        )
        manual_on = await make_condition(hass, "user", to_states=["on"])
        not_manual_on = await make_condition(
            hass, "user", comparison="is_not", to_states=["on"]
        )
        other_auto = await make_condition(
            hass, "automation", automations=["automation.some_other_run"]
        )
        neither = await make_condition(
            hass,
            "user",
            "automation",
            comparison="is_not",
            people=["person.tester"],
            automations=["automation.test"],
        )
        script = await make_condition(hass, "script")
        integration = await make_condition(hass, "integration")
        other = await make_condition(hass, "other")
        state_change = await make_condition(hass, "state_change")
        action = await make_condition(hass, "action")
        unattributed = await make_condition(hass, "unattributed")
        missing = await make_condition(
            hass, "automation", comparison="is_not", entity="switch.missing"
        )
        conditions = [
            auto,
            not_auto,
            user,
            person,
            not_person,
            manual_on,
            not_manual_on,
            other_auto,
            neither,
            script,
            integration,
            other,
            state_change,
            action,
            unattributed,
            missing,
        ]
        try:
            assert not any(item.async_check() for item in conditions)

            Path(config_dir, "configuration.yaml").write_text(
                yaml.safe_dump(
                    {
                        "automation": [
                            {
                                "id": "last_state_cause_smoke",
                                "alias": "Last State Cause Smoke",
                                "triggers": [
                                    {
                                        "trigger": "state",
                                        "entity_id": ENTITY,
                                        "to": "on",
                                    }
                                ],
                                "conditions": [
                                    {
                                        "condition": KEY,
                                        "target": {"entity_id": ENTITY},
                                        "options": {
                                            "causes": ["automation", "user"],
                                            "automations": ["automation.test"],
                                            "people": ["person.tester"],
                                        },
                                    }
                                ],
                                "actions": [
                                    {
                                        "action": "input_boolean.turn_on",
                                        "target": {
                                            "entity_id": "input_boolean.matched"
                                        },
                                    }
                                ],
                            },
                            {
                                "id": "last_state_cause_related",
                                "alias": "Last State Cause Related",
                                "triggers": [
                                    {
                                        "trigger": "event",
                                        "event_type": "last_state_cause_related_request",
                                    }
                                ],
                                "conditions": [
                                    {
                                        "condition": KEY,
                                        "target": {"entity_id": RELATED_ONLY},
                                        "options": {"causes": ["user"]},
                                    }
                                ],
                                "actions": [{"event": "last_state_cause_related_pass"}],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            await hass.services.async_call("automation", "reload", blocking=True)
            await hass.async_block_till_done()
            smoke = "automation.last_state_cause_smoke"
            assert hass.states.is_state(smoke, "on"), hass.states.get(smoke)
            assert automations_with_entity(hass, RELATED_ONLY) == [
                "automation.last_state_cause_related"
            ]

            parent = Context(user_id=USER_ID)
            hass.bus.async_fire(
                EVENT_CALL_SERVICE,
                {"domain": "automation", "service": "trigger"},
                context=parent,
            )
            context = Context(parent_id=parent.id)
            hass.bus.async_fire(
                EVENT_AUTOMATION_TRIGGERED,
                {"name": "Test automation", "entity_id": "automation.test"},
                context=context,
            )
            hass.states.async_set(ENTITY, "on", context=context)
            assert auto.async_check()
            assert not not_auto.async_check()
            assert not user.async_check()
            assert not_person.async_check()
            assert not other_auto.async_check()
            assert not neither.async_check()
            await hass.async_block_till_done()
            assert hass.states.is_state("input_boolean.matched", "on"), (
                hass.states.get(smoke),
                hass.states.get("input_boolean.matched"),
            )

            hass.states.async_set(ENTITY, "on", {"changed_attribute": True})
            assert auto.async_check()
            history = await make_condition(
                hass, "automation", automations=["automation.test"], to_states=["on"]
            )
            assert history.async_check()
            history.async_unload()

            parent = Context(user_id=USER_ID)
            hass.bus.async_fire(
                EVENT_CALL_SERVICE,
                {"domain": "input_boolean", "service": "turn_off"},
                context=parent,
            )
            hass.states.async_set(ENTITY, "off", context=Context(parent_id=parent.id))
            assert user.async_check()
            assert person.async_check()
            assert not not_person.async_check()
            assert not neither.async_check()
            assert not_auto.async_check()
            assert not manual_on.async_check()
            assert not_manual_on.async_check()

            hass.states.async_set(ENTITY, "on", context=Context(user_id=USER_ID))
            assert manual_on.async_check()
            assert not not_manual_on.async_check()
            hass.states.async_set(ENTITY, "off", context=Context(user_id=USER_ID))

            context = Context()
            hass.bus.async_fire(
                EVENT_SCRIPT_STARTED,
                {"name": "Test script", "entity_id": "script.test"},
                context=context,
            )
            hass.states.async_set(ENTITY, "on", context=context)
            assert script.async_check()
            assert neither.async_check()

            hass.states.async_set(ENTITY, "off", context=Context(user_id="b" * 32))
            assert integration.async_check()

            context = Context()
            hass.states.async_set("switch.source", "off")
            hass.states.async_set("switch.source", "on", context=context)
            hass.states.async_set(ENTITY, "on", context=Context(parent_id=context.id))
            assert state_change.async_check()
            assert other.async_check()

            context = Context()
            hass.bus.async_fire(
                EVENT_CALL_SERVICE,
                {"domain": "input_boolean", "service": "turn_off"},
                context=context,
            )
            hass.states.async_set(ENTITY, "off", context=context)
            assert action.async_check()
            assert other.async_check()

            hass.states.async_set(ENTITY, "on")
            assert unattributed.async_check()
            assert other.async_check()

            target = "input_boolean.history_subject"
            parent_only = await make_condition(hass, "automation", entity=target)
            parent = Context()
            hass.bus.async_fire(
                EVENT_AUTOMATION_TRIGGERED,
                {"name": "Parent automation", "entity_id": "automation.parent"},
                context=parent,
            )
            hass.states.async_set(target, "on", context=Context(parent_id=parent.id))
            assert parent_only.async_check()
            parent_only.async_unload()

            historical_parent = await make_condition(
                hass, "automation", entity=target, automations=["automation.parent"]
            )
            conditions.append(historical_parent)
            assert historical_parent.async_check()

            area = area_registry.async_get(hass).async_create("Activity smoke")
            registry = entity_registry.async_get(hass)
            area_entity = registry.async_get_or_create(
                "switch", DOMAIN, "area_member"
            ).entity_id
            registry.async_update_entity(area_entity, area_id=area.id)
            hass.states.async_set(area_entity, "off")
            all_auto = await make_condition(
                hass, "automation", target={"entity_id": [ENTITY, target]}
            )
            none_auto = await make_condition(
                hass,
                "automation",
                comparison="is_not",
                target={"entity_id": [ENTITY, target]},
            )
            area_auto = await make_condition(
                hass,
                "automation",
                target={
                    "area_id": area.id,
                    "entity_id": ENTITY,
                    "exclude": {"entity_id": ENTITY},
                },
            )
            conditions.extend((all_auto, none_auto, area_auto))
            assert not all_auto.async_check()
            assert not none_auto.async_check()
            assert not area_auto.async_check()

            assert await hass.config_entries.async_reload(result["result"].entry_id)
            await hass.async_block_till_done()
            run = Context()
            hass.bus.async_fire(
                EVENT_AUTOMATION_TRIGGERED,
                {"name": "Reload automation", "entity_id": "automation.test"},
                context=run,
            )
            hass.states.async_set(ENTITY, "off", context=run)
            hass.states.async_set(target, "off", context=run)
            hass.states.async_set(area_entity, "on", context=run)
            assert auto.async_check()
            assert all_auto.async_check()
            assert not none_auto.async_check()
            assert area_auto.async_check()

            hass.states.async_set(ENTITY, "on")
            assert not all_auto.async_check()
            assert not none_auto.async_check()
            hass.states.async_set(target, "on")
            assert none_auto.async_check()

            child = "switch.child_context"
            hass.states.async_set(child, "off")
            live_child = await make_condition(hass, "state_change", entity=child)
            parent = Context()
            hass.states.async_set(area_entity, "off", context=parent)
            hass.states.async_set(child, "on", context=Context(parent_id=parent.id))
            assert live_child.async_check()
            live_child.async_unload()
            history_child = await make_condition(hass, "state_change", entity=child)
            conditions.append(history_child)
            assert history_child.async_check()
        finally:
            for item in conditions:
                item.async_unload()
    finally:
        await hass.async_stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    with TemporaryDirectory(prefix="last-state-cause-") as directory:
        asyncio.run(check(directory))
    print("Last State Cause smoke test passed")
