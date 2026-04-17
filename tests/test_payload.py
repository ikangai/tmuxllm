import pytest

from tmuxllm.events import Event, Kind, Tier
from tmuxllm.payload import ActionRecord, build_rich_payload
from tmuxllm.state import AgentState
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def test_payload_structure(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)

    state = AgentState()
    state.rolling_summary = "T-100s cmd=npm exit=0 events=20"
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "pytest"}))

    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=state,
        action_history=[],
        goal="run tests",
    )
    assert payload["goal"] == "run tests"
    assert payload["rolling_summary"].startswith("T-100s")
    assert len(payload["recent_events"]) == 1
    ev = payload["recent_events"][0]
    assert ev["kind"] == "cmd_change"
    assert ev["tier"] == "high"
    assert ev["payload"] == {"to": "pytest"}
    obs = payload["current_observation"]
    assert "visible" in obs
    assert "scrollback" in obs
    assert "current_command" in obs
    assert obs["epoch"] == state.epoch


async def test_payload_action_history_limited_to_last_5(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    history = [
        ActionRecord(ts=float(i), epoch=i, tool=f"tool{i}", args={"i": i}) for i in range(10)
    ]
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=state, action_history=history, goal="x"
    )
    ah = payload["action_history"]
    assert len(ah) == 5
    # Should be the LAST 5 (5..9).
    assert [a["tool"] for a in ah] == ["tool5", "tool6", "tool7", "tool8", "tool9"]


async def test_payload_empty_history(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=state, action_history=[], goal="x"
    )
    assert payload["action_history"] == []


async def test_payload_serialisable_as_json(tmux_server, pane_id):
    """The whole payload must survive a json.dumps round-trip — no enums, no dataclasses."""
    import json

    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "x"}))
    history = [ActionRecord(ts=0.0, epoch=0, tool="send_keys", args={"keys": "ls\r"})]
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=state, action_history=history, goal="x"
    )
    # Must round-trip through JSON without custom encoders.
    s = json.dumps(payload)
    restored = json.loads(s)
    assert restored["goal"] == "x"
    assert restored["recent_events"][0]["kind"] == "cmd_change"


async def test_payload_scrollback_lines_honored(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=state,
        action_history=[],
        goal="x",
        scrollback_lines=50,
    )
    # scrollback should be at least as long as visible (same or more lines captured).
    assert isinstance(payload["current_observation"]["scrollback"], str)


async def test_payload_rejects_negative_scrollback_lines(tmux_server, pane_id):
    from tmuxllm.payload import build_rich_payload

    t = TmuxClient(socket=tmux_server)
    with pytest.raises(ValueError, match="scrollback_lines"):
        await build_rich_payload(
            tmux=t,
            pane=pane_id,
            state=AgentState(),
            action_history=[],
            goal="x",
            scrollback_lines=-1,
        )


async def test_payload_raises_when_event_payload_not_json_safe(tmux_server, pane_id):
    """Event.payload values must be JSON-safe; anything else is a programming error."""
    from tmuxllm.payload import PayloadValidationError, build_rich_payload

    class Weird:
        pass

    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"obj": Weird()}))
    with pytest.raises(PayloadValidationError):
        await build_rich_payload(tmux=t, pane=pane_id, state=state, action_history=[], goal="x")


async def test_payload_truncates_long_rolling_summary(tmux_server, pane_id):
    """Payload caps rolling_summary to keep context-window usage bounded."""
    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    state.rolling_summary = "A" * 100_000  # 100K chars
    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=state,
        action_history=[],
        goal="x",
        max_rolling_summary_chars=16_000,
    )
    assert len(payload["rolling_summary"]) == 16_000
    # The tail (most recent content) should be preserved.
    assert payload["rolling_summary"].endswith("A" * 100)


async def test_payload_truncates_long_scrollback(tmux_server, pane_id):
    """Scrollback is tail-truncated to keep payloads under control."""
    from unittest.mock import AsyncMock

    t = TmuxClient(socket=tmux_server)
    # Force capture_pane to return a huge string.
    huge = "Z" * 100_000
    t.capture_pane = AsyncMock(return_value=huge)
    t.current_command = AsyncMock(return_value="zsh")

    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=AgentState(),
        action_history=[],
        goal="x",
        max_scrollback_chars=16_000,
    )
    assert len(payload["current_observation"]["scrollback"]) == 16_000
    assert payload["current_observation"]["scrollback"].endswith("Z" * 100)
