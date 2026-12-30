import uuid
import hashlib
import hmac
import secrets
import string
import logging
from decimal import Decimal, ROUND_HALF_UP
from django.db import models
from django.utils import timezone
from datetime import timedelta
from pgvector.django import VectorField, HnswIndex

logger = logging.getLogger(__name__)


class AdminDetails(models.Model):
    ACCOUNT_TYPE_CHOICES = (
        ("SuperAdmin", "SuperAdmin"),
        ("Admin", "Admin"),
        ("XLSXAdmin", "XLSX Admin"),
    )

    username = models.CharField(max_length=150, unique=True, db_index=True)
    full_name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(unique=True, db_index=True)
    pass_word = models.CharField(
        max_length=255,
        help_text="Salted SHA-256 hash string (<hash>:<salt>)"
    )
    account_type = models.CharField(
        max_length=50,
        choices=ACCOUNT_TYPE_CHOICES,
        default="Admin",
        db_index=True
    )
    status = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Active/inactive toggle"
    )
    session_version = models.PositiveIntegerField(
        default=1,
        help_text="Incrementing integer used to invalidate active sessions during password reset"
    )
    web_is_active = models.CharField(
        max_length=50,
        default="live",
        help_text="Controls global site maintenance state"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Admin Detail"
        verbose_name_plural = "Admin Details"
        db_table = "admin_details"
        indexes = [
            models.Index(fields=["email", "status"], name="idx_admin_email_status"),
            models.Index(fields=["account_type", "status"], name="idx_admin_role_status"),
        ]

    def __str__(self):
        return f"{self.username} ({self.account_type})"

    @property
    def is_active(self):
        return self.status

    @property
    def is_authenticated(self):
        return True

    @staticmethod
    def hash_password(raw_password: str) -> str:
        """
        Hashes password using Django's standard password hasher (PBKDF2/Argon2).
        """
        from django.contrib.auth.hashers import make_password
        return make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        """
        Verifies password against stored hash using constant-time comparison.
        Supports standard PBKDF2 and legacy salted SHA-256 (<hash>:<salt>).
        Auto-upgrades legacy salted SHA-256 hashes to PBKDF2 upon successful check.
        """
        from django.contrib.auth.hashers import check_password as django_check_password, make_password
        if not self.pass_word:
            return False

        # If it's a legacy salted SHA-256 hash (<hash>:<salt>)
        if ":" in self.pass_word and not self.pass_word.startswith(("pbkdf2_", "argon2", "bcrypt")):
            try:
                stored_hash, salt = self.pass_word.split(":", 1)
                computed_hash = hashlib.sha256(salt.encode() + raw_password.encode()).hexdigest()
                if hmac.compare_digest(computed_hash, stored_hash):
                    # Auto-upgrade to PBKDF2
                    self.pass_word = make_password(raw_password)
                    self.save(update_fields=["pass_word"])
                    return True
            except (ValueError, AttributeError):
                pass

        return django_check_password(raw_password, self.pass_word)

    def set_password(self, raw_password: str):
        self.pass_word = self.hash_password(raw_password)

    def get_salt(self) -> str:
        return self.pass_word.split(":")[1] if ":" in self.pass_word else ""

    @property
    def admin_id(self):
        return f"ADM-{self.id:04d}" if self.id else ""

    @property
    def formatted_id(self):
        return self.admin_id

    @property
    def first_name(self) -> str:
        if self.full_name:
            return self.full_name.strip().split()[0]
        return self.username

    @property
    def last_name(self) -> str:
        if self.full_name:
            parts = self.full_name.strip().split(None, 1)
            return parts[1] if len(parts) > 1 else ""
        return ""


class VendorDetails(models.Model):
    USER_TYPE_CHOICES = (
        ("BUYER", "Buyer"),
        ("SELLER", "Seller"),
        ("BOTH", "Both"),
    )
    
    username = models.CharField(max_length=150, unique=True, db_index=True)
    full_name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(unique=True, db_index=True)
    mobile_number = models.CharField(max_length=20, blank=True, default="")
    
    ENTITY_TYPE_CHOICES = (
        ("INDIVIDUAL", "Individual"),
        ("COMPANY", "Company/Business"),
    )
    account_entity_type = models.CharField(max_length=20, choices=ENTITY_TYPE_CHOICES, default="COMPANY")
    
    company_name = models.CharField(max_length=255, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="United Arab Emirates")
    business_location = models.CharField(max_length=255, blank=True, default="")
    business_address = models.TextField(blank=True, default="")
    tax_registration_number = models.CharField(max_length=100, blank=True, default="")
    business_type = models.CharField(max_length=100, blank=True, default="")
    category_interested = models.JSONField(default=list, blank=True, help_text="Interested categories (supports 1 or more categories)")
    user_type = models.CharField(max_length=20, choices=USER_TYPE_CHOICES, default="BUYER")

    @property
    def category_interested_list(self) -> list:
        """
        Returns interested categories as a list of strings (supports 1 or more categories).
        """
        if isinstance(self.category_interested, list):
            return [str(c).strip() for c in self.category_interested if str(c).strip()]
        if isinstance(self.category_interested, str) and self.category_interested:
            val = self.category_interested.strip()
            if val.startswith("[") and val.endswith("]"):
                try:
                    import json
                    parsed = json.loads(val)
                    if isinstance(parsed, list):
                        return [str(c).strip() for c in parsed if str(c).strip()]
                except Exception:
                    pass
            return [c.strip() for c in val.split(",") if c.strip()]
        return []

    @property
    def vendor_id(self):
        return f"USR-{self.id:04d}" if self.id else ""

    @property
    def user_id(self):
        return self.vendor_id

    @property
    def formatted_id(self):
        return self.vendor_id

    @property
    def first_name(self) -> str:
        if self.full_name:
            return self.full_name.strip().split()[0]
        return self.username

    @property
    def last_name(self) -> str:
        if self.full_name:
            parts = self.full_name.strip().split(None, 1)
            return parts[1] if len(parts) > 1 else ""
        return ""

    def get_profile_completion_details(self) -> dict:
        """
        Calculates vendor profile completion percentage, completed fields, and missing fields.
        All required profile fields must be filled for 100% completion.
        """
        is_buyer = str(self.user_type).upper() == "BUYER"

        required_fields = [
            ("full_name", "Full Name", bool(self.full_name and self.full_name.strip())),
            ("email", "Email Address", bool(self.email and self.email.strip())),
            ("mobile_number", "Mobile Number", bool(self.mobile_number and self.mobile_number.strip())),
            ("country", "Country", bool(getattr(self, "country", None) and str(self.country).strip())),
            ("account_entity_type", "Account Entity Type", bool(self.account_entity_type and self.account_entity_type.strip())),
            ("business_location", "Business Location", bool(self.business_location and self.business_location.strip())),
            ("user_type", "User Type", bool(self.user_type and self.user_type.strip())),
        ]

        # For non-buyer accounts (Seller/Both), core business operation details are required
        if not is_buyer:
            required_fields.extend([
                ("business_address", "Business Address", bool(self.business_address and self.business_address.strip())),
                ("business_type", "Business Type", bool(self.business_type and self.business_type.strip())),
            ])

        total_fields = len(required_fields)
        completed = [item for item in required_fields if item[2]]
        missing = [item for item in required_fields if not item[2]]

        percentage = round((len(completed) / total_fields) * 100) if total_fields else 100
        is_complete = len(missing) == 0

        return {
            "percentage": percentage,
            "is_complete": is_complete,
            "total_fields": total_fields,
            "completed_count": len(completed),
            "missing_count": len(missing),
            "completed_fields": [item[0] for item in completed],
            "missing_fields": [item[0] for item in missing],
            "missing_fields_labels": [item[1] for item in missing],
        }

    @property
    def profile_completion_percentage(self) -> int:
        return self.get_profile_completion_details()["percentage"]

    @property
    def is_profile_complete(self) -> bool:
        return self.get_profile_completion_details()["is_complete"]
    
    pass_word = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Salted SHA-256 hash string (<hash>:<salt>)"
    )
    status = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Active/inactive toggle"
    )
    session_version = models.PositiveIntegerField(
        default=1,
        help_text="Incrementing integer used to invalidate active sessions during password reset"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Vendor Detail"
        verbose_name_plural = "Vendor Details"
        db_table = "vendor_details"
        indexes = [
            models.Index(fields=["email", "status"], name="idx_vendor_email_status"),
        ]

    def __str__(self):
        return f"{self.username} (Vendor)"

    @staticmethod
    def hash_password(raw_password: str) -> str:
        """
        Hashes password using Django's standard password hasher (PBKDF2/Argon2).
        """
        from django.contrib.auth.hashers import make_password
        return make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        """
        Verifies raw_password against stored hash (PBKDF2 with legacy SHA-256 fallback).
        """
        from django.contrib.auth.hashers import check_password as django_check_password, make_password
        if not self.pass_word:
            return False

        if ":" in self.pass_word and not self.pass_word.startswith(("pbkdf2_", "argon2", "bcrypt")):
            try:
                stored_hash, salt = self.pass_word.split(":", 1)
                computed_hash = hashlib.sha256(salt.encode() + raw_password.encode()).hexdigest()
                if hmac.compare_digest(computed_hash, stored_hash):
                    self.pass_word = make_password(raw_password)
                    self.save(update_fields=["pass_word"])
                    return True
            except (ValueError, AttributeError):
                pass

        return django_check_password(raw_password, self.pass_word)

    def get_salt(self) -> str:
        if not self.pass_word:
            return ""
        return self.pass_word.split(":")[1] if ":" in self.pass_word else ""

    def set_password(self, raw_password: str):
        self.pass_word = self.hash_password(raw_password)


class VendorOTP(models.Model):
    email = models.EmailField(db_index=True)
    otp = models.CharField(max_length=6)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_used = models.BooleanField(default=False, db_index=True)
    vendor = models.ForeignKey(
        VendorDetails,
        on_delete=models.CASCADE,
        related_name="login_otps",
        null=True,
        blank=True
    )
    
    # Store registration info temporarily if they are not yet a vendor
    registration_data = models.JSONField(null=True, blank=True)

    class Meta:
        verbose_name = "Vendor OTP"
        verbose_name_plural = "Vendor OTPs"
        db_table = "vendor_otps"
        ordering = ["-created_at"]

    def is_valid(self):
        # 10 minute expiration
        from django.utils import timezone
        import datetime
        return not self.is_used and self.created_at >= timezone.now() - datetime.timedelta(minutes=10)

    def __str__(self):
        return f"{self.email} - {self.otp}"


class AdminPasswordResetOTP(models.Model):
    admin = models.ForeignKey(
        AdminDetails,
        on_delete=models.CASCADE,
        related_name="password_otps"
    )
    email = models.EmailField(db_index=True)
    otp = models.CharField(max_length=6)
    ip_address = models.CharField(max_length=64, blank=True, default="")
    location = models.CharField(max_length=255, blank=True, default="")
    user_agent = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_used = models.BooleanField(default=False, db_index=True)

    class Meta:
        verbose_name = "Admin Password Reset OTP"
        verbose_name_plural = "Admin Password Reset OTPs"
        db_table = "admin_password_reset_otp"
        indexes = [
            models.Index(fields=["admin", "is_used", "created_at"], name="idx_otp_validation"),
            models.Index(fields=["email", "is_used"], name="idx_otp_email_used"),
        ]

    def is_valid(self) -> bool:
        """
        OTP is valid if not used and within 10 minutes window.
        """
        if self.is_used:
            return False
        expiry_time = self.created_at + timedelta(minutes=10)
        return timezone.now() <= expiry_time

    def __str__(self):
        return f"OTP for {self.email} ({'Valid' if self.is_valid() else 'Expired/Used'})"


class ContentPage(models.Model):
    STATUS_CHOICES = (
        ("published", "Published"),
        ("draft", "Draft"),
    )

    CATEGORY_CHOICES = (
        ("General", "General"),
        ("Policy", "Policy & Legal"),
        ("Information", "Information & About"),
        ("Help", "Help & Support"),
        ("Custom", "Custom Landing"),
    )

    title = models.CharField(max_length=255, db_index=True)
    slug = models.SlugField(max_length=255, unique=True, db_index=True)
    category = models.CharField(max_length=100, choices=CATEGORY_CHOICES, default="General", db_index=True)
    content = models.TextField(blank=True, default="", help_text="Fallback HTML / Markdown page content")
    components = models.JSONField(default=list, blank=True, help_text="Structured dynamic component blocks (Strapi-style Dynamic Zone / Meta Boxes)")
    
    # Core Yoast SEO & Meta Tags
    focus_keyphrase = models.CharField(max_length=255, blank=True, default="", help_text="Main target search keyword")
    meta_title = models.CharField(max_length=255, blank=True, default="")
    meta_description = models.TextField(blank=True, default="")
    meta_keywords = models.CharField(max_length=255, blank=True, default="")
    canonical_url = models.CharField(max_length=500, blank=True, default="", help_text="Canonical URL tag")
    
    # Advanced Robots Control
    robots_index = models.CharField(max_length=20, default="index", choices=(("index", "Index"), ("noindex", "Noindex")))
    robots_follow = models.CharField(max_length=20, default="follow", choices=(("follow", "Follow"), ("nofollow", "Nofollow")))
    robots_advanced = models.CharField(max_length=100, blank=True, default="", help_text="e.g. noarchive, nosnippet, noimageindex")

    # Social Media / Open Graph & Twitter Cards
    og_title = models.CharField(max_length=255, blank=True, default="")
    og_description = models.TextField(blank=True, default="")
    og_image = models.CharField(max_length=500, blank=True, default="")
    twitter_title = models.CharField(max_length=255, blank=True, default="")
    twitter_description = models.TextField(blank=True, default="")
    twitter_image = models.CharField(max_length=500, blank=True, default="")
    
    # Structured Data & Schema
    schema_type = models.CharField(max_length=100, default="WebPage")
    structured_data = models.TextField(blank=True, default="", help_text="Custom JSON-LD schema or custom meta tags")

    # Publishing & Placement
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="published", db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    show_in_header = models.BooleanField(default=False)
    show_in_footer = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0)

    created_by = models.ForeignKey(
        AdminDetails,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_pages"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Content Page"
        verbose_name_plural = "Content Pages"
        db_table = "content_pages"
        ordering = ["sort_order", "-updated_at"]
        indexes = [
            models.Index(fields=["slug", "status"], name="idx_page_slug_status"),
            models.Index(fields=["category", "status"], name="idx_page_cat_status"),
        ]

    def __str__(self):
        return f"{self.title} (/{self.slug}/) - {self.status}"



class SellerProductEnquiry(models.Model):
    """
    Seller individual product enquiries submitted from frontend.
    """
    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("declined", "Declined"),
        ("correction_needed", "Needs Correction"),
    )

    ACTIVE_STATUS_CHOICES = (
        ("active", "Active"),
        ("inactive", "Inactive"),
    )

    product_id = models.CharField(max_length=30, unique=True, db_index=True, editable=False)
    vendor = models.ForeignKey(VendorDetails, on_delete=models.SET_NULL, null=True, blank=True, related_name="seller_enquiries")
    
    # Explicit fields
    title = models.CharField(max_length=255, db_index=True)
    sku = models.CharField(max_length=100, blank=True, default="")
    description = models.TextField(blank=True, default="")
    reason_to_sell = models.TextField(blank=True, default="")
    price = models.DecimalField(max_digits=13, decimal_places=2, default=0.00)
    discount_price = models.DecimalField(max_digits=13, decimal_places=2, null=True, blank=True)
    stock_quantity = models.PositiveIntegerField(default=0)
    brand = models.CharField(max_length=255, blank=True, default="")
    inventory_location = models.CharField(max_length=255, blank=True, default="")
    manufacturing_country = models.CharField(max_length=100, blank=True, default="")
    manufacturing_year = models.PositiveIntegerField(null=True, blank=True)
    dimensions = models.CharField(max_length=100, blank=True, default="")
    expiry_date = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=10, default="USD")
    excluded_countries = models.JSONField(default=list, blank=True)
    warranty = models.CharField(max_length=255, blank=True, default="")
    third_party_certificate = models.FileField(upload_to="enquiries/certificates/", null=True, blank=True)
    image = models.ImageField(upload_to="enquiries/images/", null=True, blank=True)

    enquiry_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True)
    active_status = models.CharField(max_length=20, choices=ACTIVE_STATUS_CHOICES, default="inactive", db_index=True)
    raw_data = models.JSONField(default=dict, blank=True, help_text="Flexible storage for extra fields")
    
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Seller Product Enquiry"
        verbose_name_plural = "Seller Product Enquiries"
        db_table = "seller_product_enquiries"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["enquiry_status", "created_at"], name="idx_seller_enq_status"),
            models.Index(fields=["vendor", "created_at"], name="idx_seller_vendor_created"),
        ]

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        old_status = None
        if not is_new:
            orig = SellerProductEnquiry.objects.filter(pk=self.pk).values("enquiry_status").first()
            if orig:
                old_status = orig.get("enquiry_status")

        if not self.product_id:
            max_id = SellerProductEnquiry.objects.aggregate(max_id=models.Max("id"))["max_id"] or 0
            self.product_id = f"PRO-{(max_id + 1):05d}"
            
        super().save(*args, **kwargs)

        if not is_new and (str(old_status or '').upper() != str(self.enquiry_status).upper()):
            curr_status = str(self.enquiry_status).upper()
            target_vendor = self.vendor
            if not target_vendor and self.vendor_id:
                try:
                    target_vendor = VendorDetails.objects.filter(id=self.vendor_id).first()
                except Exception:
                    target_vendor = None

            recipient_email = None
            recipient_name = "Valued Seller"
            if target_vendor:
                recipient_email = target_vendor.email
                recipient_name = target_vendor.full_name or target_vendor.company_name or target_vendor.username or "Valued Seller"

            if not recipient_email and isinstance(self.raw_data, dict):
                recipient_email = self.raw_data.get("user_email") or self.raw_data.get("email")

            if not recipient_email and hasattr(self, '_user_email') and self._user_email:
                recipient_email = str(self._user_email).strip()

            if curr_status == 'APPROVED':
                profile_info = target_vendor.get_profile_completion_details() if target_vendor else None
                is_prof_complete = profile_info["is_complete"] if profile_info else True
                pct = profile_info["percentage"] if profile_info else 100
                missing_labels = profile_info["missing_fields_labels"] if profile_info else []

                prod_title = getattr(self, "product_name", None) or getattr(self, "title", "Product")
                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        notif_title = "Listing Approved"
                        notif_msg = (
                            f"Your product '{prod_title}' has been approved and published to the marketplace."
                        )
                        create_vendor_notification(
                            vendor=target_vendor,
                            title=notif_title,
                            message=notif_msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_product_approved_email(
                            to_email=recipient_email,
                            product=self,
                            recipient_name=recipient_name,
                            is_profile_complete=is_prof_complete,
                            profile_completion_percentage=pct,
                            missing_fields_labels=missing_labels
                        )
                    except Exception:
                        pass

            elif curr_status == 'DECLINED':
                decline_reason = getattr(self, '_decline_reason', '')
                if decline_reason:
                    if not isinstance(self.raw_data, dict):
                        self.raw_data = {}
                    self.raw_data['rejection_reason'] = decline_reason
                    try:
                        SellerProductEnquiry.objects.filter(pk=self.pk).update(raw_data=self.raw_data)
                    except Exception:
                        pass
                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        msg = f"Your product '{self.title}' was not approved."
                        if decline_reason:
                            msg += f" Reason: {decline_reason}"
                        else:
                            msg += " Please review your listing specifications."
                        create_vendor_notification(
                            vendor=target_vendor,
                            title="Listing Declined",
                            message=msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_product_declined_email(
                            to_email=recipient_email,
                            product=self,
                            recipient_name=recipient_name,
                            reason=decline_reason
                        )
                    except Exception:
                        pass

            elif curr_status in ('CORRECTION_NEEDED', 'NEEDS_CORRECTION', 'CORRECTION'):
                corr_reason = getattr(self, '_correction_reason', '') or getattr(self, '_decline_reason', '')
                corr_suggestion = getattr(self, '_correction_suggestion', '')
                if not isinstance(self.raw_data, dict):
                    self.raw_data = {}
                self.raw_data['correction_reason'] = corr_reason
                self.raw_data['correction_suggestion'] = corr_suggestion
                self.raw_data['rejection_reason'] = corr_reason
                try:
                    SellerProductEnquiry.objects.filter(pk=self.pk).update(raw_data=self.raw_data)
                except Exception:
                    pass

                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        msg = f"Your product '{self.title}' requires corrections before it can be approved."
                        if corr_reason:
                            msg += f" Reason: {corr_reason}"
                        if corr_suggestion:
                            msg += f" Suggestion: {corr_suggestion}"
                        create_vendor_notification(
                            vendor=target_vendor,
                            title="Listing Needs Correction",
                            message=msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_product_correction_email(
                            to_email=recipient_email,
                            product=self,
                            recipient_name=recipient_name,
                            reason=corr_reason,
                            suggestion=corr_suggestion
                        )
                    except Exception:
                        pass

    def __str__(self):
        return f"{self.product_id} - {self.enquiry_status}"


class LotBatchEnquiry(models.Model):
    """
    Lot batch enquiries submitted with .xlsx / .csv file upload.
    """
    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("declined", "Declined"),
    )

    ACTIVE_STATUS_CHOICES = (
        ("active", "Active"),
        ("inactive", "Inactive"),
    )

    batch_id = models.CharField(max_length=30, unique=True, db_index=True, editable=False)
    uploaded_by = models.ForeignKey(VendorDetails, on_delete=models.SET_NULL, null=True, blank=True, related_name="uploaded_lots")
    file = models.FileField(upload_to="lot_enquiries/%Y/%m/", null=True, blank=True)
    
    # Explicit fields for the Lot itself
    title = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    inventory_location = models.CharField(max_length=255, blank=True, default="")
    total_price = models.DecimalField(max_digits=13, decimal_places=2, default=0.00)
    currency = models.CharField(max_length=50, default="USD")

    # Extended structured fields matching frontend lot payload
    key_brands_included = models.TextField(blank=True, default="")
    category_allocations = models.JSONField(default=list, blank=True)
    condition = models.CharField(max_length=255, blank=True, default="")
    source_type = models.CharField(max_length=255, blank=True, default="")
    inventory_stock_age = models.CharField(max_length=255, blank=True, default="")
    warehouse_images = models.JSONField(default=list, blank=True, help_text="List of Warehouse image URLs")
    videos = models.JSONField(default=list, blank=True, help_text="List of Video URLs")
    third_party_certificate_available = models.BooleanField(default=False)
    third_party_documents = models.JSONField(default=list, blank=True)
    number_of_distinct_skus = models.PositiveIntegerField(default=0, null=True, blank=True)
    total_units_quantity = models.PositiveIntegerField(default=0, null=True, blank=True)
    primary_unit_type = models.CharField(max_length=100, blank=True, default="")
    total_weight = models.CharField(max_length=100, blank=True, default="")
    load_type = models.CharField(max_length=100, blank=True, default="")
    shipping_size = models.CharField(max_length=100, blank=True, default="")
    lot_size = models.CharField(max_length=100, blank=True, default="")
    pallet_count = models.PositiveIntegerField(default=0, null=True, blank=True)
    shipping_terms = models.CharField(max_length=255, blank=True, default="")
    total_est_retail_value_msrp = models.DecimalField(max_digits=13, decimal_places=2, default=0.00, null=True, blank=True)
    ask_price_surplus_payout = models.DecimalField(max_digits=13, decimal_places=2, default=0.00, null=True, blank=True)
    offer = models.CharField(max_length=100, blank=True, default="")
    allow_counter_offers = models.BooleanField(default=True)
    excluded_export_countries = models.JSONField(default=list, blank=True)
    sale_method = models.CharField(max_length=50, blank=True, default="offer")
    
    enquiry_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True)
    active_status = models.CharField(max_length=20, choices=ACTIVE_STATUS_CHOICES, default="inactive", db_index=True)
    raw_data = models.JSONField(default=dict, blank=True, help_text="Flexible storage for extra lot fields")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Lot Batch Enquiry"
        verbose_name_plural = "Lot Batch Enquiries"
        db_table = "lot_batch_enquiries"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["enquiry_status", "created_at"], name="idx_batch_enq_status"),
            models.Index(fields=["uploaded_by", "created_at"], name="idx_batch_user_created"),
        ]

    @property
    def open_for_offers(self):
        if isinstance(self.raw_data, dict) and "open_for_offers" in self.raw_data:
            val = self.raw_data.get("open_for_offers")
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                return val.strip().lower() in ("true", "1", "yes", "t", "on")
        return self.sale_method in ("offer", "") and (not self.ask_price_surplus_payout or self.ask_price_surplus_payout == Decimal("0.00"))

    def save(self, *args, **kwargs):
        if not self.batch_id:
            max_id = LotBatchEnquiry.objects.aggregate(max_id=models.Max("id"))["max_id"] or 0
            self.batch_id = f"BAT-{(max_id + 1):05d}"
            
        if self.enquiry_status == 'approved':
            self.active_status = 'active'
        else:
            self.active_status = 'inactive'
            
        super().save(*args, **kwargs)

    @property
    def lot_number(self):
        return self.batch_id

    @property
    def listing_title(self):
        return self.title

    @listing_title.setter
    def listing_title(self, value):
        self.title = value or ""

    @property
    def lot_description_and_notes(self):
        return self.description

    @lot_description_and_notes.setter
    def lot_description_and_notes(self, value):
        self.description = value or ""

    def __str__(self):
        return f"{self.batch_id} - {self.enquiry_status}"


class MainCategory(models.Model):
    """
    Top-level categories for products.
    """
    name = models.CharField(max_length=150, unique=True, db_index=True)
    slug = models.SlugField(max_length=150, unique=True, db_index=True)
    description = models.TextField(blank=True, default="")
    image = models.ImageField(upload_to="categories/main/", null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Main Category"
        verbose_name_plural = "Main Categories"
        db_table = "main_categories"
        ordering = ["name"]

    def __str__(self):
        return self.name


class SubCategory(models.Model):
    """
    Second-level categories that belong to a MainCategory.
    """
    main_category = models.ForeignKey(MainCategory, on_delete=models.CASCADE, related_name="subcategories")
    name = models.CharField(max_length=150, db_index=True)
    slug = models.SlugField(max_length=150, unique=True, db_index=True)
    description = models.TextField(blank=True, default="")
    image = models.ImageField(upload_to="categories/sub/", null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Sub Category"
        verbose_name_plural = "Sub Categories"
        db_table = "sub_categories"
        ordering = ["main_category__name", "name"]
        unique_together = ("main_category", "name")

    def __str__(self):
        return f"{self.name} (Sub of {self.main_category.name})"



class Lot(models.Model):
    """
    Unified Lot model representing both surplus lot enquiries and live marketplace listings.
    """
    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("declined", "Declined"),
    )

    ACTIVE_STATUS_CHOICES = (
        ("active", "Active"),
        ("inactive", "Inactive"),
    )

    vendor = models.ForeignKey(VendorDetails, on_delete=models.SET_NULL, null=True, blank=True, related_name="lots")
    admin = models.ForeignKey(AdminDetails, on_delete=models.SET_NULL, null=True, blank=True, related_name="lots", help_text="Admin who created or submitted this lot")
    intake_channel = models.CharField(max_length=50, blank=True, default="", help_text="Intake channel for assisted lot submission (WhatsApp, Email, etc.)")
    lot_number = models.CharField(max_length=30, unique=True, db_index=True, editable=False)
    title = models.CharField(max_length=255, db_index=True, blank=True, default="")
    description = models.TextField(blank=True, default="")
    
    inventory_location = models.CharField(max_length=255, blank=True, default="")
    inventory_country = models.CharField(max_length=100, blank=True, default="", db_index=True)
    inventory_city = models.CharField(max_length=100, blank=True, default="", db_index=True)
    currency = models.CharField(max_length=50, default="USD")
    
    # Extended structured fields matching frontend lot payload
    key_brands_included = models.TextField(blank=True, default="")
    category_allocations = models.JSONField(default=list, blank=True)
    condition = models.CharField(max_length=255, blank=True, default="")
    source_type = models.CharField(max_length=255, blank=True, default="")
    inventory_stock_age = models.CharField(max_length=255, blank=True, default="")
    warehouse_images = models.JSONField(default=list, blank=True, help_text="List of Warehouse image URLs")
    cover_image = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="Designated cover image URL/path shown first on the frontend.",
    )
    third_party_certificate_available = models.BooleanField(default=False)
    third_party_documents = models.JSONField(default=list, blank=True)
    number_of_distinct_skus = models.PositiveIntegerField(default=0, null=True, blank=True)
    total_units_quantity = models.PositiveIntegerField(default=0, null=True, blank=True)
    primary_unit_type = models.CharField(max_length=100, blank=True, default="")
    total_weight = models.CharField(max_length=100, blank=True, default="")
    load_type = models.CharField(max_length=100, blank=True, default="")
    shipping_size = models.CharField(max_length=100, blank=True, default="")
    lot_size = models.CharField(max_length=100, blank=True, default="")
    pallet_count = models.PositiveIntegerField(default=0, null=True, blank=True)
    shipping_terms = models.CharField(max_length=255, blank=True, default="")
    total_est_retail_value_msrp = models.DecimalField(max_digits=13, decimal_places=2, default=0.00, null=True, blank=True)
    ask_price_surplus_payout = models.DecimalField(max_digits=13, decimal_places=2, default=0.00, null=True, blank=True)
    offer = models.CharField(max_length=100, blank=True, default="")
    excluded_export_countries = models.JSONField(default=list, blank=True)
    sale_method = models.CharField(max_length=50, blank=True, default="offer")

    file = models.FileField(upload_to="lot_enquiries/%Y/%m/", null=True, blank=True)
    enquiry_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True)
    active_status = models.CharField(max_length=20, choices=ACTIVE_STATUS_CHOICES, default="inactive", db_index=True)
    is_active = models.BooleanField(default=False, db_index=True)
    raw_data = models.JSONField(default=dict, blank=True, help_text="Flexible storage for extra lot specifications and product manifest")
    views_count = models.PositiveIntegerField(default=0, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Lot"
        verbose_name_plural = "Lots"
        db_table = "lots"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["is_active", "enquiry_status"], name="idx_lot_active_status"),
            models.Index(fields=["vendor", "created_at"], name="idx_lot_vendor_created"),
        ]

    def save(self, *args, **kwargs):
        orig_status = None
        if self.pk:
            orig = Lot.objects.filter(pk=self.pk).values("enquiry_status").first()
            if orig:
                orig_status = orig["enquiry_status"]

        if not self.lot_number:
            max_id = Lot.objects.aggregate(max_id=models.Max("id"))["max_id"] or 0
            cand_num = max_id + 1
            while Lot.objects.filter(lot_number=f"LOT-{cand_num:05d}").exists():
                cand_num += 1
            self.lot_number = f"LOT-{cand_num:05d}"
            
        # Enforce rule: Lot can ONLY be active if its enquiry_status is 'approved'
        if str(self.enquiry_status).lower() != 'approved':
            self.is_active = False
            self.active_status = 'inactive'
        elif self.is_active or str(self.active_status).lower() == 'active':
            self.is_active = True
            self.active_status = 'active'
        else:
            self.is_active = False
        # Normalize MSRP and Liquidation Price to 2 decimal places
        for _pf in ("total_est_retail_value_msrp", "ask_price_surplus_payout"):
            _pv = getattr(self, _pf, None)
            if _pv is not None:
                try:
                    setattr(self, _pf, Decimal(str(_pv)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                except Exception:
                    pass

        # Offer is strictly calculated by MSRP and Liquidation Price (ask_price_surplus_payout), never adding 10% platform markup into offer
        if self.total_est_retail_value_msrp and self.ask_price_surplus_payout:
            try:
                msrp_d = Decimal(str(self.total_est_retail_value_msrp))
                ask_d = Decimal(str(self.ask_price_surplus_payout))
                if msrp_d > Decimal("0.00") and ask_d > Decimal("0.00") and msrp_d > ask_d:
                    if not (self.offer and any(kw in str(self.offer).lower() for kw in ("open to offer", "open for offers", "negotiable"))):
                        discount_pct = int(round(((msrp_d - ask_d) / msrp_d) * Decimal("100")))
                        self.offer = f"{discount_pct}% Off MSRP"
            except Exception:
                pass
        elif self.open_for_offers or (self.sale_method == "offer" and (not self.ask_price_surplus_payout or self.ask_price_surplus_payout == Decimal("0.00"))):
            if not self.offer:
                self.offer = "Open for Offers"

        update_fields = kwargs.get("update_fields")
        if update_fields is None or any(f in update_fields for f in ("warehouse_images", "cover_image")):
            self._sync_cover_and_warehouse_images()
            if update_fields is not None:
                uf_set = set(update_fields)
                uf_set.update({"warehouse_images", "cover_image"})
                if isinstance(self.raw_data, dict):
                    uf_set.add("raw_data")
                kwargs["update_fields"] = list(uf_set)

        super().save(*args, **kwargs)

        curr_status = str(self.enquiry_status).lower() if self.enquiry_status else ""
        prev_status = str(orig_status).lower() if orig_status else ""

        has_explicit_decline = (curr_status == 'declined' and bool(getattr(self, '_decline_reason', None)))
        has_explicit_correction = (curr_status in ('correction_needed', 'needs_correction', 'correction') and bool(getattr(self, '_correction_reason', None) or getattr(self, '_decline_reason', None)))
        # Trigger notifications & emails on status transition to approved, declined, or correction_needed
        if (prev_status != curr_status or has_explicit_decline or has_explicit_correction) and curr_status in ('approved', 'declined', 'correction_needed', 'needs_correction', 'correction'):
            target_vendor = self.vendor
            if not target_vendor and self.vendor_id:
                try:
                    target_vendor = VendorDetails.objects.filter(id=self.vendor_id).first()
                except Exception:
                    target_vendor = None

            if not target_vendor and hasattr(self, '_user_id') and self._user_id:
                try:
                    from .models import VendorDetails
                    u_str = str(self._user_id).strip()
                    clean_id = u_str[4:].strip() if u_str.upper().startswith("USR-") else u_str
                    if clean_id.isdigit():
                        target_vendor = VendorDetails.objects.filter(id=int(clean_id)).first()
                    if not target_vendor:
                        target_vendor = VendorDetails.objects.filter(email__iexact=u_str).first()
                except Exception:
                    target_vendor = None

            if not target_vendor and isinstance(self.raw_data, dict):
                raw_vid = self.raw_data.get('vendor_id') or self.raw_data.get('user_id')
                if raw_vid:
                    try:
                        from .models import VendorDetails
                        u_str = str(raw_vid).strip()
                        clean_id = u_str[4:].strip() if u_str.upper().startswith("USR-") else u_str
                        if clean_id.isdigit():
                            target_vendor = VendorDetails.objects.filter(id=int(clean_id)).first()
                        if not target_vendor:
                            target_vendor = VendorDetails.objects.filter(email__iexact=u_str).first()
                    except Exception:
                        pass

            recipient_email = None
            recipient_name = "Valued Seller"
            if target_vendor and target_vendor.email:
                recipient_email = str(target_vendor.email).strip()
                recipient_name = target_vendor.full_name or target_vendor.company_name or target_vendor.username or "Valued Seller"

            if not recipient_email and isinstance(self.raw_data, dict):
                recipient_email = (self.raw_data.get("user_email") or self.raw_data.get("email") or self.raw_data.get("seller_email") or "").strip()
                if not target_vendor:
                    recipient_name = self.raw_data.get("user_name") or self.raw_data.get("seller_name") or "Valued Seller"

            if not recipient_email and hasattr(self, '_user_email') and self._user_email:
                recipient_email = str(self._user_email).strip()

            if not recipient_email and self.admin and self.admin.email:
                recipient_email = str(self.admin.email).strip()
                recipient_name = self.admin.username or "Admin"

            if curr_status == 'approved':
                profile_info = target_vendor.get_profile_completion_details() if target_vendor else None
                is_prof_complete = profile_info["is_complete"] if profile_info else True
                pct = profile_info["percentage"] if profile_info else 100
                missing_labels = profile_info["missing_fields_labels"] if profile_info else []

                lot_name = self.title or self.lot_number
                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        notif_title = "Lot Listing Approved"
                        notif_msg = (
                            f"Your lot '{lot_name}' has been approved and published to the marketplace."
                        )
                        create_vendor_notification(
                            vendor=target_vendor,
                            title=notif_title,
                            message=notif_msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_lot_approved_email(
                            to_email=recipient_email,
                            lot=self,
                            recipient_name=recipient_name,
                            is_profile_complete=is_prof_complete,
                            profile_completion_percentage=pct,
                            missing_fields_labels=missing_labels
                        )
                    except Exception as e:
                        logger.error(f"Failed to send lot approved email: {e}")

            elif curr_status == 'declined':
                decline_reason = getattr(self, '_decline_reason', '')
                if decline_reason:
                    if not isinstance(self.raw_data, dict):
                        self.raw_data = {}
                    self.raw_data['rejection_reason'] = decline_reason
                    try:
                        Lot.objects.filter(pk=self.pk).update(raw_data=self.raw_data)
                    except Exception:
                        pass
                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        msg = f"Your lot '{self.title or self.lot_number}' was not approved."
                        if decline_reason:
                            msg += f" Reason: {decline_reason}"
                        else:
                            msg += " Please review your lot manifest and specifications."
                        create_vendor_notification(
                            vendor=target_vendor,
                            title="Lot Listing Declined",
                            message=msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_lot_declined_email(
                            to_email=recipient_email,
                            lot=self,
                            recipient_name=recipient_name,
                            reason=decline_reason
                        )
                    except Exception as e:
                        logger.error(f"Failed to send lot declined email: {e}")

            elif curr_status in ('correction_needed', 'needs_correction', 'correction'):
                corr_reason = getattr(self, '_correction_reason', '') or getattr(self, '_decline_reason', '')
                corr_suggestion = getattr(self, '_correction_suggestion', '')
                if not isinstance(self.raw_data, dict):
                    self.raw_data = {}
                self.raw_data['correction_reason'] = corr_reason
                self.raw_data['correction_suggestion'] = corr_suggestion
                self.raw_data['rejection_reason'] = corr_reason
                try:
                    Lot.objects.filter(pk=self.pk).update(raw_data=self.raw_data)
                except Exception:
                    pass

                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        msg = f"Your bulk lot '{self.title or self.lot_number}' requires corrections before it can be approved."
                        if corr_reason:
                            msg += f" Reason: {corr_reason}"
                        if corr_suggestion:
                            msg += f" Suggestion: {corr_suggestion}"
                        create_vendor_notification(
                            vendor=target_vendor,
                            title="Lot Listing Needs Correction",
                            message=msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_lot_correction_email(
                            to_email=recipient_email,
                            lot=self,
                            recipient_name=recipient_name,
                            reason=corr_reason,
                            suggestion=corr_suggestion
                        )
                    except Exception as e:
                        logger.error(f"Failed to send lot correction email: {e}")

        if self.is_active and str(self.enquiry_status).lower() == "approved":
            try:
                from .semantic_search import sync_lot_embedding
                sync_lot_embedding(self)
            except Exception:
                pass

    @property
    def open_for_offers(self):
        if isinstance(self.raw_data, dict) and "open_for_offers" in self.raw_data:
            val = self.raw_data.get("open_for_offers")
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                return val.strip().lower() in ("true", "1", "yes", "t", "on")
        return self.sale_method in ("offer", "") and (not self.ask_price_surplus_payout or self.ask_price_surplus_payout == Decimal("0.00"))

    @property
    def batch_id(self):
        return self.lot_number

    @property
    def primary_category(self):
        if isinstance(self.category_allocations, list) and len(self.category_allocations) > 0:
            first = self.category_allocations[0]
            if isinstance(first, dict):
                return first.get("category_name", "") or first.get("category", "")
        if "raw_data" not in self.get_deferred_fields() and isinstance(self.raw_data, dict):
            return self.raw_data.get("category", "") or self.raw_data.get("subcategory", "")
        return ""

    @staticmethod
    def _get_category_lookup_cache():
        """
        Cached in-memory lookup of active/all MainCategory & SubCategory names/IDs (15 min)
        so Lot.category_id and Lot.main_category_id never execute repeated DB queries.
        """
        from django.core.cache import cache
        key = "lot_category_lookup_map_v1"
        data = cache.get(key)
        if data is None:
            mains = list(MainCategory.objects.values_list("id", "name"))
            subs = list(SubCategory.objects.values_list("id", "main_category_id", "name"))
            data = {
                "mains": mains,
                "main_by_name": {str(n).strip().lower(): mid for mid, n in mains if n},
                "sub_by_id": {sid: (mid, n) for sid, mid, n in subs},
                "sub_by_main_name": {(mid, str(n).strip().lower()): sid for sid, mid, n in subs if n},
                "sub_by_name": {str(n).strip().lower(): sid for sid, _mid, n in subs if n},
            }
            cache.set(key, data, timeout=900)
        return data

    @property
    def category_id(self):
        """Returns the primary subcategory ID for this lot."""
        if isinstance(self.category_allocations, list) and len(self.category_allocations) > 0:
            for alloc in self.category_allocations:
                if isinstance(alloc, dict):
                    cid = alloc.get("category_id") or alloc.get("subcategory_id")
                    if cid is not None:
                        try:
                            return int(cid)
                        except (ValueError, TypeError):
                            pass
        if "raw_data" not in self.get_deferred_fields() and isinstance(self.raw_data, dict):
            cid = self.raw_data.get("subcategory_id") or self.raw_data.get("category_id")
            if cid is not None:
                try:
                    return int(cid)
                except (ValueError, TypeError):
                    pass

        # Match subcategory by name using cached category map (0 DB queries when warm)
        sub_name = self.category_name
        if sub_name:
            clean_sub_low = str(sub_name).strip().lower()
            cmap = self._get_category_lookup_cache()
            mid = self.main_category_id
            if mid and (mid, clean_sub_low) in cmap["sub_by_main_name"]:
                return cmap["sub_by_main_name"][(mid, clean_sub_low)]
            if clean_sub_low in cmap["sub_by_name"]:
                return cmap["sub_by_name"][clean_sub_low]

        return None

    @property
    def subcategory_id(self):
        return self.category_id

    @property
    def main_category_id(self):
        """Returns the primary main category ID for this lot."""
        if isinstance(self.category_allocations, list) and len(self.category_allocations) > 0:
            for alloc in self.category_allocations:
                if isinstance(alloc, dict):
                    mid = alloc.get("main_category_id")
                    if mid is not None:
                        try:
                            return int(mid)
                        except (ValueError, TypeError):
                            pass
        if "raw_data" not in self.get_deferred_fields() and isinstance(self.raw_data, dict):
            mid = self.raw_data.get("main_category_id")
            if mid is not None:
                try:
                    return int(mid)
                except (ValueError, TypeError):
                    pass

        # Check if category_id maps to a subcategory with main category
        cid = None
        if isinstance(self.category_allocations, list) and len(self.category_allocations) > 0:
            for alloc in self.category_allocations:
                if isinstance(alloc, dict):
                    cid = alloc.get("category_id") or alloc.get("subcategory_id")
                    if cid:
                        break
        if not cid and "raw_data" not in self.get_deferred_fields() and isinstance(self.raw_data, dict):
            cid = self.raw_data.get("subcategory_id") or self.raw_data.get("category_id")
        cmap = self._get_category_lookup_cache()
        if cid:
            try:
                sub_entry = cmap["sub_by_id"].get(int(cid))
                if sub_entry and sub_entry[0]:
                    return sub_entry[0]
            except (ValueError, TypeError):
                pass

        # Match category_name against cached MainCategory lookup
        cat_name = self.category_name
        raw_main = ""
        if "raw_data" not in self.get_deferred_fields() and isinstance(self.raw_data, dict):
            raw_main = str(self.raw_data.get("main_category") or "").strip()
        names_to_try = [n for n in (raw_main, cat_name) if n]
        for name in names_to_try:
            name_lower = name.lower()
            exact_mid = cmap["main_by_name"].get(name_lower)
            if exact_mid:
                return exact_mid
            stem = name_lower.rstrip("s")
            for mid, m_name in cmap["mains"]:
                m_lower = str(m_name or "").lower()
                if name_lower in m_lower or m_lower in name_lower or (len(stem) >= 4 and stem in m_lower):
                    return mid
                for word in name_lower.split():
                    w_stem = word.rstrip("s")
                    if len(w_stem) >= 4 and (w_stem in m_lower or word in m_lower):
                        return mid

        return None

    @property
    def category_name(self):
        """Returns the primary subcategory name for this lot."""
        if isinstance(self.category_allocations, list) and len(self.category_allocations) > 0:
            for alloc in self.category_allocations:
                if isinstance(alloc, dict):
                    name = alloc.get("category_name") or alloc.get("category") or alloc.get("subcategory")
                    if name:
                        return str(name).strip()
                elif isinstance(alloc, str) and alloc.strip():
                    return alloc.strip()
        if "raw_data" not in self.get_deferred_fields() and isinstance(self.raw_data, dict):
            name = self.raw_data.get("subcategory") or self.raw_data.get("category")
            if name:
                return str(name).strip()
        return ""

    @property
    def formatted_vendor_id(self):
        if self.vendor:
            return self.vendor.user_id
        if self.vendor_id:
            return f"USR-{self.vendor_id:04d}"
        return ""

    @property
    def vendor_user_id(self):
        return self.formatted_vendor_id

    @staticmethod
    def _is_video_url(url_val) -> bool:
        if not url_val:
            return False
        clean = str(url_val).strip().lower().split("?")[0]
        return any(clean.endswith(ext) for ext in (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v"))

    @staticmethod
    def _flatten_warehouse_images(raw_imgs):
        import json
        if isinstance(raw_imgs, str):
            try:
                raw_imgs = json.loads(raw_imgs)
            except Exception:
                raw_imgs = [raw_imgs] if raw_imgs.strip() else []
        if not isinstance(raw_imgs, list):
            raw_imgs = [raw_imgs] if raw_imgs else []

        expanded = []
        for item in raw_imgs:
            if not item:
                continue
            if isinstance(item, str) and item.strip().startswith("[") and item.strip().endswith("]"):
                try:
                    parsed = json.loads(item)
                    if isinstance(parsed, list):
                        for sub in parsed:
                            if sub and str(sub).strip():
                                expanded.append(str(sub).strip())
                        continue
                except Exception:
                    pass
            s = str(item).strip()
            if s:
                expanded.append(s)
        return expanded

    def get_ordered_warehouse_images(self):
        """
        Returns warehouse_images as a clean list of URLs/paths with the designated cover_image first.
        """
        import urllib.parse
        imgs = self._flatten_warehouse_images(self.warehouse_images)
        if not imgs:
            return []

        cover = str(self.cover_image or "").strip()
        if cover:
            cover_unquoted = urllib.parse.unquote(cover)
            match_idx = None
            for idx, item in enumerate(imgs):
                if item == cover or urllib.parse.unquote(item) == cover_unquoted:
                    match_idx = idx
                    break
            if match_idx is not None and match_idx > 0:
                chosen = imgs.pop(match_idx)
                imgs.insert(0, chosen)
        return imgs

    def _sync_cover_and_warehouse_images(self):
        """
        Keeps Lot.cover_image and Lot.warehouse_images[0] synchronized on save.
        """
        import urllib.parse
        imgs = self._flatten_warehouse_images(self.warehouse_images)
        if not imgs:
            self.warehouse_images = []
            self.cover_image = ""
        else:
            cover = str(self.cover_image or "").strip()
            match_idx = None
            if cover:
                cover_unquoted = urllib.parse.unquote(cover)
                for idx, item in enumerate(imgs):
                    if item == cover or urllib.parse.unquote(item) == cover_unquoted:
                        match_idx = idx
                        break

            if match_idx is not None:
                if match_idx > 0:
                    chosen = imgs.pop(match_idx)
                    imgs.insert(0, chosen)
                self.cover_image = imgs[0]
            else:
                # Default cover: first non-video image (or first media item if only videos exist)
                first_img_idx = next(
                    (i for i, item in enumerate(imgs) if not self._is_video_url(item)),
                    0,
                )
                if first_img_idx > 0:
                    chosen = imgs.pop(first_img_idx)
                    imgs.insert(0, chosen)
                self.cover_image = imgs[0] if not self._is_video_url(imgs[0]) else ""
            self.warehouse_images = imgs

        if isinstance(self.raw_data, dict):
            self.raw_data["warehouse_images"] = self.warehouse_images
            self.raw_data["cover_image"] = self.cover_image

    def set_cover_image(self, image_val=None, index=None):
        """
        Designates an existing warehouse image as the lot's cover image and moves it to index 0.
        Returns (success: bool, message: str, chosen_raw: str).
        """
        import urllib.parse
        from .utils import resolve_media_url

        imgs = self.get_ordered_warehouse_images()
        if not imgs:
            return False, "No warehouse images available for this lot.", ""

        chosen_idx = None
        if index is not None and str(index).isdigit():
            i = int(index)
            if 0 <= i < len(imgs):
                chosen_idx = i

        if chosen_idx is None and image_val:
            target_str = str(image_val).strip()
            target_unquoted = urllib.parse.unquote(target_str)
            target_resolved = resolve_media_url(target_str)
            for idx, item in enumerate(imgs):
                if (
                    item == target_str
                    or urllib.parse.unquote(item) == target_unquoted
                    or (target_resolved and resolve_media_url(item) == target_resolved)
                ):
                    chosen_idx = idx
                    break

        if chosen_idx is None:
            return False, "Target image not found in this lot.", ""

        if self._is_video_url(imgs[chosen_idx]):
            return False, "Videos cannot be set as the cover image. Please select an image.", ""

        chosen = imgs.pop(chosen_idx)
        imgs.insert(0, chosen)

        self.warehouse_images = imgs
        self.cover_image = chosen
        if not isinstance(self.raw_data, dict):
            self.raw_data = {}
        self.raw_data["warehouse_images"] = imgs
        self.raw_data["cover_image"] = chosen
        self.save(update_fields=["warehouse_images", "cover_image", "raw_data", "updated_at"])
        return True, "Cover image updated successfully.", chosen

    def __str__(self):
        return f"{self.title or self.lot_number} ({self.lot_number}) - {self.enquiry_status}"

def get_next_lot_product_number():
    """
    Safely determines the next unused integer sequence number for 'BLK-XXXXX' product identifiers.
    Guarantees no collisions with existing rows, even under concurrent intake or race conditions.
    """
    from django.db import connection
    next_num = None
    try:
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("""
                    SELECT COALESCE(MAX(
                        CASE 
                            WHEN product_id ~ '^BLK-[0-9]+$' 
                            THEN CAST(SUBSTRING(product_id FROM 5) AS BIGINT)
                            ELSE 0 
                        END
                    ), 0)
                    FROM lot_products;
                """)
                row = cursor.fetchone()
                if row and row[0] is not None and int(row[0]) > 0:
                    next_num = int(row[0]) + 1
    except Exception:
        pass

    if not next_num:
        try:
            last_item = LotProduct.objects.filter(product_id__startswith="BLK-").order_by("-id").first()
            if last_item and last_item.product_id:
                raw_num = last_item.product_id.replace("BLK-", "").strip()
                if raw_num.isdigit():
                    next_num = int(raw_num) + 1
        except Exception:
            pass

    if not next_num:
        try:
            max_id = LotProduct.objects.aggregate(max_id=models.Max("id"))["max_id"] or 0
            next_num = max_id + 1
        except Exception:
            next_num = 1

    while LotProduct.objects.filter(product_id=f"BLK-{next_num:05d}").exists():
        next_num += 1

    return next_num


def get_next_lot_product_id():
    """
    Safely generates the next unique 'BLK-XXXXX' product identifier.
    """
    return f"BLK-{get_next_lot_product_number():05d}"


def allocate_lot_product_ids(count):
    """
    Allocates `count` guaranteed-unique sequential 'BLK-XXXXX' identifiers in a single DB pass
    for bulk_create, eliminating thousands of per-row queries and savepoints on large manifests.
    """
    if not count or count <= 0:
        return []

    from django.db import connection
    is_postgres = connection.vendor == "postgresql"
    try:
        if is_postgres and connection.in_atomic_block:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(73491825);")
    except Exception:
        pass

    start_num = get_next_lot_product_number()
    candidates = [f"BLK-{(start_num + i):05d}" for i in range(count)]

    if not is_postgres:
        existing = set(
            LotProduct.objects.filter(product_id__in=candidates).values_list("product_id", flat=True)
        )
        if existing:
            while any(c in existing for c in candidates):
                start_num += count
                candidates = [f"BLK-{(start_num + i):05d}" for i in range(count)]
                existing = set(
                    LotProduct.objects.filter(product_id__in=candidates).values_list("product_id", flat=True)
                )

    return candidates


class LotProduct(models.Model):
    """
    Individual lot products inside a Lot.
    """
    lot = models.ForeignKey(Lot, on_delete=models.CASCADE, related_name="products", null=True, blank=True)
    enquiry = models.ForeignKey(LotBatchEnquiry, on_delete=models.CASCADE, related_name="products", null=True, blank=True)
    product_id = models.CharField(max_length=30, unique=True, db_index=True, editable=False)
    
    product_name = models.CharField(max_length=255, blank=True, default="")
    quantity = models.PositiveIntegerField(default=0)
    condition = models.CharField(max_length=255, blank=True, default="")
    
    raw_data = models.JSONField(default=dict, blank=True, help_text="Flexible storage for individual lot fields")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Lot Product"
        verbose_name_plural = "Lot Products"
        db_table = "lot_products"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["lot", "created_at"], name="idx_lotprod_lot_created"),
            models.Index(fields=["enquiry", "created_at"], name="idx_lotprod_enq_created"),
        ]

    def save(self, *args, **kwargs):
        # Lot products inside a lot batch must NEVER have IDs starting with 'PRO-'.
        # 'PRO-' is strictly reserved for standalone marketplace Product listings.
        # Lot products use 'BLK-XXXXX' batch line-item identifiers.
        from django.db import IntegrityError, transaction

        if not self.product_id or str(self.product_id).upper().startswith("PRO-"):
            self.product_id = get_next_lot_product_id()

        max_retries = 10
        for attempt in range(max_retries):
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                err_msg = str(exc).lower()
                if ("product_id" in err_msg or "lot_products_product_id_key" in err_msg) and attempt < max_retries - 1:
                    # Regenerate guaranteed next unique BLK ID on collision
                    self.product_id = get_next_lot_product_id()
                else:
                    raise

    def __str__(self):
        return f"{self.product_id} (Lot {self.lot.lot_number if self.lot else 'None'})"



def _get_next_prefixed_code(table_name: str, field_name: str, model_cls, prefix: str, exclude_pk=None) -> str:
    """
    Safely generates the next unique sequential code with the given prefix (e.g. PRO-00001).
    Checks PostgreSQL max numeric suffix and falls back cleanly on SQLite/ORM.
    """
    from django.db import connection
    next_num = None
    start_pos = len(prefix) + 1
    regex = f"^{prefix}[0-9]+$"
    try:
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute(f"""
                    SELECT COALESCE(MAX(
                        CASE
                            WHEN {field_name} ~ %s
                            THEN CAST(SUBSTRING({field_name} FROM %s) AS BIGINT)
                            ELSE 0
                        END
                    ), 0)
                    FROM {table_name};
                """, [regex, start_pos])
                row = cursor.fetchone()
                if row and row[0] is not None and int(row[0]) > 0:
                    next_num = int(row[0]) + 1
    except Exception:
        pass

    if not next_num:
        try:
            last_item = model_cls.objects.filter(**{f"{field_name}__startswith": prefix}).order_by("-id").first()
            val = getattr(last_item, field_name, "") if last_item else ""
            if val:
                raw_num = str(val).replace(prefix, "", 1).strip()
                if raw_num.isdigit():
                    next_num = int(raw_num) + 1
        except Exception:
            pass

    if not next_num:
        try:
            max_id = model_cls.objects.aggregate(max_id=models.Max("id"))["max_id"] or 0
            next_num = max_id + 1
        except Exception:
            next_num = 1

    candidate = f"{prefix}{next_num:05d}"
    while True:
        qs = model_cls.objects.filter(**{f"{field_name}__iexact": candidate})
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if not qs.exists():
            break
        next_num += 1
        candidate = f"{prefix}{next_num:05d}"

    return candidate


def get_next_product_id(exclude_pk=None) -> str:
    """Generates the next unique 'PRO-XXXXX' product_id."""
    return _get_next_prefixed_code("products", "product_id", Product, "PRO-", exclude_pk=exclude_pk)


def generate_random_product_code() -> str:
    """Generates a 6-character alphanumeric code formatted as 3 digits + 3 uppercase letters (e.g., 861YWZ)."""
    digits = "".join(secrets.choice(string.digits) for _ in range(3))
    letters = "".join(secrets.choice(string.ascii_uppercase) for _ in range(3))
    return f"{digits}{letters}"


def get_next_product_code(preferred: str = "", exclude_pk=None) -> str:
    """
    Returns a guaranteed unique e-commerce product_code in '861YWZ' format
    (3 digits + 3 uppercase letters), honoring an explicit custom preferred code when unused.
    """
    pref = (preferred or "").strip()
    if pref:
        qs = Product.objects.filter(product_code__iexact=pref)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if not qs.exists():
            return pref

    while True:
        candidate = generate_random_product_code()
        qs = Product.objects.filter(product_code__iexact=candidate)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if not qs.exists():
            return candidate


def compute_product_moq(quantity) -> int:
    """
    Computes Product MOQ from available quantity:
    - If quantity > 20 (or == 20): MOQ is 20
    - If 0 < quantity < 20: MOQ is the max available quantity
    - If quantity <= 0: MOQ is 0
    """
    try:
        qty = int(quantity or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0:
        return 0
    return 20 if qty >= 20 else qty


class Product(models.Model):
    """
    Core Product model for single item listings and seller enquiries.
    """
    product_id = models.CharField(max_length=30, unique=True, blank=True, default="", db_index=True)
    product_code = models.CharField(
        max_length=100,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Mandatory unique e-commerce product code / SKU (auto-generated if omitted)"
    )
    admin = models.ForeignKey(
        AdminDetails,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products",
        help_text="Admin who created or submitted this product"
    )
    vendor = models.ForeignKey(
        VendorDetails, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="products"
    )
    product_name = models.CharField(max_length=255, db_index=True)
    
    category = models.ForeignKey(
        MainCategory, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="products"
    )
    subcategory = models.ForeignKey(
        SubCategory, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="products"
    )
    brand_name = models.CharField(max_length=255, blank=True, default="", db_index=True)
    model_no = models.CharField(max_length=255, blank=True, default="", db_index=True, help_text="Model No. / Part Number")
    
    manufacturing_country = models.CharField(max_length=100, blank=True, default="")
    inventory_country = models.CharField(max_length=100, blank=True, default="", db_index=True, help_text="Warehouse / stock inventory country")
    inventory_city = models.CharField(max_length=100, blank=True, default="", db_index=True, help_text="Warehouse / stock inventory city")
    inventory_location = models.CharField(max_length=255, blank=True, default="", help_text="Warehouse / stock location")
    intake_channel = models.CharField(max_length=50, blank=True, default="", help_text="Intake channel for assisted product submission (WhatsApp, Email, etc.)")
    manufacturing_year = models.PositiveIntegerField(null=True, blank=True)
    dimensions = models.CharField(max_length=100, blank=True, default="")
    expiry_date = models.DateField(null=True, blank=True)
    excluded_countries = models.JSONField(default=list, blank=True, help_text="List of excluded country codes")
    
    quantity = models.PositiveIntegerField(default=0, db_index=True)
    moq = models.PositiveIntegerField(null=True, blank=True, help_text="Minimum Order Quantity (MOQ)")
    currency = models.CharField(max_length=10, default="USD")
    liquidating_price = models.DecimalField(max_digits=13, decimal_places=2, default=0.00, db_index=True, help_text="Liquidating Price per unit")
    msrp = models.DecimalField(max_digits=13, decimal_places=2, null=True, blank=True, help_text="MSRP / Original Retail Price")
    current_price = models.DecimalField(max_digits=13, decimal_places=2, default=0.00, db_index=True, help_text="Auto-calculated buyer price")
    offer = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="Offer / discount percentage")
    
    description = models.TextField(blank=True, default="")
    reason_to_sell = models.TextField(blank=True, default="")
    warranty = models.CharField(max_length=255, blank=True, default="")
    warranty_attachment = models.CharField(max_length=1000, blank=True, default="", help_text="Cloudflare S3 PDF link")
    
    third_party_certificate = models.BooleanField(default=False, db_index=True, help_text="3rd Party Certificate as boolean value")
    third_party_documents = models.CharField(max_length=1000, blank=True, default="", help_text="Cloudflare S3 documents link")
    
    ENQUIRY_STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('DECLINED', 'Declined'),
        ('CORRECTION_NEEDED', 'Needs Correction'),
    ]
    
    enquiry_status = models.CharField(
        max_length=20, 
        choices=ENQUIRY_STATUS_CHOICES, 
        default='PENDING',
        db_index=True
    )
    is_active = models.BooleanField(default=False, db_index=True)
    date_approved = models.DateTimeField(null=True, blank=True, db_index=True, help_text="Timestamp when product enquiry status was set to APPROVED")
    rejection_reason = models.TextField(blank=True, default="", help_text="Recorded reason when product listing is declined")
    correction_reason = models.TextField(blank=True, default="", help_text="Recorded reason when corrections are requested")
    correction_suggestion = models.TextField(blank=True, default="", help_text="Recorded admin suggestion when corrections are requested")
    views_count = models.PositiveIntegerField(default=0, db_index=True)

    # Collection & Showcase Flags
    is_featured = models.BooleanField(default=False, db_index=True, help_text="Featured Deal showcase")
    is_best_selling = models.BooleanField(default=False, db_index=True, help_text="Best Selling showcase")
    is_new_arrival = models.BooleanField(default=False, db_index=True, help_text="New Arrival showcase")

    # Ordering / Sequences (lower number appears first, e.g. 1, 2, 3...)
    display_order = models.PositiveIntegerField(default=0, db_index=True, help_text="General display order")
    featured_order = models.PositiveIntegerField(default=0, db_index=True, help_text="Order in Featured Deals")
    best_selling_order = models.PositiveIntegerField(default=0, db_index=True, help_text="Order in Best Selling")
    new_arrival_order = models.PositiveIntegerField(default=0, db_index=True, help_text="Order in New Arrivals")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def active_status(self) -> str:
        return "active" if self.is_active else "inactive"

    class Meta:
        verbose_name = "Product"
        verbose_name_plural = "Products"
        db_table = "products"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(condition=models.Q(liquidating_price__gte=0), name="check_product_liquidating_price_gte_0"),
            models.CheckConstraint(condition=models.Q(current_price__gte=0), name="check_product_current_price_gte_0"),
            models.CheckConstraint(condition=models.Q(quantity__gte=0), name="check_product_quantity_gte_0"),
        ]
        indexes = [
            models.Index(fields=["is_active", "enquiry_status"], name="idx_prod_active_status"),
            models.Index(fields=["category", "is_active"], name="idx_prod_cat_active"),
            models.Index(fields=["subcategory", "is_active"], name="idx_prod_subcat_active"),
            models.Index(fields=["vendor", "created_at"], name="idx_prod_vendor_created"),
        ]

    def save(self, *args, **kwargs):
        from django.db import IntegrityError, transaction

        is_new = self.pk is None
        old_status = None
        if not is_new:
            orig = Product.objects.filter(pk=self.pk).values("enquiry_status").first()
            if orig:
                old_status = orig.get("enquiry_status")

        self.product_id = (self.product_id or "").strip()
        self.product_code = (self.product_code or "").strip()
        auto_pid = not bool(self.product_id)
        auto_pcode = not bool(self.product_code)

        if auto_pid:
            self.product_id = get_next_product_id(exclude_pk=self.pk)
        if auto_pcode:
            self.product_code = get_next_product_code(exclude_pk=self.pk)

        if self.moq is None:
            self.moq = compute_product_moq(self.quantity)

        # Normalize liquidation price & MSRP to 2 decimal places and calculate buyer price (+10% markup)
        if self.liquidating_price is not None:
            self.liquidating_price = Decimal(str(self.liquidating_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if self.msrp is not None:
            self.msrp = Decimal(str(self.msrp)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if self.liquidating_price:
            val = Decimal(str(self.liquidating_price)) * Decimal("1.10")
            self.current_price = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            self.current_price = Decimal("0.00")

        # Offer is strictly calculated by MSRP and Liquidation Price (never adding 10% platform markup into offer)
        if self.msrp and Decimal(str(self.msrp)) > Decimal("0.00") and self.liquidating_price and Decimal(str(self.msrp)) > Decimal(str(self.liquidating_price)):
            self.offer = (((Decimal(str(self.msrp)) - Decimal(str(self.liquidating_price))) / Decimal(str(self.msrp))) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # Auto-set date_approved and enforce active rule
        curr_status_pre = str(self.enquiry_status).upper()
        if curr_status_pre == 'APPROVED':
            if not self.date_approved:
                self.date_approved = timezone.now()
        else:
            self.date_approved = None
            # Enforce rule: Product can ONLY be active if its enquiry_status is 'APPROVED'
            self.is_active = False

        if curr_status_pre == 'DECLINED':
            decl_r = str(getattr(self, '_decline_reason', '') or '').strip()
            if decl_r:
                self.rejection_reason = decl_r
        elif curr_status_pre in ('CORRECTION_NEEDED', 'NEEDS_CORRECTION', 'CORRECTION'):
            corr_r = str(getattr(self, '_correction_reason', '') or getattr(self, '_decline_reason', '') or '').strip()
            corr_s = str(getattr(self, '_correction_suggestion', '') or '').strip()
            if corr_r:
                self.correction_reason = corr_r
            if corr_s:
                self.correction_suggestion = corr_s

        max_retries = 10
        for attempt in range(max_retries):
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                break
            except IntegrityError as exc:
                err_msg = str(exc).lower()
                retried = False
                if auto_pid and "product_id" in err_msg and attempt < max_retries - 1:
                    self.product_id = get_next_product_id(exclude_pk=self.pk)
                    retried = True
                if auto_pcode and "product_code" in err_msg and attempt < max_retries - 1:
                    self.product_code = get_next_product_code(preferred="", exclude_pk=self.pk)
                    retried = True
                if not retried:
                    raise

        # Trigger notification and email if status transitioned to APPROVED, DECLINED, or CORRECTION_NEEDED
        curr_status = str(self.enquiry_status).upper()
        status_changed = (str(old_status or '').upper() != curr_status)
        has_explicit_decline = (curr_status == 'DECLINED' and bool(getattr(self, '_decline_reason', None)))
        has_explicit_correction = (curr_status in ('CORRECTION_NEEDED', 'NEEDS_CORRECTION', 'CORRECTION') and bool(getattr(self, '_correction_reason', None) or getattr(self, '_decline_reason', None)))
        if not is_new and (status_changed or has_explicit_decline or has_explicit_correction):
            target_vendor = self.vendor
            if not target_vendor and self.vendor_id:
                try:
                    target_vendor = VendorDetails.objects.filter(id=self.vendor_id).first()
                except Exception:
                    target_vendor = None

            if not target_vendor and hasattr(self, 'raw_data') and isinstance(self.raw_data, dict):
                raw_vid = self.raw_data.get('vendor_id') or self.raw_data.get('user_id')
                if raw_vid:
                    v_clean = str(raw_vid).strip()
                    if v_clean.upper().startswith("USR-"):
                        v_clean = v_clean[4:].strip()
                    if v_clean.isdigit():
                        target_vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
                    if not target_vendor:
                        target_vendor = VendorDetails.objects.filter(email__iexact=str(raw_vid).strip()).first()

            recipient_email = None
            recipient_name = "Valued Seller"
            if target_vendor and target_vendor.email:
                recipient_email = str(target_vendor.email).strip()
                recipient_name = target_vendor.full_name or target_vendor.company_name or target_vendor.username or "Valued Seller"

            if not recipient_email and isinstance(getattr(self, 'raw_data', None), dict):
                recipient_email = (self.raw_data.get("user_email") or self.raw_data.get("email") or self.raw_data.get("seller_email") or "").strip()
                if not target_vendor:
                    recipient_name = self.raw_data.get("user_name") or self.raw_data.get("seller_name") or "Valued Seller"

            if not recipient_email and hasattr(self, '_user_email') and self._user_email:
                recipient_email = str(self._user_email).strip()

            if not recipient_email and self.admin and self.admin.email:
                recipient_email = str(self.admin.email).strip()
                recipient_name = self.admin.username or "Admin" 

            if curr_status == 'APPROVED':
                profile_info = target_vendor.get_profile_completion_details() if target_vendor else None
                is_prof_complete = profile_info["is_complete"] if profile_info else True
                pct = profile_info["percentage"] if profile_info else 100
                missing_labels = profile_info["missing_fields_labels"] if profile_info else []

                if target_vendor and not self.admin:
                    try:
                        from .services import create_vendor_notification
                        notif_title = "Listing Approved"
                        notif_msg = (
                            f"Your product '{self.product_name}' has been approved and published to the marketplace."
                        )
                        create_vendor_notification(
                            vendor=target_vendor,
                            title=notif_title,
                            message=notif_msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_product_approved_email(
                            to_email=recipient_email,
                            product=self,
                            recipient_name=recipient_name,
                            is_profile_complete=is_prof_complete,
                            profile_completion_percentage=pct,
                            missing_fields_labels=missing_labels
                        )
                    except Exception as e:
                        logger.error(f"Failed to send product approved email: {e}")

            elif curr_status == 'DECLINED':
                decline_reason = getattr(self, '_decline_reason', '') or self.rejection_reason
                if decline_reason:
                    self.rejection_reason = decline_reason
                    if not hasattr(self, '_extra_raw_data') or self._extra_raw_data is None:
                        self._extra_raw_data = {}
                    if isinstance(self._extra_raw_data, dict):
                        self._extra_raw_data['rejection_reason'] = decline_reason

                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        msg = f"Your product '{self.product_name}' was not approved."
                        if decline_reason:
                            msg += f" Reason: {decline_reason}"
                        else:
                            msg += " Please review your listing specifications."
                        create_vendor_notification(
                            vendor=target_vendor,
                            title="Listing Declined",
                            message=msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_product_declined_email(
                            to_email=recipient_email,
                            product=self,
                            recipient_name=recipient_name,
                            reason=decline_reason
                        )
                    except Exception as e:
                        logger.error(f"Failed to send product declined email: {e}")

            elif curr_status in ('CORRECTION_NEEDED', 'NEEDS_CORRECTION', 'CORRECTION'):
                corr_reason = getattr(self, '_correction_reason', '') or getattr(self, '_decline_reason', '') or self.correction_reason
                corr_suggestion = getattr(self, '_correction_suggestion', '') or self.correction_suggestion
                self.correction_reason = corr_reason
                self.correction_suggestion = corr_suggestion
                if not hasattr(self, '_extra_raw_data') or self._extra_raw_data is None:
                    self._extra_raw_data = {}
                if isinstance(self._extra_raw_data, dict):
                    self._extra_raw_data['correction_reason'] = corr_reason
                    self._extra_raw_data['correction_suggestion'] = corr_suggestion
                    self._extra_raw_data['rejection_reason'] = corr_reason

                if target_vendor:
                    try:
                        from .services import create_vendor_notification
                        msg = f"Your product '{self.product_name}' requires corrections before it can be approved."
                        if corr_reason:
                            msg += f" Reason: {corr_reason}"
                        if corr_suggestion:
                            msg += f" Suggestion: {corr_suggestion}"
                        create_vendor_notification(
                            vendor=target_vendor,
                            title="Listing Needs Correction",
                            message=msg,
                            notification_type="LISTING",
                            action_url="/profile"
                        )
                    except Exception:
                        pass

                if recipient_email:
                    try:
                        from .services import EmailService
                        EmailService.send_product_correction_email(
                            to_email=recipient_email,
                            product=self,
                            recipient_name=recipient_name,
                            reason=corr_reason,
                            suggestion=corr_suggestion
                        )
                    except Exception as e:
                        logger.error(f"Failed to send product correction email: {e}")

        # Auto-sync pgvector embedding for semantic natural language search
        try:
            from .semantic_search import sync_product_embedding
            sync_product_embedding(self)
        except Exception:
            pass


    @property
    def title(self):
        return self.product_name

    @property
    def sku(self):
        return self.product_code or self.model_no or self.product_id

    @property
    def seo(self):
        from .seo_utils import get_product_seo
        return get_product_seo(self)

    @property
    def brand(self):
        return self.brand_name

    @brand.setter
    def brand(self, val):
        self.brand_name = val

    @property
    def stock_quantity(self):
        return self.quantity

    @stock_quantity.setter
    def stock_quantity(self, val):
        self.quantity = val

    @property
    def previous_price(self):
        return self.msrp

    @previous_price.setter
    def previous_price(self, val):
        self.msrp = val

    @property
    def price(self):
        return self.current_price

    @property
    def discount_price(self):
        return self.msrp

    def get_ordered_images(self):
        """
        Returns ProductImage instances with the designated cover image (is_cover=True) guaranteed first.
        """
        if hasattr(self, "_prefetched_objects_cache") and "images" in self._prefetched_objects_cache:
            images = list(self._prefetched_objects_cache["images"])
            images.sort(key=lambda img: (not getattr(img, "is_cover", False),))
            return images
        try:
            return list(self.images.all())
        except Exception:
            return []

    @property
    def cover_image(self):
        images = self.get_ordered_images()
        if not images:
            return None
        for img in images:
            if not getattr(img, "is_video", False):
                return img
        return images[0]

    @property
    def cover_image_url(self):
        img = self.cover_image
        return img.url if img else ""

    @property
    def image(self):
        return self.cover_image

    @property
    def raw_data(self):
        first_url = self.cover_image_url
        data = {
            "product_id": self.product_id,
            "product_code": self.product_code or self.product_id,
            "product_name": self.product_name,
            "title": self.product_name,
            "price": self.liquidating_price,
            "quantity": self.quantity,
            "moq": self.moq if self.moq is not None else compute_product_moq(self.quantity),
            "description": self.description,
            "reason_to_sell": self.reason_to_sell,
            "warranty": self.warranty,
            "warranty_attachment": self.warranty_attachment,
            "warranty_document": self.warranty_attachment,
            "third_party_certificate": self.third_party_certificate,
            "third_party_documents": self.third_party_documents,
            "certificate_document": self.third_party_documents,
            "image": first_url,
            "cover_image": first_url,
            "featured_image_url": first_url,
            "product_image": first_url,
            "intake_channel": getattr(self, "intake_channel", "") or "",
            "manufacturing_country": getattr(self, "manufacturing_country", "") or "",
            "inventory_country": getattr(self, "inventory_country", "") or "",
            "inventory_city": getattr(self, "inventory_city", "") or "",
            "inventory_location": getattr(self, "inventory_location", "") or "",
            "rejection_reason": getattr(self, "rejection_reason", "") or "",
            "correction_reason": getattr(self, "correction_reason", "") or "",
            "correction_suggestion": getattr(self, "correction_suggestion", "") or "",
        }
        if hasattr(self, '_extra_raw_data') and isinstance(self._extra_raw_data, dict):
            for k, v in self._extra_raw_data.items():
                if k in ("rejection_reason", "correction_reason", "correction_suggestion") and not v and data.get(k):
                    continue
                data[k] = v
        return data

    @raw_data.setter
    def raw_data(self, value):
        if not hasattr(self, '_extra_raw_data') or self._extra_raw_data is None:
            self._extra_raw_data = {}
        if isinstance(value, dict):
            self._extra_raw_data.update(value)
            if "intake_channel" in value and value["intake_channel"]:
                self.intake_channel = str(value["intake_channel"]).strip()
            if "rejection_reason" in value and value["rejection_reason"] is not None:
                self.rejection_reason = str(value["rejection_reason"]).strip()
            if "correction_reason" in value and value["correction_reason"] is not None:
                self.correction_reason = str(value["correction_reason"]).strip()
            if "correction_suggestion" in value and value["correction_suggestion"] is not None:
                self.correction_suggestion = str(value["correction_suggestion"]).strip()

    @property
    def condition(self):
        if hasattr(self, '_condition') and self._condition:
            return self._condition
        if hasattr(self, '_extra_raw_data') and isinstance(self._extra_raw_data, dict):
            return self._extra_raw_data.get('condition', '') or ""
        return ""

    @condition.setter
    def condition(self, value):
        self._condition = str(value or '').strip()
        if not hasattr(self, '_extra_raw_data') or self._extra_raw_data is None:
            self._extra_raw_data = {}
        if isinstance(self._extra_raw_data, dict):
            self._extra_raw_data['condition'] = self._condition

    @property
    def is_available_for_offers(self):
        if hasattr(self, '_is_available_for_offers') and self._is_available_for_offers is not None:
            return self._is_available_for_offers
        if hasattr(self, '_extra_raw_data') and isinstance(self._extra_raw_data, dict):
            return bool(self._extra_raw_data.get('is_available_for_offers', False))
        return False

    @is_available_for_offers.setter
    def is_available_for_offers(self, value):
        bool_val = value in (True, "true", "True", "1", 1, "on", "yes")
        self._is_available_for_offers = bool_val
        if not hasattr(self, '_extra_raw_data') or self._extra_raw_data is None:
            self._extra_raw_data = {}
        if isinstance(self._extra_raw_data, dict):
            self._extra_raw_data['is_available_for_offers'] = bool_val

    @property
    def warranty_document(self):
        return self.warranty_attachment

    @property
    def certificate_document(self):
        return self.third_party_documents

    @property
    def formatted_vendor_id(self):
        if self.vendor:
            from django.core.cache import cache
            admin_map = cache.get("admin_email_id_map_v1")
            if admin_map is None:
                from .models import AdminDetails
                admin_map = {
                    (e or "").strip().lower(): aid
                    for aid, e in AdminDetails.objects.values_list("id", "email")
                    if e
                }
                cache.set("admin_email_id_map_v1", admin_map, timeout=300)
            v_email = (self.vendor.email or "").strip().lower()
            if v_email and v_email in admin_map:
                return f"ADM-{admin_map[v_email]:04d}"
            return self.vendor.user_id
        if self.vendor_id:
            return f"USR-{self.vendor_id:04d}"
        return ""

    @property
    def vendor_user_id(self):
        return self.formatted_vendor_id

    def __str__(self):
        return f"{self.product_name} ({self.product_id or self.model_no}) - {self.enquiry_status}"



class SystemSettings(models.Model):
    """
    Global system settings, such as Operational Charges and Maintenance Mode.
    """
    operational_charge_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    is_maintenance_mode = models.BooleanField(default=False, db_index=True)
    maintenance_message = models.TextField(default="Website is under maintenance. Please check back later.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "System Settings"
        verbose_name_plural = "System Settings"
        db_table = "system_settings"

    def __str__(self):
        status_str = "Maintenance ON" if self.is_maintenance_mode else "Live"
        return f"Global Config ({status_str}, Charge: {self.operational_charge_percentage}%)"



class ProductImage(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to="products/images/gallery/", null=True, blank=True)
    image_url = models.CharField(max_length=1000, blank=True, default="", help_text="Direct Cloudflare S3/R2 image link")
    is_cover = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True = designated cover image shown first on the frontend."
    )
    is_real_photo = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True = actual product photo taken by seller. False = stock/catalog/placeholder."
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Product Image"
        verbose_name_plural = "Product Images"
        ordering = ["-is_cover", "-is_real_photo", "-uploaded_at", "id"]

    def save(self, *args, **kwargs):
        if self.is_cover and self.is_video:
            self.is_cover = False
        super().save(*args, **kwargs)
        if self.is_cover and self.product_id:
            ProductImage.objects.filter(
                product_id=self.product_id, is_cover=True
            ).exclude(pk=self.pk).update(is_cover=False)

    def __str__(self):
        photo_type = "Real Photo" if self.is_real_photo else "Stock/Catalog"
        cover_tag = " [Cover]" if self.is_cover else ""
        return f"{photo_type}{cover_tag} for {self.product.product_name}"

    @property
    def name(self):
        if self.image and hasattr(self.image, "name"):
            return self.image.name
        return str(self.image_url or "")

    @property
    def url(self):
        from django.conf import settings as _dj_settings

        use_remote_storage = bool(getattr(_dj_settings, "USE_R2", False) or getattr(_dj_settings, "USE_S3", False))
        if self.image_url:
            url_str = str(self.image_url).strip()
            is_presigned_or_s3 = any(
                k in url_str
                for k in ("X-Amz-Algorithm", "X-Amz-Credential", "r2.cloudflarestorage.com", "amazonaws.com")
            )
            if is_presigned_or_s3:
                if self.image and use_remote_storage:
                    try:
                        return self.image.url
                    except Exception:
                        pass
                from .utils import resolve_media_url
                return resolve_media_url(url_str)
            if url_str.startswith("http://") or url_str.startswith("https://"):
                return url_str
            if url_str.startswith("/"):
                if use_remote_storage and self.image:
                    try:
                        return self.image.url
                    except Exception:
                        pass
                return url_str
            if self.image:
                try:
                    return self.image.url
                except Exception:
                    pass
            return f"/media/products/images/gallery/{url_str}"
        if self.image:
            try:
                return self.image.url
            except Exception:
                return ""
        return ""

    @property
    def is_video(self):
        u = str(self.url or self.name or "").lower().split("?")[0]
        return any(u.endswith(ext) for ext in [".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v"])



class PartnershipEnquiry(models.Model):
    name = models.CharField(max_length=255)
    email = models.EmailField()
    phone = models.CharField(max_length=50, blank=True, default="")
    business_location = models.CharField(max_length=255, blank=True, default="")
    partnership_interest = models.CharField(max_length=255, blank=True, default="")
    subject = models.CharField(max_length=255, blank=True, default="")
    collaboration_details = models.TextField(blank=True, default="")
    
    STATUS_CHOICES = (
        ("PENDING", "Pending"),
        ("REVIEWED", "Reviewed"),
        ("CONTACTED", "Contacted"),
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Partnership Enquiry"
        verbose_name_plural = "Partnership Enquiries"
        db_table = "partnership_enquiries"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} - {self.partnership_interest}"


class ContactUsEnquiry(models.Model):
    full_name = models.CharField(max_length=255)
    email = models.EmailField()
    phone = models.CharField(max_length=50, blank=True, default="")
    enquiry_type = models.CharField(max_length=255, blank=True, default="")
    message = models.TextField(blank=True, default="")
    
    STATUS_CHOICES = (
        ("PENDING", "Pending"),
        ("REVIEWED", "Reviewed"),
        ("CONTACTED", "Contacted"),
        ("BLOCKED", "Blocked"),
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    is_blocked = models.BooleanField(default=False, db_index=True)
    
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Contact Us Enquiry"
        verbose_name_plural = "Contact Us Enquiries"
        db_table = "contact_us_enquiries"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.full_name} ({self.email}) - {self.enquiry_type}"


class SourcingEnquiry(models.Model):
    """
    Inquiries submitted from frontend /browse page 'Can't Find It? Contact Us For Fast Sourcing' widget
    and dedicated B2B product procurement desks.
    """
    full_name = models.CharField(max_length=255)
    email = models.EmailField(blank=True, default="")
    phone = models.CharField(max_length=50, blank=True, default="")
    item_name = models.CharField(max_length=255, verbose_name="Sourcing Item / Product Specs")
    quantity = models.CharField(max_length=100, blank=True, default="1")
    target_price = models.CharField(max_length=100, blank=True, default="")
    notes = models.TextField(blank=True, default="", verbose_name="Additional Notes / Specs")
    search_query = models.CharField(max_length=255, blank=True, default="", verbose_name="Search Context")
    raw_message = models.TextField(blank=True, default="")
    source_widget = models.CharField(max_length=100, default="BrowseSourcingDesk")

    STATUS_CHOICES = (
        ("PENDING", "Pending Review"),
        ("IN_PROGRESS", "In Progress"),
        ("CONTACTED", "Contacted"),
        ("SOURCED", "Sourced"),
        ("CLOSED", "Closed"),
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    is_blocked = models.BooleanField(default=False, db_index=True)
    admin_notes = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Sourcing Enquiry"
        verbose_name_plural = "Sourcing Enquiries"
        db_table = "sourcing_enquiries"
        ordering = ["-created_at"]

    def __str__(self):
        return f"SRC #{self.id} - {self.item_name} ({self.full_name})"


class RegionalEnquiry(models.Model):
    """
    Dedicated inquiries submitted from Regional Landing Pages (e.g. Saudi Arabia /saudi, UAE /uae,
    Qatar /qatar, India /india, etc.) via RegionalHeroBanner.
    """
    country = models.CharField(max_length=100, default="Saudi Arabia", db_index=True)
    country_slug = models.CharField(max_length=100, blank=True, default="", db_index=True)
    full_name = models.CharField(max_length=255, blank=True, default="")
    business_email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=50, blank=True, default="")
    item_name = models.CharField(max_length=255, verbose_name="Looking For / Product Specs")
    quantity = models.CharField(max_length=100, blank=True, default="1")
    target_price = models.CharField(max_length=100, blank=True, default="")
    currency = models.CharField(max_length=10, blank=True, default="USD")
    notes = models.TextField(blank=True, default="", verbose_name="Notes / Specs")
    raw_message = models.TextField(blank=True, default="")
    source_widget = models.CharField(max_length=100, default="RegionalHeroBanner")

    STATUS_CHOICES = (
        ("PENDING", "Pending Review"),
        ("IN_PROGRESS", "In Progress"),
        ("CONTACTED", "Contacted"),
        ("SOURCED", "Sourced"),
        ("CLOSED", "Closed"),
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    is_blocked = models.BooleanField(default=False, db_index=True)
    admin_notes = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def display_phone(self):
        if self.phone and self.phone.strip():
            return self.phone.strip()
        import re
        text = f"{self.raw_message}\n{self.notes}"
        m = re.search(r"(?:Mobile(?:\s*Number)?|Phone(?:\s*Number)?|Contact(?:\s*No)?):\s*([+\d\s\-().]{7,25})", text, re.IGNORECASE)
        if m:
            return m.group(1).strip()
        return ""

    class Meta:
        verbose_name = "Regional Enquiry"
        verbose_name_plural = "Regional Enquiries"
        db_table = "regional_enquiries"
        ordering = ["-created_at"]

    def __str__(self):
        return f"REG #{self.id} [{self.country}] - {self.item_name} ({self.business_email})"


class AssistanceEnquiry(models.Model):
    """
    Submissions from /assistance page:
    - request-product: Request a Product
    - report-issue: Report an Issue
    - suggest-feature: Suggest a Feature
    """
    REQUEST_TYPE_CHOICES = (
        ("request-product", "Request a Product"),
        ("report-issue", "Report an Issue"),
        ("suggest-feature", "Suggest a Feature"),
    )
    STATUS_CHOICES = (
        ("PENDING", "Pending Review"),
        ("IN_PROGRESS", "In Progress"),
        ("CONTACTED", "Contacted"),
        ("RESOLVED", "Resolved"),
        ("CLOSED", "Closed"),
    )

    request_type = models.CharField(max_length=40, choices=REQUEST_TYPE_CHOICES, db_index=True)
    ticket_number = models.CharField(max_length=30, unique=True, db_index=True)
    full_name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=50, blank=True, default="")
    product_name = models.CharField(max_length=255, blank=True, default="")
    quantity = models.CharField(max_length=100, blank=True, default="")
    location = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    attachments = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    admin_notes = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Assistance Enquiry"
        verbose_name_plural = "Assistance Enquiries"
        db_table = "assistance_enquiries"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.ticket_number} ({self.get_request_type_display()}) - {self.email}"


class BlogPost(models.Model):
    STATUS_CHOICES = (
        ("published", "Published"),
        ("draft", "Draft"),
    )

    title = models.CharField(max_length=255, db_index=True)
    slug = models.SlugField(max_length=255, unique=True, db_index=True)
    blog_code = models.CharField(max_length=50, blank=True, default="", db_index=True)
    author = models.CharField(max_length=150, blank=True, default="Admin")
    author_role = models.CharField(max_length=150, blank=True, default="", help_text="Author job title / designation")
    author_bio = models.TextField(blank=True, default="", help_text="Author biography shown on blog detail and author profile pages")
    author_image = models.ImageField(upload_to="blog_authors/", blank=True, null=True, help_text="Author profile photo upload")
    author_avatar_url = models.CharField(max_length=500, blank=True, default="", help_text="External or uploaded author photo URL")
    author_linkedin = models.CharField(max_length=500, blank=True, default="")
    author_facebook = models.CharField(max_length=500, blank=True, default="")
    author_instagram = models.CharField(max_length=500, blank=True, default="")
    author_twitter = models.CharField(max_length=500, blank=True, default="")
    author_youtube = models.CharField(max_length=500, blank=True, default="")
    author_website = models.CharField(max_length=500, blank=True, default="")
    category_name = models.CharField(max_length=100, blank=True, default="General", db_index=True)
    excerpt = models.TextField(blank=True, default="")
    content = models.TextField(blank=True, default="")
    image = models.ImageField(upload_to="blog_images/", blank=True, null=True)
    featured_image_url = models.CharField(max_length=500, blank=True, default="")
    newsletter_image = models.ImageField(upload_to="blog_newsletter_images/", blank=True, null=True, help_text="Image specifically used in newsletter email template")
    
    # Yoast SEO & Meta Tags
    focus_keyphrase = models.CharField(max_length=255, blank=True, default="", help_text="Main target search keyword")
    meta_title = models.CharField(max_length=255, blank=True, default="")
    meta_description = models.TextField(blank=True, default="")
    meta_keywords = models.CharField(max_length=255, blank=True, default="")
    canonical_url = models.CharField(max_length=500, blank=True, default="", help_text="Canonical URL tag")
    
    # Advanced Robots Control
    robots_index = models.CharField(max_length=20, default="index", choices=(("index", "Index"), ("noindex", "Noindex")))
    robots_follow = models.CharField(max_length=20, default="follow", choices=(("follow", "Follow"), ("nofollow", "Nofollow")))
    robots_advanced = models.CharField(max_length=100, blank=True, default="", help_text="e.g. noarchive, nosnippet, noimageindex")

    # Social Media / Open Graph & Twitter Cards
    og_title = models.CharField(max_length=255, blank=True, default="")
    og_description = models.TextField(blank=True, default="")
    og_image = models.CharField(max_length=500, blank=True, default="")
    twitter_title = models.CharField(max_length=255, blank=True, default="")
    twitter_description = models.TextField(blank=True, default="")
    twitter_image = models.CharField(max_length=500, blank=True, default="")
    
    # Structured Data & Schema
    schema_type = models.CharField(max_length=100, default="BlogPosting")
    structured_data = models.TextField(blank=True, default="", help_text="Custom JSON-LD schema or custom meta tags")
    
    # Metrics & Status
    read_time = models.PositiveIntegerField(default=3)
    total_reads = models.PositiveIntegerField(default=0)
    views_count = models.PositiveIntegerField(default=0, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="published", db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Blog Post"
        verbose_name_plural = "Blog Posts"
        db_table = "blog_posts"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.title} ({self.blog_code}) - {self.status}"


class Brand(models.Model):
    name = models.CharField(max_length=255, db_index=True)
    image = models.ImageField(upload_to="brand_logos/", blank=True, null=True)
    image_url = models.CharField(max_length=500, blank=True, default="")
    alt_text = models.CharField(max_length=255, blank=True, default="")
    redirect_link = models.CharField(max_length=500, blank=True, default="")
    description = models.TextField(blank=True, default="")
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Brand"
        verbose_name_plural = "Brands"
        db_table = "landing_brands"
        ordering = ["order", "-created_at"]

    def __str__(self):
        return f"{self.name}"


class PriceAdjustmentLog(models.Model):
    admin_name = models.CharField(max_length=150, default="Admin")
    action_type = models.CharField(max_length=50) # "Increase Prices", "Decrease Prices", "Global Charge Update"
    adjustment_method = models.CharField(max_length=50, blank=True, default="") # "Percentage (%)", "Fixed Amount"
    value = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    note = models.CharField(max_length=255, blank=True, default="")
    affected_products_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, default="Applied") # "Applied", "Rolled Back"
    backup_snapshot = models.JSONField(default=dict, blank=True) # {product_id: old_price, ...}
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Price Adjustment Log"
        verbose_name_plural = "Price Adjustment Logs"
        db_table = "price_adjustment_logs"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action_type} - {self.value} ({self.created_at.strftime('%Y-%m-%d %H:%M')})"


class PopupSetting(models.Model):
    title = models.CharField(max_length=255, default="Important Admin Notification")
    message = models.TextField(default="Welcome to Surplus Admin Portal. Please check your pending seller and lot enquiries.")
    popup_type = models.CharField(max_length=50, default="info") # info, warning, success, danger, promotion
    is_active = models.BooleanField(default=True, db_index=True)
    delay_minutes = models.PositiveIntegerField(default=1, help_text="Minutes before re-showing popup after closing")
    banner_image = models.ImageField(upload_to="popup_banners/", blank=True, null=True)
    banner_url = models.CharField(max_length=500, blank=True, default="")
    button_label = models.CharField(max_length=100, blank=True, default="Got It")
    button_link = models.CharField(max_length=500, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Popup Setting"
        verbose_name_plural = "Popup Settings"
        db_table = "popup_settings"

    def __str__(self):
        status = "Active" if self.is_active else "Disabled"
        return f"{self.title} ({status}, Delay: {self.delay_minutes}m)"


class Auction(models.Model):
    """
    Independent, model-agnostic Auction model for competitive bidding.
    Can auction any inventory (custom liquidation batches, products, or lot manifests)
    via snapshot item_metadata and generic references without tight schema coupling.
    """
    STATUS_CHOICES = (
        ("draft", "Draft"),
        ("scheduled", "Scheduled"),
        ("live", "Live"),
        ("ended", "Ended"),
        ("sold", "Sold"),
        ("reserve_not_met", "Reserve Not Met"),
        ("cancelled", "Cancelled"),
    )

    ITEM_TYPE_CHOICES = (
        ("custom", "Custom Surplus Batch"),
        ("lot", "Lot Manifest"),
        ("product", "Product"),
    )

    auction_id = models.CharField(max_length=30, unique=True, db_index=True)
    title = models.CharField(max_length=255, db_index=True)
    description = models.TextField(blank=True, default="")

    item_type = models.CharField(max_length=30, choices=ITEM_TYPE_CHOICES, default="custom", db_index=True)
    item_reference_id = models.CharField(max_length=100, blank=True, default="", db_index=True, help_text="Optional reference ID like lot_number or product_id")
    item_metadata = models.JSONField(default=dict, blank=True, help_text="Point-in-time snapshot of item specifications, manifests, condition, and origin")

    category = models.ForeignKey(MainCategory, on_delete=models.SET_NULL, null=True, blank=True, related_name="auctions")
    vendor = models.ForeignKey(VendorDetails, on_delete=models.SET_NULL, null=True, blank=True, related_name="auctions", help_text="Seller / Consignor")

    currency = models.CharField(max_length=10, default="USD")
    starting_bid = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    current_bid = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, db_index=True)
    reserve_price = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Confidential minimum price. If not met, auction ends as reserve_not_met")
    bid_increment = models.DecimalField(max_digits=10, decimal_places=2, default=25.00)
    buy_now_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, help_text="Instant buyout price if enabled")

    start_time = models.DateTimeField(db_index=True)
    end_time = models.DateTimeField(db_index=True)
    original_end_time = models.DateTimeField(null=True, blank=True)

    # Anti-sniping soft close settings
    auto_extend_minutes = models.PositiveIntegerField(default=3, help_text="Minutes to extend if a bid is placed in the final window")
    auto_extend_threshold_seconds = models.PositiveIntegerField(default=120, help_text="Window before end_time (in seconds) that triggers auto-extension")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft", db_index=True)
    total_bids = models.PositiveIntegerField(default=0, db_index=True)
    views_count = models.PositiveIntegerField(default=0)

    winner = models.ForeignKey(VendorDetails, on_delete=models.SET_NULL, null=True, blank=True, related_name="won_auctions")
    winning_bid_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Auction"
        verbose_name_plural = "Auctions"
        db_table = "auctions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "start_time", "end_time"], name="idx_auction_status_times"),
            models.Index(fields=["item_type", "item_reference_id"], name="idx_auction_item_ref"),
        ]

    def save(self, *args, **kwargs):
        if not self.auction_id:
            self.auction_id = f"AUC-{uuid.uuid4().hex[:8].upper()}"
        if not self.original_end_time and self.end_time:
            self.original_end_time = self.end_time
        if self.current_bid == Decimal("0.00") and self.starting_bid > Decimal("0.00"):
            self.current_bid = self.starting_bid
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.auction_id} - {self.title} ({self.status})"

    @property
    def is_live(self):
        now = timezone.now()
        return self.status == "live" or (self.status == "scheduled" and self.start_time <= now <= self.end_time)

    @property
    def time_remaining_seconds(self):
        now = timezone.now()
        if now >= self.end_time:
            return 0
        return int((self.end_time - now).total_seconds())

    @property
    def minimum_next_bid(self):
        if self.total_bids == 0:
            return self.starting_bid
        return self.current_bid + self.bid_increment

    @property
    def is_reserve_met(self):
        if not self.reserve_price or self.reserve_price <= Decimal("0.00"):
            return True
        return self.current_bid >= self.reserve_price

    def sync_status(self):
        """
        Dynamically transitions auction status based on current timestamp.
        """
        now = timezone.now()
        changed = False

        if self.status == "scheduled" and now >= self.start_time:
            if now < self.end_time:
                self.status = "live"
                changed = True
            else:
                self.status = "ended"
                changed = True

        if self.status == "live" and now >= self.end_time:
            self.status = "ended"
            changed = True

        if changed:
            self.save(update_fields=["status", "updated_at"])
        return self.status


class AuctionBid(models.Model):
    """
    Immutable ledger of placed bids.
    """
    BID_TYPE_CHOICES = (
        ("manual", "Manual Bid"),
        ("proxy", "Proxy / Auto Bid"),
        ("buy_now", "Buy Now"),
    )

    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="bids")
    bidder = models.ForeignKey(VendorDetails, on_delete=models.CASCADE, related_name="auction_bids")
    amount = models.DecimalField(max_digits=12, decimal_places=2, db_index=True)
    max_proxy_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    bid_type = models.CharField(max_length=20, choices=BID_TYPE_CHOICES, default="manual")
    is_winning = models.BooleanField(default=False, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Auction Bid"
        verbose_name_plural = "Auction Bids"
        db_table = "auction_bids"
        ordering = ["-amount", "-created_at"]
        indexes = [
            models.Index(fields=["auction", "amount"], name="idx_bid_auction_amount"),
            models.Index(fields=["bidder", "created_at"], name="idx_bid_bidder_date"),
        ]

    def __str__(self):
        return f"{self.bidder.username} - {self.amount} ({self.auction.auction_id})"


class AuctionImage(models.Model):
    """
    Image gallery for an auction listing.
    """
    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to="auctions/%Y/%m/", null=True, blank=True)
    image_url = models.CharField(max_length=500, blank=True, default="")
    is_primary = models.BooleanField(default=False)
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Auction Image"
        verbose_name_plural = "Auction Images"
        db_table = "auction_images"
        ordering = ["display_order", "-is_primary", "id"]

    def __str__(self):
        return f"Image for {self.auction.auction_id}"

    @property
    def url(self):
        if self.image:
            return self.image.url
        return self.image_url


class AuctionWatchlist(models.Model):
    """
    Buyer watchlist tracking for notifications and quick access.
    """
    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="watchlists")
    user = models.ForeignKey(VendorDetails, on_delete=models.CASCADE, related_name="auction_watchlists")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Auction Watchlist"
        verbose_name_plural = "Auction Watchlists"
        db_table = "auction_watchlists"
        unique_together = ("auction", "user")

    def __str__(self):
        return f"{self.user.username} watching {self.auction.auction_id}"


class VendorNotification(models.Model):
    """
    In-app notification system for vendors / registered users.
    Tracks status updates, listings, RFQs, auctions, orders, and system alerts.
    """
    NOTIFICATION_TYPE_CHOICES = (
        ("LISTING", "Listing"),
        ("RFQ", "RFQ"),
        ("AUCTION", "Auction"),
        ("SYSTEM", "System"),
        ("ORDER", "Order"),
    )

    vendor = models.ForeignKey(
        VendorDetails,
        on_delete=models.CASCADE,
        related_name="notifications",
        db_index=True
    )
    title = models.CharField(max_length=255)
    message = models.TextField()
    notification_type = models.CharField(
        max_length=20,
        choices=NOTIFICATION_TYPE_CHOICES,
        default="SYSTEM",
        db_index=True
    )
    action_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Frontend redirection route, e.g. /profile or /browse"
    )
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Vendor Notification"
        verbose_name_plural = "Vendor Notifications"
        db_table = "vendor_notifications"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["vendor", "is_read"], name="idx_vnotif_v_read"),
            models.Index(fields=["vendor", "-created_at"], name="idx_vnotif_v_created"),
        ]

    def __str__(self):
        v_label = getattr(self.vendor, "vendor_id", str(self.vendor_id))
        return f"[{v_label}] {self.title} ({'Read' if self.is_read else 'Unread'})"


class AdminNotification(models.Model):
    """
    In-app notification system for administrative staff and SuperAdmins.
    Tracks admin registrations, approvals, enquiries, listings, alerts, and system notices.
    """
    NOTIFICATION_TYPE_CHOICES = (
        ("ADMIN_REGISTRATION", "Admin Registration"),
        ("USER_REGISTRATION", "User Registration"),
        ("APPROVAL", "Approval"),
        ("ENQUIRY", "Enquiry"),
        ("LISTING", "Listing"),
        ("RFQ", "RFQ"),
        ("SYSTEM", "System"),
    )

    admin = models.ForeignKey(
        AdminDetails,
        on_delete=models.CASCADE,
        related_name="notifications",
        null=True,
        blank=True,
        db_index=True,
        help_text="Target admin. If null, broadcasts to all SuperAdmins/relevant staff."
    )
    for_superadmins_only = models.BooleanField(
        default=False,
        db_index=True,
        help_text="If true, only visible to SuperAdmins."
    )
    title = models.CharField(max_length=255)
    message = models.TextField()
    notification_type = models.CharField(
        max_length=30,
        choices=NOTIFICATION_TYPE_CHOICES,
        default="SYSTEM",
        db_index=True
    )
    action_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Admin portal destination route, e.g. /admin/admins/ or /admin/enquiries/lots/pending/"
    )
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Admin Notification"
        verbose_name_plural = "Admin Notifications"
        db_table = "admin_notifications"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["admin", "is_read"], name="idx_anotif_a_read"),
            models.Index(fields=["for_superadmins_only", "is_read"], name="idx_anotif_super_read"),
            models.Index(fields=["-created_at"], name="idx_anotif_created"),
        ]

    def __str__(self):
        target = self.admin.username if self.admin else ("SuperAdmins" if self.for_superadmins_only else "All Staff")
        return f"[{target}] {self.title} ({'Read' if self.is_read else 'Unread'})"


class ProductEmbedding(models.Model):
    """
    Vector embeddings for Semantic Natural Language Search using pgvector in Neon DB.
    Enables conversational queries (e.g. 'Show me 2U rackmount servers under $500 in Maharashtra').
    """
    product = models.OneToOneField(
        'Product',
        on_delete=models.CASCADE,
        related_name="vector_embedding",
        db_index=True
    )
    embedding = VectorField(dimensions=768, null=True, blank=True)
    content_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)
    embedded_text = models.TextField(blank=True, default="")
    model_name = models.CharField(max_length=100, default="surplus-semantic-v1")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Product Vector Embedding"
        verbose_name_plural = "Product Vector Embeddings"
        db_table = "product_embeddings"
        indexes = [
            HnswIndex(
                name="idx_prod_embed_hnsw",
                fields=["embedding"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            )
        ]

    def __str__(self):
        return f"Embedding for Product #{self.product_id}"


class LotEmbedding(models.Model):
    """
    Vector embeddings for Semantic Natural Language Search for Lots using pgvector in Neon DB.
    Enables conversational & hybrid searching across wholesale surplus lots and manifests.
    """
    lot = models.OneToOneField(
        'Lot',
        on_delete=models.CASCADE,
        related_name="vector_embedding",
        db_index=True
    )
    embedding = VectorField(dimensions=768, null=True, blank=True)
    content_hash = models.CharField(max_length=64, blank=True, default="", db_index=True)
    embedded_text = models.TextField(blank=True, default="")
    model_name = models.CharField(max_length=100, default="surplus-semantic-v1")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Lot Vector Embedding"
        verbose_name_plural = "Lot Vector Embeddings"
        db_table = "lot_embeddings"
        indexes = [
            HnswIndex(
                name="idx_lot_embed_hnsw",
                fields=["embedding"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            )
        ]

    def __str__(self):
        return f"Embedding for Lot #{self.lot_id}"


class RfqEnquiry(models.Model):
    """
    Consolidated Buyer RFQ / Quotation Request submitted from the Cart / RFQ basket.
    """
    STATUS_CHOICES = (
        ("PENDING", "Pending Review"),
        ("QUOTED", "Quoted / Proforma Issued"),
        ("ACCEPTED", "Accepted by Buyer"),
        ("DECLINED", "Declined"),
        ("CLOSED", "Closed"),
    )
    INCOTERM_CHOICES = (
        ("EXW", "EXW - Ex Works"),
        ("FOB", "FOB - Free on Board"),
        ("CIF", "CIF - Cost, Insurance & Freight"),
        ("DDP", "DDP - Delivered Duty Paid"),
    )
    PAYMENT_CHOICES = (
        ("Escrow", "Surplus Escrow Protected"),
        ("WireTransfer", "Bank Wire Transfer (T/T)"),
        ("LC", "Letter of Credit (L/C)"),
    )

    reference = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Unique RFQ reference code (e.g. RFQ-2026-123456)"
    )
    buyer = models.ForeignKey(
        'VendorDetails',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rfq_enquiries",
        help_text="Linked buyer account if authenticated or resolved from email"
    )
    contact_person = models.CharField(max_length=255)
    company_name = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=50, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    business_location = models.CharField(max_length=255, blank=True, default="")
    destination_port = models.CharField(max_length=255, blank=True, default="")
    incoterm = models.CharField(max_length=20, default="EXW")
    payment_method = models.CharField(max_length=50, blank=True, default="")
    additional_notes = models.TextField(blank=True, default="")

    total_units = models.PositiveIntegerField(default=0)
    estimated_value = models.DecimalField(max_digits=14, decimal_places=2, default=0.00)
    currency = models.CharField(max_length=10, default="USD")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    admin_notes = models.TextField(blank=True, default="")
    proforma_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    proforma_issued_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Buyer RFQ Enquiry"
        verbose_name_plural = "Buyer RFQ Enquiries"
        db_table = "rfq_enquiries"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "-created_at"], name="idx_rfq_status_created"),
            models.Index(fields=["email", "-created_at"], name="idx_rfq_email_created"),
        ]

    def __str__(self):
        return f"{self.reference} - {self.company_name} ({self.status})"


class RfqEnquiryItem(models.Model):
    """
    Individual item line in an RFQ Enquiry submission (linked to Product or Lot).
    """
    rfq = models.ForeignKey(
        RfqEnquiry,
        on_delete=models.CASCADE,
        related_name="items"
    )
    product = models.ForeignKey(
        'Product',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rfq_items"
    )
    lot = models.ForeignKey(
        'Lot',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rfq_items"
    )
    item_type = models.CharField(max_length=20, default="product")
    title = models.CharField(max_length=255)
    sku = models.CharField(max_length=100, blank=True, default="")
    category = models.CharField(max_length=150, blank=True, default="")
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    target_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "RFQ Enquiry Item"
        verbose_name_plural = "RFQ Enquiry Items"
        db_table = "rfq_enquiry_items"

    def __str__(self):
        return f"{self.title} x {self.quantity} ({self.rfq.reference})"

    @property
    def total_estimated_value(self):
        return self.unit_price * self.quantity

    @property
    def total_target_value(self):
        if self.target_price:
            return self.target_price * self.quantity
        return None


# -------------------------------------------------------------
# WhatsApp Liquidation Alerts & Inbound Intake Module
# -------------------------------------------------------------

class WhatsAppAlertSubscriber(models.Model):
    """
    Subscribers (Buyers, Traders, Liquidators) receiving WhatsApp alerts for new surplus deals.
    """
    phone = models.CharField(max_length=50, unique=True, db_index=True, help_text="E.164 phone number, e.g. +971501234567")
    name = models.CharField(max_length=150)
    company_name = models.CharField(max_length=200, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    categories = models.JSONField(default=list, blank=True, help_text="Target category names list")
    preferred_location = models.CharField(max_length=150, blank=True, default="Worldwide")
    min_discount_pct = models.PositiveIntegerField(default=50, help_text="Minimum discount % off MSRP to trigger alert")
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True, default="")
    last_alert_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "WhatsApp Alert Subscriber"
        verbose_name_plural = "WhatsApp Alert Subscribers"
        db_table = "whatsapp_alert_subscribers"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.phone})"


class WhatsAppBroadcast(models.Model):
    """
    Record of outbound liquidation alerts broadcast to buyers.
    """
    STATUS_CHOICES = (
        ("DRAFT", "Draft"),
        ("SENT", "Sent"),
        ("FAILED", "Failed"),
    )
    SEND_MODE_CHOICES = (
        ("WHATSAPP_WEB", "WhatsApp Web (1-Click)"),
        ("CLOUD_API", "Meta Cloud API"),
    )

    broadcast_id = models.CharField(max_length=50, unique=True, db_index=True)
    lot = models.ForeignKey('Lot', on_delete=models.SET_NULL, null=True, blank=True, related_name="whatsapp_broadcasts")
    product = models.ForeignKey('Product', on_delete=models.SET_NULL, null=True, blank=True, related_name="whatsapp_broadcasts")
    title = models.CharField(max_length=255)
    message_body = models.TextField()
    target_category = models.CharField(max_length=100, blank=True, default="All")
    target_location = models.CharField(max_length=100, blank=True, default="All")
    min_discount_filter = models.PositiveIntegerField(default=0)
    recipients_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, default="SENT", choices=STATUS_CHOICES)
    send_mode = models.CharField(max_length=30, default="WHATSAPP_WEB", choices=SEND_MODE_CHOICES)
    sent_by = models.ForeignKey('AdminDetails', on_delete=models.SET_NULL, null=True, blank=True, related_name="whatsapp_broadcasts")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "WhatsApp Broadcast"
        verbose_name_plural = "WhatsApp Broadcasts"
        db_table = "whatsapp_broadcasts"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.broadcast_id} - {self.title} ({self.recipients_count} recipients)"


class WhatsAppInboundMessage(models.Model):
    """
    Inbound messages received from sellers/buyers via WhatsApp Webhook or Intake desk.
    """
    INTAKE_TYPE_CHOICES = (
        ("SELLER_OFFER", "Seller Liquidation Offer"),
        ("BUYER_RFQ", "Buyer RFQ Enquiry"),
        ("GENERAL", "General Inquiry"),
    )
    STATUS_CHOICES = (
        ("NEW", "New"),
        ("REVIEWED", "Reviewed"),
        ("CONVERTED_TO_LOT", "Converted to Lot"),
        ("CONVERTED_TO_ENQUIRY", "Converted to Enquiry"),
        ("ARCHIVED", "Archived"),
    )

    sender_phone = models.CharField(max_length=50, db_index=True)
    sender_name = models.CharField(max_length=150, blank=True, default="")
    message_text = models.TextField()
    media_url = models.CharField(max_length=500, blank=True, default="")
    media_type = models.CharField(max_length=50, blank=True, default="")
    intake_type = models.CharField(max_length=50, default="SELLER_OFFER", choices=INTAKE_TYPE_CHOICES)
    status = models.CharField(max_length=30, default="NEW", choices=STATUS_CHOICES)
    converted_lot = models.ForeignKey('Lot', on_delete=models.SET_NULL, null=True, blank=True, related_name="inbound_whatsapp_messages")
    converted_enquiry = models.ForeignKey('ContactUsEnquiry', on_delete=models.SET_NULL, null=True, blank=True, related_name="inbound_whatsapp_messages")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "WhatsApp Inbound Message"
        verbose_name_plural = "WhatsApp Inbound Messages"
        db_table = "whatsapp_inbound_messages"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.sender_name or self.sender_phone}: {self.message_text[:40]}"


class WhatsAppApiConfig(models.Model):
    """
    Optional API credentials for Meta WhatsApp Cloud API or Twilio integration.
    """
    is_cloud_api_enabled = models.BooleanField(default=False)
    phone_number_id = models.CharField(max_length=100, blank=True, default="")
    waba_id = models.CharField(max_length=100, blank=True, default="", help_text="WhatsApp Business Account ID")
    access_token = models.TextField(blank=True, default="")
    webhook_verify_token = models.CharField(max_length=100, blank=True, default="surplus_whatsapp_verify_token")
    default_business_phone = models.CharField(
        max_length=50, blank=True, default="+971500000000",
        help_text="Official Surplus WhatsApp number for click-to-chat links"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "WhatsApp API Configuration"
        verbose_name_plural = "WhatsApp API Configuration"
        db_table = "whatsapp_api_config"

    def __str__(self):
        status = "Cloud API Enabled" if self.is_cloud_api_enabled else "Free WhatsApp Web Mode"
        return f"WhatsApp Config ({status})"

    @classmethod
    def get_config(cls):
        cfg, _ = cls.objects.get_or_create(id=1)
        return cfg


class TypesenseSyncQueue(models.Model):
    """
    Outbox pattern queue for resilient, non-blocking Typesense synchronization.
    If Typesense is temporarily unreachable, updates are saved here and retried
    by the sync_typesense_outbox command without blocking PostgreSQL database transactions.
    """
    ENTITY_TYPE_CHOICES = (
        ("product", "Product"),
        ("lot", "Lot"),
    )
    ACTION_CHOICES = (
        ("upsert", "Upsert"),
        ("delete", "Delete"),
    )
    entity_type = models.CharField(max_length=20, choices=ENTITY_TYPE_CHOICES, db_index=True)
    entity_id = models.PositiveIntegerField(db_index=True)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, default="upsert")
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    processed = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Typesense Sync Queue Item"
        verbose_name_plural = "Typesense Sync Queue Items"
        db_table = "typesense_sync_queue"
        indexes = [
            models.Index(fields=["processed", "created_at"], name="idx_ts_queue_proc_date"),
            models.Index(fields=["entity_type", "entity_id"], name="idx_ts_queue_entity"),
        ]

    def __str__(self):
        status = "Done" if self.processed else f"Pending ({self.attempts} retries)"
        return f"{self.entity_type} #{self.entity_id} [{self.action}] - {status}"


class NewsletterDispatchLog(models.Model):
    """
    Tracks monthly newsletter dispatches per subscriber and the exact BlogPost IDs sent,
    ensuring each subscriber never receives duplicate blogs and receives only the latest 4 unsent blogs each month.
    """
    STATUS_CHOICES = (
        ("SENT", "Sent"),
        ("FAILED", "Failed"),
    )
    subscriber = models.ForeignKey(
        'ContactUsEnquiry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="newsletter_dispatches",
    )
    email = models.EmailField(db_index=True)
    issue_number = models.PositiveIntegerField(default=1)
    issue_month = models.CharField(max_length=7, db_index=True, help_text="Dispatch month key in YYYY-MM format")
    blog_ids = models.JSONField(default=list, blank=True, help_text="List of BlogPost IDs sent in this dispatch")
    subject = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="SENT", db_index=True)
    sent_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Newsletter Dispatch Log"
        verbose_name_plural = "Newsletter Dispatch Logs"
        db_table = "newsletter_dispatch_logs"
        ordering = ["-sent_at"]
        indexes = [
            models.Index(fields=["email", "issue_month"], name="idx_nl_disp_email_month"),
            models.Index(fields=["email", "status"], name="idx_nl_disp_email_status"),
        ]

    def __str__(self):
        return f"Edition #{self.issue_number} ({self.issue_month}) -> {self.email} [{self.status}]"


class AdminPasswordActivityLog(models.Model):
    """
    Security audit log recording every admin password change or OTP reset attempt
    with timestamp, client IP address, resolved geolocation, and user agent.
    """
    ACTION_CHOICES = (
        ("OTP_REQUEST", "OTP Reset Requested"),
        ("OTP_VERIFY_SUCCESS", "Password Reset Completed (OTP)"),
        ("OTP_VERIFY_FAILED", "Failed OTP Reset Attempt"),
        ("PASSWORD_CHANGE_SUCCESS", "Password Changed (Profile)"),
        ("PASSWORD_CHANGE_FAILED", "Failed Password Change Attempt"),
    )
    STATUS_CHOICES = (
        ("REQUESTED", "Requested"),
        ("SUCCESS", "Success"),
        ("FAILED", "Failed"),
    )

    admin = models.ForeignKey(
        AdminDetails,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="password_activity_logs",
    )
    email = models.EmailField(db_index=True)
    action = models.CharField(max_length=40, choices=ACTION_CHOICES, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="SUCCESS", db_index=True)
    ip_address = models.CharField(max_length=64, blank=True, default="")
    location = models.CharField(max_length=255, blank=True, default="")
    user_agent = models.CharField(max_length=255, blank=True, default="")
    details = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Admin Password Activity Log"
        verbose_name_plural = "Admin Password Activity Logs"
        db_table = "admin_password_activity_logs"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["email", "created_at"], name="idx_adm_pw_email_dt"),
            models.Index(fields=["action", "created_at"], name="idx_adm_pw_act_dt"),
        ]

    def __str__(self):
        return f"{self.email} | {self.action} ({self.status}) @ {self.ip_address or 'unknown'}"

