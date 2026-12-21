"""Offline tests for scoped DishDrawer settings."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gehomesdk import (
    DishDrawerModifier,
    DishDrawerProgram,
    DishDrawerUpperController,
    ErdCode,
)


def _controller(*snapshots: dict[str, str], model: str = "DDD195US"):
    client = SimpleNamespace(user_id="test", async_erd_request=AsyncMock(), async_event=AsyncMock())
    appliance = SimpleNamespace(
        mac_addr="001122334455",
        client=client,
        get_erd_value=lambda code: model,
        update_erd_values=lambda updates: updates,
    )
    controller = DishDrawerUpperController(appliance)
    controller._snapshot = AsyncMock(side_effect=snapshots)
    return controller, client


def test_program_write_preserves_other_bits_and_retries_stale_snapshot():
    async def run():
        code = ErdCode.DISHWASHER_UPPER_USER_SETTING.value
        ctrl, client = _controller({code: "b00302"}, {code: "b00302"}, {code: "b00304"})
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("gehomesdk.dishdrawer.asyncio.sleep", AsyncMock())
            await ctrl.set_program(DishDrawerProgram.MEDIUM)
        assert client.async_erd_request.await_count == 1
        assert client.async_erd_request.await_args.args[2]["value"] == "b00304"
        assert ctrl._snapshot.await_count == 3
        assert client.async_event.await_count == 2
    asyncio.run(run())


def test_modifier_unknown_bit_and_model_fail_without_writes():
    async def run():
        code = ErdCode.DISHWASHER_UPPER_UNKNOWN_3222.value
        ctrl, client = _controller({code: "02"})
        with pytest.raises(ValueError, match="unverified"):
            await ctrl.set_modifier(DishDrawerModifier.EXTRA_DRY)
        client.async_erd_request.assert_not_awaited()
        ctrl, client = _controller(model="OTHER")
        with pytest.raises(ValueError, match="model"):
            await ctrl.set_delay_hours(1)
        client.async_erd_request.assert_not_awaited()
    asyncio.run(run())


def test_timeout_and_malformed_snapshot_fail_closed():
    async def run():
        code = ErdCode.DISHWASHER_UPPER_USER_SETTING.value
        ctrl, client = _controller({code: "junk"})
        with pytest.raises(ValueError, match="malformed"):
            await ctrl.set_delay_hours(1)
        client.async_erd_request.assert_not_awaited()
        ctrl, client = _controller(*([{code: "b00004"}] * 6))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("gehomesdk.dishdrawer.asyncio.sleep", AsyncMock())
            with pytest.raises(TimeoutError, match="final state is unknown"):
                await ctrl.set_delay_hours(1)
        assert client.async_erd_request.await_count == 1
    asyncio.run(run())


def test_lost_write_response_reports_unknown_without_retry():
    async def run():
        code = ErdCode.DISHWASHER_UPPER_USER_SETTING.value
        ctrl, client = _controller({code: "b00004"})
        client.async_erd_request.side_effect = TimeoutError()
        with pytest.raises(TimeoutError, match="final state is unknown"):
            await ctrl.set_delay_hours(1)
        assert client.async_erd_request.await_count == 1
        assert ctrl._snapshot.await_count == 1
    asyncio.run(run())


def test_unverified_values_not_mislabeled():
    assert DishDrawerUpperController.program("000012") is None
    assert DishDrawerUpperController.modifier("02") is None
    assert DishDrawerUpperController.delay_hours("b10004") == 1
    assert DishDrawerUpperController.delay_hours("invalid") is None
