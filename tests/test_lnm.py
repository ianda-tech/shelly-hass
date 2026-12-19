"""Local Network Messaging: firmware and model gates, RPC, and the options flow."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
from pytest_homeassistant.common import MockConfigEntry

from custom_components.shelly_bulk.const import DOMAIN
from custom_components.shelly_bulk.lnm import (
    DEFAULT_ADDR,
    BATTERY_REASON,
    EOL_REASON,
    MISSING_REASON,
    Firmware,
    LnmInputError,
    LnmResult,
    LnmSupport,
    LnmView,
    apply_lnm,
    bulk_change_from_form,
    change_from_service,
    decide_support,
    parse_firmware,
    parse_multicast_address,
    read_lnm,
)

from test_integration import _entry


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class FakeShelly:
    def __init__(self, info: dict, methods: list[str], components: dict | None = None) -> None:
        self.info = info
        self.methods = methods
        self.components = dict(components or {})
        self.instances: dict[int, dict] = {}
        self.status: dict[str, dict] = {}
        self.calls: list[tuple[str, object]] = []
        self.list_methods_error: Exception | None = None
        self.probe_error: Exception | None = None
        self.ignore_set = False
        self.config: dict = {}

    def shelly_config(self) -> dict:
        payload = dict(self.components)
        for ident, cfg in self.instances.items():
            payload[f"lnm:{ident}"] = cfg
        self.config = payload
        return payload

    async def call(self, method, params=None):
        self.calls.append((method, params))
        if method == "Shelly.Reboot":
            raise AssertionError("Shelly.Reboot")
        if method == "Shelly.GetDeviceInfo":
            return self.info
        if method == "Shelly.ListMethods":
            if self.list_methods_error is not None:
                raise self.list_methods_error
            return {"methods": list(self.methods)}
        if method == "Shelly.GetConfig":
            return self.shelly_config()
        if method == "Shelly.GetStatus":
            payload = dict(self.status)
            for ident, cfg in self.instances.items():
                key = f"lnm:{ident}"
                if key not in payload:
                    payload[key] = {"id": ident, "stats": {"tx_msgs": 0, "rx_msgs": 0, "since": 1}}
            return payload
        if method == "LNM.GetConfig":
            if self.probe_error is not None and not self.instances:
                raise self.probe_error
            ident = int((params or {})["id"])
            if ident not in self.instances:
                raise RpcError(-105, f"Bad id={ident}")
            return self.instances[ident]
        if method == "LNM.GetStatus":
            ident = int((params or {})["id"])
            stats = (self.status.get(f"lnm:{ident}") or {}).get("stats") or {"tx_msgs": 0, "rx_msgs": 0, "since": 1}
            return {"id": ident, "stats": stats}
        if method == "LNM.Create":
            if len(self.instances) >= 5:
                raise RpcError(-108, "limit")
            body = dict((params or {})["config"])
            ident = int((params or {}).get("id") or (200 + len(self.instances)))
            while ident in self.instances:
                ident += 1
            self.instances[ident] = body
            return {"id": ident}
        if method == "LNM.SetConfig":
            ident = int((params or {})["id"])
            current = dict(self.instances[ident])
            incoming = dict((params or {})["config"])
            restart = "addr" in incoming and incoming["addr"] != current.get("addr")
            if not self.ignore_set:
                for key, value in incoming.items():
                    if key == "tx" and isinstance(value, dict) and isinstance(current.get("tx"), dict):
                        merged = dict(current["tx"])
                        merged.update(value)
                        current["tx"] = merged
                    elif key == "rx" and isinstance(value, dict) and isinstance(current.get("rx"), dict):
                        merged = dict(current["rx"])
                        merged.update(value)
                        current["rx"] = merged
                    else:
                        current[key] = value
                self.instances[ident] = current
            return {"restart_required": restart}
        if method == "LNM.Delete":
            self.instances.pop(int((params or {})["id"]), None)
            return {}
        return {}


def _supported_info(model: str = "S3SW-001P8EU", ver: str = "2.0.0") -> dict:
    return {"model": model, "ver": ver, "app": "Mini1PMG3", "gen": 3}


def _device(**kwargs) -> FakeShelly:
    info = kwargs.pop("info", _supported_info())
    methods = kwargs.pop(
        "methods",
        ["LNM.GetConfig", "LNM.SetConfig", "LNM.GetStatus", "LNM.Create", "LNM.Delete", "LNM.Call"],
    )
    device = FakeShelly(info, methods, kwargs.pop("components", {"switch:0": {"id": 0}, "input:0": {"id": 0}}))
    for key, value in kwargs.items():
        setattr(device, key, value)
    return device


def test_firmware_orders_beta_before_the_final_release() -> None:
    assert parse_firmware("2.0.0-beta2") < parse_firmware("2.0.0-beta3")
    assert parse_firmware("2.0.0-beta3") == Firmware(2, 0, 0, 1, 3)
    assert parse_firmware("2.0.0-beta10") > parse_firmware("2.0.0-beta3")
    assert parse_firmware("2.0.0") > parse_firmware("2.0.0-beta3")
    assert parse_firmware("2.0.1-beta2") > parse_firmware("2.0.0-beta3")
    assert parse_firmware("1.7.1") < parse_firmware("2.0.0-beta3")
    assert parse_firmware("20230913-114336/v1.4.4-gabcdef") == Firmware(1, 4, 4, 3, 0)
    assert parse_firmware("not-a-version") is None


def test_default_address_and_rejected_addresses() -> None:
    assert parse_multicast_address("") == DEFAULT_ADDR
    assert parse_multicast_address("239.255.0.1:3333") == DEFAULT_ADDR
    assert DEFAULT_ADDR == "239.255.0.1:3333"
    for bad in ("192.168.1.1:3333", "10.1.1.1:3333", "239.255.0.1:80", "239.255.0.1", "not-an-address"):
        try:
            parse_multicast_address(bad)
        except LnmInputError as err:
            assert err.field == "addr"
        else:
            raise AssertionError(bad)


def test_support_uses_firmware_and_the_component() -> None:
    present = decide_support(firmware="2.0.0-beta3", model="SNSW-001P16EU", gen=2, component_present=True)
    assert present.supported is True

    too_old = decide_support(firmware="2.0.0-beta2", model="S3SW-001P8EU", gen=3, component_present=True)
    assert too_old.supported is False
    assert "2.0.0-beta2" in too_old.reason
    assert "2.0.0-beta3" in too_old.reason

    eol = decide_support(firmware="1.4.4", model="SNSW-001P16EU", app="Plus1PM", gen=2, component_present=False)
    assert eol.reason == EOL_REASON

    battery = decide_support(firmware="1.2.0", model="SNSN-0013A", gen=2, component_present=False)
    assert battery.reason == BATTERY_REASON
    named = decide_support(firmware="2.0.0", model="Shelly H&T Gen3", gen=3, component_present=False)
    assert named.reason == BATTERY_REASON

    flash = decide_support(firmware="2.1.0", model="S4SW-002P16EU", gen=4, component_present=False)
    assert "2PM Gen4" in flash.reason
    assert "flash" in flash.reason
    plug = decide_support(firmware="1.4.0", model="SNPL-00112UK", gen=2, component_present=False)
    assert "Plug UK" in plug.reason
    uni = decide_support(firmware="1.4.0", model="Shelly Plus Uni", gen=2, component_present=False)
    assert "Plus Uni" in uni.reason

    gen3_old = decide_support(firmware="1.4.4", model="S3SW-001P8EU", gen=3, component_present=False)
    assert "1.4.4" in gen3_old.reason
    assert gen3_old.reason != EOL_REASON

    missing = decide_support(firmware="2.0.0", model="S3SW-001P8EU", gen=3, component_present=False)
    assert missing.reason == MISSING_REASON

    gateway = decide_support(firmware="2.0.0", model="Shelly BLU Gateway Gen3", gen=3, component_present=False)
    assert gateway.reason == MISSING_REASON
    assert decide_support(firmware="2.0.0", model="SNGW-BT01", gen=2, component_present=False).reason == EOL_REASON

    pro = decide_support(firmware="2.0.0", model="SPSW-004PE16EU", gen=2, component_present=True)
    assert pro == LnmSupport(True, "", "2.0.0", True)


async def test_list_methods_detects_the_component_and_a_missing_method_does_not() -> None:
    ready = _device()
    view = await read_lnm(ready)
    assert view.support.supported is True
    assert view.tx_choices == ("input:0", "switch:0")
    assert view.instances == ()
    assert not any(method == "LNM.GetConfig" for method, _params in ready.calls)

    absent = _device(info=_supported_info(), methods=["Switch.GetConfig"])
    view = await read_lnm(absent)
    assert view.support.supported is False
    assert view.support.reason == MISSING_REASON

    probed = _device(methods=[])
    probed.list_methods_error = RpcError(404, "No handler for Shelly.ListMethods")
    probed.probe_error = RpcError(-105, "Bad id=200")
    view = await read_lnm(probed)
    assert view.support.component_present is True
    assert view.support.supported is True

    missing_probe = _device(methods=[])
    missing_probe.list_methods_error = RuntimeError("no list")
    missing_probe.probe_error = RpcError(404, "No handler for LNM.GetConfig")
    view = await read_lnm(missing_probe)
    assert view.support.component_present is False
    assert view.support.supported is False


async def test_status_counters_come_from_get_status() -> None:
    device = _device()
    device.instances[200] = {
        "id": 200,
        "addr": "239.255.0.1:3333",
        "rpc_enable": False,
        "tx": {"enable": True, "components": ["switch:0"]},
        "rx": {"enable": True},
    }
    device.status["lnm:200"] = {"id": 200, "stats": {"tx_msgs": 3, "rx_msgs": 9, "since": 1774350141}}
    view = await read_lnm(device)
    assert len(view.instances) == 1
    assert view.instances[0].tx_msgs == 3
    assert view.instances[0].rx_msgs == 9
    assert view.instances[0].since == 1774350141
    assert view.instances[0].tx_enable is True
    assert view.instances[0].rx_enable is True


async def test_create_update_and_delete_use_the_documented_methods() -> None:
    device = _device()
    created = await apply_lnm(
        device,
        {
            "action": "upsert",
            "addr": "",
            "tx_enable": True,
            "tx_components": "switch:0, input:0",
            "rx_enable": True,
            "rpc_enable": False,
        },
    )
    assert created.status == "ok"
    assert created.instance_id == 200
    create = next(params for method, params in device.calls if method == "LNM.Create")
    assert create["config"]["addr"] == DEFAULT_ADDR
    assert create["config"]["tx"] == {"enable": True, "components": ["switch:0", "input:0"]}
    assert create["config"]["rx"] == {"enable": True}
    assert create["config"]["rpc_enable"] is False
    assert "Shelly.Reboot" not in [method for method, _params in device.calls]

    device.calls.clear()
    updated = await apply_lnm(device, {"action": "upsert", "instance_id": 200, "rx_enable": False})
    assert updated.status == "ok"
    payload = next(params for method, params in device.calls if method == "LNM.SetConfig")
    assert payload == {"id": 200, "config": {"rx": {"enable": False}}}
    assert device.instances[200]["tx"]["components"] == ["switch:0", "input:0"]
    assert "Shelly.Reboot" not in [method for method, _params in device.calls]

    device.calls.clear()
    deleted = await apply_lnm(device, {"action": "delete", "instance_id": 200})
    assert deleted.status == "ok"
    assert ("LNM.Delete", {"id": 200}) in device.calls
    assert 200 not in device.instances


async def test_address_change_reports_restart_and_does_not_reboot() -> None:
    device = _device()
    device.instances[200] = {
        "id": 200,
        "addr": DEFAULT_ADDR,
        "rpc_enable": False,
        "tx": {"enable": False, "components": []},
        "rx": {"enable": False},
    }
    result = await apply_lnm(device, {"action": "upsert", "instance_id": 200, "addr": "239.255.0.2:3333"})
    assert result.status == "ok"
    assert result.restart_required is True
    assert "restart" in result.reason
    assert "does not reboot" in result.reason
    assert device.instances[200]["addr"] == "239.255.0.2:3333"
    assert "Shelly.Reboot" not in [method for method, _params in device.calls]


async def test_rejected_write_is_reported_and_unsupported_devices_are_skipped() -> None:
    device = _device()
    device.instances[200] = {
        "id": 200,
        "addr": DEFAULT_ADDR,
        "rpc_enable": False,
        "tx": {"enable": False, "components": []},
        "rx": {"enable": False},
    }
    device.ignore_set = True
    failed = await apply_lnm(device, {"action": "upsert", "instance_id": 200, "rpc_enable": True})
    assert failed.status == "failed"
    assert device.instances[200]["rpc_enable"] is False

    old = _device(info=_supported_info("SNSW-001P16EU", "1.4.4"), methods=["Switch.GetConfig"])
    old.info["gen"] = 2
    skipped = await apply_lnm(old, {"action": "upsert", "addr": DEFAULT_ADDR, "rx_enable": True})
    assert skipped.status == "skipped"
    assert skipped.reason == EOL_REASON
    assert "LNM.Create" not in [method for method, _params in old.calls]

    full = _device()
    for ident in range(200, 205):
        full.instances[ident] = {"id": ident, "addr": f"239.255.0.{ident - 199}:3333", "tx": {}, "rx": {}}
    limited = await apply_lnm(full, {"action": "upsert", "addr": "239.255.0.9:3333", "rx_enable": True})
    assert limited.status == "failed"
    assert "5" in limited.reason
    assert "LNM.Create" not in [method for method, _params in full.calls]

    missing = _device()
    gone = await apply_lnm(missing, {"action": "upsert", "instance_id": 200, "rx_enable": True, "must_exist": True})
    assert gone.status == "skipped"
    assert "LNM.Create" not in [method for method, _params in missing.calls]


async def test_other_models_keep_only_components_they_have() -> None:
    device = _device(components={"light:0": {"id": 0}})
    result = await apply_lnm(
        device,
        {
            "action": "upsert",
            "addr": DEFAULT_ADDR,
            "tx_components": ["switch:0"],
            "rx_enable": True,
            "filter_components": True,
        },
    )
    assert result.status == "ok"
    assert "switch:0" in result.reason
    body = next(params for method, params in device.calls if method == "LNM.Create")
    assert "tx" not in body["config"]
    assert body["config"]["rx"] == {"enable": True}

    only = _device(components={"light:0": {"id": 0}})
    skipped = await apply_lnm(
        only,
        {"action": "upsert", "addr": DEFAULT_ADDR, "tx_components": ["switch:0"], "filter_components": True},
    )
    assert skipped.status == "skipped"
    assert "LNM.Create" not in [method for method, _params in only.calls]


def test_bulk_form_sends_only_ticked_fields() -> None:
    assert bulk_change_from_form({"addr": "", "change_delete": False}) is None
    change = bulk_change_from_form(
        {
            "addr": "",
            "change_rx_enable": True,
            "rx_enable": True,
            "change_tx_enable": False,
            "tx_enable": True,
            "change_tx_components": False,
            "tx_components": "switch:0",
            "change_rpc_enable": False,
            "rpc_enable": True,
            "change_delete": False,
        }
    )
    assert change == {
        "action": "upsert",
        "addr": DEFAULT_ADDR,
        "filter_components": True,
        "rx_enable": True,
    }
    deleted = bulk_change_from_form({"addr": "239.255.0.4:3333", "change_delete": True, "change_rx_enable": True, "rx_enable": True})
    assert deleted["action"] == "delete"
    assert "rx_enable" not in deleted
    service = change_from_service({"tx_enable": False, "addr": DEFAULT_ADDR})
    assert service["tx_enable"] is False
    assert "rx_enable" not in service
    try:
        change_from_service({"addr": DEFAULT_ADDR})
    except LnmInputError:
        pass
    else:
        raise AssertionError("expected a missing setting")


async def test_options_flow_edits_one_device_and_copies_to_the_same_model(hass, monkeypatch) -> None:
    async def _offline(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr("custom_components.shelly_bulk.runtime.FleetRuntime._connect_with_retries", _offline)
    entry = _entry()
    entry.add_to_hass(hass)
    first = MockConfigEntry(
        domain="shelly",
        unique_id="00000000000A",
        title="Porch",
        data={CONF_HOST: "192.0.2.10", CONF_PORT: 80, "model": "S3SW-001P8EU"},
    )
    second = MockConfigEntry(
        domain="shelly",
        unique_id="00000000000B",
        title="Hall",
        data={CONF_HOST: "192.0.2.11", CONF_PORT: 80, "model": "S3SW-001P8EU"},
    )
    other = MockConfigEntry(
        domain="shelly",
        unique_id="00000000000C",
        title="Dimmer",
        data={CONF_HOST: "192.0.2.12", CONF_PORT: 80, "model": "S3DM-0A101WWL"},
    )
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    other.add_to_hass(hass)
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    registry.async_get_or_create(
        "switch",
        DOMAIN,
        f"{first.entry_id}_lnm_rx",
        config_entry=entry,
        disabled_by=RegistryEntryDisabler.USER,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("switch", DOMAIN, f"{first.entry_id}_lnm_rx")
    assert registry.async_get(registry.async_get_entity_id("switch", DOMAIN, f"{first.entry_id}_lnm_rx")).disabled_by is RegistryEntryDisabler.USER
    tx = registry.async_get_entity_id("switch", DOMAIN, f"{first.entry_id}_lnm_tx")
    assert registry.async_get(tx).disabled_by is None
    sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{first.entry_id}_lnm")
    assert registry.async_get(sensor).disabled_by is None

    runtime = hass.data[DOMAIN][entry.entry_id]
    saved: dict = {}
    view = LnmView(LnmSupport(True, "", "2.0.0", True), (), ("switch:0",))

    async def _read(_entry_id):
        return view

    async def _save(_entry_id, change):
        saved["device"] = change
        return LnmResult("ok", "")

    def _start(entry_ids, change):
        saved["ids"] = list(entry_ids)
        saved["bulk"] = change
        return len(entry_ids)

    runtime.read_device_lnm = _read
    runtime.save_device_lnm = _save
    runtime.start_lnm_apply = _start

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "lnm" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lnm"})
    assert result["step_id"] == "lnm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"target": "device"})
    assert result["step_id"] == "lnm_device"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"device": first.entry_id})
    assert result["step_id"] == "lnm_instance"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"instance": "new", "delete": False})
    assert result["step_id"] == "lnm_edit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "addr": DEFAULT_ADDR,
            "tx_enable": True,
            "tx_components": "switch:0",
            "rx_enable": False,
            "rpc_enable": True,
        },
    )
    assert result["step_id"] == "lnm_copy"
    assert saved["device"]["addr"] == DEFAULT_ADDR
    assert saved["device"]["tx_enable"] is True
    assert saved["device"]["rpc_enable"] is True
    assert saved["device"]["filter_components"] is False
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"group": "same_model"})
    assert result["step_id"] == "bulk_confirm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == "abort"
    assert result["reason"] == "lnm_started"
    assert saved["ids"] == [second.entry_id]
    assert saved["bulk"]["filter_components"] is True
    assert saved["bulk"]["addr"] == DEFAULT_ADDR
    assert "instance_id" not in saved["bulk"]


async def test_bulk_flow_sends_only_the_ticked_setting(hass, monkeypatch) -> None:
    async def _offline(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr("custom_components.shelly_bulk.runtime.FleetRuntime._connect_with_retries", _offline)
    entry = _entry()
    entry.add_to_hass(hass)
    shelly = MockConfigEntry(
        domain="shelly",
        unique_id="00000000000A",
        title="Porch",
        data={CONF_HOST: "192.0.2.10", CONF_PORT: 80, "model": "S3SW-001P8EU"},
    )
    shelly.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    runtime = hass.data[DOMAIN][entry.entry_id]
    started: dict = {}

    def _start(entry_ids, change):
        started["ids"] = list(entry_ids)
        started["change"] = change
        return len(entry_ids)

    runtime.start_lnm_apply = _start
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lnm"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"target": "group"})
    assert result["step_id"] == "lnm_group"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"group": "all"})
    assert result["step_id"] == "bulk_confirm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "lnm_bulk"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "addr": "",
            "change_tx_enable": False,
            "tx_enable": True,
            "change_tx_components": False,
            "tx_components": "switch:0",
            "change_rx_enable": True,
            "rx_enable": True,
            "change_rpc_enable": False,
            "rpc_enable": False,
            "change_delete": False,
        },
    )
    assert result["reason"] == "lnm_started"
    assert started["change"] == {
        "action": "upsert",
        "addr": DEFAULT_ADDR,
        "filter_components": True,
        "rx_enable": True,
    }
    assert started["ids"] == [shelly.entry_id]


async def test_unsupported_device_aborts_with_the_reason(hass, monkeypatch) -> None:
    async def _offline(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr("custom_components.shelly_bulk.runtime.FleetRuntime._connect_with_retries", _offline)
    entry = _entry()
    entry.add_to_hass(hass)
    shelly = MockConfigEntry(
        domain="shelly",
        unique_id="00000000000A",
        title="Plus",
        data={CONF_HOST: "192.0.2.10", CONF_PORT: 80, "model": "SNSW-001P16EU"},
    )
    shelly.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    runtime = hass.data[DOMAIN][entry.entry_id]

    async def _read(_entry_id):
        return LnmView(LnmSupport(False, EOL_REASON, "1.4.4", False), (), ())

    runtime.read_device_lnm = _read
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "lnm"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"target": "device"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"device": shelly.entry_id})
    assert result["type"] == "abort"
    assert result["reason"] == "lnm_unsupported"
    assert result["description_placeholders"]["reason"] == EOL_REASON
