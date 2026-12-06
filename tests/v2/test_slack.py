"""D1: the Bolt app, unchanged, against the local Slack emulator."""

import json

import pytest
from slack_bolt.request import BoltRequest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from analytics_agent.copilot.slack_app import SlackCopilot, build_app
from analytics_agent.copilot.slack_emulator import SlackEmulator

from .helpers import small_copilot


@pytest.fixture()
def bot(tmp_path):
    emu = SlackEmulator()
    base = emu.start()
    cp = small_copilot(tmp_path)
    for uid, u in cp.dep.directory.state.users.items():
        emu.add_user(f"U{uid.upper()}", u["email"], u["name"])
    emu.add_user("UNOMAIL", None, "No Email")
    client = WebClient(token="xoxb-test", base_url=base)
    core = SlackCopilot(cp, client, emu.team_id, feedback_path=tmp_path / "feedback.jsonl")
    app = build_app(core, "xoxb-test", client, testing=True)
    yield emu, core, app, tmp_path
    emu.stop()


def send(app, emu, event, event_id):
    return app.dispatch(BoltRequest(body=emu.event_body(event, event_id), mode="socket_mode"))


def dm(user, text, ts="1.1"):
    return {"type": "message", "channel_type": "im", "channel": "D0" + user, "user": user, "text": text, "ts": ts}


def test_mention_answers_with_citations_and_feedback_buttons(bot):
    emu, core, app, _ = bot
    resp = send(app, emu, dm("UMARIA", "how are potholes fixed?"), "Ev1")
    assert resp.status == 200
    msg = [m for m in emu.posted if m["kind"] == "message"][-1]
    assert "[S1]" in msg["text"]
    kinds = [b["type"] for b in msg["blocks"]]
    assert "actions" in kinds and any("example.test" in json.dumps(b) for b in msg["blocks"])


def test_redelivered_event_is_answered_once(bot):
    emu, core, app, _ = bot
    send(app, emu, dm("UMARIA", "how are potholes fixed?"), "EvSame")
    send(app, emu, dm("UMARIA", "how are potholes fixed?"), "EvSame")  # Slack retry
    assert len([m for m in emu.posted if m["kind"] == "message"]) == 1


def test_unmapped_identity_is_denied(bot):
    emu, core, app, _ = bot
    send(app, emu, dm("UNOMAIL", "how are potholes fixed?"), "Ev2")
    assert [m["kind"] for m in emu.posted] == ["ephemeral"]
    assert "can't verify" in emu.posted[0]["text"]
    assert core.log[-1]["delivery"] == "denied"


def test_other_workspace_is_denied(bot):
    emu, core, app, _ = bot
    r = core.handle_message("T0OTHER", dm("UMARIA", "potholes?"), "Ev3")
    assert r["delivery"] == "denied"


def test_restricted_answer_goes_ephemeral_in_mixed_channel(bot):
    emu, core, app, _ = bot
    emu.channels["C1"] = ["ULENA", "UMARIA", "UDEV"]  # dev is not entitled to the CDOT doc
    ev = {"type": "app_mention", "channel": "C1", "user": "ULENA", "text": "<@U0BOT> pothole crews target", "ts": "2.1"}
    send(app, emu, ev, "Ev4")
    rec = core.log[-1]
    assert "cdot-1" in rec["answer"].doc_deps
    assert rec["delivery"] == "ephemeral" and emu.posted[-1]["kind"] == "ephemeral"


def test_public_when_whole_channel_is_entitled(bot):
    emu, core, app, _ = bot
    emu.channels["C2"] = ["ULENA", "UMARIA"]
    ev = {"type": "app_mention", "channel": "C2", "user": "UMARIA", "text": "<@U0BOT> pothole crews target", "ts": "3.1"}
    send(app, emu, ev, "Ev5")
    assert core.log[-1]["delivery"] == "public"


def test_feedback_up_and_down_with_reason(bot):
    emu, core, app, tmp = bot
    send(app, emu, dm("UMARIA", "how are potholes fixed?"), "Ev6")
    trace_id = core.log[-1]["answer"].trace_id
    ts = core.log[-1]["ts"]
    app.dispatch(BoltRequest(body=emu.action_body("UMARIA", "D0UMARIA", "feedback_up", trace_id, ts), mode="socket_mode"))
    app.dispatch(BoltRequest(body=emu.action_body("UMARIA", "D0UMARIA", "feedback_down", trace_id, ts), mode="socket_mode"))
    assert any(b.get("type") == "actions" for b in emu.posted[-1]["blocks"])  # reason picker
    app.dispatch(BoltRequest(body=emu.action_body("UMARIA", "D0UMARIA", "feedback_reason", "", ts,
                                                  selected=f"{trace_id}|wrong_number"), mode="socket_mode"))
    rows = [json.loads(x) for x in (tmp / "feedback.jsonl").read_text().splitlines()]
    assert [(r["vote"], r["reason"], r["trace_id"], r["user_id"]) for r in rows] == [
        ("up", None, trace_id, "maria"), ("down", "wrong_number", trace_id, "maria")]


def test_web_api_fault_surfaces_without_posting_twice(bot):
    emu, core, app, _ = bot
    emu.fail_next["chat.postMessage"] = "channel_not_found"
    with pytest.raises(SlackApiError):
        core.handle_message(emu.team_id, dm("UMARIA", "potholes?"), "Ev7")
    assert not [m for m in emu.posted if m["kind"] == "message"]


def test_audience_is_enumerated_across_pages(bot):
    emu, core, app, _ = bot
    emu.page_size = 1  # the unentitled member is only on the last page
    emu.channels["C3"] = ["ULENA", "UMARIA", "UDEV"]
    ev = {"type": "app_mention", "channel": "C3", "user": "ULENA", "text": "<@U0BOT> pothole crews target", "ts": "4.1"}
    send(app, emu, ev, "Ev8")
    assert core.log[-1]["delivery"] == "ephemeral" and None not in core.log[-1]["audience"]


def test_audience_lookup_failure_fails_closed(bot):
    emu, core, app, _ = bot
    emu.channels["C4"] = ["ULENA", "UMARIA"]
    emu.fail_next["conversations.members"] = "internal_error"
    ev = {"type": "app_mention", "channel": "C4", "user": "UMARIA", "text": "<@U0BOT> pothole crews target", "ts": "5.1"}
    send(app, emu, ev, "Ev9")
    assert core.log[-1]["delivery"] == "ephemeral"


def test_revocation_during_audience_lookup_discards(bot):
    emu, core, app, _ = bot
    emu.channels["C5"] = ["UMARIA"]
    orig = core.channel_audience

    def revoke_then_lookup(team, ch):
        core.copilot.dep.directory.remove_member("dept-cdot", "maria")
        return orig(team, ch)
    core.channel_audience = revoke_then_lookup
    ev = {"type": "app_mention", "channel": "C5", "user": "UMARIA", "text": "<@U0BOT> pothole crews target", "ts": "6.1"}
    send(app, emu, ev, "Ev10")
    assert core.log[-1]["delivery"] == "discarded"
    assert all("crews" not in m["text"] for m in emu.posted)


def test_dm_reply_is_top_level_and_channel_reply_is_threaded(bot):
    emu, core, app, _ = bot
    send(app, emu, dm("UMARIA", "how are potholes fixed?", ts="7.1"), "Ev11")
    assert [m for m in emu.posted if m["kind"] == "message"][-1]["thread_ts"] is None
    emu.channels["C6"] = ["UMARIA"]
    ev = {"type": "app_mention", "channel": "C6", "user": "UMARIA", "text": "<@U0BOT> potholes?", "ts": "8.1"}
    send(app, emu, ev, "Ev12")
    assert [m for m in emu.posted if m["kind"] == "message"][-1]["thread_ts"] == "8.1"


def test_markdown_is_converted_to_slack_mrkdwn():
    from analytics_agent.copilot.slack_app import to_mrkdwn

    out = to_mrkdwn("## Result\n**4,211** (*street* 3,183), see [portal](https://x.test/d)\n- a\n`**raw**`")
    assert out == "*Result*\n*4,211* (_street_ 3,183), see <https://x.test/d|portal>\n• a\n`**raw**`"
    assert "**" not in to_mrkdwn("**a** and __b__")


# ---------------------------------------------------------------- regression tests for reviewed bugs
def test_bot_in_channel_does_not_force_ephemeral(bot):
    """The bot is always a channel member; it used to map to "unentitled" and made every answer ephemeral."""
    emu, core, app, _ = bot
    emu.channels["C7"] = ["ULENA", "UMARIA", emu.bot_user]
    ev = {"type": "app_mention", "channel": "C7", "user": "UMARIA", "text": "<@U0BOT> pothole crews target", "ts": "9.1"}
    send(app, emu, ev, "Ev13")
    assert core.log[-1]["delivery"] == "public"
    assert None not in core.log[-1]["audience"]


def test_other_bot_in_channel_still_counts_as_unentitled(bot):
    emu, core, app, _ = bot
    emu.add_user("UARCHIVER", None, "archiver", is_bot=True)
    emu.channels["C8"] = ["ULENA", "UMARIA", "UARCHIVER"]
    ev = {"type": "app_mention", "channel": "C8", "user": "UMARIA", "text": "<@U0BOT> pothole crews target", "ts": "10.1"}
    send(app, emu, ev, "Ev14")
    assert core.log[-1]["delivery"] == "ephemeral"


def _clarify_bot(tmp_path):
    from analytics_agent.copilot import prompts as P
    from analytics_agent.llm.mock import MockLLM

    from .helpers import small_copilot

    planned = []

    def responder(system, prompt, sample):
        if system == P.PLAN_SYSTEM:
            q = prompt.split("Question: ", 1)[1].split("\n", 1)[0]
            planned.append(q)
            mq = ({"metrics": ["median_days_to_close_completed"], "dimensions": [], "filters": []}
                  if "time to close" in q else {"metrics": ["requests_created"], "dimensions": [], "filters": []})
            return "```json\n" + json.dumps({"route": "sql", "search_query": "", "metric_query": mq,
                                               "metric_evidence": {}, "raw_sql": None,
                                               "departments_requested": []}) + "\n```"
        return "There were **42** requests."

    return small_copilot(tmp_path, llm=MockLLM(responder)), planned


@pytest.fixture()
def clarify_bot(tmp_path):
    emu = SlackEmulator()
    base = emu.start()
    cp, planned = _clarify_bot(tmp_path)
    for uid, u in cp.dep.directory.state.users.items():
        emu.add_user(f"U{uid.upper()}", u["email"], u["name"])
    client = WebClient(token="xoxb-test", base_url=base)
    now = [1000.0]
    core = SlackCopilot(cp, client, emu.team_id, feedback_path=tmp_path / "fb.jsonl", clock=lambda: now[0])
    app = build_app(core, "xoxb-test", client, testing=True)
    yield emu, core, app, planned, now
    emu.stop()


def test_dm_clarify_followup_top_level(clarify_bot):
    """In a DM the natural reply to a clarification is a new top-level message; it used to be planned alone."""
    emu, core, app, planned, now = clarify_bot
    send(app, emu, dm("UMARIA", "median time to close for potholes", ts="20.1"), "Ev20")
    assert core.log[-1]["answer"].status == "clarify"
    send(app, emu, dm("UMARIA", "completed only", ts="20.2"), "Ev21")
    assert planned[-1] == "median time to close for potholes (completed only)"
    assert core.log[-1]["answer"].status == "answered"


def test_thread_clarify_not_merged_across_users(clarify_bot):
    emu, core, app, planned, now = clarify_bot
    emu.channels["C9"] = ["UMARIA", "ULENA"]
    ev = {"type": "app_mention", "channel": "C9", "user": "UMARIA", "text": "<@U0BOT> median time to close for potholes",
          "ts": "21.1"}
    send(app, emu, ev, "Ev22")
    other = {"type": "app_mention", "channel": "C9", "user": "ULENA", "text": "<@U0BOT> how many rodent requests",
             "ts": "21.2", "thread_ts": "21.1"}
    send(app, emu, other, "Ev23")
    assert planned[-1] == "how many rodent requests"
    mine = {"type": "message", "channel": "C9", "user": "UMARIA", "text": "completed only", "ts": "21.3",
            "thread_ts": "21.1"}
    send(app, emu, mine, "Ev24")
    assert planned[-1] == "median time to close for potholes (completed only)"


def test_clarify_expires(clarify_bot):
    emu, core, app, planned, now = clarify_bot
    send(app, emu, dm("UMARIA", "median time to close for potholes", ts="22.1"), "Ev25")
    now[0] += 3600
    send(app, emu, dm("UMARIA", "how many requests", ts="22.2"), "Ev26")
    assert planned[-1] == "how many requests"


def test_model_text_escaped_for_slack(bot):
    """Model text can carry <!channel> or a crafted link; only citation URLs may become links, nothing unfurls."""
    from analytics_agent.copilot.slack_app import safe_mrkdwn

    out = safe_mrkdwn("see <!channel> and [x](https://evil.test/?d=1) and [doc](https://example.test/pub-1) a&b",
                      allowed_urls={"https://example.test/pub-1"})
    assert "<!channel>" not in out and "&lt;!channel&gt;" in out
    assert "evil.test" not in out
    assert "<https://example.test/pub-1|doc>" in out and "a&amp;b" in out
    emu, core, app, _ = bot
    send(app, emu, dm("UMARIA", "how are potholes fixed?"), "Ev27")
    post = [c for c in emu.calls if c[0] == "chat.postMessage"][-1][1]
    assert str(post.get("unfurl_links")).lower() in ("false", "0") and str(post.get("unfurl_media")).lower() in ("false", "0")
