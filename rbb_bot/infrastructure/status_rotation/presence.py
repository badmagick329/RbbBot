import asyncio
from datetime import datetime, timedelta
from typing import Callable

import discord

from rbb_bot.application.status_rotation.constants import MIN_SPACING
from rbb_bot.application.status_rotation.rotation import Status, StatusRotation


class StatusRotationTask:
    """Own the one task that keeps the bot's custom status in step with the rotation.

    The task starts on the first READY and lives until shutdown. A later READY means a
    new gateway session, which carries no presence, so it only re-sends the current
    text instead of restarting the rotation.
    """

    def __init__(
        self,
        rotation: StatusRotation,
        bot,
        *,
        clock: Callable[[], datetime] = discord.utils.utcnow,
    ):
        self.rotation = rotation
        self.bot = bot
        self.clock = clock
        self.task: asyncio.Task | None = None
        self._text: str | None = None
        self._wake = asyncio.Event()

    async def ready(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self.run(), name="status-rotation")
        elif self._text is not None:
            await self._send(self._text)

    def override(self, text: str, duration: timedelta) -> Status:
        """Show the owner's text now, not after the current song; owner changes skip spacing."""
        status = self.rotation.override(text, self.clock() + duration)
        self._wake.set()
        return status

    def end_override(self) -> bool:
        ended = self.rotation.end_override(self.clock())
        if ended:
            self._wake.set()
        return ended

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def run(self) -> None:
        while True:
            # Cleared before deciding, so a wake requested meanwhile is not lost.
            self._wake.clear()
            try:
                status = await self.rotation.next(self.clock())
                if status.text != self._text:
                    await self._send(status.text)
                delay = (status.until - self.clock()).total_seconds()
            except Exception:
                self.bot.logger.exception("Status rotation failed; retrying")
                delay = MIN_SPACING.total_seconds()
            try:
                await asyncio.wait_for(self._wake.wait(), max(delay, 0))
            except TimeoutError:
                pass

    async def _send(self, text: str) -> None:
        # Remembered before sending: if the gateway is down, the next READY re-sends it.
        self._text = text
        try:
            await self.bot.change_presence(activity=discord.CustomActivity(name=text))
        except (discord.ConnectionClosed, OSError):
            self.bot.logger.debug("Status not sent while disconnected: %s", text)
