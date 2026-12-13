"""python scripts/oidc-claims.py FILE: the claims a federation rule matches on, never the token."""

import base64
import json
import sys
from pathlib import Path

payload = Path(sys.argv[1]).read_text().split(".")[1]
claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
keys = (
    "iss",
    "sub",
    "aud",
    "repository",
    "repository_owner",
    "ref",
    "event_name",
    "workflow",
    "actor",
)
print("```json\n" + json.dumps({k: claims[k] for k in keys if k in claims}, indent=2) + "\n```")
