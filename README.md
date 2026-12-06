# 渡问 · 轮渡出行口语解析

南湾岛运的 8 人客服班组可以把乘客描述转换为出发码头、到达码头、班次时间和车位要求。码头俗称由运营提交、管理员复核。词义仍有歧义时，客服可按旅客确认的码头补全，并得到实际可载班次。

这是一套 Python 3.11.2 / FastAPI 后端，带演示时刻表和合成业务数据。客服电话席原先对着 `南湾晨班.csv` 反复筛表。乘客普遍用小地名，同一简称可能指海湾东岸或岛区，班次取消和自行车位归零也需要分别核对。本服务把词表发布、口语理解、船期筛选和澄清留痕交给同一流程，输出供客服席或消息接口消费。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://localhost:18390/health
```

网关为 `http://localhost:18390`，后端直连地址为 `http://localhost:19390`，数据库端口为 `17890`。OpenAPI 描述位于 `/openapi.json`。用 `POST /auth/login` 提交 `{"username":"operator","password":"operator-wangxu-demo"}` 得到 JWT，此后使用 `Authorization: Bearer <token>`。

| 账号 | 本地演示密码 | 权限 |
| --- | --- | --- |
| viewer | viewer-wangxu-demo | 读已发布词表、码头目录、船期、问句及结果 |
| operator | operator-wangxu-demo | 提交候选别名、发起查询、补充码头、查看候选词条 |
| admin | admin-wangxu-demo | 运营权限、批准和驳回词条、检查审计记录 |

## 客服晨班示例

1. 08:00 查看 `GET /docks` 与 `GET /sailings?day=2026-12-04`，对照南湾渡口和当日 8 条班次。
2. 08:05 运营从乘客用语记录补提“南渡”，给 `POST /aliases` 发送 `{"surface":"南渡","dock_code":"SOUTH","scope":"shared"}`。
3. 08:08 管理员通过 `POST /aliases/{id}/review` 以 `decision=approved` 发布新词，填写复核原因。`GET /aliases` 随后可读到此词。
4. 08:10 运营向 `POST /inquiries` 提交 `{"utterance":"明天早上从南渡去石港，带自行车","service_day":"2026-12-03"}`；用 `GET /jobs/{job_id}` 跟踪 worker。
5. `GET /inquiries/{id}` 返回 `clarify` 和石港东、石港岛两个候选，运营向乘客确认“石港东”。
6. 用 `POST /inquiries/{id}/resolve` 提交 `{"arrival":"STONE_E"}`，查询新任务和新问句。合法班次为 08:10 的 `SW-E-081`，仍有 5 个自行车位。
7. 09:00 运营尝试把共享词“南渡”绑定到白汐客运码头，复核时收到同范围冲突，管理员以 `decision=rejected` 留存理由。
8. `GET /inquiries?state=clarify` 检查原始旅客描述和待澄清记录。对排队中的查询可先读任务状态；没有符合条件的班次会标为 `no_sailing`。

## 停航候补与复航首班

停航后，客服按登记先后收下候补组别并保留旅客原话，例如“南岸去石港东，三个人带两辆单车”。同一条航线复航首班的推荐上船名单遵循三条硬约束：一组同行的人和其全部车辆整组同行、不可拆分；占用量不得超过该班当前客位与各类车位余数；登记越早、等待越久的组越优先。

| 接口 | 说明 |
| --- | --- |
| `POST /waitlist/registrations`（别名 `POST /waitlist`） | 提交候补原话，同步解析出发/到达码头、人数、单车数、汽车数；码头歧义返回 422 并列出候选，可用 `departure`/`arrival` 补全；也接受 `people`、`bicycles`、`cars` 结构化覆盖 |
| `GET /waitlist/registrations`（别名 `GET /waitlist`） | 按登记序号 `seq` 升序列出候补组，可按 `departure`、`arrival`、`service_day`、`state` 过滤 |
| `GET /waitlist/registrations/{id}` | 组别详情及其确认占用 |
| `POST /waitlist/recommendations`（别名 `/waitlist/recommend`；另有 `GET /waitlist/recommendations` 与 `GET /sailings/{code}/recommendation`） | 计算复航首班推荐名单、留下组别与原因 |
| `POST /waitlist/confirmations`（别名 `/waitlist/confirm`、`POST /sailings/{code}/confirm`、`POST /waitlist/registrations/{id}/confirm`、`POST /waitlist/groups/{id}/confirm`） | 把推荐组别原子确认上船并扣位 |
| `GET /waitlist/confirmations/{id}`、`GET /waitlist/receipts/{idempotency_key}` | 按确认编号或幂等键取回回执 |
| `GET /waitlist/resumption?departure=&arrival=&service_day=` | 定位该航线当日最早的在营班次 |

推荐请求体为 `{"sailing_code":"SW-E-081", "group_ids":[1,4], "policy":"priority"}`；不传 `sailing_code` 时可用 `departure`+`arrival`+`service_day` 定位首班，`group_ids` 缺省取该航线全部待安排组。`policy` 取值：

- `priority`（默认）：登记最早的组若单独放得下就先锚定（不耽误最早那组），再对其余组做客位/自行车位/汽车位三维 0/1 精确选择，最大化上车人数；人数相同时优先更早登记的组。
- `max_people`：不锚定最早组，直接求最大运量，同秩按登记先后打破平局。
- `fifo`：严格按登记顺序依次 fit，放不下即留下。

响应中的 `selected` 按登记顺序给出上船顺序与每组占用向量；`left_behind` 逐组给出 `reason_codes`（`passenger_capacity`、`cycle_capacity`、`car_capacity`）、中文缺口说明和 `need/remaining/short`；`tradeoffs` 在“多带人”与“最早组先走”冲突时写明两套名单、人数与取舍理由；`alternative_plans` 同时给出三种排法的对照；`already_boarded` 列出本班已确认组别，`remaining_after` 为推荐后余数。例如 `SW-E-081` 余 24 客位、5 自行车位、0 汽车位时，原话四组（#1 三人两车、#2 四人三车、#3 两人一车、#4 五人一车）的默认推荐为 #1+#4 共 8 人；#2 因自行车位“需 3 剩 2”留下，#3 因汽车位为 0 留下；接口同时说明纯运量方案 #2+#4 可载 9 人但会挤掉最早的 #1，按规则不采用。

确认与并发口径：

- 推荐只做计算，不预占；确认时才在一个事务内对班次行 `SELECT ... FOR UPDATE` 串行化，复核三类余数后写入确认、占用并把组别置为 `confirmed`；任一资源不足整体回滚，不扣任何位。
- `ferry_board_allocations.group_id` 上有唯一约束：同一组别不可能占两遍。两个客服席位同时用不同键确认同一组时，只有一个请求成功，其余收到 409“同一组别不能占两遍”；不同组的并发确认由班次行锁保证余数不被超额承诺。
- 确认请求带 `idempotency_key`（请求体字段或 `Idempotency-Key` 请求头）。回执丢失后用同一键、同一内容重试，返回同一张回执且 `replayed=true`，不重复扣位；同键不同内容返回 409。不带键时服务端生成一次性键，客户端应自行生成并持久化幂等键。

候补功能的表结构在 `013_waitlist_boarding.sql`（`ferry_waitlist_groups`、`ferry_board_confirmations`、`ferry_board_allocations`），解析与排法在 `domain/waitlist_parsing.py`、`domain/boarding.py`，路由在 `domain/waitlist_routes.py`。`backend/tests/test_waitlist.py` 覆盖解析、三种策略、两难说明、幂等重试与多线程并发抢位；在 `backend/` 下设置可达的 `DATABASE_URL` 与 `JWT_SECRET` 后运行 `pytest tests/` 即可（测试夹具会自动迁移并灌入演示数据）。

## 匹配口径

输入为口语问句、查询基准日和可选线路范围。应用做 NFKC 归一、去空白与词典最长匹配，按“从、由”和“到、去”等方向词填槽。正式码头名称总是可识别，候选词经审批后才进入词典。省略线路范围时，跨范围同名词保留全部候选。`bay` 或 `island` 同时加载本范围与共享词。

“今、明、后天”相对于请求给出的基准日计算。时间槽采用当地时刻表的半开区间，明确钟点匹配一分钟，确认“8点前”时不含 8:00。车辆、时段或日期冲突将要求重新表达。班次结果按发船时间和编号升序，最多 12 项。无论出行方式，班次须有可用乘客位；带自行车或汽车还需对应车位。查询结果仅供咨询，车位数字来自静态演示时刻表。

同一数据可用幂等 seed 重现。澄清沿用原问句的槽位快照，以子问句记录补充选择。用于演示的班次只发布在 2026-12-04。

## 结构与部署

| 部分 | 实现 |
| --- | --- |
| 请求、认证、审计 | `backend/main.py`、`backend/core/`、FastAPI 与 JWT |
| 口语、别名、船期 | `backend/domain/`，入口为 `routes.py`，词表归一与时段解释使用 Python 标准库 |
| 停航候补、推荐名单、确认占位 | `backend/domain/waitlist_parsing.py`、`boarding.py`、`waitlist_routes.py`，表结构见 `013_waitlist_boarding.sql` |
| 持久化、异步任务 | `backend/migrations/`、PostgreSQL 16、Redis 7、Python worker |
| 网关 | Nginx，转发 API 与健康检查 |

`docker compose ps` 应显示 gateway、backend、worker、db、redis 健康。调试时可用 `docker compose logs backend worker`。本机开发所需依赖见 `backend/requirements.txt`。Python 3.11.2 环境下，从 `backend/` 运行 `uvicorn main:app --reload`，另行设置可达的 `DATABASE_URL`、`REDIS_URL` 与 `JWT_SECRET`。在 Compose 中，通过 `GATEWAY_PORT`、`BACKEND_PORT`、`DB_PORT` 调整宿主端口，`SEED_DEMO` 控制演示数据自动导入。面向共享环境部署时先修改演示口令、数据库口令和 JWT 密钥。Docker 清理命令为 `docker compose down -v`。

状态约束在 `010_ferry_network.sql`（班次）、`011_dock_alias_review.sql`（别名）、`012_travel_inquiries.sql`（问句）、`013_waitlist_boarding.sql`（候补组、确认回执与占用）。请求类型见 `domain/alias_routes.py` 与 `domain/travel_contracts.py`，解释出的 `Vehicle` 由 `domain/understanding.py` 传给 `domain/schedule.py`；候补原话的人数与车辆数由 `domain/waitlist_parsing.py` 解析，排法与并发确认在 `domain/boarding.py`。

MIT 许可。详见 [LICENSE](LICENSE)。
