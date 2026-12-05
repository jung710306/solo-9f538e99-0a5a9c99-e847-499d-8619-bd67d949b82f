# 实测留档

本目录保存完工前的真实运行记录。构建沙箱无 Docker 守护进程，故在用户态
解压的 PostgreSQL 15.18 + Python 3.11 虚拟环境（Flask 3.0.3 /
psycopg2-binary 2.9.10 / Gunicorn 23.0.0，与 `requirements.txt` 同版本）
中，用与容器内相同的 SQL 初始化脚本和相同的 Flask/Gunicorn 代码完成验证；
`docker compose config` 已用 Compose v2.39.1 独立二进制校验通过（退出码 0）。

## 本次自动编号修复（2026-12-05）

- [`id_allocation_fix_report.md`](./id_allocation_fix_report.md) ——
  **修复内容、根因、实测结果与待完成事项的完整报告**（建议先读）。
- `id_allocation_check.log` —— `scripts/verify_id_allocation.py` 专项实测
  完整输出（旧 schema 卷 + 应用启动自动迁移路径）：**48 通过 / 0 失败**。
  覆盖网页留空开单与普通 SQL 省略 ID 两条自动开单路径、序列连续跳过
  9001–9004、原表/隔离表并集避让、隔离移动未提交途中选号、手填原 ID
  补单、补单前退回被外键拒绝/补单后退回成功、正常事件上报与 FK 验证闭环。
  分配轨迹：网页①=9005、SQL①=9006、并集网页②=9007、隔离途中 SQL=9008、
  全入隔离表网页③=9009。
- `id_allocation_check_fresh_volume.log` —— 用最终版 `db/init/01–04`
  全新初始化的库上重跑同一专项：同样 **48 通过 / 0 失败**、轨迹一致；
  另对启动迁移做过连续 6 次 `--workers 2` 启动压测（6/6 健康、无
  `tuple concurrently updated`）。
- `e2e_check_after_id_fix.log` —— 修复后在全新初始化库上重跑原
  `scripts/e2e_check.py`：**50 通过 / 0 失败**，无回归。
- `hammer_boot_result.log` —— 启动迁移竞态压测：连续 6 次 `--workers 2`
  启动（每次 2 个 worker 并发迁移），6/6 健康、无 `tuple concurrently
  updated`（初版会话锁曾在一次启动中触发该错误，已改为事务级
  advisory lock + 重试后通过）。
- `before_fix_id_collision.log` —— 修复前基线代码 + 原始 schema 的缺陷复现
  转录：网页留空抢 9001、SQL 省略 ID 抢 9002、隔离后网页抢隔离事件的
  9003，并在未补正确单时把隔离事件 103 错误退回挂到无关新单（对照证据）。

复现方式见修复报告第 3、7 节与仓库根 `README.md` 的「自动编号修复」一节。

## 基线功能验收（初始归档）

- `e2e_check.log` —— `scripts/e2e_check.py` 的 50 项断言结果：**50 通过 /
  0 失败**。覆盖外键初始 `convalidated=false`、缺单事件 409 拒收、正常
  上报 201、故障批 `101/103/104 quarantined` + `102 write_failed`、
  补单 9002 后重试不重复隔离、整批退回被外键拦截/补齐后成功、VALIDATE
  后 `convalidated=true`、最终重试零隔离。
- `demo_walkthrough.log` —— `scripts/demo_walkthrough.sh` 的人工走查转录，
  含每步 HTTP 状态、API 响应体和 `psql` 对 `pg_constraint` / 两张事件表的
  交叉核对。

在装有 Docker 的环境中，直接 `docker compose up --build` 后运行同一脚本即可
（`BASE_URL=http://localhost:8000`）；沿用旧 `pgdata` 卷时 Web 启动会自动
执行 `db/init/04_order_id_allocator.sql` 完成编号修复迁移。
