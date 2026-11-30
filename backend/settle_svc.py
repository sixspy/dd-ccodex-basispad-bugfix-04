"""结算封批。"""
from __future__ import annotations

import sqlite3
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from locks import OFFICIAL_UNIQUE_RESOURCE, acquire_lock, release_lock
from policies import assert_writable_role, settle_batch_code, unrealized_pnl

router = APIRouter(prefix="/api/settle", tags=["settle"])

# 进程内「官方位唯一互斥」临界区锁：非阻塞获取，抢不到即 409 败北，保证对打确定性。
# 跨进程/多 worker 的互斥由 DB 层 BEGIN IMMEDIATE + write_locks 具名锁兜底。
_PROMOTE_MUTEX = threading.Lock()


class BatchBody(BaseModel):
    title: str
    note: str = ""


@router.get("/batches")
def list_batches(status: str | None = None, user=Depends(current_user)):
    sql = "SELECT * FROM settle_batches"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


@router.get("/batches/{bid}")
def get_batch(bid: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM settle_batches WHERE id=?", (bid,)).fetchone()
        if not row:
            raise HTTPException(404, "批次不存在")
        items = [dict(r) for r in conn.execute("SELECT * FROM settle_items WHERE batch_id=?", (bid,)).fetchall()]
        return {**dict(row), "items": items}


@router.post("/batches")
def create_batch(body: BatchBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    with connect() as conn:
        n = conn.execute("SELECT COUNT(*) c FROM settle_batches").fetchone()["c"] + 1
        code = settle_batch_code(n)
        now = time.time()
        cur = conn.execute(
            "INSERT INTO settle_batches(code,title,status,official,version,funding_count,mtm_total,created_by,created_at,locked_at,note)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (code, body.title, "draft", 0, 1, 0, 0, user["username"], now, None, body.note),
        )
        bid = cur.lastrowid
        # 预览条目
        funding_count = 0
        mtm_total = 0.0
        for p in conn.execute("SELECT * FROM positions").fetchall():
            mark = conn.execute(
                "SELECT mark FROM mark_prices WHERE instrument_id=?", (p["instrument_id"],)
            ).fetchone()
            m = mark["mark"] if mark else p["avg_entry"]
            upnl = unrealized_pnl(p["qty"], p["avg_entry"], m)
            fund = conn.execute(
                "SELECT COALESCE(SUM(payment),0) s FROM funding_ledgers WHERE sleeve_id=? AND instrument_id=? AND status='accrued'",
                (p["sleeve_id"], p["instrument_id"]),
            ).fetchone()["s"]
            if fund:
                funding_count += 1
            mtm_total += upnl
            conn.execute(
                "INSERT INTO settle_items(batch_id,sleeve_id,instrument_id,funding_payment,mtm_pnl,note)"
                " VALUES(?,?,?,?,?,?)",
                (bid, p["sleeve_id"], p["instrument_id"], fund, upnl, ""),
            )
        conn.execute(
            "UPDATE settle_batches SET funding_count=?, mtm_total=? WHERE id=?",
            (funding_count, mtm_total, bid),
        )
        audit(conn, user["username"], "create", "settle_batch", bid, code)
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM settle_batches WHERE id=?", (bid,)).fetchone())


@router.post("/batches/{bid}/lock")
def lock_batch(bid: int, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    resource = f"settle:{bid}"
    with connect() as conn:
        acquire_lock(conn, resource, user["username"], "lock")
        try:
            row = conn.execute("SELECT * FROM settle_batches WHERE id=?", (bid,)).fetchone()
            if not row:
                raise HTTPException(404, "批次不存在")
            if row["status"] != "draft":
                raise HTTPException(409, "仅 draft 可锁定")
            other = conn.execute(
                "SELECT 1 FROM settle_batches WHERE status='locked' AND id!=?", (bid,)
            ).fetchone()
            if other:
                raise HTTPException(409, "已有其它锁定批次")
            now = time.time()
            conn.execute(
                "UPDATE settle_batches SET status='locked', locked_at=? WHERE id=?",
                (now, bid),
            )
            audit(conn, user["username"], "lock", "settle_batch", bid, row["code"])
            conn.commit()
            return {"ok": True, "status": "locked"}
        finally:
            release_lock(conn, resource, user["username"])
            conn.commit()


@router.get("/official_integrity")
def official_integrity(user=Depends(current_user)):
    """官方位唯一互斥元信息：如实暴露当前 official 行数与违例态，禁止假绿。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, code FROM settle_batches WHERE official=1 ORDER BY id"
        ).fetchall()
        count = len(rows)
        return {
            "official_unique_expected": 1,
            "official_count": count,
            "official_violation": count != 1,
            "official_row_ids": [r["id"] for r in rows],
            "official_codes": [r["code"] for r in rows],
        }


@router.post("/batches/{bid}/promote")
def promote_batch(bid: int, user=Depends(require_roles("admin"))):
    """正式升正（甲路径）：全局「官方位唯一互斥」临界区内，同事务先降旧官方位、
    再升新官方位，降旧与升新同票双写并各落审计；任一步失败整笔回滚，新官方正式零增。

    互斥实现：busy_timeout=0 + BEGIN IMMEDIATE，入口即独占 SQLite 写锁，
    对打败方在事务入口立即 SQLITE_BUSY -> 409（禁止成功句），胜方临界区内无争用。
    影子升正（乙路径）本修不实现，禁止第三路折中。
    """
    assert_writable_role(user["role"])
    resource = OFFICIAL_UNIQUE_RESOURCE
    batch_resource = f"settle:{bid}"

    # 非阻塞获取进程内互斥锁：抢不到说明已有升正在途，败方立即 409，禁止成功句
    if not _PROMOTE_MUTEX.acquire(blocking=False):
        raise HTTPException(409, "官方位唯一互斥争用败北：已有升正在途，禁止双官方")
    try:
        # busy_timeout=0 + BEGIN IMMEDIATE：跨进程兜底，入口即独占 SQLite 写锁
        conn = connect(busy_timeout=0)
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if "locked" in str(exc).lower():
                    raise HTTPException(
                        409, "官方位唯一互斥争用败北：已有升正在途，禁止双官方"
                    )
                raise HTTPException(500, f"升正回滚，官方位零改：{exc}")
            try:
                # 具名互斥锁落痕（同一独占事务内写入，供锁服务/总览观测与争用核销）
                acquire_lock(conn, resource, user["username"], "promote")
                acquire_lock(conn, batch_resource, user["username"], "promote")
                row = conn.execute(
                    "SELECT * FROM settle_batches WHERE id=?", (bid,)
                ).fetchone()
                if not row:
                    raise HTTPException(404, "批次不存在")
                if row["status"] != "locked":
                    raise HTTPException(409, "仅 locked 可升正")
                # 同事务双写：先降旧官方位（旧行保留，仅 official 置零）
                old_rows = conn.execute(
                    "SELECT id, code FROM settle_batches WHERE official=1 AND id!=?",
                    (bid,),
                ).fetchall()
                conn.execute(
                    "UPDATE settle_batches SET official=0 WHERE official=1 AND id!=?",
                    (bid,),
                )
                for old in old_rows:
                    audit(
                        conn,
                        user["username"],
                        "demote_official",
                        "settle_batch",
                        old["id"],
                        f"{old['code']} 升正降旧官方位",
                    )
                # 再升新官方位（与降旧同一事务，原子单官方）
                conn.execute(
                    "UPDATE settle_batches"
                    " SET status='official', official=1, version=version+1 WHERE id=?",
                    (bid,),
                )
                conn.execute(
                    "UPDATE funding_ledgers SET status='settled' WHERE status='accrued'"
                )
                audit(conn, user["username"], "promote", "settle_batch", bid, row["code"])
                # 提交前最后一道互斥校验：库里必须恰好一行 official
                official_count = conn.execute(
                    "SELECT COUNT(*) c FROM settle_batches WHERE official=1"
                ).fetchone()["c"]
                if official_count != 1:
                    raise sqlite3.IntegrityError(
                        f"官方位唯一互斥被破坏：official 行数={official_count}"
                    )
                # 争用核销单段：提交前在同一事务内释放两把具名锁，随提交原子落盘、无残留
                release_lock(conn, batch_resource, user["username"])
                release_lock(conn, resource, user["username"])
                conn.commit()
                return {"ok": True, "status": "official", "official": 1}
            except HTTPException:
                conn.rollback()
                raise
            except Exception as exc:  # 降旧/升新任一步失败：整笔回滚，新官方正式零增
                conn.rollback()
                raise HTTPException(500, f"升正回滚，官方位零改：{exc}")
        finally:
            conn.close()
    finally:
        _PROMOTE_MUTEX.release()


@router.post("/batches/{bid}/void")
def void_batch(bid: int, user=Depends(require_roles("admin"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM settle_batches WHERE id=?", (bid,)).fetchone()
        if not row:
            raise HTTPException(404, "批次不存在")
        if row["official"] == 1:
            raise HTTPException(409, "官方批次不可直接作废")
        conn.execute("UPDATE settle_batches SET status='void' WHERE id=?", (bid,))
        audit(conn, user["username"], "void", "settle_batch", bid, row["code"])
        conn.commit()
        return {"ok": True}
