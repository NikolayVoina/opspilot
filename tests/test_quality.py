"""Production quality signals: who asked, a judge's grade on a sample, and what people said."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import auth, main, quality, telemetry
from tests.test_incident import says
from tests.test_shared import FakeGraph, FakeStore, api

TRACE = "0af7651916cd43dd8448eb211c80319c"


class FakeLangfuse:
    def __init__(self):
        self.scores = []

    def get_current_trace_id(self):
        return TRACE

    def create_score(self, **score):
        self.scores.append(score)


@pytest.fixture
def langfuse(monkeypatch):
    fake = FakeLangfuse()
    monkeypatch.setattr(main, "get_client", lambda: fake)
    monkeypatch.setattr(quality, "get_client", lambda: fake)
    return fake


def request(client=None, **headers):
    state = SimpleNamespace(client=client) if client else SimpleNamespace()
    return SimpleNamespace(headers=headers, state=state)


def test_the_user_is_the_checked_client_and_the_session_comes_from_a_header():
    who = quality.who_asks(
        request("pager-bot", **{"x-session-id": "shift-42", "x-user-id": "root"})
    )
    assert who == quality.Caller("pager-bot", "shift-42")
    # With auth off there is nobody to name, and an odd session id is dropped.
    assert quality.who_asks(request(**{"x-session-id": "night shift"})) == quality.NOBODY
    assert quality.who_asks(request(**{"x-session-id": "x" * 201})) == quality.NOBODY


def test_sampling_is_decided_by_the_trace_id():
    assert not quality.sampled(TRACE, 0)
    assert quality.sampled(TRACE, 1)
    ids = [f"{n * 2654435761 % 2**32:032x}" for n in range(2000)]
    share = sum(quality.sampled(i, 0.1) for i in ids) / len(ids)
    assert 0.07 < share < 0.13
    assert [quality.sampled(i, 0.1) for i in ids] == [quality.sampled(i, 0.1) for i in ids]


def state(**extra):
    return {
        "incident_id": "i1",
        "description": "payments is down",
        "route": "both",
        "report": "Restart it.",
        "findings": "exit code 1",
        "trace_id": TRACE,
        **extra,
    }


def judge(grounded=True, actionable=True):
    seen = []

    async def chat(messages, **_):
        seen.append(messages)
        return says(json.dumps({"reason": "test", "grounded": grounded, "actionable": actionable}))

    chat.seen = seen
    return chat


def test_a_sampled_report_is_graded_and_the_grades_go_to_its_trace(langfuse, monkeypatch):
    monkeypatch.setenv("ONLINE_EVAL_SAMPLE_RATE", "1")
    chat = judge(grounded=False)
    failed = telemetry.ONLINE_EVALS.labels(metric="grounded", passed="false")
    before = failed._value.get()

    async def go():
        await quality.evaluate_sample(chat, state())

    asyncio.run(go())
    assert {(s["name"], s["value"], s["trace_id"]) for s in langfuse.scores} == {
        ("grounded", 0.0, TRACE),
        ("actionable", 1.0, TRACE),
    }
    assert langfuse.scores[0]["score_id"] == f"{TRACE}-grounded"
    assert (
        "exit code 1" in chat.seen[0][1]["content"] and "Restart it." in chat.seen[0][1]["content"]
    )
    assert failed._value.get() == before + 1


@pytest.mark.parametrize(
    ("rate", "extra"), [("0", {}), ("1", {"route": "out_of_scope"}), ("1", {"trace_id": None})]
)
def test_nothing_is_graded_when_off_or_when_there_is_nothing_to_grade(monkeypatch, rate, extra):
    monkeypatch.setenv("ONLINE_EVAL_SAMPLE_RATE", rate)

    async def go():
        return quality.evaluate_sample(judge(), state(**extra))

    assert asyncio.run(go()) is None


def test_a_failing_judge_is_nobodys_error(langfuse):
    async def broken(messages, **_):
        raise RuntimeError("gateway down")

    asyncio.run(quality.evaluate(broken, state()))
    assert langfuse.scores == []


def test_feedback_becomes_a_score_on_the_trace_of_the_incident(langfuse, monkeypatch):
    key = "op-test-key"
    monkeypatch.setenv("OPSPILOT_AUTH", "on")
    monkeypatch.setenv("API_KEYS", json.dumps({"pager-bot": {"sha256": auth.digest(key)}}))
    auth.clients.cache_clear()

    async def scenario(http):
        who = {"X-API-Key": key, "X-Session-Id": "shift-42"}
        made = (
            await http.post("/v1/incident", json={"description": "payments is down"}, headers=who)
        ).json()
        path = f"/v1/incident/{made['incident_id']}/feedback"
        note = "wrong pod, my key is sk-ant-REDACTME0123456789abcdef"
        first = await http.post(path, json={"helpful": False, "comment": note}, headers=who)
        again = await http.post(path, json={"helpful": True}, headers=who)
        unknown = await http.post("/v1/incident/nope/feedback", json={"helpful": True}, headers=who)
        no_key = await http.post(path, json={"helpful": True})
        return made, first, again, unknown.status_code, no_key.status_code

    made, first, again, unknown, no_key = api(FakeGraph(), FakeStore(), scenario)
    auth.clients.cache_clear()
    assert no_key == 401
    assert made["trace_id"] == TRACE
    assert first.json() == {"incident_id": made["incident_id"], "helpful": False}
    assert (first.status_code, again.status_code, unknown) == (200, 200, 404)
    one, two = langfuse.scores
    assert (one["name"], one["value"], one["trace_id"]) == ("user_feedback", 0.0, TRACE)
    assert "sk-ant" not in one["comment"]
    assert one["metadata"]["user_id"] == "pager-bot" and one["score_id"].endswith(
        "-feedback-pager-bot"
    )
    # The same person changing their mind replaces the score.
    assert one["score_id"] == two["score_id"] and two["value"] == 1.0


def test_an_incident_without_a_trace_cannot_take_feedback():
    store = FakeStore()
    store.saved["old"] = {
        "incident_id": "old",
        "route": "both",
        "report": "x",
        "sources": [],
        "steps": [],
    }
    store.owners["old"] = "anonymous"

    async def scenario(http):
        return (await http.post("/v1/incident/old/feedback", json={"helpful": True})).status_code

    assert api(FakeGraph(), store, scenario) == 409
