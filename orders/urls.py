from django.urls import path

from . import views

app_name = "orders"
urlpatterns = [
    path("orders/", views.customer_orders, name="customer"),
    path("orders/<str:code>/", views.customer_order, name="detail"),
    path("orders/<str:code>/confirm/", views.confirm_receipt, name="confirm"),
    path("orders/<str:code>/reorder/", views.review_reorder, name="reorder"),
    path("api/v1/orders/updates/", views.order_updates, name="updates"),
    path("vendor/", views.vendor_orders, name="vendor"),
    path("vendor/inbox/", views.vendor_inbox, name="inbox"),
    path("vendor/commissions/", views.commissions, name="commissions"),
    path("vendor/orders/<str:code>/", views.vendor_order, name="vendor_order"),
    path("vendor/orders/<str:code>/decision/", views.vendor_decision, name="vendor_decision"),
    path("rider/", views.rider_orders, name="rider"),
    path("rider/duty/", views.rider_duty, name="rider_duty"),
    path("rider/deliveries/<str:code>/", views.rider_delivery, name="rider_delivery"),
    path("rider/compound/", views.rider_compound, name="rider_compound"),
]
