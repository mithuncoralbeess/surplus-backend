import threading
import logging
import re
from django.utils import timezone
from django.db import connection, close_old_connections
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status, viewsets
import json

try:
    from .models import Item
except Exception:
    Item = None

try:
    from .serializers import ItemSerializer
except Exception:
    ItemSerializer = None

logger = logging.getLogger(__name__)


@api_view(["GET"])
def api_root(request):
    """
    Root API endpoint providing basic backend info and available entrypoints.
    """
    return Response(
        {
            "project": "Surplus Backend API",
            "version": "1.0.0",
            "status": "online",
            "endpoints": {
                "health": "/api/health/",
                "items": "/api/items/",
                "admin": "/admin/",
            },
        }
    )


@api_view(["GET"])
def health_check(request):
    """
    Comprehensive health check endpoint verifying backend node status,
    database primary/replica cluster failover state, and cache layer health.
    """
    import os
    import socket
    from django.core.cache import cache
    from django.conf import settings
    from config.db_router import get_db_cluster_status, mark_db_success, mark_db_failure

    node_id = (
        os.getenv("BACKEND_NODE_ID")
        or os.getenv("RENDER_INSTANCE_ID")
        or socket.gethostname()
        or "primary-node-1"
    )

    db_cluster = get_db_cluster_status()
    default_db_info = db_cluster.get("default", {})
    db_status = default_db_info.get("status", "ok")
    db_error = default_db_info.get("error")

    if db_status == "ok":
        mark_db_success("default")
    else:
        mark_db_failure("default", db_error or "Health probe failed")

    any_healthy_db = any(info.get("status") == "ok" for info in db_cluster.values())

    cache_status = "ok"
    try:
        cache.set("_health_probe", "1", timeout=10)
        if cache.get("_health_probe") != "1":
            cache_status = "degraded"
    except Exception:
        cache_status = "unavailable"

    http_status = (
        status.HTTP_200_OK
        if any_healthy_db
        else status.HTTP_503_SERVICE_UNAVAILABLE
    )

    overall_status = (
        "healthy"
        if db_status == "ok"
        else ("failover_active" if any_healthy_db else "degraded")
    )

    return Response(
        {
            "status": overall_status,
            "node_id": node_id,
            "timestamp": timezone.now().isoformat(),
            "database": {
                "status": db_status if db_status == "ok" else ("failover" if any_healthy_db else "unavailable"),
                "vendor": connection.vendor,
                "error": db_error,
                "cluster": db_cluster,
            },
            "cache": {
                "status": cache_status,
            },
            "search": {
                "typesense_enabled": getattr(settings, "TYPESENSE_ENABLED", False),
                "failover_engine": "postgresql_fulltext",
            },
        },
        status=http_status,
    )


@api_view(["GET"])
def health_live(request):
    """
    Lightweight Liveness probe (GET /api/health/live/) for load balancers.
    """
    import os
    import socket
    node_id = (
        os.getenv("BACKEND_NODE_ID")
        or os.getenv("RENDER_INSTANCE_ID")
        or socket.gethostname()
        or "primary-node-1"
    )
    return Response(
        {
            "status": "alive",
            "node_id": node_id,
            "timestamp": timezone.now().isoformat(),
        },
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
def health_ready(request):
    """
    Readiness probe (GET /api/health/ready/) for load balancers to verify
    whether this node can serve traffic (primary or failover DB reachable).
    """
    from config.db_router import get_db_cluster_status
    cluster = get_db_cluster_status()
    ready = any(info.get("status") == "ok" for info in cluster.values())
    return Response(
        {
            "status": "ready" if ready else "not_ready",
            "timestamp": timezone.now().isoformat(),
            "databases": cluster,
        },
        status=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _legacy_health_check(request):
    """
    Health check endpoint verifying backend status and database connection.
    """
    db_status = "ok"
    db_error = None
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            cursor.fetchone()
    except Exception as e:
        db_status = "unavailable"
        db_error = str(e)

    http_status = (
        status.HTTP_200_OK
        if db_status == "ok"
        else status.HTTP_503_SERVICE_UNAVAILABLE
    )

    return Response(
        {
            "status": "healthy" if db_status == "ok" else "degraded",
            "timestamp": timezone.now().isoformat(),
            "database": {
                "status": db_status,
                "vendor": connection.vendor,
                "error": db_error,
            },
        },
        status=http_status,
    )


@api_view(["GET"])
def get_maintenance_status(request):
    """
    Public REST API to get global website maintenance status.
    Endpoint: GET /api/maintenance-status/
    Cached in-memory for 60 seconds to eliminate DB queries on every frontend page load.
    """
    from django.core.cache import cache
    cached_status = cache.get("api_maint_status_v2")
    if cached_status is not None:
        return Response(cached_status)

    from AdminApp.models import SystemSettings
    try:
        sys_settings = SystemSettings.objects.filter(id=1).first()
        if not sys_settings:
            sys_settings, _ = SystemSettings.objects.get_or_create(id=1)
        data = {
            "is_maintenance_mode": sys_settings.is_maintenance_mode,
            "maintenance_message": sys_settings.maintenance_message or "Website is currently under maintenance. Please check back later.",
            "status_text": "Maintenance" if sys_settings.is_maintenance_mode else "Live"
        }
    except Exception:
        data = {
            "is_maintenance_mode": False,
            "maintenance_message": "Website is currently under maintenance. Please check back later.",
            "status_text": "Live"
        }
    cache.set("api_maint_status_v2", data, timeout=60)
    return Response(data)



class ItemViewSet(viewsets.ModelViewSet):
    """
    ViewSet for viewing and editing Item instances.
    """
    queryset = Item.objects.all().order_by("-created_at") if Item else []
    serializer_class = ItemSerializer


# -------------------------------------------------------------
# Public Content Page APIs for Headless Frontend (Another Server)
# -------------------------------------------------------------

@api_view(["GET"])
def get_public_pages_list(request):
    """
    Public REST API to list published content pages for frontend routing & navigation.
    Endpoint: GET /api/pages/
    Query params: ?category=Policy | ?header=true | ?footer=true
    """
    import hashlib
    from django.core.cache import cache
    cache_key = f"api_pub_pages_list_{hashlib.md5(request.get_full_path().encode('utf-8')).hexdigest()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return Response(cached, status=status.HTTP_200_OK)

    from AdminApp.models import ContentPage
    qs = ContentPage.objects.filter(status="published", is_active=True).order_by("sort_order", "title")

    category = request.GET.get("category")
    if category:
        qs = qs.filter(category=category)

    header_only = request.GET.get("header")
    if header_only in ("true", "1"):
        qs = qs.filter(show_in_header=True)

    footer_only = request.GET.get("footer")
    if footer_only in ("true", "1"):
        qs = qs.filter(show_in_footer=True)

    pages = []
    for p in qs:
        pages.append({
            "id": p.id,
            "title": p.title,
            "slug": p.slug,
            "category": p.category,
            "url": f"/{p.slug}/",
            "show_in_header": p.show_in_header,
            "show_in_footer": p.show_in_footer,
            "sort_order": p.sort_order,
            "updated_at": p.updated_at.isoformat(),
        })

    resp = {
        "success": True,
        "count": len(pages),
        "pages": pages,
    }
    cache.set(cache_key, resp, timeout=300)
    return Response(resp, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_public_categories(request):
    """
    Public REST API to fetch all Main Categories and their nested Sub Categories.
    Endpoint: GET /api/categories/
    Eliminates N+1 query loops via targeted prefetch and caches in-memory for 300 seconds.
    """
    from django.core.cache import cache
    cache_key = "api_public_categories_v4"
    cached = cache.get(cache_key)
    if cached is not None:
        return Response(cached, status=status.HTTP_200_OK)

    from AdminApp.models import MainCategory, SubCategory
    from django.db.models import Prefetch

    subcat_prefetch = Prefetch(
        "subcategories",
        queryset=SubCategory.objects.filter(is_active=True).order_by("name")
    )
    main_categories = (
        MainCategory.objects.filter(is_active=True)
        .prefetch_related(subcat_prefetch)
        .order_by("name")
    )

    categories_data = []
    for main in main_categories:
        subcats = []
        # Uses prefetched in-memory records without firing individual SQL queries
        for sub in main.subcategories.all():
            sub_img = sub.image.url if sub.image else None
            sub_abs_img = request.build_absolute_uri(sub_img) if sub_img else None
            subcats.append({
                "id": sub.id,
                "name": sub.name,
                "slug": sub.slug,
                "description": sub.description,
                "image": sub_img,
                "image_url": sub_abs_img,
                "icon": sub_img,
            })

        main_img = main.image.url if main.image else None
        main_abs_img = request.build_absolute_uri(main_img) if main_img else None
        categories_data.append({
            "id": main.id,
            "name": main.name,
            "slug": main.slug,
            "description": main.description,
            "image": main_img,
            "image_url": main_abs_img,
            "icon": main_img,
            "subcategories": subcats,
        })

    resp = {
        "success": True,
        "count": len(categories_data),
        "categories": categories_data,
    }
    cache.set(cache_key, resp, timeout=300)
    return Response(resp, status=status.HTTP_200_OK)


@api_view(["GET"])
def get_public_page_detail(request, slug):
    """
    Public REST API to fetch complete page payload (HTML content + Yoast SEO metadata) by slug for frontend rendering.
    Endpoint: GET /api/pages/<slug>/
    """
    from AdminApp.models import ContentPage
    try:
        page = ContentPage.objects.get(slug=slug, status="published", is_active=True)
    except ContentPage.DoesNotExist:
        return Response({
            "success": False,
            "message": f"Page with slug '{slug}' not found or not published."
        }, status=status.HTTP_404_NOT_FOUND)

    payload = {
        "id": page.id,
        "title": page.title,
        "slug": page.slug,
        "category": page.category,
        "content": page.content,
        "components": page.components or [],
        "seo": {
            "focus_keyphrase": page.focus_keyphrase or "",
            "meta_title": page.meta_title or page.title or "",
            "meta_description": page.meta_description or "",
            "meta_keywords": page.meta_keywords or "",
            "canonical_url": page.canonical_url or f"https://surplusmarket.com/{page.slug}/",
            "robots_index": page.robots_index or "index",
            "robots_follow": page.robots_follow or "follow",
            "robots_advanced": page.robots_advanced or "",
            "og_title": page.og_title or "",
            "og_description": page.og_description or "",
            "og_image": page.og_image or "",
            "twitter_title": page.twitter_title or "",
            "twitter_description": page.twitter_description or "",
            "twitter_image": page.twitter_image or "",
            "schema_type": page.schema_type or "WebPage",
            "structured_data": page.structured_data or {},
        },
        "navigation": {
            "show_in_header": page.show_in_header,
            "show_in_footer": page.show_in_footer,
            "sort_order": page.sort_order,
        },
        "created_at": page.created_at.isoformat(),
        "updated_at": page.updated_at.isoformat(),
    }

    return Response({
        "success": True,
        "page": payload,
    }, status=status.HTTP_200_OK)


@api_view(["GET"])
def get_public_navigation_menu(request):
    """
    Public REST API providing structured header and footer menus for frontend layouts.
    Endpoint: GET /api/pages/navigation/
    Cached in-memory for 300 seconds.
    """
    from django.core.cache import cache
    cache_key = "api_public_nav_menu_v2"
    cached = cache.get(cache_key)
    if cached is not None:
        return Response(cached, status=status.HTTP_200_OK)

    from AdminApp.models import ContentPage
    published_pages = ContentPage.objects.filter(status="published", is_active=True).order_by("sort_order", "title")

    header_items = []
    footer_grouped = {}

    for p in published_pages:
        item = {
            "id": p.id,
            "title": p.title,
            "slug": p.slug,
            "url": f"/{p.slug}/",
            "category": p.category,
            "sort_order": p.sort_order,
        }
        if p.show_in_header:
            header_items.append(item)
        if p.show_in_footer:
            cat = p.category
            if cat not in footer_grouped:
                footer_grouped[cat] = []
            footer_grouped[cat].append(item)

    resp = {
        "success": True,
        "header_menu": header_items,
        "footer_menu": footer_grouped,
    }
    cache.set(cache_key, resp, timeout=300)
    return Response(resp, status=status.HTTP_200_OK)


# -------------------------------------------------------------
# Public Blog REST APIs for Frontend Server
# -------------------------------------------------------------

def _resolve_blog_image_url(b, request=None):
    """
    Helper to resolve the best image URL for a blog post.
    Prioritizes uploaded image file (b.image.url) if present, then falls back to featured_image_url.
    Ensures valid path format.
    """
    img_url = ""
    if b.image:
        try:
            img_url = b.image.url
        except Exception:
            img_url = ""
    if not img_url and b.featured_image_url:
        img_url = b.featured_image_url.strip()

    if img_url and not img_url.startswith("http://") and not img_url.startswith("https://") and not img_url.startswith("/"):
        img_url = f"/{img_url}"
    return img_url or ""


def _serialize_blog_author_fields(b, request=None):
    """Returns dynamic author fields for public blog APIs while preserving string `author` for compatibility."""
    avatar_url = ""
    if getattr(b, "author_image", None):
        try:
            avatar_url = b.author_image.url
        except Exception:
            avatar_url = ""
    if not avatar_url:
        avatar_url = (getattr(b, "author_avatar_url", "") or "").strip()
    if avatar_url and not avatar_url.startswith("http://") and not avatar_url.startswith("https://") and not avatar_url.startswith("/"):
        avatar_url = f"/{avatar_url}"
    abs_avatar = request.build_absolute_uri(avatar_url) if (avatar_url and request and avatar_url.startswith("/")) else avatar_url

    name = (b.author or "").strip()
    role = (getattr(b, "author_role", "") or "").strip()
    bio = (getattr(b, "author_bio", "") or "").strip()
    linkedin = (getattr(b, "author_linkedin", "") or "").strip()
    facebook = (getattr(b, "author_facebook", "") or "").strip()
    instagram = (getattr(b, "author_instagram", "") or "").strip()
    twitter = (getattr(b, "author_twitter", "") or "").strip()
    youtube = (getattr(b, "author_youtube", "") or "").strip()
    website = (getattr(b, "author_website", "") or "").strip()

    return {
        "author": name,
        "author_name": name,
        "author_role": role,
        "author_bio": bio,
        "author_avatar": abs_avatar,
        "author_linkedin": linkedin,
        "author_facebook": facebook,
        "author_instagram": instagram,
        "author_twitter": twitter,
        "author_youtube": youtube,
        "author_website": website,
        "author_details": {
            "name": name,
            "role": role,
            "bio": bio,
            "avatar": abs_avatar,
            "linkedin": linkedin,
            "facebook": facebook,
            "instagram": instagram,
            "twitter": twitter,
            "youtube": youtube,
            "website": website,
        },
    }


@api_view(["GET"])
def get_public_blogs_list(request):
    """
    Public REST API to list published blog posts for frontend rendering.
    Endpoint: GET /api/blogs/
    Query params: ?category=Tech | ?search=query | ?page=1
    Cached in-memory for 60 seconds.
    """
    import hashlib
    from django.core.cache import cache
    cache_key = f"api_pub_blogs_v2_{hashlib.md5(request.get_full_path().encode('utf-8')).hexdigest()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return Response(cached, status=status.HTTP_200_OK)

    from AdminApp.models import BlogPost
    from django.db.models import Q
    from django.core.paginator import Paginator

    qs = BlogPost.objects.filter(status="published", is_active=True).order_by("-created_at")

    category = request.GET.get("category")
    if category and category.lower() != "all":
        qs = qs.filter(category_name__iexact=category.strip())

    search = request.GET.get("search", "").strip()
    if search:
        qs = qs.filter(Q(title__icontains=search) | Q(excerpt__icontains=search) | Q(content__icontains=search))

    page_size_param = request.GET.get("page_size") or request.GET.get("limit")
    is_all = str(request.GET.get("all", "")).lower() in ["true", "1", "yes"]

    if is_all:
        page_size = max(qs.count(), 1)
    elif page_size_param:
        try:
            page_size = max(1, min(int(page_size_param), 500))
        except (ValueError, TypeError):
            page_size = 100
    else:
        page_size = 100

    page_num = request.GET.get("page", 1)
    paginator = Paginator(qs, page_size)
    try:
        page_obj = paginator.page(page_num)
    except Exception:
        page_obj = paginator.page(1)

    blogs_data = []
    for b in page_obj:
        img_url = _resolve_blog_image_url(b, request)
        abs_img_url = request.build_absolute_uri(img_url) if (img_url and request) else img_url

        blogs_data.append({
            "id": b.id,
            "title": b.title,
            "slug": b.slug,
            "blog_code": b.blog_code,
            **_serialize_blog_author_fields(b, request),
            "category": b.category_name,
            "excerpt": b.excerpt,
            "image": img_url,
            "image_url": img_url,
            "cover_image": img_url,
            "coverImage": img_url,
            "featured_image": img_url,
            "featured_image_url": img_url,
            "absolute_image_url": abs_img_url,
            "newsletter_image": b.newsletter_image.url if getattr(b, "newsletter_image", None) else "",
            "newsletter_image_url": f"https://dev.surplusmarket.com{b.newsletter_image.url}" if getattr(b, "newsletter_image", None) and b.newsletter_image else "",
            "read_time": b.read_time,
            "total_reads": b.total_reads,
            "seo": {
                "focus_keyphrase": getattr(b, "focus_keyphrase", ""),
                "meta_title": b.meta_title or b.title,
                "meta_description": b.meta_description or b.excerpt,
                "meta_keywords": b.meta_keywords or "",
                "canonical_url": getattr(b, "canonical_url", ""),
                "robots_index": getattr(b, "robots_index", "index") or "index",
                "robots_follow": getattr(b, "robots_follow", "follow") or "follow",
                "robots_advanced": getattr(b, "robots_advanced", ""),
                "og_title": getattr(b, "og_title", "") or b.meta_title or b.title,
                "og_description": getattr(b, "og_description", "") or b.meta_description or b.excerpt,
                "og_image": getattr(b, "og_image", "") or abs_img_url,
                "twitter_title": getattr(b, "twitter_title", "") or b.meta_title or b.title,
                "twitter_description": getattr(b, "twitter_description", "") or b.meta_description or b.excerpt,
                "twitter_image": getattr(b, "twitter_image", "") or abs_img_url,
                "schema_type": getattr(b, "schema_type", "BlogPosting") or "BlogPosting",
                "structured_data": getattr(b, "structured_data", ""),
            },
            "created_at": b.created_at.isoformat(),
            "updated_at": b.updated_at.isoformat(),
        })

    resp_data = {
        "success": True,
        "count": paginator.count,
        "total_pages": paginator.num_pages,
        "current_page": page_obj.number,
        "blogs": blogs_data,
        "results": blogs_data,
        "data": blogs_data,
    }
    cache.set(cache_key, resp_data, timeout=60)
    return Response(resp_data, status=status.HTTP_200_OK)


@api_view(["GET"])
def get_public_blog_detail(request, slug):
    """
    Public REST API to fetch complete blog post by slug.
    Endpoint: GET /api/blogs/<slug>/
    """
    from AdminApp.models import BlogPost
    try:
        blog = BlogPost.objects.get(slug=slug, status="published", is_active=True)
        BlogPost.objects.filter(id=blog.id).update(total_reads=blog.total_reads + 1)
        blog.refresh_from_db()
    except BlogPost.DoesNotExist:
        return Response({
            "success": False,
            "message": f"Blog post with slug '{slug}' not found or not published."
        }, status=status.HTTP_404_NOT_FOUND)

    img_url = _resolve_blog_image_url(blog, request)
    abs_img_url = request.build_absolute_uri(img_url) if (img_url and request) else img_url

    payload = {
        "id": blog.id,
        "title": blog.title,
        "slug": blog.slug,
        "blog_code": blog.blog_code,
        **_serialize_blog_author_fields(blog, request),
        "category": blog.category_name,
        "excerpt": blog.excerpt,
        "content": blog.content,
        "image": img_url,
        "image_url": img_url,
        "cover_image": img_url,
        "coverImage": img_url,
        "featured_image": img_url,
        "featured_image_url": img_url,
        "absolute_image_url": abs_img_url,
        "newsletter_image": blog.newsletter_image.url if getattr(blog, "newsletter_image", None) else "",
        "newsletter_image_url": f"https://dev.surplusmarket.com{blog.newsletter_image.url}" if getattr(blog, "newsletter_image", None) and blog.newsletter_image else "",
        "read_time": blog.read_time,
        "total_reads": blog.total_reads,
        "seo": {
            "focus_keyphrase": getattr(blog, "focus_keyphrase", ""),
            "meta_title": blog.meta_title or blog.title,
            "meta_description": blog.meta_description or blog.excerpt,
            "meta_keywords": blog.meta_keywords or "",
            "canonical_url": getattr(blog, "canonical_url", ""),
            "robots_index": getattr(blog, "robots_index", "index") or "index",
            "robots_follow": getattr(blog, "robots_follow", "follow") or "follow",
            "robots_advanced": getattr(blog, "robots_advanced", ""),
            "og_title": getattr(blog, "og_title", "") or blog.meta_title or blog.title,
            "og_description": getattr(blog, "og_description", "") or blog.meta_description or blog.excerpt,
            "og_image": getattr(blog, "og_image", "") or abs_img_url,
            "twitter_title": getattr(blog, "twitter_title", "") or blog.meta_title or blog.title,
            "twitter_description": getattr(blog, "twitter_description", "") or blog.meta_description or blog.excerpt,
            "twitter_image": getattr(blog, "twitter_image", "") or abs_img_url,
            "schema_type": getattr(blog, "schema_type", "BlogPosting") or "BlogPosting",
            "structured_data": getattr(blog, "structured_data", ""),
        },
        "created_at": blog.created_at.isoformat(),
        "updated_at": blog.updated_at.isoformat(),
    }

    return Response({
        "success": True,
        "blog": payload,
        "data": payload,
        **payload,
    }, status=status.HTTP_200_OK)


@api_view(["GET"])
def get_public_blog_categories(request):
    """
    Public REST API to list distinct blog categories with post count.
    Endpoint: GET /api/blog-categories/
    Cached in-memory for 300 seconds.
    """
    from django.core.cache import cache
    cached = cache.get("api_pub_blog_categories_v1")
    if cached is not None:
        return Response(cached, status=status.HTTP_200_OK)

    from AdminApp.models import BlogPost
    from django.db.models import Count
    from django.utils.text import slugify

    cats = (
        BlogPost.objects.filter(status="published", is_active=True)
        .exclude(category_name="")
        .values("category_name")
        .annotate(total_blogs=Count("id"))
        .order_by("-total_blogs")
    )
    data = [
        {
            "id": idx + 1,
            "name": c["category_name"],
            "slug": slugify(c["category_name"]),
            "description": f"Articles related to {c['category_name']}",
            "total_blogs": c["total_blogs"],
        }
        for idx, c in enumerate(cats)
    ]
    cache.set("api_pub_blog_categories_v1", data, timeout=300)
    return Response(data, status=status.HTTP_200_OK)


# -------------------------------------------------------------
# Public Enquiry APIs for Frontend (Product & Lot Batch)
# -------------------------------------------------------------

from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.decorators import permission_classes

@api_view(["POST"])
@permission_classes([AllowAny])
def submit_seller_enquiry(request):
    """
    Public/Seller REST API for sellers to submit individual product enquiries.
    Endpoint: POST /api/enquiries/seller/
    Delegates directly to submit_product_request for uniform processing.
    """
    return submit_product_request(request)


@api_view(["POST"])
def submit_lot_enquiry(request):
    """
    Public REST API for sellers to submit bulk lot enquiries with spreadsheet upload.
    Endpoint: POST /api/enquiries/lots/
    Auto-generates BAT-XXXXX ID. Parses Excel/CSV to create LotProducts.
    """
    from AdminApp.models import Lot
    from AdminApp.serializers import LotSerializer
    import pandas as pd
    import io

    file_obj = (
        request.FILES.get("file")
        or request.FILES.get("lot_file")
        or request.FILES.get("excel_file")
        or request.FILES.get("manifest")
        or request.FILES.get("spreadsheet")
        or request.FILES.get("excel")
    )
    if not file_obj:
        return Response({"success": False, "message": "File is required."}, status=status.HTTP_400_BAD_REQUEST)

    raw_data = {}
    if isinstance(request.data, dict):
        raw_data = {k: v for k, v in request.data.items() if k not in ("file", "lot_file", "excel_file", "manifest", "spreadsheet", "excel", "manifest_items", "preview_items", "parsed_items", "lot_details", "products_list", "products")}

    products_list = []
    parse_result = None
    try:
        from lots.importer import parse_spreadsheet
        file_obj.seek(0)
        parse_result = parse_spreadsheet(file_obj)
        products_list = parse_result.get("all_items", [])
    except Exception as e:
        print(f"Error parsing lot file: {e}")

    raw_data["is_saved_to_db"] = False
    if parse_result:
        raw_data["parse_summary"] = parse_result.get("summary")
        raw_data["is_valid"] = parse_result.get("is_valid")
        raw_data["row_errors"] = parse_result.get("row_errors")
        raw_data["missing_mandatory_columns"] = parse_result.get("missing_mandatory_columns")

    raw_open_for_offers = request.data.get("open_for_offers") if "open_for_offers" in request.data else request.data.get("openForOffers")
    is_open_for_offers = False
    if raw_open_for_offers is not None:
        if isinstance(raw_open_for_offers, bool):
            is_open_for_offers = raw_open_for_offers
        elif isinstance(raw_open_for_offers, (int, float)):
            is_open_for_offers = bool(raw_open_for_offers)
        elif isinstance(raw_open_for_offers, str):
            is_open_for_offers = raw_open_for_offers.strip().lower() in ("true", "1", "yes", "t", "on")

    raw_sale_method = str(request.data.get("sale_method") or request.data.get("sales_method") or "").strip().lower()
    if is_open_for_offers:
        sale_method_val = ""
    elif raw_sale_method in ("negotiable", "negotiate", "offer", "make_offer"):
        sale_method_val = "negotiable"
    elif raw_sale_method in ("fixed", "fixed price", "fixed_price", "buy_now", "direct_sale"):
        sale_method_val = "fixed"
    elif raw_sale_method in ("auction", "bidding", "bid"):
        sale_method_val = "auction"
    elif raw_sale_method:
        sale_method_val = raw_sale_method
    else:
        sale_method_val = ""

    raw_data["open_for_offers"] = is_open_for_offers
    raw_data["sale_method"] = sale_method_val
    raw_data["sales_method"] = sale_method_val

    s_email = (
        (request.user.email if getattr(request, "user", None) and request.user.is_authenticated else None)
        or request.data.get("email")
        or request.data.get("user_email")
        or request.data.get("seller_email")
        or ""
    )
    if isinstance(s_email, (list, tuple)) and s_email:
        s_email = s_email[0]
    s_email = str(s_email or "").strip()

    vendor_obj = None
    if s_email:
        vendor_obj = VendorDetails.objects.filter(email__iexact=s_email).first()

    vendor_param = request.data.get("vendor_id") or request.data.get("user_id") or request.headers.get("X-Vendor-Id") or request.headers.get("Vendor-Id")
    if not vendor_obj and vendor_param:
        vendor_obj = _resolve_vendor_from_param(vendor_param)

    if not vendor_obj:
        return Response({
            "success": False,
            "error_code": "AUTHENTICATION_REQUIRED",
            "message": "You must be registered and logged in as a verified seller to submit a lot enquiry."
        }, status=status.HTTP_401_UNAUTHORIZED)

    if vendor_obj and not s_email:
        s_email = vendor_obj.email

    lot = Lot.objects.create(
        vendor=vendor_obj,
        file=file_obj,
        enquiry_status="pending",
        sale_method=sale_method_val,
        raw_data=raw_data
    )

    try:
        from AdminApp.services import create_vendor_notification
        create_vendor_notification(
            vendor=vendor_obj,
            title="Lot Manifest Uploaded",
            message=f"Batch '{lot.lot_number}' has been received and is pending admin review.",
            notification_type="LISTING",
            action_url="/profile"
        )
    except Exception as e:
        print(f"Error creating vendor lot notification: {e}")

    s_name = (vendor_obj.full_name or vendor_obj.company_name or vendor_obj.username) if vendor_obj else (request.data.get("name") or request.data.get("full_name") or "Valued Seller")

    # Send confirmation email to seller
    if s_email:
        try:
            from AdminApp.services import EmailService
            EmailService.send_lot_submitted_email(
                to_email=s_email,
                lot=lot,
                recipient_name=s_name
            )
        except Exception as e:
            print(f"Error sending seller lot submitted email: {e}")

    # Always notify admin via in-app alert and email
    try:
        from AdminApp.services import create_admin_notification, EmailService
        EmailService.notify_admin_lot_submitted(
            seller_info={
                "name": s_name,
                "email": s_email or "Unregistered / Guest"
            },
            lot=lot
        )
        create_admin_notification(
            title=f"New Lot Manifest Uploaded: {lot.lot_number}",
            message=f"Spreadsheet lot manifest '{lot.lot_number}' submitted by {s_name} ({len(products_list)} items).",
            notification_type="LISTING",
            action_url=f"/admin/enquiries/lots/{lot.id}/detail/"
        )
    except Exception as e:
        print(f"Error creating admin lot notification/emails: {e}")

    return Response({
        "success": True,
        "message": "Lot enquiry submitted successfully.",
        "enquiry": LotSerializer(lot).data,
        "batch_id": lot.lot_number,
        "created_at": lot.created_at.strftime("%Y-%m-%d %H:%M"),
        "products_extracted": len(products_list)
    }, status=status.HTTP_201_CREATED)



import json
import random
import uuid
import hashlib
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from django.views.decorators.csrf import csrf_exempt
from AdminApp.models import VendorDetails, VendorOTP
from .serializers import (
    SendRegistrationOTPSerializer,
    VerifyOTPSerializer,
    SendLoginOTPSerializer,
    CompleteProfileSerializer,
    PartnershipEnquirySerializer,
    SellerProductEnquirySerializer,
    LotBatchEnquirySerializer
)

import secrets

def generate_otp():
    return str(secrets.SystemRandom().randint(100000, 999999))

@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def send_registration_otp(request):
    try:
        close_old_connections()
        serializer = SendRegistrationOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
    
        data = serializer.validated_data
        email = data["email"].strip().lower()
    
        if VendorDetails.objects.filter(email=email).exists():
            return Response({"success": False, "message": "Email is already registered. Please login."}, status=status.HTTP_400_BAD_REQUEST)

        otp_code = generate_otp()
    
        VendorOTP.objects.create(
            email=email,
            otp=otp_code,
            registration_data=json.loads(json.dumps(data, default=str))
        )
    
        subject = "Surplus Market - Your Registration OTP Code"
        message = f"Hello,\n\nYour OTP for registration on Surplus Market is: {otp_code}.\n\nThis OTP is valid for 10 minutes. Please do not share this code with anyone.\n\nThank you,\nSurplus Market Team"
        try:
            html_message = render_to_string("emails/register_otp.html", {"otp_code": otp_code})
        except Exception:
            html_message = f"<h2>Surplus Market</h2><p>Your registration verification code: <strong>{otp_code}</strong></p>"
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'Surplus Market <noreply@surplusmarket.com>')

        try:
            send_mail(
                subject=subject,
                message=message,
                html_message=html_message,
                from_email=from_email,
                recipient_list=[email],
                fail_silently=False,
            )
            print(f"--- REGISTRATION OTP SENT/CREATED FOR {email}: {otp_code} ---")
        except Exception as e:
            return Response({"success": False, "message": f"Email sending failed: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    
        return Response({"success": True, "status": "otp_sent", "message": "OTP sent successfully."})
    except Exception as exc:
        print(f"send_registration_otp Exception: {exc}")
        return Response({"success": False, "message": f"Server error: {str(exc)}"}, status=status.HTTP_400_BAD_REQUEST)

@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def verify_registration_otp(request):
    serializer = VerifyOTPSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
    
    email = serializer.validated_data["email"].strip().lower()
    otp_code = serializer.validated_data["otp"]
    
    otp_record = VendorOTP.objects.filter(email=email, otp=otp_code, is_used=False).order_by("-created_at").first()
    
    if not otp_record or not otp_record.is_valid():
        return Response({"success": False, "message": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)
    
    # Create the VendorDetails
    reg_data = otp_record.registration_data
    if not reg_data:
        return Response({"success": False, "message": "Registration data not found."}, status=status.HTTP_400_BAD_REQUEST)
    
    username = email.split("@")[0] + "_" + str(secrets.SystemRandom().randint(1000, 9999))
    
    raw_comp = str(reg_data.get("company_name") or "").strip()
    raw_entity = str(reg_data.get("account_entity_type") or ("INDIVIDUAL" if not raw_comp else "COMPANY")).strip().upper()
    if raw_entity not in ("COMPANY", "INDIVIDUAL"):
        raw_entity = "COMPANY" if raw_comp else "INDIVIDUAL"
    if raw_entity == "INDIVIDUAL":
        raw_comp = ""

    vendor = VendorDetails.objects.create(
        username=username,
        full_name=reg_data.get("full_name") or "",
        email=email,
        mobile_number=reg_data.get("mobile_number") or "",
        country=reg_data.get("country") or "United Arab Emirates",
        account_entity_type=raw_entity,
        company_name=raw_comp,
        business_location=reg_data.get("business_location") or "",
        category_interested=reg_data.get("category_interested") or "",
        user_type=reg_data.get("user_type") or "BUYER",
        status=True
    )
    
    # Note: Registration notifications & emails (admin notification email, user welcome email)
    # are deferred until profile completion in complete_profile(), because full profile details
    # (country, company name, business location, categories interested, user type)
    # are mandatory in the frontend onboarding flow.
    
    # We do NOT mark the OTP as used here because the frontend will immediately 
    # use this same OTP to call /api/auth/login/verify-otp/ to generate the auth session.
    # The login verify endpoint will mark it as used.
    # otp_record.is_used = True
    # otp_record.vendor = vendor
    # otp_record.save()
    
    return Response({
        "success": True, 
        "status": "verified", 
        "message": "OTP verified successfully. Proceed to complete profile.",
        "vendor_id": vendor.vendor_id,
        "raw_vendor_id": vendor.id,
        "email": vendor.email,
        "username": vendor.username,
        "full_name": vendor.full_name,
        "account_entity_type": vendor.account_entity_type,
        "company_name": vendor.company_name,
        "user_type": vendor.user_type,
        "mobile_number": vendor.mobile_number,
        "country": getattr(vendor, "country", ""),
        "business_location": vendor.business_location,
    })


@csrf_exempt
@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def complete_profile(request):
    if request.method == "GET":
        email = (request.query_params.get("email") or request.query_params.get("user") or "").strip().lower()
        if not email:
            return Response({"success": False, "message": "Email parameter is required."}, status=status.HTTP_400_BAD_REQUEST)
        vendor = VendorDetails.objects.filter(email=email).first()
        if not vendor and email.upper().startswith("USR-"):
            clean_uid = email[4:].strip()
            if clean_uid.isdigit():
                vendor = VendorDetails.objects.filter(id=int(clean_uid)).first()
        if not vendor:
            return Response({"success": False, "message": "Account not found."}, status=status.HTTP_404_NOT_FOUND)
        prof_info = vendor.get_profile_completion_details()
        profile_data = {
            "vendor_id": vendor.vendor_id,
            "raw_vendor_id": vendor.id,
            "email": vendor.email,
            "username": vendor.username,
            "full_name": vendor.full_name,
            "account_entity_type": vendor.account_entity_type,
            "company_name": vendor.company_name,
            "user_type": vendor.user_type,
            "mobile_number": vendor.mobile_number,
            "country": getattr(vendor, "country", "") or "United Arab Emirates",
            "business_location": vendor.business_location or "",
            "business_address": vendor.business_address or "",
            "tax_registration_number": vendor.tax_registration_number or "",
            "business_type": vendor.business_type or "",
            "category_interested": vendor.category_interested_list,
            "profile_completion_percentage": prof_info["percentage"],
            "is_profile_complete": prof_info["is_complete"],
            "profile_completion": prof_info
        }
        return Response({
            "success": True, 
            "status": "profile_found", 
            "message": "Profile fetched successfully.",
            "data": profile_data,
            **profile_data
        })
    serializer = CompleteProfileSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
    
    data = serializer.validated_data
    email = data["email"].strip().lower()
    
    vendor = VendorDetails.objects.filter(email=email).first()
    if not vendor:
        return Response({"success": False, "message": "Account not found."}, status=status.HTTP_404_NOT_FOUND)
        
    if "full_name" in data and data["full_name"]:
        vendor.full_name = data["full_name"].strip()
    elif "full_name" in request.data and str(request.data["full_name"]).strip():
        vendor.full_name = str(request.data["full_name"]).strip()

    if "mobile_number" in data and data["mobile_number"]:
        vendor.mobile_number = data["mobile_number"].strip()
    elif "mobile_number" in request.data and str(request.data["mobile_number"]).strip():
        vendor.mobile_number = str(request.data["mobile_number"]).strip()

    if "user_type" in data:
        vendor.user_type = data["user_type"]

    country_val = str(
        data.get("country")
        or request.data.get("country")
        or request.data.get("countryName")
        or request.data.get("country_name")
        or ""
    ).strip()
    if country_val:
        vendor.country = country_val
    elif not getattr(vendor, "country", None):
        vendor.country = "United Arab Emirates"

    if "account_entity_type" in data:
        ent_val = str(data["account_entity_type"] or "COMPANY").strip().upper()
        vendor.account_entity_type = ent_val if ent_val in ("COMPANY", "INDIVIDUAL") else "COMPANY"
        vendor.company_name = "" if vendor.account_entity_type == "INDIVIDUAL" else str(data.get("company_name") or request.data.get("company_name") or "").strip()
    elif "company_name" in data or "company_name" in request.data:
        if str(getattr(vendor, "account_entity_type", "")).upper() == "INDIVIDUAL":
            vendor.company_name = ""
        else:
            vendor.company_name = str(data.get("company_name") or request.data.get("company_name") or "").strip()
        
    loc_val = str(
        data.get("business_location")
        or request.data.get("business_location")
        or request.data.get("businessLocation")
        or request.data.get("location")
        or ""
    ).strip()
    if loc_val:
        vendor.business_location = loc_val
    
    if "business_address" in data:
        vendor.business_address = data["business_address"]
    if "tax_registration_number" in data:
        vendor.tax_registration_number = data["tax_registration_number"]
    if "business_type" in data:
        vendor.business_type = data["business_type"]
    
    cat_inst = data.get("category_interested", [])
    if isinstance(cat_inst, str):
        val = cat_inst.strip()
        parsed = None
        if val.startswith("[") and val.endswith("]"):
            try:
                p = json.loads(val)
                if isinstance(p, list):
                    parsed = p
            except Exception:
                pass

        if parsed is None:
            # Check against known MainCategory names first so category names with commas
            # like 'Apparel, Footwear & Accessories' or 'Construction, Hardware & MRO' are NOT split!
            try:
                from AdminApp.models import MainCategory
                known_cats = list(MainCategory.objects.values_list("name", flat=True))
            except Exception:
                known_cats = []

            if not known_cats:
                known_cats = [
                    "Apparel, Footwear & Accessories",
                    "Automotive",
                    "Books, Stationery & Office Supplies",
                    "Construction, Hardware & MRO",
                    "Consumer Electronics",
                    "Electrical & Lighting",
                    "Electrical Parts",
                    "Electronics & ICT",
                    "Furniture & Interiors",
                    "General Mix Lots",
                    "Hospitality, Catering & Commercial Supplies",
                    "Household & Cleaning Items",
                    "Industrial Machinery & Equipment",
                    "Medical, Laboratory & Scientific Equipment",
                    "Oil & Gas Equipment & MRO",
                    "Packaging & Industrial Consumables",
                    "Renewable Energy & Environmental Equipment",
                    "Toys & Sports"
                ]

            known_cats.sort(key=len, reverse=True)
            matched = []
            remaining_str = val
            for kc in known_cats:
                pattern = re.compile(re.escape(kc), re.IGNORECASE)
                if pattern.search(remaining_str):
                    matched.append(kc)
                    remaining_str = pattern.sub("", remaining_str)

            if matched:
                leftovers = [c.strip() for c in re.split(r'[,;]+', remaining_str) if c.strip() and len(c.strip()) > 1]
                cat_inst = matched + leftovers
            else:
                cat_inst = [c.strip() for c in re.split(r'[,;]+', val) if c.strip()]
        else:
            cat_inst = parsed
    elif isinstance(cat_inst, list):
        cat_inst = [str(c).strip().strip("'\"[]") for c in cat_inst if str(c).strip().strip("'\"[]")]

    if not cat_inst or len(cat_inst) < 1:
        return Response({"success": False, "message": "Please select at least 1 interested category."}, status=status.HTTP_400_BAD_REQUEST)
    if len(cat_inst) > 3:
        return Response({"success": False, "message": "You can select a maximum of 3 interested categories."}, status=status.HTTP_400_BAD_REQUEST)
    vendor.category_interested = cat_inst
    
    vendor.save()

    # Trigger new user registration notifications & emails now that full profile details are submitted
    try:
        from AdminApp.models import VendorNotification, AdminNotification
        admin_notif_exists = AdminNotification.objects.filter(
            notification_type="USER_REGISTRATION",
            action_url__icontains=vendor.email
        ).exists()
        has_welcomed = VendorNotification.objects.filter(
            vendor=vendor,
            title="Welcome to Surplus Market!"
        ).exists()
        if not has_welcomed or not admin_notif_exists:
            from AdminApp.services import notify_new_user_registration
            notify_new_user_registration(vendor)
    except Exception as notif_err:
        logger.error(f"Error triggering registration notifications on profile completion for vendor {vendor.id}: {notif_err}")

    prof_info = vendor.get_profile_completion_details()
    activated_products_count = 0
    activated_lots_count = 0
    if prof_info["is_complete"]:
        from AdminApp.models import Product, Lot
        activated_products_count = Product.objects.filter(
            vendor=vendor,
            enquiry_status__iexact="APPROVED",
            is_active=False
        ).update(is_active=True)

        activated_lots_count = Lot.objects.filter(
            vendor=vendor,
            enquiry_status__iexact="approved",
            is_active=False
        ).update(is_active=True, active_status="active")

        total_activated = activated_products_count + activated_lots_count
        if total_activated > 0:
            try:
                from AdminApp.services import create_vendor_notification
                create_vendor_notification(
                    vendor=vendor,
                    title="Profile Completed - Listings Published!",
                    message=f"Congratulations! Your profile is 100% complete and {total_activated} approved listing(s) have now been published live to the marketplace.",
                    notification_type="LISTING",
                    action_url="/profile"
                )
            except Exception:
                pass

        try:
            from AdminApp.services import create_admin_notification
            create_admin_notification(
                title=f"User Profile Completed: {vendor.full_name or vendor.username}",
                message=f"{vendor.full_name or vendor.username} ({vendor.vendor_id}) completed 100% of profile details.",
                notification_type="USER_REGISTRATION",
                action_url=f"/admin/users/?q={vendor.email}",
                for_superadmins_only=False
            )
        except Exception:
            pass
    
    profile_data = {
        "vendor_id": vendor.vendor_id,
        "raw_vendor_id": vendor.id,
        "email": vendor.email,
        "username": vendor.username,
        "full_name": vendor.full_name,
        "account_entity_type": vendor.account_entity_type,
        "company_name": vendor.company_name,
        "user_type": vendor.user_type,
        "mobile_number": vendor.mobile_number,
        "country": getattr(vendor, "country", "") or "United Arab Emirates",
        "business_location": vendor.business_location or "",
        "business_address": vendor.business_address or "",
        "tax_registration_number": vendor.tax_registration_number or "",
        "business_type": vendor.business_type or "",
        "category_interested": vendor.category_interested_list,
        "profile_completion_percentage": prof_info["percentage"],
        "is_profile_complete": prof_info["is_complete"],
        "profile_completion": prof_info,
        "activated_products_count": activated_products_count
    }
    return Response({
        "success": True, 
        "status": "profile_completed", 
        "message": "Profile completed successfully.",
        "data": profile_data,
        **profile_data
    })


@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def send_login_otp(request):
    try:
        close_old_connections()
        serializer = SendLoginOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        
        email_or_user = serializer.validated_data["email"].strip()
        
        vendor = VendorDetails.objects.filter(email__iexact=email_or_user).first()
        if not vendor and email_or_user.upper().startswith("USR-"):
            clean_uid = email_or_user[4:].strip()
            if clean_uid.isdigit():
                vendor = VendorDetails.objects.filter(id=int(clean_uid)).first()
        if not vendor:
            vendor = VendorDetails.objects.filter(username__iexact=email_or_user).first()

        if not vendor:
            return Response({"success": False, "message": "No account found with this identifier."}, status=status.HTTP_404_NOT_FOUND)
            
        email = vendor.email
        otp_code = generate_otp()
        
        VendorOTP.objects.create(
            email=email,
            otp=otp_code,
            vendor=vendor
        )
        
        subject = "Surplus Market - Your Login Security Code"
        message = f"Hello,\n\nYour OTP to log in to Surplus Market is: {otp_code}.\n\nThis OTP is valid for 10 minutes. Please do not share this code with anyone.\n\nThank you,\nSurplus Market Team"
        try:
            html_message = render_to_string("emails/login_otp.html", {"otp_code": otp_code})
        except Exception:
            html_message = f"<h2>Surplus Market</h2><p>Your login security code: <strong>{otp_code}</strong></p>"
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'Surplus Market <noreply@surplusmarket.com>')

        try:
            send_mail(
                subject=subject,
                message=message,
                html_message=html_message,
                from_email=from_email,
                recipient_list=[email],
                fail_silently=True,
            )
            print(f"--- LOGIN OTP SENT/CREATED FOR {email}: {otp_code} ---")
        except Exception as e:
            print(f"FAILED TO DISPATCH LOGIN OTP EMAIL TO {email}: {e}")
        
        return Response({"success": True, "status": "otp_sent", "message": "OTP sent successfully."})
    except Exception as exc:
        print(f"send_login_otp Exception: {exc}")
        return Response({"success": False, "message": f"Server error: {str(exc)}"}, status=status.HTTP_400_BAD_REQUEST)

@api_view(["POST"])
@permission_classes([AllowAny])
def verify_login_otp(request):
    serializer = VerifyOTPSerializer(data=request.data)
    if not serializer.is_valid():
        return Response({"success": False, "errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
    
    email = serializer.validated_data["email"].strip().lower()
    otp_code = serializer.validated_data["otp"]
    
    otp_record = VendorOTP.objects.filter(email=email, otp=otp_code, is_used=False).order_by("-created_at").first()
    
    if not otp_record or not otp_record.is_valid():
        return Response({"success": False, "message": "Invalid or expired OTP."}, status=status.HTTP_400_BAD_REQUEST)
    
    vendor = VendorDetails.objects.filter(email=email).first()
    if not vendor:
        return Response({"success": False, "message": "Account not found."}, status=status.HTTP_404_NOT_FOUND)
        
    otp_record.is_used = True
    otp_record.save()
    
    return Response({
        "success": True,
        "status": "verified", 
        "message": "Login successful.",
        "vendor_id": vendor.vendor_id,
        "raw_vendor_id": vendor.id,
        "email": vendor.email,
        "username": vendor.username,
        "full_name": vendor.full_name,
        "account_entity_type": vendor.account_entity_type,
        "company_name": vendor.company_name,
        "user_type": vendor.user_type,
        "mobile_number": vendor.mobile_number,
        "country": getattr(vendor, "country", ""),
        "business_location": vendor.business_location,
        "business_address": vendor.business_address,
        "tax_registration_number": vendor.tax_registration_number,
        "business_type": vendor.business_type,
        "category_interested": vendor.category_interested_list
    })


@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def google_auth(request):
    """
    Verifies a Google OAuth id_token or access_token from NextAuth and signs in
    or registers the corresponding VendorDetails account.
    """
    import os
    import requests as http_requests

    close_old_connections()
    id_token = str(request.data.get("id_token") or "").strip()
    access_token = str(request.data.get("access_token") or "").strip()
    fallback_name = str(request.data.get("name") or "").strip()

    if not id_token and not access_token:
        return Response(
            {"success": False, "message": "Google authentication token is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    google_info = None
    try:
        if id_token:
            verify_resp = http_requests.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"id_token": id_token},
                timeout=8,
            )
            if verify_resp.status_code == 200:
                google_info = verify_resp.json()
                expected_client_id = str(os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
                if expected_client_id and str(google_info.get("aud") or "").strip() != expected_client_id:
                    return Response(
                        {"success": False, "message": "Google token audience mismatch."},
                        status=status.HTTP_401_UNAUTHORIZED,
                    )
        if not google_info and access_token:
            verify_resp = http_requests.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=8,
            )
            if verify_resp.status_code == 200:
                google_info = verify_resp.json()
    except Exception as exc:
        logger.error(f"[google_auth] Google token verification request failed: {exc}")
        return Response(
            {"success": False, "message": "Unable to verify Google credentials right now."},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    if not isinstance(google_info, dict) or not google_info.get("email"):
        return Response(
            {"success": False, "message": "Invalid or expired Google authentication token."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    email_verified = str(google_info.get("email_verified") or "").strip().lower()
    if email_verified not in ("true", "1"):
        return Response(
            {"success": False, "message": "Your Google account email is not verified."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = str(google_info["email"]).strip().lower()
    verified_name = str(google_info.get("name") or fallback_name or "").strip()

    vendor = VendorDetails.objects.filter(email__iexact=email).first()
    is_new_user = False

    if vendor:
        if not getattr(vendor, "status", True):
            return Response(
                {"success": False, "message": "Your account is currently inactive. Please contact support."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if verified_name and not (vendor.full_name or "").strip():
            vendor.full_name = verified_name
            vendor.save(update_fields=["full_name"])
    else:
        is_new_user = True
        base_username = re.sub(r"[^a-zA-Z0-9_]", "", email.split("@")[0])[:30] or "user"
        username = f"{base_username}_{secrets.SystemRandom().randint(1000, 9999)}"
        while VendorDetails.objects.filter(username=username).exists():
            username = f"{base_username}_{secrets.SystemRandom().randint(1000, 9999)}"

        vendor = VendorDetails.objects.create(
            username=username,
            full_name=verified_name,
            email=email,
            mobile_number="",
            country="",
            account_entity_type="INDIVIDUAL",
            company_name="",
            business_location="",
            category_interested=[],
            user_type="BUYER",
            status=True,
        )

    prof_info = vendor.get_profile_completion_details()
    return Response({
        "success": True,
        "status": "verified",
        "message": "Google authentication successful.",
        "is_new_user": is_new_user,
        "is_profile_complete": bool(prof_info.get("is_complete")),
        "vendor_id": vendor.vendor_id,
        "raw_vendor_id": vendor.id,
        "email": vendor.email,
        "username": vendor.username,
        "full_name": vendor.full_name,
        "account_entity_type": vendor.account_entity_type,
        "company_name": vendor.company_name,
        "user_type": vendor.user_type,
        "mobile_number": vendor.mobile_number,
        "country": getattr(vendor, "country", "") or "",
        "business_location": vendor.business_location,
        "business_address": vendor.business_address,
        "tax_registration_number": vendor.tax_registration_number,
        "business_type": vendor.business_type,
        "category_interested": vendor.category_interested_list,
    })


from .serializers import PartnershipEnquirySerializer, ContactUsEnquirySerializer
@api_view(["POST"])
@permission_classes([AllowAny])
def submit_partnership_enquiry(request):
    payload = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
    
    # Map frontend field names to model field names if provided
    if "phone" not in payload and "mobile_number" in payload:
        payload["phone"] = payload.get("mobile_number", "")
    if "location" in payload and "business_location" not in payload:
        payload["business_location"] = payload.pop("location")
    if "interest" in payload and "partnership_interest" not in payload:
        payload["partnership_interest"] = payload.pop("interest")
    if "message" in payload and "collaboration_details" not in payload:
        payload["collaboration_details"] = payload.pop("message")

    serializer = PartnershipEnquirySerializer(data=payload)
    if serializer.is_valid():
        enquiry = serializer.save()

        # In-app Admin Notification
        try:
            from AdminApp.services import create_admin_notification
            phone_text = f" | Tel: {enquiry.phone}" if enquiry.phone else ""
            create_admin_notification(
                title=f"New Partnership Proposal - {enquiry.name}",
                message=f"Received a partnership proposal ({enquiry.partnership_interest or 'Strategic Partnership'}) from {enquiry.name} ({enquiry.email}{phone_text}) in {enquiry.business_location or 'N/A'}.",
                notification_type="ENQUIRY",
                action_url="/admin/enquiries/partnership/"
            )
        except Exception as e:
            logger.error(f"[submit_partnership_enquiry] Admin notification error: {e}")

        # In-app Vendor Notification (if registered vendor)
        try:
            vendor_match = VendorDetails.objects.filter(email__iexact=enquiry.email).first()
            if vendor_match:
                from AdminApp.services import create_vendor_notification
                create_vendor_notification(
                    vendor=vendor_match,
                    title="Partnership Proposal Received",
                    message=f"Thank you for submitting your partnership proposal ({enquiry.partnership_interest or 'Strategic Partnership'}). Our team is reviewing it.",
                    notification_type="SYSTEM",
                    action_url="/profile"
                )
        except Exception as e:
            logger.error(f"[submit_partnership_enquiry] Vendor notification error: {e}")

        # Email Notifications (Admin Alert + Partner Confirmation)
        try:
            from AdminApp.services import EmailService
            EmailService.send_partnership_emails(enquiry)
        except Exception as e:
            logger.error(f"[submit_partnership_enquiry] Email dispatch error: {e}")

        return Response({
            "success": True, 
            "message": "Partnership enquiry submitted successfully. We will get back to you soon.",
            "data": serializer.data
        }, status=status.HTTP_201_CREATED)
    
    return Response({
        "success": False,
        "errors": serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(["POST"])
@permission_classes([AllowAny])
def submit_sourcing_enquiry(request):
    """
    Dedicated API endpoint for B2B Fast Sourcing Desk (/browse).
    Endpoint: POST /api/enquiries/sourcing/
    """
    from AdminApp.models import SourcingEnquiry, ContactUsEnquiry
    from AdminApp.services import create_admin_notification, EmailService

    data = request.data or {}
    full_name = (
        data.get("fullName")
        or data.get("full_name")
        or data.get("name", "").strip()
        or (data.get("email", "").split("@")[0] if "@" in data.get("email", "") else "Valued Buyer")
    )
    email = data.get("email", "").strip() or "sourcing-request@surplusmarket.com"
    phone = data.get("phone") or data.get("contactNo") or data.get("mobile", "") or ""
    item_name = (
        data.get("sourcingItem")
        or data.get("item_name")
        or data.get("lookingFor")
        or data.get("item")
        or data.get("subject", "").strip()
    )
    quantity = data.get("quantity", "1")
    target_price = data.get("targetPrice") or data.get("target_price", "") or ""
    notes = data.get("notes") or data.get("message", "") or ""
    search_query = data.get("searchQuery") or data.get("search_query") or "Browse Fast Sourcing"
    source_widget = data.get("source") or data.get("source_widget") or "BrowseSourcingDesk"

    if not item_name and not notes:
        return Response({
            "success": False,
            "message": "Please specify the item or specifications you need."
        }, status=status.HTTP_400_BAD_REQUEST)

    enq = SourcingEnquiry.objects.create(
        full_name=str(full_name)[:255],
        email=str(email),
        phone=str(phone or ""),
        item_name=str(item_name or "Custom Sourcing Request")[:255],
        quantity=str(quantity or "1")[:100],
        target_price=str(target_price or "")[:100],
        notes=str(notes or ""),
        search_query=str(search_query or "")[:255],
        raw_message=str(notes or ""),
        source_widget=str(source_widget)[:100],
        status="PENDING",
    )

    # Admin in-app notification & alert email strictly to contact@surplusmarket.com + Buyer confirmation
    try:
        create_admin_notification(
            title=f"New Sourcing Enquiry - {item_name}",
            message=f"Buyer {full_name} ({email}) requested sourcing for '{item_name}' (Qty: {quantity}).",
            notification_type="ENQUIRY",
            action_url="/admin/enquiries/sourcing/"
        )
        EmailService.send_sourcing_enquiry_emails(enq)
    except Exception as e:
        logger.error(f"[submit_sourcing_enquiry] Notification error: {e}")

    return Response({
        "success": True,
        "message": "Sourcing request submitted successfully! Our procurement desk will contact you with availability and options.",
        "enquiry_id": enq.id,
    }, status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([AllowAny])
def submit_assistance_enquiry(request):
    """
    Public API endpoint for /assistance page forms:
    - request-product: product_name, quantity, email, location, description/comment, attachments
    - report-issue: full_name, email, phone, description, attachments
    - suggest-feature: full_name, email, phone, description, attachments
    Endpoint: POST /api/enquiries/assistance/
    """
    import os
    import random
    import uuid
    from django.core.cache import cache
    from django.core.files.storage import default_storage
    from AdminApp.models import AssistanceEnquiry
    from AdminApp.services import create_admin_notification, EmailService

    data = request.data or {}
    req_type = str(
        data.get("request_type")
        or data.get("requestType")
        or data.get("tab")
        or "request-product"
    ).strip().lower()

    if req_type not in ("request-product", "report-issue", "suggest-feature"):
        return Response(
            {"success": False, "message": "Invalid assistance request type."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = str(data.get("email") or "").strip()
    if not email or "@" not in email:
        return Response(
            {"success": False, "message": "Please provide a valid email address."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    full_name = str(data.get("full_name") or data.get("fullName") or data.get("name") or "").strip()
    phone = str(data.get("phone") or data.get("contactNo") or data.get("mobile") or "").strip()
    product_name = str(data.get("product_name") or data.get("productName") or "").strip()
    quantity = str(data.get("quantity") or data.get("product_quantity") or data.get("productQuantity") or "").strip()
    location = str(data.get("location") or data.get("product_location") or data.get("productLocation") or "").strip()
    description = str(
        data.get("description")
        or data.get("comment")
        or data.get("message")
        or ""
    ).strip()

    if req_type == "request-product":
        if not product_name or not quantity or not location:
            return Response(
                {"success": False, "message": "Product name, quantity, email, and location are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
    else:
        if not full_name or not phone or not description:
            return Response(
                {"success": False, "message": "Full name, email, phone, and description are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

    prefix_map = {
        "request-product": "PRQ",
        "report-issue": "ISS",
        "suggest-feature": "FTR",
    }
    prefix = prefix_map[req_type]
    ticket_number = f"{prefix}-{random.randint(10000, 99999)}"
    while AssistanceEnquiry.objects.filter(ticket_number=ticket_number).exists():
        ticket_number = f"{prefix}-{random.randint(10000, 99999)}"

    uploaded_files = []
    for f_key in ("attachments", "files", "file"):
        uploaded_files.extend(request.FILES.getlist(f_key))

    saved_attachments = []
    for f_obj in uploaded_files:
        if getattr(f_obj, "size", 0) > 10 * 1024 * 1024:
            continue
        safe_name = os.path.basename(getattr(f_obj, "name", "attachment") or "attachment").replace(" ", "_")
        storage_path = default_storage.save(f"assistance/attachments/{uuid.uuid4().hex[:8]}_{safe_name}", f_obj)
        saved_attachments.append({
            "name": getattr(f_obj, "name", safe_name),
            "url": default_storage.url(storage_path),
            "size": getattr(f_obj, "size", 0),
        })

    enq = AssistanceEnquiry.objects.create(
        request_type=req_type,
        ticket_number=ticket_number,
        full_name=full_name[:255],
        email=email,
        phone=phone[:50],
        product_name=product_name[:255],
        quantity=quantity[:100],
        location=location[:255],
        description=description,
        attachments=saved_attachments,
        status="PENDING",
    )

    cache.delete("ctx_pending_counts_v7")

    try:
        type_label = enq.get_request_type_display()
        summary_subject = product_name if req_type == "request-product" else (full_name or email)
        create_admin_notification(
            title=f"New Assistance Request #{ticket_number} ({type_label})",
            message=f"{email} submitted '{summary_subject}' via the Assistance Desk.",
            notification_type="ENQUIRY",
            action_url="/admin/enquiries/assistance/",
        )
        EmailService.send_assistance_enquiry_emails(enq)
    except Exception as e:
        logger.error(f"[submit_assistance_enquiry] Notification error: {e}")

    return Response({
        "success": True,
        "ticket_id": enq.ticket_number,
        "enquiry_id": enq.id,
        "attachments": saved_attachments,
        "message": "Assistance request submitted successfully.",
    }, status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([AllowAny])
def submit_contact_us_enquiry(request):
    """
    Public API endpoint to submit a Contact Us / General Enquiry from the frontend.
    Accepts: fullName/full_name, email, phone/contactNo, enquiryType/enquiry_type, message
    """
    payload = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)

    # Normalize incoming field names to model field names
    if "fullName" in payload and "full_name" not in payload:
        payload["full_name"] = payload.get("fullName")
    elif "name" in payload and "full_name" not in payload:
        payload["full_name"] = payload.get("name")

    if "enquiryType" in payload and "enquiry_type" not in payload:
        payload["enquiry_type"] = payload.get("enquiryType")
    elif "type" in payload and "enquiry_type" not in payload:
        payload["enquiry_type"] = payload.get("type")

    if "contactNo" in payload and "phone" not in payload:
        payload["phone"] = payload.get("contactNo")
    elif "mobile" in payload and "phone" not in payload:
        payload["phone"] = payload.get("mobile")

    if not payload.get("phone"):
        payload["phone"] = (
            payload.get("contactNo")
            or payload.get("mobile")
            or payload.get("mobile_number")
            or payload.get("mobileNumber")
            or payload.get("phone_number")
            or payload.get("phoneNumber")
            or payload.get("contact_number")
            or payload.get("contactNumber")
            or (payload.get("metadata", {}).get("phone") if isinstance(payload.get("metadata"), dict) else None)
            or (payload.get("metadata", {}).get("mobile") if isinstance(payload.get("metadata"), dict) else None)
            or ""
        )

    serializer = ContactUsEnquirySerializer(data=payload)
    if serializer.is_valid():
        enquiry = serializer.save()

        # Check if this is a Fast Sourcing Desk inquiry or Regional Quote Request
        msg_str = str(payload.get("message", "") or "")
        enq_type_str = str(payload.get("enquiryType", "") or payload.get("enquiry_type", "") or "")
        meta = payload.get("metadata", {}) or {}
        
        is_regional = (
            "REGIONAL QUOTE" in enq_type_str.upper()
            or "REGIONAL B2B QUOTE" in msg_str.upper()
            or meta.get("source") == "RegionalHeroBanner"
            or "lookingFor" in meta
        )
        is_sourcing = (
            "SOURCING" in enq_type_str.upper()
            or "SOURCING" in msg_str.upper()
            or meta.get("source") == "BrowseSourcingDesk Widget"
            or "sourcingItem" in meta
        )

        if is_regional:
            try:
                from AdminApp.models import RegionalEnquiry

                country_match = re.search(r"Country:\s*([^\n\(\)]+)", msg_str)
                item_match = re.search(r"Item / Product:\s*(.*)", msg_str)
                qty_match = re.search(r"Quantity:\s*(.*)", msg_str)
                price_match = re.search(r"Target Price:\s*(.*)", msg_str)
                phone_match = re.search(r"(?:Mobile(?:\s*Number)?|Phone(?:\s*Number)?|Contact(?:\s*No)?):\s*([+\d\s\-().]{7,25})", msg_str, re.IGNORECASE)

                country = (
                    meta.get("country")
                    or (country_match.group(1).strip() if country_match else "")
                    or enq_type_str.replace("Regional Quote Request -", "").strip()
                    or "Saudi Arabia"
                )
                item_name = (
                    meta.get("lookingFor")
                    or meta.get("sourcingItem")
                    or (item_match.group(1).strip() if item_match else "")
                    or f"B2B Quote Request - {country}"
                )
                quantity = meta.get("quantity") or (qty_match.group(1).strip() if qty_match else "") or "1"
                target_price = meta.get("targetPrice") or (price_match.group(1).strip() if price_match else "") or ""
                phone = (
                    enquiry.phone
                    or payload.get("phone")
                    or payload.get("mobile")
                    or payload.get("mobile_number")
                    or payload.get("mobileNumber")
                    or payload.get("contactNo")
                    or payload.get("phoneNumber")
                    or payload.get("phone_number")
                    or meta.get("phone")
                    or meta.get("mobile")
                    or (phone_match.group(1).strip() if phone_match else "")
                    or ""
                )

                reg_enq = RegionalEnquiry.objects.create(
                    country=country[:100],
                    country_slug=country.lower().replace(" ", "-")[:100],
                    full_name=enquiry.full_name or enquiry.email.split("@")[0],
                    business_email=enquiry.email,
                    phone=str(phone or "")[:50],
                    item_name=item_name[:255],
                    quantity=str(quantity)[:100],
                    target_price=str(target_price)[:100],
                    raw_message=msg_str,
                    source_widget="RegionalHeroBanner",
                    status="PENDING",
                )
            except Exception as e:
                logger.error(f"[submit_contact_us_enquiry] RegionalEnquiry auto-mirror error: {e}")

        elif is_sourcing:
            try:
                from AdminApp.models import SourcingEnquiry

                item_match = re.search(r"(?:Sourcing Item / Product Specs|Item / Product):\s*(.*)", msg_str)
                qty_match = re.search(r"(?:Required Quantity|Quantity):\s*(.*)", msg_str)
                price_match = re.search(r"Target Price:\s*(.*)", msg_str)
                notes_match = re.search(r"Additional Specifications / Notes:\s*(.*)", msg_str)
                query_match = re.search(r"Search Query Context:\s*(.*)", msg_str)

                item_name = (
                    meta.get("sourcingItem")
                    or (item_match.group(1).strip() if item_match else "")
                    or payload.get("subject", "").replace("Fast Sourcing Inquiry:", "").strip()
                    or "Custom Sourcing Request"
                )
                quantity = meta.get("quantity") or (qty_match.group(1).strip() if qty_match else "") or "1"
                target_price = meta.get("targetPrice") or (price_match.group(1).strip() if price_match else "") or ""
                notes = notes_match.group(1).strip() if notes_match else msg_str
                search_query = meta.get("searchQuery") or (query_match.group(1).strip() if query_match else "") or ""

                src_enq = SourcingEnquiry.objects.create(
                    full_name=enquiry.full_name or enquiry.email.split("@")[0],
                    email=enquiry.email,
                    phone=enquiry.phone,
                    item_name=item_name[:255],
                    quantity=str(quantity)[:100],
                    target_price=str(target_price)[:100],
                    notes=notes,
                    search_query=search_query[:255],
                    raw_message=msg_str,
                    source_widget=meta.get("source") or "BrowseSourcingDesk",
                    status="PENDING",
                )
            except Exception as e:
                logger.error(f"[submit_contact_us_enquiry] SourcingEnquiry auto-mirror error: {e}")

        # In-app Admin Notification
        try:
            from AdminApp.services import create_admin_notification
            if is_regional:
                action_url = "/admin/enquiries/regional/"
                title_prefix = f"New Regional Quote [{country}]"
            elif is_sourcing:
                action_url = "/admin/enquiries/sourcing/"
                title_prefix = "New Sourcing Enquiry"
            else:
                action_url = "/admin/enquiries/contact-us/"
                title_prefix = "New Contact Enquiry"

            create_admin_notification(
                title=f"{title_prefix} - {enquiry.full_name}",
                message=f"Received a new {enquiry.enquiry_type or 'General'} inquiry from {enquiry.full_name} ({enquiry.email}).",
                notification_type="ENQUIRY",
                action_url=action_url
            )
        except Exception as e:
            logger.error(f"[submit_contact_us_enquiry] Notification error: {e}")
        except Exception as e:
            logger.error(f"[submit_contact_us_enquiry] Admin notification error: {e}")

        # In-app Vendor Notification (if registered vendor)
        try:
            vendor_match = VendorDetails.objects.filter(email__iexact=enquiry.email).first()
            if vendor_match:
                from AdminApp.services import create_vendor_notification
                create_vendor_notification(
                    vendor=vendor_match,
                    title="Enquiry Received",
                    message=f"Thank you for contacting us regarding {enquiry.enquiry_type or 'General Inquiry'}. Our support team will review your message shortly.",
                    notification_type="SYSTEM",
                    action_url="/profile"
                )
        except Exception as e:
            logger.error(f"[submit_contact_us_enquiry] Vendor notification error: {e}")

        # Email Notifications (Admin Alert + User Confirmation)
        try:
            from AdminApp.services import EmailService
            if is_regional and locals().get("reg_enq"):
                EmailService.send_regional_enquiry_emails(reg_enq)
            elif is_sourcing and locals().get("src_enq"):
                EmailService.send_sourcing_enquiry_emails(src_enq)
            else:
                EmailService.send_contact_us_emails(enquiry)
                is_nl = "newsletter" in (enquiry.enquiry_type or "").lower() or "newsletter" in (enquiry.message or "").lower()
                if is_nl:
                    EmailService.dispatch_newsletter_to_subscriber(enquiry)
        except Exception as e:
            logger.error(f"[submit_contact_us_enquiry] Email dispatch error: {e}")

        return Response({
            "success": True,
            "message": "Contact enquiry submitted successfully. Thank you for reaching out!",
            "data": {
                "id": enquiry.id,
                "fullName": enquiry.full_name,
                "email": enquiry.email,
                "phone": enquiry.phone,
                "enquiryType": enquiry.enquiry_type,
                "message": enquiry.message,
                "createdAt": enquiry.created_at.isoformat() if enquiry.created_at else None
            }
        }, status=status.HTTP_201_CREATED)

    return Response({
        "success": False,
        "errors": serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(["POST"])
@permission_classes([AllowAny])
def submit_regional_enquiry(request):
    """
    Dedicated API endpoint for Regional B2B Quote Requests (/saudi, /uae, /qatar, /india, etc.).
    Endpoint: POST /api/enquiries/regional/
    """
    from AdminApp.models import RegionalEnquiry, ContactUsEnquiry
    from AdminApp.services import create_admin_notification, EmailService

    data = request.data or {}
    country = data.get("country") or data.get("countryName") or "Saudi Arabia"
    country_slug = data.get("countrySlug") or data.get("country_slug") or country.lower().replace(" ", "-")
    business_email = data.get("email") or data.get("businessEmail", "").strip() or "regional-quote@surplusmarket.com"
    full_name = (
        data.get("fullName")
        or data.get("name", "").strip()
        or (business_email.split("@")[0] if "@" in business_email else f"{country} Buyer")
    )
    phone = (
        data.get("phone")
        or data.get("mobile")
        or data.get("mobile_number")
        or data.get("mobileNumber")
        or data.get("contactNo")
        or data.get("contact_number")
        or data.get("contactNumber")
        or data.get("phone_number")
        or data.get("phoneNumber")
        or data.get("contact")
        or ""
    )
    if not phone and isinstance(data.get("metadata"), dict):
        meta = data.get("metadata")
        phone = (
            meta.get("phone")
            or meta.get("mobile")
            or meta.get("mobile_number")
            or meta.get("mobileNumber")
            or meta.get("contactNo")
            or ""
        )
    if not phone:
        msg_candidate = str(data.get("rawMessage") or data.get("message") or data.get("notes") or "")
        phone_match = re.search(r"(?:Mobile(?:\s*Number)?|Phone(?:\s*Number)?|Contact(?:\s*No)?):\s*([+\d\s\-().]{7,25})", msg_candidate, re.IGNORECASE)
        if phone_match:
            phone = phone_match.group(1).strip()

    phone = str(phone or "").strip()

    item_name = (
        data.get("lookingFor")
        or data.get("sourcingItem")
        or data.get("item_name")
        or data.get("item")
        or data.get("subject", "").strip()
    )
    quantity = data.get("quantity", "1")
    target_price = data.get("targetPrice") or data.get("target_price", "") or ""
    currency = data.get("currency", "USD")
    notes = data.get("notes") or data.get("message", "") or ""
    raw_message = data.get("rawMessage") or data.get("message", "") or ""
    source_widget = data.get("source") or data.get("source_widget") or "RegionalHeroBanner"

    if not item_name and not notes:
        return Response({
            "success": False,
            "message": "Please specify the item or specifications you need."
        }, status=status.HTTP_400_BAD_REQUEST)

    if not raw_message:
        raw_message = f"Country: {country}\nItem: {item_name}\nQty: {quantity}\nTarget: {target_price}"
        if phone:
            raw_message += f"\nMobile: {phone}"
    elif phone and "Mobile" not in str(raw_message) and "Phone" not in str(raw_message):
        raw_message = str(raw_message) + f"\nMobile / WhatsApp: {phone}"

    enq = RegionalEnquiry.objects.create(
        country=str(country)[:100],
        country_slug=str(country_slug)[:100],
        full_name=str(full_name)[:255],
        business_email=str(business_email),
        phone=str(phone or "")[:50],
        item_name=str(item_name or f"B2B Quote Request - {country}")[:255],
        quantity=str(quantity or "1")[:100],
        target_price=str(target_price or "")[:100],
        currency=str(currency or "USD")[:10],
        notes=str(notes or ""),
        raw_message=str(raw_message),
        source_widget=str(source_widget)[:100],
        status="PENDING",
    )

    # Admin in-app notification & alert email strictly to contact@surplusmarket.com + Buyer confirmation
    try:
        phone_info = f", Mobile: {phone}" if phone else ""
        create_admin_notification(
            title=f"New Regional Quote [{country}] - {item_name}",
            message=f"Buyer {full_name} ({business_email}{phone_info}) submitted a quote request in {country} for '{item_name}' (Qty: {quantity}).",
            notification_type="ENQUIRY",
            action_url="/admin/enquiries/regional/"
        )
        EmailService.send_regional_enquiry_emails(enq)
    except Exception as e:
        logger.error(f"[submit_regional_enquiry] Notification error: {e}")

    return Response({
        "success": True,
        "message": f"Your quote request for {country} has been received. Our regional desk will respond shortly.",
        "enquiry_id": enq.id,
    }, status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([AllowAny])
def subscribe_newsletter(request):
    """
    Public API endpoint to subscribe an email address to the Surplus Market Newsletter.
    Endpoint: POST /api/newsletter/subscribe/
    """
    from AdminApp.models import ContactUsEnquiry, NewsletterDispatchLog

    email = str(request.data.get("email") or "").strip().lower()
    source = str(request.data.get("source") or "Footer Newsletter").strip()

    if not email or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return Response({
            "success": False,
            "message": "Please enter a valid email address."
        }, status=status.HTTP_400_BAD_REQUEST)

    existing = ContactUsEnquiry.objects.filter(
        email__iexact=email,
        enquiry_type__iexact="Newsletter Subscription"
    ).first()

    if existing:
        if existing.is_blocked or (existing.status or "").upper() == "BLOCKED":
            existing.is_blocked = False
            existing.status = "CONTACTED"
            existing.message = f"Re-subscribed to Surplus Market Newsletter via {source}."
            existing.save(update_fields=["is_blocked", "status", "message", "updated_at"])
            return Response({
                "success": True,
                "resubscribed": True,
                "message": "Welcome back! You have been re-subscribed to the Surplus Market newsletter."
            }, status=status.HTTP_200_OK)
        return Response({
            "success": True,
            "already_subscribed": True,
            "message": "You are already subscribed to the Surplus Market newsletter!"
        }, status=status.HTTP_200_OK)

    # Clear any orphaned dispatch logs left behind from an earlier removed subscription
    NewsletterDispatchLog.objects.filter(
        email__iexact=email,
        subscriber__isnull=True,
    ).delete()

    enquiry = ContactUsEnquiry.objects.create(
        full_name=email.split("@")[0].replace(".", " ").title() or "Newsletter Subscriber",
        email=email,
        phone="",
        enquiry_type="Newsletter Subscription",
        message=f"Subscribed to Surplus Market Newsletter via {source}."
    )

    try:
        from AdminApp.services import create_admin_notification
        create_admin_notification(
            title=f"New Newsletter Subscriber - {email}",
            message=f"{email} subscribed to the Surplus Market Newsletter ({source}).",
            notification_type="ENQUIRY",
            action_url="/admin/enquiries/newsletter/"
        )
    except Exception as e:
        logger.error(f"[subscribe_newsletter] Admin notification error: {e}")

    try:
        from AdminApp.services import EmailService
        EmailService.send_contact_us_emails(enquiry)
    except Exception as e:
        logger.error(f"[subscribe_newsletter] Email dispatch error: {e}")

    try:
        from AdminApp.services import EmailService
        EmailService.dispatch_newsletter_to_subscriber(enquiry)
    except Exception as e:
        logger.error(f"[subscribe_newsletter] Surplus Insider newsletter dispatch error: {e}")

    return Response({
        "success": True,
        "message": "Successfully subscribed to the Surplus Market newsletter!",
        "data": {
            "id": enquiry.id,
            "email": enquiry.email,
            "createdAt": enquiry.created_at.isoformat() if enquiry.created_at else None
        }
    }, status=status.HTTP_201_CREATED)


@csrf_exempt
@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def unsubscribe_newsletter(request):
    """
    Public endpoint to unsubscribe an email address from The Surplus Insider newsletter.
    Supports:
      - Signed 1-click links: GET/POST /api/newsletter/unsubscribe/?token=<signed_email>
      - Direct email param/body: POST /api/newsletter/unsubscribe/ {"email": "..."} or form submission
    Marks matching newsletter ContactUsEnquiry rows as is_blocked=True, status='BLOCKED'.
    Returns JSON for API clients or a branded HTML confirmation page for browser clicks.
    """
    import html as html_lib
    from django.core.cache import cache
    from django.core.signing import Signer, BadSignature
    from django.db.models import Q
    from django.http import HttpResponse
    from AdminApp.models import ContactUsEnquiry

    accept_hdr = str(request.headers.get("Accept") or "").lower()
    wants_json = (
        request.GET.get("format") == "json"
        or ("application/json" in accept_hdr and "text/html" not in accept_hdr)
        or (request.method == "POST" and "application/json" in str(request.content_type or "").lower())
    )

    action = (
        request.GET.get("action")
        or (request.data.get("action") if hasattr(request, "data") and isinstance(request.data, dict) else "")
        or request.POST.get("action")
        or "unsubscribe"
    ).strip().lower()

    raw_token = (
        request.GET.get("token")
        or (request.data.get("token") if hasattr(request, "data") and isinstance(request.data, dict) else "")
        or request.POST.get("token")
        or ""
    ).strip()

    raw_email = (
        request.GET.get("email")
        or (request.data.get("email") if hasattr(request, "data") and isinstance(request.data, dict) else "")
        or request.POST.get("email")
        or ""
    ).strip().lower()

    target_email = ""
    invalid_token = False
    if raw_token:
        try:
            target_email = Signer(salt="newsletter-unsubscribe-v1").unsign(raw_token).strip().lower()
        except BadSignature:
            invalid_token = True
    elif raw_email and re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_email):
        target_email = raw_email

    def _render_html(title, heading, body_html, badge_text="NEWSLETTER PREFERENCES", badge_color="#0a5c48", status_code=200):
        page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html_lib.escape(title)} · Surplus Market</title>
<style>
  body {{ margin:0; padding:24px; background:#f0f2f5; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif; color:#0b1a2b; display:flex; align-items:center; justify-content:center; min-height:100vh; box-sizing:border-box; }}
  .card {{ max-width:480px; width:100%; background:#fff; border-radius:16px; box-shadow:0 12px 32px rgba(11,26,43,0.1); overflow:hidden; }}
  .hdr {{ background:#062d23; padding:26px 28px; display:flex; align-items:center; justify-content:space-between; }}
  .logo-box {{ background:#fff; border-radius:8px; padding:7px 12px; display:inline-block; }}
  .logo-box img {{ display:block; height:26px; width:auto; }}
  .bdy {{ padding:30px 28px; text-align:center; }}
  .pill {{ display:inline-block; background:#e8f5f1; color:{badge_color}; font-size:11px; font-weight:700; letter-spacing:0.7px; padding:5px 12px; border-radius:999px; margin-bottom:14px; }}
  h1 {{ margin:0 0 12px; font-size:22px; line-height:1.3; color:#0b1a2b; }}
  p {{ margin:0 0 18px; font-size:14px; line-height:1.6; color:#475569; }}
  .btn {{ display:inline-block; padding:11px 22px; border-radius:8px; font-size:13px; font-weight:600; text-decoration:none; border:none; cursor:pointer; }}
  .btn-primary {{ background:#0a5c48; color:#fff; }}
  .btn-outline {{ background:#fff; color:#0a5c48; border:1px solid #0a5c48; margin-left:8px; }}
  input[type=email] {{ width:100%; box-sizing:border-box; padding:11px 14px; border:1px solid #cbd5e1; border-radius:8px; font-size:14px; margin-bottom:12px; }}
  .ftr {{ padding:16px 28px; background:#f8fafc; border-top:1px solid #e2e8f0; text-align:center; font-size:12px; color:#64748b; }}
</style>
</head>
<body>
  <div class="card">
    <div class="hdr">
      <div style="color:#a7f3d0; font-size:13px; font-weight:800; letter-spacing:0.4px;">Surplus Market Bites</div>
      <div class="logo-box"><img src="https://dev.surplusmarket.com/static/images/surplus_main_logo.png" alt="Surplus Market"></div>
    </div>
    <div class="bdy">
      <div class="pill">{html_lib.escape(badge_text)}</div>
      <h1>{html_lib.escape(heading)}</h1>
      {body_html}
    </div>
    <div class="ftr">&copy; Surplus Market &middot; Where inventory meets opportunity.</div>
  </div>
</body>
</html>"""
        return HttpResponse(page, content_type="text/html; charset=utf-8", status=status_code)

    if invalid_token:
        if wants_json:
            return Response({"success": False, "message": "Invalid unsubscribe link."}, status=status.HTTP_400_BAD_REQUEST)
        return _render_html(
            "Invalid Link",
            "Invalid Unsubscribe Link",
            '<p>This unsubscribe link appears to be invalid or corrupted. Enter your email below to unsubscribe manually.</p>'
            '<form method="POST"><input type="email" name="email" placeholder="you@company.com" required>'
            '<button type="submit" class="btn btn-primary">Unsubscribe</button></form>',
            badge_text="INVALID LINK",
            badge_color="#b91c1c",
            status_code=400,
        )

    if not target_email:
        if wants_json:
            return Response({"success": False, "message": "Valid email or unsubscribe token is required."}, status=status.HTTP_400_BAD_REQUEST)
        return _render_html(
            "Unsubscribe",
            "Unsubscribe from Surplus Market Bites",
            '<p>Enter the email address you would like to remove from our monthly newsletter.</p>'
            '<form method="POST"><input type="email" name="email" placeholder="you@company.com" required>'
            '<button type="submit" class="btn btn-primary">Unsubscribe</button></form>',
        )

    sub_qs = ContactUsEnquiry.objects.filter(email__iexact=target_email).filter(
        Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
    )

    if action == "resubscribe":
        updated = sub_qs.update(is_blocked=False, status="CONTACTED")
        if updated == 0:
            ContactUsEnquiry.objects.create(
                full_name=target_email.split("@")[0].replace(".", " ").title() or "Newsletter Subscriber",
                email=target_email,
                phone="",
                enquiry_type="Newsletter Subscription",
                message="Re-subscribed via newsletter preferences page.",
                status="CONTACTED",
                is_blocked=False,
            )
        cache.delete("ctx_pending_counts_v7")
        if wants_json:
            return Response({
                "success": True,
                "resubscribed": True,
                "email": target_email,
                "message": "You have been re-subscribed to the Surplus Market Bites newsletter.",
            }, status=status.HTTP_200_OK)
        safe_email = html_lib.escape(target_email)
        return _render_html(
            "Re-subscribed",
            "You're back on the list!",
            f'<p><strong>{safe_email}</strong> has been re-subscribed to Surplus Market Bites.</p>'
            '<a href="https://surplusmarket.com" class="btn btn-primary">Visit Surplus Market</a>',
            badge_text="SUBSCRIPTION ACTIVE",
        )

    # Unsubscribe: mark all newsletter subscriptions for this email as BLOCKED so future batches skip them
    updated_count = sub_qs.update(is_blocked=True, status="BLOCKED")
    cache.delete("ctx_pending_counts_v7")

    if wants_json:
        return Response({
            "success": True,
            "unsubscribed": True,
            "email": target_email,
            "updated_count": updated_count,
            "message": "You have been unsubscribed from the Surplus Market Bites newsletter.",
        }, status=status.HTTP_200_OK)

    safe_email = html_lib.escape(target_email)
    resub_token = Signer(salt="newsletter-unsubscribe-v1").sign(target_email)
    from urllib.parse import quote as _url_quote
    resub_url = f"/api/newsletter/unsubscribe/?action=resubscribe&token={_url_quote(resub_token, safe='')}"
    return _render_html(
        "Unsubscribed",
        "You have been unsubscribed",
        f'<p><strong>{safe_email}</strong> has been removed from the Surplus Market Bites newsletter and will no longer receive newsletter emails.</p>'
        f'<div><a href="https://surplusmarket.com" class="btn btn-primary">Visit Surplus Market</a>'
        f'<a href="{resub_url}" class="btn btn-outline">Re-subscribe</a></div>',
        badge_text="UNSUBSCRIBED",
    )


@api_view(["POST", "GET"])
@permission_classes([AllowAny])
def submit_rfq_enquiry(request):
    """
    Public REST API endpoint to submit a Buyer Request For Quotation (RFQ) from the frontend cart.
    Endpoint: POST /api/enquiries/rfq/
    """
    from AdminApp.models import RfqEnquiry, RfqEnquiryItem, VendorDetails, Product, Lot
    from AdminApp.services import create_admin_notification, create_vendor_notification
    from .serializers import RfqEnquirySerializer
    from django.db import transaction
    from django.db.models import Q
    from decimal import Decimal, InvalidOperation

    if request.method == "GET":
        ref = request.GET.get("reference", "").strip()
        if ref:
            rfq = RfqEnquiry.objects.prefetch_related("items", "items__lot", "items__product").filter(reference__iexact=ref).first()
            if not rfq:
                return Response({"success": False, "message": f"RFQ '{ref}' not found."}, status=status.HTTP_404_NOT_FOUND)
            return Response({"success": True, "data": RfqEnquirySerializer(rfq).data}, status=status.HTTP_200_OK)

        email = (request.GET.get("email") or "").strip().lower()
        vendor_param = request.GET.get("vendor_id") or request.GET.get("vendor") or request.GET.get("user_id")
        if email or vendor_param:
            qs = RfqEnquiry.objects.prefetch_related("items", "items__lot", "items__product").all().order_by("-created_at")
            q_filter = Q()
            if email:
                q_filter |= Q(email__iexact=email)
            if vendor_param:
                vendor_obj = _resolve_vendor_from_param(vendor_param)
                if vendor_obj:
                    q_filter |= Q(buyer=vendor_obj)
            qs = qs.filter(q_filter)
            return Response({"success": True, "data": RfqEnquirySerializer(qs, many=True).data}, status=status.HTTP_200_OK)

        return Response({"success": True, "message": "RFQ endpoint is active. Use POST to submit requests."}, status=status.HTTP_200_OK)

    payload = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)

    contact_person = (payload.get("contact_person") or payload.get("contactPerson") or payload.get("fullName") or payload.get("name") or "").strip()
    company_name = (payload.get("company_name") or payload.get("companyName") or "").strip()
    email = (payload.get("email") or "").strip().lower()

    if not email:
        return Response({"success": False, "message": "Email address is required."}, status=status.HTTP_400_BAD_REQUEST)

    user_info = {}
    for ukey in ("user_information", "user_info", "userInfo", "user_data", "userData", "buyer_info"):
        if ukey in payload and payload[ukey]:
            uval = payload[ukey]
            if isinstance(uval, str):
                try:
                    uval = json.loads(uval)
                except Exception:
                    uval = {}
            if isinstance(uval, dict):
                user_info = uval
                break

    phone = str(payload.get("phone") or payload.get("contactNo") or payload.get("mobile") or user_info.get("phone") or user_info.get("mobile") or "").strip()
    explicit_country = str(
        payload.get("destination_country")
        or payload.get("destinationCountry")
        or payload.get("country")
        or payload.get("country_name")
        or payload.get("countryName")
        or payload.get("buyer_country")
        or user_info.get("destination_country")
        or user_info.get("country")
        or user_info.get("country_name")
        or ""
    ).strip()
    country = explicit_country

    dest_location_explicit = str(
        payload.get("destination_location")
        or payload.get("destinationLocation")
        or payload.get("delivery_city")
        or payload.get("deliveryCity")
        or payload.get("destination")
        or payload.get("location")
        or payload.get("city")
        or ""
    ).strip()

    business_location = str(
        payload.get("business_location")
        or payload.get("businessLocation")
        or payload.get("location")
        or payload.get("city")
        or payload.get("business_address")
        or payload.get("address")
        or user_info.get("business_location")
        or user_info.get("location")
        or user_info.get("city")
        or ""
    ).strip()

    destination_port = str(
        payload.get("destination_port")
        or payload.get("destinationPort")
        or payload.get("delivery_city")
        or payload.get("deliveryCity")
        or payload.get("destination")
        or payload.get("destination_location")
        or payload.get("destinationLocation")
        or payload.get("port")
        or ""
    ).strip()
    if not destination_port:
        if dest_location_explicit and explicit_country and explicit_country.lower() not in dest_location_explicit.lower():
            destination_port = f"{dest_location_explicit}, {explicit_country}"
        elif dest_location_explicit:
            destination_port = dest_location_explicit
        elif explicit_country:
            destination_port = explicit_country
    incoterm = str(payload.get("incoterm") or "EXW").strip().upper()
    payment_method = str(payload.get("payment_method") or payload.get("paymentMethod") or "").strip()
    additional_notes = str(payload.get("additional_notes") or payload.get("additionalNotes") or payload.get("notes") or "").strip()
    currency = str(payload.get("currency") or "USD").strip().upper()

    ref = str(payload.get("reference") or "").strip()
    current_year = timezone.now().year
    if not ref or not ref.upper().startswith("RFQ-"):
        ref = f"RFQ-{current_year}-{random.randint(100000, 999999)}"

    while RfqEnquiry.objects.filter(reference=ref).exists():
        ref = f"RFQ-{current_year}-{random.randint(100000, 999999)}"

    try:
        raw_units = payload.get("total_units") or payload.get("totalUnits") or 0
        total_units = int(raw_units)
    except (ValueError, TypeError):
        total_units = 0

    try:
        raw_val = payload.get("estimated_value") or payload.get("estimatedValue") or 0
        estimated_value = Decimal(str(raw_val))
    except (InvalidOperation, ValueError, TypeError):
        estimated_value = Decimal("0.00")

    buyer_vendor = None
    buyer_param = payload.get("vendor_id") or payload.get("user_id") or request.headers.get("X-Vendor-Id")
    if buyer_param:
        buyer_vendor = _resolve_vendor_from_param(buyer_param)
    if not buyer_vendor:
        buyer_vendor = VendorDetails.objects.filter(email__iexact=email).first()

    if not buyer_vendor:
        return Response(
            {
                "success": False,
                "message": "Authentication required. You must be logged in as a registered buyer to submit an RFQ.",
            },
            status=status.HTTP_401_UNAUTHORIZED,
        )

    if not contact_person:
        if buyer_vendor and buyer_vendor.full_name:
            contact_person = buyer_vendor.full_name.strip()
        elif company_name and company_name.lower() not in ["individual", "individual buyer", "n/a", "none"]:
            contact_person = company_name
        else:
            contact_person = email.split("@")[0]

    # Clean company_name: avoid personal name or placeholder being recorded as company
    if company_name.lower() in [contact_person.lower(), "individual", "individual buyer", "n/a", "none"]:
        company_name = ""

    # Check buyer_vendor profile if company_name was not provided
    if not company_name and buyer_vendor and getattr(buyer_vendor, "company_name", None):
        saved_comp = buyer_vendor.company_name.strip()
        if saved_comp.lower() not in [contact_person.lower(), "individual", "individual buyer", "n/a", "none"]:
            company_name = saved_comp

    if not country and buyer_vendor and getattr(buyer_vendor, "country", None):
        country = buyer_vendor.country
    if not business_location and buyer_vendor and getattr(buyer_vendor, "business_location", None):
        business_location = buyer_vendor.business_location
    if not destination_port:
        if business_location and country and country.lower() not in business_location.lower() and not explicit_country:
            destination_port = f"{business_location}, {country}"
        elif business_location and (not country or country.lower() in business_location.lower()):
            destination_port = business_location
        elif country:
            destination_port = country
        elif business_location:
            destination_port = business_location

    raw_items = payload.get("items") or []
    if isinstance(raw_items, str):
        try:
            raw_items = json.loads(raw_items)
        except Exception:
            raw_items = []

    resolved_items = []
    calc_units = 0
    calc_val = Decimal("0.00")
    has_lot_items = False

    for it in raw_items:
        if not isinstance(it, dict):
            continue
        item_title = str(it.get("title") or it.get("product_name") or it.get("name") or "Quotation Item").strip()
        item_sku = str(it.get("sku") or it.get("model_no") or "").strip()
        item_cat = str(it.get("category") or "").strip()
        raw_type = str(it.get("type") or it.get("item_type") or it.get("itemType") or "").strip().lower()

        lot_id_raw = (
            it.get("lotId")
            or it.get("lot_id")
            or it.get("lotNumber")
            or it.get("lot_number")
            or it.get("batch_id")
            or it.get("batchId")
        )
        explicit_prod_id = it.get("productId") or it.get("product_id")
        generic_id_raw = it.get("id")
        prod_id_raw = explicit_prod_id or generic_id_raw

        sku_upper = item_sku.upper()
        prod_raw_upper = str(prod_id_raw or "").strip().upper()
        lot_raw_upper = str(lot_id_raw or "").strip().upper()

        is_lot_item = (
            raw_type in ("lot", "lots", "batch")
            or (lot_id_raw is not None and str(lot_id_raw).strip() != "" and not explicit_prod_id)
            or sku_upper.startswith("LOT-")
            or sku_upper.startswith("BAT-")
            or prod_raw_upper.startswith("LOT-")
            or prod_raw_upper.startswith("BAT-")
            or lot_raw_upper.startswith("LOT-")
            or lot_raw_upper.startswith("BAT-")
        )
        item_type = "lot" if is_lot_item else "product"

        try:
            qty = int(it.get("quantity") or 1)
        except (ValueError, TypeError):
            qty = 1

        try:
            u_price = Decimal(str(it.get("unit_price") or it.get("unitPrice") or it.get("price") or 0))
        except (InvalidOperation, ValueError, TypeError):
            u_price = Decimal("0.00")

        t_price = None
        raw_target = (
            it.get("target_price")
            or it.get("targetPrice")
            or it.get("offer_amount")
            or it.get("offerAmount")
            or it.get("lot_offer")
            or it.get("bid_amount")
        )
        if raw_target:
            try:
                t_price = Decimal(str(raw_target))
            except (InvalidOperation, ValueError, TypeError):
                t_price = None

        notes = str(it.get("notes") or "").strip()

        linked_product = None
        linked_lot = None

        if item_type == "lot":
            has_lot_items = True
            lot_ref = lot_id_raw or prod_id_raw
            if sku_upper.startswith("LOT-") or sku_upper.startswith("BAT-"):
                linked_lot = Lot.objects.filter(lot_number__iexact=item_sku).first()
            if not linked_lot and lot_ref:
                lot_str = str(lot_ref).strip()
                if lot_str.isdigit():
                    linked_lot = Lot.objects.filter(id=int(lot_str)).first()
                else:
                    linked_lot = Lot.objects.filter(lot_number__iexact=lot_str).first()
            if linked_lot:
                if not item_title or item_title == "Quotation Item":
                    item_title = linked_lot.title or f"Lot {linked_lot.lot_number}"
                if not item_sku:
                    item_sku = linked_lot.lot_number or ""
                if not item_cat and linked_lot.primary_category:
                    item_cat = linked_lot.primary_category
                if (
                    u_price == Decimal("0.00")
                    and not linked_lot.open_for_offers
                    and linked_lot.ask_price_surplus_payout
                    and linked_lot.ask_price_surplus_payout > Decimal("0.00")
                    and (linked_lot.currency or "USD").strip().upper() == currency
                ):
                    u_price = Decimal(str(linked_lot.ask_price_surplus_payout)).quantize(Decimal("0.01"))
        else:
            prod_code_raw = it.get("product_code") or it.get("productCode") or prod_id_raw
            if sku_upper.startswith("PRO-"):
                linked_product = (
                    Product.objects.filter(product_id__iexact=item_sku).first()
                    or Product.objects.filter(product_code__iexact=item_sku).first()
                )
            if not linked_product and prod_id_raw:
                p_str = str(prod_id_raw).strip()
                if p_str.isdigit():
                    linked_product = Product.objects.filter(id=int(p_str)).first()
                else:
                    linked_product = (
                        Product.objects.filter(product_code__iexact=p_str).first()
                        or Product.objects.filter(product_id__iexact=p_str).first()
                    )
            elif not linked_product and prod_code_raw:
                p_code_str = str(prod_code_raw).strip()
                linked_product = (
                    Product.objects.filter(product_code__iexact=p_code_str).first()
                    or Product.objects.filter(product_id__iexact=p_code_str).first()
                )
            if linked_product and (not item_title or item_title == "Quotation Item"):
                item_title = linked_product.product_name or getattr(linked_product, "name", "") or f"Product {linked_product.product_id}"
            if linked_product and not item_sku:
                item_sku = linked_product.product_code or linked_product.product_id or ""

        if item_type == "lot" and linked_lot and linked_lot.total_units_quantity:
            calc_units += (int(linked_lot.total_units_quantity) * qty)
        else:
            calc_units += qty
        calc_val += (u_price * qty)

        resolved_items.append({
            "item_type": item_type,
            "title": item_title,
            "sku": item_sku,
            "category": item_cat,
            "quantity": qty,
            "unit_price": u_price,
            "target_price": t_price,
            "notes": notes,
            "linked_product": linked_product,
            "linked_lot": linked_lot,
            "raw_id": str(generic_id_raw or prod_id_raw or lot_id_raw or "").strip(),
            "raw_product_id": str(explicit_prod_id or "").strip(),
            "raw_lot_id": str(lot_id_raw or "").strip(),
        })

    if not resolved_items:
        return Response(
            {
                "success": False,
                "message": "Please select at least one product or wholesale lot to submit an RFQ.",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Prevent duplicate submission of the same product/lot if an earlier RFQ by this buyer is still PENDING.
    # If the prior RFQ was approved/quoted/accepted/declined/closed, resubmission is allowed.
    buyer_q = Q(rfq__email__iexact=email)
    if buyer_vendor:
        buyer_q |= Q(rfq__buyer=buyer_vendor)
        if getattr(buyer_vendor, "email", None):
            buyer_q |= Q(rfq__email__iexact=buyer_vendor.email.strip().lower())

    pending_existing_items = list(
        RfqEnquiryItem.objects.select_related("rfq", "product", "lot")
        .filter(buyer_q, rfq__status__iexact="PENDING")
        .order_by("-rfq__created_at")
    )

    duplicates = []
    seen_dup_keys = set()
    for r_item in resolved_items:
        r_type = r_item["item_type"]
        r_prod = r_item["linked_product"]
        r_lot = r_item["linked_lot"]
        r_sku = (r_item["sku"] or "").strip().lower()
        r_title = (r_item["title"] or "").strip().lower()
        r_raw_tokens = {
            t.lower()
            for t in (r_item["raw_id"], r_item["raw_product_id"], r_item["raw_lot_id"], r_sku)
            if t
        }

        matched_existing = None
        for ex in pending_existing_items:
            ex_is_lot = bool(ex.item_type == "lot" or ex.lot_id)
            if r_type == "lot":
                if not ex_is_lot:
                    continue
                if r_lot and ex.lot_id and r_lot.id == ex.lot_id:
                    matched_existing = ex
                    break
                ex_lot_tokens = {
                    str(v).strip().lower()
                    for v in (
                        ex.lot_id,
                        getattr(ex.lot, "lot_number", None) if ex.lot else None,
                        ex.sku,
                    )
                    if v is not None and str(v).strip()
                }
                if r_raw_tokens and ex_lot_tokens and (r_raw_tokens & ex_lot_tokens):
                    matched_existing = ex
                    break
                if r_lot and getattr(r_lot, "lot_number", None) and r_lot.lot_number.strip().lower() in ex_lot_tokens:
                    matched_existing = ex
                    break
                if not r_lot and not r_sku and r_title and ex.title and r_title == ex.title.strip().lower():
                    matched_existing = ex
                    break
            else:
                if ex_is_lot:
                    continue
                if r_prod and ex.product_id and r_prod.id == ex.product_id:
                    matched_existing = ex
                    break
                ex_prod_tokens = {
                    str(v).strip().lower()
                    for v in (
                        ex.product_id,
                        getattr(ex.product, "product_id", None) if ex.product else None,
                        getattr(ex.product, "product_code", None) if ex.product else None,
                        ex.sku,
                    )
                    if v is not None and str(v).strip()
                }
                if r_raw_tokens and ex_prod_tokens and (r_raw_tokens & ex_prod_tokens):
                    matched_existing = ex
                    break
                if r_prod:
                    r_prod_tokens = {
                        str(v).strip().lower()
                        for v in (
                            r_prod.id,
                            getattr(r_prod, "product_id", None),
                            getattr(r_prod, "product_code", None),
                        )
                        if v is not None and str(v).strip()
                    }
                    if r_prod_tokens & ex_prod_tokens:
                        matched_existing = ex
                        break
                if not r_prod and not r_sku and r_title and ex.title and r_title == ex.title.strip().lower():
                    matched_existing = ex
                    break

        if matched_existing:
            dup_key = (r_type, r_lot.id if r_lot else (r_prod.id if r_prod else (r_sku or r_title)))
            if dup_key not in seen_dup_keys:
                seen_dup_keys.add(dup_key)
                duplicates.append({
                    "type": r_type,
                    "title": r_item["title"],
                    "sku": r_item["sku"],
                    "product_id": r_prod.id if r_prod else (r_item["raw_product_id"] or None),
                    "lot_id": r_lot.id if r_lot else (r_item["raw_lot_id"] or None),
                    "submitted_id": r_item["raw_id"] or None,
                    "reference": matched_existing.rfq.reference,
                    "status": matched_existing.rfq.status,
                })

    if duplicates:
        if len(duplicates) == 1:
            d = duplicates[0]
            item_label = "wholesale lot" if d["type"] == "lot" else "product"
            alert_msg = (
                f'RFQ for {item_label} "{d["title"]}" is already submitted (Ref: {d["reference"]}) '
                f'and currently Pending Review. You cannot submit it again until the existing RFQ is approved or declined.'
            )
        else:
            dup_names = ", ".join(f'"{d["title"]}" ({d["reference"]})' for d in duplicates)
            alert_msg = (
                f"RFQs are already submitted and currently Pending Review for: {dup_names}. "
                f"You cannot submit them again until the existing RFQs are approved or declined."
            )
        return Response(
            {
                "success": False,
                "code": "DUPLICATE_PENDING_RFQ",
                "message": alert_msg,
                "duplicates": duplicates,
            },
            status=status.HTTP_409_CONFLICT,
        )

    item_count = len(resolved_items)
    with transaction.atomic():
        rfq = RfqEnquiry.objects.create(
            reference=ref,
            buyer=buyer_vendor,
            contact_person=contact_person,
            company_name=company_name,
            email=email,
            phone=phone,
            country=country,
            business_location=business_location,
            destination_port=destination_port,
            incoterm=incoterm,
            payment_method=payment_method,
            additional_notes=additional_notes,
            total_units=total_units,
            estimated_value=estimated_value,
            currency=currency,
            status="PENDING",
        )

        for r_item in resolved_items:
            RfqEnquiryItem.objects.create(
                rfq=rfq,
                product=r_item["linked_product"],
                lot=r_item["linked_lot"],
                item_type=r_item["item_type"],
                title=r_item["title"],
                sku=r_item["sku"],
                category=r_item["category"],
                quantity=r_item["quantity"],
                unit_price=r_item["unit_price"],
                target_price=r_item["target_price"],
                notes=r_item["notes"],
            )

        if (total_units == 0 or (has_lot_items and total_units <= item_count and calc_units > total_units)) and calc_units > 0:
            rfq.total_units = calc_units
        if estimated_value == Decimal("0.00") and calc_val > Decimal("0.00"):
            rfq.estimated_value = calc_val
        rfq.save(update_fields=["total_units", "estimated_value"])

    try:
        company_label = f" - {rfq.company_name}" if rfq.company_name else f" - {rfq.contact_person}"
        create_admin_notification(
            title=f"New Buyer RFQ {rfq.reference}{company_label}",
            message=f"Buyer {contact_person} ({email}) submitted a consolidated RFQ for {item_count} items ({rfq.total_units} units, est. {rfq.currency} {rfq.estimated_value:,.2f}).",
            notification_type="RFQ",
            action_url=f"/admin/rfq-requests/{rfq.id}/detail/"
        )
        from AdminApp.services import EmailService
        EmailService.notify_admin_rfq_submitted(
            buyer_info={
                "name": contact_person,
                "email": email,
                "phone": phone,
                "company_name": company_name,
                "country": rfq.country or country,
                "business_location": rfq.business_location or business_location,
                "reference": rfq.reference,
                "total_units": rfq.total_units,
                "estimated_value": rfq.estimated_value,
                "currency": rfq.currency,
            },
            items_list=rfq.items.all(),
            rfq=rfq
        )
    except Exception as e:
        print(f"[submit_rfq_enquiry] Admin notification/email error: {e}")

    if buyer_vendor:
        try:
            create_vendor_notification(
                vendor=buyer_vendor,
                title=f"Quotation Request {rfq.reference} Received",
                message=f"Your consolidated RFQ for {rfq.total_units} units has been submitted. Our commercial team will prepare your proforma quotation.",
                notification_type="RFQ",
                action_url="/profile"
            )
        except Exception as e:
            print(f"[submit_rfq_enquiry] Vendor notification error: {e}")

    # 3. Buyer Confirmation Email
    try:
        from AdminApp.services import EmailService
        EmailService.send_rfq_buyer_confirmation(
            to_email=email,
            rfq=rfq,
            items_list=rfq.items.all(),
            recipient_name=contact_person
        )
    except Exception as e:
        print(f"[submit_rfq_enquiry] Buyer email delivery error: {e}")

    return Response({
        "success": True,
        "message": f"Official RFQ '{rfq.reference}' submitted successfully. Our commercial representative will contact {email} within 12 business hours.",
        "data": {
            "id": rfq.id,
            "reference": rfq.reference,
            "companyName": rfq.company_name,
            "contactPerson": rfq.contact_person,
            "email": rfq.email,
            "itemsCount": item_count,
            "totalUnits": rfq.total_units,
            "estimatedValue": float(rfq.estimated_value),
            "currency": rfq.currency,
            "status": rfq.status,
            "createdAt": rfq.created_at.isoformat() if rfq.created_at else None,
        }
    }, status=status.HTTP_201_CREATED)


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def submit_product_request(request):
    """
    Endpoint for frontend single product submissions and user submissions query.
    GET /api/submit-product-request/ - List products for user by email / vendor_id
    POST /api/submit-product-request/ - Submit a single product enquiry
    """
    import json
    from decimal import Decimal, ROUND_HALF_UP
    from django.utils.dateparse import parse_date
    from django.utils.text import slugify
    from django.core.files.storage import default_storage
    from AdminApp.models import Product, ProductImage, MainCategory, SubCategory, VendorDetails

    if request.method == "GET":
        email_param = (request.GET.get("email") or request.GET.get("user_email") or "").strip()
        vendor_param = request.GET.get("vendor_id") or request.GET.get("user_id")
        vendor_obj = None
        if email_param:
            vendor_obj = VendorDetails.objects.filter(email__iexact=email_param).first()
        if not vendor_obj and vendor_param:
            vendor_obj = _resolve_vendor_from_param(vendor_param)

        if vendor_obj:
            qs = (
                Product.objects.filter(vendor=vendor_obj)
                .select_related("category", "subcategory")
                .prefetch_related("images")
                .order_by("-created_at")
            )
        else:
            qs = Product.objects.none()

        prods_data = []
        for p in qs[:100]:
            raw = p.raw_data if isinstance(p.raw_data, dict) else {}
            corr_reason = raw.get("correction_reason") or raw.get("rejection_reason") or getattr(p, "_decline_reason", "")
            corr_sugg = raw.get("correction_suggestion") or ""
            prods_data.append({
                "id": p.id,
                "reference": p.product_id or f"PRD-{p.id}",
                "product_code": p.product_code or p.product_id or f"PRO-{p.id:05d}",
                "title": p.product_name,
                "product_name": p.product_name,
                "category": p.category.name if p.category else "",
                "subCategory": p.subcategory.name if p.subcategory else "",
                "brand": p.brand_name,
                "model": p.model_no,
                "price": float(p.liquidating_price or 0),
                "msrp": float(p.msrp or 0),
                "quantity": p.quantity,
                "status": p.enquiry_status,
                "correction_reason": corr_reason,
                "correction_suggestion": corr_sugg,
                "rejection_reason": corr_reason,
                "seo": p.seo,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            })
        return Response({"success": True, "data": prods_data}, status=status.HTTP_200_OK)

    data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)

    # 1. User & Vendor resolution from payload (supports direct fields or nested user_information)
    user_info = {}
    for ukey in ('user_information', 'user_info', 'userInfo', 'user_data', 'userData', 'raw_data'):
        if ukey in data and data[ukey]:
            uval = data[ukey]
            if isinstance(uval, str):
                try:
                    uval = json.loads(uval)
                except Exception:
                    uval = {}
            if isinstance(uval, dict):
                user_info = uval
                break

    vendor = None
    vendor_id = (
        data.get('user_id') or 
        data.get('userId') or 
        data.get('vendor_id') or 
        data.get('vendorId') or 
        data.get('vendor') or 
        data.get('user') or 
        data.get('seller_id') or 
        data.get('sellerId') or 
        data.get('seller') or
        user_info.get('vendor_id') or
        user_info.get('vendorId') or
        user_info.get('user_id') or
        user_info.get('userId') or
        user_info.get('id')
    )

    if not vendor_id:
        vendor_id = (
            request.headers.get('X-Vendor-Id') or 
            request.headers.get('X-User-Id') or 
            request.headers.get('Vendor-Id') or 
            request.headers.get('User-Id')
        )

    if not vendor_id:
        vendor_id = request.session.get('vendor_id') or request.session.get('user_id')

    if not vendor_id and getattr(request, 'user', None) and request.user.is_authenticated:
        vendor_id = request.user.email

    user_email = (
        data.get('email') or 
        data.get('user_email') or 
        data.get('vendor_email') or 
        data.get('seller_email') or
        user_info.get('email') or
        user_info.get('user_email') or
        ""
    )
    if isinstance(user_email, str):
        user_email = user_email.strip().lower()

    # Prioritize resolving vendor by verified user_email first to prevent stale vendor_id mismatches
    if user_email:
        vendor = VendorDetails.objects.filter(email__iexact=user_email).first()

    if not vendor and vendor_id is not None and str(vendor_id).strip() != "":
        vid_str = str(vendor_id).strip()
        clean_vid = vid_str[4:].strip() if vid_str.upper().startswith("USR-") else vid_str
        
        # Look up by integer ID
        if clean_vid.isdigit():
            vendor = VendorDetails.objects.filter(id=int(clean_vid)).first()

        # Look up by email
        if not vendor:
            vendor = VendorDetails.objects.filter(email__iexact=vid_str).first()
            
        # Look up by username
        if not vendor:
            vendor = VendorDetails.objects.filter(username__iexact=vid_str).first()

    # Extract user details passed through API
    full_name = str(
        data.get('full_name') or 
        data.get('name') or 
        data.get('contact_person') or 
        data.get('seller_name') or 
        user_info.get('full_name') or 
        user_info.get('name') or 
        user_info.get('contact_person') or ""
    ).strip()

    mobile_number = str(
        data.get('mobile_number') or 
        data.get('phone') or 
        data.get('phone_no') or 
        data.get('contact_number') or 
        data.get('mobile') or 
        user_info.get('mobile_number') or 
        user_info.get('phone') or 
        user_info.get('phone_no') or ""
    ).strip()

    company_name = str(
        data.get('company_name') or 
        data.get('company') or 
        data.get('business_name') or 
        user_info.get('company_name') or 
        user_info.get('company') or ""
    ).strip()

    business_location = str(
        data.get('business_location') or 
        data.get('location') or 
        data.get('city') or 
        data.get('inventory_location') or 
        user_info.get('business_location') or 
        user_info.get('location') or ""
    ).strip()

    country = str(
        data.get('country') or 
        data.get('inventory_country') or 
        user_info.get('country') or "United Arab Emirates"
    ).strip()

    business_address = str(
        data.get('business_address') or 
        data.get('address') or 
        user_info.get('business_address') or 
        user_info.get('address') or ""
    ).strip()

    # Enforce strict registration requirement: User must be an existing verified seller/vendor
    if not vendor:
        return Response({
            "success": False,
            "error_code": "AUTHENTICATION_REQUIRED",
            "message": "You must be registered and logged in as a verified seller to list products."
        }, status=status.HTTP_401_UNAUTHORIZED)

    if vendor:
        # Update any blank vendor fields with details passed through API
        v_updated = False
        if full_name and not vendor.full_name:
            vendor.full_name = full_name
            v_updated = True
        if company_name and not vendor.company_name:
            vendor.company_name = company_name
            v_updated = True
        if mobile_number and not vendor.mobile_number:
            vendor.mobile_number = mobile_number
            v_updated = True
        if business_location and not vendor.business_location:
            vendor.business_location = business_location
            v_updated = True
        if business_address and not vendor.business_address:
            vendor.business_address = business_address
            v_updated = True
        if v_updated:
            vendor.save()

    # 2. Product Name
    product_name = (data.get('product_name') or data.get('title') or '').strip()
    if not product_name:
        return Response({
            "success": False,
            "errors": {"product_name": ["Product name is required."]}
        }, status=status.HTTP_400_BAD_REQUEST)

    # 3. Category & Subcategory resolution
    category_obj = None
    category_val = data.get('category') or data.get('category_name') or data.get('main_category')
    if category_val is not None:
        if isinstance(category_val, int) or (isinstance(category_val, str) and category_val.strip().isdigit()):
            category_obj = MainCategory.objects.filter(id=int(category_val)).first()
        if not category_obj and isinstance(category_val, str) and category_val.strip():
            cat_name = category_val.strip()
            category_obj = MainCategory.objects.filter(name__iexact=cat_name).first()
            if not category_obj:
                slug = slugify(cat_name) or "category"
                category_obj, _ = MainCategory.objects.get_or_create(
                    name=cat_name,
                    defaults={'slug': slug, 'is_active': True}
                )

    subcategory_obj = None
    subcat_val = data.get('sub_category') or data.get('subcategory') or data.get('sub_category_name')
    if subcat_val is not None:
        if isinstance(subcat_val, int) or (isinstance(subcat_val, str) and subcat_val.strip().isdigit()):
            subcategory_obj = SubCategory.objects.filter(id=int(subcat_val)).first()
        if not subcategory_obj and isinstance(subcat_val, str) and subcat_val.strip():
            sub_name = subcat_val.strip()
            sub_query = SubCategory.objects.filter(name__iexact=sub_name)
            if category_obj:
                sub_query = sub_query.filter(main_category=category_obj)
            subcategory_obj = sub_query.first()
            if not subcategory_obj and category_obj:
                sub_slug = slugify(f"{category_obj.slug}-{sub_name}") or "sub-category"
                subcategory_obj, _ = SubCategory.objects.get_or_create(
                    main_category=category_obj,
                    name=sub_name,
                    defaults={'slug': sub_slug, 'is_active': True}
                )

    if subcategory_obj and not category_obj:
        category_obj = subcategory_obj.main_category

    # 4. Brand, Model & Product Code
    brand_name = (data.get('brand_name') or data.get('brand') or data.get('brandName') or '').strip()
    model_no = (
        data.get('model_no') or 
        data.get('modelNo') or 
        data.get('model_part_no') or 
        data.get('modelPartNo') or 
        data.get('sku') or ''
    ).strip()
    product_code = (
        data.get('product_code') or
        data.get('productCode') or
        data.get('code') or ''
    ).strip()
    if product_code and Product.objects.filter(product_code__iexact=product_code).exists():
        return Response({
            "success": False,
            "errors": {"product_code": [f"Product code '{product_code}' is already in use."]},
            "message": f"Product code '{product_code}' is already in use."
        }, status=status.HTTP_400_BAD_REQUEST)

    # 5. Manufacturing Country, Inventory Country & Inventory Location
    inventory_country = (
        data.get('inventory_country') or 
        data.get('inventoryCountry') or 
        data.get('country') or ''
    ).strip()
    manufacturing_country = (
        data.get('manufacturing_country') or 
        data.get('manufacturingCountry') or ''
    ).strip()

    inventory_location = (
        data.get('inventory_location') or 
        data.get('inventoryLocation') or 
        data.get('location') or 
        data.get('warehouse_location') or 
        data.get('stock_location') or ''
    ).strip()
    inventory_city = (
        data.get('inventory_city') or 
        data.get('inventoryCity') or 
        data.get('city') or ''
    ).strip()

    # 6. Manufacturing Year
    manufacturing_year = None
    year_val = data.get('manufacturing_year') or data.get('year')
    if year_val is not None and str(year_val).strip():
        try:
            manufacturing_year = int(str(year_val).strip())
        except (ValueError, TypeError):
            manufacturing_year = None

    # 7. Dimensions
    dimensions = str(data.get('dimensions') or '').strip()

    # 8. Expiry Date
    expiry_date = None
    expiry_val = data.get('expiry') or data.get('expiry_date')
    if expiry_val:
        try:
            expiry_date = parse_date(str(expiry_val).strip())
        except Exception:
            expiry_date = None

    # 9. Excluded Countries
    excluded_countries = data.get('excluded_countries') or data.get('excludedCountries') or []
    if isinstance(excluded_countries, str):
        try:
            excluded_countries = json.loads(excluded_countries)
        except Exception:
            excluded_countries = [c.strip() for c in excluded_countries.split(',') if c.strip()]
    if not isinstance(excluded_countries, list):
        excluded_countries = []

    # 10. Quantity, Currency & Pricing
    qty_val = data.get('quantity') or data.get('stock_quantity') or 0
    try:
        quantity = max(0, int(str(qty_val).strip()))
    except (ValueError, TypeError):
        quantity = 0

    raw_moq = (
        data.get('moq')
        or data.get('min_order_quantity')
        or data.get('minOrderQuantity')
        or data.get('minimum_order_quantity')
    )
    moq_val = None
    if raw_moq is not None and str(raw_moq).strip() != "":
        try:
            moq_val = max(1, int(str(raw_moq).strip()))
        except (ValueError, TypeError):
            moq_val = None

    currency = str(data.get('currency') or 'USD').strip().upper()

    lp_val = (
        data.get('liquidating_price') or 
        data.get('liquidation_price') or 
        data.get('liquidatingPrice') or 
        data.get('liquidationPrice') or 
        data.get('price') or 0
    )
    try:
        liquidating_price = Decimal(str(lp_val).strip())
    except Exception:
        liquidating_price = Decimal("0.00")

    msrp = None
    msrp_val = data.get('msrp') or data.get('MSRP') or data.get('previousPrice') or data.get('previous_price') or data.get('originalPrice')
    if msrp_val is not None and str(msrp_val).strip() != "":
        try:
            msrp = Decimal(str(msrp_val).strip())
        except Exception:
            msrp = None

    offer = Decimal("0.00")
    if msrp and msrp > Decimal("0.00") and liquidating_price and msrp > liquidating_price:
        offer = (((msrp - liquidating_price) / msrp) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        offer_val = (
            data.get('offer') or 
            data.get('offer_percentage') or 
            data.get('offerPercentage') or 
            data.get('discount') or 
            data.get('discount_percentage') or 
            data.get('discountPercentage')
        )
        if offer_val is not None and str(offer_val).strip() != "":
            try:
                offer = Decimal(str(offer_val).strip())
            except Exception:
                offer = Decimal("0.00")

    # 11. Description & Reason to Sell
    description = str(data.get('description') or '').strip()
    reason_to_sell = str(data.get('reason_to_sell') or data.get('reasonToSell') or '').strip()

    # 12. Warranty & Documents
    warranty = str(data.get('warranty') or '').strip()
    warranty_attachment = str(data.get('warranty_document') or data.get('warranty_attachment') or data.get('warrantyAttachment') or '').strip()
    if 'warranty_document' in request.FILES:
        w_file = request.FILES['warranty_document']
        saved_path = default_storage.save(f"products/documents/{w_file.name}", w_file)
        warranty_attachment = default_storage.url(saved_path)
    elif 'warranty_attachment' in request.FILES:
        w_file = request.FILES['warranty_attachment']
        saved_path = default_storage.save(f"products/documents/{w_file.name}", w_file)
        warranty_attachment = default_storage.url(saved_path)

    # 13. Certificate & Documents
    cert_val = data.get('certificate') if 'certificate' in data else (
        data.get('third_party_certificate') if 'third_party_certificate' in data else data.get('thirdPartyCertificate')
    )
    if isinstance(cert_val, bool):
        third_party_certificate = cert_val
    elif isinstance(cert_val, str):
        third_party_certificate = cert_val.strip().lower() in ('true', '1', 'yes', 't')
    else:
        third_party_certificate = bool(cert_val)

    third_party_documents = str(
        data.get('certificate_document') or 
        data.get('third_party_documents') or 
        data.get('thirdPartyDocuments') or ''
    ).strip()
    if 'certificate_document' in request.FILES:
        c_file = request.FILES['certificate_document']
        saved_path = default_storage.save(f"products/documents/{c_file.name}", c_file)
        third_party_documents = default_storage.url(saved_path)
    elif 'third_party_documents' in request.FILES:
        c_file = request.FILES['third_party_documents']
        saved_path = default_storage.save(f"products/documents/{c_file.name}", c_file)
        third_party_documents = default_storage.url(saved_path)

    # 14. Create Product record
    product = Product.objects.create(
        vendor=vendor,
        product_code=product_code,
        product_name=product_name,
        category=category_obj,
        subcategory=subcategory_obj,
        brand_name=brand_name,
        model_no=model_no,
        manufacturing_country=manufacturing_country,
        inventory_country=inventory_country,
        inventory_city=inventory_city,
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
        third_party_certificate=third_party_certificate,
        third_party_documents=third_party_documents,
        enquiry_status='PENDING',
        is_active=False
    )

    # 15. Create Product Images
    raw_images = (
        data.get('images') or data.get('image_urls') or data.get('gallery_urls') 
        or data.get('gallery_image_urls') or data.get('gallery') or data.get('photos')
        or data.get('image') or data.get('product_images') or data.get('product_image') 
        or data.get('featured_image_url') or []
    )
    if isinstance(raw_images, str):
        try:
            raw_images = json.loads(raw_images)
        except Exception:
            raw_images = [img.strip() for img in raw_images.split(',') if img.strip()]
    elif not isinstance(raw_images, list):
        raw_images = [raw_images] if raw_images else []

    _video_exts = (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v")
    cover_assigned = False

    def _is_vid_name(val):
        return any(str(val or "").lower().split("?")[0].endswith(ext) for ext in _video_exts)

    if isinstance(raw_images, list):
        for item in raw_images:
            if isinstance(item, dict):
                img_link = item.get("url") or item.get("image_url") or ""
                is_real = bool(item.get("is_real_photo", True))
            else:
                img_link = str(item).strip()
                is_real = True
            if img_link:
                make_cover = (not cover_assigned) and (not _is_vid_name(img_link))
                ProductImage.objects.create(
                    product=product,
                    image_url=img_link,
                    is_real_photo=is_real,
                    is_cover=make_cover,
                )
                if make_cover:
                    cover_assigned = True

    file_keys = [
        'images', 'image', 'gallery', 'gallery_images', 'photos',
        'product_images', 'product_image', 'files', 'featured_image'
    ]
    seen_files = set()
    for fkey in file_keys:
        if fkey in request.FILES:
            for img_file in request.FILES.getlist(fkey):
                if img_file not in seen_files:
                    seen_files.add(img_file)
                    make_cover = (not cover_assigned) and (not _is_vid_name(getattr(img_file, "name", "")))
                    ProductImage.objects.create(
                        product=product,
                        image=img_file,
                        is_real_photo=True,
                        is_cover=make_cover,
                    )
                    if make_cover:
                        cover_assigned = True
    for key in request.FILES:
        if key not in file_keys and any(sub in key.lower() for sub in ['image', 'photo', 'file', 'pic']):
            for img_file in request.FILES.getlist(key):
                if img_file not in seen_files:
                    seen_files.add(img_file)
                    make_cover = (not cover_assigned) and (not _is_vid_name(getattr(img_file, "name", "")))
                    ProductImage.objects.create(
                        product=product,
                        image=img_file,
                        is_real_photo=True,
                        is_cover=make_cover,
                    )
                    if make_cover:
                        cover_assigned = True

    ordered_resp_images = [img.url for img in product.get_ordered_images() if img.url]
    cover_resp_image = ordered_resp_images[0] if ordered_resp_images else ""

    response_obj = Response({
        "success": True,
        "message": "Product request submitted successfully and is pending approval.",
        "product_id": product.product_id,
        "product_code": product.product_code or product.product_id,
        "data": {
            "id": product.id,
            "product_id": product.product_id,
            "product_code": product.product_code or product.product_id,
            "vendor_id": product.formatted_vendor_id or (f"USR-{product.vendor_id:04d}" if product.vendor_id else None),
            "product_name": product.product_name,
            "category": product.category.name if product.category else None,
            "category_id": product.category_id,
            "sub_category": product.subcategory.name if product.subcategory else None,
            "subcategory_id": product.subcategory_id,
            "brand_name": product.brand_name,
            "model_no": product.model_no,
            "inventory_country": product.inventory_country,
            "inventory_location": product.inventory_location,
            "location": product.inventory_location,
            "manufacturing_country": product.manufacturing_country,
            "manufacturing_year": product.manufacturing_year,
            "dimensions": product.dimensions,
            "expiry": product.expiry_date.isoformat() if product.expiry_date else None,
            "quantity": product.quantity,
            "currency": product.currency,
            "msrp": str(product.msrp) if product.msrp is not None else None,
            "liquidation_price": str(product.liquidating_price),
            "price": str(product.current_price or product.liquidating_price),
            "offer": str(product.offer),
            "excluded_countries": product.excluded_countries,
            "description": product.description,
            "reason_to_sell": product.reason_to_sell,
            "warranty": product.warranty,
            "warranty_document": product.warranty_attachment,
            "certificate": product.third_party_certificate,
            "certificate_document": product.third_party_documents,
            "enquiry_status": product.enquiry_status,
            "correction_reason": (product.raw_data.get("correction_reason") if isinstance(product.raw_data, dict) else ""),
            "correction_suggestion": (product.raw_data.get("correction_suggestion") if isinstance(product.raw_data, dict) else ""),
            "rejection_reason": (product.raw_data.get("rejection_reason") if isinstance(product.raw_data, dict) else ""),
            "is_active": product.is_active,
            "seo": product.seo,
            "created_at": product.created_at.isoformat(),
            "image": cover_resp_image,
            "cover_image": cover_resp_image,
            "images": ordered_resp_images,
        }
    }, status=status.HTTP_201_CREATED)

    seller_label = (product.vendor.full_name or product.vendor.company_name or product.vendor.username) if product.vendor else (data.get("name") or data.get("full_name") or "Guest Seller")
    seller_email = (product.vendor.email if product.vendor else (data.get("email") or data.get("user_email") or data.get("seller_email") or ""))
    seller_phone = ((getattr(product.vendor, "mobile_number", None) or getattr(product.vendor, "phone", "")) if product.vendor else (data.get("phone") or data.get("mobile") or data.get("mobile_number") or ""))

    # 1. Vendor In-App Notification
    if product.vendor:
        try:
            from AdminApp.services import create_vendor_notification
            create_vendor_notification(
                vendor=product.vendor,
                title="Product Under Review",
                message=f"Your listing for '{product.product_name}' ({product.product_id}) was received and is pending admin review.",
                notification_type="LISTING",
                action_url="/profile"
            )
        except Exception as e:
            print(f"Error creating product submit notification: {e}")

    # 2. Seller Confirmation Email
    if seller_email:
        try:
            from AdminApp.services import EmailService
            EmailService.send_product_submitted_email(
                to_email=seller_email,
                product=product,
                recipient_name=seller_label
            )
        except Exception as e:
            print(f"Error sending seller product confirmation email: {e}")

    # 3. Admin In-App Alert and Admin Email
    try:
        from AdminApp.services import create_admin_notification, EmailService
        create_admin_notification(
            title=f"New Product Enquiry: {product.product_id} - {product.product_name}",
            message=f"New listing '{product.product_name}' ({product.product_id}) submitted by {seller_label} and is pending review.",
            notification_type="ENQUIRY",
            action_url=f"/admin/enquiries/seller/{product.id}/detail/"
        )
        EmailService.notify_admin_product_submitted(
            seller_info={
                "name": seller_label,
                "email": seller_email or "Unregistered / Guest",
                "phone": seller_phone,
            },
            product=product
        )
    except Exception as e:
        print(f"Error creating admin notification for product enquiry: {e}")

    return response_obj


def _no_cache_response(data, status_code=status.HTTP_200_OK):
    """
    Returns a DRF Response with explicit no-store/no-cache headers so proxies, CDNs,
    and browsers always pick up cover-image or catalog updates immediately.
    """
    resp = Response(data, status=status_code)
    resp["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp["Pragma"] = "no-cache"
    resp["Expires"] = "0"
    return resp


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def submit_lot_request(request):
    """
    Unified API for creating and querying lot listings.
    Supports both JSON payload from frontend lot creation forms and multipart file uploads.
    GET /api/lots/ - List lots (with filters for vendor_id, category, search, page)
    POST /api/lots/ or /api/submit-lot-request/ - Create a new lot listing
    """
    from AdminApp.models import Lot, VendorDetails
    from AdminApp.serializers import LotSerializer, LotListSerializer
    from django.db.models import Q

    if request.method == "GET":
        import hashlib
        from django.core.cache import cache

        vendor_param = request.GET.get("vendor_id") or request.GET.get("vendor") or request.GET.get("user_id")
        email_param = (request.GET.get("email") or request.GET.get("user_email") or "").strip()

        # Cache public lot queries (45s TTL, versioned across all workers via tmp/catalog_cache_ver)
        from AdminApp.utils import get_catalog_cache_version
        cache_key = None
        if not vendor_param and not email_param:
            cache_ver = get_catalog_cache_version()
            path_hash = hashlib.md5(request.get_full_path().encode("utf-8")).hexdigest()
            cache_key = f"api_pub_lots_v3_{cache_ver}_{path_hash}"
            cached_resp = cache.get(cache_key)
            if cached_resp is not None:
                return _no_cache_response(cached_resp, status.HTTP_200_OK)

        qs = Lot.objects.defer("raw_data").select_related("vendor").order_by("-created_at")
        vendor_obj = None
        if email_param:
            vendor_obj = VendorDetails.objects.filter(email__iexact=email_param).first()
        if not vendor_obj and vendor_param:
            vendor_obj = _resolve_vendor_from_param(vendor_param)

        status_param = (request.GET.get("status") or "").strip()
        active_param = request.GET.get("active") or request.GET.get("is_active")
        available_only = request.GET.get("available") or request.GET.get("available_only")

        is_submissions_route = "submit-lot-request" in request.path

        if vendor_obj:
            qs = qs.filter(vendor=vendor_obj)
            if status_param and status_param.lower() != "all":
                qs = qs.filter(enquiry_status__iexact=status_param)
            elif not status_param and not is_submissions_route:
                # Default for /api/lots/?vendor_id=... : return ONLY available data (active & approved), not removed/inactive items
                qs = qs.filter(is_active=True, enquiry_status__iexact="approved")
        else:
            if status_param and status_param.lower() != "all":
                qs = qs.filter(enquiry_status__iexact=status_param)
            else:
                qs = qs.filter(is_active=True, enquiry_status__iexact="approved")

        if active_param is not None:
            if str(active_param).lower() in ("true", "1", "yes", "active"):
                qs = qs.filter(is_active=True)
            elif str(active_param).lower() in ("false", "0", "no", "inactive"):
                qs = qs.filter(is_active=False)

        if available_only is not None and str(available_only).lower() in ("true", "1", "yes"):
            qs = qs.filter(is_active=True, enquiry_status__iexact="approved")

        search = request.GET.get("search", "").strip()
        if search:
            qs = qs.filter(Q(title__icontains=search) | Q(description__icontains=search) | Q(key_brands_included__icontains=search))

        collection_param = (request.GET.get("collection") or "").strip().lower()
        if collection_param in ("featured", "featured_deals"):
            qs = qs.order_by("-total_est_retail_value_msrp", "-views_count", "-created_at")
        elif collection_param in ("new_arrivals", "new_arrival", "new"):
            qs = qs.order_by("-created_at", "-id")

        page_num = request.GET.get("page", 1)
        limit = request.GET.get("limit", 12)
        try:
            limit = int(limit)
        except (ValueError, TypeError):
            limit = 12

        from django.core.paginator import Paginator
        paginator = Paginator(qs, limit)
        try:
            page_obj = paginator.page(page_num)
        except Exception:
            page_obj = paginator.page(1)

        serializer = LotListSerializer(page_obj.object_list, many=True, context={"request": request, "is_list_view": True})
        resp_data = {
            "success": True,
            "count": paginator.count,
            "total_pages": paginator.num_pages,
            "current_page": page_obj.number,
            "lots": serializer.data,
        }
        if cache_key:
            cache.set(cache_key, resp_data, timeout=45)
        return _no_cache_response(resp_data, status.HTTP_200_OK)

    # POST request processing
    try:
        import json
        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        vendor_param = data.get("vendor_id") or data.get("user_id") or request.headers.get("X-Vendor-Id")

        # Handle legacy nested fields if present (lot_details, user_information, manifest_items)
        lot_details = {}
        if 'lot_details' in data:
            val = data['lot_details']
            lot_details = json.loads(val) if isinstance(val, str) else val
            if isinstance(lot_details, dict):
                if 'title' not in data and 'listing_title' not in data:
                    data['title'] = lot_details.get('title', '')
                if 'description' not in data and 'lot_description_and_notes' not in data:
                    data['description'] = lot_details.get('description', '')
                if 'inventory_country' not in data and 'inventory_country' in lot_details:
                    data['inventory_country'] = lot_details.get('inventory_country', '')
                if 'inventory_location' not in data and ('inventory_location' in lot_details or 'location' in lot_details):
                    data['inventory_location'] = lot_details.get('inventory_location') or lot_details.get('location', '')


        user_info = {}
        if 'user_information' in data:
            val = data['user_information']
            user_info = json.loads(val) if isinstance(val, str) else val
            if isinstance(user_info, dict):
                if 'inventory_location' not in data:
                    data['inventory_location'] = user_info.get('location', '')
                if not vendor_param and 'vendor_id' in user_info:
                    vendor_param = user_info['vendor_id']

        # Normalize title and description from frontend payload format
        title_val = data.get("listing_title") or data.get("title") or ""
        desc_val = data.get("lot_description_and_notes") or data.get("description") or ""
        data["title"] = title_val
        data["description"] = desc_val

        # Normalize open_for_offers from frontend payload format (checkbox boolean / string)
        raw_open_for_offers = (
            data.get("open_for_offers")
            if "open_for_offers" in data else
            data.get("openForOffers")
            if "openForOffers" in data else
            data.get("open_for_offer")
            if "open_for_offer" in data else
            data.get("is_open_for_offers")
            if "is_open_for_offers" in data else
            None
        )
        is_open_for_offers = False
        if raw_open_for_offers is not None:
            if isinstance(raw_open_for_offers, bool):
                is_open_for_offers = raw_open_for_offers
            elif isinstance(raw_open_for_offers, (int, float)):
                is_open_for_offers = bool(raw_open_for_offers)
            elif isinstance(raw_open_for_offers, str):
                is_open_for_offers = raw_open_for_offers.strip().lower() in ("true", "1", "yes", "t", "on")

        data["open_for_offers"] = is_open_for_offers

        # Normalize sales_method / sale_method
        raw_sale_method = (
            data.get("sale_method")
            or data.get("sales_method")
            or data.get("saleMethod")
            or data.get("salesMethod")
            or ""
        )
        if isinstance(raw_sale_method, str):
            clean_sm = raw_sale_method.strip().lower()
            if clean_sm in ("negotiable", "negotiate", "offer", "make_offer"):
                sale_method_val = "negotiable"
            elif clean_sm in ("fixed", "fixed price", "fixed_price", "buy_now", "direct_sale"):
                sale_method_val = "fixed"
            elif clean_sm in ("auction", "bidding", "bid"):
                sale_method_val = "auction"
            elif clean_sm:
                sale_method_val = clean_sm
            else:
                sale_method_val = ""
        else:
            sale_method_val = ""

        if is_open_for_offers:
            # When open for offers is true, sales method is disabled in frontend and no value is needed
            sale_method_val = ""
            data["ask_price_surplus_payout"] = "0.00"
            data["liquidation_price"] = "0.00"
            data["offer"] = data.get("offer") or "Open for Offers"

        data["sale_method"] = sale_method_val
        data["sales_method"] = sale_method_val




        # Map file fields from request.FILES (supports all Excel file aliases)
        file_candidates = ["manifest_file", "file", "excel_file", "spreadsheet", "manifest", "lot_file", "excel"]
        for fkey in file_candidates:
            if fkey in request.FILES:
                data["file"] = request.FILES[fkey]
                break

        # Collect raw image files passed for warehouse_images / media
        wh_file_keys = ["warehouse_images", "warehouse_image", "images", "image", "media", "media_files", "photos", "row_image", "raw_image"]
        raw_files_found = []
        for fkey in wh_file_keys:
            if fkey in request.FILES:
                for img_file in request.FILES.getlist(fkey):
                    if hasattr(img_file, "name"):
                        raw_files_found.append(img_file)
        if raw_files_found:
            data["warehouse_images"] = raw_files_found

        # Helper to convert arbitrary data structures into clean JSON-serializable primitives
        def _clean_json_val(val):
            if isinstance(val, (str, int, float, bool)) or val is None:
                return val
            if isinstance(val, dict):
                return {str(k): _clean_json_val(v) for k, v in val.items() if not hasattr(v, 'read')}
            if isinstance(val, (list, tuple)):
                return [_clean_json_val(v) for v in val if not hasattr(v, 'read')]
            if hasattr(val, 'name'):
                return str(val.name)
            return str(val)

        # Extract parsed manifest items if provided from frontend
        parsed_manifest_items = None
        for m_key in ['manifest_items', 'preview_items', 'parsed_items', 'products_list', 'products']:
            if m_key in data and data[m_key]:
                m_val = data[m_key]
                if isinstance(m_val, str):
                    try:
                        parsed_manifest_items = json.loads(m_val)
                    except Exception:
                        parsed_manifest_items = None
                elif isinstance(m_val, list):
                    parsed_manifest_items = m_val
                if parsed_manifest_items:
                    break

        # Build clean raw_payload copy for audit storage
        raw_payload = _clean_json_val(dict(data))
        for key in ['manifest_items', 'preview_items', 'parsed_items', 'lot_details', 'products_list', 'products']:
            raw_payload.pop(key, None)

        # Resolve and link vendor record (prioritizing verified email over potentially stale client vendor_id)
        submitted_email = (
            (request.user.email if getattr(request, "user", None) and request.user.is_authenticated else None)
            or data.get("email")
            or data.get("user_email")
            or data.get("seller_email")
            or (user_info.get("email") if isinstance(user_info, dict) else None)
            or (raw_payload.get("user_email") if isinstance(raw_payload, dict) else None)
            or (raw_payload.get("email") if isinstance(raw_payload, dict) else None)
            or ""
        )
        if isinstance(submitted_email, (list, tuple)) and submitted_email:
            submitted_email = submitted_email[0]
        submitted_email = str(submitted_email or "").strip()

        vendor_obj = None
        if submitted_email:
            vendor_obj = VendorDetails.objects.filter(email__iexact=submitted_email).first()

        if not vendor_obj and vendor_param:
            vendor_obj = _resolve_vendor_from_param(vendor_param)

        # Enforce strict registration requirement: User must be an existing verified seller/vendor
        if not vendor_obj:
            return Response({
                "success": False,
                "error_code": "AUTHENTICATION_REQUIRED",
                "message": "You must be registered and logged in as a verified seller to list inventory."
            }, status=status.HTTP_401_UNAUTHORIZED)

        serializer = LotSerializer(data=data)
        if serializer.is_valid():
            lot = serializer.save()

            lot.vendor = vendor_obj
            lot.save(update_fields=["vendor"])
            if isinstance(raw_payload, dict):
                raw_payload["vendor_id"] = vendor_obj.vendor_id
                raw_payload["user_email"] = vendor_obj.email

            # Store complete raw payload with manifest items safely
            if isinstance(raw_payload, dict):
                raw_payload["is_saved_to_db"] = True
                raw_payload["open_for_offers"] = is_open_for_offers
                raw_payload["sale_method"] = sale_method_val
                raw_payload["sales_method"] = sale_method_val
                if is_open_for_offers:
                    raw_payload["sale_method"] = ""
                    raw_payload["sales_method"] = ""
                    raw_payload["liquidation_price"] = 0.0
                    raw_payload["liquidating_price"] = 0.0
                    raw_payload["ask_price_surplus_payout"] = 0.0
                if lot.warehouse_images:
                    raw_payload["warehouse_images"] = lot.warehouse_images
                if parsed_manifest_items:
                    raw_payload["manifest_items"] = parsed_manifest_items
                    raw_payload["products"] = parsed_manifest_items
            lot.raw_data = raw_payload
            lot.save(update_fields=["raw_data"])

            # Auto-parse spreadsheet if manifest items were not sent directly as JSON
            if not parsed_manifest_items and lot.file:
                try:
                    from lots.importer import parse_spreadsheet
                    lot.file.seek(0)
                    parse_res = parse_spreadsheet(lot.file)
                    extracted = parse_res.get("all_items", [])
                    if extracted:
                        raw_payload["products"] = extracted
                        raw_payload["manifest_items"] = extracted
                        raw_payload["parse_summary"] = parse_res.get("summary")
                        lot.raw_data = raw_payload
                        lot.save(update_fields=["raw_data"])
                except Exception as e:
                    print(f"[submit_lot_request] Auto-parse spreadsheet error: {e}")

            # Dispatch vendor in-app notification and email alerts
            seller_email = None
            seller_name = "Valued Seller"
            if vendor_obj:
                seller_email = vendor_obj.email
                seller_name = vendor_obj.full_name or vendor_obj.company_name or vendor_obj.username or "Valued Seller"
                try:
                    from AdminApp.services import create_vendor_notification
                    create_vendor_notification(
                        vendor=vendor_obj,
                        title="Lot Listing Received",
                        message=f"Your lot listing '{lot.title or lot.lot_number}' ({lot.lot_number}) has been submitted and is currently pending review.",
                        notification_type="LISTING",
                        action_url="/profile"
                    )
                except Exception as e:
                    print(f"Error creating vendor notification for lot: {e}")

            if not seller_email:
                seller_email = (
                    data.get("email") or data.get("user_email") or data.get("seller_email") or
                    (raw_payload.get("user_email") if isinstance(raw_payload, dict) else None) or
                    (raw_payload.get("email") if isinstance(raw_payload, dict) else None)
                )

            # 1. Send confirmation email to seller
            if seller_email:
                try:
                    from AdminApp.services import EmailService
                    EmailService.send_lot_submitted_email(
                        to_email=seller_email,
                        lot=lot,
                        recipient_name=seller_name
                    )
                except Exception as e:
                    print(f"Error sending lot submitted confirmation email: {e}")

            # 2. Send notification email and create in-app notification for admin
            try:
                from AdminApp.services import EmailService, create_admin_notification
                EmailService.notify_admin_lot_submitted(
                    seller_info={
                        "name": seller_name,
                        "email": seller_email or "Unregistered / Guest"
                    },
                    lot=lot
                )
                create_admin_notification(
                    title=f"New Lot Listing: {lot.lot_number}",
                    message=f"New lot listing '{lot.title or lot.lot_number}' ({lot.lot_number}) submitted by {seller_name} and is pending review.",
                    notification_type="LISTING",
                    action_url=f"/admin/enquiries/lots/{lot.id}/detail/"
                )
            except Exception as e:
                print(f"Error sending admin lot notification: {e}")

            serialized_lot_data = LotSerializer(lot, context={"request": request}).data
            return Response({
                "success": True,
                "message": "Lot listing submitted successfully and is pending review.",
                "lot_id": lot.lot_number,
                "raw_id": lot.id,
                "enquiry": serialized_lot_data,
                "data": serialized_lot_data
            }, status=status.HTTP_201_CREATED)

        err_msg = ", ".join([f"{k}: {v[0] if isinstance(v, list) else v}" for k, v in serializer.errors.items()])
        return Response({
            "success": False,
            "message": f"Validation failed for lot submission: {err_msg}",
            "errors": serializer.errors,
            "error_details": serializer.errors
        }, status=status.HTTP_400_BAD_REQUEST)

    except Exception as exc:
        import traceback
        traceback.print_exc()
        return Response({
            "success": False,
            "message": f"Error processing lot request: {str(exc)}",
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(["GET"])
@permission_classes([AllowAny])
def public_lot_detail_api(request, lot_id):
    """
    Public GET API to fetch a single Lot listing with all model fields.
    Supports lookup by numeric ID (e.g. /api/lots/6/) or lot_number (e.g. /api/lots/LOT-00006/).
    """
    from AdminApp.models import Lot
    from AdminApp.serializers import LotSerializer
    from django.db.models import Q
    from django.core.cache import cache

    try:
        if str(lot_id).isdigit():
            lot = Lot.objects.select_related("vendor").get(Q(id=int(lot_id)) | Q(lot_number__iexact=str(lot_id)))
        else:
            lot = Lot.objects.select_related("vendor").get(lot_number__iexact=str(lot_id))
    except Lot.DoesNotExist:
        return Response(
            {"success": False, "message": f"Lot '{lot_id}' not found."},
            status=status.HTTP_404_NOT_FOUND
        )

    if not lot.is_active or str(lot.enquiry_status).strip().lower() != "approved":
        return Response(
            {"success": False, "message": f"Lot '{lot_id}' is not available."},
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = LotSerializer(lot, context={"request": request})
    lot_data = serializer.data

    return _no_cache_response({
        "success": True,
        "lot": lot_data,
        "data": lot_data
    }, status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([AllowAny])
def lot_warehouse_explorer_api(request, lot_id):
    """
    Public GET API for the Interactive Virtual Warehouse Explorer.
    Fetches structured SKU grid items and wholesale analytics:
    (Total SKUs, Units, MSRP vs Ask, Brand % Breakdown, Condition Distribution, Top Profit Drivers).
    """
    from AdminApp.models import Lot
    from AdminApp.warehouse_explorer import get_lot_warehouse_explorer_data
    from django.db.models import Q

    try:
        if str(lot_id).isdigit():
            lot = Lot.objects.get(Q(id=int(lot_id)) | Q(lot_number__iexact=str(lot_id)))
        else:
            lot = Lot.objects.get(lot_number__iexact=str(lot_id))
    except Lot.DoesNotExist:
        return Response(
            {"success": False, "message": f"Lot '{lot_id}' not found."},
            status=status.HTTP_404_NOT_FOUND
        )

    if not lot.is_active or str(lot.enquiry_status).strip().lower() != "approved":
        return Response(
            {"success": False, "message": f"Lot '{lot_id}' is not available."},
            status=status.HTTP_404_NOT_FOUND
        )

    data = get_lot_warehouse_explorer_data(lot)
    return Response(data, status=status.HTTP_200_OK)


from datetime import timedelta
from django.db.models import F, Q
from AdminApp.models import BlogPost, Product, Lot


# ==============================================================================
# Vendor In-App Notification REST APIs
# ==============================================================================

def _resolve_vendor_from_param(vendor_param, email_fallback=None):
    """Helper to resolve a VendorDetails record from USR-xxxx, int ID, username, or email."""
    from AdminApp.models import VendorDetails
    if isinstance(vendor_param, (list, tuple)) and vendor_param:
        vendor_param = vendor_param[0]

    if email_fallback and str(email_fallback).strip():
        email_str = str(email_fallback).strip()
        vendor_by_email = VendorDetails.objects.filter(email__iexact=email_str).first()
        if vendor_by_email:
            return vendor_by_email

    if not vendor_param:
        return None

    v_str = str(vendor_param).strip().strip("[]'\"")
    if v_str.upper() in ("USR-DEMO", "USR-SYSTEM", "DEMO", "SYSTEM"):
        demo_vendor = VendorDetails.objects.filter(username__in=["USR-DEMO", "USR-SYSTEM", "demo"]).first()
        if not demo_vendor:
            demo_vendor = VendorDetails.objects.filter(email__iexact="system.demo@surplusmarket.com").first()
        if demo_vendor:
            return demo_vendor

    v_clean = v_str[4:].strip() if v_str.upper().startswith("USR-") else v_str
    vendor = None
    if v_clean.isdigit():
        vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
    if not vendor:
        vendor = VendorDetails.objects.filter(email__iexact=v_str).first()
    if not vendor:
        vendor = VendorDetails.objects.filter(username__iexact=v_str).first()
    if not vendor and v_str.upper().startswith("USR-"):
        vendor = VendorDetails.objects.filter(vendor_id__iexact=v_str).first()
    return vendor


@api_view(["GET"])
@permission_classes([AllowAny])
def get_vendor_notifications(request):
    """
    GET /api/notifications/
    Returns paginated notifications for the given vendor.
    Query params: vendor_id, unread (true/false), type (LISTING, RFQ, etc.), page, limit
    """
    from AdminApp.models import VendorNotification
    from .serializers import VendorNotificationSerializer
    from django.core.paginator import Paginator

    vendor_param = (
        request.query_params.get("vendor_id")
        or request.query_params.get("user_id")
        or request.query_params.get("email")
        or request.headers.get("X-Vendor-Id")
        or request.headers.get("X-User-Id")
        or request.headers.get("Vendor-Id")
        or request.headers.get("User-Id")
    )
    if not vendor_param and getattr(request, "user", None) and request.user.is_authenticated:
        vendor_param = request.user.email

    vendor = _resolve_vendor_from_param(vendor_param)
    if not vendor:
        return Response({
            "success": False,
            "message": "Valid vendor_id parameter is required.",
            "results": [],
            "count": 0,
            "unread_count": 0
        }, status=status.HTTP_400_BAD_REQUEST)

    qs = VendorNotification.objects.filter(vendor=vendor).select_related("vendor").order_by("-created_at")

    unread_filter = request.query_params.get("unread")
    if unread_filter is not None:
        if str(unread_filter).lower() in ("true", "1", "t", "yes"):
            qs = qs.filter(is_read=False)
        elif str(unread_filter).lower() in ("false", "0", "f", "no"):
            qs = qs.filter(is_read=True)

    type_filter = request.query_params.get("type")
    if type_filter and type_filter.upper() != "ALL":
        qs = qs.filter(notification_type=type_filter.upper())

    total_count = qs.count()
    unread_count = VendorNotification.objects.filter(vendor=vendor, is_read=False).count()

    page_num = request.query_params.get("page", 1)
    limit = request.query_params.get("limit") or request.query_params.get("page_size", 20)
    try:
        limit = max(1, min(100, int(limit)))
    except (ValueError, TypeError):
        limit = 20

    paginator = Paginator(qs, limit)
    try:
        page_obj = paginator.page(page_num)
    except Exception:
        page_obj = paginator.page(1)

    serializer = VendorNotificationSerializer(page_obj, many=True)
    return Response({
        "success": True,
        "count": total_count,
        "unread_count": unread_count,
        "page": page_obj.number,
        "num_pages": paginator.num_pages,
        "results": serializer.data
    }, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_vendor_unread_count(request):
    """
    GET /api/notifications/unread-count/
    Returns the total unread notification count for the vendor.
    Query param: vendor_id
    """
    from AdminApp.models import VendorNotification

    vendor_param = (
        request.query_params.get("vendor_id")
        or request.query_params.get("user_id")
        or request.query_params.get("email")
        or request.headers.get("X-Vendor-Id")
        or request.headers.get("X-User-Id")
        or request.headers.get("Vendor-Id")
        or request.headers.get("User-Id")
    )
    if not vendor_param and getattr(request, "user", None) and request.user.is_authenticated:
        vendor_param = request.user.email

    vendor = _resolve_vendor_from_param(vendor_param)
    if not vendor:
        return Response({
            "success": False,
            "message": "Valid vendor_id parameter is required.",
            "unread_count": 0
        }, status=status.HTTP_400_BAD_REQUEST)

    unread_count = VendorNotification.objects.filter(vendor=vendor, is_read=False).count()
    return Response({
        "success": True,
        "unread_count": unread_count
    }, status=status.HTTP_200_OK)


@api_view(["POST", "PATCH"])
@permission_classes([AllowAny])
def mark_notification_read(request, pk):
    """
    POST /api/notifications/<int:pk>/mark-read/
    Marks a specific notification as read.
    """
    from AdminApp.models import VendorNotification

    notif = VendorNotification.objects.filter(id=pk).first()
    if not notif:
        return Response({
            "success": False,
            "message": "Notification not found."
        }, status=status.HTTP_404_NOT_FOUND)

    notif.is_read = True
    notif.save(update_fields=["is_read"])
    return Response({
        "success": True,
        "message": "Notification marked as read"
    }, status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([AllowAny])
def mark_all_notifications_read(request):
    """
    POST /api/notifications/mark-all-read/
    Marks all notifications for a vendor as read.
    """
    from AdminApp.models import VendorNotification

    data = request.data if isinstance(request.data, dict) else {}
    vendor_param = (
        data.get("vendor_id")
        or data.get("user_id")
        or request.query_params.get("vendor_id")
        or request.query_params.get("user_id")
        or request.headers.get("X-Vendor-Id")
        or request.headers.get("Vendor-Id")
    )
    if not vendor_param and getattr(request, "user", None) and request.user.is_authenticated:
        vendor_param = request.user.email

    vendor = _resolve_vendor_from_param(vendor_param)
    if not vendor:
        return Response({
            "success": False,
            "message": "Valid vendor_id is required."
        }, status=status.HTTP_400_BAD_REQUEST)

    updated_count = VendorNotification.objects.filter(vendor=vendor, is_read=False).update(is_read=True)
    return Response({
        "success": True,
        "message": "All notifications marked as read",
        "updated_count": updated_count
    }, status=status.HTTP_200_OK)


@api_view(["DELETE", "POST"])
@permission_classes([AllowAny])
def delete_vendor_notification(request, pk):
    """
    DELETE /api/notifications/<int:pk>/ or POST /api/notifications/<int:pk>/delete/
    Deletes/dismisses a notification.
    """
    from AdminApp.models import VendorNotification

    notif = VendorNotification.objects.filter(id=pk).first()
    if not notif:
        return Response({
            "success": False,
            "message": "Notification not found."
        }, status=status.HTTP_404_NOT_FOUND)

    notif.delete()
    return Response({
        "success": True,
        "message": "Notification deleted"
    }, status=status.HTTP_200_OK)


@api_view(["POST", "DELETE"])
@permission_classes([AllowAny])
def clear_all_vendor_notifications(request):
    """
    POST/DELETE /api/notifications/clear-all/
    Permanently deletes all notifications for the specified vendor.
    """
    from AdminApp.models import VendorNotification

    data = request.data if isinstance(request.data, dict) else {}
    vendor_param = (
        data.get("vendor_id")
        or data.get("user_id")
        or data.get("email")
        or request.query_params.get("vendor_id")
        or request.query_params.get("user_id")
        or request.query_params.get("email")
        or request.headers.get("X-Vendor-Id")
        or request.headers.get("X-User-Id")
        or request.headers.get("Vendor-Id")
        or request.headers.get("User-Id")
    )
    if not vendor_param and getattr(request, "user", None) and request.user.is_authenticated:
        vendor_param = request.user.email

    vendor = _resolve_vendor_from_param(vendor_param)
    if not vendor:
        return Response({
            "success": False,
            "message": "Valid vendor_id is required."
        }, status=status.HTTP_400_BAD_REQUEST)

    deleted_count, _ = VendorNotification.objects.filter(vendor=vendor).delete()
    return Response({
        "success": True,
        "message": "All notifications cleared",
        "deleted_count": deleted_count
    }, status=status.HTTP_200_OK)


def _serialize_product_summary(p):
    from AdminApp.models import compute_product_moq

    all_imgs = [img.url for img in p.get_ordered_images() if img.url]
    main_img = all_imgs[0] if all_imgs else None
    return {
        "id": p.id,
        "product_id": p.product_id,
        "product_code": p.product_code or p.product_id,
        "sku": p.product_code or p.model_no or p.product_id,
        "product_name": p.product_name,
        "brand": p.brand_name,
        "model_no": p.model_no,
        "category": {
            "id": p.category.id,
            "name": p.category.name,
            "slug": p.category.slug,
        } if p.category else None,
        "subcategory": {
            "id": p.subcategory.id,
            "name": p.subcategory.name,
            "slug": p.subcategory.slug,
        } if p.subcategory else None,
        "manufacturing_country": p.manufacturing_country or "",
        "inventory_country": getattr(p, "inventory_country", "") or "",
        "inventory_location": p.inventory_location or "",
        "location": p.inventory_location,
        "manufacturing_year": p.manufacturing_year,
        "dimensions": p.dimensions or "",
        "expiry_date": p.expiry_date.isoformat() if p.expiry_date else None,
        "excluded_countries": p.excluded_countries or [],
        "quantity": p.quantity,
        "moq": p.moq if p.moq is not None else compute_product_moq(p.quantity),
        "currency": p.currency,
        "price": str(p.current_price or p.liquidating_price or "0.00"),
        "liquidation_price": str(p.liquidating_price),
        "msrp": str(p.msrp) if p.msrp is not None else None,
        "offer": str(p.offer),
        "description": p.description or "",
        "reason_to_sell": p.reason_to_sell or "",
        "warranty": p.warranty or "",
        "warranty_document": p.warranty_attachment or "",
        "third_party_certificate": p.third_party_certificate,
        "certificate_document": p.third_party_documents or "",
        "date_approved": p.date_approved.isoformat() if p.date_approved else None,
        "views_count": p.views_count,
        "is_featured": p.is_featured,
        "is_best_selling": p.is_best_selling,
        "is_new_arrival": p.is_new_arrival,
        "display_order": p.display_order,
        "featured_order": p.featured_order,
        "best_selling_order": p.best_selling_order,
        "new_arrival_order": p.new_arrival_order,
        "image": main_img,
        "cover_image": main_img,
        "images": all_imgs,
        "seo": p.seo,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }



@api_view(["GET"])
def get_public_products_list(request):
    """
    Public REST API to list products with collection filters and custom sequence ordering.
    Endpoint: GET /api/products/
    Query params:
      ?collection=featured | best_selling | new_arrivals
      ?category=slug
      ?search=query
      ?limit=12&page=1
    """
    from AdminApp.models import Product, ProductImage
    from AdminApp.utils import get_catalog_cache_version
    from django.db.models import Case, When, Value, IntegerField, Q, Prefetch
    from django.core.paginator import Paginator
    from django.core.cache import cache

    vendor_param = request.GET.get("vendor_id") or request.GET.get("vendor") or request.GET.get("user_id")
    status_param = (request.GET.get("status") or "").strip()
    active_param = request.GET.get("active") or request.GET.get("is_active")

    # In-memory query caching for public catalog views (45s TTL, versioned across all workers)
    import hashlib
    cache_key = None
    if not vendor_param:
        cache_ver = get_catalog_cache_version()
        path_hash = hashlib.md5(request.get_full_path().encode("utf-8")).hexdigest()
        cache_key = f"api_pub_prods_v5_{cache_ver}_{path_hash}"
        cached_resp = cache.get(cache_key)
        if cached_resp is not None:
            return _no_cache_response(cached_resp, status.HTTP_200_OK)

    ordered_images_prefetch = Prefetch(
        "images",
        queryset=ProductImage.objects.order_by("-is_cover", "-is_real_photo", "-uploaded_at", "id"),
    )

    if vendor_param:
        vendor_obj = _resolve_vendor_from_param(vendor_param)
        if vendor_obj:
            qs = Product.objects.filter(vendor=vendor_obj).select_related("category", "subcategory").prefetch_related(ordered_images_prefetch)
            if status_param and status_param.lower() != "all":
                qs = qs.filter(enquiry_status__iexact=status_param)
            elif not status_param:
                # Default for /api/products/?vendor_id=... : return ONLY available data (active & approved), not removed/inactive items
                qs = qs.filter(is_active=True, enquiry_status__iexact="APPROVED")
        else:
            qs = Product.objects.none()
    else:
        qs = Product.objects.filter(is_active=True, enquiry_status__iexact="APPROVED").select_related("category", "subcategory").prefetch_related(ordered_images_prefetch)

    if active_param is not None:
        if str(active_param).lower() in ("true", "1", "yes", "active"):
            qs = qs.filter(is_active=True)
        elif str(active_param).lower() in ("false", "0", "no", "inactive"):
            qs = qs.filter(is_active=False)

    collection = (request.GET.get("collection") or request.GET.get("badge") or "").lower()
    order_field = "display_order"

    if collection in ("featured", "featured_deals", "featured-deals"):
        qs = qs.filter(is_featured=True)
        order_field = "featured_order"
    elif collection in ("best_selling", "best-selling", "bestseller", "best_seller"):
        qs = qs.filter(is_best_selling=True)
        order_field = "best_selling_order"
    elif collection in ("new_arrivals", "new-arrivals", "new_arrival", "new"):
        order_field = "new_arrival_order"
        qs = qs  # New Arrivals are determined by approved date (date_approved), not restricted to manual flag
        order_field = "new_arrival_order"

    cat = (request.GET.get("category") or "").strip()
    if cat and cat.lower() not in ("all", "all categories", "any"):
        cat_q = (
            Q(category__slug__iexact=cat)
            | Q(category__name__iexact=cat)
            | Q(subcategory__slug__iexact=cat)
            | Q(subcategory__name__iexact=cat)
        )
        if cat.isdigit():
            cat_q |= Q(category_id=int(cat)) | Q(subcategory_id=int(cat))
        qs = qs.filter(cat_q)

    product_code_q = (request.GET.get("product_code") or request.GET.get("code") or "").strip()
    if product_code_q:
        qs = qs.filter(
            Q(product_code__iexact=product_code_q) |
            Q(model_no__iexact=product_code_q) |
            Q(product_id__iexact=product_code_q)
        )

    slug_q = request.GET.get("slug", "").strip()
    if slug_q:
        # Match trailing SEO code segment (model_no, product_code, or PRO-XXXXX)
        parts = [p for p in slug_q.split("-") if p]
        candidates = {slug_q}
        if parts:
            tail = parts[-1].strip()
            candidates.add(tail)
            if tail.isdigit():
                candidates.add(f"PRO-{tail}")
            if len(parts) >= 2:
                candidates.add("-".join(parts[-2:]))
            if len(parts) >= 3:
                candidates.add("-".join(parts[-3:]))
        slug_filter = Q()
        for cand in candidates:
            slug_filter |= Q(product_code__iexact=cand) | Q(model_no__iexact=cand) | Q(product_id__iexact=cand)
        qs = qs.filter(slug_filter)

    search = request.GET.get("search", "").strip()
    if search:
        from AdminApp.search_engine import get_word_variants
        search_terms = {search.lower()}
        for t in search.split():
            search_terms.update(get_word_variants(t))

        search_q = Q()
        for term in search_terms:
            search_q |= (
                Q(product_name__icontains=term) |
                Q(product_code__icontains=term) |
                Q(product_id__icontains=term) |
                Q(brand_name__icontains=term) |
                Q(model_no__icontains=term) |
                Q(description__icontains=term) |
                Q(category__name__icontains=term) |
                Q(subcategory__name__icontains=term)
            )
        qs = qs.filter(search_q)

    from django.db.models.functions import Coalesce
    if collection in ("new_arrivals", "new-arrivals", "new_arrival", "new"):
        qs = qs.annotate(effective_approved_at=Coalesce("date_approved", "created_at")).order_by("-effective_approved_at", "-created_at", "-id")
    else:
        qs = qs.annotate(
            effective_approved_at=Coalesce("date_approved", "created_at"),
            priority=Case(
                When(**{order_field: 0}, then=Value(999999)),
                default=order_field,
                output_field=IntegerField()
            )
        ).order_by("priority", "-effective_approved_at", "-created_at")
    if False:
        qs.annotate(
        priority=Case(
            When(**{order_field: 0}, then=Value(999999)),
            default=order_field,
            output_field=IntegerField()
        )
    ).order_by("priority", "-created_at")

    page_num = int(request.GET.get("page", 1))
    limit = int(request.GET.get("limit", 20))
    paginator = Paginator(qs, limit)

    try:
        page_obj = paginator.page(page_num)
    except Exception:
        page_obj = paginator.page(1)

    # Available active categories for the current collection (cached 60s, versioned)
    available_categories = []
    if not vendor_param:
        cat_cache_key = f"api_pub_prod_cats_v1_{get_catalog_cache_version()}_{collection or 'all'}"
        available_categories = cache.get(cat_cache_key)
        if available_categories is None:
            from django.db.models import Count as _Count
            cat_base = Product.objects.filter(
                is_active=True,
                enquiry_status__iexact="APPROVED",
                category__isnull=False,
                category__is_active=True,
            )
            if collection in ("featured", "featured_deals", "featured-deals"):
                cat_base = cat_base.filter(is_featured=True)
            elif collection in ("best_selling", "best-selling", "bestseller", "best_seller"):
                cat_base = cat_base.filter(is_best_selling=True)
            cat_rows = (
                cat_base.values("category__id", "category__name", "category__slug")
                .annotate(count=_Count("id"))
                .order_by("-count", "category__name")
            )
            available_categories = [
                {
                    "id": row["category__id"],
                    "name": row["category__name"],
                    "slug": row["category__slug"] or row["category__name"],
                    "count": row["count"],
                }
                for row in cat_rows
                if row.get("category__name")
            ]
            cache.set(cat_cache_key, available_categories, timeout=60)

    resp_data = {
        "success": True,
        "count": paginator.count,
        "total_pages": paginator.num_pages,
        "current_page": page_obj.number,
        "collection": collection or "all",
        "category": cat or "all",
        "available_categories": available_categories,
        "products": [_serialize_product_summary(p) for p in page_obj],
    }
    if cache_key:
        cache.set(cache_key, resp_data, timeout=45)
    return _no_cache_response(resp_data, status.HTTP_200_OK)


@api_view(["GET"])
def get_homepage_collections(request):
    """
    Combined Public REST API returning Featured Deals, Best Selling, and New Arrivals
    in a single lightweight request, pre-sorted by their custom display sequences.
    Endpoint: GET /api/products/collections/
    Cached in-memory for 60 seconds.
    """
    from django.core.cache import cache
    from AdminApp.utils import get_catalog_cache_version
    cat = (request.GET.get("category") or "").strip()
    cat_key = cat.lower() if (cat and cat.lower() not in ("all", "all categories", "any")) else "all"
    cache_key = f"api_pub_homepage_collections_v6_{get_catalog_cache_version()}_{cat_key}"
    cached = cache.get(cache_key)
    if cached is not None:
        return _no_cache_response(cached, status.HTTP_200_OK)

    from AdminApp.models import Product, ProductImage
    from django.db.models import Case, When, Value, IntegerField, Prefetch, Q, Count
    from django.db.models.functions import Coalesce

    ordered_images_prefetch = Prefetch(
        "images",
        queryset=ProductImage.objects.order_by("-is_cover", "-is_real_photo", "-uploaded_at", "id"),
    )
    unfiltered_base = Product.objects.filter(is_active=True, enquiry_status__iexact="APPROVED")
    cat_rows = (
        unfiltered_base.filter(category__isnull=False, category__is_active=True)
        .values("category__id", "category__name", "category__slug")
        .annotate(count=Count("id"))
        .order_by("-count", "category__name")
    )
    available_categories = [
        {
            "id": row["category__id"],
            "name": row["category__name"],
            "slug": row["category__slug"] or row["category__name"],
            "count": row["count"],
        }
        for row in cat_rows
        if row.get("category__name")
    ]

    base_qs = unfiltered_base.select_related("category", "subcategory").prefetch_related(ordered_images_prefetch)
    if cat_key != "all":
        cat_q = (
            Q(category__slug__iexact=cat)
            | Q(category__name__iexact=cat)
            | Q(subcategory__slug__iexact=cat)
            | Q(subcategory__name__iexact=cat)
        )
        if cat.isdigit():
            cat_q |= Q(category_id=int(cat)) | Q(subcategory_id=int(cat))
        base_qs = base_qs.filter(cat_q)

    feat_qs = base_qs.filter(is_featured=True).annotate(
        p=Case(When(featured_order=0, then=Value(999999)), default="featured_order", output_field=IntegerField())
    ).order_by("p", "-created_at")[:12]

    best_qs = base_qs.filter(is_best_selling=True).annotate(
        p=Case(When(best_selling_order=0, then=Value(999999)), default="best_selling_order", output_field=IntegerField())
    ).order_by("p", "-created_at")[:12]

    new_qs = base_qs.annotate(effective_approved_at=Coalesce("date_approved", "created_at")).order_by("-effective_approved_at", "-created_at", "-id")[:12]

    resp_data = {
        "success": True,
        "category": cat_key,
        "available_categories": available_categories,
        "featured_deals": [_serialize_product_summary(p) for p in feat_qs],
        "best_selling": [_serialize_product_summary(p) for p in best_qs],
        "new_arrivals": [_serialize_product_summary(p) for p in new_qs],
    }
    cache.set(cache_key, resp_data, timeout=60)
    return _no_cache_response(resp_data, status.HTTP_200_OK)


def _format_typesense_hit(hit):
    """
    Normalizes a Typesense search hit into the standard unified listing payload.
    """
    doc = hit.get("document", {})
    item_type = doc.get("item_type", "product")
    is_lot = doc.get("is_lot", False)
    db_id = doc.get("db_id")
    title = doc.get("title", "")
    brand = doc.get("brand", "")
    category = doc.get("category", "")
    subcategory = doc.get("subcategory", "")
    condition = doc.get("condition", "")
    location = doc.get("inventory_location") or doc.get("location", "")
    inventory_country = doc.get("inventory_country", "")
    price = doc.get("price", 0.0)
    msrp = doc.get("msrp", 0.0)
    currency = doc.get("currency", "USD")
    image = doc.get("image", "")
    images = doc.get("images", [])
    listing_url = doc.get("listing_url", "")
    quantity = doc.get("quantity", 1)

    highlights = hit.get("highlights", [])
    highlight_text = ""
    if highlights:
        for h in highlights:
            if h.get("snippet"):
                highlight_text = h["snippet"]
                break

    from AdminApp.models import compute_product_moq
    from AdminApp.seo_utils import get_product_seo
    product_seo = (
        get_product_seo({
            "product_name": title,
            "product_code": doc.get("product_code") or doc.get("sku") or "",
            "brand": brand,
            "category": {"name": category, "slug": doc.get("category_slug", "")},
            "subcategory": {"name": subcategory},
            "model_no": doc.get("model_no", ""),
            "description": doc.get("description", ""),
            "quantity": quantity,
            "inventory_country": inventory_country,
            "manufacturing_country": doc.get("manufacturing_country", ""),
        })
        if not is_lot
        else None
    )

    return {
        "id": db_id,
        "typesense_id": doc.get("id"),
        "item_type": item_type,
        "is_lot": is_lot,
        "title": title,
        "product_name": title,
        "description": doc.get("description", ""),
        "brand": brand,
        "model_no": doc.get("model_no", ""),
        "product_code": (doc.get("product_code") or doc.get("sku") or "") if not is_lot else "",
        "sku": doc.get("sku", ""),
        "category": category,
        "subcategory": subcategory,
        "condition": condition,
        "location": location,
        "inventory_location": location,
        "inventory_country": inventory_country,
        "country": doc.get("country") or inventory_country,
        "manufacturing_country": doc.get("manufacturing_country", ""),
        "price": price,
        "liquidation_price": doc.get("liquidation_price") or doc.get("liquidating_price") or price,
        "msrp": msrp,
        "offer": doc.get("offer", ""),
        "open_for_offers": bool(doc.get("open_for_offers", False)),
        "sale_method": doc.get("sale_method", ""),
        "currency": currency,
        "quantity": quantity,
        "estQty": quantity,
        "moq": 1 if is_lot else (int(doc["moq"]) if doc.get("moq") is not None else compute_product_moq(quantity)),
        "pallet_count": doc.get("pallet_count", 0),
        "pallets": doc.get("pallet_count", 0),
        "distinct_skus": doc.get("distinct_skus", 1),
        "unit_type": doc.get("unit_type", "units"),
        "image": image,
        "cover_image": image,
        "images": images,
        "listing_url": listing_url,
        "is_featured": doc.get("is_featured", False),
        "is_best_selling": doc.get("is_best_selling", False),
        "is_new_arrival": doc.get("is_new_arrival", False),
        "seo": product_seo,
        "highlight": highlight_text,
        "text_match": hit.get("text_match", 0),
    }


def _fallback_postgresql_search(query_text, entity_type, page, limit, category, subcategory, brand, condition, country, min_usd, max_usd, sort_by):
    """
    Zero-downtime PostgreSQL source-of-truth fallback when Typesense is unavailable.
    Enhanced with enterprise semantic intent extraction, location market matching
    (Dubai, UAE, Saudi Arabia, KSA, India), synonym cluster expansion, and multi-field ranking.
    """
    from AdminApp.models import Product, Lot, compute_product_moq
    from AdminApp.search_engine import extract_search_intent
    from django.db.models import Q

    results = []

    # Parse search intent from query
    intent = extract_search_intent(query_text) if query_text else {
        "tokens": [], "token_variants": [], "target_countries": [],
        "target_cities": [], "inferred_categories": [], "cleaned_query": "",
        "location_detected": None, "is_lot": False
    }

    product_tokens = intent.get("tokens", [])
    token_variants = intent.get("token_variants", [])
    inferred_categories = intent.get("inferred_categories", [])
    target_countries = intent.get("target_countries", [])
    target_cities = intent.get("target_cities", [])
    cleaned_query = intent.get("cleaned_query", "")

    # Build location query
    loc_q = Q()
    if country:
        loc_q |= Q(inventory_country__icontains=country) | Q(inventory_location__icontains=country)
    for c in target_countries:
        loc_q |= Q(inventory_country__icontains=c) | Q(inventory_location__icontains=c)
    for city in target_cities:
        loc_q |= Q(inventory_location__icontains=city)

    # Build product text search query
    def build_text_q(tokens_to_match, is_lot_model=False):
        t_q = Q()
        if not tokens_to_match:
            return t_q

        for tok in tokens_to_match:
            if is_lot_model:
                t_q |= (
                    Q(title__icontains=tok) |
                    Q(description__icontains=tok) |
                    Q(key_brands_included__icontains=tok) |
                    Q(lot_number__icontains=tok)
                )
            else:
                t_q |= (
                    Q(product_name__icontains=tok) |
                    Q(product_code__icontains=tok) |
                    Q(product_id__icontains=tok) |
                    Q(brand_name__icontains=tok) |
                    Q(model_no__icontains=tok) |
                    Q(description__icontains=tok) |
                    Q(category__name__icontains=tok) |
                    Q(subcategory__name__icontains=tok)
                )
        return t_q

    # 1. Products
    if entity_type in ("all", "product"):
        base_p = Product.objects.filter(is_active=True, enquiry_status__iexact="APPROVED").select_related("category", "subcategory").prefetch_related("images")

        # Explicit filters
        if category:
            base_p = base_p.filter(Q(category__name__icontains=category) | Q(category__slug__iexact=category))
        if subcategory:
            base_p = base_p.filter(Q(subcategory__name__icontains=subcategory) | Q(subcategory__slug__iexact=subcategory))
        if brand:
            base_p = base_p.filter(brand_name__icontains=brand)
        if condition:
            base_p = base_p.filter(condition__icontains=condition)
        if min_usd is not None:
            base_p = base_p.filter(liquidating_price__gte=min_usd)
        if max_usd is not None:
            base_p = base_p.filter(liquidating_price__lte=max_usd)

        # Matched product IDs in priority order
        seen_p_ids = set()
        ranked_products = []

        if query_text:
            text_q = build_text_q(product_tokens + token_variants[:10], is_lot_model=False)

            # Priority 1: Matches BOTH product terms AND target location
            if text_q and loc_q:
                p1_qs = base_p.filter(text_q & loc_q)
                for p in p1_qs[:80]:
                    if p.id not in seen_p_ids:
                        seen_p_ids.add(p.id)
                        ranked_products.append(p)

            # Priority 2: Matches product terms directly
            if text_q:
                p2_qs = base_p.filter(text_q)
                for p in p2_qs[:80]:
                    if p.id not in seen_p_ids:
                        seen_p_ids.add(p.id)
                        ranked_products.append(p)

            # Priority 3: Matches inferred categories AND target location
            if inferred_categories and loc_q:
                cat_q = Q()
                for c_name in inferred_categories:
                    cat_q |= Q(category__name__icontains=c_name)
                p3_qs = base_p.filter(cat_q & loc_q)
                for p in p3_qs[:50]:
                    if p.id not in seen_p_ids:
                        seen_p_ids.add(p.id)
                        ranked_products.append(p)

            # Priority 4: If location was searched alone (e.g. "Dubai" or "UAE")
            if loc_q and not product_tokens:
                p4_qs = base_p.filter(loc_q)
                for p in p4_qs[:80]:
                    if p.id not in seen_p_ids:
                        seen_p_ids.add(p.id)
                        ranked_products.append(p)

            # Fallback exact raw query substring match if still empty
            if not ranked_products and cleaned_query:
                fallback_qs = base_p.filter(
                    Q(product_name__icontains=cleaned_query) |
                    Q(description__icontains=cleaned_query)
                )
                for p in fallback_qs[:50]:
                    if p.id not in seen_p_ids:
                        seen_p_ids.add(p.id)
                        ranked_products.append(p)
        else:
            p_qs = base_p
            if loc_q:
                p_qs = p_qs.filter(loc_q)
            ranked_products = list(p_qs[:100])

        for p in ranked_products[:100]:
            all_imgs = [img.url for img in p.get_ordered_images() if getattr(img, "url", None)]
            main_img = all_imgs[0] if all_imgs else ""
            results.append({
                "id": p.id,
                "typesense_id": f"product_{p.id}",
                "item_type": "product",
                "is_lot": False,
                "title": p.product_name,
                "product_name": p.product_name,
                "description": p.description or "",
                "brand": p.brand_name or "",
                "model_no": p.model_no or "",
                "product_code": p.product_code or p.product_id or "",
                "sku": p.product_code or p.model_no or p.product_id or "",
                "category": p.category.name if p.category else "",
                "subcategory": p.subcategory.name if p.subcategory else "",
                "location": p.inventory_location or "",
                "inventory_location": p.inventory_location or "",
                "inventory_country": getattr(p, "inventory_country", "") or "",
                "country": getattr(p, "inventory_country", "") or "",
                "manufacturing_country": p.manufacturing_country or "",
                "price": float(p.current_price or p.liquidating_price or 0.0),
                "liquidation_price": float(p.liquidating_price or 0.0),
                "msrp": float(p.msrp or 0.0),
                "currency": p.currency or "USD",
                "quantity": p.quantity or 1,
                "estQty": p.quantity or 1,
                "moq": p.moq if p.moq is not None else compute_product_moq(p.quantity),
                "pallet_count": 0,
                "pallets": 0,
                "distinct_skus": 1,
                "unit_type": "units",
                "image": main_img,
                "cover_image": main_img,
                "images": all_imgs,
                "listing_url": f"/product/{p.product_id or p.id}",
                "product_id": p.product_id or "",
                "seo": p.seo,
                "is_featured": bool(p.is_featured),
                "is_best_selling": bool(p.is_best_selling),
                "is_new_arrival": bool(p.is_new_arrival),
                "created_at": int(p.created_at.timestamp()) if p.created_at else 0,
                "text_match": 100,
            })

    # 2. Lots
    if entity_type in ("all", "lot"):
        base_l = Lot.objects.filter(is_active=True, enquiry_status__iexact="approved").defer("raw_data")

        if brand:
            base_l = base_l.filter(key_brands_included__icontains=brand)
        if condition:
            base_l = base_l.filter(condition__icontains=condition)

        seen_l_ids = set()
        ranked_lots = []

        if query_text:
            text_q_l = build_text_q(product_tokens + token_variants[:10], is_lot_model=True)

            # Priority 1: Text match & location match
            if text_q_l and loc_q:
                l1_qs = base_l.filter(text_q_l & loc_q)
                for lot in l1_qs[:50]:
                    if lot.id not in seen_l_ids:
                        seen_l_ids.add(lot.id)
                        ranked_lots.append(lot)

            # Priority 2: Text match
            if text_q_l:
                l2_qs = base_l.filter(text_q_l)
                for lot in l2_qs[:50]:
                    if lot.id not in seen_l_ids:
                        seen_l_ids.add(lot.id)
                        ranked_lots.append(lot)

            # Priority 3: Location match
            if loc_q and not product_tokens:
                l3_qs = base_l.filter(loc_q)
                for lot in l3_qs[:50]:
                    if lot.id not in seen_l_ids:
                        seen_l_ids.add(lot.id)
                        ranked_lots.append(lot)

            # Fallback
            if not ranked_lots and cleaned_query:
                fallback_l = base_l.filter(
                    Q(title__icontains=cleaned_query) |
                    Q(description__icontains=cleaned_query) |
                    Q(key_brands_included__icontains=cleaned_query)
                )
                for lot in fallback_l[:50]:
                    if lot.id not in seen_l_ids:
                        seen_l_ids.add(lot.id)
                        ranked_lots.append(lot)
        else:
            l_qs = base_l
            if loc_q:
                l_qs = l_qs.filter(loc_q)
            ranked_lots = list(l_qs[:100])

        for lot in ranked_lots[:100]:
            imgs = lot.get_ordered_warehouse_images()
            main_img = imgs[0] if imgs else ""
            cat_name = ""
            if isinstance(lot.category_allocations, list) and lot.category_allocations:
                first_cat = lot.category_allocations[0]
                if isinstance(first_cat, dict):
                    cat_name = first_cat.get("category_name") or first_cat.get("category") or first_cat.get("name") or cat_name
                elif isinstance(first_cat, str) and first_cat.strip():
                    cat_name = first_cat.strip()
            elif isinstance(lot.category_allocations, dict):
                cat_name = lot.category_allocations.get("category_name") or lot.category_allocations.get("category") or lot.category_allocations.get("name") or cat_name
            inv_country = getattr(lot, "inventory_country", "") or ""
            is_open_for_offers = bool(lot.open_for_offers)
            results.append({
                "id": lot.id,
                "typesense_id": f"lot_{lot.id}",
                "item_type": "lot",
                "is_lot": True,
                "title": lot.title or f"Lot #{lot.lot_number}",
                "product_name": lot.title or "",
                "description": lot.description or "",
                "brand": lot.key_brands_included or "",
                "model_no": "",
                "category": cat_name,
                "subcategory": "",
                "condition": lot.condition or "",
                "location": lot.inventory_location or "",
                "inventory_location": lot.inventory_location or "",
                "inventory_country": inv_country,
                "country": inv_country,
                "price": round(float(lot.total_est_retail_value_msrp or 0.0), 3) if is_open_for_offers else round(float(lot.ask_price_surplus_payout or 0.0), 3),
                "liquidation_price": 0.0 if is_open_for_offers else float(lot.ask_price_surplus_payout or 0.0),
                "msrp": float(lot.total_est_retail_value_msrp or 0.0),
                "offer": str(lot.offer or ""),
                "open_for_offers": is_open_for_offers,
                "sale_method": getattr(lot, "sale_method", "") or ("offer" if is_open_for_offers else ""),
                "currency": lot.currency or "USD",
                "quantity": int(lot.total_units_quantity or 0),
                "estQty": int(lot.total_units_quantity or 0),
                "moq": 1,
                "pallet_count": int(lot.pallet_count or 0),
                "pallets": int(lot.pallet_count or 0),
                "distinct_skus": int(lot.number_of_distinct_skus or 1),
                "unit_type": lot.primary_unit_type or "units",
                "image": main_img,
                "cover_image": main_img,
                "images": imgs,
                "listing_url": f"/lots/{lot.lot_number or lot.id}",
                "lot_number": lot.lot_number or "",
                "is_featured": False,
                "is_best_selling": False,
                "is_new_arrival": False,
                "created_at": int(lot.created_at.timestamp()) if lot.created_at else 0,
                "text_match": 100,
            })

    total_count = len(results)
    start_idx = (page - 1) * limit
    paged_results = results[start_idx:start_idx + limit]
    return paged_results, total_count


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def typesense_search_view(request):
    """
    Intelligent Search API backed by Typesense with automatic PostgreSQL fallback.
    Supports typo-tolerant prefix searching, multi-currency normalization,
    rule-based natural language constraint extraction, and faceted categorization.
    Endpoint: GET /api/search/ or POST /api/search/
    """
    from AdminApp.typesense_service import (
        is_typesense_available,
        get_typesense_client,
        get_collection_name,
        to_usd,
    )
    from AdminApp.typesense_query_parser import TypesenseQueryParser

    if request.method == "POST":
        data = request.data
    else:
        data = request.query_params

    raw_query = (data.get("q") or data.get("query") or "").strip()
    entity_type = (data.get("type") or data.get("entity_type") or "all").strip().lower()

    try:
        page = max(1, int(data.get("page", 1) or 1))
    except (ValueError, TypeError):
        page = 1

    try:
        limit = int(data.get("limit") or data.get("per_page") or 20)
    except (ValueError, TypeError):
        limit = 20
    limit = max(1, min(limit, 100))

    # Filters
    category_param = (data.get("category") or "").strip()
    subcategory_param = (data.get("subcategory") or "").strip()
    brand_param = (data.get("brand") or "").strip()
    condition_param = (data.get("condition") or "").strip()
    country_param = (data.get("country") or "").strip()
    city_param = (data.get("city") or "").strip()
    currency_param = (data.get("currency") or "USD").strip().upper()
    min_price_param = data.get("min_price")
    max_price_param = data.get("max_price")
    sort_by_param = (data.get("sort_by") or "").strip()

    # Rule-Based Natural Language Query Parsing
    parsed_intent = TypesenseQueryParser.parse(raw_query) if raw_query else {
        "cleaned_query": "",
        "is_lot": None,
        "currency": None,
        "min_price": None,
        "max_price": None,
        "min_price_usd": None,
        "max_price_usd": None,
        "location": None,
        "brand": None,
        "condition": None,
        "category": None,
        "has_warranty": None,
        "has_filters": False,
    }

    # Query text: use cleaned query if NLP stripped conversational phrases, or raw query
    query_text = parsed_intent.get("cleaned_query") if parsed_intent.get("has_filters") else raw_query
    if not query_text:
        query_text = "*"

    # Resolve entity type
    if entity_type == "all" and parsed_intent.get("is_lot") is True:
        target_entity = "lot"
    else:
        target_entity = entity_type

    # Multi-currency price normalization to USD
    min_usd = None
    if min_price_param not in (None, ""):
        try:
            min_usd = to_usd(float(min_price_param), currency_param)
        except (ValueError, TypeError):
            pass
    elif parsed_intent.get("min_price_usd") is not None:
        min_usd = parsed_intent["min_price_usd"]

    max_usd = None
    if max_price_param not in (None, ""):
        try:
            max_usd = to_usd(float(max_price_param), currency_param)
        except (ValueError, TypeError):
            pass
    elif parsed_intent.get("max_price_usd") is not None:
        max_usd = parsed_intent["max_price_usd"]

    # Active filters
    active_cat = category_param or parsed_intent.get("category") or ""
    active_subcat = subcategory_param or ""
    active_brand = brand_param or parsed_intent.get("brand") or ""
    active_cond = condition_param or parsed_intent.get("condition") or ""
    active_country = country_param or parsed_intent.get("location") or ""
    active_city = city_param or ""

    # Check Typesense availability
    is_healthy, _ = is_typesense_available()

    if is_healthy:
        try:
            client = get_typesense_client()
            coll_name = get_collection_name()

            filter_clauses = ["is_active:=true", "enquiry_status:=[APPROVED, approved]"]

            if target_entity == "product":
                filter_clauses.append("is_lot:=false")
            elif target_entity == "lot":
                filter_clauses.append("is_lot:=true")

            if active_cat:
                escaped_cat = active_cat.replace("`", "")
                filter_clauses.append(f"(category:={escaped_cat} || category_slug:={escaped_cat})")

            if active_subcat:
                escaped_subcat = active_subcat.replace("`", "")
                filter_clauses.append(f"(subcategory:={escaped_subcat} || subcategory_slug:={escaped_subcat})")

            if active_brand:
                escaped_brand = active_brand.replace("`", "")
                filter_clauses.append(f"brand:={escaped_brand}")

            if active_cond:
                escaped_cond = active_cond.replace("`", "")
                filter_clauses.append(f"condition:={escaped_cond}")

            # Location market & country filters
            target_countries = parsed_intent.get("target_countries", [])
            target_cities = parsed_intent.get("target_cities", [])
            if target_countries or target_cities:
                loc_filters = []
                for c in target_countries:
                    escaped_c = c.replace("`", "")
                    loc_filters.append(f"country:={escaped_c}")
                    loc_filters.append(f"inventory_country:={escaped_c}")
                for city in target_cities:
                    escaped_city = city.replace("`", "")
                    loc_filters.append(f"city:={escaped_city}")
                    loc_filters.append(f"location:={escaped_city}")
                if loc_filters:
                    filter_clauses.append(f"({' || '.join(loc_filters)})")
            elif active_country:
                escaped_country = active_country.replace("`", "")
                filter_clauses.append(f"(country:={escaped_country} || inventory_country:={escaped_country})")

            if active_city and not target_cities:
                escaped_city = active_city.replace("`", "")
                filter_clauses.append(f"city:={escaped_city}")

            # Price filter in USD
            if min_usd is not None and max_usd is not None:
                filter_clauses.append(f"price_usd:[{min_usd}..{max_usd}]")
            elif min_usd is not None:
                filter_clauses.append(f"price_usd:>={min_usd}")
            elif max_usd is not None:
                filter_clauses.append(f"price_usd:<={max_usd}")

            filter_by_str = " && ".join(filter_clauses)

            # Sort parameters
            sort_by = "created_at:desc"
            if sort_by_param in ("price:asc", "price_asc", "low_to_high"):
                sort_by = "price_usd:asc"
            elif sort_by_param in ("price:desc", "price_desc", "high_to_low"):
                sort_by = "price_usd:desc"
            elif sort_by_param in ("views", "views_count:desc", "popular"):
                sort_by = "views_count:desc"
            elif query_text != "*":
                sort_by = "_text_match:desc,created_at:desc"

            search_params = {
                "q": query_text,
                "query_by": "title,product_name,description,brand,category,subcategory,model_no,sku,location,country,city",
                "query_by_weights": "4,4,2,3,3,3,3,3,2,2,2",
                "prefix": "true",
                "num_typos": "2",
                "drop_tokens_threshold": 1,
                "filter_by": filter_by_str,
                "page": page,
                "per_page": limit,
                "sort_by": sort_by,
                "facet_by": "category,brand,condition,country,currency,item_type",
                "max_facet_values": 20,
            }

            resp = client.collections[coll_name].documents.search(search_params)

            hits = resp.get("hits", [])
            results = [_format_typesense_hit(h) for h in hits]
            total_count = resp.get("found", len(results))
            total_pages = max(1, (total_count + limit - 1) // limit)

            # Format facet counts
            facets_dict = {}
            for fc in resp.get("facet_counts", []):
                fname = fc.get("field_name")
                counts = [{"value": c.get("value"), "count": c.get("count")} for c in fc.get("counts", [])]
                facets_dict[fname] = counts

            return _no_cache_response({
                "success": True,
                "engine": "typesense",
                "query": raw_query,
                "count": total_count,
                "total_results": total_count,
                "total_pages": total_pages,
                "current_page": page,
                "per_page": limit,
                "parsed_intent": parsed_intent,
                "facets": facets_dict,
                "results": results,
                "products": results,  # Backwards compatibility
            }, status.HTTP_200_OK)

        except Exception as e:
            logger.warning(f"Typesense query execution failed: {e}. Falling back to PostgreSQL.")

    # PostgreSQL Source-of-truth Fallback
    results, total_count = _fallback_postgresql_search(
        query_text=query_text if query_text != "*" else "",
        entity_type=target_entity,
        page=page,
        limit=limit,
        category=active_cat,
        subcategory=active_subcat,
        brand=active_brand,
        condition=active_cond,
        country=active_country,
        min_usd=min_usd,
        max_usd=max_usd,
        sort_by=sort_by_param
    )
    total_pages = max(1, (total_count + limit - 1) // limit)

    return _no_cache_response({
        "success": True,
        "engine": "postgresql_fallback",
        "query": raw_query,
        "count": total_count,
        "total_results": total_count,
        "total_pages": total_pages,
        "current_page": page,
        "per_page": limit,
        "parsed_intent": parsed_intent,
        "facets": {},
        "results": results,
        "products": results,
    }, status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([AllowAny])
def typesense_suggestions_view(request):
    """
    Ultra-fast autocomplete suggestions endpoint for search input debouncing.
    Endpoint: GET /api/search/suggestions/?q=ser&limit=6
    """
    from AdminApp.typesense_service import (
        is_typesense_available,
        get_typesense_client,
        get_collection_name,
    )

    q = (request.GET.get("q") or request.GET.get("query") or "").strip()
    try:
        limit = int(request.GET.get("limit", 6))
    except (ValueError, TypeError):
        limit = 6
    limit = max(1, min(limit, 20))

    if len(q) < 2:
        return Response({"success": True, "suggestions": []}, status=status.HTTP_200_OK)

    from django.core.cache import cache
    from AdminApp.utils import get_catalog_cache_version
    cache_key = f"api_sugg_v2_{get_catalog_cache_version()}_{q.lower()}_{limit}"
    cached_sugg = cache.get(cache_key)
    if cached_sugg is not None:
        return _no_cache_response(cached_sugg, status.HTTP_200_OK)

    is_healthy, _ = is_typesense_available()
    if is_healthy:
        try:
            client = get_typesense_client()
            coll_name = get_collection_name()

            resp = client.collections[coll_name].documents.search({
                "q": q,
                "query_by": "title,product_name,brand,category,model_no",
                "prefix": "true",
                "per_page": limit,
                "filter_by": "is_active:=true && enquiry_status:=[APPROVED, approved]",
            })

            suggestions = []
            for hit in resp.get("hits", []):
                doc = hit.get("document", {})
                suggestions.append({
                    "id": doc.get("db_id"),
                    "title": doc.get("title", ""),
                    "item_type": doc.get("item_type", "product"),
                    "is_lot": doc.get("is_lot", False),
                    "category": doc.get("category", ""),
                    "brand": doc.get("brand", ""),
                    "price": doc.get("price", 0.0),
                    "currency": doc.get("currency", "USD"),
                    "image": doc.get("image", ""),
                    "url": doc.get("listing_url", ""),
                })

            resp_data = {
                "success": True,
                "engine": "typesense",
                "query": q,
                "suggestions": suggestions,
            }
            cache.set(cache_key, resp_data, timeout=60)
            return _no_cache_response(resp_data, status.HTTP_200_OK)

        except Exception as e:
            logger.warning(f"Typesense suggestions failed: {e}. Falling back to PostgreSQL.")

    # PostgreSQL suggestions fallback
    from AdminApp.models import Product, Lot
    from django.db.models import Q

    suggestions = []
    p_qs = Product.objects.filter(
        is_active=True, enquiry_status__iexact="APPROVED"
    ).filter(
        Q(product_name__icontains=q) | Q(brand_name__icontains=q)
    ).select_related("category").prefetch_related("images")[:limit]

    for p in p_qs:
        all_imgs = [img.url for img in p.get_ordered_images() if getattr(img, "url", None)]
        main_img = all_imgs[0] if all_imgs else ""
        suggestions.append({
            "id": p.id,
            "title": p.product_name,
            "item_type": "product",
            "is_lot": False,
            "category": p.category.name if p.category else "",
            "brand": p.brand_name or "",
            "price": float(p.liquidating_price or p.current_price or 0.0),
            "currency": p.currency or "USD",
            "image": main_img,
            "url": f"/product/{p.product_id or p.id}",
        })

    if len(suggestions) < limit:
        remaining = limit - len(suggestions)
        l_qs = Lot.objects.filter(
            is_active=True, enquiry_status__iexact="approved"
        ).filter(
            Q(title__icontains=q) | Q(key_brands_included__icontains=q)
        ).defer("raw_data")[:remaining]

        for lot in l_qs:
            imgs = lot.get_ordered_warehouse_images()
            main_img = imgs[0] if imgs else ""
            cat_name = ""
            if isinstance(lot.category_allocations, list) and lot.category_allocations:
                first_cat = lot.category_allocations[0]
                if isinstance(first_cat, dict):
                    cat_name = first_cat.get("category_name") or first_cat.get("category") or first_cat.get("name") or cat_name
                elif isinstance(first_cat, str) and first_cat.strip():
                    cat_name = first_cat.strip()
            elif isinstance(lot.category_allocations, dict):
                cat_name = lot.category_allocations.get("category_name") or lot.category_allocations.get("category") or lot.category_allocations.get("name") or cat_name
            inv_country = getattr(lot, "inventory_country", "") or ""
            suggestions.append({
                "id": lot.id,
                "title": lot.title or f"Lot #{lot.lot_number}",
                "item_type": "lot",
                "is_lot": True,
                "category": cat_name,
                "brand": lot.key_brands_included or "",
                "location": lot.inventory_location or "",
                "inventory_location": lot.inventory_location or "",
                "inventory_country": inv_country,
                "country": inv_country,
                "pallet_count": int(lot.pallet_count or 0),
                "pallets": int(lot.pallet_count or 0),
                "open_for_offers": bool(lot.open_for_offers),
                "price": round(float(lot.total_est_retail_value_msrp or 0.0), 3) if lot.open_for_offers else round(float(lot.ask_price_surplus_payout or 0.0), 3),
                "liquidation_price": 0.0 if lot.open_for_offers else float(lot.ask_price_surplus_payout or 0.0),
                "currency": lot.currency or "USD",
                "image": main_img,
                "url": f"/lots/{lot.lot_number or lot.id}",
            })

    resp_data = {
        "success": True,
        "engine": "postgresql_fallback",
        "query": q,
        "suggestions": suggestions,
    }
    cache.set(cache_key, resp_data, timeout=60)
    return _no_cache_response(resp_data, status.HTTP_200_OK)


# Backwards compatibility alias
semantic_search_products = typesense_search_view


def newsletter_blog_image_view(request, blog_id):
    """
    Serves an Outlook- and Gmail-compatible JPEG thumbnail for a BlogPost
    (converts .webp / oversized PNG images into lightweight cached JPEGs).
    """
    from django.core.cache import cache
    from django.http import HttpResponse, HttpResponseNotFound
    from AdminApp.models import BlogPost
    from AdminApp.services import EmailService

    cache_key = f"newsletter_blog_jpg_v1_{blog_id}"
    img_bytes = cache.get(cache_key)
    if img_bytes is None:
        blog = BlogPost.objects.filter(id=blog_id).only(
            "id", "newsletter_image", "image", "featured_image_url"
        ).first()
        if not blog:
            return HttpResponseNotFound("Blog not found")

        backend_base = EmailService.get_backend_url()
        raw_url = ""
        for candidate in (
            getattr(blog, "newsletter_image", None),
            getattr(blog, "image", None),
            getattr(blog, "featured_image_url", None),
        ):
            if not candidate:
                continue
            try:
                u = candidate.url if hasattr(candidate, "url") else str(candidate)
            except Exception:
                u = ""
            u = str(u or "").strip()
            if u:
                if not u.startswith(("http://", "https://")):
                    u = f"{backend_base}{u if u.startswith('/') else '/' + u}"
                raw_url = u
                break

        asset = None
        if raw_url:
            asset = EmailService._load_email_image_asset(
                raw_url, prefer_jpeg=True, max_size=(640, 520)
            )
        if not asset:
            asset = EmailService._load_email_image_asset(
                f"{backend_base}/static/images/newsletter_hero_bg.jpg",
                prefer_jpeg=True,
                max_size=(640, 520),
            )
        if not asset:
            return HttpResponseNotFound("Image unavailable")

        img_bytes = asset[0]
        cache.set(cache_key, img_bytes, timeout=86400)

    response = HttpResponse(img_bytes, content_type="image/jpeg")
    response["Cache-Control"] = "public, max-age=86400"
    response["Access-Control-Allow-Origin"] = "*"
    return response




