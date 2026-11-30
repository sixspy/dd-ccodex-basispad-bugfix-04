"""红测甲（官方修锚：升）——结算升正未降旧官方位。

修链锁名「官方位唯一互斥」，甲路径口径：缺降旧则整笔回滚，新官方正式零增。
夹具起笔：「升正后双行 official=1」。
失败测甲 → 新旧两行正式均 official（本文件）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

# 每模块独立临时库，避免与冒烟套件争用同一 sqlite 文件
_TEST_DB = ROOT / "data" / "test_bug_off_unique_red.db"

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
        conn.execute("DROP TRIGGER IF EXISTS fail_promote")
        conn.commit()


def _admin_headers(client) -> dict:
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_locked_batch(client, headers, title: str) -> int:
    """经正式 API 走 draft -> locked，返回锁定批次 id。"""
    r = client.post("/api/settle/batches", headers=headers, json={"title": title})
    assert r.status_code == 200, r.text
    bid = r.json()["id"]
    r = client.post(f"/api/settle/batches/{bid}/lock", headers=headers)
    assert r.status_code == 200, r.text
    return bid


def _official_rows() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM settle_batches WHERE official=1 ORDER BY id"
        ).fetchall()


def test_seed_has_single_official(client):
    """种子基线：任意时刻仅一行 official。"""
    rows = _official_rows()
    assert len(rows) == 1, f"种子即双官方: {[r['code'] for r in rows]}"
    seed = rows[0]
    assert seed["status"] == "official"
    assert seed["code"] == "SET-0001"


def test_promote_must_demote_old_official_dual_rows_red(client):
    """失败测甲：升正后双行 official=1 —— 升正必降旧，官方位唯一。"""
    headers = _admin_headers(client)
    old_rows = _official_rows()
    assert len(old_rows) == 1
    old_id = old_rows[0]["id"]
    new_id = _make_locked_batch(client, headers, "今日封批升正")

    r = client.post(f"/api/settle/batches/{new_id}/promote", headers=headers)
    assert r.status_code == 200, r.text

    rows = _official_rows()
    codes = [r["code"] for r in rows]
    assert len(rows) == 1, (
        f"升正后双行 official=1：新旧官方行号 old=SET id#{old_id} new=SET id#{new_id}，"
        f"现存官方行={codes} —— 结算升正未降旧官方位"
    )
    only = rows[0]
    assert only["id"] == new_id
    assert only["status"] == "official"

    with connect() as conn:
        old = conn.execute(
            "SELECT * FROM settle_batches WHERE id=?", (old_id,)
        ).fetchone()
        new = conn.execute(
            "SELECT * FROM settle_batches WHERE id=?", (new_id,)
        ).fetchone()
    # 旧官方位必须被降零，新官方正式位为 1
    assert old["official"] == 0, "旧官方行 official 未置零"
    assert new["official"] == 1
    # 旧行仍在（修链补记：升正后旧官方行仍在，仅降位不删行）
    assert old is not None


def test_promote_rolls_back_when_demote_missing_or_failing(client):
    """甲路径口径：缺降旧/降旧失败则整笔回滚，新官方正式零增。

    用 SQL 触发器在「升新」落库瞬间注入故障，验证同事务的降旧+升新+审计
    要么全成、要么全不成（故障后旧官方位仍唯一、新批正式零增）。
    """
    headers = _admin_headers(client)
    old_before = _official_rows()[0]
    new_id = _make_locked_batch(client, headers, "回滚验证批")

    with connect() as conn:
        # 触发器：任何把某行升为 official 的 UPDATE 都中止事务
        conn.execute(
            "CREATE TRIGGER fail_promote BEFORE UPDATE OF official ON settle_batches "
            "WHEN NEW.official=1 AND OLD.official=0 "
            "BEGIN SELECT RAISE(ABORT, 'injected promote failure: 官方位互斥'); END"
        )
        conn.commit()

    r = client.post(f"/api/settle/batches/{new_id}/promote", headers=headers)
    assert r.status_code in (409, 500), r.text

    with connect() as conn:
        conn.execute("DROP TRIGGER IF EXISTS fail_promote")
        conn.commit()
        new = conn.execute(
            "SELECT * FROM settle_batches WHERE id=?", (new_id,)
        ).fetchone()
        old = conn.execute(
            "SELECT * FROM settle_batches WHERE id=?", (old_before["id"],)
        ).fetchone()
    # 整笔回滚：新官方正式零增，旧官方位仍唯一保持
    assert new["official"] == 0, "回滚后新批次不得挂官方位"
    assert new["status"] == "locked", "回滚后新批次应停留在 locked"
    assert old["official"] == 1, "回滚不得误伤旧官方位"
    rows = _official_rows()
    assert len(rows) == 1 and rows[0]["id"] == old_before["id"]

    # 故障解除后重试：降旧与升新同票双写落痕，审计两笔可查
    r = client.post(f"/api/settle/batches/{new_id}/promote", headers=headers)
    assert r.status_code == 200, r.text
    with connect() as conn:
        audits = conn.execute(
            "SELECT action, entity_id, detail FROM audit_logs"
            " WHERE entity='settle_batch' AND entity_id=? ORDER BY id",
            (str(new_id),),
        ).fetchall()
        demote_audit = conn.execute(
            "SELECT action, detail FROM audit_logs"
            " WHERE entity='settle_batch' AND action='demote_official'"
        ).fetchall()
    actions = [a["action"] for a in audits]
    assert "promote" in actions
    assert demote_audit, "降旧缺审计落痕：降旧与升新须同票双写"
    assert len(_official_rows()) == 1


def test_second_promote_keeps_invariant_after_repeated_cycles(client):
    """连续两轮升正，任意时刻仅一行 official；败方零正式。"""
    headers = _admin_headers(client)
    first_new = _make_locked_batch(client, headers, "第一轮新批")
    r = client.post(f"/api/settle/batches/{first_new}/promote", headers=headers)
    assert r.status_code == 200, r.text
    assert len(_official_rows()) == 1

    second_new = _make_locked_batch(client, headers, "第二轮新批")
    r = client.post(f"/api/settle/batches/{second_new}/promote", headers=headers)
    assert r.status_code == 200, r.text

    rows = _official_rows()
    assert len(rows) == 1
    assert rows[0]["id"] == second_new
    with connect() as conn:
        total_official = conn.execute(
            "SELECT COUNT(*) c FROM settle_batches WHERE official=1"
        ).fetchone()["c"]
        voided_promotes = conn.execute(
            "SELECT COUNT(*) c FROM settle_batches WHERE status='locked' AND official=1"
        ).fetchone()["c"]
    assert total_official == 1
    assert voided_promotes == 0, "败方（未升正批）零正式"
    assert time.time() > 0  # 保持 time 引用，夹具时间语义
