# Realtime 标准站点

标准安装默认关闭 Realtime。启用时在站点输入声明 HTTPS Console 和并发预算。该入口同时为普通应用提供 `/realtime/v1/` 的流式访问，直接使用 Console 相同的可信地址。示例值应按站点的资源容量和 WAL 保留目标确定。

```json
{
  "consolePublicOrigin": "https://console.neon.example",
  "realtime": {
    "sourceLimit": 8,
    "subscriptionLimit": 128,
    "slotWALKeepMiB": 128
  }
}
```

该配置需要控制面 HTTPS、Secure Cookie、独立 Worker 和原 SQL Proxy 的 `verify-full`。当站点同时开放 S3，两个服务使用同一站点 Backend 密钥环，并按各自凭据类型和范围授权。仅启用 Realtime 时由安装器创建独立的站点密钥环。逻辑复制凭据由 Worker 管理，存放在由工作负载命名空间派生的专属命名空间。API 只能读取该命名空间的凭据。备份和清理操作使用原安装收据中的命名空间 UID。

并发限制控制可运行的逻辑源和同时连接的订阅。WAL 预算进入每个新生 PG17、PG18 Writer 的冻结发行计划，启动时成为 `max_slot_wal_keep_size`。分支管理员应先确认原 Writer 的有限预算和受控 Publication，再通过公开 API 配置来源和查询。历史计划中的预算随该计划保留。历史 Writer 没有预算时，来源注册会返回 `realtime_wal_budget_required`，应使用已获批准且带预算的 Writer 再执行验收。

安装完成后，从真实 HTTPS Console 创建各版本的测试项目和普通应用凭据。为同一业务订单记录来源、查询、首次下单事件、带游标重连、撤权后的流关闭、异分支拒绝和限额结果。现场卸载时保留 `standard-up.sh` 的原操作目录，并以 `standard-clean.sh SITE_JSON CLEAN_STATE EXACT_SITE_NAME --erase-data --install-state ORIGINAL_OPERATION_DIRECTORY/install` 关联安装收据。复装后检查新凭据和专属命名空间的 UID，重跑 PG17/PG18 的实际业务链。
