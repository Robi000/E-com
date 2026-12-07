from django.urls import path
from . import views

app_name = 'accounts'
urlpatterns = [
    path('api/v1/auth/register/request/', views.request_registration, name='request_registration'),
    path('api/v1/auth/register/verify/', views.verify_registration, name='verify_registration'),
    path('api/v1/auth/register/locations/', views.registration_locations, name='registration_locations'),
    path('auth/', views.auth_page, name='auth'),
    path('api/v1/auth/login/', views.login, name='login'),
    path('api/v1/auth/otp/request/', views.request_otp, name='request_otp'),
    path('api/v1/auth/otp/verify/', views.verify_otp, name='verify_otp'),
    path('api/v1/auth/password/reset/', views.reset_password, name='reset_password'),
    path('api/v1/auth/logout/', views.logout, name='logout'),
    path('api/v1/account/me/', views.me, name='me'),
    path('api/v1/account/password/', views.change_password, name='change_password'),
    path('api/v1/account/telegram/unlink/', views.unlink_telegram, name='unlink_telegram'),
    path('api/v1/addresses/', views.addresses, name='addresses'),
    path('api/v1/addresses/<int:pk>/', views.address_detail, name='address_detail'),
    path('api/v1/addresses/<int:pk>/default/', views.default_address, name='default_address'),
    path('api/v1/rider/me/', views.rider_me, name='rider_me'),
    path('api/v1/rider/duty/', views.rider_duty, name='rider_duty'),
    path('api/v1/rider/location/', views.rider_location, name='rider_location'),
]