"""Shared state and policy resolution for the memory-reclaim scripts.

State lives in ONE place per user: ~/.claude/memory-reclaim/ (override with MEMORY_RECLAIM_DIR).
Memory, like disk, is a machine-wide resource. The policy is the owner's file,
<state>/policy.json (override with MEMORY_RECLAIM_POLICY). These scripts read it and never write it.
"""
import json
import os


def state_dir():
    d = os.environ.get("MEMORY_RECLAIM_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "memory-reclaim")
    os.makedirs(d, exist_ok=True)
    return d


def policy_path():
    return os.environ.get("MEMORY_RECLAIM_POLICY") or os.path.join(state_dir(), "policy.json")


def load_policy():
    """Return the policy dict, or None when the file is missing or unreadable (callers fail closed)."""
    try:
        with open(policy_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ledger_path():
    return os.path.join(state_dir(), "ledger.jsonl")


def read_ledger():
    out = []
    try:
        with open(ledger_path()) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out
