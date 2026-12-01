import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

_SERVICES = (
    (
        "checkout-api",
        "支付平台组",
        "#oncall-payments",
        "tier-1",
        "k8s_pod_crashloop_runbook.md",
        "Kubernetes 上的支付结账与收银台接口。",
    ),
    (
        "orders-api",
        "订单平台组",
        "#oncall-orders",
        "tier-1",
        "nginx_gateway_502_504_guide.md",
        "由 Nginx 网关代理的订单写入与查询服务。",
    ),
    (
        "billing-db",
        "数据库可靠性组",
        "#oncall-database",
        "tier-1",
        "postgresql_connection_pool_sop.md",
        "通过 PgBouncer 提供账单写入与对账查询。",
    ),
)

_INCIDENTS = (
    (
        "INC-2026-001",
        "checkout-api",
        "open",
        "P1",
        "结账服务发布后新副本持续重启",
        "CrashLoopBackOff OOMKilled 137",
        "发布后新副本因 OOMKilled 多次重启，就绪副本下降，部分结账请求超时。",
        "已暂停发布。值班人员正在核对上一轮容器日志、内存峰值和节点内存压力。",
        "2026-11-30T01:12:00Z",
        "2026-11-30T01:28:00Z",
    ),
    (
        "INC-2026-002",
        "orders-api",
        "open",
        "P1",
        "订单网关在流量高峰返回 504",
        "504 upstream timed out proxy_read_timeout",
        "网关等待上游响应头超时，上游连接正常，订单查询 P95 随并发上涨。",
        "已限流低优先级查询。网关和订单值班组正按请求 ID 对齐日志。",
        "2026-11-29T11:52:00Z",
        "2026-11-29T12:06:00Z",
    ),
    (
        "INC-2026-003",
        "billing-db",
        "mitigated",
        "P2",
        "账单批处理占满连接池",
        "PgBouncer cl_waiting idle in transaction pg_stat_activity",
        "批处理与账单查询重叠，PgBouncer 等待连接增加，出现长时间空闲事务。",
        "已暂停对账批次，连接等待回落。应用负责人正在排查事务持有时间。",
        "2026-11-28T17:20:00Z",
        "2026-11-28T17:42:00Z",
    ),
    (
        "INC-2026-004",
        "checkout-api",
        "resolved",
        "P2",
        "启动探针误判导致副本重启",
        "CrashLoopBackOff Unhealthy startup probe",
        "缓存预热延长启动时间，新版本副本的探针连续失败。",
        "调整启动探针窗口并灰度验证。副本就绪与重启计数恢复基线。",
        "2026-11-10T03:00:00Z",
        "2026-11-10T04:05:00Z",
    ),
    (
        "INC-2026-005",
        "orders-api",
        "resolved",
        "P2",
        "滚动发布期间网关间歇返回 502",
        "502 upstream prematurely closed connection",
        "部分实例在连接未排空时退出，对应请求在网关返回 502。",
        "修正发布时的连接排空流程。灰度发布后 502 比例恢复基线。",
        "2026-11-04T10:08:00Z",
        "2026-11-04T10:56:00Z",
    ),
    (
        "INC-2026-006",
        "billing-db",
        "resolved",
        "P3",
        "历史账单查询被阻塞事务拖慢",
        "pg_stat_activity pg_blocking_pids lock wait",
        "导出任务的长事务持有锁，账单查询等待时间升高。",
        "取消阻塞查询并拆分导出批次。查询延迟和锁等待恢复基线。",
        "2026-10-24T02:35:00Z",
        "2026-10-24T03:20:00Z",
    ),
)


def init_sample_db(db_path: str | Path, overwrite: bool = False) -> Path:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        if overwrite:
            connection.execute("DROP TABLE IF EXISTS incidents")
            connection.execute("DROP TABLE IF EXISTS services")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS services (
                service TEXT PRIMARY KEY NOT NULL,
                owner TEXT NOT NULL,
                oncall_channel TEXT NOT NULL,
                tier TEXT NOT NULL,
                runbook_hint TEXT NOT NULL,
                description TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS incidents (
                incident_id TEXT PRIMARY KEY NOT NULL,
                service TEXT NOT NULL REFERENCES services(service),
                status TEXT NOT NULL CHECK (status IN ('open', 'mitigated', 'resolved')),
                severity TEXT NOT NULL CHECK (severity IN ('P1', 'P2', 'P3')),
                title TEXT NOT NULL,
                error_signal TEXT NOT NULL,
                summary TEXT NOT NULL,
                resolution TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        connection.executemany(
            """INSERT INTO services (service, owner, oncall_channel, tier, runbook_hint, description)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(service) DO NOTHING""",
            _SERVICES,
        )
        connection.executemany(
            """INSERT INTO incidents (
                   incident_id, service, status, severity, title, error_signal, summary,
                   resolution, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(incident_id) DO NOTHING""",
            _INCIDENTS,
        )
    return path


class ReadOnlyTicketStore:
    def __init__(self, db_path: str | Path) -> None:
        self._uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            yield connection

    def list_incidents(
        self, service: str | None = None, status: str | None = None, limit: int = 5
    ) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM incidents
                   WHERE (? IS NULL OR service = ?) AND (? IS NULL OR status = ?)
                   ORDER BY created_at DESC, incident_id DESC LIMIT ?""",
                (service, service, status, status, limit),
            )
            return [dict(row) for row in rows]

    def get_incident_detail(self, incident_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def get_service_owner(self, service: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM services WHERE service = ?", (service,)
            ).fetchone()
            return dict(row) if row is not None else None

    def known_services(self) -> list[str]:
        with self._connect() as connection:
            return [
                row["service"]
                for row in connection.execute(
                    "SELECT service FROM services ORDER BY service"
                )
            ]

    def counts(self) -> tuple[int, int]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT (SELECT COUNT(*) FROM services) AS service_count,
                          (SELECT COUNT(*) FROM incidents) AS incident_count"""
            ).fetchone()
            return row["service_count"], row["incident_count"]
