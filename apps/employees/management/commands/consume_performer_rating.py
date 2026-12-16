from __future__ import annotations

import logging

from django.core.management.base import BaseCommand

from apps.employees.rating_consumer import run_consumer

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Consume OMS5 operations.shift.v1 rating events into rating_event_inbox and rating_recalc_queue"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Drain available messages and exit")
        parser.add_argument("--poll-interval", type=float, default=1.0)

    def handle(self, *args, **options):
        interval = max(0.1, options["poll_interval"])
        processed = run_consumer(once=options["once"], poll_interval=interval)
        if options["once"]:
            self.stdout.write(str(processed))
        else:
            self.stdout.write("OMS2 rating consumer stopped")
