import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from iSponsorBlockTV.main import DeviceListener
from pyytlounge.models import DpadCommand


async def immediate_timeout(awaitable, timeout):
    awaitable.close()
    raise TimeoutError


def playback_state(*, video_id="video", state=1, current_time=0.0, duration=10.0):
    return SimpleNamespace(
        videoId=video_id,
        state=SimpleNamespace(value=state),
        currentTime=current_time,
        duration=duration,
    )


def listener_for_test():
    listener = DeviceListener.__new__(DeviceListener)
    listener.task = None
    listener._end_return_task = None
    listener._back_sent = False
    listener._playlist_transition_event = asyncio.Event()
    listener._current_video_id = "video"
    listener.api_helper = SimpleNamespace(get_segments=AsyncMock(return_value=[]))
    listener.lounge_controller = SimpleNamespace(
        auto_play=False,
        playback_speed=1.0,
        connected=MagicMock(return_value=True),
        get_now_playing=AsyncMock(),
        send_dpad_command=AsyncMock(),
    )
    listener.logger = MagicMock()
    listener.offset = 0
    return listener


class EndReturnTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_position_replaces_old_timer_before_segment_lookup_finishes(self):
        listener = listener_for_test()
        await listener.process_playstatus(playback_state(), time.monotonic())
        original = listener._end_return_task
        blocked = asyncio.Event()

        async def lookup(_):
            await blocked.wait()
            return []

        listener.api_helper.get_segments.side_effect = lookup
        sent = asyncio.Event()

        async def back(command):
            sent.set()
            listener._playlist_transition_event.set()

        listener.lounge_controller.send_dpad_command.side_effect = back
        await listener(playback_state(current_time=8.157, duration=10.081))
        await asyncio.wait_for(sent.wait(), timeout=1)
        self.assertTrue(original.cancelled())
        self.assertFalse(listener.task.done())
        blocked.set()
        await listener.task
        await listener._end_return_task
        listener.lounge_controller.send_dpad_command.assert_awaited_once_with(DpadCommand.BACK)

    async def test_duplicate_late_reports_do_not_restart_back_sequence(self):
        listener = listener_for_test()
        state = playback_state(current_time=8.5)
        with patch("iSponsorBlockTV.main.asyncio.wait_for", side_effect=immediate_timeout):
            await listener.process_playstatus(state, time.monotonic())
            await listener._end_return_task
            await listener.process_playstatus(state, time.monotonic())
            await listener._end_return_task
        self.assertEqual(listener.lounge_controller.send_dpad_command.await_count, 2)

        await listener(playback_state(state=3, current_time=2))
        await listener.task
        self.assertFalse(listener._back_sent)

    async def test_expired_position_cancels_stale_timer_without_sending_back(self):
        listener = listener_for_test()
        await listener.process_playstatus(playback_state(), time.monotonic())
        original = listener._end_return_task
        await listener.process_playstatus(playback_state(current_time=9.5), time.monotonic() - 1)
        await asyncio.gather(original, return_exceptions=True)
        self.assertTrue(original.cancelled())
        listener.lounge_controller.send_dpad_command.assert_not_awaited()

    async def test_playing_video_schedules_return_before_end(self):
        listener = listener_for_test()
        listener._return_to_playlist_before_end = AsyncMock()
        state = playback_state(current_time=7.0, duration=10.0)

        with patch("iSponsorBlockTV.main.time.monotonic", side_effect=[100.0, 100.0]):
            await listener.process_playstatus(state, time_start=100.0)
        await listener._end_return_task

        listener._return_to_playlist_before_end.assert_awaited_once()
        video_id, delay, expected_end = listener._return_to_playlist_before_end.await_args.args
        self.assertEqual(video_id, "video")
        self.assertAlmostEqual(delay, 1.0)
        self.assertAlmostEqual(expected_end, 103.0)

    async def test_video_change_cancels_scheduled_return(self):
        listener = listener_for_test()
        scheduled_return = MagicMock()
        scheduled_return.done.return_value = False
        listener._end_return_task = scheduled_return
        listener.process_playstatus = AsyncMock()

        await listener(playback_state(video_id="next-video"))
        await listener.task

        scheduled_return.cancel.assert_called_once_with()
        self.assertEqual(listener._current_video_id, "next-video")

    async def test_non_playing_state_cancels_scheduled_return(self):
        listener = listener_for_test()
        scheduled_return = MagicMock()
        scheduled_return.done.return_value = False
        listener._end_return_task = scheduled_return
        listener.process_playstatus = AsyncMock()

        await listener(playback_state(state=2))
        await listener.task

        scheduled_return.cancel.assert_called_once_with()
        self.assertEqual(listener._current_video_id, "video")

    async def test_back_commands_are_sent_for_current_connected_video(self):
        listener = listener_for_test()

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()),
            patch("iSponsorBlockTV.main.asyncio.wait_for", side_effect=immediate_timeout),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0),
        ):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        self.assertEqual(
            listener.lounge_controller.send_dpad_command.await_args_list,
            [call(DpadCommand.BACK), call(DpadCommand.BACK)],
        )

        listener.lounge_controller.send_dpad_command.reset_mock()
        listener._current_video_id = "next-video"
        with patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        listener.lounge_controller.send_dpad_command.assert_not_awaited()

    async def test_playlist_transition_after_first_back_stops_sequence(self):
        listener = listener_for_test()

        async def signal_transition(_command):
            listener._playlist_transition_event.set()

        listener.lounge_controller.send_dpad_command.side_effect = signal_transition

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0),
        ):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        listener.lounge_controller.send_dpad_command.assert_awaited_once_with(DpadCommand.BACK)

    async def test_existing_playlist_transition_prevents_back_sequence(self):
        listener = listener_for_test()
        listener._playlist_transition_event.set()

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0),
        ):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        listener.lounge_controller.send_dpad_command.assert_not_awaited()

    async def test_back_sequence_stops_if_video_changes_during_transition_wait(self):
        listener = listener_for_test()

        async def change_video(awaitable, timeout):
            awaitable.close()
            listener._current_video_id = "next-video"
            raise TimeoutError

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()),
            patch("iSponsorBlockTV.main.asyncio.wait_for", side_effect=change_video),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0),
        ):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        listener.lounge_controller.send_dpad_command.assert_awaited_once_with(DpadCommand.BACK)

    async def test_transition_at_timeout_suppresses_fallback_back(self):
        listener = listener_for_test()

        async def signal_then_timeout(awaitable, timeout):
            awaitable.close()
            listener._playlist_transition_event.set()
            raise TimeoutError

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()),
            patch("iSponsorBlockTV.main.asyncio.wait_for", side_effect=signal_then_timeout),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0),
        ):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        listener.lounge_controller.send_dpad_command.assert_awaited_once_with(DpadCommand.BACK)

    async def test_stopped_state_without_video_signals_playlist_transition(self):
        listener = listener_for_test()
        scheduled_return = MagicMock()
        scheduled_return.done.return_value = False
        listener._end_return_task = scheduled_return
        listener.process_playstatus = AsyncMock()

        await listener(playback_state(video_id="", state=-1, duration=0.0))
        await listener.task

        self.assertTrue(listener._playlist_transition_event.is_set())
        scheduled_return.cancel.assert_called_once_with()
        self.assertIsNone(listener._current_video_id)

    async def test_disconnected_session_does_not_send_back_commands(self):
        listener = listener_for_test()
        listener.lounge_controller.connected.return_value = False

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=AsyncMock()),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0),
        ):
            await listener._return_to_playlist_before_end("video", 0, 101.0)

        listener.lounge_controller.send_dpad_command.assert_not_awaited()

    async def test_long_video_refreshes_position_before_returning(self):
        listener = listener_for_test()
        sleep = AsyncMock()

        with (
            patch("iSponsorBlockTV.main.asyncio.sleep", new=sleep),
            patch("iSponsorBlockTV.main.asyncio.wait_for", side_effect=immediate_timeout),
            patch("iSponsorBlockTV.main.time.monotonic", return_value=140.0),
        ):
            await listener._return_to_playlist_before_end("video", 100.0, 200.0)

        listener.lounge_controller.get_now_playing.assert_awaited_once_with()
        self.assertEqual(
            sleep.await_args_list,
            [call(40.0), call(58.0)],
        )
        self.assertEqual(
            listener.lounge_controller.send_dpad_command.await_args_list,
            [call(DpadCommand.BACK), call(DpadCommand.BACK)],
        )

    async def test_segment_ending_with_video_is_not_skipped(self):
        listener = listener_for_test()
        listener.skip = AsyncMock()
        segment = {"start": 5.0, "end": 99.0, "UUID": "segment-id"}

        await listener.time_to_segment(
            [segment],
            position=0.0,
            video_duration=100.0,
            time_start=100.0,
        )

        listener.skip.assert_not_awaited()

    async def test_regular_segment_is_still_skipped(self):
        listener = listener_for_test()
        listener.skip = AsyncMock()
        segment = {"start": 5.0, "end": 20.0, "UUID": "segment-id"}

        with patch("iSponsorBlockTV.main.time.monotonic", return_value=100.0):
            await listener.time_to_segment(
                [segment],
                position=0.0,
                video_duration=100.0,
                time_start=100.0,
            )

        listener.skip.assert_awaited_once_with(5.0, 20.0, "segment-id")


if __name__ == "__main__":
    unittest.main()
