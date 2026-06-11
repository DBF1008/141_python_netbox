# Health Check

NetBox can expose an anonymous, read-only health check endpoint for use by external monitoring systems such as Kubernetes probes, Prometheus, and load balancers. The endpoint reports the operational status of NetBox's core dependencies over HTTP, complementing the Django system checks (`manage.py check`) which run only at startup and are not reachable over the network.

The endpoint is available at `/api/health/`, e.g. `https://netbox.local/api/health/`. It is enabled by default and can be toggled with the [`HEALTHCHECK_ENABLED`](../configuration/miscellaneous.md#healthcheck_enabled) configuration setting.

!!! note
    Although it is served under the `/api/` path, the health check endpoint is a lightweight standalone view. It does not require authentication, is not part of the REST API, and does not appear in the OpenAPI schema. If `BASE_PATH` is configured, it is prepended to the endpoint path (e.g. `/netbox/api/health/`).

## Checks

The following components are checked. Each check runs independently: a failure in one check never prevents the others from running, and the endpoint itself never returns HTTP 500.

| Check | Description | Healthy when |
|-------|-------------|--------------|
| `database` | PostgreSQL connectivity | A read-only query succeeds |
| `redis_cache` | Caching Redis connectivity | The Redis server responds to `PING` |
| `redis_tasks` | Tasks (RQ) Redis connectivity | The Redis server responds to `PING` |
| `rq_workers` | Background task workers | At least one RQ worker is running |
| `config` | Configuration integrity | Dynamic configuration loads and required settings are present |
| `release` | Cached latest-release status | Always healthy (informational only) |

!!! note
    The `release` check is **informational**: it reports whether a newer NetBox release is available but never affects the overall health verdict or the HTTP status code. All checks are strictly read-only and never modify application state.

You can restrict which checks run with the [`HEALTHCHECK_CHECKS`](../configuration/miscellaneous.md#healthcheck_checks) setting. For example, a deployment whose RQ workers are scaled independently of its web servers might exclude the `rq_workers` check on the web tier.

## Response Formats

The endpoint returns either JSON or Prometheus text exposition format. The format is selected as follows, in order of precedence:

1. An explicit `?format=` query parameter (`json` or `prometheus`).
2. The `Accept` request header (`application/json` → JSON; `text/plain` → Prometheus).
3. The default, which is JSON.

### JSON

The amount of detail in the JSON response is governed by the [`HEALTHCHECK_DETAIL_LEVEL`](../configuration/miscellaneous.md#healthcheck_detail_level) setting.

At the default `summary` level, only the overall status and each component's `up`/`down` state are returned:

```json
{
    "status": "healthy",
    "checks": {
        "database": "up",
        "redis_cache": "up",
        "redis_tasks": "up",
        "rq_workers": "up",
        "config": "up",
        "release": "up"
    }
}
```

At the `detailed` level, the response additionally includes component versions, counts, release information, and error messages:

```json
{
    "status": "unhealthy",
    "checks": {
        "database": {"healthy": true, "connected": true},
        "redis_cache": {"healthy": true, "redis_version": "7.2.4"},
        "redis_tasks": {"healthy": true, "connected": true},
        "rq_workers": {"healthy": false, "workers": 0, "failed_jobs": 0, "queues": {}},
        "config": {"healthy": true, "maintenance_mode": false},
        "release": {"healthy": true, "current": "4.6.0", "latest": "4.6.0", "update_available": false}
    }
}
```

!!! warning
    Because the endpoint is anonymous, the `detailed` level exposes internal information (versions, queue depths, error messages) to any client that can reach it. Use `summary` (the default) for publicly reachable deployments, and restrict access to the endpoint at the network layer if you enable `detailed`.

### Prometheus

When the Prometheus format is requested, the endpoint returns metrics in the standard text exposition format:

```
# HELP netbox_health_up NetBox overall health status (1 = healthy, 0 = unhealthy)
# TYPE netbox_health_up gauge
netbox_health_up 1.0
# HELP netbox_health_check_up NetBox per-component health status (1 = up, 0 = down)
# TYPE netbox_health_check_up gauge
netbox_health_check_up{check="database"} 1.0
netbox_health_check_up{check="redis_cache"} 1.0
```

At the `detailed` level, additional gauges are exposed: `netbox_rq_workers`, `netbox_rq_failed_jobs`, and `netbox_release_update_available`.

!!! note
    The Prometheus format **always** returns HTTP 200, even when a component is unhealthy. Prometheus discards samples from any scrape that returns a non-200 status, so health is conveyed through the gauge values (`1`/`0`) rather than the HTTP status code. This differs from the JSON format.

This endpoint is independent of the application-wide `/metrics` endpoint described in [Prometheus Metrics](prometheus-metrics.md); it can be scraped even when `METRICS_ENABLED` is `False`.

## HTTP Status Codes

For the JSON (and default) format:

| Status | Meaning |
|--------|---------|
| `200 OK` | All non-informational checks are healthy |
| `503 Service Unavailable` | At least one non-informational check is unhealthy |
| `404 Not Found` | The endpoint is disabled (`HEALTHCHECK_ENABLED = False`) |

As noted above, the Prometheus format always returns `200`.

## Monitoring Integration Examples

### Kubernetes

Use the JSON/default format so that an unhealthy instance returns `503` and fails the probe:

```yaml
livenessProbe:
  httpGet:
    path: /api/health/
    port: 8080
  initialDelaySeconds: 30
  periodSeconds: 30
readinessProbe:
  httpGet:
    path: /api/health/
    port: 8080
  periodSeconds: 15
```

### Prometheus

Scrape the endpoint in Prometheus format. Because it always returns `200`, alert on the gauge value rather than the scrape status:

```yaml
scrape_configs:
  - job_name: netbox-health
    metrics_path: /api/health/
    params:
      format: ['prometheus']
    static_configs:
      - targets: ['netbox.local']
```

Example alerting rule:

```yaml
- alert: NetBoxUnhealthy
  expr: netbox_health_up == 0
  for: 5m
  annotations:
    summary: "NetBox reports an unhealthy component"
```

### Load Balancers

Point your load balancer's HTTP health check at `/api/health/`. The endpoint supports both `GET` and `HEAD` requests and returns `503` when NetBox cannot serve traffic.
