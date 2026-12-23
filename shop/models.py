import uuid

from django.db import models
from django.db.models import Q


class CatalogItem(models.Model):
    sku = models.CharField(max_length=64, primary_key=True)
    name = models.CharField(max_length=255)
    unit_price_cents = models.PositiveIntegerField()
    stock = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(stock__gte=0),
                name="catalog_stock_non_negative",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.sku} ({self.stock})"


class Cart(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class CartLine(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="lines")
    sku = models.CharField(max_length=64)
    qty = models.IntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["cart", "sku"], name="uniq_cart_sku"),
        ]


class PaymentAttempt(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETED = "completed", "Completed"
        EXPIRED = "expired", "Expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    cart = models.ForeignKey(
        Cart, on_delete=models.CASCADE, related_name="payment_attempts"
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    amount_cents = models.PositiveIntegerField()
    snapshot = models.JSONField()
    hold_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["cart"],
                condition=Q(status="pending"),
                name="uniq_pending_attempt_per_cart",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "hold_expires_at"],
                name="idx_attempt_status_expires",
            ),
        ]


class Order(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.OneToOneField(
        PaymentAttempt, on_delete=models.PROTECT, related_name="order"
    )
    amount_cents = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)


class OrderLine(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    sku = models.CharField(max_length=64)
    name = models.CharField(max_length=255)
    unit_price_cents = models.PositiveIntegerField()
    qty = models.PositiveIntegerField()


class HistoricalOrder(models.Model):
    order_id = models.CharField(max_length=64, unique=True)
    email = models.CharField(max_length=255)
    sku = models.CharField(max_length=64)
    extra_code = models.CharField(max_length=64, null=True, blank=True)
    channel = models.CharField(max_length=16)
    created_at = models.DateTimeField()
    total_cents = models.PositiveIntegerField()
    returned = models.BooleanField()

    class Meta:
        indexes = [
            models.Index(
                fields=["email", "created_at"],
                name="idx_hist_email_created",
            ),
            models.Index(
                fields=["created_at"],
                name="idx_hist_created_at",
            ),
        ]


class ModelVersion(models.Model):
    version = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    metrics = models.JSONField()
    artifact_path = models.CharField(max_length=512)
    is_active = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=Q(is_active=True),
                name="uniq_single_active_model_version",
            ),
        ]


class PredictionLog(models.Model):
    model_version = models.ForeignKey(
        ModelVersion, on_delete=models.PROTECT, related_name="predictions"
    )
    is_stool = models.SmallIntegerField()
    has_extra = models.SmallIntegerField()
    channel_app = models.SmallIntegerField()
    channel_web = models.SmallIntegerField()
    hour = models.SmallIntegerField()
    prior_orders = models.IntegerField()
    probability = models.FloatField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["model_version", "created_at"],
                name="idx_predlog_version_created",
            ),
            models.Index(
                fields=["created_at"],
                name="idx_predlog_created_at",
            ),
        ]
