"""token_df 稀有词挑选（纯逻辑）。"""
from __future__ import annotations

from melquiades.config import SearchConfig
from melquiades.token_df import select_rare_token


def test_select_rare_token_skips_particle_bigrams_and_capped():
    sw = SearchConfig().stopwords
    tokens = ['墨西', '西哥', '哥的', '的联', '联邦', '邦制']
    df_map = {'墨西': 1001, '西哥': 1001, '哥的': 255, '的联': 670,
              '联邦': 379, '邦制': 266}
    # 哥的/的联 含单字停词「的」⇒ 不选它们当必选稀有词；邦制 266 胜出
    assert select_rare_token(tokens, df_map, stopwords=sw) == '邦制'


def test_select_rare_token_returns_empty_without_candidate():
    sw = SearchConfig().stopwords
    assert select_rare_token(['墨西', '西哥'], {'墨西': 1001, '西哥': 1001},
                             stopwords=sw) == ''
    assert select_rare_token(['邦制'], {'邦制': 9999}, stopwords=sw) == ''