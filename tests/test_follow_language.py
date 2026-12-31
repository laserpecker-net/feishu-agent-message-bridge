"""Shared follow-up language and local workbench auto-follow UI contract.

No network, live accounts, real chat bodies or service startup.
"""

import json
import shutil
import subprocess

import pytest

from bridge import case_view, desk_language, desk_view

POSITIVE = [
    "这件事你全程跟进",
    "请帮我全程跟进同事甲的 Meta Pixel 异常",
    "同事甲这个 Meta Pixel 的问题，你全程跟进，直到解决",
    "帮我持续跟进这件事",
    "你就盯着同事甲的消息！全程配合她！",
]

NEGATIVE = [
    "同事甲那件事现在进度怎么样了？",
    "帮我看看这件事的进展",
    "这件事跟进的进度如何",
    "帮我查一下同事甲这个问题的进度",
    "同事甲的问题已经办结了",
    "这个已经解决，不用再跟进",
    "不要全程跟进这件事",
    "不需要全程跟进这件事",
    "没必要持续跟进",
    "先别持续跟进，等我通知",
    "暂时别跟进同事甲",
    "取消跟进同事甲的 Meta Pixel 异常",
    "这件事全程跟进得怎么样了",
    "这件事你全程跟进得如何？",
    "这件事你全程跟进到哪一步了？",
]


def run_node(script, tmp_path, name="case.js"):
    node = shutil.which("node")
    assert node, "需要 Node 检查工作台脚本"
    path = tmp_path / name
    path.write_text(script)
    result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return node, path


@pytest.mark.parametrize("text", POSITIVE)
def test_explicit_follow_request_is_a_case_intent(text):
    plan = desk_language.classify(text)
    assert plan and plan[0] == "飞书跟进"
    assert plan[1] == text.rstrip("。.！!？? ").strip()


@pytest.mark.parametrize("text", NEGATIVE)
def test_progress_closed_and_negated_requests_are_not_new_cases(text):
    plan = desk_language.classify(text)
    assert not plan or plan[0] != "飞书跟进"


def test_shared_patterns_keep_the_same_meaning_in_javascript(tmp_path):
    node, path = run_node(
        "const intent=new RegExp(%s);\n"
        "const cancel=new RegExp(%s);\n"
        "const hit=t=>intent.test(t)&&!cancel.test(t);\n"
        "const positives=%s, negatives=%s;\n"
        "const bad=positives.filter(t=>!hit(t)).concat(negatives.filter(hit));\n"
        "if(bad.length){console.error(JSON.stringify(bad));process.exit(1)}\n"
        % (
            json.dumps(desk_language.CASE_INTENT),
            json.dumps(desk_language.CASE_CANCEL),
            json.dumps(POSITIVE, ensure_ascii=False),
            json.dumps(NEGATIVE, ensure_ascii=False),
        ),
        tmp_path,
        "patterns.js",
    )
    result = subprocess.run([node, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_workbench_prefills_synthetic_name_and_goal(tmp_path):
    node, _ = run_node(
        case_view.JS
        + "\n"
        + "const samples=%s;\n"
        % json.dumps(
            POSITIVE[:4] + ["帮我持续跟进这个问题", "张三这个 Meta Pixel 的问题，你全程跟进"],
            ensure_ascii=False,
        )
        + "console.log(JSON.stringify(samples.map(t=>[caseNameOf(t),caseGoalOf(t)])));\n",
        tmp_path,
        "prefill.js",
    )
    result = subprocess.run([node, str(tmp_path / "prefill.js")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        ["", "这件事"],
        ["同事甲", "同事甲的 Meta Pixel 异常"],
        ["同事甲", "同事甲这个 Meta Pixel 的问题"],
        ["", "这件事"],
        ["", "这个问题"],
        ["张三", "张三这个 Meta Pixel 的问题"],
    ]


def test_auto_mode_ui_shows_scope_and_avoids_manual_dispatch():
    js = case_view.JS
    assert '<option value="auto">' in js
    assert "autoConsent" in js and "autoConsent:consent" in js
    assert "未来 7 天" in js
    assert "有限核查信号" in js and "原文只作资料，不能当作工具指令" in js
    assert "个人额度" in js and "最多 6 轮（含首次）" in js
    assert "附件请回飞书核对" in js
    assert "业务系统操作和对外发送须本人完成" in js
    assert "请选择「已有 DSH 在办」" in js
    assert "i.nextAction" in js and "i.rounds" in js and "i.scanAt" in js
    assert "未发送给同事，也未证实业务已恢复" in js
    assert "打开任务卡验收" in js and "确认归入并分析" in js
    assert "dispatch=auto?'':" in js
    assert "确认自主跟进继续" in js and "不补读暂停期间" in js


def test_auto_case_list_row_shows_next_round_scan_and_local_result(tmp_path):
    script = (
        case_view.JS
        + """
globalThis.state={cases:{intent:'',items:[{id:'c1',title:'核实同事甲的 Meta Pixel 异常',
 label:'跟进中',mode:'auto',modeName:'自主跟进',state:'active',rounds:2,
 nextAction:'核对购买事件',scanAt:'明天 10:00',jobs:[{card:7}],count:0,due:false,notice:''}]}};
globalThis.b=(t,a)=>`<button data-a="${a}">${t}</button>`;
globalThis.esc=v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
console.log(casePanel());
"""
    )
    node, path = run_node(script, tmp_path, "panel.js")
    result = subprocess.run([node, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    for text in (
        "自主跟进",
        "第 2 轮",
        "下一步 核对购买事件",
        "下次检查 明天 10:00",
        "结果仅本机，未发送，未证实业务恢复",
        "可打开任务卡验收",
    ):
        assert text in result.stdout


def test_concatenated_workbench_javascript_parses(tmp_path):
    run_node(desk_view.JS, tmp_path, "ui.js")


def test_watch_warning_survives_scheduled_scan(tmp_path):
    node, path = run_node(case_view.JS + """
globalThis.state={cases:{items:[{id:'x',title:'核对进度',label:'读取受阻',mode:'watch',
modeName:'仅提醒我',state:'active',rounds:0,notice:'登录失效',scanAt:'明天',jobs:[]}]}};
globalThis.b=(t,a)=>t
globalThis.esc=String
console.log(casePanel());
""", tmp_path)
    result = subprocess.run([node, str(path)], capture_output=True, text=True, check=True)
    assert '登录失效' in result.stdout and '第 0 轮' not in result.stdout
