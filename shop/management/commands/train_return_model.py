from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from shop.ml import train_return_risk_model


class Command(BaseCommand):
    help = "Train the return-risk LogisticRegression model and conditionally activate it."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--min-auc",
            type=float,
            default=0.60,
            help="Minimum holdout ROC AUC required to activate the trained model.",
        )

    def handle(self, *args, **options) -> None:
        min_auc = float(options["min_auc"])
        mv, activated = train_return_risk_model(min_auc=min_auc)

        payload = {
            "version": mv.version,
            "activated": activated,
            "metrics": mv.metrics,
            "artifactPath": mv.artifact_path,
        }
        self.stdout.write(json.dumps(payload))

        if not activated:
            raise CommandError(
                f"Model {mv.version} holdoutAuc={mv.metrics['holdoutAuc']} "
                f"is below --min-auc={min_auc}; saved but not activated."
            )
