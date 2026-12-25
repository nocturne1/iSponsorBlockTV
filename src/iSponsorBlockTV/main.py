import asyncio
import logging
import time
from signal import SIGTERM
from typing import Optional

import aiohttp
from pyytlounge.models import DpadCommand

from . import api_helpers, ytlounge
from .debug_helpers import AiohttpTracer


# Leave time for the first command and fallback before the TV reports the video ended.
END_RETURN_LEAD_SECONDS = 2.0
END_TRANSITION_WAIT_SECONDS = 0.5
END_BACK_PRESS_COUNT = 2
END_SEGMENT_MARGIN_SECONDS = 2.0
POSITION_REFRESH_THRESHOLD_SECONDS = 90
POSITION_REFRESH_LEAD_SECONDS = 60
DISCONNECT_TIMEOUT_SECONDS = 5


class DeviceListener:
    def __init__(self, api_helper, config, device, debug: bool, web_session):
        self.task: Optional[asyncio.Task] = None
        self._end_return_task: Optional[asyncio.Task] = None
        self._back_sent = False
        self._playlist_transition_event = asyncio.Event()
        self.api_helper = api_helper
        self.offset = device.offset
        self.name = device.name
        self.cancelled = False
        self._current_video_id = None
        self.logger = logging.getLogger(f"iSponsorBlockTV-{device.screen_id}")
        self.web_session = web_session
        self.lounge_controller = ytlounge.YtLoungeApi(
            device.screen_id, config, api_helper, self.logger
        )

    # Ensures that we have a valid auth token
    async def refresh_auth_loop(self):
        while True:
            await asyncio.sleep(60 * 60 * 24)  # Refresh every 24 hours
            try:
                await self.lounge_controller.refresh_auth()
            except Exception:
                pass

    async def is_available(self):
        try:
            return await self.lounge_controller.is_available()
        except Exception:
            return False

    async def _connect(self):
        try:
            await self.lounge_controller.connect()
        except (Exception, SystemExit):  # connect_as_screen() calls sys.exit() on retry.
            pass

    # Main subscription loop
    async def loop(self):
        lounge_controller = self.lounge_controller
        while not self.cancelled:
            while not lounge_controller.linked():
                try:
                    self.logger.debug("Refreshing auth")
                    await lounge_controller.refresh_auth()
                except Exception:
                    await asyncio.sleep(10)
            while not (await self.is_available()) and not self.cancelled:
                self.logger.debug("Waiting for device to be available")
                await asyncio.sleep(10)
            await self._connect()
            while not lounge_controller.connected() and not self.cancelled:
                # Doesn't connect to the device if it's a kids profile (it's broken)
                self.logger.debug("Waiting for device to be connected")
                await asyncio.sleep(10)
                await self._connect()
            self.logger.info(
                "Connected to device %s (%s)", lounge_controller.screen_name, self.name
            )
            try:
                self.logger.debug("Subscribing to lounge")
                sub = await lounge_controller.subscribe_monitored(self)
                await sub
            except asyncio.CancelledError:
                # Watchdog cancellation ends only the subscription. Shutdown ends this loop.
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                pass

    # Method called on playback state change
    async def __call__(self, state):
        time_start = time.monotonic()
        if self.task:
            self.task.cancel()
        previous_video_id = self._current_video_id
        left_playback = not state.videoId and state.state.value == -1
        video_changed = bool(state.videoId and state.videoId != previous_video_id)
        if left_playback or video_changed or (
            state.state.value != 1
            and state.duration - state.currentTime
            > END_RETURN_LEAD_SECONDS * self.lounge_controller.playback_speed
        ):
            self._back_sent = False
        if left_playback:
            self.logger.debug("Detected transition from video playback to playlist")
            self._playlist_transition_event.set()
        if (
            self._end_return_task
            and not self._end_return_task.done()
            and (state.state.value != 1 or not state.videoId or video_changed)
        ):
            self.logger.debug(
                "Cancelling pre-end return for %s after playback changed to %s (state %s)",
                previous_video_id,
                state.videoId or "no video",
                state.state.value,
            )
            self._end_return_task.cancel()
        if left_playback:
            self._current_video_id = None
        elif video_changed:
            self._playlist_transition_event.clear()
            self._current_video_id = state.videoId
        self.task = asyncio.create_task(self.process_playstatus(state, time_start))

    # Processes the playback state change
    async def process_playstatus(self, state, time_start):
        if state.state.value == 1 and not self.lounge_controller.auto_play and state.videoId:
            self._schedule_end_return(state, time_start)
        segments = []
        if state.videoId:
            segments = await self.api_helper.get_segments(state.videoId)
        if state.state.value == 1:  # Playing
            self.logger.info("Playing video %s with %d segments", state.videoId, len(segments))
            if segments:  # If there are segments
                await self.time_to_segment(
                    segments,
                    state.currentTime,
                    state.duration,
                    time_start,
                )

    def _schedule_end_return(self, state, time_start):
        if state.duration <= 0 or self._back_sent:
            return
        if self._end_return_task and not self._end_return_task.done():
            self._end_return_task.cancel()
        speed = self.lounge_controller.playback_speed
        if speed <= 0:
            return
        expected_end = time_start + (state.duration - state.currentTime) / speed
        remaining = expected_end - time.monotonic()
        if remaining <= 0:
            return
        # A seek or a late position update may already be inside the two-second window.
        delay = max(remaining - END_RETURN_LEAD_SECONDS, 0)
        self.logger.info(
            "Scheduling current-video pre-end return for %s in %.1fs (%.1fs remaining)",
            state.videoId,
            delay,
            remaining,
        )
        self._end_return_task = asyncio.create_task(
            self._return_to_playlist_before_end(state.videoId, delay, expected_end)
        )

    async def _return_to_playlist_before_end(self, video_id, delay, expected_end):
        if delay > POSITION_REFRESH_THRESHOLD_SECONDS:
            # Refresh near the end so long videos do not accumulate enough timing
            # drift to let the next playlist item start before the return begins.
            await asyncio.sleep(max(delay - POSITION_REFRESH_LEAD_SECONDS, 0))
            if video_id != self._current_video_id:
                self.logger.info(
                    "Skipping pre-end return for %s; current video is %s",
                    video_id,
                    self._current_video_id,
                )
                return
            self.logger.debug("Requesting position refresh for %s before end", video_id)
            try:
                await self.lounge_controller.get_now_playing()
            except Exception:
                pass
            remaining = expected_end - time.monotonic() - END_RETURN_LEAD_SECONDS
            if remaining > 0:
                await asyncio.sleep(remaining)
        elif delay > 0:
            await asyncio.sleep(delay)

        if video_id != self._current_video_id:
            self.logger.info(
                "Skipping pre-end return for %s; current video is %s",
                video_id,
                self._current_video_id,
            )
            return
        if time.monotonic() >= expected_end:
            self.logger.warning(
                "Skipping pre-end return for %s because wake-up was at or past expected end",
                video_id,
            )
            return
        if not self.lounge_controller.connected():
            self.logger.warning(
                "Skipping pre-end return for %s because the Lounge session is disconnected",
                video_id,
            )
            return

        for press_number in range(1, END_BACK_PRESS_COUNT + 1):
            if self._playlist_transition_event.is_set():
                self.logger.info(
                    "Playlist transition detected before Back command %d/%d for %s",
                    press_number,
                    END_BACK_PRESS_COUNT,
                    video_id,
                )
                return
            if video_id != self._current_video_id:
                self.logger.info(
                    "Stopping pre-end Back sequence for %s; current video is %s",
                    video_id,
                    self._current_video_id,
                )
                return
            if not self.lounge_controller.connected():
                self.logger.warning(
                    "Stopping pre-end Back sequence for %s because the Lounge "
                    "session is disconnected",
                    video_id,
                )
                return
            if time.monotonic() >= expected_end:
                self.logger.warning(
                    "Stopping pre-end Back sequence for %s at or past expected end",
                    video_id,
                )
                return
            try:
                self.logger.info(
                    "Sending pre-end Back command %d/%d for %s",
                    press_number,
                    END_BACK_PRESS_COUNT,
                    video_id,
                )
                # Repeated playing reports must not start another Back sequence.
                self._back_sent = True
                await self.lounge_controller.send_dpad_command(DpadCommand.BACK)
            except Exception:
                self.logger.exception(
                    "Failed pre-end Back command %d/%d for %s",
                    press_number,
                    END_BACK_PRESS_COUNT,
                    video_id,
                )
            if press_number < END_BACK_PRESS_COUNT:
                try:
                    await asyncio.wait_for(
                        self._playlist_transition_event.wait(),
                        timeout=END_TRANSITION_WAIT_SECONDS,
                    )
                except TimeoutError:
                    self.logger.debug(
                        "No playlist transition detected %.1fs after Back command for %s",
                        END_TRANSITION_WAIT_SECONDS,
                        video_id,
                    )
                else:
                    self.logger.info(
                        "Playlist transition detected after Back command %d/%d for %s",
                        press_number,
                        END_BACK_PRESS_COUNT,
                        video_id,
                    )
                    return

    # Finds the next segment to skip to and skips to it
    async def time_to_segment(self, segments, position, video_duration, time_start):
        start_next_segment = None
        next_segment = None
        for segment in segments:
            segment_start = segment["start"]
            segment_end = segment["end"]
            is_within_start_range = (
                position < 1 < segment_end and segment_start <= position < segment_end
            )
            is_beyond_current_position = segment_start > position

            if is_within_start_range or is_beyond_current_position:
                next_segment = segment
                start_next_segment = position if is_within_start_range else segment_start
                break
        if start_next_segment:
            if (
                not self.lounge_controller.auto_play
                and video_duration > 0
                and next_segment["end"] >= video_duration - END_SEGMENT_MARGIN_SECONDS
            ):
                self.logger.info(
                    "Skipping segment seek to %.3fs (within %.1fs of video end %.3fs); "
                    "pre-end return will handle it",
                    next_segment["end"],
                    END_SEGMENT_MARGIN_SECONDS,
                    video_duration,
                )
                return
            time_to_next = (
                (start_next_segment - position - (time.monotonic() - time_start))
                / self.lounge_controller.playback_speed
            ) - self.offset
            await self.skip(time_to_next, next_segment["end"], next_segment["UUID"])

    # Skips to the next segment (waits for the time to pass)
    async def skip(self, time_to, position, uuids):
        await asyncio.sleep(time_to)
        self.logger.info("Skipping segment: seeking to %s", position)
        await asyncio.gather(
            asyncio.create_task(self.lounge_controller.seek_to(position)),
            asyncio.create_task(self.api_helper.mark_viewed_segments(uuids)),
        )

    async def cancel(self):
        self.cancelled = True
        tasks = [
            task
            for task in (
                self.task,
                self._end_return_task,
                self.lounge_controller.subscribe_task_watchdog,
                self.lounge_controller.subscribe_task,
                *self.lounge_controller.event_tasks,
            )
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(
                self.lounge_controller.disconnect(), timeout=DISCONNECT_TIMEOUT_SECONDS
            )
        except Exception as exc:
            self.logger.debug("Couldn't disconnect: %s", type(exc).__name__)

    async def initialize_web_session(self):
        await self.lounge_controller.change_web_session(self.web_session)


async def main_async(config, debug, http_tracing):
    loop = asyncio.get_running_loop()
    tasks = []  # Save the tasks so the interpreter doesn't garbage collect them
    devices = []  # Save the devices to close them later
    if debug:
        loop.set_debug(True)

    tcp_connector = aiohttp.TCPConnector(ttl_dns_cache=300)

    # Configure session with tracing if enabled
    if http_tracing:
        root_logger = logging.getLogger("aiohttp_trace")
        tracer = AiohttpTracer(root_logger)
        trace_config = aiohttp.TraceConfig()
        trace_config.on_request_start.append(tracer.on_request_start)
        trace_config.on_response_chunk_received.append(tracer.on_response_chunk_received)
        trace_config.on_request_end.append(tracer.on_request_end)
        trace_config.on_request_exception.append(tracer.on_request_exception)
        web_session = aiohttp.ClientSession(
            trust_env=config.use_proxy, connector=tcp_connector, trace_configs=[trace_config]
        )
    else:
        web_session = aiohttp.ClientSession(trust_env=config.use_proxy, connector=tcp_connector)

    api_helper = api_helpers.ApiHelper(config, web_session)
    for i in config.devices:
        device = DeviceListener(api_helper, config, i, debug, web_session)
        devices.append(device)
        await device.initialize_web_session()
        tasks.append(loop.create_task(device.loop()))
        tasks.append(loop.create_task(device.refresh_auth_loop()))
    workers = asyncio.gather(*tasks)
    # asyncio.run handles SIGINT. Repeated SIGTERM must not interrupt cleanup.
    try:
        loop.add_signal_handler(SIGTERM, workers.cancel)
    except NotImplementedError:  # Windows
        pass
    try:
        await workers
    except asyncio.CancelledError:
        print("Cancelling tasks and exiting...")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(device.cancel() for device in devices), return_exceptions=True)
        await web_session.close()
        await tcp_connector.close()
        try:
            loop.remove_signal_handler(SIGTERM)
        except NotImplementedError:
            pass
        print("Exited")


def main(config, debug, http_tracing):
    asyncio.run(main_async(config, debug, http_tracing))
