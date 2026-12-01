# Nginx / API 网关 502 与 504 故障定位指南

适用于 Nginx 反向代理内部 HTTP API 时出现的 502、504 或单路由延迟上升。先记录请求 ID、UTC 时间、路由、上游实例和最近一次变更，随后按网关日志、上游日志、依赖指标的顺序追查。

## 1. 判断故障发生在哪个环节

| 网关观测 | 典型错误日志或指标 | 下一步 |
| --- | --- | --- |
| 502 且 TCP 建连失败 | `connect() failed (111: Connection refused)` | 检查上游监听端口、服务端点和近期发布 |
| 502 且连接中途关闭 | `upstream prematurely closed connection` | 用同一时刻的上游日志核查进程退出、滚动发布或连接复用 |
| 504 且连接阶段超时 | `upstream timed out ... while connecting to upstream` | 检查网络路径、网络策略、上游连接队列与实例负载 |
| 504 且等待响应头超时 | `upstream timed out ... while reading response header from upstream` | 检查应用排队、线程池、数据库连接池和依赖调用 |
| 上游直接返回 502 / 504 | 上游响应头耗时有值，上游日志存在对应错误响应 | 沿请求 ID 进入下一跳，确认最先生成错误的代理或服务 |

多次上游尝试会在 `$upstream_addr`、`$upstream_status` 等字段中形成一组值。按顺序对应地址、状态和耗时，并在网关错误日志中核实超时阶段。

### 1.1 日志排查命令

```bash
REQUEST_ID=replace-with-request-id
sudo grep -F -- "$REQUEST_ID" /var/log/nginx/api-gateway-access.log
sudo tail -n 300 /var/log/nginx/error.log |
  grep -E 'upstream timed out|connect\(\) failed|upstream prematurely closed'

# 在网关侧诊断环境探测同一上游。使用应用自己的健康检查路径。
curl --fail --show-error --silent --output /dev/null \
  --connect-timeout 3 --max-time 5 \
  --write-out 'code=%{http_code} connect=%{time_connect} first_byte=%{time_starttransfer}\n' \
  http://orders-api.example.internal:8080/healthz
```

错误日志与 access log 可按时间、路由和上游地址关联。健康检查只覆盖探测路径，还应对齐故障 API 在应用侧的延迟与依赖指标。

## 2. 核对网关时间预算

### 2.1 常见超时参数

| 参数 | 计时范围 | 示例值 |
| --- | --- | --- |
| `proxy_connect_timeout` | 网关与上游建立连接 | `3s` |
| `proxy_send_timeout` | 向上游发送请求时，两次写操作之间的间隔 | `10s` |
| `proxy_read_timeout` | 读取上游响应时，两次读操作之间的间隔 | `30s` |
| `proxy_next_upstream_timeout` | 允许转给下一上游的时间窗口 | `5s`，仅适用于启用重试的路由 |
| 调用方整体 deadline | 应用侧约定的完整请求预算，含网关和网络开销 | `35s`，按路由 SLO 设定 |

长响应可多次读出数据，因此 `proxy_read_timeout` 是读取空闲窗口。对上传、SSE 和短请求分别制定预算。上游持续慢时，应同时查看排队深度、连接池等指标，评估延长超时是否会累积更多在途请求。

### 2.2 `http` 上下文配置示例

```nginx
log_format api_timing 'rid=$request_id method=$request_method status=$status '
                      'rt=$request_time ua=$upstream_addr us=$upstream_status '
                      'uct=$upstream_connect_time uht=$upstream_header_time '
                      'urt=$upstream_response_time';

upstream orders_api {
    server orders-api.example.internal:8080;
    keepalive 32;
}

server {
    listen 8080;
    access_log /var/log/nginx/api-gateway-access.log api_timing;

    location /orders/ {
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header X-Request-ID $request_id;
        add_header X-Request-ID $request_id always;
        proxy_connect_timeout 3s;
        proxy_send_timeout 10s;
        proxy_read_timeout 30s;
        proxy_next_upstream off;
        proxy_pass http://orders_api;
    }
}
```

示例路由禁用网关重试，避免写请求被重复提交。启用重试前，应验证业务幂等性，并按路由配置重试范围和次数。改动后先运行 `nginx -t`，再按发布流程灰度加载。

## 3. 恢复确认

核对各路由和上游实例的 502/504 比例、连接耗时、响应头耗时和请求 P95。故障窗口结束后记录最先发生异常的阶段、第一条有效日志与恢复动作，保留脱敏请求 ID 及各时间点供复盘。

参考 [Nginx 反向代理指令](https://nginx.org/en/docs/http/ngx_http_proxy_module.html) 和 [Nginx Upstream 变量](https://nginx.org/en/docs/http/ngx_http_upstream_module.html)。
