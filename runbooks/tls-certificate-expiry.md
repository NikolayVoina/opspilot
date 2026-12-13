# TLS certificate expired or expiring

Clients report 'certificate has expired', or the alert fires 14 days before expiry.

## Diagnose

```bash
openssl s_client -connect HOST:443 -servername HOST </dev/null | openssl x509 -noout -dates
kubectl get certificate,order,challenge -A
```
A challenge stuck in pending usually means DNS or the HTTP-01 path is unreachable.

## Fix

Fix the challenge, then force renewal with cmctl renew NAME -n NS. Reload the ingress if it still serves the old certificate. Let's Encrypt limits duplicate certificates to 5 per week, so do not retry in a loop.

## Escalate

If an external certificate authority issues it, contact the security team.
