import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from iSponsorBlockTV.main import DeviceListener


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.listener = DeviceListener(Mock(), Mock(), Mock(), False, None)
        self.lounge = self.listener.lounge_controller
        self.lounge.linked = Mock(return_value=True)
        self.lounge.connected = Mock(return_value=True)
        self.lounge.connect = AsyncMock()
        self.lounge.is_available = AsyncMock(return_value=True)

    async def test_shutdown_during_old_subscription_cleanup_stops_reconnect(self):
        cleaning_up = asyncio.Event()

        async def old_subscription():
            try:
                await asyncio.Event().wait()
            finally:
                cleaning_up.set()
                await asyncio.Event().wait()

        old = asyncio.create_task(old_subscription())
        self.lounge.subscribe_task = old
        reconnect = asyncio.create_task(self.lounge.subscribe_monitored(Mock()))
        await asyncio.wait_for(cleaning_up.wait(), timeout=1)
        reconnect.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(reconnect, timeout=1)
        self.assertTrue(old.cancelled())
        self.assertIs(self.lounge.subscribe_task, old)

    async def test_watchdog_reconnects_but_worker_cancellation_exits(self):
        resumed = asyncio.Event()
        subscriptions = []

        async def subscribe(_):
            sub = asyncio.create_task(asyncio.Event().wait())
            subscriptions.append(sub)
            if len(subscriptions) == 1:
                sub.cancel()
            else:
                resumed.set()
            return sub

        self.lounge.subscribe_monitored = subscribe
        worker = asyncio.create_task(self.listener.loop())
        await asyncio.wait_for(resumed.wait(), timeout=1)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=1)
        self.assertEqual(len(subscriptions), 2)
        self.assertTrue(all(task.cancelled() for task in subscriptions))

    async def test_shutdown_cancels_commands_before_bounded_disconnect(self):
        pending = asyncio.Event()
        self.listener.task = asyncio.create_task(pending.wait())
        self.listener._end_return_task = asyncio.create_task(pending.wait())
        self.lounge._start_event_task(pending.wait())
        tasks = [self.listener.task, self.listener._end_return_task, *self.lounge.event_tasks]
        cancelled_at_disconnect = []

        async def stall():
            cancelled_at_disconnect.extend(task.cancelled() for task in tasks)
            await pending.wait()

        self.lounge.disconnect = stall
        with patch("iSponsorBlockTV.main.DISCONNECT_TIMEOUT_SECONDS", 0.02):
            await asyncio.wait_for(self.listener.cancel(), timeout=1)
        self.assertEqual(cancelled_at_disconnect, [True, True, True])
        self.assertFalse(self.lounge.event_tasks)
