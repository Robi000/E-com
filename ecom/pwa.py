import hashlib
import json
from importlib import resources
from pathlib import Path

from django.contrib.staticfiles import finders
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.template.loader import get_template
from django.templatetags.static import static
from django.urls import reverse
from django.utils import translation
from django.views.decorators.http import require_safe

from accounts.views import destination


ASSETS = (
    "marketplace/delivery.css",
    "marketplace/storefront.min.js",
    "image/logo/LOGO.png",
    "pwa/icon-192.png",
    "pwa/icon-512.png",
    "pwa/icon-maskable.png",
    "pwa/apple-touch-icon.png",
    "fonts/noto-sans-ethiopic.woff2",
)


@require_safe
def start(request):
    return redirect(destination(request.user) if request.user.is_authenticated else "marketplace:shops")


@require_safe
def manifest(request):
    return JsonResponse({
        "id": "/",
        "name": "deliverTULU",
        "short_name": "deliverTULU",
        "start_url": reverse("home"),
        "scope": "/",
        "display": "standalone",
        "theme_color": "#E30519",
        "background_color": "#FFFFFF",
        "icons": [
            {"src": static(path), "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
            for path, size, purpose in zip(ASSETS[3:6], (192, 512, 512), ("any", "any", "maskable"))
        ],
    }, content_type="application/manifest+json")


def public_page(request, template, context=None):
    """Render public snapshots without request context or session data."""
    language = "am" if request.GET.get("lang") == "am" else "en"
    with translation.override(language):
        response = HttpResponse(get_template(template).render(context or {}))
    response["Content-Language"] = language
    response["Cache-Control"] = "no-cache"
    return response


@require_safe
def offline(request):
    return public_page(request, "pwa/offline.html")


@require_safe
def service_worker(request):
    script = resources.files("ecom").joinpath("serviceworker.js").read_bytes()
    shell_urls = {lang: reverse("offline", query={"lang": lang}) for lang in ("en", "am")}
    assets = [static(name) for name in ASSETS]
    version = hashlib.sha256(script)
    for asset in ASSETS:
        path = finders.find(asset)
        if path:
            version.update(Path(path).read_bytes())
    for url in shell_urls.values():
        version.update(url.encode())
    for lang in shell_urls:
        with translation.override(lang):
            version.update(get_template("pwa/offline.html").render().encode())
    config = {"version": version.hexdigest()[:16], "shells": shell_urls, "assets": assets}
    response = HttpResponse(b"const CONFIG = " + json.dumps(config).encode() + b";\n" + script,
                            content_type="text/javascript; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    return response
