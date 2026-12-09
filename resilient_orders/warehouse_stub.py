from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException, Query


@dataclass
class StubState:
    mode: str = "ok"
    delay: float = 0.0
    calls: int = 0
    in_flight: int = 0
    max_in_flight: int = 0

    def reset(self) -> None:
        self.mode = "ok"
        self.delay = 0.0
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0


state = StubState(
    mode=os.getenv("STUB_MODE", "ok"),
    delay=float(os.getenv("STUB_DELAY", "0")),
)

app = FastAPI(title="Заглушка склада", version="1.0.0")

KNOWN_SKU = "P-42"
FREE_STOCK = 3


@app.get("/v1/parts/{sku}/availability")
async def availability(
    sku: str,
    quantity: int = Query(description="Требуемое количество"),
) -> dict[str, object]:
    state.calls += 1
    state.in_flight += 1
    state.max_in_flight = max(state.max_in_flight, state.in_flight)
    try:
        if state.mode == "slow":
            await asyncio.sleep(state.delay or 5.0)
        elif state.delay > 0:
            await asyncio.sleep(state.delay)

        if state.mode == "unavailable":
            raise HTTPException(status_code=503, detail="склад временно недоступен")
        if state.mode == "garbage":
            # Нарушение контракта: нет поля available.
            return {"sku": sku, "quantity": quantity}
        if quantity <= 0:
            raise HTTPException(status_code=400, detail="quantity должен быть больше нуля")
        if sku != KNOWN_SKU:
            raise HTTPException(status_code=404, detail="неизвестный артикул")
        return {"sku": sku, "quantity": quantity, "available": quantity <= FREE_STOCK}
    finally:
        state.in_flight -= 1


@app.post("/__admin/mode/{mode}", tags=["admin"])
async def set_mode(mode: str, delay: float = 0.0) -> dict[str, object]:
    if mode not in {"ok", "slow", "unavailable", "garbage"}:
        raise HTTPException(status_code=400, detail="неизвестный режим")
    state.mode = mode
    state.delay = delay
    return {"mode": mode, "delay": delay}


@app.post("/__admin/reset", tags=["admin"])
async def reset() -> dict[str, str]:
    state.reset()
    return {"status": "reset"}


@app.get("/__admin/state", tags=["admin"])
async def get_state() -> dict[str, object]:
    return {
        "mode": state.mode,
        "delay": state.delay,
        "calls": state.calls,
        "in_flight": state.in_flight,
        "max_in_flight": state.max_in_flight,
    }
