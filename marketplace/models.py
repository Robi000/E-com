"""
marketplace/models.py

Everything about WHERE things are and WHAT is for sale. Five models:

    Compound          a group of blocks, with its delivery fee, gate and handover notes
    Block             one building: GPS point, landmark, floors, households
    CompoundDistance  hand-filled walking minutes between two compounds
    Vendor            a shop, with logo, cover, open/closed switch, hours and commission
    Product           an item a vendor sells, with a photograph and a "finished" toggle

Works with accounts/models.py:
    Vendor.owner          -> accounts.User   (related_name="vendors")
    SavedAddress.block    -> marketplace.Block
    RiderProfile.current_compound -> marketplace.Compound

The "closest vendor" logic needs no GPS and no GeoDjango:
    same compound = closest, otherwise the walking minutes you typed into
    CompoundDistance, then only open vendors, nearest first.
"""

from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

DISTANCE_CACHE_KEY = "marketplace:distance_map:v1"
DISTANCE_CACHE_SECONDS = 60 * 60 * 24
UNREACHABLE = 999  # "no walking time recorded"


def _pk(obj):
    """Accept a model instance or a plain id."""
    return getattr(obj, "pk", obj)


def _is_logged_in(user):
    return bool(user) and getattr(user, "is_authenticated", False)


def _is_platform_admin(user):
    """Superusers, staff and admin-role users may manage every shop."""
    return _is_logged_in(user) and (
        user.is_superuser or user.is_staff or getattr(user, "role", "") == "admin"
    )


def _maps_link(lat, lng):
    if lat is None or lng is None:
        return None
    return f"https://www.google.com/maps?q={lat},{lng}"


def _directions_link(lat, lng):
    if lat is None or lng is None:
        return None
    return f"https://www.google.com/maps/dir/?api=1&destination={lat},{lng}"


# --------------------------------------------------------------------------
# Compound
# --------------------------------------------------------------------------


class CompoundQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def with_counts(self):
        """Adds block_count and household_count in one query."""
        return self.annotate(
            block_count=Count("blocks", distinct=True),
            household_count=Sum("blocks__households"),
        )

    def with_vendors(self):
        return self.filter(blocks__vendors__is_active=True).distinct()

    def by_name(self, name):
        return self.filter(name__iexact=(name or "").strip()).first()


class Compound(models.Model):
    name = models.CharField(
        max_length=20, unique=True, help_text=_("Short code, e.g. C1. Used in addresses.")
    )
    title = models.CharField(
        max_length=80, blank=True, help_text=_("Optional friendly name.")
    )
    delivery_fee = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        default=Decimal("30.00"),
        validators=[MinValueValidator(0)],
        help_text=_("ETB charged to customers living in this compound."),
    )
    gate_note = models.CharField(
        max_length=200, blank=True, help_text=_("Which gate riders should use.")
    )
    handover_note = models.CharField(
        max_length=200, blank=True, help_text=_("Where the rider waits or hands over.")
    )
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    is_active = models.BooleanField(
        default=True, help_text=_("Untick to pause deliveries to this compound.")
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = CompoundQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = self.name.strip().upper()
        super().save(*args, **kwargs)

    # ---- identity ---------------------------------------------------------

    @property
    def display_name(self):
        return f"{self.name} - {self.title}" if self.title else self.name

    # ---- counts -----------------------------------------------------------

    @property
    def block_count(self):
        return self.blocks.count()

    @property
    def household_count(self):
        return self.blocks.aggregate(total=Sum("households"))["total"] or 0

    @property
    def vendor_count(self):
        return Vendor.objects.filter(block__compound=self, is_active=True).count()

    @property
    def block_numbers(self):
        return list(self.blocks.order_by("number").values_list("number", flat=True))

    @property
    def block_range(self):
        """'93-97' for display."""
        numbers = self.block_numbers
        if not numbers:
            return ""
        return f"{numbers[0]}-{numbers[-1]}" if len(numbers) > 1 else str(numbers[0])

    def get_block(self, number):
        return self.blocks.filter(number=number).first()

    # ---- maps -------------------------------------------------------------

    @property
    def has_coordinates(self):
        return self.latitude is not None and self.longitude is not None

    @property
    def map_link(self):
        return _maps_link(self.latitude, self.longitude)

    @property
    def directions_link(self):
        return _directions_link(self.latitude, self.longitude)

    # ---- distances --------------------------------------------------------

    def walk_minutes_to(self, other):
        """0 for itself, UNREACHABLE (999) if you never entered a time."""
        return CompoundDistance.minutes_between(self, other)

    def nearby(self, max_minutes=10, include_self=False):
        """[(compound, minutes), ...] nearest first."""
        distances = CompoundDistance.distance_map()
        found = {
            other_id: minutes
            for (from_id, other_id), minutes in distances.items()
            if from_id == self.pk and minutes <= max_minutes
        }
        if include_self:
            found[self.pk] = 0
        compounds = {c.pk: c for c in Compound.objects.filter(pk__in=found)}
        return sorted(
            ((compounds[pk], minutes) for pk, minutes in found.items() if pk in compounds),
            key=lambda pair: (pair[1], pair[0].name),
        )

    def missing_distances(self):
        """Compounds you haven't entered a walking time for yet."""
        known = {
            other_id
            for (from_id, other_id) in CompoundDistance.distance_map()
            if from_id == self.pk
        }
        return Compound.objects.exclude(pk__in=known | {self.pk})

    # ---- vendors ----------------------------------------------------------

    def vendors_here(self, only_open=False):
        qs = Vendor.objects.active().filter(block__compound=self)
        return qs.open_now() if only_open else qs

    def vendors_for_customers(self, only_open=True):
        """Vendors for a customer who lives here, nearest first."""
        return Vendor.objects.nearest_to(self, only_open=only_open)

    # ---- fees -------------------------------------------------------------

    def fee_for(self, order_total=None):
        """One fixed fee per compound. order_total is accepted for later promos."""
        return self.delivery_fee

    # ---- state ------------------------------------------------------------

    def pause(self):
        self.is_active = False
        self.save(update_fields=["is_active"])

    def resume(self):
        self.is_active = True
        self.save(update_fields=["is_active"])

    def summary(self):
        return {
            "name": self.name,
            "blocks": self.block_count,
            "households": self.household_count,
            "vendors": self.vendor_count,
            "delivery_fee": self.delivery_fee,
            "gate": self.gate_note,
            "handover": self.handover_note,
        }


# --------------------------------------------------------------------------
# Block
# --------------------------------------------------------------------------


class BlockQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def in_compound(self, compound):
        return self.filter(compound=compound)

    def with_vendors(self):
        return self.filter(vendors__is_active=True).distinct()

    def with_coordinates(self):
        return self.filter(latitude__isnull=False, longitude__isnull=False)

    def missing_coordinates(self):
        """Blocks you still need to walk to and record."""
        return self.filter(Q(latitude__isnull=True) | Q(longitude__isnull=True))

    def from_code(self, code):
        """'C1-B94' -> Block or None."""
        try:
            compound_name, block_part = (code or "").strip().upper().split("-B", 1)
            return self.select_related("compound").filter(
                compound__name=compound_name, number=int(block_part)
            ).first()
        except ValueError:
            return None


class Block(models.Model):
    compound = models.ForeignKey(Compound, on_delete=models.CASCADE, related_name="blocks")
    number = models.PositiveIntegerField(help_text=_("The building number residents know, e.g. 94."))
    landmark = models.CharField(
        max_length=120, blank=True, help_text=_("Shop, tree, water tank... for new riders.")
    )
    entrance_note = models.CharField(max_length=200, blank=True)
    floors = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(0), MaxValueValidator(30)],
        help_text=_("Highest floor number (0 = ground only)."),
    )
    households = models.PositiveSmallIntegerField(default=27)
    has_ground_handover = models.BooleanField(
        default=True, help_text=_("Can the rider hand over on the ground floor?")
    )
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    objects = BlockQuerySet.as_manager()

    class Meta:
        ordering = ["compound__name", "number"]
        constraints = [
            models.UniqueConstraint(fields=["compound", "number"], name="unique_block_per_compound")
        ]
        indexes = [models.Index(fields=["compound", "number"])]

    def __str__(self):
        return self.code

    # ---- identity ---------------------------------------------------------

    @property
    def code(self):
        return f"{self.compound.name}-B{self.number}"

    @property
    def readable(self):
        return f"Compound {self.compound.name}, Block {self.number}"

    @property
    def short_text(self):
        return f"{self.code} ({self.landmark})" if self.landmark else self.code

    # ---- addresses --------------------------------------------------------

    def address_code(self, floor, door):
        """C1-B94-F3-D12, matches SavedAddress.code."""
        return f"{self.code}-F{int(floor)}-D{str(door).strip().upper()}"

    def validate_address(self, floor, door):
        """Raise ValidationError if this floor/door can't exist in this block."""
        if not str(door).strip():
            raise ValidationError(_("Door number is required."))
        if int(floor) > self.floors:
            raise ValidationError(
                _("Block %(code)s only goes up to floor %(floors)s."),
                params={"code": self.code, "floors": self.floors},
            )
        return True

    def floor_choices(self):
        return list(range(0, self.floors + 1))

    @property
    def hand_over_text(self):
        """What a rider should be told about getting in and handing over."""
        parts = []
        if self.compound.gate_note:
            parts.append(f"Gate: {self.compound.gate_note}")
        if self.entrance_note:
            parts.append(f"Entrance: {self.entrance_note}")
        if self.landmark:
            parts.append(f"Landmark: {self.landmark}")
        if self.has_ground_handover:
            parts.append("Ground-floor handover available")
        if self.compound.handover_note:
            parts.append(self.compound.handover_note)
        return ". ".join(parts)

    # ---- maps -------------------------------------------------------------

    @property
    def has_coordinates(self):
        return self.latitude is not None and self.longitude is not None

    @property
    def map_link(self):
        """Falls back to the compound's point if the block has none."""
        link = _maps_link(self.latitude, self.longitude)
        return link or self.compound.map_link

    @property
    def directions_link(self):
        link = _directions_link(self.latitude, self.longitude)
        return link or self.compound.directions_link

    def set_coordinates(self, latitude, longitude):
        if not (-90 <= float(latitude) <= 90 and -180 <= float(longitude) <= 180):
            raise ValidationError(_("Latitude or longitude is out of range."))
        self.latitude, self.longitude = latitude, longitude
        self.save(update_fields=["latitude", "longitude"])

    # ---- people and shops -------------------------------------------------

    def vendors_here(self, only_open=False):
        qs = self.vendors.filter(is_active=True)
        return qs.open_now() if only_open else qs

    @property
    def vendor_count(self):
        return self.vendors.filter(is_active=True).count()

    @property
    def resident_count(self):
        """Customers whose default address is in this block (needs accounts)."""
        return self.saved_addresses.filter(is_default=True).values("user").distinct().count()

    @property
    def adoption_rate(self):
        """Share of households using the service, as a percentage."""
        if not self.households:
            return 0
        return round(100 * self.resident_count / self.households, 1)

    def walk_minutes_to(self, other_block):
        """Same compound = 0 (you said same compound is closest)."""
        return CompoundDistance.minutes_between(self.compound_id, other_block.compound_id)


# --------------------------------------------------------------------------
# CompoundDistance
# --------------------------------------------------------------------------


class CompoundDistance(models.Model):
    """
    Walking time between two compounds. Enter each pair ONCE; lookups work
    in both directions (C1 -> C2 is the same as C2 -> C1).
    """

    from_compound = models.ForeignKey(
        Compound, on_delete=models.CASCADE, related_name="distances_from"
    )
    to_compound = models.ForeignKey(
        Compound, on_delete=models.CASCADE, related_name="distances_to"
    )
    walk_minutes = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(120)]
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["from_compound", "to_compound"], name="unique_compound_pair"
            ),
            models.CheckConstraint(
                condition=~Q(from_compound=F("to_compound")), name="distance_not_to_itself"
            ),
        ]
        ordering = ["from_compound__name", "walk_minutes"]

    def __str__(self):
        return f"{self.from_compound} <-> {self.to_compound}: {self.walk_minutes} min"

    # ---- cache ------------------------------------------------------------

    @classmethod
    def distance_map(cls):
        """{(a_id, b_id): minutes} in both directions, cached for a day."""
        data = cache.get(DISTANCE_CACHE_KEY)
        if data is None:
            data = {}
            for a, b, minutes in cls.objects.values_list(
                "from_compound_id", "to_compound_id", "walk_minutes"
            ):
                data[(a, b)] = minutes
                data[(b, a)] = minutes
            cache.set(DISTANCE_CACHE_KEY, data, DISTANCE_CACHE_SECONDS)
        return data

    @classmethod
    def clear_cache(cls):
        cache.delete(DISTANCE_CACHE_KEY)

    # ---- lookups ----------------------------------------------------------

    @classmethod
    def minutes_between(cls, a, b):
        a, b = _pk(a), _pk(b)
        if a == b:
            return 0
        return cls.distance_map().get((a, b), UNREACHABLE)

    @classmethod
    def set_distance(cls, a, b, minutes):
        """Create or update a pair, whichever direction it was entered in."""
        a, b = _pk(a), _pk(b)
        if a == b:
            raise ValidationError(_("A compound has no distance to itself."))
        with transaction.atomic():
            existing = cls.objects.filter(
                Q(from_compound_id=a, to_compound_id=b)
                | Q(from_compound_id=b, to_compound_id=a)
            ).first()
            if existing:
                existing.walk_minutes = minutes
                existing.save()
                return existing
            return cls.objects.create(
                from_compound_id=a, to_compound_id=b, walk_minutes=minutes
            )

    @classmethod
    def missing_pairs(cls):
        """Compound pairs with no time entered yet, to help you finish mapping."""
        ids = list(Compound.objects.active().values_list("pk", flat=True))
        known = cls.distance_map()
        names = dict(Compound.objects.values_list("pk", "name"))
        return [
            (names[a], names[b])
            for i, a in enumerate(ids)
            for b in ids[i + 1:]
            if (a, b) not in known
        ]

    # ---- validation and cache invalidation --------------------------------

    def clean(self):
        super().clean()
        if self.from_compound_id and self.from_compound_id == self.to_compound_id:
            raise ValidationError(_("Pick two different compounds."))
        reverse = type(self).objects.filter(
            from_compound_id=self.to_compound_id, to_compound_id=self.from_compound_id
        ).exclude(pk=self.pk)
        if reverse.exists():
            raise ValidationError(_("This pair is already entered the other way round."))

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.clear_cache()

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        self.clear_cache()
        return result


# --------------------------------------------------------------------------
# Vendor
# --------------------------------------------------------------------------


class VendorQuerySet(models.QuerySet):
    def active(self):
        """Approved by you and not suspended."""
        return self.filter(is_active=True)

    def open_now(self):
        """
        Active, switched open, and inside opening hours (if hours are set).
        Handles overnight hours such as 20:00 to 02:00.
        """
        now = timezone.localtime().time()
        daytime = (
            Q(opening_time__lte=F("closing_time"))
            & Q(opening_time__lte=now)
            & Q(closing_time__gte=now)
        )
        overnight = Q(opening_time__gt=F("closing_time")) & (
            Q(opening_time__lte=now) | Q(closing_time__gte=now)
        )
        no_hours = Q(opening_time__isnull=True) | Q(closing_time__isnull=True)
        return self.filter(is_active=True, is_open=True).filter(no_hours | daytime | overnight)

    def in_compound(self, compound):
        return self.filter(block__compound=compound)

    def in_block(self, block):
        return self.filter(block=block)

    def managed_by(self, user):
        """Shops this user may edit: their own, or all for staff and admins."""
        if not _is_logged_in(user):
            return self.none()
        if _is_platform_admin(user):
            return self.all()
        return self.filter(owner=user)

    def for_user(self, user, only_open=True, max_minutes=None):
        """
        Vendors for a signed-in customer, nearest first, from their default
        address. Returns [] if they haven't saved an address yet.
        """
        address = user.default_address if _is_logged_in(user) else None
        if address is None:
            return []
        return self.nearest_to(
            address.block.compound,
            only_open=only_open,
            block=address.block,
            max_minutes=max_minutes,
        )

    def of_category(self, category):
        return self.filter(category=category)

    def search(self, term):
        term = (term or "").strip()
        if not term:
            return self
        return self.filter(
            Q(name__icontains=term)
            | Q(name_am__icontains=term)
            | Q(products__name__icontains=term)
            | Q(products__name_am__icontains=term)
        ).distinct()

    def with_menu(self):
        """Vendors plus their available products in two queries (no N+1)."""
        return self.select_related("block__compound").prefetch_related(
            models.Prefetch(
                "products",
                queryset=Product.objects.available().order_by("section", "sort_order", "name"),
            )
        )

    def top_rated(self):
        return self.filter(rating_count__gt=0).order_by("-rating_total", "-rating_count")

    def nearest_to(self, compound, only_open=True, block=None, max_minutes=None):
        """
        The heart of the marketplace. Returns a LIST of vendors, nearest first.
        Each vendor gets a .walk_minutes attribute.

        Order: walking minutes (same compound = 0), then same block first,
        then better rated, then name. Vendors with no entered walking time are
        left out, unless they are in the customer's own compound.
        """
        qs = self.select_related("block__compound")
        qs = qs.open_now() if only_open else qs.active()

        distances = CompoundDistance.distance_map()
        compound_id = _pk(compound)
        block_id = _pk(block) if block is not None else None

        result = []
        for vendor in qs:
            vendor_compound_id = vendor.block.compound_id
            minutes = (
                0
                if vendor_compound_id == compound_id
                else distances.get((compound_id, vendor_compound_id), UNREACHABLE)
            )
            if minutes == UNREACHABLE:
                continue
            if max_minutes is not None and minutes > max_minutes:
                continue
            if minutes > vendor.max_delivery_minutes:
                continue
            vendor.walk_minutes = minutes
            result.append(vendor)

        result.sort(
            key=lambda v: (
                v.walk_minutes,
                0 if (block_id and v.block_id == block_id) else 1,
                -(v.average_rating or 0),
                v.name.lower(),
            )
        )
        return result


class Vendor(models.Model):
    class Category(models.TextChoices):
        GROCERY = "grocery", _("Groceries")
        FOOD = "food", _("Cooked food")
        BAKERY = "bakery", _("Bakery")
        BUTCHER = "butcher", _("Butcher")
        VEGETABLES = "vegetables", _("Fruit and vegetables")
        PHARMACY = "pharmacy", _("Pharmacy")
        WATER = "water", _("Water and drinks")
        HOUSEHOLD = "household", _("Household")
        OTHER = "other", _("Other")

    class DeliveryMode(models.TextChoices):
        PLATFORM = "platform", _("Our riders deliver")
        SELF = "self", _("The shop delivers its own orders")
        EITHER = "either", _("Shop chooses for each order")

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="vendors"
    )
    name = models.CharField(max_length=100)
    name_am = models.CharField(max_length=100, blank=True, help_text=_("Amharic name."))
    description = models.CharField(max_length=250, blank=True)
    category = models.CharField(
        max_length=12, choices=Category.choices, default=Category.GROCERY, db_index=True
    )
    block = models.ForeignKey(Block, on_delete=models.PROTECT, related_name="vendors")
    phone = models.CharField(max_length=13, blank=True, help_text=_("Defaults to the owner's phone."))

    # Storefront media (optional for existing shops)
    logo = models.ImageField(upload_to="vendors/logos/%Y/%m/", blank=True, max_length=255)
    cover_image = models.ImageField(upload_to="vendors/covers/%Y/%m/", blank=True, max_length=255)

    # status
    is_active = models.BooleanField(
        default=True, help_text=_("Admin switch: untick to suspend this vendor.")
    )
    is_open = models.BooleanField(
        default=False, db_index=True, help_text=_("The vendor's own open/closed switch.")
    )
    opening_time = models.TimeField(null=True, blank=True)
    closing_time = models.TimeField(null=True, blank=True)

    # rules
    commission_rate = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal("10.00"),
        validators=[MinValueValidator(0), MaxValueValidator(50)],
        help_text=_("Percent taken from each order."),
    )
    min_order_amount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    prep_time_minutes = models.PositiveSmallIntegerField(default=10)
    max_delivery_minutes = models.PositiveSmallIntegerField(
        default=15, help_text=_("Won't deliver to compounds farther than this walk.")
    )
    delivery_mode = models.CharField(
        max_length=10,
        choices=DeliveryMode.choices,
        default=DeliveryMode.PLATFORM,
        help_text=_(
            "Who brings the order to the customer. If the shop delivers itself, "
            "it keeps the delivery fee and you only earn the commission."
        ),
    )

    # numbers
    total_orders = models.PositiveIntegerField(default=0)
    rating_total = models.PositiveIntegerField(default=0)
    rating_count = models.PositiveIntegerField(default=0)
    menu_updated_at = models.DateTimeField(
        default=timezone.now,
        help_text=_("Changes whenever the menu changes. Use it to refresh caches and the PWA."),
    )

    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = VendorQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        indexes = [
            models.Index(fields=["is_active", "is_open"]),
            models.Index(fields=["block", "is_active"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.block.code})"

    # ---- save -------------------------------------------------------------

    def clean(self):
        super().clean()
        if bool(self.opening_time) != bool(self.closing_time):
            raise ValidationError(_("Set both opening and closing time, or neither."))
        if self.opening_time and self.opening_time == self.closing_time:
            raise ValidationError(_("Opening and closing time can't be the same."))
        if self.owner_id:
            from accounts.models import Role

            if self.owner.role not in (Role.VENDOR, Role.CUSTOMER, Role.ADMIN):
                raise ValidationError(
                    {"owner": _("A rider can't own a shop. Pick a vendor or customer account.")}
                )

    def save(self, *args, **kwargs):
        from accounts.models import Role, normalize_phone

        self.phone = normalize_phone(self.phone or self.owner.phone)
        super().save(*args, **kwargs)
        if self.owner.role == Role.CUSTOMER:
            self.owner.change_role(Role.VENDOR)

    # ---- identity ---------------------------------------------------------

    def name_for(self, language="en"):
        return self.name_am if language == "am" and self.name_am else self.name

    @property
    def logo_url(self):
        return self.logo.url if self.logo else None

    @property
    def cover_image_url(self):
        return self.cover_image.url if self.cover_image else None

    @property
    def compound(self):
        return self.block.compound

    @property
    def location_text(self):
        return f"{self.block.readable}" + (
            f" ({self.block.landmark})" if self.block.landmark else ""
        )

    @property
    def call_link(self):
        return f"tel:{self.phone}"

    @property
    def whatsapp_link(self):
        return f"https://wa.me/{self.phone.lstrip('+')}"

    @property
    def map_link(self):
        return self.block.map_link

    @property
    def directions_link(self):
        return self.block.directions_link

    # ---- owner, permissions and alerts ------------------------------------

    def is_managed_by(self, user):
        """True for the owner, and for staff and admins."""
        if not _is_logged_in(user):
            return False
        return _is_platform_admin(user) or user.pk == self.owner_id

    @property
    def telegram_chat_id(self):
        """Where to send order alerts, or None if the owner isn't on Telegram."""
        return self.owner.telegram_id if self.owner.can_notify_by_telegram else None

    @property
    def can_notify_by_telegram(self):
        return self.telegram_chat_id is not None

    def notify_targets(self):
        """Everything the notifications app needs to alert this shop."""
        return {
            "name": self.name,
            "telegram_chat_id": self.telegram_chat_id,
            "phone": self.phone,
            "call_link": self.call_link,
            "language": self.owner.language,
        }

    # ---- open and closed --------------------------------------------------

    def in_opening_hours(self, at=None):
        """True if no hours are set, or the time falls inside them."""
        if not (self.opening_time and self.closing_time):
            return True
        now = at or timezone.localtime().time()
        if self.opening_time <= self.closing_time:
            return self.opening_time <= now <= self.closing_time
        return now >= self.opening_time or now <= self.closing_time  # overnight

    @property
    def is_open_now(self):
        return self.is_active and self.is_open and self.in_opening_hours()

    @property
    def status_text(self):
        if not self.is_active:
            return "Suspended"
        if not self.is_open:
            return "Closed"
        if not self.in_opening_hours():
            return f"Opens at {self.opening_time:%H:%M}"
        return "Open"

    @property
    def hours_text(self):
        if not (self.opening_time and self.closing_time):
            return ""
        return f"{self.opening_time:%H:%M} - {self.closing_time:%H:%M}"

    def open_shop(self):
        self.is_open = True
        self.save(update_fields=["is_open"])

    def close_shop(self):
        self.is_open = False
        self.save(update_fields=["is_open"])

    def toggle_open(self):
        self.is_open = not self.is_open
        self.save(update_fields=["is_open"])
        return self.is_open

    def suspend(self, note=""):
        self.is_active = False
        self.is_open = False
        if note:
            self.notes = f"{self.notes}\nSuspended: {note}".strip()
        self.save(update_fields=["is_active", "is_open", "notes"])

    def reinstate(self):
        self.is_active = True
        self.save(update_fields=["is_active"])

    # ---- who can order ----------------------------------------------------

    def walk_minutes_to(self, compound):
        return CompoundDistance.minutes_between(self.block.compound_id, compound)

    def serves(self, compound):
        """Does this vendor deliver to a customer in this compound?"""
        minutes = self.walk_minutes_to(compound)
        return minutes != UNREACHABLE and minutes <= self.max_delivery_minutes

    # ---- who delivers -----------------------------------------------------

    @property
    def delivers_itself(self):
        """Always delivers its own orders, no riders involved."""
        return self.delivery_mode == self.DeliveryMode.SELF

    @property
    def can_self_deliver(self):
        return self.delivery_mode in (self.DeliveryMode.SELF, self.DeliveryMode.EITHER)

    @property
    def uses_platform_riders(self):
        return self.delivery_mode in (self.DeliveryMode.PLATFORM, self.DeliveryMode.EITHER)

    def can_take_order_from(self, compound):
        return self.is_open_now and self.serves(compound)

    # ---- money ------------------------------------------------------------

    def commission_for(self, amount):
        """Your cut, e.g. 300 at 10% -> 30.00."""
        return (Decimal(amount) * self.commission_rate / 100).quantize(Decimal("0.01"))

    def payout_for(self, amount):
        """What the vendor keeps after your commission."""
        return Decimal(amount) - self.commission_for(amount)

    def meets_minimum(self, amount):
        return Decimal(amount) >= self.min_order_amount

    # ---- menu -------------------------------------------------------------

    def available_products(self):
        return self.products.available()

    def menu(self):
        """{section: [products]} for the order page, in one query."""
        sections = {}
        for product in self.available_products().order_by("section", "sort_order", "name"):
            sections.setdefault(product.section or "Menu", []).append(product)
        return sections

    @property
    def product_count(self):
        return self.products.filter(is_active=True).count()

    @property
    def finished_count(self):
        return self.products.filter(is_active=True, is_available=False).count()

    def mark_all_finished(self):
        """End of day: everything out of stock."""
        self.products.update(is_available=False)
        self.touch_menu()

    def mark_all_available(self):
        self.products.filter(is_active=True).update(is_available=True)
        self.touch_menu()

    def touch_menu(self):
        """Call after any menu change; caches and the PWA can compare this."""
        self.menu_updated_at = timezone.now()
        type(self).objects.filter(pk=self.pk).update(menu_updated_at=self.menu_updated_at)

    # ---- results ----------------------------------------------------------

    def record_order(self):
        type(self).objects.filter(pk=self.pk).update(total_orders=F("total_orders") + 1)

    def add_rating(self, stars):
        if not 1 <= int(stars) <= 5:
            raise ValueError("Rating must be between 1 and 5.")
        type(self).objects.filter(pk=self.pk).update(
            rating_total=F("rating_total") + int(stars),
            rating_count=F("rating_count") + 1,
        )
        self.refresh_from_db(fields=["rating_total", "rating_count"])

    @property
    def average_rating(self):
        if not self.rating_count:
            return None
        return round(self.rating_total / self.rating_count, 2)

    def summary(self):
        return {
            "name": self.name,
            "status": self.status_text,
            "location": self.block.code,
            "hours": self.hours_text,
            "products": self.product_count,
            "finished": self.finished_count,
            "total_orders": self.total_orders,
            "rating": self.average_rating,
            "commission_rate": self.commission_rate,
        }


# --------------------------------------------------------------------------
# Product
# --------------------------------------------------------------------------


class ProductQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def available(self):
        """Listed AND not marked finished."""
        return self.filter(is_active=True, is_available=True)

    def finished(self):
        return self.filter(is_active=True, is_available=False)

    def on_sale(self):
        return self.filter(compare_price__gt=F("price"))

    def in_section(self, section):
        return self.filter(section__iexact=section)

    def search(self, term):
        term = (term or "").strip()
        if not term:
            return self
        return self.filter(Q(name__icontains=term) | Q(name_am__icontains=term))

    def with_images(self):
        return self.exclude(Q(image="") | Q(image__isnull=True))

    def missing_images(self):
        return self.filter(Q(image="") | Q(image__isnull=True))

    def cheaper_than(self, amount):
        return self.filter(price__lte=amount)

    def managed_by(self, user):
        """Products this user may edit (their own shop's, or all for staff)."""
        return self.filter(vendor__in=Vendor.objects.managed_by(user))


class Product(models.Model):
    vendor = models.ForeignKey(Vendor, on_delete=models.CASCADE, related_name="products")
    name = models.CharField(max_length=120)
    name_am = models.CharField(max_length=120, blank=True)
    description = models.CharField(max_length=250, blank=True)
    # Product photograph and accessible description
    image = models.ImageField(upload_to="products/%Y/%m/", blank=True, max_length=255)
    image_alt = models.CharField(max_length=150, blank=True)
    section = models.CharField(
        max_length=60, blank=True, help_text=_("Menu heading, e.g. Bread, Drinks.")
    )
    unit = models.CharField(
        max_length=20, blank=True, help_text=_("kg, piece, bottle, plate...")
    )
    price = models.DecimalField(
        max_digits=8, decimal_places=2, validators=[MinValueValidator(0)]
    )
    compare_price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_("Old price, to show a discount."),
    )
    max_per_order = models.PositiveSmallIntegerField(default=20)
    sort_order = models.PositiveSmallIntegerField(default=0)

    is_active = models.BooleanField(default=True, help_text=_("Untick to hide completely."))
    is_available = models.BooleanField(
        default=True, db_index=True, help_text=_("Untick when it is finished today.")
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        ordering = ["vendor", "section", "sort_order", "name"]
        constraints = [
            models.UniqueConstraint(fields=["vendor", "name"], name="unique_product_per_vendor")
        ]
        indexes = [models.Index(fields=["vendor", "is_active", "is_available"])]

    def __str__(self):
        return f"{self.name} - {self.price} ETB"

    # ---- save -------------------------------------------------------------

    def clean(self):
        super().clean()
        if self.compare_price is not None and self.compare_price <= self.price:
            raise ValidationError({"compare_price": _("Old price must be higher than the price.")})

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.vendor.touch_menu()

    def delete(self, *args, **kwargs):
        vendor = self.vendor
        result = super().delete(*args, **kwargs)
        vendor.touch_menu()
        return result

    # ---- display ----------------------------------------------------------

    def name_for(self, language="en"):
        return self.name_am if language == "am" and self.name_am else self.name

    @property
    def image_url(self):
        return self.image.url if self.image else None

    @property
    def image_alt_text(self):
        return self.image_alt or self.name

    @property
    def price_text(self):
        unit = f" / {self.unit}" if self.unit else ""
        return f"{self.price:,.0f} ETB{unit}"

    @property
    def is_on_sale(self):
        return self.compare_price is not None and self.compare_price > self.price

    @property
    def discount_percent(self):
        if not self.is_on_sale:
            return 0
        return int(round(100 * (self.compare_price - self.price) / self.compare_price))

    @property
    def can_be_ordered(self):
        return self.is_active and self.is_available and self.vendor.is_open_now

    def is_managed_by(self, user):
        return self.vendor.is_managed_by(user)

    # ---- stock toggles (the vendor's "finished" button) -------------------

    def mark_finished(self):
        self.is_available = False
        self.save(update_fields=["is_available", "updated_at"])

    def mark_available(self):
        self.is_available = True
        self.save(update_fields=["is_available", "updated_at"])

    def toggle_available(self):
        self.is_available = not self.is_available
        self.save(update_fields=["is_available", "updated_at"])
        return self.is_available

    def hide(self):
        self.is_active = False
        self.save(update_fields=["is_active", "updated_at"])

    def show(self):
        self.is_active = True
        self.save(update_fields=["is_active", "updated_at"])

    # ---- price and quantity -----------------------------------------------

    def set_price(self, new_price, show_discount=False):
        """Change the price. With show_discount, the old price is kept as the crossed-out one."""
        new_price = Decimal(new_price)
        if new_price < 0:
            raise ValidationError(_("Price can't be negative."))
        if show_discount and new_price < self.price:
            self.compare_price = self.price
        elif self.compare_price is not None and self.compare_price <= new_price:
            self.compare_price = None
        self.price = new_price
        self.save(update_fields=["price", "compare_price", "updated_at"])

    def clear_discount(self):
        self.compare_price = None
        self.save(update_fields=["compare_price", "updated_at"])

    def total_for(self, quantity):
        return self.price * int(quantity)

    def clamp_quantity(self, quantity):
        """Keep a requested quantity between 1 and max_per_order."""
        return max(1, min(int(quantity), self.max_per_order))

    def duplicate(self, new_name=None):
        """Copy to make a similar item quickly."""
        copy = Product.objects.create(
            vendor=self.vendor,
            name=new_name or f"{self.name} (copy)",
            name_am=self.name_am,
            description=self.description,
            section=self.section,
            unit=self.unit,
            image=self.image.name,
            image_alt=self.image_alt,
            price=self.price,
            max_per_order=self.max_per_order,
        )
        return copy