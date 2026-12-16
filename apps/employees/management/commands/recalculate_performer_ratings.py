from __future__ import annotations

import logging

from django.core.management.base import BaseCommand, CommandError

from apps.employees.rating import run_recalculate_command

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Recalculate performer ratings for profiles with pending rating events (daily at 03:00 UTC)"

    def handle(self, *args, **options):
        try:
            summary = run_recalculate_command()
        except Exception as exc:
            logger.exception("rating_recalc_command_failed", extra={"result": "failed"})
            raise CommandError(f"Rating recalculation failed: {type(exc).__name__}") from exc
        self.stdout.write(
            "rating_recalc status={status} persons={persons} events={events} failed_persons={failed_persons}".format(
                **summary
            )
        )
