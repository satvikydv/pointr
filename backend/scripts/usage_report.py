"""Sums up llm_usage log lines into cost per request type.

Reads the backend's logs (stdin or files) and prints, per kind of request
and model: how many requests, their average tokens, and their average and
90th-percentile cost. Calls are grouped by request first, so an agent run
that made five model calls counts once, at the cost of all five.

    docker compose logs --no-log-prefix api worker | python scripts/usage_report.py
    python scripts/usage_report.py api.log worker.log

Standard library only, so it runs anywhere Python does.
"""
import json
import statistics
import sys
from collections import defaultdict


def parse(lines):
    """llm_usage records from log lines, skipping everything else (including
    a `docker compose logs` prefix before the JSON)."""
    for line in lines:
        start = line.find("{")
        if start == -1 or '"llm_usage"' not in line:
            continue
        try:
            rec = json.loads(line[start:])
        except ValueError:
            continue
        if rec.get("event") == "llm_usage":
            yield rec


def by_request(records):
    """One entry per request: its kind, models and summed tokens and cost.
    A null cost on any call (a model with no price) makes the request's cost
    unknown rather than understated."""
    reqs = {}
    for i, r in enumerate(records):
        rid = r.get("request_id") or f"untagged-{i}"
        q = reqs.setdefault(rid, {
            "kind": r.get("kind", "untagged") + ("/whiteboard" if r.get("whiteboard") else ""),
            "models": set(), "calls": 0, "input": 0, "output": 0, "reasoning": 0, "cost": 0.0,
        })
        # A walkthrough is tagged whiteboard once its first board step arrives.
        if r.get("whiteboard") and not q["kind"].endswith("/whiteboard"):
            q["kind"] += "/whiteboard"
        q["models"].add(r.get("model", "?"))
        q["calls"] += 1
        q["input"] += r.get("input_tokens", 0)
        q["output"] += r.get("output_tokens", 0)
        q["reasoning"] += r.get("reasoning_tokens", 0)
        if r.get("cost_usd") is None or q["cost"] is None:
            q["cost"] = None
        else:
            q["cost"] += r["cost_usd"]
    return list(reqs.values())


def p90(values):
    if len(values) < 2:
        return values[0] if values else 0.0
    return statistics.quantiles(values, n=10)[-1]


def report(requests):
    groups = defaultdict(list)
    for q in requests:
        groups[(q["kind"], "+".join(sorted(q["models"])))].append(q)

    header = f"{'kind':<20} {'model':<24} {'requests':>8} {'calls/req':>9} {'in tok':>8} {'out tok':>8} {'think':>7} {'avg $':>10} {'p90 $':>10} {'$ / 1000':>9}"
    out = [header, "-" * len(header)]
    for (kind, model), qs in sorted(groups.items()):
        n = len(qs)
        costs = [q["cost"] for q in qs if q["cost"] is not None]
        unknown = n - len(costs)
        avg = statistics.mean(costs) if costs else None
        line = (
            f"{kind:<20} {model:<24} {n:>8} {statistics.mean(q['calls'] for q in qs):>9.1f} "
            f"{statistics.mean(q['input'] for q in qs):>8.0f} {statistics.mean(q['output'] for q in qs):>8.0f} "
            f"{statistics.mean(q['reasoning'] for q in qs):>7.0f} "
            + (f"{avg:>10.6f} {p90(costs):>10.6f} {avg * 1000:>9.3f}" if avg is not None else f"{'no price':>10} {'':>10} {'':>9}")
        )
        if unknown and costs:
            line += f"  ({unknown} without a price)"
        out.append(line)
    return "\n".join(out)


def main(argv):
    if len(argv) > 1:
        lines = []
        for path in argv[1:]:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines.extend(f)
    else:
        lines = sys.stdin
    requests = by_request(list(parse(lines)))
    if not requests:
        print("No llm_usage lines found.")
        return 1
    print(report(requests))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
