"""Cash orders, delivery status, and vendor commission records."""

import secrets
from datetime import timedelta
from decimal import Decimal

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Count, DecimalField, F, Prefetch, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import get_language, gettext, gettext_lazy as _

from accounts.models import ACTIVE_ORDER_STATUSES

MONEY = Decimal("0.01")
ZERO = Decimal("0.00")
MISSED_ORDER_REASON = "The shop did not answer in time."
SHOP_ACCEPTED_NOTE = "Accepted by the shop. Your order is on the way."
ORDER_PLACED_NOTE = "Order placed"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I to avoid mix-ups


def _setting(name, default):
    return getattr(settings, name, default)


def _money(value):
    """Round to 2 decimals the same way Vendor.commission_for does."""
    return Decimal(value).quantize(MONEY)


def _new_code(length=5):
    return "".join(secrets.choice(CODE_ALPHABET) for _i in range(length))


def _is_logged_in(user):
    return bool(user) and getattr(user, "is_authenticated", False)


def _is_admin(user):
    """Superusers, staff and admin-role users can do anything."""
    return _is_logged_in(user) and (
        user.is_superuser or user.is_staff or getattr(user, "role", "") == "admin"
    )


# --------------------------------------------------------------------------
# Choices
# --------------------------------------------------------------------------


class Status(models.TextChoices):
    PENDING = "pending", _("Waiting for the shop")
    ON_THE_WAY = "on_the_way", _("On the way")
    DELIVERED = "delivered", _("Delivered")
    REJECTED = "rejected", _("Rejected by the shop")
    CANCELLED = "cancelled", _("Cancelled")
    FAILED = "failed", _("Delivery failed")


ACTIVE_STATUSES = tuple(ACTIVE_ORDER_STATUSES)
OPEN_STATUSES = (Status.PENDING, *ACTIVE_STATUSES)
FINAL_STATUSES = (Status.DELIVERED, Status.REJECTED, Status.CANCELLED, Status.FAILED)
NOT_COMPLETED_STATUSES = (Status.REJECTED, Status.CANCELLED, Status.FAILED)

PROGRESS = {
    Status.PENDING: 10,
    Status.ON_THE_WAY: 85,
    Status.DELIVERED: 100,
}

# Who should be told when an order reaches a status (for the notifications app).
STATUS_AUDIENCE = {
    Status.PENDING: ("vendor",),
    Status.ON_THE_WAY: ("customer", "rider"),
    Status.DELIVERED: ("customer", "vendor"),
    Status.REJECTED: ("customer",),
    Status.CANCELLED: ("customer", "vendor", "rider"),
    Status.FAILED: ("customer", "vendor"),
}


class PaymentMethod(models.TextChoices):
    CASH = "cash", _("Cash on delivery")


class PaymentStatus(models.TextChoices):
    UNPAID = "unpaid", _("Not paid yet")
    PAID = "paid", _("Paid")
    REFUNDED = "refunded", _("Refunded")


class Channel(models.TextChoices):
    APP = "app", _("App or website")
    TELEGRAM = "telegram", "Telegram"
    PHONE = "phone", _("Phone call")


class DeliveredBy(models.TextChoices):
    RIDER = "rider", _("Our rider")
    VENDOR = "vendor", _("The shop itself")


# --------------------------------------------------------------------------
# Queryset
# --------------------------------------------------------------------------


def _sum(field, **where):
    return Coalesce(
        Sum(field, filter=Q(**where) if where else None),
        Value(ZERO),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )


class OrderQuerySet(models.QuerySet):
    # ---- by status --------------------------------------------------------

    def pending(self):
        return self.filter(status=Status.PENDING)

    def active(self):
        """Accepted, preparing, ready or on the way."""
        return self.filter(status__in=ACTIVE_STATUSES)

    def open(self):
        return self.filter(status__in=OPEN_STATUSES)

    def final(self):
        return self.filter(status__in=FINAL_STATUSES)

    def delivered(self):
        return self.filter(status=Status.DELIVERED)

    def not_completed(self):
        return self.filter(status__in=NOT_COMPLETED_STATUSES)

    # ---- by person and place ---------------------------------------------

    def for_customer(self, user):
        return self.filter(customer=user)

    def for_vendor(self, vendor):
        return self.filter(vendor=vendor)

    def for_vendor_user(self, user):
        """Orders of every shop this user may manage (all shops for staff)."""
        Vendor = apps.get_model("marketplace", "Vendor")
        return self.filter(vendor__in=Vendor.objects.managed_by(user))

    def for_rider(self, user):
        return self.filter(rider=user)

    def delivered_by_shop(self):
        return self.filter(delivery_by=DeliveredBy.VENDOR)

    def delivered_by_riders(self):
        return self.filter(delivery_by=DeliveredBy.RIDER)

    def shop_to_deliver(self, vendor=None):
        """The shop's deliveries in progress."""
        qs = self.filter(
            delivery_by=DeliveredBy.VENDOR, status=Status.ON_THE_WAY
        ).order_by("accepted_at", "created_at")
        return qs.filter(vendor=vendor) if vendor is not None else qs

    def delivering_to(self, compound):
        return self.filter(block__compound=compound)

    def picking_up_in(self, compound):
        return self.filter(vendor__block__compound=compound)

    def with_details(self):
        """Everything a screen needs in few queries (no N+1)."""
        return self.select_related(
            "customer", "rider", "vendor__block__compound", "block__compound"
        ).prefetch_related(Prefetch("items", queryset=OrderItem.objects.select_related("product")))

    # ---- rider screen -----------------------------------------------------

    def needing_rider(self):
        return self.filter(
            rider__isnull=True,
            delivery_by=DeliveredBy.RIDER,
            status=Status.ON_THE_WAY,
        )

    def ready_for_riders(self, compound=None):
        qs = self.needing_rider().order_by("accepted_at", "created_at")
        return qs.picking_up_in(compound) if compound is not None else qs

    # ---- time -------------------------------------------------------------

    def today(self):
        return self.filter(created_at__date=timezone.localdate())

    def between(self, start=None, end=None):
        """start and end are dates; both ends included."""
        qs = self
        if start:
            qs = qs.filter(created_at__date__gte=start)
        if end:
            qs = qs.filter(created_at__date__lte=end)
        return qs

    def stale_pending(self, minutes=None):
        minutes = minutes or _setting("ORDER_ACCEPT_TIMEOUT_MINUTES", 10)
        return self.filter(
            status=Status.PENDING, created_at__lte=timezone.now() - timedelta(minutes=minutes)
        )

    def unanswered(self):
        """Overdue pending orders and orders missed in the last seven days."""
        now = timezone.now()
        cutoff = now - timedelta(minutes=_setting("ORDER_ACCEPT_TIMEOUT_MINUTES", 10))
        return self.filter(
            Q(status=Status.PENDING, created_at__lte=cutoff)
            | Q(status=Status.CANCELLED, cancel_reason=MISSED_ORDER_REASON,
                cancelled_at__gte=now - timedelta(days=7))
        )

    def late(self):
        """Still active after the promised delivery time."""
        return self.active().filter(estimated_delivery_at__lt=timezone.now())

    def expire_pending(self, minutes=None):
        """
        Run every minute from a background job: cancels orders the shop never
        answered. Returns how many were cancelled.
        """
        count = 0
        for order in self.stale_pending(minutes):
            try:
                order._transition(
                    Status.CANCELLED,
                    (Status.PENDING,),
                    None,
                    note=MISSED_ORDER_REASON,
                    cancel_reason=MISSED_ORDER_REASON,
                    cancelled_at=timezone.now(),
                )
                count += 1
            except ValidationError:
                continue
        return count

    # ---- money ------------------------------------------------------------

    def unsettled_vendor(self):
        """Delivered orders with an outstanding vendor settlement."""
        return self.delivered().filter(vendor_settled_at__isnull=True)

    def cash_outstanding(self):
        """Cash orders delivered by a rider whose money isn't handed in yet."""
        return self.delivered().filter(
            delivery_by=DeliveredBy.RIDER,
            payment_method=PaymentMethod.CASH,
            rider_cash_returned_at__isnull=True,
            vendor_collects_payment=False,
        )

    def shops_owing(self):
        return self.unsettled_vendor().filter(vendor_collects_payment=True)

    def overdue_commissions(self):
        return self.shops_owing().filter(
            payment_status=PaymentStatus.PAID,
            delivered_at__date__lt=timezone.localdate().replace(day=1),
        )

    def vendor_commissions(self, vendor, start, end):
        """Completed vendor-collected orders in the given local date range."""
        return self.delivered().for_vendor(vendor).filter(
            vendor_collects_payment=True, delivered_at__date__range=(start, end),
        )

    def needing_refund(self):
        return self.filter(payment_status=PaymentStatus.PAID, status__in=NOT_COMPLETED_STATUSES)

    def summary(self):
        """
        Totals for any group of orders. Use on delivered orders:
        Order.objects.delivered().today().summary()
        """
        data = self.aggregate(
            orders=Count("pk"),
            customers=Count("customer", distinct=True),
            subtotal=_sum("subtotal"),
            delivery_fees=_sum("delivery_fee"),
            delivery_fees_kept=_sum(
                "delivery_fee", delivery_by=DeliveredBy.RIDER, vendor_collects_payment=False,
            ),
            shop_delivery_fees=_sum("delivery_fee", delivery_by=DeliveredBy.VENDOR),
            shop_delivery_tips=_sum("tip", delivery_by=DeliveredBy.VENDOR),
            shop_delivered_orders=Count("pk", filter=Q(delivery_by=DeliveredBy.VENDOR)),
            commission=_sum("commission_amount"),
            vendor_payout=_sum("vendor_payout"),
            rider_pay=_sum("rider_pay"),
            tips=_sum("tip"),
            total=_sum("total"),
        )
        # Only the legacy platform-collection flow retained delivery fees.
        data["platform_revenue"] = (
            data["delivery_fees_kept"] + data["commission"] - data["rider_pay"]
        )
        data["average_basket"] = (
            _money(data["subtotal"] / data["orders"]) if data["orders"] else ZERO
        )
        return data

    def vendor_statement(self, vendor, start=None, end=None):
        return self.delivered().for_vendor(vendor).between(start, end).summary()

    def vendor_balance(self, vendor):
        """
        What is still unsettled with one shop. net > 0: you owe the shop;
        net < 0: the shop owes you (cash it collected itself).
        """
        open_orders = self.unsettled_vendor().for_vendor(vendor)
        we_owe = open_orders.filter(vendor_collects_payment=False).aggregate(
            total=_sum("vendor_payout")
        )["total"]
        shop_owes = open_orders.shops_owing().aggregate(total=_sum("commission_amount"))["total"]
        return {"we_owe_shop": we_owe, "shop_owes_us": shop_owes, "net": we_owe - shop_owes}

    def rider_statement(self, user, start=None, end=None):
        data = self.delivered().for_rider(user).between(start, end).summary()
        data["rider_total"] = data["rider_pay"] + data["tips"]
        return data

    def customers_count(self):
        return self.values("customer").distinct().count()


# --------------------------------------------------------------------------
# Order
# --------------------------------------------------------------------------


class Order(models.Model):
    code = models.CharField(
        max_length=8, unique=True, editable=False, help_text=_("Short code to read out, e.g. K7P3A.")
    )
    checkout_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    # who and where
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="orders"
    )
    vendor = models.ForeignKey(
        "marketplace.Vendor", on_delete=models.PROTECT, related_name="orders"
    )
    rider = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deliveries",
        limit_choices_to={"role": "rider"},
    )
    placed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders_entered",
        help_text=_("Set when staff typed in a phone order."),
    )
    channel = models.CharField(max_length=10, choices=Channel.choices, default=Channel.APP)
    delivery_by = models.CharField(
        max_length=6,
        choices=DeliveredBy.choices,
        default=DeliveredBy.VENDOR,
        db_index=True,
        help_text=_("Our rider, or the shop's own staff. No rider is used for shop deliveries."),
    )

    # delivery address: the saved address plus a frozen copy of what it said
    address = models.ForeignKey(
        "accounts.SavedAddress",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="orders",
    )
    block = models.ForeignKey(
        "marketplace.Block", on_delete=models.PROTECT, related_name="orders"
    )
    floor = models.PositiveSmallIntegerField(default=0)
    door = models.CharField(max_length=10)
    address_code = models.CharField(max_length=40, help_text=_("e.g. C1-B94-F3-D12"))
    address_note = models.CharField(max_length=200, blank=True)
    customer_name = models.CharField(max_length=120, blank=True)
    customer_phone = models.CharField(max_length=13)
    distance_km = models.DecimalField(
        max_digits=8, decimal_places=3, null=True, blank=True,
        help_text=_("Straight-line GPS distance from the shop to the compound at order time."),
    )

    # status
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True
    )

    # money (all frozen at order time)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    delivery_fee = models.DecimalField(max_digits=7, decimal_places=2, default=ZERO)
    tip = models.DecimalField(
        max_digits=7, decimal_places=2, default=ZERO, validators=[MinValueValidator(0)]
    )
    total = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    commission_rate = models.DecimalField(max_digits=4, decimal_places=2, default=ZERO)
    commission_amount = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    vendor_payout = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    rider_pay = models.DecimalField(max_digits=7, decimal_places=2, default=ZERO)

    # payment and settlement
    payment_method = models.CharField(
        max_length=10, choices=PaymentMethod.choices, default=PaymentMethod.CASH
    )
    payment_status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID, db_index=True
    )
    vendor_collects_payment = models.BooleanField(default=True, editable=False)
    payment_reference = models.CharField(max_length=60, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    vendor_settled_at = models.DateTimeField(null=True, blank=True)
    rider_cash_returned_at = models.DateTimeField(null=True, blank=True)

    # notes
    customer_note = models.CharField(max_length=300, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True)

    # timeline
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    assigned_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    estimated_ready_at = models.DateTimeField(null=True, blank=True)
    estimated_delivery_at = models.DateTimeField(null=True, blank=True)

    # rating (once, by the customer, after delivery)
    vendor_rating = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    rider_rating = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    review = models.CharField(max_length=300, blank=True)
    rated_at = models.DateTimeField(null=True, blank=True)

    objects = OrderQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["vendor", "status"]),
            models.Index(fields=["customer", "-created_at"]),
            models.Index(fields=["rider", "status"]),
        ]

    def __str__(self):
        return f"#{self.code} {self.vendor.name} -> {self.address_code} ({self.status})"

    # ======================================================================
    # Creating orders
    # ======================================================================

    @classmethod
    def _normalize_items(cls, items):
        """
        Accepts [(product_or_id, qty), (product_or_id, qty, "note")] or
        [{"product": p, "quantity": 2, "note": "..."}] and merges duplicates.
        """
        merged = {}
        for entry in items or []:
            if isinstance(entry, dict):
                product = entry["product"]
                qty = entry.get("quantity", 1)
                note = entry.get("note", "")
            else:
                product, qty = entry[0], entry[1]
                note = entry[2] if len(entry) > 2 else ""
            pid = getattr(product, "pk", product)
            try:
                qty = int(qty)
            except (TypeError, ValueError):
                raise ValidationError(_("Quantity must be a number."))
            if qty < 1:
                raise ValidationError(_("Quantity must be at least 1."))
            current = merged.setdefault(pid, {"quantity": 0, "note": ""})
            current["quantity"] += qty
            if note:
                current["note"] = str(note)[:120]
        if not merged:
            raise ValidationError(_("Your basket is empty."))
        return merged

    @classmethod
    @transaction.atomic
    def create_from_cart(
        cls,
        customer,
        vendor,
        items,
        address,
        payment_method=PaymentMethod.CASH,
        customer_note="",
        channel=Channel.APP,
        placed_by=None,
        tip=0,
        delivery_by=None,
        checkout_key=None,
        expected_menu_version=None,
        expected_delivery_fee=None,
    ):
        """Validate the cart and freeze its prices, delivery distance, and commission."""
        Product = apps.get_model("marketplace", "Product")

        if payment_method != PaymentMethod.CASH:
            raise ValidationError(_("Cash on delivery is the only payment option."))
        if not customer.is_active:
            raise ValidationError(_("This account is blocked."))
        if address is None:
            raise ValidationError(_("Choose a delivery address."))
        if address.user_id != customer.pk:
            raise ValidationError(_("That address belongs to someone else."))
        block = address.block
        compound = block.compound
        if not (block.is_active and compound.is_active):
            raise ValidationError(_("Deliveries to this address are paused."))
        if not compound.has_coordinates:
            raise ValidationError(_("The delivery compound needs a GPS pin."))

        vendor_id = vendor.pk
        if not type(vendor).objects.select_for_update().filter(pk=vendor_id).exists():
            raise ValidationError(_("This shop is no longer available."))
        vendor = (
            type(vendor).objects.nearest_to(compound).select_related("block__compound")
            .filter(pk=vendor_id).first()
        )
        if vendor is None:
            raise ValidationError(_("This shop is closed or outside your compound's delivery area."))
        if expected_menu_version and vendor.menu_updated_at.isoformat() != expected_menu_version:
            raise ValidationError(_("The menu changed. Review the current prices and quantities before placing your order."))

        # --- the items ---
        wanted = cls._normalize_items(items)
        products = {p.pk: p for p in Product.objects.filter(pk__in=wanted.keys())}
        lines = []
        subtotal = ZERO
        for pid, data in wanted.items():
            product = products.get(pid)
            if product is None or product.vendor_id != vendor.pk:
                raise ValidationError(_("An item in your basket is not sold by this shop."))
            if not (product.is_active and product.is_available):
                raise ValidationError(
                    _("%(item)s is finished."), params={"item": product.name}
                )
            if data["quantity"] > product.max_per_order:
                raise ValidationError(
                    _("You can order at most %(max)s of %(item)s."),
                    params={"max": product.max_per_order, "item": product.name},
                )
            line_total = _money(product.price * data["quantity"])
            subtotal += line_total
            lines.append((product, data, line_total))
        if not vendor.meets_minimum(subtotal):
            raise ValidationError(
                _("The minimum order from %(shop)s is %(minimum)s ETB."),
                params={"shop": vendor.name, "minimum": vendor.min_order_amount},
            )
        delivery_fee = compound.fee_for(subtotal)
        if expected_delivery_fee is not None and delivery_fee != expected_delivery_fee:
            raise ValidationError(_("The delivery fee changed. Review the new total before placing your order."))

        # --- who delivers ---
        mode = (
            DeliveredBy.VENDOR
            if vendor.delivers_itself or (vendor.can_self_deliver and delivery_by != DeliveredBy.RIDER)
            else DeliveredBy.RIDER
        )

        # --- the order ---
        order = cls(
            checkout_key=checkout_key,
            delivery_by=mode,
            customer=customer,
            vendor=vendor,
            placed_by=placed_by,
            channel=channel,
            address=address,
            block=block,
            floor=address.floor,
            door=address.door,
            address_code=address.code,
            address_note=address.note,
            customer_name=customer.display_name,
            customer_phone=customer.phone,
            distance_km=Decimal(str(vendor.distance_km)).quantize(Decimal("0.001")),
            subtotal=_money(subtotal),
            delivery_fee=delivery_fee,
            tip=_money(tip or 0),
            commission_rate=vendor.commission_rate,
            rider_pay=ZERO if mode == DeliveredBy.VENDOR else _money(_setting("RIDER_PAY_PER_ORDER", 20)),
            payment_method=payment_method,
            customer_note=(customer_note or "")[:300],
        )
        order._apply_money()
        order.save()
        OrderItem.objects.bulk_create(
            [
                OrderItem(
                    order=order,
                    product=product,
                    product_name=product.name,
                    unit=product.unit,
                    unit_price=product.price,
                    quantity=data["quantity"],
                    line_total=line_total,
                    note=data["note"],
                )
                for product, data, line_total in lines
            ]
        )
        order._log("status", placed_by or customer, ORDER_PLACED_NOTE, to_status=Status.PENDING)
        address.mark_used()
        return order

    @classmethod
    @transaction.atomic
    def create_phone_order(
        cls, staff, phone, vendor, items, block, floor, door, name="", customer_note="", tip=0
    ):
        """
        For customers who just call you. Staff only. Finds or creates the
        customer from the phone number, saves the address, and places a
        cash order marked as a phone order.
        """
        if not _is_admin(staff):
            raise PermissionDenied
        User = apps.get_model(settings.AUTH_USER_MODEL)
        customer, _created = User.objects.get_or_create_by_phone(phone)
        if name and not customer.full_name:
            customer.full_name = name.strip()
            customer.save(update_fields=["full_name"])
        block.validate_address(floor, door)
        address = customer.add_address(block, floor, door)
        return cls.create_from_cart(
            customer,
            vendor,
            items,
            address,
            payment_method=PaymentMethod.CASH,
            customer_note=customer_note,
            channel=Channel.PHONE,
            placed_by=staff,
            tip=tip,
        )

    def reorder_items(self):
        """Return available items from this order and the names that cannot be reordered."""
        items, skipped = [], []
        for line in self.items.select_related("product"):
            product = line.product
            if (
                product is not None
                and product.vendor_id == self.vendor_id
                and product.is_active
                and product.is_available
            ):
                items.append((product, product.clamp_quantity(line.quantity), line.note))
            else:
                skipped.append(line.product_name)
        return items, skipped

    def reorder(self, address=None):
        """Place a repeat order at today's prices using the supplied or saved address."""
        address = address or self.address or self.customer.default_address
        items, skipped = self.reorder_items()
        if not items:
            raise ValidationError(_("None of these items are available right now."))
        order = type(self).create_from_cart(
            self.customer,
            self.vendor,
            items,
            address,
            customer_note=self.customer_note,
            channel=self.channel,
        )
        return order, skipped

    # ======================================================================
    # Money
    # ======================================================================

    def _apply_money(self):
        self.commission_amount = _money(self.subtotal * self.commission_rate / Decimal(100))
        self.vendor_payout = self.subtotal - self.commission_amount
        self.total = self.subtotal + self.delivery_fee + self.tip

    @property
    def delivered_by_shop(self):
        return self.delivery_by == DeliveredBy.VENDOR

    @property
    def platform_revenue(self):
        """Commission less rider costs, with fees retained only on legacy orders."""
        if self.delivered_by_shop:
            return self.commission_amount
        retained_fee = ZERO if self.vendor_collects_payment else self.delivery_fee
        return retained_fee + self.commission_amount - self.rider_pay

    @property
    def rider_total_pay(self):
        if self.delivered_by_shop:
            return ZERO
        return self.rider_pay + self.tip

    @property
    def shop_delivery_income(self):
        """Delivery fee + tip that a self-delivering shop keeps."""
        return self.delivery_fee + self.tip if self.delivered_by_shop else ZERO

    @property
    def cash_to_collect(self):
        """Cash due from the customer, collected on behalf of the recorded recipient."""
        if self.payment_method == PaymentMethod.CASH and self.payment_status == PaymentStatus.UNPAID:
            return self.total
        return ZERO

    @property
    def is_paid(self):
        return self.payment_status == PaymentStatus.PAID

    @property
    def needs_refund(self):
        return self.is_paid and self.status in NOT_COMPLETED_STATUSES

    @property
    def cash_with_rider(self):
        return (
            self.status == Status.DELIVERED
            and self.delivery_by == DeliveredBy.RIDER
            and self.payment_method == PaymentMethod.CASH
            and self.rider_cash_returned_at is None
            and not self.vendor_collects_payment
        )

    @property
    def cash_with_shop(self):
        """The vendor collected payment and still owes its commission."""
        return (
            self.status == Status.DELIVERED
            and self.vendor_collects_payment
            and self.vendor_settled_at is None
        )

    @property
    def shop_owes_amount(self):
        """What the shop must hand you for this order (its commission)."""
        return self.commission_amount if self.cash_with_shop else ZERO

    @property
    def vendor_is_settled(self):
        return self.vendor_settled_at is not None

    def set_tip(self, actor, amount):
        """The customer may add or change a tip until the order is on its way."""
        self._authorize(actor, customer=True)
        if self.status != Status.PENDING:
            raise ValidationError(_("It is too late to change the tip."))
        amount = _money(amount)
        if amount < 0:
            raise ValidationError(_("A tip can't be negative."))
        self.tip = amount
        self._apply_money()
        self.save(update_fields=["tip", "total", "commission_amount", "vendor_payout", "updated_at"])

    @transaction.atomic
    def mark_paid(self, method=None, reference="", actor=None):
        """Record money received outside the app."""
        self._authorize(actor)
        if method not in (None, PaymentMethod.CASH):
            raise ValidationError(_("Only cash payments can be recorded for new orders."))
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.payment_status != PaymentStatus.UNPAID:
            return self
        locked.payment_status = PaymentStatus.PAID
        locked.paid_at = timezone.now()
        if reference:
            locked.payment_reference = reference[:60]
        locked.save(update_fields=["payment_status", "paid_at", "payment_reference", "updated_at"])
        locked._log("payment", actor, "Payment received")
        self.refresh_from_db()
        return self

    def mark_refunded(self, actor, note=""):
        self._authorize(actor)
        if not self.needs_refund:
            raise ValidationError(_("This order does not need a refund."))
        self.payment_status = PaymentStatus.REFUNDED
        self.save(update_fields=["payment_status", "updated_at"])
        self._log("payment", actor, note or "Refunded")
        return self

    @transaction.atomic
    def settle_with_vendor(self, actor):
        """Record the commission the vendor paid, or close a legacy payout."""
        self._authorize(actor)
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if not (locked.is_delivered and locked.is_paid):
            raise ValidationError(_("Only paid, delivered orders can be settled."))
        if locked.vendor_is_settled:
            return self
        locked.vendor_settled_at = timezone.now()
        locked.save(update_fields=["vendor_settled_at", "updated_at"])
        note = (
            f"Shop paid commission {locked.commission_amount} ETB"
            if locked.vendor_collects_payment else f"Paid shop {locked.vendor_payout} ETB"
        )
        locked._log("payment", actor, note)
        self.refresh_from_db()
        return self

    def mark_cash_returned(self, actor):
        """The rider handed the cash from this order back to you."""
        self._authorize(actor)
        if not self.cash_with_rider or not self.is_paid:
            raise ValidationError(_("No cash to collect for this order."))
        self.rider_cash_returned_at = timezone.now()
        self.save(update_fields=["rider_cash_returned_at", "updated_at"])
        self._log("payment", actor, f"Rider returned {self.total} ETB cash")
        return self

    # ======================================================================
    # Permissions and the single place where status changes happen
    # ======================================================================

    def _authorize(self, actor, vendor=False, rider=False, customer=False, system_ok=False):
        """
        actor None means "the system" (background jobs) and is allowed only
        where system_ok is True. Admins can always act. Otherwise the actor
        must be the shop's owner (vendor=True), the assigned rider
        (rider=True) or the customer (customer=True).
        """
        if actor is None:
            if system_ok:
                return
            raise PermissionDenied
        if _is_admin(actor):
            return
        if vendor and self.vendor.is_managed_by(actor):
            return
        if rider and self.rider_id is not None and actor.pk == self.rider_id:
            return
        if customer and actor.pk == self.customer_id:
            return
        raise PermissionDenied

    def _authorize_deliverer(self, actor):
        """Whoever delivers this order: the shop's staff, or the assigned rider."""
        if self.delivered_by_shop:
            self._authorize(actor, vendor=True)
        else:
            self._authorize(actor, rider=True)

    def _log(self, kind, actor, note="", from_status="", to_status=""):
        return OrderEvent.objects.create(
            order=self,
            kind=kind,
            actor=actor if _is_logged_in(actor) else None,
            from_status=from_status,
            to_status=to_status,
            note=note[:200],
        )

    @transaction.atomic
    def _transition(self, to_status, allowed_from, actor, note="", **updates):
        """
        Move to a new status safely. The row is locked so two people pressing
        buttons at once can't both win. Extra field values go in **updates.
        """
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.status not in allowed_from:
            raise ValidationError(
                _("This order is already '%(status)s', so that isn't possible."),
                params={"status": locked.get_status_display()},
            )
        old_status = locked.status
        locked.status = to_status
        for field, value in updates.items():
            setattr(locked, field, value)
        locked.save(update_fields=["status", "updated_at", *updates.keys()])
        locked._log("status", actor, note, from_status=old_status, to_status=to_status)
        self.refresh_from_db()
        return self

    # ======================================================================
    # Shop actions
    # ======================================================================

    @transaction.atomic
    def accept(self, actor, deliver_myself=None):
        """Shop acceptance moves the order directly to On the way."""
        self._authorize(actor, vendor=True)
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.status == Status.ON_THE_WAY:
            self.refresh_from_db()
            return self
        if locked.status != Status.PENDING:
            raise ValidationError(_("Only a pending order can be accepted."))
        if locked.is_waiting_too_long:
            raise ValidationError(_("This order expired before the shop accepted it."))
        if deliver_myself is not None:
            locked.set_delivery_by(actor, DeliveredBy.VENDOR if deliver_myself else DeliveredBy.RIDER)
        if locked.delivery_by == DeliveredBy.RIDER and not locked.rider_id:
            if locked.assign_rider(actor=actor) is None:
                raise ValidationError(_("No platform rider is available. Try again when a rider is on duty."))

        self._transition(
            Status.ON_THE_WAY,
            (Status.PENDING,),
            actor,
            note=SHOP_ACCEPTED_NOTE,
            accepted_at=timezone.now(),
        )
        return self

    @transaction.atomic
    def set_delivery_by(self, actor, by):
        """Choose the deliverer before accepting the order."""
        self._authorize(actor, vendor=True)
        if by not in DeliveredBy.values:
            raise ValueError(f"Unknown delivery option: {by}")
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.status != Status.PENDING:
            raise ValidationError(_("It is too late to change who delivers."))
        if locked.delivery_by == by:
            return self
        if by == DeliveredBy.VENDOR and not locked.vendor.can_self_deliver:
            raise ValidationError(_("This shop is not set up to deliver itself."))
        if by == DeliveredBy.RIDER and not locked.vendor.uses_platform_riders:
            raise ValidationError(_("This shop always delivers its own orders."))

        locked.delivery_by = by
        if by == DeliveredBy.VENDOR:
            locked.rider = None
            locked.assigned_at = None
            locked.rider_pay = ZERO
            note = "The shop will deliver this order itself"
        else:
            locked.rider_pay = _money(_setting("RIDER_PAY_PER_ORDER", 20))
            note = "Our rider will deliver this order"
        locked.save(update_fields=["delivery_by", "rider", "assigned_at", "rider_pay", "updated_at"])
        locked._log("rider", actor, note, to_status=locked.status)
        self.refresh_from_db()

        return self

    def reject(self, actor, reason=""):
        self._authorize(actor, vendor=True)
        return self._transition(
            Status.REJECTED,
            (Status.PENDING,),
            actor,
            note=reason,
            cancel_reason=reason[:200],
            cancelled_at=timezone.now(),
        )

    # ======================================================================
    # Rider actions
    # ======================================================================

    @transaction.atomic
    def assign_rider(self, rider=None, actor=None, force=False):
        """
        Give the order to a rider. With no rider given, the best available one
        is picked automatically; returns None if nobody is free.
        A rider may also take an order for themselves (claim).
        """
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.delivery_by != DeliveredBy.RIDER or locked.status not in OPEN_STATUSES:
            raise ValidationError(_("Only open platform deliveries can be assigned to a rider."))
        if actor is not None and not (
            _is_admin(actor)
            or locked.vendor.is_managed_by(actor)
            or (rider is not None and actor.pk == rider.pk)
        ):
            raise PermissionDenied
        if locked.rider_id is not None and not force:
            raise ValidationError(_("This order already has a rider."))

        RiderProfile = apps.get_model("accounts", "RiderProfile")
        if rider is None:
            profile = RiderProfile.objects.best_for(locked.vendor.block.compound)
            if profile is None:
                return None
            rider = profile.user
        else:
            if not rider.is_rider:
                raise ValidationError(_("That user is not a rider."))
            profile = rider.get_rider_profile()
        profile = RiderProfile.objects.select_for_update().get(pk=profile.pk)
        if not force and not profile.is_available:
            raise ValidationError(_("This rider is off duty or already has enough orders."))
        if actor is not None and actor.pk == rider.pk and locked.status != Status.ON_THE_WAY:
            raise ValidationError(_("The shop must accept before a rider can claim the order."))
        locked.rider = rider
        locked.rider_pay = profile.earnings_per_order
        locked.assigned_at = timezone.now()
        locked.save(update_fields=["rider", "rider_pay", "assigned_at", "updated_at"])
        locked._log("rider", actor, f"Rider: {rider.display_name}", to_status=locked.status)
        self.refresh_from_db()
        return self

    def claim(self, rider):
        """Claim an accepted platform delivery that has no rider yet."""
        return self.assign_rider(rider=rider, actor=rider)

    @transaction.atomic
    def unassign_rider(self, actor):
        self._authorize(actor, vendor=True)
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.status != Status.PENDING:
            raise ValidationError(_("The rider can't be removed at this stage."))
        if not locked.rider_id:
            return self
        locked.rider = None
        locked.assigned_at = None
        locked.save(update_fields=["rider", "assigned_at", "updated_at"])
        locked._log("rider", actor, "Rider removed", to_status=locked.status)
        self.refresh_from_db()
        return self

    @transaction.atomic
    def deliver(self, actor):
        """The customer confirms receipt. Staff can record it on their behalf."""
        self._authorize(actor, customer=True)
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.is_delivered:
            self.refresh_from_db()
            return self
        now = timezone.now()
        updates = {"delivered_at": now}
        if locked.payment_method == PaymentMethod.CASH and locked.payment_status == PaymentStatus.UNPAID:
            updates.update(payment_status=PaymentStatus.PAID, paid_at=now)
        self._transition(Status.DELIVERED, (Status.ON_THE_WAY,), actor, **updates)
        self.vendor.record_order()
        profile = self.rider.get_rider_profile() if self.rider_id else None
        if profile is not None:
            profile.record_delivery()
        return self

    def fail_delivery(self, actor, reason=""):
        """Nobody answered the door, wrong address, customer refused..."""
        self._authorize_deliverer(actor)
        return self._transition(
            Status.FAILED,
            (Status.ON_THE_WAY,),
            actor,
            note=reason,
            cancel_reason=reason[:200],
            cancelled_at=timezone.now(),
        )

    # ======================================================================
    # Cancel and rate
    # ======================================================================

    def cancel(self, actor, reason=""):
        """
        Customers and shops can cancel before acceptance. Staff can cancel open orders.
        """
        if actor is None:
            raise PermissionDenied
        if _is_admin(actor):
            allowed = OPEN_STATUSES
        elif self.vendor.is_managed_by(actor):
            allowed = (Status.PENDING,)
        elif actor.pk == self.customer_id:
            allowed = (Status.PENDING,)
        else:
            raise PermissionDenied
        return self._transition(
            Status.CANCELLED,
            allowed,
            actor,
            note=reason,
            cancel_reason=reason[:200],
            cancelled_at=timezone.now(),
        )

    @transaction.atomic
    def rate(self, actor, vendor_stars=None, rider_stars=None, review=""):
        """One rating per delivered order, by the customer who placed it."""
        self._authorize(actor, customer=True)
        locked = type(self).objects.select_for_update().get(pk=self.pk)
        if locked.status != Status.DELIVERED:
            raise ValidationError(_("You can rate an order after it is delivered."))
        if locked.rated_at is not None:
            raise ValidationError(_("You already rated this order."))
        for stars in (vendor_stars, rider_stars):
            if stars is not None and not 1 <= int(stars) <= 5:
                raise ValidationError(_("Ratings go from 1 to 5."))
        if vendor_stars is None and rider_stars is None:
            raise ValidationError(_("Give at least one rating."))

        locked.vendor_rating = vendor_stars
        locked.rider_rating = rider_stars if locked.rider_id else None
        locked.review = (review or "")[:300]
        locked.rated_at = timezone.now()
        locked.save(update_fields=["vendor_rating", "rider_rating", "review", "rated_at", "updated_at"])

        if vendor_stars is not None:
            locked.vendor.add_rating(vendor_stars)
        if rider_stars is not None and locked.rider_id:
            profile = locked.rider.get_rider_profile()
            if profile is not None:
                profile.add_rating(rider_stars)
        self.refresh_from_db()
        return self

    def add_note(self, actor, text):
        """Anyone involved can leave a note in the history."""
        self._authorize(actor, vendor=True, rider=True, customer=True)
        return self._log("note", actor, text, to_status=self.status)

    # ======================================================================
    # Status helpers (for screens)
    # ======================================================================

    @property
    def is_pending(self):
        return self.status == Status.PENDING

    @property
    def is_active(self):
        return self.status in ACTIVE_STATUSES

    @property
    def is_open(self):
        return self.status in OPEN_STATUSES

    @property
    def is_final(self):
        return self.status in FINAL_STATUSES

    @property
    def is_delivered(self):
        return self.status == Status.DELIVERED

    @property
    def is_rated(self):
        return self.rated_at is not None

    @property
    def can_customer_cancel(self):
        return self.status == Status.PENDING

    @property
    def can_be_rated(self):
        return self.status == Status.DELIVERED and not self.is_rated

    @property
    def progress_percent(self):
        return PROGRESS.get(self.status, 0)

    def progress_steps(self):
        """[(status, label, done)] for a progress bar on the customer screen."""
        order = (Status.PENDING, Status.ON_THE_WAY, Status.DELIVERED)
        reached = order.index(self.status) if self.status in order else -1
        return [(s.value, s.label, i <= reached) for i, s in enumerate(order)]

    @property
    def minutes_since_placed(self):
        return int((timezone.now() - self.created_at).total_seconds() // 60)

    @property
    def is_waiting_too_long(self):
        """Still pending past the shop's answer time."""
        return self.is_pending and self.minutes_since_placed >= _setting(
            "ORDER_ACCEPT_TIMEOUT_MINUTES", 10
        )

    @property
    def was_unanswered(self):
        return self.status == Status.CANCELLED and self.cancel_reason == MISSED_ORDER_REASON

    @property
    def customer_status(self):
        if self.was_unanswered:
            return _("Timed out")
        if self.status == Status.REJECTED:
            return _("Declined")
        return self.get_status_display()

    @property
    def delivery_issue(self):
        if self.was_unanswered:
            return gettext(MISSED_ORDER_REASON)
        if self.status == Status.REJECTED:
            return self.cancel_reason or _("The shop declined your order.")
        return ""

    @property
    def is_late(self):
        return (
            self.is_active
            and self.estimated_delivery_at is not None
            and timezone.now() > self.estimated_delivery_at
        )

    @property
    def eta_minutes(self):
        """Minutes until the promised delivery time (never below 0)."""
        if self.estimated_delivery_at is None or self.is_final:
            return None
        return max(int((self.estimated_delivery_at - timezone.now()).total_seconds() // 60), 0)

    @property
    def delivery_minutes(self):
        """How long the whole thing took, once delivered."""
        if self.delivered_at is None:
            return None
        return int((self.delivered_at - self.created_at).total_seconds() // 60)

    @property
    def shop_response_minutes(self):
        if self.accepted_at is None:
            return None
        return int((self.accepted_at - self.created_at).total_seconds() // 60)

    # ======================================================================
    # Places and people (for the rider and vendor screens)
    # ======================================================================

    @property
    def compound(self):
        return self.block.compound

    @property
    def readable_address(self):
        return self.block.delivery_address(self.floor, self.door)

    @property
    def map_link(self):
        return self.block.map_link

    @property
    def directions_link(self):
        return self.block.directions_link

    @property
    def pickup_map_link(self):
        return self.vendor.map_link

    @property
    def hand_over_text(self):
        return self.block.hand_over_text

    @property
    def customer_masked_phone(self):
        return self.customer.masked_phone

    @property
    def customer_call_link(self):
        return f"tel:{self.customer_phone}"

    @property
    def is_cross_compound(self):
        return self.vendor.block.compound_id != self.block.compound_id

    # ======================================================================
    # Items and messages
    # ======================================================================

    @property
    def item_count(self):
        return sum(line.quantity for line in self.items.all())

    def item_lines(self):
        """['2 x Bread (60 ETB)', ...] using prefetched items when available."""
        return [line.short_text for line in self.items.all()]

    @property
    def items_summary(self):
        return ", ".join(f"{line.quantity} x {line.product_name}" for line in self.items.all())

    def timeline(self):
        return self.events.select_related("actor").order_by("created_at")

    def audiences(self):
        """Who to notify about the current status: ('customer', 'rider', ...)."""
        roles = STATUS_AUDIENCE.get(self.status, ())
        return tuple(r for r in roles if r != "rider" or self.rider_id)

    def notify_targets(self, role):
        """Contact details for the notifications app, or None."""
        if role == "vendor":
            return self.vendor.notify_targets()
        user = self.customer if role == "customer" else self.rider if role == "rider" else None
        if user is None:
            return None
        return {
            "name": self.customer_name if role == "customer" else user.display_name,
            "telegram_chat_id": user.telegram_id if user.can_notify_by_telegram else None,
            "phone": user.phone,
            "call_link": user.call_link,
            "language": user.language,
        }

    def vendor_view(self):
        """What the shop screen shows. The customer's phone stays masked."""
        return {
            "code": self.code,
            "status": self.status,
            "status_label": self.get_status_display(),
            "customer": self.customer_name,
            # the shop only sees the full phone if it delivers the order itself
            "phone": self.customer_phone if self.delivered_by_shop else self.customer_masked_phone,
            "items": self.item_lines(),
            "subtotal": self.subtotal,
            "your_payout": self.vendor_payout,
            "note": self.customer_note,
            "placed_minutes_ago": self.minutes_since_placed,
            "delivery_by": self.delivery_by,
            "you_deliver": self.delivered_by_shop,
            "can_choose_delivery": self.vendor.can_self_deliver and self.vendor.uses_platform_riders,
            "rider": self.rider.display_name if self.rider_id else None,
            "drop_off": self.address_code if self.delivered_by_shop else None,
            "how_to_get_in": self.hand_over_text if self.delivered_by_shop else None,
            "drop_off_map": self.directions_link if self.delivered_by_shop else None,
            "cash_to_collect": self.cash_to_collect if self.vendor_collects_payment else ZERO,
            "you_keep_delivery_fee": self.shop_delivery_income,
            "you_owe_us": self.shop_owes_amount,
            "waiting_too_long": self.is_waiting_too_long,
        }

    def rider_view(self):
        """What the rider screen shows: pick-up, drop-off, phone, cash to collect."""
        return {
            "code": self.code,
            "status": self.status,
            "pickup": self.vendor.name,
            "pickup_block": self.vendor.block.code,
            "pickup_landmark": self.vendor.block.landmark,
            "pickup_map": self.pickup_map_link,
            "pickup_phone": self.vendor.phone,
            "drop_off": self.address_code,
            "drop_off_text": self.readable_address,
            "drop_off_map": self.directions_link,
            "how_to_get_in": self.hand_over_text,
            "address_note": self.address_note,
            "customer": self.customer_name,
            "customer_phone": self.customer_phone,
            "call_link": self.customer_call_link,
            "items": self.item_count,
            "cash_to_collect": self.cash_to_collect,
            "payment_recipient": "vendor" if self.vendor_collects_payment else "platform",
            "you_earn": self.rider_total_pay,
            "note": self.customer_note,
        }

    def customer_view(self):
        """What the customer's status screen shows."""
        rider = self.rider if self.rider_id else None
        return {
            "code": self.code,
            "status": self.status,
            "status_label": self.get_status_display(),
            "progress": self.progress_percent,
            "steps": self.progress_steps(),
            "eta_minutes": self.eta_minutes,
            "shop": self.vendor.name,
            "items": self.item_lines(),
            "subtotal": self.subtotal,
            "delivery_fee": self.delivery_fee,
            "tip": self.tip,
            "total": self.total,
            "pay": self.get_payment_method_display(),
            "address": self.address_code,
            "delivery_by": self.delivery_by,
            # who brings it: the shop's name, or the rider's first name
            "deliverer": self.vendor.name if self.delivered_by_shop else (rider.first_name if rider else None),
            "rider": None if self.delivered_by_shop else (rider.first_name if rider else None),
            "deliverer_call": (
                self.vendor.call_link
                if self.delivered_by_shop and self.status == Status.ON_THE_WAY
                else rider.call_link if rider and self.status == Status.ON_THE_WAY else None
            ),
            "can_confirm_receipt": self.status == Status.ON_THE_WAY,
            "can_cancel": self.can_customer_cancel,
            "can_rate": self.can_be_rated,
        }

    def telegram_text(self, role):
        """A short plain-text message for a Telegram alert."""
        head = f"Order #{self.code}: {self.get_status_display()}"
        if role == "vendor":
            text = (
                f"{head}\n{self.items_summary}\n"
                f"Total {self.subtotal} ETB (you get {self.vendor_payout})\n"
            )
            if self.delivered_by_shop:
                text += (
                    f"YOU DELIVER to {self.address_code}\n{self.hand_over_text}\n"
                    f"Call: {self.customer_phone}\nCollect: {self.cash_to_collect} ETB"
                    f" (you keep the {self.delivery_fee} ETB delivery fee)"
                    + (f"\nMap: {self.directions_link}" if self.directions_link else "")
                )
            else:
                text += f"For: {self.customer_name} ({self.customer_masked_phone})"
            if self.customer_note:
                text += f"\nNote: {self.customer_note}"
            return text
        if role == "rider":
            return (
                f"{head}\nPick up: {self.vendor.name}, {self.vendor.block.code}\n"
                f"Drop off: {self.address_code}\n{self.hand_over_text}\n"
                f"Call: {self.customer_phone}\nCollect: {self.cash_to_collect} ETB"
                f"\nMap: {self.directions_link or ''}".rstrip()
            )
        eta = f"\nAbout {self.eta_minutes} min" if self.eta_minutes else ""
        return f"{head} from {self.vendor.name}.{eta}\nTotal {self.total} ETB"

    # ======================================================================
    # Save
    # ======================================================================

    def save(self, *args, **kwargs):
        if not self.code:
            for _attempt in range(10):
                candidate = _new_code()
                if not type(self).objects.filter(code=candidate).exists():
                    self.code = candidate
                    break
            else:
                self.code = _new_code(8)
        if not self.customer_phone and self.customer_id:
            self.customer_phone = self.customer.phone
        if not self.customer_name and self.customer_id:
            self.customer_name = self.customer.display_name
        super().save(*args, **kwargs)


# --------------------------------------------------------------------------
# OrderItem
# --------------------------------------------------------------------------


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        "marketplace.Product",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="order_items",
    )
    product_name = models.CharField(max_length=120)
    unit = models.CharField(max_length=20, blank=True)
    unit_price = models.DecimalField(max_digits=8, decimal_places=2)
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1)])
    line_total = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    note = models.CharField(max_length=120, blank=True, help_text=_("e.g. no onions"))

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["product"])]

    def __str__(self):
        return f"{self.quantity} x {self.product_name}"

    def save(self, *args, **kwargs):
        self.line_total = _money(self.unit_price * self.quantity)
        super().save(*args, **kwargs)

    @property
    def short_text(self):
        unit = f" {self.unit}" if self.unit else ""
        note = f" [{self.note}]" if self.note else ""
        name = self.product_name
        if get_language() == "am" and self.product_id and self.product.name_am:
            name = self.product.name_am
        return f"{self.quantity} x {name}{unit} ({self.line_total:,.0f} {gettext('ETB')}){note}"

    @property
    def is_orderable_again(self):
        product = self.product
        return bool(
            product
            and product.is_active
            and product.is_available
            and product.vendor_id == self.order.vendor_id
        )

    @property
    def price_changed(self):
        """True if today's price differs from what was paid."""
        return self.product is not None and self.product.price != self.unit_price


# --------------------------------------------------------------------------
# OrderEvent
# --------------------------------------------------------------------------


class OrderEvent(models.Model):
    class Kind(models.TextChoices):
        STATUS = "status", _("Status")
        RIDER = "rider", _("Rider")
        PAYMENT = "payment", _("Payment")
        NOTE = "note", _("Note")

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.STATUS)
    from_status = models.CharField(max_length=12, blank=True)
    to_status = models.CharField(max_length=12, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="order_events",
        help_text=_("Empty when the system did it (for example an expired order)."),
    )
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["order", "created_at"])]

    def __str__(self):
        return f"{self.order.code}: {self.text}"

    @property
    def by_system(self):
        return self.actor_id is None

    @property
    def text(self):
        if self.kind == self.Kind.STATUS and self.to_status:
            label = Status(self.to_status).label if self.to_status in Status.values else self.to_status
            note = self.note
            if note in (MISSED_ORDER_REASON, SHOP_ACCEPTED_NOTE, ORDER_PLACED_NOTE):
                note = gettext(note)
            return f"{label}" + (f" - {note}" if note else "")
        return self.note
