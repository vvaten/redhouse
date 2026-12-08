"""The alerts and the rate state save of the AirVisual Outdoor logger: the base of
its poll loop. The stale mail and the clock gate mail never raise and never wait:
a mail goes out in a background task."""

import asyncio
from typing import TYPE_CHECKING, Optional

from src.common.logger import setup_logger
from src.data_collection import airvisual_schedule as schedule

if TYPE_CHECKING:
    from src.data_collection.airvisual_outdoor import Io

logger = setup_logger(__name__, "airvisual_outdoor.log")

STALE_KIND = "stale"
# One mail per kind per 6 h, as the hot water alerts
ALERT_REPEAT_S = 6 * 3600
MAIL_RETRY_S = 600.0
STALE_SUBJECT = "[RedHouse WARNING] AirVisual Outdoor: no new reading"
GATE_SUBJECT = "[RedHouse WARNING] AirVisual Outdoor: the clock is not synchronized"


class Alerting:
    """Owned by the event loop thread, like the loop that extends it."""

    def __init__(self, settings: dict, state: dict, io: "Io"):
        self.settings = settings
        self.state = state
        self.io = io
        self.newest_stored_s: Optional[float] = None
        # The newest reading of a poll whose store has not ended: it counts as fresh, so a
        # good poll never mails as stale, and it is dropped if the store fails
        self._pending_s: Optional[float] = None
        # Set when the clock is synchronized: the stale reference if nothing is stored yet
        self.started_s: Optional[float] = None
        self._mail_task: Optional[asyncio.Future] = None
        self._last_mail_try_s = float("-inf")
        # The gate is timed on the monotonic clock: the wall clock is what is in doubt
        self._gate_closed_mono: Optional[float] = None
        self._last_gate_try_mono = float("-inf")
        self._last_gate_sent_mono = float("-inf")
        # Made on first use, inside the running loop: Python 3.9 binds a Lock at creation
        self._save_lock: Optional[asyncio.Lock] = None

    async def _save_state(self, fatal: bool = False) -> None:
        """Save the state. One at a time, with the snapshot taken inside the lock,
        so an older state never lands over a newer one. A failure raises when
        `fatal`: a call must not go out with a log that cannot be saved."""
        if self._save_lock is None:
            self._save_lock = asyncio.Lock()
        async with self._save_lock:
            try:
                await asyncio.to_thread(self.io.save_state, self.state)
            except OSError as error:
                if fatal:
                    raise
                logger.error(f"Cannot save the rate state: {type(error).__name__}: {error}")

    def stale_limit_s(self, now_s: float, newest_s: float) -> int:
        """How old the newest stored reading may be: 10 min in daytime, the
        night interval and 10 min at night, or when it is from the night."""
        limit = int(self.settings["stale_alert_s"])
        if schedule.is_day(now_s, self.settings) and schedule.is_day(newest_s, self.settings):
            return limit
        return limit + int(self.settings["night_interval_s"])

    def _alert_if_stale(self, now_s: float) -> None:
        """Mail once per 6 h when no reading was stored for too long. It never
        raises and never waits: the mail goes out in a background task."""
        try:
            known = [s for s in (self.newest_stored_s, self._pending_s) if s is not None]
            newest = max(known) if known else self.started_s
            if newest is None:
                return
            age_s = now_s - newest
            if age_s <= self.stale_limit_s(now_s, newest):
                return
            sent = self.state["alerts_sent"]
            if STALE_KIND in sent and now_s - sent[STALE_KIND] < ALERT_REPEAT_S:
                return
            busy = self._mail_task is not None and not self._mail_task.done()
            if busy or now_s - self._last_mail_try_s < MAIL_RETRY_S:
                return
            self._last_mail_try_s = now_s
            body = (
                f"No reading was stored for {age_s / 60:.0f} min. Check the logger "
                "(journalctl -u redhouse-airvisual-outdoor) and the IQAir device."
            )
            self._mail_task = asyncio.ensure_future(self._send_stale_mail(body, now_s))
        except Exception as error:
            logger.error(f"The stale check failed: {type(error).__name__}: {error}")

    async def _send_stale_mail(self, body: str, now_s: float) -> None:
        try:
            if await asyncio.to_thread(self.io.mail, STALE_SUBJECT, body):
                sent = self.state["alerts_sent"]
                self.state = {**self.state, "alerts_sent": {**sent, STALE_KIND: now_s}}
                await self._save_state()
        except Exception as error:
            logger.error(f"Cannot send the stale mail: {type(error).__name__}: {error}")

    def _alert_if_gate_closed(self) -> None:
        """Mail when the clock gate has held for the stale limit: with no clock
        there is no call, so no reading, and the stale rule is off. Timed and
        kept in memory on the monotonic clock, never in the rate state."""
        try:
            if self._gate_closed_mono is None:
                return
            now_mono = self.io.monotonic()
            closed_s = now_mono - self._gate_closed_mono
            if closed_s < int(self.settings["stale_alert_s"]):
                return
            busy = self._mail_task is not None and not self._mail_task.done()
            if busy or now_mono - self._last_gate_sent_mono < ALERT_REPEAT_S:
                return
            if now_mono - self._last_gate_try_mono < MAIL_RETRY_S:
                return
            self._last_gate_try_mono = now_mono
            body = (
                f"The clock has not been synchronized for {closed_s / 60:.0f} min, so the "
                "logger makes no call. Check NTP (timedatectl) on the Pi."
            )
            self._mail_task = asyncio.ensure_future(self._send_gate_mail(body, now_mono))
        except Exception as error:
            logger.error(f"The clock gate check failed: {type(error).__name__}: {error}")

    async def _send_gate_mail(self, body: str, now_mono: float) -> None:
        try:
            if await asyncio.to_thread(self.io.mail, GATE_SUBJECT, body):
                self._last_gate_sent_mono = now_mono
        except Exception as error:
            logger.error(f"Cannot send the clock gate mail: {type(error).__name__}: {error}")
