"""deliverTULU marketplace operations admin (Django Unfold)."""
from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, Q, Sum, OuterRef, Subquery, IntegerField
from django.db.models.functions import Coalesce
from django.urls import reverse, NoReverseMatch
from django.utils.html import format_html
from django.utils import timezone
from urllib.parse import urlencode
from unfold.admin import ModelAdmin, TabularInline
from accounts.models import User, SavedAddress, RiderProfile, Role, normalize_phone
from .models import Compound, Block, CompoundDistance, Vendor, Product


def badge(text, tone='neutral'):
    colors = {'green': ('#dcfce7','#166534'), 'red': ('#fee2e2','#991b1b'),
              'amber': ('#fef3c7','#92400e'), 'blue': ('#dbeafe','#1e40af'),
              'neutral': ('#e5e7eb','#374151')}
    bg, fg = colors[tone]
    return format_html('<span style="display:inline-block;background:{};color:{};padding:3px 9px;border-radius:6px;font-weight:600;white-space:nowrap">{}</span>', bg, fg, text)


def image_preview(image, alt="", width=56, height=56):
    """Safe, clickable thumbnail for uploaded marketplace media."""
    if not image:
        return badge("No photo", "neutral")
    return format_html(
        '<a href="{}" target="_blank" rel="noopener noreferrer">'
        '<img src="{}" alt="{}" loading="lazy" '
        'style="width:{}px;height:{}px;object-fit:cover;border-radius:8px;'
        'border:1px solid #9ca3af55;display:block"></a>',
        image.url, image.url, alt, width, height,
    )


class ProductPhotoFilter(admin.SimpleListFilter):
    title = "Product photography"
    parameter_name = "product_photo"

    def lookups(self, request, model_admin):
        return [("yes", "With photo"), ("no", "Missing photo")]

    def queryset(self, request, queryset):
        missing = Q(image__isnull=True) | Q(image="")
        if self.value() == "yes":
            return queryset.exclude(missing)
        if self.value() == "no":
            return queryset.filter(missing)
        return queryset


class VendorBrandingFilter(admin.SimpleListFilter):
    title = "Vendor branding"
    parameter_name = "branding"

    def lookups(self, request, model_admin):
        return [
            ("complete", "Logo and cover"),
            ("logo", "Missing logo"),
            ("cover", "Missing cover"),
        ]

    def queryset(self, request, queryset):
        no_logo = Q(logo__isnull=True) | Q(logo="")
        no_cover = Q(cover_image__isnull=True) | Q(cover_image="")
        if self.value() == "complete":
            return queryset.exclude(no_logo | no_cover)
        if self.value() == "logo":
            return queryset.filter(no_logo)
        if self.value() == "cover":
            return queryset.filter(no_cover)
        return queryset


def link(obj, label=None):
    if not obj:
        return '—'
    try:
        url = reverse(f'admin:{obj._meta.app_label}_{obj._meta.model_name}_change', args=[obj.pk])
    except NoReverseMatch:
        return label or str(obj)
    return format_html('<a class="text-primary-600 dark:text-primary-400 font-semibold" href="{}">{}</a>', url, label or str(obj))


def related(model, label, **filters):
    try:
        url = reverse(f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist')
    except NoReverseMatch:
        return label
    return format_html('<a class="text-primary-600 dark:text-primary-400 font-semibold" href="{}?{}">{} ↗</a>', url, urlencode(filters), label)


def count_sub(model, field, **filters):
    qs = model.objects.filter(**{field: OuterRef('pk')}, **filters).order_by().values(field).annotate(n=Count('pk')).values('n')
    return Coalesce(Subquery(qs, output_field=IntegerField()), 0)


class CoordinatesForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        lat, lon = data.get('latitude'), data.get('longitude')
        if (lat is None) != (lon is None):
            raise forms.ValidationError('Enter both coordinates, or leave both blank.')
        if lat is not None and not -90 <= lat <= 90:
            self.add_error('latitude', 'Latitude must be between -90 and 90.')
        if lon is not None and not -180 <= lon <= 180:
            self.add_error('longitude', 'Longitude must be between -180 and 180.')
        return data


class VendorForm(forms.ModelForm):
    def clean_phone(self):
        phone = self.cleaned_data.get('phone')
        return normalize_phone(phone) if phone else ''


class OperationsAdmin(ModelAdmin):
    list_per_page = 40
    list_filter_submit = True
    warn_unsaved_form = True
    save_on_top = True
    compressed_fields = True
    # Back-office only: marketplace staff must also have Django model permissions.
    # Do not grant these permissions to ordinary shop owners or riders.
    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def run_action(self, request, queryset, method, label):
        with transaction.atomic():
            count = 0
            for obj in queryset:
                getattr(obj, method)()
                self.log_change(request, obj, label)
                count += 1
        self.message_user(request, f'{count} record(s): {label}.', messages.SUCCESS)

    @admin.display(description='Map')
    def map_button(self, obj):
        if not obj or not obj.map_link:
            return '—'
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">Open map ↗</a>', obj.map_link)

    @admin.display(description='Status', ordering='is_active')
    def active_badge(self, obj):
        return badge('Active' if obj.is_active else 'Paused', 'green' if obj.is_active else 'red')

    @admin.action(description='Activate selected records', permissions=['change'])
    def activate(self, request, queryset):
        self.set_active(request, queryset, True)

    @admin.action(description='Pause selected records', permissions=['change'])
    def pause(self, request, queryset):
        self.set_active(request, queryset, False)

    def set_active(self, request, queryset, value):
        with transaction.atomic():
            for obj in queryset:
                obj.is_active = value
                obj.save(update_fields=['is_active'])
                self.log_change(request, obj, 'Activated' if value else 'Paused')
        self.message_user(request, 'Selected records updated.', messages.SUCCESS)


class BlockInline(TabularInline):
    model = Block
    form = CoordinatesForm
    extra = 0
    show_change_link = True
    fields = ('number', 'landmark', 'floors', 'households', 'latitude', 'longitude', 'is_active')


class ProductInline(TabularInline):
    model = Product
    extra = 0
    show_change_link = True
    fields = ('photo_preview', 'image', 'name', 'section', 'unit', 'price', 'compare_price', 'is_active', 'is_available')
    readonly_fields = ('photo_preview',)

    @admin.display(description='Photo')
    def photo_preview(self, obj):
        return image_preview(obj.image, obj.image_alt or obj.name) if obj and obj.pk else '—' 


class GPSFilter(admin.SimpleListFilter):
    title = 'GPS coverage'
    parameter_name = 'gps'
    def lookups(self, request, model_admin):
        return [('yes', 'Mapped'), ('no', 'Missing coordinates')]
    def queryset(self, request, queryset):
        missing = Q(latitude__isnull=True) | Q(longitude__isnull=True)
        if self.value() == 'yes': return queryset.exclude(missing)
        if self.value() == 'no': return queryset.filter(missing)
        return queryset


@admin.register(Compound)
class CompoundAdmin(OperationsAdmin):
    form = CoordinatesForm
    list_display = ('name', 'title', 'active_badge', 'blocks_link', 'households_total', 'vendors_link', 'riders_link', 'delivery_fee', 'map_button')
    list_filter = ('is_active', GPSFilter)
    search_fields = ('name', 'title', 'gate_note', 'handover_note', 'blocks__landmark')
    inlines = [BlockInline]
    actions = ('activate', 'pause')
    readonly_fields = ('created_at', 'blocks_link', 'households_total', 'vendors_link', 'riders_link', 'distance_coverage', 'map_button')
    fieldsets = (
        ('Identity & delivery', {'fields': ('name', 'title', 'is_active', 'delivery_fee')}),
        ('Access & handover', {'fields': ('gate_note', 'handover_note')}),
        ('Geographic location', {'fields': (('latitude', 'longitude'), 'map_button')}),
        ('Connected operations', {'fields': ('blocks_link', 'households_total', 'vendors_link', 'riders_link', 'distance_coverage')}),
        ('Administration', {'fields': ('notes', 'created_at'), 'classes': ('collapse',)}),
    )
    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _blocks=count_sub(Block, 'compound_id'),
            _households=Coalesce(Subquery(Block.objects.filter(compound_id=OuterRef('pk')).order_by().values('compound_id').annotate(n=Sum('households')).values('n'), output_field=IntegerField()), 0),
            _vendors=count_sub(Vendor, 'block__compound_id', is_active=True),
            _riders=count_sub(RiderProfile, 'current_compound_id', is_on_duty=True, user__is_active=True))
    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        transaction.on_commit(CompoundDistance.clear_cache)

    @admin.display(description='Blocks', ordering='_blocks')
    def blocks_link(self, obj):
        return related(Block, f'{obj._blocks} blocks', compound__id__exact=obj.pk) if obj and obj.pk else '—'
    @admin.display(description='Households', ordering='_households')
    def households_total(self, obj): return getattr(obj, '_households', 0)
    @admin.display(description='Active vendors', ordering='_vendors')
    def vendors_link(self, obj):
        return related(Vendor, f'{obj._vendors} vendors', block__compound__id__exact=obj.pk, is_active__exact=1) if obj and obj.pk else '—'
    @admin.display(description='On-duty riders', ordering='_riders')
    def riders_link(self, obj):
        return related(RiderProfile, f'{obj._riders} on duty · view riders', current_compound__id__exact=obj.pk) if obj and obj.pk else '—'
    @admin.display(description='Walking distance coverage')
    def distance_coverage(self, obj):
        if not obj or not obj.pk: return 'Save compound first'
        missing = obj.missing_distances().filter(is_active=True).count()
        return badge(f'{missing} active compounds missing' if missing else 'Complete', 'amber' if missing else 'green')


@admin.register(Block)
class BlockAdmin(OperationsAdmin):
    form = CoordinatesForm
    list_display = ('code', 'compound_link', 'landmark', 'floors', 'households', 'residents', 'adoption', 'vendors_link', 'gps_status', 'active_badge')
    list_filter = ('compound', 'is_active', 'has_ground_handover', GPSFilter)
    search_fields = ('compound__name', 'number__exact', 'landmark', 'entrance_note')
    list_select_related = ('compound',)
    autocomplete_fields = ('compound',)
    actions = ('activate', 'pause')
    readonly_fields = ('code', 'compound_link', 'residents', 'adoption', 'vendors_link', 'map_button', 'handover')
    fieldsets = (
        ('Building identity', {'fields': ('compound', 'number', 'code', 'compound_link', 'is_active')}),
        ('Building capacity', {'fields': ('floors', 'households', 'residents', 'adoption', 'vendors_link')}),
        ('Delivery access', {'fields': ('landmark', 'entrance_note', 'has_ground_handover', 'handover')}),
        ('GPS location', {'fields': (('latitude', 'longitude'), 'map_button')}),
    )
    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _residents=count_sub(SavedAddress, 'block_id', is_default=True),
            _vendors=count_sub(Vendor, 'block_id', is_active=True))
    @admin.display(description='Compound', ordering='compound__name')
    def compound_link(self, obj): return link(obj.compound) if obj and obj.pk else '—'
    @admin.display(description='Registered users', ordering='_residents')
    def residents(self, obj):
        return related(SavedAddress, f'{obj._residents} users', block__id__exact=obj.pk, is_default__exact=1) if obj and obj.pk else '—'
    @admin.display(description='Users / households')
    def adoption(self, obj):
        if not obj or not obj.pk or not obj.households: return '—'
        return badge(f'{100 * obj._residents / obj.households:.1f}%', 'blue')
    @admin.display(description='Active vendors', ordering='_vendors')
    def vendors_link(self, obj):
        return related(Vendor, f'{obj._vendors} vendors', block__id__exact=obj.pk, is_active__exact=1) if obj and obj.pk else '—'
    @admin.display(description='GPS')
    def gps_status(self, obj): return badge('Mapped' if obj.has_coordinates else 'Missing', 'green' if obj.has_coordinates else 'amber')
    @admin.display(description='Rider instructions')
    def handover(self, obj): return obj.hand_over_text if obj and obj.pk else '—'
    def get_search_results(self, request, queryset, search_term):
        if '-B' in search_term.upper():
            block = Block.objects.from_code(search_term)
            return queryset.filter(pk=block.pk) if block else queryset.none(), False
        return super().get_search_results(request, queryset, search_term)


@admin.register(CompoundDistance)
class CompoundDistanceAdmin(OperationsAdmin):
    list_display = ('origin', 'destination', 'walking_time')
    list_filter = ('from_compound', 'to_compound')
    search_fields = ('from_compound__name', 'to_compound__name')
    autocomplete_fields = ('from_compound', 'to_compound')
    list_select_related = ('from_compound', 'to_compound')
    fields = ('from_compound', 'to_compound', 'walk_minutes')
    @admin.display(description='From', ordering='from_compound__name')
    def origin(self, obj): return link(obj.from_compound)
    @admin.display(description='To', ordering='to_compound__name')
    def destination(self, obj): return link(obj.to_compound)
    @admin.display(description='Walking time', ordering='walk_minutes')
    def walking_time(self, obj): return badge(f'{obj.walk_minutes} min', 'green' if obj.walk_minutes <= 5 else 'amber' if obj.walk_minutes <= 15 else 'red')
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        transaction.on_commit(CompoundDistance.clear_cache)
    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        transaction.on_commit(CompoundDistance.clear_cache)
    def changelist_view(self, request, extra_context=None):
        if request.method == 'GET' and not request.GET:
            missing = CompoundDistance.missing_pairs()
            if missing:
                preview = ', '.join(f'{a} ↔ {b}' for a,b in missing[:12])
                self.message_user(request, f'{len(missing)} walking pairs missing: {preview}', messages.WARNING)
        return super().changelist_view(request, extra_context)


class OpenNowFilter(admin.SimpleListFilter):
    title = 'Live shop status'
    parameter_name = 'live_status'
    def lookups(self, request, model_admin):
        return [('open', 'Open now'), ('closed', 'Closed / outside hours'), ('suspended', 'Suspended')]
    def queryset(self, request, queryset):
        if self.value() == 'open': return queryset.open_now()
        if self.value() == 'closed': return queryset.filter(is_active=True).exclude(pk__in=Vendor.objects.open_now().values('pk'))
        if self.value() == 'suspended': return queryset.filter(is_active=False)
        return queryset


@admin.register(Vendor)
class VendorAdmin(OperationsAdmin):
    form = VendorForm
    list_display = ('logo_thumbnail', 'name', 'shop_status', 'owner_link', 'location', 'category', 'menu_link', 'finished_items', 'commission_rate', 'delivery_mode', 'telegram_status', 'total_orders')
    list_display_links = ('name',)
    list_filter = (OpenNowFilter, VendorBrandingFilter, 'category', 'delivery_mode', 'block__compound', 'block', 'owner__is_active', 'owner__is_phone_verified', 'is_active')
    list_select_related = ('owner', 'block__compound')
    search_fields = ('name', 'name_am', 'phone', 'owner__full_name', 'owner__phone', 'block__compound__name', 'products__name', 'products__name_am')
    autocomplete_fields = ('block',)
    inlines = [ProductInline]
    actions = ('open_shops', 'close_shops', 'suspend_shops', 'reinstate_shops', 'finish_menus', 'restore_menus')
    readonly_fields = ('logo_preview', 'cover_preview', 'owner_link', 'shop_status', 'location', 'telegram_status', 'menu_link', 'finished_items', 'total_orders', 'rating_total', 'rating_count', 'rating', 'menu_updated_at', 'created_at', 'map_button')
    fieldsets = (
        ('Shop identity', {'fields': ('name', 'name_am', 'description', 'category', 'owner', 'owner_link', 'phone', 'telegram_status')}),
        ('Branding & storefront', {'fields': ('logo', 'logo_preview', 'cover_image', 'cover_preview'), 'description': 'Upload a square shop logo and a wide storefront banner.'}),
        ('Location', {'fields': ('block', 'location', 'map_button')}),
        ('Live operations', {'fields': ('is_active', 'is_open', 'shop_status', ('opening_time', 'closing_time'))}),
        ('Commercial & delivery rules', {'fields': ('commission_rate', 'min_order_amount', 'prep_time_minutes', 'max_delivery_minutes', 'delivery_mode')}),
        ('Performance & menu', {'fields': ('menu_link', 'finished_items', 'total_orders', 'rating', 'rating_total', 'rating_count', 'menu_updated_at')}),
        ('Administration', {'fields': ('notes', 'created_at'), 'classes': ('collapse',)}),
    )
    def get_queryset(self, request):
        return super().get_queryset(request).select_related('owner', 'block__compound').annotate(
            _products=count_sub(Product, 'vendor_id', is_active=True),
            _finished=count_sub(Product, 'vendor_id', is_active=True, is_available=False))
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'owner':
            kwargs['queryset'] = User.objects.exclude(role=Role.RIDER).order_by('full_name', 'phone')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # Vendor.save can promote a customer to vendor. Restrict ownership changes
        # to administrators who can also change accounts.
        if not request.user.has_perm('accounts.change_user'):
            return (*fields, 'owner') if obj else fields
        return fields
    def has_add_permission(self, request):
        return super().has_add_permission(request) and request.user.has_perm('accounts.change_user')
    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and request.user.has_perm('accounts.change_user')
    @admin.display(description='Logo')
    def logo_thumbnail(self, obj):
        return image_preview(obj.logo, obj.name, 48, 48)

    @admin.display(description='Logo preview')
    def logo_preview(self, obj):
        return image_preview(obj.logo, obj.name, 128, 128) if obj and obj.pk else '—'

    @admin.display(description='Cover preview')
    def cover_preview(self, obj):
        return image_preview(obj.cover_image, obj.name, 320, 134) if obj and obj.pk else '—'

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if {'logo', 'cover_image'}.intersection(form.changed_data):
            obj.touch_menu()

    @admin.display(description='Live status')
    def shop_status(self, obj):
        if not obj or not obj.pk: return '—'
        return badge(obj.status_text, 'green' if obj.is_open_now else 'amber' if obj.is_active else 'red')
    @admin.display(description='Owner account', ordering='owner__full_name')
    def owner_link(self, obj):
        if not obj or not obj.pk: return '—'
        return format_html('{}<br><small>{} · {}</small>', link(obj.owner, obj.owner.display_name), obj.owner.phone, 'Active account' if obj.owner.is_active else 'Blocked account')
    @admin.display(description='Location', ordering='block__compound__name')
    def location(self, obj): return link(obj.block, obj.block.code) if obj and obj.pk else '—'
    @admin.display(description='Active products', ordering='_products')
    def menu_link(self, obj):
        return related(Product, f'{obj._products} products', vendor__id__exact=obj.pk, is_active__exact=1) if obj and obj.pk else '—'
    @admin.display(description='Finished', ordering='_finished')
    def finished_items(self, obj): return badge(str(getattr(obj, '_finished', 0)), 'amber' if getattr(obj, '_finished', 0) else 'neutral')
    @admin.display(description='Telegram alerts')
    def telegram_status(self, obj):
        if not obj or not obj.pk: return '—'
        return badge('Ready' if obj.can_notify_by_telegram else 'Unavailable', 'green' if obj.can_notify_by_telegram else 'neutral')
    @admin.display(description='Rating')
    def rating(self, obj): return f'{obj.average_rating:.2f} / 5 ({obj.rating_count})' if obj and obj.rating_count else 'Not rated'
    @admin.action(description='Open selected active shops', permissions=['change'])
    def open_shops(self, request, queryset): self.run_action(request, queryset.filter(is_active=True), 'open_shop', 'Shop opened')
    @admin.action(description='Close selected shops', permissions=['change'])
    def close_shops(self, request, queryset): self.run_action(request, queryset, 'close_shop', 'Shop closed')
    @admin.action(description='Suspend selected shops', permissions=['change'])
    def suspend_shops(self, request, queryset): self.run_action(request, queryset, 'suspend', 'Shop suspended')
    @admin.action(description='Reinstate selected shops (does not open them)', permissions=['change'])
    def reinstate_shops(self, request, queryset): self.run_action(request, queryset, 'reinstate', 'Shop reinstated')
    @admin.action(description='Mark all menu items finished', permissions=['change'])
    def finish_menus(self, request, queryset):
        if request.user.has_perm('marketplace.change_product'):
            self.run_action(request, queryset, 'mark_all_finished', 'Menu finished')
        else: self.message_user(request, 'Product change permission required.', messages.ERROR)
    @admin.action(description='Restore all active menu items', permissions=['change'])
    def restore_menus(self, request, queryset):
        if request.user.has_perm('marketplace.change_product'):
            self.run_action(request, queryset, 'mark_all_available', 'Menu restored')
        else: self.message_user(request, 'Product change permission required.', messages.ERROR)


class StockFilter(admin.SimpleListFilter):
    title = 'Stock status'
    parameter_name = 'stock'
    def lookups(self, request, model_admin): return [('available','Available'), ('finished','Finished'), ('hidden','Hidden')]
    def queryset(self, request, queryset):
        if self.value() == 'available': return queryset.available()
        if self.value() == 'finished': return queryset.finished()
        if self.value() == 'hidden': return queryset.filter(is_active=False)
        return queryset


@admin.register(Product)
class ProductAdmin(OperationsAdmin):
    list_display = ('photo_thumbnail', 'name', 'vendor_link', 'section', 'price_display', 'discount', 'stock_status', 'orderable', 'max_per_order', 'updated_at')
    list_display_links = ('name',)
    list_filter = (StockFilter, ProductPhotoFilter, 'vendor__category', 'vendor__block__compound', 'vendor', 'section', 'is_active')
    search_fields = ('name', 'name_am', 'vendor__name', 'vendor__owner__phone', 'section')
    autocomplete_fields = ('vendor',)
    list_select_related = ('vendor__owner', 'vendor__block__compound')
    actions = ('finish_products', 'restore_products', 'hide_products', 'show_products')
    readonly_fields = ('photo_preview', 'vendor_link', 'owner_link', 'stock_status', 'orderable', 'discount', 'created_at', 'updated_at')
    fieldsets = (
        ('Product identity', {'fields': ('vendor', 'vendor_link', 'owner_link', 'name', 'name_am', 'description', 'section', 'unit')}),
        ('Product photography', {'fields': ('image', 'image_alt', 'photo_preview'), 'description': 'Recommended: square 600 × 600 px WebP or JPEG. Add descriptive alternative text.'}),
        ('Pricing & offers', {'fields': ('price', 'compare_price', 'discount', 'max_per_order')}),
        ('Availability & display', {'fields': ('is_active', 'is_available', 'stock_status', 'orderable', 'sort_order')}),
        ('Record history', {'fields': ('created_at', 'updated_at'), 'classes': ('collapse',)}),
    )
    @admin.display(description='Photo')
    def photo_thumbnail(self, obj):
        return image_preview(obj.image, obj.image_alt or obj.name, 56, 56)

    @admin.display(description='Product photo preview')
    def photo_preview(self, obj):
        return image_preview(obj.image, obj.image_alt or obj.name, 240, 240) if obj and obj.pk else '—'

    @admin.display(description='Vendor', ordering='vendor__name')
    def vendor_link(self, obj): return link(obj.vendor, obj.vendor.name) if obj and obj.pk else '—'
    @admin.display(description='Owner account')
    def owner_link(self, obj): return link(obj.vendor.owner) if obj and obj.pk else '—'
    @admin.display(description='Price (ETB)', ordering='price')
    def price_display(self, obj): return f'{obj.price:,.2f}' + (f' / {obj.unit}' if obj.unit else '')
    @admin.display(description='Discount')
    def discount(self, obj): return badge(f'−{obj.discount_percent}%', 'green') if obj and obj.pk and obj.is_on_sale else '—'
    @admin.display(description='Stock')
    def stock_status(self, obj):
        if not obj: return '—'
        if not obj.is_active: return badge('Hidden', 'neutral')
        return badge('Available' if obj.is_available else 'Finished', 'green' if obj.is_available else 'amber')
    @admin.display(description='Orderable now', boolean=True)
    def orderable(self, obj): return obj.can_be_ordered if obj and obj.pk else False
    @admin.action(description='Mark selected items finished', permissions=['change'])
    def finish_products(self, request, queryset): self.run_action(request, queryset, 'mark_finished', 'Finished')
    @admin.action(description='Mark selected items available', permissions=['change'])
    def restore_products(self, request, queryset): self.run_action(request, queryset, 'mark_available', 'Available')
    @admin.action(description='Hide selected items', permissions=['change'])
    def hide_products(self, request, queryset): self.run_action(request, queryset, 'hide', 'Hidden')
    @admin.action(description='Show selected items', permissions=['change'])
    def show_products(self, request, queryset): self.run_action(request, queryset, 'show', 'Visible')
    def save_model(self, request, obj, form, change):
        old_vendor = Product.objects.filter(pk=obj.pk).values_list('vendor_id', flat=True).first() if change else None
        super().save_model(request, obj, form, change)
        if old_vendor and old_vendor != obj.vendor_id:
            Vendor.objects.filter(pk=old_vendor).update(menu_updated_at=timezone.now())
