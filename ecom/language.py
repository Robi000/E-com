from django.conf import settings
from django.shortcuts import render
from django.views.decorators.http import require_POST
from django.views.i18n import set_language as django_set_language


@require_POST
def set_language(request):
    response = django_set_language(request)
    cookie = response.cookies.get(settings.LANGUAGE_COOKIE_NAME)
    if cookie and request.user.is_authenticated and cookie.value in dict(settings.LANGUAGES):
        request.user.set_language(cookie.value)
    return response


def csrf_failure(request, reason=""):
    return render(request, "403.html", {"form_expired": True}, status=403)
