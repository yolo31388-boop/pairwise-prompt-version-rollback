import pytest
import ai.promptver as mod

CASES = [
    ("pvr_content_snapshot", (1,)),
    ("pvr_diff_highlight", (1,)),
    ("pvr_rollback_new_session", (1,)),
    ("pvr_optimistic_lock", (1,)),
    ("pvr_reference_guard", (1,)),
    ("pvr_immutable_history", (1,)),
    ("load_promptver", (1,)),
    ("build_promptver", (1,)),
    ("render_promptver", (1,)),
    ("validate_promptver", (1,)),
    ("metrics_promptver", (1,)),
    ("audit_promptver", (1,)),
    ("fallback_promptver", (1,)),
    ("determinism_promptver", (1,)),
    ("replay_promptver", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
