# Health Checks

NetBox provides a health check endpoint at `/api/health/` for monitoring the operational status of critical infrastructure components. This endpoint is designed for use with Kubernetes readiness/liveness probes, load balancer health checks, and external monitoring systems such as Prometheus.

The health check endpoint is enabled by default and does not require authentication, making it suitable for infrastructure-level probes that cannot supply credentials.

## Available Checks

| Check | Identifier | Sensitivity | Description |
|-------|-----------|-------------|-------------|
| Database | `database` | basic | Verifies PostgreSQL connectivity via `SELECT 1` |
| Cache | `cache` | basic | Verifies Redis cache connectivity via `PING` |
| Task Queue | `rq` | basic | Verifies RQ Redis connectivity and active worker presence |
| Configuration | `config` | basic | Validates essential configuration parameters (`SECRET_KEY`, `ALLOWED_HOSTS`, `DATABASES`) |
| Release Cache | `release` | detailed | Checks for cached latest release data (requires `RELEASE_CHECK_URL`) |

## Response Formats

### JSON (Default)

The endpoint returns JSON by default. Each response includes an overall status, a timestamp, and the result of each enabled check:

```json
{
  "status": "ok",
  "timestamp": "2024-01-15T14:30:00.000000+00:00",
  "checks": {
    "database": {
      "status": "ok",
      "message": "Database connection successful",
      "duration_ms": 1.23
    },
    "cache": {
      "status": "ok",
      "message": "Cache connection successful",
      "duration_ms": 0.45
    },
    "rq": {
      "status": "ok",
      "message": "3 RQ worker(s) active",
      "duration_ms": 2.10
    },
    "config": {
      "status": "ok",
      "message": "Configuration is valid",
      "duration_ms": 0.01
    }
  }
}
```

When `HEALTH_CHECK_SENSITIVITY` is set to `'detailed'`, each check may include additional detail fields (e.g. `worker_count` for the RQ check).

### Prometheus Text Format

To receive Prometheus-compatible text output, use either of the following:

- Set the `Accept: text/plain` HTTP header
- Append `?format=prometheus` to the URL

```text
# HELP netbox_health_check Health check status (1=ok, 0=error)
# TYPE netbox_health_check gauge
netbox_health_check{check="database"} 1
netbox_health_check{check="cache"} 1
netbox_health_check{check="rq"} 1
netbox_health_check{check="config"} 1
# HELP netbox_health_status Overall health status (1=ok, 0=error)
# TYPE netbox_health_status gauge
netbox_health_status{} 1
# HELP netbox_health_check_duration_seconds Health check duration in seconds
# TYPE netbox_health_check_duration_seconds gauge
netbox_health_check_duration_seconds{check="database"} 0.00123
netbox_health_check_duration_seconds{check="cache"} 0.00045
netbox_health_check_duration_seconds{check="rq"} 0.00210
netbox_health_check_duration_seconds{check="config"} 0.00001
```

## HTTP Status Codes

| Code | Meaning |
|------|---------|
| **200** | All checks passed |
| **404** | Health check endpoint is disabled (`HEALTH_CHECK_ENABLED = False`) |
| **503** | One or more checks failed |

## Configuration

The health check endpoint can be configured via the following parameters in `configuration.py`. See the [configuration reference](../configuration/miscellaneous.md#health_check_enabled) for details.

| Setting | Default | Description |
|---------|---------|-------------|
| `HEALTH_CHECK_ENABLED` | `True` | Global toggle for the endpoint |
| `HEALTH_CHECK_AUTHENTICATION` | `False` | Require authentication |
| `HEALTH_CHECK_CHECKS` | `None` (all) | List of check identifiers to run |
| `HEALTH_CHECK_SENSITIVITY` | `'basic'` | Minimum sensitivity level (`'basic'` or `'detailed'`) |

## Monitoring Integration

### Kubernetes

Use the health check endpoint for liveness and readiness probes:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: netbox
spec:
  template:
    spec:
      containers:
        - name: netbox
          livenessProbe:
            httpGet:
              path: /api/health/
              port: 8080
            initialDelaySeconds: 30
            periodSeconds: 10
          readinessProbe:
            httpGet:
              path: /api/health/?format=prometheus
              port: 8080
            initialDelaySeconds: 5
            periodSeconds: 5
```

### Prometheus Blackbox Exporter

Scrape the health endpoint using the blackbox exporter:

```yaml
scrape_configs:
  - job_name: 'netbox-health'
    metrics_path: /probe
    params:
      module: [http_2xx]
    static_configs:
      - targets:
          - https://netbox.example.com/api/health/
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_target
      - source_labels: [__param_target]
        target_label: instance
      - target_label: __address__
        replacement: blackbox-exporter:9115
```

Alternatively, scrape the Prometheus-format output directly:

```yaml
scrape_configs:
  - job_name: 'netbox-health'
    metrics_path: /api/health/
    params:
      format: [prometheus]
    static_configs:
      - targets: ['netbox.example.com:8080']
```

### Nginx Upstream Health Check

Use the endpoint as an Nginx active health check:

```nginx
upstream netbox_backend {
    server netbox1:8080;
    server netbox2:8080;
}

server {
    location / {
        proxy_pass http://netbox_backend;
        proxy_next_upstream error timeout http_503;
    }
}
```

!!! note
    Nginx open source does not support active health checks. Use the health endpoint with a third-party monitoring tool or Nginx Plus's `health_check` directive pointing to `/api/health/`.
