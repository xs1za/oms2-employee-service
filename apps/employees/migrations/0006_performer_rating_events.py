import uuid

from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ("employees", "0005_performer_rating_profile_fields"),
    ]

    operations = [
        migrations.AlterField(
            model_name="integrationoutbox",
            name="aggregate_id",
            field=models.CharField(max_length=64),
        ),
        migrations.AlterField(
            model_name="operationseventinbox",
            name="outcome",
            field=models.CharField(
                choices=[
                    ("applied", "Применено"),
                    ("duplicate", "Дубликат"),
                    ("ignored", "Проигнорировано"),
                    ("person_not_found", "Персона не найдена"),
                    ("invalid", "Некорректное"),
                    ("failed", "Ошибка"),
                ],
                max_length=32,
            ),
        ),
        migrations.CreateModel(
            name="RatingEventInbox",
            fields=[
                ("inbox_id", models.BigAutoField(primary_key=True, serialize=False)),
                ("event_id", models.UUIDField(unique=True)),
                ("source_event_id", models.UUIDField(unique=True)),
                ("person_id", models.BigIntegerField(blank=True, db_index=True, null=True)),
                ("event_type", models.CharField(max_length=100)),
                ("reason", models.CharField(blank=True, max_length=32, null=True)),
                ("assignment_id", models.UUIDField(blank=True, null=True)),
                ("shift_id", models.UUIDField(blank=True, null=True)),
                ("occurred_at", models.DateTimeField(blank=True, null=True)),
                ("received_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("payload", models.JSONField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("received", "Принято"),
                            ("processed", "Обработано"),
                            ("ignored", "Проигнорировано"),
                            ("invalid", "Некорректное"),
                            ("failed", "Ошибка"),
                        ],
                        default="received",
                        max_length=16,
                    ),
                ),
                ("attempts", models.IntegerField(default=0)),
                ("last_error", models.TextField(blank=True, null=True)),
                ("applied_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "rating_event_inbox",
                "ordering": ("received_at", "inbox_id"),
                "indexes": [
                    models.Index(fields=("person_id", "status", "applied_at"), name="rating_inbox_person_status_idx"),
                    models.Index(fields=("status", "received_at"), name="rating_inbox_status_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="RatingRecalcQueue",
            fields=[
                ("person_id", models.BigIntegerField(primary_key=True, serialize=False)),
                ("first_event_at", models.DateTimeField()),
                ("last_event_at", models.DateTimeField()),
                ("attempts", models.IntegerField(default=0)),
                ("last_error", models.TextField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "rating_recalc_queue",
                "ordering": ("first_event_at", "person_id"),
            },
        ),
        migrations.CreateModel(
            name="PerformerRatingEvent",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("person_id", models.BigIntegerField(db_index=True)),
                ("source_event_id", models.UUIDField(unique=True)),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("completed", "Завершённая смена"),
                            ("late_cancel", "Поздняя отмена"),
                            ("no_show", "Неявка"),
                            ("manual_adjustment", "Ручная корректировка"),
                            ("manual_unblock", "Ручная разблокировка"),
                        ],
                        max_length=32,
                    ),
                ),
                (
                    "target_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("completed", "Завершённая смена"),
                            ("no_show", "Неявка"),
                            ("none", "Без влияния"),
                        ],
                        max_length=16,
                        null=True,
                    ),
                ),
                ("nominal_delta", models.DecimalField(decimal_places=2, max_digits=5)),
                ("applied_delta", models.DecimalField(decimal_places=2, max_digits=5)),
                ("rating_before", models.DecimalField(decimal_places=2, max_digits=5)),
                ("rating_after", models.DecimalField(decimal_places=2, max_digits=5)),
                ("assignment_id", models.UUIDField(blank=True, db_index=True, null=True)),
                ("shift_id", models.UUIDField(blank=True, null=True)),
                ("occurred_at", models.DateTimeField()),
                ("applied_at", models.DateTimeField()),
                ("correction_of_event_id", models.UUIDField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "performer_rating_events",
                "ordering": ("occurred_at", "created_at"),
                "indexes": [
                    models.Index(fields=("person_id", "occurred_at"), name="rating_evt_person_occ_idx"),
                    models.Index(fields=("assignment_id", "reason"), name="rating_evt_assign_reason_idx"),
                ],
            },
        ),
    ]
