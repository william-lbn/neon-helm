# NeonVM Runtime 合同的 CRD 升级

全新安装从 NeonVM Chart 的 `crds/neonvm.yaml` 创建三个 CRD。源码锁 `locks/pg17-helm-crd-source.json` 固定 Autoscaling Git 提交、三个生成文件、各自完整 spec、Chart 的 conversion webhook 与 CA 注入；标准包的 `standard-source-lock.json` 和文件目录绑定其内容。

已有集群的 Helm upgrade 会跳过 `crds/` 下的对象。对已运行且已获准维护的站点，在发行根目录按下列顺序操作。预演只读取集群，调用服务端 dry-run 验证原服务器能接受该最小变更。输出回执包含原 VM UID，保存在维护私有目录。

```sh
python3 tools/standard-neonvm-crd.py verify --autoscaling-source "$AS_CHECKOUT"
python3 tools/standard-neonvm-crd.py plan --kubeconfig "$KUBECONFIG" --out "$OP/crd-plan.json"
sha256sum "$OP/crd-plan.json"
python3 tools/standard-neonvm-crd.py apply --kubeconfig "$KUBECONFIG" --plan "$OP/crd-plan.json" --plan-sha256 "$REVIEWED_PLAN_SHA256" --out "$OP/crd-receipt.json"
```

预演核对原 VM v1 完整 schema 与受审前代或候选相等；候选在 `spec.dsgaBootstrap` 增加可选整型 `runtimeContractVersion`，取值为 0 或 1。CEL 同时冻结字段的存在性和值。原生成 schema 的其余规则继续生效。原 VM 省略该字段时，更新后继续省略。预演记录每个 VM 的 UID、bootstrap 存在性及原字段，以便更新后逐一复核。

提交使用带 UID 和 resourceVersion 前提的 JSON Patch，只向 `virtualmachines.vm.neon.tech` 指定 schema 位置添加上述属性和原 CEL。更新前后核对完整 live spec、原 webhook 和注入注解、现有 VM 身份与合同。IPPool、Migration CRD、存量 VM 和 Helm release 的 revision 沿用其原对象。本次授权的 schema 匹配成功后，相同计划可重新读回已完成状态。若其他写者在预演与提交之间更新原 CRD，请重新预演并审阅新计划。
