import re

from django import forms
from django.utils.translation import gettext_lazy as _
from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError

from marketplace.models import Block, Compound

from .models import Language, SavedAddress, User, normalize_phone


class BlockSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if getattr(value, "instance", None) is not None:
            option["attrs"]["data-compound"] = value.instance.compound_id
            option["attrs"]["data-floors"] = value.instance.floors
        return option


class AddressForm(forms.ModelForm):
    compound = forms.ModelChoiceField(queryset=Compound.objects.none(), label=_("Delivery compound"))

    class Meta:
        model = SavedAddress
        fields = ("compound", "block", "floor", "door", "label", "note")
        labels = {"block": _("Block"), "floor": _("Floor"), "door": _("Door"), "label": _("Label"), "note": _("Note")}
        widgets = {"block": BlockSelect, "note": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["compound"].queryset = Compound.objects.active()
        self.fields["block"].queryset = Block.objects.active().filter(
            compound__is_active=True,
        ).select_related("compound")
        if self.instance.pk:
            self.initial.setdefault("compound", self.instance.block.compound_id)

    def clean_door(self):
        door = self.cleaned_data["door"].upper()
        if not re.fullmatch(r"[A-Z0-9]+", door):
            raise ValidationError(_("Use letters and numbers only."))
        return door

    def clean(self):
        data = super().clean()
        compound, block, floor = data.get("compound"), data.get("block"), data.get("floor")
        if compound and block and block.compound_id != compound.pk:
            self.add_error("block", _("Choose a building in the selected compound."))
        elif block and floor is not None and floor > block.floors:
            self.add_error("floor", _('This building has floors 0 to %(floors)s.') % {'floors': block.floors})
        return data


class SignupForm(AddressForm):
    full_name = forms.CharField(max_length=120, label=_("Full name"), widget=forms.TextInput(attrs={"autocomplete": "name"}))
    phone = forms.CharField(max_length=40, label=_("Phone"), widget=forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel"}))
    language = forms.ChoiceField(choices=Language.choices, initial=Language.ENGLISH, label=_("Language"))

    field_order = ("full_name", "phone", "language", "compound", "block", "floor", "door", "label", "note")

    def clean_phone(self):
        phone = normalize_phone(self.cleaned_data["phone"])
        if User.objects.get_by_phone(phone):
            raise ValidationError(_("Use sign in if you already have an account."))
        return phone


class NewPasswordForm(forms.Form):
    password = forms.CharField(strip=False, max_length=256, label=_("Password"), widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    confirm_password = forms.CharField(
        strip=False, max_length=256, label=_("Confirm password"),
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean_confirm_password(self):
        password = self.cleaned_data.get("password")
        confirmation = self.cleaned_data["confirm_password"]
        if password is not None and password != confirmation:
            raise ValidationError(_("The passwords must match."))
        return confirmation


class PasswordChangeForm(NewPasswordForm):
    old_password = forms.CharField(
        strip=False, max_length=256, label=_("Current password"),
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    field_order = ("old_password", "password", "confirm_password")


class CodePasswordForm(NewPasswordForm):
    code = forms.RegexField(
        r"^[0-9]{6}\Z", max_length=6, label=_("Verification code"),
        error_messages={"invalid": _("Enter the six-digit code.")},
        widget=forms.TextInput(attrs={"autocomplete": "one-time-code", "inputmode": "numeric"}),
    )
    field_order = ("code", "password", "confirm_password")


class SignupVerificationForm(CodePasswordForm):
    def __init__(self, *args, pending, **kwargs):
        super().__init__(*args, **kwargs)
        self.candidate = User(phone=pending["phone"], full_name=pending["full_name"])

    def clean_password(self):
        password = self.cleaned_data["password"]
        password_validation.validate_password(password, self.candidate)
        return password


class RecoveryPhoneForm(forms.Form):
    phone = forms.CharField(max_length=40, label=_("Phone"), widget=forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel"}))

    def clean_phone(self):
        return normalize_phone(self.cleaned_data["phone"])


class ProfileForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ("full_name", "email", "language")
        labels = {"full_name": _("Full name"), "email": _("Email"), "language": _("Language")}
        widgets = {
            "full_name": forms.TextInput(attrs={"autocomplete": "name"}),
            "email": forms.EmailInput(attrs={"autocomplete": "email"}),
        }
