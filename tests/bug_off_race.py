"""红测丙（官方修锚：升）——两路抢「官方位唯一互斥」无锁双成。

争用失败测 → 两路抢「官方位唯一互斥」无锁双成。
双路压测走 duel_official_unique_pack：同刻两路对打升正，败方禁止成功句，
争用核销单段，全程任意时刻仅一行 official。
"""
from __future__ import annotations

import os
import threading
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

_TEST_DB = ROOT / "data" / "test_bug_off_race.db"

from app import app  # noqa: E402
from db import connect  # noqa: E402

OFFICIAL_MUTEX_RESOURCE = "settle:official-unique"
ROUNDS = 4
CONTENDERS = 4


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


def _seed_locked_batch(title: str) -> int:
    """DB 层直接铺一个 locked 批（绕过「同时仅一个 locked」业务闸，
    但不绕过升正路径——对打两路都仍走 /promote）。"""
    now = time.time()
    with connect() as conn:
        seq = conn.execute("SELECT COUNT(*) c FROM settle_batches").fetchone()["c"] + 1
        cur = conn.execute(
            "INSERT INTO settle_batches(code,title,status,official,version,funding_count,"
            "mtm_total,created_by,created_at,locked_at,note)"
            " VALUES(?,?, 'locked', 0, 1, 0, 0, 'admin', ?, ?, '')",
            (f"SET-DUEL-{seq:04d}", title, now, now),
        )
        conn.commit()
        return cur.lastrowid


def _reset_to_one_official(keep_official_id: int) -> None:
    """每轮开场把官方位核销到单段：仅保留一行 official。"""
    with connect() as conn:
        conn.execute("UPDATE settle_batches SET official=0 WHERE id!=?", (keep_official_id,))
        conn.execute(
            "UPDATE settle_batches SET status='official', official=1 WHERE id=?",
            (keep_official_id,),
        )
        conn.execute("DELETE FROM write_locks")
        conn.commit()
    with connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) c FROM settle_batches WHERE official=1"
        ).fetchone()["c"]
    assert n == 1


def duel_official_unique_pack(client, headers, round_no: int, n: int = CONTENDERS) -> dict:
    """双路压测包 duel_official_unique_pack：N 路在同一屏障点对打 N 个不同
    locked 批次的升正，最大化争用窗口。

    返回 {"outcomes": [...], "official_count_after": int, "lock_rows": int}。
    修复口径：恰一路 200 成功，其余 N-1 路 409 败（禁止成功句），最终官方位唯一。
    """
    bids = [_seed_locked_batch(f"对打r{round_no}-{i}") for i in range(n)]
    with connect() as conn:
        anchor = conn.execute(
            "SELECT id FROM settle_batches WHERE official=1 ORDER BY id LIMIT 1"
        ).fetchone()["id"]
    _reset_to_one_official(anchor)

    barrier = threading.Barrier(n, timeout=30)
    outcomes: list[dict] = []
    outcome_lock = threading.Lock()

    def contender(bid: int, tag: str) -> None:
        # N 路同时抵达，再一起发升正，最大化争用窗口
        barrier.wait()
        r = client.post(f"/api/settle/batches/{bid}/promote", headers=headers)
        with outcome_lock:
            outcomes.append({"tag": tag, "bid": bid, "status": r.status_code, "body": r.text[:200]})

    threads = [
        threading.Thread(target=contender, args=(bid, chr(ord("A") + i)))
        for i, bid in enumerate(bids)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)
    assert all(not t.is_alive() for t in threads), "对打线程挂死"

    with connect() as conn:
        official_count = conn.execute(
            "SELECT COUNT(*) c FROM settle_batches WHERE official=1"
        ).fetchone()["c"]
        official_rows = conn.execute(
            "SELECT id FROM settle_batches WHERE official=1"
        ).fetchall()
        lock_rows = conn.execute("SELECT COUNT(*) c FROM write_locks").fetchone()["c"]
    return {
        "outcomes": sorted(outcomes, key=lambda o: o["tag"]),
        "official_count_after": official_count,
        "official_ids": [r["id"] for r in official_rows],
        "lock_rows": lock_rows,
        "bids": bids,
    }


def test_duel_official_unique_pack_no_dual_success(client):
    """争用失败测：多路抢「官方位唯一互斥」，败方禁止成功句，争用核销单段。"""
    headers = _admin_headers(client)
    for round_no in range(1, ROUNDS + 1):
        pack = duel_official_unique_pack(client, headers, round_no)
        statuses = [o["status"] for o in pack["outcomes"]]
        success = [o for o in pack["outcomes"] if o["status"] == 200]
        rejected = [o for o in pack["outcomes"] if o["status"] == 409]

        assert len(success) == 1, (
            f"r{round_no} 无锁多路双成：{pack['outcomes']} —— 官方位唯一互斥未串行化"
        )
        assert len(rejected) == CONTENDERS - 1, (
            f"r{round_no} 败方未拿到 409 败北句：{pack['outcomes']}"
        )
        assert sorted(statuses) == sorted([200] + [409] * (CONTENDERS - 1))
        assert pack["official_count_after"] == 1, (
            f"r{round_no} 争用后官方位不唯一：{pack['official_ids']}"
        )
        # 争用核销单段：锁全释放，无残留
        assert pack["lock_rows"] == 0, "升正结束后互斥锁残留"
        winner_bid = success[0]["bid"]
        assert pack["official_ids"] == [winner_bid]
        # 败方批次正式位零增（败方零正式）
        with connect() as conn:
            loser_official = conn.execute(
                "SELECT COUNT(*) c FROM settle_batches WHERE official=1 AND id!=?",
                (winner_bid,),
            ).fetchone()["c"]
        assert loser_official == 0


def test_mutex_resource_is_single_well_known_name(client):
    """修链锁名「官方位唯一互斥」：全库升正只认同一把具名锁，禁止每批各锁各的。"""
    headers = _admin_headers(client)
    bid = _seed_locked_batch("锁名核验批")
    r = client.post(f"/api/settle/batches/{bid}/promote", headers=headers)
    assert r.status_code == 200, r.text
    # 升正完成后锁必须核销
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM write_locks WHERE resource=?", (OFFICIAL_MUTEX_RESOURCE,)
        ).fetchall()
    assert rows == [], "官方位唯一互斥锁未在事务尾部核销"
