import pytest
import mobile.voicenote as mod

CASES = [
    ("vnt_wave_real", (1,)),
    ("vnt_focus_switch", (1,)),
    ("vnt_read_threshold", (1,)),
    ("vnt_segment_buffer", (1,)),
    ("vnt_gesture_cancel", (1,)),
    ("vnt_state_result", (1,)),
    ("load_voicenote", (1,)),
    ("build_voicenote", (1,)),
    ("render_voicenote", (1,)),
    ("validate_voicenote", (1,)),
    ("metrics_voicenote", (1,)),
    ("audit_voicenote", (1,)),
    ("fallback_voicenote", (1,)),
    ("determinism_voicenote", (1,)),
    ("replay_voicenote", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
