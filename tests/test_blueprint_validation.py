"""Regression tests for the PV Surplus Manager blueprint.

Run with: python3 tests/test_blueprint_validation.py
       or: python3 -m pytest tests/
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import jinja2
import yaml

BLUEPRINT_PATH = Path(__file__).resolve().parents[1] / "blueprints" / "pv_surplus_manager.yaml"

# Configuration from https://github.com/HatchetMan111/pv-surplus-manager/issues/1
ISSUE_INPUT = {
    "pv_power_sensor": "sensor.pv_leistung_gesamt",
    "grid_power_sensor": "sensor.goodwe_meter_active_power_invertiert",
    "battery_soc_sensor": "sensor.goodwe_battery_state_of_charge",
    "battery_power_sensor": "sensor.goodwe_battery_power_invertiert",
    "house_consumption_sensor": "sensor.hausverbrauch_aktuell",
    "pv_forecast_today": "sensor.solcast_pv_forecast_prognose_heute",
    "battery_capacity_kwh": 5.4,
    "sunset_buffer_minutes": 30,
    "priority_input_select": "input_select.pv_priority_order",
    "auto_rotate_priority": False,
    "consumer1_switch": "switch.shelly1pmminig4_a085e3b14e38",
    "consumer1_name": "heizstab",
    "consumer1_power": 3000,
    "consumer2_switch": "switch.shelly1pmminig4_a085e3b14e38",
    "consumer2_name": "heizluefter",
    "consumer2_power": 99999,
    "consumer3_switch": "switch.shelly1pmminig4_a085e3b14e38",
    "consumer3_name": "heizung1",
    "consumer3_power": 99999,
    "consumer4_switch": "switch.shelly1pmminig4_a085e3b14e38",
    "consumer4_name": "heizung2",
    "consumer4_power": 99999,
    "min_on_time": 120,
    "surplus_hysteresis_on": 0,
    "surplus_hysteresis_off": 50,
    "consumer2_enabled": False,
    "consumer3_enabled": False,
    "consumer4_enabled": False,
}

# Same format HA validates with homeassistant.core.valid_entity_id
ENTITY_ID_RE = re.compile(r"^(?!.+__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)$")
GUARD_RE = re.compile(
    r"^\{\{\s*consumer([2-6])_enabled\s+and\s+"
    r"\(consumer\1_switch\s*\|\s*string\s*\|\s*length\s*>\s*5\)\s*\}\}$"
)
TARGET_CONSUMER_RE = re.compile(r"consumer([2-6])_(?:enabled|switch)")

JINJA = jinja2.Environment(undefined=jinja2.StrictUndefined)


class InputValue:
    """Marks an !input reference in the blueprint YAML."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"!input {self.name}"


class BlueprintLoader(yaml.SafeLoader):
    pass


def _construct_input(loader: yaml.SafeLoader, node: yaml.Node) -> InputValue:
    return InputValue(loader.construct_scalar(node))


BlueprintLoader.add_constructor("!input", _construct_input)


def load_blueprint() -> dict:
    with BLUEPRINT_PATH.open(encoding="utf-8") as handle:
        return yaml.load(handle, Loader=BlueprintLoader)


def flatten_inputs(data: dict) -> dict:
    """Flatten blueprint inputs, including inputs grouped in sections."""
    inputs: dict = {}
    for key, value in data["blueprint"]["input"].items():
        if isinstance(value, dict) and "input" in value:
            inputs.update(value["input"])
        else:
            inputs[key] = value
    return inputs


def extract_input_names(obj) -> set[str]:
    names: set[str] = set()
    if isinstance(obj, InputValue):
        names.add(obj.name)
    elif isinstance(obj, dict):
        for value in obj.values():
            names |= extract_input_names(value)
    elif isinstance(obj, list):
        for value in obj:
            names |= extract_input_names(value)
    return names


def substitute(obj, values: dict):
    if isinstance(obj, InputValue):
        return values[obj.name]
    if isinstance(obj, dict):
        return {key: substitute(value, values) for key, value in obj.items()}
    if isinstance(obj, list):
        return [substitute(value, values) for value in obj]
    return obj


def resolve_inputs(input_defs: dict, supplied: dict) -> dict:
    """Merge supplied inputs with blueprint defaults."""
    resolved = dict(supplied)
    for name, definition in input_defs.items():
        if name not in resolved and isinstance(definition, dict) and "default" in definition:
            resolved[name] = definition["default"]
    return resolved


def render_blueprint(supplied_inputs: dict) -> tuple[dict, dict, dict]:
    data = load_blueprint()
    input_defs = flatten_inputs(data)
    resolved = resolve_inputs(input_defs, supplied_inputs)
    missing = set(input_defs) - set(resolved)
    assert not missing, f"Missing required inputs: {sorted(missing)}"
    config = substitute(data, resolved)
    config.pop("blueprint")
    return config, input_defs, resolved


def walk_strings(obj, path=()):
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for key, value in obj.items():
            yield from walk_strings(value, path + (key,))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from walk_strings(value, path + (index,))


def template_referenced_inputs(config: dict, input_names: set[str]) -> set[str]:
    used: set[str] = set()
    for _, value in walk_strings(config):
        if "{{" not in value and "{%" not in value:
            continue
        for ident in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", value):
            if ident in input_names:
                used.add(ident)
    return used


def render_template(template: str, variables: dict) -> str:
    return JINJA.from_string(template).render(**variables).strip()


def is_valid_target_entity(value, variables: dict, where: str) -> str:
    assert isinstance(value, str) and value.strip(), f"Empty target.entity_id at {where}"
    rendered = render_template(value, variables) if ("{{" in value or "{%" in value) else value
    assert rendered in ("none", "all") or ENTITY_ID_RE.match(rendered), (
        f"Invalid target.entity_id {rendered!r} at {where}"
    )
    return rendered


def collect_targets(node, path=()):
    targets = []
    if isinstance(node, dict):
        if ("service" in node or "action" in node) and isinstance(node.get("target"), dict):
            if "entity_id" in node["target"]:
                targets.append((path, node["target"]["entity_id"]))
        for key, value in node.items():
            targets.extend(collect_targets(value, path + (key,)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            targets.extend(collect_targets(value, path + (index,)))
    return targets


def collect_optional_service_calls(config: dict):
    calls = []

    def walk(node, guards: set[str], path=()):
        if isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, guards, path + (index,))
        elif isinstance(node, dict):
            if "if" in node and "then" in node:
                branch_guards = set(guards)
                for condition in node["if"]:
                    if isinstance(condition, dict) and condition.get("condition") == "template":
                        value = " ".join(str(condition.get("value_template", "")).split())
                        match = GUARD_RE.match(value)
                        if match:
                            branch_guards.add(match.group(1))
                walk(node["then"], branch_guards, path + ("then",))
                if "else" in node:
                    walk(node["else"], guards, path + ("else",))
                return

            service = node.get("service") or node.get("action")
            if isinstance(service, str) and service.startswith("homeassistant.turn_"):
                target = node.get("target")
                entity = target.get("entity_id") if isinstance(target, dict) else None
                if isinstance(entity, str):
                    match = TARGET_CONSUMER_RE.search(entity)
                    if match:
                        consumer = match.group(1)
                        calls.append((consumer, service, entity, set(guards), path))
                        assert consumer in guards, (
                            f"Optional consumer {consumer} action at {path} is not guarded"
                        )
            for key, value in node.items():
                walk(value, guards, path + (key,))

    walk(config["action"], set())
    return calls


def test_yaml_parses_and_all_inputs_are_defined():
    data = load_blueprint()
    input_defs = flatten_inputs(data)
    assert data["blueprint"]["domain"] == "automation"
    assert input_defs
    referenced = extract_input_names(data)
    assert referenced <= set(input_defs), f"Undefined !input refs: {referenced - set(input_defs)}"
    # Optional switch inputs remain optional, consumer1 remains required.
    for consumer in range(2, 7):
        assert input_defs[f"consumer{consumer}_switch"]["default"] == ""
    assert "default" not in input_defs["consumer1_switch"]


def test_issue_config_renders_to_schema_valid_automation():
    config, input_defs, resolved = render_blueprint(ISSUE_INPUT)

    # Every template-referenced input must be exposed as a top-level variable;
    # blueprint inputs are not automatically Jinja template variables in HA.
    assert "variables" in config
    used = template_referenced_inputs(config, set(input_defs))
    assert used <= set(config["variables"]), (
        f"Inputs used in templates but not exposed as variables: {sorted(used - set(config['variables']))}"
    )

    variables = config["variables"]
    targets = collect_targets(config["action"])
    assert targets
    rendered_targets = {}
    for path, value in targets:
        rendered = is_valid_target_entity(value, variables, str(path))
        rendered_targets[(path, value)] = rendered

    # Consumer 1 (required) keeps the configured switch; all optional consumers
    # are either disabled or unconfigured in this configuration and must render
    # to HA's no-op entity target "none".
    assert resolved["consumer1_switch"] in rendered_targets.values()
    assert "none" in rendered_targets.values()
    optional_targets = [
        (path, value) for path, value in targets if TARGET_CONSUMER_RE.search(str(value))
    ]
    assert len(optional_targets) == 20
    for path, value in optional_targets:
        consumer = TARGET_CONSUMER_RE.search(value).group(1)
        assert f"consumer{consumer}_enabled" in value
        assert "length > 5" in value
        assert "else 'none'" in value
        assert render_template(value, variables) == "none"

    # Validate against Home Assistant's real config schemas when HA is installed.
    try:
        from homeassistant.helpers import config_validation as cv
    except ImportError:
        cv = None
    if cv is not None:
        cv.SCRIPT_SCHEMA(config["action"])
        cv.TRIGGER_SCHEMA(config["trigger"])
        cv.SCRIPT_VARIABLES_SCHEMA(config["variables"])


def test_optional_guards_and_enabled_switch_rendering():
    config, _, _ = render_blueprint(ISSUE_INPUT)
    variables = config["variables"]
    calls = collect_optional_service_calls(config)

    # Each optional consumer has 4 service calls: emergency off, pv_stopped off,
    # main logic turn_on and main logic turn_off. All are guarded.
    counts = Counter(consumer for consumer, *_ in calls)
    assert counts == {"2": 4, "3": 4, "4": 4, "5": 4, "6": 4}
    assert len(calls) == 20

    def guard_value(consumer: str, ctx: dict) -> bool:
        expr = (
            f"{{{{ consumer{consumer}_enabled and "
            f"(consumer{consumer}_switch | string | length > 5) }}}}"
        )
        return render_template(expr, ctx) == "True"

    # Issue configuration: consumers 2-4 have a switch configured but are
    # disabled; consumers 5-6 use the empty default. No guard may be true.
    for consumer in ("2", "3", "4", "5", "6"):
        assert guard_value(consumer, variables) is False

    # consumer5 enabled and configured -> guard true, target renders its switch.
    ctx = dict(variables)
    ctx["consumer5_enabled"] = True
    ctx["consumer5_switch"] = "switch.test_consumer5"
    assert guard_value("5", ctx) is True
    c5_targets = [value for consumer, _, value, *_ in calls if consumer == "5"]
    assert len(c5_targets) == 4
    assert all(render_template(value, ctx) == "switch.test_consumer5" for value in c5_targets)
    # Other optional consumers still stay off/guarded.
    for consumer in ("2", "3", "4", "6"):
        assert guard_value(consumer, ctx) is False

    # consumer2 enabled but switch left empty -> guard false and target "none".
    ctx = dict(variables)
    ctx["consumer2_enabled"] = True
    ctx["consumer2_switch"] = ""
    assert guard_value("2", ctx) is False
    c2_targets = [value for consumer, _, value, *_ in calls if consumer == "2"]
    assert all(render_template(value, ctx) == "none" for value in c2_targets)

    # All optional consumers enabled and configured -> all guards true and
    # each target renders its own switch.
    ctx = dict(variables)
    for consumer in range(2, 7):
        ctx[f"consumer{consumer}_enabled"] = True
        ctx[f"consumer{consumer}_switch"] = f"switch.test_consumer{consumer}"
    for consumer in ("2", "3", "4", "5", "6"):
        assert guard_value(consumer, ctx) is True
        targets = [value for idx, _, value, *_ in calls if idx == consumer]
        assert all(render_template(value, ctx) == f"switch.test_consumer{consumer}" for value in targets)


if __name__ == "__main__":
    test_yaml_parses_and_all_inputs_are_defined()
    test_issue_config_renders_to_schema_valid_automation()
    test_optional_guards_and_enabled_switch_rendering()
    print("All blueprint validation tests passed.")
