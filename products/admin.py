import re
from decimal import Decimal, InvalidOperation
from io import BytesIO
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import pandas as pd
from PIL import Image
from xhtml2pdf import pisa

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.db.models import Sum
from django.db.models.functions import TruncMonth
from django.http import HttpResponse, HttpResponseRedirect
from django.template.loader import get_template
from django.template.response import TemplateResponse
from django.urls import path
from django.utils.html import format_html
from django.utils.text import slugify

from .models import (
    Banner,
    Brand,
    Category,
    Coupon,
    CustomerProfile,
    DeliveryBoy,
    Expense,
    Order,
    OrderItem,
    Product,
    ProductImage,
    ProductVariant,
    Review,
    ServiceablePincode,
    StoreSetting,
    SubCategory,
    Supplier,
    SupplierLedger,
)

# -----------------------------
# 🌟 CUSTOM ERP DASHBOARD INTEGRATION
# -----------------------------
admin.site.site_header = "CGSMART ERP Dashboard"
admin.site.site_title = "CGSMART Admin"
admin.site.index_title = "Welcome to CGSMART Admin"


def dashboard_view(request):
    valid_orders = Order.objects.exclude(status__iexact='Cancelled')

    sales_total = valid_orders.aggregate(total=Sum('total_amount'))['total'] or 0
    order_count = valid_orders.count()

    top_products = (
        OrderItem.objects.exclude(order__status__iexact='Cancelled')
        .values('product_name')
        .annotate(sold=Sum('quantity'))
        .order_by('-sold')[:5]
    )

    coupon_usage = valid_orders.filter(applied_coupon__isnull=False).count()
    active_coupons = Coupon.objects.filter(is_active=True).count()

    monthly_sales = (
        valid_orders.annotate(month=TruncMonth('created_at'))
        .values('month')
        .annotate(total=Sum('total_amount'))
        .order_by('month')
    )

    context = dict(
        admin.site.each_context(request),
        sales_total=sales_total,
        order_count=order_count,
        top_products=top_products,
        coupon_usage=coupon_usage,
        active_coupons=active_coupons,
        monthly_sales=list(monthly_sales),
    )
    return TemplateResponse(request, "admin/dashboard.html", context)


if not getattr(admin.site, '_cgsmart_urls_patched', False):
    original_get_urls = admin.site.get_urls

    def custom_get_urls():
        urls = original_get_urls()
        custom_urls = [
            path('dashboard/', admin.site.admin_view(dashboard_view), name="dashboard"),
        ]
        return custom_urls + urls

    admin.site.get_urls = custom_get_urls
    admin.site._cgsmart_urls_patched = True


# -----------------------------
# Helper: Safe Remote Image Download for Cloudinary ImageField
# -----------------------------
MAX_IMPORT_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB cap


def download_image_from_url(url, name_hint="product"):
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return None

    req = Request(url, headers={'User-Agent': 'Mozilla/5.0 (CGSMART-ERP-Importer)'})
    with urlopen(req, timeout=10) as resp:
        data = resp.read(MAX_IMPORT_IMAGE_BYTES + 1)
        if len(data) > MAX_IMPORT_IMAGE_BYTES:
            raise ValueError("Image exceeds 5 MB limit")

    with Image.open(BytesIO(data)) as img:
        img.verify()

    safe_name = slugify(name_hint)[:50] or "product"
    return ContentFile(data, name=f"{safe_name}.jpg")


# -----------------------------
# 🎨 BANNER STUDIO ADMIN (Auto-Adjust, Placement, Overlay Editor, Audio)
# -----------------------------
class BannerAdminForm(forms.ModelForm):
    class Meta:
        model = Banner
        fields = '__all__'
        widgets = {
            'text_color': forms.TextInput(attrs={'type': 'color', 'style': 'width: 70px; height: 36px; padding: 2px; cursor: pointer;'}),
            'overlay_darkness': forms.NumberInput(attrs={'type': 'range', 'min': 0, 'max': 85, 'step': 5, 'oninput': 'this.nextElementSibling.value = this.value + "%"'}),
        }


@admin.register(Banner)
class BannerAdmin(admin.ModelAdmin):
    form = BannerAdminForm
    list_display = (
        'banner_preview', 'display_title', 'placement',
        'fit_mode', 'banner_height', 'display_order', 'audio_status', 'is_active',
    )
    list_editable = ('placement', 'fit_mode', 'display_order', 'is_active')
    list_filter = ('placement', 'fit_mode', 'banner_height', 'is_active', 'preset_audio')
    search_fields = ('title', 'subtitle', 'badge_text')
    readonly_fields = ('live_studio_preview', 'created_at')
    ordering = ('placement', 'display_order', '-id')

    fieldsets = (
        ('👀 Live Preview', {
            'fields': ('live_studio_preview',),
        }),
        ('🖼️ Banner Media & Auto-Adjust', {
            'fields': ('image', 'mobile_image', 'animated_file', 'fit_mode', 'image_position', 'banner_height'),
            'description': 'Auto-Fit Smart mode har screen par image ko bina crop kiye adjust karta hai.',
        }),
        ('📍 Placement & Click Action', {
            'fields': ('placement', 'display_order', 'is_active', 'category', 'custom_url'),
        }),
        ('✏️ Built-in Text & Overlay Editor (Bina Canva ke Edit Karein)', {
            'fields': ('badge_text', 'title', 'subtitle', 'button_text', 'text_alignment', 'text_color', 'overlay_darkness'),
        }),
        ('🔊 Pre-Installed & Custom Audio', {
            'fields': ('preset_audio', 'custom_audio', 'audio_loop'),
            'description': 'Pre-installed music choose karein ya apna MP3/WAV upload karein. Customer sound button tap karke sun sakta hai.',
        }),
        ('🕒 Info', {
            'fields': ('created_at',),
            'classes': ('collapse',),
        }),
    )

    def display_title(self, obj):
        return obj.title or obj.badge_text or f"Banner #{obj.id}"
    display_title.short_description = 'Banner'

    def banner_preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="width:96px; height:48px; object-fit:cover; border-radius:6px; border:1px solid #ddd;" />',
                obj.image.url,
            )
        if obj.animated_file:
            return format_html('<span style="font-weight:bold; color:#0f766e;">{}</span>', '🎬 Video Banner')
        return "No Media"
    banner_preview.short_description = 'Preview'

    def audio_status(self, obj):
        if obj.custom_audio:
            return "🎵 Custom Audio"
        if obj.preset_audio and obj.preset_audio != 'none':
            return f"🔊 {obj.get_preset_audio_display()}"
        if obj.animated_file:
            return "🎬 Video Sound"
        return "—"
    audio_status.short_description = 'Audio'

    def live_studio_preview(self, obj):
        if not obj or not obj.pk:
            return "Banner save karne ke baad yahan live preview dikhega."

        blur_bg = ''
        main_media = ''
        if obj.image:
            fit_css = "contain" if obj.fit_mode in ('smart_contain', 'contain') else "cover"
            if obj.fit_mode == 'smart_contain':
                blur_bg = format_html(
                    '<img src="{}" style="position:absolute; inset:0; width:100%; height:100%; '
                    'object-fit:cover; filter:blur(14px); transform:scale(1.1); opacity:0.8;" />',
                    obj.image.url,
                )
            main_media = format_html(
                '<img src="{}" style="position:relative; width:100%; height:100%; '
                'object-fit:{}; object-position:{};" />',
                obj.image.url,
                fit_css,
                obj.image_position,
            )
        elif obj.animated_file:
            main_media = format_html(
                '<div style="display:flex;align-items:center;justify-content:center;height:100%;'
                'color:#fff;font-weight:bold;">{}</div>',
                '🎬 Video Banner Active',
            )

        align_map = {'left': 'flex-start', 'center': 'center', 'right': 'flex-end'}
        text_align = obj.text_alignment or 'center'
        justify = align_map.get(text_align, 'center')
        color = obj.text_color or '#FFFFFF'

        badge_html = format_html(
            '<span style="background:#D4AF37;color:#111;font-size:11px;font-weight:800;padding:3px 10px;'
            'border-radius:999px;letter-spacing:1px;margin-bottom:6px;display:inline-block;">{}</span>',
            obj.badge_text,
        ) if obj.badge_text else ''

        title_html = format_html(
            '<div style="font-size:22px;font-weight:900;color:{};text-shadow:0 2px 8px rgba(0,0,0,0.7);">{}</div>',
            color,
            obj.title,
        ) if obj.title else ''

        subtitle_html = format_html(
            '<div style="font-size:13px;color:{};opacity:0.92;margin-top:4px;text-shadow:0 1px 4px rgba(0,0,0,0.7);">{}</div>',
            color,
            obj.subtitle,
        ) if obj.subtitle else ''

        btn_html = format_html(
            '<span style="margin-top:10px;display:inline-block;background:#D4AF37;color:#111;font-weight:800;'
            'font-size:12px;padding:6px 16px;border-radius:8px;">{}</span>',
            obj.button_text,
        ) if obj.button_text else ''

        return format_html(
            '<div style="position:relative; width:100%; max-width:720px; height:220px; border-radius:14px; '
            'overflow:hidden; background:#111; border:1px solid #ccc;">'
            '{}{}'
            '<div style="position:absolute; inset:0; background:rgba(0,0,0,{}); display:flex; flex-direction:column; '
            'justify-content:center; align-items:{}; text-align:{}; padding:20px;">'
            '{}{}{}{}'
            '</div></div>',
            blur_bg,
            main_media,
            obj.overlay_opacity_css,
            justify,
            text_align,
            badge_html,
            title_html,
            subtitle_html,
            btn_html,
        )
    live_studio_preview.short_description = 'Live Banner Preview'


# -----------------------------
# Basic Models Registration
# -----------------------------
@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name',)
    search_fields = ('name',)
    ordering = ('name',)


@admin.register(SubCategory)
class SubCategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'category')
    list_filter = ('category',)
    search_fields = ('name', 'category__name')
    list_select_related = ('category',)
    ordering = ('category__name', 'name')


@admin.register(Brand)
class BrandAdmin(admin.ModelAdmin):
    list_display = ('name',)
    search_fields = ('name',)
    ordering = ('name',)


admin.site.register(CustomerProfile)
admin.site.register(Expense)
admin.site.register(Supplier)
admin.site.register(SupplierLedger)


# -----------------------------
# 🛵 Delivery Boy Admin
# -----------------------------
@admin.register(DeliveryBoy)
class DeliveryBoyAdmin(admin.ModelAdmin):
    list_display = ('name', 'mobile_number', 'vehicle_number', 'is_active', 'joined_date')
    list_filter = ('is_active',)
    search_fields = ('name', 'mobile_number', 'vehicle_number')
    list_editable = ('is_active',)


# -----------------------------
# Product Variant & Image Gallery Inlines
# -----------------------------
class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    extra = 1
    show_change_link = True


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 3
    show_change_link = True


# -----------------------------
# Bulk Stock Update Actions
# -----------------------------
@admin.action(
    permissions=['change'],
    description="✅ Selected Out-of-Stock Products ko In-Stock karein (Stock = 50)",
)
def mark_selected_in_stock(modeladmin, request, queryset):
    prod_updated = queryset.filter(stock__lte=0).update(stock=50)
    var_updated = ProductVariant.objects.filter(product__in=queryset, stock__lte=0).update(stock=50)
    messages.success(
        request,
        f"✅ {prod_updated} products aur {var_updated} variants ka stock 50 set ho gaya!",
    )


@admin.action(
    permissions=['change'],
    description="🚀 POORE STORE ke saare Out-of-Stock ko In-Stock karein (Stock = 50)",
)
def mark_all_out_of_stock_in_stock(modeladmin, request, queryset):
    prod_updated = Product.objects.filter(stock__lte=0).update(stock=50)
    var_updated = ProductVariant.objects.filter(stock__lte=0).update(stock=50)
    messages.success(
        request,
        f"🚀 Poore store ke {prod_updated} products aur {var_updated} variants ab In-Stock (50) ho gaye!",
    )


# -----------------------------
# Product Admin (With Bulk Excel Import & Bulk Stock Actions)
# -----------------------------
@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = (
        'sku', 'product_image', 'name',
        'category', 'brand', 'price', 'stock', 'last_moment_discount'
    )
    search_fields = ('name', 'sku', 'hsn_code', 'category__name', 'brand__name')
    list_filter = ('category', 'sub_category', 'brand')
    list_select_related = ('category', 'sub_category', 'brand')
    list_editable = ('category', 'brand', 'price', 'stock', 'last_moment_discount')
    readonly_fields = ('sku', 'last_updated_by', 'updated_at')
    inlines = [ProductVariantInline, ProductImageInline]
    list_per_page = 20
    actions = [mark_selected_in_stock, mark_all_out_of_stock_in_stock]

    def product_image(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="width:50px; height:50px; '
                'object-fit:cover; border-radius:5px;" />',
                obj.image.url
            )
        return "No Image"
    product_image.short_description = 'Image'

    def save_model(self, request, obj, form, change):
        obj.last_updated_by = request.user
        super().save_model(request, obj, form, change)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                'bulk-excel-import/',
                self.admin_site.admin_view(self.excel_import_view),
                name='product_bulk_excel_import',
            ),
        ]
        return custom_urls + urls

    def excel_import_view(self, request):
        if not (self.has_add_permission(request) or self.has_change_permission(request)):
            raise PermissionDenied

        if request.method == 'POST':
            excel_file = request.FILES.get('excel_file')
            if not excel_file:
                messages.error(request, "Please select a CSV or Excel file to upload.")
                return HttpResponseRedirect(request.path)

            filename = excel_file.name.lower()
            try:
                if filename.endswith('.csv'):
                    df = pd.read_csv(excel_file)
                elif filename.endswith(('.xlsx', '.xls')):
                    df = pd.read_excel(excel_file)
                else:
                    messages.error(request, "Unsupported file format. Please upload .csv, .xlsx, or .xls.")
                    return HttpResponseRedirect(request.path)

                df.columns = [str(col).strip().lower() for col in df.columns]

                if 'name' not in df.columns:
                    messages.error(request, "Missing required 'name' column in the uploaded file.")
                    return HttpResponseRedirect(request.path)

                def clean_text(val, default=''):
                    if pd.isna(val):
                        return default
                    text = re.sub(r'\s+', ' ', str(val)).strip()
                    return text if text else default

                def clean_decimal(val, default=Decimal('0.00')):
                    if pd.isna(val):
                        return default
                    raw = str(val).strip().replace(',', '').replace('₹', '')
                    if not raw:
                        return default
                    try:
                        return Decimal(raw).quantize(Decimal('0.01'))
                    except InvalidOperation:
                        raise ValueError(f"Invalid numeric value: '{val}'")

                def clean_int(val, default=0):
                    if pd.isna(val) or str(val).strip() == '':
                        return default
                    return int(float(str(val).strip().replace(',', '')))

                brand_cache = {}
                category_cache = {}
                subcategory_cache = {}
                created_count = 0
                updated_count = 0
                row_errors = []

                for index, row in df.iterrows():
                    try:
                        clean_name = clean_text(row.get('name')).title()
                        if not clean_name:
                            continue

                        sku_val = clean_text(row.get('sku')) or None
                        brand_name = clean_text(row.get('brand'), 'General').title()
                        category_name = clean_text(row.get('category'), 'Essentials').title()
                        subcat_name = clean_text(
                            row.get('sub_category', row.get('subcategory'))
                        ).title()

                        if brand_name not in brand_cache:
                            brand_cache[brand_name], _ = Brand.objects.get_or_create(name=brand_name)
                        if category_name not in category_cache:
                            category_cache[category_name], _ = Category.objects.get_or_create(name=category_name)

                        category_obj = category_cache[category_name]
                        subcat_obj = None
                        if subcat_name:
                            sub_key = (category_obj.id, subcat_name)
                            if sub_key not in subcategory_cache:
                                subcategory_cache[sub_key], _ = SubCategory.objects.get_or_create(
                                    category=category_obj,
                                    name=subcat_name,
                                )
                            subcat_obj = subcategory_cache[sub_key]

                        price = clean_decimal(row.get('price'), Decimal('0.00'))
                        mrp = clean_decimal(row.get('mrp'), price)
                        stock = clean_int(row.get('stock'), 10)
                        last_moment_discount = clean_decimal(
                            row.get('last_moment_discount'), Decimal('0.00')
                        )

                        product = None
                        if sku_val:
                            product = Product.objects.filter(sku__iexact=sku_val).first()
                        if product is None:
                            product = Product.objects.filter(name__iexact=clean_name).first()

                        is_new = product is None
                        if is_new:
                            product = Product()

                        product.name = clean_name
                        if sku_val:
                            product.sku = sku_val
                        product.brand = brand_cache[brand_name]
                        product.category = category_obj
                        if subcat_obj is not None:
                            product.sub_category = subcat_obj
                        product.price = price
                        product.mrp = mrp
                        product.stock = stock
                        product.last_moment_discount = last_moment_discount
                        product.last_updated_by = request.user

                        hsn_val = clean_text(row.get('hsn_code'))
                        if hsn_val:
                            product.hsn_code = hsn_val

                        desc_val = clean_text(row.get('description'))
                        if desc_val:
                            product.description = desc_val

                        color_val = clean_text(row.get('color'))
                        if color_val:
                            product.color = color_val

                        size_val = clean_text(row.get('size'))
                        if size_val:
                            product.size = size_val

                        image_url = clean_text(row.get('image_url'))
                        if image_url and image_url.lower().startswith(('http://', 'https://')):
                            img_file = download_image_from_url(image_url, name_hint=clean_name)
                            if img_file:
                                product.image = img_file

                        product.save()
                        if is_new:
                            created_count += 1
                        else:
                            updated_count += 1

                    except Exception as row_err:
                        row_errors.append(f"Row {index + 2}: {row_err}")

                messages.success(
                    request,
                    f"✨ Import complete! Created: {created_count}, Updated: {updated_count}, Errors: {len(row_errors)}"
                )
                if row_errors:
                    messages.warning(
                        request,
                        "First errors: " + " | ".join(row_errors[:5])
                    )
                return HttpResponseRedirect("../")

            except Exception as e:
                messages.error(request, f"❌ Error reading file: {e}")

        context = {
            **self.admin_site.each_context(request),
            'title': 'Bulk Import Products via Excel',
        }
        return TemplateResponse(request, "admin/excel_import_form.html", context)


# -----------------------------
# Store Settings Admin
# -----------------------------
@admin.register(StoreSetting)
class StoreSettingAdmin(admin.ModelAdmin):
    list_display = ('store_name', 'phone', 'gstin')


# -----------------------------
# Coupon Admin
# -----------------------------
@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = ['code', 'discount_percentage', 'min_order_amount', 'is_active', 'valid_to']
    list_filter = ['is_active', 'valid_to']
    search_fields = ['code']

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return ('code',)
        return ()


# -----------------------------
# Custom Admin Action: Shipping Labels
# -----------------------------
@admin.action(description="Print Shipping Labels (4x6 Thermal Format)")
def print_shipping_labels(modeladmin, request, queryset):
    template_path = 'admin/products/shipping_label.html'
    orders = queryset.select_related('delivery_boy').prefetch_related('items')
    context = {'orders': orders}
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="shipping_labels.pdf"'
    template = get_template(template_path)
    html = template.render(context)
    pisa_status = pisa.CreatePDF(html, dest=response)
    if pisa_status.err:
        return HttpResponse('Error generating label', status=500)
    return response


# -----------------------------
# Order Items Inline
# -----------------------------
class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ('product_name', 'price', 'quantity')


# -----------------------------
# Order Admin
# -----------------------------
@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        'order_id', 'customer_name', 'mobile_number',
        'total_amount', 'payment_status', 'status', 'delivery_boy', 'created_at'
    )
    list_filter = ('status', 'payment_status', 'delivery_boy', 'created_at')
    search_fields = ('order_id', 'customer_name', 'mobile_number', '=id')
    list_select_related = ('delivery_boy', 'applied_coupon')
    inlines = [OrderItemInline]
    actions = [print_shipping_labels]
    list_editable = ('status', 'delivery_boy')


# -----------------------------
# Custom User Admin
# -----------------------------
class ProfileInline(admin.StackedInline):
    model = CustomerProfile
    can_delete = False


class CustomUserAdmin(UserAdmin):
    inlines = (ProfileInline,)


admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)


# -----------------------------
# Review Admin
# -----------------------------
@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ('product', 'user', 'rating', 'short_comment', 'created_at')
    list_filter = ('rating', 'created_at')
    search_fields = ('product__name', 'user__username', 'comment')
    list_select_related = ('product', 'user')

    def short_comment(self, obj):
        if obj.comment and len(obj.comment) > 60:
            return f"{obj.comment[:60]}..."
        return obj.comment or "-"
    short_comment.short_description = 'Comment'


# -----------------------------
# Serviceable Pincode Admin
# -----------------------------
@admin.register(ServiceablePincode)
class ServiceablePincodeAdmin(admin.ModelAdmin):
    list_display = ('pincode', 'city_name', 'branch_name', 'is_serviceable', 'delivery_estimate')
    search_fields = ('pincode', 'city_name', 'branch_name')
    list_filter = ('is_serviceable', 'city_name', 'branch_name')
