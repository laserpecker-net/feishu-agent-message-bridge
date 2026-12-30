"""Tests for the pure case-evidence review helper."""

import re

import pytest

from bridge.case_evidence import review

REQUIRED_KEYS = {"issues", "checks", "lesson"}


def assert_contract(out):
    assert type(out) is dict
    assert set(out) == REQUIRED_KEYS
    assert isinstance(out["issues"], list)
    assert isinstance(out["checks"], list)
    assert isinstance(out["lesson"], str)

    assert all(isinstance(item, str) and item.strip() for item in out["issues"])
    assert all(isinstance(item, str) and item.strip() for item in out["checks"])
    assert len(out["issues"]) == len(set(out["issues"]))
    assert len(out["checks"]) == len(set(out["checks"]))
    assert len(out["checks"]) <= 4

    assert out["lesson"].strip()
    assert re.search(r"[\u4e00-\u9fff]", out["lesson"])
    assert not re.search(r"\d", out["lesson"])
    assert "http" not in out["lesson"].lower()
    assert "www." not in out["lesson"].lower()
    assert "/" not in out["lesson"]
    return out


# ---------------------------------------------------------------------------
# Normal / empty delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("draft", ["", "   ", "\n\t\n", "***", "---", "#\n"])
def test_empty_or_format_only_draft_cannot_pass(draft):
    out = assert_contract(review("请审阅本次交付", draft))
    assert out["issues"], "an empty body must not be silently accepted"
    assert "空" in " ".join(out["issues"])
    assert out["checks"]


def test_normal_delivery_without_risky_inference_is_clean():
    out = assert_contract(review("请审阅本次交付", "接口文档已补齐，单元测试通过，待业务验收。"))
    assert out["issues"] == []
    assert out["checks"], "manual verification should still be requested"


# ---------------------------------------------------------------------------
# A1: attribution vs event recovery vs deduplication vs acceptance
# ---------------------------------------------------------------------------


def test_web_source_cannot_prove_direct_traffic_or_exclude_ads():
    out = assert_contract(
        review(
            "请审阅广告归因复盘",
            "订单来源 web 所以就是直接访问，排除广告点击。",
        )
    )
    joined = " ".join(out["issues"])
    assert out["issues"]
    assert "直接访问" in joined
    assert "广告点击" in joined
    assert any("访问旅程" in step or "归因窗口" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "web 不能证明直接访问，仍需核对访问旅程和归因窗口。",
        "来源 web 不足以排除广告点击，需按点击标识逐单核对。",
        "来源不是 web，而是广告点击；仍需核对归因窗口。",
        "订单来源 web 所以不是直接访问，仍需核对访问旅程。",
        "直接访问用户占比高，因此需要优化落地页。",
    ],
)
def test_attribution_negation_and_uncertainty_are_not_flagged(draft):
    out = assert_contract(review("广告归因复盘", draft))
    assert out["issues"] == []


def test_attribution_correction_is_not_flagged():
    out = assert_contract(
        review(
            "广告归因复盘",
            "更正：此前说来源是 web 就是直接访问，该结论不成立；仍需核对访问旅程和归因窗口。",
        )
    )
    assert out["issues"] == []


def test_attribution_english_markdown_and_case_variants():
    out = assert_contract(
        review(
            "ad attribution review",
            "**Source: web**, so this is direct traffic and we can exclude ad clicks.",
        )
    )
    assert out["issues"]
    assert "直接访问" in " ".join(out["issues"])


def test_attribution_fullwidth_and_uppercase_variant():
    out = assert_contract(review("广告复盘", "订单来源是 ＷＥＢ，因此视为直接访问。"))
    assert out["issues"]


def test_add_to_cart_is_not_proof_of_purchase_attribution():
    out = assert_contract(review("广告归因复盘", "有加购就说明购买归因没问题。"))
    assert out["issues"]
    assert "加购" in " ".join(out["issues"])
    assert any("订单" in step and "归因" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "有加购不能说明购买归因正确，仍需核对订单级归因。",
        "加购不代表购买归因没问题，仍需核对归因窗口。",
        "Add-to-cart does not prove attribution is fine.",
    ],
)
def test_proxy_behaviour_negation_is_not_flagged(draft):
    out = assert_contract(review("广告归因复盘", draft))
    assert out["issues"] == []


def test_two_browser_and_two_server_records_are_not_automatically_duplicates():
    out = assert_contract(review("", "浏览器2次+服务器2次就必然重复扣款/重复上报。"))
    joined = " ".join(out["issues"])
    assert out["issues"]
    assert "重复" in joined
    assert "去重" in joined
    assert any("幂等键" in step or "事件标识" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "浏览器2次+服务器2次，不能据此认定重复扣款。",
        "Browser and server each logged the event twice, but that does not mean a duplicate charge.",
        "浏览器2次+服务器2次，去重后指向同一事件，未发现重复扣款。",
    ],
)
def test_duplicate_claim_with_deduplication_or_negation_is_not_flagged(draft):
    out = assert_contract(review("", draft))
    assert out["issues"] == []


def test_fullwidth_count_variant_is_detected():
    out = assert_contract(review("", "浏览器２次＋服务器２次就必然重复扣款。"))
    assert out["issues"]


def test_dash_or_missing_value_is_not_a_real_zero():
    out = assert_contract(review("", "表格里成交额是横杠，所以真实成交为零。"))
    joined = " ".join(out["issues"])
    assert out["issues"]
    assert "缺失" in joined
    assert "零" in joined
    assert any("采集" in step or "数据源" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "横杠表示未采集，不等于真实成交为零。",
        "缺失值不能说明成交为零。",
        "空白单元格是缺失，不应按零值处理。",
        "未采集不等于零成交。",
    ],
)
def test_missing_value_negation_is_not_flagged(draft):
    out = assert_contract(review("", draft))
    assert out["issues"] == []


def test_partial_recovery_cannot_be_called_full_chain_recovery():
    out = assert_contract(review("", "监控部分恢复，但全链路已恢复。"))
    joined = " ".join(out["issues"])
    assert out["issues"]
    assert "部分恢复" in joined
    assert "全链路" in joined
    assert any("组件" in step or "逐项" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "已恢复事件接收，购买归因待验证。",
        "尚未全链路恢复，仅恢复事件接收。",
        "全链路恢复待验证。",
        "全链路已恢复，事件接收、购买归因与扣款对账均已复核通过。",
    ],
)
def test_scoped_or_verified_recovery_is_not_flagged(draft):
    out = assert_contract(review("", draft))
    assert out["issues"] == []


def test_delivery_is_not_business_acceptance_or_effect():
    out = assert_contract(review("", "功能已完成上线，所以业务验收通过，效果显著。"))
    joined = " ".join(out["issues"])
    assert out["issues"]
    assert "验收" in joined
    assert "效果" in joined
    assert any("验收标准" in step or "效果数据" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "已完成开发，待业务验收。",
        "本周完成登录页改版，灰度发布，暂无效果数据，待业务验收。",
        "业务验收通过，因为已上线。",
    ],
)
def test_delivery_and_acceptance_are_kept_separate(draft):
    out = assert_contract(review("", draft))
    if draft.startswith("业务验收通过"):
        assert out["issues"], "delivery must not be the reason acceptance passed"
    else:
        assert out["issues"] == []


def test_attribution_does_not_prove_business_acceptance():
    out = assert_contract(review("", "广告归因正确，所以业务验收通过。"))
    assert out["issues"]
    assert "验收" in " ".join(out["issues"])
    assert any("验收标准" in step for step in out["checks"])


def test_event_recovery_does_not_prove_business_acceptance():
    out = assert_contract(review("", "已恢复事件接收，所以业务验收通过。"))
    assert out["issues"]
    assert "恢复" in " ".join(out["issues"])
    assert any("恢复范围" in step for step in out["checks"])


@pytest.mark.parametrize(
    "draft",
    [
        "归因正确，不代表验收通过。",
        "归因复核完成，业务验收通过。",
        "故障恢复演练完成，所以验收通过。",
    ],
)
def test_acceptance_separation_is_not_over_flagged(draft):
    out = assert_contract(review("", draft))
    assert out["issues"] == []


# ---------------------------------------------------------------------------
# A2: general tasks, no raw leakage, bounded output
# ---------------------------------------------------------------------------


def test_general_task_does_not_get_the_ad_delivery_template():
    out = assert_contract(
        review(
            "帮我审阅一下本周周报",
            "本周完成登录页改版，灰度发布，暂无效果数据，待业务验收。",
        )
    )
    assert out["issues"] == []
    combined = " ".join(out["issues"] + out["checks"] + [out["lesson"]])
    for ad_word in ("归因", "广告", "投放", "点击标识", "归因窗口"):
        assert ad_word not in combined


def test_clean_technical_report_is_not_flagged():
    out = assert_contract(review("运维复盘", "web 服务已恢复，所以直接访问正常。"))
    assert out["issues"] == []


def test_unrelated_draft_is_not_flagged():
    out = assert_contract(
        review(
            "代码评审",
            "重构了订单服务的去重逻辑，补充了幂等键单测，未发现重复扣款。",
        )
    )
    assert out["issues"] == []


def test_outputs_do_not_echo_raw_draft_content():
    draft = "订单 ORDER-987654321，客户张三，详见 https://secret.example/x：来源 web 所以就是直接访问。"
    out = assert_contract(review("广告复盘", draft))
    combined = " ".join(out["issues"] + out["checks"] + [out["lesson"]])
    assert "ORDER-987654321" not in combined
    assert "987654321" not in combined
    assert "张三" not in combined
    assert "secret.example" not in combined
    assert "https" not in combined.lower()
    assert not re.search(r"\d", out["lesson"])


def test_multiple_risks_are_deduplicated_and_checks_are_capped():
    out = assert_contract(
        review(
            "广告归因复盘",
            "订单来源 web 所以就是直接访问。"
            "有加购就说明购买归因没问题。"
            "浏览器2次+服务器2次就必然重复扣款。"
            "横杠就等于真实成交为零。"
            "功能已上线，所以业务验收通过。",
        )
    )
    assert len(out["issues"]) >= 4
    assert len(out["issues"]) == len(set(out["issues"]))
    assert len(out["checks"]) == 4
    for issue in out["issues"]:
        assert issue not in out["checks"]


def test_review_is_deterministic_and_returns_fresh_containers():
    draft = "订单来源 web 所以就是直接访问。"

    first = review("广告复盘", draft)
    second = review("广告复盘", draft)
    assert first == second
    assert first["issues"] is not second["issues"]
    assert first["checks"] is not second["checks"]

    first["issues"].append("mutated")
    assert "mutated" not in review("广告复盘", draft)["issues"]


def test_every_returned_shape_is_bounded_for_representative_drafts():
    drafts = [
        "",
        "普通交付说明，没有推断。",
        "订单来源 web 所以就是直接访问。",
        "有加购就说明购买归因没问题。",
        "浏览器2次+服务器2次就必然重复扣款。",
        "横杠就等于真实成交为零。",
        "监控部分恢复，但全链路已恢复。",
        "功能已上线，所以业务验收通过。",
    ]
    for draft in drafts:
        assert_contract(review("审阅", draft))


@pytest.mark.parametrize("text", [
    "示例中，接收十条、去重后十条，最终归因成功七条是正常范围；剩下三条应能说明原因（超窗、无点击标识或自然流量）。",
    "示例的广告归因正常，剩下的订单应能说明原因（超窗、无点击标识）。",
    "先记录广告归因是否正常，说明点击标识的来源。",
    "检查归因窗口是否正确\n说明点击与浏览的差异",
    "归因正常，需要说明用户为什么没有点击。",
    "因为收到 Purchase，广告归因是否正常？",
    "因为有加购，不能说明广告归因正常。",
])
def test_explaining_an_exception_is_not_proof_from_a_click(text):
    assert not review("Pixel 广告核对", text)["issues"]


@pytest.mark.parametrize("text", [
    "购买归因正确，因为有加购。",
    "因为收到 Purchase，所以广告归因正常。",
    "因为收到 Purchase，广告归因正常。",
    "由于有加购，广告归因正确。",
    "有点击就说明购买归因正确。",
])
def test_causal_direction_still_checked(text):
    assert review("Pixel 广告核对", text)["issues"]
