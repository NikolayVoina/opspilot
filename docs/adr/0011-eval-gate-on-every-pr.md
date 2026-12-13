# ADR-0011: An eval gate with a calibrated AI judge on every pull request

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

A changed word in a prompt, a new model version or a different chunk size can make answers worse
without breaking a single unit test. Quality has to be measured on every change that can alter an
answer, at a cost that stays small and known.

## Options

1. **Manual spot checks.** Cheap, not repeatable, and skipped under time pressure.
2. **Only exact checks** (does the answer contain the fact and the source). Free and stable, but
   blind to invented steps and off-topic answers.
3. **Exact checks plus an AI judge, as a required check with thresholds.** The judge grades what
   rules cannot, and is itself checked against answers graded by people.

## Decision

Option 3 ([`eval/gate.py`](../../eval/gate.py), thresholds in
[`eval/thresholds.toml`](../../eval/thresholds.toml)).

- The judge is a different, stronger model than the one that answers, and must agree with 24
  hand-made labels at least 85% of the time, or its grades do not count.
- Half of the newer questions are held out: nobody reads their failures while tuning prompts, and
  the gate fails if tuned questions beat held-out ones by more than 15 points.
- Runs are repeated and averaged within a hard cap of 1 USD, enforced by the gateway's key.
- Cost and p95 latency are limits in the gate as well.
- A change that cannot alter an answer passes at once and says it was skipped.

## Consequences

- "Did this make it worse?" has a numeric answer before merge.
- Each full run costs about 0.6 USD and several minutes.
- The exam is small (105 questions, 10 incidents, 20 attacks) and written by one person, and the
  judge is checked against only 24 labels. A pass is evidence, not proof.
- Model answers vary, so a score near its threshold can fail by chance. The gate reports the spread
  between runs so a flaky score can be told from a real drop.
