# 历史分支恢复

标准新装的站点输入可声明 `"pitrEnabled": true`。默认沿用发行配置，当前默认关闭。标准安装在绑定存储和计算目录、开启资源创建时一并启用该设置。启动依赖尚未就绪时仍沿用原预检条件。

已有站点使用兼容发行中的 `standard-control-preview.py --enable-pitr`。此预演保持原 Chart、API/Worker/Web 镜像、运行目录和资源身份，独立切换 API 与 Worker 的历史恢复设置。使用与上一已结清事务一致的受保护资源和原 SQL 见证，另开维护窗口，并在维护合同声明布尔值 `"enablePitr": true`。由原 `standard-control-upgrade.py` 执行和结清。未加入原合同的操作会被拒绝。运行后核对 API 和 Worker 的真实 Pod 环境、实际 Helm 编号、旧数据和原 SQL。

恢复窗口由项目原 StorageController 及对应时间线提供。按保留 LSN 和时间戳检查，恢复操作创建独立时间线，并沿项目冻结的存储租户执行。通过页面和公开 TLS SQL 实测之前，应把新站点的历史恢复业务资格标记为待验证。
