"""Model-scoped, bounded DishDrawer settings."""

import asyncio
import string
from enum import Enum

from .clients.const import EVENT_APPLIANCE_STATE_CHANGE, EVENT_APPLIANCE_UPDATE_RECEIVED
from .erd import ErdCode, ErdCodeType
from .exception import GeException
from .ge_appliance import GeAppliance


class DishDrawer(Enum):
    """Drawer whose settings should be applied."""

    LOWER = "lower"
    UPPER = "upper"


class DishDrawerProgram(Enum):
    """Supported wash programs."""

    HEAVY = 0x02
    MEDIUM = 0x04


class DishDrawerModifier(Enum):
    """Supported wash modifiers."""

    NONE = 0x00
    EXTRA_DRY = 0x40
    SANITIZE = 0x04


class DishDrawerRemoteDisabledError(ValueError):
    """The drawer is not enabled for remote control."""


class DishDrawerController:
    """Apply all selected settings in order, using correlated cloud snapshots.

    The appliance uses separate registers; this is not an atomic transaction.
    Another client can also change settings between a snapshot and a write.
    """

    def __init__(self, appliance: GeAppliance, drawer: DishDrawer) -> None:
        if not isinstance(drawer, DishDrawer):
            raise TypeError("Unsupported drawer")
        self.appliance = appliance
        self.drawer = drawer
        self._lock = asyncio.Lock()
        self.setting_code = (
            ErdCode.DISHWASHER_UPPER_USER_SETTING
            if drawer == DishDrawer.UPPER else ErdCode.DISHWASHER_USER_SETTING
        )
        self.modifier_code = (
            ErdCode.DISHWASHER_UPPER_UNKNOWN_3222
            if drawer == DishDrawer.UPPER else ErdCode.DISHWASHER_UNKNOWN_3086
        )

    async def apply(
        self, program: DishDrawerProgram, modifier: DishDrawerModifier, delay_hours: int
    ) -> None:
        """Set program, modifier, and delay; delay may arm the appliance."""
        if self.drawer == DishDrawer.LOWER:
            raise NotImplementedError(
                "Lower-drawer writes are disabled until DDD195US mappings are independently verified"
            )
        if not isinstance(program, DishDrawerProgram):
            raise TypeError("Unsupported DishDrawer program")
        if not isinstance(modifier, DishDrawerModifier):
            raise TypeError("Unsupported DishDrawer modifier")
        if type(delay_hours) is not int or delay_hours not in (0, 1, 2):
            raise ValueError("Only no delay, one hour, and two hours are supported")
        async with self._lock:
            if self.appliance.get_erd_value(ErdCode.MODEL_NUMBER) != "DDD195US":
                raise ValueError("DishDrawer model is not supported")
            stage = "preflight"
            try:
                snapshot = await self._snapshot()
                setting = self._value(snapshot.get(self.setting_code.value.lower()), 6)
                if not setting & 0x80:
                    raise DishDrawerRemoteDisabledError("Remote control is not enabled")
                if self._value(snapshot.get(self.modifier_code.value.lower()), 2) & 0x02:
                    raise ValueError("An unverified DishDrawer modifier is active")
                stage = "program"
                await self._set(self.setting_code, 0x1E, program.value)
                stage = "modifier"
                await self._set(self.modifier_code, 0x44, modifier.value, reject=0x02)
                stage = "delay"
                await self._set(self.setting_code, 0x0F0000, delay_hours << 16)
            except (GeException, ValueError, TypeError, TimeoutError, ConnectionError) as err:
                reason = " Remote control is not enabled." if isinstance(err, DishDrawerRemoteDisabledError) else ""
                raise RuntimeError(
                    f"DishDrawer {stage} was not confirmed; settings may be partially applied. "
                    f"Check the appliance before retrying.{reason}"
                ) from err

    async def _snapshot(self) -> dict[str, str]:
        appliance = self.appliance
        response = await appliance.client.async_erd_request(
            "GET", f"/v1/appliance/{appliance.mac_addr}/erd"
        )
        body = response.get("body")
        if not isinstance(body, dict) or body.get("kind") != "appliance#erdList":
            raise ValueError("Invalid DishDrawer state response")
        if str(body.get("applianceId", "")).upper() != appliance.mac_addr:
            raise ValueError("DishDrawer state response has the wrong appliance")
        items = body.get("items")
        if not isinstance(items, list):
            raise TypeError("DishDrawer state response is missing items")
        return {
            item["erd"].lower(): item["value"]
            for item in items
            if isinstance(item, dict) and isinstance(item.get("erd"), str)
            and isinstance(item.get("value"), str)
        }

    @staticmethod
    def _value(raw: str | None, width: int) -> int:
        if not raw or len(raw) != width or any(c not in string.hexdigits for c in raw):
            raise ValueError("DishDrawer setting is missing or malformed")
        return int(raw, 16)

    async def _set(self, code: ErdCode, mask: int, value: int, *, reject: int = 0) -> None:
        appliance = self.appliance
        snapshot = await self._snapshot()
        setting = self._value(snapshot.get(self.setting_code.value.lower()), 6)
        if not setting & 0x80:
            raise DishDrawerRemoteDisabledError("Remote control is not enabled")
        raw = snapshot.get(code.value.lower())
        width = 2 if code == self.modifier_code else 6
        current = self._value(raw, width)
        if current & reject:
            raise ValueError("An unverified DishDrawer modifier is active")
        target = (current & ~mask) | value
        if current == target:
            await self._publish(code, f"{current:0{width}x}")
            return
        encoded = f"{target:0{width}x}"
        erd = code.value
        await appliance.client.async_erd_request(
            "POST", f"/v1/appliance/{appliance.mac_addr}/erd/{erd}",
            {
                "kind": "appliance#erdListEntry",
                "userId": appliance.client.user_id,
                "applianceId": appliance.mac_addr,
                "erd": erd,
                "value": encoded,
                "ackTimeout": 10,
                "delay": 0,
            },
        )
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(1)
            observed = (await self._snapshot()).get(erd.lower())
            try:
                if observed is not None and self._value(observed, width) & mask == value:
                    await self._publish(code, observed)
                    return
            except ValueError:
                pass
        raise TimeoutError("DishDrawer setting was not confirmed")

    async def _publish(self, code: ErdCode, raw: str) -> None:
        updates: dict[ErdCodeType, str] = {code: raw}
        changes = self.appliance.update_erd_values(updates)
        if changes:
            await self.appliance.client.async_event(
                EVENT_APPLIANCE_STATE_CHANGE, [self.appliance, changes]
            )
        await self.appliance.client.async_event(
            EVENT_APPLIANCE_UPDATE_RECEIVED, [self.appliance, updates]
        )
