"""Manifest, texts, licence, and nothing of one household in the folder."""

from __future__ import annotations

import ast
import ipaddress
import json
from pathlib import Path
import re
from typing import Any

from custom_components.homekit_ratgdo.binary_sensor import BINARY_SENSORS
from custom_components.homekit_ratgdo.const import DOMAIN
from custom_components.homekit_ratgdo.sensor import SENSORS

ROOT = Path(__file__).parent.parent
COMPONENT = ROOT / "custom_components" / "homekit_ratgdo"


def _load(name: str) -> dict[str, Any]:
    return json.loads((COMPONENT / name).read_text(encoding="utf-8"))


def test_manifest() -> None:
    """A custom integration with a config flow and nothing to install."""
    manifest = _load("manifest.json")
    assert manifest["domain"] == DOMAIN == "homekit_ratgdo"
    assert (
        manifest["name"] == "Garage Door"
    )  # how it reads in Home Assistant's list of integrations
    assert manifest["config_flow"] is True
    assert manifest["iot_class"] == "local_push"
    assert manifest["integration_type"] == "device"
    assert manifest["requirements"] == []
    assert manifest["zeroconf"] == ["_ratgdo._tcp.local."]
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    assert manifest["codeowners"] == ["@pdb0102"]
    assert manifest["documentation"] == "https://github.com/pdb0102/ha-homekit-ratgdo"
    assert manifest["issue_tracker"] == "https://github.com/pdb0102/ha-homekit-ratgdo/issues"


def test_hacs_and_licence() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "HomeKit ratgdo"
    licence = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert licence.startswith("MIT License")
    assert "Copyright (c) 2026 Peter Dennis Bartok" in licence


def test_english_texts_are_complete() -> None:
    """Every dialog step, error, abort reason, entity and exception has its text."""
    strings = _load("strings.json")
    assert _load("translations/en.json") == strings

    flow_source = (COMPONENT / "config_flow.py").read_text(encoding="utf-8")
    steps = set(re.findall(r'step_id="(\w+)"', flow_source))
    assert (
        steps
        == set(strings["config"]["step"])
        == {
            "user",
            "login",
            "zeroconf_confirm",
            "reauth_confirm",
            "reconfigure",
        }
    )
    errors = set(re.findall(r'(?:error = |return \{\}, )"(\w+)"', flow_source))
    errors |= set(re.findall(r'return "(\w+)"', flow_source))
    assert errors == set(strings["config"]["error"])
    aborts = set(re.findall(r'reason="(\w+)"', flow_source))
    assert aborts | {"already_configured", "reauth_successful", "reconfigure_successful"} == set(
        strings["config"]["abort"]
    )

    entity_texts = strings["entity"]
    for description in SENSORS:
        assert description.translation_key in entity_texts["sensor"]
    assert set(entity_texts["sensor"]["vehicle_status"]["state"]) == set(SENSORS[0].options or [])
    for binary in BINARY_SENSORS:
        if binary.translation_key is not None:
            assert binary.translation_key in entity_texts["binary_sensor"]
    assert "light" in entity_texts["light"]
    assert "remote_lockout" in entity_texts["lock"]

    used_exceptions = set()
    for source in COMPONENT.glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.keyword) and node.arg == "translation_key":
                if isinstance(node.value, ast.Constant) and source.name in (
                    "__init__.py",
                    "coordinator.py",
                ):
                    used_exceptions.add(node.value.value)
    assert used_exceptions == set(strings["exceptions"])


# -- nothing of one household -------------------------------------------------------------------

# Made-up MACs: the documentation range, and the placeholders the tests use (AA:BB:CC:…, 11:22:33:44:55:66),
# and the all-zero MAC the firmware sends when it has none.
DOC_MAC = re.compile(
    r"00([:-]?)00\1(?i:5e)\1(00)\1(53)\1[0-9a-fA-F]{2}|(?i:aa:bb:cc(?::[0-9a-f]{2}){3}|11:22:33:44:55:66)|00:00:00:00:00:00"
)
ANY_MAC = re.compile(r"\b[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}\b", re.I)
ANY_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
SKIP = {".venv", ".pytest_cache", ".ruff_cache", "__pycache__", ".git"}


def _files() -> list[Path]:
    return [
        path
        for path in ROOT.rglob("*")
        if path.is_file()
        and not SKIP & set(path.relative_to(ROOT).parts)
        and path.suffix in {".py", ".md", ".json", ".txt", ".ini", ".toml", ""}
    ]


def test_no_real_mac_addresses() -> None:
    for path in _files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for found in ANY_MAC.findall(text):
            assert DOC_MAC.fullmatch(found), f"{path.relative_to(ROOT)}: {found}"


def test_no_house_addresses() -> None:
    for path in _files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for found in ANY_IPV4.findall(text):
            try:
                address = ipaddress.IPv4Address(found)
            except ValueError:
                continue  # a version number, say
            allowed = (
                address.is_loopback
                or address.is_unspecified
                or found.startswith("255.")  # a netmask
                or address in ipaddress.IPv4Network("192.0.2.0/24")  # documentation
            )
            assert allowed or not address.is_private, f"{path.relative_to(ROOT)}: {found}"
