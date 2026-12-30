import inspect
import json
import time
from datetime import date, datetime
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import anyio
import httpx
import pytest
from mcp.client import Client

from slack_mcp import server
from slack_mcp.slack import (
    Slack,
    SlackError,
    decode_cursor,
    encode_cursor,
    history_window,
    local_midnight,
    month_bounds,
    search_date,
)

TOKEN = "xoxp-test-token-value"
USERS = [
    {"id": "U01ALICE", "name": "alice", "real_name": "Alice Doe", "profile": {"display_name": "ali", "email": "a@x.io"}},
    {"id": "U02BOB", "name": "bob", "real_name": "Bob Roe", "profile": {"display_name": "", "email": "b@x.io"}},
]
CHANNELS = [{"id": "C01GEN", "name": "general", "num_members": 5}, {"id": "C02OPS", "name": "ops", "num_members": 9}]


class FakeSlack:
    """Records every Web API call and answers from a per-method table."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = {
            "users.list": {"members": USERS},
            "conversations.list": {"channels": CHANNELS},
            "auth.test": {"user_id": "U01ALICE"},
            **(responses or {}),
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.slack.com" and request.url.path.startswith("/upload/"):
            self.calls.append(("upload", {"url": str(request.url), "body": request.content, **request.headers}))
            answer = self.responses.get("upload", lambda req: httpx.Response(200, text=f"OK - {len(req.content)}"))
            return answer(request)
        method = request.url.path.rsplit("/", 1)[-1]
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content)
        else:
            body = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((method, body))
        answer = self.responses.get(method, {})
        if callable(answer):
            return answer(body)
        return httpx.Response(200, json={"ok": True, **answer})

    def last(self, method):
        return [body for name, body in self.calls if name == method][-1]


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.delenv("SLACK_MCP_REQUIRE_NAMES", raising=False)
    f = FakeSlack()
    monkeypatch.setattr(server, "_slack", Slack(TOKEN, transport=httpx.MockTransport(f), sleep=lambda _: None))
    return f


def test_markdown_message_uses_native_markdown_and_disables_unfurl(fake):
    fake.responses["chat.postMessage"] = {"channel": "C01GEN", "ts": "1.2"}
    out = server.conversations_add_message("#general", text="**hi**\n- a")
    body = fake.last("chat.postMessage")
    assert body == {"channel": "C01GEN", "unfurl_links": "false", "unfurl_media": "false", "markdown_text": "**hi**\n- a"}
    assert "text" not in body and "blocks" not in body
    assert out == "Posted to #general (public channel) [C01GEN] (ts=1.2)"
    assert not [m for m, _ in fake.calls if m == "conversations.info"]


def test_plain_text_message_turns_off_mrkdwn(fake):
    fake.responses["chat.postMessage"] = {"channel": "C01GEN", "ts": "1.2"}
    server.conversations_add_message("C01GEN", text="*not bold*", content_type="text/plain", thread_ts="1.1")
    assert fake.last("chat.postMessage")["mrkdwn"] == "false"
    assert fake.last("chat.postMessage")["thread_ts"] == "1.1"


def test_blocks_string_is_sent_as_json_array(fake):
    fake.responses["chat.postMessage"] = {"channel": "C01GEN", "ts": "1.2"}
    server.conversations_add_message("C01GEN", text="fallback", blocks='[{"type":"divider"}]')
    assert fake.last("chat.postMessage")["blocks"] == [{"type": "divider"}]


def test_message_validation():
    with pytest.raises(SlackError, match="either text or blocks"):
        server.conversations_add_message("C01GEN")
    with pytest.raises(SlackError, match="thread_ts"):
        server.conversations_add_message("C01GEN", text="x", thread_ts="123")


def test_at_user_reuses_existing_dm(fake):
    fake.responses["conversations.list"] = lambda body: httpx.Response(
        200, json={"ok": True, "channels": [{"id": "D9BOB", "user": "U02BOB"}] if body.get("types") == "im" else CHANNELS}
    )
    assert server.slack().resolve_channel("@bob") == "D9BOB"
    assert server.slack().destination("D9BOB") == "DM with Bob Roe"
    assert not [m for m, _ in fake.calls if m == "conversations.info"]
    assert not [c for c in fake.calls if c[0] == "conversations.open"]


def test_at_user_opens_dm_when_none_exists(fake):
    fake.responses["conversations.list"] = lambda body: httpx.Response(200, json={"ok": True, "channels": []})
    fake.responses["conversations.open"] = {"channel": {"id": "D7NEW"}}
    assert server.slack().resolve_channel("@Bob Roe", open_dm=True) == "D7NEW"


def test_group_dm_opens_one_conversation_for_all_users(fake):
    fake.responses["conversations.open"] = {"channel": {"id": "G0GROUP"}}
    assert server.slack().resolve_channel("@bob, @ali", open_dm=True) == "G0GROUP"
    assert fake.last("conversations.open") == {"users": "U01ALICE,U02BOB"}


def test_group_dm_lookup_without_creating_and_single_user(fake):
    fake.responses["conversations.open"] = {"channel": {"id": "G0GROUP"}}
    assert server.slack().resolve_channel("@bob,@alice") == "G0GROUP"
    assert fake.last("conversations.open") == {"users": "U01ALICE,U02BOB", "prevent_creation": "true"}
    fake.calls.clear()
    with pytest.raises(SlackError, match="at least two distinct users"):
        server.slack().resolve_channel("@bob,@Bob Roe", open_dm=True)
    with pytest.raises(SlackError, match="at least two distinct users"):
        server.slack().resolve_channel("@bob,@Bob Roe")
    assert not [c for c in fake.calls if c[0] == "conversations.open"]


def test_unknown_channel_refreshes_once_then_fails(fake):
    with pytest.raises(SlackError, match="#nope not found"):
        server.slack().resolve_channel("#nope")
    assert [c[0] for c in fake.calls].count("conversations.list") == 2


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ({"name": "sample"}, "#sample (public channel)"),
        ({"name": "sample", "is_private": True}, "#sample (private channel)"),
        ({"name": "sample", "is_ext_shared": True}, "#sample (externally shared channel)"),
        ({"is_im": True, "user": "U02BOB"}, "DM with Bob Roe"),
        ({"is_mpim": True, "members": ["U01ALICE", "U0SELF", "U02BOB"]}, "group DM with Alice Doe, Bob Roe"),
    ],
)
def test_destination_on_directory_miss(fake, channel, expected):
    fake.responses["conversations.info"] = {"channel": channel}
    fake.responses["auth.test"] = {"user_id": "U0SELF"}
    assert server.slack().destination("G0TEST") == expected
    assert fake.last("conversations.info") == {"channel": "G0TEST"}


def test_group_destination_fetches_all_members_when_info_omits_them(fake):
    fake.responses["conversations.info"] = {"channel": {"is_mpim": True, "is_private": True, "name": "mpdm-sample"}}
    fake.responses["auth.test"] = {"user_id": "U0SELF"}
    pages = iter(
        [
            {"members": ["U0SELF", "U02BOB"], "response_metadata": {"next_cursor": "more"}},
            {"members": ["U01ALICE"]},
        ]
    )
    fake.responses["conversations.members"] = lambda body: httpx.Response(200, json={"ok": True, **next(pages)})
    assert server.slack().destination("G0TEST") == "group DM with Bob Roe, Alice Doe"
    assert fake.last("conversations.members") == {"channel": "G0TEST", "cursor": "more"}


@pytest.mark.parametrize("target", ["@U01ALICE", "@bob, @U01ALICE", "@bob, <@U01ALICE>"])
def test_require_names_rejects_dm_user_ids_before_open(fake, monkeypatch, target):
    monkeypatch.setenv("SLACK_MCP_REQUIRE_NAMES", "1")
    with pytest.raises(SlackError, match="pass '@Alice Doe'"):
        server.conversations_preview_message(target, "hi")
    assert [method for method, _ in fake.calls] == ["users.list"]


def test_require_names_suggests_handle_for_ambiguous_dm_name(fake, monkeypatch):
    monkeypatch.setenv("SLACK_MCP_REQUIRE_NAMES", "true")
    fake.responses["conversations.info"] = {"channel": {"is_im": True, "user": "U02BOB"}}
    fake.responses["users.list"] = {"members": [{**user, "real_name": "Duplicate Name"} for user in USERS]}
    with pytest.raises(SlackError) as error:
        server.reactions_add("D0TEST", "1.2", "eyes")
    assert str(error.value) == "D0TEST is DM with Duplicate Name; pass '@bob'"
    assert [method for method, _ in fake.calls] == ["conversations.info", "users.list"]


def test_destination_lookup_failure_does_not_hide_a_successful_post(fake):
    def timeout(body):
        raise httpx.ReadTimeout("timed out")

    fake.responses["conversations.info"] = timeout
    fake.responses["chat.postMessage"] = {"channel": "C0TEST", "ts": "3.4"}
    assert server.conversations_add_message("C0TEST", text="hi") == "Posted to C0TEST (ts=3.4)"
    assert [method for method, _ in fake.calls] == ["chat.postMessage", "conversations.info"]


def test_mentions_only_change_in_prose(fake):
    fake.responses["chat.update"] = {"channel": "C01GEN", "ts": "1.2"}
    literal = "<@U02BOB> <@W0TEST> <!subteam^S0TEST> <!here> `<@unknown>`\n```py\n<@missing>\n```\n"
    server.conversations_update_message("#general", "1.2", f"<@Bob Roe> {literal}<@alice>")
    assert fake.last("chat.update")["markdown_text"] == f"<@U02BOB> {literal}<@U01ALICE>"
    server.schedule_message("#general", "1800000000", "<@bob>", content_type="text/plain")
    assert fake.last("chat.scheduleMessage")["text"] == "<@U02BOB>"


@pytest.mark.parametrize(("name", "error"), [("Duplicate Name", "ambiguous"), ("missing", "not found")])
def test_unresolved_mention_never_opens_or_posts(fake, name, error):
    fake.responses["users.list"] = {"members": [{**user, "real_name": "Duplicate Name"} for user in USERS]}
    with pytest.raises(SlackError, match=error):
        server.conversations_add_message("@bob", text=f"<@{name}>")
    assert [method for method, _ in fake.calls] == ["users.list"]


def test_named_preview_and_send_use_resolved_text(fake, monkeypatch):
    preview_env(fake)
    monkeypatch.setenv("SLACK_MCP_REQUIRE_NAMES", "true")
    text = "Hi <@Bob Roe> `<@U02BOB>`\n~~~\n<@W0TEST>\n~~~"
    expected = "Hi <@U02BOB> `<@U02BOB>`\n~~~\n<@W0TEST>\n~~~"
    out = server.conversations_preview_message("#general", text, thread_ts="1.2")
    digest = out.split("preview_hash=")[1].split(":")[0]
    assert fake.last("chat.postMessage")["markdown_text"].endswith("\n\n" + expected)
    result = server.conversations_add_message("#general", text, thread_ts="1.2", preview_hash=digest)
    assert result == "Posted to #general (public channel) [C01GEN], thread 1.2 (ts=9.9)"
    assert fake.last("chat.postMessage")["markdown_text"] == expected


def test_upload_preview_and_send_use_resolved_comment(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    out = server.files_upload_preview("#general", path, initial_comment="For <@bob>")
    assert "#general (public channel) [C01GEN]" in out
    assert fake.last("files.completeUploadExternal")["blocks"][0]["text"].endswith("\n\nFor <@U02BOB>")
    digest = out.split("preview_hash=")[1].split(":")[0]
    server.files_upload("#general", path, initial_comment="For <@bob>", preview_hash=digest)
    assert fake.last("files.completeUploadExternal")["blocks"] == [{"type": "markdown", "text": "For <@U02BOB>"}]


WRITE_CASES = [
    (server.conversations_add_message, {"text": "hi"}),
    (server.conversations_preview_message, {"text": "hi"}),
    (server.conversations_update_message, {"timestamp": "1.2", "text": "hi"}),
    (server.conversations_delete_message, {"timestamp": "1.2"}),
    (server.schedule_message, {"post_at": "1800000000", "text": "hi"}),
    (server.delete_scheduled_message, {"scheduled_message_id": "Q0TEST"}),
    (server.reactions_add, {"timestamp": "1.2", "emoji": "eyes"}),
    (server.reactions_remove, {"timestamp": "1.2", "emoji": "eyes"}),
    (server.files_upload, {"initial_comment": "hi"}),
    (server.files_upload_preview, {"initial_comment": "hi"}),
]


@pytest.mark.parametrize(("tool", "kwargs"), WRITE_CASES)
def test_require_names_rejects_destination_before_any_write(fake, monkeypatch, tmp_path, tool, kwargs):
    monkeypatch.setenv("SLACK_MCP_REQUIRE_NAMES", "1")
    fake.responses["conversations.info"] = {"channel": CHANNELS[0]}
    if "initial_comment" in kwargs:
        kwargs = {**kwargs, "file_path": upload_env(fake, tmp_path)}
    with pytest.raises(SlackError) as error:
        tool("C01GEN", **kwargs)
    assert str(error.value) == "C01GEN is #general (public channel); pass '#general'"
    assert [method for method, _ in fake.calls] == ["conversations.info"]


@pytest.mark.parametrize(("tool", "kwargs"), [(fn, kw) for fn, kw in WRITE_CASES if "text" in kw or "initial_comment" in kw])
def test_require_names_rejects_id_mention_before_any_write(fake, monkeypatch, tmp_path, tool, kwargs):
    monkeypatch.setenv("SLACK_MCP_REQUIRE_NAMES", "true")
    if "initial_comment" in kwargs:
        kwargs = {**kwargs, "initial_comment": "<@U02BOB>", "file_path": upload_env(fake, tmp_path)}
    else:
        kwargs = {**kwargs, "text": "<@U02BOB>"}
    with pytest.raises(SlackError) as error:
        tool("@bob", **kwargs)
    assert str(error.value) == "<@U02BOB> is Bob Roe; write <@Bob Roe>"
    assert [method for method, _ in fake.calls] == ["users.list"]


def test_history_resolves_names_and_sets_cursor(fake):
    fake.responses["conversations.history"] = {
        "messages": [
            {
                "ts": "1700000000.000100",
                "user": "U01ALICE",
                "text": "ping <@U02BOB> in <#C02OPS|ops>",
                "reactions": [{"name": "eyes", "count": 2}],
            },
            {"ts": "1700000000.000050", "user": "U02BOB", "subtype": "channel_join", "text": "joined"},
        ],
        "has_more": True,
        "response_metadata": {"next_cursor": "abc"},
    }
    out = server.conversations_history("#general", limit="20")
    assert fake.last("conversations.history") == {"channel": "C01GEN", "limit": "20"}
    lines = out.strip().split("\n")
    assert lines[0].startswith("MsgID,UserID,UserName,RealName,Channel")
    assert len(lines) == 2
    assert (
        "ping @bob in #ops" in lines[1]
        and "eyes:2" in lines[1]
        and decode_cursor(lines[1].rsplit(",", 1)[1]) == {"c": "abc", "n": 20, "o": None, "l": None}
    )


def test_history_rejects_limit_with_cursor(fake):
    with pytest.raises(SlackError, match="limit must be empty"):
        server.conversations_history("C01GEN", limit="1d", cursor="abc")
    server.conversations_history("C01GEN", limit="", cursor=encode_cursor({"c": "abc", "n": 20}))
    assert fake.last("conversations.history") == {"channel": "C01GEN", "limit": "20", "cursor": "abc"}


def test_search_builds_query_and_pages(fake):
    fake.responses["search.messages"] = {
        "messages": {
            "matches": [
                {
                    "ts": "1700000000.000100",
                    "user": "U02BOB",
                    "text": "deploy done",
                    "permalink": "https://x.slack.com/archives/C02OPS/p1?thread_ts=1699999999.000001",
                    "channel": {"id": "C02OPS", "name": "ops"},
                }
            ],
            "paging": {"page": 1, "pages": 3},
        }
    }
    out = server.conversations_search_messages(
        search_query="deploy",
        filter_in_channel="#ops",
        filter_users_from="@bob",
        filter_date_on="2026-10-01",
        filter_threads_only=True,
        limit=500,
    )
    body = fake.last("search.messages")
    assert body["query"] == "deploy is:thread in:#ops from:<@U02BOB> on:2026-10-01"
    assert body["count"] == "100"
    assert "C02OPS (#ops)" in out and "1699999999.000001" in out
    assert decode_cursor(out.strip().split("\n")[1].rsplit(",", 1)[1]) == {
        "q": "deploy is:thread in:#ops from:<@U02BOB> on:2026-10-01",
        "p": 2,
        "n": 100,
    }


def test_search_date_conflicts(fake):
    with pytest.raises(SlackError, match="filter_date_on"):
        server.conversations_search_messages(search_query="x", filter_date_on="today", filter_date_after="today")


def test_search_by_message_url_fetches_that_message(fake):
    fake.responses["conversations.history"] = {"messages": [{"ts": "1700000000.000100", "user": "U01ALICE", "text": "hello"}]}
    out = server.conversations_search_messages(search_query="https://x.slack.com/archives/C01GEN/p1700000000000100")
    assert fake.last("conversations.history")["latest"] == "1700000000.000100"
    assert "hello" in out
    assert not [c for c in fake.calls if c[0] == "search.messages"]


def test_users_search_matches_fields_and_dm(fake):
    fake.responses["conversations.list"] = lambda body: httpx.Response(
        200, json={"ok": True, "channels": [{"id": "D9BOB", "user": "U02BOB"}] if body.get("types") == "im" else CHANNELS}
    )
    out = server.users_search("b@x.io")
    assert "U02BOB" in out and "D9BOB" in out and "U01ALICE" not in out
    assert server.users_search("zzz") == "No users found matching the query."


def test_channels_list_filters_sorts_and_pages(fake):
    out = server.channels_list("public_channel", sort="popularity", limit=1)
    lines = out.strip().split("\n")
    assert lines[1].startswith("C02OPS,#ops")
    assert decode_cursor(lines[1].rsplit(",", 1)[1]) == {"i": 1, "n": 1}
    out = server.channels_list("public_channel", sort="popularity", limit=1, cursor=encode_cursor({"i": 1, "n": 1}))
    assert out.strip().split("\n")[1] == "C01GEN,#general,,,5,"
    assert "general" not in server.channels_list("public_channel", query="OP")


def test_usergroups_me_lists_only_my_groups(fake):
    fake.responses["usergroups.list"] = {
        "usergroups": [
            {"id": "S1", "name": "ops", "handle": "ops", "users": ["U01ALICE"]},
            {"id": "S2", "name": "eng", "handle": "eng", "users": ["U02BOB"]},
        ]
    }
    out = server.usergroups_me()
    assert "S1" in out and "S2" not in out
    assert not [c for c in fake.calls if c[0].startswith("usergroups.users")]


def test_reaction_strips_colons(fake):
    assert server.reactions_add("#general", "1.2", ":eyes:").endswith("in #general (public channel) [C01GEN]")
    assert server.reactions_remove("#general", "1.2", "eyes").endswith("in #general (public channel) [C01GEN]")
    assert fake.last("reactions.add") == {"channel": "C01GEN", "timestamp": "1.2", "name": "eyes"}


def test_delete_tools_call_their_methods(fake):
    fake.responses["chat.delete"] = {"ts": "1.2"}
    assert server.conversations_delete_message("#general", "1.2") == {"ts": "1.2", "destination": "#general (public channel)"}
    server.canvas_delete("F1")
    server.list_item_delete("F2", "Rec1")
    server.list_delete("F2")
    assert fake.last("chat.delete") == {"channel": "C01GEN", "ts": "1.2"}
    assert fake.last("canvases.delete") == {"canvas_id": "F1"}
    assert fake.last("slackLists.items.delete") == {"list_id": "F2", "id": "Rec1"}
    assert fake.last("files.delete") == {"file": "F2"}
    tools = {t.name: t.annotations for t in anyio.run(server.mcp.list_tools)}
    for name in ("conversations_delete_message", "canvas_delete", "list_item_delete", "list_delete"):
        assert tools[name].destructive_hint is True, name


def test_update_message_sends_markdown_text(fake):
    fake.responses["chat.update"] = {"channel": "C01GEN", "ts": "1.2"}
    out = server.conversations_update_message("#general", "1.2", "**fixed**")
    assert fake.last("chat.update") == {"channel": "C01GEN", "ts": "1.2", "markdown_text": "**fixed**"}
    assert out == "Updated #general (public channel) [C01GEN] (ts=1.2)"
    server.conversations_update_message("C01GEN", "1.2", "plain", content_type="text/plain")
    assert fake.last("chat.update") == {"channel": "C01GEN", "ts": "1.2", "text": "plain"}
    tools = {t.name: t.annotations for t in anyio.run(server.mcp.list_tools)}
    assert tools["conversations_update_message"].destructive_hint is True


def test_update_message_never_opens_a_dm(fake):
    with pytest.raises(SlackError, match="no DM"):
        server.conversations_update_message("@bob", "1.2", "x")
    assert not [m for m, _ in fake.calls if m in ("conversations.open", "chat.update")]


def test_schedule_message_defaults_to_markdown(fake):
    fake.responses["chat.scheduleMessage"] = {"scheduled_message_id": "Q0TEST"}
    result = server.schedule_message("#general", "1800000000", "**hi**")
    assert result == {"scheduled_message_id": "Q0TEST", "destination": "#general (public channel)"}
    assert server.delete_scheduled_message("#general", "Q0TEST") == {"destination": "#general (public channel)"}
    body = fake.last("chat.scheduleMessage")
    assert body["markdown_text"] == "**hi**" and "text" not in body
    server.schedule_message("C01GEN", "1800000000", "hi", content_type="text/plain")
    assert fake.last("chat.scheduleMessage")["text"] == "hi"


def preview_env(fake):
    fake.responses["conversations.list"] = lambda body: httpx.Response(
        200, json={"ok": True, "channels": [{"id": "D0SELF", "user": "U01ALICE"}] if body.get("types") == "im" else CHANNELS}
    )
    fake.responses["chat.postMessage"] = lambda body: httpx.Response(
        200, json={"ok": True, "channel": body["channel"], "ts": "9.9"}
    )
    server._previews.clear()


def test_preview_posts_draft_to_self_dm_and_hash_sends_identical_bytes(fake):
    preview_env(fake)
    out = server.conversations_preview_message("#general", "**Update**\n- a", thread_ts="1.1")
    draft = fake.last("chat.postMessage")
    digest = out.split("preview_hash=")[1].split(":")[0]
    assert draft["channel"] == "D0SELF"
    where = "#general (public channel) [C01GEN], thread 1.1"
    assert where in out
    assert draft["markdown_text"] == f"**DRAFT → {where} · preview_hash {digest}**\n\n**Update**\n- a"
    server.conversations_add_message("#general", text="**Update**\n- a", thread_ts="1.1", preview_hash=digest)
    sent = fake.last("chat.postMessage")
    assert sent == {
        "channel": "C01GEN",
        "thread_ts": "1.1",
        "unfurl_links": "false",
        "unfurl_media": "false",
        "markdown_text": "**Update**\n- a",
    }


def test_preview_hash_refuses_changed_payload_and_second_send(fake):
    preview_env(fake)
    out = server.conversations_preview_message("C01GEN", "draft")
    digest = out.split("preview_hash=")[1].split(":")[0]
    for kwargs in ({"text": "draft!"}, {"text": "draft", "thread_ts": "1.1"}, {"text": "draft", "content_type": "text/plain"}):
        with pytest.raises(SlackError, match="does not match"):
            server.conversations_add_message("C01GEN", preview_hash=digest, **kwargs)
    with pytest.raises(SlackError, match="does not match"):
        server.conversations_add_message("C02OPS", text="draft", preview_hash=digest)
    server.conversations_add_message("C01GEN", text="draft", preview_hash=digest)
    with pytest.raises(SlackError, match="does not match"):
        server.conversations_add_message("C01GEN", text="draft", preview_hash=digest)
    with pytest.raises(SlackError, match="not blocks"):
        server.conversations_add_message("C01GEN", blocks='[{"type":"divider"}]', preview_hash=digest)


def test_failed_send_keeps_the_preview(fake):
    preview_env(fake)
    out = server.conversations_preview_message("C01GEN", "draft")
    digest = out.split("preview_hash=")[1].split(":")[0]
    fake.responses["chat.postMessage"] = lambda body: httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
    with pytest.raises(SlackError, match="channel_not_found"):
        server.conversations_add_message("C01GEN", text="draft", preview_hash=digest)
    assert digest in server._previews


def test_transport_error_spends_the_preview(fake):
    preview_env(fake)
    out = server.conversations_preview_message("C01GEN", "draft")
    digest = out.split("preview_hash=")[1].split(":")[0]

    def timeout(body):
        raise httpx.ReadTimeout("timed out")

    fake.responses["chat.postMessage"] = timeout
    with pytest.raises(httpx.ReadTimeout):
        server.conversations_add_message("C01GEN", text="draft", preview_hash=digest)
    assert digest not in server._previews


def test_unknown_preview_hash_refused_without_posting(fake):
    preview_env(fake)
    with pytest.raises(SlackError, match="does not match"):
        server.conversations_add_message("C01GEN", text="x", preview_hash="0" * 16)
    assert not [m for m, _ in fake.calls if m == "chat.postMessage"]


def test_preview_plain_text_keeps_mrkdwn_off(fake):
    preview_env(fake)
    server.conversations_preview_message("C01GEN", "*literal*", content_type="text/plain")
    draft = fake.last("chat.postMessage")
    assert draft["mrkdwn"] == "false" and draft["text"].startswith("DRAFT → C01GEN · preview_hash ")


REPORT = b"<html><body><h1>Weekly report</h1></body></html>\n"


def upload_env(fake, tmp_path, content=REPORT):
    preview_env(fake)
    fake.responses["files.getUploadURLExternal"] = {"upload_url": "https://files.slack.com/upload/v1/ABC", "file_id": "F0UP"}
    fake.responses["files.completeUploadExternal"] = lambda body: httpx.Response(
        200, json={"ok": True, "files": [{"id": "F0UP", "permalink": "https://x.slack.com/files/U01ALICE/F0UP/report.html"}]}
    )
    path = tmp_path / "report.html"
    path.write_bytes(content)
    return str(path)


def preview_upload(path, channel="#general", **kwargs):
    out = server.files_upload_preview(channel, path, **kwargs)
    return out.split("preview_hash=")[1].split(":")[0]


def test_upload_preview_goes_to_self_dm_and_hash_uploads_identical_bytes(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path, thread_ts="1.1", title="Weekly", initial_comment="Report attached.")
    draft = fake.last("files.completeUploadExternal")
    header = f"**DRAFT → #general (public channel) [C01GEN], thread 1.1 · preview_hash {digest}**"
    assert draft == {
        "files": [{"id": "F0UP", "title": "Weekly"}],
        "channel_id": "D0SELF",
        "blocks": [{"type": "markdown", "text": f"{header}\n\nReport attached."}],
    }
    out = server.files_upload(
        "#general", path, preview_hash=digest, thread_ts="1.1", title="Weekly", initial_comment="Report attached."
    )
    assert fake.last("files.getUploadURLExternal") == {"filename": "report.html", "length": str(len(REPORT))}
    upload = fake.last("upload")
    assert upload["body"] == REPORT and upload["content-type"] == "application/octet-stream"
    assert "authorization" not in upload
    assert fake.last("files.completeUploadExternal") == {
        "files": [{"id": "F0UP", "title": "Weekly"}],
        "channel_id": "C01GEN",
        "thread_ts": "1.1",
        "blocks": [{"type": "markdown", "text": "Report attached."}],
    }
    assert out == (
        "Uploaded report.html to #general (public channel) [C01GEN], thread 1.1 "
        "(file F0UP, https://x.slack.com/files/U01ALICE/F0UP/report.html)"
    )


def test_upload_title_defaults_to_the_file_name(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    server.files_upload("#general", path, preview_hash=preview_upload(path))
    body = fake.last("files.completeUploadExternal")
    assert body == {"files": [{"id": "F0UP", "title": "report.html"}], "channel_id": "C01GEN"}


def uploads(fake):
    return [m for m, _ in fake.calls if m in ("files.getUploadURLExternal", "upload", "files.completeUploadExternal")]


def test_upload_refused_without_a_matching_preview(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    with pytest.raises(SlackError, match="does not match"):
        server.files_upload("#general", path, preview_hash="0" * 16)
    assert uploads(fake) == []


def test_upload_refused_when_the_file_changed_after_the_preview(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path)
    fake.calls.clear()
    (tmp_path / "report.html").write_bytes(REPORT.replace(b"Weekly", b"Daily"))
    with pytest.raises(SlackError, match="does not match"):
        server.files_upload("#general", path, preview_hash=digest)
    assert uploads(fake) == []
    assert digest in server._previews


def test_upload_refused_when_target_or_sharing_changed_and_on_second_send(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path, initial_comment="see this")
    renamed = tmp_path / "other.html"
    renamed.write_bytes(REPORT)
    fake.calls.clear()
    for channel, file_path, kwargs in (
        ("C02OPS", path, {"initial_comment": "see this"}),
        ("#general", str(renamed), {"initial_comment": "see this"}),
        ("#general", path, {"initial_comment": "see this!"}),
        ("#general", path, {"initial_comment": "see this", "thread_ts": "1.1"}),
        ("#general", path, {"initial_comment": "see this", "title": "Other"}),
    ):
        with pytest.raises(SlackError, match="does not match"):
            server.files_upload(channel, file_path, preview_hash=digest, **kwargs)
    assert uploads(fake) == []
    server.files_upload("#general", path, preview_hash=digest, initial_comment="see this")
    with pytest.raises(SlackError, match="does not match"):
        server.files_upload("#general", path, preview_hash=digest, initial_comment="see this")
    with pytest.raises(SlackError, match="does not match"):
        server.conversations_add_message("#general", text="see this", preview_hash=digest)


def test_a_message_preview_cannot_send_a_file(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    out = server.conversations_preview_message("#general", "draft")
    digest = out.split("preview_hash=")[1].split(":")[0]
    fake.calls.clear()
    with pytest.raises(SlackError, match="does not match"):
        server.files_upload("#general", path, preview_hash=digest)
    assert uploads(fake) == []


def test_upload_without_a_preview_goes_straight_to_the_target(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    out = server.files_upload("#general", path, initial_comment="Report attached.")
    assert [m for m, _ in fake.calls if m == "files.completeUploadExternal"] == ["files.completeUploadExternal"]
    assert fake.last("files.completeUploadExternal")["channel_id"] == "C01GEN"
    assert fake.last("upload")["body"] == REPORT
    assert out.startswith("Uploaded report.html to #general (public channel) [C01GEN] (file F0UP")
    tool = next(t for t in anyio.run(server.mcp.list_tools) if t.name == "files_upload")
    assert tool.input_schema["required"] == ["channel_id", "file_path"]


def test_failure_before_completing_keeps_the_preview(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path)
    fake.calls.clear()

    def write_timeout(req):
        raise httpx.WriteTimeout("timed out")

    fake.responses["upload"] = write_timeout
    with pytest.raises(SlackError, match="before sharing: WriteTimeout"):
        server.files_upload("#general", path, preview_hash=digest)
    assert digest in server._previews
    fake.responses["files.getUploadURLExternal"] = lambda body: httpx.Response(502)
    with pytest.raises(SlackError, match="before sharing: HTTPStatusError"):
        server.files_upload("#general", path, preview_hash=digest)
    assert digest in server._previews
    assert not [m for m, _ in fake.calls if m == "files.completeUploadExternal"]


def test_failed_upload_keeps_the_preview(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path)
    fake.responses["files.completeUploadExternal"] = lambda body: httpx.Response(
        200, json={"ok": False, "error": "not_in_channel"}
    )
    with pytest.raises(SlackError, match="not_in_channel"):
        server.files_upload("#general", path, preview_hash=digest)
    assert digest in server._previews
    fake.responses["upload"] = lambda req: httpx.Response(500)
    with pytest.raises(SlackError, match="HTTP 500"):
        server.files_upload("#general", path, preview_hash=digest)
    assert digest in server._previews


def test_upload_transport_error_spends_the_preview(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path)

    def timeout(body):
        raise httpx.ReadTimeout("timed out")

    fake.responses["files.completeUploadExternal"] = timeout
    with pytest.raises(httpx.ReadTimeout):
        server.files_upload("#general", path, preview_hash=digest)
    assert digest not in server._previews


def test_upload_url_off_the_slack_file_host_is_refused(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    for url in ("https://evil.example/upload/v1/ABC", "http://files.slack.com/upload/v1/ABC"):
        fake.responses["files.getUploadURLExternal"] = {"upload_url": url, "file_id": "F0UP"}
        with pytest.raises(SlackError, match="non-Slack URL"):
            server.files_upload_preview("#general", path)
    assert not [m for m, _ in fake.calls if m in ("upload", "files.completeUploadExternal")]


def test_unusable_file_is_refused_before_any_slack_call(fake, tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    for file_path, error in (
        ("report.html", "absolute path"),
        (str(tmp_path / "missing.csv"), "no such file"),
        (str(tmp_path), "no such file"),
        (str(empty), "empty file"),
    ):
        with pytest.raises(SlackError, match=error):
            server.files_upload_preview("#general", file_path)
        with pytest.raises(SlackError, match=error):
            server.files_upload("#general", file_path, preview_hash="0" * 16)
    assert fake.calls == []


def test_upload_comment_is_checked_before_any_slack_call(fake, monkeypatch, tmp_path):
    path = upload_env(fake, tmp_path)
    fake.calls.clear()
    with pytest.raises(SlackError, match="slack-mcp message check"):
        server.files_upload_preview("#general", path, initial_comment="Ping @platform about it.")
    monkeypatch.setenv("SLACK_MCP_STYLE", "paragraphs,plain-markup")
    with pytest.raises(SlackError, match="paragraph 1 is 28 words / 7 sentences"):
        server.files_upload_preview("#general", path, initial_comment=" ".join(["This sentence is filler."] * 7))
    assert fake.calls == []
    preview_upload(path, initial_comment="**Q4** numbers")
    preview_upload(path)  # a preview with no comment still shows the header
    draft = fake.last("files.completeUploadExternal")
    assert draft["blocks"][0]["text"].startswith("**DRAFT → ")
    assert "initial_comment" not in draft


def test_upload_tool_annotations():
    tools = {t.name: t.annotations for t in anyio.run(server.mcp.list_tools)}
    assert tools["files_upload"].destructive_hint is True
    assert tools["files_upload_preview"].read_only_hint is False and tools["files_upload_preview"].destructive_hint is False


def test_at_user_id_resolves_without_directory(fake):
    assert server.slack().resolve_user("@U01ALICE") == "U01ALICE"
    assert not [m for m, _ in fake.calls if m == "users.list"]


def test_structured_args_go_as_json(fake):
    server.canvas_edit("F1", "replace", markdown_content="# hi")
    assert fake.last("canvases.edit")["changes"] == [
        {"operation": "replace", "document_content": {"type": "markdown", "markdown": "# hi"}}
    ]


def test_api_error_names_missing_scope_without_leaking_token(fake):
    fake.responses["reactions.add"] = lambda body: httpx.Response(
        200, json={"ok": False, "error": "missing_scope", "needed": "reactions:write"}
    )
    with pytest.raises(SlackError) as error:
        server.reactions_add("C01GEN", "1.2", "eyes")
    assert "reactions:write" in str(error.value) and TOKEN not in str(error.value)


def test_slack_error_text_reaches_the_client(fake):
    fake.responses["chat.delete"] = lambda body: httpx.Response(200, json={"ok": False, "error": "cant_delete_message"})

    async def main():
        async with Client(server.mcp) as client:
            return await client.call_tool("conversations_delete_message", {"channel_id": "C01GEN", "timestamp": "1.2"})

    result = anyio.run(main)
    assert result.is_error
    assert result.content[0].text == "Error executing tool conversations_delete_message: chat.delete: cant_delete_message"


def test_rate_limit_is_retried(fake):
    state = {"n": 0}

    def flaky(body):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    fake.responses["reactions.add"] = flaky
    server.reactions_add("C01GEN", "1.2", "eyes")
    assert state["n"] == 2


def test_token_only_sent_to_slack_file_host(fake):
    s = server.slack()
    for url in ("https://evil.example/files/x", "http://files.slack.com/x", "https://files.slack.com.evil.io/x"):
        with pytest.raises(SlackError, match="refusing"):
            s.download(url)
    assert fake.calls == []
    fake.responses["x"] = lambda body: httpx.Response(200, text="<p>canvas</p>")
    assert s.download("https://files.slack.com/files-pri/T1-F1/x") == "<p>canvas</p>"


def test_history_window(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    today = date(2026, 10, 15)
    assert history_window("50") == (50, None, None)
    assert history_window("1d", today, now=0) == (100, f"{int(local_midnight(today))}.000000", "0.000000")
    assert float(history_window("1w", today)[1]) == local_midnight(date(2026, 10, 9))
    assert float(history_window("10m", today)[1]) == local_midnight(date(2025, 12, 15))
    assert float(history_window("1m", date(2026, 10, 31))[1]) == local_midnight(date(2026, 9, 30))
    assert float(history_window("1m", date(2028, 3, 31))[1]) == local_midnight(date(2028, 2, 29))
    with pytest.raises(SlackError):
        history_window("0d")


def test_history_window_midnight_survives_dst(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Jerusalem")
    time.tzset()
    try:
        oldest = float(history_window("2w", date(2026, 11, 1))[1])
        local = datetime.fromtimestamp(oldest, ZoneInfo("Asia/Jerusalem"))
        assert (local.date(), local.hour) == (date(2026, 10, 19), 0)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_search_date():
    today = datetime(2026, 10, 15).astimezone()
    assert search_date("2026-01-31") == "2026-01-31"
    assert search_date("Yesterday", today) == "2026-10-14"
    assert search_date("3 days ago", today) == "2026-10-12"
    assert search_date("July 2026") == "2026-07-01"
    assert search_date("july") == "july"
    for bad in ("2026-02-30", "soon"):
        with pytest.raises((SlackError, ValueError)):
            search_date(bad)


def test_main_refuses_without_token(monkeypatch):
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="SLACK_USER_TOKEN"):
        server.main()


def test_handle_beats_another_users_display_name(fake):
    fake.responses["users.list"] = {
        "members": [
            {"id": "U01ALICE", "name": "alice", "real_name": "Alice", "profile": {"display_name": "bob"}},
            {"id": "U02BOB", "name": "bob", "real_name": "Bob", "profile": {"display_name": ""}},
        ]
    }
    assert server.slack().resolve_user("@bob") == "U02BOB"


def test_ambiguous_display_name_is_refused(fake):
    fake.responses["users.list"] = {
        "members": [
            {"id": "U01A", "name": "a1", "real_name": "Sam Lee", "profile": {}},
            {"id": "U02B", "name": "b2", "real_name": "Sam Lee", "profile": {}},
        ]
    }
    with pytest.raises(SlackError, match="ambiguous"):
        server.slack().resolve_user("Sam Lee")


def test_read_tools_never_create_a_dm(fake):
    fake.responses["conversations.list"] = lambda body: httpx.Response(200, json={"ok": True, "channels": []})
    with pytest.raises(SlackError, match="no DM"):
        server.conversations_history("@bob")
    assert not [c for c in fake.calls if c[0] == "conversations.open"]


def test_tool_annotations():
    tools = {t.name: t.annotations for t in anyio.run(server.mcp.list_tools)}
    assert tools["reactions_remove"].destructive_hint is True
    assert tools["usergroups_me"].read_only_hint is True
    for name in ("conversations_history", "conversations_search_messages", "users_search", "canvas_read"):
        assert tools[name].read_only_hint is True, name


def test_history_cursor_keeps_window_and_page_size(fake):
    fake.responses["conversations.history"] = {
        "messages": [{"ts": "1700000000.000100", "user": "U01ALICE", "text": "hi"}],
        "has_more": True,
        "response_metadata": {"next_cursor": "next"},
    }
    first = server.conversations_history("C01GEN", limit="1w")
    window = fake.last("conversations.history")
    cursor = first.strip().split("\n")[-1].rsplit(",", 1)[1]
    server.conversations_history("C01GEN", limit="", cursor=cursor)
    second = fake.last("conversations.history")
    assert second == {**window, "cursor": "next"}


def test_filtered_page_continues_to_next_page(fake):
    pages = iter(
        [
            {
                "messages": [{"ts": "1.1", "subtype": "channel_join"}],
                "has_more": True,
                "response_metadata": {"next_cursor": "p2"},
            },
            {"messages": [{"ts": "1.0", "user": "U01ALICE", "text": "visible"}], "has_more": False},
        ]
    )
    fake.responses["conversations.history"] = lambda body: httpx.Response(200, json={"ok": True, **next(pages)})
    out = server.conversations_history("C01GEN", limit="10")
    assert "visible" in out
    assert fake.last("conversations.history")["cursor"] == "p2"


def test_search_cursor_keeps_page_size(fake):
    fake.responses["search.messages"] = {
        "messages": {
            "matches": [{"ts": "1700000000.000100", "user": "U02BOB", "text": "x", "channel": {"id": "C1", "name": "a"}}],
            "paging": {"page": 1, "pages": 3},
        }
    }
    out = server.conversations_search_messages(search_query="x", limit=10)
    cursor = out.strip().split("\n")[1].rsplit(",", 1)[1]
    server.conversations_search_messages(search_query="x", cursor=cursor)
    assert (fake.last("search.messages")["count"], fake.last("search.messages")["page"]) == ("10", "2")


def test_during_month_year_covers_whole_month(fake):
    fake.responses["search.messages"] = {"messages": {"matches": [], "paging": {}}}
    server.conversations_search_messages(search_query="x", filter_date_during="July 2026")
    assert fake.last("search.messages")["query"] == "x after:2026-06-30 before:2026-08-01"
    assert month_bounds("Feb 2028") == ("2028-01-31", "2028-03-01")


def test_slow_slack_call_does_not_block_event_loop(monkeypatch):
    def slow(request):
        time.sleep(0.5)
        return httpx.Response(200, json={"ok": True, "user_id": "U01ALICE", "usergroups": []})

    monkeypatch.setattr(server, "_slack", Slack(TOKEN, transport=httpx.MockTransport(slow)))
    ticks = []

    async def heartbeat():
        for _ in range(5):
            ticks.append(time.monotonic())
            await anyio.sleep(0.05)

    async def main():
        async with anyio.create_task_group() as tg:
            tg.start_soon(heartbeat)
            await anyio.sleep(0.01)
            tg.start_soon(server.mcp.call_tool, "usergroups_me", {})

    anyio.run(main)
    assert max(b - a for a, b in zip(ticks, ticks[1:], strict=False)) < 0.3


def test_search_cursor_replays_original_query(fake):
    fake.responses["search.messages"] = {
        "messages": {
            "matches": [{"ts": "1700000000.000100", "user": "U02BOB", "text": "x", "channel": {"id": "C1", "name": "a"}}],
            "paging": {"page": 1, "pages": 2},
        }
    }
    out = server.conversations_search_messages(search_query="x", filter_date_on="2026-10-15")
    cursor = out.strip().split("\n")[1].rsplit(",", 1)[1]
    server.conversations_search_messages(search_query="x", filter_date_on="2026-10-16", cursor=cursor)
    assert fake.last("search.messages")["query"] == "x on:2026-10-15"


def test_concurrent_resolution_never_sees_a_partial_directory(monkeypatch):
    users = [{"id": "U01ALICE", "name": "alice", "real_name": "Alice", "profile": {"display_name": "bob"}}]
    users += [{"id": f"U9{i:05d}", "name": f"user{i}", "profile": {}} for i in range(300)]
    users += [{"id": "U02BOB", "name": "bob", "real_name": "Bob", "profile": {}}]

    def directory(request):
        time.sleep(0.01)
        return httpx.Response(200, json={"ok": True, "members": users})

    original = Slack._index_user

    def slow_index(user, handles, names):
        time.sleep(0.0005)
        original(user, handles, names)

    monkeypatch.setattr(Slack, "_index_user", staticmethod(slow_index))
    s = Slack(TOKEN, transport=httpx.MockTransport(directory))
    results = []

    async def main():
        async with anyio.create_task_group() as tg:
            for _ in range(8):
                tg.start_soon(lambda: anyio.to_thread.run_sync(lambda: results.append(s.resolve_user("@bob"))))

    anyio.run(main)
    assert results == ["U02BOB"] * 8


TEXT_TOOL_ARGS = {"channel_id": "@bob", "channel": "@bob", "timestamp": "1.2", "post_at": "1800000000"}


def text_tools():
    return sorted(t.name for t in anyio.run(server.mcp.list_tools) if "text" in t.input_schema["properties"])


def call_text_tool(name, text, **extra):
    required = [
        p for p in next(t for t in anyio.run(server.mcp.list_tools) if t.name == name).input_schema["required"] if p != "text"
    ]
    return getattr(server, name)(**{p: TEXT_TOOL_ARGS[p] for p in required}, text=text, **extra)


def test_the_text_tools_are_the_four_known_ones():
    assert text_tools() == [
        "conversations_add_message",
        "conversations_preview_message",
        "conversations_update_message",
        "schedule_message",
    ]


@pytest.mark.parametrize("name", text_tools())
def test_every_text_tool_refuses_wrong_dialect_before_any_slack_call(fake, name):
    with pytest.raises(SlackError, match="slack-mcp message check, a local check and not an error from Slack") as error:
        call_text_tool(name, "*Status*\n• see <https://x.io/a|the PR>")
    assert "<<<\n**Status**\n- see [the PR](https://x.io/a)\n>>>" in str(error.value)
    assert fake.calls == []


@pytest.mark.parametrize("content_type", ["text/markdown", "text/plain"])
@pytest.mark.parametrize("name", text_tools())
def test_every_text_tool_refuses_a_bare_mention_in_either_content_type(fake, name, content_type):
    with pytest.raises(SlackError, match="slack-mcp message check"):
        call_text_tool(name, "Ping @platform about it.", content_type=content_type)
    assert fake.calls == []


def test_every_function_that_builds_a_text_payload_checks_it_first():
    """text_args and comment_args are the only places a text becomes a Slack argument, so each caller must check_text first."""
    assert inspect.getsource(server).count('{"markdown_text":') == 1
    callers = [
        name
        for name, fn in inspect.getmembers(server, inspect.isfunction)
        if fn.__module__ == server.__name__
        and name not in ("text_args", "comment_args", "check_text")
        and "text_args(" in inspect.getsource(fn)
    ]
    assert sorted(callers) == text_tools()
    for name in callers:
        body = inspect.getsource(getattr(server, name))
        assert "check_text(text, content_type)" in body, name
        assert body.index("check_text(text, content_type)") < body.index("slack()"), name
    comment_callers = [
        name
        for name, fn in inspect.getmembers(server, inspect.isfunction)
        if fn.__module__ == server.__name__ and name != "comment_args" and "comment_args(" in inspect.getsource(fn)
    ]
    assert sorted(comment_callers) == ["files_upload", "files_upload_preview"]
    for name in comment_callers:
        body = inspect.getsource(getattr(server, name))
        assert 'check_text(initial_comment or "", content_type)' in body, name
        assert body.index("check_text(") < body.index("slack()"), name
        assert body.index("check_text(") < body.index("comment_args("), name


@pytest.mark.parametrize("name", text_tools())
def test_every_text_tool_applies_the_style_rules_only_when_asked(fake, monkeypatch, name):
    preview_env(fake)
    fake.responses["chat.update"] = {"channel": "D9BOB", "ts": "1.2"}
    fake.responses["conversations.list"] = lambda body: httpx.Response(
        200, json={"ok": True, "channels": [{"id": "D9BOB", "user": "U02BOB"}, {"id": "D0SELF", "user": "U01ALICE"}]}
    )
    wall = " ".join(["This sentence is filler."] * 7)
    monkeypatch.delenv("SLACK_MCP_STYLE", raising=False)
    call_text_tool(name, wall)
    sent = len(fake.calls)
    monkeypatch.setenv("SLACK_MCP_STYLE", "paragraphs")
    with pytest.raises(SlackError, match="paragraph 1 is 28 words / 7 sentences"):
        call_text_tool(name, wall)
    assert len(fake.calls) == sent


@pytest.mark.parametrize("name", text_tools())
def test_an_unknown_style_rule_refuses_every_text_post(fake, monkeypatch, name):
    monkeypatch.setenv("SLACK_MCP_STYLE", "on")
    with pytest.raises(SlackError, match="unknown style rule"):
        call_text_tool(name, "fine")
    assert fake.calls == []


def test_blocks_message_is_not_checked(fake):
    fake.responses["chat.postMessage"] = {"channel": "C01GEN", "ts": "1.2"}
    server.conversations_add_message("C01GEN", text="*fallback* • x", blocks=[{"type": "divider"}])
    assert fake.last("chat.postMessage")["text"] == "*fallback* • x"


def test_an_empty_blocks_string_does_not_switch_the_check_off(fake):
    with pytest.raises(SlackError, match="slack-mcp message check"):
        server.conversations_add_message("@bob", text="*Status* • x", blocks="[]")
    with pytest.raises(SlackError, match="blocks must be a JSON array"):
        server.conversations_add_message("@bob", text="fine", blocks="not json")
    assert fake.calls == []


def test_unknown_content_type_is_refused_before_any_slack_call(fake):
    with pytest.raises(SlackError, match="content_type must be"):
        server.conversations_add_message("@bob", text="x", content_type="text/html")
    assert fake.calls == []


def test_check_refusal_reaches_the_client(fake):
    async def main():
        async with Client(server.mcp) as client:
            return await client.call_tool("schedule_message", {"channel": "@bob", "post_at": "1800000000", "text": "• x"})

    result = anyio.run(main)
    assert result.is_error and fake.calls == []
    assert result.content[0].text.startswith("Error executing tool schedule_message: slack-mcp message check, a local check")


def test_main_refuses_to_start_with_an_unknown_style_rule(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", TOKEN)
    monkeypatch.setenv("SLACK_MCP_STYLE", "walls")
    with pytest.raises(SystemExit, match="slack-mcp: SLACK_MCP_STYLE: unknown style rule"):
        server.main()


def test_formatted_upload_comment_is_one_message_with_the_file(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    server.files_upload("#general", path, initial_comment="**Report** attached.")
    body = fake.last("files.completeUploadExternal")
    assert body == {
        "files": [{"id": "F0UP", "title": "report.html"}],
        "channel_id": "C01GEN",
        "blocks": [{"type": "markdown", "text": "**Report** attached."}],
    }
    assert "initial_comment" not in body


def test_plain_upload_comment_uses_initial_comment(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    server.files_upload("#general", path, initial_comment="Report attached.", content_type="text/plain")
    body = fake.last("files.completeUploadExternal")
    assert body["initial_comment"] == "Report attached."
    assert "blocks" not in body


def test_upload_without_a_comment_sends_neither_comment_key(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    server.files_upload("#general", path)
    body = fake.last("files.completeUploadExternal")
    assert "initial_comment" not in body and "blocks" not in body


def test_formatted_comment_and_file_share_a_thread_in_one_call(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    server.files_upload("#general", path, thread_ts="1.1", initial_comment="**See** the report.")
    body = fake.last("files.completeUploadExternal")
    assert body["thread_ts"] == "1.1"
    assert body["blocks"] == [{"type": "markdown", "text": "**See** the report."}]
    assert "initial_comment" not in body


def test_upload_preview_refuses_a_changed_comment_or_content_type(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path, initial_comment="see this")
    fake.calls.clear()
    with pytest.raises(SlackError, match="does not match"):
        server.files_upload("#general", path, preview_hash=digest, initial_comment="see that")
    with pytest.raises(SlackError, match="does not match"):
        server.files_upload("#general", path, preview_hash=digest, initial_comment="see this", content_type="text/plain")
    assert uploads(fake) == []
    assert digest in server._previews


@pytest.mark.parametrize("tool", [server.files_upload, server.files_upload_preview])
def test_upload_tools_refuse_wrong_dialect_comment_before_any_slack_call(fake, tmp_path, tool):
    path = upload_env(fake, tmp_path)
    fake.calls.clear()
    kwargs = {"preview_hash": "0" * 16} if tool is server.files_upload else {}
    with pytest.raises(SlackError, match="slack-mcp message check, a local check and not an error from Slack") as error:
        tool("#general", path, initial_comment="*Status*\n• x", **kwargs)
    assert "<<<\n**Status**\n- x\n>>>" in str(error.value)
    assert fake.calls == []


@pytest.mark.parametrize("content_type", ["text/markdown", "text/plain"])
@pytest.mark.parametrize("tool", [server.files_upload, server.files_upload_preview])
def test_upload_tools_refuse_a_bare_mention_in_either_content_type(fake, tmp_path, tool, content_type):
    path = upload_env(fake, tmp_path)
    fake.calls.clear()
    kwargs = {"preview_hash": "0" * 16} if tool is server.files_upload else {}
    with pytest.raises(SlackError, match="slack-mcp message check"):
        tool("#general", path, initial_comment="Ping @platform about it.", content_type=content_type, **kwargs)
    assert fake.calls == []


@pytest.mark.parametrize("comment", [None, "fine"])
@pytest.mark.parametrize("tool", [server.files_upload, server.files_upload_preview])
def test_upload_tools_refuse_unknown_content_type_before_any_slack_call(fake, tmp_path, tool, comment):
    path = upload_env(fake, tmp_path)
    fake.calls.clear()
    kwargs = {"preview_hash": "0" * 16} if tool is server.files_upload else {}
    with pytest.raises(SlackError, match="content_type must be"):
        tool("#general", path, initial_comment=comment, content_type="text/html", **kwargs)
    assert fake.calls == []


def test_plain_upload_preview_keeps_an_unbolded_header(fake, tmp_path):
    path = upload_env(fake, tmp_path)
    digest = preview_upload(path, initial_comment="see this", content_type="text/plain")
    draft = fake.last("files.completeUploadExternal")
    assert "blocks" not in draft
    assert draft["initial_comment"].startswith("DRAFT → ")
    assert f"preview_hash {digest}" in draft["initial_comment"]
    assert draft["initial_comment"].endswith("\n\nsee this")


def group_dm_env(fake):
    fake.responses["conversations.open"] = {"channel": {"id": "G0GROUP"}}
    fake.responses["chat.update"] = {"channel": "G0GROUP", "ts": "1.2"}
    fake.responses["chat.delete"] = {"ts": "1.2"}


@pytest.mark.parametrize(
    ("tool", "kwargs", "method"),
    [
        (server.conversations_update_message, {"timestamp": "1.2", "text": "hi"}, "chat.update"),
        (server.conversations_delete_message, {"timestamp": "1.2"}, "chat.delete"),
        (server.reactions_add, {"timestamp": "1.2", "emoji": "eyes"}, "reactions.add"),
    ],
)
def test_group_dm_name_is_looked_up_without_creating_it(fake, tool, kwargs, method):
    group_dm_env(fake)
    tool("@bob,@alice", **kwargs)
    assert fake.last("conversations.open") == {"users": "U01ALICE,U02BOB", "prevent_creation": "true"}
    assert fake.last(method)["channel"] == "G0GROUP"


@pytest.mark.parametrize(
    "reply",
    [
        lambda body: httpx.Response(200, json={"ok": False, "error": "channel_not_found"}),
        lambda body: httpx.Response(200, json={"ok": True}),
    ],
)
def test_missing_group_dm_is_refused_without_updating(fake, reply):
    fake.responses["conversations.open"] = reply
    with pytest.raises(SlackError, match="no group DM with @bob,@alice exists yet"):
        server.conversations_update_message("@bob,@alice", "1.2", "hi")
    assert not [m for m, _ in fake.calls if m == "chat.update"]


def test_group_dm_lookup_propagates_an_unrelated_slack_error(fake):
    fake.responses["conversations.open"] = lambda body: httpx.Response(200, json={"ok": False, "error": "missing_scope"})
    with pytest.raises(SlackError, match="missing_scope"):
        server.conversations_update_message("@bob,@alice", "1.2", "hi")
    assert not [m for m, _ in fake.calls if m == "chat.update"]


@pytest.mark.parametrize("tool", [server.files_upload, server.files_upload_preview])
def test_an_over_long_upload_comment_never_opens_a_group_dm(fake, tmp_path, tool):
    path = upload_env(fake, tmp_path)
    fake.calls.clear()
    with pytest.raises(SlackError, match="limited to 12,000 characters"):
        tool("@bob,@alice", path, initial_comment="x" * 12001)
    assert fake.calls == []


@pytest.mark.parametrize("name", text_tools())
def test_an_over_long_message_never_reaches_slack(fake, name):
    with pytest.raises(SlackError, match="limited to 12,000 characters"):
        call_text_tool(name, "x" * 12001)
    assert fake.calls == []
