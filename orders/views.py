from calendar import monthrange

from django import forms
from django.utils.translation import get_language, gettext_lazy as _, ngettext
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, Prefetch, Q, Sum, Value, When
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.models import Role
from accounts.views import api, ok, web_account
from marketplace.models import Compound, Product, Vendor
from marketplace.storefront import Cart

from .models import MISSED_ORDER_REASON, Order, OrderEvent, PaymentStatus, Status


@web_account
@require_GET
def customer_orders(request):
    orders = Order.objects.for_customer(request.user).select_related("vendor")
    orders.expire_pending()
    page = Paginator(orders, 24).get_page(request.GET.get("page"))
    return render(request, "orders/customer_orders.html", {"page": page})


@web_account
@require_GET
def customer_order(request, code):
    orders = Order.objects.for_customer(request.user).filter(code=code)
    orders.expire_pending()
    order = get_object_or_404(orders.with_details())
    events = order.events.filter(kind=OrderEvent.Kind.STATUS)
    return render(request, "orders/customer_order.html", {"order": order, "events": events})


@web_account
@require_POST
def confirm_receipt(request, code):
    order = get_object_or_404(Order.objects.for_customer(request.user), code=code)
    try:
        order.deliver(request.user)
        messages.success(request, _("Delivery confirmed."))
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("orders:detail", code=order.code)


@web_account
@require_http_methods(["GET", "POST"])
def review_reorder(request, code):
    order = get_object_or_404(
        Order.objects.for_customer(request.user).delivered().select_related("vendor", "block__compound"), code=code,
    )
    if not order.vendor.is_active:
        messages.info(request, _("This shop is unavailable. Choose another shop nearby."))
        query = {"compound": order.block.compound_id} if order.block.compound.is_active else None
        return redirect(reverse("marketplace:shops", query=query))
    cart = Cart(request.session)
    items, skipped = order.reorder_items()
    if request.method == "POST" and items:
        if not cart.items or request.POST.get("replace_cart_key") == cart.checkout_key:
            cart.load_review_items(order.vendor_id, items, skipped)
            return redirect("marketplace:cart")
    return render(request, "orders/reorder.html", {"order": order, "items": items, "skipped": skipped, "cart": cart})


@api("GET")
def order_updates(request):
    after = request.GET.get("after", "0")
    try:
        after = int(after)
    except ValueError as exc:
        raise ValidationError(_("Invalid update cursor.")) from exc
    if not 0 <= after <= 2**63 - 1:
        raise ValidationError(_("Invalid update cursor."))
    Order.objects.for_customer(request.user).expire_pending()
    events = OrderEvent.objects.filter(
        Q(to_status=Status.ON_THE_WAY, order__status=Status.ON_THE_WAY)
        | Q(to_status=Status.REJECTED)
        | Q(to_status=Status.CANCELLED, note=MISSED_ORDER_REASON),
        order__customer=request.user, pk__gt=after, kind=OrderEvent.Kind.STATUS, from_status=Status.PENDING,
    ).select_related("order__vendor").order_by("pk")[:30]
    updates = []
    for event in events:
        shop = event.order.vendor.name_for(get_language())
        code = event.order.code
        if event.to_status == Status.ON_THE_WAY:
            message = _("%(shop)s accepted order %(code)s. It's on the way.")
        elif event.to_status == Status.REJECTED:
            message = _("%(shop)s declined order %(code)s.")
        else:
            message = _("%(shop)s didn't answer order %(code)s in time.")
        updates.append({
            "id": event.pk, "code": code, "status": event.to_status, "message": message % {"shop": shop, "code": code},
            "status_label": event.order.customer_status, "reason": event.order.delivery_issue,
            "url": reverse("orders:detail", args=[code]),
        })
    return ok(updates)


def inbox_context(request, shops):
    orders = Order.objects.open().filter(vendor__in=shops)
    orders.expire_pending()
    pending = orders.pending()
    newest = pending.order_by("-pk").values_list("pk", flat=True).first()
    page = Paginator(orders.with_details().order_by(
        Case(When(status=Status.PENDING, then=Value(0)), default=Value(1)),
        "-created_at", "-pk",
    ), 24).get_page(request.GET.get("page"))
    return {
        "page": page, "newest_pending": newest or 0, "pending_count": pending.count(),
        "has_shops": shops.exists(),
    }


@web_account
@require_GET
def vendor_orders(request):
    show_products = request.GET.get("tab") == "products"
    shops = Vendor.objects.managed_by(request.user)
    if show_products:
        shops = shops.prefetch_related(
            Prefetch("products", queryset=Product.objects.active().order_by("section", "sort_order", "name")),
        )
    context = inbox_context(request, shops)
    if not context["has_shops"] and request.user.role not in (Role.VENDOR, Role.ADMIN):
        raise PermissionDenied
    return render(request, "orders/vendor_orders.html", {
        **context, "shops": shops, "show_products": show_products,
    })


@web_account
@require_GET
def vendor_inbox(request):
    context = inbox_context(request, Vendor.objects.managed_by(request.user))
    if not context["has_shops"] and request.user.role not in (Role.VENDOR, Role.ADMIN):
        raise PermissionDenied
    return render(request, "orders/inbox.html", context)


@web_account
@require_GET
def vendor_order(request, code):
    orders = Order.objects.filter(vendor__in=Vendor.objects.managed_by(request.user), code=code)
    orders.expire_pending()
    order = get_object_or_404(orders.with_details())
    return render(request, "orders/vendor_order.html", {"order": order})


@web_account
@require_POST
def vendor_decision(request, code):
    shops = Vendor.objects.managed_by(request.user)
    order = get_object_or_404(Order.objects.filter(vendor__in=shops), code=code)
    Order.objects.filter(pk=order.pk).expire_pending()
    decision = request.POST.get("decision")
    try:
        if decision == "accept":
            order.accept(request.user)
            messages.success(request, _('Order %(code)s is on the way.') % {'code': order.code})
        elif decision == "reject":
            reason = request.POST.get("reason", "").strip()[:200]
            order.reject(request.user, reason=reason)
            messages.success(request, _('Order %(code)s was declined.') % {'code': order.code})
        else:
            raise ValidationError(_("Choose Accept or Decline."))
    except ValidationError as exc:
        Order.objects.filter(pk=order.pk).expire_pending()
        messages.error(request, " ".join(exc.messages))
    return redirect("orders:vendor")


@web_account
@require_GET
def rider_orders(request):
    if request.user.role != Role.RIDER:
        raise PermissionDenied
    orders = Order.objects.for_rider(request.user).active().with_details().order_by("created_at", "pk")
    return render(request, "orders/rider_orders.html", {
        "orders": orders, "profile": request.user.get_rider_profile(),
    })


@web_account
@require_POST
def rider_duty(request):
    if request.user.role != Role.RIDER:
        raise PermissionDenied
    on_duty = request.POST.get("on_duty")
    if on_duty not in ("on", "off"):
        return HttpResponseBadRequest(_("Choose a duty status."))
    request.user.get_rider_profile().set_duty(on_duty == "on")
    return redirect("orders:rider")


@web_account
@require_GET
def rider_delivery(request, code):
    if request.user.role != Role.RIDER:
        raise PermissionDenied
    order = get_object_or_404(Order.objects.for_rider(request.user).active().with_details(), code=code)
    return render(request, "orders/rider_delivery.html", {"order": order})


class RiderCompoundForm(forms.Form):
    compound = forms.ModelChoiceField(queryset=Compound.objects.none(), label=_("Current compound"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["compound"].queryset = Compound.objects.active()


@web_account
@require_http_methods(["GET", "POST"])
def rider_compound(request):
    if request.user.role != Role.RIDER:
        raise PermissionDenied
    profile = request.user.get_rider_profile()
    form = RiderCompoundForm(
        request.POST if request.method == "POST" else None,
        initial={"compound": profile.current_compound_id},
    )
    if request.method == "POST" and form.is_valid():
        profile.move_to(form.cleaned_data["compound"])
        messages.success(request, _("Current compound updated."))
        return redirect("orders:rider")
    return render(request, "orders/rider_compound.html", {"form": form})


class CommissionFilters(forms.Form):
    shop = forms.ModelChoiceField(queryset=Vendor.objects.none(), empty_label=None, label=_("Shop"))
    month = forms.DateField(label=_("Month"), input_formats=["%Y-%m"], widget=forms.DateInput(format="%Y-%m", attrs={"type": "month"}))
    as_of = forms.DateTimeField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, shops, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["shop"].queryset = shops


@web_account
@require_http_methods(["GET", "POST"])
def commissions(request):
    shops = Vendor.objects.managed_by(request.user)
    first_shop = shops.first()
    if first_shop is None and request.user.role not in (Role.VENDOR, Role.ADMIN):
        raise PermissionDenied
    recording = request.method == "POST"
    if recording and not request.user.is_superuser:
        raise PermissionDenied
    report_at = timezone.now()
    values = request.POST if recording else {
        "shop": request.GET.get("shop", first_shop.pk if first_shop else ""),
        "month": request.GET.get("month", timezone.localdate(report_at).strftime("%Y-%m")),
    }
    form = CommissionFilters(values, shops=shops)
    context = {"form": form, "has_shops": first_shop is not None}
    if form.is_valid():
        shop = form.cleaned_data["shop"]
        start = form.cleaned_data["month"].replace(day=1)
        end = start.replace(day=monthrange(start.year, start.month)[1])
        orders = Order.objects.vendor_commissions(shop, start, end).filter(payment_status=PaymentStatus.PAID)
        if recording:
            cutoff = form.cleaned_data["as_of"]
            if cutoff is None or cutoff > report_at:
                messages.error(request, _("Refresh the commission report before recording payment."))
                return redirect(reverse("orders:commissions", query={"shop": shop.pk, "month": start.strftime("%Y-%m")}))
            # Lock the outstanding rows, then use the same settlement audit as admin.
            with transaction.atomic():
                count = 0
                unsettled = orders.shops_owing().filter(delivered_at__lte=cutoff)
                for order in unsettled.select_for_update().order_by("pk"):
                    order.settle_with_vendor(request.user)
                    count += 1
            messages.success(request, ngettext(
                "Commission received for %(count)d order.", "Commission received for %(count)d orders.", count,
            ) % {"count": count})
            return redirect(reverse("orders:commissions", query={"shop": shop.pk, "month": start.strftime("%Y-%m")}))
        orders = orders.filter(delivered_at__lte=report_at)
        totals = orders.aggregate(
            orders=Count("pk"), total=Sum("commission_amount", default=0),
            due=Sum("commission_amount", filter=Q(vendor_settled_at__isnull=True), default=0),
            received=Sum("commission_amount", filter=Q(vendor_settled_at__isnull=False), default=0),
            outstanding=Count("pk", filter=Q(vendor_settled_at__isnull=True)),
        )
        context.update(
            month=start, shop=shop, totals=totals, report_at=report_at.isoformat(),
            page=Paginator(orders.order_by("-delivered_at", "-pk"), 30).get_page(request.GET.get("page")),
        )
    return render(request, "orders/commissions.html", context)
