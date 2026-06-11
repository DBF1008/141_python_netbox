import sys
from collections import defaultdict

from django.core.management.base import BaseCommand

from dcim.integrity import validate_cablepaths


class Command(BaseCommand):
    help = "Check all cable paths for integrity problems (broken references, loops, termination mismatches, etc.)"

    def add_arguments(self, parser):
        parser.add_argument(
            '--type', dest='type',
            help="Only report issues of this type (broken_reference, loop, termination_mismatch, nodes_desync)"
        )
        parser.add_argument(
            '--limit', type=int, default=0, dest='limit',
            help="Maximum number of issues to list per type (0 = no limit)"
        )

    def handle(self, *args, **options):
        issues = validate_cablepaths()
        if options['type']:
            issues = [issue for issue in issues if issue.type == options['type']]

        if not issues:
            self.stdout.write(self.style.SUCCESS("All cable paths passed integrity validation."))
            return

        issues_by_type = defaultdict(list)
        for issue in issues:
            issues_by_type[issue.type].append(issue)

        limit = options['limit']
        for issue_type in sorted(issues_by_type):
            type_issues = issues_by_type[issue_type]
            self.stdout.write(self.style.WARNING(f"\n{issue_type}: {len(type_issues)} issue(s)"))
            shown = type_issues[:limit] if limit else type_issues
            for issue in shown:
                self.stdout.write(f"  Path #{issue.path_id} [{issue.severity}]: {issue.message}")
                if issue.details:
                    self.stdout.write(f"    {issue.details}")
            if limit and len(type_issues) > limit:
                self.stdout.write(f"  ... and {len(type_issues) - limit} more")

        self.stdout.write(self.style.ERROR(f"\nFound {len(issues)} integrity issue(s) across cable paths."))
        sys.exit(1)
