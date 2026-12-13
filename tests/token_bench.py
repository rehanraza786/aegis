#!/usr/bin/env python3
"""AEGIS token benchmark: what an agent has to read to answer seam questions,
with and without Ariadne.

Builds the test suite's six-repo fixture, indexes it with the Python edition,
then for each question compares:

  with Aegis   the one tool answer the agent reads
  without      the cheapest grep-and-read path to the same answer: each grep's
               output, plus every file it hits read whole once, because an agent
               has to open a file to see how a match is used

Tokens are estimated at 4 characters each. The "without" column is a floor: a
real agent usually runs more searches and opens more files than the minimal
chain written down here, and real source files are far longer than the
fixture's, so the gap on a real codebase is wider. Steps count tool calls.

Usage:  python3 tests/token_bench.py [--keep]
"""
import argparse
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

TOOLKIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_tests as rt  # noqa: E402  (fixture builder and helpers)

# question, the Ariadne call that answers it, the grep chain that reaches the same answer
QUESTIONS = [
    ("Who produces and consumes payments.completed?",
     ("message_flow", {"topic": "payments.completed"}),
     # the producer names the topic through ${app.kafka.payments-topic}, so the
     # literal alone misses it: find the key in config, then grep for the key
     [r"payments\.completed", r"payments-topic"]),
    ("What breaks if I change OrderPublisher?",
     ("context_pack", {"target": "OrderPublisher"}),
     [r"OrderPublisher", r"ORDERS_TOPIC|orders\.created"]),
    ("Which tables does code touch that no migration defines?",
     ("db_map", {}),
     [r"(?i)create\s*table|createTable|tableName", r"@Table|@Entity|__tablename__|\b(FROM|INTO|UPDATE|from|into|update)\s+\w+"]),
    ("Who calls the OrderQuery gRPC service, and from where?",
     ("http_map", {"path": "/OrderQuery"}),
     [r"OrderQuery"]),
    ("Which REST endpoints does nobody call?",
     ("http_map", {}),
     [r"Mapping\(|@(Get|Post|Put|Delete|Patch)\(|\b(app|router)\.(get|post|put|delete|patch)\(|\.route\(",
      r"\bfetch\(|axios|RestTemplate|WebClient|requests\.|httpx\."]),
]

SKIP_DIRS = {".git", ".ariadne", "node_modules", "generated"}


def workspace_files(ws):
    for p in ws.rglob("*"):
        if p.is_file() and not SKIP_DIRS.intersection(p.relative_to(ws).parts):
            try:
                yield p, p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue


def grep_and_read(ws, patterns):
    """Chars an agent reads following the chain: grep output, then each hit file once."""
    files = list(workspace_files(ws))
    seen, chars, steps = set(), 0, 0
    for pat in patterns:
        rx = re.compile(pat)
        out, hits = [], []
        for p, text in files:
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    out.append(f"{p.relative_to(ws)}:{n}:{line}")
                    hits.append(p)
        chars += len("\n".join(out))
        steps += 1
        for p in dict.fromkeys(hits):
            if p not in seen:
                seen.add(p)
                chars += len(p.read_text(encoding="utf-8"))
                steps += 1
    return chars, steps, len(seen)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="aegis-tokens-"))
    ws = tmp / "ws"
    ws.mkdir()
    try:
        rt.make_fixture(ws)
        ar = ws / ".ariadne"
        shutil.copytree(TOOLKIT / "payload" / "ariadne-python", ar)
        code, out = rt.pip_install(["-r", str(ar / "requirements.txt")], ws)
        assert code == 0, out[-400:]
        code, out = rt.run([sys.executable, str(ar / "indexer.py"), "--full"], ws)
        assert code == 0, out[-600:]

        os.chdir(ws)
        sys.path.insert(0, str(ar))
        import server  # noqa: E402  (the Python edition, reading the fixture's index)

        rows, tot_with, tot_without = [], 0, 0
        for question, (tool, kwargs), chain in QUESTIONS:
            answer = getattr(server, tool)(**kwargs)
            assert answer and "Error" not in answer[:40], f"{tool}: {answer[:200]}"
            w_tok = len(answer) // 4
            chars, steps, nfiles = grep_and_read(ws, chain)
            wo_tok = chars // 4
            tot_with, tot_without = tot_with + w_tok, tot_without + wo_tok
            rows.append((question, w_tok, wo_tok, steps, nfiles))

        print("| Question | With Aegis (1 call) | Without (grep and read) | Steps without |")
        print("|---|---:|---:|---:|")
        for q, w_tok, wo_tok, steps, nfiles in rows:
            print(f"| {q} | ~{w_tok:,} tokens | ~{wo_tok:,} tokens ({nfiles} files) | {steps} |")
        print(f"| **Total** | **~{tot_with:,}** | **~{tot_without:,}** | |")
        print(f"\nAegis read {tot_without / max(tot_with, 1):.1f}x fewer tokens, in 1 call per question.")
    finally:
        os.chdir(TOOLKIT)
        if args.keep:
            print(f"workspace kept: {ws}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
