# Kubernetes Pod CrashLoopBackOff 与 OOMKilled 排查手册

适用场景是 Deployment 发布后，新副本持续重启、就绪副本减少或容器内存告警。本文使用示例命名空间 `payments-prod` 和服务 `checkout-api`，执行前应替换为事件对应的集群、命名空间和容器。

## 1. 确定影响面并保留现场

先记录集群上下文、故障开始时间、发布版本和可用副本数。存在多个容器时，确认发生重启的容器名称。优先读取上一轮容器日志和终止状态，再决定是否回滚发布。

```bash
NS=payments-prod
DEPLOY=checkout-api
POD=checkout-api-7b48f8f6db-x9p8l
CONTAINER=api

kubectl config current-context
kubectl -n "$NS" get deployment "$DEPLOY"
kubectl -n "$NS" get pods -l app="$DEPLOY" -o wide
kubectl -n "$NS" describe pod "$POD"
kubectl -n "$NS" logs "$POD" -c "$CONTAINER" --previous --tail=200 --timestamps
kubectl -n "$NS" logs "$POD" -c "$CONTAINER" --tail=100 --timestamps
kubectl -n "$NS" rollout history deployment/"$DEPLOY"
```

### 1.1 按终止原因和退出码定位

| 观测信号 | 常见原因 | 优先核查 |
| --- | --- | --- |
| `Waiting: CrashLoopBackOff` | 容器连续退出，kubelet 正在退避重启 | `Last State`、同一容器的上一轮日志、Pod Events |
| `OOMKilled`，常伴随退出码 `137` | 容器触及内存上限或遭遇节点内存不足 | 容器峰值、实际 limit、节点内存压力与同节点受影响副本 |
| 退出码 `137`，终止原因缺失 | 进程收到 SIGKILL | 对齐容器终止时间与节点事件、驱逐记录和应用日志 |
| `Error` / 退出码 `1` | 启动参数、挂载文件或启动依赖出错 | 发布配置差异、ConfigMap 或 Secret 引用是否存在、依赖连通性 |
| `Unhealthy` 后重启 | startup 或 liveness probe 连续失败 | 探针端口、路径、启动时间，以及错误出现的频率 |

`CrashLoopBackOff` 表示重启退避。OOM 判定应结合容器终止原因与内存证据。变更后只有新副本出现故障时，先比对新旧 ReplicaSet 的镜像、环境变量引用和资源配置。多服务同节点报错时优先检查节点。

## 2. 分辨内存不足、启动异常与探针失败

### 2.1 检查资源使用和限制

```bash
kubectl -n "$NS" top pod "$POD" --containers
kubectl -n "$NS" get deployment "$DEPLOY" -o yaml
kubectl -n "$NS" get events --field-selector "involvedObject.name=$POD" \
  --sort-by=.metadata.creationTimestamp
```

`kubectl top` 依赖 Metrics API，返回近期采样值。短时内存尖峰应查询故障前后的历史指标，按容器核对工作集、RSS、启动峰值以及并发变化。

| 参数 | 作用 | 样例值 |
| --- | --- | --- |
| `requests.cpu` / `requests.memory` | 为调度提供资源需求 | `250m` / `256Mi` |
| `limits.cpu` | 约束 CPU 使用，达到上限可能出现节流 | `1` |
| `limits.memory` | 约束容器内存使用，达到上限可能触发 OOM | `512Mi` |

以下片段位于 Deployment 的 `spec.template.spec`。落地值应根据正常负载与启动峰值校准。

```yaml
containers:
  - name: api
    image: registry.example.internal/checkout-api:2026.12.01
    resources:
      requests:
        cpu: "250m"
        memory: "256Mi"
      limits:
        cpu: "1"
        memory: "512Mi"
```

### 2.2 核对探针与启动路径

将探针失败的时间与应用开始监听的时间对齐。慢启动可用 startup probe 提供独立启动窗口。readiness probe 失败会使副本退出服务端点，liveness probe 或 startup probe 达到失败阈值会触发容器重启。

## 3. 止损与恢复确认

若故障与发布窗口高度重合且健康老版本仍可用，按发布流程回退，并核对数据迁移的向后兼容性。若确认只是内存上限不足，先核算节点剩余容量，再对一个副本验证修订值。恢复后检查 Deployment 可用副本数、重启计数增量、服务错误率和内存峰值，覆盖至少一个业务高峰窗口。

参考 [Kubernetes Pod 生命周期](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/) 和 [容器资源管理](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。
