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
