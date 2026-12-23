from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from typing import Any

import joblib
from django.conf import settings
from django.db import transaction
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.model_selection import train_test_split

from shop.models import HistoricalOrder, ModelVersion, PredictionLog
from shop.services import ServiceError

FEATURE_NAMES = [
    "is_stool",
    "has_extra",
    "channel_app",
    "channel_web",
    "hour",
    "prior_orders",
]

VALID_PREDICTION_SKUS = {"lamp", "stool"}

_MODEL_CACHE: dict[str, Any] = {}


def build_feature_vector(
    *,
    sku: str,
    extra_code: str | None,
    channel: str,
    created_at: datetime,
    prior_orders: int,
) -> list[int]:
    utc_dt = created_at.astimezone(dt_timezone.utc)
    return [
        1 if sku == "stool" else 0,
        1 if extra_code else 0,
        1 if channel == "app" else 0,
        1 if channel == "web" else 0,
        utc_dt.hour,
        prior_orders,
    ]


def _extract_training_dataset() -> tuple[list[list[int]], list[int]]:
    rows = list(
        HistoricalOrder.objects.order_by("created_at", "order_id").values_list(
            "email", "sku", "extra_code", "channel", "created_at", "returned"
        )
    )
    if not rows:
        raise ValueError("No HistoricalOrder rows found to train on.")

    # Compute strictly earlier prior_orders per email in chronological order.
    prior_counts: list[int] = []
    seen_by_email: dict[str, int] = defaultdict(int)
    same_ts_buffer: dict[str, tuple[datetime, int]] = {}

    for email, _sku, _extra, _channel, created_at, _returned in rows:
        prev = same_ts_buffer.get(email)
        if prev is not None and prev[0] != created_at:
            seen_by_email[email] += prev[1]
            same_ts_buffer[email] = (created_at, 1)
        elif prev is not None:
            same_ts_buffer[email] = (created_at, prev[1] + 1)
        else:
            same_ts_buffer[email] = (created_at, 1)
        prior_counts.append(seen_by_email[email])

    X: list[list[int]] = []
    y: list[int] = []
    for (email, sku, extra_code, channel, created_at, returned), prior_orders in zip(
        rows, prior_counts
    ):
        X.append(
            build_feature_vector(
                sku=sku,
                extra_code=extra_code,
                channel=channel,
                created_at=created_at,
                prior_orders=prior_orders,
            )
        )
        y.append(1 if returned else 0)

    return X, y


def train_return_risk_model(min_auc: float = 0.60) -> tuple[ModelVersion, bool]:
    """Train LogisticRegression on HistoricalOrder and activate if holdout AUC >= min_auc."""
    X, y = _extract_training_dataset()
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=0, stratify=y
    )

    clf = LogisticRegression(max_iter=1000, random_state=0)
    clf.fit(X_train, y_train)

    y_pred = clf.predict(X_test)
    y_prob = clf.predict_proba(X_test)[:, 1]
    majority_class = Counter(y_train).most_common(1)[0][0]
    baseline_preds = [majority_class] * len(y_test)

    metrics = {
        "rows": len(y),
        "trainRows": len(y_train),
        "holdoutAccuracy": round(float(accuracy_score(y_test, y_pred)), 4),
        "baselineAccuracy": round(float(accuracy_score(y_test, baseline_preds)), 4),
        "holdoutAuc": round(float(roc_auc_score(y_test, y_prob)), 4),
        "features": FEATURE_NAMES,
    }

    version = f"v{ModelVersion.objects.count() + 1}-{uuid.uuid4().hex[:8]}"
    artifacts_dir = Path(settings.ARTIFACTS_DIR)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = artifacts_dir / f"return_risk_{version}.joblib"
    joblib.dump(clf, artifact_path)

    activated = metrics["holdoutAuc"] >= min_auc
    with transaction.atomic():
        if activated:
            ModelVersion.objects.filter(is_active=True).update(is_active=False)
        mv = ModelVersion.objects.create(
            version=version,
            metrics=metrics,
            artifact_path=str(artifact_path),
            is_active=activated,
        )

    return mv, activated


def get_active_model_version() -> ModelVersion:
    mv = ModelVersion.objects.filter(is_active=True).first()
    if mv is None:
        raise ServiceError("no_active_model")
    return mv


def _load_model(mv: ModelVersion) -> Any:
    cached = _MODEL_CACHE.get(mv.version)
    if cached is not None:
        return cached
    model = joblib.load(mv.artifact_path)
    _MODEL_CACHE.clear()
    _MODEL_CACHE[mv.version] = model
    return model


def predict_return_risk(
    *,
    email: str,
    sku: str,
    extra_code: str | None,
    channel: str,
    created_at: datetime,
) -> tuple[float, str]:
    """Score return risk using the currently active ModelVersion and log the prediction."""
    mv = ModelVersion.objects.filter(is_active=True).first()
    if mv is None:
        raise ServiceError("model_not_trained")

    normalized_sku = sku.strip().lower()
    if normalized_sku not in VALID_PREDICTION_SKUS:
        raise ServiceError("unknown_item")

    normalized_email = email.strip().lower()
    normalized_extra = extra_code.strip().lower() if extra_code else None
    normalized_channel = channel.strip().lower()
    utc_created_at = created_at.astimezone(dt_timezone.utc)

    prior_orders = HistoricalOrder.objects.filter(
        email=normalized_email,
        created_at__lt=utc_created_at,
    ).count()

    features = build_feature_vector(
        sku=normalized_sku,
        extra_code=normalized_extra,
        channel=normalized_channel,
        created_at=utc_created_at,
        prior_orders=prior_orders,
    )

    model = _load_model(mv)
    raw_prob = float(model.predict_proba([features])[0][1])
    probability = round(raw_prob, 3)

    PredictionLog.objects.create(
        model_version=mv,
        is_stool=features[0],
        has_extra=features[1],
        channel_app=features[2],
        channel_web=features[3],
        hour=features[4],
        prior_orders=features[5],
        probability=probability,
    )

    return probability, mv.version
