from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from shop.models import Cart, CartLine, CatalogItem, Order, OrderLine, PaymentAttempt

ERROR_STATUS_MAP: dict[str, int] = {
    "empty_cart": 400,
    "invalid_cart": 400,
    "insufficient_stock": 409,
    "hold_expired": 409,
    "not_found": 404,
    "unknown_item": 400,
    "no_active_model": 404,
    "model_not_trained": 503,
}


class ServiceError(Exception):
    """Domain error mapped to a structured JSON error code and HTTP status."""

    def __init__(self, code: str, http_status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status or ERROR_STATUS_MAP.get(code, 400)


def _parse_uuid(value: str | uuid.UUID) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ServiceError("not_found") from exc


def create_cart() -> Cart:
    return Cart.objects.create()


def upsert_cart_line(cart_id: str | uuid.UUID, sku: object, qty: object) -> Cart:
    if not isinstance(sku, str) or not sku.strip():
        raise ServiceError("invalid_cart")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
        raise ServiceError("invalid_cart")

    cart_uuid = _parse_uuid(cart_id)
    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(id=cart_uuid).first()
        if cart is None:
            raise ServiceError("not_found")

        if qty == 0:
            CartLine.objects.filter(cart=cart, sku=sku).delete()
        else:
            CartLine.objects.update_or_create(
                cart=cart,
                sku=sku,
                defaults={"qty": qty},
            )
        cart.save(update_fields=["updated_at"])
        return Cart.objects.prefetch_related("lines").get(id=cart.id)


def get_catalog_item(sku: str) -> CatalogItem:
    item = CatalogItem.objects.filter(sku=sku).first()
    if item is None:
        raise ServiceError("not_found")
    return item


def begin_payment(
    cart_id: str | uuid.UUID, now: datetime | None = None
) -> PaymentAttempt:
    """Freeze the cart into a 15-minute payment hold and decrement stock."""
    now = now or timezone.now()
    cart_uuid = _parse_uuid(cart_id)

    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(id=cart_uuid).first()
        if cart is None:
            raise ServiceError("not_found")

        existing = PaymentAttempt.objects.filter(
            cart=cart, status=PaymentAttempt.Status.PENDING
        ).first()
        if existing is not None:
            return existing

        lines = list(cart.lines.order_by("sku"))
        if not lines:
            raise ServiceError("empty_cart")

        if any(line.qty < 1 for line in lines):
            raise ServiceError("invalid_cart")

        skus = [line.sku for line in lines]
        catalog_items = {
            item.sku: item
            for item in CatalogItem.objects.select_for_update()
            .filter(sku__in=skus)
            .order_by("sku")
        }
        if len(catalog_items) != len(skus):
            raise ServiceError("invalid_cart")

        for line in lines:
            if catalog_items[line.sku].stock < line.qty:
                raise ServiceError("insufficient_stock")

        snapshot: list[dict[str, object]] = []
        amount_cents = 0
        for line in lines:
            item = catalog_items[line.sku]
            snapshot.append(
                {
                    "sku": item.sku,
                    "name": item.name,
                    "unitPriceCents": item.unit_price_cents,
                    "qty": line.qty,
                }
            )
            amount_cents += item.unit_price_cents * line.qty
            item.stock -= line.qty
            item.save(update_fields=["stock"])

        return PaymentAttempt.objects.create(
            cart=cart,
            status=PaymentAttempt.Status.PENDING,
            amount_cents=amount_cents,
            snapshot=snapshot,
            hold_expires_at=now + timedelta(minutes=15),
        )


def complete_payment(attempt_id: str | uuid.UUID) -> Order:
    """Complete a pending payment attempt using only its frozen snapshot."""
    attempt_uuid = _parse_uuid(attempt_id)

    with transaction.atomic():
        attempt = (
            PaymentAttempt.objects.select_for_update()
            .filter(id=attempt_uuid)
            .first()
        )
        if attempt is None:
            raise ServiceError("not_found")

        if attempt.status == PaymentAttempt.Status.EXPIRED:
            raise ServiceError("hold_expired")

        if attempt.status == PaymentAttempt.Status.COMPLETED:
            return Order.objects.prefetch_related("lines").get(attempt=attempt)

        order = Order.objects.create(
            attempt=attempt,
            amount_cents=attempt.amount_cents,
        )
        order_lines = [
            OrderLine(
                order=order,
                sku=line["sku"],
                name=line["name"],
                unit_price_cents=line["unitPriceCents"],
                qty=line["qty"],
            )
            for line in attempt.snapshot
        ]
        OrderLine.objects.bulk_create(order_lines)

        attempt.status = PaymentAttempt.Status.COMPLETED
        attempt.save(update_fields=["status"])
        return Order.objects.prefetch_related("lines").get(id=order.id)


def expire_holds(now: datetime) -> int:
    """Expire pending attempts at or before `now` and restore held stock."""
    with transaction.atomic():
        attempts = list(
            PaymentAttempt.objects.select_for_update()
            .filter(
                status=PaymentAttempt.Status.PENDING,
                hold_expires_at__lte=now,
            )
            .order_by("id")
        )
        if not attempts:
            return 0

        restore_by_sku: dict[str, int] = defaultdict(int)
        for attempt in attempts:
            for line in attempt.snapshot:
                restore_by_sku[line["sku"]] += line["qty"]

        catalog_items = list(
            CatalogItem.objects.select_for_update()
            .filter(sku__in=sorted(restore_by_sku))
            .order_by("sku")
        )
        for item in catalog_items:
            item.stock += restore_by_sku[item.sku]
        if catalog_items:
            CatalogItem.objects.bulk_update(catalog_items, ["stock"])

        PaymentAttempt.objects.filter(
            id__in=[attempt.id for attempt in attempts]
        ).update(status=PaymentAttempt.Status.EXPIRED)
        return len(attempts)
