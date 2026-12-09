<p align="center"><img src="custom_components/last_state_cause/brand/icon.png"></p>
<h1 align="center">Last State Cause</h1>

A Home Assistant condition that checks what last triggered an action on an entity. 

<!-- ha-marketplace:exclude-start -->
## Setup

Requires Home Assistant 2026.12 or later. 

[![Add Last State Cause to Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=inventor7777&repository=HA-Last-State-Cause&category=integration)

For a manual installation, place `custom_components/last_state_cause` from this repository under your Home Assistant configuration directory. After install, restart Home Assistant and add **Last State Cause** from **Settings → Devices & services → Add integration**.
<!-- ha-marketplace:exclude-end -->

## Usage and Example

<p align="center"><img src="condition-example.png"></p>

The condition uses the latest Activity state transition for each entity. Attribute updates, entity creation, and continuous sensors are excluded by Activity. It picks up live changes before Recorder commits them and reads retained history when it starts watching an entity. While an entity is watched, its latest change is held in memory. An empty target, missing transition, or unresolved cause returns false for both comparisons. Choose **No cause shown** to match a visible transition that carries no attribution.

The broad choices match Activity's cause filter. **Home Assistant user** means an account linked to a Person. **Integration** includes unlinked accounts. An automation or script takes precedence over the user who started it. **Other** includes action calls without a named user, state changes attributed to another entity, and rows with no displayed cause. Each also has its own narrower choice.

The optional **People** and **Automations** pickers narrow their respective causes. Every targeted entity must pass the comparison. For each entity, **Was** passes when any selected cause matches, and **Was not** passes when none do. The example checks that neither light's last change was caused by Alex or the porch lights automation.

The optional **Action** picker shows states for the selected targets. It limits the match to changes that ended in one of those states. To block a manual turn-on, choose **Was not**, **Home Assistant user**, and **On**. In YAML, set `to_states: ["on"]` under `options`.

The integration uses Core's internal Logbook APIs, which could change at any time. I'll do my best to keep it updated until HA hopefully adds something like this natively.
