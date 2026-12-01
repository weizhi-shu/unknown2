# PostgreSQL 连接池打满与慢查询应急 SOP

适用于应用获取连接超时、PgBouncer 等待增加、PostgreSQL 拒绝连接或查询延迟突增。值班人员应先区分应用连接池、本地 PgBouncer 和数据库实例三个排队点，并让应用与数据库负责人共享同一时间窗口。

## 1. 确定第一个饱和点

| 指标或参数 | 样例预警条件 | 排查方向 |
| --- | --- | --- |
| 应用连接池使用率与获取连接 P95 | 超过 85% 且 P95 超过 200 ms，持续 5 分钟 | 检查事务持有时长、连接泄漏和实例扩缩容 |
| PgBouncer `cl_waiting` / `maxwait` | 持续 1 分钟有等待，且最老等待超过 2 秒 | 按数据库和用户检查池容量及后端处理时间 |
| PostgreSQL 普通连接使用率 | 超过可用普通连接预算的 80% | 预留管理员连接，按业务拆分连接占用 |
| 长查询 / `idle in transaction` | 交互 API 查询或空闲事务超过 30 秒 | 对齐锁等待、事务起点和应用超时 |
| 业务请求延迟 P95 | 超过该路由 SLO 持续 5 分钟 | 对齐数据库等待事件与应用重试量 |

阈值用于初始告警演练。生产值需按交互业务、批处理窗口与容量压测校准。

### 1.1 检查 PgBouncer 与数据库连接

在 PgBouncer 的管理数据库 `pgbouncer` 上执行 `SHOW POOLS;` 和 `SHOW STATS;`。按业务池比较 `cl_waiting`、`sv_active`、`sv_idle` 和 `maxwait`。数据库侧使用已有的监控账号，经批准的管理连接直连受影响实例。

```sql
SHOW max_connections;
SHOW superuser_reserved_connections;

SELECT datname, application_name, state, count(*) AS connections
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY datname, application_name, state
ORDER BY connections DESC
LIMIT 20;
```

### 1.2 定位长事务、慢查询与锁等待

```sql
SELECT pid, application_name, state,
       now() - xact_start AS xact_age,
       CASE WHEN state = 'active' THEN now() - query_start END AS query_age,
       wait_event_type, wait_event,
       pg_blocking_pids(pid) AS blockers
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND datname = current_database()
  AND pid <> pg_backend_pid()
  AND (state IN ('active', 'idle in transaction', 'idle in transaction (aborted)'))
ORDER BY xact_age DESC NULLS LAST, query_age DESC NULLS LAST
LIMIT 20;
```

阻塞列表非空时，沿 PID 找到上游持锁事务和应用所有者。无锁阻塞且耗时升高时，再检查磁盘 I/O、CPU 和查询计划是否在本次发布后变化。已开启 `pg_stat_statements` 的实例可按总执行时间和调用次数定位高负载查询。

## 2. 按证据止损

### 2.1 控制并发与事务持有时间

优先暂停低优先级批任务或降低应用并发，给在线请求释放连接与数据库资源。对近期变更引起的慢查询，可回退低效查询或相关功能。需要取消查询或终止后端时，由数据库和业务负责人先确认 PID、事务归属及回滚影响。

### 2.2 PgBouncer 示例配置

```ini
[databases]
orders = host=pg-orders.example.internal port=5432 dbname=orders

[pgbouncer]
pool_mode = transaction
max_client_conn = 300
default_pool_size = 20
max_db_connections = 40
reserve_pool_size = 5
reserve_pool_timeout = 2
query_wait_timeout = 5
server_idle_timeout = 60
```

`default_pool_size` 以数据库与用户组合为单位。配置多个 PgBouncer 实例时，每个实例的 `max_db_connections` 分别生效。实例上限与直连连接相加后应低于 PostgreSQL 普通连接预算，并保留监控、管理与其他服务所需容量。切换事务池前，验证会话级状态、临时表和驱动的 prepared statement 策略。

## 3. 恢复与复盘

确认连接池排队和获取连接超时恢复至基线，检查长事务数量、锁等待、查询 P95 与业务错误率。分批恢复限流或暂停的任务，每批观察连接数和等待时间再继续。事后记录饱和的首个环节、各层连接上限和恢复阈值。

参考 [PostgreSQL 活动统计](https://www.postgresql.org/docs/current/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW) 和 [PgBouncer 配置](https://www.pgbouncer.org/config.html)。
