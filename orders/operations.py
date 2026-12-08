from django.contrib import admin
from django.db.models import Count, Sum
from django.db.models.functions import TruncMonth
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET

from marketplace.models import Compound, Vendor

from .models import Order


def may_view(user, model):
    label = model._meta.app_label
    name = model._meta.model_name
    return user.has_perm(f"{label}.view_{name}") or user.has_perm(f"{label}.change_{name}")


@require_GET
def overview(request):
    context = {**admin.site.each_context(request), "title": "Operations overview"}
    if may_view(request.user, Compound):
        compounds = Compound.objects.active().missing_gps()
        context.update(compounds=list(compounds[:8]), compound_count=compounds.count())
    if may_view(request.user, Vendor):
        shops = Vendor.objects.active().missing_gps().select_related("block__compound")
        context.update(shops=list(shops[:8]), shop_count=shops.count())
    if may_view(request.user, Order):
        unanswered = Order.objects.unanswered().select_related("vendor").order_by("-created_at")
        context.update(unanswered=list(unanswered[:8]), unanswered_count=unanswered.count())
        overdue = Order.objects.overdue_commissions()
        context["overdue_total"] = overdue.aggregate(total=Sum("commission_amount", default=0))["total"]
        months = overdue.annotate(month=TruncMonth("delivered_at")).values(
            "vendor_id", "vendor__name", "month"
        ).annotate(total=Sum("commission_amount"), orders=Count("pk")).order_by("month", "vendor__name", "vendor_id")
        context["overdue_count"] = months.count()
        context["overdue_months"] = [
            {**row, "url": reverse("orders:commissions", query={
                "shop": row["vendor_id"], "month": row["month"].strftime("%Y-%m"),
            })}
            for row in months[:8]
        ]
    return render(request, "admin/operations_overview.html", context)
