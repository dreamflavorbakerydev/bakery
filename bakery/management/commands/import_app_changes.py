import json
from datetime import date
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from bakery.services.app_changes import import_app_changes
from bakery.services.imports import ImportFailure


class Command(BaseCommand):
    help = 'Replace the standard catalog and customer overrides from App Changes. Defaults to dry-run.'

    def add_arguments(self, parser):
        parser.add_argument('file')
        parser.add_argument('--effective-date', required=True, type=date.fromisoformat)
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--actor-id', type=int)
        parser.add_argument('--report', help='Optional JSON comparison report path.')

    def handle(self, *args, **options):
        try:
            actor = get_user_model().objects.get(pk=options['actor_id']) if options['actor_id'] else None
            report = import_app_changes(options['file'], options['effective_date'], dry_run=not options['apply'], actor=actor)
            if options['report']:
                path = Path(options['report'])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        except (ImportFailure, ValidationError, ValueError, OSError, get_user_model().DoesNotExist) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps({key: value for key, value in report.items() if key != 'changes'}, indent=2))
        self.stdout.write(f"Audited changes: {len(report['changes'])}")
