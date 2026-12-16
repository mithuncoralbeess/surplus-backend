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

    # 1. Backfill ProductImage.is_cover: one cover image per product (preferring non-video)
    product_ids = (
        ProductImage.objects.using(db_alias).values_list("product_id", flat=True).distinct()
    )
    for pid in product_ids:
        imgs = list(
            ProductImage.objects.using(db_alias).filter(product_id=pid).order_by(
                "-is_cover", "-is_real_photo", "-uploaded_at", "id"
            )
        )
        if not imgs:
            continue
        if any(img.is_cover for img in imgs):
            continue
        chosen = None
        for img in imgs:
            url_candidate = str(img.image_url or (img.image.name if img.image else "") or "")
            if not _is_video(url_candidate):
                chosen = img
                break
        if chosen is not None:
            ProductImage.objects.using(db_alias).filter(pk=chosen.pk).update(is_cover=True)

    # 2. Backfill Lot.cover_image and ensure cover image is index 0 of warehouse_images
    for lot in Lot.objects.using(db_alias).all().iterator():
        imgs = _flatten_images(lot.warehouse_images)
        if not imgs:
            continue
        if lot.cover_image:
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
        Lot.objects.using(db_alias).filter(pk=lot.pk).update(
            cover_image=chosen,
            warehouse_images=imgs,
            raw_data=raw_data,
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
