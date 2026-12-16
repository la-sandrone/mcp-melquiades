"""session_query 纯函数测试（无 DB）。"""

import pytest

from melquiades.session_query import (
    SessionQueryBackendError,
    _QueryMatcher,
    _build_event_where,
    _sql_like_escape,
    build_fts_expression,
    make_snippet,
    normalize_query,
    validate_event_filters,
)


def test_normalize_query_whitespace_and_rejections():
    assert normalize_query('  a\t\n b  ') == 'a b'
    assert normalize_query('\ufdd0x') == '\ufffdx'
    with pytest.raises(SessionQueryBackendError) as e:
        normalize_query('   ')
    assert e.value.code == 'SESSION_QUERY_INVALID_QUERY'
    with pytest.raises(SessionQueryBackendError):
        normalize_query('a\0b')


def test_fts_expression_is_literal_phrase_per_chunk():
    assert build_fts_expression('图莱杜拉的回忆') == '+"图莱 莱杜 杜拉 拉的 的回 回忆"'
    assert build_fts_expression('X射线') == '+"X" +"射线"'
    assert build_fts_expression('session  query') == '+"session query"'
    assert build_fts_expression('foo" OR NEAR *') == '+"foo OR NEAR"'
    assert build_fts_expression('!!!') == ''


def test_validate_filters_and_where_clauses():
    fs = validate_event_filters([
        {'kind': 'seq', 'from': 1, 'to': 10},
        {'kind': 'type', 'values': ['user/message', 'assistant/message']},
        {'kind': 'surface', 'values': []},
    ])
    clauses, params = _build_event_where(fs)
    assert 'm.seq >= ?' in clauses and 'm.seq <= ?' in clauses
    assert 'm.ev_type IN (?,?)' in clauses
    assert '0' in clauses
    assert params[:4] == [1, 10, 'user/message', 'assistant/message']
    with pytest.raises(SessionQueryBackendError) as e:
        validate_event_filters([{'kind': 'text', 'text': 'x'}])
    assert e.value.code == 'SESSION_QUERY_INVALID_FILTER'
    with pytest.raises(SessionQueryBackendError):
        validate_event_filters([{'kind': 'surface', 'values': ['bogus']}])
    with pytest.raises(SessionQueryBackendError):
        validate_event_filters([{'kind': 'seq', 'from': 5, 'to': 1}])


def test_make_snippet_codepoint_bound_and_anchor():
    body = '前文' * 40 + '关键命中 phrase' + '后文' * 40
    snip = make_snippet(body, '关键命中', 20)
    assert len(snip) <= 20
    assert '关键命中' in snip
    assert snip.startswith('…') and snip.endswith('…')
    # 表情符号/冷门码点按 code point 截断，不按 UTF-16 单元
    emoji = '😀' * 30 + '目标' + '😀' * 30
    s2 = make_snippet(emoji, '目标', 12)
    assert len(s2) <= 12
    # 长空白折叠
    assert make_snippet('a\n\n\t b', 'a', 20) == 'a b'


def test_query_matcher_token_boundary_and_like_escape():
    or_matcher = _QueryMatcher('OR')
    assert or_matcher.matches('either OR here')
    assert not or_matcher.matches('this is for you')
    pct = _QueryMatcher('100%')
    assert pct.like_patterns == ['%100%']
    assert pct.matches('coverage 100% now')
    assert pct.match_count('100% and 100') == 2
    cjk = _QueryMatcher('图莱杜拉的回忆')
    assert cjk.like_patterns == ['%图莱杜拉的回忆%']
    assert cjk.matches('前缀图莱杜拉的回忆后缀')
    assert not cjk.matches('图莱 杜拉 的回忆（被拆开）')
    assert _sql_like_escape('a!b%c_d') == 'a!!b!%c!_d'
    assert _QueryMatcher('!!!').empty
