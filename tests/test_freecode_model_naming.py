# -*- coding: utf-8 -*-
"""FreeCode 模型 ID 命名（2026-12-28）。

上游的模型 id 只有 `free` / `muse-ember` 这种内部代号，面板上原来显示成
`free-freecode` —— 用户看不出这是 DeepSeek。这里钉三件事：

  1. 上游 id → 可读名（`/v1/models` 与控制台共用一套）；
  2. 可读名 → 上游 id 的反查（网关能还原，别把可读名发给上游）；
  3. 两份映射（`endpoints.READABLE_BY_ID` 与 `models_router.MODEL_NAME_MAP`）
     必须一致 —— 各写各的时候，面板给的名字 dispatch 认不出来，直接 404。
"""
from __future__ import annotations

from admin.platform import model_suffix, models_router
from admin.platform.freecode.core import endpoints


def test_readable_names_are_consistent_across_modules():
    table = models_router.MODEL_NAME_MAP["freecode"]
    assert table == endpoints.READABLE_BY_ID


def test_v1_models_id_is_readable():
    """`/v1/models` 给可读名（不带平台后缀，单平台模型历来如此）。"""
    assert models_router.readable_model_id("freecode", "free") == "deepseek-v4.1-flash-1214"
    assert models_router.readable_model_id("freecode", "muse-ember") == "muse-ember-1.1"


def test_console_client_id_carries_platform_suffix():
    """控制台一行 = 一个平台，复制出来的名字必须带落点后缀。"""
    assert (model_suffix.client_name("free", "freecode", "freecode")
            == "deepseek-v4.1-flash-1214-freecode")
    assert (model_suffix.client_name("muse-ember", "freecode", "freecode")
            == "muse-ember-1.1-freecode")


def test_unknown_model_id_passes_through():
    """没登记的 id 不要瞎改（上游新增模型时能原样转发）。"""
    assert models_router.readable_model_id("freecode", "brand-new-model") == "brand-new-model"


def test_canonical_model_accepts_every_client_spelling():
    cases = {
        "free": "free",
        "deepseek-v4.1-flash-1214": "free",
        "deepseek-v4.1-flash-1214-freecode": "free",
        "DeepSeek 4.1 Flash 12-14": "free",
        "freecode/free": "free",
        "deepseek-v4.1-flash": "free",
        "muse-ember": "muse-ember",
        "muse-ember-1.1": "muse-ember",
        "muse-ember-1.1-freecode": "muse-ember",
    }
    for given, want in cases.items():
        assert endpoints.canonical_model(given) == want, given


def test_unknown_model_is_not_rewritten():
    """未知名字原样返回：让上游回 400 并给清单，比本地编造更接近事实。"""
    assert endpoints.canonical_model("totally-unknown") == "totally-unknown"


def test_empty_model_falls_back_to_free():
    assert endpoints.canonical_model("") == "free"
    assert endpoints.canonical_model(None) == "free"


def test_readable_ids_list_matches_catalog():
    assert endpoints.readable_ids() == ["deepseek-v4.1-flash-1214", "muse-ember-1.1"]


def test_readable_name_resolves_back_to_upstream_id():
    """`alias_to_upstream` 是 dispatch 的反查口：可读名必须能变回 `free`。

    这条路径同时被 `/v1/models` 的聚合与「按名字调用」依赖 —— 反查不到
    就会把 `deepseek-v4.1-flash-1214` 原样发给上游换一个 400。
    """
    storage, upstream = model_suffix.alias_to_upstream(
        "deepseek-v4.1-flash-1214-freecode")
    assert (storage, upstream) == ("freecode", "free")
