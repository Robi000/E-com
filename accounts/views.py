"""deliverTULU accounts: one HTML page, JSON actions, no DRF.
Manual SMS verification: Telegram sends the operator a code and SMS text.
"""
import json
import re
from datetime import timedelta
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as session_login, logout as session_logout
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import JsonResponse, Http404
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import get_language, gettext_lazy as _, override
from urllib.request import Request, urlopen
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .forms import CodePasswordForm, PasswordChangeForm, ProfileForm, RecoveryPhoneForm, SignupForm, SignupVerificationForm
from .models import User, Role, Language, SavedAddress, LoginCode, CodeRateLimited, AccountLocked, normalize_phone
from marketplace.models import Block, Compound


class VerificationUnavailable(Exception):
    pass


def ok(data=None, status=200):
    return JsonResponse({'success': True, 'data': data}, status=status)


def error(message, status=400, code='invalid_request', **extra):
    return JsonResponse({'success': False, 'error': {'code': code, 'message': message, **extra}}, status=status)


def account_available(user):
    return user.is_active and (user.role != Role.CUSTOMER or user.is_phone_verified)


def web_account(view):
    @login_required(login_url='accounts:auth')
    @never_cache
    @wraps(view)
    def checked(request, *args, **kwargs):
        if not account_available(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)
    return checked


def api(*methods, auth=True, rider=False):
    def decorate(fn):
        @never_cache
        @csrf_protect
        @wraps(fn)
        def wrapper(request, *args, **kwargs):
            if request.method not in methods:
                response = error(_('Method not allowed.'), 405, 'method_not_allowed')
                response['Allow'] = ', '.join(methods)
                return response
            if auth and not request.user.is_authenticated:
                return error(_('Sign in first.'), 401, 'authentication_required')
            if request.user.is_authenticated and not account_available(request.user):
                return error(_('Account unavailable.'), 403, 'forbidden')
            if rider and request.user.role != Role.RIDER:
                return error(_('Rider access required.'), 403, 'forbidden')
            try:
                return fn(request, *args, **kwargs)
            except ValidationError as exc:
                return error(_('Please check your input.'), fields=exc.message_dict if hasattr(exc, 'message_dict') else {'__all__': exc.messages})
            except (Http404, SavedAddress.DoesNotExist, Block.DoesNotExist, Compound.DoesNotExist):
                return error(_('Not found.'), 404, 'not_found')
            except PermissionDenied:
                return error(_('Permission denied.'), 403, 'forbidden')
            except IntegrityError:
                return error(_('Conflicting record. Refresh and try again.'), 409, 'conflict')
            except VerificationUnavailable:
                return error(_('Verification service unavailable. Try again shortly.'), 503, 'otp_unavailable')
            except (CodeRateLimited, AccountLocked) as exc:
                response = error(_('Try again later.'), 429, 'rate_limited', retry_after=exc.retry_after)
                response['Retry-After'] = str(exc.retry_after)
                return response
        return wrapper
    return decorate


def body(request):
    if request.content_type != 'application/json':
        raise ValidationError(_('Send application/json.'))
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        raise ValidationError(_('Invalid JSON.'))
    if not isinstance(data, dict):
        raise ValidationError(_('Expected a JSON object.'))
    return data


def text(data, key, max_length, required=False, strip=True):
    value = data.get(key, '')
    if not isinstance(value, str):
        raise ValidationError({key: _('Expected text.')})
    value = value.strip() if strip else value
    if len(value) > max_length or (required and not value):
        raise ValidationError({key: _('Enter valid text (maximum %(max_length)s characters).') % {'max_length': max_length}})
    return value


def integer(data, key, minimum=1, maximum=2147483647):
    value = data.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError({key: _('Invalid integer.')})
    return value


def boolean(data, key, default=False):
    value = data.get(key, default)
    if type(value) is not bool:
        raise ValidationError({key: _('Expected true or false.')})
    return value


def destination(user):
    # Route names can be changed through settings without editing this file.
    defaults = {Role.CUSTOMER: '/shop/', Role.VENDOR: '/vendor/', Role.RIDER: '/rider/', Role.ADMIN: '/admin/'}
    return getattr(settings, 'ACCOUNTS_ROLE_DESTINATIONS', {}).get(user.role, defaults.get(user.role, '/shop/'))


def address_data(a):
    if a is None:
        return None
    return {'id': a.pk, 'label': a.label, 'label_display': a.get_label_display(), 'block_id': a.block_id,
            'compound_id': a.block.compound_id, 'compound': a.block.compound.name, 'block': a.block.number,
            'floor': a.floor, 'door': a.door, 'note': a.note, 'code': a.code, 'readable': a.readable,
            'is_default': a.is_default, 'map_url': a.map_link, 'directions_url': a.directions_link}


def user_data(u):
    return {'id': u.pk, 'name': u.display_name, 'full_name': u.full_name, 'phone': u.phone,
            'email': u.email, 'role': u.role, 'language': u.language, 'phone_verified': u.is_phone_verified,
            'has_password': u.has_password, 'has_telegram': u.has_telegram, 'notify_telegram': u.notify_telegram,
            'default_address': address_data(u.default_address), 'redirect': destination(u)}


def establish(request, user):
    if not account_available(user):
        return error(_('Phone verification required.'), 403, 'verification_required')
    sign_in(request, user)
    return ok(user_data(user))


def sign_in(request, user):
    backend = getattr(settings, 'ACCOUNTS_SESSION_BACKEND', 'django.contrib.auth.backends.ModelBackend')
    session_login(request, user, backend=backend)


def safe_next_url(request):
    value = request.POST.get("next") or request.GET.get("next", "")
    if url_has_allowed_host_and_scheme(value, {request.get_host()}, require_https=request.is_secure()):
        return value
    return ""


def auth_redirect(route, next_url):
    return redirect(reverse(route, query={"next": next_url} if next_url else None))


class PhoneLoginForm(forms.Form):
    phone = forms.CharField(max_length=40, label=_('Phone'), widget=forms.TextInput(attrs={'autocomplete': 'username', 'inputmode': 'tel'}))
    password = forms.CharField(strip=False, max_length=256, label=_('Password'), widget=forms.PasswordInput(attrs={'autocomplete': 'current-password'}))


@never_cache
@ensure_csrf_cookie
@csrf_protect
def auth_page(request):
    if request.method not in ('GET', 'POST'):
        return error(_('Method not allowed.'), 405)
    next_url = safe_next_url(request)
    if request.user.is_authenticated:
        if account_available(request.user):
            return redirect(next_url or destination(request.user))
        session_logout(request)
    form = PhoneLoginForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            user = User.objects.login_with_password(
                normalize_phone(form.cleaned_data['phone']), form.cleaned_data['password'],
            )
        except (ValidationError, AccountLocked):
            user = None
        if user is not None and account_available(user):
            sign_in(request, user)
            return redirect(next_url or destination(user))
        form.add_error(None, _('Sign-in failed. Check your phone number and password.'))
    return render(request, 'pages/auth.html', {'form': form, 'next': next_url})


@web_account
@csrf_protect
def sign_out_page(request):
    if request.method != 'POST':
        return error(_('Method not allowed.'), 405)
    session_logout(request)
    return redirect('marketplace:shops')


@api('POST', auth=False)
def login(request):
    d = body(request)
    phone = normalize_phone(text(d, 'phone', 40, True))
    password = text(d, 'password', 256, True, strip=False)
    user = User.objects.login_with_password(phone, password)
    if user is None:
        return error(_('Invalid phone or password.'), 401, 'invalid_credentials')
    return establish(request, user)


# ---- Manual SMS verification ---------------------------------------------

def send_operator_message(phone, code, purpose, name='', address=''):
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '')
    chat = getattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '')
    if not token or not chat:
        raise RuntimeError('Telegram configuration missing.')
    purpose_label = {'registration': _('registration'), 'password_reset': _('password reset'), 'login': _('sign-in')}
    sms = _('Your deliverTULU %(purpose)s verification code is %(code)s. It expires in 15 minutes. Do not share it.') % {
        'purpose': purpose_label[purpose], 'code': code,
    }
    message = (f'deliverTULU | {purpose.upper()} REQUEST\n'
               f'Phone: {phone}\nName: {name or "-"}\n'
               f'Address: {address or "-"}\nCode: {code}\n\nSMS TO SEND:\n{sms}')
    payload = {'chat_id': chat, 'text': message, 'protect_content': True,
               'reply_markup': {'inline_keyboard': [[
                   {'text': 'Copy phone', 'copy_text': {'text': phone}},
                   {'text': 'Copy SMS', 'copy_text': {'text': sms}},
               ]]}}
    req = Request(f'https://api.telegram.org/bot{token}/sendMessage',
                  data=json.dumps(payload).encode('utf-8'),
                  headers={'Content-Type': 'application/json'}, method='POST')
    with urlopen(req, timeout=10) as response:
        if not json.loads(response.read()).get('ok'):
            raise RuntimeError('Telegram delivery failed.')


def issue_manual(request, phone, purpose, details):
    # Shared Redis cache is recommended for multi-worker deployments.
    if not cache.add('accounts:otp:issue:' + phone, 1, timeout=60):
        raise CodeRateLimited(60)
    ip = request.META.get('REMOTE_ADDR', 'unknown')
    ip_key = 'accounts:otp:ip:' + ip
    cache.add(ip_key, 0, timeout=3600)
    try:
        count = cache.incr(ip_key)
    except ValueError:
        cache.add(ip_key, 1, timeout=3600)
        count = 1
    if count > 20:
        raise CodeRateLimited(3600)
    with transaction.atomic():
        obj, code = LoginCode.issue(phone, channel=LoginCode.Channel.SMS)
        obj.expires_at = timezone.now() + timedelta(minutes=15)
        obj.save(update_fields=['expires_at'])
    try:
        if settings.DEBUG and settings.ACCOUNTS_DEV_CONSOLE_CODES and ip in ('127.0.0.1', '::1'):
            print(f'deliverTULU local {purpose} code for …{phone[-4:]}: {code}', flush=True)
        else:
            with override(details.get('language') or get_language()):
                send_operator_message(phone, code, purpose, details.get('full_name', ''), details.get('address_code', ''))
    except (OSError, RuntimeError, ValueError) as exc:
        LoginCode.objects.filter(pk=obj.pk).update(expires_at=timezone.now())
        cache.delete('accounts:otp:issue:' + phone)
        raise VerificationUnavailable from exc
    request.session['pending_verification'] = {**details, 'phone': phone, 'purpose': purpose, 'code_id': obj.pk}


def issue_response(request, phone, purpose, details):
    issue_manual(request, phone, purpose, details)
    return ok({'message': 'Request received. Your code will be sent by SMS.',
               'expires_in': 900, 'resend_after': 60, 'phone': phone})


def pending_code(request, data, purpose):
    pending = request.session.get('pending_verification') or {}
    phone = normalize_phone(text(data, 'phone', 40, True))
    code = text(data, 'code', 6, True)
    if not re.fullmatch(r'[0-9]{6}', code):
        raise ValidationError({'code': _('Enter six digits.')})
    if pending.get('phone') != phone or pending.get('purpose') != purpose:
        raise ValidationError(_('Request a new verification code first.'))
    return pending, code


def consume_exact_code(pending, code):
    # Bind to the exact issued record, not the newest code for this phone.
    # Call inside transaction.atomic. Returning False commits failed attempts.
    otp = LoginCode.objects.select_for_update().filter(pk=pending['code_id'], phone=pending['phone']).first()
    if otp is None or not otp.is_valid:
        return False
    if not otp.matches(code):
        otp.attempts += 1
        otp.save(update_fields=['attempts'])
        return False
    otp.used_at = timezone.now()
    otp.save(update_fields=['used_at'])
    return True


@transaction.atomic
def verified_registration(pending, code, password=None):
    """Create the verified account and its first address in one transaction."""
    block, floor, door, label, note = address_fields(pending)
    if User.objects.get_by_phone(pending['phone']):
        raise ValidationError(_('Use sign in if you already have an account.'))
    if not consume_exact_code(pending, code):
        return None
    user = User.objects.create_user(
        pending['phone'], password=password, full_name=pending['full_name'],
        language=pending['language'], role=Role.CUSTOMER,
        is_active=True, is_phone_verified=True,
    )
    user.add_address(block, floor, door, label=label, note=note, make_default=True)
    user.record_login()
    return user


@never_cache
@require_http_methods(['GET', 'POST'])
def signup(request):
    next_url = safe_next_url(request)
    if request.user.is_authenticated:
        return redirect(destination(request.user))
    form = SignupForm(request.POST if request.method == 'POST' else None, initial={
        "compound": request.session.get("delivery_compound"),
        "language": request.LANGUAGE_CODE,
    })
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        block = data['block']
        try:
            issue_manual(request, data['phone'], 'registration', {
                'full_name': data['full_name'], 'language': data['language'],
                'block_id': block.pk, 'floor': data['floor'], 'door': data['door'],
                'label': data['label'], 'note': data['note'],
                'address_code': block.address_code(data['floor'], data['door']),
            })
        except CodeRateLimited:
            form.add_error('phone', _('Please wait before requesting another code.'))
        except VerificationUnavailable:
            form.add_error(None, _('We could not send a verification code. Try again shortly.'))
        else:
            return auth_redirect('accounts:signup_verify', next_url)
    return render(request, 'pages/signup.html', {'form': form, 'next': next_url})


@never_cache
@require_http_methods(['GET', 'POST'])
def signup_verify(request):
    next_url = safe_next_url(request)
    if request.user.is_authenticated:
        return redirect(destination(request.user))
    pending = request.session.get('pending_verification', {})
    if pending.get('purpose') != 'registration':
        return auth_redirect('accounts:signup', next_url)
    form = SignupVerificationForm(request.POST if request.method == 'POST' else None, pending=pending)
    if request.method == 'POST' and form.is_valid():
        try:
            user = verified_registration(pending, form.cleaned_data['code'], form.cleaned_data['password'])
        except (Block.DoesNotExist, ValidationError, IntegrityError):
            form.add_error(None, _('This registration could not be completed. Check your address or sign in.'))
        else:
            if user is not None:
                request.session.pop('pending_verification', None)
                sign_in(request, user)
                return redirect(next_url or reverse('marketplace:shops'))
            form.add_error('code', _('Invalid or expired code. Request another if needed.'))
    return render(request, 'pages/signup_verify.html', {'form': form, 'phone': pending['phone'], 'next': next_url})


@never_cache
@require_POST
def signup_resend(request):
    next_url = safe_next_url(request)
    if request.user.is_authenticated:
        return redirect(destination(request.user))
    pending = request.session.get('pending_verification', {})
    if pending.get('purpose') != 'registration':
        return auth_redirect('accounts:signup', next_url)
    return resend_verification(request, pending, 'accounts:signup_verify', next_url)


def resend_verification(request, pending, verify_route, next_url):
    try:
        issue_manual(request, pending['phone'], pending['purpose'], pending)
    except CodeRateLimited:
        messages.error(request, _('Please wait before requesting another code.'))
    except VerificationUnavailable:
        messages.error(request, _('We could not send another code. Try again shortly.'))
    else:
        messages.success(request, _('A new verification code was requested.'))
    return auth_redirect(verify_route, next_url)


@api('POST', auth=False)
def request_registration(request):
    if request.user.is_authenticated:
        return error(_('Already signed in.'), 409)
    d = body(request)
    phone = normalize_phone(text(d, 'phone', 40, True))
    if User.objects.get_by_phone(phone):
        return error(_('Use sign in or contact support.'), 409, 'registration_unavailable')
    block, floor, door, label, note = address_fields(d)
    language = text(d, 'language', 2) or Language.AMHARIC
    if language not in Language.values:
        raise ValidationError({'language': _('Invalid language.')})
    return issue_response(request, phone, 'registration', {
        'full_name': text(d, 'full_name', 120), 'language': language,
        'block_id': block.pk, 'floor': floor, 'door': door, 'label': label,
        'note': note, 'address_code': block.address_code(floor, door),
    })


@api('POST', auth=False)
def verify_registration(request):
    if request.user.is_authenticated:
        return error(_('Already signed in.'), 409)
    pending, code = pending_code(request, body(request), 'registration')
    if User.objects.get_by_phone(pending['phone']):
        return error(_('Use sign in or contact support.'), 409)
    user = verified_registration(pending, code)
    if user is None:
        return error(_('Invalid or expired code.'), 400, 'invalid_code')
    request.session.pop('pending_verification', None)
    return establish(request, user)


@api('POST', auth=False)
def request_otp(request):
    if request.user.is_authenticated:
        return error(_('Already signed in.'), 409)
    d = body(request)
    phone = normalize_phone(text(d, 'phone', 40, True))
    purpose = text(d, 'purpose', 20) or 'login'
    if purpose not in ('login', 'password_reset'):
        raise ValidationError({'purpose': _('Invalid purpose.')})
    # Manual public OTP is customer-only; staff, vendors and riders use passwords.
    user = verification_customers().filter(phone=phone).first()
    if user is None:
        return error(_('Verification unavailable. Register or contact support.'), 400)
    return issue_response(request, phone, purpose, {'full_name': user.full_name})


def verification_customers():
    return User.objects.filter(is_active=True, role=Role.CUSTOMER, is_staff=False, is_superuser=False)


def existing_customer(pending):
    return verification_customers().select_for_update().filter(phone=pending['phone']).first()


@api('POST', auth=False)
def verify_otp(request):
    if request.user.is_authenticated:
        return error(_('Already signed in.'), 409)
    pending, code = pending_code(request, body(request), 'login')
    with transaction.atomic():
        user = existing_customer(pending)
        if user is None or not consume_exact_code(pending, code):
            return error(_('Invalid or expired code.'), 400, 'invalid_code')
        user.mark_phone_verified()
        user.record_login()
    request.session.pop('pending_verification', None)
    return establish(request, user)


def complete_password_reset(request, pending, code, password):
    with transaction.atomic():
        user = existing_customer(pending)
        if user is None:
            return None
        validate_password(password, user)
        if not consume_exact_code(pending, code):
            return None
        user.set_new_password(password)
        user.mark_phone_verified()
    request.session.pop('pending_verification', None)
    return user


@api('POST', auth=False)
def reset_password(request):
    if request.user.is_authenticated:
        return error(_('Already signed in.'), 409)
    d = body(request)
    pending, code = pending_code(request, d, 'password_reset')
    password = text(d, 'new_password', 256, True, strip=False)
    if not complete_password_reset(request, pending, code, password):
        return error(_('Invalid or expired code.'), 400, 'invalid_code')
    return ok({'message': 'Password changed. Sign in again.'})


def can_recover(request):
    user = request.user
    return not user.is_authenticated or (
        user.is_active and user.is_customer and not user.is_staff and not user.is_superuser
    )


def recovery_details(request):
    pending = request.session.get('pending_verification', {})
    if pending.get('purpose') == 'password_reset' and (
        not request.user.is_authenticated or pending.get('phone') == request.user.phone
    ):
        return pending
    return {}


@never_cache
@require_http_methods(['GET', 'POST'])
def recovery(request):
    if not can_recover(request):
        raise PermissionDenied
    next_url = safe_next_url(request)
    form = RecoveryPhoneForm(request.POST if request.method == 'POST' else None)
    if request.user.is_authenticated:
        form.initial['phone'] = request.user.phone
        form.fields['phone'].disabled = True
    if request.method == 'POST' and form.is_valid():
        customer = verification_customers().filter(phone=form.cleaned_data['phone']).first()
        if customer is None:
            form.add_error('phone', _('Password recovery is unavailable. Check the number or contact support.'))
        else:
            try:
                issue_manual(request, customer.phone, 'password_reset', {'full_name': customer.full_name})
            except CodeRateLimited:
                form.add_error('phone', _('Please wait before requesting another code.'))
            except VerificationUnavailable:
                form.add_error(None, _('We could not send a verification code. Try again shortly.'))
            else:
                return auth_redirect('accounts:recovery_verify', next_url)
    return render(request, 'pages/recovery.html', {'form': form, 'next': next_url})


@never_cache
@require_http_methods(['GET', 'POST'])
def recovery_verify(request):
    if not can_recover(request):
        raise PermissionDenied
    next_url = safe_next_url(request)
    pending = recovery_details(request)
    if not pending:
        return auth_redirect('accounts:recovery', next_url)
    form = CodePasswordForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            customer = complete_password_reset(request, pending, form.cleaned_data['code'], form.cleaned_data['password'])
        except ValidationError as exc:
            form.add_error('password', exc)
        else:
            if customer is None:
                form.add_error('code', _('Invalid or expired code. Request another if needed.'))
            elif request.user.is_authenticated:
                update_session_auth_hash(request, customer)
                messages.success(request, _('Password updated.'))
                return redirect(next_url or 'accounts:account')
            else:
                messages.success(request, _('Password updated. Sign in to continue.'))
                return auth_redirect('accounts:auth', next_url)
    return render(request, 'pages/recovery_verify.html', {'form': form, 'next': next_url, 'phone': pending['phone']})


@never_cache
@require_POST
def recovery_resend(request):
    if not can_recover(request):
        raise PermissionDenied
    next_url = safe_next_url(request)
    pending = recovery_details(request)
    if not pending or not verification_customers().filter(phone=pending['phone']).exists():
        return auth_redirect('accounts:recovery', next_url)
    return resend_verification(request, pending, 'accounts:recovery_verify', next_url)


@api('GET', auth=False)
def registration_locations(request):
    # Public minimal data for the address selector before authentication.
    compounds = Compound.objects.active().prefetch_related('blocks')
    return ok([{'id': c.pk, 'name': c.name, 'title': c.title,
                'address': c.address, 'has_gps': c.has_coordinates, 'map_url': c.map_link,
                'latitude': c.coordinates[0] if c.has_coordinates else None,
                'longitude': c.coordinates[1] if c.has_coordinates else None,
                'blocks': [{'id': b.pk, 'number': b.number, 'floors': b.floor_choices()}
                           for b in c.blocks.all() if b.is_active]}
               for c in compounds])


@api('POST')
def logout(request):
    session_logout(request)
    return ok({'redirect': reverse('accounts:auth')})


@api('GET', 'PATCH')
def me(request):
    u = request.user
    if request.method == 'PATCH':
        d = body(request)
        allowed = {'full_name', 'email', 'language', 'notify_telegram'}
        if set(d) - allowed:
            raise ValidationError(_('Unsupported account field.'))
        with transaction.atomic():
            u = User.objects.select_for_update().get(pk=u.pk)
            fields = []
            if 'full_name' in d:
                u.full_name = text(d, 'full_name', 120); fields.append('full_name')
            if 'email' in d:
                u.email = forms.EmailField(required=False, max_length=254).clean(text(d, 'email', 254)); fields.append('email')
            if 'notify_telegram' in d:
                u.notify_telegram = boolean(d, 'notify_telegram'); fields.append('notify_telegram')
            if 'language' in d:
                lang = text(d, 'language', 2, True)
                if lang not in Language.values:
                    raise ValidationError({'language': _('Invalid language.')})
                u.set_language(lang)
            if fields:
                u.save(update_fields=fields)
    return ok(user_data(u))


@api('POST')
def change_password(request):
    d = body(request)
    if not request.user.has_password:
        # Passwordless accounts must prove phone possession through OTP reset.
        return error(_('Use verification code to set your password.'), 403, 'verification_required')
    change_current_password(request, text(d, 'old_password', 256, True, False), text(d, 'new_password', 256, True, False))
    return ok({'message': 'Password changed.'})


def change_current_password(request, old_password, new_password):
    request.user.change_password(old_password, new_password)
    update_session_auth_hash(request, request.user)


def can_unlink_telegram(user):
    return user.has_password or settings.ACCOUNTS_SMS_ENABLED


@api('POST')
def unlink_telegram(request):
    # Keep at least one usable login path; OTP delivery must be configured if no password.
    if not can_unlink_telegram(request.user):
        return error(_('Set a password or enable SMS before disconnecting Telegram.'), 409, 'login_required')
    request.user.unlink_telegram()
    return ok(user_data(request.user))


@web_account
@require_GET
def account_page(request):
    return render(request, 'pages/account.html', {'can_recover': can_recover(request)})


@web_account
@require_http_methods(['GET', 'POST'])
def profile_page(request):
    form = ProfileForm(request.POST if request.method == 'POST' else None, instance=request.user)
    if request.method == 'POST' and form.is_valid():
        form.instance.save(update_fields=ProfileForm.Meta.fields)
        messages.success(request, _('Profile updated.'))
        response = redirect('accounts:account')
        response.set_cookie(settings.LANGUAGE_COOKIE_NAME, form.cleaned_data['language'], samesite='Lax', secure=request.is_secure())
        return response
    return render(request, 'pages/profile.html', {'form': form})


@web_account
@require_http_methods(['GET', 'POST'])
def password_page(request):
    if not request.user.has_password:
        return redirect('accounts:recovery' if can_recover(request) else 'accounts:account')
    form = PasswordChangeForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            change_current_password(request, form.cleaned_data['old_password'], form.cleaned_data['password'])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _('Password updated.'))
            return redirect('accounts:account')
    return render(request, 'pages/password.html', {'form': form})


@web_account
@require_POST
def telegram_page(request):
    if request.user.has_telegram:
        if can_unlink_telegram(request.user):
            request.user.unlink_telegram()
            messages.success(request, _('Telegram disconnected.'))
        else:
            messages.error(request, _('Set a password before disconnecting Telegram.'))
    return redirect('accounts:account')


def owned_address(user, pk):
    return SavedAddress.objects.select_related('block__compound').get(user=user, pk=pk)


def address_fields(d, existing=None):
    block_id = integer(d, 'block_id') if 'block_id' in d or existing is None else existing.block_id
    block = Block.objects.select_related('compound').get(pk=block_id, is_active=True, compound__is_active=True)
    floor = integer(d, 'floor', 0, 30) if 'floor' in d or existing is None else existing.floor
    door = text(d, 'door', 10, True).upper() if 'door' in d or existing is None else existing.door
    label = text(d, 'label', 10, True) if 'label' in d else (existing.label if existing else SavedAddress.Label.HOME)
    note = text(d, 'note', 200) if 'note' in d else (existing.note if existing else '')
    if not re.fullmatch(r'[A-Z0-9]+', door):
        raise ValidationError({'door': _('Use letters and numbers only.')})
    if label not in SavedAddress.Label.values:
        raise ValidationError({'label': _('Invalid address label.')})
    block.validate_address(floor, door)
    return block, floor, door, label, note


@api('GET', 'POST')
def addresses(request):
    u = request.user
    if request.method == 'GET':
        return ok([address_data(a) for a in u.addresses.select_related('block__compound')])
    d = body(request)
    block, floor, door, label, note = address_fields(d)
    with transaction.atomic():
        u = User.objects.select_for_update().get(pk=u.pk)
        a = u.add_address(block, floor, door, label=label, note=note, make_default=boolean(d, 'is_default'))
        a.refresh_from_db()
    return ok(address_data(a), 201)


@api('PATCH', 'DELETE')
def address_detail(request, pk):
    with transaction.atomic():
        u = User.objects.select_for_update().get(pk=request.user.pk)
        a = owned_address(u, pk)
        if request.method == 'DELETE':
            a.delete()
            return ok({'deleted': True, 'default_address': address_data(u.default_address)})
        d = body(request)
        a.block, a.floor, a.door, a.label, a.note = address_fields(d, a)
        a.full_clean()
        a.save()
        if boolean(d, 'is_default'):
            a.make_default()
        return ok(address_data(a))


@api('POST')
def default_address(request, pk):
    with transaction.atomic():
        u = User.objects.select_for_update().get(pk=request.user.pk)
        a = owned_address(u, pk)
        if not a.block.is_active or not a.block.compound.is_active:
            raise ValidationError(_('This address is not currently served.'))
        a.make_default()
    return ok(address_data(a))


def rider_data(profile):
    return {**profile.summary(), 'id': profile.pk, 'current_compound_id': profile.current_compound_id,
            'vehicle_code': profile.vehicle, 'max_active_orders': profile.max_active_orders,
            'earnings_per_order': str(profile.earnings_per_order), 'available': profile.is_available}


@api('GET', rider=True)
def rider_me(request):
    return ok(rider_data(request.user.get_rider_profile()))


@api('POST', rider=True)
def rider_duty(request):
    d = body(request)
    on = boolean(d, 'on_duty')
    if 'on_duty' not in d:
        raise ValidationError({'on_duty': _('Required.')})
    compound = Compound.objects.get(pk=integer(d, 'compound_id'), is_active=True) if 'compound_id' in d else None
    p = request.user.get_rider_profile().set_duty(on, compound)
    return ok(rider_data(p))


@api('POST', rider=True)
def rider_location(request):
    d = body(request)
    p = request.user.get_rider_profile()
    p.move_to(Compound.objects.get(pk=integer(d, 'compound_id'), is_active=True))
    return ok(rider_data(p))
