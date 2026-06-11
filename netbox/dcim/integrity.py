import itertools
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from types import SimpleNamespace

from django.contrib.contenttypes.models import ContentType

from dcim.utils import decompile_path_node

__all__ = (
    'CablePathIssue',
    'CablePathIssueType',
    'validate_cablepath',
    'validate_cablepaths',
)


class CablePathIssueType:
    """
    Enumeration of the integrity problems which can be detected on a CablePath.
    """
    BROKEN_REFERENCE = 'broken_reference'
    LOOP = 'loop'
    TERMINATION_MISMATCH = 'termination_mismatch'
    NODES_DESYNC = 'nodes_desync'


# Issue severities
SEVERITY_ERROR = 'error'
SEVERITY_WARNING = 'warning'

# Connection domains. A complete path must not cross domain boundaries (e.g. a power port can never connect to a
# console port). These sets are maintained by hand for readability; their consistency with NetBox's
# COMPATIBLE_TERMINATION_TYPES is asserted by the test suite (see test_cablepath_validation).
DOMAIN_CONSOLE = 'console'
DOMAIN_POWER = 'power'
DOMAIN_DATA = 'data'

CONSOLE_MODELS = frozenset({'consoleport', 'consoleserverport'})
POWER_MODELS = frozenset({'powerport', 'poweroutlet', 'powerfeed'})


@dataclass
class CablePathIssue:
    """
    A single integrity problem detected on a CablePath.

    `details` carries structured, type-specific context (e.g. the offending node, hop index, or domains involved) to
    support programmatic diagnosis via the REST API and management command.
    """
    path_id: int
    type: str
    severity: str
    message: str
    details: dict = field(default_factory=dict)

    def to_dict(self):
        return {
            'path_id': self.path_id,
            'type': self.type,
            'severity': self.severity,
            'message': self.message,
            'details': self.details,
        }


def _domain_of(model_name):
    """
    Return the connection domain ('console', 'power', or 'data') for a termination model name.
    """
    if model_name in CONSOLE_MODELS:
        return DOMAIN_CONSOLE
    if model_name in POWER_MODELS:
        return DOMAIN_POWER
    return DOMAIN_DATA


def _is_terminal_model(model):
    """
    Return True if the given model class is a legal terminus for a complete CablePath: a PathEndpoint subclass
    (Interface, ConsolePort, PowerPort, etc.), a CircuitTermination, or a ProviderNetwork. Pass-through ports
    (FrontPort/RearPort) and cables are mid-span only and are therefore not valid terminals.
    """
    from circuits.models import CircuitTermination, ProviderNetwork
    from dcim.models.device_components import PathEndpoint

    if model is None:
        return False
    if issubclass(model, PathEndpoint):
        return True
    return model in (CircuitTermination, ProviderNetwork)


def _collect_existence(node_groups):
    """
    Given an iterable of node groups (each a list of 'ct:id' strings), return the set of (content_type_id, object_id)
    tuples which actually exist in the database.

    Lookups are batched by content type, so this issues at most one query per distinct content type encountered -
    independent of the number of paths or nodes.
    """
    ids_by_ct = defaultdict(set)
    for group in node_groups:
        for node in group:
            ct_id, object_id = decompile_path_node(node)
            ids_by_ct[ct_id].add(object_id)

    existence = set()
    for ct_id, object_ids in ids_by_ct.items():
        model = ContentType.objects.get_for_id(ct_id).model_class()
        if model is None:
            # The content type's model has been removed; every referenced object is treated as missing.
            continue
        for pk in model.objects.filter(pk__in=object_ids).values_list('pk', flat=True):
            existence.add((ct_id, pk))

    return existence


def validate_cablepath(cablepath, existence=None):
    """
    Validate a single CablePath and return a list of CablePathIssue instances (empty if the path is healthy).

    :param cablepath: A CablePath instance, or any object exposing `pk`, `path`, `_nodes`, and `is_complete`.
    :param existence: Optional precomputed set of (content_type_id, object_id) tuples known to exist (see
        `_collect_existence`). When omitted, existence is resolved for this path alone.
    """
    from dcim.models import Cable

    issues = []
    path = cablepath.path or []
    flat_nodes = list(itertools.chain.from_iterable(path))
    path_id = cablepath.pk
    cable_ct = ContentType.objects.get_for_model(Cable).pk

    # nodes_desync: the denormalized _nodes list must equal the flattened path. A mismatch indicates the path was
    # modified outside of save() (e.g. a manual database edit that did not update _nodes).
    stored_nodes = list(cablepath._nodes or [])
    if stored_nodes != flat_nodes:
        issues.append(CablePathIssue(
            path_id=path_id,
            type=CablePathIssueType.NODES_DESYNC,
            severity=SEVERITY_ERROR,
            message="The path's _nodes list is out of sync with its path.",
            details={'nodes_count': len(stored_nodes), 'path_node_count': len(flat_nodes)},
        ))

    # loop: a healthy path visits each node exactly once. Duplicate nodes indicate the path loops back on itself.
    # Evaluated against the flattened path (the authoritative source) so a desynced _nodes cannot mask a loop.
    duplicated = sorted(node for node, count in Counter(flat_nodes).items() if count > 1)
    if duplicated:
        issues.append(CablePathIssue(
            path_id=path_id,
            type=CablePathIssueType.LOOP,
            severity=SEVERITY_ERROR,
            message="The path contains a loop (one or more nodes appear more than once).",
            details={'duplicated': duplicated},
        ))

    # broken_reference: every node must reference an object which still exists. Checked against the raw node strings
    # (never path_objects, which silently drops deleted objects and would hide partially-broken hops).
    if existence is None:
        existence = _collect_existence([flat_nodes])
    for hop, group in enumerate(path):
        for node in group:
            ct_id, object_id = decompile_path_node(node)
            model = ContentType.objects.get_for_id(ct_id).model_class()
            if model is None or (ct_id, object_id) not in existence:
                issues.append(CablePathIssue(
                    path_id=path_id,
                    type=CablePathIssueType.BROKEN_REFERENCE,
                    severity=SEVERITY_ERROR,
                    message="The path references an object which no longer exists.",
                    details={'hop': hop, 'node': node, 'is_cable': ct_id == cable_ct},
                ))

    # termination_mismatch: a complete path's two endpoints must be compatible. Only meaningful when the path claims
    # to be complete and has both a first and last termination group.
    if cablepath.is_complete and len(path) >= 2 and path[0] and path[-1]:
        origin_ct, _ = decompile_path_node(path[0][0])
        destination_ct, _ = decompile_path_node(path[-1][0])
        origin_model = ContentType.objects.get_for_id(origin_ct).model_class()
        destination_model = ContentType.objects.get_for_id(destination_ct).model_class()
        destination_name = destination_model._meta.model_name if destination_model else None

        if not _is_terminal_model(destination_model):
            # Tier 1: the destination is not a legal terminus (e.g. the path ends on a cable or pass-through port).
            issues.append(CablePathIssue(
                path_id=path_id,
                type=CablePathIssueType.TERMINATION_MISMATCH,
                severity=SEVERITY_WARNING,
                message="The path is complete but its destination is not a valid termination type.",
                details={
                    'reason': 'illegal_terminal_type',
                    'origin_type': origin_model._meta.model_name if origin_model else None,
                    'destination_type': destination_name,
                },
            ))
        elif origin_model is not None:
            # Tier 2: both endpoints are valid terminals but belong to incompatible domains.
            origin_domain = _domain_of(origin_model._meta.model_name)
            destination_domain = _domain_of(destination_name)
            if origin_domain != destination_domain:
                issues.append(CablePathIssue(
                    path_id=path_id,
                    type=CablePathIssueType.TERMINATION_MISMATCH,
                    severity=SEVERITY_WARNING,
                    message="The path connects incompatible termination types.",
                    details={
                        'reason': 'domain_mismatch',
                        'origin_type': origin_model._meta.model_name,
                        'destination_type': destination_name,
                        'origin_domain': origin_domain,
                        'destination_domain': destination_domain,
                    },
                ))

    return issues


def validate_cablepaths(queryset=None):
    """
    Validate every CablePath in the given queryset (all paths by default) and return a flat list of CablePathIssue
    instances.

    Existence is resolved in a single batched pass for the entire queryset, so the number of queries is bounded by the
    number of distinct content types referenced - not by the number of paths.
    """
    from dcim.models import CablePath

    qs = queryset if queryset is not None else CablePath.objects.all()

    # Pull only the fields needed for validation; never instantiate model objects (keeps this O(#content_types)).
    rows = list(qs.values('pk', 'path', '_nodes', 'is_complete'))

    existence = _collect_existence(
        itertools.chain.from_iterable(row['path'] or [] for row in rows)
    )

    issues = []
    for row in rows:
        cablepath = SimpleNamespace(
            pk=row['pk'],
            path=row['path'],
            _nodes=row['_nodes'],
            is_complete=row['is_complete'],
        )
        issues.extend(validate_cablepath(cablepath, existence=existence))

    return issues
