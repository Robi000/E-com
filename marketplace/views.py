from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Prefetch, Q, Value, When
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import get_language, gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.forms import AddressForm
from accounts.models import Role, SavedAddress, User
from accounts.views import account_available, api, ok, safe_next_url, web_account
from ecom.pwa import public_page
from orders.models import Order

from .models import Compound, Product, Vendor
from .storefront import Cart, can_use_cart, delivery_compound, select_delivery_compound


def selected_compound(request, compounds):
    value = request.GET.get("compound")
    if value is not None:
        if not value:
            select_delivery_compound(request, None)
            return None
        try:
            compound_id = int(value)
        except ValueError as exc:
            raise Http404 from exc
        if not 1 <= compound_id <= 2**63 - 1:
            raise Http404
        compound = get_object_or_404(compounds, pk=compound_id)
        select_delivery_compound(request, compound)
        return compound
    return delivery_compound(request)


def matching_shops(request, compound):
    term = request.GET.get("q", "").strip()[:100]
    shops = Vendor.objects.select_related("block__compound")
    if term:
        matches = Product.objects.available().search(term).values("vendor_id")
        shops = shops.filter(Q(name__icontains=term) | Q(name_am__icontains=term) | Q(pk__in=matches))
    if compound is not None:
        shops = shops.nearest_to(compound)
    else:
        shops = shops.open_now().filter(block__is_active=True, block__compound__is_active=True).order_by("name", "pk")
    excluded = request.GET.get("exclude", "")
    if excluded.isascii() and excluded.isdecimal() and len(excluded) <= 18:
        shops = shops.exclude(pk=int(excluded))
    return shops


@require_GET
def shops(request):
    compounds = Compound.objects.active()
    compound = selected_compound(request, compounds)
    term = request.GET.get("q", "").strip()[:100]
    previews = Product.objects.available().order_by("sort_order", "name", "pk")
    if term:
        previews = previews.order_by(
            Case(When(Q(name__icontains=term) | Q(name_am__icontains=term), then=Value(0)), default=Value(1)),
            "sort_order", "name", "pk",
        )
    shops = matching_shops(request, compound).prefetch_related(
        Prefetch("products", queryset=previews[:3], to_attr="menu_preview"),
    )
    page = Paginator(shops, 24).get_page(request.GET.get("page"))
    return render(request, "marketplace/shops.html", {
        "compounds": compounds, "compound": compound, "page": page,
        "query": term,
    })


@api("GET", auth=False)
def nearby_shops(request):
    compound = selected_compound(request, Compound.objects.active())
    page = Paginator(matching_shops(request, compound), 24).get_page(request.GET.get("page"))
    return ok({
        "compound": {"id": compound.pk, "name": compound.name, "has_gps": compound.has_coordinates,
                     "delivery_fee": compound.delivery_fee} if compound else None,
        "shops": [
            {"id": shop.pk, "name": shop.name, "address": shop.location_text,
             "distance_km": round(shop.distance_km, 3) if compound else None, "map_url": shop.map_link}
            for shop in page
        ],
        "page": page.number,
        "has_next": page.has_next(),
    })


class CheckoutAddressField(forms.ModelChoiceField):
    def label_from_instance(self, address):
        return f"{address.get_label_display()} · {address.code}"


class DeliveryCheckoutForm(forms.Form):
    checkout_key = forms.UUIDField(widget=forms.HiddenInput)
    menu_version = forms.CharField(required=False, max_length=45, widget=forms.HiddenInput)
    address = CheckoutAddressField(queryset=SavedAddress.objects.none(), empty_label=None, label=_("Delivery address"))
    note = forms.CharField(max_length=300, required=False, label=_("Note"), widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(self, *args, addresses, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["address"].queryset = addresses


class CheckoutForm(DeliveryCheckoutForm):
    def __init__(self, *args, products, **kwargs):
        super().__init__(*args, **kwargs)
        self.products = products
        for product in products:
            self.fields[self.quantity_name(product)] = forms.IntegerField(
                required=False, min_value=0, max_value=product.max_per_order, initial=0,
                label=_('Quantity for %(name)s') % {'name': product.name},
                widget=forms.NumberInput(attrs={"data-unit-cents": int(product.price * 100)}),
            )

    @staticmethod
    def quantity_name(product):
        return f"quantity_{product.pk}"

    @property
    def lines(self):
        return [(product, self[self.quantity_name(product)]) for product in self.products]

    def items(self):
        return [
            (product, self.cleaned_data[self.quantity_name(product)])
            for product in self.products if self.cleaned_data[self.quantity_name(product)]
        ]


class CartCheckoutForm(DeliveryCheckoutForm):
    delivery_fee = forms.DecimalField(required=False, max_digits=7, decimal_places=2, min_value=0, widget=forms.HiddenInput)


@require_http_methods(["GET", "POST"])
def shop_menu(request, pk):
    vendor = get_object_or_404(Vendor.objects.active().select_related("block__compound"), pk=pk)
    products = list(vendor.products.available())
    customer = request.user
    can_order = customer.is_authenticated and account_available(customer) and customer.role == Role.CUSTOMER
    form = None
    default = None
    fees = {}
    previous = None
    skipped = []
    if can_order and request.GET.get("reorder"):
        previous = get_object_or_404(
            Order.objects.for_customer(customer).delivered(), code=request.GET["reorder"], vendor=vendor,
        )
        if request.method == "GET":
            return redirect("orders:reorder", code=previous.code)
    if can_order and request.method == "POST":
        addresses = customer.addresses.select_related("block__compound").filter(
            block__is_active=True, block__compound__is_active=True,
        ).order_by("-is_default", "-last_used_at", "-pk")
        default = addresses.first()
        fees = {address.pk: int(address.block.compound.delivery_fee * 100) for address in addresses}
        initial = {"address": default, "checkout_key": uuid4(), "menu_version": vendor.menu_updated_at.isoformat()}
        if previous:
            items, skipped = previous.reorder_items()
            initial.update({CheckoutForm.quantity_name(product): quantity for product, quantity, _ in items})
            initial["note"] = previous.customer_note
        form = CheckoutForm(
            request.POST if request.method == "POST" else None,
            products=products, addresses=addresses, initial=initial,
        )
    if request.method == "POST":
        if not can_order:
            raise PermissionDenied
        if form.is_valid():
            key = form.cleaned_data["checkout_key"]
            orders = Order.objects.filter(customer=customer, vendor=vendor, checkout_key=key)
            order = orders.first()
            if order is None:
                try:
                    if any(
                        key.startswith("quantity_") and key not in form.fields and value not in ("", "0")
                        for key, value in request.POST.items()
                    ):
                        raise ValidationError(_("An item became unavailable. Review the remaining items before continuing."))
                    order = Order.create_from_cart(
                        customer, vendor, form.items(), form.cleaned_data["address"],
                        customer_note=form.cleaned_data["note"], checkout_key=key,
                        expected_menu_version=form.cleaned_data["menu_version"],
                    )
                except ValidationError as exc:
                    form.add_error(None, exc)
                    form.data = form.data.copy()
                    form.data["menu_version"] = vendor.menu_updated_at.isoformat()
                except IntegrityError:
                    order = orders.first()
                    if order is None:
                        raise
            if order is not None:
                return redirect("orders:detail", code=order.code)
    return render(request, "marketplace/menu.html", {
        "vendor": vendor, "products": products, "form": form,
        "default_address": default, "fees": fees, "previous": previous, "skipped": skipped,
        "show_cart": can_use_cart(customer),
        "public_menu_url": reverse("marketplace:public_menu", args=[vendor.pk], query={"lang": "am" if get_language() == "am" else "en"}),
    })


@require_GET
def public_menu(request, pk):
    vendor = get_object_or_404(Vendor.objects.active(), pk=pk)
    language = "am" if request.GET.get("lang") == "am" else "en"
    snapshot = {
        "shop": str(vendor.pk), "name": vendor.name_for(language), "open": vendor.is_open_now,
        "items": [
            {"id": str(product.pk), "name": product.name_for(language), "price": str(product.price), "max": product.max_per_order}
            for product in vendor.products.available()
        ],
    }
    response = public_page(request, "pwa/menu.html", {"vendor": vendor, "snapshot": snapshot})
    response["X-Tulu-Public-Menu"] = "1"
    return response


class CompoundPicker(forms.Form):
    compound = forms.ModelChoiceField(queryset=Compound.objects.none(), label=_("Delivery compound"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["compound"].queryset = Compound.objects.active()


@never_cache
@require_http_methods(["GET", "POST"])
def choose_compound(request):
    current = delivery_compound(request)
    form = CompoundPicker(request.POST if request.method == "POST" else None, initial={"compound": current})
    if request.method == "POST" and form.is_valid():
        select_delivery_compound(request, form.cleaned_data["compound"])
        return redirect("marketplace:shops")
    return render(request, "marketplace/choose_compound.html", {"form": form})


def add_response(request, message, status, *, url=None, count=None, confirm=False):
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({"message": message, "url": url, "count": count, "confirm": confirm}, status=status)
    (messages.success if status < 400 else messages.error)(request, message)
    return redirect(url or reverse("marketplace:shops"))


@require_GET
@never_cache
def replace_cart(request, pk, product_id):
    if not can_use_cart(request.user):
        raise PermissionDenied
    product = get_object_or_404(
        Product.objects.available().select_related("vendor"), pk=product_id, vendor_id=pk,
    )
    cart = Cart(request.session)
    if not cart.vendor_id or cart.vendor_id == pk:
        return redirect("marketplace:menu", pk=pk)
    return render(request, "marketplace/replace_cart.html", {"product": product, "cart_key": cart.checkout_key})


@require_POST
def add_to_cart(request, pk, product_id):
    if not can_use_cart(request.user):
        raise PermissionDenied
    vendor = get_object_or_404(
        Vendor.objects.active().select_related("block__compound"), pk=pk,
    )
    menu_url = reverse("marketplace:menu", args=[pk])
    product = vendor.products.available().filter(pk=product_id).first()
    if product is None:
        return add_response(request, _("This item is no longer available."), 409, url=menu_url)
    if not (vendor.is_open_now and vendor.block.is_active and vendor.compound.is_active):
        return add_response(request, _("This shop is closed to new orders."), 409, url=menu_url)

    cart = Cart(request.session)
    replacing = cart.vendor_id not in (None, pk)
    if replacing and request.POST.get("replace_cart_key") != cart.checkout_key:
        return add_response(request, _("Your cart is from another shop."), 409, url=reverse(
            "marketplace:replace_cart", args=[pk, product_id],
        ), confirm=True)
    try:
        cart.add(product, replace=replacing)
    except ValidationError as exc:
        return add_response(request, " ".join(exc.messages), 400, url=menu_url)
    url = reverse("marketplace:cart") if replacing else menu_url
    return add_response(request, _('%(name)s added to your cart.') % {'name': product.name}, 200, url=url, count=cart.count)


def cart_display(request, cart):
    vendor = Vendor.objects.select_related("block__compound").filter(pk=cart.vendor_id).first()
    lines = cart.lines()
    compound = delivery_compound(request)
    subtotal = sum((line.total for line in lines if not line.issue), start=0)
    fee = compound.delivery_fee if compound and vendor and vendor.serves(compound) else None
    return {
        "vendor": vendor, "lines": lines, "compound": compound, "subtotal": subtotal,
        "fee": fee, "total": subtotal + fee if fee is not None else None,
        "reorder_skipped": cart.reorder_skipped,
    }


@never_cache
@require_http_methods(["GET", "POST"])
def cart_page(request):
    if not can_use_cart(request.user):
        raise PermissionDenied
    cart = Cart(request.session)
    if request.method == "POST" and cart.items:
        remove = request.POST.get("remove")
        if remove:
            cart.set_quantities({remove: 0})
            return redirect("marketplace:cart")
        quantities = {}
        for line in cart.lines():
            key = str(line.pk)
            try:
                quantity = forms.IntegerField(min_value=0, max_value=32767).clean(request.POST.get(f"quantity_{key}"))
            except ValidationError:
                messages.error(request, _("Enter a valid quantity for each item."))
                return redirect("marketplace:cart")
            if line.product and quantity > line.product.max_per_order:
                messages.error(request, _('You can order up to %(max_per_order)s of %(name)s.') % {'max_per_order': line.product.max_per_order, 'name': line.name})
                return redirect("marketplace:cart")
            quantities[key] = quantity
        cart.set_quantities(quantities)
        if request.POST.get("action") == "checkout" and cart.items:
            if any(line.issue for line in cart.lines()):
                messages.error(request, _("Update the unavailable items before continuing."))
                return redirect("marketplace:cart")
            next_url = reverse("marketplace:cart_checkout")
            return redirect(next_url if request.user.is_authenticated else reverse("accounts:auth", query={"next": next_url}))
        return redirect("marketplace:cart")
    return render(request, "marketplace/cart.html", {
        **cart_display(request, cart), "imported_draft": request.session.get("imported_draft"),
    })


class OfflineDraftForm(forms.Form):
    draft = forms.JSONField(widget=forms.HiddenInput)
    replace = forms.BooleanField(required=False)
    cart_key = forms.UUIDField(required=False, widget=forms.HiddenInput)

    def clean_draft(self):
        draft = self.cleaned_data["draft"]
        if not isinstance(draft, dict) or not isinstance(draft.get("items"), list) or not 1 <= len(draft["items"]) <= 100:
            raise ValidationError(_("This cart draft could not be read."))
        shop = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(draft.get("shop"))
        draft_id = forms.UUIDField().clean(draft.get("id"))
        items = {}
        for item in draft["items"]:
            if not isinstance(item, dict):
                raise ValidationError(_("This cart draft could not be read."))
            pk = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(item.get("id"))
            quantity = forms.IntegerField(min_value=1, max_value=32767).clean(item.get("quantity"))
            name = item.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 150 or pk in items:
                raise ValidationError(_("This cart draft could not be read."))
            items[pk] = (quantity, name)
        return draft_id, shop, items


@never_cache
@require_http_methods(["GET", "POST"])
def review_draft(request):
    if not can_use_cart(request.user):
        raise PermissionDenied
    cart = Cart(request.session)
    form = OfflineDraftForm(request.POST if request.method == "POST" else None, initial={"cart_key": cart.checkout_key})
    if request.method == "POST" and form.is_valid():
        draft_id, shop, wanted = form.cleaned_data["draft"]
        vendor = Vendor.objects.active().filter(pk=shop).first()
        if not vendor or not vendor.is_open_now:
            form.add_error(None, _("This shop is closed to new orders."))
        elif cart.items and (not form.cleaned_data["replace"] or str(form.cleaned_data["cart_key"]) != cart.checkout_key):
            form.add_error(None, _("Review and confirm before replacing your current cart."))
        else:
            products = vendor.products.available().in_bulk(wanted)
            items = [(product, product.clamp_quantity(wanted[pk][0]), "") for pk, product in products.items()]
            skipped = [name for pk, (_, name) in wanted.items() if pk not in products]
            if items:
                cart.load_review_items(vendor.pk, items, skipped)
                request.session["imported_draft"] = str(draft_id)
                messages.info(request, _("Draft restored. Review current prices and quantities before checkout."))
                return redirect("marketplace:cart")
            form.add_error(None, _("The items in this draft are currently unavailable."))
    if form.is_bound:
        form.data = form.data.copy()
        form.data["cart_key"] = cart.checkout_key or ""
    return render(request, "marketplace/draft_review.html", {"form": form, "cart": cart})


@web_account
@require_http_methods(["GET", "POST"])
def cart_checkout(request):
    if request.user.role != Role.CUSTOMER:
        raise PermissionDenied
    cart = Cart(request.session)
    posted_key = None
    if request.method == "POST":
        try:
            posted_key = forms.UUIDField().clean(request.POST.get("checkout_key"))
        except ValidationError:
            messages.error(request, _("Review your cart before placing the order."))
            return redirect("marketplace:cart")
        existing = Order.objects.for_customer(request.user).filter(checkout_key=posted_key).first()
        if existing:
            cart.clear(posted_key)
            return redirect("orders:detail", code=existing.code)
    if not cart.items:
        return redirect("marketplace:cart")
    context = cart_display(request, cart)
    vendor, lines = context["vendor"], context["lines"]
    if not vendor or not vendor.is_open_now or any(line.issue for line in lines):
        messages.error(request, _("Review the cart before ordering. The shop or items have changed."))
        return redirect("marketplace:cart")

    addresses = request.user.addresses.select_related("block__compound").filter(
        block__is_active=True, block__compound__is_active=True,
    ).order_by("-is_default", "-last_used_at", "-pk")
    try:
        address_id = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1).clean(request.GET.get("address"))
    except ValidationError:
        address_id = None
    compound = context["compound"]
    default = addresses.filter(pk=address_id).first() if address_id else None
    if default is None:
        default = addresses.filter(block__compound=compound).first() if compound else None
        default = default or addresses.first()
    menu_version = vendor.menu_updated_at.isoformat()
    form = CartCheckoutForm(
        request.POST if request.method == "POST" else None, addresses=addresses,
        initial={
            "address": default, "menu_version": menu_version, "checkout_key": cart.checkout_key,
            "delivery_fee": default.compound.fee_for(context["subtotal"]) if default else None,
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            if str(posted_key) != cart.checkout_key:
                raise ValidationError(_("Your cart changed. Review the current items and quantities before placing the order."))
            if not form.cleaned_data["menu_version"]:
                raise ValidationError(_("Review the latest prices before placing the order."))
            order = Order.create_from_cart(
                request.user, vendor, [(line.product, line.quantity) for line in lines],
                form.cleaned_data["address"], customer_note=form.cleaned_data["note"],
                checkout_key=posted_key, expected_menu_version=form.cleaned_data["menu_version"],
                expected_delivery_fee=form.cleaned_data["delivery_fee"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            form.data = form.data.copy()
            form.data.update({"menu_version": menu_version, "checkout_key": cart.checkout_key})
        except IntegrityError:
            order = Order.objects.for_customer(request.user).filter(checkout_key=posted_key).first()
            if order is None:
                raise
            cart.clear(posted_key)
            return redirect("orders:detail", code=order.code)
        else:
            cart.clear(posted_key)
            return redirect("orders:detail", code=order.code)
    selected = default
    if form.is_bound:
        selected = form.cleaned_data.get("address") or default
    delivers = selected and vendor.serves(selected.compound)
    fee = selected.compound.fee_for(context["subtotal"]) if delivers else None
    if form.is_bound:
        form.data = form.data.copy()
        form.data.update({"address": selected.pk if selected else "", "delivery_fee": fee})
    context.update({
        "form": form, "selected_address": selected,
        "fee": fee, "total": context["subtotal"] + fee if fee is not None else None,
    })
    return render(request, "marketplace/cart_checkout.html", context)


@web_account
@require_GET
def address_book(request):
    if request.user.role != Role.CUSTOMER:
        raise PermissionDenied
    addresses = request.user.addresses.select_related("block__compound")
    checkout = reverse("marketplace:cart_checkout")
    return render(request, "marketplace/addresses.html", {
        "addresses": addresses, "checkout": checkout if safe_next_url(request) == checkout else "",
    })


@web_account
@require_http_methods(["GET", "POST"])
def save_address(request, pk=None):
    if request.user.role != Role.CUSTOMER:
        raise PermissionDenied
    next_url = safe_next_url(request)
    checkout = reverse("marketplace:cart_checkout")
    addresses = request.user.addresses.select_related("block__compound")
    if request.method == "GET":
        address = get_object_or_404(addresses, pk=pk) if pk is not None else None
        form = AddressForm(instance=address)
    else:
        try:
            with transaction.atomic():
                customer = User.objects.select_for_update().get(pk=request.user.pk)
                address = get_object_or_404(addresses, pk=pk) if pk is not None else None
                form = AddressForm(request.POST, instance=address)
                if form.is_valid():
                    if address is None:
                        fields = {key: value for key, value in form.cleaned_data.items() if key != "compound"}
                        address = customer.add_address(**fields)
                    else:
                        form.save()
                    messages.success(request, _("Delivery address saved."))
                    if next_url == checkout:
                        return redirect(reverse("marketplace:cart_checkout", query={"address": address.pk}))
                    return redirect(next_url or reverse("marketplace:addresses"))
        except IntegrityError:
            form.add_error(None, _("You already saved this delivery address."))
    return render(request, "marketplace/address.html", {
        "form": form, "address": address, "next": next_url, "checkout": next_url == checkout,
    })


@web_account
@require_POST
def address_action(request, pk):
    if request.user.role != Role.CUSTOMER:
        raise PermissionDenied
    with transaction.atomic():
        customer = User.objects.select_for_update().get(pk=request.user.pk)
        address = get_object_or_404(customer.addresses.select_related("block__compound"), pk=pk)
        if request.POST.get("action") == "default":
            if not address.block.is_active or not address.block.compound.is_active:
                messages.error(request, _("This address is outside the current delivery area."))
            else:
                address.make_default()
                messages.success(request, _("Default delivery address updated."))
        elif request.POST.get("action") == "remove":
            address.delete()
            messages.success(request, _("Delivery address removed."))
        else:
            raise Http404
    return redirect("marketplace:addresses")


class ShopLocationForm(forms.ModelForm):
    class Meta:
        model = Vendor
        fields = ("address", "latitude", "longitude", "max_delivery_km")
        labels = {"address": _("Shop address"), "latitude": _("GPS latitude"), "longitude": _("GPS longitude"), "max_delivery_km": _("Delivery radius (km)")}


@web_account
@require_http_methods(["GET", "POST"])
def shop_location(request, pk):
    shop = get_object_or_404(
        Vendor.objects.managed_by(request.user).select_related("owner", "block__compound"), pk=pk,
    )
    form = ShopLocationForm(request.POST if request.method == "POST" else None, instance=shop)
    if request.method == "POST" and form.is_valid():
        shop.save(update_fields=list(form.fields))
        messages.success(request, _("Shop location saved."))
        return redirect("marketplace:location", pk=shop.pk)
    return render(request, "marketplace/shop_location.html", {"shop": shop, "form": form})


@web_account
@require_POST
def shop_availability(request, pk):
    action = request.POST.get("action")
    if action not in ("open", "pause"):
        raise Http404
    with transaction.atomic():
        shop = get_object_or_404(Vendor.objects.managed_by(request.user).select_for_update(), pk=pk)
        if action == "open" and not shop.is_active:
            messages.error(request, _("An administrator must reinstate this shop before it can open."))
        else:
            shop.open_shop() if action == "open" else shop.close_shop()
            update = _("%(name)s is open.") if shop.is_open_now else _("%(name)s is closed to new orders.")
            messages.success(request, update % {"name": shop.name_for(get_language())})
    query = {"tab": "products"} if request.POST.get("tab") == "products" else None
    return redirect(reverse("orders:vendor", query=query) + f"#shop-{pk}")


@web_account
@require_POST
def product_availability(request, shop_pk, pk):
    action = request.POST.get("action")
    if action not in ("available", "sold_out"):
        raise Http404
    with transaction.atomic():
        shop = get_object_or_404(Vendor.objects.managed_by(request.user).select_for_update(), pk=shop_pk)
        product = get_object_or_404(Product.objects.active().select_for_update(), pk=pk, vendor=shop)
        product.mark_available() if action == "available" else product.mark_finished()
        update = _("%(name)s is available.") if product.is_available else _("%(name)s is sold out.")
        messages.success(request, update % {"name": product.name_for(get_language())})
    return redirect(reverse("orders:vendor", query={"tab": "products", "stock": shop_pk}) + f"#shop-{shop_pk}")
