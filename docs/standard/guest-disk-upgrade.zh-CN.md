# 升级普通页和 HugeTLB Guest

标准目录为 PG17、PG18 各提供默认 `standard` 和显式 `guest-hugetlb`。两种类型分别使用原发行的内核和 Helper。四行的新 Compute 摘要、原盘、Harbor 清单、挂载实测和各自的 Native 清单见 `standard-source-lock.json` 的 `guestRelease` 及 `docs/standard/evidence/guest-successor`。运行中的端点保留各自冻结的创建计划。四行新盘对下一次使用对应规格创建的 VM 生效。

## 已有四行目录

由站点操作方设置 `PKG` 为校验后的解包目录，`SITE` 为原安装操作目录，`WORK` 为新建的私有工作目录。将当前 API 实际引用的 Secret 原始 `data["catalog.json"]` 解码到 `$WORK/original.json`。投影会保留原目录顺序、对象 UID、命名空间、节点和预算。

```sh
(cd "$PKG" && sha256sum --strict --quiet -c SHA256SUMS)
python3 "$PKG/tools/standard-guest-catalog.py" --package "$PKG" \
  --original "$WORK/original.json" --out "$WORK/candidate.json"
python3 "$PKG/tools/standard-control-preview.py" --package "$PKG" \
  --site-operation "$SITE" --catalog-file "$WORK/candidate.json" --out "$WORK/preview.json"
```

使用 `docs/standard` 中控制面升级合同建立原集群、两个目录、工作负载、维护窗口、证书与 SQL 见证绑定。使用同一 `preview.json`、私有合同和 `candidate.json` 运行包内 `tools/standard-control-upgrade.py` 的 apply、inspect 及维护退出步骤。以原生 Helm 回执和 SQL 读回认定站点结果。

## 全新站点

按站点填写 `profiles/standard-site/site-input.example.json`，运行包内 `standard-init.py` 生成站点输入，再使用 `standard-up.sh` 安装。节点保留 CPU 和内存来自站点实际配置。附加规格使用独立的 pilot 资格程序和真实节点、VM、PG 采样，绑定后按多规格注册流程加入。取得新端点实测前，站点资格保持待验证。
