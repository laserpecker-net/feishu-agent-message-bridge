"""User model choices are per-role, private and limited to a verified channel."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bridge import desk_models as models, personal, workbench
from tests.test_onboarding import service, change

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
OFFICIAL = "deepseek-official"


def choose(s, pair, **opts):
    opts.setdefault("version", models.describe(s)["version"])
    return change(s, "models", pair, **opts)


def test_model_change_roles_reset_and_permissions(service, tmp_path):
    s = service
    with patch.object(models, "default_profile", return_value=(OFFICIAL, FLASH)), \
            patch.object(workbench, "extra_patch_args", return_value=[]):
        original = personal.settings(s)
        assert models.describe(s)["editable"]
        old = models.describe(s)["version"]
        assert choose(s, "auto,"+PRO)["saved"]
        assert personal.settings(s)["permissions"] == original["permissions"]
        assert models.selected(s.home, "replier", None) is None
        chosen = models.selected(s.home, "worker", "dsh")
        assert chosen == (OFFICIAL, PRO)
        path = tmp_path/"run.yaml"
        workbench.write_overlay(path, "stored", "worker", model=chosen)
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.read_text() == (workbench.overlay_text("stored", "worker")
            + "- id: agent-default-model\n  config:\n    provider: deepseek-official\n    model: deepseek-v4-pro\n")
        with pytest.raises(ValueError):
            choose(s, "auto,auto", version=old)
        choose(s, FLASH+",auto")
        assert models.selected(s.home, "replier", "dsh") == (OFFICIAL, FLASH)
        assert models.selected(s.home, "worker", None) is None
        choose(s, "auto,auto")
        assert "models" not in personal.config(s.home)[personal.KEY]
        assert personal.settings(s)["modelChoices"] == dict.fromkeys(models.ROLES,"auto")


def test_invalid_or_managed_model_rejected_and_corrupt_setting_recoverable(service):
    s = service
    with patch.object(models, "default_profile", return_value=(OFFICIAL, FLASH)) as profile, \
            patch.object(workbench, "extra_patch_args", return_value=[]) as extra:
        for value in ["auto", "auto,custom", "auto,auto,auto", PRO+",auto\n--patch"]:
            with pytest.raises(ValueError):
                choose(s, value)
        with pytest.raises(ValueError):
            choose(s, PRO+",auto", confirm="")
        old = models.describe(s)["version"]
        profile.return_value = ("deepseek-account", FLASH)
        with pytest.raises(ValueError):
            choose(s, PRO+",auto", version=old)
        choose(s, PRO+",auto")
        extra.return_value = ["--patch", "admin-only"]
        assert not models.describe(s)["editable"]
        with pytest.raises(ValueError):
            choose(s, "auto,"+FLASH)
        with pytest.raises(ValueError):
            models.selected(s.home, "replier", None)
        extra.return_value = []
        profile.return_value = None
        assert models.describe(s)["stale"]
        with pytest.raises(ValueError):
            models.selected(s.home, "replier", None)
        cfg = personal.config(s.home)
        cfg[personal.KEY]["models"]["replier"] = ["invalid"]
        (s.home/"config.json").write_text(json.dumps(cfg))
        assert personal.settings(s)["modelChoices"] is None and models.describe(s)["stale"]
        choose(s, "auto,auto")
        assert models.selected(s.home, "replier", None) is None
        cfg[personal.KEY]["owner"] = "changed"
        (s.home/"config.json").write_text(json.dumps(cfg))
        with pytest.raises(ValueError):
            models.describe(s)


def test_only_known_profile_fields_read_and_safe_overlay(tmp_path):
    data = "- id: agent-default-model\n  config:\n    provider: deepseek-official\n    model: deepseek-flash\n"
    out = SimpleNamespace(stdout=data+"- id: unrelated\n    value: private\n", returncode=0)
    with patch.object(models.subprocess, "run", return_value=out):
        assert models.default_profile("test") == (OFFICIAL,FLASH)
        for invalid in [data+data,data.replace(OFFICIAL,"custom"),data+"    extra: private\n",""]:
            out.stdout = invalid
            assert models.default_profile("test") is None
    with pytest.raises(ValueError):
        workbench.write_overlay(tmp_path/"run", "stored", model=("custom", PRO))
    assert not (tmp_path/"run").exists()


def test_private_gateway_both_roles_and_scrubbed_evidence(service, tmp_path):
    s = service
    value = dict(provider="team-text", url="https://gateway.example.org/v1",
                 reference="TEAM_TEXT_API_KEY", models=["compact-01","advanced-02"], default="compact-01")
    data = tmp_path/"channel.json"
    data.write_text(json.dumps(value))
    data.chmod(0o644)
    with pytest.raises(ValueError):
        models.read_channel(data)
    data.chmod(0o600)
    cfg = dict(personal.config(s.home), assistant_channel=models.read_channel(data))
    path = s.home/"config.json"
    path.write_text(json.dumps(cfg))
    with patch.object(models, "default_profile", side_effect=AssertionError):
        info = models.describe(s)
        assert info["gateway"] and info["editable"] and list(info["models"]) == value["models"]
        assert value["url"] not in str(info) and value["reference"] not in str(info)
        assert personal.settings(s)["modelEvidence"] == {}
        with pytest.raises(ValueError):
            choose(s, "auto," + PRO)
        choose(s, "auto,advanced-02")
        for role,expected in zip(models.ROLES,value["models"]):
            choice = models.selected(s.home,role,None)
            assert choice.model == expected and choice.provider == value["provider"]
            overlay = tmp_path/(role+".yaml")
            workbench.write_overlay(overlay,"stored",role,model=choice)
            assert value["url"] in overlay.read_text() and expected in overlay.read_text()
            models.record_call(s.home,role,choice,role=="worker")
        outcome = personal.settings(s)["modelEvidence"]
        assert "未成功" in outcome["replier"] and "已返回" in outcome["worker"]
        choose(s, "auto,auto")
        assert "worker" not in personal.settings(s)["modelEvidence"]
        for bad in [dict(url="http://example.org"),dict(reference="OTHER_KEY"),dict(key="private"),
                    dict(models=["x\nother"]),dict(default="unknown")]:
            path.write_text(json.dumps(dict(cfg,assistant_channel=dict(value,**bad))))
            assert personal.settings(s)["gatewayFault"]
            with pytest.raises(ValueError):
                models.selected(s.home,"worker",None)



def test_missing_installed_profile_does_not_use_headless_default(tmp_path):
    (tmp_path/"installation.json").write_text("{}")
    with pytest.raises(ValueError,match="已停止"):
        models.selected(tmp_path,"worker",None)
