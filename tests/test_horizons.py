"""The chosen horizon must reach the report prompts, also when runs overlap."""

import threading
from contextvars import copy_context
from typing import TypedDict

import pytest
from langgraph.graph import END, START, StateGraph

from tradingagents.agents.utils.agent_utils import get_conclusion_template, get_horizon_instruction
from tradingagents.dataflows.config import get_config, set_config
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.horizons import HORIZONS, normalize_horizon


@pytest.mark.unit
@pytest.mark.parametrize("key", HORIZONS)
def test_report_prompt_uses_only_the_chosen_horizon(key):
    def prompt():
        set_config({**DEFAULT_CONFIG, "analysis_horizon": key})
        return get_conclusion_template(), get_horizon_instruction()

    template, instruction = copy_context().run(prompt)
    assert f"### {HORIZONS[key].label} Price Outlook" in template
    assert HORIZONS[key].scope in instruction
    for other in set(HORIZONS) - {key}:
        assert HORIZONS[other].label + " Price Outlook" not in template


@pytest.mark.unit
def test_old_names_still_work_and_unknown_ones_fail():
    assert [normalize_horizon(v) for v in ("intraday", "1day", "1week", "1month", "longterm", "", None)] == [
        "today", "tomorrow", "week", "month", "longterm", "week", "week"]
    with pytest.raises(ValueError):
        normalize_horizon("decade")


@pytest.mark.unit
def test_overlapping_runs_keep_their_own_horizon():
    class State(TypedDict):
        x: str

    a_started, b_finished, seen = threading.Event(), threading.Event(), {}

    def run(name, horizon, wait):
        set_config({**DEFAULT_CONFIG, "analysis_horizon": horizon})

        def first(state):
            if wait:
                a_started.set()
                b_finished.wait(5)
            seen[name] = [get_config()["analysis_horizon"]]
            return state

        def second(_state):                     # two nodes at once: LangGraph's thread pool
            seen[name].append(get_config()["analysis_horizon"])

        g = StateGraph(State)
        g.add_node("first", first)
        g.add_node("left", second)
        g.add_node("right", second)
        g.add_edge(START, "first")
        for node in ("left", "right"):
            g.add_edge("first", node)
            g.add_edge(node, END)
        list(g.compile().stream({"x": ""}))

    a = threading.Thread(target=run, args=("a", "month", True))
    a.start()
    assert a_started.wait(5)
    b = threading.Thread(target=run, args=("b", "today", False))
    b.start()
    b.join(5)
    b_finished.set()
    a.join(5)
    assert seen == {"a": ["month"] * 3, "b": ["today"] * 3}


@pytest.mark.unit
def test_api_accepts_old_names_and_rejects_unknown():
    from pydantic import ValidationError

    from web.server import AgentRunSubmit, JobSubmit

    base = {"ticker": "AAPL", "analysis_date": "2026-05-20", "analysts": ["market"]}
    for model in (JobSubmit, AgentRunSubmit):
        assert model(**base, analysis_horizon="1month").analysis_horizon == "month"
        assert model(**base).analysis_horizon == "week"
        with pytest.raises(ValidationError):
            model(**base, analysis_horizon="decade")
