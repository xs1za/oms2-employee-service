from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("employees", "0004_performer_domain"),
    ]

    operations = [
        migrations.AlterField(
            model_name="performerprofile",
            name="engagement_type",
            field=models.CharField(
                blank=True,
                choices=[("gph", "ГПХ"), ("self_employed", "Самозанятый")],
                max_length=32,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="performerprofile",
            name="rating",
            field=models.DecimalField(decimal_places=2, default=Decimal("4.00"), max_digits=5),
        ),
        migrations.AddField(
            model_name="performerprofile",
            name="rating_updated_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="performerprofile",
            name="booking_blocked",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="performerprofile",
            name="block_reason",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="performerprofile",
            name="blocked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="performerprofile",
            name="blocked_by_user_id",
            field=models.CharField(blank=True, max_length=36, null=True),
        ),
        migrations.AddConstraint(
            model_name="performerprofile",
            constraint=models.CheckConstraint(
                check=models.Q(rating__gte=Decimal("0.00")) & models.Q(rating__lte=Decimal("5.00")),
                name="performer_rating_range_ck",
            ),
        ),
        migrations.AddField(
            model_name="personcontact",
            name="verified_by_user_id",
            field=models.CharField(blank=True, max_length=36, null=True),
        ),
        migrations.AddField(
            model_name="personcontact",
            name="verification_reason",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
