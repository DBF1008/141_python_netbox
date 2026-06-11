import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

__all__ = (
    'DEFAULT_CHECKS',
    'CacheHealthCheck',
    'ConfigurationHealthCheck',
    'DatabaseHealthCheck',
    'HealthCheck',
    'HealthCheckResult',
    'RQHealthCheck',
    'ReleaseCacheHealthCheck',
    'get_health_checks',
)

logger = logging.getLogger('netbox.health')


@dataclass
class HealthCheckResult:
    """Result of a single health check."""
    status: str  # 'ok' or 'error'
    message: str = ''
    details: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0


class HealthCheck(ABC):
    """
    Base class for health checks.

    Subclasses must define `name`, `description`, and implement `run()`.
    The `sensitivity` attribute controls visibility: 'basic' checks are always
    included; 'detailed' checks are only included when HEALTH_CHECK_SENSITIVITY='detailed'.
    """
    name: str = ''
    description: str = ''
    sensitivity: str = 'basic'

    @abstractmethod
    def run(self) -> HealthCheckResult:
        """Execute the health check and return a result."""
        ...

    def execute(self) -> HealthCheckResult:
        """Run the check with timing and exception handling."""
        start = time.monotonic()
        try:
            result = self.run()
        except Exception as e:
            logger.exception(f'Health check {self.name!r} raised an exception')
            result = HealthCheckResult(status='error', message=str(e))
        result.duration_ms = round((time.monotonic() - start) * 1000, 2)
        return result


class DatabaseHealthCheck(HealthCheck):
    """Verify database connectivity via SELECT 1."""
    name = 'database'
    description = 'PostgreSQL database connectivity'
    sensitivity = 'basic'

    def run(self) -> HealthCheckResult:
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
        return HealthCheckResult(status='ok', message='Database connection successful')


class CacheHealthCheck(HealthCheck):
    """Verify Redis cache connectivity via PING."""
    name = 'cache'
    description = 'Redis cache connectivity'
    sensitivity = 'basic'

    def run(self) -> HealthCheckResult:
        from django.core.cache import cache
        client = cache.client.get_client()
        client.ping()
        return HealthCheckResult(status='ok', message='Cache connection successful')


class RQHealthCheck(HealthCheck):
    """Verify RQ task queue Redis connectivity and worker presence."""
    name = 'rq'
    description = 'RQ task queue connectivity and worker status'
    sensitivity = 'basic'

    def run(self) -> HealthCheckResult:
        from django_rq.queues import get_connection

        from netbox.constants import RQ_QUEUE_DEFAULT
        from utilities.rqworker import get_all_workers

        connection = get_connection(RQ_QUEUE_DEFAULT)
        connection.ping()
        workers = get_all_workers()
        worker_count = len(workers)
        if worker_count > 0:
            return HealthCheckResult(
                status='ok',
                message=f'{worker_count} RQ worker(s) active',
                details={'worker_count': worker_count},
            )
        return HealthCheckResult(
            status='error',
            message='No RQ workers detected',
            details={'worker_count': 0},
        )


class ConfigurationHealthCheck(HealthCheck):
    """Validate that essential configuration parameters are present and sane."""
    name = 'config'
    description = 'Essential configuration validation'
    sensitivity = 'basic'

    def run(self) -> HealthCheckResult:
        from django.conf import settings

        errors = []
        if not getattr(settings, 'SECRET_KEY', None):
            errors.append('SECRET_KEY is not configured')
        if not getattr(settings, 'ALLOWED_HOSTS', None):
            errors.append('ALLOWED_HOSTS is empty')
        databases = getattr(settings, 'DATABASES', {})
        if 'default' not in databases:
            errors.append('DATABASES["default"] is not configured')
        if errors:
            return HealthCheckResult(status='error', message='; '.join(errors))
        return HealthCheckResult(status='ok', message='Configuration is valid')


class ReleaseCacheHealthCheck(HealthCheck):
    """Check whether the latest release data exists in cache."""
    name = 'release'
    description = 'Latest release cache status'
    sensitivity = 'detailed'

    def run(self) -> HealthCheckResult:
        from django.conf import settings
        from django.core.cache import cache

        if not getattr(settings, 'RELEASE_CHECK_URL', None):
            return HealthCheckResult(
                status='ok',
                message='Release checking is disabled (RELEASE_CHECK_URL not set)',
            )
        try:
            latest_release = cache.get('latest_release')
        except Exception:
            # Cache deserialization can fail after dependency upgrades
            return HealthCheckResult(
                status='error',
                message='Failed to read cached release data',
            )
        if latest_release is None:
            return HealthCheckResult(
                status='error',
                message='No cached release data found; release check may not have run yet',
            )
        version, url = latest_release
        return HealthCheckResult(
            status='ok',
            message=f'Latest known release: {version}',
            details={'version': str(version), 'url': url},
        )


# Ordered list of all built-in checks. Order determines execution and output order.
DEFAULT_CHECKS: list[type[HealthCheck]] = [
    DatabaseHealthCheck,
    CacheHealthCheck,
    RQHealthCheck,
    ConfigurationHealthCheck,
    ReleaseCacheHealthCheck,
]


def get_health_checks(
    enabled_checks: list[str] | None = None,
    sensitivity: str = 'basic',
) -> list[HealthCheck]:
    """
    Return instantiated health checks filtered by name and sensitivity.

    Args:
        enabled_checks: List of check names to include. None means all.
        sensitivity: Minimum sensitivity level ('basic' or 'detailed').
    """
    checks = []
    for check_class in DEFAULT_CHECKS:
        instance = check_class()
        # Filter by name if specified
        if enabled_checks is not None and instance.name not in enabled_checks:
            continue
        # Filter by sensitivity: 'detailed' includes everything;
        # 'basic' excludes checks marked 'detailed'
        if sensitivity == 'basic' and instance.sensitivity == 'detailed':
            continue
        checks.append(instance)
    return checks
