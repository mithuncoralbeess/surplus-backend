"""
Shared Buyer <-> Product/Lot Matching Engine (0-100 score + reasons).

Reused by:
  - P1 Admin Insights (reports/insights.py)
  - P2 Seller Insights (api/seller_insights.py, aggregate/anonymised counts only)
  - P4 Buyer Alerts (AdminApp/buyer_alerts.py)

Zero schema migrations: scores against existing VendorDetails, WhatsAppAlertSubscriber,
Product, Lot, RfqEnquiry / RfqEnquiryItem, and optional ProductEmbedding records.
"""

import hashlib
import json
import math
import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone

GCC_COUNTRIES = {
    "uae", "united arab emirates", "dubai", "abu dhabi", "sharjah",
    "saudi arabia", "ksa", "riyadh", "jeddah",
    "qatar", "doha", "kuwait", "oman", "muscat", "bahrain", "manama", "gcc", "middle east",
}

REGION_GROUPS = {
    "gcc": GCC_COUNTRIES,
    "middle east": GCC_COUNTRIES,
    "europe": {"uk", "united kingdom", "germany", "france", "italy", "spain", "netherlands", "poland", "eu", "europe"},
    "asia": {"india", "china", "japan", "singapore", "malaysia", "vietnam", "thailand", "south korea", "asia"},
    "north america": {"usa", "us", "united states", "canada", "mexico", "north america"},
}


def _norm(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val or "").strip().lower())


def _parse_str_list(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                pass
        return [p.strip() for p in s.split(",") if p.strip()]
    return []


def _category_tokens(cats: Iterable[str]) -> set:
    tokens = set()
    for c in cats:
        n = _norm(c)
        if not n or n in ("-", "general", "all", "none"):
            continue
        tokens.add(n)
        for part in re.split(r"[/,&|>]+", n):
            p = part.strip()
            if len(p) >= 3:
                tokens.add(p)
    return tokens


def extract_item_profile(item: Any) -> Dict[str, Any]:
    """Normalize a Product or Lot instance into a compact scoring profile."""
    from AdminApp.models import Lot, Product

    if isinstance(item, Lot):
        cats = []
        if isinstance(item.category_allocations, list):
            for alloc in item.category_allocations:
                if isinstance(alloc, dict):
                    cname = alloc.get("category_name") or alloc.get("category") or alloc.get("subcategory")
                    if cname:
                        cats.append(str(cname).strip())
                elif isinstance(alloc, str) and alloc.strip():
                    cats.append(alloc.strip())
        if "raw_data" not in item.get_deferred_fields() and isinstance(item.raw_data, dict):
            for k in ("category", "subcategory", "product_category"):
                v = item.raw_data.get(k)
                if v:
                    cats.append(str(v).strip())

        msrp = float(item.total_est_retail_value_msrp or 0)
        ask = float(item.ask_price_surplus_payout or 0)
        offer_pct = 0.0
        if msrp > 0 and 0 < ask < msrp:
            offer_pct = round(((msrp - ask) / msrp) * 100.0, 2)
        elif item.offer:
            m = re.search(r"(\d+(?:\.\d+)?)", str(item.offer))
            if m:
                offer_pct = float(m.group(1))

        brands = [b.strip() for b in re.split(r"[,;/|]+", str(item.key_brands_included or "")) if b.strip()]
        region = item.inventory_country or item.inventory_location or ""
        price_val = ask or msrp
        return {
            "item_type": "lot",
            "item_id": item.id,
            "code": item.lot_number or f"LOT-{item.id}",
            "title": item.title or item.lot_number or f"Lot #{item.id}",
            "categories": list(dict.fromkeys([c for c in cats if c])),
            "category_name": cats[0] if cats else "Bulk Lots",
            "brands": brands,
            "region": str(region).strip(),
            "offer": offer_pct,
            "price": price_val,
            "currency": item.currency or "USD",
            "is_approved": str(item.enquiry_status or "").lower() == "approved" and bool(item.is_active),
            "created_at": item.created_at,
        }

    # Product (default)
    cats = []
    if getattr(item, "category", None):
        cats.append(item.category.name)
    if getattr(item, "subcategory", None):
        cats.append(item.subcategory.name)

    msrp = float(item.msrp or 0)
    liq = float(item.liquidating_price or 0)
    buyer_price = float(item.current_price or liq or 0)
    offer_pct = float(item.offer or 0)
    if offer_pct <= 0 and msrp > 0 and 0 < liq < msrp:
        offer_pct = round(((msrp - liq) / msrp) * 100.0, 2)

    region = item.inventory_country or item.manufacturing_country or item.inventory_location or ""
    brands = [str(item.brand_name).strip()] if getattr(item, "brand_name", "") else []
    return {
        "item_type": "product" if isinstance(item, Product) else "item",
        "item_id": item.id,
        "code": getattr(item, "product_id", "") or f"PRD-{item.id}",
        "title": getattr(item, "product_name", "") or f"Product #{item.id}",
        "categories": list(dict.fromkeys([c for c in cats if c])),
        "category_name": cats[0] if cats else "Surplus Inventory",
        "brands": brands,
        "region": str(region).strip(),
        "offer": offer_pct,
        "price": buyer_price,
        "currency": getattr(item, "currency", "USD") or "USD",
        "is_approved": str(getattr(item, "enquiry_status", "")).upper() == "APPROVED" and bool(getattr(item, "is_active", False)),
        "created_at": getattr(item, "created_at", None),
    }


def _match_region(buyer_regions: List[str], item_region: str) -> Tuple[int, str]:
    item_r = _norm(item_region)
    if not item_r or not buyer_regions:
        return 0, ""

    for br in buyer_regions:
        b = _norm(br)
        if not b or b in ("none", "-"):
            continue
        if b == "worldwide" or b == "global" or b == "all":
            return 10, "worldwide preference"
        if b == item_r or b in item_r or item_r in b:
            return 20, f"region: {item_region}"
        for group_name, members in REGION_GROUPS.items():
            if (b == group_name or b in members) and (item_r == group_name or item_r in members):
                return 15, f"region group: {group_name.upper()}"
    return 0, ""


def _cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na <= 0 or nb <= 0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def _load_rfq_affinity_map() -> Dict[str, Dict[str, Any]]:
    """
    Loads buyer RFQ history in 1 query, keyed by 'id:<vendor_id>' and 'email:<lower_email>'.
    """
    cache_key = "matching_rfq_affinity_map_v1"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    from AdminApp.models import RfqEnquiryItem

    affinity: Dict[str, Dict[str, Any]] = {}
    recent_cutoff = timezone.now() - timedelta(days=180)
    rows = (
        RfqEnquiryItem.objects.select_related("rfq", "product")
        .filter(rfq__created_at__gte=recent_cutoff)
        .values_list(
            "rfq__buyer_id",
            "rfq__email",
            "category",
            "title",
            "product__brand_name",
            "rfq__created_at",
        )
    )
    for buyer_id, email, cat, title, brand, created_at in rows:
        keys = []
        if buyer_id:
            keys.append(f"id:{buyer_id}")
        if email:
            keys.append(f"email:{str(email).strip().lower()}")
        for k in keys:
            entry = affinity.setdefault(
                k, {"categories": set(), "tokens": set(), "last_rfq_at": None}
            )
            if cat:
                entry["categories"].add(_norm(cat))
            if brand:
                entry["tokens"].add(_norm(brand))
            if title:
                for tok in re.findall(r"[a-z0-9]{3,}", str(title).lower()):
                    entry["tokens"].add(tok)
            if created_at and (entry["last_rfq_at"] is None or created_at > entry["last_rfq_at"]):
                entry["last_rfq_at"] = created_at

    cache.set(cache_key, affinity, timeout=180)
    return affinity


def _score_normalized_buyer(
    buyer_profile: Dict[str, Any],
    item_profile: Dict[str, Any],
    rfq_affinity: Optional[Dict[str, Dict[str, Any]]] = None,
    embedding_bonus: int = 0,
) -> Dict[str, Any]:
    s = 0
    reasons: List[str] = []

    item_cats = item_profile.get("categories") or []
    item_cat_tokens = _category_tokens(item_cats)
    buyer_cats = buyer_profile.get("categories") or []
    buyer_cat_tokens = _category_tokens(buyer_cats)

    matched_cats = []
    if "all" in {_norm(c) for c in buyer_cats}:
        s += 30
        reasons.append("category: all")
    elif item_cat_tokens and buyer_cat_tokens:
        overlap = item_cat_tokens.intersection(buyer_cat_tokens)
        if overlap:
            s += 45
            matched_cats = sorted(overlap)
            reasons.append(f"category: {item_profile.get('category_name') or matched_cats[0]}")
        else:
            # Substring token match fallback
            for bc in buyer_cat_tokens:
                if any(bc in ic or ic in bc for ic in item_cat_tokens):
                    s += 35
                    reasons.append(f"category: {item_profile.get('category_name')}")
                    break

    reg_pts, reg_reason = _match_region(buyer_profile.get("regions") or [], item_profile.get("region") or "")
    if reg_pts > 0:
        s += reg_pts
        if reg_reason:
            reasons.append(reg_reason)

    item_offer = float(item_profile.get("offer") or 0)
    min_disc = float(buyer_profile.get("min_discount") or 0)
    meets_discount_gate = True
    if min_disc > 0:
        meets_discount_gate = item_offer >= min_disc
        if meets_discount_gate:
            s += 10
            reasons.append(f"{item_offer:.0f}% off (>= {min_disc:.0f}% min)")
    elif item_offer >= 25:
        s += 10
        reasons.append(f"{item_offer:.0f}% off")

    # Past RFQ demand affinity
    rfq_entry = None
    if rfq_affinity:
        if buyer_profile.get("vendor_id"):
            rfq_entry = rfq_affinity.get(f"id:{buyer_profile['vendor_id']}")
        if not rfq_entry and buyer_profile.get("email"):
            rfq_entry = rfq_affinity.get(f"email:{_norm(buyer_profile['email'])}")

    if rfq_entry:
        past_cats = rfq_entry.get("categories") or set()
        past_tokens = rfq_entry.get("tokens") or set()
        brand_tokens = {_norm(b) for b in (item_profile.get("brands") or []) if _norm(b)}
        cat_hit = bool(item_cat_tokens.intersection(past_cats)) or any(
            ic in pc or pc in ic for ic in item_cat_tokens for pc in past_cats
        )
        brand_hit = bool(brand_tokens.intersection(past_tokens))
        if cat_hit or brand_hit:
            s += 20
            reasons.append("past RFQ in category/brand" if (cat_hit and brand_hit) else ("past RFQ in category" if cat_hit else "past RFQ for brand"))

    # Recency / activity tie-breaker (+5)
    now = timezone.now()
    recency_cutoff = now - timedelta(days=60)
    updated_at = buyer_profile.get("updated_at")
    last_rfq = rfq_entry.get("last_rfq_at") if rfq_entry else None
    if (updated_at and updated_at >= recency_cutoff) or (last_rfq and last_rfq >= recency_cutoff):
        s += 5
        reasons.append("active buyer")

    if embedding_bonus > 0:
        s += min(15, embedding_bonus)
        reasons.append("semantic similarity")

    return {
        "score": min(100, s),
        "reasons": reasons,
        "meets_discount_gate": meets_discount_gate,
    }


def score(buyer: Any, item: Any, rfq_affinity: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """
    Score how well a buyer (VendorDetails or WhatsAppAlertSubscriber) fits an item (Product or Lot),
    returning {"buyer": buyer, "score": 0..100, "reasons": [...], "meets_discount_gate": bool}.
    """
    from AdminApp.models import WhatsAppAlertSubscriber

    item_profile = item if isinstance(item, dict) else extract_item_profile(item)
    if rfq_affinity is None:
        rfq_affinity = _load_rfq_affinity_map()

    if isinstance(buyer, WhatsAppAlertSubscriber):
        buyer_profile = {
            "subscriber_id": buyer.id,
            "vendor_id": None,
            "name": buyer.name,
            "company_name": buyer.company_name,
            "email": buyer.email,
            "phone": buyer.phone,
            "categories": _parse_str_list(buyer.categories),
            "regions": [buyer.preferred_location] if buyer.preferred_location else [],
            "min_discount": buyer.min_discount_pct or 0,
            "updated_at": buyer.updated_at or buyer.created_at,
        }
    else:
        buyer_profile = {
            "subscriber_id": None,
            "vendor_id": getattr(buyer, "id", None),
            "name": getattr(buyer, "full_name", "") or getattr(buyer, "username", ""),
            "company_name": getattr(buyer, "company_name", ""),
            "email": getattr(buyer, "email", ""),
            "phone": getattr(buyer, "mobile_number", ""),
            "categories": getattr(buyer, "category_interested_list", []) or _parse_str_list(getattr(buyer, "category_interested", [])),
            "regions": [getattr(buyer, "country", ""), getattr(buyer, "business_location", "")],
            "min_discount": 0,
            "updated_at": getattr(buyer, "updated_at", None) or getattr(buyer, "created_at", None),
        }

    res = _score_normalized_buyer(buyer_profile, item_profile, rfq_affinity=rfq_affinity)
    return {
        "buyer": buyer,
        "score": res["score"],
        "reasons": res["reasons"],
        "meets_discount_gate": res["meets_discount_gate"],
    }


def _collect_merged_buyers(opt_in_only: bool = False) -> List[Dict[str, Any]]:
    """
    Collect active WhatsAppAlertSubscriber records and (unless opt_in_only=True)
    active VendorDetails BUYER/BOTH records, deduplicated by email/phone.
    """
    from AdminApp.models import VendorDetails, WhatsAppAlertSubscriber

    cache_key = f"matching_merged_buyers_v1_{int(opt_in_only)}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    profiles: List[Dict[str, Any]] = []
    seen_emails = set()
    seen_phones = set()

    subs = list(WhatsAppAlertSubscriber.objects.filter(is_active=True))
    vendor_by_email: Dict[str, Any] = {}
    if subs and not opt_in_only:
        sub_emails = [str(s.email).strip().lower() for s in subs if s.email]
        if sub_emails:
            for v in VendorDetails.objects.filter(status=True, email__in=sub_emails).only(
                "id", "email", "mobile_number", "country", "business_location", "category_interested", "company_name", "full_name", "updated_at"
            ):
                vendor_by_email[_norm(v.email)] = v

    for sub in subs:
        em = _norm(sub.email)
        ph = re.sub(r"[^\d]", "", str(sub.phone or ""))
        linked_v = vendor_by_email.get(em)
        cats = _parse_str_list(sub.categories)
        if linked_v:
            for c in linked_v.category_interested_list:
                if c not in cats:
                    cats.append(c)
        regions = [sub.preferred_location] if sub.preferred_location else []
        if linked_v:
            for r in (linked_v.country, linked_v.business_location):
                if r and r not in regions:
                    regions.append(r)

        if em:
            seen_emails.add(em)
        if ph:
            seen_phones.add(ph)

        profiles.append({
            "kind": "subscriber",
            "subscriber": sub,
            "subscriber_id": sub.id,
            "vendor": linked_v,
            "vendor_id": linked_v.id if linked_v else None,
            "name": sub.name or (linked_v.full_name if linked_v else "") or "Subscriber",
            "company_name": sub.company_name or (linked_v.company_name if linked_v else ""),
            "email": sub.email or (linked_v.email if linked_v else ""),
            "phone": sub.phone or (linked_v.mobile_number if linked_v else ""),
            "categories": cats,
            "regions": regions,
            "min_discount": sub.min_discount_pct or 0,
            "opt_in": True,
            "updated_at": sub.updated_at or sub.created_at,
        })

    if not opt_in_only:
        buyers_qs = VendorDetails.objects.filter(
            status=True, user_type__in=["BUYER", "BOTH"]
        ).only(
            "id", "username", "full_name", "company_name", "email", "mobile_number",
            "country", "business_location", "category_interested", "updated_at", "created_at",
        )
        for v in buyers_qs:
            em = _norm(v.email)
            ph = re.sub(r"[^\d]", "", str(v.mobile_number or ""))
            if (em and em in seen_emails) or (ph and ph in seen_phones):
                continue
            if em:
                seen_emails.add(em)
            if ph:
                seen_phones.add(ph)
            profiles.append({
                "kind": "vendor",
                "subscriber": None,
                "subscriber_id": None,
                "vendor": v,
                "vendor_id": v.id,
                "name": v.full_name or v.username,
                "company_name": v.company_name or "",
                "email": v.email or "",
                "phone": v.mobile_number or "",
                "categories": v.category_interested_list,
                "regions": [v.country or "", v.business_location or ""],
                "min_discount": 0,
                "opt_in": False,
                "updated_at": v.updated_at or v.created_at,
            })

    cache.set(cache_key, profiles, timeout=120)
    return profiles


def top_buyers_for(
    item: Any,
    n: int = 20,
    min_score: int = 20,
    opt_in_only: bool = False,
) -> List[Dict[str, Any]]:
    """
    Return the top `n` buyers/subscribers matching `item` (Product or Lot),
    sorted descending by match score.
    """
    item_profile = item if isinstance(item, dict) else extract_item_profile(item)
    rfq_affinity = _load_rfq_affinity_map()
    buyers = _collect_merged_buyers(opt_in_only=opt_in_only)

    matches = []
    for bp in buyers:
        res = _score_normalized_buyer(bp, item_profile, rfq_affinity=rfq_affinity)
        if res["score"] < min_score:
            continue
        if opt_in_only and not res["meets_discount_gate"]:
            continue
        matches.append({
            "kind": bp["kind"],
            "subscriber": bp["subscriber"],
            "subscriber_id": bp["subscriber_id"],
            "vendor": bp["vendor"],
            "vendor_id": bp["vendor_id"],
            "name": bp["name"],
            "company_name": bp["company_name"],
            "email": bp["email"],
            "phone": bp["phone"],
            "opt_in": bp["opt_in"],
            "min_discount_pct": bp["min_discount"],
            "score": res["score"],
            "reasons": res["reasons"],
            "meets_discount_gate": res["meets_discount_gate"],
        })

    matches.sort(key=lambda x: (x["score"], 1 if x["opt_in"] else 0), reverse=True)
    return matches[:n]


def top_sellers_for(category_name: str, n: int = 20) -> List[Dict[str, Any]]:
    """
    P1 Admin Insights helper: find sellers who supply or cover `category_name`
    to recruit supply for under-supplied categories or open RFQs.
    """
    from AdminApp.models import Lot, Product, VendorDetails

    cat_tok = _norm(category_name)
    if not cat_tok:
        return []

    cat_hash = hashlib.md5(cat_tok.encode("utf-8")).hexdigest()[:12]
    cache_key = f"matching_top_sellers_{cat_hash}_{n}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    snapshot_key = "matching_sellers_snapshot_v1"
    snapshot = cache.get(snapshot_key)
    if snapshot is None:
        prod_cat_counts: Dict[int, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for row in Product.objects.filter(
            vendor_id__isnull=False, category__isnull=False
        ).values("vendor_id", "category__name").annotate(cnt=Count("id")):
            cname = _norm(row["category__name"])
            if cname:
                prod_cat_counts[row["vendor_id"]][cname] += row["cnt"]

        lot_counts = {
            row["vendor_id"]: row["cnt"]
            for row in Lot.objects.filter(vendor_id__isnull=False)
            .values("vendor_id")
            .annotate(cnt=Count("id"))
        }

        sellers = list(
            VendorDetails.objects.filter(status=True, user_type__in=["SELLER", "BOTH"]).only(
                "id", "username", "full_name", "company_name", "email", "mobile_number",
                "country", "business_location", "category_interested", "business_type",
            )
        )
        snapshot = {
            "sellers": [
                {
                    "id": s.id,
                    "vendor_id": s.vendor_id,
                    "name": s.company_name or s.full_name or s.username,
                    "contact_name": s.full_name or s.username,
                    "email": s.email,
                    "phone": s.mobile_number,
                    "country": s.country or s.business_location or "",
                    "business_type": s.business_type or "",
                    "categories": s.category_interested_list,
                    "prod_by_cat": dict(prod_cat_counts.get(s.id, {})),
                    "total_lots": lot_counts.get(s.id, 0),
                }
                for s in sellers
            ]
        }
        cache.set(snapshot_key, snapshot, timeout=180)

    ranked = []
    for s in snapshot["sellers"]:
        cats = s["categories"]
        cat_match = any(cat_tok in _norm(c) or _norm(c) in cat_tok for c in cats)
        p_cnt = sum(
            cnt for cname, cnt in s["prod_by_cat"].items()
            if cat_tok in cname or cname in cat_tok
        )
        l_cnt = s["total_lots"]
        if not cat_match and p_cnt == 0:
            continue

        score_val = (45 if cat_match else 0) + min(35, p_cnt * 10) + min(20, l_cnt * 5)
        reasons = []
        if cat_match:
            reasons.append(f"listed category: {category_name}")
        if p_cnt > 0:
            reasons.append(f"{p_cnt} product(s) in category")
        if l_cnt > 0:
            reasons.append(f"{l_cnt} lot(s) submitted")

        ranked.append({
            "vendor_id": s["id"],
            "user_code": s["vendor_id"],
            "name": s["name"],
            "contact_name": s["contact_name"],
            "email": s["email"],
            "phone": s["phone"],
            "country": s["country"],
            "business_type": s["business_type"],
            "products_in_category": p_cnt,
            "total_lots": l_cnt,
            "score": min(100, score_val),
            "reasons": reasons,
        })

    ranked.sort(key=lambda x: (x["score"], x["products_in_category"]), reverse=True)
    result = ranked[:n]
    cache.set(cache_key, result, timeout=180)
    return result


def demand_for_seller(vendor, min_score: int = 35) -> Dict[str, Any]:
    """
    P2 Seller-facing Insights (STRICTLY aggregate/anonymised counts & nudges).
    Never returns buyer names, emails, phones, or company names.
    """
    from AdminApp.models import Lot, Product, RfqEnquiryItem

    cache_key = f"matching_seller_demand_v1_{vendor.id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    rfq_affinity = _load_rfq_affinity_map()
    buyers = _collect_merged_buyers(opt_in_only=False)

    seller_products = list(
        Product.objects.filter(vendor=vendor)
        .select_related("category", "subcategory")
        .only(
            "id", "product_id", "product_name", "category__name", "subcategory__name",
            "brand_name", "inventory_country", "manufacturing_country", "inventory_location",
            "msrp", "liquidating_price", "current_price", "offer", "currency",
            "enquiry_status", "is_active", "created_at",
        )
        .order_by("-created_at")[:30]
    )
    seller_lots = list(
        Lot.objects.filter(vendor=vendor)
        .defer("raw_data")
        .order_by("-created_at")[:20]
    )

    seller_categories = set(vendor.category_interested_list)
    for p in seller_products:
        if p.category_id and p.category:
            seller_categories.add(p.category.name)
    for l in seller_lots:
        if l.category_name:
            seller_categories.add(l.category_name)

    seller_cat_tokens = _category_tokens(seller_categories)

    # Aggregate unique active buyers interested in seller's categories + region breakdown
    matched_buyer_keys = set()
    gcc_count = 0
    region_counts: Dict[str, int] = defaultdict(int)
    discount_30_plus_count = 0

    for bp in buyers:
        b_tokens = _category_tokens(bp.get("categories") or [])
        has_all = "all" in {_norm(c) for c in (bp.get("categories") or [])}
        overlap = bool(seller_cat_tokens and b_tokens.intersection(seller_cat_tokens))
        if not has_all and not overlap:
            continue
        b_key = f"{bp['kind']}:{bp['subscriber_id'] or bp['vendor_id']}"
        if b_key in matched_buyer_keys:
            continue
        matched_buyer_keys.add(b_key)

        regs = [_norm(r) for r in (bp.get("regions") or []) if _norm(r)]
        if any(r in GCC_COUNTRIES for r in regs):
            gcc_count += 1
            region_counts["GCC"] += 1
        elif regs:
            top_r = next((r for r in (bp.get("regions") or []) if r), "International")
            region_counts[str(top_r).strip()] += 1
        if float(bp.get("min_discount") or 0) <= 30:
            discount_30_plus_count += 1

    # Per-listing matching buyer counts
    listings_signals = []
    for p in seller_products:
        ip = extract_item_profile(p)
        cnt = 0
        for bp in buyers:
            res = _score_normalized_buyer(bp, ip, rfq_affinity=rfq_affinity)
            if res["score"] >= min_score:
                cnt += 1
        status_label = "live" if ip["is_approved"] else str(p.enquiry_status).lower()
        listings_signals.append({
            "item_type": "product",
            "item_id": p.id,
            "code": ip["code"],
            "title": ip["title"],
            "category": ip["category_name"],
            "offer_pct": ip["offer"],
            "status": status_label,
            "is_approved": ip["is_approved"],
            "matching_buyers_count": cnt,
            "signal": (
                f"{cnt} matching buyer{'s' if cnt != 1 else ''}"
                + ("" if ip["is_approved"] else " — approve/publish to reach them")
            ),
        })

    for l in seller_lots:
        ip = extract_item_profile(l)
        cnt = 0
        for bp in buyers:
            res = _score_normalized_buyer(bp, ip, rfq_affinity=rfq_affinity)
            if res["score"] >= min_score:
                cnt += 1
        status_label = "live" if ip["is_approved"] else str(l.enquiry_status).lower()
        listings_signals.append({
            "item_type": "lot",
            "item_id": l.id,
            "code": ip["code"],
            "title": ip["title"],
            "category": ip["category_name"],
            "offer_pct": ip["offer"],
            "status": status_label,
            "is_approved": ip["is_approved"],
            "matching_buyers_count": cnt,
            "signal": (
                f"{cnt} matching buyer{'s' if cnt != 1 else ''}"
                + ("" if ip["is_approved"] else " — publish to reach them")
            ),
        })

    # Hot RFQ categories the seller hasn't listed yet (nudge supply)
    recent_cutoff = timezone.now() - timedelta(days=30)
    open_rfq_cats = list(
        RfqEnquiryItem.objects.filter(rfq__created_at__gte=recent_cutoff)
        .exclude(category="")
        .values("category")
        .annotate(rfq_count=Count("id"))
        .order_by("-rfq_count")[:10]
    )
    unlisted_demand = [
        {"category": r["category"], "recent_requests": r["rfq_count"]}
        for r in open_rfq_cats
        if _norm(r["category"]) not in seller_cat_tokens
    ][:3]

    total_buyers = len(matched_buyer_keys)
    nudges = []
    if total_buyers > 0:
        nudges.append(f"{total_buyers} buyer{'s' if total_buyers != 1 else ''} in your categories are actively sourcing.")
    if gcc_count > 0:
        nudges.append(f"{gcc_count} buyer{'s' if gcc_count != 1 else ''} in the GCC are looking for stock in your categories this month.")
    if discount_30_plus_count > 0:
        nudges.append(f"Listings priced >=30% off MSRP match {discount_30_plus_count} active alert threshold(s) for faster buyer reach.")
    for u in unlisted_demand:
        nudges.append(f"Buyers requested '{u['category']}' ({u['recent_requests']} recent RFQ line(s)) — consider listing stock in this category.")

    top_regions = [
        {"region": reg, "buyers_count": cnt}
        for reg, cnt in sorted(region_counts.items(), key=lambda kv: kv[1], reverse=True)[:5]
    ]

    result = {
        "seller_id": vendor.vendor_id,
        "categories": sorted(seller_categories),
        "summary": {
            "active_matching_buyers": total_buyers,
            "gcc_buyers_count": gcc_count,
            "regional_breakdown": top_regions,
            "unlisted_demand_categories": unlisted_demand,
            "nudges": nudges,
        },
        "listings": listings_signals,
    }
    cache.set(cache_key, result, timeout=120)
    return result
