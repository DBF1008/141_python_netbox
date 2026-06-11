from dataclasses import dataclass, field
from enum import Enum

from django.contrib.contenttypes.models import ContentType

from dcim.constants import COMPATIBLE_TERMINATION_TYPES
from dcim.utils import decompile_path_node, path_node_to_object

__all__ = (
    'AnomalyType',
    'CablePathAnomaly',
    'validate_cablepaths',
)


class AnomalyType(Enum):
    STALE_NODE = 'stale_node'
    LOOP = 'loop'
    ENDPOINT_TYPE_MISMATCH = 'endpoint_type_mismatch'
    STRUCTURAL_ODD_HOPS = 'structural_odd_hops'
    STRUCTURAL_EMPTY_HOP = 'structural_empty_hop'
    STRUCTURAL_EMPTY_PATH = 'structural_empty_path'


@dataclass
class CablePathAnomaly:
    """
    Represents a single integrity anomaly found in a CablePath.
    """
    cablepath_id: int
    anomaly_type: AnomalyType
    message: str
    details: dict = field(default_factory=dict)

    def to_dict(self):
        return {
            'cablepath_id': self.cablepath_id,
            'anomaly_type': self.anomaly_type.value,
            'message': self.message,
            'details': self.details,
        }


def validate_cablepaths(queryset=None):
    """
    Validate all CablePaths (or a filtered subset) for integrity anomalies.

    Args:
        queryset: Optional CablePath queryset. If None, validates all CablePaths.

    Returns:
        List of CablePathAnomaly instances describing each issue found.
    """
    from dcim.models import CablePath

    if queryset is None:
        queryset = CablePath.objects.all()

    anomalies = []
    for cp in queryset.only('pk', 'path', 'is_complete', 'is_active', 'is_split'):
        anomalies.extend(_validate_single_cablepath(cp))

    return anomalies


def _validate_single_cablepath(cp):
    """
    Run all integrity checks against a single CablePath instance.
    Returns a list of CablePathAnomaly instances.
    """
    anomalies = []
    path = cp.path

    # Structural: empty path
    if not path:
        anomalies.append(CablePathAnomaly(
            cablepath_id=cp.pk,
            anomaly_type=AnomalyType.STRUCTURAL_EMPTY_PATH,
            message=f'CablePath #{cp.pk} has an empty path.',
        ))
        return anomalies

    # Structural: even number of hops
    # A valid path follows: termination -> cable -> termination -> cable -> ... -> termination
    # So hop count must always be odd (1, 3, 5, 7, ...).
    if len(path) % 2 == 0:
        anomalies.append(CablePathAnomaly(
            cablepath_id=cp.pk,
            anomaly_type=AnomalyType.STRUCTURAL_ODD_HOPS,
            message=f'CablePath #{cp.pk} has {len(path)} hops (expected odd number: term->cable->term...).',
            details={'hop_count': len(path)},
        ))

    # Structural: empty hops
    for hop_index, hop in enumerate(path):
        if not hop:
            anomalies.append(CablePathAnomaly(
                cablepath_id=cp.pk,
                anomaly_type=AnomalyType.STRUCTURAL_EMPTY_HOP,
                message=f'CablePath #{cp.pk} has an empty hop at index {hop_index}.',
                details={'hop_index': hop_index},
            ))

    # Stale nodes: resolve each node and check for missing objects
    seen_nodes = {}  # node_repr -> list of hop_indices
    for hop_index, hop in enumerate(path):
        for node_index, node_repr in enumerate(hop):
            try:
                obj = path_node_to_object(node_repr)
            except Exception:
                obj = None
            if obj is None:
                anomalies.append(CablePathAnomaly(
                    cablepath_id=cp.pk,
                    anomaly_type=AnomalyType.STALE_NODE,
                    message=(
                        f'CablePath #{cp.pk} references non-existent object '
                        f'{node_repr} at hop {hop_index}, position {node_index}.'
                    ),
                    details={
                        'node_repr': node_repr,
                        'hop_index': hop_index,
                        'node_index': node_index,
                    },
                ))
            else:
                seen_nodes.setdefault(node_repr, []).append(hop_index)

    # Loops: detect the same object appearing in non-adjacent hops (gap >= 2)
    for node_repr, hop_indices in seen_nodes.items():
        if len(hop_indices) < 2:
            continue
        unique_hops = sorted(set(hop_indices))
        for i in range(len(unique_hops)):
            for j in range(i + 1, len(unique_hops)):
                if unique_hops[j] - unique_hops[i] >= 2:
                    anomalies.append(CablePathAnomaly(
                        cablepath_id=cp.pk,
                        anomaly_type=AnomalyType.LOOP,
                        message=(
                            f'CablePath #{cp.pk} contains a loop: node {node_repr} '
                            f'appears at hops {unique_hops[i]} and {unique_hops[j]}.'
                        ),
                        details={
                            'node_repr': node_repr,
                            'first_hop': unique_hops[i],
                            'second_hop': unique_hops[j],
                        },
                    ))
                    # Report one loop per duplicate node
                    break
            else:
                continue
            break

    # Endpoint type mismatch (only for complete paths with at least 3 hops)
    if cp.is_complete and len(path) >= 3:
        try:
            origin_ct_id, _ = decompile_path_node(path[0][0])
            dest_ct_id, _ = decompile_path_node(path[-1][0])
            origin_ct = ContentType.objects.get_for_id(origin_ct_id)
            dest_ct = ContentType.objects.get_for_id(dest_ct_id)
            origin_model = origin_ct.model  # e.g. 'interface'
            dest_model = dest_ct.model      # e.g. 'powerport'

            compatible = COMPATIBLE_TERMINATION_TYPES.get(origin_model, [])
            if dest_model not in compatible:
                anomalies.append(CablePathAnomaly(
                    cablepath_id=cp.pk,
                    anomaly_type=AnomalyType.ENDPOINT_TYPE_MISMATCH,
                    message=(
                        f'CablePath #{cp.pk} is marked complete but origin type '
                        f'"{origin_model}" is incompatible with destination type '
                        f'"{dest_model}".'
                    ),
                    details={
                        'origin_type': origin_model,
                        'destination_type': dest_model,
                    },
                ))
        except Exception:
            # If ContentType lookup fails (e.g. stale content type), this is
            # already caught as a stale node above; skip gracefully.
            pass

    return anomalies
