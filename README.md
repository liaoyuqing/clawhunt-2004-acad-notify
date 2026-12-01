# 学院课前提醒与报名结果订阅消息

会员空间平台 · 学院 v1 · 工单 2004（S6-ACAD-034）。本仓交付学院六个触发点的通知发送服务、
定时扫描任务、`acad_notification_log` 发送记录表迁移与单元测试。

全部数据为虚构：课程名以「示例课」开头，联系人标识形如 `contact-a01`，训练营名以「示例训练营」开头。
仓库与交付正文都不含客户名称、真实企业/个人信息或任何密钥。

## 1. 依赖

| 项 | 版本 | 说明 |
| --- | --- | --- |
| Python | 3.11 及以上 | 实测 3.11.9 |
| FastAPI | 0.115.6 | HTTP 扫描入口 |
| SQLAlchemy | 2.0.36 | 2.x 风格模型与 `ON CONFLICT` |
| psycopg | 3.2.3 | 只装 psycopg 3，不装 psycopg2 |
| Alembic | 1.13.3 | 发送记录表迁移 |
| PostgreSQL | 16 | 实测 16.16；唯一约束与 `ON CONFLICT` 语义依赖 PG，SQLite 不支持 |
| pytest | 8.3.4 | 46 条用例 |

安装：

```
pip install -r requirements.txt
```

## 2. 配置（只从环境变量读）

| 变量 | 必填 | 用途 |
| --- | --- | --- |
| `ACAD_DATABASE_URL` | 是 | 服务与迁移用的 PostgreSQL 连接串 |
| `ACAD_TEST_DATABASE_URL` | 跑测试时 | 测试库连接串，用例每条建独立 schema |
| `WX_TEMPLATE_ENROLL_SUCCESS` | 是 | 模板 id：报名成功 / 候补成功 / 提交待审核 |
| `WX_TEMPLATE_ENROLL_AUDIT_RESULT` | 是 | 模板 id：报名审核结果 |
| `WX_TEMPLATE_WAITLIST_PROMOTED` | 是 | 模板 id：候补转正 |
| `WX_TEMPLATE_CLASS_REMINDER_24H` | 是 | 模板 id：开课前 24 小时 |
| `WX_TEMPLATE_CLASS_REMINDER_2H` | 是 | 模板 id：开课前 2 小时 |
| `WX_TEMPLATE_CAMP_APPLY_RESULT` | 是 | 模板 id：训练营申请结果 |
| `WX_TEMPLATE_REVIEW_INVITE` | 是 | 模板 id：评价邀请 |
| `ACAD_ORG_ID` / `ACAD_SITE_ID` | 否 | 落库用的租户与站点，缺省为示例值 |

模板 id 缺失时启动即失败，异常消息只列出变量名，不回显取值（见 `app/config.py` 的
`load_template_ids`，对应用例 `test_missing_template_id_fails_fast_and_names_only_the_variable`）。
连接串同样不得写进仓库：`alembic.ini` 里的 `sqlalchemy.url` 留空，由 `alembic/env.py` 从
`ACAD_DATABASE_URL` 读取。

## 3. 跑起来

```
python -m alembic upgrade head        # 建表（含发送记录表与唯一约束）
python -m app --host <监听地址>      # 起 HTTP 服务（本仓不设默认监听地址）
python -m app --tick                 # 只跑一次定时扫描并打印摘要
```

预期：`alembic upgrade head` 末行 `Running upgrade  -> 0001_acad_notification_log, academy notification tables`；
`--tick` 打印一行 JSON，含 `reminders` 与 `review_invites` 两段的 `sent` / `duplicates` / `per_template`。

### 定时任务怎么接

扫描周期固定 10 分钟（`app/notify/triggers.py` 的 `SCAN_INTERVAL_MINUTES`）。部署侧二选一：

* cron 每 10 分钟调一次 `python -m app --tick`；
* 或者常驻进程每 10 分钟 POST 一次 `/internal/scans/reminders` 与 `/internal/scans/review-invites`。

两条路径走同一个 `NotificationService`，重复执行都不会重复发送。

## 4. 测试

```
python -m pytest -v
```

预期末行：`46 passed`。实测一次完整运行 `46 passed in 119.84s (0:01:59)`。

测试需要真 PostgreSQL 16（`ACAD_TEST_DATABASE_URL`）。每条用例建一个独立 schema、跑完 drop，
彼此不干扰，也不会污染共享库。用例不使用 sleep，时钟一律注入（`now=`）。

### 证据与反向对照

```
python tools/run_checks.py            # 重跑迁移、全量用例、反向对照，重写 docs/checks/
python tools/negative_controls.py     # 只跑四条反向对照
python samples/demo_walkthrough.py    # 打印一遍完整流程，便于人工核对
```

`docs/checks/` 里每份日志都带 `command` / `cwd` / `exit_code` / `last_line` 四个固定字段：

| 文件 | 内容 |
| --- | --- |
| `alembic-upgrade.log` / `alembic-downgrade.log` / `alembic-reupgrade.log` | 迁移三连，三份都是 `exit_code: 0` |
| `pytest.log` | 全量 verbose 输出，末行 `46 passed` |
| `demo-walkthrough.log` | `samples/demo_walkthrough.py` 的完整输出，末行 `review invites sent: 1 to ['contact-demo-c']` |
| `negative-controls.log` / `negative-controls.json` | 四条反向对照，逐条给健康值与破坏值 |
| `ac-states.log` | 固定字段的验收状态表（AC / 检查项 / 期望 / 实测 / 证据） |
| `summary.json` | 本次生成时间、Python 版本与每条命令的退出码 |

反向对照做的是「改坏就红」：把唯一约束删掉、把只看 `completed` 的状态谓词去掉、把 PII 校验关掉，
各跑一遍并记录结果与健康实现的差异。`docs/checks/negative-controls.json` 里逐条给出 `healthy`、
`broken` 与 `verdict`。

## 5. 六个触发点清单

需求逐字列出六个触发点，落点如下。每个函数都在 `app/notify/triggers.py`。

| # | 触发点 | 函数 | `template_key` | `business_id` |
| --- | --- | --- | --- | --- |
| 1 | 报名成功（含候补成功、提交待审核） | `notify_enrollment_created` | `enroll_success` | 报名 id |
| 2 | 报名审核结果（通过 / 未通过） | `notify_enrollment_audit_result` | `enroll_audit_result` | 报名 id |
| 3 | 候补转正 | `notify_waitlist_promoted` | `waitlist_promoted` | 报名 id |
| 4 | 课前提醒（24 小时 / 2 小时，每 10 分钟扫描） | `scan_due_reminders` | `class_reminder_24h` / `class_reminder_2h` | `<课期 id>:T-24h` / `:T-2h` |
| 5 | 训练营申请结果（面试 / 录取 / 未录取） | `notify_camp_apply_result` | `camp_apply_result` | 申请 id |
| 6 | 评价邀请（课期结束 2 小时后，只发 `completed`） | `scan_due_review_invites` | `review_invite` | 报名 id |

几个边界：

* 触发点 5 的「未录取」不带内部原因——`notify_camp_apply_result` 根本不把
  `internal_reject_reason` 放进上下文，渲染函数也没有承载它的字段；
* 触发点 6 的 `business_id` 用报名 id 而不是课期 id，否则同一课期两个学员会互相覆盖；
* 触发点 4 只发给 `enrolled` / `approved` 的报名，候补与已拒绝不发。

## 6. 发送记录与幂等

`acad_notification_log` 一行代表一次成功占位，字段：`recipient_contact_id`、`template_key`、
`business_id`、`channel`、`status`、`sent_at`，加统一七字段（`id`/`org_id`/`site_id`/`created_at`/
`created_by`/`updated_at`/`deleted_at`）。

唯一约束 `uq_acad_notification_log_once` 落在 `(template_key, business_id, recipient_contact_id)`。
插入用 `ON CONFLICT ON CONSTRAINT ... DO NOTHING`（`app/notify/service.py` 的 `claim_slot`），
理由是它在 PostgreSQL 里保持事务干净：捕获 `IntegrityError` 会把当前事务打成 aborted，每行都要
再套 `SAVEPOINT`，而且仍然要自己重新查一次赢家。`DO NOTHING` 一条语句、`rowcount == 0` 即「输了」。

发送流程的次序是「先占位、后判授权」：并发扫描里只有一个 worker 拿到行，其余直接返回
`duplicate`，连授权查询都不做，因此重跑定时任务不会重复发送。

## 7. 授权与降级

`app/notify/adapters.py` 的 `DbSubscribeStatusPort` 是 S3-MINI 的接口桩：小程序点「允许」时写一行
`acad_subscribe_grant`，没有行、行被撤销（`revoked_at` 非空）或 `granted=false` 都算未授权。

* 已授权 → 调 `subscribe_sender`（`WeChatSubscribeSender` 包 `subscribeMessage.send`）；
* 未授权 → 只写 `acad_inbox_notification`（`DbInboxChannel`，S5-GW 的接口桩），一次发送都不调。

两条通道都挂在同一个 `NotificationService` 上，发送记录里 `channel` 记的是实际用了哪条。

## 8. mock 与真实系统的对接点

| 现在 | 真实系统 | 换的地方 |
| --- | --- | --- |
| `DbSubscribeStatusPort`（读 `acad_subscribe_grant`） | S3-MINI 会员小程序 v1 | `app/factory.py` 里换 adapter，接口是 `get_subscribe_status(contact_id, template_key)` |
| `DbInboxChannel`（写 `acad_inbox_notification`） | S5-GW 通知网关 | 同上，接口是 `send(contact_id, template_key, business_id, title, body)` |
| `CountingSender`（只记调用） | 微信订阅消息接口 | 换 `WeChatSubscribeSender`，注入一个发 HTTPS 的 transport |
| `acad_session` / `acad_enrollment` / `acad_camp_application` | 学院主数据 | 这三个表只读，接真实库时换成视图或查询即可 |

触发函数与测试都不直接依赖 adapter，所以替换只动 `app/factory.py` 一处。

## 9. 目录

```
app/
  config.py            模板 id 从环境变量读，缺失即失败且不回显取值
  pii.py               assert_no_pii：手机号 / 座机 / 邮箱 / 证件号 / 敏感字段名
  templates.py         七个模板的渲染，未录取分支不读内部原因
  models.py            五张表，统一七字段
  notify/
    ports.py           三个 Protocol：授权查询、订阅消息发送、站内通知
    service.py         claim_slot + NotificationService.notify
    adapters.py        接口桩与微信发送器包装
    triggers.py        六个触发点 + 两个扫描函数
  scheduler.py         每 10 分钟一次的扫描外壳
  api.py               /healthz 与两个 /internal/scans/*
  factory.py           adapter 装配（唯一需要改的对接点）
alembic/versions/0001_acad_notification_log.py   五张表 + 唯一约束
tests/                 46 条用例，按 AC 分文件
tools/                 run_checks.py（重生成证据）、negative_controls.py（反向对照）
samples/               demo_walkthrough.py（人工核对的完整流程）
docs/checks/           机器可读证据
```

## 10. 已知范围

* 微信侧的真实 HTTP 调用没有在本仓发出：`WeChatSubscribeSender` 由注入的 transport 决定，测试与
  样例都注入计数器。真实 `access_token` 的获取与刷新属于 S3-MINI 的职责，不在本单范围。
* 学院主数据（课期、报名、训练营申请）在本仓以三张表代替，接入真实库时按第 8 节替换。
* 定时任务的进程管理（守护、单实例、错过的补偿调度）不在本单范围；本仓给的是扫描与幂等语义。