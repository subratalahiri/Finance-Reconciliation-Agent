# Reconciliation loop — a real-world loop engineering POC

A finance-team task, run as a loop instead of a chat: match every bank
transaction to a GL entry, and flag anything that can't be cleanly matched
with a specific, justified reason. The loop runs until every line is
resolved one way or the other — not until it "feels done."

## Why this is a loop, not just a prompt

You can't reconcile a period in one shot. It's inherently iterative: pull
the unmatched list, try to match the next item, maybe it doesn't match
cleanly, decide if that's a timing difference / duplicate / real error,
record it, check what's left, repeat. That's exactly the shape loop
engineering is for.

## The five loop pieces, mapped to this project

| Piece | Implementation |
|---|---|
| **Goal** | every GL entry and every bank transaction ends up matched or flagged — checked programmatically, not just asserted by the model |
| **Tools** | `get_unmatched`, `match_transaction`, `flag_discrepancy`, `finish` |
| **Observation** | `get_unmatched` shrinks as the loop progresses; the model sees this every time it checks |
| **Decision** | model picks the next item and decides match vs. flag vs. keep investigating |
| **Stop condition** | `finish` is **rejected by the tool itself** (not just discouraged in the prompt) if anything is still unresolved — see `ReconciliationEngine.is_complete()` in `agent.py` |

That rejection-on-incomplete behavior is the important bit for a finance
use case: you don't want the loop to be able to talk itself into "done"
while three transactions are still hanging. The check is code, not a
suggestion to the model.

## Sample data

`data/gl.csv` and `data/bank_feed.csv` contain 12 GL entries and 13 bank
transactions for July 2025, with intentional discrepancies baked in so you
can see the loop reason through real cases:

- **Timing difference**: GL-007 posted 7/12, bank cleared 7/13 — same amount, one day apart
- **Amount mismatch**: GL-006 is -$1,000.00, bank shows -$950.00 — a $50 short payment
- **Duplicate charge**: BK-110 and BK-111 are identical "CAFE ROMA" charges but there's only one GL entry (GL-010)
- **Unrecorded bank fee**: BK-113, a $35 service fee, has no GL entry at all
- **Unrecorded in bank**: GL-012 (Zoom subscription) has no matching bank transaction — could be a timing issue at period-end, could be an error

Everything else is a clean, exact match.

## Setup

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
```

## Run it

```bash
python3 agent.py --period "July 2025" --tolerance-days 2 --tolerance-amount 5.00
```

You'll see the loop pull the unmatched list, work through matches, flag the
five discrepancies above with real reasoning, re-check, and only then call
`finish`. At the end it writes:

- `runs/<run_id>.json` — full state, message history, resumable
- `runs/<run_id>.report.json` — the final structured report (matches, flags with category/reason/confidence/suggested action, totals)

## Resume an interrupted run

```bash
python3 agent.py --resume runs/<run_id>.json
```

## Adapting this to your actual data

- Replace `data/gl.csv` / `data/bank_feed.csv` with real exports, or swap
  `load_csv()` for a call into your GL system / bank API.
- The flag `category` enum in `TOOL_SPECS` controls what kinds of
  discrepancies the model can report — extend it to match your chart of
  exceptions (e.g. `fx_difference`, `bank_fee`, `nsf_reversal`).
- For anything touching real money, don't let `match_transaction` be final —
  route `flags` (and even `matches` above a $ threshold) to a human review
  queue before they're considered closed. The loop is good at doing the
  first pass at scale; a person should still sign off on anything material.
- Add an `attach_supporting_doc` tool if you want it to pull invoices/receipts
  as evidence for its matches and flags, not just describe them in text.

## Files

```
agent.py                  the loop + reconciliation engine
data/gl.csv               sample general ledger
data/bank_feed.csv        sample bank feed
requirements.txt          one dependency: anthropic
runs/                     saved state + reports (created automatically)
```
