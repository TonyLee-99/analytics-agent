"""Write results/v2/headline.json: every v2 number quoted in the README and docs (see eval/headline.py)."""

import json

from analytics_agent.copilot.settings import V2_RESULTS
from analytics_agent.eval.headline import build, check_docs

h = build()
(V2_RESULTS / "headline.json").write_text(json.dumps(h, indent=1, ensure_ascii=False) + "\n")
print(json.dumps(h, indent=1))
for line in check_docs(h):
    print("STALE", line)
