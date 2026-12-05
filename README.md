# 门牌理 · 温室门侧作物批标颜色色盲替代

松东社区温室用门侧批牌区别同一屋内的托盘和入棚批号。三名值班员发现强光会冲淡底色，低对比印品在昏暗处常被认错，临时用新牌叠盖旧牌让接班人难以追溯。本 API 结合读样历史筛选有辨别力的印面特征，实际试读覆盖两类辨色能力和两种光线，最后由场地主任核验实物拔牌和安装。

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://127.0.0.1:18629/health
docker compose down -v --remove-orphans
```

网关 18629，API 19629，PostgreSQL 18129。Python 3.11/FastAPI 负责接口，任务进程读取 PostgreSQL 队列，Redis 负责心跳，Nginx 转发 HTTP JSON。接口契约在 `GET /openapi.json`。本机可在 `backend` 安装 requirements 并配置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET`、`PROJECT_ID`，运行 `uvicorn main:app` 和 `python -m core.queue_worker`。示例设置启用 `SEED_DEMO`。账户 admin、operator、viewer，口令依次为 admin-wangxu-demo、operator-wangxu-demo、viewer-wangxu-demo。管理员可登记校准和签安装，操作员登记田批和现场凭据，三角色查询批牌状态。

1. 09:00 查松东棚 `BAY-A01`，原薄荷标签 `MARK-OLD` 占 03 槽。
2. 09:10 印制三角形 `MARK-TRI`，对比 0.95、轮廓区分 0.94。
3. 09:30 使用 72 条已标记辨认训练衡量印面特征，通过后送门口。
4. 10:10 先做正常辨色读者两种光线，在受限辨色读者昏暗条件下出现圆形误读，系统拒绝签装。
5. 10:45 找第二位受限辨色读者补纯图形检查，识别为三角形。
6. 11:05 管理员核对旧牌取下，登记 `CLIP-NEW` 与 `WIT-014`，事务内旧牌退出，新牌唯一占槽。

ReliefF 对四列分别按训练范围缩放，按查询样本的五个同类近邻与五个异类近邻的平均位差估计权重。候选只使用正权特征做五近邻参考表决，成功率至少 0.6 才进入实际试读签装。凭据关联原训练摘要和实际印片。同一槽位通过 PostgreSQL 行锁串行落位。印片枚举在迁移 010 和 `domain/designs.py`，读样条件和分组记在迁移 020 及 `domain/site_reads.py`。演示作物和读者数据均为合成。许可证见 LICENSE。

## 共用一卷压纹料的返印领料

返印批牌共用一卷压纹料。`POST /material-rolls` 由管理员登记卷号、压纹花样与总长；`GET /material-rolls` 查余量。领料单 `POST /materials` 一次收多个批号，每个批号给若干备选试片及各自需要的用料毫米数：

- **筛**：每张试片当场按校准读样做一次 ReliefF 表决，结果冻结为 `marker_screenings`。**没过原门槛 0.6 的试片不发料**，其批号只能等；同一用料单里每批至多选一种试片（`UNIQUE(requisition, batch)`），每张试片也只出现一次。
- **想多批有牌用**：卷上余量有限时，按「最省料者先排」把余量分给尽量多的批号；最好表决的试片放不下时，退而选同批能放下的次优试片，并在 `reason` 里写明「最好的 X 要多少毫米，当时只剩多少」。
- **怕刚过线认不出**：表决落在 0.6–0.7 之间的「刚过线」批号仍发料，但 `requisition_lines.door_check` 记为 true，`reason` 提示到门口实读确认后才能挂牌。
- **料单取舍理由**：`requisition_lines` 逐批写 `outcome`（`selected`/`waiting`）、`reason_code` 与中文 `reason`；`requisition_candidates` 逐张试片写 `vote`、`margin`、`eligible`、`chosen` 和未选原因（`below_threshold`/`did_not_fit`/`lower_vote`/`lower_vote_and_longer`/`batch_in_use`/`insufficient_material`）。等料批号在 `GET /materials/{id}` 的 `summary.waiting_batches` 可直接列出。
- **两班同时提交**：`POST /materials` 先对同名批号取事务咨询锁，再锁卷行、在锁内重读余量后分配，因此两单用料之和不会超过卷上余量；同一批号同时只能被一张存续料单占用（`batch_material_allocations`），另一单该批号记为 `batch_in_use`。同一 `registration` 重试返回原料单（`replayed: true`），改了内容再用同一登记号则 409。
- **撤单与重试**：`POST /materials/{id}/cuts` 登记已裁长度；`POST /materials/{id}/cancel` 只退未裁部分（`issued_mm - 已裁`）回卷上余量，并释放该料单占用的批号。撤单凭据每单一行（`requisition_cancellations`），断线重试返回原退款（`replayed: true`），不会重复加回卷上余量。

迁移 040 建卷、料单、逐批/逐试片行、裁切与撤单记录；领域逻辑在 `domain/materials.py` 与 `domain/material_routes.py`。
