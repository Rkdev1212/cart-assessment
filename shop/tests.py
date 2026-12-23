from __future__ import annotations

import csv
import json
import tempfile
import threading
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from shop.models import (
    CatalogItem,
    HistoricalOrder,
    ModelVersion,
    Order,
    PaymentAttempt,
    PredictionLog,
)
from shop.services import ServiceError, begin_payment, complete_payment, expire_holds


class PartACheckoutTests(TransactionTestCase):
    def setUp(self) -> None:
        CatalogItem.objects.update_or_create(
            sku="lamp",
            defaults={"name": "Maple lamp", "unit_price_cents": 8000, "stock": 5},
        )
        CatalogItem.objects.update_or_create(
            sku="bulb",
            defaults={"name": "Spare bulb", "unit_price_cents": 1200, "stock": 5},
        )
        self.client = APIClient()

    def test_complete_uses_snapshot_not_live_cart(self) -> None:
        # 1. Create a cart and add lamp qty 1. Begin.
        cart_res = self.client.post("/api/carts/", format="json")
        self.assertEqual(cart_res.status_code, 201)
        cart_id = cart_res.json()["id"]

        line_res = self.client.put(
            f"/api/carts/{cart_id}/lines/",
            {"sku": "lamp", "qty": 1},
            format="json",
        )
        self.assertEqual(line_res.status_code, 200)
        self.assertEqual(line_res.json()["lines"], [{"sku": "lamp", "qty": 1}])

        begin_res = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        )
        self.assertEqual(begin_res.status_code, 200)
        attempt_data = begin_res.json()
        attempt_id = attempt_data["id"]
        self.assertEqual(attempt_data["status"], "pending")
        self.assertEqual(attempt_data["amountCents"], 8000)
        self.assertEqual(
            attempt_data["lines"],
            [{"sku": "lamp", "name": "Maple lamp", "unitPriceCents": 8000, "qty": 1}],
        )

        lamp_res = self.client.get("/api/catalog/lamp")
        self.assertEqual(lamp_res.status_code, 200)
        self.assertEqual(lamp_res.json()["stock"], 4)

        # 2. Change the live cart to lamp qty 3 and add bulb qty 1. Begin again.
        self.client.put(
            f"/api/carts/{cart_id}/lines/",
            {"sku": "lamp", "qty": 3},
            format="json",
        )
        self.client.put(
            f"/api/carts/{cart_id}/lines/",
            {"sku": "bulb", "qty": 1},
            format="json",
        )

        begin_again_res = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        )
        self.assertEqual(begin_again_res.status_code, 200)
        self.assertEqual(begin_again_res.json()["id"], attempt_id)
        self.assertEqual(begin_again_res.json()["amountCents"], 8000)
        self.assertEqual(CatalogItem.objects.get(sku="lamp").stock, 4)

        # 3. Complete. Order is lamp qty 1 at 8000. Bulb stock is still 5.
        complete_res = self.client.post(
            f"/api/payments/{attempt_id}/complete/",
            {"lines": [{"sku": "bulb", "qty": 99}]},
            format="json",
        )
        self.assertEqual(complete_res.status_code, 200)
        order_data = complete_res.json()
        self.assertEqual(order_data["attemptId"], attempt_id)
        self.assertEqual(order_data["amountCents"], 8000)
        self.assertEqual(
            order_data["lines"],
            [{"sku": "lamp", "name": "Maple lamp", "unitPriceCents": 8000, "qty": 1}],
        )
        self.assertEqual(CatalogItem.objects.get(sku="bulb").stock, 5)
        self.assertEqual(CatalogItem.objects.get(sku="lamp").stock, 4)

    def test_complete_replay_returns_same_order(self) -> None:
        cart_id = self.client.post("/api/carts/", format="json").json()["id"]
        self.client.put(
            f"/api/carts/{cart_id}/lines/", {"sku": "lamp", "qty": 1}, format="json"
        )
        attempt_id = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        ).json()["id"]

        first = self.client.post(f"/api/payments/{attempt_id}/complete/", format="json")
        second = self.client.post(
            f"/api/payments/{attempt_id}/complete/", format="json"
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(Order.objects.filter(attempt_id=attempt_id).count(), 1)

    def test_expiry_restores_stock_and_blocks_complete(self) -> None:
        cart_id = self.client.post("/api/carts/", format="json").json()["id"]
        self.client.put(
            f"/api/carts/{cart_id}/lines/", {"sku": "lamp", "qty": 1}, format="json"
        )
        begin_data = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        ).json()
        attempt_id = begin_data["id"]
        hold_expires_at = begin_data["holdExpiresAt"]
        self.assertEqual(CatalogItem.objects.get(sku="lamp").stock, 4)

        expire_res = self.client.post(
            "/api/payments/expire/",
            {"now": hold_expires_at},
            format="json",
        )
        self.assertEqual(expire_res.status_code, 200)
        self.assertEqual(expire_res.json(), {"expired": 1})
        self.assertEqual(CatalogItem.objects.get(sku="lamp").stock, 5)

        complete_res = self.client.post(
            f"/api/payments/{attempt_id}/complete/", format="json"
        )
        self.assertEqual(complete_res.status_code, 409)
        self.assertEqual(complete_res.json(), {"error": "hold_expired"})

        # Completed and already-expired attempts are left alone on subsequent expire calls.
        self.assertEqual(
            expire_holds(datetime.fromisoformat(hold_expires_at) + timedelta(minutes=1)),
            0,
        )

    def test_concurrent_completes_produce_one_order(self) -> None:
        cart_id = self.client.post("/api/carts/", format="json").json()["id"]
        self.client.put(
            f"/api/carts/{cart_id}/lines/", {"sku": "lamp", "qty": 1}, format="json"
        )
        attempt = begin_payment(cart_id)

        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker() -> None:
            connections.close_all()
            try:
                barrier.wait(timeout=5)
                order = complete_payment(attempt.id)
                with lock:
                    results.append(str(order.id))
            except Exception as exc:  # pragma: no cover
                with lock:
                    errors.append(exc)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(Order.objects.filter(attempt=attempt).count(), 1)

    def test_insufficient_stock_writes_no_attempt_and_leaves_stock(self) -> None:
        cart_id = self.client.post("/api/carts/", format="json").json()["id"]
        self.client.put(
            f"/api/carts/{cart_id}/lines/", {"sku": "lamp", "qty": 6}, format="json"
        )

        res = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        )
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json(), {"error": "insufficient_stock"})
        self.assertEqual(PaymentAttempt.objects.count(), 0)
        self.assertEqual(CatalogItem.objects.get(sku="lamp").stock, 5)

    def test_second_begin_while_pending_does_not_take_second_hold(self) -> None:
        cart_id = self.client.post("/api/carts/", format="json").json()["id"]
        self.client.put(
            f"/api/carts/{cart_id}/lines/", {"sku": "lamp", "qty": 2}, format="json"
        )
        first = begin_payment(cart_id)
        second = begin_payment(cart_id)

        self.assertEqual(first.id, second.id)
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        self.assertEqual(CatalogItem.objects.get(sku="lamp").stock, 3)

    def test_empty_and_invalid_cart_errors(self) -> None:
        cart_id = self.client.post("/api/carts/", format="json").json()["id"]
        empty_res = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        )
        self.assertEqual(empty_res.status_code, 400)
        self.assertEqual(empty_res.json(), {"error": "empty_cart"})

        self.client.put(
            f"/api/carts/{cart_id}/lines/",
            {"sku": "nonexistent", "qty": 1},
            format="json",
        )
        invalid_res = self.client.post(
            "/api/payments/begin/", {"cartId": cart_id}, format="json"
        )
        self.assertEqual(invalid_res.status_code, 400)
        self.assertEqual(invalid_res.json(), {"error": "invalid_cart"})

        with self.assertRaises(ServiceError) as ctx:
            complete_payment("00000000-0000-0000-0000-000000000000")
        self.assertEqual(ctx.exception.code, "not_found")


class PartBHistoryAndMLTests(TransactionTestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.csv_path = Path(settings.BASE_DIR) / "order_history.csv"

    def test_import_history_counts_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            rejects_path = Path(tmp_dir) / "rejects.csv"
            out1 = StringIO()
            call_command(
                "import_history",
                str(self.csv_path),
                "--rejects",
                str(rejects_path),
                stdout=out1,
            )
            summary1 = json.loads(out1.getvalue().strip())
            self.assertEqual(summary1["created"], 112)
            self.assertEqual(summary1["skippedExisting"], 0)
            self.assertEqual(
                summary1["rejected"],
                {
                    "invalid_email": 2,
                    "unknown_sku": 1,
                    "extra_not_allowed": 1,
                    "bad_total": 1,
                    "bad_date": 2,
                    "bad_returned": 1,
                    "duplicate_order_id": 2,
                },
            )
            self.assertEqual(HistoricalOrder.objects.count(), 112)

            with rejects_path.open("r", encoding="utf-8", newline="") as f:
                reject_rows = list(csv.DictReader(f))
            self.assertEqual(len(reject_rows), 10)

            out2 = StringIO()
            call_command(
                "import_history",
                str(self.csv_path),
                "--rejects",
                str(rejects_path),
                stdout=out2,
            )
            summary2 = json.loads(out2.getvalue().strip())
            self.assertEqual(summary2["created"], 0)
            self.assertEqual(summary2["skippedExisting"], 112)
            self.assertEqual(HistoricalOrder.objects.count(), 112)

    def test_training_gate_preserves_active_model_and_predictions_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with override_settings(ARTIFACTS_DIR=Path(tmp_dir)):
                # Before training: 404 on active model, 503 on predict
                self.assertEqual(
                    self.client.get("/api/models/active").status_code, 404
                )
                untrained_res = self.client.post(
                    "/api/predictions/return-risk",
                    {
                        "email": "new@example.com",
                        "sku": "lamp",
                        "extraCode": None,
                        "channel": "app",
                        "createdAt": "2026-07-01T22:15:00Z",
                    },
                    format="json",
                )
                self.assertEqual(untrained_res.status_code, 503)
                self.assertEqual(untrained_res.json(), {"error": "model_not_trained"})

                # Import history and train passing model
                rejects_path = Path(tmp_dir) / "rejects.csv"
                call_command(
                    "import_history",
                    str(self.csv_path),
                    "--rejects",
                    str(rejects_path),
                    stdout=StringIO(),
                )
                train_out = StringIO()
                call_command("train_return_model", stdout=train_out)
                first_version = json.loads(train_out.getvalue().strip())["version"]

                active_res = self.client.get("/api/models/active")
                self.assertEqual(active_res.status_code, 200)
                self.assertEqual(active_res.json()["version"], first_version)

                # Train with --min-auc 0.99 -> saves new version, exits non-zero, keeps first active
                with self.assertRaises(CommandError):
                    call_command(
                        "train_return_model",
                        "--min-auc",
                        "0.99",
                        stdout=StringIO(),
                    )

                self.assertEqual(ModelVersion.objects.count(), 2)
                self.assertEqual(
                    ModelVersion.objects.get(is_active=True).version, first_version
                )

                # Prediction uses active version and writes one PredictionLog row
                pred_res = self.client.post(
                    "/api/predictions/return-risk",
                    {
                        "email": "new@example.com",
                        "sku": "lamp",
                        "extraCode": None,
                        "channel": "app",
                        "createdAt": "2026-07-01T22:15:00Z",
                    },
                    format="json",
                )
                self.assertEqual(pred_res.status_code, 200)
                body = pred_res.json()
                self.assertEqual(body["modelVersion"], first_version)
                self.assertGreaterEqual(body["probability"], 0.0)
                self.assertLessEqual(body["probability"], 1.0)
                self.assertEqual(PredictionLog.objects.count(), 1)
                log = PredictionLog.objects.first()
                assert log is not None
                self.assertEqual(log.model_version.version, first_version)

                # Unknown SKU returns 400
                bad_sku_res = self.client.post(
                    "/api/predictions/return-risk",
                    {
                        "email": "new@example.com",
                        "sku": "desk",
                        "extraCode": None,
                        "channel": "app",
                        "createdAt": "2026-07-01T22:15:00Z",
                    },
                    format="json",
                )
                self.assertEqual(bad_sku_res.status_code, 400)
                self.assertEqual(bad_sku_res.json(), {"error": "unknown_item"})

                # Activating a newer model switches serving without a server restart
                train_out2 = StringIO()
                call_command("train_return_model", "--min-auc", "0.50", stdout=train_out2)
                second_version = json.loads(train_out2.getvalue().strip())["version"]
                self.assertNotEqual(second_version, first_version)

                pred_res2 = self.client.post(
                    "/api/predictions/return-risk",
                    {
                        "email": "new@example.com",
                        "sku": "stool",
                        "extraCode": "cushion",
                        "channel": "web",
                        "createdAt": "2026-07-01T22:15:00Z",
                    },
                    format="json",
                )
                self.assertEqual(pred_res2.status_code, 200)
                self.assertEqual(pred_res2.json()["modelVersion"], second_version)
                self.assertEqual(PredictionLog.objects.count(), 2)
