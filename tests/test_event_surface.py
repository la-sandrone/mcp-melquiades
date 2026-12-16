"""event_surface 纯逻辑测试（无 DB）。"""

import pytest

from melquiades.event_surface import (
    SurfaceEventError,
    apply_surface_events,
    compute_surface_map,
    compute_surface_rows,
)


def test_append_and_replace_positional_order():
    events = [
        {'seq': 1, 'type': 'user/message', 'surfaceOp': 'append'},
        {'seq': 2, 'type': 'assistant/message', 'surfaceOp': 'append'},
        {'seq': 3, 'type': 'tool/result', 'surfaceOp': {'op': 'replace', 'startSeq': 1, 'endSeq': 1}},
        {'seq': 4, 'type': 'user/message', 'surfaceOp': 'append'},
        # 数值 startSeq=3 > endSeq=2，但 surface 顺序是 [3,2]，合法区间
        {'seq': 5, 'type': 'user/message', 'surfaceOp': {'op': 'replace', 'startSeq': 3, 'endSeq': 2}},
    ]
    rows = compute_surface_rows(events)
    assert rows == [
        (1, 'shadowed', None),
        (2, 'shadowed', None),
        (3, 'shadowed', None),
        (4, 'current', 1),
        (5, 'current', 0),
    ]
    assert compute_surface_map(events) == {
        1: 'shadowed', 2: 'shadowed', 3: 'shadowed', 4: 'current', 5: 'current',
    }


def test_legacy_v0_replace_keys_and_no_surfaceop_is_log_only():
    events = [
        {'seq': 1, 'type': 'user/message', 'surfaceOp': 'append'},
        {'seq': 2, 'type': 'tool/result', 'surfaceOp': 'append'},
        {'seq': 3, 'type': 'tool/call'},  # 无 surfaceOp → 不落表
        {'seq': 4, 'type': 'tool/result', 'surfaceOp': {'op': 'replace', 'start': 2, 'end': 2}},
    ]
    assert compute_surface_map(events) == {1: 'current', 2: 'shadowed', 4: 'current'}


def test_replace_unknown_or_reversed_raises():
    with pytest.raises(SurfaceEventError):
        compute_surface_map([
            {'seq': 1, 'type': 'x', 'surfaceOp': {'op': 'mystery'}},
        ])
    with pytest.raises(SurfaceEventError):
        compute_surface_map([
            {'seq': 1, 'type': 'x', 'surfaceOp': 'append'},
            {'seq': 2, 'type': 'x', 'surfaceOp': {'op': 'replace', 'startSeq': 1, 'endSeq': 99}},
        ])


def test_apply_surface_events_noops_on_non_surface_events():
    # 无 DB 调用：空事件 / 无 surfaceOp 必须直接返回 0，不碰 db
    assert apply_surface_events(object(), 'session-x', 4, []) == 0
    assert apply_surface_events(object(), 'session-x', 4, [
        {'seq': 1, 'type': 'turn/start'},
        {'seq': 2, 'type': 'session', 'id': 'session-x'},
    ]) == 0
