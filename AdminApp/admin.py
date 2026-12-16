from django import forms
from django.contrib import admin
from .models import AdminDetails, AdminPasswordResetOTP, AdminPasswordActivityLog, VendorDetails, ProductImage


class AdminDetailsForm(forms.ModelForm):
    raw_password = forms.CharField(
        label="Password",
        widget=forms.PasswordInput,
        required=False,
        help_text="Enter a new raw password to set or update. Leave blank to keep existing password."
    )

    class Meta:
        model = AdminDetails
        fields = [
            "username",
            "email",
            "raw_password",
            "account_type",
            "status",
            "session_version",
            "web_is_active",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.fields["raw_password"].required = True

    def clean_raw_password(self):
        raw_password = self.cleaned_data.get("raw_password")
        if raw_password:
            from .password_policy import validate_admin_password
            errors = validate_admin_password(raw_password)
            if errors:
                raise forms.ValidationError(" ".join(errors))
        return raw_password

    def save(self, commit=True):
        instance = super().save(commit=False)
        raw_password = self.cleaned_data.get("raw_password")
        if raw_password:
            instance.set_password(raw_password)
        if commit:
            instance.save()
        return instance


@admin.register(AdminDetails)
class AdminDetailsAdmin(admin.ModelAdmin):
    form = AdminDetailsForm
    list_display = (
        "id",
        "username",
        "email",
        "account_type",
        "status",
        "session_version",
        "web_is_active",
        "created_at",
    )
    list_filter = ("account_type", "status", "web_is_active", "created_at")
    search_fields = ("username", "email")
    readonly_fields = ("session_version", "created_at", "updated_at")


@admin.register(AdminPasswordResetOTP)
class AdminPasswordResetOTPAdmin(admin.ModelAdmin):
    list_display = ("id", "admin", "email", "otp", "ip_address", "location", "is_used", "created_at")
    list_filter = ("is_used", "created_at")
    search_fields = ("email", "otp", "ip_address", "location", "admin__username")
    readonly_fields = ("created_at",)


@admin.register(AdminPasswordActivityLog)
class AdminPasswordActivityLogAdmin(admin.ModelAdmin):
    list_display = ("id", "email", "action", "status", "ip_address", "location", "created_at")
    list_filter = ("action", "status", "created_at")
    search_fields = ("email", "ip_address", "location", "details", "admin__username")
    readonly_fields = ("created_at",)


admin.site.register(VendorDetails)


@admin.register(ProductImage)
class ProductImageAdmin(admin.ModelAdmin):
    list_display = ("id", "product", "is_cover", "is_real_photo", "image_url", "uploaded_at")
    list_filter = ("is_cover", "is_real_photo", "uploaded_at")
    search_fields = ("product__product_name", "product__product_id", "image_url")


from .models import VendorNotification, AdminNotification

@admin.register(VendorNotification)
class VendorNotificationAdmin(admin.ModelAdmin):
    list_display = ("id", "vendor", "notification_type", "title", "is_read", "created_at")
    list_filter = ("notification_type", "is_read", "created_at")
    search_fields = (
        "title",
        "message",
        "vendor__vendor_id",
        "vendor__username",
        "vendor__email",
        "vendor__full_name",
    )
    readonly_fields = ("created_at",)
    actions = ["mark_as_read"]

    @admin.action(description="Mark selected notifications as read")
    def mark_as_read(self, request, queryset):
        updated = queryset.update(is_read=True)
        self.message_user(request, f"{updated} notification(s) marked as read.")


@admin.register(AdminNotification)
class AdminNotificationAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "admin", "for_superadmins_only", "notification_type", "is_read", "created_at")
    list_filter = ("notification_type", "for_superadmins_only", "is_read", "created_at")
    search_fields = ("title", "message", "admin__username", "admin__email", "admin__full_name")
    readonly_fields = ("created_at",)
    actions = ["mark_as_read"]

    @admin.action(description="Mark selected admin notifications as read")
    def mark_as_read(self, request, queryset):
        updated = queryset.update(is_read=True)
        self.message_user(request, f"{updated} notification(s) marked as read.")


from .models import RfqEnquiry, RfqEnquiryItem

class RfqEnquiryItemInline(admin.TabularInline):
    model = RfqEnquiryItem
    extra = 0
    readonly_fields = ("created_at",)

@admin.register(RfqEnquiry)
class RfqEnquiryAdmin(admin.ModelAdmin):
    list_display = ("reference", "contact_person", "email", "country", "business_location", "total_units", "estimated_value", "currency", "status", "created_at")
    list_filter = ("status", "incoterm", "payment_method", "currency", "created_at")
    search_fields = ("reference", "company_name", "contact_person", "email", "business_location", "country", "destination_port")
    readonly_fields = ("created_at", "updated_at")
    inlines = [RfqEnquiryItemInline]


@admin.register(RfqEnquiryItem)
class RfqEnquiryItemAdmin(admin.ModelAdmin):
    list_display = ("id", "rfq", "title", "sku", "category", "quantity", "unit_price", "target_price", "created_at")
    list_filter = ("item_type", "created_at")
    search_fields = ("title", "sku", "rfq__reference", "rfq__company_name")
    readonly_fields = ("created_at",)


from .models import PartnershipEnquiry

@admin.register(PartnershipEnquiry)
class PartnershipEnquiryAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "email", "phone", "business_location", "partnership_interest", "subject", "status", "created_at")
    list_filter = ("status", "partnership_interest", "created_at")
    search_fields = ("name", "email", "phone", "business_location", "partnership_interest", "subject")
    readonly_fields = ("created_at", "updated_at")



