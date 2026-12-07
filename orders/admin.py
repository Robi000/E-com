"""deliverTULU | Orders operations admin for Django Unfold.
Install as orders/admin.py. Existing orders are immutable snapshots; use actions.
"""
from urllib.parse import urlencode
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError, PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
from django.urls import reverse, NoReverseMatch
from django.utils.html import format_html
from unfold.admin import ModelAdmin, TabularInline
from .models import Order, OrderItem, OrderEvent, Status, PaymentStatus, DeliveredBy


def badge(text, tone='neutral'):
    bg, fg = {'green': ('#dcfce7', '#166534'), 'red': ('#fee2e2', '#991b1b'),
              'amber': ('#fef3c7', '#92400e'), 'blue': ('#dbeafe', '#1e40af'),
              'neutral': ('#e5e7eb', '#374151')}[tone]
    return format_html('<span style="display:inline-block;background:{};color:{};padding:3px 9px;border-radius:6px;font-weight:600;white-space:nowrap">{}</span>', bg, fg, text)


def link(obj, label=None):
    if obj is None:
        return '—'
    label = label or str(obj)
    try:
        url = reverse(f'admin:{obj._meta.app_label}_{obj._meta.model_name}_change', args=[obj.pk])
    except NoReverseMatch:
        return label
    return format_html('<a class="text-primary-600 dark:text-primary-400 font-semibold" href="{}">{} ↗</a>', url, label)


def money(value):
    return f'{value:,.2f} ETB'


def status_badge(value):
    tones = {Status.PENDING: 'amber', Status.ACCEPTED: 'blue', Status.PREPARING: 'blue',
             Status.READY: 'green', Status.ON_THE_WAY: 'blue', Status.DELIVERED: 'green',
             Status.REJECTED: 'red', Status.CANCELLED: 'red', Status.FAILED: 'red'}
    return badge(Status(value).label if value in Status.values else value or '—', tones.get(value, 'neutral'))


class OperationsFilter(admin.SimpleListFilter):
    title = 'Operations queue'
    parameter_name = 'queue'

    def lookups(self, request, model_admin):
        return [('open', 'All open orders'), ('late', 'Late deliveries'),
                ('stale', 'Shop response overdue'), ('rider', 'Needs rider'),
                ('refund', 'Refund required'), ('cash', 'Rider cash outstanding'),
                ('vendor', 'Vendor settlement outstanding'), ('shop', 'Shop owes commission')]

    def queryset(self, request, queryset):
        methods = {'open': 'open', 'late': 'late', 'stale': 'stale_pending',
                   'rider': 'needing_rider', 'refund': 'needing_refund',
                   'cash': 'cash_outstanding', 'vendor': 'unsettled_vendor', 'shop': 'shops_owing'}
        method = methods.get(self.value())
        return getattr(queryset, method)() if method else queryset


class FrozenAdmin(ModelAdmin):
    list_per_page = 40
    list_filter_submit = True
    compressed_fields = True
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


class FrozenInline(TabularInline):
    extra = 0
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ItemInline(FrozenInline):
    model = OrderItem
    fields = readonly_fields = ('product_link', 'product_name', 'unit', 'quantity', 'unit_price', 'line_total', 'note')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('product')

    @admin.display(description='Current catalog')
    def product_link(self, obj):
        return link(obj.product, obj.product_name)


class EventInline(FrozenInline):
    model = OrderEvent
    fields = readonly_fields = ('created_at', 'kind', 'actor_link', 'from_status', 'to_status', 'note')
    ordering = ('-created_at', '-pk')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('actor')

    @admin.display(description='Performed by')
    def actor_link(self, obj):
        return link(obj.actor) if obj.actor_id else 'System'


@admin.register(Order)
class OrderAdmin(FrozenAdmin):
    list_display = ('order_code', 'status_chip', 'customer_link', 'vendor_link', 'destination',
                    'dispatch', 'total_label', 'payment_chip', 'attention', 'created_at')
    list_display_links = ('order_code',)
    list_filter = (OperationsFilter, 'status', 'payment_status', 'payment_method', 'delivery_by',
                   'channel', ('block__compound', admin.RelatedOnlyFieldListFilter), 'created_at')
    search_fields = ('code', 'customer_name', 'customer_phone', 'customer__phone', 'customer__full_name',
                     'vendor__name', 'vendor__name_am', 'rider__phone', 'rider__full_name', 'address_code',
                     'payment_reference', 'items__product_name')
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    inlines = (ItemInline, EventInline)
    actions = ('accept_orders', 'prepare_orders', 'ready_orders', 'assign_orders', 'unassign_orders',
               'use_shop_delivery', 'use_rider_delivery', 'pickup_orders', 'deliver_orders',
               'reject_orders', 'cancel_orders', 'fail_orders', 'confirm_payment', 'confirm_refund',
               'settle_vendor', 'confirm_cash_return')
    readonly_fields = tuple(f.name for f in Order._meta.fields) + (
        'status_chip', 'payment_chip', 'progress', 'attention', 'customer_link', 'vendor_link',
        'dispatch', 'destination', 'route_links', 'handover', 'financial_summary', 'settlement_summary',
        'timing_summary', 'address_link', 'operator_link', 'rider_profile_link')
    fieldsets = (
        ('Order control center', {'fields': ('code', ('status_chip', 'payment_chip'), 'progress', 'attention', 'timing_summary')}),
        ('Accounts and fulfillment', {'fields': (('customer_link', 'vendor_link'), ('dispatch', 'rider_profile_link'), ('channel', 'operator_link'), 'customer_note')}),
        ('Pickup and delivery', {'fields': ('address_link', 'destination', ('customer_name', 'customer_phone'),
            ('floor', 'door'), 'address_note', 'handover', 'route_links', 'walk_minutes')}),
        ('Financial snapshot', {'fields': ('financial_summary', ('subtotal', 'delivery_fee', 'tip'), 'total',
            ('commission_rate', 'commission_amount'), ('vendor_payout', 'rider_pay'))}),
        ('Payment and reconciliation', {'fields': ('settlement_summary', ('payment_method', 'payment_status'),
            'payment_reference', ('paid_at', 'vendor_settled_at', 'rider_cash_returned_at'))}),
        ('Timeline', {'classes': ('collapse',), 'fields': (('created_at', 'updated_at'), ('accepted_at', 'assigned_at'),
            ('estimated_ready_at', 'estimated_delivery_at'), ('ready_at', 'picked_up_at'), ('delivered_at', 'cancelled_at'), 'cancel_reason')}),
        ('Customer feedback', {'classes': ('collapse',), 'fields': (('vendor_rating', 'rider_rating'), 'review', 'rated_at')}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('customer', 'vendor__block__compound',
            'vendor__owner', 'rider__rider_profile', 'block__compound', 'address__block__compound', 'placed_by')

    @admin.display(description='Order', ordering='code')
    def order_code(self, obj):
        return f'#{obj.code}'

    @admin.display(description='Status', ordering='status')
    def status_chip(self, obj):
        return status_badge(obj.status)

    @admin.display(description='Customer', ordering='customer__full_name')
    def customer_link(self, obj):
        return link(obj.customer, obj.customer_name or obj.customer.display_name)

    @admin.display(description='Vendor', ordering='vendor__name')
    def vendor_link(self, obj):
        return link(obj.vendor, obj.vendor.name)

    @admin.display(description='Drop-off', ordering='address_code')
    def destination(self, obj):
        return link(obj.block, obj.address_code)

    @admin.display(description='Saved address')
    def address_link(self, obj):
        return link(obj.address) if obj.address_id else 'Snapshot only'

    @admin.display(description='Entered by')
    def operator_link(self, obj):
        return link(obj.placed_by) if obj.placed_by_id else 'Customer / application'

    @admin.display(description='Delivery')
    def dispatch(self, obj):
        if obj.delivered_by_shop:
            return badge('Shop delivery', 'blue')
        return link(obj.rider, obj.rider.display_name) if obj.rider_id else badge('Unassigned', 'amber' if obj.is_open else 'neutral')

    @admin.display(description='Rider profile')
    def rider_profile_link(self, obj):
        profile = getattr(obj.rider, 'rider_profile', None) if obj.rider_id else None
        return link(profile, 'View rider profile') if profile else '—'

    @admin.display(description='Total', ordering='total')
    def total_label(self, obj):
        return money(obj.total)

    @admin.display(description='Payment', ordering='payment_status')
    def payment_chip(self, obj):
        return badge(obj.get_payment_status_display(), {'paid': 'green', 'unpaid': 'amber', 'refunded': 'neutral'}.get(obj.payment_status, 'neutral'))

    @admin.display(description='Attention')
    def attention(self, obj):
        if obj.needs_refund:
            return badge('Refund required', 'red')
        if obj.is_late:
            return badge('Late delivery', 'red')
        if obj.is_waiting_too_long:
            return badge('Shop overdue', 'red')
        if obj.is_active and not obj.delivered_by_shop and not obj.rider_id:
            return badge('Needs rider', 'amber')
        if obj.cash_with_rider:
            return badge('Cash outstanding', 'amber')
        if obj.cash_with_shop:
            return badge('Commission due', 'amber')
        return '—'

    @admin.display(description='Progress')
    def progress(self, obj):
        if obj.status in (Status.REJECTED, Status.CANCELLED, Status.FAILED):
            return status_badge(obj.status)
        return format_html('<div style="max-width:360px"><div style="background:#e5e7eb;height:8px;border-radius:8px"><div style="height:8px;background:#16a34a;border-radius:8px;width:{}%"></div></div><span>{}% · {}</span></div>', obj.progress_percent, obj.progress_percent, obj.get_status_display())

    @admin.display(description='Timing')
    def timing_summary(self, obj):
        if obj.is_delivered:
            return f'Delivered in {obj.delivery_minutes} min' if obj.delivery_minutes is not None else 'Delivered'
        if obj.is_final:
            return obj.get_status_display()
        return f'Placed {obj.minutes_since_placed} min ago · ETA {obj.eta_minutes if obj.eta_minutes is not None else "not set"} min' if obj.eta_minutes is not None else f'Placed {obj.minutes_since_placed} min ago · ETA not set'

    @admin.display(description='Maps')
    def route_links(self, obj):
        def external(url, label):
            return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{} ↗</a>', url, label) if url else 'Not mapped'
        return format_html('Pickup: {} &nbsp; | &nbsp; Drop-off: {}', external(obj.pickup_map_link, 'Open map'), external(obj.directions_link, 'Directions'))

    @admin.display(description='Handover instructions (current)')
    def handover(self, obj):
        return obj.hand_over_text or '—'

    @admin.display(description='Order economics (not confirmed cash)')
    def financial_summary(self, obj):
        return format_html('<strong>Platform contribution: {}</strong> · Rider including tip: {} · Shop delivery income: {}', money(obj.platform_revenue), money(obj.rider_total_pay), money(obj.shop_delivery_income))

    @admin.display(description='Reconciliation')
    def settlement_summary(self, obj):
        if obj.needs_refund:
            return badge('Refund required', 'red')
        if not obj.is_delivered:
            return 'Settlement after delivery'
        if obj.cash_with_shop:
            return f'Shop owes platform {money(obj.shop_owes_amount)}'
        parts = ['Vendor settled' if obj.vendor_is_settled else f'Vendor payout outstanding: {money(obj.vendor_payout + obj.shop_delivery_income)}']
        if obj.cash_with_rider:
            parts.append(f'Rider cash outstanding: {money(obj.total)}')
        return ' · '.join(parts)

    def _run(self, request, queryset, method, label, guard=None, financial=False, **kwargs):
        # Lock before evaluating guards; never change state using queryset.update().
        # Financial confirmations are deliberately limited to superusers.
        if financial and not request.user.is_superuser:
            raise PermissionDenied
        done = skipped = 0
        for pk in queryset.values_list('pk', flat=True).iterator():
            try:
                with transaction.atomic():
                    obj = Order.objects.select_for_update().get(pk=pk)
                    if not self.has_change_permission(request, obj):
                        raise PermissionDenied
                    if guard and not guard(obj):
                        raise ValidationError('Order is not eligible for this action.')
                    result = getattr(obj, method)(actor=request.user, **kwargs)
                    if method == 'assign_rider' and result is None:
                        raise ValidationError('No available rider found.')
                    self.log_change(request, obj, label)
                done += 1
            except (ValidationError, Order.DoesNotExist) as exc:
                skipped += 1
                if skipped <= 5:
                    self.message_user(request, f'Order {pk}: {exc}', messages.WARNING)
        self.message_user(request, f'{label}: {done} updated; {skipped} skipped.', messages.SUCCESS if not skipped else messages.WARNING)

    @admin.action(description='01 · Accept pending orders', permissions=['change'])
    def accept_orders(self, request, queryset):
        self._run(request, queryset, 'accept', 'Accepted')

    @admin.action(description='02 · Start preparation', permissions=['change'])
    def prepare_orders(self, request, queryset):
        self._run(request, queryset, 'start_preparing', 'Preparing')

    @admin.action(description='03 · Mark ready (manual dispatch)', permissions=['change'])
    def ready_orders(self, request, queryset):
        self._run(request, queryset, 'mark_ready', 'Ready', auto_assign=False)

    @admin.action(description='04 · Assign best available rider', permissions=['change'])
    def assign_orders(self, request, queryset):
        self._run(request, queryset, 'assign_rider', 'Rider assigned', guard=lambda o: o.is_active and not o.rider_id and not o.delivered_by_shop)

    @admin.action(description='Remove assigned rider before pickup', permissions=['change'])
    def unassign_orders(self, request, queryset):
        self._run(request, queryset, 'unassign_rider', 'Rider removed', guard=lambda o: bool(o.rider_id))

    @admin.action(description='Switch to shop delivery', permissions=['change'])
    def use_shop_delivery(self, request, queryset):
        self._run(request, queryset, 'set_delivery_by', 'Shop delivery selected', by=DeliveredBy.VENDOR, guard=lambda o: not o.delivered_by_shop)

    @admin.action(description='Switch to platform rider', permissions=['change'])
    def use_rider_delivery(self, request, queryset):
        self._run(request, queryset, 'set_delivery_by', 'Platform delivery selected', by=DeliveredBy.RIDER, guard=lambda o: o.delivered_by_shop)

    @admin.action(description='05 · Confirm pickup / on the way', permissions=['change'])
    def pickup_orders(self, request, queryset):
        self._run(request, queryset, 'pick_up', 'Picked up')

    @admin.action(description='06 · Confirm delivered (cash collected if COD)', permissions=['finance'])
    def deliver_orders(self, request, queryset):
        self._run(request, queryset, 'deliver', 'Delivery confirmed', financial=True, guard=lambda o: o.status == Status.ON_THE_WAY and (o.delivered_by_shop or bool(o.rider_id)))

    @admin.action(description='Reject pending orders', permissions=['change'])
    def reject_orders(self, request, queryset):
        self._run(request, queryset, 'reject', 'Rejected', reason='Rejected by operations staff')

    @admin.action(description='Cancel open orders', permissions=['change'])
    def cancel_orders(self, request, queryset):
        self._run(request, queryset, 'cancel', 'Cancelled', reason='Cancelled by operations staff')

    @admin.action(description='Record failed delivery', permissions=['change'])
    def fail_orders(self, request, queryset):
        self._run(request, queryset, 'fail_delivery', 'Delivery failed', reason='Delivery failure recorded by operations staff')

    def has_finance_permission(self, request):
        return request.user.is_superuser and self.has_change_permission(request)

    @admin.action(description='FINANCE · Confirm payment already received', permissions=['finance'])
    def confirm_payment(self, request, queryset):
        self._run(request, queryset, 'mark_paid', 'Payment recorded', financial=True, guard=lambda o: o.payment_status == PaymentStatus.UNPAID and (o.is_open or o.is_delivered))

    @admin.action(description='FINANCE · Confirm refund already issued', permissions=['finance'])
    def confirm_refund(self, request, queryset):
        self._run(request, queryset, 'mark_refunded', 'Refund recorded', financial=True, guard=lambda o: o.needs_refund)

    @admin.action(description='FINANCE · Confirm vendor settlement completed', permissions=['finance'])
    def settle_vendor(self, request, queryset):
        self._run(request, queryset, 'settle_with_vendor', 'Vendor settled', financial=True, guard=lambda o: o.is_delivered and o.is_paid and not o.vendor_is_settled)

    @admin.action(description='FINANCE · Confirm rider cash received', permissions=['finance'])
    def confirm_cash_return(self, request, queryset):
        self._run(request, queryset, 'mark_cash_returned', 'Cash returned', financial=True, guard=lambda o: o.cash_with_rider and o.is_paid and bool(o.rider_id))

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        # No direct edits: all operational mutations go through actions above.
        if request.method == 'POST':
            raise PermissionDenied
        return super().changeform_view(request, object_id, form_url, {**(extra_context or {}), 'show_save': False, 'show_save_and_continue': False, 'show_save_and_add_another': False})


@admin.register(OrderItem)
class OrderItemAdmin(FrozenAdmin):
    list_display = ('order_link', 'product_name', 'catalog_link', 'quantity', 'unit_price', 'line_total', 'changed')
    search_fields = ('order__code', 'product_name', 'product__name', 'order__vendor__name')
    list_filter = ('order__status',)
    readonly_fields = tuple(f.name for f in OrderItem._meta.fields)
    list_select_related = ('order', 'product')

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description='Order', ordering='order__code')
    def order_link(self, obj):
        return link(obj.order, f'#{obj.order.code}')

    @admin.display(description='Catalog')
    def catalog_link(self, obj):
        return link(obj.product)

    @admin.display(description='Price changed', boolean=True)
    def changed(self, obj):
        return obj.price_changed


@admin.register(OrderEvent)
class OrderEventAdmin(FrozenAdmin):
    list_display = ('created_at', 'order_link', 'kind', 'actor_link', 'transition', 'note')
    search_fields = ('order__code', 'actor__full_name', 'actor__phone', 'note')
    list_filter = ('kind', 'to_status', 'created_at')
    date_hierarchy = 'created_at'
    ordering = ('-created_at', '-pk')
    readonly_fields = tuple(f.name for f in OrderEvent._meta.fields)
    list_select_related = ('order', 'actor')

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description='Order', ordering='order__code')
    def order_link(self, obj):
        return link(obj.order, f'#{obj.order.code}')

    @admin.display(description='Actor')
    def actor_link(self, obj):
        return link(obj.actor) if obj.actor_id else 'System'

    @admin.display(description='Transition')
    def transition(self, obj):
        if not obj.to_status:
            return '—'
        return format_html('{} → {}', status_badge(obj.from_status), status_badge(obj.to_status))
