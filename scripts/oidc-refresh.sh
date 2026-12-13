#!/usr/bin/env bash
# Keeps a fresh GitHub identity token in $ANTHROPIC_IDENTITY_TOKEN_FILE for as long as the job runs.
# GitHub's token lives about 5 minutes and Anthropic accepts each one once, so a new one is
# written every 60 seconds; the write is atomic, so a reader never sees half a token.
set -u
file="$ANTHROPIC_IDENTITY_TOKEN_FILE"
mkdir -p "$(dirname "$file")"
while true; do
  token=$(curl -sS -H "Authorization: Bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
    "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=${AUDIENCE:-https://api.anthropic.com}" \
    | python3 -c "import json,sys; print(json.load(sys.stdin)['value'])") \
    && [ -n "$token" ] \
    && printf '%s' "$token" > "$file.new" && chmod 644 "$file.new" && mv -f "$file.new" "$file" \
    || echo "::warning::Could not fetch a GitHub identity token; trying again in 60 s"
  sleep 60
done
