from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable


class Deadline:
    """Общий бюджет времени на запрос: один дедлайн на все попытки"""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._end = clock() + seconds

    def left(self) -> float:
        return self._end - self._clock()

    def enough_for(self, step_seconds: float) -> bool:
        return self.left() > step_seconds


class SlotBusy(Exception):
    """Все слоты Bulkhead заняты дольше допустимого ожидания"""


class Bulkhead:
    """Ограничивает число одновременных вызовов зависимости"""

    def __init__(self, limit: int, wait: float) -> None:
        if limit < 1:
            raise ValueError("limit должен быть >= 1")
        self.limit = limit
        self._wait = wait
        self._sem = asyncio.Semaphore(limit)
        self._in_flight = 0

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(self._sem.acquire(), self._wait)
        except TimeoutError as exc:
            raise SlotBusy("слоты Bulkhead заняты") from exc
        self._in_flight += 1
        try:
            yield
        finally:
            self._in_flight -= 1
            self._sem.release()


class CircuitBreaker:
    """Синхронный автомат Closed/Open/Half-Open"""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        window: int,
        min_calls: int,
        ratio: float,
        open_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window
        self._min_calls = min_calls
        self._ratio = ratio
        self._open_seconds = open_seconds
        self._clock = clock
        self._events: deque[bool] = deque(maxlen=window)
        self._state = self.CLOSED
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        return self._state

    def allow(self) -> bool:
        """В Half-Open только один пробный"""
        if self._state == self.OPEN:
            if self._clock() - self._opened_at < self._open_seconds:
                return False
            self._state = self.HALF_OPEN
            self._probe_in_flight = False
        if self._state == self.HALF_OPEN:
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
        return True

    def record(self, ok: bool) -> None:
        """Учесть исход вызова"""
        if self._state == self.HALF_OPEN:
            self._probe_in_flight = False
            if ok:
                self._state = self.CLOSED
                self._events.clear()
            else:
                self._state = self.OPEN
                self._opened_at = self._clock()
            return

        self._events.append(ok)
        if len(self._events) >= self._min_calls:
            failures = self._events.count(False)
            if failures / len(self._events) >= self._ratio:
                self._state = self.OPEN
                self._opened_at = self._clock()
