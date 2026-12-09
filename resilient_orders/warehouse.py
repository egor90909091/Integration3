from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from common import Availability, Reason, Settings
from resilience import Bulkhead, CircuitBreaker, Deadline, SlotBusy

logger = logging.getLogger(__name__)


class RetryableStatus(Exception):
    """Склад ответил так, что запрос можно повторить"""

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ContractViolation(Exception):
    """Склад нарушил контракт: повтор не поможет"""


@dataclass
class Attempt:
    """Исход попытки: результат или причина повтора"""

    result: Availability | None = None
    retry_reason: Reason | None = None
    retry_after: int | None = None


def _retry_after(value: str | None) -> int | None:
    """Разобрать необязательный заголовок Retry-After"""
    if not value:
        return None
    try:
        seconds = int(value)
    except ValueError:
        return None
    return seconds if 0 < seconds <= 60 else None


class WarehouseClient:
    """Проверка наличия с бюджетом и защитой от сбоев склада"""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._base_url = settings.warehouse_base_url.rstrip("/")
        self._breaker = CircuitBreaker(
            window=settings.breaker_window,
            min_calls=settings.breaker_min_calls,
            ratio=settings.breaker_ratio,
            open_seconds=settings.breaker_open_seconds,
        )
        self._bulkhead = Bulkhead(
            limit=settings.warehouse_max_concurrency,
            wait=settings.bulkhead_slot_wait,
        )
        self._http = httpx.AsyncClient(
            transport=transport,
            limits=httpx.Limits(
                max_connections=settings.warehouse_max_concurrency,
                max_keepalive_connections=settings.warehouse_max_concurrency,
            ),
            timeout=httpx.Timeout(
                connect=settings.warehouse_connect_timeout,
                read=settings.warehouse_read_timeout,
                write=settings.warehouse_read_timeout,
                pool=settings.warehouse_connect_timeout,
            ),
        )

    @property
    def breaker_state(self) -> str:
        return self._breaker.state

    @property
    def in_flight(self) -> int:
        return self._bulkhead.in_flight

    async def aclose(self) -> None:
        await self._http.aclose()

    async def availability(self, sku: str, quantity: int) -> Availability:
        """Проверить наличие, не выходя за бюджет ожидания пользователя"""
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._settings.availability_budget):
                result = await self._attempts(sku, quantity)
        except TimeoutError:
            result = Availability.unknown(sku, quantity, Reason.TIMEOUT)

        logger.info(
            "наличие %s x%d: %s%s за %.0f мс",
            sku,
            quantity,
            result.status.value,
            f" ({result.reason.value})" if result.reason else "",
            (time.monotonic() - started) * 1000,
        )
        return result

    async def _attempts(self, sku: str, quantity: int) -> Availability:
        settings = self._settings
        deadline = Deadline(settings.availability_budget)
        need = settings.warehouse_connect_timeout + settings.warehouse_read_timeout
        last_reason = Reason.UNAVAILABLE
        last_retry_after: int | None = None

        for attempt in range(1, settings.availability_attempts + 1):
            if not deadline.enough_for(need):
                logger.warning(
                    "склад: бюджета на попытку %d не осталось (%s x%d)", attempt, sku, quantity
                )
                break

            try:
                async with self._bulkhead.slot():
                    if not self._breaker.allow():
                        return Availability.unknown(sku, quantity, Reason.CIRCUIT_OPEN)
                    outcome = await self._call(sku, quantity)
            except SlotBusy:
                return Availability.unknown(sku, quantity, Reason.OVERLOADED)

            if outcome.result is not None:
                return outcome.result

            last_reason = outcome.retry_reason or last_reason
            if outcome.retry_after is not None:
                last_retry_after = outcome.retry_after

            if attempt == settings.availability_attempts:
                break

            pause = settings.retry_backoff * 2 ** (attempt - 1) + random.uniform(0, 0.05)
            if outcome.retry_after is not None:
                pause = max(pause, float(outcome.retry_after))
            if not deadline.enough_for(pause + need):
                break
            logger.warning("склад: повтор %s x%d через %.2f с", sku, quantity, pause)
            await asyncio.sleep(pause)

        return Availability.unknown(sku, quantity, last_reason, last_retry_after)

    async def _call(self, sku: str, quantity: int) -> Attempt:
        """Одна попытка: HTTP-запрос и учёт исхода в Circuit Breaker."""
        url = f"{self._base_url}/v1/parts/{quote(sku, safe='')}/availability"
        try:
            response = await self._http.get(url, params={"quantity": quantity})
        except asyncio.CancelledError:
            # Отмена (например, по общему дедлайну) — не оставляем пробу висеть.
            self._breaker.record(False)
            raise
        except httpx.TimeoutException:
            self._breaker.record(False)
            return Attempt(retry_reason=Reason.TIMEOUT)
        except httpx.TransportError:
            self._breaker.record(False)
            return Attempt(retry_reason=Reason.UNAVAILABLE)
        try:
            result = self._parse(response, sku, quantity)
        except RetryableStatus as exc:
            self._breaker.record(False)
            return Attempt(retry_reason=Reason.UNAVAILABLE, retry_after=exc.retry_after)
        except ContractViolation as exc:
            self._breaker.record(False)
            return Attempt(result=Availability.contract_error(sku, quantity, str(exc)))

        self._breaker.record(True)
        return Attempt(result=result)

    def _parse(self, response: httpx.Response, sku: str, quantity: int) -> Availability:
        """Разбор ответа склада по контракту"""
        code = response.status_code

        if code == 404:
            return Availability.unknown_sku(sku, quantity)

        if code == 400:
            logger.warning(
                "склад отклонил запрос %s x%d (400): %s",
                sku,
                quantity,
                response.text[:200],
            )
            return Availability.contract_error(sku, quantity, "склад отклонил запрос (400)")

        if code == 503 or code >= 500:
            raise RetryableStatus(
                f"склад ответил {code}",
                retry_after=_retry_after(response.headers.get("Retry-After")),
            )

        if code != 200:
            raise ContractViolation(f"неожиданный код склада {code}")

        try:
            data = response.json()
        except ValueError as exc:
            raise ContractViolation("ответ склада не является JSON") from exc

        available = data.get("available") if isinstance(data, dict) else None
        if not isinstance(available, bool):
            raise ContractViolation("в ответе склада нет bool-поля available")

        try:
            quantity_value = int(data.get("quantity", quantity))
        except (TypeError, ValueError) as exc:
            raise ContractViolation("поле quantity в ответе склада не число") from exc

        return Availability.found(
            sku=str(data.get("sku", sku)),
            quantity=quantity_value,
            available=available,
        )
