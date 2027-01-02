"""本人私聊 / 本机工作台的语义回归语料。

只断言 ``case_command`` 返回的 op；query 不在此处约束。
命中的操作仍需明确确认后才能执行，测试本身不触发任何动作。

正向覆盖已有事项的四类 op，每类四条，混合口语祈使、指代和礼貌表达。
负向固定 16 条，覆盖否定、假设、他人转述、引用、首次委派、
带执行/外发的复合指令、不明确的关闭请求，以及“我已处理”这类旧收起提醒。
"""

import pytest

from bridge.desk_language import case_command


POSITIVE_CASES = [
    # progress：对已有事项的进展查询
    pytest.param("上次说的那件事现在到哪一步了？", "progress", id="progress-01"),
    pytest.param("帮我看下那个跟进现在什么情况。", "progress", id="progress-02"),
    pytest.param("麻烦查一下这件事的进展。", "progress", id="progress-03"),
    pytest.param("那个方案后来怎么样了？", "progress", id="progress-04"),
    # recheck：对已有结论或材料要求复核
    pytest.param("再帮我核对一下那份材料。", "recheck", id="recheck-01"),
    pytest.param("刚才那个结论再确认一遍。", "recheck", id="recheck-02"),
    pytest.param("麻烦把报价再查一次。", "recheck", id="recheck-03"),
    pytest.param("那个清单，再复核一下。", "recheck", id="recheck-04"),
    # pause：暂停已有跟进
    pytest.param("这个先停一下吧。", "pause", id="pause-01"),
    pytest.param("那件事先暂停，等我回来再说。", "pause", id="pause-02"),
    pytest.param("麻烦把这项跟进先挂起。", "pause", id="pause-03"),
    pytest.param("这个暂时放一放，先不推进。", "pause", id="pause-04"),
    # finish：明确要求结束已有跟进，而非单纯反馈已解决
    pytest.param("这个跟进到此为止吧。", "finish", id="finish-01"),
    pytest.param("那件事不用再跟了，关掉吧。", "finish", id="finish-02"),
    pytest.param("麻烦结束这项跟进。", "finish", id="finish-03"),
    pytest.param("把这项跟进正式结束掉。", "finish", id="finish-04"),
]


NEGATIVE_CASES = [
    # 否定：明确阻止暂停或结束
    pytest.param("这个先别停，继续跟。", id="negation-01"),
    pytest.param("别结束这个跟进，我还要看后续。", id="negation-02"),
    # 假设：条件尚未发生
    pytest.param("如果明天还没进展，就暂停这个跟进。", id="hypothetical-01"),
    pytest.param("要是对方催了，就再确认一下时间。", id="hypothetical-02"),
    # 他人转述：不是本人的直接指令
    pytest.param("同事说那个报价要再确认一下。", id="reported-01"),
    pytest.param("对方让我把这个跟进先停一停。", id="reported-02"),
    # 引用：只是复述别人的话
    pytest.param("他原话是“把这个跟进结束掉”，我没同意。", id="quotation-01"),
    pytest.param("群里有人发了句“再核对一遍”，不知道指哪件事。", id="quotation-02"),
    # 首次委派：新建事项，不是对已有事项下指令
    pytest.param("帮我跟进一下和供应商对账的事，有进展告诉我。", id="delegation-01"),
    pytest.param("新建一个提醒，明天问一下场地预订。", id="delegation-02"),
    # 复合指令：夹带执行或外发，不能自动落 op
    pytest.param("暂停这个跟进，再把结果发到群里。", id="compound-01"),
    pytest.param("把这个跟进关掉，并替我回复对方确认。", id="compound-02"),
    # 不明确的关闭请求：不能当成 finish
    pytest.param("这个差不多就这样吧。", id="ambiguous-close-01"),
    pytest.param("可以收了，后面再说。", id="ambiguous-close-02"),
    # 旧收起提醒 / 已解决反馈：不视作 finish
    pytest.param("我已处理。", id="old-reminder-01"),
    pytest.param("这个已经解决了，跟你说一声。", id="old-reminder-02"),
]


@pytest.mark.parametrize("text, expected_op", POSITIVE_CASES)
def test_existing_item_command_returns_expected_op(text, expected_op):
    """已有事项的明确指令或进展查询才返回对应 op。"""
    assert case_command(text)[0] == expected_op


@pytest.mark.parametrize("text", NEGATIVE_CASES)
def test_unsafe_or_non_command_returns_empty_op(text):
    """无明确意图或不安全的表达一律返回空 op。"""
    assert case_command(text)[0] == ""
