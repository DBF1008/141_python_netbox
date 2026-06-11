from importlib import reload
from unittest import mock

from django.test import Client, override_settings
from django.urls import clear_url_caches, reverse

from core import health
from utilities.testing import TestCase


def _healthy_results():
    """Return a fresh list of all-healthy HealthCheckResult objects for use as a mock return value."""
    return [
        health.HealthCheckResult('database', healthy=True, detail={'connected': True}),
        health.HealthCheckResult('redis_cache', healthy=True, detail={'redis_version': '7.0.0'}),
        health.HealthCheckResult('redis_tasks', healthy=True, detail={'connected': True}),
        health.HealthCheckResult('rq_workers', healthy=True, detail={'workers': 2, 'failed_jobs': 0}),
        health.HealthCheckResult('config', healthy=True, detail={'maintenance_mode': False}),
        health.HealthCheckResult(
            'release',
            healthy=True,
            informational=True,
            detail={
                'current': '4.6.0',
                'latest': '4.6.0',
                'update_available': False,
                'release_check_configured': False,
            },
        ),
    ]


class HealthCheckTestCase(TestCase):
    """Unit tests for the core.health check framework."""

    def test_run_health_checks_catches_exceptions(self):
        # A check that raises must be reported as unhealthy rather than propagating the exception.
        failing = mock.Mock(side_effect=Exception('boom'))
        with mock.patch.dict(health.CHECKS, {'database': failing}):
            results = health.run_health_checks(enabled=['database'])
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].healthy)
        self.assertIn('boom', results[0].error)

    def test_run_health_checks_respects_whitelist(self):
        results = health.run_health_checks(enabled=['database'])
        self.assertEqual([r.name for r in results], ['database'])

    def test_run_health_checks_ignores_unknown_names(self):
        results = health.run_health_checks(enabled=['database', 'does_not_exist'])
        self.assertEqual([r.name for r in results], ['database'])

    def test_rq_check_is_read_only(self):
        # get_statistics must be called with run_maintenance_tasks=False to avoid RQ cleanup writes.
        with (
            mock.patch.object(health, 'get_all_workers', return_value=set()),
            mock.patch.object(health, 'get_statistics', return_value={'queues': []}) as mock_stats,
        ):
            result = health.check_rq_workers()
        mock_stats.assert_called_once_with(run_maintenance_tasks=False)
        self.assertFalse(result.healthy)  # no workers running

    def test_release_check_does_not_delete_cache(self):
        # Unlike HomeView, the release check must never delete the cache key (strictly read-only).
        with (
            mock.patch.object(health.cache, 'get', side_effect=Exception('unpickle')),
            mock.patch.object(health.cache, 'delete') as mock_delete,
        ):
            result = health.check_release()
        mock_delete.assert_not_called()
        self.assertTrue(result.healthy)
        self.assertTrue(result.informational)


class HealthCheckViewTestCase(TestCase):
    """Tests for the /api/health/ endpoint."""

    @mock.patch('netbox.views.health.run_health_checks')
    def test_healthy_returns_200(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'))
        self.assertHttpStatus(response, 200)
        data = response.json()
        self.assertEqual(data['status'], 'healthy')
        self.assertEqual(data['checks']['database'], 'up')

    @mock.patch('netbox.views.health.run_health_checks')
    def test_unhealthy_returns_503(self, mock_run):
        results = _healthy_results()
        results[0] = health.HealthCheckResult('database', healthy=False, error='connection refused')
        mock_run.return_value = results
        response = self.client.get(reverse('api-health'))
        self.assertHttpStatus(response, 503)
        data = response.json()
        self.assertEqual(data['status'], 'unhealthy')
        self.assertEqual(data['checks']['database'], 'down')

    @mock.patch('netbox.views.health.run_health_checks', side_effect=Exception('catastrophe'))
    def test_endpoint_never_returns_500(self, mock_run):
        # Even if check execution blows up entirely, the endpoint degrades to 503, never 500.
        response = self.client.get(reverse('api-health'))
        self.assertHttpStatus(response, 503)
        self.assertEqual(response.json()['status'], 'unhealthy')

    @mock.patch('netbox.views.health.run_health_checks')
    def test_json_content_type(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'))
        self.assertTrue(response['Content-Type'].startswith('application/json'))

    @mock.patch('netbox.views.health.run_health_checks')
    def test_prometheus_format(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'), {'format': 'prometheus'})
        self.assertHttpStatus(response, 200)
        self.assertTrue(response['Content-Type'].startswith('text/plain'))
        body = response.content.decode()
        self.assertIn('netbox_health_up 1.0', body)
        self.assertIn('netbox_health_check_up{check="database"} 1.0', body)

    @mock.patch('netbox.views.health.run_health_checks')
    def test_prometheus_unhealthy_still_returns_200(self, mock_run):
        # Prometheus scrapers discard non-200 responses, so this format is always 200.
        results = _healthy_results()
        results[0] = health.HealthCheckResult('database', healthy=False, error='down')
        mock_run.return_value = results
        response = self.client.get(reverse('api-health'), {'format': 'prometheus'})
        self.assertHttpStatus(response, 200)
        body = response.content.decode()
        self.assertIn('netbox_health_up 0.0', body)
        self.assertIn('netbox_health_check_up{check="database"} 0.0', body)

    @mock.patch('netbox.views.health.run_health_checks')
    def test_format_param_overrides_accept_header(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'), {'format': 'json'}, HTTP_ACCEPT='text/plain')
        self.assertTrue(response['Content-Type'].startswith('application/json'))

    @mock.patch('netbox.views.health.run_health_checks')
    def test_accept_header_negotiation(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'), HTTP_ACCEPT='text/plain')
        self.assertTrue(response['Content-Type'].startswith('text/plain'))

    @override_settings(HEALTHCHECK_DETAIL_LEVEL='summary')
    @mock.patch('netbox.views.health.run_health_checks')
    def test_summary_level_hides_detail(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'))
        body = response.content.decode()
        # Internal detail (versions, counts, errors) must not leak at the summary level.
        self.assertNotIn('redis_version', body)
        self.assertNotIn('7.0.0', body)
        self.assertEqual(response.json()['checks']['redis_cache'], 'up')

    @override_settings(HEALTHCHECK_DETAIL_LEVEL='detailed')
    @mock.patch('netbox.views.health.run_health_checks')
    def test_detailed_level_exposes_detail(self, mock_run):
        mock_run.return_value = _healthy_results()
        response = self.client.get(reverse('api-health'))
        checks = response.json()['checks']
        self.assertIn('redis_version', checks['redis_cache'])
        self.assertEqual(checks['rq_workers']['workers'], 2)
        self.assertIn('update_available', checks['release'])

    @mock.patch('netbox.views.health.run_health_checks')
    def test_informational_check_does_not_affect_overall(self, mock_run):
        # An unhealthy informational check (e.g. release) must not flip the overall status.
        results = _healthy_results()
        results[5] = health.HealthCheckResult('release', healthy=False, informational=True, error='cache error')
        mock_run.return_value = results
        response = self.client.get(reverse('api-health'))
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.json()['status'], 'healthy')

    @mock.patch('netbox.views.health.run_health_checks')
    def test_anonymous_access_allowed(self, mock_run):
        mock_run.return_value = _healthy_results()
        # Use a bare client (unauthenticated) to confirm the endpoint is reachable without login.
        response = Client().get(reverse('api-health'))
        self.assertHttpStatus(response, 200)

    def test_disabled_returns_404(self):
        import netbox.urls

        # The URLconf is built once at startup, so overriding the setting requires rebuilding it.
        try:
            with override_settings(HEALTHCHECK_ENABLED=False):
                clear_url_caches()
                reload(netbox.urls)
                response = Client().get('/api/health/')
                self.assertHttpStatus(response, 404)
        finally:
            # Restore the URLconf with the original (enabled) setting to avoid polluting other tests.
            clear_url_caches()
            reload(netbox.urls)
