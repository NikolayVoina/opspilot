# ADR-0012: Pin by digest or commit, update after a 7-day wait

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

Most of what runs is not our code: GitHub actions, container images, Python packages. In March
2026 attackers moved the version tags of `aquasecurity/trivy-action` to their own code, stole CI
secrets, and used one to publish poisoned LiteLLM releases. A tag is a name that can be pointed at
other content; a digest or commit SHA is a fingerprint of the content itself.

## Options

1. **Tags and version ranges.** Always up to date, and whoever controls the tag controls our build.
2. **Pin everything and update by hand.** Safe on day one, then quietly out of date and full of
   known holes.
3. **Pin by fingerprint, and let bots propose updates after a waiting period.**

## Decision

Option 3. Actions are pinned by commit SHA, images by digest, Python packages by `uv.lock` with
hashes. Dependabot and Renovate open update pull requests only for releases at least 7 days old.
Every pull request and every Monday run gitleaks, pip-audit and Trivy; each image gets an SBOM and
a keyless cosign signature at deploy ([`security.yml`](../../.github/workflows/security.yml)).

## Consequences

- A moved tag cannot change what we run.
- Most poisoned releases are found and pulled within days, so the wait keeps them out. It also
  delays real security fixes by a week unless a person merges them by hand.
- More update pull requests to review, each of which runs the full checks including the eval gate.
- Two bots, because neither can see everything the other can (see the README, "Supply chain").
