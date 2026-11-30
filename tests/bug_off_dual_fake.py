"""红测乙（官方修锚：升）——双官方假绿：结算页把双官方当成单官方齐套。

失败测乙 → 结算页把双官方当成单官方齐套假绿。
假绿跨服务落点：总览（dashboard）、费率服务（funding 冲突闸）、历史/审计只读侧、
结算封批页数据契约。禁止单点补丁救齐。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

_TEST_DB = ROOT / "data" / "test_bug_off_dual_fake.db"

from app import app  # noqa: E402
from db import connect  # noqa: E402


def _reset_db() -> None:
    if _TEST_DB.exists():
        _TEST_DB.unlink()
    dbmod.init_db()


@pytest.fixture()
def client(monkeypatch):
    # 夹具内按模块独立设库，避免多测试文件同进程共用 DB_PATH 全局互相污染
    monkeypatch.setattr(dbmod, "DB_PATH", _TEST_DB)
    _reset_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    with connect() as conn:
        conn.execute("DELETE FROM write_locks")
        conn.commit()


def _admin_headers(client) -> dict:
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _force_dual_official(client, headers) -> tuple[int, int]:
    """复现双官方并存：造一个 locked 新批，然后直接复刻线上缺陷写法，
    制造「升正后双行 official=1」的脏状态（不经过修复后的服务路径）。
    返回 (旧官方行号, 新官方行号)。
    """
    r = client.post("/api/settle/batches", headers=headers, json={"title": "假绿复现批"})
    assert r.status_code == 200, r.text
    new_id = r.json()["id"]
    r = client.post(f"/api/settle/batches/{new_id}/lock", headers=headers)
    assert r.status_code == 200, r.text
    with connect() as conn:
        old = conn.execute(
            "SELECT id FROM settle_batches WHERE official=1 ORDER BY id"
        ).fetchall()
        assert len(old) == 1
        old_id = old[0]["id"]
        # 埋雷写法复刻：只升新、不降旧
        conn.execute(
            "UPDATE settle_batches SET status='official', official=1, version=version+1"
            " WHERE id=?",
            (new_id,),
        )
        conn.commit()
        dual = conn.execute(
            "SELECT COUNT(*) c FROM settle_batches WHERE official=1"
        ).fetchone()["c"]
    assert dual == 2, "夹具须先复现升正后双行 official=1"
    return old_id, new_id


def test_dashboard_must_not_mask_dual_official(client):
    """总览页不得把双 official 统计成单官方齐套。"""
    headers = _admin_headers(client)
    _force_dual_official(client, headers)
    r = client.get("/api/dashboard/summary", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["official_settle_batches"] == 2, (
        "假绿：双 official 被总览当成单官方齐套 —— 计数必须如实反映双官方"
    )
    # 同时给出显式互斥违例标记，供总览页亮红而不是静默绿
    assert body.get("official_violation") is True
    assert body.get("official_unique_expected") == 1


def test_funding_gate_rejects_dual_official(client):
    """费率服务：双官方状态下正式计提不得返回假绿冲突提示，必须显式拦截。"""
    headers = _admin_headers(client)
    _force_dual_official(client, headers)
    # 找一个 draft 快照做计提
    with connect() as conn:
        snap = conn.execute(
            "SELECT id FROM funding_snapshots WHERE status='draft' ORDER BY id LIMIT 1"
        ).fetchone()
    if snap is None:
        pytest.skip("夹具无 draft 资金快照")
    r = client.post(f"/api/funding/snapshots/{snap['id']}/accrue", headers=headers)
    assert r.status_code == 409, (
        f"假绿：双官方并存时费率计提未被互斥闸拦截（{r.status_code}）"
    )
    assert "官方" in r.json()["detail"]


def test_settle_listing_exposes_every_official_row(client):
    """结算封批页数据契约：双官方两行如实带出，且互斥元信息端点显式亮违例，
    不得只齐套展示一枚官方徽章当假绿。"""
    headers = _admin_headers(client)
    old_id, new_id = _force_dual_official(client, headers)
    r = client.get("/api/settle/batches", headers=headers)
    assert r.status_code == 200, r.text
    rows = r.json()
    assert isinstance(rows, list)
    official_rows = [b for b in rows if b["official"] == 1]
    assert len(official_rows) == 2, (
        f"假绿：结算封批页只齐套展示单官方，实际双官方行号=#{old_id},#{new_id}"
    )
    codes = sorted(b["code"] for b in official_rows)
    assert codes == sorted(b["code"] for b in rows if b["id"] in (old_id, new_id))

    # 互斥元信息端点（修复前 404 -> 红）：双官方必须显式亮违例，禁止假绿
    r = client.get("/api/settle/official_integrity", headers=headers)
    assert r.status_code == 200, r.text
    integrity = r.json()
    assert integrity["official_unique_expected"] == 1
    assert integrity["official_violation"] is True
    assert integrity["official_count"] == 2
    assert sorted(integrity["official_row_ids"]) == sorted([old_id, new_id])


def test_history_and_audit_reflect_real_states(client):
    """历史/审计只读侧：时间线如实呈现两个 official 状态批次并带 official 列，不做粉饰。"""
    headers = _admin_headers(client)
    old_id, new_id = _force_dual_official(client, headers)
    r = client.get("/api/history/timeline", headers=headers)
    assert r.status_code == 200, r.text
    settle_events = [e for e in r.json() if e["kind"] == "settle"]
    official_events = [e for e in settle_events if e["status"] == "official"]
    assert len(official_events) >= 2, "时间线不得把双官方批次合并粉饰为单官方"
    # 修复后 settle 事件须带 official 字段（修复前无该列 -> 红），让时间线可区分官方位真伪
    assert all("official" in e for e in settle_events), "时间线 settle 事件缺 official 字段"
    assert sum(1 for e in settle_events if e["official"] == 1) == 2

    r = client.get("/api/audit?limit=200", headers=headers)
    assert r.status_code == 200, r.text
    assert isinstance(r.json(), list)


def test_promote_path_heals_dual_state_back_to_unique(client):
    """修复后的升正路径在脏状态上再跑一轮，必须收敛回唯一官方，不允许继续假绿。"""
    headers = _admin_headers(client)
    old_id, dual_new = _force_dual_official(client, headers)
    # DB 层铺一个 locked 批再走正式升正（绕开「单锁定批」业务闸，不绕升正路径）
    now = time.time()
    with connect() as conn:
        seq = conn.execute("SELECT COUNT(*) c FROM settle_batches").fetchone()["c"] + 1
        cur = conn.execute(
            "INSERT INTO settle_batches(code,title,status,official,version,funding_count,"
            "mtm_total,created_by,created_at,locked_at,note)"
            " VALUES(?, '收敛批', 'locked', 0, 1, 0, 0, 'admin', ?, ?, '')",
            (f"SET-HEAL-{seq:04d}", now, now),
        )
        heal_id = cur.lastrowid
        conn.commit()
    r = client.post(f"/api/settle/batches/{heal_id}/promote", headers=headers)
    assert r.status_code == 200, r.text
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, code, official FROM settle_batches WHERE official=1"
        ).fetchall()
    assert len(rows) == 1, f"升正未收敛回唯一官方：{[dict(x) for x in rows]}"
    assert rows[0]["id"] == heal_id
