from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

from core.health import (
    CacheHealthCheck,
    ConfigurationHealthCheck,
    DatabaseHealthCheck,
    HealthCheckResult,
    ReleaseCacheHealthCheck,
    get_health_checks,
)
from utilities.testing import APITestCase


class HealthCheckEndpointTestCase(APITestCase):
    """Test the /api/health/ endpoint behavior."""

    def setUp(self):
        super().setUp()
        self.url = reverse('api-health')

    # Access control tests

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_AUTHENTICATION=False)
    def test_unauthenticated_access_allowed_by_default(self):
        """Unauthenticated requests succeed when HEALTH_CHECK_AUTHENTICATION=False."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_AUTHENTICATION=True, LOGIN_REQUIRED=True)
    def test_unauthenticated_access_denied_when_auth_required(self):
        """Unauthenticated requests fail when HEALTH_CHECK_AUTHENTICATION=True and LOGIN_REQUIRED=True."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_AUTHENTICATION=True)
    def test_authenticated_access_when_auth_required(self):
        """Authenticated requests succeed when HEALTH_CHECK_AUTHENTICATION=True."""
        response = self.client.get(self.url, **self.header)
        self.assertEqual(response.status_code, 200)

    # Disabled endpoint tests

    @override_settings(HEALTH_CHECK_ENABLED=False)
    def test_disabled_returns_404(self):
        """Endpoint returns 404 when HEALTH_CHECK_ENABLED=False."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)

    # JSON response tests

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_SENSITIVITY='basic')
    def test_json_response_structure(self):
        """JSON response contains required top-level keys."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('status', data)
        self.assertIn('timestamp', data)
        self.assertIn('checks', data)
        self.assertIn(data['status'], ('ok', 'error'))

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_SENSITIVITY='basic')
    def test_json_check_structure(self):
        """Each check in the JSON response has required keys."""
        response = self.client.get(self.url)
        data = response.json()
        for name, check_data in data['checks'].items():
            self.assertIn('status', check_data)
            self.assertIn('message', check_data)
            self.assertIn('duration_ms', check_data)

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_SENSITIVITY='basic')
    def test_basic_sensitivity_excludes_detailed_checks(self):
        """Basic sensitivity excludes 'release' check."""
        response = self.client.get(self.url)
        data = response.json()
        self.assertNotIn('release', data['checks'])

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_SENSITIVITY='detailed')
    def test_detailed_sensitivity_includes_all_checks(self):
        """Detailed sensitivity includes 'release' check."""
        response = self.client.get(self.url)
        data = response.json()
        self.assertIn('release', data['checks'])

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_CHECKS=['database', 'cache'])
    def test_check_filtering(self):
        """Only specified checks are executed."""
        response = self.client.get(self.url)
        data = response.json()
        self.assertEqual(set(data['checks'].keys()), {'database', 'cache'})

    @override_settings(HEALTH_CHECK_ENABLED=True, HEALTH_CHECK_CHECKS=[])
    def test_empty_checks_list(self):
        """Empty checks list returns ok with no checks."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['checks'], {})

    # Prometheus response tests

    @override_settings(HEALTH_CHECK_ENABLED=True)
    def test_prometheus_format_via_query_param(self):
        """?format=prometheus returns text/plain Prometheus format."""
        response = self.client.get(self.url, {'format': 'prometheus'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/plain', response['Content-Type'])
        content = response.content.decode()
        self.assertIn('netbox_health_check{check="database"}', content)
        self.assertIn('# TYPE netbox_health_check gauge', content)
        self.assertIn('# TYPE netbox_health_status gauge', content)
        self.assertIn('# TYPE netbox_health_check_duration_seconds gauge', content)

    @override_settings(HEALTH_CHECK_ENABLED=True)
    def test_prometheus_format_via_accept_header(self):
        """Accept: text/plain returns Prometheus format."""
        response = self.client.get(self.url, HTTP_ACCEPT='text/plain')
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/plain', response['Content-Type'])

    @override_settings(HEALTH_CHECK_ENABLED=True)
    def test_json_is_default_format(self):
        """Default format is JSON when no Accept header or format param is specified."""
        response = self.client.get(self.url)
        self.assertIn('application/json', response['Content-Type'])

    # Failure scenario tests

    @override_settings(HEALTH_CHECK_ENABLED=True)
    @patch('core.health.DatabaseHealthCheck.run')
    def test_database_failure_returns_503(self, mock_run):
        """Database failure causes overall 503 status."""
        mock_run.return_value = HealthCheckResult(status='error', message='Connection refused')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data['status'], 'error')
        self.assertEqual(data['checks']['database']['status'], 'error')

    @override_settings(HEALTH_CHECK_ENABLED=True)
    @patch('core.health.CacheHealthCheck.run')
    def test_cache_failure_returns_503(self, mock_run):
        """Cache failure causes overall 503 status."""
        mock_run.return_value = HealthCheckResult(status='error', message='Redis unavailable')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)

    @override_settings(HEALTH_CHECK_ENABLED=True)
    @patch('core.health.RQHealthCheck.run')
    def test_rq_no_workers_returns_error(self, mock_run):
        """RQ check with zero workers reports error."""
        mock_run.return_value = HealthCheckResult(
            status='error', message='No RQ workers detected', details={'worker_count': 0}
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data['checks']['rq']['status'], 'error')

    @override_settings(HEALTH_CHECK_ENABLED=True)
    @patch('core.health.DatabaseHealthCheck.run')
    def test_exception_in_check_handled_gracefully(self, mock_run):
        """Unhandled exceptions in checks are caught and reported as errors."""
        mock_run.side_effect = RuntimeError('Unexpected failure')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data['checks']['database']['status'], 'error')
        self.assertIn('Unexpected failure', data['checks']['database']['message'])

    @override_settings(HEALTH_CHECK_ENABLED=True)
    def test_prometheus_failure_values(self):
        """Prometheus format correctly shows 0 for failed checks."""
        with patch('core.health.DatabaseHealthCheck.run') as mock_run:
            mock_run.return_value = HealthCheckResult(status='error', message='fail')
            response = self.client.get(self.url, {'format': 'prometheus'})
            content = response.content.decode()
            self.assertIn('netbox_health_check{check="database"} 0', content)
            self.assertIn('netbox_health_status{} 0', content)
            self.assertEqual(response.status_code, 503)

    # API root integration

    def test_health_endpoint_in_api_root(self):
        """Health endpoint is listed in the API root."""
        response = self.client.get(reverse('api-root'), **self.header)
        self.assertEqual(response.status_code, 200)
        self.assertIn('health', response.data)


class HealthCheckUnitTestCase(APITestCase):
    """Unit tests for individual health check classes."""

    def test_database_check_success(self):
        check = DatabaseHealthCheck()
        result = check.execute()
        self.assertEqual(result.status, 'ok')
        self.assertGreater(result.duration_ms, 0)
        self.assertEqual(result.message, 'Database connection successful')

    def test_cache_check_success(self):
        check = CacheHealthCheck()
        result = check.execute()
        self.assertEqual(result.status, 'ok')
        self.assertEqual(result.message, 'Cache connection successful')

    def test_config_check_valid(self):
        check = ConfigurationHealthCheck()
        result = check.execute()
        self.assertEqual(result.status, 'ok')
        self.assertEqual(result.message, 'Configuration is valid')

    @override_settings(SECRET_KEY='')
    def test_config_check_missing_secret_key(self):
        check = ConfigurationHealthCheck()
        result = check.execute()
        self.assertEqual(result.status, 'error')
        self.assertIn('SECRET_KEY', result.message)

    def test_release_check_disabled(self):
        """Release check returns ok when RELEASE_CHECK_URL is not set."""
        with override_settings(RELEASE_CHECK_URL=None):
            check = ReleaseCacheHealthCheck()
            result = check.execute()
            self.assertEqual(result.status, 'ok')
            self.assertIn('disabled', result.message)

    def test_get_health_checks_by_name(self):
        checks = get_health_checks(enabled_checks=['database'], sensitivity='basic')
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].name, 'database')

    def test_get_health_checks_sensitivity_basic(self):
        checks = get_health_checks(sensitivity='basic')
        names = {c.name for c in checks}
        self.assertNotIn('release', names)
        self.assertIn('database', names)
        self.assertIn('cache', names)
        self.assertIn('rq', names)
        self.assertIn('config', names)

    def test_get_health_checks_sensitivity_detailed(self):
        checks = get_health_checks(sensitivity='detailed')
        names = {c.name for c in checks}
        self.assertIn('release', names)
        # All basic checks should also be present
        self.assertIn('database', names)
        self.assertIn('cache', names)

    def test_execute_catches_exceptions(self):
        """execute() wrapper catches arbitrary exceptions gracefully."""
        check = DatabaseHealthCheck()
        with patch.object(check, 'run', side_effect=ValueError('boom')):
            result = check.execute()
            self.assertEqual(result.status, 'error')
            self.assertIn('boom', result.message)
            self.assertGreater(result.duration_ms, 0)
