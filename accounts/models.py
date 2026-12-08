"""
accounts/models.py

One user table for everybody (customer, vendor, rider, admin). People sign in
with their Ethiopian phone number + password (no username). One-time codes
are used to check a phone number and to reset a forgotten password. Four models:

    User          the account, with role, Telegram link, language, block/unblock
    SavedAddress  compound + block + floor + door, e.g. C1-B94-F3-D12
    LoginCode     one-time codes (SMS or Telegram): phone check, forgotten password
    RiderProfile  duty status, capacity, vehicle, ratings, delivery counters

Assumptions about the other apps (adjust the names if yours differ):

    marketplace.Compound   fields: name ("C1")
    marketplace.Block      fields: compound (FK), number, latitude, longitude
    marketplace.Vendor     field:  owner = FK(User, related_name="vendors")
    orders.Order           fields: customer = FK(User, related_name="orders"),
                                   rider = FK(User, related_name="deliveries"),
                                   status, created_at

Set this in settings.py BEFORE the first migrate:

    AUTH_USER_MODEL = "accounts.User"
"""

import hashlib
import hmac
import re
import secrets
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Count, F, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

# Order statuses that mean "the rider is still busy with this order".
# Change these to match the statuses in your orders app.
ACTIVE_ORDER_STATUSES = ("on_the_way",)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

_PHONE_RE = re.compile(r"^(?:\+?251|0)?([79]\d{8})$")
_ADDRESS_CODE_RE = re.compile(
    r"^(?P<compound>[A-Za-z0-9]+)-B(?P<block>\d+)-F(?P<floor>\d+)-D(?P<door>[A-Za-z0-9]+)$",
    re.IGNORECASE,
)


def normalize_phone(raw):
    """
    Turn any common Ethiopian format into +251XXXXXXXXX.

    Accepts 0912345678, 912345678, 251912345678, +251 91 234 5678, and the
    07xxxxxxxx (Safaricom) range. Raises ValidationError if it doesn't fit.
    """
    if raw is None:
        raise ValidationError(_("Phone number is required."))
    cleaned = re.sub(r"[\s\-\(\)\.]", "", str(raw))
    match = _PHONE_RE.match(cleaned)
    if not match:
        raise ValidationError(_("Enter a valid Ethiopian phone number."))
    return f"+251{match.group(1)}"


class CodeRateLimited(Exception):
    """Raised when a login code is requested too often."""

    def __init__(self, retry_after):
        self.retry_after = int(retry_after)
        super().__init__(f"Try again in {self.retry_after} seconds.")


class AccountLocked(Exception):
    """Raised when too many wrong passwords were typed."""

    def __init__(self, retry_after):
        self.retry_after = int(retry_after)
        super().__init__(f"Account locked. Try again in {self.retry_after} seconds.")


# --------------------------------------------------------------------------
# Choices
# --------------------------------------------------------------------------


class Role(models.TextChoices):
    CUSTOMER = "customer", _("Customer")
    VENDOR = "vendor", _("Vendor")
    RIDER = "rider", _("Rider")
    ADMIN = "admin", _("Admin")


class Language(models.TextChoices):
    AMHARIC = "am", "አማርኛ"
    ENGLISH = "en", "English"
    OROMO = "om", "Afaan Oromoo"


# --------------------------------------------------------------------------
# User
# --------------------------------------------------------------------------


class UserQuerySet(models.QuerySet):
    def active(self):
        return self.filter(is_active=True)

    def customers(self):
        return self.filter(role=Role.CUSTOMER)

    def vendors(self):
        return self.filter(role=Role.VENDOR)

    def riders(self):
        return self.filter(role=Role.RIDER)

    def admins(self):
        return self.filter(role=Role.ADMIN)

    def verified(self):
        return self.filter(is_phone_verified=True)

    def with_telegram(self):
        return self.filter(telegram_id__isnull=False)

    def online(self, minutes=5):
        """Users seen in the last few minutes."""
        return self.filter(last_seen__gte=timezone.now() - timedelta(minutes=minutes))

    def search(self, term):
        """Find by name or by any part of a phone number."""
        term = (term or "").strip()
        if not term:
            return self
        digits = re.sub(r"\D", "", term)
        query = Q(full_name__icontains=term)
        if digits:
            query |= Q(phone__icontains=digits)
        return self.filter(query)


class UserManager(BaseUserManager.from_queryset(UserQuerySet)):
    use_in_migrations = True

    def create_user(self, phone, password=None, **extra):
        if not phone:
            raise ValueError("A phone number is required.")
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        user = self.model(phone=normalize_phone(phone), **extra)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()  # passwordless: login by code
        user.save(using=self._db)
        return user

    def create_superuser(self, phone, password=None, **extra):
        extra.update(
            is_staff=True,
            is_superuser=True,
            role=Role.ADMIN,
            is_phone_verified=True,
        )
        if not password:
            raise ValueError("A superuser needs a password for the admin site.")
        return self.create_user(phone, password, **extra)

    def get_by_phone(self, phone):
        """Return the user with this phone, or None."""
        try:
            return self.get(phone=normalize_phone(phone))
        except (self.model.DoesNotExist, ValidationError):
            return None

    def get_by_natural_key(self, phone):
        """Lets Django's authenticate() accept 0912..., 912... or +251912..."""
        try:
            return self.get(phone=normalize_phone(phone))
        except ValidationError:
            raise self.model.DoesNotExist

    def register_customer(self, phone, password, full_name="", language=Language.AMHARIC):
        """
        Sign-up with phone + password. Raises ValidationError if the phone is
        taken or the password is too weak. Send a LoginCode afterwards if you
        want the phone verified (is_phone_verified).
        """
        phone = normalize_phone(phone)
        if self.filter(phone=phone).exists():
            raise ValidationError(_("This phone number is already registered."))
        password_validation.validate_password(password)
        return self.create_user(
            phone,
            password,
            full_name=(full_name or "").strip(),
            language=language,
            role=Role.CUSTOMER,
        )

    def login_with_password(self, phone, password):
        """
        Phone + password login. Returns the User, or None for a wrong phone or
        password (never says which one was wrong). Raises AccountLocked after
        too many wrong passwords.
        """
        try:
            phone = normalize_phone(phone)
        except ValidationError:
            return None

        user = self.filter(phone=phone).first()
        if user is None:
            self.model().set_password(password)  # same waiting time as a real check
            return None
        if user.is_locked:
            raise AccountLocked(user.lock_seconds_left)
        if not user.check_password(password):
            user.register_failed_login()
            return None
        if not user.is_active:
            return None
        user.record_login()
        return user

    def get_by_telegram_id(self, telegram_id):
        return self.filter(telegram_id=telegram_id).first()

    def get_or_create_by_phone(self, phone, **defaults):
        """Used by login: a new phone number silently becomes a customer."""
        phone = normalize_phone(phone)
        user = self.filter(phone=phone).first()
        if user:
            return user, False
        defaults.setdefault("role", Role.CUSTOMER)
        return self.create_user(phone, **defaults), True


class User(AbstractBaseUser, PermissionsMixin):
    phone = models.CharField(
        _("phone"),
        max_length=13,
        unique=True,
        help_text=_("Stored as +251XXXXXXXXX."),
    )
    full_name = models.CharField(_("full name"), max_length=120, blank=True)
    email = models.EmailField(_("email"), blank=True)
    role = models.CharField(
        max_length=10, choices=Role.choices, default=Role.CUSTOMER, db_index=True
    )
    language = models.CharField(
        max_length=2, choices=Language.choices, default=Language.AMHARIC
    )

    # Telegram (login, order alerts)
    telegram_id = models.BigIntegerField(null=True, blank=True, unique=True)
    telegram_username = models.CharField(max_length=64, blank=True)
    notify_telegram = models.BooleanField(
        default=True, help_text=_("Send order updates through Telegram.")
    )

    # State
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    is_phone_verified = models.BooleanField(default=False)
    blocked_reason = models.CharField(max_length=200, blank=True)
    admin_notes = models.TextField(blank=True)

    # Password safety
    failed_login_count = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    date_joined = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(null=True, blank=True)

    MAX_FAILED_LOGINS = 5
    LOCK_MINUTES = 15

    objects = UserManager()

    USERNAME_FIELD = "phone"
    REQUIRED_FIELDS = []

    class Meta:
        ordering = ["-date_joined"]
        verbose_name = _("user")
        verbose_name_plural = _("users")
        indexes = [
            models.Index(fields=["role", "is_active"]),
            models.Index(fields=["last_seen"]),
        ]

    # ---- basics -----------------------------------------------------------

    def __str__(self):
        return f"{self.display_name} ({self.phone})"

    def clean(self):
        super().clean()
        self.phone = normalize_phone(self.phone)

    def save(self, *args, **kwargs):
        self.phone = normalize_phone(self.phone)
        super().save(*args, **kwargs)
        if self.role == Role.RIDER:
            RiderProfile.objects.get_or_create(user=self)

    def get_full_name(self):
        return self.full_name or self.phone

    def get_short_name(self):
        return self.first_name

    # ---- name and contact -------------------------------------------------

    @property
    def display_name(self):
        return self.full_name.strip() or self.masked_phone

    @property
    def first_name(self):
        return self.full_name.split()[0] if self.full_name.strip() else self.masked_phone

    @property
    def initials(self):
        parts = self.full_name.split()[:2]
        return "".join(p[0].upper() for p in parts) or "?"

    @property
    def masked_phone(self):
        """+251 9** *** 678, safe to show to vendors and riders."""
        p = self.phone
        return f"+251 {p[4]}** *** {p[-3:]}"

    @property
    def local_phone(self):
        """0912345678, how people actually write it."""
        return "0" + self.phone[4:]

    @property
    def call_link(self):
        return f"tel:{self.phone}"

    @property
    def sms_link(self):
        return f"sms:{self.phone}"

    @property
    def whatsapp_link(self):
        return f"https://wa.me/{self.phone.lstrip('+')}"

    @property
    def telegram_link(self):
        if self.telegram_username:
            return f"https://t.me/{self.telegram_username}"
        if self.telegram_id:
            return f"tg://user?id={self.telegram_id}"
        return None

    @property
    def has_telegram(self):
        return self.telegram_id is not None

    @property
    def can_notify_by_telegram(self):
        return self.has_telegram and self.notify_telegram and self.is_active

    # ---- role checks ------------------------------------------------------

    @property
    def is_customer(self):
        return self.role == Role.CUSTOMER

    @property
    def is_vendor(self):
        return self.role == Role.VENDOR

    @property
    def is_rider(self):
        return self.role == Role.RIDER

    @property
    def is_admin_role(self):
        return self.role == Role.ADMIN

    def change_role(self, role):
        if role not in Role.values:
            raise ValueError(f"Unknown role: {role}")
        self.role = role
        self.save(update_fields=["role"])

    # ---- verification and Telegram ---------------------------------------

    def mark_phone_verified(self):
        if not self.is_phone_verified:
            self.is_phone_verified = True
            self.save(update_fields=["is_phone_verified"])

    def link_telegram(self, telegram_id, username=""):
        clash = type(self).objects.filter(telegram_id=telegram_id).exclude(pk=self.pk)
        if clash.exists():
            raise ValidationError(_("This Telegram account is linked to another user."))
        self.telegram_id = telegram_id
        self.telegram_username = (username or "").lstrip("@")
        self.save(update_fields=["telegram_id", "telegram_username"])

    def unlink_telegram(self):
        self.telegram_id = None
        self.telegram_username = ""
        self.save(update_fields=["telegram_id", "telegram_username"])

    def set_language(self, language):
        if language not in Language.values:
            raise ValueError(f"Unsupported language: {language}")
        self.language = language
        self.save(update_fields=["language"])

    # ---- activity ---------------------------------------------------------

    def touch(self):
        """Record activity, writing at most once a minute."""
        now = timezone.now()
        if not self.last_seen or (now - self.last_seen).total_seconds() > 60:
            type(self).objects.filter(pk=self.pk).update(last_seen=now)
            self.last_seen = now

    @property
    def is_online(self):
        return bool(self.last_seen) and (
            timezone.now() - self.last_seen < timedelta(minutes=5)
        )

    # ---- password and lockout --------------------------------------------

    @property
    def has_password(self):
        """False for accounts created by code or by you in the admin."""
        return self.has_usable_password()

    @property
    def is_locked(self):
        return bool(self.locked_until) and self.locked_until > timezone.now()

    @property
    def lock_seconds_left(self):
        if not self.is_locked:
            return 0
        return int((self.locked_until - timezone.now()).total_seconds())

    def register_failed_login(self):
        """Count a wrong password; lock the account after too many."""
        type(self).objects.filter(pk=self.pk).update(
            failed_login_count=F("failed_login_count") + 1
        )
        self.refresh_from_db(fields=["failed_login_count"])
        if self.failed_login_count >= self.MAX_FAILED_LOGINS:
            self.locked_until = timezone.now() + timedelta(minutes=self.LOCK_MINUTES)
            self.failed_login_count = 0
            self.save(update_fields=["locked_until", "failed_login_count"])

    def reset_failed_logins(self):
        self.failed_login_count = 0
        self.locked_until = None
        self.save(update_fields=["failed_login_count", "locked_until"])

    def record_login(self):
        """Call after a successful login."""
        self.last_login = timezone.now()
        self.failed_login_count = 0
        self.locked_until = None
        self.save(update_fields=["last_login", "failed_login_count", "locked_until"])

    def set_new_password(self, raw_password):
        """Validate and save a new password (used after a code check or by the user)."""
        password_validation.validate_password(raw_password, self)
        self.set_password(raw_password)
        self.failed_login_count = 0
        self.locked_until = None
        self.save(update_fields=["password", "failed_login_count", "locked_until"])

    def change_password(self, old_password, new_password):
        """Normal 'change my password'. Accounts with no password yet skip the old one."""
        if self.has_password and not self.check_password(old_password or ""):
            raise ValidationError(_("The current password is wrong."))
        self.set_new_password(new_password)

    # ---- block and unblock -----------------------------------------------

    def block(self, reason=""):
        self.is_active = False
        self.blocked_reason = reason[:200]
        self.save(update_fields=["is_active", "blocked_reason"])
        if self.is_rider:
            RiderProfile.objects.filter(user=self).update(is_on_duty=False)

    def unblock(self):
        self.is_active = True
        self.blocked_reason = ""
        self.failed_login_count = 0
        self.locked_until = None
        self.save(
            update_fields=["is_active", "blocked_reason", "failed_login_count", "locked_until"]
        )

    @property
    def is_blocked(self):
        return not self.is_active

    # ---- addresses --------------------------------------------------------

    @property
    def default_address(self):
        return (
            self.addresses.select_related("block__compound")
            .order_by("-is_default", "-last_used_at", "-created_at")
            .first()
        )

    @property
    def address_code(self):
        address = self.default_address
        return address.code if address else None

    def add_address(self, block, floor, door, label=None, note="", make_default=None):
        """
        Save an address, or update it if the same block/floor/door exists.
        The first address a user saves automatically becomes the default.
        """
        address, created = SavedAddress.objects.get_or_create(
            user=self,
            block=block,
            floor=floor,
            door=str(door).strip().upper(),
            defaults={"label": label or SavedAddress.Label.HOME, "note": note},
        )
        if not created:
            changed = False
            if label and address.label != label:
                address.label, changed = label, True
            if note and address.note != note:
                address.note, changed = note, True
            if changed:
                address.save()
        if make_default:
            address.make_default()
        return address

    def set_default_address_from_code(self, code, label=None, note=""):
        """Accept a typed code like 'C1-B94-F3-D12' and save it as default."""
        address = SavedAddress.from_code(self, code, label=label, note=note)
        address.make_default()
        return address

    # ---- vendor link (Vendor.owner -> User) ------------------------------

    def managed_vendors(self):
        related = getattr(self, "vendors", None)
        return related.all() if related is not None else []

    @property
    def vendor(self):
        related = getattr(self, "vendors", None)
        return related.first() if related is not None else None

    def can_manage(self, vendor):
        """May this user edit this vendor's shop? Owner, staff and admins."""
        return vendor.is_managed_by(self)

    def can_manage_product(self, product):
        return product.is_managed_by(self)

    def nearby_vendors(self, only_open=True, max_km=None):
        """Shops ordered by GPS distance from the customer's default compound."""
        Vendor = apps.get_model("marketplace", "Vendor")
        return list(Vendor.objects.for_user(self, only_open=only_open, max_km=max_km))

    # ---- rider link -------------------------------------------------------

    def get_rider_profile(self):
        if not self.is_rider:
            return None
        profile, _created = RiderProfile.objects.get_or_create(user=self)
        return profile

    # ---- customer stats (needs orders app) -------------------------------

    @property
    def orders_count(self):
        related = getattr(self, "orders", None)
        return related.count() if related is not None else 0

    @property
    def last_order_at(self):
        related = getattr(self, "orders", None)
        if related is None:
            return None
        return related.order_by("-created_at").values_list("created_at", flat=True).first()

    @property
    def is_new_customer(self):
        return self.orders_count == 0

    def customer_summary(self):
        """Small dict for vendor/rider screens and Telegram messages."""
        address = self.default_address
        return {
            "name": self.display_name,
            "phone": self.phone,
            "call_link": self.call_link,
            "address_code": address.code if address else None,
            "address_text": address.readable if address else None,
            "map_link": address.map_link if address else None,
            "orders_count": self.orders_count,
            "is_new": self.is_new_customer,
        }


# --------------------------------------------------------------------------
# SavedAddress
# --------------------------------------------------------------------------


class SavedAddress(models.Model):
    class Label(models.TextChoices):
        HOME = "home", _("Home")
        WORK = "work", _("Work")
        OTHER = "other", _("Other")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="addresses"
    )
    label = models.CharField(max_length=10, choices=Label.choices, default=Label.HOME)
    block = models.ForeignKey(
        "marketplace.Block", on_delete=models.PROTECT, related_name="saved_addresses"
    )
    floor = models.PositiveSmallIntegerField(
        default=0,
        validators=[MaxValueValidator(30)],
        help_text=_("0 = ground floor."),
    )
    door = models.CharField(max_length=10)
    note = models.CharField(
        max_length=200,
        blank=True,
        help_text=_("Example: green gate, ring the bell twice."),
    )
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-is_default", "-last_used_at", "-created_at"]
        verbose_name_plural = "saved addresses"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "block", "floor", "door"], name="unique_user_address"
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(is_default=True),
                name="one_default_address_per_user",
            ),
        ]

    def __str__(self):
        return f"{self.user_id}: {self.code}"

    # ---- identity ---------------------------------------------------------

    @property
    def compound(self):
        return self.block.compound

    @property
    def code(self):
        """C1-B94-F3-D12, the unambiguous address customers can read out."""
        return f"{self.block.compound.name}-B{self.block.number}-F{self.floor}-D{self.door}"

    @property
    def readable(self):
        return self.block.delivery_address(self.floor, self.door)

    @property
    def short_text(self):
        return f"{self.get_label_display()}: {self.code}"

    @classmethod
    def parse_code(cls, code):
        """'C1-B94-F3-D12' -> {'compound': 'C1', 'block': 94, 'floor': 3, 'door': 'D12'}"""
        match = _ADDRESS_CODE_RE.match((code or "").strip())
        if not match:
            raise ValidationError(_("Address must look like C1-B94-F3-D12."))
        return {
            "compound": match.group("compound").upper(),
            "block": int(match.group("block")),
            "floor": int(match.group("floor")),
            "door": match.group("door").upper(),
        }

    @classmethod
    def from_code(cls, user, code, label=None, note=""):
        """Find the block for a typed code and save it for the user."""
        parts = cls.parse_code(code)
        Block = apps.get_model("marketplace", "Block")
        block = Block.objects.filter(
            compound__name__iexact=parts["compound"], number=parts["block"]
        ).first()
        if block is None:
            raise ValidationError(_("No such compound and block."))
        return user.add_address(block, parts["floor"], parts["door"], label=label, note=note)

    # ---- maps -------------------------------------------------------------

    @property
    def has_coordinates(self):
        return (
            getattr(self.block, "latitude", None) is not None
            and getattr(self.block, "longitude", None) is not None
        )

    @property
    def map_link(self):
        if not self.has_coordinates:
            return None
        return f"https://www.google.com/maps?q={self.block.latitude},{self.block.longitude}"

    @property
    def directions_link(self):
        if not self.has_coordinates:
            return None
        return (
            "https://www.google.com/maps/dir/?api=1&destination="
            f"{self.block.latitude},{self.block.longitude}"
        )

    # ---- actions ----------------------------------------------------------

    def make_default(self):
        with transaction.atomic():
            type(self).objects.filter(user=self.user, is_default=True).exclude(
                pk=self.pk
            ).update(is_default=False)
            if not self.is_default:
                self.is_default = True
                self.save(update_fields=["is_default"])

    def mark_used(self):
        """Call when an order is placed, so recent addresses rise to the top."""
        self.last_used_at = timezone.now()
        self.save(update_fields=["last_used_at"])

    def clean(self):
        super().clean()
        self.door = str(self.door).strip().upper()
        if not self.door:
            raise ValidationError({"door": _("Door number is required.")})

    def save(self, *args, **kwargs):
        self.door = str(self.door).strip().upper()
        with transaction.atomic():
            others = type(self).objects.filter(user=self.user, is_default=True).exclude(
                pk=self.pk
            )
            if not self.is_default and not others.exists():
                self.is_default = True  # the first address is always the default
            if self.is_default:
                others.update(is_default=False)
            super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        was_default, user = self.is_default, self.user
        with transaction.atomic():
            result = super().delete(*args, **kwargs)
            if was_default:
                nxt = user.addresses.order_by("-last_used_at", "-created_at").first()
                if nxt:
                    nxt.make_default()
        return result


# --------------------------------------------------------------------------
# LoginCode (passwordless login)
# --------------------------------------------------------------------------


class LoginCodeQuerySet(models.QuerySet):
    def active(self):
        return self.filter(used_at__isnull=True, expires_at__gt=timezone.now())

    def for_phone(self, phone):
        return self.filter(phone=normalize_phone(phone))

    def purge_old(self, days=2):
        """Run daily from a scheduled job to keep the table small."""
        cutoff = timezone.now() - timedelta(days=days)
        deleted, _detail = self.filter(created_at__lt=cutoff).delete()
        return deleted


class LoginCode(models.Model):
    class Channel(models.TextChoices):
        SMS = "sms", "SMS"
        TELEGRAM = "telegram", "Telegram"

    CODE_LENGTH = 6
    LIFETIME_MINUTES = 5
    MAX_ATTEMPTS = 5
    RESEND_COOLDOWN_SECONDS = 60
    MAX_PER_HOUR = 5

    phone = models.CharField(max_length=13, db_index=True)
    channel = models.CharField(max_length=10, choices=Channel.choices, default=Channel.SMS)
    code_hash = models.CharField(max_length=64)  # the plain code is never stored
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    objects = LoginCodeQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["phone", "-created_at"])]

    def __str__(self):
        return f"{self.phone} via {self.channel} at {self.created_at:%H:%M}"

    # ---- hashing ----------------------------------------------------------

    @staticmethod
    def _hash(phone, code):
        message = f"{phone}:{code}".encode()
        return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()

    def matches(self, code):
        """Constant-time comparison, safe against timing attacks."""
        expected = self._hash(self.phone, str(code).strip())
        return hmac.compare_digest(expected, self.code_hash)

    # ---- state ------------------------------------------------------------

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def is_used(self):
        return self.used_at is not None

    @property
    def attempts_left(self):
        return max(self.MAX_ATTEMPTS - self.attempts, 0)

    @property
    def is_valid(self):
        return not self.is_used and not self.is_expired and self.attempts_left > 0

    @property
    def seconds_left(self):
        return max(int((self.expires_at - timezone.now()).total_seconds()), 0)

    # ---- issue and verify -------------------------------------------------

    @classmethod
    def issue(cls, phone, channel=Channel.SMS, ip_address=None):
        """
        Create a new code. Returns (LoginCode, plain_code); send plain_code by
        SMS or Telegram and never save it anywhere. Older codes for the same
        phone stop working. Raises CodeRateLimited if requested too fast.
        """
        phone = normalize_phone(phone)
        now = timezone.now()

        last = cls.objects.filter(phone=phone).first()
        if last:
            elapsed = (now - last.created_at).total_seconds()
            if elapsed < cls.RESEND_COOLDOWN_SECONDS:
                raise CodeRateLimited(cls.RESEND_COOLDOWN_SECONDS - elapsed)

        recent = cls.objects.filter(
            phone=phone, created_at__gte=now - timedelta(hours=1)
        ).count()
        if recent >= cls.MAX_PER_HOUR:
            raise CodeRateLimited(3600)

        cls.objects.filter(phone=phone, used_at__isnull=True, expires_at__gt=now).update(
            expires_at=now
        )

        plain = f"{secrets.randbelow(10 ** cls.CODE_LENGTH):0{cls.CODE_LENGTH}d}"
        obj = cls.objects.create(
            phone=phone,
            channel=channel,
            code_hash=cls._hash(phone, plain),
            expires_at=now + timedelta(minutes=cls.LIFETIME_MINUTES),
            ip_address=ip_address,
        )
        return obj, plain

    @classmethod
    @transaction.atomic
    def verify(cls, phone, code, create_user=True):
        """
        Check a code. On success the code is consumed and the User is returned
        (created as a customer if this phone is new). On any failure, None.
        """
        phone = normalize_phone(phone)
        obj = (
            cls.objects.select_for_update()
            .active()
            .filter(phone=phone)
            .order_by("-created_at")
            .first()
        )
        if obj is None or obj.attempts_left == 0:
            return None

        if not obj.matches(code):
            obj.attempts += 1
            obj.save(update_fields=["attempts"])
            return None

        obj.used_at = timezone.now()
        obj.save(update_fields=["used_at"])

        if create_user:
            user, _created = User.objects.get_or_create_by_phone(phone)
        else:
            user = User.objects.filter(phone=phone).first()
            if user is None:
                return None
        if not user.is_active:
            return None
        user.mark_phone_verified()
        user.last_login = timezone.now()
        user.save(update_fields=["last_login"])
        return user

    @classmethod
    @transaction.atomic
    def reset_password(cls, phone, code, new_password):
        """
        Forgotten password: check the code, then set the new password.
        Returns the User, or None if the code was wrong. The password is
        checked first, so a weak password does not use up the code.
        """
        password_validation.validate_password(new_password)
        user = cls.verify(phone, code, create_user=False)
        if user is None:
            return None
        user.set_new_password(new_password)
        return user


# --------------------------------------------------------------------------
# RiderProfile
# --------------------------------------------------------------------------


class RiderProfileQuerySet(models.QuerySet):
    def on_duty(self):
        return self.filter(is_on_duty=True, user__is_active=True)

    def in_compound(self, compound):
        return self.filter(current_compound=compound)

    def with_active_count(self):
        return self.annotate(
            active_count=Count(
                "user__deliveries",
                filter=Q(user__deliveries__status__in=ACTIVE_ORDER_STATUSES),
                distinct=True,
            )
        )

    def available(self):
        """On duty and still under their order limit."""
        return self.on_duty().with_active_count().filter(
            active_count__lt=F("max_active_orders")
        )

    def best_for(self, compound=None):
        """Least busy available rider, preferring one already in the compound."""
        riders = self.available()
        if compound is not None:
            nearby = riders.in_compound(compound).order_by("active_count", "last_delivery_at")
            if nearby.exists():
                return nearby.first()
        return riders.order_by("active_count", "last_delivery_at").first()


class RiderProfile(models.Model):
    class Vehicle(models.TextChoices):
        FOOT = "foot", _("On foot")
        BICYCLE = "bicycle", _("Bicycle")
        MOTORBIKE = "motorbike", _("Motorbike")

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="rider_profile"
    )
    vehicle = models.CharField(max_length=10, choices=Vehicle.choices, default=Vehicle.FOOT)
    is_on_duty = models.BooleanField(default=False, db_index=True)
    on_duty_since = models.DateTimeField(null=True, blank=True)
    current_compound = models.ForeignKey(
        "marketplace.Compound",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="riders_here",
    )
    max_active_orders = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1), MaxValueValidator(10)]
    )
    earnings_per_order = models.DecimalField(max_digits=7, decimal_places=2, default=20)

    total_deliveries = models.PositiveIntegerField(default=0)
    last_delivery_at = models.DateTimeField(null=True, blank=True)
    rating_total = models.PositiveIntegerField(default=0)
    rating_count = models.PositiveIntegerField(default=0)

    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = RiderProfileQuerySet.as_manager()

    class Meta:
        verbose_name = "rider profile"

    def __str__(self):
        status = "on duty" if self.is_on_duty else "off duty"
        return f"{self.user.display_name} ({status})"

    # ---- duty -------------------------------------------------------------

    @transaction.atomic
    def set_duty(self, on_duty, compound=None):
        profile = type(self).objects.select_for_update().get(pk=self.pk)
        if not on_duty:
            profile.go_off_duty()
        elif not profile.is_on_duty:
            profile.go_on_duty(compound)
        elif compound is not None:
            profile.move_to(compound)
        return profile

    def go_on_duty(self, compound=None):
        self.is_on_duty = True
        self.on_duty_since = timezone.now()
        if compound is not None:
            self.current_compound = compound
        self.save(update_fields=["is_on_duty", "on_duty_since", "current_compound"])

    def go_off_duty(self):
        self.is_on_duty = False
        self.on_duty_since = None
        self.save(update_fields=["is_on_duty", "on_duty_since"])

    def move_to(self, compound):
        self.current_compound = compound
        self.save(update_fields=["current_compound"])

    @property
    def hours_on_duty(self):
        if not self.on_duty_since:
            return 0
        return round((timezone.now() - self.on_duty_since).total_seconds() / 3600, 1)

    # ---- workload (needs Order.rider with related_name="deliveries") -----

    def active_orders(self):
        related = getattr(self.user, "deliveries", None)
        if related is None:
            return []
        return related.filter(status__in=ACTIVE_ORDER_STATUSES)

    @property
    def active_orders_count(self):
        orders = self.active_orders()
        return orders.count() if hasattr(orders, "count") and not isinstance(orders, list) else 0

    @property
    def free_slots(self):
        return max(self.max_active_orders - self.active_orders_count, 0)

    def has_capacity(self):
        return self.free_slots > 0

    @property
    def is_available(self):
        return self.is_on_duty and self.user.is_active and self.has_capacity()

    # ---- results ----------------------------------------------------------

    def record_delivery(self):
        """Call once when an order is marked delivered."""
        type(self).objects.filter(pk=self.pk).update(
            total_deliveries=F("total_deliveries") + 1,
            last_delivery_at=timezone.now(),
        )
        self.refresh_from_db(fields=["total_deliveries", "last_delivery_at"])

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

    def earnings_for(self, deliveries):
        return self.earnings_per_order * deliveries

    @property
    def lifetime_earnings(self):
        return self.earnings_for(self.total_deliveries)

    def summary(self):
        """Small dict for the rider screen or the admin."""
        return {
            "name": self.user.display_name,
            "on_duty": self.is_on_duty,
            "hours_on_duty": self.hours_on_duty,
            "vehicle": self.get_vehicle_display(),
            "active_orders": self.active_orders_count,
            "free_slots": self.free_slots,
            "total_deliveries": self.total_deliveries,
            "rating": self.average_rating,
            "compound": getattr(self.current_compound, "name", None),
        }
