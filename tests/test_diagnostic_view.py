"""Local workbench optional read-only verification UI contract.

No network, service startup, accounts, real identities or business data.
"""

import json
import shutil
import subprocess

from bridge import case_view

UI_STUB = """
globalThis.state={cases:{items:[],intent:'',diagnostics:%s}};
globalThis.b=(t,a)=>`<button data-a="${a}">${t}</button>`;
globalThis.esc=v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
"""


def run_node(script, tmp_path, name="diag.js", execute=False):
    node = shutil.which("node")
    assert node, "需要 Node 检查工作台脚本"
    path = tmp_path / name
    path.write_text(script)
    check = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    if not execute:
        return path
    result = subprocess.run([node, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def render(body, tmp_path, diagnostics="[]", name="render.js"):
    return run_node(
        case_view.JS + UI_STUB % diagnostics + "\nconsole.log(" + body + ");\n",
        tmp_path,
        name,
        execute=True,
    )


def test_workbench_javascript_parses(tmp_path):
    run_node(case_view.JS, tmp_path, "case_view.js")


def test_optional_profile_is_empty_by_default_and_lists_registered_sources(tmp_path):
    out = render(
        "caseReadForm('read')",
        tmp_path,
        json.dumps(
            [
                {"key": "shop-a", "label": "总部站点", "tools": "Shopify 订单、Meta 购买"},
                {"key": "pixel-b", "label": "Pixel 只读", "tools": ""},
            ],
            ensure_ascii=False,
        ),
    )
    assert out.count('id="readProfile"') == 1
    assert '<option value="">不启用（默认）</option>' in out
    assert "总部站点" in out and "Shopify 订单、Meta 购买" in out
    assert "Pixel 只读" in out
    assert "固定授权业务日" in out
    assert "Shopify 订单总数" in out and "Meta 广告归因购买" in out and "Pixel 统计" in out
    assert 'id="readConsent"' in out and 'id="readRecheck"' in out
    assert '<option value="0">' in out and '<option value="60">' in out
    assert "不重授" in out and "只读证据不能证明业务已恢复" in out
    assert "selected" not in out


def test_no_registered_profile_explains_how_to_register_and_keeps_original_mode(tmp_path):
    out = render("caseReadForm('read')", tmp_path)
    assert "暂无可用的只读来源" in out
    assert "请检查接收及执行权限、站点登记和业务日" in out
    assert "继续原模式" in out
    assert 'id="readProfile"' not in out


def test_start_without_profile_sends_no_authorization_and_requires_consent(tmp_path):
    script = (
        case_view.JS
        + """
globalThis.document={hidden:false};
globalThis.state={cases:{items:[],intent:'',diagnostics:[{key:'shop-a',label:'总部站点',tools:''}]}};
let fields={};
globalThis.$=s=>fields[s]||null;
let calls=[],toasts=[];
globalThis.api=async(action,body)=>{calls.push({action,body});return {message:'已开始'}};
globalThis.refresh=async()=>{};
globalThis.hide=()=>{globalThis.popup=null};
globalThis.toast=m=>toasts.push(m);
globalThis.b=(t,a)=>`<button data-a="${a}">${t}</button>`;
globalThis.esc=String;
const setFields=v=>{fields=v;globalThis.popup={key:'k1',ref:'r1',words:'跟进'}};
(async()=>{
 setFields({'#caseMode':{value:'auto'},'#autoConsent':{checked:true},'#goal':{value:'跟进广告异常'},
  '#keyword':{value:''},'#readProfile':{value:''},'#readConsent':{checked:false},'#readRecheck':{value:'60'}});
 await caseRun('start');
 setFields({'#caseMode':{value:'auto'},'#autoConsent':{checked:true},'#goal':{value:'跟进广告异常'},
  '#keyword':{value:''},'#readProfile':{value:'shop-a'},'#readConsent':{checked:false},'#readRecheck':{value:'60'}});
 await caseRun('start');
 setFields({'#caseMode':{value:'auto'},'#autoConsent':{checked:true},'#goal':{value:'跟进广告异常'},
  '#keyword':{value:''},'#readProfile':{value:'shop-a'},'#readConsent':{checked:true},'#readRecheck':{value:'60'}});
 await caseRun('start');
 setFields({'#caseMode':{value:'watch'},'#autoConsent':{checked:false},'#goal':{value:'跟进广告异常'},
  '#keyword':{value:''},'#readProfile':{value:'shop-a'},'#readConsent':{checked:true},'#readRecheck':{value:'60'}});
 await caseRun('start');
 console.log(JSON.stringify({calls,toasts}));
})().catch(e=>{console.error(e.stack);process.exit(1)});
"""
    )
    out = json.loads(run_node(script, tmp_path, "start.js", execute=True))
    assert len(out["calls"]) == 3
    first, second, third = (call["body"] for call in out["calls"])
    assert first["op"] == "start" and first["autoConsent"] == "yes"
    assert not {"readProfile", "readConsent", "recheck"} & set(first)
    assert second["readProfile"] == "shop-a"
    assert second["readConsent"] == "yes" and second["recheck"] == "60"
    assert third["autoConsent"] == ""
    assert not {"readProfile", "readConsent", "recheck"} & set(third)
    assert any("勾选同意后台只读核查" in text for text in out["toasts"])


def test_diagnose_and_revoke_use_native_case_call_with_stamp_and_consent(tmp_path):
    script = (
        case_view.JS
        + """
globalThis.document={hidden:false};
globalThis.state={cases:{items:[],intent:'',diagnostics:[]}};
let fields={};
globalThis.$=s=>fields[s]||null;
let calls=[],toasts=[];
globalThis.api=async(action,body)=>{calls.push({action,body});return {message:'已处理'}};
globalThis.refresh=async()=>{};
globalThis.hide=()=>{globalThis.popup=null};
globalThis.toast=m=>toasts.push(m);
globalThis.b=(t,a)=>`<button data-a="${a}">${t}</button>`;
globalThis.esc=String;
(async()=>{
 fields={'#diagProfile':{value:'shop-a'},'#diagConsent':{checked:true},'#diagRecheck':{value:'60'}};
 globalThis.popup={op:'case',stamp:{id:'c1',revision:'3'},next:'diagnose',
  i:{id:'c1',mode:'auto',state:'active',title:'核对广告异常',diagnostic:{active:false}}};
 await caseRun('apply');
 globalThis.popup={op:'case',stamp:{id:'c1',revision:'3'},next:'revoke',
  i:{id:'c1',mode:'auto',state:'active',title:'核对广告异常',diagnostic:{active:true}}};
 fields={};
 await caseRun('apply');
 console.log(JSON.stringify({calls,toasts}));
})().catch(e=>{console.error(e.stack);process.exit(1)});
"""
    )
    out = json.loads(run_node(script, tmp_path, "apply.js", execute=True))
    first, second = (call["body"] for call in out["calls"])
    assert first == {
        "op": "diagnose",
        "id": "c1",
        "revision": "3",
        "confirm": "yes",
        "readProfile": "shop-a",
        "readConsent": "yes",
        "recheck": "60",
    }
    assert second == {"op": "revokeRead", "id": "c1", "revision": "3", "confirm": "yes"}


def test_diagnostic_block_shows_evidence_and_separate_authorize_or_revoke(tmp_path):
    active = {
        "label": "总部站点",
        "next": "明天 10:00 复查",
        "evidence": "2026-01-02 10:00 订单 3，购买 1，Pixel 2",
        "active": True,
    }
    expired = {**active, "active": False}
    script = (
        case_view.JS
        + UI_STUB % "[]"
        + """
const item=d=>caseDiagBlock({mode:'auto',id:'c1',title:'核对广告异常',diagnostic:d},true);
console.log(JSON.stringify([item(%s),item(%s),item(null),caseDiagBlock({mode:'watch'},true)]));
"""
        % (
            json.dumps(active, ensure_ascii=False),
            json.dumps(expired, ensure_ascii=False),
        )
    )
    rendered = json.loads(run_node(script, tmp_path, "block.js", execute=True))
    running, stopped, missing, watch = rendered
    assert "进行中" in running and "订单 3" in running
    assert "case:revoke" in running and "撤销只读核查" in running
    assert "已到期，重新授权只读核查" in stopped and "case:diagnose" in stopped
    assert "授权后台只读核查" in missing
    assert watch == ""


def test_ui_keeps_unique_ids_and_wires_diagnose_and_revoke_actions(tmp_path):
    js = case_view.JS
    assert "caseReadForm('read')" in js and "caseBindRead('read')" in js
    assert "caseReadForm('diag')" in js and "caseBindRead('diag')" in js
    assert "case:diagnose" in js and "case:revoke" in js
    assert "caseCall('diagnose',{...prev.stamp,confirm:'yes',...read})" in js
    assert "caseCall('revokeRead',{...prev.stamp,confirm:'yes'})" in js
    assert "已有核查请求发出，无法撤回" in js
    assert "自动拟答" in js and "最多 3 次" in js
    form = render("caseReadForm('diag')", tmp_path, "[]", "form.js")
    assert form.count('id="diagProfile"') <= 1
    assert 'id="readProfile"' not in form


def test_exhausted_case_only_offers_revocation(tmp_path):
    output = render(
        """JSON.stringify([true,false].map(active=>caseDiagBlock({mode:'auto',atLimit:true,
        diagnostic:{active,label:'SiteA',evidence:'核查记录',next:'不再安排'}},true)))""",
        tmp_path,
    )
    assert "已达轮次上限" in output and "核查记录" in output and "case:revoke" in output
    assert "case:diagnose" not in output and "进行中" not in output
