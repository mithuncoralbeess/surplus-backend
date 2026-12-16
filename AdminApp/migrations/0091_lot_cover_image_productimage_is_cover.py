import json
from django.db import migrations, models


VIDEO_EXTENSIONS = (".mp4", ".webm", ".ogg", ".mov", ".mkv", ".avi", ".m4v")


def _is_video(val):
    if not val:
        return False
    clean = str(val).strip().lower().split("?")[0]
    return any(clean.endswith(ext) for ext in VIDEO_EXTENSIONS)


def _flatten_images(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = [raw] if raw.strip() else []
    if not isinstance(raw, list):
        raw = [raw] if raw else []
    out = []
    for item in raw:
        if not item:
            continue
        if isinstance(item, str) and item.strip().startswith("[") and item.strip().endswith("]"):
            try:
                parsed = json.loads(item)
                if isinstance(parsed, list):
                    for sub in parsed:
                        if sub and str(sub).strip():
                            out.append(str(sub).strip())
                    continue
            except Exception:
                pass
        s = str(item).strip()
        if s:
            out.append(s)
    return out


def backfill_cover_images(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    ProductImage = apps.get_model("AdminApp", "ProductImage")
    Lot = apps.get_model("AdminApp", "Lot")

    # 1. Backfill ProductImage.is_cover in bulk (one cover image per product, preferring non-video)
    rows = (
        ProductImage.objects.using(db_alias)
        .order_by("product_id", "-is_cover", "-is_real_photo", "-uploaded_at", "id")
        .values("id", "product_id", "is_cover", "image_url", "image")
    )
    handled_products = set()
    cover_pks = []
    for row in rows.iterator(chunk_size=1000):
        pid = row["product_id"]
        if pid in handled_products:
            continue
        if row["is_cover"]:
            handled_products.add(pid)
            continue
        url_candidate = str(row["image_url"] or row["image"] or "")
        if not _is_video(url_candidate):
            cover_pks.append(row["id"])
            handled_products.add(pid)

    for i in range(0, len(cover_pks), 500):
        batch = cover_pks[i : i + 500]
        ProductImage.objects.using(db_alias).filter(pk__in=batch).update(is_cover=True)

    # 2. Backfill Lot.cover_image and ensure cover image is index 0 of warehouse_images
    lots_to_update = []
    for lot in Lot.objects.using(db_alias).filter(cover_image="").only("id", "warehouse_images", "cover_image", "raw_data").iterator(chunk_size=500):
        imgs = _flatten_images(lot.warehouse_images)
        if not imgs:
            continue
        first_img_idx = next(
            (i for i, item in enumerate(imgs) if not _is_video(item)),
            None,
        )
        if first_img_idx is None:
            continue
        chosen = imgs[first_img_idx]
        if first_img_idx > 0:
            imgs.pop(first_img_idx)
            imgs.insert(0, chosen)
        raw_data = lot.raw_data if isinstance(lot.raw_data, dict) else {}
        raw_data["warehouse_images"] = imgs
        raw_data["cover_image"] = chosen
        lot.cover_image = chosen
        lot.warehouse_images = imgs
        lot.raw_data = raw_data
        lots_to_update.append(lot)

    if lots_to_update:
        Lot.objects.using(db_alias).bulk_update(
            lots_to_update,
            ["cover_image", "warehouse_images", "raw_data"],
            batch_size=200,
        )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("AdminApp", "0090_alter_lot_ask_price_surplus_payout_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="lot",
            name="cover_image",
            field=models.CharField(
                blank=True,
                default="",
                help_text="Designated cover image URL/path shown first on the frontend.",
                max_length=1000,
            ),
        ),
        migrations.AddField(
            model_name="productimage",
            name="is_cover",
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text="True = designated cover image shown first on the frontend.",
            ),
        ),
        migrations.AlterModelOptions(
            name="productimage",
            options={
                "ordering": ["-is_cover", "-is_real_photo", "-uploaded_at", "id"],
                "verbose_name": "Product Image",
                "verbose_name_plural": "Product Images",
            },
        ),
        migrations.RunPython(backfill_cover_images, noop_reverse),
    ]
