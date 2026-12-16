from rest_framework import serializers
from .models import AdminDetails, VendorDetails
from .password_policy import enforce_admin_password_policy


class AdminRegisterSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150, required=False, allow_blank=True)
    full_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    fullname = serializers.CharField(max_length=255, required=False, allow_blank=True)
    email = serializers.EmailField()
    firstname = serializers.CharField(max_length=150, required=False, allow_blank=True)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    lastname = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    confirm_password = serializers.CharField(write_only=True, required=False, allow_blank=True)
    confirm_pass = serializers.CharField(write_only=True, required=False, allow_blank=True)
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)

    def validate(self, attrs):
        import re
        email = attrs.get("email", "").strip().lower()
        if not email:
            raise serializers.ValidationError({"email": "Email is required."})

        # Resolve password
        raw_password = attrs.get("password")
        confirm_pass = attrs.get("confirm_password") or attrs.get("confirm_pass")
        password = confirm_pass or raw_password
        if not password:
            raise serializers.ValidationError({"password": "Password is required."})

        if raw_password and confirm_pass and raw_password != confirm_pass:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})

        # Enforce latest password policy
        enforce_admin_password_policy(password, field_name="password")

        attrs["resolved_password"] = password

        # Resolve full name
        full_name = (
            attrs.get("full_name") or
            attrs.get("fullname") or
            f"{attrs.get('firstname', '')} {attrs.get('lastname', '')}".strip() or
            f"{attrs.get('first_name', '')} {attrs.get('last_name', '')}".strip()
        )
        attrs["resolved_full_name"] = full_name

        # Resolve username
        username = attrs.get("username", "").strip()
        if not username:
            base = ""
            if full_name:
                base = re.sub(r"[^a-zA-Z0-9_]", "", full_name.lower().replace(" ", "_"))
            if not base and email:
                base = re.sub(r"[^a-zA-Z0-9_]", "", email.split("@")[0].lower())
            if not base:
                base = "admin"
            base = base[:20]
            candidate_uname = base
            counter = 1
            while AdminDetails.objects.filter(username=candidate_uname).exists():
                candidate_uname = f"{base[:15]}_{counter}"
                counter += 1
            username = candidate_uname
        elif AdminDetails.objects.filter(username=username).exists():
            raise serializers.ValidationError({"username": "Username is already taken."})

        attrs["resolved_username"] = username

        if AdminDetails.objects.filter(email=email).exists():
            raise serializers.ValidationError({"email": "Email is already registered."})

        return attrs


class AdminLoginSerializer(serializers.Serializer):
    user_email = serializers.CharField(required=False)
    email = serializers.CharField(required=False)
    username = serializers.CharField(required=False)
    user_pass = serializers.CharField(write_only=True, required=False)
    password = serializers.CharField(write_only=True, required=False)

    def validate(self, attrs):
        identifier = attrs.get("user_email") or attrs.get("email") or attrs.get("username")
        password = attrs.get("user_pass") or attrs.get("password")

        if not identifier:
            raise serializers.ValidationError({"email": "Email or Username is required."})
        if not password:
            raise serializers.ValidationError({"password": "Password is required."})

        attrs["resolved_identifier"] = identifier
        attrs["resolved_password"] = password
        return attrs


class AdminDetailsSerializer(serializers.ModelSerializer):
    admin_id = serializers.CharField(read_only=True)
    formatted_id = serializers.CharField(read_only=True)

    class Meta:
        model = AdminDetails
        fields = [
            "id",
            "admin_id",
            "formatted_id",
            "username",
            "full_name",
            "email",
            "account_type",
            "status",
            "session_version",
            "web_is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "admin_id", "formatted_id", "session_version", "created_at", "updated_at"]


class VendorRegisterSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    mobile_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    confirm_password = serializers.CharField(write_only=True, required=False)
    confirm_pass = serializers.CharField(write_only=True, required=False)
    password = serializers.CharField(write_only=True, required=False)

    def validate(self, attrs):
        username = attrs.get("username")
        email = attrs.get("email")

        # Resolve password
        password = attrs.get("confirm_password") or attrs.get("confirm_pass") or attrs.get("password")
        if not password:
            raise serializers.ValidationError({"password": "Password is required."})
        attrs["resolved_password"] = password

        attrs["resolved_mobile_number"] = attrs.get("mobile_number", "")

        if VendorDetails.objects.filter(username=username).exists():
            raise serializers.ValidationError({"username": "Username is already taken."})
        if VendorDetails.objects.filter(email=email).exists():
            raise serializers.ValidationError({"email": "Email is already registered."})

        return attrs


class VendorDetailsSerializer(serializers.ModelSerializer):
    vendor_id = serializers.CharField(read_only=True)
    formatted_id = serializers.CharField(read_only=True)
    first_name = serializers.CharField(read_only=True)
    last_name = serializers.CharField(read_only=True)
    profile_completion_percentage = serializers.IntegerField(read_only=True)
    is_profile_complete = serializers.BooleanField(read_only=True)
    missing_fields_labels = serializers.SerializerMethodField()

    def get_missing_fields_labels(self, obj):
        details = obj.get_profile_completion_details()
        return details.get("missing_fields_labels", [])

    class Meta:
        model = VendorDetails
        fields = [
            "id",
            "vendor_id",
            "formatted_id",
            "username",
            "email",
            "full_name",
            "first_name",
            "last_name",
            "mobile_number",
            "country",
            "company_name",
            "account_entity_type",
            "business_location",
            "business_address",
            "tax_registration_number",
            "business_type",
            "category_interested",
            "user_type",
            "status",
            "session_version",
            "profile_completion_percentage",
            "is_profile_complete",
            "missing_fields_labels",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id", "vendor_id", "formatted_id", "first_name", "last_name", "session_version",
            "profile_completion_percentage", "is_profile_complete",
            "missing_fields_labels", "created_at", "updated_at"
        ]



class SuperAdminPasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField()


class SuperAdminVerifyOTPSerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp = serializers.CharField(max_length=6, min_length=6)
    new_password = serializers.CharField(write_only=True)
    confirm_password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        if attrs.get("new_password") != attrs.get("confirm_password"):
            raise serializers.ValidationError({"password": "Passwords do not match."})
        enforce_admin_password_policy(attrs.get("new_password"), field_name="new_password")
        return attrs


class ContentPageSerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()
    seo = serializers.SerializerMethodField()

    class Meta:
        from .models import ContentPage
        model = ContentPage
        fields = [
            "id",
            "title",
            "slug",
            "category",
            "content",
            "components",
            "seo",
            "focus_keyphrase",
            "meta_title",
            "meta_description",
            "meta_keywords",
            "canonical_url",
            "robots_index",
            "robots_follow",
            "robots_advanced",
            "og_title",
            "og_description",
            "og_image",
            "twitter_title",
            "twitter_description",
            "twitter_image",
            "schema_type",
            "structured_data",
            "status",
            "is_active",
            "show_in_header",
            "show_in_footer",
            "sort_order",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "created_by_name"]
        extra_kwargs = {
            "focus_keyphrase": {"required": False, "allow_blank": True},
            "meta_title": {"required": False, "allow_blank": True},
            "meta_description": {"required": False, "allow_blank": True},
            "meta_keywords": {"required": False, "allow_blank": True},
            "canonical_url": {"required": False, "allow_blank": True},
            "robots_index": {"required": False, "allow_blank": True},
            "robots_follow": {"required": False, "allow_blank": True},
            "robots_advanced": {"required": False, "allow_blank": True},
            "og_title": {"required": False, "allow_blank": True},
            "og_description": {"required": False, "allow_blank": True},
            "og_image": {"required": False, "allow_blank": True},
            "twitter_title": {"required": False, "allow_blank": True},
            "twitter_description": {"required": False, "allow_blank": True},
            "twitter_image": {"required": False, "allow_blank": True},
            "schema_type": {"required": False, "allow_blank": True},
            "structured_data": {"required": False, "allow_blank": True},
        }

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.username
        return "System Admin"

    def get_seo(self, obj):
        return {
            "focus_keyphrase": obj.focus_keyphrase or "",
            "meta_title": obj.meta_title or obj.title or "",
            "meta_description": obj.meta_description or "",
            "meta_keywords": obj.meta_keywords or "",
            "canonical_url": obj.canonical_url or f"https://surplusmarket.com/{obj.slug}/",
            "robots_index": obj.robots_index or "index",
            "robots_follow": obj.robots_follow or "follow",
            "robots_advanced": obj.robots_advanced or "",
            "og_title": obj.og_title or "",
            "og_description": obj.og_description or "",
            "og_image": obj.og_image or "",
            "twitter_title": obj.twitter_title or "",
            "twitter_description": obj.twitter_description or "",
            "twitter_image": obj.twitter_image or "",
            "schema_type": obj.schema_type or "WebPage",
            "structured_data": obj.structured_data or "",
        }

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data = data.copy()
            if "seo" in data and isinstance(data["seo"], dict):
                seo_dict = data.pop("seo")
                for key, val in seo_dict.items():
                    if key not in data:
                        data[key] = val
            if "structured_data" in data and isinstance(data["structured_data"], (dict, list)):
                import json
                data["structured_data"] = json.dumps(data["structured_data"])
        return super().to_internal_value(data)




class SellerProductEnquirySerializer(serializers.ModelSerializer):
    created_at_formatted = serializers.SerializerMethodField()

    class Meta:
        from .models import SellerProductEnquiry
        model = SellerProductEnquiry
        fields = [
            "id",
            "product_id",
            "status",
            "raw_data",
            "created_at",
            "created_at_formatted",
            "updated_at",
        ]
        read_only_fields = ["id", "product_id", "created_at", "created_at_formatted", "updated_at"]

    def get_created_at_formatted(self, obj):
        return obj.created_at.strftime("%b %d, %Y %H:%M") if obj.created_at else ""


class LotSerializer(serializers.ModelSerializer):
    created_at_formatted = serializers.SerializerMethodField()
    file_url = serializers.SerializerMethodField()
    products = serializers.SerializerMethodField()
    vendor_id = serializers.SerializerMethodField()
    manifest_data = serializers.SerializerMethodField()
    warehouse_images = serializers.SerializerMethodField()
    third_party_documents = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    cover_image = serializers.SerializerMethodField()
    open_for_offers = serializers.BooleanField(required=False, default=False)
    sales_method = serializers.CharField(source="sale_method", required=False, allow_blank=True)
    listing_title = serializers.CharField(source="title", required=False, allow_blank=True)
    lot_description_and_notes = serializers.CharField(source="description", required=False, allow_blank=True)

    class Meta:
        from .models import Lot
        model = Lot
        fields = [
            "id",
            "vendor_id",
            "lot_number",
            "title",
            "listing_title",
            "description",
            "lot_description_and_notes",
            "key_brands_included",
            "category_allocations",
            "condition",
            "source_type",
            "inventory_stock_age",
            "third_party_certificate_available",
            "third_party_documents",
            "inventory_location",
            "inventory_country",
            "inventory_city",
            "number_of_distinct_skus",
            "total_units_quantity",
            "primary_unit_type",
            "total_weight",
            "load_type",
            "shipping_size",
            "lot_size",
            "pallet_count",
            "shipping_terms",
            "currency",
            "total_est_retail_value_msrp",
            "ask_price_surplus_payout",
            "offer",
            "open_for_offers",
            "excluded_export_countries",
            "sale_method",
            "sales_method",
            "file",
            "file_url",
            "warehouse_images",
            "image",
            "cover_image",
            "products",
            "manifest_data",
            "enquiry_status",
            "active_status",
            "is_active",
            "views_count",
            "created_at",
            "created_at_formatted",
            "updated_at",
        ]
        read_only_fields = ["id", "lot_number", "file_url", "image", "cover_image", "manifest_data", "created_at", "created_at_formatted", "updated_at"]

    def get_vendor_id(self, obj):
        if hasattr(obj, 'formatted_vendor_id') and obj.formatted_vendor_id:
            return obj.formatted_vendor_id
        if hasattr(obj, 'vendor') and obj.vendor:
            return obj.vendor.user_id
        return ""

    def _get_cleaned_manifest_items(self, obj):
        """Helper to parse and clean manifest items once, shared between products and manifest_data."""
        if hasattr(obj, "_cached_cleaned_manifest_items"):
            return obj._cached_cleaned_manifest_items

        if hasattr(obj, "get_deferred_fields") and "raw_data" in obj.get_deferred_fields():
            obj._cached_cleaned_manifest_items = []
            return []

        from lots.importer import clean_lot_product_item
        if hasattr(obj, 'products'):
            try:
                db_prods = list(obj.products.all())
                if db_prods:
                    prod_list = []
                    for idx, p in enumerate(db_prods, 1):
                        cleaned = clean_lot_product_item(p.raw_data or {}, row_counter=idx)
                        if cleaned:
                            prod_list.append(cleaned)
                    obj._cached_cleaned_manifest_items = prod_list
                    return prod_list
            except Exception:
                pass
        if isinstance(getattr(obj, "raw_data", None), dict):
            for key in ("products", "manifest_items", "preview_items", "parsed_items", "products_list"):
                raw_prods = obj.raw_data.get(key)
                if isinstance(raw_prods, list) and raw_prods:
                    clean_list = []
                    for idx, itm in enumerate(raw_prods, 1):
                        cleaned = clean_lot_product_item(itm, row_counter=idx)
                        if cleaned:
                            clean_list.append(cleaned)
                    obj._cached_cleaned_manifest_items = clean_list
                    return clean_list
        obj._cached_cleaned_manifest_items = []
        return []

    def get_products(self, obj):
        if self.context.get("is_list_view", False):
            return []
        return self._get_cleaned_manifest_items(obj)

    def get_manifest_data(self, obj):
        if self.context.get("is_list_view", False):
            return []
        return self._get_cleaned_manifest_items(obj)


    def get_warehouse_images(self, obj):
        if hasattr(obj, "get_ordered_warehouse_images"):
            raw_imgs = obj.get_ordered_warehouse_images()
        else:
            import json
            raw_imgs = obj.warehouse_images
            if isinstance(raw_imgs, str):
                try:
                    raw_imgs = json.loads(raw_imgs)
                except Exception:
                    raw_imgs = [raw_imgs]
            if not isinstance(raw_imgs, list):
                raw_imgs = [raw_imgs] if raw_imgs else []
        
        from .utils import resolve_media_url
        request = self.context.get('request')
        result = []
        for img in raw_imgs:
            if not img:
                continue
            res_url = resolve_media_url(img)
            if not res_url:
                continue
            if res_url.startswith('/') and request:
                result.append(request.build_absolute_uri(res_url))
            else:
                result.append(res_url)
        return result

    def get_third_party_documents(self, obj):
        import json
        raw_docs = obj.third_party_documents
        if isinstance(raw_docs, str):
            try:
                raw_docs = json.loads(raw_docs)
            except Exception:
                raw_docs = [raw_docs] if raw_docs.strip() else []
        if not isinstance(raw_docs, list):
            raw_docs = [raw_docs] if raw_docs else []

        from .utils import resolve_media_url
        request = self.context.get('request')
        result = []
        for doc in raw_docs:
            if not doc:
                continue
            doc_str = str(doc).strip()
            res_url = resolve_media_url(doc_str) or doc_str
            if res_url.startswith('/') and request:
                result.append(request.build_absolute_uri(res_url))
            else:
                result.append(res_url)
        return result

    def get_image(self, obj):
        imgs = self.get_warehouse_images(obj)
        return imgs[0] if imgs else ""

    def get_cover_image(self, obj):
        imgs = self.get_warehouse_images(obj)
        return imgs[0] if imgs else ""

    def get_created_at_formatted(self, obj):
        return obj.created_at.strftime("%b %d, %Y %H:%M") if obj.created_at else ""

    def get_file_url(self, obj):
        if hasattr(obj, 'file') and obj.file:
            return obj.file.url
        return None

    def to_internal_value(self, data):
        import json
        import re
        # Multipart payloads arrive as a QueryDict; DRF's JSONField treats QueryDict input as HTML form
        # input and str()'s already-parsed lists into invalid JSON. Flatten to a plain dict first.
        if hasattr(data, 'dict'):
            data_copy = data.dict()
        else:
            data_copy = data.copy() if hasattr(data, 'copy') else dict(data)

        def _parse_num(val):
            if val is None or val == "":
                return "0.00"
            if isinstance(val, (int, float)):
                return f"{val:.2f}"
            if isinstance(val, str):
                cleaned = re.sub(r'[^\d.-]', '', val.strip())
                if cleaned and cleaned != '.':
                    try:
                        return f"{float(cleaned):.2f}"
                    except Exception:
                        pass
            return "0.00"

        def _parse_int(val):
            if isinstance(val, int):
                return val
            if isinstance(val, float):
                return int(val)
            if isinstance(val, str):
                cleaned = re.sub(r'[^\d-]', '', val.strip())
                if cleaned:
                    try:
                        return int(cleaned)
                    except Exception:
                        pass
            return 0

        # Sanitize null/None values to safe default primitive types
        str_fields = [
            'title', 'description', 'listing_title', 'lot_description_and_notes',
            'key_brands_included', 'condition', 'source_type', 'inventory_stock_age',
            'primary_unit_type', 'total_weight', 'load_type', 'shipping_size',
            'lot_size', 'shipping_terms', 'currency', 'offer', 'sale_method',
            'inventory_location', 'inventory_country', 'inventory_city'
        ]
        for field in str_fields:
            if field in data_copy and data_copy[field] is None:
                data_copy[field] = ""

        json_list_fields = [
            'category_allocations',
            'third_party_documents',
            'excluded_export_countries',
            'warehouse_images',
        ]
        for field in json_list_fields:
            if field in data_copy and data_copy[field] is None:
                data_copy[field] = []

        for field in ['third_party_certificate_available']:
            if field in data_copy and data_copy[field] is None:
                data_copy[field] = False

        for field in ['number_of_distinct_skus', 'total_units_quantity', 'pallet_count']:
            if field in data_copy and data_copy[field] is None:
                data_copy[field] = 0

        for field in ['total_est_retail_value_msrp', 'ask_price_surplus_payout']:
            if field in data_copy and data_copy[field] is None:
                data_copy[field] = 0.0

        # Map listing_title / aliases to title
        for t_alias in ['listing_title', 'lot_title', 'name', 'title']:
            if t_alias in data_copy and data_copy[t_alias] and ('title' not in data_copy or not data_copy.get('title')):
                data_copy['title'] = str(data_copy[t_alias])

        # Map lot_description_and_notes / aliases to description
        for d_alias in ['lot_description_and_notes', 'notes', 'lot_notes']:
            if d_alias in data_copy and data_copy[d_alias] and ('description' not in data_copy or not data_copy.get('description')):
                data_copy['description'] = str(data_copy[d_alias])

        # Clean file field: DRF FileField requires an actual UploadedFile object with .read()
        if 'file' in data_copy:
            f_val = data_copy['file']
            if not hasattr(f_val, 'read'):
                data_copy.pop('file', None)

        # Clean vendor field: view handles vendor resolution via USR-001 string
        if 'vendor' in data_copy:
            v_val = data_copy['vendor']
            if not isinstance(v_val, int) and not (isinstance(v_val, str) and v_val.isdigit()):
                data_copy.pop('vendor', None)



        # Fallback default title if still empty
        if 'title' not in data_copy or not str(data_copy.get('title', '')).strip():
            data_copy['title'] = "Surplus Lot Inventory Package"

        # Parse and normalize open_for_offers boolean and aliases
        is_open_for_offers = None
        for ofo_key in ['open_for_offers', 'openForOffers', 'open_for_offer', 'is_open_for_offers', 'isOpenForOffers']:
            if ofo_key in data_copy and data_copy[ofo_key] is not None:
                val = data_copy[ofo_key]
                if isinstance(val, bool):
                    is_open_for_offers = val
                elif isinstance(val, (int, float)):
                    is_open_for_offers = bool(val)
                elif isinstance(val, str):
                    is_open_for_offers = val.strip().lower() in ('true', '1', 'yes', 't', 'on')
                break

        # Map sales_method aliases (sales_method, salesMethod, saleMethod) to sale_method
        normalized_sm = ""
        for sm_key in ['sales_method', 'salesMethod', 'saleMethod', 'sale_method']:
            if sm_key in data_copy and data_copy[sm_key] not in (None, ""):
                sm_val = str(data_copy[sm_key]).strip().lower()
                if sm_val in ('negotiable', 'negotiate', 'offer', 'make_offer'):
                    normalized_sm = 'negotiable'
                elif sm_val in ('fixed', 'fixed price', 'fixed_price', 'buy_now', 'direct_sale'):
                    normalized_sm = 'fixed'
                elif sm_val in ('auction', 'bidding', 'bid'):
                    normalized_sm = 'auction'
                elif sm_val:
                    normalized_sm = sm_val
                break

        if is_open_for_offers is True:
            # When open for offers is true, sales method is disabled in frontend and no value is needed
            data_copy['open_for_offers'] = True
            data_copy['sale_method'] = ""
            data_copy['sales_method'] = ""
            data_copy['offer'] = data_copy.get('offer') or 'Open for Offers'
            data_copy['ask_price_surplus_payout'] = "0.00"
        elif is_open_for_offers is False:
            data_copy['open_for_offers'] = False
            data_copy['sale_method'] = normalized_sm
            data_copy['sales_method'] = normalized_sm
        else:
            data_copy['sale_method'] = normalized_sm
            data_copy['sales_method'] = normalized_sm

        # Clean and parse decimal fields with alias support
        price_aliases = [
            'ask_price_surplus_payout', 'liquidation_price', 'liquidating_price',
            'liquidationPrice', 'liquidatingPrice', 'payout_price', 'payoutPrice',
            'asking_price', 'ask_price', 'askingPrice', 'price'
        ]
        parsed_payout = None
        if not is_open_for_offers:
            for alias in price_aliases:
                if alias in data_copy and data_copy[alias] not in (None, ""):
                    parsed_payout = _parse_num(data_copy[alias])
                    break
        data_copy['ask_price_surplus_payout'] = parsed_payout if parsed_payout is not None else "0.00"

        msrp_aliases = ['total_est_retail_value_msrp', 'total_retail_value', 'retail_value', 'msrp']
        parsed_msrp = None
        for alias in msrp_aliases:
            if alias in data_copy and data_copy[alias] not in (None, ""):
                parsed_msrp = _parse_num(data_copy[alias])
                break
        data_copy['total_est_retail_value_msrp'] = parsed_msrp if parsed_msrp is not None else "0.00"



        # Map quantity / SKUs / pallets aliases using robust integer cleaner
        for q_alias in ['total_units_quantity', 'total_units', 'total_quantity', 'quantity']:
            if q_alias in data_copy and data_copy[q_alias] is not None and data_copy[q_alias] != "":
                data_copy['total_units_quantity'] = _parse_int(data_copy[q_alias])

        for sku_alias in ['number_of_distinct_skus', 'distinct_skus', 'skus_count']:
            if sku_alias in data_copy and data_copy[sku_alias] is not None and data_copy[sku_alias] != "":
                data_copy['number_of_distinct_skus'] = _parse_int(data_copy[sku_alias])

        for pal_alias in ['pallet_count', 'pallets', 'no_of_pallets']:
            if pal_alias in data_copy and data_copy[pal_alias] is not None and data_copy[pal_alias] != "":
                data_copy['pallet_count'] = _parse_int(data_copy[pal_alias])

        # Parse stringified JSON fields if passed from FormData
        for field in json_list_fields:
            if field in data_copy and isinstance(data_copy[field], str):
                val_str = data_copy[field].strip()
                if val_str:
                    try:
                        data_copy[field] = json.loads(val_str)
                    except Exception:
                        if field == 'warehouse_images':
                            data_copy[field] = [val_str]
                        pass

        # Handle raw UploadedFile objects, base64 images, or file lists for warehouse_images
        if 'warehouse_images' in data_copy:
            from django.core.files.storage import default_storage
            from django.core.files.base import ContentFile
            import uuid
            import base64

            raw_wh = data_copy['warehouse_images']
            wh_items = []
            def _flatten_wh_items(val):
                if isinstance(val, (list, tuple)):
                    for sub in val:
                        _flatten_wh_items(sub)
                elif val is not None:
                    wh_items.append(val)
            _flatten_wh_items(raw_wh)

            processed_wh_urls = []
            seen_names = set()

            for item in wh_items:
                if hasattr(item, 'read') and hasattr(item, 'name'):
                    fname = getattr(item, 'name', 'image.png')
                    if fname not in seen_names:
                        seen_names.add(fname)
                        safe_name = f"{uuid.uuid4().hex[:8]}_{fname}"
                        saved_path = default_storage.save(f"lots/images/{safe_name}", item)
                        processed_wh_urls.append(default_storage.url(saved_path))
                elif isinstance(item, str):
                    s = item.strip()
                    if s.startswith("data:image/") and ";base64," in s:
                        try:
                            header, encoded = s.split(";base64,", 1)
                            ext = header.split("/")[-1].split("+")[0] or "png"
                            b_data = base64.b64decode(encoded)
                            safe_name = f"{uuid.uuid4().hex[:12]}.{ext}"
                            c_file = ContentFile(b_data, name=safe_name)
                            saved_path = default_storage.save(f"lots/images/{safe_name}", c_file)
                            processed_wh_urls.append(default_storage.url(saved_path))
                        except Exception:
                            pass
                    elif s.startswith("http://") or s.startswith("https://") or s.startswith("//"):
                        if s not in processed_wh_urls:
                            processed_wh_urls.append(s)
                    elif s.startswith("/media/") or s.startswith("/static/") or s.startswith("/"):
                        if s not in processed_wh_urls:
                            processed_wh_urls.append(s)
                    elif s:
                        url_cand = f"/media/{s.lstrip('/')}"
                        if url_cand not in processed_wh_urls:
                            processed_wh_urls.append(url_cand)

            data_copy['warehouse_images'] = processed_wh_urls

        # Parse boolean fields if passed as string "true"/"false"
        for field in ['third_party_certificate_available']:
            if field in data_copy:
                val = data_copy[field]
                if isinstance(val, str):
                    data_copy[field] = val.lower() in ('true', '1', 'yes')

        ret = super().to_internal_value(data_copy)
        if 'warehouse_images' in data_copy and data_copy['warehouse_images']:
            ret['warehouse_images'] = data_copy['warehouse_images']
        return ret

    def create(self, validated_data):
        open_for_offers = validated_data.pop('open_for_offers', None)
        warehouse_images = validated_data.pop('warehouse_images', [])
        lot = super().create(validated_data)
        if not isinstance(lot.raw_data, dict):
            lot.raw_data = {}
        if open_for_offers is not None:
            lot.raw_data['open_for_offers'] = bool(open_for_offers)
        lot.raw_data['sale_method'] = lot.sale_method
        lot.raw_data['sales_method'] = lot.sale_method
        if warehouse_images:
            lot.warehouse_images = warehouse_images
            lot.raw_data['warehouse_images'] = warehouse_images
        lot.save(update_fields=['warehouse_images', 'cover_image', 'raw_data'])
        return lot

    def update(self, instance, validated_data):
        open_for_offers = validated_data.pop('open_for_offers', None)
        warehouse_images = validated_data.pop('warehouse_images', None)
        lot = super().update(instance, validated_data)
        if not isinstance(lot.raw_data, dict):
            lot.raw_data = {}
        if open_for_offers is not None:
            lot.raw_data['open_for_offers'] = bool(open_for_offers)
        lot.raw_data['sale_method'] = lot.sale_method
        lot.raw_data['sales_method'] = lot.sale_method
        if warehouse_images is not None:
            lot.warehouse_images = warehouse_images
            lot.raw_data['warehouse_images'] = warehouse_images
        lot.save(update_fields=['warehouse_images', 'cover_image', 'raw_data'])
        return lot

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        try:
            ask = float(instance.ask_price_surplus_payout or 0.0)
            msrp = float(instance.total_est_retail_value_msrp or 0.0)
            is_open = bool(instance.open_for_offers)
            ret["open_for_offers"] = is_open
            if is_open:
                # When open for offers is true, no need of any value in sales method
                ret["sale_method"] = ""
                ret["sales_method"] = ""
                ret["liquidation_price"] = 0.0
                ret["price"] = round(msrp, 2) if msrp > 0 else 0.0
                ret["offer"] = instance.offer or "Open for Offers"
            else:
                ret["sale_method"] = instance.sale_method or ""
                ret["sales_method"] = ret["sale_method"]
                ret["liquidation_price"] = round(ask, 2)
                ret["price"] = round(ask, 2)
            ret["msrp"] = round(msrp, 2)
            if is_open:
                ret["offer"] = instance.offer or "Open for Offers"
            elif msrp > 0 and ask > 0 and msrp > ask:
                disc = round(((msrp - ask) / msrp) * 100)
                if not (instance.offer and "open to offer" in str(instance.offer).lower()):
                    ret["offer"] = f"{disc}% Off MSRP"
            elif not ret.get("offer"):
                ret["offer"] = "60% Off MSRP"
        except Exception:
            pass
        return ret


class LotBatchEnquirySerializer(LotSerializer):
    """
    Alias serializer for backward compatibility.
    """
    pass


class LotListSerializer(LotSerializer):
    """
    High-performance lightweight serializer for /api/lots/ list endpoints.
    Excludes massive SKU manifest arrays (products, manifest_data) to reduce payload
    from 1.24 MB down to ~15 KB, yielding sub-second TTFB.
    """
    def get_products(self, obj):
        return []

    def get_manifest_data(self, obj):
        return []


class AdminNotificationSerializer(serializers.ModelSerializer):
    created_at_formatted = serializers.SerializerMethodField()
    admin_name = serializers.SerializerMethodField()
    time_ago = serializers.SerializerMethodField()

    class Meta:
        from .models import AdminNotification
        model = AdminNotification
        fields = [
            "id",
            "admin",
            "admin_name",
            "for_superadmins_only",
            "title",
            "message",
            "notification_type",
            "action_url",
            "is_read",
            "created_at",
            "created_at_formatted",
            "time_ago",
        ]

    def get_created_at_formatted(self, obj):
        if not obj.created_at:
            return ""
        return obj.created_at.strftime("%b %d, %Y %I:%M %p")

    def get_admin_name(self, obj):
        if obj.admin:
            return obj.admin.full_name or obj.admin.username
        return "All SuperAdmins" if obj.for_superadmins_only else "All Staff"

    def get_time_ago(self, obj):
        if not obj.created_at:
            return ""
        from django.utils import timezone
        diff = timezone.now() - obj.created_at
        secs = diff.total_seconds()
        if secs < 45:
            return "Just now"
        if secs < 3600:
            mins = int(secs // 60)
            return f"{mins}m ago"
        if secs < 86400:
            hrs = int(secs // 3600)
            return f"{hrs}h ago"
        return f"{int(secs // 86400)}d ago"



