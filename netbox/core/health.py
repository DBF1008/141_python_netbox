import logging
from dataclasses import dataclass, field

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django_rq.queues import get_connection
from django_rq.utils import get_statistics
from packaging import version

from netbox.config import get_config
from netbox.constants import RQ_QUEUE_DEFAULT
from utilities.rqworker import get_all_workers

__all__ = (
    'CHECKS',
    'HealthCheckResult',
    'run_health_checks',
)

logger = logging.getLogger('netbox.health')


@dataclass
class HealthCheckResult:
    """
    The outcome of a single health check.

    Attributes:
        name: Stable identifier for the check (also used as the Prometheus label value).
        healthy: Whether the component is operating normally.
        detail: Additional context (versions, counts, etc.) exposed only at the 'detailed' level.
        error: Error description when the check fails; exposed only at the 'detailed' level.
        informational: If True, the check does not contribute to the overall health verdict.
    """
    name: str
    healthy: bool
    detail: dict = field(default_factory=dict)
    error: str = ''
    informational: bool = False


def check_database():
    """
    Verify connectivity to the PostgreSQL database with a lightweight read-only query.
    """
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()
    return HealthCheckResult('database', healthy=True, detail={'connected': True})


def check_redis_cache():
    """
    Verify connectivity to the caching Redis instance.
    """
    client = cache.client.get_client()
    client.ping()
    info = client.info()
    return HealthCheckResult(
        'redis_cache',
        healthy=True,
        detail={'redis_version': info.get('redis_version')},
    )


def check_redis_tasks():
    """
    Verify connectivity to the tasks (RQ) Redis instance.
    """
    get_connection(RQ_QUEUE_DEFAULT).ping()
    return HealthCheckResult('redis_tasks', healthy=True, detail={'connected': True})


def check_rq_workers():
    """
    Verify that at least one RQ worker is running. A deployment with no live workers cannot
    process background jobs, so the absence of workers is treated as unhealthy. Per-queue
    statistics are collected on a best-effort basis and do not affect the health verdict.
    """
    total_workers = len(get_all_workers())
    detail = {'workers': total_workers}

    try:
        queues = get_statistics(run_maintenance_tasks=False).get('queues', [])
        detail['failed_jobs'] = sum(q.get('failed_jobs', 0) for q in queues)
        detail['queues'] = {
            q.get('name'): {
                'workers': q.get('workers', 0),
                'failed_jobs': q.get('failed_jobs', 0),
            }
            for q in queues
        }
    except Exception:
        logger.debug('Failed to collect RQ queue statistics', exc_info=True)

    return HealthCheckResult('rq_workers', healthy=total_workers > 0, detail=detail)


def check_config():
    """
    Verify that the dynamic configuration subsystem loads and that required static configuration
    parameters are present.
    """
    config = get_config()

    missing = []
    if not getattr(settings, 'SECRET_KEY', None):
        missing.append('SECRET_KEY')
    if not settings.DATABASES.get('default'):
        missing.append('DATABASES[default]')
    if not settings.REDIS.get('tasks'):
        missing.append('REDIS[tasks]')
    if missing:
        raise RuntimeError(f"Missing required configuration: {', '.join(missing)}")

    return HealthCheckResult(
        'config',
        healthy=True,
        detail={'maintenance_mode': bool(getattr(config, 'MAINTENANCE_MODE', False))},
    )


def check_release():
    """
    Report the status of the cached latest-release information. This check is informational: a
    newer release being available does not make the instance unhealthy. The read is strictly
    read-only and never deletes the cache key, even if the cached value cannot be unpickled.
    """
    latest = None
    update_available = False
    try:
        cached = cache.get('latest_release')
    except Exception:
        # The cached value can fail to unpickle after dependency upgrades. Unlike HomeView, we do
        # not delete the key here in order to keep the health check strictly read-only.
        logger.debug("Failed to read 'latest_release' from cache", exc_info=True)
        cached = None

    if cached:
        latest_version, _url = cached
        latest = str(latest_version)
        update_available = latest_version > version.parse(settings.RELEASE.version)

    return HealthCheckResult(
        'release',
        healthy=True,
        informational=True,
        detail={
            'current': settings.RELEASE.version,
            'latest': latest,
            'update_available': update_available,
            'release_check_configured': settings.RELEASE_CHECK_URL is not None,
        },
    )


# Ordered registry of available checks. The key is the public check name and is also used as the
# Prometheus label value.
CHECKS = {
    'database': check_database,
    'redis_cache': check_redis_cache,
    'redis_tasks': check_redis_tasks,
    'rq_workers': check_rq_workers,
    'config': check_config,
    'release': check_release,
}


def run_health_checks(enabled=None):
    """
    Run the enabled health checks and return a list of HealthCheckResult objects.

    Each check is executed inside its own try/except so that a single failing check can never
    crash the endpoint (the endpoint must never return HTTP 500). Pass ``enabled=None`` to run
    every registered check, or an iterable of check names to restrict execution to a whitelist
    (unknown names are silently ignored).
    """
    results = []
    for name, check in CHECKS.items():
        if enabled is not None and name not in enabled:
            continue
        try:
            results.append(check())
        except Exception as exc:
            logger.warning("Health check '%s' failed: %s", name, exc, exc_info=True)
            results.append(HealthCheckResult(
                name,
                healthy=False,
                error=f'{type(exc).__name__}: {exc}',
                informational=(name == 'release'),
            ))
    return results
