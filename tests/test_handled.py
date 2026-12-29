"""A1: the owner's "handled" mark is private, reversible and attempt-scoped."""
import pytest

from tests.test_workspace_control import act, item, post, seed, service

BUSINESS = ("title", "source", "attempt", "context", "supplied", "km_issue",
            "accepted", "canReview", "returned", "refs")


def _business(row):
    return {key: row.get(key) for key in BUSINESS}


def test_handled_is_private_reversible_and_attempt_scoped(service):
    s = service
    seed(s)
    db = s.store.connection
    task = s.store.task_by_card_no(1)
    before = {key: _business(item(s, key)) for key in ("T1", "T2", "T3", "T4")}
    assert [item(s, key)["group"] for key in ("T1", "T2", "T3", "T4")] == [1, 1, 0, 3]

    act(s, "T1", "watch", "对账", when="明天下午三点")
    assert item(s, "F1")["linked"] == "T1" and item(s, "F1")["group"] == 1

    act(s, "T1", "handled")
    row = item(s, "T1")
    assert row["group"] == 4 and row["handled"] is True
    assert _business(row) == before["T1"]
    assert s.store.task_by_card_no(1)["state"] == task["state"] == "running"
    assert item(s, "F1")["group"] == 2
    assert item(s, "T1").get("watch") is None
    for key, group in (("T2", 1), ("T3", 0), ("T4", 3)):
        assert item(s, key)["group"] == group and not item(s, key).get("handled")
    assert item(s, "T3")["missing"] is True
    assert not db.execute("SELECT 1 FROM outbox").fetchone()
    assert len(s.store.tasks()) == 4

    act(s, "T1", "reopen")
    assert item(s, "T1")["group"] == 1 and not item(s, "T1").get("handled")
    assert item(s, "F1")["group"] == 2 and item(s, "T1").get("watch") is None

    version = item(s, "T2")["version"]
    first = post(s, "handled", key="T2", version=version, request="d" * 32)
    handled = item(s, "T2")
    assert handled["group"] == 4 and handled["handled"] is True
    assert _business(handled) == before["T2"]
    assert post(s, "handled", key="T2", version=version, request="d" * 32) == first
    assert item(s, "T2")["version"] == handled["version"]
    with pytest.raises(ValueError):
        post(s, "handled", key="T2", version=version, request="e" * 32)

    assert item(s, "T1")["group"] == 1
    act(s, "T1", "handled")
    assert item(s, "T1")["group"] == 4 and item(s, "T2")["group"] == 4
    db.execute("UPDATE tasks SET attempts=5 WHERE id=?", (task["id"],))
    row = item(s, "T1")
    # 新一轮没有上一轮的人工接手记录，需要重新核实。
    assert row["group"] == 0 and not row.get("handled")
    assert item(s, "T2")["group"] == 4

    with pytest.raises(ValueError):
        act(s, "T4", "handled")
    assert item(s, "T4")["group"] == 3 and not item(s, "T4").get("handled")
    assert _business(item(s, "T3")) == before["T3"]
    assert not db.execute("SELECT 1 FROM outbox").fetchone()


def test_handled_is_not_delivery_and_survives_private_edits(service):
    s = service
    seed(s)
    db = s.store.connection
    assert act(s, "T3", text="我已处理。")["proposal"] == "handled"
    assert not item(s, "T3")["handled"]
    assert act(s, "T3", text="备注：已处理")["proposal"] == "note"
    act(s, "T3", "handled")
    act(s, "T3", "alias", "已核实")
    act(s, "T3", "note", "已经人工补交")
    db.execute("UPDATE groups SET access_ok=0")
    row = item(s, "T3")
    assert row["handled"] and row["missing"] and not row["accepted"] and not row["binding"]
    assert act(s, "T3", text="恢复跟进")["proposal"] == "reopen"
    with pytest.raises(ValueError):
        act(s, "T3", "watch", "继续", when="明天上午十点")
    assert not db.execute("SELECT 1 FROM outbox").fetchone()
    assert not db.execute("SELECT 1 FROM desk_km").fetchone()
    act(s, "T3", "reopen")
    assert item(s, "T3")["group"] == 0
    assert not db.execute("SELECT 1 FROM desk_handled").fetchone()
