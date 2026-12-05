#!/usr/bin/env python3
"""自动编号跳过待补录 ID —— 专项实测脚本（修复 04_order_id_allocator.sql）。

针对一个“沿用旧 schema 的原数据卷 + 启动时自动迁移”的数据库场景，按任务
要求逐项实测：

  A. 网页值班页留空 ID 建单（POST /api/orders 不带 id）；
  B. 普通 SQL 省略 ID 插入发布单（psycopg2 直连，走列默认）；
  C. 待补录 ID 同时分布在原表 release_events 与隔离表 quarantine_events，
     且旧事件正在移入隔离表（ mover 事务未提交）时选号仍正确；
  D. 序列连续遇到 9001..9004 等多个待补录编号时，一次 INSERT/提交拿到可用 ID；
  E. 手填原 ID（9002/9001/9003/9004）照常补单；
  F. 隔离事件在对应发布单补录成功前退回被外键逐条拒绝、留在隔离表；
     补录成功后退回成功；
  G. 正常事件上报照常 201，缺单事件仍 409；
  H. 闭环后 VALIDATE CONSTRAINT -> convalidated=true。

前置准备（见 verification/id_allocation_fix_report.md 的复现命令）：
  1) 用**原始** db/init/01..03 初始化数据库 rd_fix（模拟原数据卷的旧 schema）；
  2) 用修复后的代码启动值班页（Web 启动会自动执行 04 迁移）：
       DATABASE_URL=postgresql://postgres@127.0.0.1:5439/rd_fix \
       gunicorn --bind 127.0.0.1:8000 --workers 2 wsgi:app
  3) 运行：
       BASE_URL=http://127.0.0.1:8000 \
       PG_DSN=postgresql://postgres@127.0.0.1:5439/rd_fix \
       python3 scripts/verify_id_allocation.py

脚本会把 release_orders_id_seq 显式拨到 9000，强制分配器进入 9001..9004
待补录区间（真实卷中序列推进到该区间时同理）。
"""

from __future__ import annotations

import json
import os
import sys
import uuid
import urllib.error
import urllib.request

import psycopg2

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DSN = os.environ.get(
    "PG_DSN", "postgresql://postgres@127.0.0.1:5439/rd_fix"
)

PASSES = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSES
    if cond:
        PASSES += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}  {detail}")


def http(method: str, path: str, body=None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"_raw": raw}
        return exc.code, parsed


def main() -> int:
    print(f"== 自动编号修复专项实测 ==")
    print(f"   BASE_URL = {BASE}")
    print(f"   PG_DSN   = {DSN.split('@')[-1]}")

    pg = psycopg2.connect(DSN)
    pg.autocommit = True
    cur = pg.cursor()

    # ---- 前置状态核对 -------------------------------------------------------
    cur.execute("SELECT id FROM release_orders ORDER BY id")
    order_ids = [r[0] for r in cur.fetchall()]
    cur.execute(
        "SELECT id, release_order_id FROM release_events "
        "WHERE id BETWEEN 101 AND 104 ORDER BY id"
    )
    orphans = cur.fetchall()
    cur.execute("SELECT count(*) FROM quarantine_events")
    q_count0 = cur.fetchone()[0]
    cur.execute(
        "SELECT pg_get_expr(adbin, adrelid) FROM pg_attrdef "
        "WHERE adrelid='release_orders'::regclass "
        "AND adnum=(SELECT attnum FROM pg_attribute "
        "WHERE attrelid='release_orders'::regclass AND attname='id')"
    )
    default_expr = (cur.fetchone() or [""])[0] or ""

    ready = (
        order_ids == [1, 2, 3]
        and orphans == [(101, 9001), (102, 9002), (103, 9003), (104, 9004)]
        and q_count0 == 0
        and "next_release_order_id" in default_expr
    )
    if not ready:
        print("\n[前置条件不满足] 请按脚本头部说明准备 rd_fix：")
        print(f"  release_orders ids = {order_ids}（期望 [1,2,3]）")
        print(f"  旧孤儿 = {orphans}（期望 [(101,9001)...(104,9004)]）")
        print(f"  quarantine 数量 = {q_count0}（期望 0）")
        print(f"  id 列默认 = {default_expr!r}（期望含 next_release_order_id；"
              f"值班页启动迁移应已执行 04）")
        return 2

    # 页面应包含新的编号说明文案
    try:
        with urllib.request.urlopen(BASE + "/duty", timeout=15) as resp:
            duty_html = resp.read().decode("utf-8")
        check("GET /duty 200 且含自动跳过说明",
              resp.status == 200 and "跳过原表与隔离表" in duty_html,
              f"status={resp.status}")
    except Exception as exc:  # noqa: BLE001
        check("GET /duty 200 且含自动跳过说明", False, str(exc))

    # 健康检查
    status, health = http("GET", "/healthz")
    check("healthz 200", status == 200 and health.get("ok") is True, str(health))

    # 把序列拨到 9000：下一个 nextval = 9001，正好进入待补录区间
    cur.execute("SELECT setval('public.release_orders_id_seq', 9000, true)")

    trace: list[str] = []

    # ---- A. 网页留空 ID 开单（路径一）：一次跳过 9001..9004 ---------------
    status, resp = http("POST", "/api/orders", {
        "id": None,
        "order_code": "VERIFY-WEB-AUTO-1",
        "title": "网页留空自动开单①（应跳过 9001-9004）",
        "operator": "verify-script",
    })
    web1 = (resp.get("order") or {})
    web1_id = web1.get("id")
    trace.append(f"网页留空开单① -> id={web1_id}")
    check("A1 网页留空建单返回 201", status == 201, f"status={status} body={resp}")
    check("A2 连续跳过 9001..9004，一次提交拿到 9005", web1_id == 9005,
          f"web1 id={web1_id} body={resp}")
    cur.execute("SELECT id FROM release_orders WHERE id BETWEEN 9001 AND 9004")
    check("A3 9001..9004 仍未被自动开单占用", cur.fetchall() == [],
          str(cur.fetchall()))

    # ---- B. 普通 SQL 省略 ID 插入（路径二）--------------------------------
    cur.execute(
        "INSERT INTO release_orders (order_code, title) "
        "VALUES ('VERIFY-SQL-AUTO-1', '普通 SQL 省略 ID 自动编号') "
        "RETURNING id"
    )
    sql1_id = cur.fetchone()[0]
    trace.append(f"普通 SQL 省略 ID 插入① -> id={sql1_id}")
    check("B1 普通 SQL 省略 ID 分配 9006（接续序列）", sql1_id == 9006,
          f"sql1 id={sql1_id}")
    cur.execute("SELECT order_code FROM release_orders WHERE id=%s", (sql1_id,))
    check("B2 SQL 插入行可查且单号正确",
          cur.fetchone()[0] == "VERIFY-SQL-AUTO-1", "")

    # ---- C. 待补录 ID 横跨原表/隔离表 + 隔离途中选号 -----------------------
    # C1. 先把 101(->9001)、103(->9003) 隔离；102(->9002)、104(->9004) 留原表
    status, resp = http("POST", "/api/quarantine",
                        {"ids": [101, 103], "fault_inject": False,
                         "operator": "verify-script"})
    batch1 = (resp.get("batch") or {})
    b1_id = batch1.get("batch_id")
    rm = {r["id"]: r for r in batch1.get("results", [])}
    check("C1 隔离 101/103 请求 200", status == 200, str(resp)[:300])
    check("C2 101/103 均 quarantined",
          rm.get(101, {}).get("outcome") == "quarantined"
          and rm.get(103, {}).get("outcome") == "quarantined",
          str({i: rm.get(i, {}).get("outcome") for i in (101, 103)}))
    cur.execute("SELECT id FROM quarantine_events ORDER BY id")
    check("C3 隔离表为 [101,103]", [r[0] for r in cur.fetchall()] == [101, 103], "")
    cur.execute("SELECT id FROM release_events WHERE id IN (101,103)")
    check("C4 原表已无 101/103", cur.fetchall() == [], "")

    # 重新拨到 9000，在“两表并集”状态下再走网页留空
    cur.execute("SELECT setval('public.release_orders_id_seq', 9000, true)")
    status, resp = http("POST", "/api/orders", {
        "id": None,
        "order_code": "VERIFY-WEB-AUTO-2",
        "title": "两表并集待补录状态下网页自动开单②",
    })
    web2_id = (resp.get("order") or {}).get("id")
    trace.append(f"两表并集后网页留空开单② -> id={web2_id}")
    check("C5 并集状态跳过 9001-9006（含已自动建的 9005/9006）拿到 9007",
          web2_id == 9007, f"web2 id={web2_id} body={resp}")

    # C6. 隔离“正在移入”的并发窗口：mover 会话把 102 移入隔离表但不提交
    mover = psycopg2.connect(DSN)
    mover.autocommit = False
    mcur = mover.cursor()
    move_batch = str(uuid.uuid4())
    mcur.execute(
        """
        INSERT INTO quarantine_events
            (id, event_uuid, release_order_id, event_type, payload, source,
             original_created_at, batch_id, reason)
        SELECT id, event_uuid, release_order_id, event_type, payload, source,
               created_at, %s, 'orphan_release_order'
          FROM release_events
         WHERE id = 102
        """,
        (move_batch,),
    )
    mcur.execute("DELETE FROM release_events WHERE id = 102")
    # 故意不 commit：模拟“旧事件正在移入隔离表”的中途状态。

    contender = psycopg2.connect(DSN)
    contender.autocommit = True
    ccur = contender.cursor()
    ccur.execute("SELECT setval('public.release_orders_id_seq', 9000, true)")
    ccur.execute("SELECT count(*) FROM quarantine_events WHERE id = 102")
    q102_uncommitted = ccur.fetchone()[0]
    ccur.execute("SELECT count(*) FROM release_events WHERE id = 102")
    e102_visible_old = ccur.fetchone()[0]
    check("C6a 移动未提交时， contender 看不到隔离表新行 102",
          q102_uncommitted == 0, f"q102={q102_uncommitted}")
    check("C6b 移动未提交时， contender 仍看到原表旧行 102（9002 仍被保留）",
          e102_visible_old == 1, f"e102={e102_visible_old}")

    ccur.execute(
        "INSERT INTO release_orders (order_code, title) "
        "VALUES ('VERIFY-SQL-MIDMOVE', '隔离途中普通 SQL 选号') "
        "RETURNING id"
    )
    mid_id = ccur.fetchone()[0]
    trace.append(f"隔离途中（102 移动未提交）SQL 省略 ID -> id={mid_id}")
    check("C7 隔离途中选号仍跳过 9001..9007，拿到 9008（绝不取 9002）",
          mid_id == 9008, f"mid_id={mid_id}")
    ccur.close()
    contender.close()

    mover.commit()  # 移动完成
    mcur.close()
    mover.close()
    cur.execute("SELECT batch_id FROM quarantine_events WHERE id = 102")
    row = cur.fetchone()
    check("C8 移动提交后 102 在隔离表、批次号已记录",
          row is not None and str(row[0]) == move_batch, str(row))
    cur.execute("SELECT count(*) FROM release_events WHERE id = 102")
    check("C9 移动提交后原表已无 102", cur.fetchone()[0] == 0, "")

    # C10. 再隔离 104 -> 四条待补录引用全部位于隔离表
    status, resp = http("POST", "/api/quarantine",
                        {"ids": [104], "fault_inject": False})
    batch2 = (resp.get("batch") or {})
    b2_id = batch2.get("batch_id")
    check("C10 隔离 104 成功",
          {r["id"]: r["outcome"] for r in batch2.get("results", [])}.get(104)
          == "quarantined", str(resp)[:300])
    cur.execute("SELECT id FROM quarantine_events ORDER BY id")
    check("C11 隔离表恰为 [101,102,103,104]",
          [r[0] for r in cur.fetchall()] == [101, 102, 103, 104], "")

    cur.execute("SELECT setval('public.release_orders_id_seq', 9000, true)")
    status, resp = http("POST", "/api/orders", {
        "id": None,
        "order_code": "VERIFY-WEB-AUTO-3",
        "title": "全部待补录 ID 都在隔离表时网页自动开单③",
    })
    web3_id = (resp.get("order") or {}).get("id")
    trace.append(f"全部入隔离表后网页留空开单③ -> id={web3_id}")
    check("C12 仅隔离表持有的 9001..9004 也被跳过，且跳过已建 9005..9008，"
          "拿到 9009", web3_id == 9009, f"web3 id={web3_id} body={resp}")

    auto_ids = [web1_id, sql1_id, web2_id, mid_id, web3_id]
    check("C13 所有自动分配 ID 均不在待补录集合 {9001..9004}",
          all(i not in (9001, 9002, 9003, 9004) for i in auto_ids),
          f"auto_ids={auto_ids}")

    # ---- D/E. 手填原 ID 补单（绕过自动分配，照常成功）-----------------------
    status, resp = http("POST", "/api/orders", {
        "id": 9002, "order_code": "REL-2026-9002",
        "title": "补录发布单 B（手填原 ID 9002）", "operator": "verify-script",
    })
    check("D1 手填原 ID=9002 补单返回 201", status == 201,
          f"status={status} body={resp}")
    check("D2 补单返回 id 恰为 9002", (resp.get("order") or {}).get("id") == 9002,
          str(resp)[:200])
    cur.execute("SELECT order_code FROM release_orders WHERE id=9002")
    check("D3 数据库中 9002 对应正确单号",
          cur.fetchone()[0] == "REL-2026-9002", "")

    # ---- F. 补对单之前，隔离事件退回必须被外键挡住 -------------------------
    for eid, ref in [(101, 9001), (103, 9003), (104, 9004)]:
        status, resp = http("POST", f"/api/quarantine/events/{eid}/return", {})
        r = resp.get("result") or {}
        check(f"F1 事件 {eid}(引用 {ref}) 补单前单条退回被拒 return_blocked",
              status == 200 and r.get("outcome") == "return_blocked"
              and "foreign key" in (r.get("detail") or "").lower(),
              f"status={status} result={r}")
        cur.execute("SELECT count(*) FROM quarantine_events WHERE id=%s", (eid,))
        check(f"F2 事件 {eid} 仍留在隔离表", cur.fetchone()[0] == 1, "")

    # 批次 B1=[101,103] 整批退回：两条都应被拒
    status, resp = http("POST", f"/api/quarantine/batches/{b1_id}/return", {})
    brm = {r["id"]: r for r in (resp.get("batch") or {}).get("results", [])}
    check("F3 缺单批次整批退回 101/103 均 return_blocked",
          brm.get(101, {}).get("outcome") == "return_blocked"
          and brm.get(103, {}).get("outcome") == "return_blocked",
          str({i: brm.get(i, {}).get("outcome") for i in (101, 103)}))
    cur.execute("SELECT id FROM quarantine_events ORDER BY id")
    check("F4 被拒后隔离表仍为 [101,102,103,104]",
          [r[0] for r in cur.fetchall()] == [101, 102, 103, 104], "")

    # 102 引用的 9002 已补录 -> 单条退回应成功
    status, resp = http("POST", "/api/quarantine/events/102/return", {})
    r102 = resp.get("result") or {}
    check("F5 9002 补录成功后事件 102 退回 returned",
          status == 200 and r102.get("outcome") == "returned", str(r102))
    cur.execute("SELECT count(*) FROM quarantine_events WHERE id=102")
    check("F6 102 已离开隔离表", cur.fetchone()[0] == 0, "")
    cur.execute("SELECT release_order_id FROM release_events WHERE id=102")
    check("F7 102 回到原表且仍引用 9002", cur.fetchone()[0] == 9002, "")

    # ---- E2. 补齐 9001/9003/9004 原 ID，然后退回 ----------------------------
    for oid, code in [(9001, "REL-2026-9001"),
                      (9003, "REL-2026-9003"),
                      (9004, "REL-2026-9004")]:
        status, resp = http("POST", "/api/orders",
                            {"id": oid, "order_code": code,
                             "title": f"补录发布单 {oid}（手填原 ID）"})
        check(f"E2 手填原 ID={oid} 补单 201",
              status == 201 and (resp.get("order") or {}).get("id") == oid,
              f"status={status} body={resp}"[:200])

    # B1 批次（101/103）补齐后整批退回成功
    status, resp = http("POST", f"/api/quarantine/batches/{b1_id}/return", {})
    brm = {r["id"]: r for r in (resp.get("batch") or {}).get("results", [])}
    check("G1 补齐后批次 B1 的 101/103 整批退回 returned",
          brm.get(101, {}).get("outcome") == "returned"
          and brm.get(103, {}).get("outcome") == "returned",
          str({i: brm.get(i, {}).get("outcome") for i in (101, 103)}))

    # B2 批次（104）整批退回成功
    status, resp = http("POST", f"/api/quarantine/batches/{b2_id}/return", {})
    brm2 = {r["id"]: r for r in (resp.get("batch") or {}).get("results", [])}
    check("G2 补齐 9004 后批次 B2 的 104 退回 returned",
          brm2.get(104, {}).get("outcome") == "returned", str(brm2.get(104)))

    cur.execute("SELECT count(*) FROM quarantine_events")
    check("G3 隔离表已清空", cur.fetchone()[0] == 0, "")
    cur.execute(
        "SELECT id, release_order_id FROM release_events "
        "WHERE id BETWEEN 101 AND 104 ORDER BY id"
    )
    back = cur.fetchall()
    check("G4 101..104 全部回到原表且分别引用 9001..9004",
          back == [(101, 9001), (102, 9002), (103, 9003), (104, 9004)],
          str(back))
    cur.execute(
        "SELECT e.id FROM release_events e LEFT JOIN release_orders o "
        "ON o.id=e.release_order_id WHERE e.release_order_id IS NULL OR o.id IS NULL"
    )
    check("G5 原表孤儿数为 0", cur.fetchall() == [], "")

    # ---- H. 正常事件照常上报；缺单仍拒收 ------------------------------------
    status, resp = http("POST", "/api/events/report", {
        "release_order_id": 1, "event_type": "published",
        "payload": {"verify": "id-allocation"}, "source": "verify-script",
    })
    check("H1 正常事件（release_order_id=1）上报 201",
          status == 201 and bool((resp.get("event") or {}).get("id")),
          f"status={status} body={resp}"[:200])

    status, resp = http("POST", "/api/events/report", {
        "order_code": "REL-2026-0001", "event_type": "published",
    })
    check("H2 按 order_code 正常上报 201", status == 201,
          f"status={status} body={resp}"[:200])

    status, resp = http("POST", "/api/events/report",
                        {"release_order_id": 9999, "source": "verify-missing"})
    check("H3 缺单事件仍被外键拒收 409 foreign_key_violation",
          status == 409 and resp.get("error") == "foreign_key_violation",
          f"status={status} body={resp}"[:200])

    # ---- I. 闭环：外键验证通过 ----------------------------------------------
    status, resp = http("POST", "/api/fk/validate", {})
    validated = ((resp.get("fk") or {}).get("constraint") or {}).get("validated")
    check("I1 原表无孤儿后 VALIDATE 200 且 convalidated=true",
          status == 200 and validated is True,
          f"status={status} validated={validated} body={resp}"[:300])
    status, resp = http("GET", "/api/fk/status")
    validated2 = ((resp.get("fk") or {}).get("constraint") or {}).get("validated")
    check("I2 GET /api/fk/status 显示 convalidated=true", validated2 is True,
          str(validated2))

    pg.close()

    print("\n-- 自动编号分配轨迹 --")
    for line in trace:
        print("   " + line)
    print(f"\n== 结果: {PASSES} 通过, {len(FAILURES)} 失败 ==")
    if FAILURES:
        print("失败项:")
        for name in FAILURES:
            print("  -", name)
        return 1
    print("自动编号修复专项全部断言通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
