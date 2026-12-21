"""Offline tests for scoped, ordered DishDrawer settings."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gehomesdk import (
    DishDrawer,
    DishDrawerController,
    DishDrawerModifier,
    DishDrawerProgram,
    ErdCode,
    GeAppliance,
    GeWebsocketClient,
)


def _controller(drawer: DishDrawer):
    client = SimpleNamespace(user_id="test", async_erd_request=AsyncMock(), async_event=AsyncMock())
    appliance = MagicMock(spec=GeAppliance)
    appliance.mac_addr = "001122334455"
    appliance.client = client
    appliance.get_erd_value.side_effect = lambda code: "DDD195US"
    appliance.update_erd_values.side_effect = lambda updates: updates
    controller = DishDrawerController(appliance, drawer)
    state = {
        controller.setting_code.value: "b00082",
        controller.modifier_code.value: "00",
    }

    async def snapshot():
        return state.copy()

    async def write(method, path, body):
        state[body["erd"]] = body["value"]

    controller._snapshot = AsyncMock(side_effect=snapshot)
    client.async_erd_request.side_effect = write
    return controller, client, state


def test_apply_writes_in_order_and_preserves_unrelated_bits():
    async def run():
        ctrl, client, state = _controller(DishDrawer.UPPER)
        await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        calls = client.async_erd_request.await_args_list
        assert [call.args[2]["erd"] for call in calls] == [
            ctrl.setting_code.value, ctrl.modifier_code.value, ctrl.setting_code.value
        ]
        assert [call.args[2]["value"] for call in calls] == ["b00084", "40", "b10084"]
        assert state[ctrl.setting_code.value] == "b10084"
    asyncio.run(run())


def test_lower_drawer_writes_only_lower_registers_in_order():
    async def run():
        ctrl, client, state = _controller(DishDrawer.LOWER)
        state[ctrl.modifier_code.value] = "80"
        await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        calls = client.async_erd_request.await_args_list
        assert [call.args[2]["erd"] for call in calls] == [
            ErdCode.DISHWASHER_USER_SETTING.value,
            ErdCode.DISHWASHER_UNKNOWN_3086.value,
            ErdCode.DISHWASHER_USER_SETTING.value,
        ]
        assert [call.args[2]["value"] for call in calls] == ["b00084", "c0", "b10084"]
        assert state[ctrl.setting_code.value] == "b10084"
    asyncio.run(run())


def test_lower_drawer_rejects_other_models_before_io():
    async def run():
        ctrl, client, _ = _controller(DishDrawer.LOWER)
        with patch.object(ctrl.appliance, "get_erd_value", return_value="DDD196US"), \
                patch.object(ctrl, "_snapshot", new_callable=AsyncMock) as snapshot:
            with pytest.raises(ValueError, match="model is not supported"):
                await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
            snapshot.assert_not_awaited()
        client.async_erd_request.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("drawer", [DishDrawer.UPPER, DishDrawer.LOWER])
@pytest.mark.parametrize("hours", range(13))
def test_delay_encodes_all_supported_hours_without_changing_other_bits(drawer, hours):
    async def run():
        ctrl, client, state = _controller(drawer)
        await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, hours)
        assert state[ctrl.setting_code.value] == f"{0xb00084 | hours << 16:06x}"
        if hours:
            assert client.async_erd_request.await_args_list[-1].args[2]["erd"] == (
                ctrl.setting_code.value
            )
    asyncio.run(run())


@pytest.mark.parametrize("drawer", [DishDrawer.UPPER, DishDrawer.LOWER])
def test_preflight_refuses_remote_off_and_unknown_modifier(drawer):
    async def run():
        ctrl, client, state = _controller(drawer)
        state[ctrl.setting_code.value] = "b00002"
        with pytest.raises(RuntimeError, match="preflight"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        client.async_erd_request.assert_not_awaited()
        state[ctrl.setting_code.value] = "b00082"
        state[ctrl.modifier_code.value] = "06"
        with pytest.raises(RuntimeError, match="preflight"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        client.async_erd_request.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("drawer", [DishDrawer.UPPER, DishDrawer.LOWER])
@pytest.mark.parametrize(
    ("program", "bits"),
    [
        (DishDrawerProgram.HEAVY, 0x02),
        (DishDrawerProgram.MEDIUM, 0x04),
        (DishDrawerProgram.ECO, 0x0C),
        (DishDrawerProgram.FAST, 0x12),
        (DishDrawerProgram.DELICATE, 0x10),
        (DishDrawerProgram.RINSE, 0x0E),
    ],
)
def test_program_values_preserve_other_bits(drawer, program, bits):
    async def run():
        ctrl, _, state = _controller(drawer)
        await ctrl.apply(program, DishDrawerModifier.NONE, 0)
        assert state[ctrl.setting_code.value] == f"{0xB00080 | bits:06x}"

    asyncio.run(run())


@pytest.mark.parametrize("drawer", [DishDrawer.UPPER, DishDrawer.LOWER])
@pytest.mark.parametrize(
    ("initial", "modifier", "expected"),
    [
        ("82", DishDrawerModifier.EXTRA_DRY, "c0"),
        ("c0", DishDrawerModifier.QUICK, "82"),
        ("84", DishDrawerModifier.NONE, "80"),
        ("82", DishDrawerModifier.SANITIZE, "84"),
    ],
)
def test_modifier_updates_preserve_other_bits(drawer, initial, modifier, expected):
    async def run():
        ctrl, _, state = _controller(drawer)
        state[ctrl.modifier_code.value] = initial
        await ctrl.apply(DishDrawerProgram.MEDIUM, modifier, 0)
        assert state[ctrl.modifier_code.value] == expected

    asyncio.run(run())


@pytest.mark.parametrize("drawer", [DishDrawer.UPPER, DishDrawer.LOWER])
def test_modifier_becoming_ambiguous_after_preflight_stops_write(drawer):
    async def run():
        ctrl, client, state = _controller(drawer)

        async def change_modifier(method, path, body):
            state[body["erd"]] = body["value"]
            state[ctrl.modifier_code.value] = "46"

        client.async_erd_request.side_effect = change_modifier
        with pytest.raises(RuntimeError, match="modifier.*partially applied"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.QUICK, 1)
        assert client.async_erd_request.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("drawer", [DishDrawer.UPPER, DishDrawer.LOWER])
def test_remote_turning_off_between_writes_stops_remaining_steps(drawer):
    async def run():
        ctrl, client, state = _controller(drawer)

        async def write(method, path, body):
            state[body["erd"]] = body["value"]
            state[ctrl.setting_code.value] = "b00004"

        client.async_erd_request.side_effect = write
        with pytest.raises(RuntimeError, match="modifier.*partially applied"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        assert client.async_erd_request.await_count == 1
    asyncio.run(run())


def test_invalid_selections_and_lost_write_never_retry():
    async def run():
        ctrl, client, _ = _controller(DishDrawer.UPPER)
        for invalid in (-1, 13, True):
            with pytest.raises(ValueError):
                await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.NONE, invalid)
        client.async_erd_request.assert_not_awaited()
        client.async_erd_request.side_effect = TimeoutError()
        with pytest.raises(RuntimeError, match="program.*partially applied"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.NONE, 1)
        assert client.async_erd_request.await_count == 1
    asyncio.run(run())


def test_correlated_transport_runs_all_three_steps_without_network():
    async def run():
        client = GeWebsocketClient("test", "test")
        client.credentials = {"userId": "test", "endpoint": "wss://example.com"}
        appliance = MagicMock(spec=GeAppliance)
        appliance.mac_addr = "001122334455"
        appliance.client = client
        appliance.get_erd_value.side_effect = lambda code: "DDD195US"
        appliance.update_erd_values.side_effect = lambda updates: updates
        ctrl = DishDrawerController(appliance, DishDrawer.UPPER)
        state = {ctrl.setting_code.value: "b00082", ctrl.modifier_code.value: "04"}
        writes = []

        async def send(method, path, request_id, body):
            response = {"kind": "websocket#api", "id": request_id, "success": True}
            if method == "POST":
                writes.append(body["erd"])
                state[body["erd"]] = body["value"]
                if len(writes) == 1:
                    state[ctrl.modifier_code.value] = "00"
            else:
                response["body"] = {
                    "kind": "appliance#erdList",
                    "applianceId": appliance.mac_addr,
                    "items": [{"erd": code, "value": value} for code, value in state.items()],
                }
            await client._process_message(json.dumps(response))

        with patch.object(GeWebsocketClient, "available", new_callable=lambda: property(lambda self: True)), \
                patch.object(client, "_send_api_request", side_effect=send):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.SANITIZE, 1)
        assert writes == [ctrl.setting_code.value, ctrl.modifier_code.value, ctrl.setting_code.value]
        assert state[ctrl.setting_code.value] == "b10084"
        assert state[ctrl.modifier_code.value] == "04"
    asyncio.run(run())
