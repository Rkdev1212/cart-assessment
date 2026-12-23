from django.urls import re_path

from shop import views

urlpatterns = [
    re_path(r"^api/carts/?$", views.create_cart_view, name="create-cart"),
    re_path(
        r"^api/carts/(?P<cart_id>[^/]+)/lines/?$",
        views.upsert_cart_line_view,
        name="upsert-cart-line",
    ),
    re_path(
        r"^api/catalog/(?P<sku>[^/]+)/?$",
        views.catalog_item_view,
        name="catalog-item",
    ),
    re_path(
        r"^api/payments/begin/?$",
        views.begin_payment_view,
        name="begin-payment",
    ),
    re_path(
        r"^api/payments/(?P<attempt_id>[^/]+)/complete/?$",
        views.complete_payment_view,
        name="complete-payment",
    ),
    re_path(
        r"^api/payments/expire/?$",
        views.expire_holds_view,
        name="expire-holds",
    ),
    re_path(
        r"^api/models/active/?$",
        views.active_model_view,
        name="active-model",
    ),
    re_path(
        r"^api/predictions/return-risk/?$",
        views.predict_return_risk_view,
        name="predict-return-risk",
    ),
]
