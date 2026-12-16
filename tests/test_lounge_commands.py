import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, call

from iSponsorBlockTV.ytlounge import YtLoungeApi


class LoungeCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.lounge = YtLoungeApi(logger=Mock())
        self.lounge.auto_play = False
        self.lounge._command = AsyncMock(return_value=True)

    async def report_speed(self, speed):
        await self.lounge._process_event("onPlaybackSpeedChanged", [{"playbackSpeed": speed}])

    async def report_autoplay(self, mode):
        await self.lounge._process_event("onAutoplayModeChanged", [{"autoplayMode": mode}])
        await asyncio.sleep(0)  # Allow any scheduled mode change to run.

    async def test_startup_status_burst_sends_no_commands(self):
        for _ in range(2):
            await self.report_speed("1")
            await self.report_speed("1.0")
            await self.report_autoplay("DISABLED")

        self.lounge._command.assert_not_awaited()
        self.assertGreater(self.lounge.last_event_time, 0)

    async def test_only_real_speed_changes_request_position(self):
        await self.report_speed("1.5")
        await self.report_speed("1.50")
        self.assertEqual(self.lounge.playback_speed, 1.5)
        await self.report_speed("1")
        self.assertEqual(self.lounge.playback_speed, 1.0)
        self.assertEqual(self.lounge._command.await_args_list, [call("getNowPlaying")] * 2)

    async def test_only_conflicting_supported_autoplay_modes_are_changed(self):
        for desired, opposite in [("DISABLED", "ENABLED"), ("ENABLED", "DISABLED")]:
            with self.subTest(desired=desired):
                self.lounge.auto_play = desired == "ENABLED"
                self.lounge._command.reset_mock()
                await self.report_autoplay("UNSUPPORTED")
                await self.report_autoplay(desired)
                self.lounge._command.assert_not_awaited()
                await self.report_autoplay(opposite)
                await self.report_autoplay(desired)
                self.lounge._command.assert_awaited_once_with(
                    "setAutoplayMode", {"autoplayMode": desired}
                )
