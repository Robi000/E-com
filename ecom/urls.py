"""
URL configuration for ecom project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path
from orders.operations import overview
from . import language, pwa

urlpatterns = [
    path('', pwa.start, name='home'),
    path('admin/operations/', admin.site.admin_view(overview), name='operations_overview'),
    path('admin/', admin.site.urls),
    path('', include('accounts.urls')),
    path('', include('marketplace.urls')),
    path('', include('orders.urls')),
    path('i18n/setlang/', language.set_language, name='set_language'),
    path('manifest.json', pwa.manifest, name='manifest'),
    path('serviceworker.js', pwa.service_worker, name='serviceworker'),
    path('offline/', pwa.offline, name='offline'),
]

if settings.DEBUG:
    urlpatterns += static(
        settings.MEDIA_URL,
        document_root=settings.MEDIA_ROOT,
    )
