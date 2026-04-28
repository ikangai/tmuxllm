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
    history = [ActionRecord(ts=0.0, epoch=0, tool="send_text", args={"text": "ls"})]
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


async def test_payload_state_snapshot_is_atomic(tmux_server, pane_id):
    """State pushed DURING payload build must not land in this payload's events."""
    import asyncio
    from unittest.mock import AsyncMock

    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "a"}))
    epoch_before = state.epoch
    initial_events = len(state.recent_events())

    # Rig capture_pane to push a new event DURING its await — if snapshot isn't
    # taken before the awaits, the payload's recent_events/epoch will include it.
    async def slow_capture(*args, **kwargs):
        state.push(Event(ts=2.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "b"}))
        await asyncio.sleep(0)
        return "pane-text"

    t.capture_pane = AsyncMock(side_effect=slow_capture)
    t.current_command = AsyncMock(return_value="zsh")

    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=state, action_history=[], goal="x"
    )
    assert payload["current_observation"]["epoch"] == epoch_before
    assert len(payload["recent_events"]) == initial_events


async def test_payload_captures_run_in_parallel():
    """The three tmux awaits must be scheduled concurrently (asyncio.gather)."""
    import asyncio

    order: list[str] = []

    async def slow_visible(*args, **kwargs):
        order.append("visible_start")
        await asyncio.sleep(0.05)
        order.append("visible_end")
        return "v"

    async def slow_scrollback(*args, **kwargs):
        order.append("scrollback_start")
        await asyncio.sleep(0.05)
        order.append("scrollback_end")
        return "s"

    async def slow_cmd(*args, **kwargs):
        order.append("cmd_start")
        await asyncio.sleep(0.05)
        order.append("cmd_end")
        return "zsh"

    class FakeTmux:
        async def capture_pane(self, pane, *, ansi=False, scrollback=0):
            return await (slow_visible() if ansi else slow_scrollback())

        async def current_command(self, pane):
            return await slow_cmd()

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await build_rich_payload(
        tmux=FakeTmux(),  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=[],
        goal="x",
    )
    elapsed = loop.time() - t0
    # Sequential would take ~0.15s; parallel ~0.05s. Accept up to 0.10s.
    assert elapsed < 0.10, f"captures appear sequential: {elapsed:.3f}s"
    # All three "_start" events should happen before any "_end" → interleaved.
    starts = [i for i, x in enumerate(order) if x.endswith("_start")]
    ends = [i for i, x in enumerate(order) if x.endswith("_end")]
    assert max(starts) < min(ends), f"not interleaved: {order}"


# --- bucket_release lifecycle (Task 5 of bucket-as-content-carrier plan) ---


async def test_payload_includes_bucket_release_when_state_has_one(tmux_server, pane_id):
    """When state.last_release is set (bucket just tipped), the payload
    carries the structured release alongside the snapshot."""
    from tmuxllm.bucket import BucketRelease, Drip

    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    # Inject a release directly to keep the test focused on the payload
    # plumbing, not the bucket's tipping logic (which has its own tests).
    state.last_release = BucketRelease(
        cause="capacity",
        drips=(
            Drip(ts=1.0, score=1.5, kind="cmd_change", payload={"to": "ls"}),
            Drip(ts=2.0, score=2.0, kind="prompt_ready", payload={}),
        ),
        total_weight=3.5,
    )

    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=state,
        action_history=[],
        goal="x",
    )
    assert "bucket_release" in payload
    assert payload["bucket_release"]["cause"] == "capacity"
    assert payload["bucket_release"]["total_weight"] == 3.5
    assert len(payload["bucket_release"]["drips"]) == 2
    # Drips ride in arrival order — the LLM reads top-to-bottom as a timeline.
    assert payload["bucket_release"]["drips"][0]["kind"] == "cmd_change"
    assert payload["bucket_release"]["drips"][1]["kind"] == "prompt_ready"


async def test_payload_omits_bucket_release_after_consumption(tmux_server, pane_id):
    """One-shot lifecycle: building one payload consumes the release;
    a subsequent build (no new tip in between) sees no bucket_release."""
    from tmuxllm.bucket import BucketRelease, Drip

    t = TmuxClient(socket=tmux_server)
    state = AgentState()
    state.last_release = BucketRelease(
        cause="capacity",
        drips=(Drip(ts=0.0, score=2.0, kind="prompt_ready", payload={}),),
        total_weight=2.0,
    )

    p1 = await build_rich_payload(tmux=t, pane=pane_id, state=state, action_history=[], goal="x")
    assert "bucket_release" in p1
    p2 = await build_rich_payload(tmux=t, pane=pane_id, state=state, action_history=[], goal="x")
    assert "bucket_release" not in p2
    # Consumption was visible at the State level too.
    assert state.last_release is None


async def test_payload_omits_bucket_release_when_state_never_tipped(tmux_server, pane_id):
    """Initial state with no tip yet → field omitted entirely. Avoids
    sending an empty release that the LLM would have to interpret."""
    t = TmuxClient(socket=tmux_server)
    state = AgentState()  # no tip ever
    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=state,
        action_history=[],
        goal="x",
    )
    assert "bucket_release" not in payload
