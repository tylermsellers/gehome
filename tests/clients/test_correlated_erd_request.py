"""Offline tests for correlated websocket responses."""

import asyncio
import json
from unittest.mock import patch

import pytest

from gehomesdk import GeRequestError, GeWebsocketClient


def test_request_waits_for_matching_response_and_cleans_up():
    async def run():
        client = GeWebsocketClient("test", "test")
        sent = []

        async def send(method, path, request_id, body):
            sent.append(request_id)

        with patch.object(GeWebsocketClient, "available", new_callable=lambda: property(lambda self: True)), \
                patch.object(client, "_send_api_request", side_effect=send):
            task = asyncio.create_task(client.async_erd_request("GET", "/erd", timeout=1))
            await asyncio.sleep(0)
            await client._process_message(json.dumps({"kind": "websocket#api", "id": "other"}))
            assert not task.done()
            await client._process_message(json.dumps({
                "kind": "websocket#api", "id": sent[0], "success": True, "body": {"ok": True},
            }))
            assert (await task)["body"] == {"ok": True}
            assert not client._correlated_requests
    asyncio.run(run())


def test_failure_and_timeout_are_reported():
    async def run():
        client = GeWebsocketClient("test", "test")
        sent = []

        async def send(method, path, request_id, body):
            sent.append(request_id)

        with patch.object(GeWebsocketClient, "available", new_callable=lambda: property(lambda self: True)), \
                patch.object(client, "_send_api_request", side_effect=send):
            task = asyncio.create_task(client.async_erd_request("GET", "/erd", timeout=1))
            await asyncio.sleep(0)
            await client._process_message(json.dumps({
                "kind": "websocket#api", "id": sent[0], "success": False, "code": 500,
            }))
            with pytest.raises(GeRequestError):
                await task
            with pytest.raises(TimeoutError):
                await client.async_erd_request("GET", "/erd", timeout=0.001)
            assert not client._correlated_requests
    asyncio.run(run())
