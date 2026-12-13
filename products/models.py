import os
import uuid
from io import BytesIO
from PIL import Image

from django.db import models
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.files import File
from django.urls import reverse
from cloudinary_storage.storage import VideoMediaCloudinaryStorage, MediaCloudinaryStorage


def compress_and_square_image(image_field):
    """
    Helper to crop and resize newly uploaded product images to 600x600 JPEG (85% quality).
    Only runs when a new uncommitted file is uploaded in memory, preventing
    unnecessary Cloudinary re-downloads on routine model saves (like stock updates).
    """
    if not image_field or getattr(image_field, '_committed', True):
        return image_field

    try:
        img = Image.open(image_field)
        if img.mode in ('RGBA', 'P'):
            img = img.convert('RGB')

        output_size = (600, 600)
        width, height = img.size
        min_dim = min(width, height)

        left = (width - min_dim) / 2
        top = (height - min_dim) / 2
        right = (width + min_dim) / 2
        bottom = (height + min_dim) / 2

        img = img.crop((left, top, right, bottom))
        img = img.resize(output_size, Image.Resampling.LANCZOS)

        output = BytesIO()
        img.save(output, format='JPEG', quality=85, optimize=True)
        output.seek(0)

        base_filename = os.path.basename(image_field.name).rsplit('.', 1)[0]
        if not base_filename.endswith('_hd'):
            base_filename = f"{base_filename}_hd"
        new_image_name = f"{base_filename}.jpg"

        return File(output, name=new_image_name)
    except Exception as e:
        print(f"Image processing error: {e}")
        return image_field


def optimize_banner_image(image_field, max_width=1600):
    """
    Optimizes newly uploaded banner images while preserving their ORIGINAL aspect ratio
    (no forced square cropping) so banner text/products are never cut off.
    """
    if not image_field or getattr(image_field, '_committed', True):
        return image_field

    try:
        img = Image.open(image_field)
        if img.mode in ('RGBA', 'P'):
            background = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'RGBA':
                background.paste(img, mask=img.split()[3])
            else:
                background.paste(img.convert('RGB'))
            img = background
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        width, height = img.size
        if width > max_width:
            ratio = max_width / float(width)
            new_height = max(1, int(height * ratio))
            img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

        output = BytesIO()
        img.save(output, format='JPEG', quality=86, optimize=True)
        output.seek(0)

        base_filename = os.path.basename(image_field.name).rsplit('.', 1)[0]
        if not base_filename.endswith('_opt'):
            base_filename = f"{base_filename}_opt"
        return File(output, name=f"{base_filename}.jpg")
    except Exception as e:
        print(f"Banner image optimization error: {e}")
        return image_field


class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, null=True)

    def __str__(self):
        return self.name


class SubCategory(models.Model):
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name='subcategories')
    name = models.CharField(max_length=100)

    def __str__(self):
        return f"{self.category.name} -> {self.name}"


class Brand(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, null=True)

    def __str__(self):
        return self.name


class Product(models.Model):
    sku = models.CharField(max_length=50, unique=True, null=True, blank=True)
    hsn_code = models.CharField(max_length=20, blank=True, null=True, help_text="HSN/SAC Code for GST Billing")
    name = models.CharField(max_length=200)
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, blank=True, related_name='products')
    sub_category = models.ForeignKey(SubCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name='products')
    brand = models.ForeignKey(Brand, on_delete=models.SET_NULL, null=True, blank=True, related_name='products')
    description = models.TextField(blank=True, null=True)

    mrp = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    stock = models.IntegerField(default=0)

    color = models.CharField(max_length=50, blank=True, null=True, help_text="e.g., Black, White, Red, Blue")
    size = models.CharField(max_length=50, blank=True, null=True, help_text="General Size e.g., S, M, L, XL (Filter ke liye)")

    # Audit Fields (Staff panel tracking)
    last_updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='updated_products')
    updated_at = models.DateTimeField(auto_now=True)

    image = models.ImageField(
        upload_to='products/',
        storage=MediaCloudinaryStorage(),
        blank=True,
        null=True
    )

    last_moment_discount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text="Checkout par surprise discount dene ke liye amount set karein"
    )

    @property
    def discount_percentage(self):
        if self.mrp and self.price and self.mrp > self.price:
            return int(((self.mrp - self.price) / self.mrp) * 100)
        return 0

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('product_detail', args=[str(self.id)])

    def save(self, *args, **kwargs):
        if not self.sku or not str(self.sku).strip():
            self.sku = None
        else:
            self.sku = str(self.sku).strip()

        if self.image and not getattr(self.image, '_committed', True):
            self.image = compress_and_square_image(self.image)

        super().save(*args, **kwargs)


class ProductVariant(models.Model):
    product = models.ForeignKey(Product, related_name='variants', on_delete=models.CASCADE)
    size_name = models.CharField(max_length=50)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    stock = models.IntegerField(default=0)

    def __str__(self):
        return f"{self.product.name} ({self.size_name})"


class Coupon(models.Model):
    code = models.CharField(max_length=50, unique=True, help_text="e.g., WELCOME50, DIWALI20")
    discount_percentage = models.PositiveIntegerField(help_text="Discount in % (e.g., 10 for 10%)")
    max_discount_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, help_text="Maximum discount limit (e.g., 500)")
    min_order_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Minimum cart value to apply this coupon")
    is_active = models.BooleanField(default=True)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_to = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.code} - {self.discount_percentage}% OFF"


class Order(models.Model):
    order_id = models.CharField(max_length=20, unique=True, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    customer_name = models.CharField(max_length=100)
    mobile_number = models.CharField(max_length=15, db_index=True)
    email = models.EmailField(blank=True, null=True)
    address = models.TextField()
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=50, default='Pending')
    applied_coupon = models.ForeignKey(Coupon, on_delete=models.SET_NULL, null=True, blank=True)

    delivery_otp = models.CharField(max_length=6, blank=True, null=True)
    payment_status = models.CharField(
        max_length=50,
        default='Pending',
        choices=[
            ('Pending', 'Pending'),
            ('Paid', 'Paid'),
            ('Pending Admin Approval', 'Pending Admin Approval'),
            ('Paid & Confirmed', 'Paid & Confirmed')
        ]
    )
    payment_mode = models.CharField(max_length=50, default='Cash on Delivery (COD)')
    last_otp_sent_at = models.DateTimeField(blank=True, null=True)

    delivery_boy = models.ForeignKey(
        'DeliveryBoy',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_orders',
        help_text="Is order ko kaun deliver karega?"
    )

    courier_name = models.CharField(max_length=100, blank=True, null=True)
    tracking_id = models.CharField(max_length=100, blank=True, null=True)
    tracking_url = models.URLField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.order_id:
            while True:
                generated_id = f"CG-{str(uuid.uuid4().int)[:6].upper()}"
                if not Order.objects.filter(order_id=generated_id).exists():
                    self.order_id = generated_id
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Order {self.order_id} - {self.customer_name}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, related_name='items', on_delete=models.CASCADE)
    product_name = models.CharField(max_length=200)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.IntegerField()

    @property
    def total_price(self):
        return self.price * self.quantity

    def __str__(self):
        return f"{self.quantity} x {self.product_name}"


class CustomerProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    mobile_number = models.CharField(max_length=15, blank=True, null=True)
    profile_photo = models.ImageField(
        upload_to='profile_photos/',
        storage=MediaCloudinaryStorage(),
        blank=True,
        null=True
    )
    wallet_balance = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    is_mobile_verified = models.BooleanField(default=False)
    is_email_verified = models.BooleanField(default=False)
    email_notifications = models.BooleanField(default=True)
    sms_notifications = models.BooleanField(default=True)
    default_address = models.TextField(blank=True, null=True)

    def get_profile_completion_percentage(self):
        score = 0
        if self.user.first_name and self.user.last_name:
            score += 20
        if self.user.email:
            score += 20
        if self.mobile_number:
            score += 20
        if self.profile_photo:
            score += 20
        if self.is_email_verified and self.is_mobile_verified:
            score += 20
        return score

    def __str__(self):
        return f"{self.user.username}'s Profile"


class Address(models.Model):
    ADDRESS_TYPES = (
        ('Home', 'Home (All day delivery)'),
        ('Office', 'Office (Delivery between 10 AM - 5 PM)'),
        ('Other', 'Other')
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='addresses')
    name = models.CharField(max_length=100, help_text="Full name of the receiver")
    mobile_number = models.CharField(max_length=15)
    pincode = models.CharField(max_length=10)
    locality = models.CharField(max_length=200)
    full_address = models.TextField()
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    address_type = models.CharField(max_length=20, choices=ADDRESS_TYPES, default='Home')
    is_default = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.name} - {self.city}"


class RecentlyViewed(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recently_viewed')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    viewed_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-viewed_at']

    def __str__(self):
        return f"{self.user.username} viewed {self.product.name}"


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created and not instance.is_superuser and not instance.is_staff:
        CustomerProfile.objects.get_or_create(user=instance)


@receiver(post_save, sender=User)
def save_user_profile(sender, instance, **kwargs):
    if hasattr(instance, 'customerprofile'):
        instance.customerprofile.save()


class Banner(models.Model):
    PLACEMENT_CHOICES = (
        ('hero', 'Top Hero Slider (Homepage Top)'),
        ('mid_page', 'Mid-Page Offer Banner (After Products)'),
        ('bottom_promo', 'Bottom Promo Banner (Above Footer)'),
    )
    FIT_MODE_CHOICES = (
        ('smart_contain', 'Auto-Fit Smart (No Cropping + Blurred BG)'),
        ('cover', 'Full-Bleed Cover (Edge-to-Edge)'),
        ('contain', 'Clean Fit (White/Dark Padding, Zero Crop)'),
    )
    POSITION_CHOICES = (
        ('center', 'Center'),
        ('top', 'Top Focus'),
        ('bottom', 'Bottom Focus'),
        ('left', 'Left Focus'),
        ('right', 'Right Focus'),
    )
    HEIGHT_CHOICES = (
        ('compact', 'Compact (Slim Strip)'),
        ('medium', 'Medium (Standard Hero)'),
        ('tall', 'Tall (Full Showcase)'),
    )
    ALIGN_CHOICES = (
        ('center', 'Center'),
        ('left', 'Left'),
        ('right', 'Right'),
    )
    PRESET_AUDIO_CHOICES = (
        ('none', '🔇 No Pre-Installed Audio'),
        ('audio/festive_jingle.wav', '🎉 Festive Celebration Jingle'),
        ('audio/mega_sale.wav', '🔥 Mega Sale Upbeat Tune'),
        ('audio/soft_store.wav', '🛍️ Soft Premium Store Ambience'),
        ('audio/welcome_chime.wav', '✨ Welcome Store Chime'),
    )

    # Media
    title = models.CharField(max_length=200, blank=True, null=True, help_text="Main Banner Heading (optional)")
    image = models.ImageField(
        upload_to='banners/',
        storage=MediaCloudinaryStorage(),
        blank=True,
        null=True,
        help_text="Desktop / Main Banner Image (PNG/JPG)"
    )
    mobile_image = models.ImageField(
        upload_to='banners/mobile/',
        storage=MediaCloudinaryStorage(),
        blank=True,
        null=True,
        help_text="Optional: Mobile ke liye alag square/vertical image (na daalein to main image auto-adjust hogi)"
    )
    animated_file = models.FileField(
        upload_to='banners/videos/',
        help_text="Optional: Video Banner (MP4)",
        storage=VideoMediaCloudinaryStorage(),
        blank=True,
        null=True
    )

    # Placement & Auto-Adjust Controls
    placement = models.CharField(
        max_length=20,
        choices=PLACEMENT_CHOICES,
        default='hero',
        db_index=True,
        help_text="Banner website par kis jagah dikhega"
    )
    display_order = models.PositiveIntegerField(
        default=0,
        help_text="Slide/Display order (0 ya 1 sabse pehle dikhega)"
    )
    fit_mode = models.CharField(
        max_length=20,
        choices=FIT_MODE_CHOICES,
        default='smart_contain',
        help_text="Auto-Fit Smart har size ki image ko bina kate adjust karta hai"
    )
    image_position = models.CharField(
        max_length=20,
        choices=POSITION_CHOICES,
        default='center',
        help_text="Full-bleed mode mein image ka focus area"
    )
    banner_height = models.CharField(
        max_length=20,
        choices=HEIGHT_CHOICES,
        default='medium',
        help_text="Banner ki height select karein"
    )

    # In-Built Text & Overlay Studio (No Canva Needed)
    badge_text = models.CharField(
        max_length=60,
        blank=True,
        null=True,
        help_text="Top highlight badge (e.g., FLAT 20% OFF, DIWALI SPECIAL)"
    )
    subtitle = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Heading ke neeche chhota offer text"
    )
    button_text = models.CharField(
        max_length=40,
        blank=True,
        null=True,
        help_text="Action button text (e.g., Shop Now, Grab Deal)"
    )
    text_alignment = models.CharField(
        max_length=10,
        choices=ALIGN_CHOICES,
        default='center'
    )
    text_color = models.CharField(
        max_length=20,
        default='#FFFFFF',
        help_text="Text color choose karein (default: #FFFFFF)"
    )
    overlay_darkness = models.PositiveSmallIntegerField(
        default=30,
        validators=[MinValueValidator(0), MaxValueValidator(85)],
        help_text="Background darkness 0 (clear) se 85 (dark) tak — text readable rakhne ke liye"
    )

    # Links & Category
    category = models.ForeignKey(
        Category, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='banners',
        help_text="Agar select karein, to banner click karne par is category ke products dikhenge"
    )
    custom_url = models.CharField(
        max_length=300,
        blank=True,
        null=True,
        help_text="Optional: Koi bhi custom link (e.g., /product/15/ ya https://wa.me/...). Category se upar priority milegi."
    )

    # Pre-Installed & Custom Audio
    preset_audio = models.CharField(
        max_length=100,
        choices=PRESET_AUDIO_CHOICES,
        default='none',
        help_text="Pre-installed background music choose karein"
    )
    custom_audio = models.FileField(
        upload_to='banners/audio/',
        storage=VideoMediaCloudinaryStorage(),
        blank=True,
        null=True,
        help_text="Optional: Apna khud ka MP3/WAV audio upload karein (preset audio ko override karega)"
    )
    audio_loop = models.BooleanField(default=True, help_text="Audio ko continuously repeat karein")

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['display_order', '-id']

    @property
    def target_url(self):
        if self.custom_url and self.custom_url.strip():
            return self.custom_url.strip()
        if self.category_id:
            return f"/?category={self.category_id}#full-collection"
        return "#full-collection"

    @property
    def has_audio(self):
        return bool(self.custom_audio) or (bool(self.preset_audio) and self.preset_audio != 'none')

    @property
    def overlay_opacity_css(self):
        val = max(0, min(85, int(self.overlay_darkness or 0)))
        return f"{val / 100:.2f}"

    @property
    def object_position_class(self):
        return {
            'center': 'object-center',
            'top': 'object-top',
            'bottom': 'object-bottom',
            'left': 'object-left',
            'right': 'object-right',
        }.get(self.image_position, 'object-center')

    @property
    def height_classes(self):
        return {
            'compact': 'h-[190px] sm:h-[230px] md:h-[28vh] min-h-[180px]',
            'medium': 'h-[260px] sm:h-[340px] md:h-[44vh] min-h-[250px]',
            'tall': 'h-[340px] sm:h-[420px] md:h-[56vh] min-h-[320px]',
        }.get(self.banner_height, 'h-[260px] sm:h-[340px] md:h-[44vh] min-h-[250px]')

    def save(self, *args, **kwargs):
        if self.image and not getattr(self.image, '_committed', True):
            self.image = optimize_banner_image(self.image, max_width=1600)
        if self.mobile_image and not getattr(self.mobile_image, '_committed', True):
            self.mobile_image = optimize_banner_image(self.mobile_image, max_width=900)
        super().save(*args, **kwargs)

    def __str__(self):
        label = self.title or self.badge_text or f"Banner #{self.id}"
        return f"[{self.get_placement_display().split(' ')[0]}] {label}"


class Wishlist(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'product')


class WalletTransaction(models.Model):
    TRANSACTION_TYPES = (
        ('CREDIT', 'Credit (Money Added)'),
        ('DEBIT', 'Debit (Money Used)'),
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    description = models.CharField(max_length=255, help_text="e.g., Used for Order #123, Welcome Bonus, etc.")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.first_name or self.user.username} | {self.transaction_type} | ₹{self.amount}"


class OTPVerification(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    otp = models.CharField(max_length=6)
    is_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username} - {self.otp}"


class Review(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='reviews')
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    rating = models.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True, null=True)
    image = models.ImageField(
        upload_to='review_pics/',
        storage=MediaCloudinaryStorage(),
        blank=True,
        null=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username} - {self.product.name} ({self.rating} Stars)"


class StoreSetting(models.Model):
    store_name = models.CharField(max_length=255, default="Chachan General Store")
    tagline = models.CharField(max_length=255, default="Premium Corporate Retail & Essentials", blank=True, null=True)
    owner_name = models.CharField(max_length=100, default="Proprietor", blank=True, null=True)
    phone = models.CharField(max_length=20, blank=True, null=True)
    address = models.TextField(blank=True, null=True, default="Nohar, Rajasthan")
    gstin = models.CharField(max_length=50, blank=True, null=True, help_text="GST Number")
    receipt_footer = models.CharField(max_length=255, default="Thank you, please visit again!")

    def __str__(self):
        return self.store_name


class CustomerLedger(models.Model):
    customer_name = models.CharField(max_length=150)
    mobile_number = models.CharField(max_length=15, blank=True, null=True, db_index=True)
    TRANSACTION_TYPES = (
        ('DEBIT', 'Udhaar (Given)'),
        ('CREDIT', 'Jama (Received)'),
    )
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    description = models.CharField(max_length=255, blank=True, null=True, default='POS Sale / Khata Entry')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.customer_name} - {self.transaction_type} - ₹{self.amount}"


class ServiceablePincode(models.Model):
    pincode = models.CharField(max_length=6, unique=True, db_index=True)
    city_name = models.CharField(max_length=100)
    branch_name = models.CharField(max_length=100, default='Nohar Main Hub')
    is_serviceable = models.BooleanField(default=True)
    delivery_estimate = models.CharField(max_length=100, default='10 Mins - 1 Hour')
    shipping_charge = models.DecimalField(max_digits=6, decimal_places=2, default=0.00)

    def __str__(self):
        return f"{self.pincode} - {self.city_name} ({self.branch_name})"


class Expense(models.Model):
    EXPENSE_CATEGORIES = (
        ('Salary', 'Staff Salary'),
        ('Bills', 'Electricity/Water/Internet Bills'),
        ('Maintenance', 'Shop Maintenance/Repair'),
        ('Tea/Snacks', 'Chai & Snacks'),
        ('Fuel', 'Petrol/Travel'),
        ('Other', 'Other/Miscellaneous'),
    )

    category = models.CharField(max_length=50, choices=EXPENSE_CATEGORIES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    description = models.CharField(max_length=255, help_text="Kharcha kis cheez ke liye hua?")
    date = models.DateField(auto_now_add=True)

    def __str__(self):
        return f"{self.category} - ₹{self.amount} on {self.date}"


class Supplier(models.Model):
    name = models.CharField(max_length=100)
    company_name = models.CharField(max_length=150, blank=True, null=True)
    mobile_number = models.CharField(max_length=15, blank=True, null=True)
    address = models.TextField(blank=True, null=True)

    def __str__(self):
        if self.company_name:
            return f"{self.name} ({self.company_name})"
        return self.name


class SupplierLedger(models.Model):
    TRANSACTION_TYPES = (
        ('DEBIT', 'Payment Given (Jama kiya)'),
        ('CREDIT', 'Goods Received (Maal Udhaar liya)'),
    )

    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name='ledger_entries')
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    description = models.CharField(max_length=255, help_text="Bill No. ya Payment details")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.supplier.name} - {self.get_transaction_type_display()} - ₹{self.amount}"


class DeliveryBoy(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='delivery_profile', null=True, blank=True)
    name = models.CharField(max_length=100)
    mobile_number = models.CharField(max_length=15, unique=True)
    vehicle_number = models.CharField(max_length=50, blank=True, null=True, help_text="Bike ya Gaadi ka number")
    is_active = models.BooleanField(default=True, help_text="Agar staff chhutti par hai toh isko untick karein")
    joined_date = models.DateField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} - {self.mobile_number}"


class ProductImage(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='gallery_images')
    image = models.ImageField(
        upload_to='products/gallery/',
        storage=MediaCloudinaryStorage(),
        help_text="Upload additional HD photos for the product"
    )

    def save(self, *args, **kwargs):
        if self.image and not getattr(self.image, '_committed', True):
            self.image = compress_and_square_image(self.image)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Gallery Image for {self.product.name}"
