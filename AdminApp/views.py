import os
import uuid
import hashlib
import random
import secrets
import json
import logging
import urllib.parse
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, HttpResponse
from django.conf import settings
from django.contrib import messages
from django.core.files.storage import default_storage
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.core.cache import cache
from django.contrib.auth import authenticate
from django.utils import timezone
from django.db import connection
from django.db.models import Q, Sum, Count
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
# 11

logger = logging.getLogger(__name__)

from .models import (
    AdminDetails,
    VendorDetails,
    AdminPasswordResetOTP,
    AdminPasswordActivityLog,
    ContentPage,
    BlogPost,
    SellerProductEnquiry,
    LotBatchEnquiry,
    PartnershipEnquiry,
    ContactUsEnquiry,
    NewsletterDispatchLog,
    SourcingEnquiry,
    RegionalEnquiry,
    AssistanceEnquiry,
    MainCategory,
    SubCategory,
    Lot,
    LotProduct,
    Product,
    ProductImage,
    RfqEnquiry,
    SystemSettings,
)
from .services import EmailService
from .serializers import (
    AdminRegisterSerializer,
    AdminLoginSerializer,
    AdminDetailsSerializer,
    VendorRegisterSerializer,
    VendorDetailsSerializer,
    SuperAdminPasswordResetSerializer,
    SuperAdminVerifyOTPSerializer,
    ContentPageSerializer,
)
from .password_policy import validate_admin_password


class _PrecountedPaginator(Paginator):
    """Paginator that reuses an already-computed total count to skip duplicate COUNT(*) queries."""

    def __init__(self, object_list, per_page, precomputed_count=None, **kwargs):
        super().__init__(object_list, per_page, **kwargs)
        self._precomputed_count = precomputed_count

    @property
    def count(self):
        if self._precomputed_count is not None:
            return self._precomputed_count
        return super().count


def _aggregate_status_counts(qs, statuses, extra_agg=None):
    """Compute total and per-status counts in a single SQL aggregate query."""
    agg_kwargs = {"ALL": Count("id")}
    for status_val in statuses:
        agg_kwargs[status_val] = Count("id", filter=Q(status=status_val))
    if extra_agg:
        agg_kwargs.update(extra_agg)
    res = qs.aggregate(**agg_kwargs)
    return {k: (v or 0) for k, v in res.items()}


def _get_authenticated_admin(request):
    """
    Helper to check session version validity against database & cache.
    Optimized with short-term cache lookup to avoid redundant DB queries per request.
    """
    if hasattr(request, "_cached_admin_user") and request._cached_admin_user:
        return request._cached_admin_user

    admin_id = request.session.get("adminid")
    session_version = request.session.get("session_version")

    if not admin_id or session_version is None:
        if getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
            request._cached_admin_user = request.user
            return request.user
        return None

    cache_key = f"admin_obj_{admin_id}"
    admin_user = cache.get(cache_key)

    if not admin_user:
        try:
            admin_user = AdminDetails.objects.get(id=admin_id, status=True)
            cache.set(cache_key, admin_user, 300)
        except AdminDetails.DoesNotExist:
            if getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
                return request.user
            return None

    cached_version = cache.get(f"admin_version_{admin_user.id}")
    current_version = (
        cached_version
        if cached_version is not None
        else admin_user.session_version
    )
    if session_version != current_version:
        cache.delete(cache_key)
        if getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
            return request.user
        return None

    request._cached_admin_user = admin_user
    return admin_user


from .utils import resolve_media_url


def admin_login_page(request):
    """
    Renders the rich Admin Login Screen template.
    If already logged in, redirects to the user's role dashboard.
    """
    admin_user = _get_authenticated_admin(request)
    if admin_user:
        if admin_user.email == "super@gmail.com" or admin_user.account_type == "SuperAdmin":
            return redirect("adminDashBoard")
        elif admin_user.email == "xlsxsurplusadmin@gmail.com" or admin_user.account_type == "XLSXAdmin":
            return redirect("xlsxDashBoard")
        elif admin_user.account_type == "Vendor":
            return redirect("adminIndex")
        return redirect("adminDashBoard")

    return render(request, "login.html")


def admin_signup_view(request):
    """
    Renders Admin Sign Up screen or processes sign up form submission.
    Admin accounts require SuperAdmin approval before login access is granted.
    """
    admin_user = _get_authenticated_admin(request)
    if admin_user:
        return redirect("adminDashBoard")

    if request.method == "POST":
        req_data = {}
        if request.content_type == "application/json" and request.body:
            try:
                req_data = json.loads(request.body.decode("utf-8"))
            except Exception:
                req_data = {}
        elif request.POST:
            req_data = request.POST.dict() if hasattr(request.POST, "dict") else dict(request.POST)
        elif hasattr(request, "data"):
            req_data = dict(request.data or {})

        serializer = AdminRegisterSerializer(data=req_data)
        if not serializer.is_valid():
            if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                first_err = next(iter(serializer.errors.values()))[0] if serializer.errors else "Invalid data provided."
                return JsonResponse({"success": False, "message": str(first_err), "errors": serializer.errors}, status=400)
            return render(request, "signup.html", {
                "errors": serializer.errors,
                "form_data": req_data
            })

        data = serializer.validated_data
        username = data["resolved_username"]
        full_name = data.get("resolved_full_name", "").strip()
        email = data["email"].strip().lower()
        confirm_pass = data["resolved_password"]

        # Django PBKDF2 password hashing
        enc_pass = AdminDetails.hash_password(confirm_pass)

        is_super = (email == "super@gmail.com")
        account_type = "SuperAdmin" if is_super else "Admin"
        status_bool = True if is_super else False

        admin_obj = AdminDetails.objects.create(
            username=username,
            full_name=full_name,
            email=email,
            pass_word=enc_pass,
            account_type=account_type,
            status=status_bool,
            session_version=1,
            web_is_active="live",
        )

        if not status_bool:
            try:
                from .services import create_admin_notification
                create_admin_notification(
                    title="New Admin Registration",
                    message=f"'{full_name or username}' ({email}) registered for an admin account and requires SuperAdmin approval.",
                    notification_type="ADMIN_REGISTRATION",
                    action_url="/admin/admins/?status=pending",
                    for_superadmins_only=True,
                )
            except Exception:
                pass

        msg = (
            "Admin registration successful. Please proceed to login."
            if status_bool
            else "Admin registration successful! Your account is pending SuperAdmin approval. You will be able to log in once approved by SuperAdmin."
        )

        if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({
                "success": True,
                "message": msg,
                "pending_approval": not status_bool,
                "redirect_url": "/admin/login/?pending=1" if not status_bool else "/admin/login/",
                "data": AdminDetailsSerializer(admin_obj).data,
            }, status=201)

        return render(request, "signup.html", {
            "success": True,
            "message": msg,
            "pending_approval": not status_bool
        })

    return render(request, "signup.html")


@api_view(["POST", "GET"])
@permission_classes([AllowAny])
def admin_register(request):
    """
    Admin Registration Flow (API & form handler):
    - Supports full_name, email, password, confirm_password (and optional username)
    - Django PBKDF2 password hashing
    - Role assignment (SuperAdmin for super@gmail.com, XLSXAdmin for xlsxsurplusadmin@gmail.com, Admin otherwise)
    - Standard admin accounts require SuperAdmin approval (status=False initially)
    """
    if request.method == "GET":
        return Response(
            {"message": "Submit POST with full_name, email, password, confirm_password to register."},
            status=status.HTTP_200_OK,
        )

    serializer = AdminRegisterSerializer(data=request.data)
    if not serializer.is_valid():
        first_err = next(iter(serializer.errors.values()))[0] if serializer.errors else "Invalid registration details."
        return Response(
            {"success": False, "message": str(first_err), "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    data = serializer.validated_data
    username = data["resolved_username"]
    full_name = data.get("resolved_full_name", "").strip()
    email = data["email"].strip().lower()
    confirm_pass = data["resolved_password"]

    # Django PBKDF2 password hashing
    enc_pass = AdminDetails.hash_password(confirm_pass)

    # Role Assignment & Approval Status:
    if email == "super@gmail.com":
        account_type = "SuperAdmin"
        status_bool = True
        web_is_active = "live"
    elif email == "xlsxsurplusadmin@gmail.com":
        account_type = "XLSXAdmin"
        status_bool = True
        web_is_active = "live"
    else:
        account_type = "Admin"
        status_bool = False  # SuperAdmin needs to approve so admin can log in
        web_is_active = "live"

    admin_user = AdminDetails.objects.create(
        username=username,
        full_name=full_name,
        email=email,
        pass_word=enc_pass,
        account_type=account_type,
        status=status_bool,
        session_version=1,
        web_is_active=web_is_active,
    )

    if not status_bool:
        try:
            from .services import create_admin_notification
            create_admin_notification(
                title="New Admin Registration",
                message=f"'{full_name or username}' ({email}) registered for an admin account and requires SuperAdmin approval.",
                notification_type="ADMIN_REGISTRATION",
                action_url="/admin/admins/?status=pending",
                for_superadmins_only=True,
            )
        except Exception:
            pass

    msg = (
        "Admin registration successful. Please proceed to login."
        if status_bool
        else "Admin account registered successfully! Your account is currently pending SuperAdmin approval. You will be able to log in once approved by SuperAdmin."
    )

    return Response(
        {
            "success": True,
            "message": msg,
            "pending_approval": not status_bool,
            "redirect_url": "/admin/login/?pending=1" if not status_bool else "/admin/login/",
            "data": AdminDetailsSerializer(admin_user).data,
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST", "GET"])
@permission_classes([AllowAny])
def admin_login(request):
    """
    Admin Login Flow:
    - Supports JSON API, HTML Form POST, and GET query string logins
    - Hash verification with Django PBKDF2 (legacy SHA-256 auto-upgraded)
    - Fallback auth to standard Django superusers
    - Session setup: adminid and session_version
    - Role-based routing: SuperAdmin, XLSX Admin, Admin, Vendor
    """
    raw_data = request.data
    if hasattr(raw_data, "dict"):
        req_data = raw_data.dict()
    else:
        req_data = dict(raw_data or {})
    if request.method == "GET":
        # If no credentials passed in GET parameters, render the HTML login page
        if "user_email" not in request.GET and "email" not in request.GET and "username" not in request.GET:
            if request.headers.get("Accept", "").find("text/html") != -1:
                return admin_login_page(request)
            return Response(
                {"message": "Submit POST with user_email and user_pass to login."},
                status=status.HTTP_200_OK,
            )
        req_data = {
            "user_email": request.GET.get("user_email") or request.GET.get("email") or request.GET.get("username"),
            "user_pass": request.GET.get("user_pass") or request.GET.get("password"),
        }

    serializer = AdminLoginSerializer(data=req_data)
    if not serializer.is_valid():
        if request.headers.get("Accept", "").find("text/html") != -1 and request.content_type != "application/json":
            return admin_login_page(request)
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    identifier = serializer.validated_data["resolved_identifier"].strip()
    user_pass = serializer.validated_data["resolved_password"]

    admin_user = None
    inactive_matched_candidate = None
    candidates = list(
        (
            AdminDetails.objects.filter(email__iexact=identifier)
            | AdminDetails.objects.filter(username__iexact=identifier)
        ).distinct()
    )
    if not candidates and identifier.upper().startswith("ADM-"):
        adm_id_clean = identifier[4:].strip()
        if adm_id_clean.isdigit():
            candidates = list(AdminDetails.objects.filter(id=int(adm_id_clean)))

    candidate = candidates[0] if candidates else None
    for cand in candidates:
        is_pass_valid = False
        try:
            # Model handles PBKDF2 and auto-upgrades legacy SHA-256 hashes
            is_pass_valid = cand.check_password(user_pass)
        except (ValueError, AttributeError):
            pass

        if is_pass_valid:
            if not cand.status:
                inactive_matched_candidate = cand
                continue
            admin_user = cand
            break

    if not admin_user and inactive_matched_candidate:
        return Response(
            {
                "success": False,
                "message": "Your account is pending SuperAdmin approval. Please wait for SuperAdmin to approve your account before logging in.",
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    # Fallback Auth: Standard Django authenticate for superusers ONLY if not registered in AdminDetails
    if not admin_user and not candidate:
        django_user = authenticate(request, username=identifier, password=user_pass)
        if django_user and (django_user.is_superuser or django_user.is_staff):
            admin_user = (
                AdminDetails.objects.filter(username__iexact=django_user.username).first()
                or (AdminDetails.objects.filter(email__iexact=django_user.email).first() if django_user.email else None)
            )
            if not admin_user:
                admin_user = AdminDetails.objects.create(
                    username=django_user.username,
                    email=django_user.email or f"{django_user.username}@surplus.local",
                    full_name=f"{django_user.first_name} {django_user.last_name}".strip(),
                    pass_word=AdminDetails.hash_password(user_pass),
                    account_type="SuperAdmin" if django_user.is_superuser else "Admin",
                    status=True,
                    session_version=1,
                    web_is_active="live",
                )

    if not admin_user:
        if request.headers.get("Accept", "").find("text/html") != -1 and request.content_type != "application/json":
            return render(request, "login.html", {"error": "Invalid email/username or password."})
        return Response(
            {"success": False, "message": "Invalid email/username or password."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    # Session Setup:
    request.session["adminid"] = admin_user.id
    request.session["session_version"] = admin_user.session_version
    request._cached_admin_user = admin_user
    cache.set(f"admin_obj_{admin_user.id}", admin_user, timeout=300)
    cache.set(f"admin_version_{admin_user.id}", admin_user.session_version, timeout=86400)

    # Role-Based Routing:
    if admin_user.email == "super@gmail.com" or admin_user.account_type == "SuperAdmin":
        redirect_route = "adminDashBoard"
        redirect_url = "/admin/dashboard/"
    elif (
        admin_user.email == "xlsxsurplusadmin@gmail.com"
        or admin_user.account_type == "XLSXAdmin"
    ):
        redirect_route = "xlsxDashBoard"
        redirect_url = "/admin/xlsx-dashboard/"
    elif admin_user.account_type == "Vendor":
        redirect_route = "adminIndex"
        redirect_url = "/admin/vendor-index/"
    else:
        redirect_route = "adminDashBoard"
        redirect_url = "/admin/dashboard/"

    if request.headers.get("Accept", "").find("text/html") != -1 and request.content_type != "application/json":
        return redirect(redirect_url)

    return Response(
        {
            "success": True,
            "message": "Login successful.",
            "redirect_route": redirect_route,
            "redirect_url": redirect_url,
            "admin": AdminDetailsSerializer(admin_user).data,
        },
        status=status.HTTP_200_OK,
    )


def admin_logout_view(request):
    """
    Flushes admin session and redirects to login screen.
    """
    request.session.flush()
    if request.headers.get("Accept", "").find("application/json") != -1:
        return Response(
            {"success": True, "message": "Logged out successfully.", "redirect_url": "/admin/login/"},
            status=status.HTTP_200_OK,
        )
    return redirect("admin_login_page")


@api_view(["POST"])
@permission_classes([AllowAny])
def super_admin_password_reset(request):
    """
    Generates 6-digit random OTP and dispatches via EmailService.
    """
    serializer = SuperAdminPasswordResetSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = serializer.validated_data["email"].strip().lower()
    telemetry = EmailService.get_request_client_telemetry(request)
    admin_user = AdminDetails.objects.filter(email__iexact=email).first()
    if not admin_user:
        EmailService.record_admin_password_activity(
            request=request,
            email=email,
            action="OTP_REQUEST",
            status="FAILED",
            details="Password reset OTP requested for unregistered admin email",
            send_alert=True,
            telemetry=telemetry,
        )
        return Response(
            {
                "success": True,
                "message": "If an account exists with this email, a 6-digit reset OTP has been sent.",
            },
            status=status.HTTP_200_OK,
        )

    otp = f"{secrets.SystemRandom().randint(100000, 999999)}"
    AdminPasswordResetOTP.objects.filter(admin=admin_user, is_used=False).update(is_used=True)
    AdminPasswordResetOTP.objects.create(
        admin=admin_user,
        email=admin_user.email.lower(),
        otp=otp,
        ip_address=telemetry["ip_address"][:64],
        location=telemetry["location"][:255],
        user_agent=telemetry["user_agent"][:255],
    )

    delivery_email = (
        "contact@surplusmarket.com"
        if email == "super@gmail.com" or email.endswith("@surplus.local")
        else admin_user.email
    )
    EmailService.send_admin_password_reset_otp(
        email=delivery_email,
        otp=otp,
        first_name=admin_user.first_name or "SuperAdmin",
        target_account_email=admin_user.email,
        ip_address=telemetry["ip_address"],
        location=telemetry["location"],
        requested_at=telemetry["timestamp_display"],
    )
    EmailService.record_admin_password_activity(
        request=request,
        email=admin_user.email,
        action="OTP_REQUEST",
        status="REQUESTED",
        admin_user=admin_user,
        details=f"OTP dispatched to {delivery_email}",
        send_alert=False,
        telemetry=telemetry,
    )

    msg = (
        f"6-digit OTP sent to {delivery_email} for {admin_user.email} (valid for 10 minutes)."
        if delivery_email.lower() != admin_user.email.lower()
        else "6-digit OTP dispatched to your registered email (valid for 10 minutes)."
    )

    return Response(
        {
            "success": True,
            "message": msg,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def super_admin_verify_otp(request):
    """
    Validates OTP (with 5-attempt lockout), updates password salt/hash, increments session_version,
    records client datetime/IP/location, invalidates cache, and flushes active session.
    """
    serializer = SuperAdminVerifyOTPSerializer(data=request.data)
    if not serializer.is_valid():
        first_err = next(iter(serializer.errors.values()))[0] if serializer.errors else "Invalid input."
        if isinstance(first_err, list):
            first_err = first_err[0]
        return Response(
            {"success": False, "message": str(first_err), "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = serializer.validated_data["email"].strip().lower()
    otp_code = serializer.validated_data["otp"].strip()
    new_password = serializer.validated_data["new_password"]
    telemetry = EmailService.get_request_client_telemetry(request)

    admin_user = AdminDetails.objects.filter(email__iexact=email).first()
    if not admin_user:
        EmailService.record_admin_password_activity(
            request=request,
            email=email,
            action="OTP_VERIFY_FAILED",
            status="FAILED",
            details="OTP verification attempted for unknown admin email",
            send_alert=True,
            telemetry=telemetry,
        )
        return Response(
            {"success": False, "message": "Invalid request."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    fail_cache_key = f"admin_otp_fails_{admin_user.id}"
    fail_count = cache.get(fail_cache_key, 0)
    if fail_count >= 5:
        AdminPasswordResetOTP.objects.filter(admin=admin_user, is_used=False).update(is_used=True)
        EmailService.record_admin_password_activity(
            request=request,
            email=admin_user.email,
            action="OTP_VERIFY_FAILED",
            status="FAILED",
            admin_user=admin_user,
            details="OTP locked after 5 failed attempts",
            send_alert=True,
            telemetry=telemetry,
        )
        return Response(
            {"success": False, "message": "Too many failed OTP attempts. Please request a new OTP."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    otp_record = (
        AdminPasswordResetOTP.objects.filter(
            admin=admin_user,
            otp=otp_code,
            is_used=False,
        )
        .order_by("-created_at")
        .first()
    )

    if not otp_record or not otp_record.is_valid():
        new_fails = fail_count + 1
        cache.set(fail_cache_key, new_fails, timeout=600)
        if new_fails >= 5:
            AdminPasswordResetOTP.objects.filter(admin=admin_user, is_used=False).update(is_used=True)
        EmailService.record_admin_password_activity(
            request=request,
            email=admin_user.email,
            action="OTP_VERIFY_FAILED",
            status="FAILED",
            admin_user=admin_user,
            details=f"Invalid or expired OTP (attempt {new_fails}/5)",
            send_alert=True,
            telemetry=telemetry,
        )
        return Response(
            {"success": False, "message": "Invalid or expired OTP."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    cache.delete(fail_cache_key)
    otp_record.is_used = True
    otp_record.save()

    admin_user.set_password(new_password)
    admin_user.session_version += 1
    admin_user.save()

    # Sync corresponding Django auth_user record if present
    try:
        from django.contrib.auth.models import User
        for u in (User.objects.filter(email__iexact=admin_user.email) | User.objects.filter(username__iexact=admin_user.username)).distinct():
            u.set_password(new_password)
            u.save()
    except Exception:
        pass

    cache_key = f"admin_version_{admin_user.id}"
    cache.set(cache_key, admin_user.session_version, timeout=86400)

    EmailService.record_admin_password_activity(
        request=request,
        email=admin_user.email,
        action="OTP_VERIFY_SUCCESS",
        status="SUCCESS",
        admin_user=admin_user,
        details=f"Password reset completed (session_version -> {admin_user.session_version})",
        send_alert=True,
        telemetry=telemetry,
    )

    if request.session.get("adminid") == admin_user.id:
        request.session.flush()

    return Response(
        {
            "success": True,
            "message": "Password reset successfully. Please login with your new password.",
            "redirect_url": "/admin/login/",
        },
        status=status.HTTP_200_OK,
    )


# ---------------------------------------------------------
# Dashboard Views (HTML & JSON Dual Support)
# ---------------------------------------------------------

def adminDashBoard(request):
    """
    Main Admin Dashboard view for SuperAdmin and Standard Admins.
    Computes real dynamic stats from database models.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    is_super = admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com"

    # Cached staff list for superadmin (30s)
    staff_list = []
    if is_super:
        staff_list_key = "admin_dash_staff_list_v1"
        staff_list = cache.get(staff_list_key)
        if staff_list is None:
            staff_list = list(AdminDetails.objects.all().order_by("-created_at"))
            cache.set(staff_list_key, staff_list, timeout=900)

    # Cached KPI metrics & chart analytics (900s / 15 minutes; invalidated on Product/Lot mutations)
    stats_cache_key = "admin_dashboard_stats_v8"
    chart_cache_key = "admin_dashboard_charts_v2"
    stats = cache.get(stats_cache_key)
    chart_data = cache.get(chart_cache_key)

    if (stats is None or chart_data is None) and connection.vendor == "postgresql":
        try:
            from datetime import timedelta
            now = timezone.now()
            six_months_ago = now - timedelta(days=180)
            months_labels = [
                (now - timedelta(days=i * 30)).strftime("%b %Y")
                for i in range(5, -1, -1)
            ]
            tz_name = str(timezone.get_current_timezone() or "UTC")

            with connection.cursor() as cur:
                cur.execute(
                    """
                    WITH prod_agg AS (
                        SELECT
                            COUNT(*) AS total_products,
                            COALESCE(SUM(quantity) FILTER (WHERE is_active = true), 0) AS active_qty
                        FROM products
                    ),
                    vendor_agg AS (
                        SELECT
                            COUNT(*) AS registered_users,
                            COUNT(*) FILTER (WHERE UPPER(user_type) IN ('BUYER', 'BOTH')) AS buyers_count,
                            COUNT(*) FILTER (WHERE UPPER(user_type) IN ('SELLER', 'BOTH')) AS sellers_count,
                            COUNT(*) FILTER (WHERE UPPER(user_type) = 'BUYER') AS only_buyers,
                            COUNT(*) FILTER (WHERE UPPER(user_type) = 'SELLER') AS only_sellers,
                            COUNT(*) FILTER (WHERE UPPER(user_type) = 'BOTH') AS dual_users,
                            COUNT(DISTINCT company_name) FILTER (
                                WHERE company_name IS NOT NULL AND company_name != ''
                                  AND LOWER(company_name) NOT IN ('n/a', 'none')
                            ) AS distinct_companies,
                            COUNT(*) FILTER (WHERE company_name IS NOT NULL AND company_name != '') AS non_empty_companies
                        FROM vendor_details
                    ),
                    admin_agg AS (
                        SELECT
                            COUNT(*) AS total_admins,
                            COUNT(*) FILTER (WHERE status = true) AS active_admins,
                            COUNT(*) FILTER (WHERE status = false) AS pending_admins
                        FROM admin_details
                    )
                    SELECT json_build_object(
                        'stats', json_build_object(
                            'products', (SELECT total_products FROM prod_agg),
                            'active_products_qty', (SELECT active_qty FROM prod_agg),
                            'lot_listings', (SELECT COUNT(*) FROM lots),
                            'registered_users', (SELECT registered_users FROM vendor_agg),
                            'buyers', (SELECT buyers_count FROM vendor_agg),
                            'sellers', (SELECT sellers_count FROM vendor_agg),
                            'companies', (SELECT distinct_companies FROM vendor_agg),
                            'total_admins', (SELECT total_admins FROM admin_agg),
                            'active_admins', (SELECT active_admins FROM admin_agg),
                            'pending_admins', (SELECT pending_admins FROM admin_agg),
                            'rfq_requests', (SELECT COUNT(*) FROM rfq_enquiries),
                            'categories', (SELECT COUNT(*) FROM main_categories),
                            'subcategories', (SELECT COUNT(*) FROM sub_categories)
                        ),
                        'prod_monthly', COALESCE((
                            SELECT json_object_agg(m_key, cnt) FROM (
                                SELECT TO_CHAR(DATE_TRUNC('month', created_at AT TIME ZONE %s), 'FMMon YYYY') AS m_key, COUNT(*) AS cnt
                                FROM products WHERE created_at >= %s
                                GROUP BY 1
                            ) pm
                        ), '{}'::json),
                        'lot_monthly', COALESCE((
                            SELECT json_object_agg(m_key, cnt) FROM (
                                SELECT TO_CHAR(DATE_TRUNC('month', created_at AT TIME ZONE %s), 'FMMon YYYY') AS m_key, COUNT(*) AS cnt
                                FROM lots WHERE created_at >= %s
                                GROUP BY 1
                            ) lm
                        ), '{}'::json),
                        'cats', COALESCE((
                            SELECT json_agg(t) FROM (
                                SELECT mc.name AS name, COUNT(*) AS cnt
                                FROM products p JOIN main_categories mc ON p.category_id = mc.id
                                GROUP BY mc.name ORDER BY cnt DESC LIMIT 6
                            ) t
                        ), '[]'::json),
                        'geos', COALESCE((
                            SELECT json_agg(t) FROM (
                                SELECT inventory_country AS country, COUNT(*) AS cnt
                                FROM products
                                WHERE inventory_country IS NOT NULL AND inventory_country != ''
                                GROUP BY inventory_country ORDER BY cnt DESC LIMIT 6
                            ) t
                        ), '[]'::json),
                        'users', (
                            SELECT json_build_object(
                                'buyers', only_buyers,
                                'sellers', only_sellers,
                                'both', dual_users,
                                'companies', non_empty_companies
                            ) FROM vendor_agg
                        )
                    )
                    """,
                    [tz_name, six_months_ago, tz_name, six_months_ago],
                )
                payload = cur.fetchone()[0] or {}
                if isinstance(payload, str):
                    import json as _json
                    payload = _json.loads(payload)

            s_raw = payload.get("stats") or {}
            products_count = int(s_raw.get("products") or 0)
            lot_listings_count = int(s_raw.get("lot_listings") or 0)
            registered_users = int(s_raw.get("registered_users") or 0)
            buyers_count = int(s_raw.get("buyers") or 0)
            sellers_count = int(s_raw.get("sellers") or 0)
            companies_count = int(s_raw.get("companies") or 0)
            total_admins = int(s_raw.get("total_admins") or 0)
            active_admins = int(s_raw.get("active_admins") or 0)
            pending_admins = int(s_raw.get("pending_admins") or 0)
            rfq_requests_count = int(s_raw.get("rfq_requests") or 0)
            categories_count = int(s_raw.get("categories") or 0)
            subcategories_count = int(s_raw.get("subcategories") or 0)
            active_products_qty = int(s_raw.get("active_products_qty") or 0)

            stats = {
                "currency": "USD",
                "total_admins": total_admins,
                "active_admins": active_admins,
                "pending_admins": pending_admins,
                "total_sales_due": "0.00",
                "total_sales_amount": "0.00",
                "active_products_qty": f"{active_products_qty:,}" if active_products_qty else "0",
                "buyers": buyers_count,
                "sellers": sellers_count,
                "companies": companies_count,
                "lot_listings": lot_listings_count,
                "rfq_requests": rfq_requests_count,
                "products": products_count,
                "categories": categories_count,
                "subcategories": subcategories_count,
                "registered_users": registered_users,
                # Backward compatibility aliases
                "custom_landing_users": buyers_count,
                "purchase_invoices": lot_listings_count,
                "sales_invoices": rfq_requests_count,
            }
            cache.set(stats_cache_key, stats, timeout=900)

            prod_monthly = payload.get("prod_monthly") or {}
            lot_monthly = payload.get("lot_monthly") or {}
            cat_list = payload.get("cats") or []
            geo_list = payload.get("geos") or []
            user_agg = payload.get("users") or {}

            chart_data = {
                "trend_labels": months_labels,
                "trend_products": [int(prod_monthly.get(lbl, 0) or 0) for lbl in months_labels],
                "trend_lots": [int(lot_monthly.get(lbl, 0) or 0) for lbl in months_labels],
                "cat_labels": [c["name"] for c in cat_list],
                "cat_counts": [int(c["cnt"] or 0) for c in cat_list],
                "geo_labels": [g["country"] for g in geo_list],
                "geo_counts": [int(g["cnt"] or 0) for g in geo_list],
                "user_labels": ["Sellers", "Buyers", "Dual (Buyer+Seller)"],
                "user_counts": [
                    int(user_agg.get("sellers") or 0),
                    int(user_agg.get("buyers") or 0),
                    int(user_agg.get("both") or 0),
                ],
                "user_companies": int(user_agg.get("companies") or 0),
            }
            cache.set(chart_cache_key, chart_data, timeout=900)
        except Exception as e:
            logger.exception("Failed to query consolidated dashboard metrics: %s", e)

    if stats is None:
        query_success = False
        try:
            with connection.cursor() as cur:
                cur.execute("""
                    SELECT
                        (SELECT COUNT(*) FROM products),
                        (SELECT COUNT(*) FROM lots),
                        (SELECT COUNT(*) FROM vendor_details),
                        (SELECT COUNT(*) FROM vendor_details WHERE user_type IN ('BUYER', 'BOTH')),
                        (SELECT COUNT(*) FROM vendor_details WHERE user_type IN ('SELLER', 'BOTH')),
                        (SELECT COUNT(DISTINCT company_name) FROM vendor_details WHERE company_name IS NOT NULL AND company_name != '' AND LOWER(company_name) NOT IN ('n/a', 'none')),
                        (SELECT COUNT(*) FROM admin_details),
                        (SELECT COUNT(*) FROM admin_details WHERE status = true),
                        (SELECT COUNT(*) FROM admin_details WHERE status = false),
                        (SELECT COUNT(*) FROM rfq_enquiries),
                        (SELECT COUNT(*) FROM main_categories),
                        (SELECT COUNT(*) FROM sub_categories),
                        (SELECT COALESCE(SUM(quantity), 0) FROM products WHERE is_active = true)
                """)
                row = cur.fetchone()
                (
                    products_count,
                    lot_listings_count,
                    registered_users,
                    buyers_count,
                    sellers_count,
                    companies_count,
                    total_admins,
                    active_admins,
                    pending_admins,
                    rfq_requests_count,
                    categories_count,
                    subcategories_count,
                    active_products_qty
                ) = (row[i] or 0 for i in range(13))
                query_success = True
        except Exception as e:
            logger.exception("Failed to query dynamic dashboard statistics: %s", e)
            products_count = lot_listings_count = registered_users = buyers_count = sellers_count = 0
            companies_count = total_admins = active_admins = pending_admins = rfq_requests_count = categories_count = subcategories_count = 0
            active_products_qty = 0

        stats = {
            "currency": "USD",
            "total_admins": total_admins,
            "active_admins": active_admins,
            "pending_admins": pending_admins,
            "total_sales_due": "0.00",
            "total_sales_amount": "0.00",
            "active_products_qty": f"{int(active_products_qty):,}" if active_products_qty else "0",
            "buyers": buyers_count,
            "sellers": sellers_count,
            "companies": companies_count,
            "lot_listings": lot_listings_count,
            "rfq_requests": rfq_requests_count,
            "products": products_count,
            "categories": categories_count,
            "subcategories": subcategories_count,
            "registered_users": registered_users,
            # Backward compatibility aliases
            "custom_landing_users": buyers_count,
            "purchase_invoices": lot_listings_count,
            "sales_invoices": rfq_requests_count,
        }
        if query_success:
            cache.set(stats_cache_key, stats, timeout=900)
    else:
        pending_admins = stats.get("pending_admins", 0)

    pending_admins_display = pending_admins if is_super else 0

    recent_products = cache.get("admin_dashboard_recent_products")
    if recent_products is None:
        try:
            from django.db.models import Prefetch
            from .models import Product, ProductImage
            recent_products = list(
                Product.objects.select_related("category")
                .prefetch_related(
                    Prefetch(
                        "images",
                        queryset=ProductImage.objects.only(
                            "id", "product_id", "image", "image_url", "is_cover", "is_real_photo", "uploaded_at"
                        ),
                    )
                )
                .only(
                    "id", "product_id", "product_name", "brand_name",
                    "current_price", "liquidating_price", "currency", "quantity", "is_active",
                    "enquiry_status", "created_at", "category__id", "category__name"
                )
                .order_by("-id")[:5]
            )
            cache.set("admin_dashboard_recent_products", recent_products, timeout=300)
        except Exception as e:
            logger.debug("Failed to fetch recent products for dashboard: %s", e)
            recent_products = []

    if chart_data is None:
        try:
            from datetime import timedelta
            from django.db.models.functions import TruncMonth
            now = timezone.now()
            six_months_ago = now - timedelta(days=180)

            months_labels = []
            for i in range(5, -1, -1):
                m_date = now - timedelta(days=i * 30)
                months_labels.append(m_date.strftime("%b %Y"))

            prod_monthly = {
                p["month"].strftime("%b %Y"): p["cnt"]
                for p in Product.objects.filter(created_at__gte=six_months_ago)
                .annotate(month=TruncMonth("created_at"))
                .values("month")
                .annotate(cnt=Count("id"))
            }
            lot_monthly = {
                l["month"].strftime("%b %Y"): l["cnt"]
                for l in Lot.objects.filter(created_at__gte=six_months_ago)
                .annotate(month=TruncMonth("created_at"))
                .values("month")
                .annotate(cnt=Count("id"))
            }
            trend_products = [prod_monthly.get(lbl, 0) for lbl in months_labels]
            trend_lots = [lot_monthly.get(lbl, 0) for lbl in months_labels]
            cat_qs = list(
                Product.objects.filter(category__isnull=False)
                .values("category__name")
                .annotate(cnt=Count("id"))
                .order_by("-cnt")[:6]
            )
            geo_qs = list(
                Product.objects.exclude(inventory_country="")
                .exclude(inventory_country__isnull=True)
                .values("inventory_country")
                .annotate(cnt=Count("id"))
                .order_by("-cnt")[:6]
            )
            user_agg = VendorDetails.objects.aggregate(
                buyers=Count("id", filter=Q(user_type__iexact="BUYER")),
                sellers=Count("id", filter=Q(user_type__iexact="SELLER")),
                both=Count("id", filter=Q(user_type__iexact="BOTH")),
                companies=Count("id", filter=~Q(company_name="") & ~Q(company_name__isnull=True)),
            )
            chart_data = {
                "trend_labels": months_labels,
                "trend_products": trend_products,
                "trend_lots": trend_lots,
                "cat_labels": [c["category__name"] for c in cat_qs],
                "cat_counts": [c["cnt"] for c in cat_qs],
                "geo_labels": [g["inventory_country"] for g in geo_qs],
                "geo_counts": [g["cnt"] for g in geo_qs],
                "user_labels": ["Sellers", "Buyers", "Dual (Buyer+Seller)"],
                "user_counts": [user_agg["sellers"] or 0, user_agg["buyers"] or 0, user_agg["both"] or 0],
                "user_companies": user_agg["companies"] or 0,
            }
            cache.set(chart_cache_key, chart_data, timeout=900)
        except Exception as e:
            logger.exception("Failed to build dashboard charts data: %s", e)
            chart_data = {
                "trend_labels": ["Jun 2026", "Jul 2026", "Aug 2026", "Sep 2026", "Oct 2026", "Nov 2026"],
                "trend_products": [0, 0, 0, 0, 230, 14],
                "trend_lots": [0, 0, 0, 0, 43, 2],
                "cat_labels": [],
                "cat_counts": [],
                "geo_labels": [],
                "geo_counts": [],
                "user_labels": ["Sellers", "Buyers", "Dual (Buyer+Seller)"],
                "user_counts": [0, 0, 0],
                "user_companies": 0,
            }

    import json
    chart_data_json = json.dumps(chart_data)

    context = {
        "admin": admin_user,
        "is_super_admin": is_super,
        "staff_list": staff_list,
        "pending_admins_count": pending_admins_display,
        "stats": stats,
        "recent_products": recent_products,
        "chart_data": chart_data,
        "chart_data_json": chart_data_json,
    }


    if request.headers.get("Accept", "").find("application/json") != -1:
        return Response({
            "view": "SuperAdmin Dashboard" if is_super else "Admin Dashboard",
            "current_admin": AdminDetailsSerializer(admin_user).data,
            "is_super_admin": is_super,
            "stats": context["stats"],
            "staff_list": AdminDetailsSerializer(staff_list, many=True).data if is_super else [],
        })

    return render(request, "dashboard.html", context)




def xlsxDashBoard(request):
    """
    XLSX Admin Dashboard for Bulk Data Management.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    if admin_user.account_type not in ["XLSXAdmin", "SuperAdmin"]:
        return redirect("adminDashBoard")

    context = {
        "admin": admin_user,
        "features": ["Bulk Item Import (Excel/CSV)", "Bulk Export Reports", "Batch Inventory Sync"],
    }
    return render(request, "xlsx_dashboard.html", context)


def adminIndex(request):
    """
    Vendor Dashboard / Index View.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    context = {
        "admin": admin_user,
    }
    return render(request, "vendor_index.html", context)


@api_view(["GET"])
def get_current_admin(request):
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response(
            {"authenticated": False, "message": "No active admin session found."},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return Response(
        {"authenticated": True, "admin": AdminDetailsSerializer(admin_user).data},
        status=status.HTTP_200_OK,
    )


# ---------------------------------------------------------
# Content Manager: Pages Views & REST APIs
# ---------------------------------------------------------

def _seed_default_pages_if_empty(admin_user):
    if ContentPage.objects.count() == 0:
        default_pages = [
            {
                "title": "About Us",
                "slug": "about-us",
                "category": "Information",
                "status": "published",
                "meta_title": "About Us - Surplus B2B Marketplace",
                "meta_description": "Learn more about Surplus B2B procurement hub and excess inventory liquidation platform.",
                "show_in_header": True,
                "show_in_footer": True,
                "sort_order": 1,
                "content": "<h2>About Surplus Market</h2><p>Surplus connects manufacturers, distributors, and wholesale buyers across global markets.</p>",
            },
            {
                "title": "Calculator",
                "slug": "calculator",
                "category": "Custom",
                "status": "published",
                "meta_title": "Surplus ROI & Cost Calculator",
                "meta_description": "Calculate estimated liquidation returns and margin savings for surplus inventory.",
                "show_in_header": False,
                "show_in_footer": False,
                "sort_order": 2,
                "content": "<h2>Surplus Savings & Liquidation Calculator</h2><p>Estimate your returns and savings on bulk lot transactions.</p>",
            },
            {
                "title": "Checklist Comparison",
                "slug": "checklist-comparison",
                "category": "Information",
                "status": "published",
                "meta_title": "Checklist Comparison - Surplus Platform",
                "meta_description": "Compare features, verification checks, and seller requirements across Surplus trading tiers.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 3,
                "content": "<h2>Platform Feature & Inspection Checklist</h2><p>Compare verification criteria and buyer guarantees.</p>",
            },
            {
                "title": "Compare",
                "slug": "compare",
                "category": "Information",
                "status": "published",
                "meta_title": "Compare B2B Wholesale Options",
                "meta_description": "Compare lots, pricing models, and bulk procurement options on Surplus.",
                "show_in_header": False,
                "show_in_footer": False,
                "sort_order": 4,
                "content": "<h2>Compare Options</h2><p>Side-by-side comparison tool for excess stock lots and categories.</p>",
            },
            {
                "title": "Contact Us",
                "slug": "contact",
                "category": "Help",
                "status": "published",
                "meta_title": "Contact Us - Surplus Support",
                "meta_description": "Get in touch with our B2B procurement team and customer support specialists.",
                "show_in_header": True,
                "show_in_footer": True,
                "sort_order": 5,
                "content": "<h2>Get In Touch</h2><p>Contact our support team for bulk lot enquiries, seller onboarding, and corporate accounts.</p>",
            },
            {
                "title": "Frequently Asked Questions",
                "slug": "faq",
                "category": "Help",
                "status": "published",
                "meta_title": "FAQ - Surplus B2B Help Center",
                "meta_description": "Find answers to frequently asked questions about bidding, logistics, seller verification, and payments.",
                "show_in_header": True,
                "show_in_footer": True,
                "sort_order": 6,
                "content": "<h2>Frequently Asked Questions</h2><p>Find quick answers to common questions about buying and selling on Surplus.</p>",
            },
            {
                "title": "India Region",
                "slug": "india",
                "category": "Custom",
                "status": "published",
                "meta_title": "Surplus India - Regional B2B Inventory Hub",
                "meta_description": "B2B surplus liquidation and wholesale procurement marketplace serving India.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 7,
                "content": "<h2>Surplus India Regional Hub</h2><p>Connecting bulk buyers and verified sellers across India.</p>",
            },
            {
                "title": "Inventory Calculator",
                "slug": "inventory-calculator",
                "category": "Custom",
                "status": "published",
                "meta_title": "Inventory Valuation Calculator",
                "meta_description": "Calculate residual value, holding cost, and liquidation pricing for stock clearance.",
                "show_in_header": False,
                "show_in_footer": False,
                "sort_order": 8,
                "content": "<h2>Inventory Valuation & Holding Cost Calculator</h2><p>Tools to analyze overstock and aging inventory value.</p>",
            },
            {
                "title": "Privacy Policy",
                "slug": "privacy",
                "category": "Policy",
                "status": "published",
                "meta_title": "Privacy Policy - Surplus",
                "meta_description": "Learn how Surplus collects, manages, and protects customer and transactional data.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 9,
                "content": "<h2>Privacy Policy</h2><p>We implement enterprise-grade encryption and data protection policies.</p>",
            },
            {
                "title": "Qatar Region",
                "slug": "qatar",
                "category": "Custom",
                "status": "published",
                "meta_title": "Surplus Qatar - B2B Clearance Marketplace",
                "meta_description": "Excess inventory and clearance lot distribution hub in Qatar.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 10,
                "content": "<h2>Surplus Qatar Regional Hub</h2><p>Regional procurement and liquidation network for Qatar.</p>",
            },
            {
                "title": "Returns & Refund Policy",
                "slug": "returns",
                "category": "Policy",
                "status": "published",
                "meta_title": "Returns & Refund Policy - Surplus",
                "meta_description": "Details regarding return eligibility, lot inspection windows, and dispute resolution.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 11,
                "content": "<h2>Returns & Dispute Policy</h2><p>Guidelines on inspection periods, claims, and return procedures for wholesale lots.</p>",
            },
            {
                "title": "Saudi Arabia Region",
                "slug": "saudi",
                "category": "Custom",
                "status": "published",
                "meta_title": "Surplus Saudi Arabia - KSA B2B Wholesale Hub",
                "meta_description": "Wholesale surplus liquidation and excess stock marketplace across Saudi Arabia.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 12,
                "content": "<h2>Surplus KSA Regional Hub</h2><p>Wholesale trading and inventory clearance across Saudi Arabia.</p>",
            },
            {
                "title": "Terms and Conditions",
                "slug": "terms",
                "category": "Policy",
                "status": "published",
                "meta_title": "Terms & Conditions - Surplus Marketplace",
                "meta_description": "Official terms and legal conditions for surplus trading and wholesale procurement.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 13,
                "content": "<h2>Terms & Conditions</h2><p>Official terms governing platform usage, transactions, and corporate compliance.</p>",
            },
            {
                "title": "Warranty & Guarantees",
                "slug": "warranty",
                "category": "Help",
                "status": "published",
                "meta_title": "Warranty & Guarantee Coverage - Surplus",
                "meta_description": "Information on factory warranty verification, stock condition grading, and buyer protection.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 14,
                "content": "<h2>Warranty & Verification Guarantees</h2><p>Every listed batch specifies condition grading, remaining shelf life, or warranty details.</p>",
            },
            {
                "title": "UAE Region",
                "slug": "uae",
                "category": "Custom",
                "status": "published",
                "meta_title": "Surplus UAE - Emirates B2B Inventory Hub",
                "meta_description": "Excess inventory and wholesale surplus marketplace in the United Arab Emirates.",
                "show_in_header": False,
                "show_in_footer": True,
                "sort_order": 15,
                "content": "<h2>Surplus UAE Regional Hub</h2><p>B2B inventory clearance and bulk lot trade hub for the UAE.</p>",
            },
            {
                "title": "Sell With Us",
                "slug": "sell",
                "category": "Information",
                "status": "published",
                "meta_title": "Sell Excess Inventory - Surplus Seller Onboarding",
                "meta_description": "Liquidate overstock, bulk lots, and clearance inventory quickly on Surplus.",
                "show_in_header": True,
                "show_in_footer": True,
                "sort_order": 16,
                "content": "<h2>Sell Your Surplus Stock</h2><p>Reach corporate buyers globally and liquidate excess inventory fast.</p>",
            },
        ]
        for p in default_pages:
            ContentPage.objects.create(created_by=admin_user, **p)


def content_pages_view(request):
    """
    Renders the Pages management view in the Content Manager section.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    _seed_default_pages_if_empty(admin_user)

    pages = list(ContentPage.objects.select_related("created_by").all().order_by("sort_order", "-updated_at"))
    
    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "pages": pages,
        "stats": {
            "total_pages": len(pages),
            "published_pages": sum(1 for p in pages if p.status == "published"),
            "draft_pages": sum(1 for p in pages if p.status == "draft"),
            "header_pages": sum(1 for p in pages if p.show_in_header),
        },
    }

    if request.headers.get("Accept", "").find("application/json") != -1:
        return Response({
            "pages": ContentPageSerializer(pages, many=True).data,
            "stats": context["stats"],
        })

    return render(request, "content_pages.html", context)


def content_page_editor_view(request, page_id=None):
    """
    Renders the dedicated Create / Edit Page screen.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    page = None
    components_json = "[]"
    if page_id:
        try:
            page = ContentPage.objects.get(id=page_id)
            import json
            components_json = json.dumps(page.components or [])
        except ContentPage.DoesNotExist:
            return redirect("content_pages_view")

    import json

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "page": page,
        "components_json": components_json,
        "available_components_json": "[]",
        "is_edit": page is not None,
    }
    return render(request, "content_page_form.html", context)


@api_view(["GET", "POST", "PUT", "DELETE"])
def content_pages_api(request, page_id=None):
    """
    REST API for Content Page CRUD operations.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response(
            {"success": False, "message": "Unauthorized admin session."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    # 1. GET (List all or single page)
    if request.method == "GET":
        if page_id:
            try:
                page = ContentPage.objects.get(id=page_id)
                return Response({"success": True, "page": ContentPageSerializer(page).data})
            except ContentPage.DoesNotExist:
                return Response({"success": False, "message": "Page not found."}, status=status.HTTP_404_NOT_FOUND)
        
        category = request.GET.get("category")
        status_filter = request.GET.get("status")
        search = request.GET.get("search", "").strip()

        qs = ContentPage.objects.select_related("created_by").all()
        if category:
            qs = qs.filter(category=category)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if search:
            qs = qs.filter(title__icontains=search) | qs.filter(slug__icontains=search)

        return Response({"success": True, "pages": ContentPageSerializer(qs, many=True).data})

    # 2. POST (Create new page)
    elif request.method == "POST":
        data = request.data.copy()
        title = data.get("title", "").strip()
        slug = data.get("slug", "").strip()

        if not title:
            return Response({"success": False, "message": "Page title is required."}, status=status.HTTP_400_BAD_REQUEST)

        if not slug:
            import re
            slug = re.sub(r"[^\w\s-]", "", title.lower())
            slug = re.sub(r"[-\s]+", "-", slug).strip("-")
            data["slug"] = slug

        # Ensure slug uniqueness
        original_slug = data["slug"]
        counter = 1
        while ContentPage.objects.filter(slug=data["slug"]).exists():
            data["slug"] = f"{original_slug}-{counter}"
            counter += 1

        serializer = ContentPageSerializer(data=data)
        if serializer.is_valid():
            page = serializer.save(created_by=admin_user)
            return Response(
                {"success": True, "message": "Page created successfully.", "page": ContentPageSerializer(page).data},
                status=status.HTTP_201_CREATED,
            )
        return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    # 3. PUT (Update page)
    elif request.method == "PUT":
        if not page_id:
            return Response({"success": False, "message": "Page ID is required for update."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            page = ContentPage.objects.get(id=page_id)
        except ContentPage.DoesNotExist:
            return Response({"success": False, "message": "Page not found."}, status=status.HTTP_404_NOT_FOUND)

        data = request.data.copy()
        serializer = ContentPageSerializer(page, data=data, partial=True)
        if serializer.is_valid():
            updated_page = serializer.save()
            return Response(
                {"success": True, "message": "Page updated successfully.", "page": ContentPageSerializer(updated_page).data},
                status=status.HTTP_200_OK,
            )
        return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    # 4. DELETE (Remove page)
    elif request.method == "DELETE":
        if not page_id:
            return Response({"success": False, "message": "Page ID is required for deletion."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            page = ContentPage.objects.get(id=page_id)
            page.delete()
            return Response({"success": True, "message": "Page deleted successfully."}, status=status.HTTP_200_OK)
        except ContentPage.DoesNotExist:
            return Response({"success": False, "message": "Page not found."}, status=status.HTTP_404_NOT_FOUND)


def _seed_sample_blogs_if_empty():
    from django.core.cache import cache
    if cache.get("blogs_already_seeded_v2"):
        return

    from .models import BlogPost
    if BlogPost.objects.exists():
        cache.set("blogs_already_seeded_v2", True, timeout=86400 * 7)
        return

    import json
    from django.conf import settings

    sample_dir = settings.BASE_DIR / "sample-blog"
    json_file = sample_dir / "blogs.json"
    if not json_file.exists():
        json_file = sample_dir / "all_blogs.json"

    if json_file.exists():
        try:
            with open(json_file, "r", encoding="utf-8") as f:
                blogs_data = json.load(f)
                if isinstance(blogs_data, list):
                    objs = []
                    for item in blogs_data:
                        title = item.get("title", "Untitled Blog")
                        raw_slug = item.get("slug") or f"blog-{item.get('id', 1)}"
                        slug = raw_slug.strip().lower()
                        blog_code = item.get("blog_code") or f"BLOG-{item.get('id', 1):06d}"
                        content = item.get("content") or ""
                        excerpt = item.get("excerpt") or ""
                        author = item.get("author") or "Admin"
                        category_name = item.get("category_name") or item.get("category") or "General"
                        img_raw = item.get("image") or item.get("featured_image_url") or ""
                        if img_raw:
                            if img_raw.startswith("http://") or img_raw.startswith("https://") or img_raw.startswith("/"):
                                img = img_raw
                            else:
                                img = f"/media/{img_raw}"
                        else:
                            img = ""

                        meta_t = item.get("meta_tags") or item.get("meta_title") or title
                        meta_d = item.get("meta_description") or ""
                        read_t = int(item.get("read_time") or 3)
                        total_r = int(item.get("total_reads") or 0)
                        is_pub = item.get("is_published", True)
                        is_active = not item.get("is_del", False)

                        objs.append(BlogPost(
                            title=title,
                            slug=slug,
                            blog_code=blog_code,
                            author=author,
                            category_name=category_name,
                            excerpt=excerpt,
                            content=content,
                            featured_image_url=img,
                            meta_title=meta_t[:255],
                            meta_description=meta_d,
                            read_time=read_t,
                            total_reads=total_r,
                            status="published" if is_pub else "draft",
                            is_active=is_active
                        ))
                    BlogPost.objects.bulk_create(objs, ignore_conflicts=True)
                    cache.set("blogs_already_seeded_v2", True, timeout=86400 * 7)
        except Exception as e:
            print(f"Error seeding blogs: {e}")


def content_blogs_view(request):
    """
    Renders the Blogs management list view in Content Manager section.
    Consolidated query execution with caching for high performance.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    _seed_sample_blogs_if_empty()

    from .models import BlogPost
    from django.db.models import Q, Count, Sum
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    search_query = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "all").lower()
    category_filter = request.GET.get("category", "all")
    page_num = request.GET.get("page", 1)

    blogs_qs = BlogPost.objects.all().order_by("-created_at")

    # Consolidated stats query cached for 30s
    stats_cache_key = "admin_content_blogs_stats_v2"
    stats_data = cache.get(stats_cache_key)
    if stats_data is None:
        aggs = BlogPost.objects.aggregate(
            total=Count("id"),
            published=Count("id", filter=Q(status="published")),
            draft=Count("id", filter=Q(status="draft")),
            total_reads=Sum("total_reads"),
        )
        stats_data = {
            "total_blogs": aggs["total"] or 0,
            "published_blogs": aggs["published"] or 0,
            "draft_blogs": aggs["draft"] or 0,
            "total_reads": aggs["total_reads"] or 0,
        }
        cache.set(stats_cache_key, stats_data, timeout=30)

    if status_filter in ("published", "draft"):
        blogs_qs = blogs_qs.filter(status=status_filter)

    if category_filter != "all" and category_filter.strip():
        blogs_qs = blogs_qs.filter(category_name__iexact=category_filter.strip())

    if search_query:
        blogs_qs = blogs_qs.filter(
            Q(title__icontains=search_query) | Q(slug__icontains=search_query) | Q(blog_code__icontains=search_query) | Q(author__icontains=search_query)
        )

    # Categories list cached for 60s
    categories_cache_key = "admin_content_blog_categories_v2"
    categories_list = cache.get(categories_cache_key)
    if categories_list is None:
        categories_list = list(BlogPost.objects.exclude(category_name="").values_list("category_name", flat=True).distinct())
        cache.set(categories_cache_key, categories_list, timeout=60)

    paginator = Paginator(blogs_qs, 10)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "blogs": page_obj,
        "page_obj": page_obj,
        "search_query": search_query,
        "status_filter": status_filter,
        "category_filter": category_filter,
        "categories_list": categories_list,
        "stats": stats_data,
    }
    return render(request, "content_blogs.html", context)


def content_blog_editor_view(request, blog_id=None):
    """
    Renders the Create / Edit Blog Post form.
    Also handles standard form POST submissions seamlessly.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import BlogPost
    from django.utils.text import slugify
    import secrets

    blog = None
    if blog_id:
        blog = BlogPost.objects.filter(id=blog_id).first()
        if not blog:
            return redirect("content_blogs_view")
    else:
        blog = BlogPost()

    if request.method == "POST":
        title = str(request.POST.get("title") or "").strip()
        if not title:
            context = {
                "admin": admin_user,
                "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
                "blog": blog,
                "is_edit": blog.id is not None,
                "error_message": "Title is required.",
            }
            return render(request, "content_blog_form.html", context)

        slug = str(request.POST.get("slug") or "").strip() or slugify(title)
        blog_code = str(request.POST.get("blog_code") or "").strip() or f"BLOG-{secrets.SystemRandom().randint(100000, 999999)}"

        if blog.id:
            duplicate = BlogPost.objects.filter(slug=slug).exclude(id=blog.id).first()
            if duplicate:
                slug = f"{slug}-{blog.id}"
        else:
            duplicate = BlogPost.objects.filter(slug=slug).first()
            if duplicate:
                slug = f"{slug}-{secrets.SystemRandom().randint(100, 999)}"

        blog.title = title
        blog.slug = slug
        blog.blog_code = blog_code
        blog.author = str(request.POST.get("author") or "Admin").strip()
        _save_blog_author_details(blog, request.POST, request.FILES)
        blog.category_name = str(request.POST.get("category_name") or "General").strip()
        blog.excerpt = str(request.POST.get("excerpt") or "").strip()
        blog.content = str(request.POST.get("content") or "").strip()
        blog.featured_image_url = str(request.POST.get("featured_image_url") or "").strip()

        # SEO Fields
        blog.focus_keyphrase = str(request.POST.get("focus_keyphrase") or "").strip()
        blog.meta_title = str(request.POST.get("meta_title") or "").strip()
        blog.meta_description = str(request.POST.get("meta_description") or "").strip()
        blog.meta_keywords = str(request.POST.get("meta_keywords") or "").strip()
        blog.canonical_url = str(request.POST.get("canonical_url") or "").strip()
        blog.robots_index = str(request.POST.get("robots_index") or "index").strip() or "index"
        blog.robots_follow = str(request.POST.get("robots_follow") or "follow").strip() or "follow"
        blog.robots_advanced = str(request.POST.get("robots_advanced") or "").strip()
        blog.og_title = str(request.POST.get("og_title") or "").strip()
        blog.og_description = str(request.POST.get("og_description") or "").strip()
        blog.og_image = str(request.POST.get("og_image") or "").strip()
        blog.twitter_title = str(request.POST.get("twitter_title") or "").strip()
        blog.twitter_description = str(request.POST.get("twitter_description") or "").strip()
        blog.twitter_image = str(request.POST.get("twitter_image") or "").strip()
        blog.schema_type = str(request.POST.get("schema_type") or "BlogPosting").strip() or "BlogPosting"
        blog.structured_data = str(request.POST.get("structured_data") or "").strip()

        try:
            blog.read_time = int(request.POST.get("read_time") or 3)
        except (ValueError, TypeError):
            blog.read_time = 3

        blog.status = str(request.POST.get("status") or "published").strip().lower()
        blog.is_active = (blog.status == "published")

        if str(request.POST.get("clear_image") or "").lower() in ("true", "1", "yes"):
            if blog.image:
                try:
                    blog.image.delete(save=False)
                except Exception:
                    pass
            blog.image = None
            blog.featured_image_url = ""

        if str(request.POST.get("clear_newsletter_image") or "").lower() in ("true", "1", "yes"):
            if blog.newsletter_image:
                try:
                    blog.newsletter_image.delete(save=False)
                except Exception:
                    pass
            blog.newsletter_image = None

        if "image" in request.FILES:
            blog.image = request.FILES["image"]
            blog.save()
            if hasattr(blog.image, "url") and blog.image.url:
                blog.featured_image_url = blog.image.url
                blog.save(update_fields=["featured_image_url"])
                _sync_blog_image_to_frontends(blog.image.name)

        if "newsletter_image" in request.FILES:
            blog.newsletter_image = request.FILES["newsletter_image"]
            blog.save()
            _sync_blog_image_to_frontends(blog.newsletter_image.name)

        blog.save()
        _sync_author_details_to_matching_posts(blog, request.POST)

        return redirect("content_blogs_view")

    existing_authors = sorted({
        a.strip()
        for a in BlogPost.objects.exclude(author="").values_list("author", flat=True).distinct()
        if a and a.strip() and not a.strip().lower().startswith("guest_")
    })
    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "blog": blog or BlogPost(),
        "is_edit": blog.id is not None if blog else False,
        "existing_authors": existing_authors,
    }
    return render(request, "content_blog_form.html", context)


def _save_blog_author_details(blog, data, files):
    """Saves dynamic author metadata onto BlogPost and optionally syncs across all posts by the same author."""
    blog.author_role = str(data.get("author_role") or "").strip()
    blog.author_bio = str(data.get("author_bio") or "").strip()
    blog.author_avatar_url = str(data.get("author_avatar_url") or "").strip()
    blog.author_linkedin = str(data.get("author_linkedin") or "").strip()
    blog.author_facebook = str(data.get("author_facebook") or "").strip()
    blog.author_instagram = str(data.get("author_instagram") or "").strip()
    blog.author_twitter = str(data.get("author_twitter") or "").strip()
    blog.author_youtube = str(data.get("author_youtube") or "").strip()
    blog.author_website = str(data.get("author_website") or "").strip()

    if str(data.get("clear_author_image") or "").lower() in ("true", "1", "yes"):
        if blog.author_image:
            try:
                blog.author_image.delete(save=False)
            except Exception:
                pass
        blog.author_image = None
        blog.author_avatar_url = ""

    if files and "author_image" in files:
        blog.author_image = files["author_image"]
        blog.save()
        if hasattr(blog.author_image, "url") and blog.author_image.url:
            blog.author_avatar_url = blog.author_image.url
            blog.save(update_fields=["author_avatar_url"])
            _sync_blog_image_to_frontends(blog.author_image.name)


def _sync_author_details_to_matching_posts(blog, data):
    """If admin ticks apply_author_to_all, propagate author profile fields to all posts with the same author name."""
    if str(data.get("apply_author_to_all") or "").lower() not in ("true", "1", "yes"):
        return
    if not blog.author or not blog.author.strip():
        return
    from .models import BlogPost
    BlogPost.objects.filter(author__iexact=blog.author.strip()).exclude(id=blog.id).update(
        author_role=blog.author_role,
        author_bio=blog.author_bio,
        author_avatar_url=blog.author_avatar_url,
        author_linkedin=blog.author_linkedin,
        author_facebook=blog.author_facebook,
        author_instagram=blog.author_instagram,
        author_twitter=blog.author_twitter,
        author_youtube=blog.author_youtube,
        author_website=blog.author_website,
    )


def _sync_blog_image_to_frontends(file_rel_or_abs):
    """
    Syncs uploaded blog images from MEDIA_ROOT to frontend public directories
    so local dev servers (surplus-frontend and SurplusReact) serve them immediately.
    """
    import shutil
    try:
        if not file_rel_or_abs:
            return
        clean_rel = str(file_rel_or_abs).lstrip("/")
        if clean_rel.startswith("media/"):
            clean_rel = clean_rel[6:]
        src_path = os.path.join(settings.MEDIA_ROOT, clean_rel)
        if not os.path.exists(src_path):
            return
        filename = os.path.basename(src_path)
        for front_dir in [
            r"d:\CORALBEES\surplus-frontend\public\media\blog_images",
            r"d:\CORALBEES\SurplusReact\public\media\blog_images",
        ]:
            if os.path.exists(os.path.dirname(front_dir)):
                os.makedirs(front_dir, exist_ok=True)
                dest = os.path.join(front_dir, filename)
                shutil.copy2(src_path, dest)
    except Exception:
        pass


@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([AllowAny])
def content_blogs_api(request, blog_id=None):
    """
    REST API for Blog Post CRUD operations.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response(
            {"success": False, "message": "Unauthorized admin session."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    from .models import BlogPost
    from django.utils.text import slugify
    import secrets

    if request.method == "DELETE":
        target_id = blog_id or request.data.get("id")
        if not target_id:
            return Response({"success": False, "message": "Blog ID is required."}, status=status.HTTP_400_BAD_REQUEST)
        blog = BlogPost.objects.filter(id=target_id).first()
        if not blog:
            return Response({"success": False, "message": "Blog post not found."}, status=status.HTTP_404_NOT_FOUND)
        blog.delete()
        return Response({"success": True, "message": "Blog post deleted successfully."})

    if request.method in ("POST", "PUT"):
        payload = request.data
        title = str(payload.get("title") or "").strip()
        if not title:
            return Response({"success": False, "message": "Title is required."}, status=status.HTTP_400_BAD_REQUEST)

        slug = str(payload.get("slug") or "").strip() or slugify(title)
        blog_code = str(payload.get("blog_code") or "").strip() or f"BLOG-{secrets.SystemRandom().randint(100000, 999999)}"

        if blog_id:
            blog = BlogPost.objects.filter(id=blog_id).first()
            if not blog:
                return Response({"success": False, "message": f"Blog post #{blog_id} not found."}, status=status.HTTP_404_NOT_FOUND)
            duplicate = BlogPost.objects.filter(slug=slug).exclude(id=blog.id).first()
            if duplicate:
                slug = f"{slug}-{blog.id}"
        else:
            duplicate = BlogPost.objects.filter(slug=slug).first()
            if duplicate:
                slug = f"{slug}-{secrets.SystemRandom().randint(100, 999)}"
            blog = BlogPost()

        blog.title = title
        blog.slug = slug
        blog.blog_code = blog_code
        blog.author = str(payload.get("author") or "Admin").strip()
        _save_blog_author_details(blog, payload, request.FILES)
        blog.category_name = str(payload.get("category_name") or "General").strip()
        blog.excerpt = str(payload.get("excerpt") or "").strip()
        blog.content = str(payload.get("content") or "").strip()
        blog.featured_image_url = str(payload.get("featured_image_url") or "").strip()

        # Yoast SEO & Meta Tags
        blog.focus_keyphrase = str(payload.get("focus_keyphrase") or "").strip()
        blog.meta_title = str(payload.get("meta_title") or "").strip()
        blog.meta_description = str(payload.get("meta_description") or "").strip()
        blog.meta_keywords = str(payload.get("meta_keywords") or "").strip()
        blog.canonical_url = str(payload.get("canonical_url") or "").strip()
        blog.robots_index = str(payload.get("robots_index") or "index").strip() or "index"
        blog.robots_follow = str(payload.get("robots_follow") or "follow").strip() or "follow"
        blog.robots_advanced = str(payload.get("robots_advanced") or "").strip()
        blog.og_title = str(payload.get("og_title") or "").strip()
        blog.og_description = str(payload.get("og_description") or "").strip()
        blog.og_image = str(payload.get("og_image") or "").strip()
        blog.twitter_title = str(payload.get("twitter_title") or "").strip()
        blog.twitter_description = str(payload.get("twitter_description") or "").strip()
        blog.twitter_image = str(payload.get("twitter_image") or "").strip()
        blog.schema_type = str(payload.get("schema_type") or "BlogPosting").strip() or "BlogPosting"
        blog.structured_data = str(payload.get("structured_data") or "").strip()

        try:
            blog.read_time = int(payload.get("read_time") or 3)
        except (ValueError, TypeError):
            blog.read_time = 3

        blog.status = str(payload.get("status") or "published").strip().lower()
        blog.is_active = (blog.status == "published")

        # Handle clear_image request
        if str(payload.get("clear_image", "")).lower() in ("true", "1", "yes"):
            if blog.image:
                try:
                    blog.image.delete(save=False)
                except Exception:
                    pass
            blog.image = None
            blog.featured_image_url = ""

        if str(payload.get("clear_newsletter_image", "")).lower() in ("true", "1", "yes"):
            if blog.newsletter_image:
                try:
                    blog.newsletter_image.delete(save=False)
                except Exception:
                    pass
            blog.newsletter_image = None

        try:
            # Handle uploaded image file
            if "image" in request.FILES:
                blog.image = request.FILES["image"]
                blog.save()
                if hasattr(blog.image, "url") and blog.image.url:
                    blog.featured_image_url = blog.image.url
                    blog.save(update_fields=["featured_image_url"])
                    _sync_blog_image_to_frontends(blog.image.name)
            else:
                featured_url = str(payload.get("featured_image_url") or "").strip()
                if featured_url:
                    blog.featured_image_url = featured_url

            if "newsletter_image" in request.FILES:
                blog.newsletter_image = request.FILES["newsletter_image"]
                blog.save()
                _sync_blog_image_to_frontends(blog.newsletter_image.name)

            blog.save()
            _sync_author_details_to_matching_posts(blog, payload)
        except Exception as save_err:
            return Response({
                "success": False,
                "message": f"Database error saving blog post: {str(save_err)}"
            }, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "success": True,
            "message": "Blog post saved successfully.",
            "blog_id": blog.id,
            "slug": blog.slug,
            "redirect_url": "/admin/content/blogs/"
        }, status=status.HTTP_200_OK)

    return Response({"success": True, "message": "Blog API online."})



@api_view(["POST"])
@permission_classes([AllowAny])
def blog_upload_image_api(request):
    """
    Dedicated API to instantly upload a blog image file and return its URL.
    Used for instant dropzone uploads and Quill editor image attachments.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    if "image" not in request.FILES:
        return Response({"success": False, "message": "No image file provided."}, status=status.HTTP_400_BAD_REQUEST)

    image_file = request.FILES["image"]
    from django.core.files.storage import default_storage
    from django.utils.text import slugify
    import secrets

    base_name, ext = os.path.splitext(image_file.name)
    ext = ext.lower() or ".jpg"
    safe_slug = slugify(base_name)[:40] or "image"
    safe_name = f"blog_{safe_slug}_{secrets.token_hex(4)}{ext}"

    saved_path = default_storage.save(f"blog_images/{safe_name}", image_file)
    file_url = default_storage.url(saved_path)
    _sync_blog_image_to_frontends(saved_path)

    return Response({
        "success": True,
        "message": "Image uploaded successfully.",
        "url": file_url,
        "filename": safe_name
    }, status=status.HTTP_201_CREATED)


# =============================================================
# ENQUIRIES: SELLER & LOT INQUIRIES MANAGEMENT VIEWS
# =============================================================

def _resolve_selected_vendor(request):
    """Resolves optional ?user_id=<id> query filter into a VendorDetails instance (or None)."""
    raw_uid = (request.GET.get("user_id") or "").strip()
    if raw_uid.isdigit():
        from .models import VendorDetails
        return VendorDetails.objects.filter(id=int(raw_uid)).first()
    return None


def seller_enquiries_view(request, status_filter=None):
    """
    Renders the Seller Product Enquiries dashboard table.
    Filters: all, pending, approved, declined.
    Includes pagination (50 products per page) for optimal performance.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import Product, MainCategory
    from django.db.models import Q, Count
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    
    current_status = status_filter or request.GET.get("status", "all").lower()
    search = request.GET.get("search", "").strip()
    date_filter = request.GET.get("date_filter", "all")
    category_filter = request.GET.get("category", "").strip()
    country_filter = request.GET.get("country", "").strip()
    page_num = request.GET.get("page", 1)

    # Categories list: cached for 15 minutes to eliminate full-table scan on every page request
    all_categories = cache.get("seller_enquiry_categories")
    if all_categories is None:
        mc_names = list(MainCategory.objects.filter(is_active=True).values_list("name", flat=True).distinct())
        prod_cats = list(Product.objects.filter(category__isnull=False).values_list("category__name", flat=True).distinct())
        all_categories = sorted(list(set(mc_names) | set(prod_cats)))
        cache.set("seller_enquiry_categories", all_categories, timeout=900)

    ALL_COUNTRIES = [
        "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda", "Argentina", "Armenia", "Australia",
        "Austria", "Azerbaijan", "Bahamas", "Bahrain", "Bangladesh", "Barbados", "Belarus", "Belgium", "Belize", "Benin",
        "Bhutan", "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria", "Burkina Faso", "Burundi",
        "Cabo Verde", "Cambodia", "Cameroon", "Canada", "Central African Republic", "Chad", "Chile", "China", "Colombia",
        "Comoros", "Congo", "Costa Rica", "Croatia", "Cuba", "Cyprus", "Czech Republic", "Denmark", "Djibouti", "Dominica",
        "Dominican Republic", "Ecuador", "Egypt", "El Salvador", "Equatorial Guinea", "Eritrea", "Estonia", "Eswatini",
        "Ethiopia", "Fiji", "Finland", "France", "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Greece", "Grenada",
        "Guatemala", "Guinea", "Guinea-Bissau", "Guyana", "Haiti", "Honduras", "Hungary", "Iceland", "India", "Indonesia",
        "Iran", "Iraq", "Ireland", "Israel", "Italy", "Jamaica", "Japan", "Jordan", "Kazakhstan", "Kenya", "Kiribati",
        "Kuwait", "Kyrgyzstan", "Laos", "Latvia", "Lebanon", "Lesotho", "Liberia", "Libya", "Liechtenstein", "Lithuania",
        "Luxembourg", "Madagascar", "Malawi", "Malaysia", "Maldives", "Mali", "Malta", "Marshall Islands", "Mauritania",
        "Mauritius", "Mexico", "Micronesia", "Moldova", "Monaco", "Mongolia", "Montenegro", "Morocco", "Mozambique",
        "Myanmar", "Namibia", "Nauru", "Nepal", "Netherlands", "New Zealand", "Nicaragua", "Niger", "Nigeria",
        "North Korea", "North Macedonia", "Norway", "Oman", "Pakistan", "Palau", "Palestine", "Panama", "Papua New Guinea",
        "Paraguay", "Peru", "Philippines", "Poland", "Portugal", "Qatar", "Romania", "Russia", "Rwanda", "Saint Kitts and Nevis",
        "Saint Lucia", "Saint Vincent and the Grenadines", "Samoa", "San Marino", "Sao Tome and Principe", "Saudi Arabia",
        "Senegal", "Serbia", "Seychelles", "Sierra Leone", "Singapore", "Slovakia", "Slovenia", "Solomon Islands", "Somalia",
        "South Africa", "South Korea", "South Sudan", "Spain", "Sri Lanka", "Sudan", "Suriname", "Sweden", "Switzerland",
        "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand", "Timor-Leste", "Togo", "Tonga", "Trinidad and Tobago",
        "Tunisia", "Turkey", "Turkmenistan", "Tuvalu", "Uganda", "Ukraine", "United Arab Emirates", "United Kingdom",
        "United States", "Uruguay", "Uzbekistan", "Vanuatu", "Vatican City", "Venezuela", "Vietnam", "Yemen", "Zambia", "Zimbabwe"
    ]

    qs = Product.objects.all().select_related("admin", "vendor", "category", "subcategory").defer(
        "description", "reason_to_sell", "warranty_attachment", "third_party_documents"
    ).order_by("-created_at")

    selected_user = _resolve_selected_vendor(request)
    if selected_user:
        qs = qs.filter(vendor_id=selected_user.id)

    if date_filter == "today":
        qs = qs.filter(created_at__date=timezone.now().date())
    elif date_filter == "7days":
        qs = qs.filter(created_at__gte=timezone.now() - timezone.timedelta(days=7))
    elif date_filter == "30days":
        qs = qs.filter(created_at__gte=timezone.now() - timezone.timedelta(days=30))

    if category_filter and category_filter != "all":
        qs = qs.filter(
            Q(category__name__iexact=category_filter) |
            Q(category__name__icontains=category_filter) |
            Q(subcategory__name__icontains=category_filter)
        )

    if country_filter and country_filter != "all":
        qs = qs.filter(
            Q(inventory_country__iexact=country_filter) |
            Q(inventory_location__icontains=country_filter) |
            Q(inventory_country__icontains=country_filter) |
            Q(manufacturing_country__iexact=country_filter) |
            Q(vendor__business_location__icontains=country_filter)
        )
    
    # Consolidated Status Counts (cached for 60s to prevent full table aggregate on every pagination/filter)
    counts_data = cache.get("seller_enquiry_counts")
    if not counts_data:
        counts_data = Product.objects.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(enquiry_status__iexact="pending")),
            approved=Count("id", filter=Q(enquiry_status__iexact="approved")),
            declined=Count("id", filter=Q(enquiry_status__iexact="declined")),
            correction=Count("id", filter=Q(enquiry_status__in=["CORRECTION_NEEDED", "correction_needed", "needs_correction", "correction"])),
        )
        cache.set("seller_enquiry_counts", counts_data, timeout=300)
    total_count = counts_data.get("total") or 0
    pending_count = counts_data.get("pending") or 0
    approved_count = counts_data.get("approved") or 0
    declined_count = counts_data.get("declined") or 0
    correction_count = counts_data.get("correction") or 0

    if current_status in ("pending", "approved", "declined"):
        qs = qs.filter(enquiry_status__iexact=current_status)
    elif current_status in ("correction", "correction_needed", "needs_correction"):
        qs = qs.filter(enquiry_status__in=["CORRECTION_NEEDED", "correction_needed", "needs_correction", "correction"])

    if search:
        search_filter = (
            Q(product_id__icontains=search) |
            Q(product_code__icontains=search) |
            Q(model_no__icontains=search) |
            Q(product_name__icontains=search) |
            Q(brand_name__icontains=search) |
            Q(vendor__email__icontains=search) |
            Q(vendor__username__icontains=search) |
            Q(vendor__full_name__icontains=search) |
            Q(vendor__company_name__icontains=search) |
            Q(admin__email__icontains=search) |
            Q(admin__username__icontains=search)
        )
        if search.upper().startswith("USR-"):
            try:
                vid = int(search[4:].strip())
                search_filter |= Q(vendor__id=vid)
            except ValueError:
                pass
        qs = qs.filter(search_filter)

    paginator = Paginator(qs, 50)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "enquiries": page_obj,
        "page_obj": page_obj,
        "current_status": current_status,
        "search": search,
        "date_filter": date_filter,
        "category_filter": category_filter,
        "country_filter": country_filter,
        "categories": all_categories,
        "countries": ALL_COUNTRIES,
        "selected_user": selected_user,
        "counts": {
            "total": total_count,
            "pending": pending_count,
            "approved": approved_count,
            "declined": declined_count,
            "correction": correction_count,
        }
    }
    return render(request, "seller_enquiries.html", context)


def lot_enquiries_view(request, status_filter=None):
    """
    Renders the Lot Batch Enquiries (.xlsx / .csv) dashboard table.
    Filters: all, pending, approved, declined, category, country, search, date_filter.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import Lot, MainCategory
    from django.db.models import Q, Count
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    
    current_status = status_filter or request.GET.get("status", "all").lower()
    search = request.GET.get("search", "").strip()
    date_filter = request.GET.get("date_filter", "all")
    category_filter = request.GET.get("category", "").strip()
    country_filter = request.GET.get("country", "").strip()
    page_num = request.GET.get("page", 1)

    # Categories list: cached for 15 minutes to eliminate full-table scan on every page request
    all_categories = cache.get("lot_enquiry_categories")
    if all_categories is None:
        mc_names = list(MainCategory.objects.filter(is_active=True).values_list("name", flat=True).distinct())
        assigned_cats = set()
        for raw_alloc in Lot.objects.exclude(category_allocations=[]).values_list("category_allocations", flat=True):
            if isinstance(raw_alloc, list):
                for c in raw_alloc:
                    if isinstance(c, dict) and c.get("category_name"):
                        assigned_cats.add(c["category_name"].strip())
        all_categories = sorted(list(set(mc_names) | assigned_cats))
        cache.set("lot_enquiry_categories", all_categories, timeout=900)

    ALL_COUNTRIES = [
        "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda", "Argentina", "Armenia", "Australia",
        "Austria", "Azerbaijan", "Bahamas", "Bahrain", "Bangladesh", "Barbados", "Belarus", "Belgium", "Belize", "Benin",
        "Bhutan", "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria", "Burkina Faso", "Burundi",
        "Cabo Verde", "Cambodia", "Cameroon", "Canada", "Central African Republic", "Chad", "Chile", "China", "Colombia",
        "Comoros", "Congo", "Costa Rica", "Croatia", "Cuba", "Cyprus", "Czech Republic", "Denmark", "Djibouti", "Dominica",
        "Dominican Republic", "Ecuador", "Egypt", "El Salvador", "Equatorial Guinea", "Eritrea", "Estonia", "Eswatini",
        "Ethiopia", "Fiji", "Finland", "France", "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Greece", "Grenada",
        "Guatemala", "Guinea", "Guinea-Bissau", "Guyana", "Haiti", "Honduras", "Hungary", "Iceland", "India", "Indonesia",
        "Iran", "Iraq", "Ireland", "Israel", "Italy", "Jamaica", "Japan", "Jordan", "Kazakhstan", "Kenya", "Kiribati",
        "Kuwait", "Kyrgyzstan", "Laos", "Latvia", "Lebanon", "Lesotho", "Liberia", "Libya", "Liechtenstein", "Lithuania",
        "Luxembourg", "Madagascar", "Malawi", "Malaysia", "Maldives", "Mali", "Malta", "Marshall Islands", "Mauritania",
        "Mauritius", "Mexico", "Micronesia", "Moldova", "Monaco", "Mongolia", "Montenegro", "Morocco", "Mozambique",
        "Myanmar", "Namibia", "Nauru", "Nepal", "Netherlands", "New Zealand", "Nicaragua", "Niger", "Nigeria",
        "North Korea", "North Macedonia", "Norway", "Oman", "Pakistan", "Palau", "Palestine", "Panama", "Papua New Guinea",
        "Paraguay", "Peru", "Philippines", "Poland", "Portugal", "Qatar", "Romania", "Russia", "Rwanda", "Saint Kitts and Nevis",
        "Saint Lucia", "Saint Vincent and the Grenadines", "Samoa", "San Marino", "Sao Tome and Principe", "Saudi Arabia",
        "Senegal", "Serbia", "Seychelles", "Sierra Leone", "Singapore", "Slovakia", "Slovenia", "Solomon Islands", "Somalia",
        "South Africa", "South Korea", "South Sudan", "Spain", "Sri Lanka", "Sudan", "Suriname", "Sweden", "Switzerland",
        "Syria", "Taiwan", "Tajikistan", "Tanzania", "Thailand", "Timor-Leste", "Togo", "Tonga", "Trinidad and Tobago",
        "Tunisia", "Turkey", "Turkmenistan", "Tuvalu", "Uganda", "Ukraine", "United Arab Emirates", "United Kingdom",
        "United States", "Uruguay", "Uzbekistan", "Vanuatu", "Vatican City", "Venezuela", "Vietnam", "Yemen", "Zambia", "Zimbabwe"
    ]

    # Critical optimization: defer raw_data and large manifests/images (prevents downloading 40MB of raw spreadsheets per page)
    qs = Lot.objects.all().select_related("vendor", "admin").defer(
        "raw_data", "warehouse_images", "third_party_documents", "description", "key_brands_included", "excluded_export_countries"
    ).order_by("-created_at")

    selected_user = _resolve_selected_vendor(request)
    if selected_user:
        qs = qs.filter(vendor_id=selected_user.id)

    if date_filter == "today":
        qs = qs.filter(created_at__date=timezone.now().date())
    elif date_filter == "7days":
        qs = qs.filter(created_at__gte=timezone.now() - timezone.timedelta(days=7))
    elif date_filter == "30days":
        qs = qs.filter(created_at__gte=timezone.now() - timezone.timedelta(days=30))

    if category_filter and category_filter != "all":
        qs = qs.filter(
            Q(category_allocations__icontains=category_filter) |
            Q(raw_data__icontains=category_filter)
        )

    if country_filter and country_filter != "all":
        qs = qs.filter(
            Q(inventory_country__iexact=country_filter) |
            Q(inventory_location__icontains=country_filter) |
            Q(inventory_country__icontains=country_filter)
        )

    # Consolidated Status Counts (cached for 60s)
    lot_counts_data = cache.get("lot_enquiry_counts")
    if not lot_counts_data:
        lot_counts_data = Lot.objects.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(enquiry_status__iexact="pending")),
            approved=Count("id", filter=Q(enquiry_status__iexact="approved")),
            declined=Count("id", filter=Q(enquiry_status__iexact="declined")),
            correction=Count("id", filter=Q(enquiry_status__in=["correction_needed", "needs_correction", "correction", "CORRECTION_NEEDED"])),
        )
        cache.set("lot_enquiry_counts", lot_counts_data, timeout=300)
    total_count = lot_counts_data.get("total") or 0
    pending_count = lot_counts_data.get("pending") or 0
    approved_count = lot_counts_data.get("approved") or 0
    declined_count = lot_counts_data.get("declined") or 0
    correction_count = lot_counts_data.get("correction") or 0

    if current_status in ("pending", "approved", "declined"):
        qs = qs.filter(enquiry_status=current_status)
    elif current_status in ("correction", "correction_needed", "needs_correction"):
        qs = qs.filter(enquiry_status__in=["correction_needed", "needs_correction", "correction", "CORRECTION_NEEDED"])

    if search:
        qs = qs.filter(Q(lot_number__icontains=search) | Q(title__icontains=search))

    paginator = Paginator(qs, 50)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "enquiries": page_obj,
        "page_obj": page_obj,
        "current_status": current_status,
        "search": search,
        "date_filter": date_filter,
        "category_filter": category_filter,
        "country_filter": country_filter,
        "categories": all_categories,
        "countries": ALL_COUNTRIES,
        "selected_user": selected_user,
        "counts": {
            "total": total_count,
            "pending": pending_count,
            "approved": approved_count,
            "declined": declined_count,
            "correction": correction_count,
        }
    }
    return render(request, "lot_enquiries.html", context)


@api_view(["POST", "PUT", "DELETE"])
@permission_classes([AllowAny])
def seller_enquiry_status_api(request, enquiry_id):
    """
    Admin API to update status (pending, approved, declined) or delete a SellerProductEnquiry.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated:
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Product
    try:
        enquiry = Product.objects.get(id=enquiry_id)
    except Product.DoesNotExist:
        return Response({"success": False, "message": "Product enquiry not found."}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        enquiry.delete()
        cache.delete("seller_enquiry_counts")
        return Response({"success": True, "message": "Product deleted successfully."})

    has_explicit_active = ("active_status" in request.data or "is_active" in request.data)

    target_status = enquiry.enquiry_status
    if "status" in request.data:
        s_val = str(request.data.get("status", "")).upper()
        if s_val in ("CORRECTION_NEEDED", "NEEDS_CORRECTION", "CORRECTION"):
            target_status = "CORRECTION_NEEDED"
        elif s_val in ("PENDING", "APPROVED", "DECLINED"):
            target_status = s_val

    if "active_status" in request.data:
        act_val = str(request.data.get("active_status")).lower()
        if act_val in ("active", "true", "1"):
            if target_status != "APPROVED":
                return Response({
                    "success": False,
                    "message": "Cannot activate product: Product enquiry must be APPROVED before it can be marked active."
                }, status=status.HTTP_400_BAD_REQUEST)
            enquiry.is_active = True
        elif act_val in ("inactive", "false", "0"):
            enquiry.is_active = False

    if "is_active" in request.data:
        is_act = bool(request.data.get("is_active"))
        if is_act and target_status != "APPROVED":
            return Response({
                "success": False,
                "message": "Cannot activate product: Product enquiry must be APPROVED before it can be marked active."
            }, status=status.HTTP_400_BAD_REQUEST)
        enquiry.is_active = is_act

    vendor_profile_info = None
    if "status" in request.data:
        raw_st = request.data.get("status", "").upper()
        if raw_st in ("CORRECTION_NEEDED", "NEEDS_CORRECTION", "CORRECTION"):
            new_status = "CORRECTION_NEEDED"
        else:
            new_status = raw_st

        if new_status.lower() in ("pending", "approved", "declined", "correction_needed"):
            enquiry.enquiry_status = new_status

            # Resolve vendor to check profile completion if approving
            target_vendor = enquiry.vendor
            if not target_vendor and enquiry.vendor_id:
                from .models import VendorDetails
                target_vendor = VendorDetails.objects.filter(id=enquiry.vendor_id).first()
            if not target_vendor and hasattr(enquiry, 'raw_data') and isinstance(enquiry.raw_data, dict):
                raw_vid = enquiry.raw_data.get('vendor_id') or enquiry.raw_data.get('user_id')
                if raw_vid:
                    v_clean = str(raw_vid).strip()
                    if v_clean.upper().startswith("USR-"):
                        v_clean = v_clean[4:].strip()
                    from .models import VendorDetails
                    if v_clean.isdigit():
                        target_vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
                    if not target_vendor:
                        target_vendor = VendorDetails.objects.filter(email__iexact=str(raw_vid).strip()).first()

            if enquiry.admin or (target_vendor and AdminDetails.objects.filter(email__iexact=target_vendor.email).exists()):
                vendor_profile_info = {
                    "is_complete": True,
                    "percentage": 100,
                    "missing_fields_labels": [],
                }
            elif target_vendor:
                vendor_profile_info = target_vendor.get_profile_completion_details()

            if new_status.lower() == "approved":
                if not has_explicit_active:
                    enquiry.is_active = True
            elif new_status.lower() in ("declined", "pending", "correction_needed"):
                enquiry.is_active = False

            decline_r = (
                request.data.get("rejection_reason")
                or request.data.get("reason")
                or request.data.get("decline_reason")
                or request.data.get("note")
                or request.data.get("notes")
                or ""
            )
            correction_r = (
                request.data.get("correction_reason")
                or request.data.get("reason")
                or request.data.get("note")
                or request.data.get("notes")
                or ""
            )
            enquiry._decline_reason = str(decline_r).strip()
            enquiry._correction_reason = str(correction_r).strip() or enquiry._decline_reason

            sugg = (
                request.data.get("correction_suggestion")
                or request.data.get("suggestion")
                or ""
            )
            enquiry._correction_suggestion = str(sugg).strip()

    enquiry.save()
    cache.delete("seller_enquiry_counts")

    msg = "Product status updated."
    if enquiry.enquiry_status == "APPROVED":
        msg = "Product approved and published to marketplace."
    elif enquiry.enquiry_status == "DECLINED":
        msg = "Product listing declined."
    elif enquiry.enquiry_status in ("CORRECTION_NEEDED", "NEEDS_CORRECTION", "CORRECTION"):
        msg = "Correction request sent to seller."

    return Response({
        "success": True,
        "message": msg,
        "product_id": enquiry.product_id or getattr(enquiry, "sku", f"PRO-{enquiry.id:05d}"),
        "status": enquiry.enquiry_status,
        "is_active": enquiry.is_active,
        "active_status": enquiry.active_status,
        "vendor_profile": vendor_profile_info,
    })


@api_view(["POST", "PUT"])
def seller_enquiry_edit_api(request, enquiry_id):
    """
    Admin API to update product enquiry / product details from detail views.
    Only liquidation price and msrp are editable in pricing; price is auto-calculated as 10% above liquidation price.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    try:
        from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
        from .models import Product, SubCategory, MainCategory
        try:
            product = Product.objects.get(id=enquiry_id)
        except Product.DoesNotExist:
            return Response({"success": False, "message": "Product enquiry not found."}, status=status.HTTP_404_NOT_FOUND)

        data = request.data
        
        # 1. Basic Information
        title = data.get("product_name") or data.get("title")
        if title and str(title).strip():
            product.product_name = str(title).strip()

        if "currency" in data and str(data["currency"]).strip():
            product.currency = str(data["currency"]).strip().upper()

        if "brand" in data or "brand_name" in data:
            product.brand_name = str(data.get("brand") or data.get("brand_name")).strip()

        if "product_code" in data:
            new_code = str(data.get("product_code") or "").strip()
            if new_code:
                if Product.objects.filter(product_code__iexact=new_code).exclude(id=product.id).exists():
                    return Response(
                        {"success": False, "message": f"Product code '{new_code}' is already assigned to another product."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                product.product_code = new_code
            else:
                from .models import get_next_product_code
                product.product_code = get_next_product_code(exclude_pk=product.id)

        if "model_no" in data or "model_number" in data:
            product.model_no = str(data.get("model_no") or data.get("model_number")).strip()

        # Category / Subcategory
        if "subcategory_id" in data and data["subcategory_id"]:
            try:
                sub_cat = SubCategory.objects.get(id=int(data["subcategory_id"]))
                product.subcategory = sub_cat
                if sub_cat.main_category:
                    product.category = sub_cat.main_category
            except (SubCategory.DoesNotExist, ValueError):
                pass
        elif "category_id" in data and data["category_id"]:
            try:
                cat = MainCategory.objects.get(id=int(data["category_id"]))
                product.category = cat
            except (MainCategory.DoesNotExist, ValueError):
                pass

        # Quantity & MOQ
        for q_key in ("stock_quantity", "quantity", "stock", "units"):
            if q_key in data and data[q_key] not in (None, ""):
                try:
                    product.quantity = max(0, int(data[q_key]))
                    break
                except (ValueError, TypeError):
                    pass

        for m_key in ("moq", "min_order_quantity", "minimum_order_quantity"):
            if m_key in data:
                raw_m = str(data[m_key] or "").strip()
                if raw_m == "":
                    product.moq = None
                else:
                    try:
                        product.moq = max(0, int(raw_m))
                    except (ValueError, TypeError):
                        pass
                break

        # 2. Pricing & Financials: ONLY liquidation_price and msrp are editable. Price is strictly auto-calculated.
        if "liquidating_price" in data and data["liquidating_price"] not in (None, ""):
            try:
                product.liquidating_price = Decimal(str(data["liquidating_price"]).strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except (ValueError, TypeError, InvalidOperation):
                pass
        elif "liquidation_price" in data and data["liquidation_price"] not in (None, ""):
            try:
                product.liquidating_price = Decimal(str(data["liquidation_price"]).strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except (ValueError, TypeError, InvalidOperation):
                pass

        for msrp_key in ("msrp", "previous_price", "original_price", "discount_price"):
            if msrp_key in data and data[msrp_key] not in (None, ""):
                try:
                    product.msrp = Decimal(str(data[msrp_key]).strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    break
                except (ValueError, TypeError, InvalidOperation):
                    pass

        # Auto-calculate buyer price = Liquidating Price * 1.10 (strict 10% platform markup)
        if product.liquidating_price:
            val = Decimal(str(product.liquidating_price)) * Decimal("1.10")
            product.current_price = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            product.current_price = Decimal("0.00")

        # Offer calculation from MSRP and Liquidation price
        if product.msrp and product.liquidating_price and product.msrp > product.liquidating_price and product.msrp > Decimal("0.00"):
            product.offer = (((Decimal(str(product.msrp)) - Decimal(str(product.liquidating_price))) / Decimal(str(product.msrp))) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        elif "offer" in data and data["offer"] not in (None, ""):
            try:
                import re
                clean_off = re.sub(r'[^\d.]', '', str(data["offer"]))
                if clean_off:
                    product.offer = Decimal(clean_off).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except Exception:
                pass

        # Check 60% Surplus Policy Warning (only warn if discount < 60% or liquidation price >= msrp)
        warning_msg = None
        if product.liquidating_price and product.msrp and product.msrp > Decimal("0.00"):
            liq = Decimal(str(product.liquidating_price))
            msrp = Decimal(str(product.msrp))
            if liq >= msrp:
                warning_msg = f"Warning: Liquidation price ({product.currency} {liq}) cannot be greater than or equal to MSRP ({product.currency} {msrp})."
            else:
                discount_pct = round(((msrp - liq) / msrp) * Decimal("100"), 1)
                if discount_pct < Decimal("60.0"):
                    max_allowed = (msrp * Decimal("0.40")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    warning_msg = f"Surplus Policy Note: Liquidation discount ({discount_pct}%) is below the recommended 60% target (maximum recommended payout is {product.currency} {max_allowed})."

        if "is_available_for_offers" in data:
            val = data["is_available_for_offers"]
            bool_offers = val in (True, "true", "True", "1", 1, "on", "yes")
            try:
                product.is_available_for_offers = bool_offers
            except AttributeError:
                pass

        # 3. Specifications & Logistics
        cond_val = data.get("condition") or data.get("product_condition") or data.get("stock_condition")
        if cond_val is not None:
            try:
                product.condition = str(cond_val).strip()
            except AttributeError:
                pass

        if "inventory_location" in data:
            product.inventory_location = str(data["inventory_location"]).strip()
        if "inventory_country" in data:
            product.inventory_country = str(data["inventory_country"]).strip()
        if "manufacturing_country" in data:
            product.manufacturing_country = str(data["manufacturing_country"]).strip()
        if "manufacturing_year" in data:
            my_val = str(data["manufacturing_year"]).strip() if data["manufacturing_year"] not in (None, "") else ""
            if my_val:
                try:
                    product.manufacturing_year = int(my_val)
                except (ValueError, TypeError):
                    pass
            else:
                product.manufacturing_year = None
        if "dimensions" in data:
            product.dimensions = str(data["dimensions"]).strip()
        if "warranty" in data:
            product.warranty = str(data["warranty"]).strip()
        if "expiry_date" in data:
            exp_val = str(data["expiry_date"]).strip() if data["expiry_date"] not in (None, "") else ""
            if exp_val:
                from django.utils.dateparse import parse_date
                exp = parse_date(exp_val)
                if exp:
                    product.expiry_date = exp
            else:
                product.expiry_date = None
        if "reason_to_sell" in data:
            product.reason_to_sell = str(data["reason_to_sell"]).strip()
        if "description" in data:
            product.description = str(data["description"]).strip()

        # 4. Status Controls
        if "enquiry_status" in data:
            status_val = str(data["enquiry_status"]).upper()
            if status_val in ("PENDING", "APPROVED", "DECLINED", "CORRECTION_NEEDED", "NEEDS_CORRECTION", "CORRECTION"):
                product.enquiry_status = "CORRECTION_NEEDED" if status_val in ("CORRECTION_NEEDED", "NEEDS_CORRECTION", "CORRECTION") else status_val
                if product.enquiry_status != "APPROVED":
                    product.is_active = False

        rej_reason_val = str(data.get("rejection_reason") or data.get("reason") or "").strip()
        corr_reason_val = str(data.get("correction_reason") or data.get("reason") or "").strip()
        corr_sugg_val = str(data.get("suggestion") or data.get("correction_suggestion") or "").strip()

        if "rejection_reason" in data or "reason" in data:
            product.rejection_reason = rej_reason_val
            if rej_reason_val:
                product._decline_reason = rej_reason_val
        if "correction_reason" in data or "reason" in data:
            product.correction_reason = corr_reason_val
            if corr_reason_val:
                product._correction_reason = corr_reason_val
                if not getattr(product, "_decline_reason", ""):
                    product._decline_reason = corr_reason_val
        if "suggestion" in data or "correction_suggestion" in data:
            product.correction_suggestion = corr_sugg_val
            product._correction_suggestion = corr_sugg_val

        if "active_status" in data:
            act_val = str(data["active_status"]).lower()
            if act_val in ("active", "true", "1"):
                if str(product.enquiry_status).upper() != "APPROVED":
                    return Response({
                        "success": False,
                        "message": "Cannot activate product: Product enquiry must be APPROVED before it can be marked active."
                    }, status=status.HTTP_400_BAD_REQUEST)
                product.is_active = True
            elif act_val in ("inactive", "false", "0"):
                product.is_active = False
        elif "is_active" in data:
            is_act = bool(data["is_active"])
            if is_act and str(product.enquiry_status).upper() != "APPROVED":
                return Response({
                    "success": False,
                    "message": "Cannot activate product: Product enquiry must be APPROVED before it can be marked active."
                }, status=status.HTTP_400_BAD_REQUEST)
            product.is_active = is_act

        if "warranty_attachment" in data:
            product.warranty_attachment = str(data["warranty_attachment"]).strip()
        if "third_party_certificate" in data:
            cert_val = data["third_party_certificate"]
            product.third_party_certificate = cert_val in (True, "true", "1", 1, "yes")
        if "third_party_documents" in data:
            product.third_party_documents = str(data["third_party_documents"]).strip()

        # 5. Collection showcases
        product.is_featured = data.get("is_featured") in (True, "true", "True", "1", 1, "on")
        product.is_best_selling = data.get("is_best_selling") in (True, "true", "True", "1", 1, "on")
        product.is_new_arrival = data.get("is_new_arrival") in (True, "true", "True", "1", 1, "on")

        if "featured_order" in data and data["featured_order"] not in (None, ""):
            try:
                product.featured_order = max(0, int(data["featured_order"]))
            except (ValueError, TypeError):
                pass
        if "best_selling_order" in data and data["best_selling_order"] not in (None, ""):
            try:
                product.best_selling_order = max(0, int(data["best_selling_order"]))
            except (ValueError, TypeError):
                pass
        if "new_arrival_order" in data and data["new_arrival_order"] not in (None, ""):
            try:
                product.new_arrival_order = max(0, int(data["new_arrival_order"]))
            except (ValueError, TypeError):
                pass

        # Synchronize raw_data JSON dictionary
        try:
            raw = dict(product.raw_data) if hasattr(product, 'raw_data') and isinstance(product.raw_data, dict) else {}
            raw["product_name"] = product.product_name
            raw["title"] = product.product_name
            raw["brand_name"] = product.brand_name
            raw["model_no"] = product.model_no
            raw["currency"] = product.currency
            raw["liquidating_price"] = str(product.liquidating_price)
            raw["current_price"] = str(product.current_price)
            raw["price"] = str(product.current_price)
            raw["msrp"] = str(product.msrp) if product.msrp is not None else ""
            raw["previous_price"] = str(product.msrp) if product.msrp is not None else ""
            raw["offer"] = str(product.offer) if product.offer is not None else "0"
            raw["quantity"] = product.quantity
            raw["condition"] = getattr(product, 'condition', '')
            raw["is_available_for_offers"] = getattr(product, 'is_available_for_offers', False)
            raw["inventory_location"] = product.inventory_location
            raw["inventory_country"] = product.inventory_country
            raw["manufacturing_country"] = product.manufacturing_country
            if product.manufacturing_year:
                raw["manufacturing_year"] = product.manufacturing_year
            if product.dimensions:
                raw["dimensions"] = product.dimensions
            if product.warranty:
                raw["warranty"] = product.warranty
            if product.reason_to_sell:
                raw["reason_to_sell"] = product.reason_to_sell
            if product.description:
                raw["description"] = product.description
            product.raw_data = raw
        except Exception:
            pass

        product.save()

        return Response({
            "success": True,
            "message": "Product details updated successfully.",
            "product_id": getattr(product, "product_id", "") or getattr(product, "sku", "") or str(product.id),
            "price": float(product.current_price),
            "liquidating_price": float(product.liquidating_price),
            "msrp": float(product.msrp) if product.msrp else None,
            "warning": warning_msg
        }, status=status.HTTP_200_OK)

    except Exception as e:
        import traceback
        err_msg = traceback.format_exc()
        import logging
        logging.getLogger(__name__).error(f"Error updating product #{enquiry_id}: {err_msg}")
        return Response({
            "success": False,
            "message": f"Server error: {str(e)}",
            "error": str(e)
        }, status=status.HTTP_400_BAD_REQUEST)


def seller_enquiry_detail_view(request, enquiry_id):
    """
    Admin HTML view to show the details of a single Product enquiry.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.db.models import Q
    from .models import Product
    lookup = Q(id=enquiry_id) | Q(product_id=str(enquiry_id))
    base_product_qs = Product.objects.select_related(
        "admin", "vendor", "category", "subcategory__main_category"
    ).prefetch_related("images")
    enquiry = base_product_qs.filter(lookup).first()
    if not enquiry:
        enquiry = base_product_qs.first()
    if not enquiry:
        return redirect("seller_enquiries")

    # Compute image list and raw_data once from prefetched images to avoid repeated property DB queries
    product_images = enquiry.get_ordered_images()
    first_media = product_images[0] if product_images else None
    has_explicit_cover = any(getattr(img, "is_cover", False) for img in product_images)
    cover_media_id = (
        next((img.id for img in product_images if getattr(img, "is_cover", False)), None)
        or next((img.id for img in product_images if not getattr(img, "is_video", False)), None)
    )
    raw_data_dict = enquiry.raw_data if isinstance(enquiry.raw_data, dict) else {}

    vendor = enquiry.vendor
    if not vendor and enquiry.vendor_id:
        from .models import VendorDetails
        vendor = VendorDetails.objects.filter(id=enquiry.vendor_id).first()
    if not vendor and raw_data_dict:
        raw_vid = raw_data_dict.get('vendor_id') or raw_data_dict.get('user_id')
        if raw_vid:
            v_clean = str(raw_vid).strip()
            if v_clean.upper().startswith("USR-"):
                v_clean = v_clean[4:].strip()
            if v_clean.isdigit():
                from .models import VendorDetails
                vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
            if not vendor:
                from .models import VendorDetails
                vendor = VendorDetails.objects.filter(email__iexact=str(raw_vid).strip()).first()
            if vendor:
                enquiry.vendor = vendor
                enquiry.save(update_fields=["vendor"])

    # Resolve admin details if submitted by an Admin
    admin_obj = enquiry.admin
    if not admin_obj and vendor and vendor.email:
        admin_obj = AdminDetails.objects.filter(email__iexact=vendor.email).first()
    if not admin_obj and raw_data_dict:
        raw_aid = raw_data_dict.get('admin_id') or raw_data_dict.get('intake_admin_id')
        if raw_aid:
            raw_aid_clean = str(raw_aid).strip().replace("ADM-", "")
            if raw_aid_clean.isdigit():
                admin_obj = AdminDetails.objects.filter(id=int(raw_aid_clean)).first()

    intake_channel = raw_data_dict.get("intake_channel", "") if raw_data_dict else ""

    assisted_by_admin = admin_obj if (admin_obj and vendor) else None

    if vendor:
        company_val = vendor.company_name or ("Individual Seller" if str(getattr(vendor, 'account_entity_type', '')).upper() == "INDIVIDUAL" else "N/A")
        full_name_val = vendor.full_name or "N/A"
        phone_val = vendor.mobile_number or "N/A"
        email_val = vendor.email or "N/A"
        business_location_val = vendor.business_location or "N/A"
        cat_list = getattr(vendor, "category_interested_list", None)
        if cat_list:
            categories_interested_val = ", ".join(cat_list)
        elif vendor.category_interested:
            categories_interested_val = ", ".join(vendor.category_interested) if isinstance(vendor.category_interested, list) else str(vendor.category_interested)
        else:
            categories_interested_val = "N/A"

        vendor_display_id = vendor.vendor_id
        user_data = {
            "vendor_id": vendor_display_id,
            "user_id": vendor_display_id,
            "admin_id": f"ADM-{admin_obj.id:04d}" if admin_obj else None,
            "raw_vendor_id": vendor.id,
            "raw_user_id": vendor.id,
            "is_admin": False,
            "is_assisted": bool(admin_obj),
            "assisted_by": f"ADM-{admin_obj.id:04d} ({admin_obj.username})" if admin_obj else None,
            "intake_channel": intake_channel,
            "name": full_name_val,
            "full_name": full_name_val,
            "phone_no": phone_val,
            "email": email_val,
            "company": company_val,
            "business_location": business_location_val,
            "categories_interested": categories_interested_val,
            "industry": categories_interested_val,
        }
        vendor_profile = vendor.get_profile_completion_details()
    elif admin_obj:
        admin_display_id = f"ADM-{admin_obj.id:04d}"
        user_data = {
            "vendor_id": admin_display_id,
            "user_id": admin_display_id,
            "admin_id": admin_display_id,
            "raw_admin_id": admin_obj.id,
            "is_admin": True,
            "is_assisted": False,
            "assisted_by": None,
            "intake_channel": "",
            "name": admin_obj.full_name or admin_obj.username,
            "full_name": admin_obj.full_name or admin_obj.username,
            "email": admin_obj.email,
            "company": "N/A",
            "phone_no": "N/A",
            "business_location": "N/A",
            "industry": "N/A",
        }
        vendor_profile = {
            "is_complete": True,
            "percentage": 100,
            "missing_fields_labels": [],
            "status_label": f"Verified Admin (ID {admin_display_id})",
        }
    else:
        user_data = {
            "vendor_id": "N/A",
            "user_id": "N/A",
            "admin_id": None,
            "raw_vendor_id": None,
            "raw_user_id": None,
            "is_admin": False,
            "is_assisted": False,
            "assisted_by": None,
            "intake_channel": "",
            "name": "N/A",
            "full_name": "N/A",
            "phone_no": "N/A",
            "email": "N/A",
            "company": "N/A",
            "business_location": "N/A",
            "industry": "N/A",
        }
        vendor_profile = None

    product_data = {}
    processed_raw_keys = set()

    product_keys_schema = [
        ("product_name", "Product Name", True, ["product_name", "product name"]),
        ("product_category", "Product Category", True, ["select product category", "product category", "category"]),
        ("brand_name", "Brand Name", False, ["brand_name", "brand name", "brand"]),
        ("model_no", "Model No. / Part Number", False, ["model no. / part number", "model no", "part number", "model number"]),
        ("manufacturing_country", "Manufacturing Country", True, ["select manufacturing country", "manufacturing country"]),
        ("inventory_country", "Inventory Country", False, ["inventory_country", "inventory country", "stock country", "country"]),
        ("inventory_location", "Inventory Location", False, ["inventory_location", "inventory location", "location", "warehouse location"]),
        ("manufacturing_year", "Manufacturing Year", False, ["manufacturing year", "year"]),
        ("dimensions", "Dimensions", False, ["dimensions", "dimension"]),
        ("expiry_date", "Expiry Date", False, ["expiry date", "expiry"]),
        ("excluded_countries", "Excluded Countries", False, ["excluded countries", "excluded countries (optional)"]),
        ("quantity", "Quantity", True, ["quantity", "qty"]),
        ("currency", "Currency", True, ["currency"]),
        ("liquidating_price", "Liquidating Price", True, ["liquidating price", "price"]),
        ("previous_price", "Previous Price", True, ["previous price", "original price"]),
        ("description", "Description", False, ["description", "desc"]),
        ("reason_to_sell", "Reason to Sell", True, ["reason to sell", "reason"]),
        ("warranty", "Warranty", False, ["warranty"]),
        ("certificate", "3rd Party Certificate", False, ["3rd party certificate", "certificate"]),
    ]

    required_product_keys = []
    
    # Extract known keys in specific order
    for dict_key, display_name, is_req, lookups in product_keys_schema:
        if is_req:
            required_product_keys.append(dict_key)
            
        found_val = None
        for r_key, r_val in raw_data_dict.items():
            if r_key in processed_raw_keys:
                continue
            k_norm_str = str(r_key).lower().replace("_", " ")
            if k_norm_str in lookups:
                found_val = r_val
                processed_raw_keys.add(r_key)
                break
                
        product_data[dict_key] = found_val

    # Fill product_data from model fields if available
    cat_str = ""
    if enquiry.subcategory:
        if enquiry.subcategory.main_category:
            cat_str = f"{enquiry.subcategory.main_category.name} » {enquiry.subcategory.name}"
        else:
            cat_str = enquiry.subcategory.name
    elif enquiry.category:
        cat_str = enquiry.category.name

    model_fields_dict = {
        "product_name": enquiry.product_name,
        "product_category": cat_str,
        "brand_name": enquiry.brand,
        "model_no": enquiry.model_no,
        "manufacturing_country": enquiry.manufacturing_country,
        "inventory_country": getattr(enquiry, "inventory_country", "") or "",
        "inventory_location": enquiry.inventory_location,
        "manufacturing_year": enquiry.manufacturing_year,
        "dimensions": enquiry.dimensions,
        "expiry_date": enquiry.expiry_date.strftime("%Y-%m-%d") if enquiry.expiry_date else None,
        "excluded_countries": (", ".join(enquiry.excluded_countries) if isinstance(enquiry.excluded_countries, list) and enquiry.excluded_countries else None),
        "quantity": enquiry.stock_quantity,
        "currency": enquiry.currency,
        "liquidating_price": str(enquiry.liquidating_price) if enquiry.liquidating_price else None,
        "current_price": str(enquiry.current_price) if enquiry.current_price else None,
        "previous_price": str(enquiry.previous_price) if enquiry.previous_price is not None else None,
        "condition": enquiry.condition,
        "is_available_for_offers": enquiry.is_available_for_offers,
        "date_approved": enquiry.date_approved.strftime("%Y-%m-%d %H:%M") if enquiry.date_approved else None,
        "description": enquiry.description,

        "warranty": enquiry.warranty,
        "warranty_document": enquiry.warranty_attachment,
        "certificate": enquiry.third_party_documents if enquiry.third_party_documents else ("Yes" if enquiry.third_party_certificate else None),
        "offer": str(enquiry.offer) if enquiry.offer is not None else None,
    }

    for k, v in model_fields_dict.items():
        if v is not None and v != "":
            product_data[k] = v

    # Append any remaining unknown keys (excluding image, certificate, documents, warranty, and user fields)
    excluded_raw_keys = {
        "featured_image_url", "third_party_certificate", "documents",
        "image", "product_image", "certificate", "3rd_party_certificate",
        "certificate_document", "third_party_documents", "warranty_attachment",
        "warranty_document", "warrantyattachment", "warrantydocument",
        "seller_email", "email", "full_name", "name", "phone", "phone_no",
        "company", "company_name", "business_location", "location", "industry"
    }
    for r_key, r_val in raw_data_dict.items():
        k_norm = str(r_key).lower().replace(" ", "_").replace("-", "_")
        if k_norm not in excluded_raw_keys and r_key not in processed_raw_keys and r_key not in product_data:
            product_data[r_key] = r_val

    from .models import MainCategory
    categories = cache.get("main_categories_with_subcats")
    if categories is None:
        categories = list(MainCategory.objects.prefetch_related("subcategories").all())
        cache.set("main_categories_with_subcats", categories, timeout=900)

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "enquiry": enquiry,
        "product_images": product_images,
        "first_media": first_media,
        "raw_data_dict": raw_data_dict,
        "user_data": user_data,
        "vendor_profile": vendor_profile,
        "product_data": product_data,
        "required_product_keys": required_product_keys,
        "categories": categories,
        "reason_to_sell_options": [
            "Surplus Inventory",
            "Overstock Clearance",
            "Business Closure",
            "Asset Liquidation",
            "Canceled Project",
        ],
        "assisted_by_admin": assisted_by_admin,
        "intake_channel": intake_channel,
        "cover_media_id": cover_media_id,
        "has_explicit_cover": has_explicit_cover,
    }
    return render(request, "seller_enquiry_detail.html", context)


@api_view(["POST", "PUT"])
def lot_enquiry_edit_api(request, enquiry_id):
    """
    Admin API to update Lot batch details, vendor information, specifications, and optional manifest file upload.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        if request.user and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
            admin_user = request.user
        else:
            return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot, SubCategory, VendorDetails
    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    data = request.data or request.POST

    # File upload check in edit form
    file_obj = request.FILES.get("file") or request.FILES.get("excel_file") or request.FILES.get("manifest")
    if file_obj:
        try:
            from lots.importer import parse_spreadsheet
            file_obj.seek(0)
            parse_res = parse_spreadsheet(file_obj)
            if not parse_res.get("is_valid", False):
                err_msg = "; ".join(parse_res.get("header_errors", [])) or "Manifest format validation failed. Only the mandatory (*) columns are required."
                return Response({"success": False, "message": err_msg, "header_errors": parse_res.get("header_errors", [])}, status=status.HTTP_400_BAD_REQUEST)
            file_obj.seek(0)
            lot.file = file_obj
            parsed_items = parse_res.get("all_items", [])
            if parsed_items:
                if not isinstance(lot.raw_data, dict):
                    lot.raw_data = {}
                lot.raw_data["products"] = parsed_items
                lot.raw_data["is_saved_to_db"] = False
                lot.number_of_distinct_skus = len(parsed_items)
                tot_u = sum(int(p.get("quantity") or p.get("available_quantity") or 0) for p in parsed_items if str(p.get("quantity") or p.get("available_quantity") or "0").isdigit())
                if tot_u > 0:
                    lot.total_units_quantity = tot_u
        except Exception as e:
            return Response({"success": False, "message": f"Error parsing uploaded excel manifest: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

    # Warehouse images upload check in edit form
    from django.core.files.storage import default_storage
    new_wh_images = []
    video_extensions = (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v")
    for img_key in ("warehouse_images", "warehouse_image", "images", "image", "media", "media_files", "photos", "videos"):
        if img_key in request.FILES:
            for img_file in request.FILES.getlist(img_key):
                if hasattr(img_file, "name"):
                    import uuid
                    safe_wh_name = f"{uuid.uuid4().hex[:8]}_{img_file.name}"
                    fname = img_file.name.lower()
                    if any(fname.endswith(ve) for ve in video_extensions) or (hasattr(img_file, "content_type") and img_file.content_type.startswith("video/")):
                        saved_path = default_storage.save(f"lots/videos/{safe_wh_name}", img_file)
                    else:
                        saved_path = default_storage.save(f"lots/images/{safe_wh_name}", img_file)
                    new_wh_images.append(default_storage.url(saved_path))
    replace_all = str(data.get("replace_all_images", "")).lower() in ("true", "1", "on")
    if new_wh_images:
        if replace_all:
            lot.warehouse_images = new_wh_images
            lot.cover_image = ""
        else:
            existing_wh = lot.get_ordered_warehouse_images()
            lot.warehouse_images = existing_wh + new_wh_images
        if not isinstance(lot.raw_data, dict):
            lot.raw_data = {}
        lot.raw_data["warehouse_images"] = lot.warehouse_images

    # Basic info
    if "title" in data and str(data["title"]).strip():
        lot.title = str(data["title"]).strip()
    import re
    def _to_clean_float(val):
        if val is None or val == "":
            return None
        c = re.sub(r'[^\d.-]', '', str(val).strip())
        if c and c not in ('.', '-', '-.'):
            try:
                return float(c)
            except (ValueError, TypeError):
                pass
        return None

    if "msrp" in data and data["msrp"] not in (None, ""):
        parsed_msrp = _to_clean_float(data["msrp"])
        if parsed_msrp is not None:
            lot.total_est_retail_value_msrp = parsed_msrp
    if "liquidation_price" in data and data["liquidation_price"] not in (None, ""):
        parsed_liq = _to_clean_float(data["liquidation_price"])
        if parsed_liq is not None:
            lot.ask_price_surplus_payout = parsed_liq
    elif "liquidating_price" in data and data["liquidating_price"] not in (None, ""):
        parsed_liq = _to_clean_float(data["liquidating_price"])
        if parsed_liq is not None:
            lot.ask_price_surplus_payout = parsed_liq

    # Calculate buyer price: strictly 10% platform markup above liquidation price (or MSRP if open for offers)
    ask_payout = float(lot.ask_price_surplus_payout or 0.0)
    msrp_val = float(lot.total_est_retail_value_msrp or 0.0)
    if ask_payout > 0:
        calculated_price = round(ask_payout, 2)
    elif msrp_val > 0:
        calculated_price = round(msrp_val, 2)
    else:
        calculated_price = 0.0

    # Check 60% Surplus Policy Warning (only warn if discount < 60% or liquidation price >= msrp)
    warning_msg = None
    if lot.ask_price_surplus_payout and lot.total_est_retail_value_msrp and float(lot.total_est_retail_value_msrp) > 0:
        liq = float(lot.ask_price_surplus_payout)
        msrp = float(lot.total_est_retail_value_msrp)
        if liq >= msrp:
            warning_msg = f"Warning: Total liquidation price ({lot.currency or 'USD'} {liq:.2f}) cannot be greater than or equal to MSRP ({lot.currency or 'USD'} {msrp:.2f})."
        else:
            discount_pct = round(((msrp - liq) / msrp) * 100, 1)
            if discount_pct < 60.0:
                max_allowed = round(msrp * 0.40, 2)
                warning_msg = f"Surplus Policy Note: Liquidation discount ({discount_pct}%) is below the recommended 60% target (maximum recommended payout is {lot.currency or 'USD'} {max_allowed:.2f})."

    if "currency" in data and str(data["currency"]).strip():
        lot.currency = str(data["currency"]).strip().upper()

    # Category update from subcategory_id
    subcat_val = data.get("subcategory_id") or data.get("category_id") or data.get("category")
    if subcat_val not in (None, ""):
        subcat_str = str(subcat_val).strip()
        try:
            if subcat_str.lower().startswith("main_"):
                main_id = int(subcat_str.split("_")[1])
                from .models import MainCategory
                main_cat = MainCategory.objects.filter(id=main_id).first()
                if main_cat:
                    lot.category_allocations = [{
                        "category": main_cat.name,
                        "category_name": main_cat.name,
                        "main_category_id": main_cat.id,
                        "main_category_name": main_cat.name,
                        "percentage": 100
                    }]
                    if not isinstance(lot.raw_data, dict):
                        lot.raw_data = {}
                    lot.raw_data["category"] = main_cat.name
                    lot.raw_data["subcategory"] = main_cat.name
                    lot.raw_data["category_id"] = None
                    lot.raw_data["subcategory_id"] = None
                    lot.raw_data["main_category"] = main_cat.name
                    lot.raw_data["main_category_id"] = main_cat.id
                    lot.raw_data["category_allocations"] = lot.category_allocations
                    lot.raw_data["category_breakdown"] = f"{main_cat.name} (100%)"
            else:
                sub_cat = None
                if subcat_str.isdigit():
                    sub_cat = SubCategory.objects.filter(id=int(subcat_str)).first()
                if not sub_cat:
                    sub_cat = SubCategory.objects.filter(name__iexact=subcat_str).first()
                if sub_cat:
                    lot.category_allocations = [{
                        "category": sub_cat.name,
                        "category_id": sub_cat.id,
                        "category_name": sub_cat.name,
                        "subcategory": sub_cat.name,
                        "subcategory_id": sub_cat.id,
                        "main_category_id": sub_cat.main_category_id,
                        "main_category_name": sub_cat.main_category.name if sub_cat.main_category else "",
                        "percentage": 100
                    }]
                    if not isinstance(lot.raw_data, dict):
                        lot.raw_data = {}
                    lot.raw_data["category"] = sub_cat.name
                    lot.raw_data["subcategory"] = sub_cat.name
                    lot.raw_data["category_id"] = sub_cat.id
                    lot.raw_data["subcategory_id"] = sub_cat.id
                    lot.raw_data["category_allocations"] = lot.category_allocations
                    lot.raw_data["category_breakdown"] = f"{sub_cat.name} (100%)"
                    if sub_cat.main_category:
                        lot.raw_data["main_category"] = sub_cat.main_category.name
                        lot.raw_data["main_category_id"] = sub_cat.main_category_id
        except Exception:
            pass

    if "inventory_country" in data:
        lot.inventory_country = str(data["inventory_country"]).strip()
    if "inventory_city" in data:
        lot.inventory_city = str(data["inventory_city"]).strip()
    if "inventory_location" in data:
        lot.inventory_location = str(data["inventory_location"]).strip()

    # Specifications & Logistics
    if "condition" in data:
        lot.condition = str(data["condition"]).strip()
    if "inventory_stock_age" in data:
        lot.inventory_stock_age = str(data["inventory_stock_age"]).strip()
    if "key_brands" in data or "key_brands_included" in data:
        lot.key_brands_included = str(data.get("key_brands") or data.get("key_brands_included")).strip()
    if "distinct_skus" in data or "number_of_distinct_skus" in data:
        try:
            val = data.get("distinct_skus") or data.get("number_of_distinct_skus")
            if val not in (None, ""):
                lot.number_of_distinct_skus = int(val)
        except (ValueError, TypeError):
            pass
    if "total_units" in data or "total_units_quantity" in data:
        try:
            val = data.get("total_units") or data.get("total_units_quantity")
            if val not in (None, ""):
                lot.total_units_quantity = int(val)
        except (ValueError, TypeError):
            pass
    if "shipping_size" in data:
        lot.shipping_size = str(data["shipping_size"]).strip()
    if "shipping_terms" in data:
        lot.shipping_terms = str(data["shipping_terms"]).strip()
    if "total_weight" in data:
        lot.total_weight = str(data["total_weight"]).strip()
    if "load_type" in data:
        lot.load_type = str(data["load_type"]).strip()
    if "offer" in data:
        lot.offer = str(data["offer"]).strip()
    if "open_to_offer" in data or "allow_counter_offers" in data:
        val = data.get("open_to_offer") or data.get("allow_counter_offers")
        if str(val).lower() in ("true", "1", "yes", "on"):
            lot.offer = "Open to Offer"
    if lot.total_est_retail_value_msrp and lot.ask_price_surplus_payout and lot.total_est_retail_value_msrp > 0:
        if not (lot.offer and "open to offer" in str(lot.offer).lower()):
            disc = round(((lot.total_est_retail_value_msrp - lot.ask_price_surplus_payout) / lot.total_est_retail_value_msrp) * 100)
            if disc > 0:
                lot.offer = f"{disc}% Off MSRP"

    # Notes & Description
    if "description" in data:
        lot.description = str(data["description"]).strip()
    if "enquiry_status" in data:
        status_val = str(data["enquiry_status"]).lower()
        if status_val in ("pending", "approved", "declined", "correction_needed", "needs_correction", "correction"):
            lot.enquiry_status = "correction_needed" if status_val in ("correction_needed", "needs_correction", "correction") else status_val
            if lot.enquiry_status != "approved":
                lot.is_active = False
                lot.active_status = "inactive"

    rej_reason_val = str(data.get("rejection_reason") or data.get("reason") or "").strip()
    corr_reason_val = str(data.get("correction_reason") or data.get("reason") or "").strip()
    corr_sugg_val = str(data.get("suggestion") or data.get("correction_suggestion") or "").strip()

    if rej_reason_val or corr_reason_val:
        lot._decline_reason = rej_reason_val or corr_reason_val
        lot._correction_reason = corr_reason_val or rej_reason_val
        if not isinstance(lot.raw_data, dict):
            lot.raw_data = {}
        if rej_reason_val:
            lot.raw_data["rejection_reason"] = rej_reason_val
        if corr_reason_val:
            lot.raw_data["correction_reason"] = corr_reason_val
    if "suggestion" in data or "correction_suggestion" in data:
        lot._correction_suggestion = corr_sugg_val
        if isinstance(lot.raw_data, dict):
            lot.raw_data["correction_suggestion"] = corr_sugg_val
    if "active_status" in data:
        act_val = str(data["active_status"]).lower()
        if act_val in ("active", "true", "1"):
            if str(lot.enquiry_status).lower() != "approved":
                return Response({
                    "success": False,
                    "message": "Cannot activate lot: Lot enquiry must be approved before it can be marked active."
                }, status=status.HTTP_400_BAD_REQUEST)
            lot.active_status = "active"
            lot.is_active = True
        elif act_val in ("inactive", "false", "0"):
            lot.active_status = "inactive"
            lot.is_active = False
    elif "is_active" in data:
        is_act = bool(data["is_active"])
        if is_act and str(lot.enquiry_status).lower() != "approved":
            return Response({
                "success": False,
                "message": "Cannot activate lot: Lot enquiry must be approved before it can be marked active."
            }, status=status.HTTP_400_BAD_REQUEST)
        lot.is_active = is_act
        lot.active_status = "active" if lot.is_active else "inactive"

    # Vendor Details
    if lot.vendor:
        v_updated = False
        if "company" in data and str(data["company"]).strip():
            lot.vendor.company_name = str(data["company"]).strip()
            v_updated = True
        if "full_name" in data or "contact_person" in data:
            val = str(data.get("full_name") or data.get("contact_person")).strip()
            if val:
                lot.vendor.full_name = val
                v_updated = True
        if "phone_no" in data or "phone" in data:
            val = str(data.get("phone_no") or data.get("phone")).strip()
            if val:
                lot.vendor.mobile_number = val
                v_updated = True
        if "email" in data and str(data["email"]).strip():
            lot.vendor.email = str(data["email"]).strip()
            v_updated = True
        if "business_location" in data and str(data["business_location"]).strip():
            lot.vendor.business_location = str(data["business_location"]).strip()
            v_updated = True
        if v_updated:
            lot.vendor.save()

    if not isinstance(lot.raw_data, dict):
        lot.raw_data = {}

    lot.raw_data["title"] = lot.title
    lot.raw_data["currency"] = lot.currency
    lot.raw_data["liquidation_price"] = float(lot.ask_price_surplus_payout or 0.0)
    lot.raw_data["liquidating_price"] = float(lot.ask_price_surplus_payout or 0.0)
    lot.raw_data["ask_price_surplus_payout"] = float(lot.ask_price_surplus_payout or 0.0)
    lot.raw_data["price"] = calculated_price
    lot.raw_data["current_price"] = calculated_price
    lot.raw_data["msrp"] = float(lot.total_est_retail_value_msrp or 0.0)
    lot.raw_data["total_est_retail_value_msrp"] = float(lot.total_est_retail_value_msrp or 0.0)
    lot.raw_data["offer"] = lot.offer
    lot.raw_data["description"] = lot.description
    lot.raw_data["condition"] = lot.condition
    lot.raw_data["inventory_location"] = lot.inventory_location
    lot.raw_data["inventory_country"] = lot.inventory_country
    if lot.number_of_distinct_skus:
        lot.raw_data["number_of_distinct_skus"] = lot.number_of_distinct_skus
    if lot.total_units_quantity:
        lot.raw_data["total_units_quantity"] = lot.total_units_quantity

    lot.save()

    return Response({
        "success": True,
        "message": "Lot batch details updated successfully.",
        "batch_id": lot.lot_number,
        "price": calculated_price,
        "liquidation_price": float(lot.ask_price_surplus_payout or 0.0),
        "msrp": float(lot.total_est_retail_value_msrp or 0.0),
        "warning": warning_msg
    })


@api_view(["POST"])
def remove_lot_image_api(request, enquiry_id):
    """
    Admin API to remove a single warehouse image from a lot by index or raw URL/path.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot
    from django.core.cache import cache
    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    raw_wh = lot.get_ordered_warehouse_images()
    data = request.data or request.POST
    idx = data.get("index")
    img_val = data.get("image_val") or data.get("url")

    removed = False
    if idx is not None and str(idx).isdigit():
        i = int(idx)
        if 0 <= i < len(raw_wh):
            raw_wh.pop(i)
            removed = True
    elif img_val:
        import urllib.parse
        target_unquoted = urllib.parse.unquote(str(img_val).strip())
        new_list = [
            x for x in raw_wh
            if str(x).strip() != str(img_val).strip()
            and urllib.parse.unquote(str(x).strip()) != target_unquoted
        ]
        if len(new_list) < len(raw_wh):
            raw_wh = new_list
            removed = True

    if removed:
        lot.warehouse_images = raw_wh
        if not isinstance(lot.raw_data, dict):
            lot.raw_data = {}
        lot.raw_data["warehouse_images"] = raw_wh
        lot.save(update_fields=["warehouse_images", "cover_image", "raw_data"])
        from .utils import bump_catalog_cache_version
        bump_catalog_cache_version()
        try:
            from .typesense_service import index_lot
            index_lot(lot)
        except Exception:
            pass
        return Response({
            "success": True,
            "message": "Image removed successfully.",
            "cover_image": resolve_media_url(lot.cover_image) if lot.cover_image else "",
        })

    return Response({"success": False, "message": "Target image not found."}, status=status.HTTP_400_BAD_REQUEST)


@api_view(["POST"])
def set_lot_cover_image_api(request, enquiry_id):
    """
    Admin API to designate one of a Lot's warehouse images as the cover image (shown first on frontend).
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot
    from django.core.cache import cache
    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    data = request.data or request.POST
    idx = data.get("index")
    img_val = data.get("image_val") or data.get("url") or data.get("image_url") or data.get("cover_image")

    ok, msg, chosen_raw = lot.set_cover_image(image_val=img_val, index=idx)
    if not ok:
        return Response({"success": False, "message": msg}, status=status.HTTP_400_BAD_REQUEST)

    from .utils import bump_catalog_cache_version
    bump_catalog_cache_version()
    try:
        lot.refresh_from_db()
        from .typesense_service import index_lot
        index_lot(lot)
    except Exception:
        pass

    return Response({
        "success": True,
        "message": msg,
        "cover_image": resolve_media_url(chosen_raw),
        "raw_cover_image": chosen_raw,
        "warehouse_images": lot.warehouse_images,
    })


@api_view(["POST"])
def upload_seller_enquiry_media_api(request, enquiry_id):
    """
    Admin API to upload images and videos for a SellerProductEnquiry (Product).
    Supports multiple files with .png, .jpg, .jpeg, .webp, .gif, .mp4, .webm, .mov, .mkv, .avi, etc.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Product, ProductImage
    from django.core.files.storage import default_storage
    from django.core.cache import cache
    import uuid

    try:
        product = Product.objects.get(id=enquiry_id)
    except Product.DoesNotExist:
        return Response({"success": False, "message": "Product enquiry not found."}, status=status.HTTP_404_NOT_FOUND)

    uploaded_files = []
    for key in ("media_files", "media", "images", "videos", "file", "warehouse_images", "photos"):
        if key in request.FILES:
            uploaded_files.extend(request.FILES.getlist(key))

    if not uploaded_files:
        return Response({"success": False, "message": "No media files were provided."}, status=status.HTTP_400_BAD_REQUEST)

    video_extensions = (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v")
    created_count = 0
    has_cover = product.images.filter(is_cover=True).exists()
    set_as_cover = str((request.data or request.POST).get("set_as_cover", "")).lower() in ("true", "1", "on", "yes")

    for f in uploaded_files:
        fname = getattr(f, "name", "")
        if not fname:
            continue
        ext = fname.lower()
        safe_name = f"{uuid.uuid4().hex[:8]}_{fname}"
        
        if any(ext.endswith(ve) for ve in video_extensions) or (hasattr(f, "content_type") and str(f.content_type).startswith("video/")):
            saved_path = default_storage.save(f"products/videos/{safe_name}", f)
            media_url = default_storage.url(saved_path)
            ProductImage.objects.create(
                product=product,
                image=None,
                image_url=media_url,
                is_real_photo=True,
                is_cover=False,
            )
            created_count += 1
        else:
            make_cover = (not has_cover) or set_as_cover
            ProductImage.objects.create(
                product=product,
                image=f,
                is_real_photo=True,
                is_cover=make_cover,
            )
            if make_cover:
                has_cover = True
                set_as_cover = False
            created_count += 1

    from .utils import bump_catalog_cache_version
    bump_catalog_cache_version()
    try:
        from .typesense_service import index_product
        index_product(product)
    except Exception:
        pass

    return Response({
        "success": True,
        "message": f"{created_count} media file(s) uploaded successfully.",
        "count": created_count
    })


@api_view(["POST"])
def remove_seller_enquiry_media_api(request, enquiry_id):
    """
    Admin API to remove a single media item (image or video) from a Product.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Product, ProductImage
    from django.core.cache import cache

    try:
        product = Product.objects.get(id=enquiry_id)
    except Product.DoesNotExist:
        return Response({"success": False, "message": "Product enquiry not found."}, status=status.HTTP_404_NOT_FOUND)

    data = request.data or request.POST
    img_id = data.get("image_id") or data.get("id")
    img_url = data.get("url") or data.get("image_url")

    target = None
    if img_id and str(img_id).isdigit():
        target = ProductImage.objects.filter(id=int(img_id), product=product).first()
    elif img_url:
        target = ProductImage.objects.filter(product=product, image_url=str(img_url).strip()).first()
        if not target:
            for pi in product.images.all():
                if pi.url == str(img_url).strip() or str(pi.image) in str(img_url):
                    target = pi
                    break

    if target:
        was_cover = bool(target.is_cover)
        target.delete()
        if was_cover or not product.images.filter(is_cover=True).exists():
            next_cover = next((pi for pi in product.images.all() if not pi.is_video), None)
            if next_cover:
                next_cover.is_cover = True
                next_cover.save(update_fields=["is_cover"])
        from .utils import bump_catalog_cache_version
        bump_catalog_cache_version()
        try:
            from .typesense_service import index_product
            index_product(product)
        except Exception:
            pass
        return Response({"success": True, "message": "Media removed successfully."})

    return Response({"success": False, "message": "Media item not found."}, status=status.HTTP_404_NOT_FOUND)


@api_view(["POST"])
def set_product_cover_image_api(request, enquiry_id):
    """
    Admin API to designate a ProductImage as the cover image (shown first on frontend).
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Product, ProductImage
    from django.core.cache import cache
    from django.db import transaction

    try:
        product = Product.objects.get(id=enquiry_id)
    except Product.DoesNotExist:
        return Response({"success": False, "message": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

    data = request.data or request.POST
    img_id = data.get("image_id") or data.get("id")
    img_url = data.get("url") or data.get("image_url") or data.get("cover_image")

    target = None
    if img_id and str(img_id).isdigit():
        target = ProductImage.objects.filter(id=int(img_id), product=product).first()
    elif img_url:
        target_str = str(img_url).strip()
        target = ProductImage.objects.filter(product=product, image_url=target_str).first()
        if not target:
            for pi in product.images.all():
                if pi.url == target_str or (pi.image and str(pi.image) in target_str):
                    target = pi
                    break

    if not target:
        return Response({"success": False, "message": "Image not found for this product."}, status=status.HTTP_404_NOT_FOUND)

    if target.is_video:
        return Response(
            {"success": False, "message": "Videos cannot be set as the cover image. Please select an image."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from django.utils import timezone
    with transaction.atomic():
        ProductImage.objects.filter(product=product, is_cover=True).exclude(pk=target.pk).update(is_cover=False)
        target.is_cover = True
        target.save(update_fields=["is_cover"])
        Product.objects.filter(pk=product.pk).update(updated_at=timezone.now())

    from .utils import bump_catalog_cache_version
    bump_catalog_cache_version()
    try:
        fresh_product = Product.objects.select_related("category", "subcategory").prefetch_related("images").get(pk=product.pk)
        from .typesense_service import index_product
        index_product(fresh_product)
    except Exception:
        pass

    return Response({
        "success": True,
        "message": "Cover image updated successfully.",
        "cover_image_id": target.id,
        "cover_image_url": target.url,
    })


@api_view(["POST"])
def upload_lot_enquiry_media_api(request, enquiry_id):
    """
    Admin API to upload images and videos for a Lot enquiry.
    Supports multiple files with .png, .jpg, .jpeg, .webp, .gif, .mp4, .webm, .mov, .mkv, .avi, etc.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser):
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot
    from django.core.files.storage import default_storage
    from django.core.cache import cache
    import uuid

    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    uploaded_files = []
    for key in ("media_files", "media", "images", "videos", "warehouse_images", "file", "photos"):
        if key in request.FILES:
            uploaded_files.extend(request.FILES.getlist(key))

    if not uploaded_files:
        return Response({"success": False, "message": "No media files were provided."}, status=status.HTTP_400_BAD_REQUEST)

    video_extensions = (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v")
    new_urls = []

    for f in uploaded_files:
        fname = getattr(f, "name", "")
        if not fname:
            continue
        ext = fname.lower()
        safe_name = f"{uuid.uuid4().hex[:8]}_{fname}"
        
        if any(ext.endswith(ve) for ve in video_extensions) or (hasattr(f, "content_type") and str(f.content_type).startswith("video/")):
            saved_path = default_storage.save(f"lots/videos/{safe_name}", f)
        else:
            saved_path = default_storage.save(f"lots/images/{safe_name}", f)
        new_urls.append(default_storage.url(saved_path))

    replace_all = str(request.data.get("replace_all_images", "")).lower() in ("true", "1", "on")
    existing_wh = lot.get_ordered_warehouse_images()
    if replace_all:
        lot.warehouse_images = new_urls
        lot.cover_image = ""
    else:
        lot.warehouse_images = existing_wh + new_urls

    if not isinstance(lot.raw_data, dict):
        lot.raw_data = {}
    lot.raw_data["warehouse_images"] = lot.warehouse_images
    lot.save(update_fields=["warehouse_images", "cover_image", "raw_data"])

    from .utils import bump_catalog_cache_version
    bump_catalog_cache_version()
    try:
        from .typesense_service import index_lot
        index_lot(lot)
    except Exception:
        pass

    return Response({
        "success": True,
        "message": f"{len(new_urls)} media file(s) uploaded successfully.",
        "media_urls": new_urls
    })


@api_view(["POST"])
def upload_lot_manifest_api(request, enquiry_id):
    """
    Admin API to upload or re-upload an Excel/CSV manifest file for a Lot enquiry batch.
    Saves file to enquiry.file and auto-parses extracted products.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot, LotProduct
    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    file_obj = (
        request.FILES.get("file")
        or request.FILES.get("excel_file")
        or request.FILES.get("manifest")
        or request.FILES.get("spreadsheet")
    )
    if not file_obj:
        return Response({"success": False, "message": "No manifest file was selected."}, status=status.HTTP_400_BAD_REQUEST)

    # Validate uploaded manifest BEFORE saving file to lot model
    parsed_items = []
    try:
        from lots.importer import parse_spreadsheet
        file_obj.seek(0)
        parse_res = parse_spreadsheet(file_obj)
        if not parse_res.get("is_valid", False):
            err_msg = "; ".join(parse_res.get("header_errors", [])) or "Manifest format validation failed. Must follow Surplus structure."
            return Response({"success": False, "message": err_msg, "header_errors": parse_res.get("header_errors", [])}, status=status.HTTP_400_BAD_REQUEST)
        parsed_items = parse_res.get("all_items", [])
    except Exception as e:
        return Response({"success": False, "message": f"Error parsing uploaded excel manifest: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

    file_obj.seek(0)
    lot.file = file_obj
    lot.save(update_fields=["file"])

    if not isinstance(lot.raw_data, dict):
        lot.raw_data = {}

    if parsed_items:
        lot.raw_data["products"] = parsed_items
        lot.raw_data["is_saved_to_db"] = False
        lot.number_of_distinct_skus = len(parsed_items)

        tot_units = 0
        for p in parsed_items:
            try:
                tot_units += int(p.get("quantity") or p.get("available_quantity") or 0)
            except (ValueError, TypeError):
                pass
        if tot_units > 0:
            lot.total_units_quantity = tot_units

        lot.save(update_fields=["raw_data", "number_of_distinct_skus", "total_units_quantity"])

    return Response({
        "success": True,
        "message": f"Manifest uploaded successfully! Extracted {len(parsed_items)} product rows.",
        "products_extracted": len(parsed_items)
    })

from lots.importer import clean_lot_product_item as _clean_lot_product_item


@api_view(["POST", "GET"])
@permission_classes([AllowAny])
def parse_lot_spreadsheet_api(request, enquiry_id):
    """
    On-Demand API to parse spreadsheet data from the Inventory tab of an attached lot file,
    listing products for preview WITHOUT saving them to the database.
    """
    from .models import Lot
    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    file_obj = request.FILES.get("file") or request.FILES.get("excel_file") or request.FILES.get("manifest")
    if not file_obj and lot.file:
        file_obj = lot.file

    if not file_obj:
        return Response({"success": False, "message": "No spreadsheet file available to parse."}, status=status.HTTP_400_BAD_REQUEST)

    try:
        from lots.importer import parse_spreadsheet
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        parse_res = parse_spreadsheet(file_obj)
        if not parse_res.get("is_valid", False):
            err_msg = "; ".join(parse_res.get("header_errors", [])) or "Manifest format validation failed. Must follow Surplus structure."
            return Response({"success": False, "message": err_msg, "header_errors": parse_res.get("header_errors", [])}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        parsed_items = parse_res.get("all_items", [])
    except Exception as e:
        return Response({"success": False, "message": f"Failed to parse spreadsheet: {str(e)}"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

    cleaned_products = []
    if isinstance(parsed_items, list):
        row_counter = 1
        for item in parsed_items:
            p_clean = _clean_lot_product_item(item, row_counter)
            if p_clean is not None:
                cleaned_products.append(p_clean)
                row_counter += 1

    from .warehouse_explorer import get_lot_warehouse_explorer_data
    explorer_data = get_lot_warehouse_explorer_data(lot, items_override=cleaned_products)

    return Response({
        "success": True,
        "message": f"Successfully parsed {len(cleaned_products)} products from Inventory tab.",
        "is_saved_to_db": False,
        "count": len(cleaned_products),
        "products": cleaned_products,
        "explorer_data": explorer_data,
        "summary": parse_res.get("summary", {})
    }, status=status.HTTP_200_OK)


@api_view(["POST", "PUT", "DELETE"])
def lot_enquiry_status_api(request, enquiry_id):
    """
    Admin API to update status (pending, approved, declined) or active status (active, inactive) or delete a LotBatchEnquiry.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot
    try:
        enquiry = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        enquiry.delete()
        cache.delete("lot_enquiry_counts")
        return Response({"success": True, "message": "Lot deleted successfully."})

    has_explicit_active = ("active_status" in request.data or "is_active" in request.data)

    target_status = enquiry.enquiry_status
    if "status" in request.data:
        s_val = str(request.data.get("status", "")).lower()
        if s_val in ("correction_needed", "needs_correction", "correction"):
            target_status = "correction_needed"
        elif s_val in ("pending", "approved", "declined"):
            target_status = s_val

    if "active_status" in request.data:
        act_val = str(request.data.get("active_status")).lower()
        if act_val in ("active", "true", "1"):
            if target_status != "approved":
                return Response({
                    "success": False,
                    "message": "Cannot activate lot: Lot enquiry must be approved before it can be marked active."
                }, status=status.HTTP_400_BAD_REQUEST)
            enquiry.active_status = "active"
            enquiry.is_active = True
        elif act_val in ("inactive", "false", "0"):
            enquiry.active_status = "inactive"
            enquiry.is_active = False

    if "is_active" in request.data:
        is_act = bool(request.data.get("is_active"))
        if is_act and target_status != "approved":
            return Response({
                "success": False,
                "message": "Cannot activate lot: Lot enquiry must be approved before it can be marked active."
            }, status=status.HTTP_400_BAD_REQUEST)
        enquiry.is_active = is_act
        enquiry.active_status = "active" if is_act else "inactive"

    new_status = enquiry.enquiry_status
    vendor_profile_info = None
    target_vendor = enquiry.vendor
    if target_vendor:
        vendor_profile_info = target_vendor.get_profile_completion_details()

    if "status" in request.data:
        raw_s = str(request.data.get("status")).lower()
        if raw_s in ("correction_needed", "needs_correction", "correction"):
            new_status = "correction_needed"
        else:
            new_status = raw_s

        if new_status in ("pending", "approved", "declined", "correction_needed"):
            enquiry.enquiry_status = new_status
            if new_status == "approved":
                if not has_explicit_active:
                    enquiry.active_status = "active"
                    enquiry.is_active = True
            elif new_status in ("declined", "pending", "correction_needed"):
                enquiry.active_status = "inactive"
                enquiry.is_active = False

            decline_r = (
                request.data.get("rejection_reason")
                or request.data.get("reason")
                or request.data.get("decline_reason")
                or request.data.get("note")
                or request.data.get("notes")
                or ""
            )
            correction_r = (
                request.data.get("correction_reason")
                or request.data.get("reason")
                or request.data.get("note")
                or request.data.get("notes")
                or ""
            )
            enquiry._decline_reason = str(decline_r).strip()
            enquiry._correction_reason = str(correction_r).strip() or enquiry._decline_reason

            sugg = (
                request.data.get("correction_suggestion")
                or request.data.get("suggestion")
                or ""
            )
            enquiry._correction_suggestion = str(sugg).strip()

    enquiry.save()
    cache.delete("lot_enquiry_counts")

    msg = f"Lot status updated to {new_status}."
    if enquiry.enquiry_status == "approved":
        msg = "Lot approved and published to marketplace."
    elif enquiry.enquiry_status == "declined":
        msg = "Lot listing declined."
    elif enquiry.enquiry_status in ("correction_needed", "needs_correction", "correction"):
        msg = "Correction request sent to vendor."

    return Response({
        "success": True,
        "message": msg,
        "batch_id": enquiry.lot_number,
        "status": enquiry.enquiry_status,
        "is_active": enquiry.is_active,
        "active_status": enquiry.active_status
    })


def lot_enquiry_detail_view(request, enquiry_id):
    """
    Admin HTML view to show the details of a single Lot, including its extracted products.
    """
    import json
    from django.shortcuts import get_object_or_404, redirect
    from .models import Lot, MainCategory, LotProduct, VendorDetails

    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    enquiry = get_object_or_404(
        Lot.objects.select_related("vendor", "admin"),
        id=enquiry_id,
    )

    # Helper function to sanitize raw values (lists, stringified JSON, tuples, strings)
    def _clean_val(v):
        if v is None:
            return None
        if isinstance(v, (list, tuple)):
            if not v:
                return None
            if len(v) == 1:
                return _clean_val(v[0])
            cleaned_list = []
            for item in v:
                item_clean = _clean_val(item)
                if item_clean is not None and not isinstance(item_clean, (dict, list)):
                    cleaned_list.append(str(item_clean))
            return ", ".join(cleaned_list) if cleaned_list else None
        if isinstance(v, dict):
            return None
        if isinstance(v, str):
            v_str = v.strip()
            if not v_str or v_str.upper() in ("N/A", "NONE", "NULL", "[]", "{}"):
                return None
            if (v_str.startswith("{") and v_str.endswith("}")) or (v_str.startswith("[") and v_str.endswith("]")):
                try:
                    parsed = json.loads(v_str)
                    return _clean_val(parsed)
                except Exception:
                    pass
            return v_str
        return str(v)

    def _extract_media_url(v):
        if not v:
            return None
        if isinstance(v, list):
            for item in v:
                url = _extract_media_url(item)
                if url:
                    return url
            return None
        if isinstance(v, dict):
            return v.get("url") or v.get("src") or v.get("image") or v.get("file_url")
        if isinstance(v, str):
            v_str = v.strip()
            if v_str.startswith("http://") or v_str.startswith("https://") or v_str.startswith("/media/"):
                return v_str
            if (v_str.startswith("{") and v_str.endswith("}")) or (v_str.startswith("[") and v_str.endswith("]")):
                try:
                    parsed = json.loads(v_str)
                    return _extract_media_url(parsed)
                except Exception:
                    pass
        return None

    # Merge raw_data and nested lot_details dicts
    combined_raw = {}
    if isinstance(enquiry.raw_data, dict):
        for k, v in enquiry.raw_data.items():
            combined_raw[k] = v

    lot_details_raw = combined_raw.get("lot_details") or combined_raw.get("details")
    if lot_details_raw:
        if isinstance(lot_details_raw, list) and len(lot_details_raw) > 0:
            lot_details_raw = lot_details_raw[0]
        if isinstance(lot_details_raw, str):
            try:
                lot_details_dict = json.loads(lot_details_raw)
                if isinstance(lot_details_dict, dict):
                    for k, v in lot_details_dict.items():
                        if k not in combined_raw or not combined_raw[k]:
                            combined_raw[k] = v
            except Exception:
                pass
        elif isinstance(lot_details_raw, dict):
            for k, v in lot_details_raw.items():
                if k not in combined_raw or not combined_raw[k]:
                    combined_raw[k] = v

    # Populate basic attributes if empty on model
    if not enquiry.title:
        clean_t = _clean_val(combined_raw.get("title") or combined_raw.get("lot_title") or combined_raw.get("name"))
        if clean_t:
            enquiry.title = clean_t
    if not enquiry.description:
        clean_d = _clean_val(combined_raw.get("description") or combined_raw.get("notes"))
        if clean_d:
            enquiry.description = clean_d
    if not enquiry.inventory_location:
        clean_l = _clean_val(combined_raw.get("inventory_location") or combined_raw.get("location"))
        if clean_l:
            enquiry.inventory_location = clean_l

    categories = cache.get("main_categories_with_subcats")
    if categories is None:
        categories = list(MainCategory.objects.prefetch_related("subcategories").all())
        cache.set("main_categories_with_subcats", categories, timeout=900)

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "enquiry": enquiry,
        "categories": categories,
        "current_subcategory_id": enquiry.category_id,
        "current_main_category_id": enquiry.main_category_id,
        "current_category_name": enquiry.category_name,
    }

    # Extract Products list (Only load saved products from DB; un-saved file data requires clicking "Parse Spreadsheet Data")
    db_products = list(LotProduct.objects.filter(lot=enquiry).only("id", "raw_data").order_by("id"))
    is_saved_to_db = len(db_products) > 0 or bool(enquiry.raw_data.get("is_saved_to_db"))

    products_list = []
    if db_products:
        for p in db_products:
            products_list.append(p.raw_data or {})
    elif enquiry.raw_data.get("is_saved_to_db") and enquiry.raw_data.get("products"):
        products_list = enquiry.raw_data.get("products", [])

    cleaned_products = []
    if isinstance(products_list, list):
        row_counter = 1
        for item in products_list:
            p_clean = _clean_lot_product_item(item, row_counter)
            if p_clean is not None:
                cleaned_products.append(p_clean)
                row_counter += 1

    context["products"] = cleaned_products
    context["is_saved_to_db"] = len(cleaned_products) > 0 and is_saved_to_db

    # User / Vendor Data
    vendor = enquiry.vendor
    if not vendor:
        raw_vid = combined_raw.get("vendor_id") or combined_raw.get("user_id") or enquiry.raw_data.get("vendor_id")
        if raw_vid:
            v_clean = _clean_val(raw_vid) or ""
            if v_clean.upper().startswith("USR-"):
                v_clean = v_clean[4:].strip()
            if v_clean.isdigit():
                vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
            if not vendor and raw_vid:
                vendor = VendorDetails.objects.filter(email__iexact=str(_clean_val(raw_vid)).strip()).first()
            if vendor and hasattr(enquiry, 'vendor'):
                enquiry.vendor = vendor
                enquiry.save(update_fields=["vendor"])

    user_data = {
        "vendor_id": "N/A",
        "raw_vendor_id": None,
        "user_id": "N/A",
        "raw_user_id": None,
        "full_name": "N/A",
        "phone_no": "N/A",
        "email": "N/A",
        "company": "N/A",
        "business_location": "N/A",
        "categories_interested": "N/A",
        "industry": "N/A"
    }

    admin_emails_set = set()
    if getattr(enquiry, "admin", None) and getattr(enquiry.admin, "email", None):
        admin_emails_set.add(enquiry.admin.email.strip().lower())
    raw_intake_admin_email = _clean_val(combined_raw.get("intake_admin_email"))
    if raw_intake_admin_email:
        admin_emails_set.add(raw_intake_admin_email.lower())

    vendor_is_admin_acct = False
    if vendor and vendor.email:
        v_email_low = vendor.email.strip().lower()
        if v_email_low in admin_emails_set:
            vendor_is_admin_acct = True
        else:
            admin_map = cache.get("admin_email_id_map_v1")
            if admin_map is None:
                admin_map = {
                    (e or "").strip().lower(): aid
                    for aid, e in AdminDetails.objects.values_list("id", "email")
                    if e
                }
                cache.set("admin_email_id_map_v1", admin_map, timeout=300)
            if v_email_low in admin_map:
                vendor_is_admin_acct = True

    raw_seller_name = _clean_val(combined_raw.get("seller_name") or combined_raw.get("contact_person"))
    raw_seller_phone = _clean_val(combined_raw.get("seller_phone"))
    raw_seller_email = _clean_val(combined_raw.get("seller_email"))
    raw_seller_company = _clean_val(combined_raw.get("seller_company"))
    raw_seller_location = _clean_val(combined_raw.get("seller_location"))

    if vendor:
        user_data["vendor_id"] = vendor.user_id
        user_data["raw_vendor_id"] = vendor.id
        user_data["user_id"] = vendor.user_id
        user_data["raw_user_id"] = vendor.id
        if vendor_is_admin_acct and (raw_seller_name or raw_seller_phone or raw_seller_company or raw_seller_location):
            user_data["full_name"] = raw_seller_name or vendor.full_name or "N/A"
            user_data["phone_no"] = raw_seller_phone or vendor.mobile_number or "N/A"
            if raw_seller_email and raw_seller_email.lower() not in admin_emails_set:
                user_data["email"] = raw_seller_email
            else:
                user_data["email"] = "N/A"
            user_data["company"] = raw_seller_company or "Individual Seller"
            user_data["business_location"] = raw_seller_location or "N/A"
            user_data["categories_interested"] = "N/A"
            user_data["industry"] = "N/A"
        else:
            user_data["full_name"] = raw_seller_name or vendor.full_name or "N/A"
            user_data["phone_no"] = raw_seller_phone or vendor.mobile_number or "N/A"
            user_data["email"] = (
                raw_seller_email
                if (raw_seller_email and raw_seller_email.lower() not in admin_emails_set)
                else (vendor.email or "N/A")
            )
            user_data["company"] = raw_seller_company or vendor.company_name or ("Individual Seller" if str(getattr(vendor, 'account_entity_type', '')).upper() == "INDIVIDUAL" else "N/A")
            user_data["business_location"] = raw_seller_location or vendor.business_location or vendor.business_address or "N/A"
            cat_list = getattr(vendor, "category_interested_list", None)
            if cat_list:
                cat_val = ", ".join(cat_list)
            elif vendor.category_interested:
                cat_val = ", ".join(vendor.category_interested) if isinstance(vendor.category_interested, list) else str(vendor.category_interested)
            else:
                cat_val = "N/A"
            user_data["categories_interested"] = cat_val
            user_data["industry"] = cat_val
    else:
        raw_vid = combined_raw.get("vendor_id") or combined_raw.get("user_id") or enquiry.raw_data.get("vendor_id")
        if raw_vid:
            user_data["vendor_id"] = _clean_val(raw_vid) or "N/A"
            user_data["user_id"] = user_data["vendor_id"]
        if raw_seller_name:
            user_data["full_name"] = raw_seller_name
        if raw_seller_phone:
            user_data["phone_no"] = raw_seller_phone
        if raw_seller_email:
            user_data["email"] = raw_seller_email
        if raw_seller_company:
            user_data["company"] = raw_seller_company
        if raw_seller_location:
            user_data["business_location"] = raw_seller_location

    admin_obj = getattr(enquiry, 'admin', None)
    if not admin_obj and hasattr(enquiry, 'raw_data') and isinstance(enquiry.raw_data, dict):
        raw_aid = enquiry.raw_data.get('admin_id') or enquiry.raw_data.get('intake_admin_id')
        if raw_aid:
            raw_aid_clean = str(raw_aid).strip().replace("ADM-", "")
            if raw_aid_clean.isdigit():
                admin_obj = AdminDetails.objects.filter(id=int(raw_aid_clean)).first()

    intake_channel = getattr(enquiry, 'intake_channel', '')
    if not intake_channel and hasattr(enquiry, 'raw_data') and isinstance(enquiry.raw_data, dict):
        intake_channel = enquiry.raw_data.get("intake_channel", "")

    context["user_data"] = user_data
    context["assisted_by_admin"] = admin_obj
    context["intake_channel"] = intake_channel

    # Batch Data Construction
    # Category Breakdown
    cat_val = None
    if enquiry.category_allocations:
        if isinstance(enquiry.category_allocations, list):
            cats = []
            for c in enquiry.category_allocations:
                if isinstance(c, dict) and (c.get("category") or c.get("category_name")):
                    # Prefer 'category' key, fallback to 'category_name'
                    name = c.get("category") or c.get("category_name")
                    # Allocation can be under 'percentage', 'allocation', or misspelled 'alocation'
                    pct = c.get("percentage") or c.get("allocation") or c.get("alocation")
                    if pct:
                        pct_clean = str(pct).strip().rstrip("%").strip()
                        cats.append(f"{name} ({pct_clean}%)")
                    else:
                        cats.append(name)
                elif isinstance(c, str):
                    cats.append(c.replace("%%", "%"))
            if cats:
                cat_val = ", ".join(cats)
    if not cat_val:
        cat_val = combined_raw.get("category_breakdown") or combined_raw.get("primary_category") or combined_raw.get("category_allocations") or combined_raw.get("category") or combined_raw.get("subcategory")
    if cat_val and isinstance(cat_val, str):
        cat_val = cat_val.replace("%%", "%")

    # Distinct SKUs & Total Units
    skus_val = enquiry.number_of_distinct_skus if enquiry.number_of_distinct_skus else (combined_raw.get("number_of_distinct_skus") or combined_raw.get("distinct_skus") or combined_raw.get("skus"))
    units_val = enquiry.total_units_quantity if enquiry.total_units_quantity else (combined_raw.get("total_units_quantity") or combined_raw.get("total_units") or combined_raw.get("total_quantity") or combined_raw.get("quantity") or combined_raw.get("units"))

    skus_clean = _clean_val(skus_val)
    if (not skus_clean or skus_clean == "0") and products_list:
        skus_clean = str(len(products_list))

    units_clean = _clean_val(units_val)
    if (not units_clean or units_clean == "0") and products_list:
        tot_q = 0
        for p in products_list:
            try:
                tot_q += int(p.get("quantity") or p.get("available_quantity") or 0)
            except (ValueError, TypeError):
                pass
        if tot_q > 0:
            units_clean = str(tot_q)

    # Robust float extractor for any currency/numeric string (handles $, USD, commas, spaces)
    def _clean_num(v):
        if v is None:
            return 0.0
        import re
        c = re.sub(r'[^\d.-]', '', str(v).strip())
        if c and c not in ('.', '-', '-.'):
            try:
                return float(c)
            except (ValueError, TypeError):
                pass
        return 0.0

    # Extract MSRP
    msrp_num = 0.0
    if enquiry.total_est_retail_value_msrp and float(enquiry.total_est_retail_value_msrp) > 0:
        msrp_num = float(enquiry.total_est_retail_value_msrp)
    else:
        for k in ("total_est_retail_value_msrp", "total_retail", "msrp", "retail_price", "total_price"):
            n = _clean_num(combined_raw.get(k))
            if n > 0:
                msrp_num = n
                break

    raw_offer_str = _clean_val(enquiry.offer) or _clean_val(combined_raw.get("offer")) or ""

    # Open for offers detection: true ONLY if explicitly flagged as open_for_offers,
    # OR if liquidation price is 0/empty AND offer text specifies open to offers/negotiable.
    # Note: allow_counter_offers is a negotiation setting for ANY lot, NOT "Open for Offers" mode!
    explicit_open_for_offers = (
        bool(getattr(enquiry, "open_for_offers", False))
        or str(combined_raw.get("open_for_offers", "")).lower() in ("true", "1", "yes", "t", "on")
    )
    has_liquidation_payout = (
        (enquiry.ask_price_surplus_payout is not None and float(enquiry.ask_price_surplus_payout) > 0)
        or _clean_num(combined_raw.get("ask_price_surplus_payout") or combined_raw.get("liquidation_price") or combined_raw.get("liquidating_price")) > 0
    )

    is_open_to_offer = False
    if explicit_open_for_offers:
        is_open_to_offer = True
    elif not has_liquidation_payout:
        if enquiry.offer and any(kw in str(enquiry.offer).lower() for kw in ("open to offer", "open for offer", "open for offers", "accepting offer", "make an offer", "negotiable")):
            is_open_to_offer = True

    if is_open_to_offer:
        # For Open for Offers: Liquidation price is not needed (0/None and hidden in UI)
        liq_num = 0.0
        offer_val = raw_offer_str or "Open for Offers"
        # Price is MSRP directly (no 10% platform markup on lots)
        price_num = round(msrp_num, 2) if msrp_num > 0 else 0.0
    else:
        # Extract Liquidation Price (payout to seller)
        liq_num = 0.0
        if enquiry.ask_price_surplus_payout and float(enquiry.ask_price_surplus_payout) > 0:
            liq_num = float(enquiry.ask_price_surplus_payout)
        else:
            for k in ("ask_price_surplus_payout", "liquidation_price", "liquidating_price", "asking_price", "target_price"):
                n = _clean_num(combined_raw.get(k))
                if n > 0:
                    liq_num = n
                    break

        # If liquidation price is missing but we have MSRP and Offer % (e.g. 60% Off MSRP)
        if liq_num <= 0 and msrp_num > 0 and raw_offer_str and "%" in raw_offer_str:
            import re
            pct_match = re.search(r"(\d+(\.\d+)?)%", raw_offer_str)
            if pct_match:
                try:
                    discount_pct_val = float(pct_match.group(1))
                    if 0 < discount_pct_val < 100:
                        liq_num = round(msrp_num * (1.0 - (discount_pct_val / 100.0)), 2)
                except Exception:
                    pass

        # If liquidation price is STILL missing but combined_raw has "price"
        if liq_num <= 0:
            n = _clean_num(combined_raw.get("price") or combined_raw.get("current_price"))
            if n > 0:
                liq_num = n

        # Offer dynamically calculated by MSRP and liquidation price (min 60% off policy, NO 10% in offer)
        if msrp_num > 0 and liq_num > 0 and msrp_num > liq_num:
            calc_discount = round(((msrp_num - liq_num) / msrp_num) * 100)
            offer_val = f"{calc_discount}% Off MSRP"
        elif raw_offer_str:
            offer_val = raw_offer_str
        else:
            offer_val = "60% Off MSRP"

        # Price = Liquidation Price (no 10% platform markup on lots)
        if liq_num > 0:
            price_num = round(liq_num, 2)
        elif msrp_num > 0:
            price_num = round(msrp_num, 2)
        else:
            price_num = 0.0

    msrp_val = round(msrp_num, 2) if msrp_num > 0 else None
    liq_val = round(liq_num, 2) if liq_num > 0 else None
    price_val = round(price_num, 2) if price_num > 0 else None

    formatted_msrp = f"{msrp_num:,.2f}" if msrp_num > 0 else None
    formatted_liq = f"{liq_num:,.2f}" if liq_num > 0 else None
    formatted_price = f"{price_num:,.2f}" if price_num > 0 else None
    implied_ask_str = formatted_liq

    # Media URL
    raw_media = combined_raw.get("media") or combined_raw.get("media_files") or combined_raw.get("images") or combined_raw.get("image") or combined_raw.get("product_and_warehouse_images_or_videos")
    media_url = _extract_media_url(raw_media)
    if media_url:
        media_url = resolve_media_url(media_url)

    country_clean = (
        _clean_val(enquiry.inventory_country)
        or _clean_val(combined_raw.get("inventory_country"))
        or _clean_val(combined_raw.get("country"))
        or _clean_val(combined_raw.get("warehouse_country"))
        or _clean_val(combined_raw.get("country_of_origin"))
        or _clean_val(combined_raw.get("location_country"))
    )
    if not country_clean and enquiry.inventory_location:
        loc_str = str(enquiry.inventory_location).strip()
        if "," in loc_str:
            parts = [p.strip() for p in loc_str.split(",") if p.strip()]
            if len(parts) >= 2:
                country_clean = parts[-1]

    listing_title_clean = (
        _clean_val(enquiry.title)
        or _clean_val(combined_raw.get("listing_title"))
        or _clean_val(combined_raw.get("title"))
        or _clean_val(combined_raw.get("lot_title"))
        or _clean_val(combined_raw.get("name"))
        or ""
    )

    key_brands_clean = (
        _clean_val(enquiry.key_brands_included)
        or _clean_val(combined_raw.get("key_brands_included"))
        or _clean_val(combined_raw.get("key_brands"))
        or _clean_val(combined_raw.get("brands"))
        or _clean_val(combined_raw.get("brand"))
        or ""
    )

    batch_data = {
        "title": listing_title_clean,
        "listing_title": listing_title_clean,
        "key_brands": key_brands_clean,
        "key_brands_included": key_brands_clean,
        "category_breakdown": _clean_val(cat_val),
        "shipping_size": _clean_val(enquiry.shipping_size or enquiry.lot_size or combined_raw.get("shipping_size") or combined_raw.get("lot_size") or combined_raw.get("load_type") or combined_raw.get("pallet_count")),
        "stock_condition": _clean_val(enquiry.condition or combined_raw.get("stock_condition") or combined_raw.get("condition") or combined_raw.get("product_condition")),
        "inventory_age": _clean_val(enquiry.inventory_stock_age or combined_raw.get("inventory_stock_age") or combined_raw.get("inventory_age") or combined_raw.get("stock_age") or combined_raw.get("age")),
        "distinct_skus": skus_clean,
        "total_units": units_clean,
        "notes": _clean_val(enquiry.description or combined_raw.get("reason_to_sell") or combined_raw.get("notes") or combined_raw.get("description") or combined_raw.get("packaging_notes")),
        "msrp": _clean_val(msrp_val),
        "formatted_msrp": formatted_msrp,
        "currency": _clean_val(enquiry.currency) or _clean_val(combined_raw.get("currency")) or "USD",
        "liquidation_price": _clean_val(liq_val),
        "formatted_liquidation_price": formatted_liq,
        "price": _clean_val(price_val),
        "formatted_price": formatted_price,
        "offer": offer_val,
        "implied_ask": implied_ask_str,
        "open_to_offer": is_open_to_offer,
        "open_for_offers": is_open_to_offer,
        "media": media_url,
        "shipping_terms": _clean_val(enquiry.shipping_terms or combined_raw.get("shipping_terms")),
        "load_type": _clean_val(enquiry.load_type or combined_raw.get("load_type")),
        "total_weight": _clean_val(enquiry.total_weight or combined_raw.get("total_weight")),
        "pallet_count": _clean_val(enquiry.pallet_count or combined_raw.get("pallet_count")),
        "source_type": _clean_val(enquiry.source_type or combined_raw.get("source_type")),
        "primary_unit_type": _clean_val(enquiry.primary_unit_type),
        "inventory_location": _clean_val(enquiry.inventory_location) or _clean_val(combined_raw.get("inventory_location")),
        "inventory_country": country_clean,
        "sale_method": _clean_val(enquiry.sale_method),
        "third_party_cert": bool(enquiry.third_party_certificate_available),
        "third_party_docs": enquiry.third_party_documents if isinstance(enquiry.third_party_documents, list) else [],
        "excluded_countries": enquiry.excluded_export_countries if isinstance(enquiry.excluded_export_countries, list) else [],
    }

    context["batch_data"] = batch_data

    # Normalize and resolve warehouse images URLs (cover image guaranteed first)
    import urllib.parse
    expanded_imgs = enquiry.get_ordered_warehouse_images()
    raw_cover = str(enquiry.cover_image or "").strip()
    raw_cover_unquoted = urllib.parse.unquote(raw_cover) if raw_cover else ""

    normalized_warehouse_images = []
    cover_assigned = False
    for img_str in expanded_imgs:
        if not img_str:
            continue

        # Clean path and friendly filename (never show AWS presigned query parameters, and unquote for display)
        clean_path = urllib.parse.unquote(urllib.parse.unquote(img_str.split("?")[0]))
        filename = clean_path.replace("\\", "/").split("/")[-1]
        full_url = resolve_media_url(img_str)
        is_vid = any(clean_path.lower().endswith(ext) for ext in (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v"))

        is_cover = False
        if not is_vid and not cover_assigned:
            if raw_cover:
                if img_str == raw_cover or urllib.parse.unquote(img_str) == raw_cover_unquoted:
                    is_cover = True
                    cover_assigned = True
            else:
                is_cover = True
                cover_assigned = True

        normalized_warehouse_images.append({
            "url": full_url,
            "name": filename,
            "raw": img_str,
            "is_video": is_vid,
            "is_cover": is_cover,
        })

    if not cover_assigned:
        for item in normalized_warehouse_images:
            if not item["is_video"]:
                item["is_cover"] = True
                break

    context["warehouse_images"] = normalized_warehouse_images
    context["first_lot_media"] = normalized_warehouse_images[0] if normalized_warehouse_images else None

    # Every field on the Lot model, rendered generically for the detail page
    all_lot_fields = []
    for f in enquiry._meta.fields:
        raw_val = getattr(enquiry, f.name, None)
        if f.name == "vendor":
            display = (raw_val.company_name or raw_val.full_name or raw_val.email) if raw_val else None
            kind = "text"
        elif f.choices:
            display = enquiry._get_FIELD_display(f)
            kind = "text"
        elif isinstance(raw_val, bool):
            display = raw_val
            kind = "bool"
        elif isinstance(raw_val, (list, dict)):
            if f.name == "raw_data":
                display = json.dumps(raw_val, indent=2, default=str)
                kind = "json"
            elif f.name in ("warehouse_images", "third_party_documents"):
                display = raw_val
                kind = "links"
            elif f.name == "category_allocations":
                display = [
                    f"{(c.get('category_name') or c.get('category') or '')} - {(c.get('alocation') or c.get('allocation') or c.get('percentage') or '')}"
                    for c in raw_val if isinstance(c, dict)
                ] or [str(c) for c in raw_val]
                kind = "list"
            else:
                display = [str(x) for x in raw_val] if isinstance(raw_val, list) else json.dumps(raw_val, default=str)
                kind = "list" if isinstance(raw_val, list) else "json"
        elif f.name == "file":
            display = raw_val.url if raw_val else None
            kind = "link"
        elif raw_val in (None, ""):
            display = None
            kind = "text"
        else:
            display = str(raw_val)
            kind = "text"
        all_lot_fields.append({
            "name": f.name,
            "label": str(f.verbose_name).replace("_", " ").title(),
            "value": display,
            "kind": kind,
        })
    context["all_lot_fields"] = all_lot_fields

    # Extra Data dynamic fields (strictly exclude vendor/seller details already presented in the top Vendor card)
    ignore_keys = {
        "products", "manifest_items", "manifest_file", "lot_details", "details",
        "is_saved_to_db", "parse_summary", "is_valid", "row_errors", "missing_mandatory_columns",
        "file_url", "file", "document", "excel_file", "media_files", "product_and_warehouse_images_or_videos",
        "warehouse_images", "warehouse_image", "warehouse_imgs", "wh_images", "photos",
        "product_and_warehouse_images", "product_images", "product_image",
        "intake_admin_name", "intake_admin_email", "intake_admin_id", "intake_admin",
        "admin_name", "admin_email", "admin_id", "admin_user", "admin_username", "assigned_admin", "assigned_admin_name", "assigned_admin_id", "intake_channel",
        "category_allocations", "excluded_export_countries", "third_party_documents",
        "full_name", "name", "contact_person", "phone", "phone_no", "phone_number", "email", "e_mail",
        "company", "company_name", "vendor_id", "user_id", "location", "inventory_location", "business_location", "industry",
        "seller_name", "seller_company", "seller_phone", "seller_email", "seller_location", "seller_contact",
        "seller_city", "seller_country", "seller_address", "seller_notes", "seller_id",
        "vendor_name", "vendor_company", "vendor_phone", "vendor_email", "vendor_location", "vendor_id", "user_id",
        "admin_username", "admin_name", "admin_email", "admin_id", "intake_channel", "intake_notes",
        "inventory_city", "inventory_country",
        "title", "lot_title", "description", "notes", "category", "primary_category",
        "category_breakdown", "stock_condition", "condition", "inventory_age", "inventory_stock_age", "age",
        "distinct_skus", "number_of_distinct_skus", "total_units", "total_units_quantity", "quantity", "units",
        "key_brands", "key_brands_included", "brands", "brand", "shipping_size", "lot_size", "load_type", "pallet_count",
        "msrp", "total_est_retail_value_msrp", "retail_price", "liquidation_price", "ask_price_surplus_payout", "target_price",
        "asking_price", "open_to_offer", "allow_counter_offers", "currency", "media", "images", "image", "raw_vendor_id", "raw_user_id"
    }

    extra_data = {}
    for k, v in combined_raw.items():
        k_norm = str(k).lower().replace(" ", "_").replace("-", "_")
        if k_norm in ignore_keys or str(k) in ignore_keys:
            continue
        # Exclude internal admin keys, seller/vendor contact details (already shown in top Vendor card), image fields, and credentials
        if any(term in k_norm for term in (
            "warehouse_image", "intake_admin", "admin_name", "admin_email", "admin_id", "admin_username", "admin_user",
            "seller_", "vendor_", "intake_", "assigned_admin",
            "password", "token", "secret", "credential"
        )):
            continue

        v_cleaned = _clean_val(v)
        if v_cleaned is not None and not isinstance(v_cleaned, (dict, list)):
            v_str = str(v_cleaned).strip()
            # Do not display raw URLs, presigned S3/R2 links, or media filenames as text specs
            if (
                v_str.startswith(("http://", "https://", "/media/")) or
                "X-Amz-" in v_str or
                any(v_str.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".pdf", ".xlsx", ".csv"))
            ):
                continue
            display_label = str(k).replace("_", " ").replace("-", " ").strip().title()
            extra_data[display_label] = v_cleaned

    context["extra_data"] = extra_data

    from .warehouse_explorer import get_lot_warehouse_explorer_data
    explorer_data = get_lot_warehouse_explorer_data(enquiry, items_override=cleaned_products if cleaned_products else None)
    context["explorer_data"] = explorer_data

    return render(request, "lot_enquiry_detail.html", context)


@api_view(["POST"])
def save_lot_products_api(request, enquiry_id):
    """
    Saves extracted Excel products into the database (LotProduct records & raw_data).
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response(
            {"success": False, "message": "Unauthorized admin session."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    from .models import Lot, LotProduct
    try:
        enquiry = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response(
            {"success": False, "message": "Lot enquiry not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    products_data = request.data.get("products", [])

    # If products data not provided in body, parse attached file on server
    if not products_data and enquiry.file:
        try:
            from lots.importer import parse_spreadsheet
            enquiry.file.open('rb')
            parse_res = parse_spreadsheet(enquiry.file)
            products_data = parse_res.get("all_items", [])
        except Exception as e:
            return Response(
                {"success": False, "message": f"Error parsing Excel file: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    if not products_data and enquiry.raw_data.get("products"):
        products_data = enquiry.raw_data.get("products")

    if not products_data:
        return Response(
            {"success": False, "message": "No product data found to save to database."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Save to database in bulk (eliminates per-row queries and savepoints)
    from django.db import transaction
    from .models import allocate_lot_product_ids

    clean_saved_products = []
    pending_rows = []

    for item in products_data:
        p_clean = _clean_lot_product_item(item, len(clean_saved_products) + 1)
        if not p_clean:
            continue
        p_name = p_clean.get("product_name") or "-"
        p_qty = p_clean.get("available_quantity") or 1
        try:
            p_qty = max(0, int(float(p_qty)))
        except (ValueError, TypeError):
            p_qty = 1
        p_cond = p_clean.get("product_condition") or "Surplus"

        clean_saved_products.append(p_clean)
        pending_rows.append((str(p_name)[:255], p_qty, str(p_cond)[:255], p_clean))

    with transaction.atomic():
        LotProduct.objects.filter(lot=enquiry).delete()
        if pending_rows:
            allocated_ids = allocate_lot_product_ids(len(pending_rows))
            lot_product_objs = [
                LotProduct(
                    lot=enquiry,
                    product_id=blk_id,
                    product_name=p_name,
                    quantity=p_qty,
                    condition=p_cond,
                    raw_data=p_clean,
                )
                for (p_name, p_qty, p_cond, p_clean), blk_id in zip(pending_rows, allocated_ids)
            ]
            LotProduct.objects.bulk_create(lot_product_objs, batch_size=500)
    saved_count = len(clean_saved_products)

    if not isinstance(enquiry.raw_data, dict):
        enquiry.raw_data = {}

    enquiry.raw_data["products"] = clean_saved_products
    enquiry.raw_data["is_saved_to_db"] = True
    enquiry.save()

    from .warehouse_explorer import get_lot_warehouse_explorer_data
    explorer_data = get_lot_warehouse_explorer_data(enquiry)

    return Response({
        "success": True,
        "message": f"Successfully saved {saved_count} products to database.",
        "saved_count": saved_count,
        "explorer_data": explorer_data,
        "is_saved_to_db": True,
    })


@api_view(["GET"])
def lot_warehouse_explorer_admin_api(request, enquiry_id):
    """
    Admin API endpoint to retrieve full Virtual Warehouse Explorer data and metrics for a Lot.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Lot
    from .warehouse_explorer import get_lot_warehouse_explorer_data

    try:
        lot = Lot.objects.get(id=enquiry_id)
    except Lot.DoesNotExist:
        return Response({"success": False, "message": "Lot not found."}, status=status.HTTP_404_NOT_FOUND)

    data = get_lot_warehouse_explorer_data(lot)
    return Response(data, status=status.HTTP_200_OK)


def manage_users_view(request):
    """
    Dedicated view for listing registered users (VendorDetails)
    with per-user RFQ request, Product, and Lot counts.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.db.models import Count
    from AdminApp.models import Lot, Product, RfqEnquiry, VendorDetails

    search_query = request.GET.get("q", "").strip()
    type_filter = request.GET.get("type", "").strip()
    status_filter = request.GET.get("status", "").strip()

    # Global KPI stats across all users in a single SQL aggregate query
    vendor_stats = VendorDetails.objects.aggregate(
        total_users=Count("id"),
        sellers_only=Count("id", filter=Q(user_type="SELLER")),
        buyers_only=Count("id", filter=Q(user_type="BUYER")),
        both=Count("id", filter=Q(user_type="BOTH")),
        active=Count("id", filter=Q(status=True)),
        inactive=Count("id", filter=Q(status=False)),
    )

    vendor_queryset = VendorDetails.objects.all().order_by("-created_at")
    if search_query:
        q_filter = (
            Q(full_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(company_name__icontains=search_query) |
            Q(mobile_number__icontains=search_query) |
            Q(country__icontains=search_query) |
            Q(business_location__icontains=search_query)
        )
        sq_upper = search_query.upper()
        if sq_upper.startswith("USR-") and sq_upper[4:].isdigit():
            q_filter |= Q(id=int(sq_upper[4:]))
        elif search_query.isdigit():
            q_filter |= Q(id=int(search_query))
        vendor_queryset = vendor_queryset.filter(q_filter)

    if type_filter and type_filter.lower() != "all":
        vendor_queryset = vendor_queryset.filter(user_type__iexact=type_filter)

    if status_filter and status_filter.lower() != "any":
        if status_filter.lower() == "active":
            vendor_queryset = vendor_queryset.filter(status=True)
        elif status_filter.lower() == "inactive":
            vendor_queryset = vendor_queryset.filter(status=False)

    is_unfiltered = (
        not search_query
        and (not type_filter or type_filter.lower() == "all")
        and (not status_filter or status_filter.lower() == "any")
    )
    paginator = _PrecountedPaginator(
        vendor_queryset,
        25,
        precomputed_count=(vendor_stats["total_users"] or 0) if is_unfiltered else None,
    )
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)
    page_vendors = list(page_obj.object_list)
    page_vendor_ids = [v.id for v in page_vendors]
    page_vendor_emails = [
        v.email.strip().lower() for v in page_vendors if getattr(v, "email", None) and v.email.strip()
    ]

    product_counts = {}
    lot_counts = {}
    rfq_counts_by_vendor_id = {}
    rfq_unlinked_by_email = {}
    if page_vendor_ids:
        product_counts = {
            row["vendor_id"]: row["c"]
            for row in Product.objects.filter(vendor_id__in=page_vendor_ids)
            .values("vendor_id")
            .annotate(c=Count("id"))
        }
        lot_counts = {
            row["vendor_id"]: row["c"]
            for row in Lot.objects.filter(vendor_id__in=page_vendor_ids)
            .values("vendor_id")
            .annotate(c=Count("id"))
        }
        rfq_filter = Q(buyer_id__in=page_vendor_ids)
        if page_vendor_emails:
            email_q = Q()
            for em in page_vendor_emails:
                email_q |= Q(email__iexact=em)
            rfq_filter |= (Q(buyer_id__isnull=True) & email_q)
        for buyer_id, rfq_email in RfqEnquiry.objects.filter(rfq_filter).values_list("buyer_id", "email"):
            if buyer_id:
                rfq_counts_by_vendor_id[buyer_id] = rfq_counts_by_vendor_id.get(buyer_id, 0) + 1
            elif rfq_email:
                e_low = rfq_email.strip().lower()
                if e_low:
                    rfq_unlinked_by_email[e_low] = rfq_unlinked_by_email.get(e_low, 0) + 1

    users_list = []
    from .report_analytics import is_valid_company

    for vendor in page_vendors:
        u_type = "Buyer"
        if vendor.user_type == "SELLER":
            u_type = "Seller"
        elif vendor.user_type == "BOTH":
            u_type = "Both"

        is_active = vendor.status
        name = vendor.full_name or vendor.email or "-"
        email = vendor.email or ""
        company = vendor.company_name.strip() if is_valid_company(vendor.account_entity_type, vendor.company_name) else "-"
        phone = vendor.mobile_number or "-"
        country = getattr(vendor, "country", None) or "-"
        business_location = getattr(vendor, "business_location", None) or "-"
        entity_type = vendor.get_account_entity_type_display() if hasattr(vendor, "get_account_entity_type_display") else vendor.account_entity_type

        cat_list = vendor.category_interested_list if hasattr(vendor, "category_interested_list") else []
        cat_display = ", ".join(cat_list) if cat_list else (str(vendor.category_interested) if vendor.category_interested else "-")

        rfq_count = rfq_counts_by_vendor_id.get(vendor.id, 0) + rfq_unlinked_by_email.get(email.strip().lower(), 0)
        product_count = product_counts.get(vendor.id, 0)
        lot_count = lot_counts.get(vendor.id, 0)

        users_list.append({
            "id": vendor.id,
            "vendor_id": vendor.vendor_id,
            "user_id": vendor.vendor_id,
            "formatted_id": vendor.vendor_id,
            "username": vendor.username,
            "name": name,
            "email": email,
            "type": u_type,
            "company": company,
            "country": country,
            "business_location": business_location,
            "phone": phone,
            "entity_type": entity_type,
            "business_type": vendor.business_type or "-",
            "business_address": vendor.business_address or "-",
            "tax_registration_number": vendor.tax_registration_number or "-",
            "category_interested": cat_display,
            "rfq_count": rfq_count,
            "product_count": product_count,
            "lot_count": lot_count,
            "status": "Active" if is_active else "Inactive",
            "joined": vendor.created_at,
        })

    page_obj.object_list = users_list

    context = {
        "admin": admin_user,
        "users": page_obj,
        "page_obj": page_obj,
        "search_query": search_query,
        "type_filter": type_filter,
        "status_filter": status_filter,
        "stats": {
            "total_users": vendor_stats["total_users"] or 0,
            "sellers_only": vendor_stats["sellers_only"] or 0,
            "buyers_only": vendor_stats["buyers_only"] or 0,
            "both": vendor_stats["both"] or 0,
            "active": vendor_stats["active"] or 0,
            "inactive": vendor_stats["inactive"] or 0,
        }
    }
    return render(request, "users_list.html", context)


@api_view(["POST", "DELETE"])
def delete_user_api(request, user_id):
    """
    Deletes a registered user (VendorDetails) by user_id.
    Requires authenticated admin session.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response(
            {"success": False, "message": "Unauthorized admin session."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    from AdminApp.models import VendorDetails
    try:
        vendor = VendorDetails.objects.get(id=user_id)
        user_name = vendor.username
        vendor.delete()
        if not VendorDetails.objects.exists():
            try:
                from django.db import connection
                with connection.cursor() as cursor:
                    cursor.execute("SELECT setval('vendor_details_id_seq', 1, false);")
            except Exception:
                pass
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.content_type == "application/json" or request.method == "DELETE":
            return Response(
                {"success": True, "message": f"User '{user_name}' deleted successfully."},
                status=status.HTTP_200_OK,
            )
        return redirect("manage_users")
    except VendorDetails.DoesNotExist:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.content_type == "application/json" or request.method == "DELETE":
            return Response(
                {"success": False, "message": "User not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return redirect("manage_users")
    except Exception as e:
        if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.content_type == "application/json" or request.method == "DELETE":
            return Response(
                {"success": False, "message": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return redirect("manage_users")


def manage_admins_view(request):
    """
    SuperAdmin interface to review, approve, activate, or deactivate admin accounts.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"
    if not is_super:
        messages.error(request, "Access restricted to SuperAdmin accounts only.")
        return redirect("adminDashBoard")

    admin_qs = AdminDetails.objects.all().order_by("-created_at")
    q = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip().lower()

    if q:
        admin_qs = admin_qs.filter(
            Q(username__icontains=q) |
            Q(email__icontains=q) |
            Q(full_name__icontains=q)
        )

    if status_filter == "pending":
        admin_qs = admin_qs.filter(status=False)
    elif status_filter == "active":
        admin_qs = admin_qs.filter(status=True)
    elif status_filter == "inactive":
        admin_qs = admin_qs.filter(status=False)

    admin_agg = AdminDetails.objects.aggregate(
        total=Count("id"),
        pending=Count("id", filter=Q(status=False)),
        active=Count("id", filter=Q(status=True)),
    )
    total_admins = admin_agg["total"] or 0
    pending_admins = admin_agg["pending"] or 0
    active_admins = admin_agg["active"] or 0

    context = {
        "admin": admin_user,
        "is_super_admin": True,
        "admins": admin_qs,
        "search_query": q,
        "status_filter": status_filter,
        "pending_admins_count": pending_admins,
        "stats": {
            "total_admins": total_admins,
            "pending_admins": pending_admins,
            "active_admins": active_admins,
        }
    }
    return render(request, "manage_admins.html", context)


@api_view(["POST"])
def toggle_admin_status_api(request, admin_id):
    """
    Allows SuperAdmin to approve / activate or deactivate an admin account.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"
    if not is_super:
        return Response({"success": False, "message": "SuperAdmin authorization required."}, status=status.HTTP_403_FORBIDDEN)

    try:
        target_admin = AdminDetails.objects.get(id=admin_id)
        if target_admin.id == getattr(admin_user, "id", None):
            return Response({"success": False, "message": "You cannot change your own SuperAdmin status."}, status=status.HTTP_400_BAD_REQUEST)

        action = request.data.get("action", "").lower()
        if action in ("approve", "activate"):
            target_admin.status = True
        elif action in ("deactivate", "reject"):
            target_admin.status = False
        else:
            target_admin.status = not target_admin.status

        target_admin.session_version = (target_admin.session_version or 1) + 1
        target_admin.save(update_fields=["status", "session_version", "updated_at"])

        try:
            from .services import create_admin_notification
            if target_admin.status:
                create_admin_notification(
                    title="Account Approved",
                    message=f"Admin account for '{target_admin.full_name or target_admin.username}' has been approved and activated.",
                    notification_type="APPROVAL",
                    action_url="/admin/dashboard/",
                    target_admin=target_admin,
                )
            else:
                create_admin_notification(
                    title="Account Deactivated",
                    message=f"Admin account for '{target_admin.full_name or target_admin.username}' has been deactivated.",
                    notification_type="SYSTEM",
                    action_url="/admin/login/",
                    target_admin=target_admin,
                )
        except Exception:
            pass

        status_text = "Approved & Active" if target_admin.status else "Pending Approval / Inactive"
        return Response({
            "success": True,
            "message": f"Admin '{target_admin.full_name or target_admin.username}' is now {status_text}.",
            "new_status": target_admin.status
        }, status=status.HTTP_200_OK)
    except AdminDetails.DoesNotExist:
        return Response({"success": False, "message": "Admin account not found."}, status=status.HTTP_404_NOT_FOUND)


def _get_admin_notifications_qs(admin_user):
    from .models import AdminNotification
    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"
    if is_super:
        return AdminNotification.objects.select_related("admin").filter(
            Q(admin=admin_user) | Q(for_superadmins_only=True) | Q(admin__isnull=True)
        )
    else:
        return AdminNotification.objects.select_related("admin").filter(
            Q(admin=admin_user) | (Q(admin__isnull=True) & Q(for_superadmins_only=False))
        )


def admin_notifications_page(request):
    """
    Renders notifications management center for admins.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"
    base_qs = _get_admin_notifications_qs(admin_user)
    notif_agg = base_qs.aggregate(
        total_count=Count("id"),
        unread_count=Count("id", filter=Q(is_read=False)),
        listing_count=Count("id", filter=Q(notification_type="LISTING") | Q(title__icontains="Lot")),
        rfq_count=Count("id", filter=Q(notification_type="RFQ") | Q(title__icontains="RFQ")),
        enquiry_count=Count("id", filter=Q(notification_type="ENQUIRY") | Q(title__icontains="Product")),
    )
    total_count = notif_agg["total_count"] or 0
    unread_count = notif_agg["unread_count"] or 0
    listing_count = notif_agg["listing_count"] or 0
    rfq_count = notif_agg["rfq_count"] or 0
    enquiry_count = notif_agg["enquiry_count"] or 0

    filter_type = request.GET.get("filter", "all").lower()
    search_q = request.GET.get("q", "").strip()

    notif_qs = base_qs
    if search_q:
        notif_qs = notif_qs.filter(Q(title__icontains=search_q) | Q(message__icontains=search_q))

    if filter_type == "unread":
        notif_qs = notif_qs.filter(is_read=False)
    elif filter_type == "listing":
        notif_qs = notif_qs.filter(Q(notification_type="LISTING") | Q(title__icontains="Lot"))
    elif filter_type == "rfq":
        notif_qs = notif_qs.filter(Q(notification_type="RFQ") | Q(title__icontains="RFQ"))
    elif filter_type == "enquiry":
        notif_qs = notif_qs.filter(Q(notification_type="ENQUIRY") | Q(title__icontains="Product"))

    context = {
        "admin": admin_user,
        "is_super_admin": is_super,
        "notifications": notif_qs[:100],
        "filter_type": filter_type,
        "search_q": search_q,
        "total_count": total_count,
        "unread_count": unread_count,
        "listing_count": listing_count,
        "rfq_count": rfq_count,
        "enquiry_count": enquiry_count,
    }
    return render(request, "notifications.html", context)


@api_view(["GET"])
def admin_notifications_api(request):
    """
    Returns unread count, total count, and latest notifications list for the top navbar bell dropdown.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized."}, status=status.HTTP_401_UNAUTHORIZED)

    notif_qs = _get_admin_notifications_qs(admin_user)
    agg_counts = notif_qs.aggregate(
        unread_count=Count("id", filter=Q(is_read=False)),
        total_count=Count("id"),
    )
    unread_count = agg_counts["unread_count"] or 0
    total_count = agg_counts["total_count"] or 0

    filter_mode = request.GET.get("filter", "all").lower()
    if filter_mode == "unread":
        recent_notifs = notif_qs.filter(is_read=False)[:25]
    else:
        recent_notifs = notif_qs[:25]

    from .serializers import AdminNotificationSerializer
    return Response({
        "success": True,
        "unread_count": unread_count,
        "total_count": total_count,
        "notifications": AdminNotificationSerializer(recent_notifs, many=True).data,
    }, status=status.HTTP_200_OK)


@api_view(["POST"])
def admin_mark_notification_read_api(request, notification_id):
    """
    Marks a single notification as read or toggles read state.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import AdminNotification
    notif_qs = _get_admin_notifications_qs(admin_user)
    try:
        notif = notif_qs.get(id=notification_id)
        if request.data and "is_read" in request.data:
            notif.is_read = bool(request.data.get("is_read"))
        else:
            notif.is_read = True
        notif.save(update_fields=["is_read"])
        unread_count = notif_qs.filter(is_read=False).count()
        return Response({"success": True, "is_read": notif.is_read, "unread_count": unread_count}, status=status.HTTP_200_OK)
    except AdminNotification.DoesNotExist:
        return Response({"success": False, "message": "Notification not found."}, status=status.HTTP_404_NOT_FOUND)


@api_view(["POST"])
def admin_mark_all_notifications_read_api(request):
    """
    Marks all notifications for current admin as read.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized."}, status=status.HTTP_401_UNAUTHORIZED)

    notif_qs = _get_admin_notifications_qs(admin_user)
    updated_count = notif_qs.filter(is_read=False).update(is_read=True)
    return Response({
        "success": True,
        "message": f"Marked {updated_count} notification(s) as read.",
        "unread_count": 0
    }, status=status.HTTP_200_OK)


@api_view(["POST", "DELETE"])
def admin_delete_notification_api(request, notification_id):
    """
    Deletes an admin notification.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import AdminNotification
    notif_qs = _get_admin_notifications_qs(admin_user)
    try:
        notif = notif_qs.get(id=notification_id)
        notif.delete()
        unread_count = notif_qs.filter(is_read=False).count()
        return Response({"success": True, "message": "Notification deleted.", "unread_count": unread_count}, status=status.HTTP_200_OK)
    except AdminNotification.DoesNotExist:
        return Response({"success": False, "message": "Notification not found."}, status=status.HTTP_404_NOT_FOUND)


@api_view(["POST", "DELETE"])
def delete_admin_api(request, admin_id):
    """
    Allows SuperAdmin to delete an admin account.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"
    if not is_super:
        return Response({"success": False, "message": "SuperAdmin authorization required."}, status=status.HTTP_403_FORBIDDEN)

    try:
        target_admin = AdminDetails.objects.get(id=admin_id)
        if target_admin.id == getattr(admin_user, "id", None) or target_admin.email == "super@gmail.com":
            return Response({"success": False, "message": "Cannot delete primary SuperAdmin account."}, status=status.HTTP_400_BAD_REQUEST)

        name = target_admin.full_name or target_admin.username
        target_admin.delete()
        return Response({"success": True, "message": f"Admin account '{name}' has been deleted."}, status=status.HTTP_200_OK)
    except AdminDetails.DoesNotExist:
        return Response({"success": False, "message": "Admin account not found."}, status=status.HTTP_404_NOT_FOUND)


def admin_profile_view(request):
    """
    Renders the Admin Profile & Security Settings page.
    Allows logged-in admins to inspect their profile metadata and change their password.
    Enforces current password verification, matching double new password, and strict password policy.
    Maintains active session for the current administrator while invalidating other stale sessions.
    Supports both standard form POST and JSON/AJAX API requests.
    """
    admin_user = _get_authenticated_admin(request)
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or request.content_type == "application/json"

    if not admin_user:
        if is_ajax:
            return JsonResponse({"success": False, "message": "Authentication required. Please log in again."}, status=401)
        return redirect("admin_login_page")

    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"

    if request.method == "POST":
        if request.content_type == "application/json":
            try:
                data = json.loads(request.body.decode("utf-8"))
            except Exception:
                data = {}
        else:
            data = request.POST

        action = data.get("action", "change_password")

        # Action: Update Profile Info (Full Name)
        if action == "update_profile":
            full_name = data.get("full_name", "").strip()
            if not full_name:
                err_msg = "Full name cannot be empty."
                if is_ajax:
                    return JsonResponse({"success": False, "message": err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect("admin_profile")

            admin_user.full_name = full_name
            admin_user.save(update_fields=["full_name", "updated_at"])
            cache.delete(f"admin_obj_{admin_user.id}")

            success_msg = "Profile details updated successfully."
            if is_ajax:
                return JsonResponse({"success": True, "message": success_msg, "full_name": full_name})
            messages.success(request, success_msg)
            return redirect("admin_profile")

        # Action: Change Password
        old_password = data.get("old_password", "")
        new_password = data.get("new_password", "")
        confirm_new_password = data.get("confirm_new_password", "")

        # 1. Require current password
        if not old_password:
            msg = "Please enter your current password."
            if is_ajax:
                return JsonResponse({"success": False, "message": msg}, status=400)
            messages.error(request, msg)
            return redirect("admin_profile")

        # 2. Require new password and confirm new password
        if not new_password or not confirm_new_password:
            msg = "Please enter and confirm your new password."
            if is_ajax:
                return JsonResponse({"success": False, "message": msg}, status=400)
            messages.error(request, msg)
            return redirect("admin_profile")

        # 3. Verify current password matches DB
        if not admin_user.check_password(old_password):
            EmailService.record_admin_password_activity(
                request=request,
                email=admin_user.email,
                action="PASSWORD_CHANGE_FAILED",
                status="FAILED",
                admin_user=admin_user,
                details="Incorrect current password entered in Admin Profile",
                send_alert=True,
            )
            msg = "Incorrect current password. Please re-enter your valid current password."
            if is_ajax:
                return JsonResponse({"success": False, "message": msg}, status=400)
            messages.error(request, msg)
            return redirect("admin_profile")

        # 4. Verify new passwords match
        if new_password != confirm_new_password:
            msg = "New passwords do not match. Please verify both new password fields."
            if is_ajax:
                return JsonResponse({"success": False, "message": msg}, status=400)
            messages.error(request, msg)
            return redirect("admin_profile")

        # 5. New password cannot be identical to current password
        if old_password == new_password:
            msg = "New password cannot be the same as your current password. Please choose a different password."
            if is_ajax:
                return JsonResponse({"success": False, "message": msg}, status=400)
            messages.error(request, msg)
            return redirect("admin_profile")

        # 6. Strict Password Policy Enforcement
        policy_errors = validate_admin_password(new_password, user=admin_user)
        if policy_errors:
            msg = " ".join(policy_errors)
            if is_ajax:
                return JsonResponse({"success": False, "message": msg, "policy_errors": policy_errors}, status=400)
            messages.error(request, msg)
            return redirect("admin_profile")

        # 7. Update Password and Increment Session Version
        admin_user.set_password(new_password)
        admin_user.session_version = (admin_user.session_version or 1) + 1
        admin_user.save()

        # Update cache & preserve CURRENT session while invalidating other concurrent sessions
        cache_key = f"admin_version_{admin_user.id}"
        cache.set(cache_key, admin_user.session_version, timeout=86400)
        cache.delete(f"admin_obj_{admin_user.id}")

        request.session["session_version"] = admin_user.session_version
        request.session["adminid"] = admin_user.id
        request.session.modified = True

        # Sync Django auth User if present
        try:
            from django.contrib.auth.models import User
            from django.contrib.auth import update_session_auth_hash
            users = (User.objects.filter(email__iexact=admin_user.email) | User.objects.filter(username__iexact=admin_user.username)).distinct()
            for u in users:
                u.set_password(new_password)
                u.save()
                if getattr(request, "user", None) and request.user.is_authenticated and request.user.id == u.id:
                    update_session_auth_hash(request, u)
        except Exception as e:
            logger.warning(f"Error syncing django auth user on admin password change: {e}")

        EmailService.record_admin_password_activity(
            request=request,
            email=admin_user.email,
            action="PASSWORD_CHANGE_SUCCESS",
            status="SUCCESS",
            admin_user=admin_user,
            details=f"Password updated in Admin Profile (session_version -> {admin_user.session_version})",
            send_alert=True,
        )

        success_msg = "Your password has been changed successfully! Your session has been renewed."
        if is_ajax:
            return JsonResponse({"success": True, "message": success_msg})
        messages.success(request, success_msg)
        return redirect("admin_profile")

    # GET Request: Render Profile
    pending_admins = AdminDetails.objects.filter(status=False).count() if is_super else 0
    activity_qs = (
        AdminPasswordActivityLog.objects.all()
        if is_super
        else AdminPasswordActivityLog.objects.filter(admin=admin_user)
    )
    password_activity_logs = list(activity_qs.order_by("-created_at")[:15])

    context = {
        "admin": admin_user,
        "is_super_admin": is_super,
        "pending_admins_count": pending_admins,
        "password_activity_logs": password_activity_logs,
    }
    return render(request, "admin_profile.html", context)


def contact_enquiries_view(request):
    """
    View for the Contact Us (General Enquiries) page in Admin Portal.
    Fetches real contact form submissions from ContactUsEnquiry database table,
    strictly excluding regional quotes, sourcing requests, RFQs, and partnerships.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    # Handle POST Actions (Delete / Bulk)
    if request.method == "POST":
        action = request.POST.get("action")
        enquiry_id = request.POST.get("enquiry_id") or request.POST.get("id")
        selected_ids = request.POST.getlist("selected_ids") or ([enquiry_id] if enquiry_id else [])
        
        if action == "delete" and selected_ids:
            deleted_count, _ = ContactUsEnquiry.objects.filter(id__in=selected_ids).delete()
            cache.delete("ctx_pending_counts_v7")
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": True, "message": f"{deleted_count} enquiry deleted successfully."})
            messages.success(request, f"{deleted_count} enquiry deleted successfully.")
            return redirect("contact_enquiries")

    search_query = request.GET.get("search", "").strip() or request.GET.get("q", "").strip()
    
    # Strictly fetch only real contact form data (exclude regional, sourcing, rfq, partnership, newsletter)
    db_contacts = ContactUsEnquiry.objects.only(
        "id", "full_name", "phone", "email", "created_at", "enquiry_type", "message", "status", "is_blocked"
    ).exclude(
        Q(enquiry_type__icontains="Regional") |
        Q(enquiry_type__icontains="Sourcing") |
        Q(enquiry_type__icontains="RFQ") |
        Q(enquiry_type__icontains="Partnership") |
        Q(enquiry_type__icontains="Newsletter") |
        Q(message__icontains="[REGIONAL") |
        Q(message__icontains="[SOURCING") |
        Q(message__icontains="[RFQ") |
        Q(message__icontains="[PARTNERSHIP") |
        Q(message__icontains="Newsletter")
    ).order_by("-created_at")
    
    if search_query:
        db_contacts = db_contacts.filter(
            Q(full_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query) |
            Q(enquiry_type__icontains=search_query) |
            Q(message__icontains=search_query)
        )

    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    page_num = request.GET.get("page", 1)
    paginator = Paginator(db_contacts, 25)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    contacts_list = []
    for item in page_obj.object_list:
        contacts_list.append({
            "id": item.id,
            "name": item.full_name,
            "full_name": item.full_name,
            "phone": item.phone,
            "email": item.email,
            "date": timezone.localtime(item.created_at).strftime("%b. %d, %Y") if item.created_at else "",
            "time": timezone.localtime(item.created_at).strftime("%I:%M %p").lower() if item.created_at else "",
            "type": item.enquiry_type or "General Enquiry",
            "enquiry_type": item.enquiry_type or "General Enquiry",
            "message": item.message,
            "status": item.status,
            "is_blocked": item.is_blocked,
            "created_at": item.created_at,
        })

    context = {
        "admin": admin_user,
        "contacts": contacts_list,
        "page_obj": page_obj,
        "total_contacts_count": paginator.count,
        "search_query": search_query,
        "page_title": "Contact Us",
        "page_subtitle": "All Contact Enquiries"
    }
    return render(request, "contact_us.html", context)


# -------------------------------------------------------------
# Newsletter Enquiries (General Enquiries)
# -------------------------------------------------------------

def _delete_newsletter_subscribers(queryset):
    """
    Deletes newsletter ContactUsEnquiry rows along with their NewsletterDispatchLog history
    (unless another surviving newsletter row still exists for the same email) so a removed
    subscriber can cleanly re-subscribe later and receive newsletters again.
    """
    sub_rows = list(queryset.values("id", "email"))
    if not sub_rows:
        return 0

    sub_ids = [row["id"] for row in sub_rows]
    emails = {str(row["email"] or "").strip().lower() for row in sub_rows if row.get("email")}

    deleted_count, _ = ContactUsEnquiry.objects.filter(id__in=sub_ids).delete()

    # Clear dispatch logs for the deleted subscriber IDs, plus email-matched logs
    # when no active newsletter subscription row remains for that email.
    NewsletterDispatchLog.objects.filter(subscriber_id__in=sub_ids).delete()
    for norm_email in emails:
        still_subscribed = ContactUsEnquiry.objects.filter(
            email__iexact=norm_email
        ).filter(
            Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
        ).exists()
        if not still_subscribed:
            NewsletterDispatchLog.objects.filter(email__iexact=norm_email).delete()

    return deleted_count


def newsletter_enquiries_view(request):
    """
    Dedicated view for Newsletter Enquiries / Subscriptions in Admin Portal under General Enquiries.
    Displays all newsletter leads/subscribers with metrics, search, filtering, and delete/export tools.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    # Handle POST Actions (Delete / Bulk Delete / Status update)
    if request.method == "POST":
        action = request.POST.get("action")
        enquiry_id = request.POST.get("enquiry_id") or request.POST.get("id")
        selected_ids = request.POST.getlist("selected_ids") or ([enquiry_id] if enquiry_id else [])
        
        if action == "delete" and selected_ids:
            deleted_count = _delete_newsletter_subscribers(
                ContactUsEnquiry.objects.filter(id__in=selected_ids).filter(
                    Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
                )
            )
            cache.delete("ctx_pending_counts_v7")
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": True, "message": f"{deleted_count} subscriber(s) deleted successfully."})
            messages.success(request, f"{deleted_count} subscriber(s) deleted successfully.")
            return redirect("newsletter_enquiries")

        elif action == "update_status" and enquiry_id:
            new_status = request.POST.get("status", "").upper()
            if new_status in ["PENDING", "CONTACTED", "BLOCKED"]:
                sub = (
                    ContactUsEnquiry.objects.filter(id=enquiry_id)
                    .filter(Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter"))
                    .first()
                )
                if not sub:
                    if request.headers.get("x-requested-with") == "XMLHttpRequest":
                        return JsonResponse({"success": False, "message": "Subscriber record not found."}, status=404)
                    messages.error(request, "Subscriber record not found.")
                    return redirect("newsletter_enquiries")

                sub.status = new_status
                sub.is_blocked = (new_status == "BLOCKED")
                sub.save(update_fields=["status", "is_blocked"])
                cache.delete("ctx_pending_counts_v7")

                dispatch_info = None
                if new_status == "CONTACTED":
                    ok, dispatch_info = EmailService.dispatch_newsletter_to_subscriber(sub)
                    d_status = (dispatch_info or {}).get("status")
                    if ok:
                        ed_num = dispatch_info.get("issue_number_int") or int(dispatch_info["issue_number"])
                        msg = (
                            f"Marked as Contacted & sent Edition #{ed_num} "
                            f"({len(dispatch_info['blog_ids'])} latest blogs) to {sub.email}."
                        )
                    elif d_status == "already_sent_this_month":
                        ed_num = dispatch_info.get("issue_number_int") or int(dispatch_info["issue_number"])
                        msg = (
                            f"Marked as Contacted. Edition #{ed_num} "
                            f"was already sent to {sub.email} this month."
                        )
                    elif d_status == "no_unsent_blogs":
                        msg = f"Marked as Contacted. All published blogs have already been sent to {sub.email}."
                    else:
                        msg = (
                            f"Marked as Contacted, but newsletter send failed: "
                            f"{(dispatch_info or {}).get('message', 'SMTP error')}"
                        )
                else:
                    msg = f"Status updated to {new_status}."

                if request.headers.get("x-requested-with") == "XMLHttpRequest":
                    return JsonResponse({"success": True, "message": msg, "dispatch": dispatch_info})
                messages.success(request, msg)
                return redirect("newsletter_enquiries")

    search_query = request.GET.get("search", "").strip() or request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip().upper()

    # Query strictly newsletter enquiries
    base_qs = ContactUsEnquiry.objects.filter(
        Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
    )

    # Compute KPI statistics in a single aggregate SQL query
    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    kpi_agg = base_qs.aggregate(
        total_count=Count("id"),
        active_count=Count("id", filter=Q(is_blocked=False) & ~Q(status="BLOCKED")),
        contacted_count=Count("id", filter=Q(status="CONTACTED", is_blocked=False)),
        month_count=Count("id", filter=Q(created_at__gte=month_start)),
        today_count=Count("id", filter=Q(created_at__gte=today_start)),
    )
    total_count = kpi_agg["total_count"] or 0
    active_count = kpi_agg["active_count"] or 0
    contacted_count = kpi_agg["contacted_count"] or 0
    month_count = kpi_agg["month_count"] or 0
    today_count = kpi_agg["today_count"] or 0

    filtered_qs = base_qs
    if search_query:
        filtered_qs = filtered_qs.filter(
            Q(email__icontains=search_query) |
            Q(full_name__icontains=search_query) |
            Q(message__icontains=search_query)
        )

    if status_filter and status_filter != "ALL":
        if status_filter == "BLOCKED":
            filtered_qs = filtered_qs.filter(Q(status="BLOCKED") | Q(is_blocked=True))
        else:
            filtered_qs = filtered_qs.filter(status=status_filter, is_blocked=False)

    filtered_qs = filtered_qs.order_by("-created_at")

    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    page_num = request.GET.get("page", 1)
    paginator = Paginator(filtered_qs, 25)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    page_items = list(page_obj.object_list)
    page_ids = [item.id for item in page_items]

    # Query dispatch logs ONLY for subscribers on the current page (never full-table scan)
    dispatch_stats = {}
    if page_ids:
        for sub_id, raw_email, issue_num, issue_month, blog_ids in (
            NewsletterDispatchLog.objects.filter(status="SENT", subscriber_id__in=page_ids)
            .order_by("-sent_at")
            .values_list("subscriber_id", "email", "issue_number", "issue_month", "blog_ids")
        ):
            norm_email = (raw_email or "").strip().lower()
            if not norm_email or sub_id is None:
                continue
            stat_key = (sub_id, norm_email)
            if stat_key not in dispatch_stats:
                dispatch_stats[stat_key] = {
                    "last_issue": f"Edition #{int(issue_num)} · {issue_month}" if issue_num else issue_month,
                    "blog_ids": set(),
                }
            if isinstance(blog_ids, list):
                dispatch_stats[stat_key]["blog_ids"].update(blog_ids)

    current_issue_meta = cache.get("newsletter_issue_meta_v1")
    if current_issue_meta is None:
        current_issue_meta = EmailService.get_newsletter_issue_metadata()
        cache.set("newsletter_issue_meta_v1", current_issue_meta, timeout=60)

    subscribers_list = []
    for item in page_items:
        # Extract source channel from message if present (e.g. "via Footer Newsletter")
        source_label = "Website"
        if item.message:
            msg_str = item.message
            if " via " in msg_str:
                source_label = msg_str.split(" via ", 1)[1].rstrip(".")
            elif "Newsletter Subscription" in (item.enquiry_type or ""):
                source_label = "Newsletter Form"
            elif item.enquiry_type:
                source_label = item.enquiry_type

        sub_dispatch = dispatch_stats.get((item.id, (item.email or "").strip().lower()), {})

        subscribers_list.append({
            "id": item.id,
            "email": item.email,
            "name": item.full_name or item.email.split("@")[0].replace(".", " ").title(),
            "phone": item.phone or "—",
            "source": source_label,
            "message": item.message,
            "status": item.status or "PENDING",
            "is_blocked": item.is_blocked,
            "last_issue": sub_dispatch.get("last_issue", ""),
            "sent_blogs_count": len(sub_dispatch.get("blog_ids", set())),
            "date": timezone.localtime(item.created_at).strftime("%b. %d, %Y") if item.created_at else "",
            "time": timezone.localtime(item.created_at).strftime("%I:%M %p").lower() if item.created_at else "",
            "created_at": item.created_at,
        })

    context = {
        "admin": admin_user,
        "subscribers": subscribers_list,
        "page_obj": page_obj,
        "search_query": search_query,
        "status_filter": status_filter,
        "total_count": total_count,
        "active_count": active_count,
        "contacted_count": contacted_count,
        "month_count": month_count,
        "today_count": today_count,
        "current_issue_meta": current_issue_meta,
        "page_title": "Newsletter Enquiries",
        "page_subtitle": "Subscribers and newsletter leads captured across Surplus Market",
    }
    return render(request, "newsletter_enquiries.html", context)


def newsletter_enquiry_delete_api(request, enquiry_id):
    """AJAX endpoint to permanently delete a newsletter subscription and its dispatch logs."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    deleted = _delete_newsletter_subscribers(
        ContactUsEnquiry.objects.filter(id=enquiry_id).filter(
            Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
        )
    )
    if deleted:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": "Newsletter subscriber removed successfully"})
    return JsonResponse({"success": False, "message": "Subscriber record not found"}, status=404)


@require_http_methods(["POST"])
def newsletter_enquiry_bulk_delete_api(request):
    """AJAX endpoint for bulk deletion of Newsletter Enquiry items and their dispatch logs."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    try:
        data = json.loads(request.body)
        ids = data.get("ids", [])
        if not ids:
            return JsonResponse({"success": False, "message": "No IDs provided"}, status=400)

        deleted_count = _delete_newsletter_subscribers(
            ContactUsEnquiry.objects.filter(id__in=ids).filter(
                Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
            )
        )
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "deleted_count": deleted_count})
    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)


@require_http_methods(["POST"])
def newsletter_send_monthly_api(request):
    """AJAX endpoint to dispatch this month's Surplus Insider newsletter to all CONTACTED subscribers."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    summary = EmailService.send_monthly_newsletter_batch()
    ed_num = summary.get("issue_number_int") or int(summary["issue_number"])
    msg = (
        f"Edition #{ed_num} ({summary['issue_month']}): "
        f"{summary['sent_count']} sent, "
        f"{summary['skipped_already_sent']} already sent this month, "
        f"{summary['skipped_no_blogs']} out of unsent blogs, "
        f"{summary['failed_count']} failed."
    )
    return JsonResponse({"success": True, "message": msg, "summary": summary})


def newsletter_export_csv(request):
    """Export newsletter subscribers as a downloadable CSV."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")
    import csv
    from django.http import HttpResponse

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="newsletter_subscribers.csv"'

    writer = csv.writer(response)
    writer.writerow(["ID", "Email", "Name", "Phone", "Source", "Status", "Subscribed At"])

    qs = ContactUsEnquiry.objects.filter(
        Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
    ).order_by("-created_at")

    for item in qs:
        source_label = "Website"
        if item.message and " via " in item.message:
            source_label = item.message.split(" via ", 1)[1].rstrip(".")
        date_str = timezone.localtime(item.created_at).strftime("%Y-%m-%d %H:%M:%S") if item.created_at else ""
        writer.writerow([item.id, item.email, item.full_name, item.phone, source_label, item.status, date_str])

    return response


# -------------------------------------------------------------
# B2B Sourcing Enquiries (Fast Sourcing Desk & Regional Quotes)
# -------------------------------------------------------------

def sourcing_enquiries_view(request):
    """
    Dedicated view for B2B Fast Sourcing Enquiries:
    - Submissions from /browse ('Can't Find It? Contact Us For Fast Sourcing')
    - Submissions from Regional Landing Pages (/saudi, /uae, /qatar, /india)
    - AJAX status changes (Pending, In Progress, Contacted, Sourced, Closed)
    - Full-text search and date filters
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    # Handle POST Actions
    if request.method == "POST":
        action = request.POST.get("action")
        enquiry_id = request.POST.get("enquiry_id")
        new_status = request.POST.get("status", "").upper()
        selected_ids = request.POST.getlist("selected_ids") or ([enquiry_id] if enquiry_id else [])

        if action == "update_status" and enquiry_id and new_status:
            SourcingEnquiry.objects.filter(id=enquiry_id).update(status=new_status)
            cache.delete("ctx_pending_counts_v7")
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": True, "message": f"Status updated to {new_status}"})
            messages.success(request, f"Enquiry #{enquiry_id} status updated to {new_status}.")
            return redirect("sourcing_enquiries")

        elif action == "delete" and selected_ids:
            SourcingEnquiry.objects.filter(id__in=selected_ids).delete()
            cache.delete("ctx_pending_counts_v7")
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": True, "message": "Enquiry deleted successfully"})
            messages.success(request, f"Deleted {len(selected_ids)} sourcing enquiries.")
            return redirect("sourcing_enquiries")

    search_query = request.GET.get("q", "").strip() or request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "ALL").strip().upper()
    date_filter = request.GET.get("date_filter", "all").strip().lower()

    # Query all SourcingEnquiry records
    qs = SourcingEnquiry.objects.all().order_by("-created_at")

    # Date filter
    now = timezone.now()
    if date_filter == "today":
        start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        qs = qs.filter(created_at__gte=start_of_today)
    elif date_filter == "week":
        qs = qs.filter(created_at__gte=now - timedelta(days=7))
    elif date_filter == "month":
        qs = qs.filter(created_at__gte=now - timedelta(days=30))

    # Search filter
    if search_query:
        qs = qs.filter(
            Q(full_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query) |
            Q(item_name__icontains=search_query) |
            Q(notes__icontains=search_query) |
            Q(search_query__icontains=search_query) |
            Q(source_widget__icontains=search_query)
        )

    # Calculate status counts across full filtered set in one SQL aggregate query
    counts = _aggregate_status_counts(qs, ("PENDING", "IN_PROGRESS", "CONTACTED", "SOURCED", "CLOSED"))

    # Apply status tab filter
    precounted = counts["ALL"]
    if status_filter and status_filter != "ALL":
        qs = qs.filter(status=status_filter)
        precounted = counts.get(status_filter)

    # Pagination: 20 per page
    paginator = _PrecountedPaginator(qs, 20, precomputed_count=precounted)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "admin": admin_user,
        "enquiries": page_obj,
        "page_obj": page_obj,
        "counts": counts,
        "status_filter": status_filter,
        "search_query": search_query,
        "date_filter": date_filter,
        "total_count": counts["ALL"],
        "pending_count": counts["PENDING"],
        "in_progress_count": counts["IN_PROGRESS"],
        "contacted_count": counts["CONTACTED"],
        "sourced_count": counts["SOURCED"],
        "closed_count": counts["CLOSED"],
        "page_title": "Sourcing Enquiries",
        "page_subtitle": "Fast Sourcing Desk & Regional Buyer Quote Requests",
    }
    return render(request, "sourcing_enquiries.html", context)


@require_http_methods(["POST"])
def sourcing_enquiry_update_status_api(request, enquiry_id):
    """AJAX endpoint to update status of a SourcingEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    import json
    data = {}
    if request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            pass
    new_status = (data.get("status") or request.POST.get("status", "")).strip().upper()
    valid_statuses = {"PENDING", "IN_PROGRESS", "CONTACTED", "SOURCED", "CLOSED"}
    if new_status not in valid_statuses:
        return JsonResponse({"success": False, "message": "Invalid status value"}, status=400)

    updated = SourcingEnquiry.objects.filter(id=enquiry_id).update(status=new_status, updated_at=timezone.now())
    if updated:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": f"Status updated to {new_status}"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


@require_http_methods(["POST"])
def sourcing_enquiry_delete_api(request, enquiry_id):
    """AJAX endpoint to delete a SourcingEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    deleted, _ = SourcingEnquiry.objects.filter(id=enquiry_id).delete()
    if deleted:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": "Enquiry deleted successfully"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


def assistance_enquiries_view(request):
    """
    Admin view for /assistance submissions (Request a Product, Report an Issue, Suggest a Feature).
    Route: /admin/enquiries/assistance/
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    search_query = request.GET.get("q", "").strip() or request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "ALL").strip().upper()
    type_filter = request.GET.get("type", "ALL").strip().lower()
    date_filter = request.GET.get("date_filter", "all").strip().lower()

    qs = AssistanceEnquiry.objects.all().order_by("-created_at")

    now = timezone.now()
    if date_filter == "today":
        qs = qs.filter(created_at__gte=now.replace(hour=0, minute=0, second=0, microsecond=0))
    elif date_filter == "week":
        qs = qs.filter(created_at__gte=now - timedelta(days=7))
    elif date_filter == "month":
        qs = qs.filter(created_at__gte=now - timedelta(days=30))

    if search_query:
        qs = qs.filter(
            Q(ticket_number__icontains=search_query) |
            Q(full_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query) |
            Q(product_name__icontains=search_query) |
            Q(location__icontains=search_query) |
            Q(description__icontains=search_query)
        )

    counts = _aggregate_status_counts(
        qs,
        ("PENDING", "IN_PROGRESS", "CONTACTED", "RESOLVED", "CLOSED"),
        extra_agg={
            "REQUEST_PRODUCT": Count("id", filter=Q(request_type="request-product")),
            "REPORT_ISSUE": Count("id", filter=Q(request_type="report-issue")),
            "SUGGEST_FEATURE": Count("id", filter=Q(request_type="suggest-feature")),
        },
    )

    type_to_count_key = {
        "request-product": "REQUEST_PRODUCT",
        "report-issue": "REPORT_ISSUE",
        "suggest-feature": "SUGGEST_FEATURE",
    }
    has_type = bool(type_filter and type_filter != "all")
    has_status = bool(status_filter and status_filter != "ALL")

    if has_type:
        qs = qs.filter(request_type=type_filter)
    if has_status:
        qs = qs.filter(status=status_filter)

    precounted = None
    if not has_type and not has_status:
        precounted = counts["ALL"]
    elif has_status and not has_type:
        precounted = counts.get(status_filter)
    elif has_type and not has_status:
        ck = type_to_count_key.get(type_filter)
        if ck:
            precounted = counts.get(ck)

    paginator = _PrecountedPaginator(qs, 20, precomputed_count=precounted)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "admin": admin_user,
        "enquiries": page_obj,
        "page_obj": page_obj,
        "counts": counts,
        "status_filter": status_filter,
        "type_filter": type_filter,
        "search_query": search_query,
        "date_filter": date_filter,
        "page_title": "Assistance Enquiries",
        "page_subtitle": "Product sourcing requests, reported issues, and feature suggestions from /assistance",
    }
    return render(request, "assistance_enquiries.html", context)


@require_http_methods(["POST"])
def assistance_enquiry_update_status_api(request, enquiry_id):
    """AJAX endpoint to update status and optional admin notes of an AssistanceEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    data = {}
    if request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            pass
    new_status = (data.get("status") or request.POST.get("status", "")).strip().upper()
    admin_notes = data.get("admin_notes")
    valid_statuses = {"PENDING", "IN_PROGRESS", "CONTACTED", "RESOLVED", "CLOSED"}
    if new_status not in valid_statuses:
        return JsonResponse({"success": False, "message": "Invalid status value"}, status=400)

    update_fields = {"status": new_status, "updated_at": timezone.now()}
    if admin_notes is not None:
        update_fields["admin_notes"] = str(admin_notes)

    updated = AssistanceEnquiry.objects.filter(id=enquiry_id).update(**update_fields)
    if updated:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": f"Status updated to {new_status}"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


@require_http_methods(["POST"])
def assistance_enquiry_delete_api(request, enquiry_id):
    """AJAX endpoint to delete an AssistanceEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    deleted, _ = AssistanceEnquiry.objects.filter(id=enquiry_id).delete()
    if deleted:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": "Enquiry deleted successfully"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


def regional_enquiries_view(request):
    """
    Dedicated Admin Management Dashboard for Regional B2B Quote Requests (Saudi Arabia, UAE, Qatar, India, etc.).
    Route: /admin/enquiries/regional/
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    status_filter = request.GET.get("status", "ALL").upper()
    country_filter = request.GET.get("country", "ALL").strip()
    search_query = request.GET.get("q", "").strip()
    date_filter = request.GET.get("date_filter", "all")

    qs = RegionalEnquiry.objects.all().order_by("-created_at")

    # Date filtering
    now = timezone.now()
    if date_filter == "today":
        start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        qs = qs.filter(created_at__gte=start_of_today)
    elif date_filter == "week":
        qs = qs.filter(created_at__gte=now - timedelta(days=7))
    elif date_filter == "month":
        qs = qs.filter(created_at__gte=now - timedelta(days=30))

    # Search filter
    if search_query:
        qs = qs.filter(
            Q(full_name__icontains=search_query) |
            Q(business_email__icontains=search_query) |
            Q(phone__icontains=search_query) |
            Q(country__icontains=search_query) |
            Q(item_name__icontains=search_query) |
            Q(notes__icontains=search_query) |
            Q(raw_message__icontains=search_query)
        )

    # Country filter
    if country_filter and country_filter != "ALL":
        qs = qs.filter(country__iexact=country_filter)

    # Status counts before status tab filter (single SQL aggregate)
    counts = _aggregate_status_counts(qs, ("PENDING", "IN_PROGRESS", "CONTACTED", "SOURCED", "CLOSED"))

    # Available countries with their counts for quick pill filter (cached 5 min)
    country_stats = cache.get("regional_country_stats_v1")
    if country_stats is None:
        country_stats = list(
            RegionalEnquiry.objects.values("country")
            .annotate(total=Count("id"))
            .order_by("-total")
        )
        cache.set("regional_country_stats_v1", country_stats, timeout=300)

    # Apply status tab filter
    precounted = counts["ALL"]
    if status_filter and status_filter != "ALL":
        qs = qs.filter(status=status_filter)
        precounted = counts.get(status_filter)

    # Pagination: 20 per page
    paginator = _PrecountedPaginator(qs, 20, precomputed_count=precounted)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "admin": admin_user,
        "enquiries": page_obj,
        "page_obj": page_obj,
        "counts": counts,
        "status_filter": status_filter,
        "country_filter": country_filter,
        "country_stats": country_stats,
        "search_query": search_query,
        "date_filter": date_filter,
        "total_count": counts["ALL"],
        "pending_count": counts["PENDING"],
        "in_progress_count": counts["IN_PROGRESS"],
        "contacted_count": counts["CONTACTED"],
        "sourced_count": counts["SOURCED"],
        "closed_count": counts["CLOSED"],
        "page_title": "Regional Enquiries",
        "page_subtitle": "Regional B2B Quote Requests (Saudi Arabia, UAE, Qatar, India, etc.)",
    }
    return render(request, "regional_enquiries.html", context)


@require_http_methods(["POST"])
def regional_enquiry_update_status_api(request, enquiry_id):
    """AJAX endpoint to update status of a RegionalEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    import json
    data = {}
    if request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            pass
    new_status = (data.get("status") or request.POST.get("status", "")).strip().upper()
    valid_statuses = {"PENDING", "IN_PROGRESS", "CONTACTED", "SOURCED", "CLOSED"}
    if new_status not in valid_statuses:
        return JsonResponse({"success": False, "message": "Invalid status value"}, status=400)

    updated = RegionalEnquiry.objects.filter(id=enquiry_id).update(status=new_status, updated_at=timezone.now())
    if updated:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": f"Status updated to {new_status}"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


@require_http_methods(["POST"])
def regional_enquiry_delete_api(request, enquiry_id):
    """AJAX endpoint to delete a RegionalEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    deleted, _ = RegionalEnquiry.objects.filter(id=enquiry_id).delete()
    if deleted:
        cache.delete_many(["ctx_pending_counts_v7", "regional_country_stats_v1"])
        return JsonResponse({"success": True, "message": "Enquiry deleted successfully"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


@require_http_methods(["POST"])
def contact_enquiry_delete_api(request, enquiry_id):
    """AJAX endpoint to permanently delete a ContactUsEnquiry."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    deleted, _ = ContactUsEnquiry.objects.filter(id=enquiry_id).delete()
    if deleted:
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": "Contact enquiry deleted successfully"})
    return JsonResponse({"success": False, "message": "Enquiry not found"}, status=404)


@require_http_methods(["POST"])
def contact_enquiry_bulk_delete_api(request):
    """AJAX endpoint for bulk deletion of ContactUsEnquiry items."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    try:
        import json
        body = json.loads(request.body) if request.body else {}
        action = body.get("action", "delete")
        selected_ids = body.get("ids", [])
    except Exception:
        action = request.POST.get("action", "delete")
        selected_ids = request.POST.getlist("selected_ids") or request.POST.getlist("contact_id")

    if action == "delete" and selected_ids:
        deleted, _ = ContactUsEnquiry.objects.filter(id__in=selected_ids).delete()
        cache.delete("ctx_pending_counts_v7")
        return JsonResponse({"success": True, "message": f"{deleted} enquiries deleted successfully"})

    return JsonResponse({"success": False, "message": "No items selected for deletion"}, status=400)



# -------------------------------------------------------------
# WhatsApp Inbound & Outbound Liquidation Alerts Engine
# -------------------------------------------------------------

def whatsapp_command_center_view(request):
    """
    Unified WhatsApp Command Center:
    - Outbound Liquidation Deal Broadcasts (with interactive smartphone preview)
    - Inbound Seller/Buyer Intake Queue (with 1-click Convert to Lot)
    - Subscribers Directory (Categories, location, min discount filters)
    - Meta Cloud API / Webhook Settings & Built-in Simulator
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import (
        WhatsAppAlertSubscriber,
        WhatsAppBroadcast,
        WhatsAppInboundMessage,
        WhatsAppApiConfig,
        Lot,
        Product,
    )
    from .whatsapp_service import format_lot_liquidation_alert, generate_whatsapp_web_link

    active_tab = request.GET.get("tab", "broadcast").strip().lower()
    preselected_lot_id = request.GET.get("lot_id", "").strip()

    # Active Lots available for broadcast (defer massive JSON/text blobs to avoid multi-MB wire transfers)
    deferred_lot_fields = ("raw_data", "third_party_documents", "excluded_export_countries", "description")
    active_lots = list(
        Lot.objects.filter(is_active=True)
        .defer(*deferred_lot_fields)
        .order_by("-created_at")[:50]
    )

    # Pre-select lot or default to first evaluated item
    selected_lot = None
    if preselected_lot_id:
        lot_qs = Lot.objects.defer(*deferred_lot_fields)
        if preselected_lot_id.isdigit():
            selected_lot = lot_qs.filter(id=int(preselected_lot_id)).first()
        else:
            selected_lot = lot_qs.filter(lot_number=preselected_lot_id).first()
    if not selected_lot and active_lots:
        selected_lot = active_lots[0]

    initial_broadcast_text = ""
    initial_preview_links = {}
    selected_lot_details = None
    if selected_lot:
        initial_broadcast_text = format_lot_liquidation_alert(selected_lot)
        initial_preview_links = generate_whatsapp_web_link("", initial_broadcast_text)
        ask_p = float(selected_lot.ask_price_surplus_payout or 0.0)
        msrp_p = float(selected_lot.total_est_retail_value_msrp or 0.0)
        disc_p = round(((msrp_p - ask_p) / msrp_p) * 100) if (msrp_p > 0 and ask_p > 0) else 0
        img_url = ""
        if isinstance(selected_lot.warehouse_images, list) and len(selected_lot.warehouse_images) > 0:
            first_img = selected_lot.warehouse_images[0]
            img_url = resolve_media_url(first_img.get("url") if isinstance(first_img, dict) else str(first_img))
        selected_lot_details = {
            "id": selected_lot.id,
            "lot_number": selected_lot.lot_number,
            "title": selected_lot.title,
            "currency": selected_lot.currency or "USD",
            "ask_price": ask_p,
            "msrp": msrp_p,
            "discount_pct": disc_p,
            "total_units": selected_lot.total_units_quantity or 0,
            "image_url": img_url,
            "location": selected_lot.inventory_location or "Verified Warehouse",
            "condition": selected_lot.condition or "Surplus Stock",
        }

    # Subscribers
    subscribers_qs = WhatsAppAlertSubscriber.objects.all().order_by("-created_at")
    sub_search = request.GET.get("sub_q", "").strip()
    if sub_search:
        subscribers_qs = subscribers_qs.filter(
            Q(name__icontains=sub_search) |
            Q(phone__icontains=sub_search) |
            Q(company_name__icontains=sub_search)
        )
    subscribers_list = list(subscribers_qs)

    # Evaluate slices once in Python so templates do not re-trigger COUNT(*) queries
    inbound_qs = list(WhatsAppInboundMessage.objects.all().order_by("-created_at")[:60])
    recent_broadcasts = list(WhatsAppBroadcast.objects.all().order_by("-created_at")[:30])

    # API Configuration (cached 5m)
    config = cache.get("wa_api_config_v1")
    if config is None:
        config = WhatsAppApiConfig.get_config()
        cache.set("wa_api_config_v1", config, timeout=300)

    # Consolidate 4 KPI count queries into a single DB roundtrip (cached 60s)
    wa_stats = cache.get("wa_dashboard_stats_v1")
    if wa_stats is None:
        with connection.cursor() as cur:
            cur.execute("""
                SELECT
                    (SELECT COUNT(*) FROM whatsapp_alert_subscribers),
                    (SELECT COUNT(*) FROM whatsapp_alert_subscribers WHERE is_active = true),
                    (SELECT COUNT(*) FROM whatsapp_broadcasts),
                    (SELECT COUNT(*) FROM whatsapp_inbound_messages WHERE status = 'NEW')
            """)
            wa_row = cur.fetchone() or (0, 0, 0, 0)
        wa_stats = {
            "total_subscribers": wa_row[0] or 0,
            "active_subscribers": wa_row[1] or 0,
            "total_broadcasts": wa_row[2] or 0,
            "pending_inbound": wa_row[3] or 0,
        }
        cache.set("wa_dashboard_stats_v1", wa_stats, timeout=60)

    # Standard Categories list
    standard_categories = [
        "All",
        "Electronics",
        "Industrial Hardware",
        "Electricals",
        "Apparel",
        "Automotive & Spare Parts",
        "Home & Living",
        "Tools & Machinery",
        "Medical & Health",
        "General Surplus",
        "Other"
    ]

    context = {
        "admin": admin_user,
        "active_tab": active_tab,
        "active_lots": active_lots,
        "selected_lot": selected_lot,
        "selected_lot_details": selected_lot_details,
        "initial_broadcast_text": initial_broadcast_text,
        "initial_preview_links": initial_preview_links,
        "subscribers": subscribers_list,
        "inbound_messages": inbound_qs,
        "recent_broadcasts": recent_broadcasts,
        "config": config,
        "standard_categories": standard_categories,
        "stats": wa_stats,
        "page_title": "WhatsApp Liquidation Command Center",
        "page_subtitle": "Two-Way Deal Broadcasts, Assisted Seller Intake & Buyer Alert Dispatcher",
    }
    return render(request, "whatsapp_command_center.html", context)


@api_view(["POST", "GET"])
def whatsapp_preview_api(request):
    """
    Returns live preview of formatted WhatsApp message & eligible subscriber count.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    lot_id = request.data.get("lot_id") or request.GET.get("lot_id")
    custom_notes = request.data.get("custom_notes") or request.GET.get("custom_notes", "")
    target_category = request.data.get("target_category") or request.GET.get("target_category", "All")
    target_location = request.data.get("target_location") or request.GET.get("target_location", "All")
    min_discount = request.data.get("min_discount") or request.GET.get("min_discount", 0)

    from .models import Lot, WhatsAppAlertSubscriber
    from .whatsapp_service import format_lot_liquidation_alert, get_eligible_subscribers, generate_whatsapp_web_link

    lot = None
    if lot_id:
        if str(lot_id).isdigit():
            lot = Lot.objects.filter(id=int(lot_id)).first()
        else:
            lot = Lot.objects.filter(lot_number=str(lot_id)).first()

    if not lot:
        return JsonResponse({"success": False, "error": "Lot not found"}, status=404)

    msg_text = format_lot_liquidation_alert(lot, custom_notes=custom_notes)
    links = generate_whatsapp_web_link("", msg_text)

    try:
        min_disc_val = int(min_discount)
    except Exception:
        min_disc_val = 0

    eligible_subs = get_eligible_subscribers(
        category=target_category,
        location=target_location,
        min_discount_pct=min_disc_val
    )

    ask_p = float(lot.ask_price_surplus_payout or 0.0)
    msrp_p = float(lot.total_est_retail_value_msrp or 0.0)
    disc_p = round(((msrp_p - ask_p) / msrp_p) * 100) if (msrp_p > 0 and ask_p > 0) else 0
    img_url = ""
    if isinstance(lot.warehouse_images, list) and len(lot.warehouse_images) > 0:
        first_img = lot.warehouse_images[0]
        img_url = resolve_media_url(first_img.get("url") if isinstance(first_img, dict) else str(first_img))

    total_active_subs = WhatsAppAlertSubscriber.objects.filter(is_active=True).count()

    return JsonResponse({
        "success": True,
        "lot_id": lot.id,
        "lot_number": lot.lot_number or f"LOT-{lot.id}",
        "lot_title": lot.title,
        "currency": lot.currency or "USD",
        "ask_price": ask_p,
        "msrp": msrp_p,
        "discount_pct": disc_p,
        "total_units": lot.total_units_quantity or 0,
        "image_url": img_url,
        "location": lot.inventory_location or "Verified Warehouse",
        "condition": lot.condition or "Surplus Stock",
        "message_body": msg_text,
        "links": links,
        "eligible_count": len(eligible_subs),
        "total_subscribers": total_active_subs,
        "eligible_subscribers": [
            {"id": s.id, "name": s.name, "phone": s.phone, "company": s.company_name}
            for s in eligible_subs[:10]
        ]
    })


@api_view(["POST"])
def whatsapp_send_broadcast_api(request):
    """
    Executes a WhatsApp deal broadcast:
    - Logs WhatsAppBroadcast record
    - Finds matching subscribers
    - Prepares 1-Click WhatsApp Web batch dispatch links (Free Mode)
    - If Cloud API enabled, attempts direct API dispatch
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    import uuid
    from django.utils import timezone
    from .models import Lot, WhatsAppBroadcast, WhatsAppAlertSubscriber, WhatsAppApiConfig
    from .whatsapp_service import (
        format_lot_liquidation_alert,
        get_eligible_subscribers,
        generate_whatsapp_web_link,
        send_cloud_api_message
    )

    data = request.data
    lot_id = data.get("lot_id")
    custom_notes = data.get("custom_notes", "").strip()
    target_category = data.get("target_category", "All").strip()
    target_location = data.get("target_location", "All").strip()
    min_discount = int(data.get("min_discount", 0) or 0)
    send_mode = data.get("send_mode", "WHATSAPP_WEB").strip()
    custom_message = data.get("custom_message", "").strip()

    lot = None
    if lot_id:
        if str(lot_id).isdigit():
            lot = Lot.objects.filter(id=int(lot_id)).first()
        else:
            lot = Lot.objects.filter(lot_number=str(lot_id)).first()

    message_body = custom_message or (format_lot_liquidation_alert(lot, custom_notes=custom_notes) if lot else "")
    if not message_body:
        return JsonResponse({"success": False, "error": "No broadcast message text generated."}, status=400)

    broadcast_title = (lot.title if lot else "Liquidation Alert")[:250]
    broadcast_code = f"WAB-{timezone.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"

    subscribers = get_eligible_subscribers(
        category=target_category,
        location=target_location,
        min_discount_pct=min_discount
    )

    # Cloud API dispatch if requested and configured
    api_results = []
    if send_mode == "CLOUD_API":
        for sub in subscribers:
            res = send_cloud_api_message(sub.phone, message_body)
            api_results.append({"phone": sub.phone, "name": sub.name, "result": res})
            if res.get("success"):
                sub.last_alert_sent_at = timezone.now()
                sub.save(update_fields=["last_alert_sent_at"])

    # Create Broadcast log record
    broadcast_obj = WhatsAppBroadcast.objects.create(
        broadcast_id=broadcast_code,
        lot=lot,
        title=broadcast_title,
        message_body=message_body,
        target_category=target_category,
        target_location=target_location,
        min_discount_filter=min_discount,
        recipients_count=len(subscribers),
        status="SENT",
        send_mode=send_mode,
        sent_by=admin_user,
        sent_at=timezone.now()
    )

    # Build direct click-to-chat links for each subscriber (100% Free WhatsApp Web mode)
    sub_links = []
    for sub in subscribers:
        links = generate_whatsapp_web_link(sub.phone, message_body)
        sub_links.append({
            "id": sub.id,
            "name": sub.name,
            "phone": sub.phone,
            "company": sub.company_name,
            "wa_me": links["wa_me_link"],
            "web_link": links["whatsapp_web_link"],
        })

    # Master link for general WhatsApp sharing
    master_links = generate_whatsapp_web_link("", message_body)

    return JsonResponse({
        "success": True,
        "broadcast_id": broadcast_obj.broadcast_id,
        "title": broadcast_obj.title,
        "recipients_count": len(subscribers),
        "send_mode": send_mode,
        "message_body": message_body,
        "master_share_link": master_links["wa_me_link"],
        "master_web_link": master_links["whatsapp_web_link"],
        "subscribers": sub_links,
        "api_results": api_results,
    })


@api_view(["GET", "POST"])
def whatsapp_subscriber_api(request):
    """
    CRUD management for WhatsApp Alert Subscribers.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from .models import WhatsAppAlertSubscriber
    from .whatsapp_service import clean_phone_number

    if request.method == "POST":
        data = request.data
        phone = data.get("phone", "").strip()
        name = data.get("name", "").strip()
        company = data.get("company_name", "").strip()
        email = data.get("email", "").strip()
        categories = data.get("categories", [])
        if isinstance(categories, str):
            categories = [c.strip() for c in categories.split(",") if c.strip()]
        location = data.get("preferred_location", "Worldwide").strip() or "Worldwide"
        min_disc = int(data.get("min_discount_pct", 50) or 50)

        if not phone or not name:
            return JsonResponse({"success": False, "error": "Phone number and Name are required."}, status=400)

        clean_p = clean_phone_number(phone)
        formatted_phone = f"+{clean_p}" if clean_p else phone

        sub_obj, created = WhatsAppAlertSubscriber.objects.update_or_create(
            phone=formatted_phone,
            defaults={
                "name": name,
                "company_name": company,
                "email": email,
                "categories": categories,
                "preferred_location": location,
                "min_discount_pct": min_disc,
                "is_active": True,
            }
        )

        return JsonResponse({
            "success": True,
            "created": created,
            "subscriber": {
                "id": sub_obj.id,
                "name": sub_obj.name,
                "phone": sub_obj.phone,
                "company": sub_obj.company_name,
                "categories": sub_obj.categories,
                "location": sub_obj.preferred_location,
                "min_discount": sub_obj.min_discount_pct,
                "is_active": sub_obj.is_active,
            }
        })

    # GET list
    subs = WhatsAppAlertSubscriber.objects.all().order_by("-created_at")
    return JsonResponse({
        "success": True,
        "count": subs.count(),
        "subscribers": [
            {
                "id": s.id,
                "name": s.name,
                "phone": s.phone,
                "company": s.company_name,
                "email": s.email,
                "categories": s.categories,
                "location": s.preferred_location,
                "min_discount": s.min_discount_pct,
                "is_active": s.is_active,
                "created_at": s.created_at.strftime("%b %d, %Y"),
            }
            for s in subs
        ]
    })


@api_view(["POST"])
def whatsapp_subscriber_toggle_api(request, sub_id):
    """Toggles active/paused status of a subscriber."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from .models import WhatsAppAlertSubscriber
    sub = get_object_or_404(WhatsAppAlertSubscriber, id=sub_id)
    sub.is_active = not sub.is_active
    sub.save(update_fields=["is_active", "updated_at"])
    cache.delete("wa_dashboard_stats_v1")
    return JsonResponse({"success": True, "is_active": sub.is_active})


@api_view(["POST", "DELETE"])
def whatsapp_subscriber_delete_api(request, sub_id):
    """Deletes a subscriber."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from .models import WhatsAppAlertSubscriber
    sub = get_object_or_404(WhatsAppAlertSubscriber, id=sub_id)
    sub.delete()
    cache.delete("wa_dashboard_stats_v1")
    return JsonResponse({"success": True, "message": "Subscriber removed."})


@api_view(["POST"])
def whatsapp_inbound_action_api(request, msg_id):
    """
    Handles actions on Inbound WhatsApp messages:
    - mark_reviewed
    - convert_to_lot (pre-populates lot intake redirect)
    - convert_to_enquiry
    - archive
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from .models import WhatsAppInboundMessage, ContactUsEnquiry
    msg = get_object_or_404(WhatsAppInboundMessage, id=msg_id)
    action = request.data.get("action", "").strip().lower()

    if action == "mark_reviewed":
        msg.status = "REVIEWED"
        msg.save(update_fields=["status"])
        return JsonResponse({"success": True, "status": msg.status})

    elif action == "archive":
        msg.status = "ARCHIVED"
        msg.save(update_fields=["status"])
        return JsonResponse({"success": True, "status": msg.status})

    elif action == "convert_to_enquiry":
        enquiry = ContactUsEnquiry.objects.create(
            full_name=msg.sender_name or f"WhatsApp {msg.sender_phone}",
            phone=msg.sender_phone,
            enquiry_type="WhatsApp Inquiry",
            message=msg.message_text,
            status="Pending"
        )
        msg.status = "CONVERTED_TO_ENQUIRY"
        msg.converted_enquiry = enquiry
        msg.save(update_fields=["status", "converted_enquiry"])
        return JsonResponse({
            "success": True,
            "status": msg.status,
            "enquiry_id": enquiry.id,
            "redirect_url": f"/admin/enquiries/contact-us/?search={msg.sender_phone}"
        })

    elif action == "convert_to_lot":
        msg.status = "CONVERTED_TO_LOT"
        msg.save(update_fields=["status"])
        params = urllib.parse.urlencode({
            "intake_channel": "WhatsApp",
            "seller_name": msg.sender_name or "",
            "seller_phone": msg.sender_phone or "",
            "intake_notes": f"Received via WhatsApp: {msg.message_text[:200]}",
        })
        return JsonResponse({
            "success": True,
            "status": msg.status,
            "redirect_url": f"/admin/lots/add/?{params}"
        })

    return JsonResponse({"success": False, "error": "Unknown action"}, status=400)


@api_view(["POST"])
def whatsapp_config_update_api(request):
    """
    Updates WhatsApp Meta Cloud API or Business phone configuration.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from .models import WhatsAppApiConfig
    cfg = WhatsAppApiConfig.get_config()

    data = request.data
    cfg.is_cloud_api_enabled = bool(data.get("is_cloud_api_enabled", False))
    cfg.phone_number_id = data.get("phone_number_id", "").strip()
    cfg.waba_id = data.get("waba_id", "").strip()
    if data.get("access_token"):
        cfg.access_token = data.get("access_token", "").strip()
    cfg.webhook_verify_token = data.get("webhook_verify_token", "").strip() or cfg.webhook_verify_token
    cfg.default_business_phone = data.get("default_business_phone", "").strip() or cfg.default_business_phone
    cfg.save()
    cache.delete("wa_api_config_v1")

    return JsonResponse({
        "success": True,
        "is_cloud_api_enabled": cfg.is_cloud_api_enabled,
        "default_business_phone": cfg.default_business_phone,
        "phone_number_id": cfg.phone_number_id,
        "waba_id": cfg.waba_id,
        "webhook_verify_token": cfg.webhook_verify_token,
    })


@csrf_exempt
def whatsapp_webhook_view(request):
    """
    Meta WhatsApp Cloud API Webhook:
    - GET: Hub challenge verification
    - POST: Message payload ingestion
    """
    from .models import WhatsAppApiConfig
    from .whatsapp_service import process_inbound_message

    config = WhatsAppApiConfig.get_config()

    # GET: Verification Challenge from Meta
    if request.method == "GET":
        mode = request.GET.get("hub.mode")
        token = request.GET.get("hub.verify_token")
        challenge = request.GET.get("hub.challenge")

        if mode == "subscribe" and token == config.webhook_verify_token:
            return HttpResponse(challenge, content_type="text/plain", status=200)
        return HttpResponse("Verification token mismatch", status=403)

    # POST: Incoming webhook events
    if request.method == "POST":
        try:
            payload = json.loads(request.body.decode("utf-8"))
            entries = payload.get("entry", [])
            for entry in entries:
                changes = entry.get("changes", [])
                for ch in changes:
                    value = ch.get("value", {})
                    messages = value.get("messages", [])
                    contacts = value.get("contacts", [])
                    contact_map = {c.get("wa_id"): c.get("profile", {}).get("name", "") for c in contacts}

                    for m in messages:
                        from_number = m.get("from")
                        sender_name = contact_map.get(from_number, "")
                        msg_type = m.get("type")
                        text_body = ""
                        media_url = ""

                        if msg_type == "text":
                            text_body = m.get("text", {}).get("body", "")
                        elif msg_type == "interactive":
                            btn_reply = m.get("interactive", {}).get("button_reply", {})
                            btn_id = str(btn_reply.get("id") or "")
                            text_body = btn_reply.get("title", "")
                            if ":" in btn_id:
                                act_prefix, tok = btn_id.split(":", 1)
                                try:
                                    from AdminApp.buyer_alerts import handle_alert_action
                                    handle_alert_action(tok, act_prefix.lower())
                                except Exception:
                                    pass
                        elif msg_type in ("image", "document", "video"):
                            media_url = m.get(msg_type, {}).get("id", "")
                            text_body = m.get(msg_type, {}).get("caption", f"[{msg_type.upper()} Attachment]")

                        if text_body or media_url:
                            process_inbound_message(
                                sender_phone=from_number,
                                message_text=text_body,
                                sender_name=sender_name,
                                media_url=media_url,
                                media_type=msg_type
                            )

            return JsonResponse({"status": "received"}, status=200)
        except Exception as e:
            logger.error(f"Error handling WhatsApp webhook: {e}")
            return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_view(["POST"])
def whatsapp_simulate_inbound_api(request):
    """
    Interactive Inbound Simulator:
    Allows admin to test an incoming message or seller liquidation lead right from the UI.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from .whatsapp_service import process_inbound_message

    data = request.data
    phone = data.get("sender_phone", "+971509998877").strip()
    name = data.get("sender_name", "Test Seller").strip()
    text = data.get("message_text", "Hi, I have 10 pallets of Cisco routers to liquidate.").strip()

    res = process_inbound_message(
        sender_phone=phone,
        message_text=text,
        sender_name=name
    )
    return JsonResponse(res)


@api_view(["POST"])
@permission_classes([AllowAny])
def whatsapp_public_subscribe_api(request):
    """
    Public API endpoint for marketplace buyers to subscribe their WhatsApp
    for flash liquidation deal alerts in their preferred categories.
    """
    from .models import WhatsAppAlertSubscriber
    from .whatsapp_service import clean_phone_number

    data = request.data
    phone = data.get("phone", "").strip()
    name = data.get("name", "Marketplace Buyer").strip()
    company = data.get("company_name", "").strip()
    email = data.get("email", "").strip()
    categories = data.get("categories", ["All"])
    if isinstance(categories, str):
        categories = [c.strip() for c in categories.split(",") if c.strip()]
    location = data.get("preferred_location", "Worldwide").strip()
    min_disc = int(data.get("min_discount_pct", 50) or 50)

    clean_p = clean_phone_number(phone)
    if not clean_p or len(clean_p) < 7:
        return Response({"success": False, "message": "Please provide a valid WhatsApp phone number with country code."}, status=status.HTTP_400_BAD_REQUEST)

    formatted_phone = f"+{clean_p}"
    sub, created = WhatsAppAlertSubscriber.objects.update_or_create(
        phone=formatted_phone,
        defaults={
            "name": name,
            "company_name": company,
            "email": email,
            "categories": categories,
            "preferred_location": location,
            "min_discount_pct": min_disc,
            "is_active": True,
        }
    )

    msg = "You have been successfully subscribed to Surplus WhatsApp Liquidation Alerts!" if created else "Your WhatsApp alert preferences have been updated!"
    return Response({"success": True, "message": msg, "created": created})


def partnership_enquiries_view(request):
    """
    View for the Partnership Enquiries page with AJAX status updates & bulk actions.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    # Handle POST Actions (Status Update / Delete / Bulk)
    if request.method == "POST":
        action = request.POST.get("action")
        enquiry_id = request.POST.get("enquiry_id")
        new_status = request.POST.get("status")
        selected_ids = request.POST.getlist("selected_ids") or ( [enquiry_id] if enquiry_id else [] )

        if action == "update_status" and enquiry_id and new_status:
            PartnershipEnquiry.objects.filter(id=enquiry_id).update(status=new_status.upper())
            cache.delete("partnership_enquiry_counts")
            cache.delete("admin_partnership_enquiries_list")
            if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"success": True, "message": f"Status updated to {new_status.upper()}"})
            return redirect("partnership_enquiries")

        elif action == "delete" and selected_ids:
            PartnershipEnquiry.objects.filter(id__in=selected_ids).delete()
            cache.delete("partnership_enquiry_counts")
            cache.delete("admin_partnership_enquiries_list")
            if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"success": True, "message": "Selected enquiry deleted successfully"})
            return redirect("partnership_enquiries")

    # Consolidated & Cached Status Counts (cached for 60s)
    counts = cache.get("partnership_enquiry_counts")
    if not counts:
        data = PartnershipEnquiry.objects.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(status="PENDING")),
            contacted=Count("id", filter=Q(status="CONTACTED")),
            referral=Count("id", filter=Q(
                Q(partnership_interest__icontains="referral") | Q(business_location__icontains="gcc") | Q(business_location__icontains="uae")
            ))
        )
        counts = {
            "total": data.get("total") or 0,
            "pending": data.get("pending") or 0,
            "contacted": data.get("contacted") or 0,
            "referral": data.get("referral") or data.get("total") or 0,
        }
        cache.set("partnership_enquiry_counts", counts, timeout=60)

    # Cached enquiries list (60s) with lean column selection
    enquiries_list = cache.get("admin_partnership_enquiries_list")
    if enquiries_list is None:
        db_enquiries = (
            PartnershipEnquiry.objects
            .only("id", "name", "email", "business_location", "partnership_interest", "subject", "collaboration_details", "created_at", "status")
            .order_by("-created_at")
        )
        enquiries_list = []
        for item in db_enquiries:
            enquiries_list.append({
                "id": item.id,
                "name": item.name,
                "email": item.email,
                "location": item.business_location or "N/A",
                "interest": item.partnership_interest or "Partnership",
                "subject": item.subject or "Strategic Proposal",
                "collaboration_details": item.collaboration_details.strip() if item.collaboration_details else "",
                "date": timezone.localtime(item.created_at).strftime("%b. %d, %Y") if item.created_at else "",
                "time": timezone.localtime(item.created_at).strftime("%I:%M %p").lower() if item.created_at else "",
                "status": item.status,
            })
        cache.set("admin_partnership_enquiries_list", enquiries_list, timeout=60)

    context = {
        "admin": admin_user,
        "enquiries": enquiries_list,
        "counts": counts,
        "page_title": "Partnership Enquiries",
        "page_subtitle": "Manage Partnership Proposals & GCC Vendor Networks"
    }
    return render(request, "partnership_enquiries.html", context)




def main_categories_view(request):
    """
    Unified view for Categories Management.
    Handles listing, creating, editing, and deleting Main Categories and Subcategories.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add_main_category":
            name = request.POST.get("name")
            slug = request.POST.get("slug")
            description = request.POST.get("description", "")
            is_active = request.POST.get("is_active") == "on"
            image = request.FILES.get("image")
            MainCategory.objects.create(
                name=name, slug=slug, description=description, is_active=is_active, image=image
            )
            return redirect("main_categories")

        elif action == "edit_main_category":
            cat_id = request.POST.get("main_category_id")
            cat = MainCategory.objects.filter(id=cat_id).first()
            if cat:
                cat.name = request.POST.get("name", cat.name)
                cat.slug = request.POST.get("slug", cat.slug)
                cat.description = request.POST.get("description", "")
                cat.is_active = request.POST.get("is_active") == "on"
                if request.FILES.get("image"):
                    cat.image = request.FILES.get("image")
                cat.save()
            return redirect("main_categories")

        elif action == "delete_main_category":
            cat_id = request.POST.get("main_category_id")
            MainCategory.objects.filter(id=cat_id).delete()
            return redirect("main_categories")
        
        elif action == "add_sub_category":
            parent_id = request.POST.get("main_category_id")
            name = request.POST.get("name")
            slug = request.POST.get("slug")
            description = request.POST.get("description", "")
            is_active = request.POST.get("is_active") == "on"
            parent = MainCategory.objects.get(id=parent_id)
            SubCategory.objects.create(
                main_category=parent, name=name, slug=slug, description=description, is_active=is_active
            )
            return redirect("main_categories")

        elif action == "edit_sub_category":
            sub_id = request.POST.get("sub_category_id")
            sub = SubCategory.objects.filter(id=sub_id).first()
            if sub:
                sub.name = request.POST.get("name", sub.name)
                sub.slug = request.POST.get("slug", sub.slug)
                sub.description = request.POST.get("description", "")
                sub.is_active = request.POST.get("is_active") == "on"
                sub.save()
            return redirect("main_categories")

        elif action == "delete_sub_category":
            sub_id = request.POST.get("sub_category_id")
            SubCategory.objects.filter(id=sub_id).delete()
            return redirect("main_categories")

    # Prefetch related subcategories to avoid N+1 queries in the template accordion
    main_categories = MainCategory.objects.prefetch_related("subcategories").all()

    context = {
        "admin": admin_user,
        "categories": main_categories,
        "page_title": "Categories Management",
    }
    return render(request, "main_categories.html", context)


# ==========================================
# PRODUCT MANAGEMENT VIEWS
# ==========================================

def all_products_view(request):
    """
    List approved products with standard dashboard table layout.
    Supports bulk actions for changing active/inactive status,
    as well as category filter, country wise filter, and search.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.db.models import Q
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from django.core.cache import cache
    from .models import MainCategory

    if request.method == "POST":
        action = request.POST.get("bulk_action")
        selected_ids = request.POST.getlist("selected_products")
        if selected_ids and action:
            if action == "Mark Active":
                Product.objects.filter(id__in=selected_ids, enquiry_status__iexact="APPROVED").update(is_active=True)
            elif action == "Mark Inactive":
                Product.objects.filter(id__in=selected_ids).update(is_active=False)
            elif action == "Delete Selected":
                Product.objects.filter(id__in=selected_ids).delete()
        return redirect(request.get_full_path())

    search_query = request.GET.get("q", "").strip()
    category_filter = request.GET.get("category", "").strip()
    country_filter = request.GET.get("country", "").strip()
    page_num = request.GET.get("page", 1)

    # Categories list: cached for 15 minutes to eliminate full-table scan on every page request
    all_categories = cache.get("all_products_categories_list")
    if all_categories is None:
        mc_names = list(MainCategory.objects.filter(is_active=True).values_list("name", flat=True).distinct())
        prod_cats = list(Product.objects.filter(category__isnull=False).values_list("category__name", flat=True).distinct())
        all_categories = sorted(list(set(c.strip() for c in (mc_names + prod_cats) if c and c.strip())))
        cache.set("all_products_categories_list", all_categories, timeout=900)

    # Countries list: cached for 15 minutes to eliminate full-table scan on every page request
    all_countries = cache.get("all_products_countries_list")
    if all_countries is None:
        db_countries = list(Product.objects.exclude(inventory_country="").exclude(inventory_country__isnull=True).values_list("inventory_country", flat=True).distinct())
        all_countries = sorted(list(set(c.strip() for c in (db_countries + STANDARD_COUNTRIES) if c and c.strip())))
        cache.set("all_products_countries_list", all_countries, timeout=900)

    # Filter to show approved products (both active and inactive) with lean column footprint
    products_qs = Product.objects.select_related("category", "subcategory", "vendor").prefetch_related("images").defer(
        "description", "reason_to_sell", "warranty_attachment", "third_party_documents"
    ).filter(
        Q(enquiry_status__iexact="APPROVED") | Q(enquiry_status__iexact="approved")
    ).order_by("-created_at")
    selected_user = _resolve_selected_vendor(request)
    if selected_user:
        products_qs = products_qs.filter(vendor_id=selected_user.id)
    approved_enquiries = SellerProductEnquiry.objects.none()

    # Category Wise Filter
    if category_filter and category_filter.lower() != "all":
        products_qs = products_qs.filter(
            Q(category__name__iexact=category_filter) |
            Q(category__name__icontains=category_filter) |
            Q(subcategory__name__icontains=category_filter)
        )

    # Country Wise Filter
    if country_filter and country_filter.lower() != "all":
        products_qs = products_qs.filter(
            Q(inventory_country__iexact=country_filter) |
            Q(inventory_country__icontains=country_filter) |
            Q(inventory_location__icontains=country_filter) |
            Q(manufacturing_country__iexact=country_filter)
        )

    # Search Query Filter
    if search_query:
        prod_filter = (
            Q(product_name__icontains=search_query) |
            Q(product_id__icontains=search_query) |
            Q(product_code__icontains=search_query) |
            Q(model_no__icontains=search_query) |
            Q(brand_name__icontains=search_query) |
            Q(vendor__email__icontains=search_query) |
            Q(vendor__username__icontains=search_query) |
            Q(vendor__full_name__icontains=search_query) |
            Q(vendor__company_name__icontains=search_query)
        )
        if search_query.upper().startswith("USR-"):
            try:
                vid = int(search_query[4:].strip())
                prod_filter |= Q(vendor__id=vid)
            except ValueError:
                pass
        products_qs = products_qs.filter(prod_filter)

    paginator = Paginator(products_qs, 50)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "admin": admin_user,
        "products": page_obj,
        "page_obj": page_obj,
        "approved_enquiries": approved_enquiries,
        "search_query": search_query,
        "category_filter": category_filter,
        "country_filter": country_filter,
        "categories": all_categories,
        "countries": all_countries,
        "total_count": paginator.count,
        "page_title": "All Products",
    }
    return render(request, "all_products.html", context)


def toggle_product_status_view(request, product_id):
    """
    Toggles the is_active status (Active / Inactive) of a product.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.shortcuts import get_object_or_404
    product = get_object_or_404(Product, id=product_id)
    if not product.is_active:
        if str(product.enquiry_status).upper() != "APPROVED":
            from django.contrib import messages
            messages.error(request, "Cannot activate product: Product enquiry must be APPROVED before it can be marked active.")
            next_url = request.META.get("HTTP_REFERER") or f"/admin/products/{product_id}/"
            return redirect(next_url)
        product.is_active = True
    else:
        product.is_active = False
    product.save()

    next_url = request.META.get("HTTP_REFERER") or f"/admin/products/{product_id}/"
    return redirect(next_url)


def expired_products_view(request):
    """
    List and manage expired and expiring products with shelf-life tracking.
    Supports filtering by expiration timeframes (already expired, expiring soon, active & expired),
    status filters, search, and bulk actions (extend expiry date, mark inactive, delete).
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.db.models import Q
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from django.contrib import messages
    from django.utils import timezone
    import datetime

    today = timezone.now().date()

    if request.method == "POST":
        action = request.POST.get("bulk_action", "").strip()
        selected_ids = request.POST.getlist("selected_products")
        if selected_ids and action:
            if action == "Mark Inactive":
                updated = Product.objects.filter(id__in=selected_ids).update(is_active=False)
                messages.success(request, f"Successfully marked {updated} product(s) as inactive.")
            elif action == "Mark Active":
                updated = Product.objects.filter(id__in=selected_ids, enquiry_status__iexact="APPROVED").update(is_active=True)
                messages.success(request, f"Successfully marked {updated} approved product(s) as active.")
            elif action.startswith("Extend"):
                days = 30
                if "60" in action:
                    days = 60
                elif "90" in action:
                    days = 90

                prods_to_update = Product.objects.filter(id__in=selected_ids)
                count = 0
                for prod in prods_to_update:
                    base = prod.expiry_date if (prod.expiry_date and prod.expiry_date >= today) else today
                    prod.expiry_date = base + datetime.timedelta(days=days)
                    prod.save(update_fields=["expiry_date", "updated_at"])
                    count += 1
                messages.success(request, f"Successfully extended expiry date by {days} days for {count} product(s).")
            elif action == "Delete Selected":
                deleted_count, _ = Product.objects.filter(id__in=selected_ids).delete()
                messages.success(request, f"Successfully deleted {deleted_count} product(s).")

        return redirect(request.get_full_path())

    filter_type = request.GET.get("filter", "expired").strip().lower()
    status_filter = request.GET.get("status", "all").strip().lower()
    search_query = request.GET.get("q", "").strip()
    page_num = request.GET.get("page", 1)

    # Base Queryset with relations (defer heavy unused text/document columns)
    products_qs = Product.objects.select_related(
        "category", "subcategory", "vendor", "admin"
    ).prefetch_related("images").defer(
        "description", "reason_to_sell", "warranty_attachment", "third_party_documents"
    )

    # Timeframe filter
    if filter_type == "soon":
        products_qs = products_qs.filter(
            expiry_date__gte=today,
            expiry_date__lte=today + datetime.timedelta(days=30)
        ).order_by("expiry_date", "-created_at")
    elif filter_type == "active_expired":
        products_qs = products_qs.filter(
            expiry_date__lt=today,
            is_active=True
        ).order_by("-expiry_date", "-created_at")
    elif filter_type == "all":
        products_qs = products_qs.filter(
            expiry_date__isnull=False
        ).order_by("-expiry_date", "-created_at")
    else:  # default 'expired'
        filter_type = "expired"
        products_qs = products_qs.filter(
            expiry_date__lt=today
        ).order_by("-expiry_date", "-created_at")

    # Status filter
    if status_filter in ("approved", "pending", "declined"):
        products_qs = products_qs.filter(enquiry_status__iexact=status_filter)

    # Search filter
    if search_query:
        prod_filter = (
            Q(product_name__icontains=search_query) |
            Q(product_id__icontains=search_query) |
            Q(product_code__icontains=search_query) |
            Q(model_no__icontains=search_query) |
            Q(brand_name__icontains=search_query) |
            Q(vendor__email__icontains=search_query) |
            Q(vendor__username__icontains=search_query) |
            Q(vendor__full_name__icontains=search_query) |
            Q(vendor__company_name__icontains=search_query)
        )
        if search_query.upper().startswith("USR-"):
            try:
                vid = int(search_query[4:].strip())
                prod_filter |= Q(vendor__id=vid)
            except ValueError:
                pass
        products_qs = products_qs.filter(prod_filter)

    # Global KPI counts across all products (single aggregate query, cached 5m)
    counts = cache.get("expired_products_kpis_v1")
    if counts is None:
        soon_cutoff = today + datetime.timedelta(days=30)
        exp_agg = Product.objects.aggregate(
            expired=Count("id", filter=Q(expiry_date__lt=today)),
            soon=Count("id", filter=Q(expiry_date__gte=today, expiry_date__lte=soon_cutoff)),
            active_expired=Count("id", filter=Q(expiry_date__lt=today, is_active=True)),
            total_monitored=Count("id", filter=Q(expiry_date__isnull=False)),
        )
        counts = {
            "expired": exp_agg["expired"] or 0,
            "soon": exp_agg["soon"] or 0,
            "active_expired": exp_agg["active_expired"] or 0,
            "total_monitored": exp_agg["total_monitored"] or 0,
        }
        cache.set("expired_products_kpis_v1", counts, timeout=300)

    paginator = Paginator(products_qs, 25)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    # Annotate items on current page with calculated relative days
    for prod in page_obj:
        if prod.expiry_date:
            delta = (prod.expiry_date - today).days
            prod.days_diff = delta
            prod.is_past_expiry = (delta < 0)
            prod.days_overdue = abs(delta) if delta < 0 else 0
            prod.is_expiring_today = (delta == 0)
            prod.days_remaining = delta if delta > 0 else 0
        else:
            prod.days_diff = None
            prod.is_past_expiry = False
            prod.days_overdue = 0
            prod.is_expiring_today = False
            prod.days_remaining = 0

    context = {
        "admin": admin_user,
        "products": page_obj,
        "page_obj": page_obj,
        "counts": counts,
        "filter_type": filter_type,
        "status_filter": status_filter,
        "search_query": search_query,
        "today": today,
        "page_title": "Expired Products",
    }
    return render(request, "expired_products.html", context)


def similar_products_view(request):
    """
    Dashboard for discovering similar, competing, and duplicate products across catalog.
    Supports:
    - Duplicate detection by Model Number / Part Number / Title
    - Price variance analysis between duplicate submissions
    - Brand & Category clusters
    - Single product similarity inspector (target_id)
    - Bulk status actions (deactivate duplicates, delete)
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    import re
    from django.db.models import Count, Min, Max, Avg, Q, F
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from django.contrib import messages
    from .models import MainCategory, Product

    if request.method == "POST":
        action = request.POST.get("bulk_action", "").strip()
        selected_ids = request.POST.getlist("selected_products")
        if selected_ids and action:
            if action == "Mark Inactive":
                updated = Product.objects.filter(id__in=selected_ids).update(is_active=False)
                messages.success(request, f"Successfully marked {updated} product(s) as inactive.")
            elif action == "Mark Active":
                updated = Product.objects.filter(id__in=selected_ids, enquiry_status__iexact="APPROVED").update(is_active=True)
                messages.success(request, f"Successfully marked {updated} approved product(s) as active.")
            elif action == "Delete Selected":
                deleted_count, _ = Product.objects.filter(id__in=selected_ids).delete()
                messages.success(request, f"Successfully deleted {deleted_count} product(s).")
        return redirect(request.get_full_path())

    mode = request.GET.get("mode", "duplicates").strip().lower()
    search_query = request.GET.get("q", "").strip()
    category_filter = request.GET.get("category", "").strip()
    target_id = request.GET.get("target_id", "").strip()
    page_num = request.GET.get("page", 1)

    target_product = None
    similar_matches = []

    # Single Product Similarity Inspector
    if target_id:
        try:
            target_product = Product.objects.select_related("category", "subcategory", "vendor", "admin").prefetch_related("images").get(id=int(target_id))
            sim_qs = Product.objects.exclude(id=target_product.id).select_related("category", "subcategory", "vendor", "admin").prefetch_related("images")

            model_match_q = Q(model_no__iexact=target_product.model_no) if target_product.model_no else Q(pk=None)
            name_words = [w.lower() for w in re.findall(r'\b[A-Za-z0-9]{3,}\b', target_product.product_name or '') if len(w) >= 3]

            word_q = Q()
            for w in name_words[:4]:
                word_q |= Q(product_name__icontains=w)

            brand_cat_q = Q()
            if target_product.brand_name and target_product.category:
                brand_cat_q = Q(brand_name__iexact=target_product.brand_name, category=target_product.category)
            elif target_product.brand_name:
                brand_cat_q = Q(brand_name__iexact=target_product.brand_name)

            sim_candidates = sim_qs.filter(model_match_q | brand_cat_q | word_q)[:50]

            for cand in sim_candidates:
                score = 0
                match_reasons = []

                if target_product.model_no and cand.model_no and cand.model_no.strip().lower() == target_product.model_no.strip().lower():
                    score += 50
                    match_reasons.append(f"Model No: {cand.model_no}")
                elif target_product.model_no and cand.model_no and (cand.model_no.strip().lower() in target_product.model_no.strip().lower() or target_product.model_no.strip().lower() in cand.model_no.strip().lower()):
                    score += 30
                    match_reasons.append(f"Partial Model: {cand.model_no}")

                if target_product.brand_name and cand.brand_name and cand.brand_name.strip().lower() == target_product.brand_name.strip().lower():
                    score += 25
                    match_reasons.append(f"Brand: {cand.brand_name}")

                if target_product.category and cand.category and cand.category_id == target_product.category_id:
                    score += 15
                    match_reasons.append("Same Category")

                cand_words = set(w.lower() for w in re.findall(r'\b[A-Za-z0-9]{3,}\b', cand.product_name or ''))
                common_words = set(name_words) & cand_words
                if common_words:
                    word_ratio = len(common_words) / max(len(name_words), 1)
                    word_score = int(word_ratio * 20)
                    score += word_score
                    if word_score > 5:
                        match_reasons.append(f"Keywords: {', '.join(list(common_words)[:3])}")

                price_diff_pct = None
                if target_product.liquidating_price and cand.liquidating_price and target_product.liquidating_price > 0:
                    diff = ((cand.liquidating_price - target_product.liquidating_price) / target_product.liquidating_price) * 100
                    price_diff_pct = round(diff, 1)

                cand.similarity_score = min(score, 100)
                cand.match_reasons = match_reasons
                cand.price_diff_pct = price_diff_pct
                similar_matches.append(cand)

            similar_matches.sort(key=lambda x: x.similarity_score, reverse=True)
            similar_matches = similar_matches[:20]
        except (Product.DoesNotExist, ValueError):
            target_product = None
            similar_matches = []

    # KPI counts across catalog (consolidated & cached 5m; invalidated on Product mutations)
    counts = cache.get("similar_products_kpis_v1")
    if counts is None:
        model_dupe_rows = list(
            Product.objects.exclude(model_no="")
            .exclude(model_no__isnull=True)
            .values("model_no")
            .annotate(c=Count("id"), min_p=Min("liquidating_price"), max_p=Max("liquidating_price"))
            .filter(c__gt=1)
        )
        dupe_model_groups_count = len(model_dupe_rows)
        dupe_model_items_count = sum(r["c"] for r in model_dupe_rows)
        variance_groups_count = sum(
            1 for r in model_dupe_rows
            if r["min_p"] is not None and r["max_p"] is not None and r["min_p"] < r["max_p"]
        )
        brand_clusters_count = (
            Product.objects.exclude(brand_name="")
            .exclude(brand_name__isnull=True)
            .values("brand_name", "category")
            .annotate(c=Count("id"))
            .filter(c__gt=1)
            .count()
        )
        counts = {
            "dupe_groups": dupe_model_groups_count,
            "dupe_items": dupe_model_items_count,
            "variance_groups": variance_groups_count,
            "brand_clusters": brand_clusters_count,
        }
        cache.set("similar_products_kpis_v1", counts, timeout=300)

    from django.db.models import Prefetch
    from .models import ProductImage
    img_prefetch = Prefetch(
        "images",
        queryset=ProductImage.objects.only("id", "product_id", "image", "image_url", "is_cover", "is_real_photo", "uploaded_at"),
    )

    cluster_list = []

    if mode == "brand_clusters":
        base_groups = (
            Product.objects.exclude(brand_name="")
            .exclude(brand_name__isnull=True)
            .values("brand_name", "category__name", "category_id")
            .annotate(
                total_items=Count("id"),
                min_price=Min("liquidating_price"),
                max_price=Max("liquidating_price"),
            )
            .filter(total_items__gt=1)
        )
        if category_filter and category_filter != "all":
            base_groups = base_groups.filter(Q(category__name__iexact=category_filter) | Q(category__name__icontains=category_filter))
        if search_query:
            base_groups = base_groups.filter(Q(brand_name__icontains=search_query) | Q(category__name__icontains=search_query))

        base_groups = base_groups.order_by("-total_items")

        paginator = Paginator(base_groups, 10)
        try:
            page_obj = paginator.page(page_num)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

        page_groups = list(page_obj)
        grouped_prods = {}
        if page_groups:
            pair_q = Q()
            for g in page_groups:
                pair_q |= Q(brand_name__iexact=g["brand_name"], category_id=g["category_id"])
            batch_prods = (
                Product.objects.filter(pair_q)
                .select_related("vendor", "category", "admin")
                .prefetch_related(img_prefetch)
                .defer("description", "warranty_attachment", "third_party_documents")
                .order_by("-created_at")
            )
            for p in batch_prods:
                k = ((p.brand_name or "").strip().lower(), p.category_id)
                bucket = grouped_prods.setdefault(k, [])
                if len(bucket) < 10:
                    bucket.append(p)

        for g in page_groups:
            b_name = g["brand_name"]
            c_name = g["category__name"]
            prods = grouped_prods.get(((b_name or "").strip().lower(), g["category_id"]), [])
            cluster_list.append({
                "type": "brand_cluster",
                "title": f"{b_name} ({c_name or 'Uncategorized'})",
                "badge": "Brand Cluster",
                "badge_class": "bg-primary-subtle text-primary border-primary-subtle",
                "key": b_name,
                "total_items": g["total_items"],
                "min_price": g["min_price"],
                "max_price": g["max_price"],
                "has_variance": g["min_price"] != g["max_price"],
                "currency": prods[0].currency if prods else "USD",
                "products": prods,
            })

    elif mode == "price_variance":
        base_groups = (
            Product.objects.exclude(model_no="")
            .exclude(model_no__isnull=True)
            .values("model_no")
            .annotate(
                total_items=Count("id"),
                min_price=Min("liquidating_price"),
                max_price=Max("liquidating_price"),
            )
            .filter(total_items__gt=1, min_price__lt=F("max_price"))
        )
        if category_filter and category_filter != "all":
            base_groups = base_groups.filter(Q(category__name__iexact=category_filter) | Q(category__name__icontains=category_filter))
        if search_query:
            base_groups = base_groups.filter(Q(model_no__icontains=search_query) | Q(product_name__icontains=search_query))

        base_groups = base_groups.order_by("-total_items")

        paginator = Paginator(base_groups, 10)
        try:
            page_obj = paginator.page(page_num)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

        page_groups = list(page_obj)
        grouped_prods = {}
        if page_groups:
            model_q = Q()
            for g in page_groups:
                model_q |= Q(model_no__iexact=g["model_no"])
            batch_prods = (
                Product.objects.filter(model_q)
                .select_related("vendor", "category", "admin")
                .prefetch_related(img_prefetch)
                .defer("description", "warranty_attachment", "third_party_documents")
                .order_by("liquidating_price")
            )
            for p in batch_prods:
                k = (p.model_no or "").strip().lower()
                grouped_prods.setdefault(k, []).append(p)

        for g in page_groups:
            m_no = g["model_no"]
            prods = grouped_prods.get((m_no or "").strip().lower(), [])
            cluster_list.append({
                "type": "model_variance",
                "title": f"Model: {m_no}",
                "badge": "Price Discrepancy",
                "badge_class": "bg-warning-subtle text-warning border-warning-subtle",
                "key": m_no,
                "total_items": g["total_items"],
                "min_price": g["min_price"],
                "max_price": g["max_price"],
                "has_variance": True,
                "currency": prods[0].currency if prods else "USD",
                "products": prods,
            })

    else:
        mode = "duplicates"
        base_groups = (
            Product.objects.exclude(model_no="")
            .exclude(model_no__isnull=True)
            .values("model_no")
            .annotate(
                total_items=Count("id"),
                min_price=Min("liquidating_price"),
                max_price=Max("liquidating_price"),
            )
            .filter(total_items__gt=1)
        )
        if category_filter and category_filter != "all":
            base_groups = base_groups.filter(Q(category__name__iexact=category_filter) | Q(category__name__icontains=category_filter))
        if search_query:
            base_groups = base_groups.filter(Q(model_no__icontains=search_query) | Q(product_name__icontains=search_query) | Q(brand_name__icontains=search_query))

        base_groups = base_groups.order_by("-total_items")

        paginator = Paginator(base_groups, 10)
        try:
            page_obj = paginator.page(page_num)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

        page_groups = list(page_obj)
        grouped_prods = {}
        if page_groups:
            model_q = Q()
            for g in page_groups:
                model_q |= Q(model_no__iexact=g["model_no"])
            batch_prods = (
                Product.objects.filter(model_q)
                .select_related("vendor", "category", "admin")
                .prefetch_related(img_prefetch)
                .defer("description", "warranty_attachment", "third_party_documents")
                .order_by("liquidating_price", "-created_at")
            )
            for p in batch_prods:
                k = (p.model_no or "").strip().lower()
                grouped_prods.setdefault(k, []).append(p)

        for g in page_groups:
            m_no = g["model_no"]
            prods = grouped_prods.get((m_no or "").strip().lower(), [])
            cluster_list.append({
                "type": "model_duplicate",
                "title": f"Model: {m_no}",
                "badge": "Duplicate Model",
                "badge_class": "bg-danger-subtle text-danger border-danger-subtle",
                "key": m_no,
                "total_items": g["total_items"],
                "min_price": g["min_price"],
                "max_price": g["max_price"],
                "has_variance": g["min_price"] != g["max_price"],
                "currency": prods[0].currency if prods else "USD",
                "products": prods,
            })

    cached_cats = cache.get("main_categories_with_subcats")
    if cached_cats is None:
        cached_cats = list(MainCategory.objects.prefetch_related("subcategories").all())
        cache.set("main_categories_with_subcats", cached_cats, timeout=900)
    all_categories = sorted({c.name for c in cached_cats if getattr(c, "is_active", True) and c.name})

    context = {
        "admin": admin_user,
        "mode": mode,
        "clusters": cluster_list,
        "page_obj": page_obj,
        "counts": counts,
        "search_query": search_query,
        "category_filter": category_filter,
        "categories": all_categories,
        "target_product": target_product,
        "similar_matches": similar_matches,
        "page_title": "Similar & Duplicate Products",
    }
    return render(request, "similar_products.html", context)



STANDARD_COUNTRIES = [
    "Afghanistan", "Albania", "Algeria", "Andorra", "Angola", "Antigua and Barbuda", "Argentina", "Armenia",
    "Australia", "Austria", "Azerbaijan", "Bahamas", "Bahrain", "Bangladesh", "Barbados", "Belarus", "Belgium",
    "Belize", "Benin", "Bhutan", "Bolivia", "Bosnia and Herzegovina", "Botswana", "Brazil", "Brunei", "Bulgaria",
    "Burkina Faso", "Burundi", "Cabo Verde", "Cambodia", "Cameroon", "Canada", "Central African Republic", "Chad",
    "Chile", "China", "Colombia", "Comoros", "Congo", "Costa Rica", "Croatia", "Cuba", "Cyprus", "Czech Republic",
    "Democratic Republic of the Congo", "Denmark", "Djibouti", "Dominica", "Dominican Republic", "Ecuador", "Egypt",
    "El Salvador", "Equatorial Guinea", "Eritrea", "Estonia", "Eswatini", "Ethiopia", "Fiji", "Finland", "France",
    "Gabon", "Gambia", "Georgia", "Germany", "Ghana", "Greece", "Grenada", "Guatemala", "Guinea", "Guinea-Bissau",
    "Guyana", "Haiti", "Honduras", "Hong Kong", "Hungary", "Iceland", "India", "Indonesia", "Iran", "Iraq", "Ireland",
    "Israel", "Italy", "Ivory Coast", "Jamaica", "Japan", "Jordan", "Kazakhstan", "Kenya", "Kiribati", "Kosovo",
    "Kuwait", "Kyrgyzstan", "Laos", "Latvia", "Lebanon", "Lesotho", "Liberia", "Libya", "Liechtenstein", "Lithuania",
    "Luxembourg", "Macau", "Madagascar", "Malawi", "Malaysia", "Maldives", "Mali", "Malta", "Marshall Islands",
    "Mauritania", "Mauritius", "Mexico", "Micronesia", "Moldova", "Monaco", "Mongolia", "Montenegro", "Morocco",
    "Mozambique", "Myanmar", "Namibia", "Nauru", "Nepal", "Netherlands", "New Zealand", "Nicaragua", "Niger",
    "Nigeria", "North Korea", "North Macedonia", "Norway", "Oman", "Pakistan", "Palau", "Palestine", "Panama",
    "Papua New Guinea", "Paraguay", "Peru", "Philippines", "Poland", "Portugal", "Puerto Rico", "Qatar", "Romania",
    "Russia", "Rwanda", "Saint Kitts and Nevis", "Saint Lucia", "Saint Vincent and the Grenadines", "Samoa",
    "San Marino", "Sao Tome and Principe", "Saudi Arabia", "Senegal", "Serbia", "Seychelles", "Sierra Leone",
    "Singapore", "Slovakia", "Slovenia", "Solomon Islands", "Somalia", "South Africa", "South Korea", "South Sudan",
    "Spain", "Sri Lanka", "Sudan", "Suriname", "Sweden", "Switzerland", "Syria", "Taiwan", "Tajikistan", "Tanzania",
    "Thailand", "Timor-Leste", "Togo", "Tonga", "Trinidad and Tobago", "Tunisia", "Turkey", "Turkmenistan", "Tuvalu",
    "Uganda", "Ukraine", "United Arab Emirates", "United Kingdom", "United States", "Uruguay", "Uzbekistan",
    "Vanuatu", "Vatican City", "Venezuela", "Vietnam", "Yemen", "Zambia", "Zimbabwe"
]

STANDARD_CURRENCIES = ["USD", "EUR", "GBP", "AED", "SAR", "INR", "CAD", "AUD", "SGD", "QAR", "KWD", "OMR", "BHD", "JPY", "CNY"]


def _resolve_assisted_intake_vendor(
    seller_name="",
    seller_phone="",
    seller_email="",
    seller_company="",
    seller_location="",
    admin_user=None,
):
    """
    Resolves or creates a dedicated VendorDetails record for Assisted Intake
    (Add Product & Add Lot) using the Seller / Vendor Contact Information entered by admin.
    Never links an external seller submission to the logged-in admin's account, and always
    persists the seller's contact name, mobile number, email, company, and location.
    """
    import re
    import uuid

    seller_name = (seller_name or "").strip()
    seller_phone = (seller_phone or "").strip()
    clean_mobile = re.sub(r"[^\d+]", "", seller_phone).strip() if seller_phone else ""
    phone_digits = re.sub(r"[^\d]", "", clean_mobile)
    clean_email = (seller_email or "").strip().lower()
    seller_company = (seller_company or "").strip()
    seller_location = (seller_location or "").strip()

    if not (seller_name or clean_mobile or clean_email):
        return None

    # Identify admin emails so browser autofill or accidental admin email never hijacks seller details
    admin_emails = set(
        e.strip().lower()
        for e in AdminDetails.objects.values_list("email", flat=True)
        if e and e.strip()
    )
    if admin_user and getattr(admin_user, "email", None):
        admin_emails.add(admin_user.email.strip().lower())

    if clean_email and clean_email in admin_emails:
        admin_names = {
            (getattr(admin_user, "full_name", "") or "").strip().lower(),
            (getattr(admin_user, "username", "") or "").strip().lower(),
        } - {""}
        # If admin entered a distinct seller name/phone, ignore the admin email so we create/match the real seller
        if (seller_name and seller_name.lower() not in admin_names) or phone_digits:
            clean_email = ""

    vendor = None
    # 1. Match by explicit non-admin seller email
    if clean_email:
        cand = VendorDetails.objects.filter(email__iexact=clean_email).first()
        if cand and (cand.email or "").strip().lower() not in admin_emails:
            vendor = cand

    # 2. Match by seller phone (normalized or raw) or previously auto-generated seller email for that phone
    if not vendor and (clean_mobile or seller_phone):
        phone_q = Q()
        if clean_mobile:
            phone_q |= Q(mobile_number__iexact=clean_mobile)
        if seller_phone and seller_phone != clean_mobile:
            phone_q |= Q(mobile_number__iexact=seller_phone)
        if phone_digits:
            phone_q |= Q(email__iexact=f"seller_{phone_digits}@vendor.surplus")
            if len(phone_digits) >= 8:
                phone_q |= Q(email__iexact=f"seller_{phone_digits[-8:]}@offline.surplus.local")
        for cand in VendorDetails.objects.filter(phone_q).order_by("-updated_at", "-id"):
            if (cand.email or "").strip().lower() not in admin_emails:
                vendor = cand
                break

    # 3. Update matched seller record with explicitly submitted Assisted Intake contact fields
    if vendor:
        update_fields = []
        if seller_name and vendor.full_name != seller_name:
            vendor.full_name = seller_name
            update_fields.append("full_name")
        mobile_val = (clean_mobile or seller_phone)[:20]
        if mobile_val and vendor.mobile_number != mobile_val:
            vendor.mobile_number = mobile_val
            update_fields.append("mobile_number")
        if seller_company and vendor.company_name != seller_company:
            vendor.company_name = seller_company
            update_fields.append("company_name")
            if vendor.account_entity_type != "COMPANY":
                vendor.account_entity_type = "COMPANY"
                update_fields.append("account_entity_type")
        if seller_location and vendor.business_location != seller_location:
            vendor.business_location = seller_location
            update_fields.append("business_location")
        if clean_email and vendor.email.lower() != clean_email:
            is_placeholder_email = vendor.email.lower().endswith(("@vendor.surplus", "@offline.surplus.local"))
            if is_placeholder_email and not VendorDetails.objects.filter(email__iexact=clean_email).exclude(pk=vendor.pk).exists():
                vendor.email = clean_email
                update_fields.append("email")
        if update_fields:
            vendor.save(update_fields=update_fields)
        return vendor

    # 4. Create a new VendorDetails record for this Assisted Intake seller
    if not clean_email:
        slug_base = phone_digits if phone_digits else uuid.uuid4().hex[:8]
        cand_email = f"seller_{slug_base}@vendor.surplus"
        suffix = 1
        while VendorDetails.objects.filter(email__iexact=cand_email).exists():
            cand_email = f"seller_{slug_base}_{suffix}@vendor.surplus"
            suffix += 1
        final_email = cand_email
    else:
        final_email = clean_email

    raw_seed = (
        re.sub(r"[^a-zA-Z0-9_]", "", seller_name.lower().replace(" ", "_"))
        if seller_name
        else final_email.split("@")[0]
    ) or f"seller_{uuid.uuid4().hex[:6]}"
    base_uname = raw_seed[:24]
    uname = base_uname
    counter = 1
    while VendorDetails.objects.filter(username=uname).exists():
        uname = f"{base_uname[:18]}_{counter}"
        counter += 1

    return VendorDetails.objects.create(
        username=uname,
        email=final_email,
        full_name=seller_name or uname,
        mobile_number=(clean_mobile or seller_phone)[:20],
        company_name=seller_company,
        business_location=seller_location,
        account_entity_type="COMPANY" if seller_company else "INDIVIDUAL",
        category_interested=[],
        business_type="",
        user_type="SELLER",
        status=True,
    )


def add_product_view(request):
    """
    Form view for adding a new product listing by Admin.
    Associates the product with the logged-in admin user (ADM-XXXX),
    auto-populates Admin Name & Email, allows updating Contact Number, Industry,
    and Business Location, and submits it to Seller Enquiries with status PENDING.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    admin_uid = f"ADM-{admin_user.id:04d}"

    cached_cats = cache.get("main_categories_with_subcats")
    if cached_cats is None:
        cached_cats = list(MainCategory.objects.prefetch_related("subcategories").all())
        cache.set("main_categories_with_subcats", cached_cats, timeout=900)

    main_categories = sorted(
        [c for c in cached_cats if getattr(c, "is_active", True)],
        key=lambda c: (c.name or "").lower(),
    )

    # Group active subcategories by main_category_id for fast client-side cascading dropdown
    subcategories_map = {}
    for mc in main_categories:
        active_subs = sorted(
            [s for s in mc.subcategories.all() if getattr(s, "is_active", True)],
            key=lambda s: (s.name or "").lower(),
        )
        if active_subs:
            subcategories_map[mc.id] = [{"id": s.id, "name": s.name} for s in active_subs]
    subcategories_json = json.dumps(subcategories_map)

    REASON_TO_SELL_OPTIONS = [
        "Surplus Inventory",
        "Overstock Clearance",
        "Business Closure",
        "Asset Liquidation",
        "Canceled Project",
    ]

    from .models import get_next_product_code
    suggested_product_code = get_next_product_code()

    if request.method == "POST":
        # 0. Seller / Vendor Contact Information (Assisted Intake via WhatsApp / Email)
        seller_name = request.POST.get("seller_name", "").strip()
        seller_phone = request.POST.get("seller_phone", "").strip()
        seller_email = request.POST.get("seller_email", "").strip()
        seller_company = request.POST.get("seller_company", "").strip()
        seller_location = request.POST.get("seller_location", "").strip()
        intake_channel = request.POST.get("intake_channel", "WhatsApp").strip()

        # 1. Product Specifications (Strictly matching SimpleListingModal)
        product_name = (request.POST.get("product_name") or request.POST.get("title") or "").strip()
        product_code = (request.POST.get("product_code") or "").strip()
        category_id = request.POST.get("category_id") or request.POST.get("category")
        subcategory_id = request.POST.get("subcategory_id") or request.POST.get("subcategory")
        brand_name = (request.POST.get("brand_name") or request.POST.get("brand") or "").strip()
        model_no = (request.POST.get("model_no") or request.POST.get("sku") or "").strip()
        inventory_country = request.POST.get("inventory_country", "").strip()
        inventory_location = request.POST.get("inventory_location", "").strip()
        manufacturing_country = request.POST.get("manufacturing_country", "").strip()
        if not inventory_location:
            inventory_location = seller_location.strip()

        manufacturing_year_str = request.POST.get("manufacturing_year", "").strip()
        manufacturing_year = int(manufacturing_year_str) if (manufacturing_year_str and manufacturing_year_str.isdigit()) else None

        dimensions = request.POST.get("dimensions", "").strip()

        expiry_date_str = request.POST.get("expiry_date", "").strip()
        expiry_date = parse_date(expiry_date_str) if expiry_date_str else None

        quantity_str = request.POST.get("quantity", "1").strip()
        try:
            quantity = max(1, int(quantity_str))
        except (ValueError, TypeError):
            quantity = 1

        moq_str = (request.POST.get("moq") or "").strip()
        moq_val = None
        if moq_str:
            try:
                moq_val = max(1, int(moq_str))
            except (ValueError, TypeError):
                moq_val = None

        currency = (request.POST.get("currency") or "USD").strip().upper()
        if len(currency) > 3 and "-" in currency:
            currency = currency.split("-")[0].strip()

        msrp_str = (request.POST.get("msrp") or "0").strip()
        try:
            msrp = Decimal(msrp_str).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except Exception:
            msrp = Decimal("0.00")

        lp_str = (request.POST.get("liquidating_price") or request.POST.get("liquidation_price") or request.POST.get("price") or "0").strip()
        try:
            liquidating_price = Decimal(lp_str).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except Exception:
            liquidating_price = Decimal("0.00")

        # Excluded export countries
        excluded_countries_raw = request.POST.getlist("excluded_countries")
        if not excluded_countries_raw:
            raw_text = request.POST.get("excluded_countries_text", "")
            excluded_countries = [c.strip() for c in raw_text.split(",") if c.strip()]
        else:
            excluded_countries = [str(c).strip() for c in excluded_countries_raw if str(c).strip()]

        description = request.POST.get("description", "").strip()
        reason_to_sell = (request.POST.get("reason_to_sell") or "Surplus Inventory").strip()

        # Warranty terms & document
        warranty_included = request.POST.get("warranty_included") in ("on", "true", "1", True)
        warranty = request.POST.get("warranty", "").strip() if warranty_included else ""
        warranty_attachment = ""
        if warranty_included and "warranty_document" in request.FILES:
            w_file = request.FILES["warranty_document"]
            saved_path = default_storage.save(f"products/documents/{w_file.name}", w_file)
            warranty_attachment = default_storage.url(saved_path)

        # 3rd Party Certificate & document
        third_party_cert = request.POST.get("third_party_certificate") in ("on", "true", "1", True)
        third_party_documents = ""
        if third_party_cert and "certificate_document" in request.FILES:
            c_file = request.FILES["certificate_document"]
            saved_path = default_storage.save(f"products/documents/{c_file.name}", c_file)
            third_party_documents = default_storage.url(saved_path)

        # Product Images Multi-Upload
        image_files = []
        seen_names = set()
        for fkey in ["images", "image", "gallery_images", "product_images", "photos", "files"]:
            if fkey in request.FILES:
                for f in request.FILES.getlist(fkey):
                    if f.name not in seen_names:
                        seen_names.add(f.name)
                        image_files.append(f)
        for key in request.FILES:
            if key not in ["images", "image", "gallery_images", "product_images", "photos", "files"]:
                if any(sub in key.lower() for sub in ["image", "photo", "pic", "file"]):
                    for f in request.FILES.getlist(key):
                        if f.name not in seen_names:
                            seen_names.add(f.name)
                            image_files.append(f)

        # Validation of Mandatory Fields matching SimpleListingModal
        errors = []
        if not seller_name:
            errors.append("Seller Contact Name is required (record which vendor gave these product details).")
        if not seller_phone:
            errors.append("WhatsApp / Mobile Number is required for the seller.")
        if not product_name:
            errors.append("Product Title / Name is required.")
        if product_code and Product.objects.filter(product_code__iexact=product_code).exists():
            errors.append(f"Product Code '{product_code}' is already in use by another product.")
        if not category_id:
            errors.append("Product Category is required.")
        if not subcategory_id:
            errors.append("Subcategory is required.")
        if not manufacturing_country:
            errors.append("Manufacturing Country is required.")
        if quantity < 1:
            errors.append("Available Quantity must be at least 1.")
        if msrp <= Decimal("0.00"):
            errors.append("Original / Retail MSRP Price (Per Unit) must be greater than 0.")
        if liquidating_price <= Decimal("0.00"):
            errors.append("Liquidating / Surplus Price (Per Unit) must be greater than 0.")
        elif msrp > Decimal("0.00"):
            max_allowed_lp = (msrp * Decimal("0.40")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if liquidating_price > max_allowed_lp:
                errors.append(f"Minimum 60% discount required. Liquidation price cannot exceed 40% of MSRP ({currency} {max_allowed_lp}).")
        if not description:
            errors.append("Description & Technical Condition is required.")
        if not reason_to_sell:
            errors.append("Reason to Sell is required.")
        if not image_files:
            errors.append("At least one Product Image is required.")

        if errors:
            for err in errors:
                messages.error(request, err)
            context = {
                "admin": admin_user,
                "admin_uid": admin_uid,
                "categories": main_categories,
                "subcategories_json": subcategories_json,
                "countries": STANDARD_COUNTRIES,
                "currencies": STANDARD_CURRENCIES,
                "reason_to_sell_options": REASON_TO_SELL_OPTIONS,
                "form_data": request.POST,
                "suggested_product_code": suggested_product_code,
                "page_title": "Add New Product",
            }
            return render(request, "add_product.html", context)

        # 3. Resolve Categories
        category_obj = MainCategory.objects.filter(id=int(category_id)).first()
        subcategory_obj = SubCategory.objects.filter(id=int(subcategory_id)).first()
        if subcategory_obj and not category_obj:
            category_obj = subcategory_obj.main_category

        # 4. Resolve or Auto-Register VendorDetails for this Seller (WhatsApp / Email Intake)
        import re
        clean_mobile = re.sub(r"[^\d+]", "", seller_phone).strip() if seller_phone else ""
        vendor = _resolve_assisted_intake_vendor(
            seller_name=seller_name,
            seller_phone=seller_phone,
            seller_email=seller_email,
            seller_company=seller_company,
            seller_location=seller_location,
            admin_user=admin_user,
        )

        # 5. Calculate Discount / Offer Percentage
        if msrp and msrp > 0 and liquidating_price and msrp > liquidating_price:
            offer = (((msrp - liquidating_price) / msrp) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            offer = Decimal("0.00")

        # 6. Save Product Record with PENDING Enquiry Status (linked to both Admin and Vendor)
        raw_data_info = {
            "intake_channel": intake_channel,
            "intake_admin_id": admin_uid,
            "intake_admin_name": admin_user.full_name or admin_user.username,
            "intake_admin_email": admin_user.email,
            "seller_name": seller_name,
            "seller_phone": clean_mobile,
            "inventory_country": inventory_country,
            "inventory_location": inventory_location,
        }
        product = Product.objects.create(
            admin=admin_user,
            vendor=vendor,
            intake_channel=intake_channel,
            raw_data=raw_data_info,
            product_code=product_code,
            product_name=product_name,
            category=category_obj,
            subcategory=subcategory_obj,
            brand_name=brand_name,
            model_no=model_no,
            manufacturing_country=manufacturing_country,
            inventory_country=inventory_country,
            inventory_location=inventory_location,
            manufacturing_year=manufacturing_year,
            dimensions=dimensions,
            expiry_date=expiry_date,
            excluded_countries=excluded_countries,
            quantity=quantity,
            moq=moq_val,
            currency=currency,
            liquidating_price=liquidating_price,
            msrp=msrp,
            offer=offer,
            description=description,
            reason_to_sell=reason_to_sell,
            warranty=warranty,
            warranty_attachment=warranty_attachment,
            third_party_certificate=third_party_cert,
            third_party_documents=third_party_documents,
            enquiry_status="PENDING",
            is_active=False,
        )

        # 7. Save Product Images (first selected image from UI is the designated cover image)
        cover_set = False
        for img_file in image_files:
            fname_low = str(getattr(img_file, "name", "") or "").lower()
            is_vid_file = any(fname_low.endswith(ext) for ext in (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v"))
            make_cover = (not cover_set) and (not is_vid_file)
            pi = ProductImage.objects.create(
                product=product,
                image=img_file,
                is_real_photo=True,
                is_cover=make_cover,
            )
            if make_cover:
                cover_set = True
            if pi.image and not pi.image_url:
                try:
                    pi.image_url = pi.image.url
                    pi.save(update_fields=["image_url"])
                except Exception:
                    pass

        vendor_info_str = f" for seller '{vendor.full_name}' ({vendor.vendor_id}) via {intake_channel}" if vendor else ""
        messages.success(
            request,
            f"Product '{product.product_name}' ({product.product_id}) added successfully{vendor_info_str} by Admin {admin_uid} and submitted to Seller Enquiries."
        )
        return redirect("seller_enquiries")

    context = {
        "admin": admin_user,
        "admin_uid": admin_uid,
        "categories": main_categories,
        "subcategories_json": subcategories_json,
        "countries": STANDARD_COUNTRIES,
        "currencies": STANDARD_CURRENCIES,
        "reason_to_sell_options": REASON_TO_SELL_OPTIONS,
        "suggested_product_code": suggested_product_code,
        "page_title": "Add New Product",
    }
    return render(request, "add_product.html", context)


def add_lot_view(request):
    """
    Form view for creating a new Lot batch package with full specs.
    Strictly matches surplus-frontend LotImportModal specifications,
    with Assisted Offline Seller Intake support for Admin.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    admin_uid = f"ADM-{admin_user.id:04d}"

    condition_options = ["New", "Like New", "Returns", "Used", "Salvage", "Mixed"]
    source_type_options = ["Overstock", "Customer Returns", "Liquidation", "Closeout", "Surplus", "Other"]
    stock_age_options = ["Current / < 6 Months", "6 - 12 Months", "1 - 2 Years", "Over 2 Years", "Mixed Ages"]
    unit_type_options = ["Pieces / Units", "Pairs", "Kilograms (kg)", "Pounds (lbs)", "Mixed Types"]
    load_type_options = ["Pallet", "LTL", "Truckload", "Container", "Other"]
    shipping_size_options = [
        "Small Parcel / Box",
        "Single Pallet",
        "Multi-Pallet / LTL",
        "Full Truckload (FTL)",
        "20ft / 40ft Container"
    ]
    shipping_terms_options = ["Buyer Arranges Freight", "Seller Arranges Freight", "Free Shipping"]
    sale_method_options = [
        {"value": "offer", "label": "Negotiable"},
        {"value": "fixed", "label": "Fixed Price"},
        {"value": "auction", "label": "Auction"}
    ]
    currency_options = ["USD", "AED", "SAR", "EUR", "GBP"]
    excluded_countries_options = STANDARD_COUNTRIES
    standard_categories = [
        "Electricals",
        "Electronics",
        "Apparel",
        "Industrial Hardware",
        "Automotive & Spare Parts",
        "Home & Living",
        "Tools & Machinery",
        "Medical & Health",
        "General Surplus",
        "Other"
    ]
    try:
        from AdminApp.models import MainCategory
        db_main_cats = list(MainCategory.objects.filter(is_active=True).values_list("name", flat=True))
    except Exception:
        db_main_cats = []

    combined_categories = []
    for c in db_main_cats + standard_categories:
        c_clean = str(c).strip()
        if c_clean and c_clean not in combined_categories:
            combined_categories.append(c_clean)

    import json

    context = {
        "admin": admin_user,
        "admin_uid": admin_uid,
        "condition_options": condition_options,
        "source_type_options": source_type_options,
        "stock_age_options": stock_age_options,
        "unit_type_options": unit_type_options,
        "load_type_options": load_type_options,
        "shipping_size_options": shipping_size_options,
        "shipping_terms_options": shipping_terms_options,
        "sale_method_options": sale_method_options,
        "currency_options": currency_options,
        "excluded_countries_options": excluded_countries_options,
        "standard_categories": combined_categories,
        "categories_json": json.dumps(combined_categories),
        "countries": STANDARD_COUNTRIES,
        "page_title": "Add Lot Request (Assisted Offline Intake)",
    }

    if request.method == "POST":
        from django.core.files.storage import default_storage
        from django.contrib import messages
        import uuid
        import re

        # --- 0. Assisted Offline Seller Intake ---
        intake_channel = request.POST.get("intake_channel", "WhatsApp").strip() or "WhatsApp"
        seller_name = request.POST.get("seller_name", "").strip()
        seller_phone = request.POST.get("seller_phone", "").strip()
        seller_email = request.POST.get("seller_email", "").strip()
        seller_company = request.POST.get("seller_company", "").strip()
        seller_location = request.POST.get("seller_location", "").strip()
        intake_notes = request.POST.get("intake_notes", "").strip()

        if not seller_name:
            messages.error(request, "Seller Contact Name is required (record which vendor provided these lot details).")
            return render(request, "add_lot.html", {**context, "form_data": request.POST})
        if not seller_phone:
            messages.error(request, "WhatsApp / Mobile Number is required for the seller.")
            return render(request, "add_lot.html", {**context, "form_data": request.POST})

        # Lookup or auto-register dedicated Seller VendorDetails (never falling back to admin email)
        vendor = _resolve_assisted_intake_vendor(
            seller_name=seller_name,
            seller_phone=seller_phone,
            seller_email=seller_email,
            seller_company=seller_company,
            seller_location=seller_location,
            admin_user=admin_user,
        )

        # --- 1. Basic Lot Information ---
        title = request.POST.get("title", "").strip()
        description = request.POST.get("description", "").strip()
        key_brands_included = request.POST.get("key_brands_included", "").strip()

        # --- 2. Category Allocations ---
        category_allocations = []
        cat_names = request.POST.getlist("category_name[]")
        cat_allocs = request.POST.getlist("category_allocation[]")
        for c_name, c_pct in zip(cat_names, cat_allocs):
            c_name_clean = str(c_name).strip()
            c_pct_clean = str(c_pct).strip().replace("%", "")
            if c_name_clean and c_pct_clean:
                try:
                    pct_int = int(float(c_pct_clean))
                except (ValueError, TypeError):
                    pct_int = 0
                category_allocations.append({
                    "category_name": c_name_clean,
                    "alocation": f"{c_pct_clean}%",
                    "allocation": f"{c_pct_clean}%",
                    "percentage": pct_int
                })
        if not category_allocations:
            raw_alloc_str = request.POST.get("category_allocations", "")
            if raw_alloc_str:
                try:
                    parsed_alloc = json.loads(raw_alloc_str)
                    if isinstance(parsed_alloc, list):
                        category_allocations = parsed_alloc
                except Exception:
                    pass

        # --- 3. Condition & Logistics Specs ---
        condition = request.POST.get("condition", "New").strip()
        source_type = request.POST.get("source_type", "Overstock").strip()
        inventory_stock_age = request.POST.get("inventory_stock_age", "Current / < 6 Months").strip()
        third_party_certificate_available = request.POST.get("third_party_certificate_available") in ("on", "true", "1")
        inventory_country = request.POST.get("inventory_country", "").strip()
        inventory_location = request.POST.get("inventory_location", "").strip()
        if not inventory_location:
            inventory_location = seller_location.strip()

        try:
            number_of_distinct_skus = int(request.POST.get("number_of_distinct_skus", 0) or 0)
        except (ValueError, TypeError):
            number_of_distinct_skus = 0

        try:
            total_units_quantity = int(request.POST.get("total_units_quantity", 0) or 0)
        except (ValueError, TypeError):
            total_units_quantity = 0

        primary_unit_type = request.POST.get("primary_unit_type", "Pieces / Units").strip()
        total_weight = request.POST.get("total_weight", "").strip()
        load_type = request.POST.get("load_type", "Pallet").strip()
        shipping_size = request.POST.get("shipping_size", "Single Pallet").strip()
        lot_size = request.POST.get("lot_size", "").strip()

        try:
            pallet_count = int(request.POST.get("pallet_count", 1) or 1)
        except (ValueError, TypeError):
            pallet_count = 1

        shipping_terms = request.POST.get("shipping_terms", "Buyer Arranges Freight").strip()

        # --- 4. Pricing & Commercial Terms ---
        currency = request.POST.get("currency", "USD").strip()
        import re
        def _parse_form_num(v):
            if not v:
                return 0.0
            c = re.sub(r'[^\d.-]', '', str(v).strip())
            if c and c not in ('.', '-', '-.'):
                try:
                    return float(c)
                except (ValueError, TypeError):
                    pass
            return 0.0

        open_for_offers = request.POST.get("open_for_offers") in ("on", "true", "1", "True", True)

        total_est_retail_value_msrp = _parse_form_num(request.POST.get("total_est_retail_value_msrp") or request.POST.get("msrp"))
        
        if open_for_offers:
            ask_price_surplus_payout = 0.0
            sale_method = "offer"
            allow_counter_offers = True
            discount_val = 0
            offer_text = "Open for Offers"
        else:
            ask_price_surplus_payout = _parse_form_num(request.POST.get("ask_price_surplus_payout") or request.POST.get("liquidating_price") or request.POST.get("liquidation_price") or request.POST.get("price"))
            sale_method = (request.POST.get("sale_method") or request.POST.get("sales_method") or "offer").strip()
            allow_counter_offers = request.POST.get("allow_counter_offers") in ("on", "true", "1")

            if ask_price_surplus_payout <= 0:
                messages.error(request, "Liquidation Price (Surplus Payout) is required when lot is not open for offers.")
                return render(request, "add_lot.html", {**context, "form_data": request.POST})

            discount_val = 0
            if total_est_retail_value_msrp > 0 and ask_price_surplus_payout > 0:
                discount_val = round(((total_est_retail_value_msrp - ask_price_surplus_payout) / total_est_retail_value_msrp) * 100)
                if ask_price_surplus_payout > (total_est_retail_value_msrp * 0.40):
                    max_allowed = round(total_est_retail_value_msrp * 0.40, 2)
                    messages.error(request, f"Minimum 60% discount required in liquidation price. Maximum allowed payout is {currency} {max_allowed} (current discount is {discount_val}%).")
                    return render(request, "add_lot.html", {**context, "form_data": request.POST})
            offer_text = f"{discount_val}% Off MSRP" if discount_val > 0 else ("Open to Offer" if allow_counter_offers else "")

        excluded_export_countries = request.POST.getlist("excluded_export_countries")

        # --- 5. Media & Document Uploads ---
        def _save_storage_files(file_objs, prefix_folder):
            valid_files = [f for f in file_objs if hasattr(f, "name")]
            if not valid_files:
                return []

            def _upload_one(f_obj):
                if hasattr(f_obj, "seek"):
                    f_obj.seek(0)
                safe_name = f"{uuid.uuid4().hex[:8]}_{f_obj.name}"
                sp = default_storage.save(f"{prefix_folder}/{safe_name}", f_obj)
                return default_storage.url(sp)

            if len(valid_files) == 1:
                return [_upload_one(valid_files[0])]

            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(4, len(valid_files))) as pool:
                return list(pool.map(_upload_one, valid_files))

        third_party_documents = []
        if third_party_certificate_available:
            cert_files = []
            for doc_key in ("certificate_document", "third_party_documents"):
                if doc_key in request.FILES:
                    cert_files.extend(request.FILES.getlist(doc_key))
            third_party_documents = _save_storage_files(cert_files, "lots/documents")

        image_files = []
        for img_key in ("warehouse_images", "warehouse_image", "images", "media_files", "photos"):
            if img_key in request.FILES:
                image_files.extend(request.FILES.getlist(img_key))
        warehouse_images = _save_storage_files(image_files, "lots/images")
        lot_cover_image = next(
            (u for u in warehouse_images if not Lot._is_video_url(u)),
            "",
        )

        # --- 6. Manifest Spreadsheet & Products ---
        manifest_file = request.FILES.get("manifest_file") or request.FILES.get("excel_file") or request.FILES.get("file")
        parsed_items = []
        parse_summary = {}

        if manifest_file:
            try:
                from lots.importer import parse_spreadsheet
                manifest_file.seek(0)
                parse_res = parse_spreadsheet(manifest_file)
                if not parse_res.get("is_valid", False):
                    err_msgs = parse_res.get("header_errors", [])
                    if not err_msgs and parse_res.get("row_errors"):
                        err_msgs = [e.get("message") for e in parse_res["row_errors"][:3]]
                    error_text = " ; ".join(err_msgs) if err_msgs else "Manifest file format is invalid. It must follow our Surplus Manifest structure."
                    messages.error(request, f"Manifest Spreadsheet Error: {error_text}")
                    return render(request, "add_lot.html", {
                        **context,
                        "form_data": request.POST,
                        "manifest_error": error_text,
                    })

                parsed_items = parse_res.get("all_items", [])
                parse_summary = parse_res.get("summary", {})

                if not number_of_distinct_skus and parsed_items:
                    number_of_distinct_skus = len(parsed_items)

                if not total_units_quantity and parsed_items:
                    tot_u = 0
                    for p in parsed_items:
                        raw_q = p.get("quantity") or p.get("available_quantity") or 0
                        try:
                            tot_u += max(0, int(float(raw_q)))
                        except (ValueError, TypeError):
                            pass
                    if tot_u > 0:
                        total_units_quantity = tot_u

                if not total_est_retail_value_msrp and parsed_items:
                    tot_m = 0.0
                    for p in parsed_items:
                        try:
                            qty = int(float(p.get("quantity") or p.get("available_quantity") or 1))
                        except (ValueError, TypeError):
                            qty = 1
                        try:
                            m_val = float(p.get("msrp") or p.get("original_price") or 0.0)
                        except (ValueError, TypeError):
                            m_val = 0.0
                        tot_m += qty * m_val
                    if tot_m > 0:
                        total_est_retail_value_msrp = tot_m
                if hasattr(manifest_file, "seek"):
                    manifest_file.seek(0)
            except Exception as e:
                error_text = str(e)
                messages.error(request, f"Manifest Spreadsheet Error: {error_text}")
                return render(request, "add_lot.html", {
                    **context,
                    "form_data": request.POST,
                    "manifest_error": error_text,
                })

        # Check dynamic manual rows if submitted
        manual_skus = request.POST.getlist("item_sku[]")
        manual_names = request.POST.getlist("item_name[]")
        manual_cats = request.POST.getlist("item_category[]")
        manual_conds = request.POST.getlist("item_condition[]")
        manual_qtys = request.POST.getlist("item_quantity[]")
        manual_msrps = request.POST.getlist("item_msrp[]")

        for i in range(len(manual_names)):
            m_name = manual_names[i].strip()
            if m_name:
                m_sku = manual_skus[i].strip() if i < len(manual_skus) else ""
                m_cat = manual_cats[i].strip() if i < len(manual_cats) else ""
                m_cond = manual_conds[i].strip() if i < len(manual_conds) else condition
                try:
                    m_qty = int(manual_qtys[i]) if i < len(manual_qtys) and manual_qtys[i].isdigit() else 1
                except (ValueError, TypeError):
                    m_qty = 1
                try:
                    m_msrp = float(manual_msrps[i]) if i < len(manual_msrps) and manual_msrps[i] else 0.0
                except (ValueError, TypeError):
                    m_msrp = 0.0

                parsed_items.append({
                    "sku": m_sku,
                    "product_name": m_name,
                    "category": m_cat,
                    "condition": m_cond,
                    "quantity": m_qty,
                    "msrp": m_msrp,
                    "ext_msrp": m_qty * m_msrp
                })

        if not number_of_distinct_skus and parsed_items:
            number_of_distinct_skus = len(parsed_items)
        if not total_units_quantity and parsed_items:
            total_units_quantity = sum(int(p.get("quantity") or 1) for p in parsed_items)

        # Fallback: Auto-calculate category allocations from parsed manifest items if not provided
        if not category_allocations and parsed_items:
            from collections import defaultdict
            cat_units = defaultdict(int)
            for p in parsed_items:
                c_name = str(p.get("product_category") or p.get("category") or p.get("subcategory") or "General Surplus").strip()
                if not c_name or c_name == "-" or c_name.lower() in ("none", "nan", "nil"):
                    c_name = "General Surplus"
                c_name = c_name.replace("*", "").strip()
                try:
                    qty = int(p.get("quantity") or p.get("available_quantity") or 1)
                except (ValueError, TypeError):
                    qty = 1
                cat_units[c_name] += max(1, qty)

            total_cat_u = sum(cat_units.values())
            if total_cat_u > 0:
                sorted_cats = sorted(cat_units.items(), key=lambda x: x[1], reverse=True)
                if len(sorted_cats) == 1:
                    category_allocations.append({
                        "category_name": sorted_cats[0][0],
                        "alocation": "100%",
                        "allocation": "100%",
                        "percentage": 100
                    })
                else:
                    running_sum = 0
                    temp_allocs = []
                    for c_name, u_count in sorted_cats:
                        pct = round((u_count / total_cat_u) * 100)
                        running_sum += pct
                        temp_allocs.append([c_name, pct])
                    diff = 100 - running_sum
                    if diff != 0 and temp_allocs:
                        temp_allocs[0][1] += diff
                    for c_name, pct in temp_allocs:
                        if pct > 0:
                            category_allocations.append({
                                "category_name": c_name,
                                "alocation": f"{pct}%",
                                "allocation": f"{pct}%",
                                "percentage": pct
                            })

        # Status
        is_active = request.POST.get("is_active") == "on"

        raw_data = {
            "admin_id": admin_uid,
            "admin_username": admin_user.username,
            "intake_channel": intake_channel,
            "intake_admin_id": admin_uid,
            "intake_admin_name": admin_user.full_name or admin_user.username,
            "intake_admin_email": admin_user.email,
            "intake_notes": intake_notes,
            "seller_name": seller_name or (vendor.full_name if vendor else ""),
            "seller_phone": seller_phone or (vendor.mobile_number if vendor else ""),
            "seller_email": (vendor.email if vendor else "") or seller_email,
            "seller_company": seller_company or (vendor.company_name if vendor else ""),
            "seller_location": seller_location or (vendor.business_location if vendor else ""),
            "inventory_country": inventory_country,
            "inventory_location": inventory_location,
            "warehouse_images": warehouse_images,
            "cover_image": lot_cover_image,
            "third_party_documents": third_party_documents,
            "allow_counter_offers": allow_counter_offers,
            "open_to_offer": "Yes" if open_for_offers else "No",
            "open_for_offers": open_for_offers,
            "sale_method": sale_method,
            "sales_method": sale_method,
            "is_saved_to_db": True,
            "parse_summary": parse_summary,
            "products": parsed_items,
            "category_allocations": category_allocations,
            "category": category_allocations[0]["category_name"] if category_allocations else "General Surplus",
            "subcategory": category_allocations[0]["category_name"] if category_allocations else "General Surplus",
            "category_breakdown": ", ".join([f"{c['category_name']} ({c.get('allocation') or c.get('alocation')})" for c in category_allocations]) if category_allocations else "",
        }

        # --- 7. Save Lot Record & Lot Products (Atomically) ---
        from django.db import transaction
        try:
            with transaction.atomic():
                lot = Lot.objects.create(
                    title=title or f"Lot of {key_brands_included or 'Assorted Inventory'}",
                    description=description,
                    vendor=vendor,
                    admin=admin_user,
                    intake_channel=intake_channel,
                    key_brands_included=key_brands_included,
                    category_allocations=category_allocations,
                    condition=condition,
                    source_type=source_type,
                    inventory_stock_age=inventory_stock_age,
                    warehouse_images=warehouse_images,
                    cover_image=lot_cover_image,
                    third_party_certificate_available=third_party_certificate_available,
                    third_party_documents=third_party_documents,
                    inventory_country=inventory_country,
                    inventory_location=inventory_location,
                    number_of_distinct_skus=number_of_distinct_skus,
                    total_units_quantity=total_units_quantity,
                    primary_unit_type=primary_unit_type,
                    total_weight=total_weight,
                    load_type=load_type,
                    shipping_size=shipping_size,
                    lot_size=lot_size,
                    pallet_count=pallet_count,
                    shipping_terms=shipping_terms,
                    currency=currency,
                    total_est_retail_value_msrp=total_est_retail_value_msrp,
                    ask_price_surplus_payout=ask_price_surplus_payout,
                    offer=offer_text,
                    excluded_export_countries=excluded_export_countries,
                    sale_method=sale_method,
                    file=manifest_file,
                    enquiry_status="pending",
                    active_status="inactive",
                    is_active=False,
                    raw_data=raw_data,
                )

                # Create LotProduct records for manifest items in bulk (avoids N+1 queries on large manifests)
                if parsed_items:
                    from .models import allocate_lot_product_ids
                    allocated_ids = allocate_lot_product_ids(len(parsed_items))
                    lot_product_objs = []
                    for p_item, blk_id in zip(parsed_items, allocated_ids):
                        p_name = str(p_item.get("product_name") or p_item.get("title") or "Lot Item")[:255]
                        try:
                            p_qty = max(0, int(float(p_item.get("quantity") or p_item.get("available_quantity") or 1)))
                        except (ValueError, TypeError):
                            p_qty = 1
                        p_cond = str(p_item.get("condition") or p_item.get("product_condition") or condition or "")[:255]
                        lot_product_objs.append(
                            LotProduct(
                                lot=lot,
                                product_id=blk_id,
                                product_name=p_name,
                                quantity=p_qty,
                                condition=p_cond,
                                raw_data=p_item,
                            )
                        )
                    LotProduct.objects.bulk_create(lot_product_objs, batch_size=500)
        except Exception as e:
            logger.exception("Failed to create lot record: %s", e)
            messages.error(request, f"Failed to save lot request: {str(e)}")
            return render(request, "add_lot.html", {**context, "form_data": request.POST})

        vendor_name_display = vendor.full_name or vendor.company_name or vendor.username or "Offline Seller"
        messages.success(
            request,
            f"Lot listing '{lot.title or lot.lot_number}' ({lot.lot_number}) created successfully for seller '{vendor_name_display}' via {intake_channel} by Admin {admin_uid} and submitted to Lot Enquiries."
        )
        return redirect("/admin/enquiries/lots/pending/")

    return render(request, "add_lot.html", context)


def add_buyer_rfq_view(request):
    """
    Admin Buyer Registration View (under User Management).
    Allows Admin to register new buyer accounts directly into VendorDetails
    with credentials, profile, and automatic onboarding notifications.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import MainCategory, VendorDetails
    import re
    import secrets
    import string
    import time

    admin_uid = f"ADM-{admin_user.id:04d}"

    categories_qs = MainCategory.objects.all().order_by("name")
    categories_list = [c.name for c in categories_qs]

    business_types = [
        "Wholesaler / Bulk Trader",
        "Retailer / Chain Store",
        "Distributor / Importer",
        "Trader / Broker",
        "Manufacturer / Industrial",
        "Corporate / Institutional Buyer",
        "Liquidator / Surplus Specialist",
        "E-Commerce / Online Seller",
        "Other",
    ]

    default_form_data = {
        "full_name": "",
        "contact_person": "",
        "username": "",
        "email": "",
        "phone": "",
        "mobile_number": "",
        "account_entity_type": "COMPANY",
        "company_name": "",
        "business_type": "",
        "tax_registration_number": "",
        "country": "United Arab Emirates",
        "business_location": "",
        "business_address": "",
        "category_interested": [],
        "admin_notes": "",
    }

    context = {
        "admin": admin_user,
        "admin_uid": admin_uid,
        "countries": STANDARD_COUNTRIES,
        "categories_list": categories_list,
        "business_types": business_types,
        "page_title": "Register Buyer",
        "form_data": default_form_data,
    }

    if request.method == "POST":
        full_name = (request.POST.get("full_name") or request.POST.get("contact_person") or "").strip()
        custom_username = (request.POST.get("username") or "").strip()
        email = (request.POST.get("email") or "").strip().lower()
        phone = (request.POST.get("phone") or request.POST.get("mobile_number") or "").strip()
        account_entity_type = (request.POST.get("account_entity_type") or "COMPANY").strip().upper()
        if account_entity_type not in ("COMPANY", "INDIVIDUAL"):
            account_entity_type = "COMPANY"
        company_name = "" if account_entity_type == "INDIVIDUAL" else (request.POST.get("company_name") or "").strip()
        business_type = (request.POST.get("business_type") or "").strip()
        tax_registration_number = (request.POST.get("tax_registration_number") or "").strip()
        country = (request.POST.get("country") or "United Arab Emirates").strip()
        business_location = (request.POST.get("business_location") or "").strip()
        business_address = (request.POST.get("business_address") or "").strip()
        selected_categories = request.POST.getlist("category_interested") or []
        is_active = request.POST.get("status") in ("1", "true", "True", "on", True, None)
        send_welcome = request.POST.get("send_welcome_email") in ("1", "true", "True", "on", True)
        admin_notes = (request.POST.get("admin_notes") or "").strip()

        post_form_data = {
            **default_form_data,
            **request.POST.dict(),
            "category_interested": selected_categories,
        }

        errors = []
        if not full_name:
            errors.append("Buyer Full Name is required.")
        if not phone:
            errors.append("Mobile / WhatsApp Number is required.")
        if len(selected_categories) < 1:
            errors.append("Please select at least 1 interested product category (maximum 3).")
        elif len(selected_categories) > 3:
            errors.append("You can select a maximum of 3 interested product categories.")

        clean_mobile = re.sub(r"[^\d+]", "", phone).strip() if phone else ""
        if email and VendorDetails.objects.filter(email__iexact=email).exists():
            errors.append(f"An account with email '{email}' is already registered.")
        if clean_mobile and VendorDetails.objects.filter(mobile_number=clean_mobile).exists():
            errors.append(f"An account with mobile number '{clean_mobile}' is already registered.")

        if custom_username:
            clean_username = re.sub(r"[^\w.@+-]", "", custom_username)
            if VendorDetails.objects.filter(username__iexact=clean_username).exists():
                errors.append(f"Username '{custom_username}' is already taken.")
        else:
            clean_username = ""

        if errors:
            for err in errors:
                messages.error(request, err)
            return render(request, "add_buyer_rfq.html", {**context, "form_data": post_form_data})

        # Resolve email (generate unique placeholder if optional email was omitted)
        if not email:
            phone_digits = re.sub(r"[^\d]", "", clean_mobile)[-8:] if clean_mobile else str(int(time.time()))
            email = f"buyer_{phone_digits}@buyer.surplus"
            counter = 1
            while VendorDetails.objects.filter(email__iexact=email).exists():
                email = f"buyer_{phone_digits}_{counter}@buyer.surplus"
                counter += 1

        if clean_username:
            uname = clean_username
        else:
            base_uname = (email.split("@")[0] or "buyer")[:35]
            uname = base_uname
            counter = 1
            while VendorDetails.objects.filter(username=uname).exists():
                uname = f"{base_uname}{counter}"
                counter += 1

        # Auto-generate secure password for the buyer account
        auto_password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(14))
        hashed_password = VendorDetails.hash_password(auto_password)

        try:
            buyer_vendor = VendorDetails.objects.create(
                username=uname,
                email=email,
                full_name=full_name,
                mobile_number=clean_mobile,
                pass_word=hashed_password,
                account_entity_type=account_entity_type,
                company_name=company_name,
                country=country,
                business_location=business_location,
                business_address=business_address,
                tax_registration_number=tax_registration_number,
                business_type=business_type,
                category_interested=selected_categories[:3],
                user_type="BUYER",
                status=is_active,
                session_version=1,
            )

            if send_welcome and not email.endswith("@buyer.surplus"):
                try:
                    from AdminApp.services import notify_new_user_registration
                    notify_new_user_registration(buyer_vendor)
                except Exception as notif_exc:
                    logger.warning("Could not dispatch welcome notifications for registered buyer: %s", notif_exc)

            messages.success(
                request,
                f"Buyer account '{buyer_vendor.full_name}' ({buyer_vendor.email}) [{buyer_vendor.vendor_id}] successfully registered by admin."
            )
            return redirect("manage_users")
        except Exception as exc:
            logger.exception("Failed to register buyer: %s", exc)
            messages.error(request, f"Failed to register buyer account: {str(exc)}")
            return render(request, "add_buyer_rfq.html", {**context, "form_data": post_form_data})

    return render(request, "add_buyer_rfq.html", context)


def download_lot_manifest_template_view(request):
    """
    Serves official Surplus Market manifest templates (XLSX and CSV) for download.
    """
    from django.http import FileResponse, Http404
    from django.conf import settings
    import os

    fmt = request.GET.get("format", "xlsx").lower()
    if fmt == "csv":
        filename = "Sample_Lot_Manifest.csv"
        content_type = "text/csv"
    else:
        filename = "Surplus Market XLSX Format.xlsx"
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    file_path = settings.BASE_DIR / "AdminApp" / "templates" / "static" / "templates" / filename
    if not os.path.exists(file_path):
        alt_path = settings.BASE_DIR.parent / "surplus-frontend" / "public" / filename
        if os.path.exists(alt_path):
            file_path = alt_path
        else:
            raise Http404("Template file not found.")

    response = FileResponse(open(file_path, "rb"), content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def price_control_view(request):
    """
    Dashboard for bulk price adjustments and global operational charges.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import PriceAdjustmentLog, Brand
    sys_settings, _ = SystemSettings.objects.get_or_create(id=1)

    categories = cache.get("price_control_subcategories")
    if categories is None:
        categories = list(SubCategory.objects.select_related("main_category").all().order_by("main_category__name", "name"))
        cache.set("price_control_subcategories", categories, timeout=900)
    
    # Get distinct brands from Brand model and Product table (cached for 15 minutes)
    all_brands = cache.get("price_control_brands")
    if all_brands is None:
        product_brands = list(Product.objects.exclude(brand_name="").values_list("brand_name", flat=True).distinct())
        brand_model_names = list(Brand.objects.values_list("name", flat=True).distinct())
        all_brands = sorted(list(set(product_brands + brand_model_names)))
        cache.set("price_control_brands", all_brands, timeout=900)

    logs = list(PriceAdjustmentLog.objects.all().order_by("-created_at")[:50])

    context = {
        "admin": admin_user,
        "sys_settings": sys_settings,
        "categories": categories,
        "brands": all_brands,
        "logs": logs,
        "page_title": "System Price Controls",
        "charge_percent": sys_settings.operational_charge_percentage,
    }
    return render(request, "price_control.html", context)


def update_charge_percentage(request):
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    if request.method == "POST":
        from .models import PriceAdjustmentLog
        from django.contrib import messages

        sys_settings, _ = SystemSettings.objects.get_or_create(id=1)
        charge_val = request.POST.get("operational_charge_percentage") or request.POST.get("charge_percentage", "0")
        try:
            charge_num = float(charge_val)
        except ValueError:
            charge_num = 0.0

        sys_settings.operational_charge_percentage = charge_num
        sys_settings.save()

        # Log entry
        PriceAdjustmentLog.objects.create(
            admin_name=admin_user.username or admin_user.email or "Admin",
            action_type="Global Charge Update",
            adjustment_method="Percentage (%)",
            value=charge_num,
            note=f"Operational charge updated to {charge_num:.2f}%",
            affected_products_count=Product.objects.count(),
            status="Applied"
        )
        messages.success(request, f"Global operational charge updated to {charge_num:.2f}%!")

    return redirect("price_control")


def price_control_apply(request):
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    if request.method == "POST":
        from .models import PriceAdjustmentLog
        from django.contrib import messages
        from decimal import Decimal, ROUND_HALF_UP

        action = (request.POST.get("adjustment_action") or request.POST.get("action") or "increase").upper()
        adj_method = (request.POST.get("adjustment_method") or request.POST.get("adjustment_type") or "percentage").upper()
        adj_value_raw = request.POST.get("adjustment_value") or request.POST.get("value", "0")

        try:
            adj_value = float(adj_value_raw)
        except ValueError:
            adj_value = 0.0

        filter_category = request.POST.get("filter_category") or request.POST.get("category_id")
        filter_brand = request.POST.get("filter_brand") or request.POST.get("brand")
        target_skus_raw = request.POST.get("target_skus", "")
        note = request.POST.get("adjustment_note", "").strip()

        products = Product.objects.all()

        if target_skus_raw.strip():
            import re
            sku_list = [s.strip() for s in re.split(r'[,\n]+', target_skus_raw) if s.strip()]
            id_list = [int(s) for s in sku_list if s.isdigit()]
            products = products.filter(Q(product_id__in=sku_list) | Q(model_no__in=sku_list) | Q(id__in=id_list))
        else:
            if filter_category and filter_category != "all":
                products = products.filter(subcategory_id=filter_category)
            if filter_brand and filter_brand != "all":
                products = products.filter(brand__iexact=filter_brand)

        backup_snapshot = {}
        affected_count = 0

        for product in products:
            curr_val = float(product.current_price or 0.0)
            backup_snapshot[str(product.id)] = curr_val

            if action == "INCREASE" or action == "INCREASE PRICES":
                if "PERCENT" in adj_method:
                    new_val = curr_val * (1.0 + (adj_value / 100.0))
                else:
                    new_val = curr_val + adj_value
            else:
                if "PERCENT" in adj_method:
                    new_val = curr_val * (1.0 - (adj_value / 100.0))
                else:
                    new_val = curr_val - adj_value

            new_val = max(0.0, new_val)
            product.current_price = Decimal(str(new_val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            product.save()
            affected_count += 1

        action_desc = "Increase Prices" if ("INCREASE" in action) else "Decrease Prices"
        method_desc = "Percentage (%)" if ("PERCENT" in adj_method) else "Fixed Amount"

        PriceAdjustmentLog.objects.create(
            admin_name=admin_user.username or admin_user.email or "Admin",
            action_type=action_desc,
            adjustment_method=method_desc,
            value=adj_value,
            note=note or f"Bulk {action_desc} of {adj_value} ({method_desc})",
            affected_products_count=affected_count,
            status="Applied",
            backup_snapshot=backup_snapshot
        )

        messages.success(request, f"Bulk price adjustment applied to {affected_count} product(s) successfully!")

    return redirect("price_control")


@csrf_exempt
def price_control_preview_api(request):
    """
    JSON Simulation API for Live Change Preview panel.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    import json
    import re

    if request.method == "POST":
        try:
            if request.content_type == "application/json":
                data = json.loads(request.body)
            else:
                data = request.POST
        except Exception:
            data = request.POST

        action = str(data.get("action", "increase")).upper()
        adj_method = str(data.get("method", "percentage")).upper()
        try:
            adj_value = float(data.get("value", 0))
        except ValueError:
            adj_value = 0.0

        filter_category = data.get("category", "all")
        filter_brand = data.get("brand", "all")
        target_skus_raw = data.get("target_skus", "")

        products = Product.objects.all()

        if target_skus_raw and target_skus_raw.strip():
            sku_list = [s.strip() for s in re.split(r'[,\n]+', target_skus_raw) if s.strip()]
            id_list = [int(s) for s in sku_list if s.isdigit()]
            products = products.filter(Q(product_id__in=sku_list) | Q(model_no__in=sku_list) | Q(id__in=id_list))
        else:
            if filter_category and filter_category != "all":
                products = products.filter(subcategory_id=filter_category)
            if filter_brand and filter_brand != "all":
                products = products.filter(brand__iexact=filter_brand)

        total_affected = products.count()
        sample_products = []

        for p in products[:10]:
            curr = float(p.current_price or 0.0)
            if "INCREASE" in action:
                if "PERCENT" in adj_method:
                    sim = curr * (1.0 + (adj_value / 100.0))
                else:
                    sim = curr + adj_value
            else:
                if "PERCENT" in adj_method:
                    sim = curr * (1.0 - (adj_value / 100.0))
                else:
                    sim = curr - adj_value
            sim = max(0.0, sim)
            diff = sim - curr

            sample_products.append({
                "id": p.id,
                "name": p.product_name,
                "code": p.product_id or p.model_no,
                "old_price": f"${curr:,.2f}",
                "new_price": f"${sim:,.2f}",
                "diff": f"{'+' if diff >= 0 else ''}${diff:,.2f}",
            })

        return JsonResponse({
            "success": True,
            "total_affected": total_affected,
            "sample_products": sample_products
        })

    return JsonResponse({"success": False, "message": "Invalid request method"}, status=405)


@csrf_exempt
def price_control_rollback_api(request, log_id):
    """
    Rolls back a recorded bulk price adjustment log.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    from .models import PriceAdjustmentLog
    from decimal import Decimal

    try:
        log = PriceAdjustmentLog.objects.get(id=log_id)
        if log.status == "Rolled Back":
            return JsonResponse({"success": False, "message": "Adjustment has already been rolled back."})

        snapshot = log.backup_snapshot or {}
        reverted_count = 0
        for p_id, old_price in snapshot.items():
            try:
                prod = Product.objects.get(id=int(p_id))
                prod.current_price = Decimal(str(old_price))
                prod.save()
                reverted_count += 1
            except Product.DoesNotExist:
                continue

        log.status = "Rolled Back"
        log.save()
        return JsonResponse({"success": True, "message": f"Successfully rolled back price adjustment for {reverted_count} product(s)."})
    except PriceAdjustmentLog.DoesNotExist:
        return JsonResponse({"success": False, "message": "Log entry not found."}, status=404)



def product_detail_view(request, product_id):
    """
    Detailed view for a specific product containing all database fields.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.db.models import Q
    from .models import Product
    lookup = Q(id=product_id) | Q(product_id=str(product_id))
    product = Product.objects.select_related("admin", "category", "subcategory", "vendor").prefetch_related("images").filter(lookup).first()
    if not product:
        product = Product.objects.select_related("admin", "category", "subcategory", "vendor").prefetch_related("images").first()
    if not product:
        return redirect("all_products")

    vendor = product.vendor
    if not vendor and product.vendor_id:
        from .models import VendorDetails
        vendor = VendorDetails.objects.filter(id=product.vendor_id).first()
    if not vendor and hasattr(product, 'raw_data') and isinstance(product.raw_data, dict):
        raw_vid = product.raw_data.get("vendor_id") or product.raw_data.get("user_id")
        if raw_vid:
            v_clean = str(raw_vid).strip()
            if v_clean.upper().startswith("USR-"):
                v_clean = v_clean[4:].strip()
            if v_clean.isdigit():
                from .models import VendorDetails
                vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
            if not vendor:
                from .models import VendorDetails
                vendor = VendorDetails.objects.filter(email__iexact=str(raw_vid).strip()).first()
            if vendor and product.vendor_id != vendor.id:
                product.vendor = vendor
                product.save(update_fields=["vendor"])

    # Resolve admin details if submitted by an Admin
    admin_obj = product.admin
    if not admin_obj and vendor and vendor.email:
        admin_obj = AdminDetails.objects.filter(email__iexact=vendor.email).first()
    if not admin_obj and hasattr(product, 'raw_data') and isinstance(product.raw_data, dict):
        raw_aid = product.raw_data.get('admin_id') or product.raw_data.get('intake_admin_id')
        if raw_aid:
            raw_aid_clean = str(raw_aid).strip().replace("ADM-", "")
            if raw_aid_clean.isdigit():
                admin_obj = AdminDetails.objects.filter(id=int(raw_aid_clean)).first()

    intake_channel = ""
    if hasattr(product, 'raw_data') and isinstance(product.raw_data, dict):
        intake_channel = product.raw_data.get("intake_channel", "")

    assisted_by_admin = admin_obj if (admin_obj and vendor) else None

    if vendor:
        company_val = vendor.company_name or ("Individual Seller" if str(getattr(vendor, 'account_entity_type', '')).upper() == "INDIVIDUAL" else "N/A")
        full_name_val = vendor.full_name or "N/A"
        phone_val = vendor.mobile_number or "N/A"
        email_val = vendor.email or "N/A"
        business_location_val = vendor.business_location or "N/A"
        cat_list = getattr(vendor, "category_interested_list", None)
        if cat_list:
            categories_interested_val = ", ".join(cat_list)
        elif vendor.category_interested:
            categories_interested_val = ", ".join(vendor.category_interested) if isinstance(vendor.category_interested, list) else str(vendor.category_interested)
        else:
            categories_interested_val = "N/A"

        vendor_display_id = vendor.vendor_id
        user_data = {
            "vendor_id": vendor_display_id,
            "user_id": vendor_display_id,
            "admin_id": f"ADM-{admin_obj.id:04d}" if admin_obj else None,
            "raw_vendor_id": vendor.id,
            "raw_user_id": vendor.id,
            "is_admin": False,
            "is_assisted": bool(admin_obj),
            "assisted_by": f"ADM-{admin_obj.id:04d} ({admin_obj.full_name or admin_obj.username})" if admin_obj else None,
            "intake_channel": intake_channel,
            "name": full_name_val,
            "full_name": full_name_val,
            "phone_no": phone_val,
            "email": email_val,
            "company": company_val,
            "business_location": business_location_val,
            "categories_interested": categories_interested_val,
            "industry": categories_interested_val,
        }
    elif admin_obj:
        admin_display_id = f"ADM-{admin_obj.id:04d}"
        user_data = {
            "vendor_id": admin_display_id,
            "user_id": admin_display_id,
            "admin_id": admin_display_id,
            "raw_admin_id": admin_obj.id,
            "is_admin": True,
            "is_assisted": False,
            "assisted_by": None,
            "intake_channel": "",
            "name": admin_obj.full_name or admin_obj.username,
            "full_name": admin_obj.full_name or admin_obj.username,
            "email": admin_obj.email,
            "company": "N/A",
            "phone_no": "N/A",
            "business_location": "N/A",
            "industry": "N/A",
        }
    else:
        user_data = {
            "vendor_id": "N/A",
            "user_id": "N/A",
            "admin_id": None,
            "raw_vendor_id": None,
            "raw_user_id": None,
            "is_admin": False,
            "is_assisted": False,
            "assisted_by": None,
            "intake_channel": "",
            "name": "N/A",
            "full_name": "N/A",
            "phone_no": "N/A",
            "email": "N/A",
            "company": "N/A",
            "business_location": "N/A",
            "industry": "N/A",
        }

    from .models import MainCategory
    categories = cache.get("main_categories_with_subcats")
    if categories is None:
        categories = list(MainCategory.objects.prefetch_related("subcategories").all())
        cache.set("main_categories_with_subcats", categories, timeout=900)

    product_images = product.get_ordered_images()
    first_media = product_images[0] if product_images else None
    cover_media_id = (
        next((img.id for img in product_images if getattr(img, "is_cover", False)), None)
        or next((img.id for img in product_images if not getattr(img, "is_video", False)), None)
    )

    context = {
        "admin": admin_user,
        "product": product,
        "product_images": product_images,
        "first_media": first_media,
        "cover_media_id": cover_media_id,
        "user_data": user_data,
        "categories": categories,
        "assisted_by_admin": assisted_by_admin,
        "intake_channel": intake_channel,
        "page_title": f"Product Details - {product.product_name}",
    }
    return render(request, "product_detail.html", context)



def excel_test_view(request):
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")
    context = {"admin": admin_user, "page_title": "Excel Parser Test"}
    return render(request, 'excel_test.html', context)


# ==========================================
# VENDOR VIEWS
# ==========================================

def _get_authenticated_vendor(request):
    vendor_id = request.session.get("vendorid")
    session_version = request.session.get("vendor_session_version")

    if not vendor_id or session_version is None:
        return None

    try:
        vendor_user = VendorDetails.objects.get(id=vendor_id, status=True)
        # Note: could add caching here similarly to admin
        if session_version != vendor_user.session_version:
            return None
        return vendor_user
    except VendorDetails.DoesNotExist:
        return None

def vendor_login_page(request):
    vendor_user = _get_authenticated_vendor(request)
    if vendor_user:
        return redirect("adminIndex")
    return render(request, "login.html")  # Might need a separate vendor_login.html later

@api_view(["POST", "GET"])
@permission_classes([AllowAny])
def vendor_register(request):
    if request.method == "GET":
        return Response(
            {"message": "Submit POST with username, email, firstname, lastname, confirm_password to register."},
            status=status.HTTP_200_OK,
        )

    serializer = VendorRegisterSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    data = serializer.validated_data
    username = data["username"]
    email = data["email"].strip().lower()
    mobile_number = data.get("resolved_mobile_number", "")
    confirm_pass = data["resolved_password"]

    enc_pass = VendorDetails.hash_password(confirm_pass)

    vendor_user = VendorDetails.objects.create(
        username=username,
        email=email,
        mobile_number=mobile_number,
        pass_word=enc_pass,
        status=True,
        session_version=1,
    )

    try:
        from AdminApp.services import notify_new_user_registration
        notify_new_user_registration(vendor_user)
    except Exception:
        pass

    return Response(
        {
            "success": True,
            "message": "Vendor registration successful. Please proceed to login.",
            "redirect_url": "/admin/vendor-login/",
            "data": VendorDetailsSerializer(vendor_user).data,
        },
        status=status.HTTP_201_CREATED,
    )

@api_view(["POST", "GET"])
@permission_classes([AllowAny])
def vendor_login(request):
    if request.method == "GET":
        if request.headers.get("Accept", "").find("text/html") != -1:
            return vendor_login_page(request)
        return Response(
            {"message": "Submit POST with user_email and user_pass to login."},
            status=status.HTTP_200_OK,
        )

    # Reusing AdminLoginSerializer as it only takes email/username and password
    raw_data = request.data
    req_data = raw_data.dict() if hasattr(raw_data, "dict") else dict(raw_data or {})
    serializer = AdminLoginSerializer(data=req_data)
    if not serializer.is_valid():
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    identifier = serializer.validated_data["resolved_identifier"].strip()
    user_pass = serializer.validated_data["resolved_password"]

    vendor_user = None
    inactive_vendor = None
    vendor_candidates = list(
        (
            VendorDetails.objects.filter(email__iexact=identifier)
            | VendorDetails.objects.filter(username__iexact=identifier)
        ).distinct()
    )

    for candidate in vendor_candidates:
        is_valid = False
        try:
            is_valid = candidate.check_password(user_pass)
        except (ValueError, AttributeError):
            pass
        if is_valid:
            if not candidate.status:
                inactive_vendor = candidate
                continue
            vendor_user = candidate
            break

    if not vendor_user and inactive_vendor:
        return Response(
            {"success": False, "message": "Account is inactive."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not vendor_user:
        return Response(
            {"success": False, "message": "Invalid email/username or password."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    request.session["vendorid"] = vendor_user.id
    request.session["vendor_session_version"] = vendor_user.session_version

    return Response(
        {
            "success": True,
            "message": "Vendor login successful.",
            "redirect_url": "/admin/vendor-index/",
            "data": VendorDetailsSerializer(vendor_user).data,
        },
        status=status.HTTP_200_OK,
    )

def vendor_logout_view(request):
    if "vendorid" in request.session:
        del request.session["vendorid"]
    if "vendor_session_version" in request.session:
        del request.session["vendor_session_version"]
    return redirect("vendor_login_page")

@api_view(["GET"])
@permission_classes([AllowAny])
def get_current_vendor(request):
    vendor_user = _get_authenticated_vendor(request)
    if not vendor_user:
        return Response({"authenticated": False}, status=status.HTTP_401_UNAUTHORIZED)
    return Response({
        "authenticated": True,
        "vendor": VendorDetailsSerializer(vendor_user).data
    }, status=status.HTTP_200_OK)


def brands_management_view(request):
    """
    Renders and processes Brand Management In Landing Page using real database records.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import Brand
    from django.db.models import Q
    from django.contrib import messages

    editing_brand = None
    edit_id = request.GET.get("edit") or request.POST.get("edit_brand_id")
    if edit_id:
        try:
            editing_brand = Brand.objects.get(id=edit_id)
        except Brand.DoesNotExist:
            editing_brand = None

    if request.method == "POST":
        brand_name = request.POST.get("name", "").strip()
        alt_text = request.POST.get("alt_text", "").strip()
        redirect_link = request.POST.get("redirect_link", "").strip()
        description = request.POST.get("description", "").strip()
        image_file = request.FILES.get("image")

        if not brand_name:
            messages.error(request, "Brand Name is required.")
        else:
            if editing_brand:
                editing_brand.name = brand_name
                editing_brand.alt_text = alt_text
                editing_brand.redirect_link = redirect_link
                editing_brand.description = description
                if image_file:
                    editing_brand.image = image_file
                editing_brand.save()
                messages.success(request, f"Brand '{brand_name}' updated successfully!")
                return redirect("brands_management")
            else:
                new_brand = Brand.objects.create(
                    name=brand_name,
                    alt_text=alt_text,
                    redirect_link=redirect_link,
                    description=description,
                    image=image_file if image_file else None
                )
                messages.success(request, f"Brand '{brand_name}' added successfully!")
                return redirect("brands_management")

    search_query = request.GET.get("q", "").strip()
    brands_qs = Brand.objects.all().order_by("-created_at")

    if search_query:
        brands_qs = brands_qs.filter(
            Q(name__icontains=search_query) | Q(alt_text__icontains=search_query) | Q(redirect_link__icontains=search_query)
        )

    brands_list = list(brands_qs)
    total_brands_count = Brand.objects.count() if search_query else len(brands_list)

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "brands": brands_list,
        "editing_brand": editing_brand,
        "search_query": search_query,
        "total_brands_count": total_brands_count,
    }
    return render(request, "brand_management.html", context)


@csrf_exempt
def brands_delete_api(request, brand_id):
    """
    Deletes a single brand by ID.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    from .models import Brand
    try:
        brand = Brand.objects.get(id=brand_id)
        brand_name = brand.name
        brand.delete()
        return JsonResponse({"success": True, "message": f"Brand '{brand_name}' deleted successfully."})
    except Brand.DoesNotExist:
        return JsonResponse({"success": False, "message": "Brand not found."}, status=404)


@csrf_exempt
def brands_batch_delete_api(request):
    """
    Deletes multiple selected brands by IDs.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    if request.method != "POST":
        return JsonResponse({"success": False, "message": "Invalid method"}, status=405)

    import json
    from .models import Brand

    try:
        data = json.loads(request.body)
        ids = data.get("ids", [])
        if not ids or not isinstance(ids, list):
            return JsonResponse({"success": False, "message": "No brand IDs provided."}, status=400)

        deleted_count, _ = Brand.objects.filter(id__in=ids).delete()
        return JsonResponse({"success": True, "message": f"Successfully deleted {deleted_count} brand(s)."})
    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)


@csrf_exempt
def toggle_maintenance_mode_api(request):
    """
    Toggles global Maintenance Mode on/off.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    sys_settings, _ = SystemSettings.objects.get_or_create(id=1)
    
    if request.method == "POST":
        import json
        if request.content_type == "application/json" and request.body:
            try:
                data = json.loads(request.body)
                if "is_maintenance_mode" in data:
                    sys_settings.is_maintenance_mode = bool(data["is_maintenance_mode"])
                else:
                    sys_settings.is_maintenance_mode = not sys_settings.is_maintenance_mode
            except Exception:
                sys_settings.is_maintenance_mode = not sys_settings.is_maintenance_mode
        else:
            sys_settings.is_maintenance_mode = not sys_settings.is_maintenance_mode

        sys_settings.save()

        # Log entry
        from .models import PriceAdjustmentLog
        PriceAdjustmentLog.objects.create(
            admin_name=admin_user.username or admin_user.email or "Admin",
            action_type="Maintenance Mode Toggle",
            value=0,
            note=f"Maintenance Mode set to {'ON' if sys_settings.is_maintenance_mode else 'OFF'}",
            status="Applied"
        )

        return JsonResponse({
            "success": True,
            "is_maintenance_mode": sys_settings.is_maintenance_mode,
            "status_text": "Maintenance" if sys_settings.is_maintenance_mode else "Live",
            "message": f"Website set to {'Maintenance' if sys_settings.is_maintenance_mode else 'Live'} mode."
        })

    return JsonResponse({
        "success": True,
        "is_maintenance_mode": sys_settings.is_maintenance_mode,
        "status_text": "Maintenance" if sys_settings.is_maintenance_mode else "Live"
    })


# ==============================================================================
# EMAIL TEMPLATES CATALOG & SHOWCASE VIEW (TRANSFORMED FROM POPUP)
# ==============================================================================

EMAIL_TEMPLATES_CATALOG = [
    {
        "id": "surplus-insider-001",
        "name": "Surplus Market Bites (Edition #1)",
        "category": "newsletter",
        "category_label": "Marketing & Newsletter",
        "badge_color": "emerald",
        "subject": "Surplus Market Bites · Turn Excess Inventory Into Opportunity (Edition #1)",
        "recipient": "Subscribers & Registered Partners",
        "description": "Monthly executive market briefing spotlighting active liquidation inventory, hidden holding costs, industry updates, and ageing stock tips.",
        "template_path": "emails/surplus_insider_newsletter.html",
        "featured": True,
    },
    {
        "id": "newyear-2027-newsletter",
        "name": "Happy New Year 2027 Newsletter",
        "category": "newsletter",
        "category_label": "Marketing & Newsletter",
        "badge_color": "amber",
        "subject": "Happy New Year 2027 from Surplus Market ✨",
        "recipient": "Newsletter Subscribers",
        "description": "Festive emerald-and-gold New Year greeting thanking partners for 2026 and spotlighting Q1 2027 sourcing goals, faster liquidation, and active wholesale lots.",
        "template_path": "emails/newyear_2027_newsletter.html",
        "featured": False,
    },
    {
        "id": "product-submitted",
        "name": "Seller Product Submitted",
        "category": "products",
        "category_label": "Seller Product Listings",
        "badge_color": "blue",
        "subject": "Your Product Submission Has Been Received - Surplus Market",
        "recipient": "Seller / Vendor",
        "description": "Instant acknowledgement sent to seller when a new single product liquidation listing is submitted for editorial review.",
        "template_path": "FinalTemplates/partials/email_partials/email_product_submitted.html",
        "featured": False,
    },
    {
        "id": "product-approved",
        "name": "Seller Product Approved",
        "category": "products",
        "category_label": "Seller Product Listings",
        "badge_color": "emerald",
        "subject": "Great News! Your Listing is Live on Surplus Market",
        "recipient": "Seller / Vendor",
        "description": "Celebratory notification sent when an admin approves a seller product listing to go live on the public catalog.",
        "template_path": "FinalTemplates/partials/email_partials/email_product_approved.html",
        "featured": False,
    },
    {
        "id": "product-correction",
        "name": "Seller Product Correction Requested",
        "category": "products",
        "category_label": "Seller Product Listings",
        "badge_color": "amber",
        "subject": "Action Required: Update Details for Your Product Listing",
        "recipient": "Seller / Vendor",
        "description": "Sent when an admin requests clarifications, additional images, or specs before listing approval.",
        "template_path": "FinalTemplates/partials/email_partials/email_product_correction.html",
        "featured": False,
    },
    {
        "id": "product-declined",
        "name": "Seller Product Declined",
        "category": "products",
        "category_label": "Seller Product Listings",
        "badge_color": "rose",
        "subject": "Update on Your Product Submission - Surplus Market",
        "recipient": "Seller / Vendor",
        "description": "Polite notification sent when a submitted product does not meet marketplace liquidation compliance criteria.",
        "template_path": "FinalTemplates/partials/email_partials/email_product_declined.html",
        "featured": False,
    },
    {
        "id": "lot-submitted",
        "name": "Lot Batch Submitted",
        "category": "lots",
        "category_label": "Bulk Lot Packages",
        "badge_color": "blue",
        "subject": "Lot Package Submission Received - Surplus Market",
        "recipient": "Seller / Consignor",
        "description": "Confirmation sent when a seller submits a bulk wholesale lot or liquidation batch.",
        "template_path": "FinalTemplates/partials/email_partials/email_lot_submitted.html",
        "featured": False,
    },
    {
        "id": "lot-approved",
        "name": "Lot Batch Approved",
        "category": "lots",
        "category_label": "Bulk Lot Packages",
        "badge_color": "emerald",
        "subject": "Lot Package Approved & Live on Surplus Market",
        "recipient": "Seller / Consignor",
        "description": "Notification sent when a high-value lot package is verified and released for buyer bidding and acquisition.",
        "template_path": "FinalTemplates/partials/email_partials/email_lot_approved.html",
        "featured": False,
    },
    {
        "id": "lot-correction",
        "name": "Lot Package Correction",
        "category": "lots",
        "category_label": "Bulk Lot Packages",
        "badge_color": "amber",
        "subject": "Action Required: Revision Needed for Lot Listing",
        "recipient": "Seller / Consignor",
        "description": "Sent when lot inventory spreadsheet or pallet manifests need updates or re-verification.",
        "template_path": "FinalTemplates/partials/email_partials/email_lot_correction.html",
        "featured": False,
    },
    {
        "id": "lot-declined",
        "name": "Lot Package Declined",
        "category": "lots",
        "category_label": "Bulk Lot Packages",
        "badge_color": "rose",
        "subject": "Update on Your Lot Package Submission",
        "recipient": "Seller / Consignor",
        "description": "Notice informing seller that the lot package could not be accepted for listing.",
        "template_path": "FinalTemplates/partials/email_partials/email_lot_declined.html",
        "featured": False,
    },
    {
        "id": "rfq-buyer-confirmation",
        "name": "Buyer RFQ Confirmation",
        "category": "rfq",
        "category_label": "Buyer RFQs & Sourcing",
        "badge_color": "cyan",
        "subject": "We Received Your Sourcing RFQ - Surplus Market",
        "recipient": "Prospective Buyer",
        "description": "Immediate confirmation sent to verified buyers after submitting a Request for Quotation.",
        "template_path": "FinalTemplates/partials/email_partials/email_rfq_buyer_confirmation.html",
        "featured": False,
    },
    {
        "id": "rfq-admin-alert",
        "name": "Buyer RFQ Admin Alert",
        "category": "rfq",
        "category_label": "Buyer RFQs & Sourcing",
        "badge_color": "indigo",
        "subject": "Urgent: New Buyer RFQ Received on Surplus Market",
        "recipient": "Procurement Operations Admin",
        "description": "Internal dispatch notifying the sourcing desk of incoming buyer procurement demands.",
        "template_path": "FinalTemplates/partials/email_partials/email_rfq_admin_alert.html",
        "featured": False,
    },
    {
        "id": "contact-us-confirmation",
        "name": "Contact Us User Confirmation",
        "category": "general",
        "category_label": "General & Partnerships",
        "badge_color": "blue",
        "subject": "Thank You for Contacting Surplus Market",
        "recipient": "General Enquirer",
        "description": "Polite autoreply confirming receipt of client or visitor contact message.",
        "template_path": "FinalTemplates/partials/email_partials/email_contact_us_user_confirmation.html",
        "featured": False,
    },
    {
        "id": "partnership-confirmation",
        "name": "Partnership Proposal Confirmation",
        "category": "general",
        "category_label": "General & Partnerships",
        "badge_color": "violet",
        "subject": "Partnership Proposal Received - Surplus Market",
        "recipient": "Strategic Partner Applicant",
        "description": "Acknowledgment sent to referral networks, GCC logistics partners, and commercial collaborators.",
        "template_path": "FinalTemplates/partials/email_partials/email_partnership_user_confirmation.html",
        "featured": False,
    },
    {
        "id": "email-otp",
        "name": "Account Security OTP",
        "category": "auth",
        "category_label": "Auth & Security",
        "badge_color": "indigo",
        "subject": "Your Surplus Market Verification Code",
        "recipient": "User / Admin",
        "description": "Time-sensitive six-digit one-time password for multi-factor login and verification.",
        "template_path": "FinalTemplates/partials/email_partials/email_otp.html",
        "featured": False,
    },
    {
        "id": "email-reset-yes",
        "name": "Password Reset Success",
        "category": "auth",
        "category_label": "Auth & Security",
        "badge_color": "emerald",
        "subject": "Your Password Has Been Successfully Reset",
        "recipient": "User Account",
        "description": "Security confirmation informing the user that their account credentials were updated.",
        "template_path": "FinalTemplates/partials/email_partials/email_reset_yes.html",
        "featured": False,
    },
    {
        "id": "email-signup-yes",
        "name": "Welcome & Account Activation",
        "category": "auth",
        "category_label": "Auth & Security",
        "badge_color": "emerald",
        "subject": "Welcome to Surplus Market - Account Activated",
        "recipient": "New Registered Member",
        "description": "Onboarding welcome message outlining marketplace features and buying/selling capabilities.",
        "template_path": "FinalTemplates/partials/email_partials/email_signup_yes.html",
        "featured": False,
    },
    {
        "id": "vendor-compliance-incomplete",
        "name": "Vendor Product Incomplete Alert",
        "category": "vendor",
        "category_label": "Vendor Lifecycle",
        "badge_color": "amber",
        "subject": "Action Needed: Complete Your Listing Details",
        "recipient": "Vendor / Merchant",
        "description": "Automated prompt reminding vendor to complete required technical specifications or inventory counts.",
        "template_path": "FinalTemplates/partials/email_partials/email_vendor_product_info_incomplete.html",
        "featured": False,
    },
    {
        "id": "vendor-profile-reminder",
        "name": "Vendor Profile Completion Reminder",
        "category": "vendor",
        "category_label": "Vendor Lifecycle",
        "badge_color": "blue",
        "subject": "Reminder: Finish Your Vendor Verification on Surplus Market",
        "recipient": "Onboarding Vendor",
        "description": "Lifecycle reminder to complete company documentation, tax details, and warehouse addresses.",
        "template_path": "FinalTemplates/partials/email_partials/email_vendor_profile_completion_reminder.html",
        "featured": False,
    },
]


def popup_view(request):
    """
    Renders the Email Templates Design Showcase & Gallery (accessible via /admin/popup/ and /admin/email-templates/),
    while retaining popup notification setting management.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import PopupSetting
    from django.contrib import messages

    popup_setting, _ = PopupSetting.objects.get_or_create(id=1)

    if request.method == "POST":
        popup_setting.title = request.POST.get("title", "").strip() or "Important Admin Notification"
        popup_setting.message = request.POST.get("message", "").strip()
        popup_setting.popup_type = request.POST.get("popup_type", "info")
        popup_setting.is_active = request.POST.get("is_active") in ["on", "true", "1", "True"]
        
        try:
            delay_val = int(request.POST.get("delay_minutes", 1))
            popup_setting.delay_minutes = max(1, delay_val)
        except ValueError:
            popup_setting.delay_minutes = 1

        popup_setting.button_label = request.POST.get("button_label", "Got It").strip()
        popup_setting.button_link = request.POST.get("button_link", "").strip()

        banner_file = request.FILES.get("banner_image")
        if banner_file:
            popup_setting.banner_image = banner_file

        popup_setting.save()
        messages.success(request, f"Pop Up configuration saved successfully! Re-trigger delay set to {popup_setting.delay_minutes} minute(s).")
        return redirect("popup_view")

    # Counts by category
    counts = {
        "total": len(EMAIL_TEMPLATES_CATALOG),
        "newsletter": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "newsletter"]),
        "products": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "products"]),
        "lots": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "lots"]),
        "rfq": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "rfq"]),
        "auth": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "auth"]),
        "general": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "general"]),
        "vendor": len([t for t in EMAIL_TEMPLATES_CATALOG if t["category"] == "vendor"]),
    }

    featured = next((t for t in EMAIL_TEMPLATES_CATALOG if t.get("featured")), EMAIL_TEMPLATES_CATALOG[0])
    active_subscriber_count = len(EmailService.get_eligible_newsletter_subscribers())

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "popup": popup_setting,
        "email_templates": EMAIL_TEMPLATES_CATALOG,
        "featured_template": featured,
        "counts": counts,
        "active_subscriber_count": active_subscriber_count,
        "page_title": "Email Templates Gallery",
    }
    return render(request, "popup_settings.html", context)


@require_http_methods(["POST"])
def send_newyear_newsletter_vendors_api(request):
    """AJAX endpoint to send the New Year 2027 newsletter to a test email or all active newsletter subscribers."""
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Unauthorized"}, status=401)

    year = 2027
    subject = None
    test_email = ""
    test_name = ""
    if request.body:
        try:
            payload = json.loads(request.body)
            if isinstance(payload, dict):
                if payload.get("year"):
                    year = int(payload["year"])
                if payload.get("subject"):
                    subject = str(payload["subject"]).strip() or None
                if payload.get("test_email"):
                    test_email = str(payload["test_email"]).strip()
                if payload.get("test_name"):
                    test_name = str(payload["test_name"]).strip()
        except (ValueError, TypeError, json.JSONDecodeError):
            pass

    if test_email:
        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError

        try:
            validate_email(test_email)
        except ValidationError:
            return JsonResponse(
                {"success": False, "message": "Please enter a valid test email address.", "mode": "test"},
                status=400,
            )

        try:
            ok = EmailService.send_newyear_newsletter_email(
                to_email=test_email,
                subject=subject,
                recipient_name=test_name,
                year=year,
            )
        except Exception as exc:
            logger.exception("Failed sending test New Year %s newsletter to %s: %s", year, test_email, exc)
            return JsonResponse(
                {"success": False, "message": f"Error sending test email: {exc}", "mode": "test"},
                status=500,
            )

        if ok:
            return JsonResponse({
                "success": True,
                "message": f"Test New Year {year} newsletter sent to {test_email}.",
                "mode": "test",
            })
        return JsonResponse({
            "success": False,
            "message": f"Failed to send test email to {test_email}. Check email provider logs.",
            "mode": "test",
        })

    try:
        summary = EmailService.send_newyear_newsletter_to_subscribers(year=year, subject=subject)
    except Exception as exc:
        logger.exception("Failed dispatching New Year %s newsletter to subscribers: %s", year, exc)
        return JsonResponse(
            {"success": False, "message": f"Error sending newsletter to subscribers: {exc}"},
            status=500,
        )

    total = summary["total_eligible"]
    sent = summary["sent_count"]
    failed = summary["failed_count"]

    if total == 0:
        return JsonResponse({
            "success": False,
            "message": "No active newsletter subscribers with valid email addresses were found.",
            "summary": summary,
        })

    msg = (
        f"New Year {year} newsletter sent to {sent} of {total} subscriber(s)"
        + (f" ({failed} failed)." if failed else ".")
    )
    return JsonResponse({
        "success": sent > 0 or failed == 0,
        "message": msg,
        "summary": summary,
    })


def email_template_preview_raw(request, template_key):
    """
    Renders raw HTML of any email template with realistic sample data for iframe live previews.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    item = next((t for t in EMAIL_TEMPLATES_CATALOG if t["id"] == template_key), None)
    if not item:
        from django.http import HttpResponseNotFound
        return HttpResponseNotFound("Email template not found.")

    mock_context = {
        "user_name": "Tariq Mansoor",
        "first_name": "Tariq",
        "last_name": "Mansoor",
        "email": "tariq@example.com",
        "seller_name": "Ahmed Ali",
        "buyer_name": "Fatima Al-Mansoor",
        "product_name": "Schneider Electric 3-Phase Industrial Breakers 400A",
        "product_id": "PRO-00310",
        "lot_name": "Commercial HVAC Air Handlers & Compressors Lot",
        "lot_id": "LOT-00088",
        "rfq_id": "RFQ-2026-092",
        "price": "14,800",
        "currency": "USD",
        "quantity": "120 Units",
        "correction_reason": "Please upload high-resolution images of the serial number nameplates and provide warehouse storage location verification.",
        "rejection_reason": "Listing does not include verified certificate of conformity required for industrial liquidations.",
        "otp_code": "729401",
        "otp": "729401",
        "reset_link": "https://surplusmarket.com/reset-password/?token=demo_token_123",
        "verification_link": "https://surplusmarket.com/verify/?token=demo_token_123",
        "company_name": "Gulf Liquidation Partners WLL",
        "subject": item["subject"],
        "date": "Nov 07, 2026",
    }

    if template_key == "surplus-insider-001":
        mock_context.update(EmailService.get_newsletter_context())
    elif template_key == "newyear-2027-newsletter":
        mock_context.update(EmailService.get_newyear_newsletter_context())

    from django.template.loader import render_to_string
    from django.http import HttpResponse

    try:
        html = render_to_string(item["template_path"], mock_context)
        return HttpResponse(html, content_type="text/html; charset=utf-8")
    except Exception as e:
        logger.exception("Failed to render email preview for %s: %s", template_key, e)
        return HttpResponse(f"<div style='padding:20px; font-family:sans-serif;'><h4>Failed to render template</h4><p>{e}</p></div>", status=500)


# ==============================================================================
# AUCTION MANAGEMENT ADMIN VIEWS (MODEL-AGNOSTIC ENGINE)
# ==============================================================================

def admin_auctions_view(request):
    """
    Renders Admin Auctions Management dashboard with live KPI counters, filters, and list.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import Auction, AuctionBid, MainCategory
    from django.core.paginator import Paginator

    status_filter = request.GET.get("status", "all").lower()
    search_query = request.GET.get("q", "").strip()

    qs = Auction.objects.select_related("category", "vendor", "winner").prefetch_related("images").all()

    if status_filter != "all":
        qs = qs.filter(status=status_filter)

    if search_query:
        qs = qs.filter(
            Q(title__icontains=search_query) |
            Q(auction_id__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(item_reference_id__icontains=search_query)
        )

    # KPI Statistics in 1 single consolidated query (cached for 60s)
    stats = cache.get("admin_auctions_stats_kpi")
    if stats is None:
        agg = Auction.objects.aggregate(
            total_auctions=Count("id"),
            live_auctions=Count("id", filter=Q(status="live")),
            scheduled_auctions=Count("id", filter=Q(status="scheduled")),
            sold_auctions=Count("id", filter=Q(status="sold")),
        )
        agg["total_bids"] = AuctionBid.objects.count()
        stats = agg
        cache.set("admin_auctions_stats_kpi", stats, timeout=60)

    paginator = Paginator(qs, 12)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    # Sync temporal statuses for active page items only
    for auc in page_obj.object_list:
        auc.sync_status()

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "page_obj": page_obj,
        "auctions": page_obj.object_list,
        "stats": stats,
        "status_filter": status_filter,
        "search_query": search_query,
    }
    return render(request, "auctions_list.html", context)


def admin_auction_create_view(request):
    """
    Renders creation form and handles new Auction listing setup.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import Auction, AuctionImage, MainCategory
    from django.contrib import messages

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        description = request.POST.get("description", "").strip()
        item_type = request.POST.get("item_type", "custom")
        item_reference_id = request.POST.get("item_reference_id", "").strip()
        category_id = request.POST.get("category_id")

        starting_bid = Decimal(request.POST.get("starting_bid", "0.00") or "0.00")
        reserve_price = Decimal(request.POST.get("reserve_price", "0.00") or "0.00")
        bid_increment = Decimal(request.POST.get("bid_increment", "25.00") or "25.00")
        buy_now_raw = request.POST.get("buy_now_price", "").strip()
        buy_now_price = Decimal(buy_now_raw) if buy_now_raw else None

        start_time_str = request.POST.get("start_time")
        end_time_str = request.POST.get("end_time")
        auto_extend_minutes = int(request.POST.get("auto_extend_minutes", 3) or 3)

        if not title or not start_time_str or not end_time_str:
            messages.error(request, "Title, Start Time, and End Time are required fields.")
            return redirect("admin_auction_create")

        start_time = timezone.datetime.fromisoformat(start_time_str)
        end_time = timezone.datetime.fromisoformat(end_time_str)
        if timezone.is_naive(start_time):
            start_time = timezone.make_aware(start_time)
        if timezone.is_naive(end_time):
            end_time = timezone.make_aware(end_time)

        now = timezone.now()
        initial_status = "live" if start_time <= now <= end_time else ("scheduled" if start_time > now else "ended")

        category = MainCategory.objects.filter(id=category_id).first() if category_id else None

        # Build snapshot metadata
        item_metadata = {
            "origin": "Admin Portal Creation",
            "created_by": admin_user.username,
            "reference_code": item_reference_id or None,
            "notes": request.POST.get("manifest_notes", "").strip(),
        }

        auction = Auction.objects.create(
            title=title,
            description=description,
            item_type=item_type,
            item_reference_id=item_reference_id,
            item_metadata=item_metadata,
            category=category,
            starting_bid=starting_bid,
            current_bid=starting_bid,
            reserve_price=reserve_price,
            bid_increment=bid_increment,
            buy_now_price=buy_now_price,
            start_time=start_time,
            end_time=end_time,
            auto_extend_minutes=auto_extend_minutes,
            status=initial_status,
        )

        # Handle uploaded images
        images = request.FILES.getlist("images")
        for idx, img in enumerate(images):
            AuctionImage.objects.create(
                auction=auction,
                image=img,
                is_primary=(idx == 0),
                display_order=idx,
            )

        messages.success(request, f"Auction '{auction.title}' (#{auction.auction_id}) created successfully!")
        return redirect("admin_auctions_view")

    categories = MainCategory.objects.all().order_by("name")
    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "categories": categories,
    }
    return render(request, "auction_create.html", context)


def admin_auction_detail_view(request, auction_id):
    """
    Renders live auction monitoring dashboard, real-time bid history, and admin emergency controls.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from django.db.models import Prefetch
    from .models import Auction, AuctionBid

    bids_prefetch = Prefetch(
        "bids",
        queryset=AuctionBid.objects.select_related("bidder").order_by("-created_at"),
    )
    try:
        if str(auction_id).isdigit():
            auction = Auction.objects.select_related("category", "vendor", "winner").prefetch_related("images", bids_prefetch).get(id=int(auction_id))
        else:
            auction = Auction.objects.select_related("category", "vendor", "winner").prefetch_related("images", bids_prefetch).get(auction_id=auction_id)
    except Auction.DoesNotExist:
        from django.http import Http404
        raise Http404("Auction listing not found")

    auction.sync_status()
    bids = list(auction.bids.all())

    context = {
        "admin": admin_user,
        "is_super_admin": admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com",
        "auction": auction,
        "bids": bids,
    }
    return render(request, "auction_detail.html", context)


def admin_auction_action_api(request, auction_id):
    """
    API for admin actions on an auction: extend time, close & evaluate, cancel, or activate live.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return JsonResponse({"success": False, "message": "Admin authorization required."}, status=401)

    if request.method != "POST":
        return JsonResponse({"success": False, "message": "Method not allowed."}, status=405)

    from .models import Auction
    from .auction_engine import AuctionEngine
    from datetime import timedelta

    try:
        auction = Auction.objects.get(auction_id=auction_id) if not str(auction_id).isdigit() else Auction.objects.get(id=int(auction_id))
    except Auction.DoesNotExist:
        return JsonResponse({"success": False, "message": "Auction not found."}, status=404)

    action = request.POST.get("action", "").lower()

    if action == "extend":
        mins = int(request.POST.get("minutes", 5))
        auction.end_time += timedelta(minutes=mins)
        auction.save(update_fields=["end_time", "updated_at"])
        return JsonResponse({
            "success": True,
            "message": f"Auction extended by {mins} minutes. New end time: {auction.end_time.strftime('%Y-%m-%d %H:%M:%S UTC')}.",
            "new_end_time": auction.end_time.isoformat(),
        })

    elif action == "close":
        evaluated = AuctionEngine.evaluate_and_close(auction.id)
        return JsonResponse({
            "success": True,
            "message": f"Auction closed. Final status: '{evaluated.status}'.",
            "status": evaluated.status,
            "winner": evaluated.winner.username if evaluated.winner else None,
            "winning_amount": str(evaluated.winning_bid_amount) if evaluated.winning_bid_amount else None,
        })

    elif action == "cancel":
        auction.status = "cancelled"
        auction.save(update_fields=["status", "updated_at"])
        return JsonResponse({"success": True, "message": "Auction cancelled.", "status": "cancelled"})

    elif action == "go_live":
        auction.status = "live"
        auction.save(update_fields=["status", "updated_at"])
        return JsonResponse({"success": True, "message": "Auction is now LIVE.", "status": "live"})

    return JsonResponse({"success": False, "message": f"Unknown action '{action}'."}, status=400)


def product_collections_view(request):
    """
    Admin View for Managing Best Selling, New Arrivals, and Featured Deals showcase collections,
    including setting custom display sequence order.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import Product, ProductImage
    from django.db.models import Prefetch

    deferred_prod_fields = ("description", "dimensions", "warranty_attachment", "third_party_documents")
    img_prefetch = Prefetch(
        "images",
        queryset=ProductImage.objects.only("id", "product_id", "image", "image_url", "is_cover", "is_real_photo", "uploaded_at"),
    )
    approved_base = (
        Product.objects.filter(enquiry_status__iexact="APPROVED")
        .select_related("category")
        .prefetch_related(img_prefetch)
        .defer(*deferred_prod_fields)
    )

    # Fetch all collection-tagged products in ONE query instead of 3 separate queries
    tagged_products = list(
        approved_base.filter(
            Q(is_featured=True) | Q(is_best_selling=True) | Q(is_new_arrival=True)
        )
    )

    def _sort_collection(items, order_field):
        return sorted(
            items,
            key=lambda p: (
                getattr(p, order_field, 0) or 999999,
                -(p.created_at.timestamp() if p.created_at else 0),
            ),
        )

    featured_list = _sort_collection([p for p in tagged_products if p.is_featured], "featured_order")
    best_selling_list = _sort_collection([p for p in tagged_products if p.is_best_selling], "best_selling_order")
    new_arrivals_list = _sort_collection([p for p in tagged_products if p.is_new_arrival], "new_arrival_order")
    all_catalog_list = list(approved_base.order_by("-created_at")[:100])
    total_approved_count = (
        len(all_catalog_list)
        if len(all_catalog_list) < 100
        else Product.objects.filter(enquiry_status__iexact="APPROVED").count()
    )

    context = {
        "admin": admin_user,
        "page_title": "Product Collections & Badges",
        "featured_products": featured_list,
        "best_selling_products": best_selling_list,
        "new_arrival_products": new_arrivals_list,
        "all_catalog_products": all_catalog_list,
        "featured_count": len(featured_list),
        "best_selling_count": len(best_selling_list),
        "new_arrivals_count": len(new_arrivals_list),
        "total_approved_count": total_approved_count,
    }
    return render(request, "product_collections.html", context)


@csrf_exempt
@api_view(["POST"])
def update_product_collection_api(request):
    """
    AJAX API for updating product collection badges and custom display sequence.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Product
    data = request.data

    product_id = data.get("product_id")
    if not product_id:
        return Response({"success": False, "message": "product_id is required."}, status=status.HTTP_400_BAD_REQUEST)

    try:
        product = Product.objects.get(id=int(product_id))
    except (Product.DoesNotExist, ValueError):
        return Response({"success": False, "message": "Product not found."}, status=status.HTTP_404_NOT_FOUND)

    # Toggle flags if present
    if "is_featured" in data:
        product.is_featured = bool(data["is_featured"])
    if "is_best_selling" in data:
        product.is_best_selling = bool(data["is_best_selling"])
    if "is_new_arrival" in data:
        product.is_new_arrival = bool(data["is_new_arrival"])

    if (product.is_featured or product.is_best_selling or product.is_new_arrival) and str(product.enquiry_status).upper() == "APPROVED":
        product.is_active = True

    # Update sequence order if present
    if "featured_order" in data:
        try:
            product.featured_order = max(0, int(data["featured_order"]))
        except (ValueError, TypeError):
            pass
    if "best_selling_order" in data:
        try:
            product.best_selling_order = max(0, int(data["best_selling_order"]))
        except (ValueError, TypeError):
            pass
    if "new_arrival_order" in data:
        try:
            product.new_arrival_order = max(0, int(data["new_arrival_order"]))
        except (ValueError, TypeError):
            pass
    if "display_order" in data:
        try:
            product.display_order = max(0, int(data["display_order"]))
        except (ValueError, TypeError):
            pass

    product.save(update_fields=[
        "is_featured", "is_best_selling", "is_new_arrival",
        "featured_order", "best_selling_order", "new_arrival_order", "display_order",
        "is_active", "updated_at"
    ])
    cache.delete("pub_homepage_collections_v3")

    coll_agg = Product.objects.filter(enquiry_status__iexact="APPROVED").aggregate(
        total_approved_count=Count("id"),
        featured_count=Count("id", filter=Q(is_featured=True)),
        best_selling_count=Count("id", filter=Q(is_best_selling=True)),
        new_arrivals_count=Count("id", filter=Q(is_new_arrival=True)),
    )
    featured_count = coll_agg["featured_count"] or 0
    best_selling_count = coll_agg["best_selling_count"] or 0
    new_arrivals_count = coll_agg["new_arrivals_count"] or 0
    total_approved_count = coll_agg["total_approved_count"] or 0

    return Response({
        "success": True,
        "message": f"Updated collection settings for '{product.product_name}'.",
        "counts": {
            "featured_count": featured_count,
            "best_selling_count": best_selling_count,
            "new_arrivals_count": new_arrivals_count,
            "total_approved_count": total_approved_count,
        },
        "product": {
            "id": product.id,
            "is_featured": product.is_featured,
            "is_best_selling": product.is_best_selling,
            "is_new_arrival": product.is_new_arrival,
            "featured_order": product.featured_order,
            "best_selling_order": product.best_selling_order,
            "new_arrival_order": product.new_arrival_order,
            "display_order": product.display_order,
        }
    })


@api_view(["GET"])
def search_products_api(request):
    """
    Search endpoint for modal product selector.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import Product
    from django.db.models import Q

    query = request.GET.get("q", "").strip()
    qs = (
        Product.objects.filter(enquiry_status__iexact="APPROVED")
        .select_related("category")
        .prefetch_related("images")
        .defer("description", "reason_to_sell", "warranty_attachment", "third_party_documents")
    )
    if query:
        qs = qs.filter(
            Q(product_name__icontains=query) |
            Q(product_id__icontains=query) |
            Q(model_no__icontains=query) |
            Q(brand_name__icontains=query)
        )

    results = []
    for p in qs[:25]:
        imgs = p.get_ordered_images()
        img_url = imgs[0].url if imgs else ""
        results.append({
            "id": p.id,
            "product_id": p.product_id,
            "product_name": p.product_name,
            "brand": p.brand_name,
            "category": p.category.name if p.category else "",
            "liquidating_price": str(p.liquidating_price),
            "currency": p.currency,
            "is_featured": p.is_featured,
            "is_best_selling": p.is_best_selling,
            "is_new_arrival": p.is_new_arrival,
            "featured_order": p.featured_order,
            "best_selling_order": p.best_selling_order,
            "new_arrival_order": p.new_arrival_order,
            "image": img_url,
        })

    return Response({"success": True, "results": results})


def rfq_requests_view(request, status_filter=None):
    """
    Renders the Buyer RFQ Requests / Quotation Enquiries dashboard in the Admin Portal.
    Lists consolidated RFQ basket submissions from frontend buyers with status, line item count,
    target pricing, destination, and quick actions.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import RfqEnquiry
    from django.db.models import Q, Sum, Count
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    current_status = (status_filter or request.GET.get("status", "all")).upper()
    search = request.GET.get("search", "").strip() or request.GET.get("q", "").strip()
    date_filter = request.GET.get("date_filter", "all")
    page_num = request.GET.get("page", 1)

    qs = RfqEnquiry.objects.prefetch_related("items").select_related("buyer").order_by("-created_at")

    selected_user = _resolve_selected_vendor(request)
    if selected_user:
        if selected_user.email:
            qs = qs.filter(
                Q(buyer_id=selected_user.id)
                | (Q(buyer__isnull=True) & Q(email__iexact=selected_user.email.strip()))
            )
        else:
            qs = qs.filter(buyer_id=selected_user.id)

    if date_filter == "today":
        qs = qs.filter(created_at__date=timezone.now().date())
    elif date_filter == "7days":
        qs = qs.filter(created_at__gte=timezone.now() - timezone.timedelta(days=7))
    elif date_filter == "30days":
        qs = qs.filter(created_at__gte=timezone.now() - timezone.timedelta(days=30))

    # Consolidated & Cached RFQ Status Counts (1 single query cached for 60s instead of 6 sequential round-trips)
    rfq_counts_data = cache.get("rfq_enquiry_counts")
    if not rfq_counts_data:
        rfq_counts_data = RfqEnquiry.objects.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(status="PENDING")),
            quoted=Count("id", filter=Q(status="QUOTED")),
            accepted=Count("id", filter=Q(status="ACCEPTED")),
            declined=Count("id", filter=Q(status="DECLINED")),
            pipeline_value=Sum("estimated_value"),
        )
        cache.set("rfq_enquiry_counts", rfq_counts_data, timeout=60)

    total_count = rfq_counts_data.get("total") or 0
    pending_count = rfq_counts_data.get("pending") or 0
    quoted_count = rfq_counts_data.get("quoted") or 0
    accepted_count = rfq_counts_data.get("accepted") or 0
    declined_count = rfq_counts_data.get("declined") or 0
    pipeline_val = rfq_counts_data.get("pipeline_value") or Decimal("0.00")

    if current_status in ("PENDING", "QUOTED", "ACCEPTED", "DECLINED", "CLOSED"):
        qs = qs.filter(status=current_status)

    if search:
        qs = qs.filter(
            Q(reference__icontains=search) |
            Q(company_name__icontains=search) |
            Q(contact_person__icontains=search) |
            Q(email__icontains=search) |
            Q(phone__icontains=search) |
            Q(destination_port__icontains=search)
        )

    paginator = Paginator(qs, 25)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    context = {
        "admin": admin_user,
        "is_super_admin": getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com",
        "enquiries": page_obj,
        "page_obj": page_obj,
        "current_status": current_status.lower(),
        "search": search,
        "date_filter": date_filter,
        "selected_user": selected_user,
        "counts": {
            "total": total_count,
            "pending": pending_count,
            "quoted": quoted_count,
            "accepted": accepted_count,
            "declined": declined_count,
            "pipeline_value": pipeline_val,
        }
    }
    return render(request, "rfq_requests.html", context)


def rfq_request_detail_view(request, rfq_id):
    """
    Detailed RFQ Enquiry inspection page in the Admin Portal.
    Displays buyer profile, logistics specifications, line items with target vs baseline prices,
    and a commercial quotation response tool to issue proforma quotes and update status.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .models import RfqEnquiry
    from .services import create_vendor_notification
    from decimal import Decimal, InvalidOperation

    rfq = RfqEnquiry.objects.prefetch_related(
        "items__product__vendor",
        "items__product__images",
        "items__lot__vendor",
    ).select_related("buyer").filter(
        Q(id=rfq_id) | Q(reference__iexact=str(rfq_id))
    ).first()

    if not rfq:
        messages.error(request, f"RFQ request #{rfq_id} was not found.")
        return redirect("rfq_requests_list")

    if request.method == "POST":
        new_status = request.POST.get("status", "").strip().upper()
        admin_notes = request.POST.get("admin_notes", "").strip()
        proforma_raw = request.POST.get("proforma_amount", "").strip()

        if new_status in ("PENDING", "QUOTED", "ACCEPTED", "DECLINED", "CLOSED"):
            rfq.status = new_status

        rfq.admin_notes = admin_notes

        if proforma_raw:
            try:
                rfq.proforma_amount = Decimal(proforma_raw)
                rfq.proforma_issued_at = timezone.now()
            except (InvalidOperation, ValueError):
                pass

        rfq.save()
        messages.success(request, f"RFQ '{rfq.reference}' has been updated to status {rfq.status}.")

        # Trigger unified in-app notifications and email to buyer and admin
        try:
            from .services import notify_rfq_status_change
            notify_rfq_status_change(rfq, updated_by_admin=admin_user)
        except Exception as e:
            print(f"[rfq_request_detail_view] Status notification error: {e}")

        return redirect("rfq_request_detail", rfq_id=rfq.id)

    items = list(rfq.items.all())
    total_target_val = Decimal("0.00")
    effective_total_units = 0
    lot_items_count = 0
    product_items_count = 0
    lot_msrp_total = Decimal("0.00")
    all_open_for_offers = True
    lot_summary_currency = rfq.currency or "USD"

    for item in items:
        if item.target_price:
            total_target_val += (item.target_price * item.quantity)

        is_lot_item = bool(item.item_type == "lot" or item.lot_id)
        item.is_lot_item = is_lot_item

        if is_lot_item:
            lot_items_count += 1
            lot_obj = item.lot
            lot_units = int(getattr(lot_obj, "total_units_quantity", 0) or 0) if lot_obj else 0
            lot_skus = int(getattr(lot_obj, "number_of_distinct_skus", 0) or 0) if lot_obj else 0
            lot_pallets = int(getattr(lot_obj, "pallet_count", 0) or 0) if lot_obj else 0
            lot_currency = (getattr(lot_obj, "currency", "") or rfq.currency or "USD") if lot_obj else (rfq.currency or "USD")
            lot_msrp = Decimal(str(getattr(lot_obj, "total_est_retail_value_msrp", None) or 0)) if lot_obj else Decimal("0.00")
            raw_ask = Decimal(str(getattr(lot_obj, "ask_price_surplus_payout", None) or 0)) if lot_obj else Decimal("0.00")
            lot_ask_price = item.unit_price if (item.unit_price and item.unit_price > Decimal("0.00")) else raw_ask
            lot_open = (bool(getattr(lot_obj, "open_for_offers", False)) if lot_obj else False) or (lot_ask_price <= Decimal("0.00"))

            item.lot_units = lot_units if lot_units > 0 else item.quantity
            item.lot_skus = lot_skus
            item.lot_pallets = lot_pallets
            item.lot_load_type = (getattr(lot_obj, "load_type", "") or "") if lot_obj else ""
            item.lot_condition = (getattr(lot_obj, "condition", "") or "") if lot_obj else ""
            item.lot_currency = lot_currency
            item.lot_msrp = lot_msrp
            item.lot_ask_price = lot_ask_price
            item.lot_total_ask = lot_ask_price * item.quantity
            item.lot_open_for_offers = lot_open

            if not lot_open:
                all_open_for_offers = False
            lot_summary_currency = lot_currency
            lot_msrp_total += (lot_msrp * item.quantity)
            effective_total_units += (lot_units * item.quantity) if lot_units > 0 else item.quantity
        else:
            product_items_count += 1
            all_open_for_offers = False
            effective_total_units += item.quantity

    all_open_for_offers = bool(all_open_for_offers and lot_items_count > 0 and product_items_count == 0 and (not rfq.estimated_value or rfq.estimated_value <= Decimal("0.00")))

    # Resolve distinct sellers associated with items in this RFQ
    sellers = []
    seen_seller_ids = set()
    for item in items:
        seller_obj = None
        if (item.item_type == "lot" or item.lot_id) and item.lot and getattr(item.lot, "vendor", None):
            seller_obj = item.lot.vendor
        elif item.product and getattr(item.product, "vendor", None):
            seller_obj = item.product.vendor
        elif item.lot and getattr(item.lot, "vendor", None):
            seller_obj = item.lot.vendor

        if seller_obj:
            s_name = seller_obj.full_name or seller_obj.company_name or seller_obj.username
            s_id_str = getattr(seller_obj, "vendor_id", None) or (f"USR-{seller_obj.id:04d}" if hasattr(seller_obj, "id") else "")
            if seller_obj.id not in seen_seller_ids:
                seen_seller_ids.add(seller_obj.id)
                sellers.append({
                    "id": seller_obj.id,
                    "vendor_id": s_id_str,
                    "username": seller_obj.username,
                    "name": s_name,
                    "company_name": seller_obj.company_name or "",
                    "email": seller_obj.email or "",
                    "phone": seller_obj.mobile_number or getattr(seller_obj, "phone", "") or "",
                    "country": seller_obj.country or "",
                    "location": seller_obj.business_location or getattr(seller_obj, "business_address", "") or "",
                    "product_titles": [item.title],
                })
            else:
                for s in sellers:
                    if s["id"] == seller_obj.id:
                        if item.title not in s["product_titles"]:
                            s["product_titles"].append(item.title)
                        break

    buyer_obj = rfq.buyer if hasattr(rfq, "buyer") and rfq.buyer else None
    buyer_name = rfq.contact_person or (buyer_obj.full_name if buyer_obj else "") or "Valued Buyer"
    buyer_email = rfq.email or (buyer_obj.email if buyer_obj else "")
    buyer_phone = rfq.phone or (buyer_obj.mobile_number if buyer_obj else "")
    buyer_country = rfq.country or (buyer_obj.country if buyer_obj else "") or "N/A"
    buyer_location = rfq.business_location or (buyer_obj.business_location if buyer_obj else "")

    context = {
        "admin": admin_user,
        "is_super_admin": getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com",
        "rfq": rfq,
        "items": items,
        "items_count": len(items),
        "effective_total_units": effective_total_units or rfq.total_units,
        "lot_items_count": lot_items_count,
        "product_items_count": product_items_count,
        "all_open_for_offers": all_open_for_offers,
        "lot_msrp_total": lot_msrp_total,
        "lot_summary_currency": lot_summary_currency,
        "total_target_val": total_target_val,
        "buyer_name": buyer_name,
        "buyer_email": buyer_email,
        "buyer_phone": buyer_phone,
        "buyer_country": buyer_country,
        "buyer_location": buyer_location,
        "sellers": sellers,
    }
    return render(request, "rfq_request_detail.html", context)


@api_view(["POST", "PUT", "DELETE"])
@permission_classes([AllowAny])
def rfq_request_status_api(request, rfq_id):
    """
    AJAX endpoint to quickly update RFQ status, issue proforma quote amount, or delete.
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user and getattr(request, "user", None) and request.user.is_authenticated:
        admin_user = request.user
    if not admin_user:
        return Response({"success": False, "message": "Unauthorized admin session."}, status=status.HTTP_401_UNAUTHORIZED)

    from .models import RfqEnquiry
    from .services import create_vendor_notification
    from decimal import Decimal, InvalidOperation

    rfq = RfqEnquiry.objects.filter(Q(id=rfq_id) | Q(reference__iexact=str(rfq_id))).first()
    if not rfq:
        return Response({"success": False, "message": "RFQ not found."}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        ref = rfq.reference
        rfq.delete()
        cache.delete("rfq_enquiry_counts")
        return Response({"success": True, "message": f"RFQ '{ref}' deleted successfully."})

    new_status = (request.data.get("status") or "").strip().upper()
    if new_status in ("PENDING", "QUOTED", "ACCEPTED", "DECLINED", "CLOSED"):
        rfq.status = new_status

    if "admin_notes" in request.data:
        rfq.admin_notes = str(request.data.get("admin_notes") or "").strip()

    if "proforma_amount" in request.data:
        p_raw = request.data.get("proforma_amount")
        if p_raw:
            try:
                rfq.proforma_amount = Decimal(str(p_raw))
                rfq.proforma_issued_at = timezone.now()
            except (InvalidOperation, ValueError):
                pass

    rfq.save()
    cache.delete("rfq_enquiry_counts")

    # Trigger unified in-app notifications and email to buyer and admin
    try:
        from .services import notify_rfq_status_change
        notify_rfq_status_change(rfq, updated_by_admin=admin_user)
    except Exception as e:
        print(f"[rfq_request_status_api] Status notification error: {e}")

    return Response({
        "success": True,
        "message": f"RFQ '{rfq.reference}' updated successfully.",
        "status": rfq.status,
        "proforma_amount": float(rfq.proforma_amount) if rfq.proforma_amount else None
    })


# ==============================================================================
# REPORTS & BUSINESS INTELLIGENCE DASHBOARD
# ==============================================================================

def reports_dashboard_view(request):
    """
    Executive Reports & Analytics Dashboard for Surplus Market.
    Renders the 4 core pillars defined in 'Report and Analysis.docx':
      1. Products & Lots Inventory Intelligence
      2. Category & Sub-Category Rankings
      3. Users, Companies & Partnerships Intelligence
      4. Geography & Regional Analytics
    """
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return redirect("admin_login_page")

    from .report_analytics import get_full_report_and_analysis_bundle

    is_super = getattr(admin_user, "account_type", "") == "SuperAdmin" or getattr(admin_user, "email", "") == "super@gmail.com"
    period = request.GET.get("period", "30d").strip().lower()
    if period not in ("7d", "30d", "90d", "all"):
        period = "30d"

    force_refresh = (request.GET.get("refresh") == "1" or request.GET.get("fresh") == "1")
    analytics_bundle = get_full_report_and_analysis_bundle(period=period, force_refresh=force_refresh)

    active_tab = request.GET.get("tab", "products").strip().lower()
    if active_tab not in ["products", "categories", "category", "users", "geography"]:
        active_tab = "products"
    if active_tab == "category":
        active_tab = "categories"

    context = {
        'admin': admin_user,
        'is_super_admin': is_super,
        'period': period,
        'active_tab': active_tab,
        'analytics': analytics_bundle,
    }
    return render(request, "reports.html", context)


def export_report_csv(request, report_type):
    """
    Direct CSV / Excel (.xlsx via ?format=xlsx) dataset export endpoint for reports.
    Delegates cleanly to report_views.export_report_data so all exports honor active filters.
    """
    from .report_views import export_report_data
    return export_report_data(request, report_type)





