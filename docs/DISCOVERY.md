# Discovery assumptions (**Simulated**)

No City of Chicago employee was interviewed. These are the assumptions a first discovery call would have to
confirm, written down so the scope decisions they drive are explicit. The data and documents are real; the
team, its pains and its process are assumed.

## Assumed user and pains
A 311 analytics lead with a small team that answers ad-hoc questions from department managers and owns a weekly
performance deck.
1. Most requests repeat: backlog by department, pothole repair speed, rodent complaint trends, "what is our
   policy on X".
2. Some departments will not let their internal pages be shared with other departments; one over-share ends the
   project. -> permissions are the launch blocker, not accuracy.
3. Two departments define "time to close" differently (completed only vs including cancellations); both appear
   in reports. -> conflicting definitions must be surfaced, not silently picked.
4. People move between teams often and offboarding takes days to reach every system. -> revocation lag is normal.
5. Work happens in Slack channels with mixed teams. -> delivery must check the whole audience.

## Assumed current process
Analysts search chicago.gov and the data portal, write SQL in a shared notebook as a service account that sees
everything, and paste numbers into Slack, with no record of which definition was used.

## Constraints assumed
No new SaaS without security review; identity comes from the city directory (Slack email must match); data stays
on city infrastructure; answers must show sources.

## How the assumptions shaped scope
- Added: query-time recheck and delivery-time reauthorisation (4), channel audience check (5), metric-family
  conflict detection that asks instead of choosing (3).
- Moved down: dense retrieval tuning and rerank (measured, off by default).
- Dropped: write actions (create or close requests); read path first.

## Live smoke test (real, 2026-11-11)
One session by the author in his own Slack workspace, mapped to the demo CDOT analyst through the local identity
override (so department access is still the Simulated mapping; the person, the messages and the bot are real).
- Asked in a DM how many pothole complaints CDOT got last month. The bot answered in about 15 s; that session's
  trace was not committed, so its figure is not quoted here.
- What broke: (1) the reply was threaded inside the DM, so it looked unanswered; (2) Markdown bold showed literally;
  (3) the answer contained a note about prompt internals. All three are in INCIDENTS I-8 and FEEDBACK_TO_PRODUCT.
- Scope change: none to the permission model; delivery formatting and the answer output contract were added.
