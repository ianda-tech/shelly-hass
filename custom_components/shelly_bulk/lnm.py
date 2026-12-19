"""Local Network Messaging (LNM) over UDP multicast.

Shelly's preview RPC, firmware 2.0.0-beta3 and newer. Instances are dynamic:
up to five, ids 200-299, keys ``lnm:200`` and so on. Methods used here are
``LNM.GetConfig``, ``LNM.SetConfig``, ``LNM.GetStatus``, ``LNM.Create``, and
``LNM.Delete``. ``Shelly.ListMethods`` says whether the component is compiled
in. ``Shelly.GetDeviceInfo`` supplies the firmware and the model.

Changing ``addr`` makes ``LNM.SetConfig`` return ``restart_required``. This
module does not call ``Shelly.Reboot``.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

DEFAULT_ADDR = "239.255.0.1:3333"
MIN_FIRMWARE_LABEL = "2.0.0-beta3"
ID_MIN = 200
ID_MAX = 299
MAX_INSTANCES = 5

# Component keys the setup guide says can be transmitted.
TX_PREFIXES = frozenset(
    {"switch", "light", "rgb", "rgbw", "rgbcct", "cct", "cover", "input", "pm1", "em", "em1"}
)

# Model codes from the Shelly firmware update policy (feature-frozen Gen2, last
# feature firmware 1.7.x) and the LNM setup guide (no flash space, or battery).
_FLASH_REASONS = {
    "S4SW-002P16EU": (
        "Shelly 2PM Gen4 does not include Local Network Messaging. "
        "There is not enough flash for it."
    ),
    "SNPL-00112UK": (
        "Shelly Plus Plug UK does not include Local Network Messaging. "
        "There is not enough flash for it."
    ),
    "SNSN-0043X": (
        "Shelly Plus Uni does not include Local Network Messaging. "
        "There is not enough flash for it."
    ),
}
_BATTERY_CODES = frozenset(
    {
        "SNSN-0013A",  # Plus H&T
        "SNSN-0031Z",  # Plus Smoke
        "S3SN-0U12A",  # H&T Gen3
        "S3SN-1U12A",  # AZ H&T
        "S4SN-0071A",  # Flood Gen4
        "S4SN-0071Z",  # Flood S Gen4
    }
)
_EOL_CODES = frozenset(
    {
        "SNSW-001X16EU",
        "SNSW-001X8EU",
        "SNSW-001X15UL",
        "SNSW-001P16EU",
        "SNSW-001P8EU",
        "SNSW-001P15UL",
        "SNSW-002P16EU",
        "SNSW-002P15UL",
        "SNSW-102P16EU",
        "SNPM-001PCEU16",
        "SNSN-0024X",
        "SNSN-0D24X",
        "SNPL-00112EU",
        "SNPL-10112EU",
        "SNPL-00116US",
        "SNSN-0013A",
        "SNDM-00100WW",
        "SNGW-0A11WW010",
        "SNGW-BT01",
    }
)
_EOL_APPS = frozenset(
    {
        "PLUS1",
        "PLUS1MINI",
        "PLUS1UL",
        "PLUS1PM",
        "PLUS1PMMINI",
        "PLUS1PMUL",
        "PLUS2PM",
        "PLUS2PMUL",
        "PLUSPMMINI",
        "PLUSI4",
        "PLUSI4DC",
        "PLUSPLUGS",
        "PLUSPLUGUS",
        "PLUSHT",
        "PLUS010VDIMMER",
        "PLUS10V",
        "PLUS010V",
        "BLUGATEWAY",
    }
)

BATTERY_REASON = "Battery-powered devices do not support Local Network Messaging."
EOL_REASON = (
    "This Gen2 model is end of life and stays on firmware 1.7.x, "
    "so it does not get Local Network Messaging."
)
GEN1_REASON = "Gen1 devices do not support Local Network Messaging."
MISSING_REASON = "Local Network Messaging is not present on this device."

_FIRMWARE_RE = re.compile(
    r"(\d+)\.(\d+)\.(\d+)(?:[-._]?(alpha|beta|rc|preview)[-._]?(\d+))?",
    re.IGNORECASE,
)
_COMPONENT_RE = re.compile(r"[a-z][a-z0-9]*:\d+")
_PRE_KIND = {"alpha": 0, "beta": 1, "preview": 1, "rc": 2}
_FINAL_KIND = 3


class LnmInputError(ValueError):
    """A form or service value that is not a valid LNM setting."""

    def __init__(self, message: str, field: str = "base") -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True, order=True)
class Firmware:
    """A Shelly version. A final release sorts after a prerelease of the same triple."""

    major: int
    minor: int
    patch: int
    pre_kind: int
    pre_num: int


MIN_FIRMWARE = Firmware(2, 0, 0, _PRE_KIND["beta"], 3)


@dataclass
class LnmSupport:
    """Whether this device can host an LNM instance, and why not."""

    supported: bool
    reason: str
    firmware: str
    component_present: bool


@dataclass
class LnmInstance:
    """One LNM instance, config plus the message counters."""

    id: int
    addr: str
    rpc_enable: bool
    tx_enable: bool
    tx_components: tuple[str, ...]
    rx_enable: bool
    tx_msgs: int | None = None
    rx_msgs: int | None = None
    since: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "addr": self.addr,
            "rpc_enable": self.rpc_enable,
            "tx_enable": self.tx_enable,
            "tx_components": list(self.tx_components),
            "rx_enable": self.rx_enable,
            "tx_msgs": self.tx_msgs,
            "rx_msgs": self.rx_msgs,
            "since": self.since,
        }


@dataclass
class LnmView:
    """Support, existing instances, and component keys this device can transmit."""

    support: LnmSupport
    instances: tuple[LnmInstance, ...]
    tx_choices: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "supported": self.support.supported,
            "reason": self.support.reason,
            "firmware": self.support.firmware,
            "component_present": self.support.component_present,
            "instances": [item.as_dict() for item in self.instances],
            "tx_choices": list(self.tx_choices),
        }


@dataclass
class LnmResult:
    """Outcome of one create, update, or delete."""

    status: str
    reason: str = ""
    restart_required: bool = False
    instance_id: int | None = None


def parse_firmware(value: str) -> Firmware | None:
    """Parse ``ver`` or a ``fw_id`` that contains a version. Unknown text is None."""
    match = _FIRMWARE_RE.search(str(value or ""))
    if match is None:
        return None
    major, minor, patch, pre, pre_num = match.groups()
    if pre:
        kind = _PRE_KIND.get(pre.lower(), 0)
        number = int(pre_num or 0)
    else:
        kind = _FINAL_KIND
        number = 0
    return Firmware(int(major), int(minor), int(patch), kind, number)


def firmware_too_old(value: str) -> bool:
    """True only when the version parses and is older than 2.0.0-beta3."""
    parsed = parse_firmware(value)
    return parsed is not None and parsed < MIN_FIRMWARE


def parse_multicast_address(value: str) -> str:
    """Return ``ip:port``. A blank value is the documented default."""
    text = str(value or "").strip()
    if not text:
        return DEFAULT_ADDR
    host, separator, port_text = text.rpartition(":")
    if not separator or not host:
        raise LnmInputError(
            "Use a multicast address and port, for example 239.255.0.1:3333.",
            field="addr",
        )
    parts = host.split(".")
    if len(parts) != 4:
        raise LnmInputError(
            "Use a multicast address and port, for example 239.255.0.1:3333.",
            field="addr",
        )
    try:
        numbers = [int(part) for part in parts]
        port = int(port_text)
    except ValueError as err:
        raise LnmInputError(
            "Use a multicast address and port, for example 239.255.0.1:3333.",
            field="addr",
        ) from err
    if any(number < 0 or number > 255 for number in numbers) or numbers[0] < 224 or numbers[0] > 239:
        raise LnmInputError(
            "The address must be multicast, 224.0.0.0 to 239.255.255.255.",
            field="addr",
        )
    if port < 1024 or port > 65535:
        raise LnmInputError("The port must be from 1024 to 65535.", field="addr")
    return ".".join(str(number) for number in numbers) + f":{port}"


def parse_tx_components(value: Any) -> tuple[str, ...]:
    """Parse ``switch:0, input:1`` into component keys. Duplicates are dropped."""
    if value is None:
        return ()
    if isinstance(value, str):
        parts = re.split(r"[\s,]+", value.strip())
    else:
        parts = [str(item) for item in value]
    cleaned: list[str] = []
    for part in parts:
        text = part.strip().lower()
        if not text:
            continue
        if _COMPONENT_RE.fullmatch(text) is None:
            raise LnmInputError(
                f"{part} is not a component key like switch:0.",
                field="tx_components",
            )
        if text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned)


def _code(value: str) -> str:
    return "".join(char for char in value.upper() if char.isalnum())


def _newer_generation(model: str, app: str, gen: int | None) -> bool:
    if isinstance(gen, int) and gen >= 3:
        return True
    for text in (model, app):
        folded = text.strip().upper()
        if folded.startswith("S3") or folded.startswith("S4"):
            return True
        lowered = text.lower()
        if "gen3" in lowered or "gen4" in lowered or "gen 3" in lowered or "gen 4" in lowered:
            return True
    return False


def exclusion_reason(model: str, app: str = "", gen: int | None = None) -> str | None:
    """A model Shelly documents as unable to host LNM. None when the model is not on that list."""
    codes = {_code(model), _code(app)}
    codes.discard("")
    flash = {_code(code): reason for code, reason in _FLASH_REASONS.items()}
    for code in codes:
        if code in flash:
            return flash[code]
    if codes & {_code(code) for code in _BATTERY_CODES}:
        return BATTERY_REASON
    if codes & {_code(code) for code in _EOL_CODES}:
        return EOL_REASON
    lowered = f"{model} {app}".lower().replace("&", " and ")
    compact = _code(lowered)
    if "2PMGEN4" in compact:
        return _FLASH_REASONS["S4SW-002P16EU"]
    if "PLUSPLUGUK" in compact or "PLUGUK" in compact:
        return _FLASH_REASONS["SNPL-00112UK"]
    if "PLUSUNI" in compact:
        return _FLASH_REASONS["SNSN-0043X"]
    if any(token in lowered for token in ("h and t", "smoke", "flood")):
        return BATTERY_REASON
    if gen == 1:
        return GEN1_REASON
    if _newer_generation(model, app, gen):
        return None
    if compact in _EOL_APPS or _code(app) in _EOL_APPS:
        return EOL_REASON
    if "blu gateway" in lowered and "gen3" not in lowered and "gen4" not in lowered:
        return EOL_REASON
    eol_phrases = (
        "plus 1 mini",
        "plus 1pm",
        "plus 1 pm",
        "plus 1 ul",
        "plus 2pm",
        "plus 2 pm",
        "plus pm mini",
        "plus i4",
        "plus plug s",
        "plus plug us",
        "plus 0-10v",
        "plus 10v",
    )
    if any(phrase in lowered for phrase in eol_phrases):
        return EOL_REASON
    if re.search(r"plus 1(?!pm|\d)", lowered):
        return EOL_REASON
    return None


def decide_support(
    *,
    firmware: str,
    model: str,
    app: str = "",
    gen: int | None = None,
    component_present: bool,
) -> LnmSupport:
    """Firmware and the component both have to pass.

    A model on the exclusion list is still supported when the component is
    present and the firmware is new enough. That keeps a later firmware from
    being blocked by this list.
    """
    too_old = firmware_too_old(firmware)
    if component_present and not too_old:
        return LnmSupport(True, "", firmware, True)
    if component_present and too_old:
        return LnmSupport(
            False,
            (
                f"Firmware {firmware} is older than {MIN_FIRMWARE_LABEL}, "
                "which is the first firmware with Local Network Messaging."
            ),
            firmware,
            True,
        )
    listed = exclusion_reason(model, app, gen)
    if listed:
        return LnmSupport(False, listed, firmware, False)
    if too_old:
        return LnmSupport(
            False,
            (
                f"Firmware {firmware} is older than {MIN_FIRMWARE_LABEL}, "
                "which is the first firmware with Local Network Messaging."
            ),
            firmware,
            False,
        )
    if firmware and parse_firmware(firmware) is None:
        return LnmSupport(
            False,
            (
                f"Firmware {firmware} could not be checked, and Local Network Messaging "
                "is not present on this device."
            ),
            firmware,
            False,
        )
    return LnmSupport(False, MISSING_REASON, firmware, False)


def error_parts(err: BaseException) -> tuple[int | None, str]:
    """RPC code and message. A leading ``404:`` in the text counts as the code."""
    code = getattr(err, "code", None)
    message = str(err)
    if not isinstance(code, int):
        match = re.match(r"(-?\d+)\s*:", message.strip())
        code = int(match.group(1)) if match else None
    return code, message


def instance_missing(code: int | None, message: str) -> bool:
    """``-105`` is NOT FOUND: the method exists, the instance id does not."""
    if code == -105:
        return True
    return "bad id" in message.lower()


def method_missing(code: int | None, message: str) -> bool:
    """Unknown RPC method. Shelly's common-error page does not list this code.

    Devices return ``404`` and ``No handler for <method>`` when the namespace
    is not in the firmware. ``-105`` is an instance miss and is not this.
    """
    if instance_missing(code, message):
        return False
    if code == 404:
        return True
    lowered = message.lower()
    return "no handler" in lowered or "unknown method" in lowered or "method not found" in lowered


def tx_choices_from_config(config: dict[str, Any]) -> tuple[str, ...]:
    """Component keys on this device that the LNM guide says can be transmitted."""
    found: list[str] = []
    for key in config:
        prefix, separator, index = str(key).partition(":")
        if separator and index.isdigit() and prefix.lower() in TX_PREFIXES:
            text = f"{prefix.lower()}:{int(index)}"
            if text not in found:
                found.append(text)
    return tuple(sorted(found, key=lambda item: (item.split(":", 1)[0], int(item.split(":", 1)[1]))))


def _components(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    cleaned: list[str] = []
    for item in value:
        text = str(item).strip().lower()
        if text and text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned)


def _instance_from_config(ident: int, payload: dict[str, Any]) -> LnmInstance:
    tx = payload.get("tx") if isinstance(payload.get("tx"), dict) else {}
    rx = payload.get("rx") if isinstance(payload.get("rx"), dict) else {}
    raw_addr = str(payload.get("addr") or "")
    try:
        addr = parse_multicast_address(raw_addr) if raw_addr else ""
    except LnmInputError:
        addr = raw_addr
    return LnmInstance(
        id=ident,
        addr=addr,
        rpc_enable=bool(payload.get("rpc_enable")),
        tx_enable=bool(tx.get("enable")),
        tx_components=_components(tx.get("components")),
        rx_enable=bool(rx.get("enable")),
    )


def _apply_stats(instance: LnmInstance, payload: dict[str, Any]) -> None:
    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else payload
    if not isinstance(stats, dict):
        return
    if "tx_msgs" in stats:
        instance.tx_msgs = _as_int(stats.get("tx_msgs"))
    if "rx_msgs" in stats:
        instance.rx_msgs = _as_int(stats.get("rx_msgs"))
    if "since" in stats:
        instance.since = _as_int(stats.get("since"))


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def instances_from_maps(config: dict[str, Any], status: dict[str, Any]) -> list[LnmInstance]:
    """Merge ``lnm:<id>`` keys from Shelly.GetConfig and Shelly.GetStatus."""
    found: dict[int, LnmInstance] = {}
    for key, payload in config.items():
        ident = _lnm_id(key)
        if ident is None or not isinstance(payload, dict):
            continue
        found[ident] = _instance_from_config(ident, payload)
    for key, payload in status.items():
        ident = _lnm_id(key)
        if ident is None or not isinstance(payload, dict):
            continue
        instance = found.get(ident)
        if instance is None:
            instance = _instance_from_config(ident, payload)
            found[ident] = instance
        _apply_stats(instance, payload)
    return [found[ident] for ident in sorted(found)]


def _lnm_id(key: Any) -> int | None:
    text = str(key)
    if not text.startswith("lnm:"):
        return None
    index = text.split(":", 1)[1]
    if not index.isdigit():
        return None
    ident = int(index)
    if ident < ID_MIN or ident > ID_MAX:
        return None
    return ident


def summary_text(view: LnmView) -> str:
    """One line per instance, including the message counters."""
    if not view.instances:
        return f"No Local Network Messaging group yet. The default address is {DEFAULT_ADDR}."
    lines = []
    for item in view.instances:
        components = ", ".join(item.tx_components) or "none"
        sent = item.tx_msgs if item.tx_msgs is not None else 0
        received = item.rx_msgs if item.rx_msgs is not None else 0
        lines.append(
            f"{item.id} · {item.addr} · transmit {'on' if item.tx_enable else 'off'} ({components})"
            f" · receive {'on' if item.rx_enable else 'off'}"
            f" · RPC {'on' if item.rpc_enable else 'off'}"
            f" · sent {sent} · received {received}"
        )
    return "\n".join(lines)


def describe_change(change: dict[str, Any]) -> str:
    """Short text for the confirmation step."""
    addr = str(change.get("addr") or DEFAULT_ADDR)
    if change.get("action") == "delete":
        return f"Delete the Local Network Messaging group {addr}."
    parts = [f"Local Network Messaging group {addr}"]
    if "tx_enable" in change:
        parts.append("transmit " + ("on" if change["tx_enable"] else "off"))
    if "tx_components" in change:
        components = ", ".join(change["tx_components"]) or "none"
        parts.append(f"transmit components {components}")
    if "rx_enable" in change:
        parts.append("receive " + ("on" if change["rx_enable"] else "off"))
    if "rpc_enable" in change:
        parts.append("RPC " + ("on" if change["rpc_enable"] else "off"))
    return ", ".join(parts) + "."


def bulk_change_from_form(user_input: dict[str, Any]) -> dict[str, Any] | None:
    """Ticked bulk fields only. None when nothing was ticked.

    Delete wins over the other ticks. The address selects the group and is
    the documented default when the box is left blank.
    """
    addr = parse_multicast_address(str(user_input.get("addr") or ""))
    if user_input.get("change_delete"):
        return {"action": "delete", "addr": addr, "filter_components": True}
    change: dict[str, Any] = {"action": "upsert", "addr": addr, "filter_components": True}
    ticked = False
    if user_input.get("change_tx_enable"):
        change["tx_enable"] = bool(user_input.get("tx_enable"))
        ticked = True
    if user_input.get("change_tx_components"):
        change["tx_components"] = parse_tx_components(user_input.get("tx_components"))
        ticked = True
    if user_input.get("change_rx_enable"):
        change["rx_enable"] = bool(user_input.get("rx_enable"))
        ticked = True
    if user_input.get("change_rpc_enable"):
        change["rpc_enable"] = bool(user_input.get("rpc_enable"))
        ticked = True
    if not ticked:
        return None
    return change


def change_from_service(data: dict[str, Any]) -> dict[str, Any]:
    """Service fields that were actually passed. At least one setting is required."""
    addr = parse_multicast_address(str(data.get("addr") or ""))
    ident = None
    if data.get("instance_id") not in (None, ""):
        ident = _instance_id(data.get("instance_id"))
    if data.get("delete"):
        change: dict[str, Any] = {"action": "delete", "addr": addr, "filter_components": True}
        if ident is not None:
            change["instance_id"] = ident
        return change
    change = {"action": "upsert", "addr": addr, "filter_components": True}
    if ident is not None:
        change["instance_id"] = ident
    ticked = False
    for key in ("tx_enable", "rx_enable", "rpc_enable"):
        if key in data:
            change[key] = bool(data[key])
            ticked = True
    if "tx_components" in data:
        change["tx_components"] = parse_tx_components(data.get("tx_components"))
        ticked = True
    if not ticked:
        raise LnmInputError(
            "Choose at least one of transmit, receive, RPC, or transmit components.",
            field="base",
        )
    return change


def _instance_id(value: Any) -> int:
    try:
        ident = int(value)
    except (TypeError, ValueError) as err:
        raise LnmInputError("Instance id must be from 200 to 299.", field="instance") from err
    if ident < ID_MIN or ident > ID_MAX:
        raise LnmInputError("Instance id must be from 200 to 299.", field="instance")
    return ident


def _methods_include_lnm(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    methods = payload.get("methods")
    if not isinstance(methods, list):
        return False
    return any(str(item).startswith("LNM.") for item in methods)


async def _probe_component(session: Any) -> bool:
    """True when ``LNM.GetConfig`` exists, even if instance 200 does not."""
    try:
        await session.call("LNM.GetConfig", {"id": ID_MIN})
    except Exception as err:
        code, message = error_parts(err)
        if instance_missing(code, message):
            return True
        if method_missing(code, message):
            return False
        raise
    return True


async def read_lnm(session: Any) -> LnmView:
    """Read support, instances, and transmit choices. Does not create anything."""
    info = await session.call("Shelly.GetDeviceInfo")
    if not isinstance(info, dict):
        info = {}
    firmware = str(info.get("ver") or "")
    model = str(info.get("model") or "")
    app = str(info.get("app") or "")
    gen = info.get("gen")
    gen_value = gen if isinstance(gen, int) else None
    try:
        listed = await session.call("Shelly.ListMethods")
    except Exception:
        component = await _probe_component(session)
    else:
        component = _methods_include_lnm(listed)
    support = decide_support(
        firmware=firmware,
        model=model,
        app=app,
        gen=gen_value,
        component_present=component,
    )
    if not support.supported:
        return LnmView(support, (), ())
    try:
        config = await session.call("Shelly.GetConfig")
    except Exception:
        config = dict(getattr(session, "config", {}) or {})
    if not isinstance(config, dict):
        config = {}
    try:
        status = await session.call("Shelly.GetStatus")
    except Exception:
        status = {}
    if not isinstance(status, dict):
        status = {}
    instances = instances_from_maps(config, status)
    for instance in instances:
        if instance.tx_msgs is None or instance.rx_msgs is None:
            try:
                one = await session.call("LNM.GetStatus", {"id": instance.id})
            except Exception:
                continue
            if isinstance(one, dict):
                _apply_stats(instance, one)
    return LnmView(support, tuple(instances), tx_choices_from_config(config))


def _find_instance(instances: list[LnmInstance], change: dict[str, Any], addr: str) -> LnmInstance | None:
    ident = change.get("instance_id")
    if ident is not None:
        wanted = int(ident)
        return next((item for item in instances if item.id == wanted), None)
    return next((item for item in instances if item.addr == addr), None)


def _filter_components(
    components: tuple[str, ...], choices: tuple[str, ...]
) -> tuple[tuple[str, ...], str]:
    allowed = set(choices)
    kept = tuple(item for item in components if item in allowed)
    dropped = [item for item in components if item not in allowed]
    if not dropped:
        return kept, ""
    missing = ", ".join(dropped)
    if not kept:
        return kept, f"TX components are not on this device: {missing}"
    return kept, f"Skipped TX components that are not on this device: {missing}"


def _config_body(
    change: dict[str, Any],
    *,
    existing: LnmInstance | None,
    addr: str,
    components: tuple[str, ...] | None,
    include_addr: bool,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if include_addr:
        body["addr"] = addr
    tx: dict[str, Any] = {}
    if "tx_enable" in change:
        tx["enable"] = bool(change["tx_enable"])
    if components is not None:
        tx["components"] = list(components)
    if tx:
        body["tx"] = tx
    if "rx_enable" in change:
        body["rx"] = {"enable": bool(change["rx_enable"])}
    if "rpc_enable" in change:
        body["rpc_enable"] = bool(change["rpc_enable"])
    if existing is None and "addr" not in body:
        body["addr"] = addr
    return body


def _same_config(instance: LnmInstance, body: dict[str, Any]) -> bool:
    if "addr" in body and body["addr"] != instance.addr:
        return False
    tx = body.get("tx")
    if isinstance(tx, dict):
        if "enable" in tx and bool(tx["enable"]) != instance.tx_enable:
            return False
        if "components" in tx and sorted(tx["components"]) != sorted(instance.tx_components):
            return False
    rx = body.get("rx")
    if isinstance(rx, dict) and "enable" in rx and bool(rx["enable"]) != instance.rx_enable:
        return False
    if "rpc_enable" in body and bool(body["rpc_enable"]) != instance.rpc_enable:
        return False
    return True


async def _read_one(session: Any, ident: int) -> dict[str, Any] | None:
    try:
        payload = await session.call("LNM.GetConfig", {"id": ident})
    except Exception as err:
        code, message = error_parts(err)
        if instance_missing(code, message):
            return None
        raise
    return payload if isinstance(payload, dict) else None


def _limit_result(err: BaseException) -> LnmResult | None:
    code, message = error_parts(err)
    if code == -108 or "limit" in message.lower():
        return LnmResult("failed", "This device already has 5 Local Network Messaging groups.")
    if method_missing(code, message):
        return LnmResult("skipped", MISSING_REASON)
    return None


async def apply_lnm(session: Any, change: dict[str, Any]) -> LnmResult:
    """Create, update, or delete one instance. Untouched fields are not sent.

    Does not call ``Shelly.Reboot``. An address change is reported when the
    device asks for a restart.
    """
    view = await read_lnm(session)
    if not view.support.supported:
        return LnmResult("skipped", view.support.reason or MISSING_REASON)
    action = str(change.get("action") or "upsert")
    addr = parse_multicast_address(str(change.get("addr") or ""))
    if change.get("instance_id") not in (None, ""):
        _instance_id(change.get("instance_id"))
    instances = list(view.instances)
    existing = _find_instance(instances, change, addr)
    if action == "delete":
        return await _delete(session, existing, addr, change)
    if change.get("instance_id") not in (None, "") and existing is None and change.get("must_exist"):
        return LnmResult("skipped", f"No Local Network Messaging group uses id {change['instance_id']}.")
    components: tuple[str, ...] | None = None
    note = ""
    if "tx_components" in change:
        components = parse_tx_components(change.get("tx_components"))
        if change.get("filter_components"):
            components, note = _filter_components(components, view.tx_choices)
            if note and not components:
                components = None
    include_addr = existing is not None and addr != existing.addr and bool(change.get("addr"))
    if existing is None and len(instances) >= MAX_INSTANCES:
        return LnmResult("failed", "This device already has 5 Local Network Messaging groups.")
    meaningful = any(key in change for key in ("tx_enable", "rx_enable", "rpc_enable")) or (
        "tx_components" in change and components is not None
    )
    if existing is None and not meaningful:
        return LnmResult("skipped", note or "Nothing on this device accepts that Local Network Messaging change.")
    body = _config_body(change, existing=existing, addr=addr, components=components, include_addr=include_addr)
    if existing is not None and not body:
        return LnmResult("skipped" if note else "ok", note, instance_id=existing.id)
    if existing is not None and _same_config(existing, body):
        return LnmResult("ok", note, instance_id=existing.id)
    try:
        if existing is None:
            params: dict[str, Any] = {"config": body}
            if change.get("instance_id") not in (None, ""):
                params["id"] = int(change["instance_id"])
            created = await session.call("LNM.Create", params)
            ident = int(created["id"]) if isinstance(created, dict) and created.get("id") is not None else None
            restart = False
        else:
            ident = existing.id
            updated = await session.call("LNM.SetConfig", {"id": ident, "config": body})
            restart = isinstance(updated, dict) and bool(updated.get("restart_required"))
    except Exception as err:
        limited = _limit_result(err)
        if limited is not None:
            return limited
        return LnmResult("failed", str(err))
    if ident is None:
        return LnmResult("failed", "The device did not return a Local Network Messaging id.")
    try:
        read_back = await _read_one(session, ident)
    except Exception as err:
        return LnmResult("failed", str(err), restart_required=restart, instance_id=ident)
    if read_back is None:
        return LnmResult("failed", "The device did not keep the Local Network Messaging group.", instance_id=ident)
    current = _instance_from_config(ident, read_back)
    if not _same_config(current, body) and not restart:
        return LnmResult("failed", "The device did not keep this value.", instance_id=ident)
    reason = note
    if restart:
        restart_note = (
            "The new address is stored and needs a device restart before it is used. "
            "Shelly Installer does not reboot the device."
        )
        reason = f"{note} {restart_note}".strip() if note else restart_note
    return LnmResult("ok", reason, restart_required=restart, instance_id=ident)


async def _delete(session: Any, existing: LnmInstance | None, addr: str, change: dict[str, Any]) -> LnmResult:
    if existing is None:
        if change.get("instance_id") not in (None, ""):
            return LnmResult("skipped", f"No Local Network Messaging group uses id {change['instance_id']}.")
        return LnmResult("skipped", f"No Local Network Messaging group uses {addr}.")
    try:
        await session.call("LNM.Delete", {"id": existing.id})
    except Exception as err:
        limited = _limit_result(err)
        if limited is not None:
            return limited
        return LnmResult("failed", str(err), instance_id=existing.id)
    try:
        read_back = await _read_one(session, existing.id)
    except Exception as err:
        return LnmResult("failed", str(err), instance_id=existing.id)
    if read_back is not None:
        return LnmResult("failed", "The device did not delete the Local Network Messaging group.", instance_id=existing.id)
    return LnmResult("ok", "", instance_id=existing.id)
