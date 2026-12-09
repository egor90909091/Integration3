from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator, Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from common import Availability, Order, Reason, Settings, Status
from orders import ORDERS
from warehouse import WarehouseClient

SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

PublicStatus = Literal["in_stock", "out_of_stock", "unknown"]


class AvailabilityResponse(BaseModel):
    """Ответ пользователю: unknown честный исход"""

    sku: str
    quantity: int
    status: PublicStatus
    available: bool | None
    reason: Reason | None = None
    retry_after_seconds: int | None = None


def get_warehouse(request: Request) -> WarehouseClient:
    warehouse = getattr(request.app.state, "warehouse", None)
    if warehouse is None:
        raise HTTPException(status_code=503, detail="Клиент склада не инициализирован")
    return warehouse


WarehouseDep = Annotated[WarehouseClient, Depends(get_warehouse)]


def _to_response(result: Availability) -> AvailabilityResponse:
    return AvailabilityResponse(
        sku=result.sku,
        quantity=result.quantity,
        status=result.status.value,
        available=result.available,
        reason=result.reason,
        retry_after_seconds=result.retry_after_seconds,
    )


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    service_settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.warehouse = WarehouseClient(service_settings, transport=transport)
        try:
            yield
        finally:
            await app.state.warehouse.aclose()

    app = FastAPI(
        title="Сервис заявок",
        version="1.0.0",
        description="Проверка наличия запчастей и просмотр заявки при ненадёжном складе",
        lifespan=lifespan,
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=jsonable_encoder(
                {"detail": "Некорректные параметры запроса", "errors": exc.errors()}
            ),
        )

    @app.get("/health/live", tags=["health"], summary="Процесс жив")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"], summary="Сервис готов принимать трафик")
    async def ready(request: Request) -> dict[str, str]:
        if getattr(request.app.state, "warehouse", None) is None:
            raise HTTPException(status_code=503, detail="Сервис не готов")
        return {"status": "ready", "warehouse": "not checked by design"}

    @app.get(
        "/api/v1/parts/{sku}/availability",
        response_model=AvailabilityResponse,
        tags=["наличие"],
        summary="Проверить наличие запчастей",
        responses={
            400: {"description": "Некорректный артикул или количество"},
            404: {"description": "Склад не знает такой артикул"},
            502: {"description": "Склад нарушил контракт"},
        },
    )
    async def check_availability(
        warehouse: WarehouseDep,
        sku: str,
        quantity: int = Query(gt=0, le=1_000_000, description="Требуемое количество"),
    ) -> AvailabilityResponse:
        if not SKU_PATTERN.fullmatch(sku):
            raise HTTPException(status_code=400, detail="Некорректный артикул")

        result = await warehouse.availability(sku, quantity)

        if result.status is Status.UNKNOWN_SKU:
            raise HTTPException(status_code=404, detail=f"Артикул {sku} не найден")
        if result.status is Status.CONTRACT_ERROR:
            raise HTTPException(
                status_code=502,
                detail=result.detail or "Склад вернул некорректный ответ",
            )
        return _to_response(result)

    @app.get(
        "/api/v1/orders/{number}",
        response_model=Order,
        tags=["заявки"],
        summary="Просмотреть заявку по номеру",
        responses={404: {"description": "Заявка не найдена"}},
    )
    async def get_order(number: str) -> Order:
        order = ORDERS.get(number)
        if order is None:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        return order

    return app


app = create_app()
