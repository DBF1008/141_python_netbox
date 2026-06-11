import platform

from django import __version__ as DJANGO_VERSION
from django.conf import settings
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.reverse import reverse
from rest_framework.views import APIView

from netbox.api.authentication import IsAuthenticatedOrLoginNotRequired
from netbox.plugins.utils import get_installed_plugins
from users.api.serializers import UserSerializer
from utilities.apps import get_installed_apps
from utilities.rqworker import get_all_workers


class APIRootView(APIView):
    """
    This is the root of NetBox's REST API. API endpoints are arranged by app and model name; e.g. `/api/dcim/sites/`.
    """
    _ignore_model_permissions = True
    # schema = None

    def get_view_name(self):
        return "API Root"

    @extend_schema(exclude=True)
    def get(self, request, format=None):

        return Response({
            'circuits': reverse('circuits-api:api-root', request=request, format=format),
            'core': reverse('core-api:api-root', request=request, format=format),
            'dcim': reverse('dcim-api:api-root', request=request, format=format),
            'extras': reverse('extras-api:api-root', request=request, format=format),
            'health': reverse('api-health', request=request, format=format),
            'ipam': reverse('ipam-api:api-root', request=request, format=format),
            'plugins': reverse('plugins-api:api-root', request=request, format=format),
            'status': reverse('api-status', request=request, format=format),
            'tenancy': reverse('tenancy-api:api-root', request=request, format=format),
            'users': reverse('users-api:api-root', request=request, format=format),
            'virtualization': reverse('virtualization-api:api-root', request=request, format=format),
            'vpn': reverse('vpn-api:api-root', request=request, format=format),
            'wireless': reverse('wireless-api:api-root', request=request, format=format),
        })


class StatusView(APIView):
    """
    A lightweight read-only endpoint for conveying NetBox's current operational status.
    """
    permission_classes = [IsAuthenticatedOrLoginNotRequired]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        return Response({
            'django-version': DJANGO_VERSION,
            'hostname': settings.HOSTNAME,
            'installed_apps': get_installed_apps(),
            'netbox-version': settings.RELEASE.version,
            'netbox-full-version': settings.RELEASE.full_version,
            'plugins': get_installed_plugins(),
            'python-version': platform.python_version(),
            'rq-workers-running': len(get_all_workers()),
        })


class AuthenticationCheckView(APIView):
    """
    Return the user making the request, if authenticated successfully.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        serializer = UserSerializer(request.user, context={'request': request})
        return Response(serializer.data)


class HealthCheckView(APIView):
    """
    A health check endpoint for monitoring infrastructure components.

    Returns JSON by default; supports Prometheus text format via Accept header
    or ?format=prometheus query parameter. Designed for Kubernetes probes,
    load balancer health checks, and external monitoring systems.
    """
    _ignore_model_permissions = True

    def get_permissions(self):
        if settings.HEALTH_CHECK_AUTHENTICATION:
            return [IsAuthenticatedOrLoginNotRequired()]
        return [AllowAny()]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        from core.health import get_health_checks

        if not settings.HEALTH_CHECK_ENABLED:
            return Response({'detail': 'Health check endpoint is disabled.'}, status=404)

        checks = get_health_checks(
            enabled_checks=settings.HEALTH_CHECK_CHECKS,
            sensitivity=settings.HEALTH_CHECK_SENSITIVITY,
        )

        # Execute all checks
        results = {}
        overall_status = 'ok'
        for check in checks:
            result = check.execute()
            results[check.name] = result
            if result.status != 'ok':
                overall_status = 'error'

        # Determine output format
        fmt = request.query_params.get('format', '')
        accept = request.META.get('HTTP_ACCEPT', '')
        if fmt == 'prometheus' or 'text/plain' in accept:
            return self._prometheus_response(results, overall_status)
        return self._json_response(results, overall_status)

    def _json_response(self, results, overall_status):
        from django.utils import timezone

        http_status = 200 if overall_status == 'ok' else 503
        data = {
            'status': overall_status,
            'timestamp': timezone.now().isoformat(),
            'checks': {
                name: {
                    'status': result.status,
                    'message': result.message,
                    'duration_ms': result.duration_ms,
                    **(result.details if settings.HEALTH_CHECK_SENSITIVITY == 'detailed' else {}),
                }
                for name, result in results.items()
            },
        }
        return Response(data, status=http_status)

    def _prometheus_response(self, results, overall_status):
        from django.http import HttpResponse

        lines = [
            '# HELP netbox_health_check Health check status (1=ok, 0=error)',
            '# TYPE netbox_health_check gauge',
        ]
        for name, result in results.items():
            value = 1 if result.status == 'ok' else 0
            lines.append(f'netbox_health_check{{check="{name}"}} {value}')
        lines.extend([
            '# HELP netbox_health_status Overall health status (1=ok, 0=error)',
            '# TYPE netbox_health_status gauge',
            f'netbox_health_status{{}} {1 if overall_status == "ok" else 0}',
            '# HELP netbox_health_check_duration_seconds Health check duration in seconds',
            '# TYPE netbox_health_check_duration_seconds gauge',
        ])
        for name, result in results.items():
            lines.append(
                f'netbox_health_check_duration_seconds{{check="{name}"}} {result.duration_ms / 1000}'
            )
        body = '\n'.join(lines) + '\n'
        http_status = 200 if overall_status == 'ok' else 503
        return HttpResponse(body, content_type='text/plain; charset=utf-8', status=http_status)
