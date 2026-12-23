from __future__ import annotations

import csv
from collections import Counter
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from typing import Any

from django.db import transaction
from django.utils.dateparse import parse_datetime

from shop.models import HistoricalOrder

HISTORY_SKU_PRICES = {
    "lamp": 8000,
    "stool": 12000,
}
EXTRA_PRICES = {
    "cushion": 2500,
}
VALID_CHANNELS = {"web", "app", "store"}
RETURNED_TRUE = {"1", "true", "yes"}
RETURNED_FALSE = {"0", "false", "no"}


def _validate_and_parse_row(
    row: dict[str, str], seen_order_ids: set[str]
) -> tuple[HistoricalOrder | None, str | None]:
    order_id = (row.get("order_id") or "").strip()
    if not order_id or order_id in seen_order_ids:
        return None, "duplicate_order_id"
    seen_order_ids.add(order_id)

    email = (row.get("email") or "").strip().lower()
    if (
        not email
        or any(ch.isspace() for ch in email)
        or email.count("@") != 1
    ):
        return None, "invalid_email"
    local_part, domain_part = email.split("@", 1)
    if not local_part or not domain_part:
        return None, "invalid_email"

    sku = (row.get("sku") or "").strip().lower()
    if sku not in HISTORY_SKU_PRICES:
        return None, "unknown_sku"

    extra_raw = (row.get("extra_code") or "").strip().lower()
    extra_code: str | None = extra_raw if extra_raw else None
    if extra_code is not None and not (sku == "stool" and extra_code == "cushion"):
        return None, "extra_not_allowed"

    expected_total = HISTORY_SKU_PRICES[sku] + (
        EXTRA_PRICES[extra_code] if extra_code is not None else 0
    )
    try:
        total_cents = int((row.get("total_cents") or "").strip())
    except ValueError:
        return None, "bad_total"
    if total_cents != expected_total:
        return None, "bad_total"

    created_raw = (row.get("created_at") or "").strip()
    try:
        parsed_dt: datetime | None = parse_datetime(created_raw)
    except ValueError:
        parsed_dt = None
    if parsed_dt is None or parsed_dt.tzinfo is None:
        return None, "bad_date"
    created_at = parsed_dt.astimezone(dt_timezone.utc)

    returned_raw = (row.get("returned") or "").strip().lower()
    if returned_raw in RETURNED_TRUE:
        returned = True
    elif returned_raw in RETURNED_FALSE:
        returned = False
    else:
        return None, "bad_returned"

    channel = (row.get("channel") or "").strip().lower()
    if channel not in VALID_CHANNELS:
        return None, "bad_channel"

    return (
        HistoricalOrder(
            order_id=order_id,
            email=email,
            sku=sku,
            extra_code=extra_code,
            channel=channel,
            created_at=created_at,
            total_cents=total_cents,
            returned=returned,
        ),
        None,
    )


def _flush_batch(batch: list[HistoricalOrder]) -> tuple[int, int]:
    if not batch:
        return 0, 0
    order_ids = [item.order_id for item in batch]
    with transaction.atomic():
        existing_ids = set(
            HistoricalOrder.objects.filter(order_id__in=order_ids).values_list(
                "order_id", flat=True
            )
        )
        to_create = [item for item in batch if item.order_id not in existing_ids]
        if to_create:
            HistoricalOrder.objects.bulk_create(to_create)
    return len(to_create), len(batch) - len(to_create)


def import_order_history(
    csv_path: Path,
    rejects_path: Path = Path("rejects.csv"),
    batch_size: int = 1000,
) -> dict[str, Any]:
    """Stream `csv_path`, validate rows, batch-insert valid ones, and log rejects."""
    seen_order_ids: set[str] = set()
    rejected_counts: Counter[str] = Counter()
    created_count = 0
    skipped_existing_count = 0
    batch: list[HistoricalOrder] = []

    with (
        csv_path.open("r", encoding="utf-8", newline="") as infile,
        rejects_path.open("w", encoding="utf-8", newline="") as rejects_file,
    ):
        reader = csv.DictReader(infile)
        fieldnames = list(reader.fieldnames or [])
        writer = csv.DictWriter(rejects_file, fieldnames=fieldnames + ["reason"])
        writer.writeheader()

        for row in reader:
            obj, reason = _validate_and_parse_row(row, seen_order_ids)
            if reason is not None:
                rejected_counts[reason] += 1
                reject_row = dict(row)
                reject_row["reason"] = reason
                writer.writerow(reject_row)
                continue

            assert obj is not None
            batch.append(obj)
            if len(batch) >= batch_size:
                created, skipped = _flush_batch(batch)
                created_count += created
                skipped_existing_count += skipped
                batch.clear()

        if batch:
            created, skipped = _flush_batch(batch)
            created_count += created
            skipped_existing_count += skipped
            batch.clear()

    return {
        "created": created_count,
        "skippedExisting": skipped_existing_count,
        "rejected": dict(rejected_counts),
    }
