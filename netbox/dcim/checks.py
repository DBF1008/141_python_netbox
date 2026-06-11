from collections import defaultdict

from django.core.checks import Tags, Warning, register

# One stable check ID per issue type, and a short human-readable description used in the warning message.
ISSUE_CHECK_IDS = {
    'broken_reference': 'dcim.W001',
    'loop': 'dcim.W002',
    'termination_mismatch': 'dcim.W003',
    'nodes_desync': 'dcim.W004',
}
ISSUE_DESCRIPTIONS = {
    'broken_reference': 'reference one or more deleted objects',
    'loop': 'contain a loop',
    'termination_mismatch': 'connect incompatible termination types',
    'nodes_desync': 'have a desynchronized _nodes list',
}

# Maximum number of affected path IDs to enumerate in a warning hint.
HINT_LIMIT = 20


@register(Tags.database, deploy=True)
def check_cablepath_integrity(app_configs, **kwargs):
    """
    Report CablePath instances whose stored path/_nodes have become corrupt: broken (dangling) references, loops,
    termination-type mismatches, or _nodes/path desynchronization.

    Registered as a deployment check (`deploy=True`) so the full-table scan runs only under `manage.py check --deploy`,
    never on routine commands such as migrate or runserver. Issues are aggregated into one warning per type to avoid
    flooding the output on large, badly-corrupted datasets.
    """
    warnings = []

    try:
        from dcim.integrity import validate_cablepaths
        issues = validate_cablepaths()
    except Exception:
        # The database may be unavailable (e.g. during initial setup); skip silently, mirroring core.checks.
        return warnings

    if not issues:
        return warnings

    path_ids_by_type = defaultdict(list)
    for issue in issues:
        path_ids_by_type[issue.type].append(issue.path_id)

    for issue_type, path_ids in path_ids_by_type.items():
        unique_ids = sorted(set(path_ids))
        shown = ', '.join(str(pk) for pk in unique_ids[:HINT_LIMIT])
        hint = f"Affected cable path IDs: {shown}"
        if len(unique_ids) > HINT_LIMIT:
            hint += f" (and {len(unique_ids) - HINT_LIMIT} more)"
        hint += ". Run 'manage.py cablepath_integrity' for full details."

        description = ISSUE_DESCRIPTIONS.get(issue_type, 'have integrity problems')
        warnings.append(Warning(
            f"{len(unique_ids)} cable path(s) {description}.",
            hint=hint,
            id=ISSUE_CHECK_IDS.get(issue_type, 'dcim.W001'),
        ))

    return warnings
