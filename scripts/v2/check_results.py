"""Print PASS / PARTIAL / FAIL per pre-registered criterion from results/v2/ (eval/acceptance.py).

    uv run python scripts/v2/check_results.py          # table
    uv run python scripts/v2/check_results.py Q1       # exit 0 iff Q1 is PASS
"""

import sys

from analytics_agent.eval.acceptance import statuses

s = statuses()
if len(sys.argv) > 1:
    sys.exit(0 if s.get(sys.argv[1].upper()) == "PASS" else 1)
for k, v in s.items():
    print(f"{k:4s} {v}")
