"""Check an offline SpireHost events --selftest --events all report against Advisor.

Use --trace for a JSONL export of the test driver's OnDecision callbacks.
Each episode has id, passed, outcome and steps. Each step carries k (DecisionKind),
v (Verb), c (context type), id (event id), key (chosen key) and f (finished).
These are scenario observations only. Never feed them into the run journal.
"""
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace
import argparse
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
from choice_flow import menu_phase
import review


def inspect_episode(episode, schema):
    """Compare the analyzer's stopping point with the next native decision context."""
    steps = episode["steps"]
    kinds = {k.name.replace("_", "").lower(): k for k in schema.Kind}
    for i, step in enumerate(steps):
        if step["k"] != "Event" or step["v"] != "ChooseOption" or step["f"]:
            continue
        if step["id"] != episode["id"]:
            raise ValueError("Unexpected event at the opening decision")
        path = []
        for child in steps[i + 1:]:
            # The native driver exposes the context independently of the OBS
            # kind. Combat owns its own prompts, including post-fight rewards.
            combat = child["c"] == "CombatContext"
            boundary = combat or child["id"] is not None or child["c"] == "ShopContext"
            frame = SimpleNamespace(kind=kinds[child["k"].lower()], gvals={schema.G.IN_COMBAT: combat})
            phase = menu_phase(schema.Kind.EVENT, frame, schema)
            path.append(child["k"])
            if phase != ("settled" if boundary else "child"):
                raise ValueError(f"{episode['id']} {step['key']} {path} -> {phase}")
            if boundary:
                break
        else:
            if episode["outcome"] not in ("Loss", "Win"):
                raise ValueError(f"{episode['id']} {step['key']} has no result")
            path.append(episode["outcome"])
        yield step["key"], " > ".join(path)


def inspect_sweep(report, vocab, catalog, schema, traces=None):
    sweep = report["sweep"]
    names = vocab["categories"]["event"]["entries"]
    inventory = {names[int(i)]: meta for i, meta in catalog["categories"]["event"].items()}
    for key in ("DEPRECATED_EVENT", "DEPRECATED_ANCIENT_EVENT"):
        inventory.pop(key, None)
    events = {e["id"]: e for e in sweep["per_event"]}
    if (events.keys() != inventory.keys() or len(events) != len(sweep["per_event"])
            or len(events) != sweep["events"] or report["event_types_in_game"] != len(events) + 2):
        raise ValueError(f"Event inventory differs from the native host: {events.keys() ^ inventory.keys()}")
    by_event = defaultdict(list)
    if traces is not None:
        for row in traces:
            by_event[row["id"]].append(row)
        if by_event.keys() != events.keys():
            raise ValueError("Trace inventory differs from the native host")
    results = {}
    for key, e in events.items():
        seen = {o.removeprefix("Event:") for o in e["options"] if o.startswith("Event:")}
        declared = set(inventory[key]["option_keys"])
        info = dict(episodes=e["episodes"], passed=e["passed"], allowed_in=e["allowed_in"],
                    failures=e["failures"], not_chosen=e["not_chosen"], locked_seen=e["locked_seen"],
                    catalog_only=sorted(declared - seen - set(e["locked_seen"])))
        if traces is not None:
            rows = by_event[key]
            if len(rows) != e["episodes"] or sum(r["passed"] for r in rows) != e["passed"]:
                raise ValueError(f"Trace totals differ for {key}")
            paths, operations, choices = Counter(), Counter(), set()
            multistage = 0
            for row in rows:
                operations.update(t["k"] + "." + t["v"] for t in row["steps"])
                staged = list(inspect_episode(row, schema))
                multistage += int(len(staged) > 1)
                for choice, path in staged:
                    choices.add(choice)
                    paths[path] += 1
            if choices - seen:
                raise ValueError(f"Trace choices absent from the native sweep for {key}")
            info.update(operations=operations, paths=paths, multistage=multistage,
                        chosen=sorted(choices), declared_unseen=sorted(declared - choices))
        results[key] = info
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sweep", type=Path, required=True)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    advisor = review.search_game()
    schema = review.RecordingBackend(advisor).schema
    report = json.loads(args.sweep.read_bytes())
    vocab, catalog = (json.loads((advisor / "vocab" / name).read_bytes()) for name in ("vocab.json", "catalog.json"))
    traces = None
    if args.trace:
        traces = [json.loads(line) for line in args.trace.read_text("utf-8-sig").splitlines() if line]
    events = inspect_sweep(report, vocab, catalog, schema, traces)
    summary = dict(events=len(events), episodes=report["sweep"]["episodes"], host_ok=report["ok"],
                   checked_paths=sum(sum(e["paths"].values()) for e in events.values()) if traces else None,
                   never_allowed=report["sweep"]["never_allowed"], failures=report["sweep"]["failures_by_reason"],
                   coverage_gaps=report["sweep"]["coverage_gaps"])
    args.out.write_text(json.dumps(dict(summary=summary, events=events), indent=2, ensure_ascii=False), "utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    # Preserve any failing upstream self-test, including unknown-vocabulary
    # diagnostics. The runtime continues to follow Advisor's own UNK behavior.
    return int(not report["ok"] or bool(summary["coverage_gaps"]))


if __name__ == "__main__":
    sys.exit(main())
