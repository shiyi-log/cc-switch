from decimal import Decimal

from django.db import migrations

# USD per million tokens; longest prefix wins in ``bridge.upstream.price_for``.
# Mirrors the models.dev pricing CC Switch syncs (``~/.cc-switch/cc-switch.db``
# ``model_pricing``): GPT-6.2 and the GPT-6.1 Terra row were missing here, so
# requests to those models recorded no cost at all.
PRICES = [
    ("gpt-6.2-sol", "2", "10", "0.1", "2.5"),
    ("gpt-6.2-astra", "8", "40", "0.4", "10"),
    ("gpt-6.1-terra", "1", "5", "0.05", "1.25"),
]


def seed_prices(apps, schema_editor):
    ModelPrice = apps.get_model("bridge", "ModelPrice")
    for prefix, input_price, output_price, cache_read, cache_write in PRICES:
        ModelPrice.objects.update_or_create(
            model_prefix=prefix,
            defaults={
                "input_per_mtok": Decimal(input_price),
                "output_per_mtok": Decimal(output_price),
                "cache_read_per_mtok": Decimal(cache_read),
                "cache_write_per_mtok": Decimal(cache_write),
            },
        )


def remove_prices(apps, schema_editor):
    ModelPrice = apps.get_model("bridge", "ModelPrice")
    ModelPrice.objects.filter(model_prefix__in=[item[0] for item in PRICES]).delete()


class Migration(migrations.Migration):
    dependencies = [("bridge", "0014_account_model_block_until")]

    operations = [migrations.RunPython(seed_prices, remove_prices)]
