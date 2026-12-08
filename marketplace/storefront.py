from dataclasses import dataclass
from decimal import Decimal
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.utils.translation import get_language, gettext_lazy as _

from accounts.models import Role

from .models import Compound, Product


def can_use_cart(user):
    return not user.is_authenticated or (
        user.role == Role.CUSTOMER and user.is_active and user.is_phone_verified
    )


def delivery_compound(request):
    if not hasattr(request, "_delivery_compound"):
        if "delivery_compound" in request.session:
            compound = Compound.objects.active().filter(pk=request.session["delivery_compound"]).first()
        else:
            address = request.user.default_address if request.user.is_authenticated and request.user.is_customer else None
            compound = address.block.compound if address and address.block.is_active and address.block.compound.is_active else None
        request._delivery_compound = compound
    return request._delivery_compound


def select_delivery_compound(request, compound):
    value = compound.pk if compound else None
    if request.session.get("delivery_compound", "") != value:
        request.session["delivery_compound"] = value
    request._delivery_compound = compound


def storefront(request):
    if not can_use_cart(request.user):
        return {}
    return {"storefront": {"compound": delivery_compound(request), "cart_count": Cart(request.session).count}}


@dataclass
class CartLine:
    pk: int
    name: str
    quantity: int
    saved_price: Decimal
    product: Product | None
    issue: str = ""

    @property
    def price(self):
        return self.product.price if self.product else self.saved_price

    @property
    def total(self):
        return self.price * self.quantity

    @property
    def price_changed(self):
        return self.price != self.saved_price


class Cart:
    session_key = "storefront_cart"

    def __init__(self, session):
        self.session = session
        self.data = session.get(self.session_key, {})

    @property
    def vendor_id(self):
        return self.data.get("vendor")

    @property
    def checkout_key(self):
        return self.data.get("checkout_key")

    @property
    def items(self):
        return self.data.get("items", {})

    @property
    def reorder_skipped(self):
        return self.data.get("reorder_skipped", [])

    @property
    def count(self):
        return sum(line["quantity"] for line in self.items.values())

    def save(self, vendor_id, items):
        if not items:
            self.clear()
        elif vendor_id != self.vendor_id or items != self.items:
            skipped = self.reorder_skipped if vendor_id == self.vendor_id else []
            self.data = {"vendor": vendor_id, "items": items, "checkout_key": str(uuid4())}
            if skipped:
                self.data["reorder_skipped"] = skipped
            self.session[self.session_key] = self.data

    def load_review_items(self, vendor_id, items, skipped):
        self.save(vendor_id, {
            str(product.pk): {"name": product.name, "quantity": quantity, "price": str(product.price)}
            for product, quantity, _ in items
        })
        self.data["reorder_skipped"] = skipped
        self.session[self.session_key] = self.data

    def add(self, product, replace=False):
        items = {} if replace else self.items.copy()
        key = str(product.pk)
        line = items.get(key, {"name": product.name, "quantity": 0, "price": str(product.price)})
        quantity = line["quantity"] + 1
        if quantity > product.max_per_order:
            raise ValidationError(_('You can order up to %(max_per_order)s of %(name)s.') % {'max_per_order': product.max_per_order, 'name': product.name})
        items[key] = {**line, "quantity": quantity}
        self.save(product.vendor_id, items)

    def set_quantities(self, quantities):
        self.save(self.vendor_id, {
            pk: {**line, "quantity": quantities.get(pk, line["quantity"])}
            for pk, line in self.items.items() if quantities.get(pk, line["quantity"]) > 0
        })

    def clear(self, checkout_key=None):
        if checkout_key is None or self.checkout_key == str(checkout_key):
            self.session.pop(self.session_key, None)
            self.data = {}

    def lines(self):
        if not self.items:
            return []
        products = Product.objects.filter(vendor_id=self.vendor_id).in_bulk(self.items)
        lines = []
        for key, entry in self.items.items():
            pk = int(key)
            product = products.get(pk)
            issue = ""
            if product is None or not product.is_active or not product.is_available:
                issue = _("This item is no longer available.")
            elif entry["quantity"] > product.max_per_order:
                issue = _("Reduce the quantity to %(max)s or fewer.") % {"max": product.max_per_order}
            name = product.name_for(get_language()) if product else entry["name"]
            lines.append(CartLine(pk, name, entry["quantity"], Decimal(entry["price"]), product, issue))
        return lines
