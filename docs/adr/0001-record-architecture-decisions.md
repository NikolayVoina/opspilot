# ADR-0001: Record decisions as ADRs in the repository

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

OpsPilot was built in a week and many tools were chosen quickly. The reasons lived in chat messages
and in the heads of the people who made them. A reader of the code sees LiteLLM, k3s or DynamoDB,
but not why they are there and what was rejected.

## Options

1. **Nothing written.** No effort now; every "why" is answered from memory later, often wrongly.
2. **A wiki or a shared document.** Easy to write, but it drifts from the code and is not reviewed.
3. **ADRs in `docs/adr/`.** Plain Markdown next to the code, changed through the same pull requests.

## Decision

Option 3: one short Markdown file per decision in `docs/adr/`, in Michael Nygard's layout
(context, options, decision, consequences), numbered in order.

## Consequences

- A decision and the code that carries it out are reviewed together.
- Records are not edited after the fact; a changed decision gets a new record that supersedes the
  old one, so the history stays readable.
- The first records (0002 to 0014) were written after the decisions, from the code, the README and
  the pull requests. Their dates are the dates the decision was made, as far as Git shows it.
