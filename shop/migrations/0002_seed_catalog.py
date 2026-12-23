from django.db import migrations


def seed_catalog(apps, schema_editor):
    CatalogItem = apps.get_model("shop", "CatalogItem")
    CatalogItem.objects.update_or_create(
        sku="lamp",
        defaults={
            "name": "Maple lamp",
            "unit_price_cents": 8000,
            "stock": 5,
        },
    )
    CatalogItem.objects.update_or_create(
        sku="bulb",
        defaults={
            "name": "Spare bulb",
            "unit_price_cents": 1200,
            "stock": 5,
        },
    )


def unseed_catalog(apps, schema_editor):
    CatalogItem = apps.get_model("shop", "CatalogItem")
    CatalogItem.objects.filter(sku__in=["lamp", "bulb"]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("shop", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_catalog, reverse_code=unseed_catalog),
    ]
