import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest

from core.health import run_health_checks

__all__ = (
    'HealthCheckView',
)

logger = logging.getLogger('netbox.health')


def negotiate_format(request):
    """
    Determine the response format for a health check request. An explicit ``?format=`` query
    parameter takes precedence over the Accept header; the default is JSON. An unrecognized
    explicit format falls back to JSON rather than raising an error.
    """
    fmt = request.GET.get('format')
    if fmt in ('json', 'prometheus'):
        return fmt
    if fmt:
        return 'json'

    accept = request.headers.get('Accept', '')
    if 'application/json' in accept:
        return 'json'
    if 'text/plain' in accept or 'openmetrics' in accept:
        return 'prometheus'
    return 'json'


def serialize_json(results, level, overall):
    """
    Build the JSON-serializable representation of the health check results. At the ``summary``
    level each check is reduced to ``up``/``down`` with no internal detail; the ``detailed`` level
    includes per-check detail and error messages.
    """
    if level == 'detailed':
        checks = {}
        for result in results:
            entry = {'healthy': result.healthy}
            if result.error:
                entry['error'] = result.error
            entry.update(result.detail)
            checks[result.name] = entry
    else:
        checks = {result.name: ('up' if result.healthy else 'down') for result in results}

    return {
        'status': 'healthy' if overall else 'unhealthy',
        'checks': checks,
    }


def _add_detailed_metrics(results, registry):
    """
    Register additional counter-style gauges that are only exposed at the ``detailed`` level.
    """
    by_name = {result.name: result for result in results}

    if (rq := by_name.get('rq_workers')) is not None:
        Gauge(
            'netbox_rq_workers',
            'Number of running RQ workers',
            registry=registry,
        ).set(rq.detail.get('workers', 0))
        if 'failed_jobs' in rq.detail:
            Gauge(
                'netbox_rq_failed_jobs',
                'Number of failed RQ jobs across all queues',
                registry=registry,
            ).set(rq.detail.get('failed_jobs', 0))

    if (release := by_name.get('release')) is not None:
        Gauge(
            'netbox_release_update_available',
            'Whether a newer NetBox release is available (1 = yes, 0 = no)',
            registry=registry,
        ).set(1 if release.detail.get('update_available') else 0)


def render_prometheus(results, overall, level):
    """
    Render the health check results in Prometheus text exposition format. A throwaway
    CollectorRegistry is used so that the global ``/metrics`` registry is never polluted.
    """
    registry = CollectorRegistry()

    Gauge(
        'netbox_health_up',
        'NetBox overall health status (1 = healthy, 0 = unhealthy)',
        registry=registry,
    ).set(1 if overall else 0)

    check_gauge = Gauge(
        'netbox_health_check_up',
        'NetBox per-component health status (1 = up, 0 = down)',
        ['check'],
        registry=registry,
    )
    for result in results:
        check_gauge.labels(check=result.name).set(1 if result.healthy else 0)

    if level == 'detailed':
        _add_detailed_metrics(results, registry)

    return generate_latest(registry)


@method_decorator(csrf_exempt, name='dispatch')
class HealthCheckView(View):
    """
    Anonymous, read-only health check endpoint for external monitoring systems (Kubernetes probes,
    Prometheus, load balancers). Returns JSON or Prometheus text exposition format based on content
    negotiation. As a plain Django view it is excluded from the OpenAPI schema and bypasses the
    DRF authentication/throttling stack.
    """
    http_method_names = ['get', 'head']

    def get(self, request):
        try:
            results = run_health_checks(enabled=settings.HEALTHCHECK_CHECKS)
            overall = all(result.healthy for result in results if not result.informational)
            level = settings.HEALTHCHECK_DETAIL_LEVEL

            if negotiate_format(request) == 'prometheus':
                # Prometheus scrapers treat any non-200 response as a failed scrape and discard the
                # sample, so this format always returns 200; health is conveyed via gauge values.
                return HttpResponse(
                    render_prometheus(results, overall, level),
                    content_type=CONTENT_TYPE_LATEST,
                    status=200,
                )

            return JsonResponse(
                serialize_json(results, level, overall),
                status=200 if overall else 503,
            )

        except Exception:
            # The endpoint must never return HTTP 500; degrade to a generic unhealthy response.
            logger.exception('Health check endpoint encountered an unexpected error')
            return JsonResponse({'status': 'unhealthy'}, status=503)

    def head(self, request):
        response = self.get(request)
        response.content = b''
        return response
