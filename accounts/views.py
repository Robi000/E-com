"""deliverTULU accounts: one HTML page, JSON actions, no DRF.
Manual SMS verification: Telegram sends the operator a code and SMS text.
"""
import json
import re
from datetime import timedelta
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib.auth import login as session_login, logout as session_logout
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import JsonResponse, Http404
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from urllib.request import Request, urlopen
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie

from .models import User, Role, Language, SavedAddress, LoginCode, CodeRateLimited, AccountLocked, normalize_phone
from marketplace.models import Block, Compound


def ok(data=None, status=200):
    return JsonResponse({'success': True, 'data': data}, status=status)


def error(message, status=400, code='invalid_request', **extra):
    return JsonResponse({'success': False, 'error': {'code': code, 'message': message, **extra}}, status=status)


def api(*methods, auth=True, rider=False):
    def decorate(fn):
        @never_cache
        @csrf_protect
        @wraps(fn)
        def wrapper(request, *args, **kwargs):
            if request.method not in methods:
                response = error('Method not allowed.', 405, 'method_not_allowed')
                response['Allow'] = ', '.join(methods)
                return response
            if auth and not request.user.is_authenticated:
                return error('Sign in first.', 401, 'authentication_required')
            if request.user.is_authenticated and (not request.user.is_active or (request.user.role == Role.CUSTOMER and not request.user.is_phone_verified)):
                return error('Account unavailable.', 403, 'forbidden')
            if rider and request.user.role != Role.RIDER:
                return error('Rider access required.', 403, 'forbidden')
            try:
                return fn(request, *args, **kwargs)
            except ValidationError as exc:
                return error('Please check your input.', fields=exc.message_dict if hasattr(exc, 'message_dict') else {'__all__': exc.messages})
            except (Http404, SavedAddress.DoesNotExist, Block.DoesNotExist, Compound.DoesNotExist):
                return error('Not found.', 404, 'not_found')
            except PermissionDenied:
                return error('Permission denied.', 403, 'forbidden')
            except IntegrityError:
                return error('Conflicting record. Refresh and try again.', 409, 'conflict')
            except (CodeRateLimited, AccountLocked) as exc:
                response = error('Try again later.', 429, 'rate_limited', retry_after=exc.retry_after)
                response['Retry-After'] = str(exc.retry_after)
                return response
        return wrapper
    return decorate


def body(request):
    if request.content_type != 'application/json':
        raise ValidationError('Send application/json.')
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        raise ValidationError('Invalid JSON.')
    if not isinstance(data, dict):
        raise ValidationError('Expected a JSON object.')
    return data


def text(data, key, max_length, required=False, strip=True):
    value = data.get(key, '')
    if not isinstance(value, str):
        raise ValidationError({key: 'Expected text.'})
    value = value.strip() if strip else value
    if len(value) > max_length or (required and not value):
        raise ValidationError({key: f'Enter valid text (maximum {max_length} characters).'})
    return value


def integer(data, key, minimum=1, maximum=2147483647):
    value = data.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError({key: 'Invalid integer.'})
    return value


def boolean(data, key, default=False):
    value = data.get(key, default)
    if type(value) is not bool:
        raise ValidationError({key: 'Expected true or false.'})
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
    if not user.is_active or (user.role == Role.CUSTOMER and not user.is_phone_verified):
        return error('Phone verification required.', 403, 'verification_required')
    backend = getattr(settings, 'ACCOUNTS_SESSION_BACKEND', 'django.contrib.auth.backends.ModelBackend')
    session_login(request, user, backend=backend)
    return ok(user_data(user))


@never_cache
@ensure_csrf_cookie
def auth_page(request):
    if request.method != 'GET':
        return error('Method not allowed.', 405)
    if request.user.is_authenticated:
        if request.user.is_active and (request.user.role != Role.CUSTOMER or request.user.is_phone_verified):
            return redirect(destination(request.user))
        session_logout(request)
    return render(request, 'pages/auth.html', {'languages': Language.choices})


@api('POST', auth=False)
def login(request):
    from .models import normalize_phone
    d = body(request)
    phone = normalize_phone(text(d, 'phone', 40, True))
    password = text(d, 'password', 256, True, strip=False)
    user = User.objects.login_with_password(phone, password)
    if user is None:
        return error('Invalid phone or password.', 401, 'invalid_credentials')
    return establish(request, user)


# ---- Manual SMS verification ---------------------------------------------

def send_operator_message(phone, code, purpose, name='', address=''):
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '')
    chat = getattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '')
    if not token or not chat:
        raise RuntimeError('Telegram configuration missing.')
    sms = (f'deliverTULU: Your {purpose} verification code is {code}. '
           'It expires in 15 minutes. Do not share it.')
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
        return error('Please wait before requesting another code.', 429, 'rate_limited')
    ip = request.META.get('REMOTE_ADDR', 'unknown')
    ip_key = 'accounts:otp:ip:' + ip
    cache.add(ip_key, 0, timeout=3600)
    try:
        count = cache.incr(ip_key)
    except ValueError:
        cache.add(ip_key, 1, timeout=3600)
        count = 1
    if count > 20:
        return error('Too many requests. Try later.', 429, 'rate_limited')
    obj, code = LoginCode.issue(phone, channel=LoginCode.Channel.SMS)
    # Extend validity for the manual operator workflow, without a migration.
    obj.expires_at = timezone.now() + timedelta(minutes=15)
    obj.save(update_fields=['expires_at'])
    try:
        send_operator_message(phone, code, purpose, details.get('full_name', ''), details.get('address_code', ''))
    except Exception:
        LoginCode.objects.filter(pk=obj.pk).update(expires_at=timezone.now())
        return error('Verification service unavailable. Try again shortly.', 503, 'otp_unavailable')
    request.session['pending_verification'] = {**details, 'phone': phone, 'purpose': purpose, 'code_id': obj.pk}
    return ok({'message': 'Request received. Your code will be sent by SMS.',
               'expires_in': 900, 'resend_after': 60, 'phone': phone})


def pending_code(request, data, purpose):
    pending = request.session.get('pending_verification') or {}
    phone = normalize_phone(text(data, 'phone', 40, True))
    code = text(data, 'code', 6, True)
    if not re.fullmatch(r'[0-9]{6}', code):
        raise ValidationError({'code': 'Enter six digits.'})
    if pending.get('phone') != phone or pending.get('purpose') != purpose:
        raise ValidationError('Request a new verification code first.')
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


@api('POST', auth=False)
def request_registration(request):
    if request.user.is_authenticated:
        return error('Already signed in.', 409)
    d = body(request)
    phone = normalize_phone(text(d, 'phone', 40, True))
    if User.objects.get_by_phone(phone):
        return error('Use sign in or contact support.', 409, 'registration_unavailable')
    block, floor, door, label, note = address_fields(d)
    language = text(d, 'language', 2) or Language.AMHARIC
    if language not in Language.values:
        raise ValidationError({'language': 'Invalid language.'})
    return issue_manual(request, phone, 'registration', {
        'full_name': text(d, 'full_name', 120), 'language': language,
        'block_id': block.pk, 'floor': floor, 'door': door, 'label': label,
        'note': note, 'address_code': block.address_code(floor, door),
    })


@api('POST', auth=False)
def verify_registration(request):
    if request.user.is_authenticated:
        return error('Already signed in.', 409)
    pending, code = pending_code(request, body(request), 'registration')
    with transaction.atomic():
        block, floor, door, label, note = address_fields(pending)
        if User.objects.get_by_phone(pending['phone']):
            return error('Use sign in or contact support.', 409)
        if not consume_exact_code(pending, code):
            return error('Invalid or expired code.', 400, 'invalid_code')
        # No account is created before successful verification. The unique phone
        # constraint prevents duplicate accounts if concurrent requests race.
        user = User.objects.create_user(pending['phone'], full_name=pending['full_name'],
                    language=pending['language'], role=Role.CUSTOMER,
                    is_active=True, is_phone_verified=True)
        user.add_address(block, floor, door, label=label, note=note, make_default=True)
        user.record_login()
    request.session.pop('pending_verification', None)
    return establish(request, user)


@api('POST', auth=False)
def request_otp(request):
    if request.user.is_authenticated:
        return error('Already signed in.', 409)
    d = body(request)
    phone = normalize_phone(text(d, 'phone', 40, True))
    purpose = text(d, 'purpose', 20) or 'login'
    if purpose not in ('login', 'password_reset'):
        raise ValidationError({'purpose': 'Invalid purpose.'})
    user = User.objects.get_by_phone(phone)
    # Manual public OTP is customer-only; staff, vendors and riders use passwords.
    if not user or not user.is_active or user.role != Role.CUSTOMER or user.is_staff or user.is_superuser:
        return error('Verification unavailable. Register or contact support.', 400)
    return issue_manual(request, phone, purpose, {'full_name': user.full_name})


def existing_customer(pending):
    return User.objects.select_for_update().filter(phone=pending['phone'], is_active=True,
                role=Role.CUSTOMER, is_staff=False, is_superuser=False).first()


@api('POST', auth=False)
def verify_otp(request):
    if request.user.is_authenticated:
        return error('Already signed in.', 409)
    pending, code = pending_code(request, body(request), 'login')
    with transaction.atomic():
        user = existing_customer(pending)
        if user is None or not consume_exact_code(pending, code):
            return error('Invalid or expired code.', 400, 'invalid_code')
        user.mark_phone_verified()
        user.record_login()
    request.session.pop('pending_verification', None)
    return establish(request, user)


@api('POST', auth=False)
def reset_password(request):
    if request.user.is_authenticated:
        return error('Already signed in.', 409)
    d = body(request)
    pending, code = pending_code(request, d, 'password_reset')
    password = text(d, 'new_password', 256, True, strip=False)
    from django.contrib.auth.password_validation import validate_password
    with transaction.atomic():
        user = existing_customer(pending)
        if user is None:
            return error('Invalid or expired code.', 400, 'invalid_code')
        validate_password(password, user)
        if not consume_exact_code(pending, code):
            return error('Invalid or expired code.', 400, 'invalid_code')
        user.set_new_password(password)
        user.mark_phone_verified()
    request.session.pop('pending_verification', None)
    return ok({'message': 'Password changed. Sign in again.'})


@api('GET', auth=False)
def registration_locations(request):
    # Public minimal data for the address selector before authentication.
    compounds = Compound.objects.active().prefetch_related('blocks')
    return ok([{'id': c.pk, 'name': c.name, 'title': c.title,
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
            raise ValidationError('Unsupported account field.')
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
                    raise ValidationError({'language': 'Invalid language.'})
                u.set_language(lang)
            if fields:
                u.save(update_fields=fields)
    return ok(user_data(u))


@api('POST')
def change_password(request):
    from django.contrib.auth import update_session_auth_hash
    d = body(request)
    if not request.user.has_password:
        # Passwordless accounts must prove phone possession through OTP reset.
        return error('Use verification code to set your password.', 403, 'verification_required')
    request.user.change_password(text(d, 'old_password', 256, True, False), text(d, 'new_password', 256, True, False))
    update_session_auth_hash(request, request.user)
    return ok({'message': 'Password changed.'})


@api('POST')
def unlink_telegram(request):
    # Keep at least one usable login path; OTP delivery must be configured if no password.
    if not request.user.has_password and not getattr(settings, 'ACCOUNTS_SMS_ENABLED', False):
        return error('Set a password or enable SMS before disconnecting Telegram.', 409, 'login_required')
    request.user.unlink_telegram()
    return ok(user_data(request.user))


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
        raise ValidationError({'door': 'Use letters and numbers only.'})
    if label not in SavedAddress.Label.values:
        raise ValidationError({'label': 'Invalid address label.'})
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
            raise ValidationError('This address is not currently served.')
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
        raise ValidationError({'on_duty': 'Required.'})
    p = request.user.get_rider_profile()
    with transaction.atomic():
        p = type(p).objects.select_for_update().get(pk=p.pk)
        compound = Compound.objects.get(pk=integer(d, 'compound_id'), is_active=True) if 'compound_id' in d else None
        if on and not p.is_on_duty:
            p.go_on_duty(compound)
        elif on and compound:
            p.move_to(compound)
        elif not on:
            p.go_off_duty()
    return ok(rider_data(p))


@api('POST', rider=True)
def rider_location(request):
    d = body(request)
    p = request.user.get_rider_profile()
    p.move_to(Compound.objects.get(pk=integer(d, 'compound_id'), is_active=True))
    return ok(rider_data(p))
