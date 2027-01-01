"""Exercise the real aiohttp transport against an isolated loopback server."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

import stubs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components"))

from fosi_audio import api, const, events  # noqa: E402
from fosi_audio.coordinator import FosiCoordinator  # noqa: E402
from fosi_audio.media_player import FosiMediaPlayer  # noqa: E402


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.responses = {}
        self.commands = []
        self.write_reply = None
        self.queues = []
        self.event_replies = asyncio.Queue()
        app = web.Application()
        app.router.add_get("/api/getData", self.read)
        app.router.add_post("/api/setData", self.write)
        app.router.add_post("/api/event/modifyQueue", self.modify)
        app.router.add_get("/api/event/pollQueue", self.poll)
        self.server = TestServer(app, host="127.0.0.1", handler_cancellation=True)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.session = aiohttp.ClientSession()
        self.addAsyncCleanup(self.session.close)
        host = f"127.0.0.1:{self.server.port}"
        self.client = api.NsdkClient(host, self.session, timeout=1)
        self.hass = SimpleNamespace(async_create_background_task=asyncio.create_task)
        self.entry = stubs.ConfigEntry(data={"host": host})
        self.co = FosiCoordinator(self.hass, self.entry, self.client, 60)

    async def read(self, request):
        self.requests.append(request.raw_path)
        path = request.query["path"]
        if path not in self.responses:
            return web.json_response({"error": {"name": "invalidPath"}}, status=500)
        data = self.responses[path]
        if callable(data):
            return await data()
        if isinstance(data, web.Response):
            return data
        return web.json_response(data)

    async def write(self, request):
        self.commands.append(await request.json())
        if self.write_reply is not None:
            return self.write_reply
        return web.Response(status=503, text="busy")

    async def modify(self, request):
        payload = await request.json()
        self.queues.append(payload)
        return web.json_response(payload["queueId"] or f"id/{len(self.queues)}")

    async def poll(self, request):
        self.requests.append(request.raw_path)
        result = await self.event_replies.get()
        if isinstance(result, web.Response):
            return result
        return web.json_response(result)

    async def test_wire_encoding_and_setup(self):
        self.responses = {
            "settings:/system/productName": [api.encode("Fosi S3")],
            const.SOURCE_STATE_PATH: [api.encode(1)],
            const.MUTE_PATH: [api.encode(False)],
            const.VOLUME_PATH: [api.encode(40)],
            const.VOLUME_MAP_PATH: [
                {"type": "doubleList", "doubleList": list(range(-100, 1))}
            ],
            const.PLAYER_DATA_PATH: [
                {
                    "type": "playLogicData",
                    "playLogicData": {
                        "state": "stopped",
                        "error": "",
                    },
                }
            ],
        }
        await self.co.async_load_static()
        self.co.data = await self.co._async_update_data()
        player = FosiMediaPlayer(self.co, self.entry)
        self.assertEqual(self.co.identity["model"], "Fosi S3")
        self.assertEqual(player.state, "idle")
        self.assertEqual(player.volume_level, 0.4)
        self.assertEqual(player.source, "Bluetooth")
        self.assertIn("path=settings%3A%2Fsystem%2FproductName&", self.requests[0])
        self.assertEqual(self.co.last_poll_reads, 4)
        self.requests.clear()
        await self.co._async_update_data()
        self.assertEqual(len(self.requests), 4)

    async def test_airplay_unknown_time_then_zero_over_http(self):
        player = FosiMediaPlayer(self.co, self.entry)
        self.co.apply_update(play_time=100570)
        self.responses[const.PLAY_TIME_PATH] = [{"type": "i64_", "i64_": -1}]
        self.co.data = await self.co._async_update_data()
        self.assertIsNone(player.media_position)
        self.assertIsNone(player.media_position_updated_at)
        self.assertFalse(self.co.last_poll_errors)
        self.assertEqual(self.co.last_poll_reads, 1)
        self.responses[const.PLAY_TIME_PATH] = [{"type": "i64_", "i64_": 0}]
        self.co.data = await self.co._async_update_data()
        self.assertEqual(player.media_position, 0.0)
        self.assertIsNotNone(player.media_position_updated_at)
        self.assertFalse(self.commands)

    async def test_optional_identity_error_does_not_block_a_verified_s3(self):
        self.responses = {
            "settings:/system/productName": [api.encode("Fosi S3")],
            "settings:/system/serialNumber": web.Response(status=503),
            "settings:/system/versionNumber": [api.encode("1.0")],
            "settings:/system/primaryMacAddress": [api.encode("aa:bb:cc:dd:ee:ff")],
        }
        identity = await self.client.async_verify()
        self.assertEqual(identity["model"], "Fosi S3")
        self.assertIsNone(identity["serial"])
        self.assertEqual(identity["sw_version"], "1.0")
        self.assertEqual(identity["mac"], "aa:bb:cc:dd:ee:ff")

    async def test_unknown_identity_with_transient_error_is_retryable(self):
        self.responses["settings:/deviceName"] = web.Response(status=503)
        with self.assertRaises(api.NsdkError) as result:
            await self.client.async_verify()
        self.assertNotIsInstance(result.exception, api.NsdkUnsupportedError)

    async def test_transient_mac_failure_must_not_create_host_only_identity(self):
        self.responses["settings:/system/productName"] = [api.encode("Fosi S3")]
        self.responses["settings:/system/primaryMacAddress"] = web.Response(status=503)
        with self.assertRaises(api.NsdkError):
            await self.client.async_verify()

    async def test_null_identity_does_not_verify_device(self):
        self.responses["settings:/system/productName"] = [None]
        with self.assertRaises(api.NsdkError):
            await self.client.async_verify()

    async def test_empty_identity_tree_is_rejected(self):
        with self.assertRaises(api.NsdkUnsupportedError):
            await self.client.async_verify()

    async def test_dual_stack_url_authority(self):
        from yarl import URL

        for host, expected in (
            ("2001:db8::4", "2001:db8::4"),
            ("[2001:db8::4]", "2001:db8::4"),
            ("192.0.2.4", "192.0.2.4"),
            ("127.0.0.1:8123", "127.0.0.1"),
        ):
            client = api.NsdkClient(host, self.session)
            url = URL(
                client._url("/getData", {"path": const.VOLUME_PATH}), encoded=True
            )
            self.assertEqual(url.raw_host, expected)
            self.assertEqual(url.port, 8123 if host.endswith(":8123") else 80)

    async def test_invalid_replies_do_not_erase_volume(self):
        self.responses[const.MUTE_PATH] = [api.encode(True)]
        self.co.data = {"volume": 54}
        self.co._volume_map_settled = True
        for bad in [
            web.Response(body=b"\xff", content_type="application/json"),
            web.Response(text="not JSON"),
            web.Response(status=204),
            web.Response(status=503, text="busy"),
            [],
            [None],
            [{"type": []}],
            [{"type": "i32_"}],
        ]:
            with self.subTest(bad=bad):
                self.responses[const.VOLUME_PATH] = bad
                self.co.data = await self.co._async_update_data()
                self.assertEqual(self.co.data, {"volume": 54, "mute": True})
                self.assertEqual(list(self.co.last_poll_errors), ["volume"])

    async def test_timeout_isolated_and_next_poll_recovers(self):
        unblock = asyncio.Event()

        async def slow():
            await unblock.wait()
            return web.json_response([api.encode(18)])

        self.client._timeout = 0.15
        self.responses[const.VOLUME_PATH] = slow
        self.responses[const.SOURCE_STATE_PATH] = [api.encode(4)]
        self.co.data = {"volume": 12}
        try:
            self.co.data = await self.co._async_update_data()
        finally:
            unblock.set()
        self.assertEqual(self.co.data, {"source": 4, "volume": 12})
        self.assertEqual(self.co.last_poll_errors, {"volume": "TimeoutError"})
        self.responses[const.VOLUME_PATH] = [api.encode(36)]
        self.assertEqual((await self.co._async_update_data())["volume"], 36)

    async def test_rejected_write_is_never_repeated_or_published(self):
        self.co.data = {"volume": 20}
        self.responses[const.VOLUME_PATH] = [api.encode(20)]
        with self.assertRaises(stubs.HomeAssistantError):
            await FosiMediaPlayer(self.co, self.entry).async_volume_up()
        self.assertEqual(self.co.data, {"volume": 20})
        self.assertEqual(
            self.commands,
            [{"path": const.VOLUME_PATH, "role": "value", "value": api.encode(21)}],
        )
        self.assertFalse(self.co.command_lock.locked())

    async def test_volume_down_uses_device_even_after_failed_poll(self):
        self.co.data = {"volume": 80}
        self.responses[const.SOURCE_STATE_PATH] = [api.encode(1)]
        self.responses[const.VOLUME_PATH] = web.Response(status=503)
        self.co.data = await self.co._async_update_data()
        self.assertEqual(self.co.data["volume"], 80)
        self.responses[const.VOLUME_PATH] = [api.encode(12)]
        self.write_reply = web.Response(status=204)
        await FosiMediaPlayer(self.co, self.entry).async_volume_down()
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0]["value"], api.encode(11))
        self.assertEqual(self.co.data["volume"], 11)

    async def test_volume_down_sends_no_command_on_read_failure(self):
        self.co.data = {"volume": 80}
        self.responses[const.VOLUME_PATH] = web.Response(status=503)
        with self.assertRaises(stubs.HomeAssistantError):
            await FosiMediaPlayer(self.co, self.entry).async_volume_down()
        self.assertEqual(self.commands, [])
        self.assertFalse(self.co.command_lock.locked())

    async def test_real_queue_recovery_and_unsubscribe(self):
        listener = events.FosiEventListener(self.co, self.client)
        changed = asyncio.Event()
        self.co.async_update_listeners = changed.set
        await self.event_replies.put({"error": "queue gone"})
        await self.event_replies.put(
            [{"path": const.VOLUME_PATH, "itemValue": api.encode(22)}]
        )
        with patch.object(events, "BACKOFF_START", 0.01):
            listener.start()
            try:
                await asyncio.wait_for(changed.wait(), 3)
                self.assertEqual(self.co.data["volume"], 22)
                self.assertTrue(listener.subscribed)
            finally:
                await listener.async_stop()
                await self.event_replies.put([])
        self.assertFalse(listener.subscribed)
        self.assertEqual(listener.failures, 1)
        self.assertEqual([q["queueId"] for q in self.queues], ["", "id/1", "", "id/3"])
        self.assertEqual(self.queues[2]["subscribe"], self.queues[3]["unsubscribe"])
        self.assertIn("queueId=id%2F1&timeout=30&", self.requests[0])

    async def test_idle_queue_uses_seconds_with_http_margin(self):
        from unittest.mock import AsyncMock
        from urllib.parse import parse_qs, urlsplit

        with patch.object(
            self.client, "_request", new=AsyncMock(return_value=[])
        ) as send:
            for ms, seconds in [(1, 1), (1500, 2), (5000, 5), (30000, 30)]:
                self.assertEqual(await self.client.poll_queue("q/1", ms), [])
                url = send.await_args.args[0]
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params["timeout"], [str(seconds)])
                self.assertEqual(params["queueId"], ["q/1"])
                self.assertEqual(
                    send.await_args.kwargs["timeout"], seconds + api.POLL_TIMEOUT_MARGIN
                )

    async def test_redirect_does_not_replay_toggle(self):
        self.write_reply = web.Response(
            status=307, headers={"Location": "/api/setData"}
        )
        with self.assertRaises(api.NsdkError):
            await self.client.activate(const.PLAYER_CONTROL_PATH, {"control": "pause"})
        self.assertEqual(len(self.commands), 1)

    async def test_error_envelope_with_success_status_is_rejected(self):
        self.write_reply = web.json_response({"error": {"name": "busy"}})
        with self.assertRaises(api.NsdkError):
            await self.client.write(const.VOLUME_PATH, 42)
        self.assertEqual(len(self.commands), 1)

    async def test_closed_port_and_recovery(self):
        """Reopen the exact same endpoint with the same client and coordinator."""
        port = self.server.port
        await self.server.close()
        with patch("fosi_audio.coordinator.RECONNECT_DELAY", 0):
            with self.assertRaises(stubs.UpdateFailed):
                await self.co._async_update_data()
        self.assertEqual(list(self.co.last_poll_errors), ["source", "mute"])
        self.assertTrue(self.co.last_poll_truncated)
        self.assertFalse(self.co.dead_paths)
        app = web.Application()
        app.router.add_get("/api/getData", self.read)
        async with TestServer(app, host="127.0.0.1", port=port):
            self.responses[const.SOURCE_STATE_PATH] = [api.encode(3)]
            self.responses[const.VOLUME_PATH] = [api.encode(27)]
            data = await self.co._async_update_data()
            self.assertEqual(data, {"source": 3, "volume": 27})
            self.assertEqual(self.co.last_poll_errors, {})


if __name__ == "__main__":
    unittest.main()
