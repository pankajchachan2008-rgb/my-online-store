import base64
import csv
import difflib
import json
import os
import re
import secrets
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO

import barcode
import qrcode
import requests
from barcode.writer import ImageWriter
from xhtml2pdf import pisa

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required, permission_required, user_passes_test
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.postgres.search import TrigramSimilarity
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Avg, Count, ExpressionWrapper, F, FloatField, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

# Security & Rate Limiting
from django_ratelimit.decorators import ratelimit

# REST Framework Imports
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

# Celery Tasks
from .tasks import (
    send_brevo_email_task,
    send_brevo_whatsapp_task,
    test_background_task,
)

# Local Imports (Models, Forms, Serializers)
from .forms import CustomRegisterForm
from .models import (
    Address,
    Banner,
    Brand,
    Category,
    Coupon,
    CustomerLedger,
    CustomerProfile,
    DeliveryBoy,
    Expense,
    OTPVerification,
    Order,
    OrderItem,
    Product,
    ProductVariant,
    Review,
    ServiceablePincode,
    StoreSetting,
    SubCategory,
    Supplier,
    SupplierLedger,
    WalletTransaction,
    Wishlist,
)
from .serializers import OrderSerializer

TWO_PLACES = Decimal('0.01')
GST_DIVISOR = Decimal('1.18')
OTP_EXPIRY_MINUTES = 10
MAX_OTP_ATTEMPTS = 5


# ==========================================
# 🔧 INTERNAL HELPERS
# ==========================================
def _to_decimal(value, default=Decimal('0.00')):
    if value is None or str(value).strip() == '':
        return default
    try:
        return Decimal(str(value).strip()).quantize(TWO_PLACES)
    except (InvalidOperation, ValueError, TypeError):
        return default


def _generate_otp(digits=6):
    low = 10 ** (digits - 1)
    high = (10 ** digits) - 1
    return str(secrets.randbelow(high - low + 1) + low)


def _safe_redirect_url(request, fallback='home'):
    referer = request.META.get('HTTP_REFERER')
    if referer and url_has_allowed_host_and_scheme(
        url=referer,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return referer
    return reverse(fallback)


def _parse_cart_key(cart_key):
    parts = str(cart_key).split('_')
    product_id = int(parts[0]) if parts and parts[0].isdigit() else None
    variant_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    return product_id, variant_id


def _load_live_cart(request):
    """
    Rebuilds cart items using live Product / ProductVariant prices and stock from DB.
    Automatically removes deleted products/variants and keeps session synced.
    """
    cart = request.session.get('cart', {})
    if not isinstance(cart, dict):
        cart = {}

    product_ids = set()
    variant_ids = set()
    for key in cart.keys():
        pid, vid = _parse_cart_key(key)
        if pid:
            product_ids.add(pid)
        if vid:
            variant_ids.add(vid)

    products_map = Product.objects.in_bulk(product_ids)
    variants_map = ProductVariant.objects.select_related('product').in_bulk(variant_ids)

    items = []
    subtotal = Decimal('0.00')
    total_mrp = Decimal('0.00')
    hidden_discount_total = Decimal('0.00')
    total_qty = 0
    cart_modified = False

    for key, entry in list(cart.items()):
        if not isinstance(entry, dict):
            cart.pop(key, None)
            cart_modified = True
            continue

        pid, vid = _parse_cart_key(key)
        product = products_map.get(pid) if pid else None
        if not product:
            cart.pop(key, None)
            cart_modified = True
            continue

        try:
            qty = int(entry.get('quantity', 0))
        except (ValueError, TypeError):
            qty = 0
        if qty < 1:
            cart.pop(key, None)
            cart_modified = True
            continue

        variant = None
        if vid is not None:
            variant = variants_map.get(vid)
            if not variant or variant.product_id != product.id:
                cart.pop(key, None)
                cart_modified = True
                continue
            item_name = f"{product.name} ({variant.size_name})"
            unit_price = _to_decimal(variant.price)
            available_stock = variant.stock
        else:
            item_name = product.name
            unit_price = _to_decimal(product.price)
            available_stock = product.stock

        # Keep session cached metadata in sync with DB
        if (
            entry.get('name') != item_name
            or _to_decimal(entry.get('price')) != unit_price
            or entry.get('quantity') != qty
        ):
            cart[key] = {'name': item_name, 'price': float(unit_price), 'quantity': qty}
            cart_modified = True

        line_total = (unit_price * qty).quantize(TWO_PLACES)
        subtotal += line_total
        total_qty += qty

        if variant is None and product.mrp and _to_decimal(product.mrp) > unit_price:
            total_mrp += (_to_decimal(product.mrp) * qty).quantize(TWO_PLACES)
        else:
            total_mrp += line_total

        lmd = _to_decimal(getattr(product, 'last_moment_discount', 0))
        if lmd > Decimal('0.00'):
            # Never discount more than unit_price per item
            effective_lmd = min(lmd, unit_price)
            hidden_discount_total += (effective_lmd * qty).quantize(TWO_PLACES)

        items.append({
            'key': str(key),
            'product': product,
            'variant': variant,
            'name': item_name,
            'unit_price': unit_price,
            'quantity': qty,
            'total_price': line_total,
            'available_stock': available_stock,
        })

    if cart_modified:
        request.session['cart'] = cart
        request.session.modified = True

    return {
        'cart': cart,
        'items': items,
        'subtotal': subtotal.quantize(TWO_PLACES),
        'total_mrp': total_mrp.quantize(TWO_PLACES),
        'hidden_discount_total': hidden_discount_total.quantize(TWO_PLACES),
        'total_qty': total_qty,
    }


def _restore_order_stock(order):
    """Restores product or variant stock when an order is cancelled."""
    for oi in order.items.all():
        match = re.match(r'^(.*)\s+\(([^()]+)\)$', oi.product_name.strip())
        if match:
            base_name, size_name = match.group(1).strip(), match.group(2).strip()
            variant = (
                ProductVariant.objects.select_for_update()
                .filter(product__name__iexact=base_name, size_name__iexact=size_name)
                .first()
            )
            if variant:
                variant.stock = (variant.stock or 0) + oi.quantity
                variant.save(update_fields=['stock'])
                continue

        product = Product.objects.select_for_update().filter(name__iexact=oi.product_name.strip()).first()
        if product:
            product.stock = (product.stock or 0) + oi.quantity
            product.save(update_fields=['stock'])


# ==========================================
# 📧 HELPER FUNCTIONS (BREVO API + CELERY FALLBACK)
# ==========================================
def send_brevo_api_email(subject, message, to_email):
    """Triggers Brevo email asynchronously via Celery, with safe sync fallback if Redis is down."""
    if not to_email:
        return None
    try:
        send_brevo_email_task.delay(subject, message, to_email)
        return 202
    except Exception as e:
        print(f"Celery unavailable, sending email synchronously: {e}")
        try:
            return send_brevo_email_task(subject, message, to_email)
        except Exception as sync_err:
            print(f"Synchronous Brevo email error: {sync_err}")
            return None


def send_brevo_whatsapp(mobile_number, message_text):
    """Triggers Brevo WhatsApp message asynchronously via Celery, with safe sync fallback."""
    if not mobile_number:
        return None
    try:
        send_brevo_whatsapp_task.delay(mobile_number, message_text)
        return 202
    except Exception as e:
        print(f"Celery unavailable, sending WhatsApp synchronously: {e}")
        try:
            return send_brevo_whatsapp_task(mobile_number, message_text)
        except Exception as sync_err:
            print(f"Synchronous Brevo WhatsApp error: {sync_err}")
            return None


# ==========================================
# 🏠 1. HOMEPAGE & CATALOG VIEWS
# ==========================================
def product_list(request):
    categories = Category.objects.all().order_by('name')
    brands = Brand.objects.all().order_by('name')
    products = Product.objects.select_related('brand', 'category').prefetch_related('variants')
    all_banners = list(
        Banner.objects.filter(is_active=True).select_related('category').order_by('display_order', '-id')
    )
    hero_banners = [b for b in all_banners if b.placement == 'hero']
    mid_banners = [b for b in all_banners if b.placement == 'mid_page']
    bottom_banners = [b for b in all_banners if b.placement == 'bottom_promo']
    banners = hero_banners

    search_query = request.GET.get('search', '').strip(' .')
    sort = request.GET.get('sort')
    category_id = request.GET.get('category')
    brand_id = request.GET.get('brand')

    discount = request.GET.get('discount')
    rating = request.GET.get('rating')
    availability = request.GET.get('availability')
    min_price = request.GET.get('min_price')
    max_price = request.GET.get('max_price')

    used_fuzzy_ranking = False

    if search_query:
        exact_matches = products.filter(
            Q(name__icontains=search_query)
            | Q(category__name__icontains=search_query)
            | Q(brand__name__icontains=search_query)
            | Q(description__icontains=search_query)
        ).distinct()

        if exact_matches.exists():
            products = exact_matches
        else:
            if connection.vendor == 'postgresql':
                products = (
                    products.annotate(similarity=TrigramSimilarity('name', search_query))
                    .filter(similarity__gt=0.15)
                    .order_by('-similarity')
                )
                used_fuzzy_ranking = True
            else:
                all_product_names = Product.objects.values_list('name', flat=True)
                closest_matches = difflib.get_close_matches(search_query, all_product_names, n=8, cutoff=0.4)
                if closest_matches:
                    products = products.filter(name__in=closest_matches)
                else:
                    products = products.none()

    active_category = active_brand = None
    if category_id:
        try:
            active_category = int(category_id)
            products = products.filter(category_id=active_category)
        except ValueError:
            pass

    if brand_id:
        try:
            active_brand = int(brand_id)
            products = products.filter(brand_id=active_brand)
        except ValueError:
            pass

    if discount:
        try:
            discount_val = float(discount)
            products = products.filter(mrp__isnull=False, mrp__gt=0).annotate(
                calc_discount=ExpressionWrapper(
                    (F('mrp') - F('price')) * 100.0 / F('mrp'),
                    output_field=FloatField(),
                )
            ).filter(calc_discount__gte=discount_val)
        except (ValueError, TypeError):
            pass

    if rating:
        try:
            products = products.annotate(avg_rating=Avg('reviews__rating')).filter(avg_rating__gte=float(rating))
        except (ValueError, TypeError):
            pass

    if availability == 'in_stock':
        products = products.filter(Q(stock__gt=0) | Q(variants__stock__gt=0))

    if min_price:
        try:
            products = products.filter(price__gte=Decimal(min_price))
        except (InvalidOperation, ValueError, TypeError):
            pass
    if max_price:
        try:
            products = products.filter(price__lte=Decimal(max_price))
        except (InvalidOperation, ValueError, TypeError):
            pass

    products = products.distinct()
    if sort == 'low_to_high':
        products = products.order_by('price')
    elif sort == 'high_to_low':
        products = products.order_by('-price')
    elif not used_fuzzy_ranking:
        products = products.order_by('-id')

    paginator = Paginator(products, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    params = request.GET.copy()
    params.pop('page', None)
    querystring = params.urlencode()

    context = {
        'products': page_obj,
        'categories': categories,
        'brands': brands,
        'banners': banners,
        'hero_banners': hero_banners,
        'mid_banners': mid_banners,
        'bottom_banners': bottom_banners,
        'active_category': active_category,
        'active_brand': active_brand,
        'search_query': search_query,
        'current_sort': sort,
        'active_discount': discount,
        'active_rating': rating,
        'active_availability': availability,
        'min_price': min_price,
        'max_price': max_price,
        'querystring': querystring,
    }
    return render(request, 'products/product_list.html', context)


def product_detail(request, product_id):
    product = get_object_or_404(
        Product.objects.select_related('brand', 'category').prefetch_related('variants', 'gallery_images'),
        id=product_id,
    )

    if request.method == 'POST':
        if not request.user.is_authenticated:
            return redirect('login')

        raw_rating = request.POST.get('rating', '').strip()
        comment = request.POST.get('comment', '').strip()
        review_image = request.FILES.get('review_image')

        try:
            rating_val = int(raw_rating)
            if not (1 <= rating_val <= 5):
                raise ValueError("Rating out of range")
        except (ValueError, TypeError):
            messages.error(request, "Kripya 1 se 5 ke beech valid star rating select karein.")
            return redirect('product_detail', product_id=product.id)

        Review.objects.create(
            product=product,
            user=request.user,
            rating=rating_val,
            comment=comment,
            image=review_image,
        )
        messages.success(request, "✅ Aapka review submit ho gaya!")
        return redirect('product_detail', product_id=product.id)

    reviews = list(product.reviews.select_related('user').order_by('-created_at'))
    review_count = len(reviews)
    avg_rating = round(sum(r.rating for r in reviews) / review_count, 1) if review_count else 0

    if product.category:
        similar_products = (
            Product.objects.filter(category=product.category)
            .exclude(id=product.id)
            .select_related('brand')
            .prefetch_related('variants')[:4]
        )
    else:
        similar_products = Product.objects.none()

    return render(request, 'products/product_detail.html', {
        'product': product,
        'reviews': reviews,
        'similar_products': similar_products,
        'avg_rating': avg_rating,
        'review_count': review_count,
    })


# ==========================================
# 🛒 2. CART & CHECKOUT VIEWS
# ==========================================
def _add_item_to_cart(request, product_id):
    """Shared validated Add-to-Cart logic for HTML forms and JSON AJAX calls."""
    product = get_object_or_404(Product, id=product_id)
    cart = request.session.get('cart', {})
    if not isinstance(cart, dict):
        cart = {}

    is_json = 'application/json' in (request.content_type or '')
    is_ajax = is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if is_json:
        try:
            data = json.loads(request.body.decode('utf-8') or '{}')
        except (json.JSONDecodeError, ValueError, TypeError):
            data = {}
        variant_id = data.get('variant_id') or None
        raw_qty = data.get('quantity', 1)
    else:
        variant_id = request.POST.get('variant_id') or None
        raw_qty = request.POST.get('quantity', 1)

    try:
        qty = int(raw_qty)
    except (ValueError, TypeError):
        qty = 1
    qty = max(1, min(qty, 99))

    if variant_id:
        variant = get_object_or_404(ProductVariant, id=variant_id, product=product)
        cart_key = f"{product.id}_{variant.id}"
        item_name = f"{product.name} ({variant.size_name})"
        item_price = float(_to_decimal(variant.price))
        available_stock = variant.stock or 0
    else:
        cart_key = str(product.id)
        item_name = product.name
        item_price = float(_to_decimal(product.price))
        available_stock = product.stock or 0

    existing_qty = 0
    if cart_key in cart and isinstance(cart[cart_key], dict):
        try:
            existing_qty = max(0, int(cart[cart_key].get('quantity', 0)))
        except (ValueError, TypeError):
            existing_qty = 0

    new_qty = existing_qty + qty
    if available_stock <= 0:
        err_msg = f"'{item_name}' abhi out of stock hai."
        if is_ajax:
            return JsonResponse({'error': err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect(_safe_redirect_url(request))

    if new_qty > available_stock:
        err_msg = f"'{item_name}' ke sirf {available_stock} units stock mein available hain."
        if is_ajax:
            return JsonResponse({'error': err_msg}, status=400)
        messages.error(request, err_msg)
        return redirect(_safe_redirect_url(request))

    cart[cart_key] = {'name': item_name, 'price': item_price, 'quantity': new_qty}
    request.session['cart'] = cart
    request.session.modified = True

    if is_ajax:
        return cart_summary_ajax(request)

    if request.POST.get('buy_now'):
        return redirect('checkout')

    messages.success(request, f"🛒 {item_name} cart mein add hua!")
    return redirect(_safe_redirect_url(request))


@csrf_exempt
@require_POST
def add_to_cart(request, product_id):
    return _add_item_to_cart(request, product_id)


@never_cache
def cart_detail(request):
    cart_data = _load_live_cart(request)
    return render(request, 'products/cart_detail.html', {
        'cart_items': cart_data['items'],
        'cart_total': cart_data['subtotal'],
    })


@never_cache
def checkout_page(request):
    cart_data = _load_live_cart(request)
    if not cart_data['items']:
        messages.warning(request, "Aapka cart khali hai!")
        return redirect('home')

    subtotal = cart_data['subtotal']
    total_mrp = cart_data['total_mrp']
    hidden_discount_total = cart_data['hidden_discount_total']
    cart_items = cart_data['items']

    profile = None
    if request.user.is_authenticated:
        profile, _ = CustomerProfile.objects.get_or_create(user=request.user)

    regular_discount = max(Decimal('0.00'), (total_mrp - subtotal).quantize(TWO_PLACES))
    payable_subtotal = max(Decimal('0.00'), (subtotal - hidden_discount_total).quantize(TWO_PLACES))

    if payable_subtotal < Decimal('500.00'):
        delivery_fee = Decimal('30.00')
    elif payable_subtotal <= Decimal('699.00'):
        delivery_fee = Decimal('20.00')
    elif payable_subtotal <= Decimal('999.00'):
        delivery_fee = Decimal('15.00')
    else:
        delivery_fee = Decimal('0.00')

    final_total = (payable_subtotal + delivery_fee).quantize(TWO_PLACES)
    total_savings = (regular_discount + hidden_discount_total).quantize(TWO_PLACES)

    if request.method == 'POST':
        address_id = request.POST.get('address_id')
        if address_id and request.user.is_authenticated:
            selected_address = get_object_or_404(Address, id=address_id, user=request.user)
            name = selected_address.name.strip()
            mobile = selected_address.mobile_number.strip()
            address = (
                f"{selected_address.full_address}, {selected_address.locality}, "
                f"{selected_address.city}, {selected_address.state} - {selected_address.pincode}"
            )
        else:
            name = (request.POST.get('name') or '').strip()
            mobile = (request.POST.get('mobile_number') or '').strip()
            address = (request.POST.get('address') or '').strip()

        if not name or not mobile or not address:
            messages.error(request, "Kripya apna Naam, Mobile Number aur Address sahi se bharein.")
            return redirect('checkout')

        customer_email = (
            request.user.email
            if request.user.is_authenticated and request.user.email
            else (request.POST.get('email') or '').strip() or None
        )

        # Apply coupon against payable_subtotal (matches check_coupon_ajax)
        promo_code = (request.POST.get('promo_code') or '').strip().upper()
        active_coupon = None
        coupon_discount_applied = Decimal('0.00')

        if promo_code:
            coupon = Coupon.objects.filter(code=promo_code, is_active=True).first()
            if coupon:
                now = timezone.now()
                min_order_amt = _to_decimal(coupon.min_order_amount)
                if (
                    (not coupon.valid_from or now >= coupon.valid_from)
                    and (not coupon.valid_to or now <= coupon.valid_to)
                    and (payable_subtotal >= min_order_amt)
                ):
                    coupon_discount_applied = (
                        (payable_subtotal * Decimal(coupon.discount_percentage)) / Decimal('100')
                    ).quantize(TWO_PLACES)
                    if coupon.max_discount_amount is not None:
                        max_disc = _to_decimal(coupon.max_discount_amount)
                        if coupon_discount_applied > max_disc:
                            coupon_discount_applied = max_disc
                    coupon_discount_applied = min(coupon_discount_applied, payable_subtotal)
                    final_total = max(Decimal('0.00'), (final_total - coupon_discount_applied).quantize(TWO_PLACES))
                    active_coupon = coupon

        use_wallet = request.POST.get('use_wallet') == 'on'
        wallet_deducted = Decimal('0.00')
        delivery_otp_code = _generate_otp(4)

        try:
            with transaction.atomic():
                # 1. Lock and verify stock for every Product & ProductVariant
                product_ids = sorted({item['product'].id for item in cart_items})
                variant_ids = sorted({item['variant'].id for item in cart_items if item['variant']})

                locked_products = {
                    p.id: p for p in Product.objects.select_for_update().filter(id__in=product_ids)
                }
                locked_variants = {
                    v.id: v for v in ProductVariant.objects.select_for_update().filter(id__in=variant_ids)
                }

                for item in cart_items:
                    qty = item['quantity']
                    if item['variant']:
                        v_obj = locked_variants.get(item['variant'].id)
                        if not v_obj or (v_obj.stock or 0) < qty:
                            avail = v_obj.stock if v_obj else 0
                            raise ValueError(f"'{item['name']}' ke sirf {avail} units available hain.")
                    else:
                        p_obj = locked_products.get(item['product'].id)
                        if not p_obj or (p_obj.stock or 0) < qty:
                            avail = p_obj.stock if p_obj else 0
                            raise ValueError(f"'{item['name']}' ke sirf {avail} units available hain.")

                # 2. Lock and deduct wallet balance atomically
                if use_wallet and request.user.is_authenticated:
                    locked_profile = CustomerProfile.objects.select_for_update().filter(user=request.user).first()
                    if locked_profile and _to_decimal(locked_profile.wallet_balance) > Decimal('0.00'):
                        current_wallet = _to_decimal(locked_profile.wallet_balance)
                        if current_wallet >= final_total:
                            wallet_deducted = final_total
                            new_wallet_bal = (current_wallet - final_total).quantize(TWO_PLACES)
                            final_total = Decimal('0.00')
                        else:
                            wallet_deducted = current_wallet
                            final_total = (final_total - current_wallet).quantize(TWO_PLACES)
                            new_wallet_bal = Decimal('0.00')
                        locked_profile.wallet_balance = new_wallet_bal
                        locked_profile.save(update_fields=['wallet_balance'])

                payment_status = 'Paid' if final_total == Decimal('0.00') else 'Pending'

                # 3. Create Order
                order = Order.objects.create(
                    user=request.user if request.user.is_authenticated else None,
                    customer_name=name,
                    mobile_number=mobile,
                    email=customer_email,
                    address=address,
                    total_amount=final_total,
                    applied_coupon=active_coupon,
                    status='Pending',
                    payment_status=payment_status,
                    payment_mode=(request.POST.get('payment_mode') or 'Cash on Delivery (COD)').strip(),
                    delivery_otp=delivery_otp_code,
                )

                # 4. Ledger entry only when a balance remains payable
                if final_total > Decimal('0.00'):
                    CustomerLedger.objects.create(
                        customer_name=name,
                        mobile_number=mobile,
                        transaction_type='DEBIT',
                        amount=final_total,
                        description=f"Auto-entry from Online Order #{order.id}",
                    )

                if wallet_deducted > Decimal('0.00') and request.user.is_authenticated:
                    WalletTransaction.objects.create(
                        user=request.user,
                        transaction_type='DEBIT',
                        amount=wallet_deducted,
                        description=f"Used for Order #{order.id}",
                    )

                # 5. Create OrderItems & deduct stock (variant stock OR product stock)
                for item in cart_items:
                    OrderItem.objects.create(
                        order=order,
                        product_name=item['name'],
                        price=item['unit_price'],
                        quantity=item['quantity'],
                    )
                    if item['variant']:
                        v_obj = locked_variants[item['variant'].id]
                        v_obj.stock = max(0, (v_obj.stock or 0) - item['quantity'])
                        v_obj.save(update_fields=['stock'])
                    else:
                        p_obj = locked_products[item['product'].id]
                        p_obj.stock = max(0, (p_obj.stock or 0) - item['quantity'])
                        p_obj.save(update_fields=['stock'])

        except ValueError as stock_err:
            messages.error(request, str(stock_err))
            return redirect('cart_detail')

        # Clear cart immediately after DB transaction commits
        request.session['cart'] = {}
        request.session['last_order_id'] = order.id
        request.session.modified = True

        # Send WhatsApp & Email notifications outside DB transaction (never crashes checkout)
        order_items_list = [
            f"- {item['name']} (x{item['quantity']}) : ₹{item['total_price']}" for item in cart_items
        ]
        items_str = "\n".join(order_items_list)
        coupon_text = f"\n*Coupon Discount:* ₹{coupon_discount_applied}" if coupon_discount_applied > 0 else ""
        wa_text = (
            f"📢 *Naya Order Aaya Hai!*\n\n*Order ID:* #{order.id}\n*Customer:* {name}\n"
            f"*Mobile:* {mobile}\n*Address:* {address}\n\n*Items:*\n{items_str}\n"
            f"*Delivery Charge:* ₹{delivery_fee}{coupon_text}\n*Wallet Used:* ₹{wallet_deducted}\n"
            f"*Total Payable:* ₹{final_total}"
        )
        whatsapp_url = f"https://wa.me/917357073316?{urlencode({'text': wa_text})}"

        tracking_link = "https://www.cgsmart.in/track-order/"
        customer_wa_msg = (
            f"🎉 Namaste {name}!\n\nAapka CGSmart order *#{order.id}* successfully receive ho gaya hai!\n"
            f"💰 Total Amount: ₹{final_total}\n\n🔑 *AAPKA DELIVERY OTP:* *{delivery_otp_code}*\n"
            f"*(Yeh 4-digit OTP order milne par delivery boy ko dena hai)*\n\n⚡ Expected Delivery: 10 Mins - 1 Hour (Nohar)\n"
            f"📦 Track order: {tracking_link}\n\nThank you for shopping with Chachan General Store!"
        )
        send_brevo_whatsapp(mobile, customer_wa_msg)

        if customer_email:
            safe_name = escape(name)
            email_html = f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e2e8f0; border-radius: 8px;">
                <h2 style="color: #002D62; margin-top: 0;">Order Confirmation #{order.id}</h2>
                <p>Hello <strong>{safe_name}</strong>,</p>
                <p>Aapka order successfully receive ho gaya hai aur is waqt packing mein hai!</p>
                <div style="background: #f8fafc; padding: 15px; border-radius: 6px; margin: 20px 0; border-left: 4px solid #D4AF37;">
                    <p style="margin: 0; font-size: 14px; color: #64748B;">YOUR SECRET DELIVERY OTP</p>
                    <h1 style="margin: 5px 0 0 0; color: #002D62; letter-spacing: 5px;">{delivery_otp_code}</h1>
                    <p style="margin: 5px 0 0 0; font-size: 12px; color: #e11d48;">*Yeh 4-digit OTP delivery ke waqt delivery partner ko batana zaroori hai.*</p>
                </div>
                <p><strong>Total Amount Payable:</strong> ₹{final_total}</p>
                <p><a href="{tracking_link}" style="background: #002D62; color: #fff; padding: 10px 20px; text-decoration: none; border-radius: 5px; display: inline-block; margin-top: 10px;">Track Your Order Live</a></p>
            </div>"""
            send_brevo_api_email(f"Order Confirmation & Delivery OTP - Order #{order.id}", email_html, customer_email)

        return render(request, 'products/order_success.html', {'order': order, 'whatsapp_url': whatsapp_url})

    saved_addresses = Address.objects.filter(user=request.user) if request.user.is_authenticated else []
    return render(request, 'products/checkout.html', {
        'cart_total': subtotal,
        'total_mrp': total_mrp,
        'regular_discount': regular_discount,
        'hidden_discount_total': hidden_discount_total,
        'delivery_fee': delivery_fee,
        'final_total': final_total,
        'total_savings': total_savings,
        'saved_addresses': saved_addresses,
        'profile': profile,
    })


def check_coupon_ajax(request):
    code = request.GET.get('code', '').strip().upper()
    cart_total = _to_decimal(request.GET.get('cart_total', 0))

    if not code:
        return JsonResponse({'status': 'not_found', 'message': 'Please enter a coupon code.'})
    coupon = Coupon.objects.filter(code=code, is_active=True).first()
    if not coupon:
        return JsonResponse({'status': 'not_found', 'message': 'Invalid or expired coupon code.'})

    now = timezone.now()
    if coupon.valid_from and now < coupon.valid_from:
        return JsonResponse({'status': 'error', 'message': 'Coupon is not yet active.'})
    if coupon.valid_to and now > coupon.valid_to:
        return JsonResponse({'status': 'error', 'message': 'Coupon has expired.'})

    min_order = _to_decimal(coupon.min_order_amount)
    if cart_total < min_order:
        return JsonResponse({'status': 'error', 'message': f'Min. order amount of ₹{min_order} required.'})

    discount_amount = ((cart_total * Decimal(coupon.discount_percentage)) / Decimal('100')).quantize(TWO_PLACES)
    if coupon.max_discount_amount is not None:
        max_disc = _to_decimal(coupon.max_discount_amount)
        if discount_amount > max_disc:
            discount_amount = max_disc
    discount_amount = min(discount_amount, cart_total)

    return JsonResponse({
        'status': 'found',
        'discount_percentage': coupon.discount_percentage,
        'discount_amount': float(discount_amount),
        'message': f'Coupon {code} applied successfully!',
    })


# ==========================================
# 🔐 3. AUTHENTICATION & OTP LOGIN VIEWS
# ==========================================
@ratelimit(key='ip', rate='10/m', block=True)
def register_page(request):
    if request.method == 'POST':
        form = CustomRegisterForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.is_active = False
            user.save()
            otp = _generate_otp(6)
            OTPVerification.objects.filter(user=user).delete()
            OTPVerification.objects.create(user=user, otp=otp)
            send_brevo_api_email('CGSmart - Account Verification OTP', f'Aapka OTP hai: {otp}', user.email)
            request.session['verify_user_id'] = user.id
            request.session['verify_otp_attempts'] = 0
            messages.success(request, 'Account successfully ban gaya hai! Kripya OTP daalein.')
            return redirect('verify_otp')
    else:
        form = CustomRegisterForm()
    return render(request, 'registration/register.html', {'form': form})


@ratelimit(key='ip', rate='10/m', block=True)
def verify_otp(request):
    user_id = request.session.get('verify_user_id')
    if not user_id:
        return redirect('login')
    user = get_object_or_404(User, id=user_id)

    if request.method == 'POST':
        attempts = request.session.get('verify_otp_attempts', 0)
        if attempts >= MAX_OTP_ATTEMPTS:
            OTPVerification.objects.filter(user=user).delete()
            request.session.pop('verify_user_id', None)
            request.session.pop('verify_otp_attempts', None)
            messages.error(request, 'Bahut saare galat attempts! Kripya dobara register karein ya support se sampark karein.')
            return redirect('login')

        entered_otp = request.POST.get('otp', '').strip()
        otp_obj = OTPVerification.objects.filter(user=user, is_verified=False).last()

        if not otp_obj or (timezone.now() - otp_obj.created_at) > timedelta(minutes=OTP_EXPIRY_MINUTES):
            messages.error(request, 'OTP expire ho gaya hai! Kripya naya OTP mangwayein.')
            return redirect('login')

        if entered_otp and secrets.compare_digest(entered_otp, otp_obj.otp):
            otp_obj.is_verified = True
            otp_obj.save(update_fields=['is_verified'])
            user.is_active = True
            user.save(update_fields=['is_active'])
            request.session.pop('verify_user_id', None)
            request.session.pop('verify_otp_attempts', None)
            messages.success(request, 'Account verify ho gaya! Ab aap login kar sakte hain.')
            return redirect('login')

        request.session['verify_otp_attempts'] = attempts + 1
        messages.error(request, 'Galat OTP!')

    return render(request, 'products/verify_otp.html', {'email': user.email})


# Passwordless OTP Login Views
@ratelimit(key='ip', rate='5/m', block=True)
def login_request_view(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            otp = _generate_otp(6)
            request.session['login_otp'] = otp
            request.session['login_otp_ts'] = timezone.now().timestamp()
            request.session['login_email'] = user.email
            request.session['login_otp_attempts'] = 0

            send_mail_subject = 'CGSmart Login OTP'
            send_mail_msg = f'Aapka 6-digit login OTP yeh hai: {otp}. Yeh {OTP_EXPIRY_MINUTES} minutes ke liye valid hai.'
            send_brevo_api_email(send_mail_subject, send_mail_msg, user.email)

            messages.success(request, f"Aapke email {user.email} par 6-digit OTP bheja gaya hai.")
            return redirect('verify_otp_login')
        else:
            messages.error(request, "Is email se koi active account registered nahi hai!")
            return redirect('login_request')
    return render(request, 'registration/login_request.html')


@ratelimit(key='ip', rate='10/m', block=True)
def verify_otp_login_view(request):
    email = request.session.get('login_email')
    if not email:
        return redirect('login_request')

    if request.method == 'POST':
        entered_otp = request.POST.get('otp', '').strip()
        saved_otp = request.session.get('login_otp')
        otp_ts = request.session.get('login_otp_ts', 0)
        attempts = request.session.get('login_otp_attempts', 0)

        if attempts >= MAX_OTP_ATTEMPTS:
            for k in ('login_otp', 'login_otp_ts', 'login_email', 'login_otp_attempts'):
                request.session.pop(k, None)
            messages.error(request, "Bahut saare galat attempts! Kripya naya OTP mangwayein.")
            return redirect('login_request')

        if (timezone.now().timestamp() - otp_ts) > (OTP_EXPIRY_MINUTES * 60):
            for k in ('login_otp', 'login_otp_ts', 'login_email', 'login_otp_attempts'):
                request.session.pop(k, None)
            messages.error(request, "OTP expire ho gaya hai! Kripya naya OTP mangwayein.")
            return redirect('login_request')

        if entered_otp and saved_otp and secrets.compare_digest(entered_otp, saved_otp):
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            if user:
                login(request, user)
                for k in ('login_otp', 'login_otp_ts', 'login_email', 'login_otp_attempts'):
                    request.session.pop(k, None)
                messages.success(request, "Successfully logged in!")
                return redirect('home')
        else:
            request.session['login_otp_attempts'] = attempts + 1
            messages.error(request, "Galat OTP hai! Kripya dobara check karein.")

    return render(request, 'registration/verify_otp.html', {'email': email})


@ratelimit(key='ip', rate='5/m', block=True)
def forgot_password(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        user = User.objects.filter(email__iexact=email).first()
        success_msg = "Agar aapka account is email se bana hai, toh OTP aur Username bhej diya gaya hai."

        # Set session email unconditionally to avoid leaking whether an email exists
        request.session['reset_user_email'] = user.email if user else email
        request.session['reset_otp_attempts'] = 0

        if user:
            otp = _generate_otp(6)
            OTPVerification.objects.filter(user=user).delete()
            OTPVerification.objects.create(user=user, otp=otp, is_verified=False)
            safe_display = escape(user.first_name or user.username)
            safe_username = escape(user.username)
            email_html = f"""
            <div style="font-family: Arial, sans-serif; max-width: 500px; margin: 0 auto; padding: 20px; border: 1px solid #e2e8f0; border-radius: 10px;">
                <h2 style="color: #0c0d12; margin-top: 0;">CGSMART Password Reset</h2>
                <p>Namaste <strong>{safe_display}</strong>,</p>
                <p>Aapka Login Username: <strong style="color: #002D62;">{safe_username}</strong></p>
                <div style="background: #f8fafc; padding: 15px; border-radius: 8px; margin: 15px 0; border-left: 4px solid #D4AF37;">
                    <p style="margin: 0; font-size: 12px; color: #64748B;">YOUR 6-DIGIT RESET OTP (Valid for {OTP_EXPIRY_MINUTES} mins)</p>
                    <h1 style="margin: 5px 0 0 0; color: #0c0d12; letter-spacing: 6px;">{otp}</h1>
                </div>
                <p style="font-size: 12px; color: #64748B;">Yeh OTP kisi ke saath share na karein.</p>
            </div>
            """
            send_brevo_api_email('CGSmart - Password Reset OTP & Username', email_html, user.email)

        messages.success(request, success_msg)
        return redirect('reset_verify_otp')
    return render(request, 'registration/forgot_password.html')


@ratelimit(key='ip', rate='10/m', block=True)
def reset_verify_otp(request):
    email = request.session.get('reset_user_email')
    if not email:
        return redirect('forgot_password')

    if request.method == 'POST':
        attempts = request.session.get('reset_otp_attempts', 0)
        if attempts >= MAX_OTP_ATTEMPTS:
            request.session.pop('reset_user_email', None)
            request.session.pop('reset_otp_attempts', None)
            messages.error(request, 'Bahut saare galat attempts! Kripya naya OTP mangwayein.')
            return redirect('forgot_password')

        user = User.objects.filter(email__iexact=email).first()
        entered_otp = request.POST.get('otp', '').strip()
        otp_obj = OTPVerification.objects.filter(user=user, is_verified=False).last() if user else None

        if (
            otp_obj
            and (timezone.now() - otp_obj.created_at) <= timedelta(minutes=OTP_EXPIRY_MINUTES)
            and entered_otp
            and secrets.compare_digest(entered_otp, otp_obj.otp)
        ):
            otp_obj.is_verified = True
            otp_obj.save(update_fields=['is_verified'])
            request.session['can_reset_password'] = True
            request.session.pop('reset_otp_attempts', None)
            return redirect('set_new_password')

        request.session['reset_otp_attempts'] = attempts + 1
        messages.error(request, 'Galat ya expired OTP! Kripya dobara check karein.')

    return render(request, 'registration/verify_otp.html', {'email': email})


def set_new_password(request):
    if not request.session.get('can_reset_password'):
        return redirect('forgot_password')
    email = request.session.get('reset_user_email')
    user = User.objects.filter(email__iexact=email).first()
    if not user:
        return redirect('forgot_password')

    if request.method == 'POST':
        pwd = request.POST.get('password') or ''
        confirm_pwd = request.POST.get('confirm_password') or ''
        if not pwd.strip():
            messages.error(request, 'Password khali nahi ho sakta!')
        elif pwd != confirm_pwd:
            messages.error(request, 'Dono passwords match nahi kar rahe hain!')
        else:
            try:
                validate_password(pwd, user=user)
            except ValidationError as exc:
                for err in exc.messages:
                    messages.error(request, err)
                return render(request, 'registration/reset_password.html', {'username': user.username})

            user.set_password(pwd)
            user.save()
            OTPVerification.objects.filter(user=user).delete()
            request.session.pop('reset_user_email', None)
            request.session.pop('can_reset_password', None)
            messages.success(request, '✅ Password successfully badal diya gaya hai! Ab aap login kar sakte hain.')
            return redirect('login')
    return render(request, 'registration/reset_password.html', {'username': user.username})


@never_cache
@login_required(login_url='/login/')
def profile_page(request):
    profile, _ = CustomerProfile.objects.get_or_create(user=request.user)

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'update_profile':
            request.user.first_name = request.POST.get('first_name', '').strip()
            request.user.last_name = request.POST.get('last_name', '').strip()
            request.user.email = request.POST.get('email', '').strip()
            request.user.save(update_fields=['first_name', 'last_name', 'email'])
            profile.mobile_number = request.POST.get('mobile_number', '').strip()
            if 'profile_photo' in request.FILES:
                profile.profile_photo = request.FILES['profile_photo']
            profile.save()
            messages.success(request, "✅ Profile updated successfully!")
        elif action == 'add_address':
            Address.objects.create(
                user=request.user,
                name=(request.POST.get('name') or '').strip(),
                mobile_number=(request.POST.get('mobile') or '').strip(),
                pincode=(request.POST.get('pincode') or '').strip(),
                locality=(request.POST.get('locality') or '').strip(),
                full_address=(request.POST.get('full_address') or '').strip(),
                city=(request.POST.get('city') or '').strip(),
                state=(request.POST.get('state') or '').strip(),
                address_type=request.POST.get('address_type', 'Home'),
            )
            messages.success(request, "✅ New address added!")
        return redirect('profile')

    return render(request, 'products/profile.html', {
        'profile': profile,
        'orders': Order.objects.filter(user=request.user).prefetch_related('items').order_by('-created_at'),
        'addresses': Address.objects.filter(user=request.user),
        'transactions': WalletTransaction.objects.filter(user=request.user).order_by('-created_at'),
    })


@login_required(login_url='/login/')
def delete_account(request):
    if request.method == 'POST':
        user = request.user
        logout(request)
        user.delete()
        messages.success(request, "Aapka account hamesha ke liye delete kar diya gaya hai.")
        return redirect('home')
    return redirect('profile')


def custom_logout(request):
    logout(request)
    return redirect('home')


# ==========================================
# 🛒 4. AJAX CART & WISHLIST FUNCTIONS
# ==========================================
def cart_summary_ajax(request):
    cart_data = _load_live_cart(request)
    return JsonResponse({
        'items': cart_data['total_qty'],
        'total': float(cart_data['subtotal']),
    })


@csrf_exempt
def add_to_cart_ajax(request, product_id):
    if request.method != 'POST':
        return JsonResponse({'error': 'Invalid request method'}, status=405)
    return _add_item_to_cart(request, product_id)


@csrf_exempt
def remove_from_cart_ajax(request, cart_key):
    if request.method == 'POST':
        cart = request.session.get('cart', {})
        if str(cart_key) in cart:
            cart.pop(str(cart_key), None)
            request.session['cart'] = cart
            request.session.modified = True
        return cart_summary_ajax(request)
    return JsonResponse({'error': 'Invalid request method'}, status=405)


@require_POST
def update_cart_item(request, item_key, action):
    cart = request.session.get('cart', {})
    if item_key in cart and isinstance(cart[item_key], dict):
        if action == 'increase':
            pid, vid = _parse_cart_key(item_key)
            available_stock = 0
            if vid:
                v_obj = ProductVariant.objects.filter(id=vid, product_id=pid).first()
                available_stock = v_obj.stock if v_obj else 0
            elif pid:
                p_obj = Product.objects.filter(id=pid).first()
                available_stock = p_obj.stock if p_obj else 0

            current_qty = int(cart[item_key].get('quantity', 0))
            if current_qty + 1 > available_stock:
                messages.warning(request, f"Sirf {available_stock} units stock mein available hain.")
            else:
                cart[item_key]['quantity'] = current_qty + 1
        elif action == 'decrease':
            if int(cart[item_key].get('quantity', 1)) > 1:
                cart[item_key]['quantity'] = int(cart[item_key]['quantity']) - 1
        elif action == 'remove':
            cart.pop(item_key, None)
        request.session['cart'] = cart
        request.session.modified = True
    return redirect('cart_detail')


@login_required(login_url='/login/')
def add_to_wishlist(request, product_id):
    Wishlist.objects.get_or_create(user=request.user, product=get_object_or_404(Product, id=product_id))
    messages.success(request, "Added to Wishlist!")
    return redirect(_safe_redirect_url(request))


@login_required(login_url='/login/')
def view_wishlist(request):
    return render(
        request,
        'products/wishlist.html',
        {'wishlist': Wishlist.objects.filter(user=request.user).select_related('product', 'product__brand').prefetch_related('product__variants')},
    )


@login_required(login_url='/login/')
@require_POST
def remove_from_wishlist(request, product_id):
    Wishlist.objects.filter(user=request.user, product=get_object_or_404(Product, id=product_id)).delete()
    messages.success(request, "Item wishlist se hata diya gaya!")
    return redirect('view_wishlist')


# ==========================================
# 📄 5. STATIC PAGES & INVOICES
# ==========================================
def about_page(request):
    return render(request, 'products/about.html')


def privacy_policy(request):
    return render(request, 'policies/privacy.html')


def terms_conditions(request):
    return render(request, 'policies/terms.html')


def refund_policy(request):
    return render(request, 'policies/refund.html')


@staff_member_required(login_url='/login/')
def trigger_import(request):
    return render(request, 'products/import_trigger.html')


@ratelimit(key='ip', rate='5/m', block=True)
def contact_page(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip()
        subject = request.POST.get('subject', '').strip()
        message = request.POST.get('message', '').strip()

        if name and email and subject and message:
            email_body = (
                f"<h3>Naya Contact Form Message</h3>"
                f"<p><strong>Name:</strong> {escape(name)}</p>"
                f"<p><strong>Email:</strong> {escape(email)}</p>"
                f"<p><strong>Subject:</strong> {escape(subject)}</p>"
                f"<p><strong>Message:</strong><br>{escape(message).replace(chr(10), '<br>')}</p>"
            )
            send_brevo_api_email(f"Contact Form: {subject}", email_body, 'support@cgsmart.in')
            messages.success(request, "✅ Aapka message humein mil gaya hai! Hum jald hi aapse sampark karenge.")
        else:
            messages.error(request, "Kripya saare fields bharein.")
        return redirect('contact')
    return render(request, 'products/contact.html')


def download_invoice(request, order_id):
    try:
        oid_int = int(order_id)
    except (ValueError, TypeError):
        return redirect('home')

    if request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        order = get_object_or_404(Order, id=oid_int)
    elif request.user.is_authenticated:
        order = get_object_or_404(Order, id=oid_int, user=request.user)
    elif request.session.get('last_order_id') == oid_int:
        order = get_object_or_404(Order, id=oid_int)
    else:
        return redirect('login')

    items = list(OrderItem.objects.filter(order=order))
    base_names = {item.product_name.split(' (')[0].strip() for item in items}
    hsn_lookup = {}
    if base_names:
        q_filter = Q()
        for bn in base_names:
            q_filter |= Q(name__iexact=bn)
        for p_name, p_hsn in Product.objects.filter(q_filter).values_list('name', 'hsn_code'):
            hsn_lookup[p_name.strip().lower()] = p_hsn or '-'

    for item in items:
        base_name = item.product_name.split(' (')[0].strip().lower()
        item.hsn_code = hsn_lookup.get(base_name, '-')

    store = StoreSetting.objects.first()
    invoice_year = order.created_at.year if order.created_at else timezone.now().year
    bill_no = f"#INV-{invoice_year}-{order.id}"

    qr = qrcode.make(bill_no)
    qr_buffer = BytesIO()
    qr.save(qr_buffer, format="PNG")
    qr_base64 = base64.b64encode(qr_buffer.getvalue()).decode("utf-8")

    bc = barcode.get_barcode_class('code128')(bill_no, writer=ImageWriter())
    bc_buffer = BytesIO()
    bc.write(bc_buffer, options={'write_text': False})
    barcode_base64 = base64.b64encode(bc_buffer.getvalue()).decode("utf-8")

    total_amt = _to_decimal(order.total_amount)
    subtotal = (total_amt / GST_DIVISOR).quantize(TWO_PLACES)
    tax_amount = (total_amt - subtotal).quantize(TWO_PLACES)
    cgst = (tax_amount / Decimal('2')).quantize(TWO_PLACES)
    sgst = (tax_amount - cgst).quantize(TWO_PLACES)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="CGSmart_Bill_{order.id}.pdf"'

    context = {
        'order': order,
        'items': items,
        'company_name': store.store_name if store else 'Chachan General Store',
        'tagline': store.tagline if store else 'Premium Corporate Retail & Essentials',
        'gstin': store.gstin if store else '',
        'store_address': store.address if store else '',
        'store_phone': store.phone if store else '',
        'bill_no': bill_no,
        'customer_phone': order.mobile_number,
        'customer_address': order.address,
        'date': order.created_at,
        'status': order.status,
        'qr_code_base64': qr_base64,
        'barcode_base64': barcode_base64,
        'subtotal': float(subtotal),
        'cgst': float(cgst),
        'sgst': float(sgst),
    }
    html = get_template('products/invoice_pdf.html').render(context)
    if pisa.CreatePDF(html, dest=response).err:
        return HttpResponse('Error generating PDF', status=500)
    return response


@login_required(login_url='/login/')
@require_POST
def cancel_order(request, order_id):
    with transaction.atomic():
        order = get_object_or_404(
            Order.objects.select_for_update(),
            id=order_id,
            user=request.user,
        )
        if order.status != 'Pending':
            messages.info(request, "Yeh order ab cancel nahi ho sakta.")
            return redirect('profile')

        order.status = 'Cancelled'
        order.save(update_fields=['status'])

        # 1. Restore product/variant stock
        _restore_order_stock(order)

        # 2. Reverse CustomerLedger DEBIT entry (if payable amount > 0)
        if _to_decimal(order.total_amount) > Decimal('0.00'):
            CustomerLedger.objects.create(
                customer_name=order.customer_name,
                mobile_number=order.mobile_number,
                transaction_type='CREDIT',
                amount=order.total_amount,
                description=f"Reversed on Cancellation of Order #{order.id}",
            )

        # 3. Refund Wallet Balance atomically (guarded against duplicate refunds)
        refund_desc = f"Refund for Cancelled Order #{order.id}"
        already_refunded = WalletTransaction.objects.filter(
            user=request.user,
            transaction_type='CREDIT',
            description=refund_desc,
        ).exists()

        if not already_refunded:
            wallet_tx = WalletTransaction.objects.filter(
                user=request.user,
                transaction_type='DEBIT',
                description=f"Used for Order #{order.id}",
            ).first()
            if wallet_tx:
                profile, _ = CustomerProfile.objects.select_for_update().get_or_create(user=request.user)
                refund_amt = _to_decimal(wallet_tx.amount)
                profile.wallet_balance = (_to_decimal(profile.wallet_balance) + refund_amt).quantize(TWO_PLACES)
                profile.save(update_fields=['wallet_balance'])
                WalletTransaction.objects.create(
                    user=request.user,
                    transaction_type='CREDIT',
                    amount=refund_amt,
                    description=refund_desc,
                )

    messages.success(request, "Order Cancelled, stock restored & balance updated.")
    return redirect('profile')


@login_required(login_url='/login/')
@require_POST
def delete_address(request, address_id):
    get_object_or_404(Address, id=address_id, user=request.user).delete()
    messages.success(request, "Address delete ho gaya.")
    return redirect('profile')


@login_required(login_url='/login/')
def edit_address(request, address_id):
    address = get_object_or_404(Address, id=address_id, user=request.user)
    if request.method == 'POST':
        address.name = request.POST.get('name', address.name).strip()
        address.mobile_number = request.POST.get('mobile', address.mobile_number).strip()
        address.pincode = request.POST.get('pincode', address.pincode).strip()
        address.locality = request.POST.get('locality', address.locality).strip()
        address.city = request.POST.get('city', address.city).strip()
        address.state = request.POST.get('state', address.state).strip()
        address.address_type = request.POST.get('address_type', address.address_type)
        address.full_address = request.POST.get('full_address', address.full_address).strip()
        address.save()
        messages.success(request, "✅ Address successfully update ho gaya!")
        return redirect('profile')
    return render(request, 'products/edit_address.html', {'address': address})


# ==========================================
# 🤖 6. AI ASSISTANT & SEARCH SUGGESTIONS
# ==========================================
def search_suggestions(api_request):
    query = api_request.GET.get('q', '').strip()
    results = []
    if query:
        products = (
            Product.objects.filter(Q(name__icontains=query) | Q(brand__name__icontains=query))
            .select_related('brand')[:6]
        )
        for p in products:
            results.append({
                'id': p.id,
                'name': p.name,
                'price': float(p.price),
                'url': reverse('product_detail', args=[p.id]),
                'image': p.image.url if p.image else '',
            })
    return JsonResponse({'products': results})


@csrf_exempt
@ratelimit(key='ip', rate='5/m', block=True)
def ai_assistant_chat(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            user_message = data.get('message', '').strip()
            if not user_message:
                return JsonResponse({'response': 'Kripya apna sawal puchein.'})

            api_key = os.environ.get('GROQ_API_KEY')
            if not api_key:
                return JsonResponse({'response': '🛑 Assistant abhi unavailable hai. Kripya WhatsApp par message karein!'})

            system_prompt = (
                "Aapka naam 'CGSMART Assistant' hai. Aap 'Chachan General Store' (jise CGSMART bhi kehte hain) ke official customer support AI hain.\n"
                "AAPKO STRICTLY IN FACTS KO FOLLOW KARNA HAI (Apni taraf se kuch guess nahi karna):\n"
                "1. Store Name: Chachan General Store (Is naam ko kabhi Chandan ya kuch aur mat likhna).\n"
                "2. Location: Nohar, Rajasthan.\n"
                "3. Customer Care / WhatsApp Number: +91 7357073316.\n"
                "4. Delivery Policy: ₹999 se upar ke orders par Free Home Delivery available hai.\n"
                "5. Payment Options: Cash on Delivery (COD), UPI, aur Credit/Debit Cards.\n"
                "6. Promo Code: Checkout par 'CGSMART10' code lagane se extra discount milta hai.\n\n"
                "Rules for talking:\n"
                "- Hamesha polite aur friendly Hinglish (Hindi written in English alphabet) mein reply dein.\n"
                "- Reply chota aur to-the-point rakhein (max 2-3 lines).\n"
                "- Agar user aisi baat pooche jo aapko nahi pata, toh politely kahein: 'Kripya is jankari ke liye humein 7357073316 par WhatsApp karein.'"
            )

            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            payload = {
                "model": "openai/gpt-oss-120b",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message[:500]},
                ],
                "temperature": 0.3,
                "max_tokens": 150,
            }

            response = requests.post(url, json=payload, headers=headers, timeout=10)

            if response.status_code == 200:
                return JsonResponse({'response': response.json()['choices'][0]['message']['content']})
            return JsonResponse({'response': "Maafi chahunga, abhi system thoda busy hai. Kripya humein WhatsApp par message karein!"})
        except Exception as e:
            print(f"System Error in AI Chat: {str(e)}")
            return JsonResponse({'response': "Technical error aaya hai, humari team isey theek kar rahi hai. Kripya WhatsApp par sampark karein."})
    return JsonResponse({'error': 'Invalid request'}, status=400)


# ==========================================
# 🚚 7. DELIVERY & TRACKING
# ==========================================
@csrf_exempt
@ratelimit(key='ip', rate='15/m', block=True)
def check_delivery_api(request):
    """Unified delivery check endpoint (checks DB first, then fallback pincodes)."""
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            pincode = str(data.get("pincode", "")).strip()
            match = ServiceablePincode.objects.filter(pincode=pincode, is_serviceable=True).first()
            if match:
                return JsonResponse({
                    "available": True,
                    "city": match.city_name,
                    "branch": match.branch_name,
                    "message": f"⚡ Fast delivery available in {match.city_name} via {match.branch_name}! Estimated delivery: {match.delivery_estimate}.",
                })
            valid_pincodes = ["335523", "335524", "335501"]
            if pincode in valid_pincodes:
                return JsonResponse({"available": True, "city": "Nohar", "message": "⚡ 10-Min delivery available!"})
            return JsonResponse({"available": False, "message": "❌ Sorry, delivery is not available for this pincode yet. We are expanding to new cities soon!"})
        except Exception:
            return JsonResponse({"available": False, "message": "Invalid request."}, status=400)
    return JsonResponse({"available": False, "message": "Method not allowed."}, status=405)


@csrf_exempt
@ratelimit(key='ip', rate='15/m', block=True)
def check_delivery(request):
    return check_delivery_api(request)


@ratelimit(key='ip', rate='15/m', block=True)
def track_order_page(request):
    order = None
    searched = False
    if request.method == 'GET' and ('order_id' in request.GET or 'mobile' in request.GET):
        searched = True
        order_id = request.GET.get('order_id', '').strip()
        mobile = re.sub(r'\D', '', request.GET.get('mobile', '').strip())
        is_staff = request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser)

        # Require mobile verification for non-staff to protect customer PII
        if not is_staff and (not order_id or len(mobile) < 10):
            messages.warning(request, "Security ke liye Order ID aur 10-digit Mobile Number dono bharein.")
            return render(request, 'products/track_order.html', {'order': None, 'searched': searched})

        query = Q()
        if order_id:
            clean_id = re.sub(r'^#?(INV-\d{4}-|ORD-)', '', order_id.upper()).lstrip('#').strip()
            if clean_id.isdigit():
                query &= (Q(id=int(clean_id)) | Q(order_id__iexact=clean_id))
            else:
                query &= Q(order_id__iexact=clean_id)
        if mobile:
            query &= Q(mobile_number__endswith=mobile[-10:])
        if order_id or mobile:
            order = Order.objects.select_related('delivery_boy').prefetch_related('items').filter(query).order_by('-created_at').first()
    return render(request, 'products/track_order.html', {'order': order, 'searched': searched})


@login_required(login_url='/login/')
def resend_delivery_otp(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    is_assigned_delivery_boy = (
        hasattr(request.user, 'delivery_profile') and order.delivery_boy == request.user.delivery_profile
    )
    if not request.user.is_staff and not is_assigned_delivery_boy:
        messages.error(request, "Aapko yeh action lene ki permission nahi hai.")
        return redirect('home')

    if order.last_otp_sent_at:
        time_difference = timezone.now() - order.last_otp_sent_at
        if time_difference.total_seconds() < 60:
            remaining_time = int(60 - time_difference.total_seconds())
            messages.error(request, f"⏳ Bahut jaldi click kar diya! Naya OTP bhejne ke liye {remaining_time} seconds baaki hain.")
            return redirect('erp_dashboard' if request.user.is_staff else 'delivery_boy_dashboard')

    if not order.delivery_otp:
        order.delivery_otp = _generate_otp(4)
    order.last_otp_sent_at = timezone.now()
    order.save(update_fields=['delivery_otp', 'last_otp_sent_at'])

    otp_code = order.delivery_otp
    wa_msg = (
        f"🔄 *OTP Resend - CGSmart*\n\nNamaste {order.customer_name}!\n"
        f"Aapke order *#{order.id}* ka Delivery OTP dubara bheja gaya hai:\n\n"
        f"🔑 *DELIVERY OTP: {otp_code}*\n\nIse apne delivery partner ko dein."
    )
    send_brevo_whatsapp(order.mobile_number, wa_msg)

    customer_email = order.email or (order.user.email if order.user and order.user.email else None)
    if customer_email:
        safe_name = escape(order.customer_name)
        email_html = (
            f'<div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e2e8f0; border-radius: 8px;">'
            f'<h3 style="color: #002D62; margin-top: 0;">Resend Delivery OTP - Order #{order.id}</h3>'
            f'<p>Hello <strong>{safe_name}</strong>,</p>'
            f'<div style="background: #f8fafc; padding: 15px; border-radius: 6px; margin: 20px 0; border-left: 4px solid #D4AF37;">'
            f'<h1 style="margin: 5px 0 0 0; color: #002D62; letter-spacing: 5px;">{otp_code}</h1></div></div>'
        )
        send_brevo_api_email(f"Resend Delivery OTP - Order #{order.id}", email_html, customer_email)

    messages.success(request, f"✅ Order #{order.id} ka OTP customer ke WhatsApp aur Email par dubara bhej diya gaya hai!")
    return redirect('erp_dashboard' if request.user.is_staff else 'delivery_boy_dashboard')


# ==========================================
# 🏢 8. ERP / ADMIN DASHBOARD SECTION
# ==========================================
@api_view(['GET'])
@authentication_classes([TokenAuthentication])
@permission_classes([IsAdminUser])
def get_pending_orders_api(request):
    return Response(OrderSerializer(Order.objects.filter(status='Pending').order_by('-id'), many=True).data)


@api_view(['POST'])
@authentication_classes([TokenAuthentication])
@permission_classes([IsAdminUser])
def update_order_status_api(request, order_id):
    try:
        order = Order.objects.get(id=order_id)
    except Order.DoesNotExist:
        return Response({'error': 'Order nahi mila'}, status=status.HTTP_404_NOT_FOUND)
    if new_status := request.data.get('status'):
        order.status = new_status
        order.save(update_fields=['status'])
        return Response({'message': f'Updated to {new_status}'})
    return Response({'error': 'Invalid status'}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@authentication_classes([TokenAuthentication])
@permission_classes([IsAdminUser])
def sync_products_from_erp_api(request):
    if not isinstance(request.data, list):
        return Response({'error': 'Data list format me hona chahiye'}, status=status.HTTP_400_BAD_REQUEST)
    synced = 0
    for item in request.data:
        if isinstance(item, dict) and (sku := (item.get('sku') or '').strip()):
            Product.objects.update_or_create(
                sku=sku,
                defaults={
                    'name': (item.get('name') or sku).strip(),
                    'description': item.get('description', ''),
                    'price': _to_decimal(item.get('price', 0)),
                    'last_updated_by': request.user,
                },
            )
            synced += 1
    return Response({'message': f'Product sync completed ({synced} items)'})


@login_required(login_url='/login/')
def export_products_csv(request):
    if not request.user.is_superuser:
        return redirect('home')
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="Bulk_Update.csv"'
    writer = csv.writer(response)
    writer.writerow(['ID', 'SKU', 'Name', 'Category_ID', 'Category_Name', 'MRP', 'Price', 'Stock'])
    qs = Product.objects.select_related('category').order_by('id').iterator(chunk_size=200)
    for p in qs:
        writer.writerow([
            p.id,
            p.sku or '',
            p.name,
            p.category.id if p.category else '',
            p.category.name if p.category else '',
            p.mrp or '',
            p.price,
            p.stock,
        ])
    return response


@login_required(login_url='/login/')
def import_products_csv(request):
    if not request.user.is_superuser:
        return redirect('home')
    if request.method == 'POST' and request.FILES.get('csv_file'):
        try:
            content = request.FILES['csv_file'].read().decode('utf-8-sig')
        except UnicodeDecodeError:
            messages.error(request, "CSV file UTF-8 format mein honi chahiye.")
            return redirect('import_products')

        reader = csv.DictReader(content.splitlines())
        updated = 0
        errors = 0
        for row in reader:
            try:
                p_id = (row.get('ID') or '').strip()
                sku = (row.get('SKU') or '').strip()
                name = (row.get('Name') or row.get('Product_Name') or '').strip()
                price_val = row.get('Price')
                mrp_val = row.get('MRP')
                stock_val = row.get('Stock')

                product = None
                if p_id.isdigit():
                    product = Product.objects.filter(id=int(p_id)).first()
                elif sku:
                    product = Product.objects.filter(sku=sku).first()

                if product:
                    if name:
                        product.name = name
                    if price_val not in (None, ''):
                        product.price = _to_decimal(price_val, product.price)
                    if mrp_val not in (None, ''):
                        product.mrp = _to_decimal(mrp_val, product.mrp)
                    if stock_val not in (None, ''):
                        product.stock = int(float(stock_val))
                    product.last_updated_by = request.user
                    product.save()
                    updated += 1
                elif sku and name:
                    Product.objects.create(
                        sku=sku,
                        name=name,
                        price=_to_decimal(price_val, Decimal('0.00')),
                        mrp=_to_decimal(mrp_val, None) if mrp_val not in (None, '') else None,
                        stock=int(float(stock_val)) if stock_val not in (None, '') else 0,
                        last_updated_by=request.user,
                    )
                    updated += 1
            except Exception:
                errors += 1

        messages.success(request, f"✅ Import Complete! {updated} products updated. (Errors: {errors})")
        return redirect('import_products')
    return render(request, 'products/import_csv.html')


@staff_member_required(login_url='/login/')
def erp_dashboard(request):
    total_orders = Order.objects.count()
    total_sales = Order.objects.filter(status='Completed').aggregate(Sum('total_amount'))['total_amount__sum'] or 0
    pending_orders = Order.objects.filter(status='Pending').count()
    total_customers = User.objects.filter(is_staff=False).count()
    recent_orders = Order.objects.select_related('delivery_boy').order_by('-created_at')[:10]
    low_stock_products = Product.objects.filter(stock__lte=5).select_related('category', 'brand').order_by('stock')[:50]

    context = {
        'total_orders': total_orders,
        'total_sales': total_sales,
        'pending_orders': pending_orders,
        'total_customers': total_customers,
        'recent_orders': recent_orders,
        'low_stock_products': low_stock_products,
    }
    return render(request, 'erp/dashboard.html', context)


@staff_member_required(login_url='/login/')
def admin_confirm_payment(request, order_id):
    if request.method == "POST":
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), id=order_id)
            if order.payment_status == "Pending Admin Approval":
                order.payment_status = "Paid & Confirmed"
                order.save(update_fields=['payment_status'])

                CustomerLedger.objects.create(
                    customer_name=order.customer_name,
                    mobile_number=order.mobile_number,
                    transaction_type="CREDIT",
                    amount=order.total_amount,
                    description=f"Admin Verified Online QR Payment for Order #{order.id}",
                )
                messages.success(request, f"✅ Payment for Order #{order.id} Verified! Ledger Update ho gaya.")
            else:
                messages.error(request, "This order is not pending for approval.")
    return redirect('erp_dashboard')


@staff_member_required(login_url='/login/')
def erp_products(request):
    if request.method == 'POST':
        raw_ids = [int(pid) for pid in request.POST.getlist('product_ids[]') if str(pid).isdigit()]
        if raw_ids:
            products_map = Product.objects.in_bulk(raw_ids)
            to_update = []
            now = timezone.now()
            for p_id in raw_ids:
                product = products_map.get(p_id)
                if not product:
                    continue
                changed = False
                if new_name := (request.POST.get(f'name_{p_id}') or '').strip():
                    if new_name != product.name:
                        product.name = new_name
                        changed = True
                if (new_stock := request.POST.get(f'stock_{p_id}')) not in (None, ''):
                    try:
                        stock_int = max(0, int(new_stock))
                        if stock_int != product.stock:
                            product.stock = stock_int
                            changed = True
                    except ValueError:
                        pass
                if (new_price := request.POST.get(f'price_{p_id}')) not in (None, ''):
                    price_dec = _to_decimal(new_price, None)
                    if price_dec is not None and price_dec != product.price:
                        product.price = price_dec
                        changed = True
                if changed:
                    product.last_updated_by = request.user
                    product.updated_at = now
                    to_update.append(product)
            if to_update:
                Product.objects.bulk_update(
                    to_update,
                    ['name', 'stock', 'price', 'last_updated_by', 'updated_at'],
                    batch_size=100,
                )
                messages.success(request, f"✅ {len(to_update)} products updated!")
        return redirect('erp_products')

    products = Product.objects.select_related('category', 'brand').order_by('-id')
    return render(request, 'erp/products.html', {'products': products})


@staff_member_required(login_url='/login/')
def erp_add_product(request):
    if request.method == 'POST':
        Product.objects.create(
            name=(request.POST.get('name') or '').strip(),
            price=_to_decimal(request.POST.get('price'), Decimal('0.00')),
            stock=max(0, int(request.POST.get('stock') or 0)),
            description=request.POST.get('description', ''),
            hsn_code=request.POST.get('hsn_code', ''),
            category=Category.objects.filter(id=request.POST.get('category')).first(),
            image=request.FILES.get('image'),
            last_updated_by=request.user,
        )
        return redirect('erp_products')
    return render(request, 'erp/add_product.html', {'categories': Category.objects.all().order_by('name')})


@staff_member_required(login_url='/login/')
def erp_pos_billing(request):
    return render(request, 'erp/pos.html', {
        'products': Product.objects.select_related('category', 'brand').order_by('name'),
        'categories': Category.objects.all().order_by('name'),
        'store_setting': StoreSetting.objects.first(),
    })


@staff_member_required(login_url='/login/')
def erp_customer_ledger(request):
    customers = User.objects.filter(is_staff=False).order_by('username')
    selected_customer_id = request.GET.get('customer_id')
    selected_customer = None
    customer_orders = []
    customer_mobile = ""

    if selected_customer_id:
        selected_customer = get_object_or_404(User, id=selected_customer_id, is_staff=False)
        customer_orders = Order.objects.filter(user=selected_customer).order_by('-created_at')
        profile = CustomerProfile.objects.filter(user=selected_customer).first()
        if profile and profile.mobile_number:
            customer_mobile = profile.mobile_number
        elif customer_orders.exists():
            customer_mobile = customer_orders.first().mobile_number

    return render(request, 'erp/ledger.html', {
        'customers': customers,
        'selected_customer': selected_customer,
        'customer_orders': customer_orders,
        'customer_mobile': customer_mobile,
    })


@staff_member_required(login_url='/login/')
def send_customer_khata_whatsapp(request, mobile):
    ledgers = CustomerLedger.objects.filter(mobile_number=mobile).order_by('-created_at')
    if not ledgers.exists():
        messages.error(request, "Is mobile number par koi ledger entry nahi mili.")
        return redirect('erp_customer_ledger')

    customer_name = ledgers.first().customer_name
    totals = ledgers.aggregate(
        total_debit=Sum('amount', filter=Q(transaction_type='DEBIT')),
        total_credit=Sum('amount', filter=Q(transaction_type='CREDIT')),
    )
    total_debit = _to_decimal(totals['total_debit'])
    total_credit = _to_decimal(totals['total_credit'])
    net_due = (total_debit - total_credit).quantize(TWO_PLACES)

    msg = (
        f"📊 *Khata Statement - Chachan General Store*\n\nNamaste {customer_name},\n"
        f"Aapka current balance summary:\n🔴 Total Udhaar (Debit): ₹{total_debit}\n"
        f"🟢 Total Jama (Credit): ₹{total_credit}\n-------------------\n"
        f"📌 *Net Balance Due: ₹{net_due}*\n\nKripya samay par bhugtan karein. Thank you!"
    )
    send_brevo_whatsapp(mobile, msg)
    messages.success(request, f"✅ Khata statement successfully sent to {customer_name} ({mobile}) via WhatsApp!")
    return redirect('erp_customer_ledger')


@staff_member_required(login_url='/login/')
def erp_store_settings(request):
    setting, _ = StoreSetting.objects.get_or_create(pk=1)
    if request.method == 'POST':
        setting.store_name = request.POST.get('store_name', setting.store_name)
        setting.tagline = request.POST.get('tagline', setting.tagline)
        setting.owner_name = request.POST.get('owner_name', setting.owner_name)
        setting.phone = request.POST.get('phone', setting.phone)
        setting.address = request.POST.get('address', setting.address)
        setting.gstin = request.POST.get('gstin', setting.gstin)
        setting.receipt_footer = request.POST.get('receipt_footer', setting.receipt_footer)
        setting.save()
        messages.success(request, "✅ Store Settings successfully save ho gayi hain!")
        return redirect('erp_store_settings')
    return render(request, 'erp/settings.html', {'setting': setting})


@staff_member_required(login_url='/login/')
def erp_barcode_lookup(request):
    code = request.GET.get('code', '').strip()
    if not code:
        return JsonResponse({'success': False, 'message': 'No code provided'})
    query = Q(sku__iexact=code)
    if code.isdigit():
        query |= Q(id=int(code))
    product = Product.objects.filter(query).first()
    if product:
        return JsonResponse({
            'success': True,
            'id': product.id,
            'name': product.name,
            'price': float(product.price),
            'stock': product.stock,
            'image': product.image.url if product.image else '',
        })
    return JsonResponse({'success': False, 'message': 'Product not found!'})


@staff_member_required(login_url='/login/')
def erp_gst_report(request):
    orders = Order.objects.filter(status='Completed').order_by('-created_at').iterator(chunk_size=200)
    total_taxable_sales = Decimal('0.00')
    total_cgst = Decimal('0.00')
    total_sgst = Decimal('0.00')
    total_invoice_amount = Decimal('0.00')
    report_data = []

    for order in orders:
        amt = _to_decimal(order.total_amount)
        subtotal = (amt / GST_DIVISOR).quantize(TWO_PLACES)
        tax_amount = (amt - subtotal).quantize(TWO_PLACES)
        cgst = (tax_amount / Decimal('2')).quantize(TWO_PLACES)
        sgst = (tax_amount - cgst).quantize(TWO_PLACES)
        total_taxable_sales += subtotal
        total_cgst += cgst
        total_sgst += sgst
        total_invoice_amount += amt
        report_data.append({
            'order_id': order.id,
            'date': order.created_at,
            'customer': order.customer_name,
            'mobile': order.mobile_number,
            'subtotal': float(subtotal),
            'cgst': float(cgst),
            'sgst': float(sgst),
            'total': float(amt),
        })

    context = {
        'report_data': report_data,
        'total_taxable_sales': float(total_taxable_sales.quantize(TWO_PLACES)),
        'total_cgst': float(total_cgst.quantize(TWO_PLACES)),
        'total_sgst': float(total_sgst.quantize(TWO_PLACES)),
        'total_invoice_amount': float(total_invoice_amount.quantize(TWO_PLACES)),
    }
    return render(request, 'erp/gst_report.html', context)


@staff_member_required(login_url='/login/')
def erp_expenses(request):
    if request.method == 'POST':
        Expense.objects.create(
            category=request.POST.get('category'),
            amount=_to_decimal(request.POST.get('amount'), Decimal('0.00')),
            description=(request.POST.get('description') or '').strip(),
        )
        messages.success(request, "✅ Kharcha (Expense) successfully add ho gaya!")
        return redirect('erp_expenses')
    expenses = Expense.objects.all().order_by('-date', '-id')
    total_expense = expenses.aggregate(Sum('amount'))['amount__sum'] or 0
    return render(request, 'erp/expenses.html', {'expenses': expenses, 'total_expense': total_expense})


@staff_member_required(login_url='/login/')
def erp_supplier_ledger(request):
    suppliers = Supplier.objects.all().order_by('name')
    selected_supplier_id = request.GET.get('supplier_id')
    selected_supplier = None
    ledger_entries = []
    total_credit = total_debit = net_balance = Decimal('0.00')

    if request.method == 'POST':
        action = request.POST.get('action', 'add_entry')
        if action == 'add_supplier':
            new_supp = Supplier.objects.create(
                name=request.POST.get('name', '').strip(),
                company_name=request.POST.get('company_name', '').strip() or None,
                mobile_number=request.POST.get('mobile_number', '').strip() or None,
                address=request.POST.get('address', '').strip() or None,
            )
            messages.success(request, f"✅ Naya Supplier '{new_supp.name}' add ho gaya!")
            return redirect(f"{reverse('erp_supplier_ledger')}?supplier_id={new_supp.id}")
        else:
            supplier_obj = get_object_or_404(Supplier, id=request.POST.get('supplier_id'))
            SupplierLedger.objects.create(
                supplier=supplier_obj,
                transaction_type=request.POST.get('transaction_type'),
                amount=_to_decimal(request.POST.get('amount'), Decimal('0.00')),
                description=(request.POST.get('description') or '').strip(),
            )
            messages.success(request, f"✅ {supplier_obj.name} ke khate mein entry add ho gayi!")
            return redirect(f"{reverse('erp_supplier_ledger')}?supplier_id={supplier_obj.id}")

    if suppliers.exists():
        selected_supplier = (
            get_object_or_404(Supplier, id=selected_supplier_id) if selected_supplier_id else suppliers.first()
        )
        if selected_supplier:
            ledger_entries = selected_supplier.ledger_entries.all().order_by('-created_at')
            agg = ledger_entries.aggregate(
                credit=Sum('amount', filter=Q(transaction_type='CREDIT')),
                debit=Sum('amount', filter=Q(transaction_type='DEBIT')),
            )
            total_credit = _to_decimal(agg['credit'])
            total_debit = _to_decimal(agg['debit'])
            net_balance = (total_credit - total_debit).quantize(TWO_PLACES)

    return render(request, 'erp/supplier_ledger.html', {
        'suppliers': suppliers,
        'selected_supplier': selected_supplier,
        'ledger_entries': ledger_entries,
        'total_credit': total_credit,
        'total_debit': total_debit,
        'net_balance': net_balance,
    })


@staff_member_required(login_url='/login/')
def erp_update_order(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    delivery_boys = DeliveryBoy.objects.filter(is_active=True)

    if request.method == 'POST':
        with transaction.atomic():
            order = get_object_or_404(Order.objects.select_for_update(), id=order_id)
            old_status = order.status

            if new_status := request.POST.get('status'):
                order.status = new_status
            if delivery_boy_id := request.POST.get('delivery_boy'):
                order.delivery_boy = DeliveryBoy.objects.filter(id=delivery_boy_id).first()
            else:
                order.delivery_boy = None

            order.courier_name = request.POST.get('courier_name', '').strip() or None
            order.tracking_id = request.POST.get('tracking_id', '').strip() or None
            order.tracking_url = request.POST.get('tracking_url', '').strip() or None
            if new_payment_status := request.POST.get('payment_status'):
                order.payment_status = new_payment_status
            order.save()

            # If transitioning to Cancelled in ERP, restore stock & reverse ledger
            if old_status != 'Cancelled' and order.status == 'Cancelled':
                _restore_order_stock(order)
                cancel_desc = f"Reversed on Cancellation of Order #{order.id}"
                if (
                    _to_decimal(order.total_amount) > Decimal('0.00')
                    and not CustomerLedger.objects.filter(description=cancel_desc).exists()
                ):
                    CustomerLedger.objects.create(
                        customer_name=order.customer_name,
                        mobile_number=order.mobile_number,
                        transaction_type='CREDIT',
                        amount=order.total_amount,
                        description=cancel_desc,
                    )

        update_msg = (
            f"📦 *Order Status Update - CGSmart*\n\nDear {order.customer_name},\n"
            f"Aapke Order *#{order.id}* ka status update ho gaya hai:\n📌 *New Status:* {order.status}\n"
        )
        if order.tracking_id:
            update_msg += f"🚚 Courier: {order.courier_name}\nTracking ID: {order.tracking_id}\n"
        elif order.delivery_boy:
            update_msg += f"🛵 Delivery Partner: {order.delivery_boy.name} will deliver your order soon!\n"
        update_msg += "\n🔗 Track status here: https://www.cgsmart.in/track-order/"

        send_brevo_whatsapp(order.mobile_number, update_msg)
        customer_email = order.email or (order.user.email if order.user and order.user.email else None)
        if customer_email:
            send_brevo_api_email(
                f"Order Status Updated: #{order.id} - {order.status}",
                f"<p>Dear {escape(order.customer_name)}, your order status is now: <strong>{escape(order.status)}</strong></p>",
                customer_email,
            )

        messages.success(request, f"✅ Order #ORD-{order.id} successfully update ho gaya!")
        return redirect('erp_dashboard')

    return render(request, 'erp/update_order.html', {'order': order, 'delivery_boys': delivery_boys})


@staff_member_required(login_url='/login/')
def export_ca_accounting_report(request):
    current_year = timezone.now().year
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="CGSmart_CA_Accounting_Report_{current_year}.csv"'
    writer = csv.writer(response)

    writer.writerow(['CHACHAN GENERAL STORE - CA ACCOUNTING & GST REPORT'])
    writer.writerow([f'Generated On: {timezone.now().strftime("%d-%m-%Y %H:%M")}'])
    writer.writerow([])
    writer.writerow(['--- SALES & GST SUMMARY ---'])
    writer.writerow(['Order ID', 'Date', 'Customer Name', 'Mobile', 'Total Amount (₹)', 'Taxable Value (Subtotal)', 'CGST (9%)', 'SGST (9%)', 'Status'])

    completed_orders = Order.objects.filter(status='Completed').order_by('-created_at').iterator(chunk_size=200)
    total_sales = total_taxable = total_cgst = total_sgst = Decimal('0.00')

    for order in completed_orders:
        amt = _to_decimal(order.total_amount)
        subtotal = (amt / GST_DIVISOR).quantize(TWO_PLACES)
        tax_amount = (amt - subtotal).quantize(TWO_PLACES)
        cgst = (tax_amount / Decimal('2')).quantize(TWO_PLACES)
        sgst = (tax_amount - cgst).quantize(TWO_PLACES)
        total_sales += amt
        total_taxable += subtotal
        total_cgst += cgst
        total_sgst += sgst
        writer.writerow([
            f"#ORD-{order.id}",
            order.created_at.strftime('%d-%m-%Y'),
            order.customer_name,
            order.mobile_number,
            amt,
            subtotal,
            cgst,
            sgst,
            order.status,
        ])

    writer.writerow([
        'TOTAL SALES', '', '', '',
        total_sales.quantize(TWO_PLACES),
        total_taxable.quantize(TWO_PLACES),
        total_cgst.quantize(TWO_PLACES),
        total_sgst.quantize(TWO_PLACES),
        '',
    ])
    writer.writerow([])
    writer.writerow(['--- DUKAAN DAILY EXPENSES ---'])
    writer.writerow(['Date', 'Category', 'Description', 'Amount (₹)'])

    total_exp = Decimal('0.00')
    for exp in Expense.objects.all().order_by('-date').iterator(chunk_size=200):
        exp_amt = _to_decimal(exp.amount)
        total_exp += exp_amt
        writer.writerow([
            exp.date.strftime('%d-%m-%Y'),
            exp.get_category_display() if hasattr(exp, 'get_category_display') else exp.category,
            exp.description,
            exp_amt,
        ])
    writer.writerow(['TOTAL EXPENSES', '', '', total_exp.quantize(TWO_PLACES)])
    writer.writerow([])
    writer.writerow(['--- SUPPLIER / WHOLESALER LEDGER ---'])
    writer.writerow(['Supplier Name', 'Company', 'Mobile', 'Transaction Type', 'Amount (₹)', 'Description', 'Date'])

    for entry in SupplierLedger.objects.select_related('supplier').order_by('-created_at').iterator(chunk_size=200):
        writer.writerow([
            entry.supplier.name,
            entry.supplier.company_name or 'N/A',
            entry.supplier.mobile_number or 'N/A',
            entry.get_transaction_type_display(),
            entry.amount,
            entry.description,
            entry.created_at.strftime('%d-%m-%Y %H:%M'),
        ])
    return response


# ==========================================
# 🛵 9. DELIVERY BOY DASHBOARD
# ==========================================
@login_required(login_url='/login/')
def delivery_boy_dashboard(request):
    if not hasattr(request.user, 'delivery_profile'):
        messages.error(request, "Aapko Delivery Boy Dashboard ka access nahi hai.")
        return redirect('home')

    delivery_boy = request.user.delivery_profile

    if request.method == 'POST':
        order_id = request.POST.get('order_id')
        entered_otp = request.POST.get('delivery_otp', '').strip()
        payment_collected = request.POST.get('payment_status', 'Pending')

        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(),
                id=order_id,
                delivery_boy=delivery_boy,
            )

            if order.status in ('Completed', 'Cancelled'):
                messages.warning(request, f"Order #ORD-{order.id} pehle hi {order.status} ho chuka hai.")
                return redirect('delivery_boy_dashboard')

            if order.delivery_otp and not secrets.compare_digest(order.delivery_otp, entered_otp):
                messages.error(request, "❌ Galat Delivery OTP! Customer se sahi OTP puchein.")
                return redirect('delivery_boy_dashboard')

            order.status = 'Completed'

            if payment_collected == 'Paid_QR':
                order.payment_status = 'Pending Admin Approval'
                wa_payment_text = "Online QR (Pending Admin Verification)"
            elif payment_collected == 'Paid_Cash':
                order.payment_status = 'Paid'
                wa_payment_text = "Cash Received"
                if _to_decimal(order.total_amount) > Decimal('0.00'):
                    CustomerLedger.objects.create(
                        customer_name=order.customer_name,
                        mobile_number=order.mobile_number,
                        transaction_type='CREDIT',
                        amount=order.total_amount,
                        description=f"Cash Received on Delivery for Order #{order.id}",
                    )
            else:
                order.payment_status = 'Pending'
                wa_payment_text = "Payment Pending"

            order.save(update_fields=['status', 'payment_status'])

        send_brevo_whatsapp(
            order.mobile_number,
            f"✅ Order #ORD-{order.id} successfully deliver ho gaya hai! Payment: {wa_payment_text}. Thank you for shopping with Chachan General Store!",
        )
        messages.success(request, f"🎉 Order #ORD-{order.id} Successfully Delivered & Payment Recorded!")
        return redirect('delivery_boy_dashboard')

    context = {
        'delivery_boy': delivery_boy,
        'pending_orders': Order.objects.filter(delivery_boy=delivery_boy).exclude(status__in=['Completed', 'Cancelled']).order_by('-created_at'),
        'completed_orders': Order.objects.filter(delivery_boy=delivery_boy, status='Completed').order_by('-created_at')[:10],
    }
    return render(request, 'delivery/dashboard.html', context)


# ==========================================
# 🛡️ 10. SECURITY & SESSION TERMINATION VIEW
# ==========================================
@user_passes_test(lambda u: u.is_superuser)
def terminate_all_sessions_view(request):
    Session.objects.filter(expire_date__gte=timezone.now()).delete()
    messages.success(request, "🛡️ Security Alert: All active sessions have been successfully terminated!")
    return redirect('admin:index')


# ==========================================
# 👷 11. SECURED STAFF OPERATOR & CLEANUP VIEWS
# ==========================================
def is_staff_user(user):
    return user.is_authenticated and (user.is_staff or user.is_superuser)


def _auto_assign_missing_brands():
    """Helper to auto-assign brands to products without a brand."""
    products_no_brand = Product.objects.filter(brand__isnull=True)
    brands = list(Brand.objects.all())
    to_update = []

    for product in products_no_brand.iterator(chunk_size=200):
        if not product.name:
            continue
        first_word = product.name.strip().split()[0].lower()
        name_prefix = product.name[:5].strip().lower()
        for brand in brands:
            b_name = brand.name.strip().lower()
            if not b_name:
                continue
            if (
                b_name == first_word
                or product.name.lower().startswith(b_name)
                or (len(name_prefix) >= 3 and (b_name in name_prefix or name_prefix in b_name))
            ):
                product.brand = brand
                to_update.append(product)
                break

    if to_update:
        Product.objects.bulk_update(to_update, ['brand'], batch_size=100)
    return len(to_update)


@permission_required('products.change_product', raise_exception=True)
def staff_product_update_list(request):
    products = Product.objects.select_related('category', 'brand', 'last_updated_by').order_by('name')
    search_query = request.GET.get('search', '').strip()
    if search_query:
        products = products.filter(name__icontains=search_query)

    context = {
        'products': products,
        'search_query': search_query,
    }
    return render(request, 'erp/staff_product_list.html', context)


@permission_required('products.change_product', raise_exception=True)
def staff_product_edit(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    search_query = request.GET.get('search', '')

    if request.method == 'POST':
        try:
            name = request.POST.get('name', product.name).strip()
            raw_price = request.POST.get('price', '').strip()
            raw_mrp = request.POST.get('mrp', '').strip()
            raw_stock = request.POST.get('stock', '').strip()

            price = _to_decimal(raw_price, product.price) if raw_price != '' else product.price
            mrp = _to_decimal(raw_mrp, Decimal('0.00')) if raw_mrp != '' else Decimal('0.00')
            stock = max(0, int(float(raw_stock))) if raw_stock != '' else int(product.stock)
            post_search_query = request.POST.get('search', '')

            if mrp > Decimal('0.00') and price > mrp:
                messages.error(request, "Security Error: Selling rate MRP se zyada nahi ho sakta!")
                redirect_url = reverse('staff_product_edit', args=[product.id])
                if post_search_query:
                    redirect_url += f"?{urlencode({'search': post_search_query})}"
                return redirect(redirect_url)

            product.name = name
            product.price = price
            product.mrp = mrp if mrp > Decimal('0.00') else None
            product.stock = stock

            if 'image' in request.FILES:
                product.image = request.FILES['image']

            product.last_updated_by = request.user
            product.save()

            messages.success(request, f"'{product.name}' successfully update ho gaya hai!")

            base_url = reverse('staff_product_list')
            if post_search_query:
                query_string = urlencode({'search': post_search_query})
                return redirect(f"{base_url}?{query_string}")
            return redirect(base_url)

        except (ValueError, InvalidOperation):
            messages.error(request, "Invalid input! Kripya numbers sahi format mein bharein.")
            return redirect('staff_product_edit', product_id=product.id)

    return render(request, 'erp/staff_product_edit.html', {
        'product': product,
        'search_query': search_query,
    })


@permission_required('products.change_product', raise_exception=True)
def smart_cleanup_dashboard(request):
    products_without_photo = Product.objects.filter(Q(image='') | Q(image__isnull=True)).select_related('category', 'brand')
    duplicates = Product.objects.values('name', 'mrp').annotate(name_count=Count('id')).filter(name_count__gt=1)
    duplicate_products = []
    for dup in duplicates:
        items = Product.objects.filter(name=dup['name'], mrp=dup['mrp']).select_related('category', 'brand')
        duplicate_products.extend(list(items))

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'auto_brand':
            updated_count = _auto_assign_missing_brands()
            messages.success(request, f"Successfully {updated_count} products ke brands auto-assign kar diye gaye hain!")
            return redirect('smart_cleanup')

    context = {
        'products_without_photo': products_without_photo,
        'duplicate_products': duplicate_products,
        'no_photo_count': products_without_photo.count(),
        'duplicate_count': len(duplicate_products),
    }
    return render(request, 'erp/smart_cleanup.html', context)


@permission_required('products.change_product', raise_exception=True)
def run_auto_assign_brands(request):
    updated_count = _auto_assign_missing_brands()
    messages.success(request, f"Total {updated_count} products ke brands auto-assign ho gaye hain!")
    return redirect('smart_cleanup')


@user_passes_test(lambda u: u.is_superuser)
def test_celery_view(request):
    test_background_task.delay("Pankaj Chachan")
    return HttpResponse("<h1>जादू देखिए! ✨</h1> <p>पेज तुरंत लोड हो गया, लेकिन 10 सेकंड वाला काम बैकग्राउंड में चल रहा है!</p>")
