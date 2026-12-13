# ADR-0013: Prometheus, Tempo, Grafana and SLO burn-rate alerts

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

Langfuse (ADR-0005) explains model calls. It does not say whether the service is healthy, how much
memory a pod uses, or where a slow request spent its time outside the model. Alerts on single
errors wake people for nothing; alerts have to follow what users feel.

## Options

1. **A hosted platform** (Datadog, Grafana Cloud). Least to run; a paid outside service, and the
   skills shown are the vendor's product.
2. **Amazon CloudWatch.** Native to AWS, weaker for Kubernetes metrics and for traces tied to
   charts.
3. **Open-source stack in the cluster:** Prometheus for metrics and alert rules, Tempo for traces,
   Grafana for dashboards, with the api instrumented through OpenTelemetry.

## Decision

Option 3, sized for an 8 GB server (the three ask for 512 MiB together and keep 7 days). The api
exports metrics at `/metrics` and traces over OTLP ([`app/telemetry.py`](../../app/telemetry.py)).
The promise is an SLO: 99% of `/ask` and `/incident` answers succeed over 7 days. Two alerts watch
how fast the error budget burns (multi-window burn rate, from the Google SRE workbook), and the
dashboard and rules are code with their own tests
([`observability/`](../../deploy/helm/opspilot/observability)).

## Consequences

- OpenTelemetry is vendor-neutral: pointing traces at another backend is a change of one address.
- A point on the latency chart opens the trace of that very request (exemplars).
- The stack lives on the server it watches, so it dies with it. Production would send to a place
  that outlives the cluster.
- Alerts are not delivered anywhere yet; Alertmanager with a pager or chat route is missing.
