from django.urls import path

from . import views

app_name = "marketplace"
urlpatterns = [
    path("shop/", views.shops, name="shops"),
    path("shop/<int:pk>/", views.shop_menu, name="menu"),
    path("shop/<int:pk>/offline/", views.public_menu, name="public_menu"),
    path("shop/compound/", views.choose_compound, name="compound"),
    path("shop/cart/", views.cart_page, name="cart"),
    path("shop/cart/checkout/", views.cart_checkout, name="cart_checkout"),
    path("shop/cart/draft/", views.review_draft, name="draft"),
    path("shop/<int:pk>/cart/add/<int:product_id>/", views.add_to_cart, name="add_to_cart"),
    path("shop/<int:pk>/cart/replace/<int:product_id>/", views.replace_cart, name="replace_cart"),
    path("shop/address/", views.save_address, name="address"),
    path("shop/addresses/", views.address_book, name="addresses"),
    path("shop/addresses/<int:pk>/edit/", views.save_address, name="address_edit"),
    path("shop/addresses/<int:pk>/action/", views.address_action, name="address_action"),
    path("vendor/shops/<int:pk>/location/", views.shop_location, name="location"),
    path("vendor/shops/<int:pk>/availability/", views.shop_availability, name="availability"),
    path("vendor/shops/<int:shop_pk>/products/<int:pk>/availability/", views.product_availability,
         name="product_availability"),
    path("api/v1/shops/nearby/", views.nearby_shops, name="nearby"),
]
