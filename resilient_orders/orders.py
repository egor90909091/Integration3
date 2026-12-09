from __future__ import annotations

from common import Order, OrderItem

ORDER_427 = Order(
    number="427",
    status="в работе",
    created_at="2026-12-09T10:15:00+05:00",
    customer="ООО «Нефтесервис»",
    well="Скважина № 12",
    brigade="Бригада № 2",
    items=(
        OrderItem(sku="P-42", title="Подшипник 6204", quantity=3),
        OrderItem(sku="P-17", title="Сальник вала", quantity=1),
    ),
)

ORDERS: dict[str, Order] = {ORDER_427.number: ORDER_427}
