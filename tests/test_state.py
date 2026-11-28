from datetime import date

from mint.state import HoldingState, StopState


def test_holding_state_json_roundtrip():
    lots = {(date(2026, 11, 20), 520.5): 10, (date(2026, 1, 5), 400.0): 5}
    st = HoldingState(
        as_of=date(2026, 11, 27),
        verdicts={"INFY": "WATCH", "TCS": "HOLD"},
        stops={"INFY": StopState(505.25, date(2026, 11, 20), lots, date(2026, 11, 27))},
    )
    text = st.to_json()
    assert text == st.to_json()  # deterministic
    back = HoldingState.from_json(text)
    assert back == st
    assert "2026-11-20" in text


def test_holding_state_json_has_version_and_actions_since():
    import json

    st = HoldingState(date(2026, 11, 27), {}, {}, actions_since=date(2025, 4, 1))
    raw = json.loads(st.to_json())
    assert raw["version"] == 1 and raw["actions_since"] == "2025-04-01"
    assert HoldingState.from_json(st.to_json()) == st


def test_holding_state_without_version_reads_as_v1():
    import json

    st = HoldingState(date(2026, 11, 27), {"A": "HOLD"}, {})
    raw = json.loads(st.to_json())
    del raw["version"], raw["actions_since"]
    back = HoldingState.from_json(json.dumps(raw))
    assert back.verdicts == {"A": "HOLD"} and back.actions_since is None


def test_holding_state_unknown_version_rejected():
    import json

    import pytest

    raw = json.loads(HoldingState(date(2026, 11, 27)).to_json())
    raw["version"] = 2
    with pytest.raises(ValueError, match="holding_state.json version 2"):
        HoldingState.from_json(json.dumps(raw))
