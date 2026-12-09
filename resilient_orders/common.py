from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Status(StrEnum):
    """Исход проверки наличия"""

    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"
    UNKNOWN_SKU = "unknown_sku"
    CONTRACT_ERROR = "contract_error"


class Reason(StrEnum):
    """Причины почему наличие осталось неизвестным"""

    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    CIRCUIT_OPEN = "circuit_open"
    OVERLOADED = "overloaded"


class Settings(BaseSettings):
    """Параметры клиента склада"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    warehouse_base_url: str = "http://localhost:8081"
    warehouse_connect_timeout: float = Field(default=0.3, gt=0)
    warehouse_read_timeout: float = Field(default=0.8, gt=0)
    availability_budget: float = Field(default=2.5, gt=0)
    availability_attempts: int = Field(default=2, ge=1, le=5)
    retry_backoff: float = Field(default=0.1, ge=0)
    breaker_window: int = Field(default=20, ge=1)
    breaker_min_calls: int = Field(default=5, ge=1)
    breaker_ratio: float = Field(default=0.5, gt=0, le=1)
    breaker_open_seconds: float = Field(default=10.0, gt=0)
    warehouse_max_concurrency: int = Field(default=10, ge=1)
    bulkhead_slot_wait: float = Field(default=0.1, ge=0)

    @model_validator(mode="after")
    def _budget_fits_one_attempt(self) -> "Settings":
        if self.warehouse_connect_timeout + self.warehouse_read_timeout > self.availability_budget:
            raise ValueError(
                "бюджет меньше одной попытки: "
                "availability_budget должен быть не меньше connect + read"
            )
        return self


class Availability(BaseModel):
    """Результат проверки наличия внутри сервиса"""

    sku: str
    quantity: int
    status: Status
    available: bool | None = None
    reason: Reason | None = None
    retry_after_seconds: int | None = None
    detail: str | None = None

    @classmethod
    def found(cls, sku: str, quantity: int, available: bool) -> "Availability":
        return cls(
            sku=sku,
            quantity=quantity,
            status=Status.IN_STOCK if available else Status.OUT_OF_STOCK,
            available=available,
        )

    @classmethod
    def unknown(
        cls,
        sku: str,
        quantity: int,
        reason: Reason,
        retry_after_seconds: int | None = None,
    ) -> "Availability":
        return cls(
            sku=sku,
            quantity=quantity,
            status=Status.UNKNOWN,
            available=None,
            reason=reason,
            retry_after_seconds=retry_after_seconds,
        )

    @classmethod
    def unknown_sku(cls, sku: str, quantity: int) -> "Availability":
        return cls(sku=sku, quantity=quantity, status=Status.UNKNOWN_SKU)

    @classmethod
    def contract_error(cls, sku: str, quantity: int, detail: str) -> "Availability":
        return cls(
            sku=sku,
            quantity=quantity,
            status=Status.CONTRACT_ERROR,
            detail=detail,
        )


class OrderItem(BaseModel):
    sku: str
    title: str
    quantity: int


class Order(BaseModel):
    """Неизменяемая заявка"""

    model_config = ConfigDict(frozen=True)

    number: str
    status: str
    created_at: str
    customer: str
    well: str
    brigade: str
    items: tuple[OrderItem, ...]
