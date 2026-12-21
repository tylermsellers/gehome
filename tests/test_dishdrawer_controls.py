"""Offline tests for scoped, ordered DishDrawer settings."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gehomesdk import (
    DishDrawer,
    DishDrawerController,
    DishDrawerModifier,
    DishDrawerProgram,
    GeWebsocketClient,
)


def _controller(drawer: DishDrawer):
    client = SimpleNamespace(user_id="test", async_erd_request=AsyncMock(), async_event=AsyncMock())
    appliance = SimpleNamespace(
        mac_addr="001122334455",
        client=client,
        get_erd_value=lambda code: "DDD195US",
        update_erd_values=lambda updates: updates,
    )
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


def test_lower_drawer_never_sends_or_reads_before_verification():
    async def run():
        ctrl, client, _ = _controller(DishDrawer.LOWER)
        with pytest.raises(NotImplementedError, match="Lower-drawer writes are disabled"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        client.async_erd_request.assert_not_awaited()
        ctrl._snapshot.assert_not_awaited()
    asyncio.run(run())


def test_preflight_refuses_remote_off_and_unknown_modifier():
    async def run():
        ctrl, client, state = _controller(DishDrawer.UPPER)
        state[ctrl.setting_code.value] = "b00002"
        with pytest.raises(RuntimeError, match="preflight"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        client.async_erd_request.assert_not_awaited()
        state[ctrl.setting_code.value] = "b00082"
        state[ctrl.modifier_code.value] = "02"
        with pytest.raises(RuntimeError, match="preflight"):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.EXTRA_DRY, 1)
        client.async_erd_request.assert_not_awaited()
    asyncio.run(run())


def test_remote_turning_off_between_writes_stops_remaining_steps():
    async def run():
        ctrl, client, state = _controller(DishDrawer.UPPER)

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
        with pytest.raises(ValueError):
            await ctrl.apply(DishDrawerProgram.MEDIUM, DishDrawerModifier.NONE, 3)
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
        appliance = SimpleNamespace(
            mac_addr="001122334455",
            client=client,
            get_erd_value=lambda code: "DDD195US",
            update_erd_values=lambda updates: updates,
        )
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
