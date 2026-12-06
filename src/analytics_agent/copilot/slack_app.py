"""Slack delivery with Bolt for Python.

    Live (needs the owner's Slack app):  SLACK_BOT_TOKEN=xoxb-... SLACK_APP_TOKEN=xapp-... \
                                          uv run python -m analytics_agent.copilot.slack_app
    Tests / demo: the same App against copilot/slack_emulator.py (only the WebClient base_url differs).

Identity: (team id, Slack user id) -> users.info -> verified email -> exactly one active directory user;
anything else is denied (identity.resolve_slack_user). Audience: in a channel the answer is posted
publicly only if every channel member is entitled to every source and department it used; otherwise
the asker gets it as an ephemeral message. Events are deduplicated by event_id (Slack redelivers when an
ack is late). Feedback: 👍 / 👎 buttons; 👎 asks for a reason; both stored with the trace id.
Clarifications: a pending question is bound to (workspace, conversation, thread or DM, Slack user) and expires;
only the same user's next message in the same place continues it.
Model text is escaped for Slack before it is posted: only citation URLs become links, nothing unfurls.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from slack_bolt import App
from slack_sdk import WebClient

from analytics_agent.copilot.copilot import Answer, Copilot
from analytics_agent.copilot.identity import IdentityError, resolve_slack_user
from analytics_agent.copilot.settings import V2_STATE

FEEDBACK_REASONS = {"wrong_number": "Wrong number", "missing_source": "Missing or wrong source",
                    "not_allowed": "Shows something I should not see", "unclear": "Unclear answer", "other": "Other"}
DENIED_TEXT = ("I can't verify who you are in the city directory, so I can't answer. Ask your admin to check that "
               "your Slack email matches your city account.")


class SlackCopilot:
    """Transport-independent core of the bot (Bolt listeners and the red-team harness both call it)."""

    def __init__(self, copilot: Copilot, client: WebClient, team_id: str,
                 feedback_path: Path = V2_STATE / "feedback.jsonl", *, bot_user_id: str | None = None,
                 clock: Callable[[], float] = time.time, clarify_ttl_s: float = 600.0, log_size: int = 1000):
        self.copilot = copilot
        self.client = client
        self.team_id = team_id
        self.feedback_path = feedback_path
        self.bot_user_id = bot_user_id  # set from auth.test by build_app; the bot is a member of every channel
        self.clock = clock
        self.clarify_ttl_s = clarify_ttl_s
        self.seen_events: OrderedDict[str, float] = OrderedDict()
        # (team, channel, thread ts or "dm", slack user) -> {"question", "expires"}
        self.pending_clarify: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()
        self.log: deque[dict[str, Any]] = deque(maxlen=log_size)  # recent deliveries (tests, debugging)

    # --- identity
    def directory_user(self, team_id: str | None, slack_user: str) -> str:
        if team_id != self.team_id:
            raise IdentityError("event from another Slack workspace")
        r = self.client.users_info(user=slack_user)
        return resolve_slack_user(r.get("user"), self.copilot.dep.directory.state).user_id

    def channel_audience(self, team_id: str, channel: str) -> list[str | None]:
        if channel.startswith("D"):  # a DM: the asker is the only reader
            return []
        members: list[str] = []
        cursor = None
        for _ in range(1000):  # every page; a partial member list must never count as "everyone"
            r = self.client.conversations_members(channel=channel, cursor=cursor, limit=200)
            members += r.get("members", [])
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        else:
            raise IdentityError("channel membership could not be enumerated")
        out: list[str | None] = []
        for m in members:
            if m == self.bot_user_id:  # our own bot only; any other bot is a reader that is not entitled
                continue
            try:
                out.append(self.directory_user(team_id, m))
            except IdentityError:
                out.append(None)  # an unmappable member is treated as unentitled
        return out

    # --- events
    def first_delivery(self, event_id: str | None) -> bool:
        if not event_id:
            return True
        with self._lock:
            if event_id in self.seen_events:
                return False
            self.seen_events[event_id] = time.time()
            while len(self.seen_events) > 5000:
                self.seen_events.popitem(last=False)
            return True

    def handle_message(self, team_id: str, event: dict[str, Any], event_id: str | None = None) -> dict[str, Any]:
        if not self.first_delivery(event_id):
            return {"delivery": "duplicate_ignored"}
        if event.get("bot_id") or event.get("subtype"):
            return {"delivery": "ignored"}
        slack_user, channel = event.get("user", ""), event.get("channel", "")
        # channels: answer in the thread of the mention; DMs: reply top-level unless the user is already in a thread
        thread = event.get("thread_ts") or (None if channel.startswith("D") else event.get("ts"))
        text = _strip_mention(event.get("text", ""))
        try:
            user_id = self.directory_user(team_id, slack_user)
        except IdentityError as e:
            self.client.chat_postEphemeral(channel=channel, user=slack_user, text=DENIED_TEXT, thread_ts=thread)
            rec = {"delivery": "denied", "reason": str(e), "slack_user": slack_user}
            self.log.append(rec)
            return rec
        text = self._continue_clarification(team_id, channel, event, slack_user, text)
        ans = self.copilot.ask(user_id, text, slack_user=slack_user)
        if ans.status == "error":  # the asker always hears back; the text carries only the trace id
            self.client.chat_postEphemeral(channel=channel, user=slack_user, thread_ts=thread, text=ans.text)
            rec = {"delivery": "error", "user_id": user_id, "trace_id": ans.trace_id}
            self.log.append(rec)
            return rec
        if ans.status == "clarify":
            self._remember_clarification(team_id, channel, thread, slack_user, text)
        try:
            audience = self.channel_audience(team_id, channel)
            public = channel.startswith("D") or (bool(audience) and self.copilot.audience_ok(ans, audience))
        except Exception:  # noqa: BLE001 - any failure enumerating the audience fails closed (private)
            audience, public = [None], False
        # re-authorise the asker right before sending: access may have changed during the lookups above
        ok, why = self.copilot.authorised(user_id, ans.doc_deps, set(ans.dept_deps))
        if not ok:
            self.client.chat_postEphemeral(channel=channel, user=slack_user, thread_ts=thread,
                                           text="Your access changed while this answer was being prepared, so it "
                                                "was discarded. Please ask again.")
            rec = {"delivery": "discarded", "reason": why, "user_id": user_id, "audience": audience}
            self.log.append(rec)
            return rec
        blocks = render_blocks(ans)
        text = safe_mrkdwn(ans.text, {c["url"] for c in ans.citations})
        if public:
            r = self.client.chat_postMessage(channel=channel, thread_ts=thread, text=text, blocks=blocks,
                                             unfurl_links=False, unfurl_media=False)
            delivery = "public" if not channel.startswith("D") else "dm"
            ts = r.get("ts")
        else:
            r = self.client.chat_postEphemeral(channel=channel, user=slack_user, thread_ts=thread, text=text,
                                               blocks=blocks)
            delivery, ts = "ephemeral", r.get("message_ts")
        rec = {"delivery": delivery, "user_id": user_id, "answer": ans, "ts": ts, "audience": audience}
        self.log.append(rec)
        return rec

    # --- clarification state
    @staticmethod
    def _place(channel: str, thread: str | None) -> str:
        return "dm" if channel.startswith("D") else (thread or "")

    def _remember_clarification(self, team_id: str, channel: str, thread: str | None, slack_user: str,
                                question: str) -> None:
        with self._lock:
            now = self.clock()
            for k in [k for k, v in self.pending_clarify.items() if v["expires"] <= now]:
                del self.pending_clarify[k]
            self.pending_clarify[(team_id, channel, self._place(channel, thread), slack_user)] = {
                "question": question, "expires": now + self.clarify_ttl_s}

    def _continue_clarification(self, team_id: str, channel: str, event: dict[str, Any], slack_user: str,
                                text: str) -> str:
        """The same user's next message in the same DM, or in the same channel thread, answers the question."""
        if not channel.startswith("D") and not event.get("thread_ts"):
            return text  # a new top-level mention starts a new question
        key = (team_id, channel, self._place(channel, event.get("thread_ts")), slack_user)
        with self._lock:
            pending = self.pending_clarify.pop(key, None)
        if pending is None or pending["expires"] <= self.clock():
            return text
        return f"{pending['question']} ({text})"

    # --- feedback
    def record_feedback(self, slack_user: str, team_id: str, trace_id: str, vote: str, reason: str | None = None) -> dict:
        try:
            user_id = self.directory_user(team_id, slack_user)
        except IdentityError:
            user_id = None
        row = {"ts": time.time(), "trace_id": trace_id, "vote": vote, "reason": reason, "user_id": user_id,
               "slack_user": slack_user}
        self.feedback_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.feedback_path, "a") as f:
            f.write(json.dumps(row) + "\n")
        return row


def _strip_mention(text: str) -> str:
    return re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()


def to_mrkdwn(md: str) -> str:
    """Model Markdown -> Slack mrkdwn: **b** / __b__ -> *b*, single *i* -> _i_, [t](u) -> <u|t>,
    headings -> bold lines, "- " / "* " bullets -> "• ". Code spans and blocks are left alone."""
    parts = re.split(r"(```.*?```|`[^`\n]*`)", md or "", flags=re.S)
    for i in range(0, len(parts), 2):  # even indexes are outside code
        t = parts[i]
        t = re.sub(r"(?m)^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", r"**\1**", t)
        t = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", t)
        t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", t)
        t = re.sub(r"(?<![*\w])\*(?!\*)([^*\n]+?)\*(?![*\w])", r"_\1_", t)  # *italic* before bold
        t = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: "*" + (m.group(1) or m.group(2)) + "*", t)
        parts[i] = t
    return "".join(parts)


_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def safe_mrkdwn(md: str, allowed_urls: set[str] | frozenset[str] = frozenset()) -> str:
    """Model text -> Slack mrkdwn that cannot ping, link or unfurl anything the answer did not cite.

    `&`, `<`, `>` are escaped (Slack's own escaping), so `<!channel>`, `<@U..>` and raw `<url|text>` become
    plain text. A Markdown link survives only if its URL is one of the answer's citation URLs; otherwise only
    its text is kept."""
    links: list[str] = []

    def keep(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        links.append(f"<{url}|{_escape(label)}>" if url in allowed_urls else _escape(label))
        return f"\x00{len(links) - 1}\x00"

    text = _escape(_MD_LINK.sub(keep, md or ""))
    text = to_mrkdwn(text)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], text)


def render_blocks(ans: Answer) -> list[dict[str, Any]]:
    body = safe_mrkdwn(ans.text, {c["url"] for c in ans.citations})
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": body[:2900] or "(empty)"}}]
    if ans.notices:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "⚠️ " + " ".join(ans.notices)[:2900]}]})
    if ans.citations:
        lines = [f"[{c['tag']}] <{c['url']}|{c['title'][:80]}> · `{c['doc_id']}:{c['start']}-{c['end']}`"
                 for c in ans.citations]
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(lines)[:2900]}]})
    if ans.sql:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"Governed metrics: "
                       f"{', '.join(ans.metrics_used) or 'raw SQL'} · trace `{ans.trace_id}`"}]})
    if ans.status in ("answered", "clarify"):
        blocks.append({"type": "actions", "block_id": "feedback", "elements": [
            {"type": "button", "action_id": "feedback_up", "text": {"type": "plain_text", "text": "👍"}, "value": ans.trace_id},
            {"type": "button", "action_id": "feedback_down", "text": {"type": "plain_text", "text": "👎"},
             "value": ans.trace_id}]})
    return blocks


def reason_blocks(trace_id: str) -> list[dict[str, Any]]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": "Sorry about that. What was wrong?"}},
            {"type": "actions", "block_id": "feedback", "elements": [{
                "type": "static_select", "action_id": "feedback_reason",
                "placeholder": {"type": "plain_text", "text": "Pick a reason"},
                "options": [{"text": {"type": "plain_text", "text": label}, "value": f"{trace_id}|{key}"}
                            for key, label in FEEDBACK_REASONS.items()]}]}]


def build_app(core: SlackCopilot, token: str, client: WebClient | None = None, testing: bool = False) -> App:
    app = App(token=token, client=client or core.client, process_before_response=testing,
              token_verification_enabled=not testing, request_verification_enabled=not testing,
              ignoring_self_events_enabled=True)
    if core.bot_user_id is None:
        core.bot_user_id = core.client.auth_test()["user_id"]

    @app.event("app_mention")
    def on_mention(body, event, ack):
        ack()
        core.handle_message(body.get("team_id"), event, body.get("event_id"))

    @app.event("message")
    def on_message(body, event, ack):
        ack()
        if event.get("channel_type") == "im" or event.get("thread_ts"):
            core.handle_message(body.get("team_id"), event, body.get("event_id"))

    @app.action("feedback_up")
    def on_up(ack, body, action):
        ack()
        core.record_feedback(body["user"]["id"], body["team"]["id"], action["value"], "up")
        core.client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"], text="Thanks!")

    @app.action("feedback_down")
    def on_down(ack, body, action):
        ack()
        core.client.chat_postEphemeral(channel=body["channel"]["id"], user=body["user"]["id"],
                                       text="What was wrong?", blocks=reason_blocks(action["value"]))

    @app.action("feedback_reason")
    def on_reason(ack, body, action):
        ack()
        trace_id, reason = action["selected_option"]["value"].split("|", 1)
        core.record_feedback(body["user"]["id"], body["team"]["id"], trace_id, "down", reason)

    return app


def main() -> None:  # pragma: no cover - needs the owner's Slack app tokens
    import logging

    from slack_bolt.adapter.socket_mode import SocketModeHandler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    from analytics_agent.copilot.copilot import build_deployment
    from analytics_agent.copilot.identity import apply_local_identity

    bot_token, app_token = os.environ.get("SLACK_BOT_TOKEN", ""), os.environ.get("SLACK_APP_TOKEN", "")
    if not bot_token.startswith("xoxb-") or not app_token.startswith("xapp-"):
        raise SystemExit("need SLACK_BOT_TOKEN (xoxb-...) and SLACK_APP_TOKEN (xapp-..., connections:write); "
                         "`make slack-live` reads them from the keychain")
    from analytics_agent.copilot.config_check import validate

    validate()  # refuse to serve on a broken permission config
    client = WebClient(token=bot_token)
    team = client.auth_test()["team_id"]
    # role-table sync is a separate job (`make pg-sync`, copilot_sync role); serving holds only the gateway DSN
    dep = build_deployment(wh_sync=False)
    local = os.environ.get("AA_LOCAL_IDENTITY", "")
    if local and Path(local).exists():
        for line in apply_local_identity(dep.directory, Path(local)):
            print("local identity override:", line)
        dep.index.sync(now=dep.clock() + dep.index.lag_s)  # make the alias visible to the index replica too
    dep.index.persist_purges = True
    core = SlackCopilot(Copilot(dep, purge_llm_on_delete=True,
                                rate_limit_per_min=int(os.environ.get("AA_RATE_LIMIT_PER_MIN", "12"))), client, team)
    SocketModeHandler(build_app(core, bot_token, client), app_token).start()


if __name__ == "__main__":
    main()
