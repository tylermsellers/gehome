"""Model-specific, bounded controls for the DDD195US upper DishDrawer."""

import asyncio
import string
from enum import Enum

from .clients.const import EVENT_APPLIANCE_STATE_CHANGE, EVENT_APPLIANCE_UPDATE_RECEIVED
from .erd import ErdCode, ErdCodeType
from .exception import GeException
from .ge_appliance import GeAppliance


class DishDrawerProgram(Enum):
    """Programs verified on the DDD195US upper drawer."""

    HEAVY = 0x02
    MEDIUM = 0x04


class DishDrawerModifier(Enum):
    """Modifiers verified on the DDD195US upper drawer."""

    EXTRA_DRY = 0x40
    SANITIZE = 0x04


class DishDrawerUpperController:
    """Write supported settings using correlated snapshots and bounded verification.

    A cloud response is not an atomic device transaction; a physical or external
    client can still change settings between the read and write.
    """

    def __init__(self, appliance: GeAppliance) -> None:
        self.appliance = appliance
        self._lock = asyncio.Lock()

    @staticmethod
    def program(raw: str) -> DishDrawerProgram | None:
        """Decode a program; unverified values are not mapped."""
        try:
            return DishDrawerProgram(int(raw, 16) & 0x1E)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def modifier(raw: str) -> DishDrawerModifier | None:
        """Decode a modifier; unverified combinations are not mapped."""
        try:
            return DishDrawerModifier(int(raw, 16) & 0x46)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def delay_hours(raw: str) -> int | None:
        """Return the delay field, or None for a malformed cached setting."""
        if not isinstance(raw, str) or len(raw) != 6 or any(c not in string.hexdigits for c in raw):
            return None
        return (int(raw, 16) & 0x0F0000) >> 16

    async def set_program(self, program: DishDrawerProgram) -> None:
        """Set a verified program."""
        if not isinstance(program, DishDrawerProgram):
            raise TypeError("Unsupported DishDrawer program")
        await self._set(ErdCode.DISHWASHER_UPPER_USER_SETTING, 0x1E, program.value)

    async def set_modifier(self, modifier: DishDrawerModifier) -> None:
        """Set a verified modifier, refusing an unverified active modifier bit."""
        if not isinstance(modifier, DishDrawerModifier):
            raise TypeError("Unsupported DishDrawer modifier")
        await self._set(ErdCode.DISHWASHER_UPPER_UNKNOWN_3222, 0x44, modifier.value, reject=0x02)

    async def set_delay_hours(self, hours: int) -> None:
        """Set a one- or two-hour delay, which can arm the appliance immediately."""
        if type(hours) is not int or hours not in (1, 2):
            raise ValueError("Only one- and two-hour delays are supported")
        await self._set(ErdCode.DISHWASHER_UPPER_USER_SETTING, 0x0F0000, hours << 16)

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

    async def _set(self, code: ErdCode, mask: int, value: int, *, reject: int = 0) -> None:
        async with self._lock:
            appliance = self.appliance
            if appliance.get_erd_value(ErdCode.MODEL_NUMBER) != "DDD195US":
                raise ValueError("DishDrawer model is not supported")
            raw = (await self._snapshot()).get(code.value.lower())
            width = 2 if code == ErdCode.DISHWASHER_UPPER_UNKNOWN_3222 else 6
            if not raw or len(raw) != width or any(c not in string.hexdigits for c in raw):
                raise ValueError("DishDrawer setting is missing or malformed")
            current = int(raw, 16)
            if current & reject:
                raise ValueError("An unverified DishDrawer modifier is active")
            target = (current & ~mask) | value
            if current == target:
                await self._publish(code, raw)
                return
            encoded = f"{target:0{len(raw)}x}"
            erd = code.value
            try:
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
                        if observed is not None and int(observed, 16) & mask == value:
                            await self._publish(code, observed)
                            return
                    except ValueError:
                        pass
            except (GeException, ValueError, TypeError, TimeoutError, ConnectionError) as err:
                raise TimeoutError("DishDrawer write was not confirmed; its final state is unknown") from err
            raise TimeoutError("DishDrawer setting was not confirmed; its final state is unknown")

    async def _publish(self, code: ErdCode, raw: str) -> None:
        """Publish confirmed state through the existing SDK update events."""
        updates: dict[ErdCodeType, str] = {code: raw}
        changes = self.appliance.update_erd_values(updates)
        if changes:
            await self.appliance.client.async_event(
                EVENT_APPLIANCE_STATE_CHANGE, [self.appliance, changes]
            )
        await self.appliance.client.async_event(
            EVENT_APPLIANCE_UPDATE_RECEIVED, [self.appliance, updates]
        )
