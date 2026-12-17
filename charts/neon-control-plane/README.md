# neon-control-plane

历史静态组合兼容 Chart；当前权威 Chart 来自 Control Plane 仓库。属于 [Neon Helm](../../README.md)。

当前完整产品使用[标准部署流程](../../docs/standard/README.zh-CN.md)及显式生成的站点 values；Chart 版本以 Chart.yaml 为准。配置由 values.schema.json 校验，不跳过校验。镜像按摘要锁定，凭据通过 Secret 引用，不在默认值中放现场密码、地址或 UID。

Helm 管理常驻对象；业务运行时及原生预算由对应所有者管理。升级保持原 release 身份，未知结果按[原操作接续](../../docs/standard/故障与接续.zh-CN.md)处理。CI 负责源码、渲染和打包检查，不能替代真实业务验收。

### Compute 冷启动

站点可通过 `worker.computeStartupTimeoutSeconds` 配置创建项目、创建端点和唤醒时等待原 Compute 就绪的秒数。默认 300 秒。设值时参考该站点冷镜像拉取、初始化容器和 Guest 启动的实测时间。独立 Worker 与合并进程使用同一设置。原 VM、Owner 租约和 CPU 资格仍逐次核对。若超时，可在原实例就绪后通过控制面重试同一订单。首次 SQL 耗时单独记录。
