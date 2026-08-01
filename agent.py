#!/usr/bin/env python3
"""
reconcile_agent.py — loop engineering applied to bank-feed vs. GL reconciliation.

The loop's job: match every bank transaction to a GL entry where possible,
and for everything that can't be cleanly matched, produce a specific,
justified flag (timing difference, duplicate charge, amount mismatch,
unrecorded item) rather than a generic "doesn't match."

Loop anatomy:
  1. Goal              -> every bank_id and gl_id is either matched or flagged
  2. Tools             -> get_unmatched, match_transaction, flag_discrepancy, finish
  3. Observation       -> get_unmatched result shrinks each time something is resolved
  4. Decision          -> model picks the next unresolved item and a strategy
  5. Stop condition     -> get_unmatched returns empty, verified by the loop itself
                           (not just trusted from the model's word) before finish
                           is accepted

Usage:
  export ANTHROPIC_API_KEY=sk-ant-...
  python3 agent.py --period "July 2025" --tolerance-days 2 --tolerance-amount 5.00
  python3 agent.py --resume runs/<run_id>.json
"""

import argparse
import csv
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from anthropic import Anthropic

MODEL = "claude-sonnet-4-6"
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
RUNS_DIR = BASE_DIR / "runs"
RUNS_DIR.mkdir(exist_ok=True)


# --------------------------------------------------------------------------
# Data access
# --------------------------------------------------------------------------

def load_csv(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------
# Tools — the loop can only act on the ledgers through these.
# --------------------------------------------------------------------------

TOOL_SPECS = [
    {
        "name": "get_unmatched",
        "description": (
            "Return all GL entries and bank transactions that are not yet matched "
            "or flagged. Call this to see current progress and to see full details "
            "(date, amount, description) of remaining items before deciding the "
            "next action."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "match_transaction",
        "description": (
            "Record that a GL entry and a bank transaction represent the same "
            "underlying transaction. Only use this when amounts match exactly "
            "(or the loop's stated amount tolerance) and dates are within the "
            "stated date tolerance -- explain any timing difference in the note."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "gl_id": {"type": "string"},
                "bank_id": {"type": "string"},
                "note": {"type": "string", "description": "Why these match, including any timing/date difference."},
            },
            "required": ["gl_id", "bank_id", "note"],
        },
    },
    {
        "name": "flag_discrepancy",
        "description": (
            "Record an item (or pair) that cannot be cleanly matched. Use a specific "
            "category, not a generic 'no match'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "gl_id": {"type": "string", "description": "GL id involved, or empty string if none."},
                "bank_id": {"type": "string", "description": "Bank id involved, or empty string if none."},
                "category": {
                    "type": "string",
                    "enum": [
                        "amount_mismatch",
                        "duplicate_charge",
                        "unrecorded_in_gl",
                        "unrecorded_in_bank",
                        "other",
                    ],
                },
                "reason": {"type": "string"},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                "suggested_action": {"type": "string"},
            },
            "required": ["category", "reason", "confidence", "suggested_action"],
        },
    },
    {
        "name": "finish",
        "description": (
            "End the loop and produce the final reconciliation report. This will be "
            "REJECTED if any GL or bank item is still unmatched and unflagged -- "
            "call get_unmatched first to confirm the remaining list is empty."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
    },
]


class ReconciliationEngine:
    """Holds ledger data plus match/flag state — the actual source of truth
    the loop is required to check itself against, rather than trusting the
    model's account of its own progress."""

    def __init__(self, gl: list[dict], bank: list[dict], tolerance_days: int, tolerance_amount: float):
        self.gl = {r["gl_id"]: r for r in gl}
        self.bank = {r["bank_id"]: r for r in bank}
        self.tolerance_days = tolerance_days
        self.tolerance_amount = tolerance_amount
        self.matches: list[dict] = []
        self.flags: list[dict] = []

    def resolved_gl_ids(self):
        ids = {m["gl_id"] for m in self.matches}
        ids |= {f["gl_id"] for f in self.flags if f.get("gl_id")}
        return ids

    def resolved_bank_ids(self):
        ids = {m["bank_id"] for m in self.matches}
        ids |= {f["bank_id"] for f in self.flags if f.get("bank_id")}
        return ids

    def unmatched(self) -> dict:
        gl_left = {k: v for k, v in self.gl.items() if k not in self.resolved_gl_ids()}
        bank_left = {k: v for k, v in self.bank.items() if k not in self.resolved_bank_ids()}
        return {"unmatched_gl": gl_left, "unmatched_bank": bank_left}

    def is_complete(self) -> bool:
        u = self.unmatched()
        return not u["unmatched_gl"] and not u["unmatched_bank"]

    def do_match(self, gl_id: str, bank_id: str, note: str) -> str:
        if gl_id not in self.gl:
            return f"ERROR: unknown gl_id {gl_id}"
        if bank_id not in self.bank:
            return f"ERROR: unknown bank_id {bank_id}"
        if gl_id in self.resolved_gl_ids():
            return f"ERROR: {gl_id} already resolved"
        if bank_id in self.resolved_bank_ids():
            return f"ERROR: {bank_id} already resolved"
        self.matches.append({"gl_id": gl_id, "bank_id": bank_id, "note": note})
        return f"matched {gl_id} <-> {bank_id}"

    def do_flag(self, gl_id: str, bank_id: str, category: str, reason: str, confidence: str, suggested_action: str) -> str:
        if gl_id and gl_id in self.resolved_gl_ids():
            return f"ERROR: {gl_id} already resolved"
        if bank_id and bank_id in self.resolved_bank_ids():
            return f"ERROR: {bank_id} already resolved"
        self.flags.append(
            {
                "gl_id": gl_id or None,
                "bank_id": bank_id or None,
                "category": category,
                "reason": reason,
                "confidence": confidence,
                "suggested_action": suggested_action,
            }
        )
        return f"flagged (category={category})"

    def report(self, summary: str) -> dict:
        return {
            "summary": summary,
            "matches": self.matches,
            "flags": self.flags,
            "totals": {
                "gl_entries": len(self.gl),
                "bank_transactions": len(self.bank),
                "matched_pairs": len(self.matches),
                "flagged_items": len(self.flags),
            },
        }


SYSTEM_PROMPT_TEMPLATE = """You are an autonomous bank-to-GL reconciliation loop for the period {period}.

You will not be re-prompted between steps -- decide the next action yourself each turn.

Tolerances for this run: dates within {tol_days} day(s) count as the same timing;
amount differences under ${tol_amount:.2f} count as immaterial rounding, not a mismatch.

Method:
1. Call get_unmatched to see what's left.
2. For each remaining bank transaction, look for a GL entry with the same amount
   (within tolerance) and a plausible date/description. Call match_transaction if
   you find one, explaining any timing gap in the note.
3. If a bank transaction has no plausible GL counterpart, or vice versa, or the
   amounts differ beyond tolerance, or you see two bank transactions that look like
   the same charge twice -- call flag_discrepancy with a SPECIFIC category and reason.
   Do not match items just to clear the list; an incorrect match is worse than a flag.
4. Repeat until get_unmatched returns nothing on both sides.
5. Only then call finish with a short summary of what you found overall (how many
   clean matches, how many flags, and the general nature of the flags).

Work through items one at a time and re-check get_unmatched periodically so you don't
lose track of what's left.
"""


def make_tool_executor(engine: ReconciliationEngine):
    def execute(name: str, inp: dict) -> str:
        if name == "get_unmatched":
            return json.dumps(engine.unmatched())
        if name == "match_transaction":
            return engine.do_match(inp["gl_id"], inp["bank_id"], inp["note"])
        if name == "flag_discrepancy":
            return engine.do_flag(
                inp.get("gl_id", ""), inp.get("bank_id", ""), inp["category"],
                inp["reason"], inp["confidence"], inp["suggested_action"],
            )
        if name == "finish":
            if not engine.is_complete():
                remaining = engine.unmatched()
                return (
                    "REJECTED: items remain unresolved -- "
                    f"{len(remaining['unmatched_gl'])} GL, {len(remaining['unmatched_bank'])} bank. "
                    "Call get_unmatched, then resolve each before calling finish again."
                )
            return "OK: all items resolved, finish accepted"
        return f"ERROR: unknown tool {name}"
    return execute


# --------------------------------------------------------------------------
# State persistence
# --------------------------------------------------------------------------

def save_state(path: Path, state: dict):
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(state, indent=2, default=str))


def load_state(path: Path) -> dict:
    return json.loads(path.read_text())


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------

def run_loop(state: dict, state_path: Path, engine: ReconciliationEngine, client: Anthropic, max_iterations: int, verbose=True):
    execute = make_tool_executor(engine)

    while state["status"] == "running":
        if state["iteration"] >= max_iterations:
            state["status"] = "stopped"
            print(f"\n[loop] stopped: hit max_iterations ({max_iterations}) before finishing.")
            break

        state["iteration"] += 1
        if verbose:
            print(f"\n--- iteration {state['iteration']}/{max_iterations} ---")

        response = client.messages.create(
            model=MODEL,
            max_tokens=2000,
            system=state["system_prompt"],
            tools=TOOL_SPECS,
            messages=state["messages"],
        )

        assistant_content = [b.model_dump() for b in response.content]
        state["messages"].append({"role": "assistant", "content": assistant_content})

        for b in response.content:
            if b.type == "text" and verbose:
                print(f"[agent] {b.text.strip()}")

        tool_calls = [b for b in response.content if b.type == "tool_use"]
        if not tool_calls:
            state["messages"].append({"role": "user", "content": "Continue: call a tool, or finish if truly done."})
            save_state(state_path, state)
            continue

        results = []
        finished_ok = False
        for call in tool_calls:
            if verbose:
                print(f"[tool] {call.name}({json.dumps(call.input)[:200]})")
            result = execute(call.name, call.input)
            if verbose:
                print(f"[result] {str(result)[:300]}")
            results.append({"type": "tool_result", "tool_use_id": call.id, "content": str(result)})
            if call.name == "finish" and result.startswith("OK"):
                finished_ok = True
                state["final_summary"] = call.input.get("summary", "")

        state["messages"].append({"role": "user", "content": results})

        # Persist engine state alongside message history every iteration.
        state["engine_snapshot"] = {"matches": engine.matches, "flags": engine.flags}
        save_state(state_path, state)

        if finished_ok:
            state["status"] = "finished"
            state["report"] = engine.report(state["final_summary"])
            save_state(state_path, state)
            print(f"\n[loop] finished. {state['report']['totals']}")
            break

    return state


def main():
    parser = argparse.ArgumentParser(description="Bank-to-GL reconciliation loop")
    parser.add_argument("--period", default="July 2025")
    parser.add_argument("--gl-file", default=str(DATA_DIR / "gl.csv"))
    parser.add_argument("--bank-file", default=str(DATA_DIR / "bank_feed.csv"))
    parser.add_argument("--tolerance-days", type=int, default=2)
    parser.add_argument("--tolerance-amount", type=float, default=5.00)
    parser.add_argument("--max-iterations", type=int, default=25)
    parser.add_argument("--resume", help="Path to a saved run JSON to continue")
    args = parser.parse_args()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Set ANTHROPIC_API_KEY in your environment first.")
    client = Anthropic()

    gl = load_csv(Path(args.gl_file))
    bank = load_csv(Path(args.bank_file))
    engine = ReconciliationEngine(gl, bank, args.tolerance_days, args.tolerance_amount)

    if args.resume:
        state_path = Path(args.resume)
        state = load_state(state_path)
        state["status"] = "running"
        snap = state.get("engine_snapshot", {"matches": [], "flags": []})
        engine.matches = snap["matches"]
        engine.flags = snap["flags"]
        print(f"[loop] resuming run {state['run_id']} at iteration {state['iteration']}")
    else:
        system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
            period=args.period, tol_days=args.tolerance_days, tol_amount=args.tolerance_amount
        )
        state = {
            "run_id": str(uuid.uuid4())[:8],
            "period": args.period,
            "iteration": 0,
            "status": "running",
            "system_prompt": system_prompt,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"Reconcile the bank feed against the GL for {args.period}. "
                        f"There are {len(gl)} GL entries and {len(bank)} bank transactions. "
                        "Start by calling get_unmatched."
                    ),
                }
            ],
        }
        state_path = RUNS_DIR / f"{state['run_id']}.json"
        save_state(state_path, state)
        print(f"[loop] starting run {state['run_id']} ({len(gl)} GL entries, {len(bank)} bank txns)")
        print(f"[loop] state file: {state_path}")

    final_state = run_loop(state, state_path, engine, client, args.max_iterations)

    if final_state["status"] == "finished":
        report = final_state["report"]
        print("\n===== RECONCILIATION REPORT =====")
        print(json.dumps(report, indent=2))
        report_path = state_path.with_suffix(".report.json")
        report_path.write_text(json.dumps(report, indent=2))
        print(f"\n[loop] report saved to {report_path}")
    else:
        print(f"\n[loop] status: {final_state['status']} -- state saved at {state_path}")


if __name__ == "__main__":
    main()
