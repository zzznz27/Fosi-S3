"""Regression tests for polling, concurrent commands and event recovery."""

import asyncio
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import stubs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components"))

import fosi_audio as integration  # noqa: E402
from fosi_audio import api, const, events  # noqa: E402
from fosi_audio.coordinator import FosiCoordinator  # noqa: E402
from fosi_audio.media_player import FosiMediaPlayer  # noqa: E402


class StabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = SimpleNamespace(
            async_create_background_task=asyncio.create_task,
            config_entries=AsyncMock(),
        )
        self.entry = stubs.ConfigEntry(data={"host": "test"})
        self.client = Mock(
            host="test",
            read=AsyncMock(),
            write=AsyncMock(),
            activate=AsyncMock(),
            modify_queue=AsyncMock(),
            poll_queue=AsyncMock(),
        )
        self.co = FosiCoordinator(self.hass, self.entry, self.client, 60)
        self.co.async_update_listeners = Mock()
        self.co.volume_map = [-80.0 + i for i in range(81)]
        self.co.data = {"volume": 20, "source": 3, "play_time": 1000}
        self.player = FosiMediaPlayer(self.co, self.entry)
        self.listener = events.FosiEventListener(self.co, self.client)
        self.entry.runtime_data = integration.FosiRuntimeData(
            self.client, self.co, self.listener
        )

    def script(self, **values):
        replies = {const.POLL_PATHS[k]: v for k, v in values.items()}

        async def read(path):
            result = replies.get(path, api.NsdkPathError("invalidPath"))
            if isinstance(result, Exception):
                raise result
            return result

        self.client.read.side_effect = read

    async def test_existing_entry_retries_during_empty_startup_tree(self):
        with (
            patch.object(
                FosiCoordinator, "async_load_static",
                side_effect=api.NsdkUnsupportedError("no identity paths yet"),
            ),
            patch.object(events.FosiEventListener, "start") as start,
        ):
            with self.assertRaises(stubs.ConfigEntryNotReady):
                await integration.async_setup_entry(self.hass, self.entry)
        start.assert_not_called()
        self.hass.config_entries.async_forward_entry_setups.assert_not_awaited()

    async def test_new_device_still_rejects_an_unrecognised_server(self):
        from fosi_audio.config_flow import FosiConfigFlow

        flow = FosiConfigFlow()
        flow.hass = self.hass
        with patch.object(api.NsdkClient, "async_verify",
                          side_effect=api.NsdkUnsupportedError("no paths")):
            self.assertEqual(await flow._async_probe("test"), (None, "not_streamsdk"))

    async def test_missing_paths_rechecked_on_first_poll_after_outage(self):
        self.script(source=1)
        self.co.data = await self.co._async_update_data()
        self.assertIn(const.VOLUME_PATH, self.co.dead_paths)
        self.client.read.side_effect = api.NsdkConnectionError("offline")
        with patch("fosi_audio.coordinator.RECONNECT_DELAY", 0):
            with self.assertRaises(stubs.UpdateFailed):
                await self.co._async_update_data()
        self.co.last_update_success = False
        self.script(source=2, volume=26)
        data = await self.co._async_update_data()
        self.assertEqual(data["volume"], 26)
        self.assertNotIn(const.VOLUME_PATH, self.co.dead_paths)

    async def test_queue_resubscribes_to_recovered_path_without_waiting_15_min(self):
        self.co._dead_paths.add(const.VOLUME_PATH)
        subscriptions = []

        async def modify(queue, subscribe, unsubscribe=None):
            if subscribe:
                subscriptions.append({s["path"] for s in subscribe})
            return queue or f"queue{len(subscriptions)}"

        async def poll(queue, timeout):
            if self.client.poll_queue.await_count == 1:
                self.co._dead_paths.clear()
                return [{"path": const.MUTE_PATH, "itemValue": True}]
            raise asyncio.CancelledError

        self.client.modify_queue.side_effect = modify
        self.client.poll_queue.side_effect = poll
        with self.assertRaises(asyncio.CancelledError):
            await self.listener._run()
        self.assertTrue(self.co.data["mute"])
        self.assertEqual(len(subscriptions), 2)
        self.assertEqual(subscriptions[1] - subscriptions[0], {const.VOLUME_PATH})
        self.assertEqual(self.listener.failures, 0)

    async def test_event_wins_over_inflight_source_selection(self):
        async def select(*args):
            self.co.apply_update(source=4)

        self.client.activate.side_effect = select
        await self.player.async_select_source("Line In")
        self.assertEqual(self.co.data["source"], 4)

    async def test_event_wins_over_inflight_eq_and_mute_commands(self):
        from fosi_audio.number import EQ_CONTROLS, FosiEqBand
        from fosi_audio.switch import FosiEqualizerSwitch

        band = FosiEqBand(self.co, self.entry, EQ_CONTROLS[0])
        switch = FosiEqualizerSwitch(self.co, self.entry)

        async def feedback(*args):
            self.co.apply_update(mute=False, eq_enabled=False, eq_0=-2.5)

        self.client.write.side_effect = feedback
        await self.player.async_mute_volume(True)
        self.assertIs(self.co.data["mute"], False)
        await switch.async_turn_on()
        self.assertIs(switch.is_on, False)
        await band.async_set_native_value(4.0)
        self.assertEqual(band.native_value, -2.5)

    async def test_event_wins_over_output_selection(self):
        from fosi_audio.select import FosiOutputModeSelect

        output = FosiOutputModeSelect(self.co, self.entry)

        async def feedback(*args):
            self.co.apply_update(output_mode=False)

        self.client.activate.side_effect = feedback
        await output.async_select_option(const.OUTPUT_MODE_OPTICAL)
        self.assertEqual(output.current_option, const.OUTPUT_MODE_RCA)

    async def test_late_pause_response_does_not_resurrect_ended_session(self):
        self.co.data["player"] = {"state": "playing", "controls": {"pause": True}}

        async def stop(*args):
            self.co.apply_update(player={"state": "stopped"})

        self.client.activate.side_effect = stop
        await self.player.async_media_pause()
        self.assertEqual(self.player.state, "idle")

    async def test_unrelated_push_does_not_block_prediction(self):
        async def update(*args):
            self.co.apply_update(play_time=5000)

        self.client.write.side_effect = update
        await self.player.async_mute_volume(True)
        self.assertTrue(self.co.data["mute"])
        self.assertEqual(self.co.data["play_time"], 5000)

    async def test_push_during_invalid_path_keeps_node_live(self):
        async def read(path):
            if path == const.VOLUME_PATH:
                self.co.apply_update(volume=32)
            raise api.NsdkPathError("startup")

        self.client.read.side_effect = read
        self.assertEqual((await self.co._async_update_data())["volume"], 32)
        self.assertNotIn(const.VOLUME_PATH, self.co.dead_paths)
        self.assertEqual(self.co.failed_updates, 0)
        self.assertEqual(self.co.polls_with_errors, 1)

    async def test_diagnostics_retain_transient_failures_without_payloads(self):
        from fosi_audio.diagnostics import async_get_config_entry_diagnostics

        self.entry.version = 1
        self.script(volume=api.NsdkError("private"), source=0)
        self.co.data = await self.co._async_update_data()
        self.client.read.side_effect = api.NsdkError("private")
        with self.assertRaises(stubs.UpdateFailed):
            await self.co._async_update_data()
        self.script(source=2, volume=12)
        self.co.data = await self.co._async_update_data()
        timeout = api.NsdkConnectionError("private")
        timeout.__cause__ = TimeoutError("private")
        self.client.modify_queue.side_effect = timeout
        with patch.object(events.asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.listener._run()
        diag = await async_get_config_entry_diagnostics(self.hass, self.entry)
        counters = diag["polls_since_setup"]
        self.assertEqual(counters["total"], 3)
        self.assertEqual(counters["with_errors"], 2)
        self.assertEqual(counters["failed_updates"], 1)
        self.assertIsNotNone(counters["last_issue"])
        self.assertEqual(diag["events"]["last_failure_type"], "TimeoutError")
        self.assertIsNotNone(diag["events"]["last_failure_time"])
        self.assertNotIn("private", str(diag))
        self.assertFalse(diag["last_poll"]["failed_keys"])

    async def test_single_timeout_preserves_other_reads_and_old_volume(self):
        self.script(source=0, volume=api.NsdkConnectionError("slow"), eq_9=-2.5)
        data = await self.co._async_update_data()
        self.assertEqual((data["source"], data["volume"], data["eq_9"]), (0, 20, -2.5))

    async def test_all_reads_failed_cannot_look_healthy(self):
        self.client.read.side_effect = api.NsdkError("HTTP 503")
        with self.assertRaises(stubs.UpdateFailed):
            await self.co._async_update_data()
        self.assertFalse(self.co._poll_in_flight)

    async def test_temporary_absence_of_all_paths_is_recoverable(self):
        self.script()
        with self.assertRaises(stubs.UpdateFailed):
            await self.co._async_update_data()
        self.script(source=3, volume=22)
        self.assertEqual((await self.co._async_update_data())["volume"], 22)
        self.assertNotIn(const.VOLUME_PATH, self.co.dead_paths)

    async def test_lost_connection_stops_early_and_recovers(self):
        self.client.read.side_effect = api.NsdkConnectionError("offline")
        with self.assertRaises(stubs.UpdateFailed):
            await self.co._async_update_data()
        self.assertLessEqual(self.client.read.await_count, 2)
        self.script(volume=36)
        self.assertEqual((await self.co._async_update_data())["volume"], 36)

    async def test_quick_refusal_allows_time_for_network_to_recover(self):
        self.script(source=api.NsdkConnectionError("refused"), volume=36)
        with patch("fosi_audio.coordinator.asyncio.sleep") as pause:
            data = await self.co._async_update_data()
        pause.assert_awaited_once()
        self.assertGreater(pause.await_args.args[0], 0)
        self.assertEqual(data["volume"], 36)
        self.assertEqual(data["source"], 3)
        self.assertEqual(self.co.last_poll_errors, {"source": "NsdkConnectionError"})

    async def test_100_disconnect_recovery_cycles(self):
        """Feed 100 outages and 100 fresh full polls through the same coordinator."""
        self.co._volume_map_settled = True
        state = {
            "source": 1,
            "volume": 10,
            "mute": False,
            "output_mode": False,
            "player": {"state": "stopped", "error": ""},
            "play_time": 0,
            "eq_enabled": True,
            **{f"eq_{i}": 0 for i in range(10)},
        }
        with patch("fosi_audio.coordinator.RECONNECT_DELAY", 0):
            for i in range(100):
                old = self.co.data.copy()
                self.client.read.side_effect = api.NsdkConnectionError("offline")
                with self.assertRaises(stubs.UpdateFailed):
                    await self.co._async_update_data()
                self.assertEqual(self.co.data, old)
                self.assertTrue(self.co.last_poll_truncated)
                self.assertFalse(self.co._poll_in_flight)
                state.update(volume=i % 81, source=i % 5)
                self.script(**state)
                self.co.data = await self.co._async_update_data()
                self.assertEqual(self.co.data, state)
                self.assertEqual(self.co.last_poll_reads, len(const.POLL_PATHS))
                self.assertFalse(self.co.last_poll_errors)
                self.assertFalse(self.co.last_poll_truncated)
                self.assertFalse(self.co.dead_paths)
                if i % 10 == 0:
                    await asyncio.sleep(0)

    async def test_cancelled_poll_does_not_invalidate_the_next_one(self):
        waiting = asyncio.Event()

        async def blocked(path):
            waiting.set()
            await asyncio.Event().wait()

        self.client.read.side_effect = blocked
        task = asyncio.create_task(self.co._async_update_data())
        await asyncio.wait_for(waiting.wait(), 1)
        self.co.apply_update(source=0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.co._poll_in_flight)
        self.script(source=3)
        self.assertEqual((await self.co._async_update_data())["source"], 3)
        self.assertEqual(self.co.poll_count, 1)

    async def test_push_during_failed_poll_is_reachability_evidence(self):
        async def read(path):
            self.co.apply_update(volume=32)
            raise api.NsdkConnectionError("timed out")

        self.client.read.side_effect = read
        self.assertEqual((await self.co._async_update_data())["volume"], 32)

    @staticmethod
    def stream(protocol, app=None, state="playing"):
        meta = {"serviceID": protocol, "externalAppName": app}
        return {
            "state": state,
            "trackRoles": {"mediaData": {"metaData": meta}},
        }

    def check_unknown_position(self):
        self.assertIsNone(self.player.media_position)
        self.assertIsNone(self.player.media_position_updated_at)
        self.assertTrue(self.co.last_update_success)

    async def test_airplay_switch_drops_old_time_from_push_and_accepts_zero(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=100570)
        self.assertEqual(self.player.media_position, 100.57)
        self.assertTrue(self.listener._apply([
            {"path": const.PLAYER_DATA_PATH, "itemValue": self.stream("airplay")},
            {"path": const.PLAY_TIME_PATH, "itemValue": api.encode(-1)},
        ]))
        self.check_unknown_position()
        self.assertTrue(self.listener._apply([
            {"path": const.PLAY_TIME_PATH, "itemValue": api.encode(0)}
        ]))
        self.assertEqual(self.player.media_position, 0.0)
        self.assertIsNotNone(self.player.media_position_updated_at)

    async def test_unknown_time_is_a_valid_poll_read_even_without_switch(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=100570)
        self.script(player=self.stream("spotify"), play_time=-1)
        self.co.data = await self.co._async_update_data()
        self.check_unknown_position()
        self.assertEqual(self.co.last_poll_reads, 2)
        self.assertFalse(self.co.last_poll_errors)
        self.assertEqual(self.co.polls_with_errors, 0)
        self.script(player=self.stream("spotify"), play_time=4000)
        self.co.data = await self.co._async_update_data()
        self.assertEqual(self.player.media_position, 4.0)
        self.assertIsNotNone(self.player.media_position_updated_at)

    async def test_position_sentinel_is_distinct_from_malformed_event(self):
        self.co.apply_update(play_time=51000)
        stamp = self.co.last_updated
        for bad in (-2, -0.5, None, False, "-1", float("inf"), float("nan")):
            self.assertFalse(self.listener._apply([
                {"path": const.PLAY_TIME_PATH, "itemValue": bad}
            ]))
            self.assertEqual(self.player.media_position, 51.0)
            self.assertEqual(self.player.media_position_updated_at, stamp)
        self.assertTrue(self.listener._apply([
            {"path": const.PLAY_TIME_PATH, "itemValue": -1.0}
        ]))
        self.check_unknown_position()

    async def test_player_push_without_time_invalidates_old_protocol_or_cast_app(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=58000)
        self.co.apply_update(player=self.stream("googlecast", "Spotify"))
        self.check_unknown_position()
        self.co.apply_update(play_time=4300)
        self.co.apply_update(player=self.stream("googlecast", "YouTube Music"))
        self.check_unknown_position()

    async def test_missing_position_after_service_change_during_poll(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=58000)
        self.script(player=self.stream("airplay"), play_time=api.NsdkError("busy"))
        self.co.data = await self.co._async_update_data()
        self.check_unknown_position()
        self.assertIn("play_time", self.co.last_poll_errors)

    async def test_same_stream_pause_or_read_timeout_keeps_position(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=2500)
        stamp = self.co.last_updated
        self.script(player=self.stream("SPOTIFY", state="paused"),
                    play_time=api.NsdkError("busy"))
        self.co.data = await self.co._async_update_data()
        self.assertEqual(self.player.media_position, 2.5)
        self.assertEqual(self.player.media_position_updated_at, stamp)

    async def test_position_events_follow_queue_order_across_stream_boundary(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=58000)
        self.listener._apply([
            {"path": const.PLAY_TIME_PATH, "itemValue": 59000},
            {"path": const.PLAYER_DATA_PATH, "itemValue": self.stream("airplay")},
        ])
        self.check_unknown_position()
        self.listener._apply([
            {"path": const.PLAYER_DATA_PATH, "itemValue": self.stream("spotify")},
            {"path": const.PLAY_TIME_PATH, "itemValue": 4200},
        ])
        self.assertEqual(self.player.media_position, 4.2)
        self.assertIsNotNone(self.player.media_position_updated_at)

    async def test_new_protocol_and_fresh_time_arrive_together(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=58000)
        self.co.apply_update(player=self.stream("airplay"), play_time=9000)
        self.assertEqual(self.player.media_position, 9.0)
        self.assertIsNotNone(self.player.media_position_updated_at)

    async def test_old_poll_cannot_restore_position_after_switch_or_sentinel(self):
        for update in ({"player": self.stream("airplay")}, {"play_time": -1}):
            self.co.apply_update(player=self.stream("spotify"), play_time=58000)

            async def read(path):
                if path == const.PLAY_TIME_PATH:
                    self.co.apply_update(**update)
                    return 59000
                if path == const.PLAYER_DATA_PATH:
                    return self.stream("spotify")
                raise api.NsdkPathError("invalidPath")

            self.client.read.side_effect = read
            self.co.data = await self.co._async_update_data()
            self.check_unknown_position()

    async def test_fresh_push_during_poll_beats_sentinel_and_provider_change(self):
        self.co.apply_update(player=self.stream("spotify"), play_time=58000)

        async def read(path):
            if path == const.PLAY_TIME_PATH:
                self.co.apply_update(play_time=7000)
                return -1
            if path == const.PLAYER_DATA_PATH:
                return self.stream("airplay")
            raise api.NsdkPathError("invalidPath")

        self.client.read.side_effect = read
        self.co.data = await self.co._async_update_data()
        self.assertEqual(self.player.media_position, 7.0)
        self.assertIsNotNone(self.player.media_position_updated_at)
        self.assertFalse(self.co.last_poll_errors)

    async def test_unrelated_poll_does_not_change_position_timestamp(self):
        stamp = datetime(2025, 1, 1, tzinfo=UTC)
        self.co.last_updated = stamp
        self.script(source=0, play_time=api.NsdkError("busy"))
        await self.co._async_update_data()
        self.assertEqual(self.co.last_updated, stamp)

    async def test_bad_data_cannot_replace_valid_state(self):
        self.script(volume=[], source=2, mute="false", play_time=None, eq_0=True)
        data = await self.co._async_update_data()
        self.assertEqual(data, {"source": 2, "play_time": 1000, "volume": 20})

    async def test_bad_event_does_not_poison_batch(self):
        self.listener._apply(
            [
                {"path": [], "itemValue": 0},
                {"path": const.VOLUME_PATH, "itemValue": {"type": ["i32_"]}},
                {"path": const.VOLUME_PATH, "itemValue": 31},
                {"path": const.VOLUME_PATH, "itemValue": False},
                {"path": const.SOURCE_STATE_PATH, "itemValue": 0},
            ]
        )
        self.assertEqual(self.co.data["volume"], 31)
        self.assertEqual(self.co.data["source"], 0)

    async def test_unexpected_metadata_does_not_break_state(self):
        self.co.data["player"] = {
            "state": [],
            "trackRoles": {"mediaData": {"metaData": ["bad"]}, "title": {}},
        }
        self.assertEqual(self.player.state, "on")
        self.assertIsNone(self.player.media_artist)
        self.assertIsNone(self.player.media_title)

    async def test_stopped_streamsdk_payload_is_valid_on_both_paths(self):
        stopped = {"state": "stopped", "error": "", "streamerError": {}}
        self.script(player=stopped)
        self.assertEqual((await self.co._async_update_data())["player"], stopped)
        self.listener._apply(
            [
                {
                    "path": const.PLAYER_DATA_PATH,
                    "itemValue": {"type": "playLogicData", "playLogicData": stopped},
                }
            ]
        )
        self.assertEqual(self.player.state, "idle")

    async def test_bad_volume_curve_is_retried(self):
        self.co.volume_map = []
        self.client.read.side_effect = [[float("nan"), 0], [-20, 0]]
        await self.co._async_load_volume_map()
        self.assertEqual(self.co.volume_map, [])
        self.assertFalse(self.co._volume_map_settled)
        await self.co._async_load_volume_map()
        self.assertEqual(self.co.volume_map, [-20, 0])

    async def test_parallel_volume_steps_are_not_lost(self):
        self.client.read.return_value = 20

        async def delayed_write(path, target):
            await asyncio.sleep(0)
            self.client.read.return_value = target

        self.client.write.side_effect = delayed_write
        await asyncio.gather(*(self.player.async_volume_up() for _ in range(4)))
        self.assertEqual(
            [call.args[1] for call in self.client.write.await_args_list],
            [21, 22, 23, 24],
        )

    async def test_concurrent_pause_sends_one_toggle(self):
        async def delayed_command(*args):
            await asyncio.sleep(0)

        self.co.data["player"] = {"state": "playing", "controls": {"pause": True}}
        self.client.activate.side_effect = delayed_command
        await asyncio.gather(
            self.player.async_media_pause(), self.player.async_media_pause()
        )
        self.client.activate.assert_awaited_once()

    async def test_empty_play_capability_uses_toggle(self):
        self.co.data["player"] = {
            "state": "paused",
            "controls": {"pause": True, "play": {}},
        }
        await self.player.async_media_play()
        self.client.activate.assert_awaited_once_with(
            const.PLAYER_CONTROL_PATH, {"control": "pause"}
        )

    async def test_poll_budget_preserves_partial_data(self):
        async def slow(path):
            if path == const.SOURCE_STATE_PATH:
                return 1
            await asyncio.Event().wait()

        self.client.read.side_effect = slow
        with patch("fosi_audio.coordinator.POLL_BUDGET", 0.05):
            data = await asyncio.wait_for(self.co._async_update_data(), timeout=1)
        self.assertEqual(data["source"], 1)
        self.assertTrue(self.co.last_poll_truncated)
        self.assertFalse(self.co._poll_in_flight)

    async def test_failed_unload_keeps_listener(self):
        self.hass.config_entries.async_unload_platforms.return_value = False
        self.listener.async_stop = AsyncMock()
        self.assertFalse(await integration.async_unload_entry(self.hass, self.entry))
        self.listener.async_stop.assert_not_awaited()

    async def test_discovery_prefers_and_preserves_ipv4(self):
        from ipaddress import ip_address
        from fosi_audio.config_flow import FosiConfigFlow

        flow = FosiConfigFlow()
        flow._async_probe = AsyncMock(return_value=({"mac": "aa:bb:cc:dd:ee:ff"}, None))
        flow.async_set_unique_id = AsyncMock()
        flow.unique_id = "aa:bb:cc:dd:ee:ff"
        flow._async_current_entries = Mock(
            return_value=[
                SimpleNamespace(unique_id=flow.unique_id, data={"host": "192.0.2.4"})
            ]
        )
        flow._abort_if_unique_id_configured = Mock()
        flow.async_step_zeroconf_confirm = AsyncMock()
        flow.context = {}
        ad = SimpleNamespace(
            host="2001:db8::4",
            properties={},
            ip_addresses=[ip_address("2001:db8::4"), ip_address("192.0.2.4")],
        )
        await flow.async_step_zeroconf(ad)
        flow._async_probe.assert_awaited_with("192.0.2.4")
        ad.ip_addresses = ad.ip_addresses[:1]
        await flow.async_step_zeroconf(ad)
        flow._abort_if_unique_id_configured.assert_called_with(updates={})

    async def test_registry_cleanup_only_removes_exact_retired_buttons(self):
        def record(key, domain="button", platform="fosi_audio"):
            return SimpleNamespace(
                unique_id=key,
                domain=domain,
                platform=platform,
                entity_id=domain + "." + key,
            )

        rows = [
            record("e1_like"),
            record("e1_custom_button"),
            record("e1_dislike", platform="other"),
            record("other_like"),
            record("e1_stop_streaming", domain="switch"),
            record("e1_extra", domain="binary_sensor"),
        ]
        registry = Mock()
        with (
            patch.object(integration.er, "async_get", return_value=registry),
            patch.object(
                integration.er, "async_entries_for_config_entry", return_value=rows
            ),
        ):
            integration._async_remove_stale_entities(self.hass, self.entry)
        registry.async_remove.assert_called_once_with("button.e1_like")

    async def test_diagnostics_omit_raw_media_and_custom_payloads(self):
        from fosi_audio.diagnostics import async_get_config_entry_diagnostics

        self.entry.version = 1
        self.entry.options["sources"] = {"Private": {"value": "private-value"}}
        self.co.data["player"] = {
            "state": "playing",
            "trackRoles": {"title": "private-title", "icon": "private-url"},
            "controls": {"pause": True, "next_": {}, "other": {"id": "private-id"}},
        }
        result = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertNotIn("private-", str(result))
        self.assertEqual(result["player_state"], "playing")
        self.assertFalse(result["controls"]["next_"])
        self.assertIn("player", self.co.data)
        self.assertIn("sources", self.entry.options)

    async def test_shutdown_survives_closed_http_session(self):
        started = asyncio.Event()

        async def wait_for_event(*args):
            started.set()
            await asyncio.Event().wait()

        self.client.modify_queue.side_effect = ["q", RuntimeError("session closed")]
        self.client.poll_queue.side_effect = wait_for_event
        self.listener.start()
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(self.listener.async_stop(), 0.5)
        self.assertIsNone(self.listener._task)
        self.assertFalse(self.listener.subscribed)

    async def test_failed_setup_never_leaves_task_running(self):
        self.hass.config_entries.async_forward_entry_setups.side_effect = RuntimeError
        with (
            patch.object(FosiCoordinator, "async_load_static", new=AsyncMock()),
            patch.object(
                FosiCoordinator,
                "async_config_entry_first_refresh",
                new=AsyncMock(),
                create=True,
            ),
            patch.object(events.FosiEventListener, "start") as start,
        ):
            with self.assertRaises(RuntimeError):
                await integration.async_setup_entry(self.hass, self.entry)
        start.assert_not_called()

    async def test_event_reconnect_and_cleanup(self):
        ready = asyncio.Event()
        calls = []

        async def modify(queue, subscribe, unsubscribe=None):
            calls.append((queue, subscribe, unsubscribe))
            return queue or f"q{len(calls)}"

        async def poll(queue, timeout):
            if queue == "q1":
                raise api.NsdkError("reboot")
            ready.set()
            await asyncio.Event().wait()

        self.client.modify_queue.side_effect = modify
        self.client.poll_queue.side_effect = poll
        self.co.last_update_success = False
        self.co._dead_paths.add(const.eq_path(9))
        with patch.object(events, "BACKOFF_START", 0.01):
            self.listener.start()
            task = self.listener._task
            self.listener.start()
            try:
                self.assertIs(task, self.listener._task)
                await asyncio.wait_for(ready.wait(), timeout=1)
            finally:
                await self.listener.async_stop()
                await self.listener.async_stop()
        self.assertEqual([c[0] for c in calls], ["", "q1", "", "q3"])
        self.assertEqual(calls[0][1], calls[1][2])
        self.assertEqual(calls[2][1], calls[3][2])
        self.assertNotIn(const.eq_path(9), {s["path"] for s in calls[0][1]})
        self.assertEqual(self.co.refreshes, 1)
        self.assertTrue(task.done())

    async def test_fast_empty_replies_are_paced(self):
        self.client.modify_queue.return_value = "q1"
        self.client.poll_queue.return_value = []
        with patch.object(
            events.asyncio, "sleep", side_effect=asyncio.CancelledError
        ) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await self.listener._run()
        self.assertGreater(sleep.await_args.args[0], 0)
        self.client.poll_queue.assert_awaited_once()

    async def test_commands_across_platforms_never_overlap(self):
        from fosi_audio.select import FosiInputSelect

        other = FosiInputSelect(self.co, self.entry)
        active = 0

        async def command(*args):
            nonlocal active
            active += 1
            await asyncio.sleep(0)
            self.assertEqual(active, 1)
            active -= 1

        self.client.read.return_value = 20
        self.client.write.side_effect = self.client.activate.side_effect = command
        await asyncio.gather(
            self.player.async_volume_up(), other.async_select_option("Line In")
        )
        self.assertEqual(self.co.data["source"], 2)
        self.assertEqual(self.co.data["volume"], 21)

    async def test_volume_feedback_arriving_during_write_wins(self):
        async def device(path, value):
            self.co.apply_update(volume=12)

        self.client.write.side_effect = device
        await self.player.async_set_volume_level(0.5)
        self.assertEqual(self.co.data["volume"], 12)

    async def test_push_wins_over_slow_volume_get(self):
        async def device(path):
            self.co.apply_update(volume=8)
            return 75

        self.client.read.side_effect = device
        await self.player.async_volume_down()
        self.client.write.assert_awaited_once_with(const.VOLUME_PATH, 7)

    async def test_burst_waits_once_for_delayed_hardware(self):
        self.client.read.side_effect = [20, 20, 21]
        with patch("fosi_audio.media_player.asyncio.sleep") as wait:
            await self.player.async_volume_up()
            await self.player.async_volume_up()
            wait.assert_awaited_once()
        self.assertEqual(
            [c.args[1] for c in self.client.write.await_args_list], [21, 22]
        )

    async def test_invalid_volume_does_not_poison_any_state_path(self):
        for value in (81, 999, -1, True, 20.5, None):
            self.script(volume=value, source=1)
            self.co.data = await self.co._async_update_data()
            self.listener._apply([{"path": const.VOLUME_PATH, "itemValue": value}])
            self.assertEqual(self.co.data["volume"], 20)
            with self.assertRaises(stubs.HomeAssistantError):
                await self.player.async_volume_down()
        self.client.write.assert_not_awaited()

    async def test_minimum_volume_never_generates_a_write(self):
        self.client.read.return_value = 0
        await self.player.async_volume_down()
        self.assertEqual(self.co.data["volume"], 0)
        self.client.write.assert_not_awaited()

    async def test_partial_invalid_path_gets_reprobed_without_reload(self):
        self.script(source=0, volume=api.NsdkPathError("invalidPath"))
        self.co.data = await self.co._async_update_data()
        self.script(source=0, volume=23)
        self.co.data = await self.co._async_update_data()
        self.assertEqual(self.co.data["volume"], 20)
        self.co._retry_paths_at = 0.0
        self.co.data = await self.co._async_update_data()
        self.assertEqual(self.co.data["volume"], 23)
        self.assertNotIn(const.VOLUME_PATH, self.co.dead_paths)

    async def test_play_only_source_does_not_send_pause_toggle(self):
        self.co.data["player"] = {
            "state": "playing",
            "controls": {"play": True, "pause": {}},
        }
        self.assertFalse(
            self.player.supported_features & stubs.MediaPlayerEntityFeature.PAUSE
        )
        self.assertTrue(
            self.player.supported_features & stubs.MediaPlayerEntityFeature.PLAY
        )
        with self.assertRaises(stubs.HomeAssistantError):
            await self.player.async_media_pause()
        self.client.activate.assert_not_awaited()

    async def test_nonfinite_values_do_not_reach_device(self):
        from fosi_audio.number import EQ_CONTROLS, FosiEqBand

        band = FosiEqBand(self.co, self.entry, EQ_CONTROLS[0])
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(stubs.HomeAssistantError):
                await band.async_set_native_value(value)
            with self.assertRaises(stubs.HomeAssistantError):
                await self.player.async_set_volume_level(value)
        self.client.write.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
