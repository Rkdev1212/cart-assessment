from __future__ import annotations

from datetime import timezone as dt_timezone
from functools import wraps

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from shop import ml, services
from shop.services import ServiceError


def _handle_service_errors(view_fn):
    @wraps(view_fn)
    def wrapper(*args, **kwargs):
        try:
            return view_fn(*args, **kwargs)
        except ServiceError as exc:
            return Response({"error": exc.code}, status=exc.http_status)

    return wrapper


def _iso_utc(dt) -> str:
    return dt.astimezone(dt_timezone.utc).isoformat()


@api_view(["POST"])
@_handle_service_errors
def create_cart_view(request: Request) -> Response:
    cart = services.create_cart()
    return Response({"id": str(cart.id)}, status=status.HTTP_201_CREATED)


@api_view(["PUT"])
@_handle_service_errors
def upsert_cart_line_view(request: Request, cart_id: str) -> Response:
    data = request.data if isinstance(request.data, dict) else {}
    cart = services.upsert_cart_line(
        cart_id=cart_id,
        sku=data.get("sku"),
        qty=data.get("qty"),
    )
    lines = [
        {"sku": line.sku, "qty": line.qty}
        for line in sorted(cart.lines.all(), key=lambda l: l.sku)
    ]
    return Response({"id": str(cart.id), "lines": lines}, status=status.HTTP_200_OK)


@api_view(["GET"])
@_handle_service_errors
def catalog_item_view(request: Request, sku: str) -> Response:
    item = services.get_catalog_item(sku)
    return Response(
        {
            "sku": item.sku,
            "name": item.name,
            "unitPriceCents": item.unit_price_cents,
            "stock": item.stock,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@_handle_service_errors
def begin_payment_view(request: Request) -> Response:
    data = request.data if isinstance(request.data, dict) else {}
    cart_id = data.get("cartId")
    if not cart_id:
        raise ServiceError("invalid_cart")
    attempt = services.begin_payment(cart_id=cart_id)
    return Response(
        {
            "id": str(attempt.id),
            "status": attempt.status,
            "amountCents": attempt.amount_cents,
            "holdExpiresAt": _iso_utc(attempt.hold_expires_at),
            "lines": attempt.snapshot,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@_handle_service_errors
def complete_payment_view(request: Request, attempt_id: str) -> Response:
    order = services.complete_payment(attempt_id=attempt_id)
    lines = [
        {
            "sku": line.sku,
            "name": line.name,
            "unitPriceCents": line.unit_price_cents,
            "qty": line.qty,
        }
        for line in order.lines.all()
    ]
    return Response(
        {
            "id": str(order.id),
            "attemptId": str(order.attempt_id),
            "amountCents": order.amount_cents,
            "lines": lines,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@_handle_service_errors
def expire_holds_view(request: Request) -> Response:
    data = request.data if isinstance(request.data, dict) else {}
    raw_now = data.get("now")
    if raw_now is None:
        now = timezone.now()
    else:
        parsed = parse_datetime(str(raw_now))
        if parsed is None or parsed.tzinfo is None:
            return Response(
                {"error": "invalid_timestamp"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        now = parsed.astimezone(dt_timezone.utc)

    expired = services.expire_holds(now=now)
    return Response({"expired": expired}, status=status.HTTP_200_OK)


@api_view(["GET"])
@_handle_service_errors
def active_model_view(request: Request) -> Response:
    mv = ml.get_active_model_version()
    return Response(
        {
            "version": mv.version,
            "createdAt": _iso_utc(mv.created_at),
            "metrics": mv.metrics,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@_handle_service_errors
def predict_return_risk_view(request: Request) -> Response:
    data = request.data if isinstance(request.data, dict) else {}
    raw_created_at = data.get("createdAt")
    parsed_dt = parse_datetime(str(raw_created_at)) if raw_created_at else None
    if parsed_dt is None or parsed_dt.tzinfo is None:
        return Response(
            {"error": "invalid_timestamp"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    probability, model_version = ml.predict_return_risk(
        email=str(data.get("email") or ""),
        sku=str(data.get("sku") or ""),
        extra_code=data.get("extraCode"),
        channel=str(data.get("channel") or ""),
        created_at=parsed_dt,
    )
    return Response(
        {"probability": probability, "modelVersion": model_version},
        status=status.HTTP_200_OK,
    )
