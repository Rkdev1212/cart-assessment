from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from shop.importer import import_order_history


class Command(BaseCommand):
    help = "Import historical orders from a CSV file."

    def add_arguments(self, parser) -> None:
        parser.add_argument("csv_path", type=str, help="Path to order_history.csv")
        parser.add_argument(
            "--rejects",
            type=str,
            default="rejects.csv",
            help="Output path for rejected rows CSV",
        )

    def handle(self, *args, **options) -> None:
        csv_path = Path(options["csv_path"])
        if not csv_path.is_file():
            raise CommandError(f"File not found: {csv_path}")

        rejects_path = Path(options["rejects"])
        summary = import_order_history(csv_path=csv_path, rejects_path=rejects_path)
        self.stdout.write(json.dumps(summary))
