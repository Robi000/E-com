"""
accounts/admin.py

The control panel for every account in the system.

Built on django-unfold, so every class here inherits from ``unfold.admin.ModelAdmin``
(plain ``django.contrib.admin.ModelAdmin`` would lose the theme and the extra
features such as fieldset tabs, badges, dropdown cells and dialog actions).

What is in this file
--------------------
User
    * list: avatar, name, phone, contact dropdown, role/status badges, Telegram,
      orders placed, presence, staff flag, join date
    * filters: role, active/staff/verified/superuser, Telegram, lockout, date ranges
    * actions: block / unblock / verify / reset lockout / grant or revoke staff /
      change role (bulk), plus one-click detail actions on the change page
    * change page: tabbed fieldsets, password reset link (Django's secure flow),
      SavedAddress inline and RiderProfile inline (only for riders)

SavedAddress
    * address code C1-B94-F3-D12, map link, default-address actions, searchable

LoginCode
    * read-only audit trail with state badges and purge actions (codes are secrets,
      so nothing here is editable)

RiderProfile
    * duty toggle, live workload (annotated, no N+1), ratings, earnings, bulk
      on/off-duty actions, user autocomplete

Notes
-----
* Bulk actions call model methods (``user.block()``, ``profile.go_on_duty()`` …)
  instead of ``queryset.update()`` so every model rule keeps running.
* ``SavedAddressInline``/``RiderProfileInline`` use a plain <select> for Block and
  Compound because the marketplace admin is not registered yet. Once you add
  ``marketplace/admin.py`` with ``search_fields`` on Block/Compound, swap those
  fields into ``autocomplete_fields`` for a much faster picker.
"""

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import AdminUserCreationForm as BaseAdminUserCreationForm
from django.contrib.auth.forms import UserChangeForm as BaseUserChangeForm
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.db.models import Count
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.contrib.filters.admin import (
    BooleanRadioFilter,
    ChoicesDropdownFilter,
    RangeDateFilter,
    RangeDateTimeFilter,
    RelatedDropdownFilter,
)
from unfold.decorators import action as unfold_action
from unfold.decorators import display
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm

from .models import LoginCode, RiderProfile, Role, SavedAddress, User

# ---------------------------------------------------------------------------
# Badge colour maps (Unfold renders these as coloured labels)
# ---------------------------------------------------------------------------

ROLE_COLORS = {
    Role.CUSTOMER: "info",
    Role.VENDOR: "success",
    Role.RIDER: "warning",
    Role.ADMIN: "danger",
}

STATUS_COLORS = {
    "active": "success",
    "blocked": "danger",
    "locked": "warning",
}

PRESENCE_COLORS = {
    "online": "success",
    "recent": "info",
    "never": "",
}

ADDRESS_LABEL_COLORS = {
    SavedAddress.Label.HOME: "primary",
    SavedAddress.Label.WORK: "info",
    SavedAddress.Label.OTHER: "",
}

DUTY_COLORS = {
    "on_duty": "success",
    "off_duty": "",
}

VEHICLE_COLORS = {
    RiderProfile.Vehicle.FOOT: "info",
    RiderProfile.Vehicle.BICYCLE: "primary",
    RiderProfile.Vehicle.MOTORBIKE: "success",
}

LOAD_COLORS = {
    "free": "success",
    "busy": "warning",
    "full": "danger",
}

CODE_STATE_COLORS = {
    "active": "success",
    "used": "info",
    "expired": "warning",
    "exhausted": "danger",
}


def _admin_url(model, action, *args):
    opts = model._meta
    return reverse(f"admin:{opts.app_label}_{opts.model_name}_{action}", args=args)


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


class HasTelegramFilter(admin.SimpleListFilter):
    title = _("Telegram linked")
    parameter_name = "telegram"

    def lookups(self, request, model_admin):
        return (("yes", _("Linked")), ("no", _("Not linked")))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(telegram_id__isnull=False)
        if self.value() == "no":
            return queryset.filter(telegram_id__isnull=True)
        return queryset


class IsLockedFilter(admin.SimpleListFilter):
    title = _("Lockout")
    parameter_name = "locked"

    def lookups(self, request, model_admin):
        return (("yes", _("Locked now")), ("no", _("Not locked")))

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "yes":
            return queryset.filter(locked_until__gt=now)
        if self.value() == "no":
            return queryset.exclude(locked_until__gt=now)
        return queryset


class HasPasswordFilter(admin.SimpleListFilter):
    title = _("Password")
    parameter_name = "has_password"

    def lookups(self, request, model_admin):
        return (("yes", _("Can sign in with password")), ("no", _("Code only")))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.exclude(password__startswith=UNUSABLE_PASSWORD_PREFIX)
        if self.value() == "no":
            return queryset.filter(password__startswith=UNUSABLE_PASSWORD_PREFIX)
        return queryset


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------


class UserCreationForm(BaseAdminUserCreationForm):
    """Add form: phone is the username, no username field exists."""

    class Meta:
        model = User
        fields = ("phone", "full_name", "email", "role", "language")


class UserChangeForm(BaseUserChangeForm):
    """Edit form with Django's read-only password hash + reset button."""

    class Meta:
        model = User
        fields = "__all__"


class BlockUserForm(BaseDialogForm):
    reason = forms.CharField(
        label=_("Reason"),
        required=False,
        max_length=200,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": _("Shown to staff only, e.g. unpaid orders"),
            }
        ),
        help_text=_("Saved on the account as blocked_reason."),
    )


# ---------------------------------------------------------------------------
# Inlines used on the User change page
# ---------------------------------------------------------------------------


class SavedAddressInline(TabularInline):
    model = SavedAddress
    fk_name = "user"
    extra = 0
    tab = True
    show_count = True
    fields = ("label", "block", "floor", "door", "note", "is_default", "address_code", "last_used_at")
    readonly_fields = ("address_code", "last_used_at")
    ordering = ("-is_default", "-last_used_at", "-created_at")
    verbose_name_plural = _("Saved addresses")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("block__compound")

    @display(description=_("Address code"))
    def address_code(self, obj):
        return obj.code if obj else "—"


class RiderProfileInline(StackedInline):
    model = RiderProfile
    fk_name = "user"
    extra = 0
    max_num = 1
    tab = True
    can_delete = False
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "vehicle",
                    "is_on_duty",
                    "on_duty_since",
                    "current_compound",
                ),
            },
        ),
        (
            _("Capacity & pay"),
            {"fields": ("max_active_orders", "earnings_per_order")},
        ),
        (
            _("Statistics"),
            {
                "fields": (
                    "total_deliveries",
                    "last_delivery_at",
                    "rating_total",
                    "rating_count",
                    "created_at",
                ),
            },
        ),
        (_("Notes"), {"fields": ("notes",)}),
    )
    readonly_fields = (
        "on_duty_since",
        "total_deliveries",
        "last_delivery_at",
        "rating_total",
        "rating_count",
        "created_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("current_compound")


# ---------------------------------------------------------------------------
# User
# ---------------------------------------------------------------------------


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm

    # ---- list -------------------------------------------------------------
    list_display = (
        "avatar",
        "name",
        "phone_link",
        "contact",
        "role_badge",
        "status_badge",
        "is_phone_verified",
        "has_telegram",
        "orders_placed",
        "presence",
        "is_staff",
        "date_joined",
    )
    list_display_links = ("name",)
    list_filter = (
        ("role", ChoicesDropdownFilter),
        ("is_active", BooleanRadioFilter),
        ("is_staff", BooleanRadioFilter),
        ("is_phone_verified", BooleanRadioFilter),
        ("is_superuser", BooleanRadioFilter),
        HasTelegramFilter,
        IsLockedFilter,
        HasPasswordFilter,
        ("date_joined", RangeDateFilter),
        ("last_login", RangeDateTimeFilter),
    )
    search_fields = ("phone", "full_name", "email", "telegram_username", "telegram_id")
    search_help_text = _("Search by phone, name, email, or Telegram.")
    ordering = ("-date_joined",)
    date_hierarchy = "date_joined"
    list_per_page = 50
    empty_value_display = "—"
    save_on_top = True
    warn_unsaved_form = True

    # ---- change form ------------------------------------------------------
    # Django's UserAdmin supplies the secure password-change view
    # (auth_user_password_change) and hashes the password on add.
    fieldsets = (
        (
            None,
            {
                "fields": ("phone", "full_name", "email", "role", "language"),
                "description": _(
                    "Phone is the login. It is normalized to +251XXXXXXXXX automatically."
                ),
            },
        ),
        (
            _("Account"),
            {
                "classes": ["tab"],
                "fields": ("is_active", "blocked_reason", "admin_notes"),
            },
        ),
        (
            _("Telegram"),
            {
                "classes": ["tab"],
                "fields": ("telegram_id", "telegram_username", "notify_telegram"),
                "description": _(
                    "Order alerts and passwordless login are sent through Telegram when linked."
                ),
            },
        ),
        (
            _("Access & security"),
            {
                "classes": ["tab"],
                "fields": (
                    "password",
                    "is_phone_verified",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (
            _("Sign-in state"),
            {
                "classes": ["tab"],
                "fields": (
                    "failed_login_count",
                    "locked_until",
                    "last_login",
                    "date_joined",
                    "last_seen",
                ),
            },
        ),
        (
            _("Activity"),
            {
                "classes": ["tab"],
                "fields": ("orders_placed", "deliveries_made"),
            },
        ),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "phone",
                    "full_name",
                    "email",
                    "role",
                    "language",
                    "usable_password",
                    "password1",
                    "password2",
                ),
                "description": _(
                    "Only the phone number is required. Leave the password blank to create a "
                    "code-only (passwordless) account."
                ),
            },
        ),
    )
    readonly_fields = (
        "failed_login_count",
        "locked_until",
        "last_login",
        "date_joined",
        "last_seen",
        "orders_placed",
        "deliveries_made",
    )
    filter_horizontal = ("groups", "user_permissions")

    # ---- queryset (avoids N+1 on the order counters) ----------------------
    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                _orders_count=Count("orders", distinct=True),
                _deliveries_count=Count("deliveries", distinct=True),
            )
        )

    # ---- list cells -------------------------------------------------------
    @display(description="")
    def avatar(self, obj):
        return format_html(
            '<span style="display:inline-flex;align-items:center;justify-content:center;'
            "width:32px;height:32px;border-radius:9999px;background:#059669;color:#fff;"
            'font-size:11px;font-weight:700;letter-spacing:.02em">{}</span>',
            obj.initials,
        )

    @display(description=_("Name"), ordering="full_name")
    def name(self, obj):
        return obj.display_name

    @display(description=_("Phone"), ordering="phone")
    def phone_link(self, obj):
        return format_html(
            '<a href="tel:{}" style="color:#059669;font-weight:600">{}</a>',
            obj.phone,
            obj.local_phone,
        )

    @display(description=_("Contact"), dropdown=True)
    def contact(self, obj):
        items = [
            {"title": _("Call %(phone)s") % {"phone": obj.local_phone}, "link": obj.call_link},
            {"title": _("Send SMS"), "link": obj.sms_link},
            {"title": _("WhatsApp"), "link": obj.whatsapp_link},
        ]
        if obj.telegram_link:
            items.append({"title": _("Telegram"), "link": obj.telegram_link})
        return {"title": _("Contact"), "items": items}

    @display(description=_("Role"), label=ROLE_COLORS, ordering="role")
    def role_badge(self, obj):
        return (obj.role, obj.get_role_display())

    @display(
        description=_("Status"),
        label=STATUS_COLORS,
        ordering="is_active",
    )
    def status_badge(self, obj):
        if obj.is_locked:
            return ("locked", _("Locked"))
        if not obj.is_active:
            return ("blocked", _("Blocked"))
        return ("active", _("Active"))

    @display(description="Telegram", boolean=True, ordering="telegram_id")
    def has_telegram(self, obj):
        return obj.telegram_id is not None

    @display(description=_("Orders"), ordering="_orders_count")
    def orders_placed(self, obj):
        return getattr(obj, "_orders_count", 0)

    @display(description=_("Deliveries"), ordering="_deliveries_count")
    def deliveries_made(self, obj):
        return getattr(obj, "_deliveries_count", 0)

    @display(
        description=_("Presence"),
        label=PRESENCE_COLORS,
        ordering="last_seen",
    )
    def presence(self, obj):
        if obj.is_online:
            return ("online", _("Online"))
        if obj.last_seen:
            return ("recent", _("Recently"))
        return ("never", _("Never"))

    # ---- inlines ----------------------------------------------------------
    inlines = (SavedAddressInline, RiderProfileInline)

    def get_inline_instances(self, request, obj=None):
        """
        Addresses and rider profile only make sense after the user exists;
        the rider profile only appears for riders.
        """
        if obj is None:
            return []
        instances = super().get_inline_instances(request, obj)
        return [
            inline
            for inline in instances
            if not (isinstance(inline, RiderProfileInline) and not obj.is_rider)
        ]

    # ---- deletion safety --------------------------------------------------
    def has_delete_permission(self, request, obj=None):
        # Unfold can pass a primary key instead of a model instance to
        # permission checks, so compare defensively.
        if obj is not None and getattr(obj, "pk", obj) == request.user.pk:
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        if queryset.filter(pk=request.user.pk).exists():
            self.message_user(
                request,
                _("You cannot delete the account you are signed in with. It was skipped."),
                messages.WARNING,
            )
            queryset = queryset.exclude(pk=request.user.pk)
        super().delete_queryset(request, queryset)

    # ---- bulk actions -----------------------------------------------------
    # Each action uses the model method so role changes, rider profiles,
    # blocked_reason, lockouts, etc. stay consistent.
    def _protection_note(self, request, skipped):
        if skipped:
            self.message_user(
                request,
                ngettext(
                    "%(count)d account was skipped because it is you or a superuser.",
                    "%(count)d accounts were skipped because they are you or a superuser.",
                    skipped,
                )
                % {"count": skipped},
                messages.WARNING,
            )

    @admin.action(description=_("Block selected users"), permissions=["change"])
    def block_selected(self, request, queryset):
        targets = queryset.exclude(pk=request.user.pk).exclude(is_superuser=True)
        done = 0
        for user in targets:
            user.block(_("Blocked from the admin panel"))
            done += 1
        if done:
            self.message_user(
                request,
                ngettext("%(count)d user was blocked.", "%(count)d users were blocked.", done)
                % {"count": done},
                messages.SUCCESS,
            )
        self._protection_note(request, queryset.count() - done)

    @admin.action(description=_("Unblock selected users"), permissions=["change"])
    def unblock_selected(self, request, queryset):
        done = 0
        for user in queryset.filter(is_active=False):
            user.unblock()
            done += 1
        if done:
            self.message_user(
                request,
                ngettext("%(count)d user was unblocked.", "%(count)d users were unblocked.", done)
                % {"count": done},
                messages.SUCCESS,
            )

    @admin.action(description=_("Verify phone numbers"), permissions=["change"])
    def verify_phones(self, request, queryset):
        done = 0
        for user in queryset.filter(is_phone_verified=False):
            user.mark_phone_verified()
            done += 1
        self.message_user(
            request,
            ngettext(
                "%(count)d phone was marked verified.",
                "%(count)d phones were marked verified.",
                done,
            )
            % {"count": done},
            messages.SUCCESS,
        )

    @admin.action(description=_("Reset lockouts"), permissions=["change"])
    def reset_lockouts(self, request, queryset):
        done = 0
        for user in queryset:
            if user.locked_until or user.failed_login_count:
                user.reset_failed_logins()
                done += 1
        self.message_user(
            request,
            ngettext(
                "%(count)d lockout was reset.", "%(count)d lockouts were reset.", done
            )
            % {"count": done},
            messages.SUCCESS,
        )

    @admin.action(description=_("Grant staff access"), permissions=["change"])
    def grant_staff(self, request, queryset):
        done = queryset.filter(is_staff=False).update(is_staff=True)
        self.message_user(
            request,
            ngettext(
                "%(count)d user can now sign in to the admin.",
                "%(count)d users can now sign in to the admin.",
                done,
            )
            % {"count": done},
            messages.SUCCESS,
        )

    @admin.action(description=_("Revoke staff access"), permissions=["change"])
    def revoke_staff(self, request, queryset):
        targets = queryset.exclude(pk=request.user.pk).exclude(is_superuser=True)
        done = targets.filter(is_staff=True).update(is_staff=False)
        self.message_user(
            request,
            ngettext(
                "%(count)d staff account was revoked.",
                "%(count)d staff accounts were revoked.",
                done,
            )
            % {"count": done},
            messages.SUCCESS,
        )

    @admin.action(description=_("Set role: customer"), permissions=["change"])
    def role_customer(self, request, queryset):
        self._change_roles(request, queryset, Role.CUSTOMER)

    @admin.action(description=_("Set role: vendor"), permissions=["change"])
    def role_vendor(self, request, queryset):
        self._change_roles(request, queryset, Role.VENDOR)

    @admin.action(description=_("Set role: rider"), permissions=["change"])
    def role_rider(self, request, queryset):
        self._change_roles(request, queryset, Role.RIDER)

    def _change_roles(self, request, queryset, role):
        # Superusers are always admins; changing their role would not remove
        # their access, but keeping them in the admin role avoids confusion.
        targets = queryset.exclude(is_superuser=True)
        done = 0
        for user in targets:
            if user.role != role:
                user.change_role(role)
                done += 1
        self.message_user(
            request,
            _("%(count)d account(s) moved to %(role)s.")
            % {"count": done, "role": role.label},
            messages.SUCCESS,
        )

    actions = (
        block_selected,
        unblock_selected,
        verify_phones,
        reset_lockouts,
        grant_staff,
        revoke_staff,
        role_customer,
        role_vendor,
        role_rider,
    )

    # ---- one-click detail actions -----------------------------------------
    actions_detail = (
        "block_user",
        "unblock_user",
        "verify_user",
        "reset_user_lockout",
    )

    @unfold_action(
        description=_("Block user"),
        icon="block",
        permissions=["change"],
        variant=ActionVariant.DANGER,
        dialog={
            "title": _("Block user"),
            "description": _(
                "The user can no longer sign in or place orders. The reason is saved "
                "on the account."
            ),
            "form_class": BlockUserForm,
            "form_submit_text": _("Block user"),
        },
    )
    def block_user(self, request, form, object_id):
        user = get_object_or_404(User, pk=object_id)
        if user.pk == request.user.pk:
            self.message_user(request, _("You cannot block yourself."), messages.ERROR)
        elif user.is_superuser:
            self.message_user(
                request, _("Superusers cannot be blocked here."), messages.WARNING
            )
        else:
            user.block(form.cleaned_data.get("reason", ""))
            self.message_user(
                request,
                _("%(name)s is blocked.") % {"name": user.display_name},
                messages.SUCCESS,
            )
        return HttpResponse(headers={"HX-Redirect": self._change_url(user.pk)})

    @unfold_action(
        description=_("Unblock user"),
        icon="lock_open",
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
    )
    def unblock_user(self, request, object_id):
        user = get_object_or_404(User, pk=object_id)
        user.unblock()
        self.message_user(
            request,
            _("%(name)s can sign in again.") % {"name": user.display_name},
            messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url(user.pk))

    @unfold_action(
        description=_("Verify phone"),
        icon="verified_user",
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
    )
    def verify_user(self, request, object_id):
        user = get_object_or_404(User, pk=object_id)
        user.mark_phone_verified()
        self.message_user(
            request,
            _("Phone %(phone)s is now verified.")
            % {"phone": user.local_phone},
            messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url(user.pk))

    @unfold_action(
        description=_("Reset lockout"),
        icon="lock_reset",
        permissions=["change"],
        variant=ActionVariant.WARNING,
    )
    def reset_user_lockout(self, request, object_id):
        user = get_object_or_404(User, pk=object_id)
        user.reset_failed_logins()
        self.message_user(
            request,
            _("Failed logins and lockout were cleared for %(name)s.")
            % {"name": user.display_name},
            messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url(user.pk))

    def _change_url(self, pk):
        return _admin_url(User, "change", pk)


# ---------------------------------------------------------------------------
# SavedAddress
# ---------------------------------------------------------------------------


@admin.register(SavedAddress)
class SavedAddressAdmin(ModelAdmin):
    list_display = (
        "user_link",
        "address_code",
        "label_badge",
        "compound_name",
        "floor",
        "door",
        "is_default",
        "last_used_at",
        "created_at",
    )
    list_display_links = ("address_code",)
    list_filter = (
        ("label", ChoicesDropdownFilter),
        ("is_default", BooleanRadioFilter),
        ("block__compound", RelatedDropdownFilter),
        ("created_at", RangeDateFilter),
    )
    search_fields = (
        "user__phone",
        "user__full_name",
        "block__compound__name",
        "door",
        "note",
    )
    search_help_text = _("Search by customer phone/name, compound, door, or note.")
    ordering = ("-is_default", "-last_used_at", "-created_at")
    list_select_related = ("user", "block__compound")
    list_per_page = 50
    empty_value_display = "—"

    fieldsets = (
        (
            None,
            {"fields": ("user", "label", "block", "floor", "door", "note")},
        ),
        (
            _("Preferences"),
            {"classes": ["tab"], "fields": ("is_default", "last_used_at")},
        ),
        (
            _("Location"),
            {
                "classes": ["tab"],
                "fields": ("address_code", "map_link", "created_at"),
                "description": _(
                    "Map links use the block's latitude/longitude, so they work without any API key."
                ),
            },
        ),
    )
    readonly_fields = ("address_code", "map_link", "last_used_at", "created_at")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user", "block__compound")

    @display(description=_("User"), ordering="user__phone")
    def user_link(self, obj):
        return format_html(
            '<a href="{}" style="color:#059669;font-weight:600">{}</a><br>'
            '<span style="font-size:11px;opacity:.65">{}</span>',
            _admin_url(User, "change", obj.user_id),
            obj.user.display_name,
            obj.user.local_phone,
        )

    @display(description=_("Address code"), ordering="block__number")
    def address_code(self, obj):
        return format_html(
            '<span style="font-family:ui-monospace,monospace;font-weight:600">{}</span>',
            obj.code,
        )

    @display(description=_("Label"), label=ADDRESS_LABEL_COLORS, ordering="label")
    def label_badge(self, obj):
        return (obj.label, obj.get_label_display())

    @display(description=_("Compound"), ordering="block__compound__name")
    def compound_name(self, obj):
        return obj.block.compound.name

    @display(description=_("Map"))
    def map_link(self, obj):
        if not obj or not obj.has_coordinates:
            return _("No coordinates for this block yet.")
        return format_html(
            '<a href="{}" target="_blank" rel="noopener" style="color:#059669;font-weight:600">'
            "Open in Google Maps ↗</a>",
            obj.map_link,
        )

    @admin.action(description=_("Set as default address"), permissions=["change"])
    def make_default(self, request, queryset):
        done = 0
        for address in queryset.select_related("user"):
            address.make_default()
            done += 1
        self.message_user(
            request,
            ngettext(
                "%(count)d address is now the default.",
                "%(count)d addresses are now the default (one per user).",
                done,
            )
            % {"count": done},
            messages.SUCCESS,
        )

    @admin.action(description=_("Mark as recently used"), permissions=["change"])
    def mark_used(self, request, queryset):
        for address in queryset:
            address.mark_used()
        self.message_user(
            request,
            _("Updated last-used time on %(count)d address(es).")
            % {"count": queryset.count()},
            messages.SUCCESS,
        )

    actions = (make_default, mark_used)


# ---------------------------------------------------------------------------
# LoginCode (read-only audit trail)
# ---------------------------------------------------------------------------


@admin.register(LoginCode)
class LoginCodeAdmin(ModelAdmin):
    list_display = (
        "phone",
        "channel_badge",
        "state_badge",
        "attempts",
        "valid_for",
        "created_at",
        "expires_at",
        "used_at",
        "ip_address",
    )
    list_filter = (
        ("channel", ChoicesDropdownFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("phone", "ip_address")
    search_help_text = _("Search by phone number or IP address.")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50
    empty_value_display = "—"

    fieldsets = (
        (None, {"fields": ("phone", "channel", "state", "attempts", "ip_address")}),
        (
            _("Code"),
            {
                "fields": ("code_hash", "created_at", "expires_at", "used_at", "valid_for"),
                "description": _(
                    "Only a keyed hash is stored. The plain code exists solely in the "
                    "SMS/Telegram message."
                ),
            },
        ),
    )
    readonly_fields = (
        "phone",
        "channel",
        "code_hash",
        "created_at",
        "expires_at",
        "used_at",
        "attempts",
        "ip_address",
        "state",
        "valid_for",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        # Codes are secrets and must never be edited by hand.
        return False

    @display(description=_("Channel"), label={"sms": "info", "telegram": "primary"}, ordering="channel")
    def channel_badge(self, obj):
        return (obj.channel, obj.get_channel_display())

    @display(description=_("State"), label=CODE_STATE_COLORS)
    def state_badge(self, obj):
        return self._state(obj)

    def state(self, obj):
        """Plain-text state for the read-only change page."""
        return self._state(obj)[1]

    def _state(self, obj):
        if obj.is_used:
            return ("used", _("Used"))
        if obj.is_expired:
            return ("expired", _("Expired"))
        if obj.attempts_left == 0:
            return ("exhausted", _("Too many attempts"))
        return ("active", _("Active"))

    @display(description=_("Valid for"))
    def valid_for(self, obj):
        if not obj.is_valid:
            return "—"
        return _("%(seconds)ds left") % {"seconds": obj.seconds_left}

    @admin.action(description=_("Delete used codes"), permissions=["delete"])
    def delete_used(self, request, queryset):
        deleted, _details = queryset.filter(used_at__isnull=False).delete()
        self.message_user(
            request,
            ngettext("%(count)d code deleted.", "%(count)d codes deleted.", deleted)
            % {"count": deleted},
            messages.SUCCESS,
        )

    @admin.action(
        description=_("Purge codes older than 2 days"), permissions=["delete"]
    )
    def purge_old(self, request, queryset):
        deleted = queryset.purge_old(days=2)
        self.message_user(
            request,
            ngettext("%(count)d code purged.", "%(count)d codes purged.", deleted)
            % {"count": deleted},
            messages.SUCCESS,
        )

    actions = (delete_used, purge_old)


# ---------------------------------------------------------------------------
# RiderProfile
# ---------------------------------------------------------------------------


@admin.register(RiderProfile)
class RiderProfileAdmin(ModelAdmin):
    list_display = (
        "rider_name",
        "phone_link",
        "vehicle_badge",
        "duty_badge",
        "compound_name",
        "load_display",
        "total_deliveries",
        "rating_display",
        "earnings_per_order",
        "lifetime_earnings_display",
    )
    list_filter = (
        ("is_on_duty", BooleanRadioFilter),
        ("vehicle", ChoicesDropdownFilter),
        ("current_compound", RelatedDropdownFilter),
        ("last_delivery_at", RangeDateTimeFilter),
    )
    search_fields = ("user__phone", "user__full_name", "notes")
    search_help_text = _("Search by rider phone, name, or notes.")
    ordering = ("-is_on_duty", "user__full_name")
    autocomplete_fields = ("user",)
    list_select_related = ("user", "current_compound")
    list_per_page = 50
    empty_value_display = "—"
    save_on_top = True

    fieldsets = (
        (
            None,
            {"fields": ("user", "vehicle", "is_on_duty")},
        ),
        (
            _("Duty"),
            {
                "classes": ["tab"],
                "fields": ("on_duty_since", "current_compound"),
                "description": _(
                    "Use the Go on/off duty actions on this page so on_duty_since stays correct."
                ),
            },
        ),
        (
            _("Capacity & pay"),
            {"classes": ["tab"], "fields": ("max_active_orders", "earnings_per_order")},
        ),
        (
            _("Statistics"),
            {
                "classes": ["tab"],
                "fields": (
                    "total_deliveries",
                    "last_delivery_at",
                    "rating_total",
                    "rating_count",
                    "rating_display",
                    "lifetime_earnings_display",
                    "created_at",
                ),
            },
        ),
        (
            _("Notes"),
            {"classes": ["tab"], "fields": ("notes",)},
        ),
    )
    readonly_fields = (
        "on_duty_since",
        "total_deliveries",
        "last_delivery_at",
        "rating_total",
        "rating_count",
        "rating_display",
        "lifetime_earnings_display",
        "created_at",
    )

    def get_queryset(self, request):
        # `active_count` comes from RiderProfileQuerySet.with_active_count()
        # and keeps the changelist at one query instead of one per rider.
        return super().get_queryset(request).with_active_count()

    # ---- list cells -------------------------------------------------------
    @display(description=_("Rider"), ordering="user__full_name")
    def rider_name(self, obj):
        return format_html(
            '<a href="{}" style="color:#059669;font-weight:600">{}</a>',
            _admin_url(RiderProfile, "change", obj.pk),
            obj.user.display_name,
        )

    @display(description=_("Phone"), ordering="user__phone")
    def phone_link(self, obj):
        return format_html(
            '<a href="tel:{}" style="color:#059669;font-weight:600">{}</a>',
            obj.user.phone,
            obj.user.local_phone,
        )

    @display(description=_("Vehicle"), label=VEHICLE_COLORS, ordering="vehicle")
    def vehicle_badge(self, obj):
        return (obj.vehicle, obj.get_vehicle_display())

    @display(description=_("Duty"), label=DUTY_COLORS, ordering="is_on_duty")
    def duty_badge(self, obj):
        if obj.is_on_duty:
            return ("on_duty", _("On duty"))
        return ("off_duty", _("Off duty"))

    @display(description=_("Compound"), ordering="current_compound__name")
    def compound_name(self, obj):
        return getattr(obj.current_compound, "name", None) or "—"

    @display(description=_("Load"), label=LOAD_COLORS, ordering="active_count")
    def load_display(self, obj):
        active = getattr(obj, "active_count", 0)
        label = f"{active}/{obj.max_active_orders}"
        if active >= obj.max_active_orders:
            return ("full", label)
        if active:
            return ("busy", label)
        return ("free", label)

    @display(description=_("Rating"), ordering="rating_count")
    def rating_display(self, obj):
        if not obj.rating_count:
            return "—"
        return f"{obj.average_rating} ★ ({obj.rating_count})"

    @display(description=_("Lifetime earnings"), formatting="price")
    def lifetime_earnings_display(self, obj):
        return obj.lifetime_earnings

    # ---- bulk actions -----------------------------------------------------
    @admin.action(description=_("Put selected riders on duty"), permissions=["change"])
    def set_on_duty(self, request, queryset):
        done = 0
        for profile in queryset.filter(is_on_duty=False).select_related("user"):
            profile.go_on_duty()
            done += 1
        self.message_user(
            request,
            ngettext(
                "%(count)d rider is on duty.", "%(count)d riders are on duty.", done
            )
            % {"count": done},
            messages.SUCCESS,
        )

    @admin.action(
        description=_("Take selected riders off duty"), permissions=["change"]
    )
    def set_off_duty(self, request, queryset):
        done = 0
        for profile in queryset.filter(is_on_duty=True).select_related("user"):
            profile.go_off_duty()
            done += 1
        self.message_user(
            request,
            ngettext(
                "%(count)d rider is off duty.", "%(count)d riders are off duty.", done
            )
            % {"count": done},
            messages.SUCCESS,
        )

    actions = (set_on_duty, set_off_duty)

    # ---- one-click detail actions -----------------------------------------
    actions_detail = ("duty_on", "duty_off")

    @unfold_action(
        description=_("Go on duty"),
        icon="toggle_on",
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
    )
    def duty_on(self, request, object_id):
        profile = get_object_or_404(RiderProfile, pk=object_id)
        profile.go_on_duty()
        self.message_user(
            request,
            _("%(name)s is now on duty.") % {"name": profile.user.display_name},
            messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url(profile.pk))

    @unfold_action(
        description=_("Go off duty"),
        icon="toggle_off",
        permissions=["change"],
        variant=ActionVariant.WARNING,
    )
    def duty_off(self, request, object_id):
        profile = get_object_or_404(RiderProfile, pk=object_id)
        profile.go_off_duty()
        self.message_user(
            request,
            _("%(name)s is now off duty.") % {"name": profile.user.display_name},
            messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url(profile.pk))

    def _change_url(self, pk):
        return _admin_url(RiderProfile, "change", pk)
