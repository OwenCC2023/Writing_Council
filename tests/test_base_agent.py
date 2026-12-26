from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agents.base_agent import (
    DEFAULT_MODEL,
    FEEDBACK_MODEL,
    INITIAL_DRAFT_MODEL,
    THINKING_HEADROOM,
    BaseAgent,
    RefusalError,
    max_tokens_for,
)


def _response(*blocks, stop_reason="end_turn", stop_details=None):
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason,
                           stop_details=stop_details, model="m")


def _text(text):
    return SimpleNamespace(type="text", text=text)


def _agent_returning(response, model=DEFAULT_MODEL):
    agent = BaseAgent(model=model)
    agent.client = MagicMock()
    stream = agent.client.beta.messages.stream
    stream.return_value.__enter__.return_value.get_final_message.return_value = response
    return agent, stream


def test_model_tiers_are_current():
    assert DEFAULT_MODEL == "claude-sonnet-5-6"
    assert INITIAL_DRAFT_MODEL == "claude-opus-5-6"
    assert FEEDBACK_MODEL == "claude-haiku-5-5"


def test_opus_5_6_runs_medium_effort_with_headroom_and_no_disabled_thinking():
    agent, stream = _agent_returning(_response(_text("ok")))
    assert agent._call_claude("sys", "user", model=INITIAL_DRAFT_MODEL,
                              max_tokens=16000) == "ok"
    kwargs = stream.call_args.kwargs
    assert "thinking" not in kwargs
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["max_tokens"] == 16000 + THINKING_HEADROOM
    assert kwargs["betas"] == ["server-side-fallback-2026-07-01"]
    assert kwargs["extra_body"] == {"fallbacks": "default"}


def test_sonnet_5_6_runs_adaptive_at_low_effort():
    agent, stream = _agent_returning(_response(_text("ok")))
    agent._call_claude("sys", "user")
    kwargs = stream.call_args.kwargs
    assert "thinking" not in kwargs
    assert kwargs["output_config"] == {"effort": "low"}


def test_haiku_keeps_thinking_disabled_and_its_exact_budget():
    agent, stream = _agent_returning(_response(_text("ok")), model=FEEDBACK_MODEL)
    agent._call_claude("sys", "user", max_tokens=4096)
    kwargs = stream.call_args.kwargs
    assert kwargs["thinking"] == {"type": "disabled"}
    assert kwargs["max_tokens"] == 4096
    assert "output_config" not in kwargs and "betas" not in kwargs


def test_image_call_shares_the_same_request_params(tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(b"\x89PNG")
    agent, stream = _agent_returning(_response(_text("ok")))
    agent._call_claude_with_image("sys", "user", str(img), model=INITIAL_DRAFT_MODEL)
    kwargs = stream.call_args.kwargs
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["messages"][0]["content"][0]["type"] == "image"


def test_leading_thinking_block_is_skipped():
    thinking = SimpleNamespace(type="thinking", thinking="")
    agent, _ = _agent_returning(_response(thinking, _text("prose")))
    assert agent._call_claude("sys", "user") == "prose"


def test_refusal_raises_a_readable_error_naming_the_category():
    agent, _ = _agent_returning(_response(
        stop_reason="refusal",
        stop_details=SimpleNamespace(category="general_harms")))
    with pytest.raises(RefusalError, match="general_harms"):
        agent._call_claude("sys", "user")


def test_haiku_refusal_is_retried_on_sonnet():
    agent, stream = _agent_returning(None, model=FEEDBACK_MODEL)
    stream.return_value.__enter__.return_value.get_final_message.side_effect = [
        _response(stop_reason="refusal"), _response(_text("ok"))]
    assert agent._call_claude("sys", "user", max_tokens=4096) == "ok"
    first, second = [c.kwargs for c in stream.call_args_list]
    assert first["model"] == FEEDBACK_MODEL
    assert second["model"] == DEFAULT_MODEL
    assert second["output_config"] == {"effort": "low"}
    assert second["max_tokens"] == 4096 + THINKING_HEADROOM
    assert second["messages"] == first["messages"]


def test_refusal_by_both_haiku_and_sonnet_raises():
    agent, stream = _agent_returning(_response(stop_reason="refusal"), model=FEEDBACK_MODEL)
    with pytest.raises(RefusalError):
        agent._call_claude("sys", "user")
    assert stream.call_count == 2


def test_returns_floor_for_a_typical_target():
    # 8,000 words * 1.4 = 11,200, below the writer's 16000 floor.
    assert max_tokens_for("8,000 words", 16000) == 16000


def test_scales_above_the_floor_for_a_long_target():
    assert max_tokens_for("20,000 words", 16000) == 28000


def test_strips_thousands_separators():
    assert max_tokens_for("15,000 words", 8192) == 21000


def test_clamps_to_the_ceiling():
    assert max_tokens_for("500,000 words", 16000) == 32000


def test_unparseable_or_missing_target_returns_the_floor():
    assert max_tokens_for("novella length", 16000) == 16000
    assert max_tokens_for("", 16000) == 16000
    assert max_tokens_for(None, 8192) == 8192


def test_malformed_numeric_input_returns_the_floor():
    """Lone comma or comma-only string match the digit pattern but leave
    no digits after stripping. These should return floor, not raise ValueError."""
    assert max_tokens_for(",", 16000) == 16000
    assert max_tokens_for(",,,", 8192) == 8192


def test_effort_override_replaces_the_model_default():
    agent, stream = _agent_returning(_response(_text("ok")))
    agent._call_claude("sys", "user", effort="medium")
    assert stream.call_args.kwargs["output_config"] == {"effort": "medium"}


def test_effort_override_is_ignored_on_a_thinking_disabled_model():
    agent, stream = _agent_returning(_response(_text("ok")), model=FEEDBACK_MODEL)
    agent._call_claude("sys", "user", effort="medium")
    kwargs = stream.call_args.kwargs
    assert kwargs["thinking"] == {"type": "disabled"}
    assert "output_config" not in kwargs


def test_only_sensory_raises_effort_among_the_analysis_calls():
    from unittest.mock import patch
    from agents.planning_agent import PlanningAgent
    from agents.sensory_agent import SENSORY_EFFORT, SensoryQuotaAgent
    from agents.variance_agent import VarianceReviewerAgent

    calls = [
        (SensoryQuotaAgent, lambda a: a.run(story="S"), SENSORY_EFFORT),
        (VarianceReviewerAgent, lambda a: a.run(story="S"), None),
        (PlanningAgent, lambda a: a.plan_revision(story="S", plan="P", feedbacks=["f"]), None),
        (PlanningAgent, lambda a: a.plan_revision_prose(
            story="S", plan="P", prose_feedback="p", consistency_feedback="c"), None),
    ]
    for cls, invoke, expected in calls:
        agent = cls()
        with patch.object(agent, "_call_claude", return_value="out") as m, \
             patch.object(agent, "_call_claude_json", return_value={}) as mj:
            invoke(agent)
        called = m if m.called else mj
        assert called.call_args.kwargs.get("effort") == expected, cls.__name__


SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}},
          "required": ["x"], "additionalProperties": False}


def test_schema_shares_output_config_with_effort_on_an_effort_model():
    agent, stream = _agent_returning(_response(_text('{"x": "a"}')))
    assert agent._call_claude_json("sys", "user", SCHEMA) == {"x": "a"}
    kwargs = stream.call_args.kwargs
    assert kwargs["output_config"] == {
        "effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert "thinking" not in kwargs


def test_schema_on_haiku_sends_format_without_effort():
    agent, stream = _agent_returning(_response(_text('{"x": "a"}')), model=FEEDBACK_MODEL)
    agent._call_claude_json("sys", "user", SCHEMA)
    kwargs = stream.call_args.kwargs
    assert kwargs["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
    assert kwargs["thinking"] == {"type": "disabled"}


def test_plain_calls_send_no_format():
    agent, stream = _agent_returning(_response(_text("ok")))
    agent._call_claude("sys", "user")
    assert "format" not in stream.call_args.kwargs["output_config"]


def test_truncated_structured_output_raises_instead_of_returning_a_partial_dict():
    from agents.base_agent import StructuredOutputError
    agent, _ = _agent_returning(_response(_text('{"x": "cut o'), stop_reason="max_tokens"))
    with pytest.raises(StructuredOutputError, match="max_tokens"):
        agent._call_claude_json("sys", "user", SCHEMA)


def test_schema_enforcement_failure_raises_even_if_the_text_parses():
    from agents.base_agent import StructuredOutputError
    agent, _ = _agent_returning(_response(_text('{}'), stop_reason="schema_enforcement_failed"))
    with pytest.raises(StructuredOutputError, match="did not match"):
        agent._call_claude_json("sys", "user", SCHEMA)


def test_unparseable_structured_output_raises():
    from agents.base_agent import StructuredOutputError
    agent, _ = _agent_returning(_response(_text("not json")))
    with pytest.raises(StructuredOutputError, match="not valid JSON"):
        agent._call_claude_json("sys", "user", SCHEMA)


def test_structured_refusal_raises_refusal_not_a_parse_error():
    agent, _ = _agent_returning(_response(
        stop_reason="refusal", stop_details=SimpleNamespace(category="cyber")))
    with pytest.raises(RefusalError, match="cyber"):
        agent._call_claude_json("sys", "user", SCHEMA)
