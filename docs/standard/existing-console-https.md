# 已安装控制面的 HTTPS 激活

使用已安装站点的运维账号、同一 kubeconfig 和当前部署目录。先完成上一控制面事务的维护退出，用 `standard-console-certificate.py inspect` 确认专用证书状态为 `certificate-ready`。以下路径均为操作机绝对路径。工具与经过清单校验的候选发行包可位于不同目录。

```sh
python3 "$tools/standard-control-preview.py" --site-operation "$site" --package "$package" --console-certificate-state "$cert" --out "$preview"
```

预演逐对象审查原 Helm 清单、候选镜像及 HTTPS 配置。同一 revision 可以激活直接 HTTPS 并升级正式 API、Worker、Web 镜像。已启用 Relay 或对象服务入口的迁移应使用相应的服务事务。实际接口保留原 Service、外部 NodePort、Catalog 及其他站点配置。

按既有控制面升级合同，绑定本次 `preview.json` 原始字节 SHA256、原固定包、当前维护窗口、正向数据库迁移、原 SQL、客户端和受保护资源。另加 `"consoleCertificateState":"/absolute/path/to/certificate-operation"`。核验原状态后提交一次。

上一版经标准事务结清时，可直接生成本次私有合同。传入上一事务的 `receipt.json` 和对应原合同、实际运行的控制面发行包、这次获准的维护窗口 JSON，以及经核对的正向迁移版本数组文件。即使上一版仅切换了 Catalog，工具也会核对当时实际运行的控制面包。窗口须有独立 `reference`、`startUnix` 和 `endUnix`，含数据库迁移时同时提供 `backupReference`。

```sh
python3 "$tools/standard-console-contract.py" --previous-receipt "$previousReceipt" --previous-contract "$previousContract" --preview "$preview" --certificate-state "$cert" --effective-control-package "$originalPackage" --maintenance-file "$windowFile" --forward-migrations-file "$migrationFile" --out "$privateContractDir"
contract="$privateContractDir/contract.json"
```

```sh
upgrade() { python3 "$tools/standard-control-upgrade.py" "$@" --site-operation "$site" --package "$package" --preview "$preview" --contract "$contract"; }
upgrade apply
upgrade inspect
upgrade verify-console
```

`inspect` 回读 Helm 与当前事务。进入 `verified-ready-to-exit` 后，`verify-console` 在原公开 origin 逐连接核验原私有 CA、SAN 和专用叶证书，通过原安装 Secret 内的账号登录，验证 Cookie、用户身份、CSRF 和会话登出。使用 MFA 的原账号可传 `--mfa-code-file` 指定仅当前用户可读的本期验证码文件。成功回执只保存 UID、摘要、策略、时间和响应码。

若登录结果未知，先 `inspect` 查原 attempt。确需重试时使用 `verify-console --retry-console-attempt "$attempt"` 开始新的短期会话。该命令独立于 Helm 提交。已验证的会话回执会重复使用。出现证书、工作负载 UID、版本、运行镜像或 SQL 冲突时保留原事务和现场。

在 `maintenanceExitReady=true` 后依原运维流程退出维护，再调用 `upgrade finish --exit-receipt "$exitWitness"`。后续 `standard-branch-services.py` 可将原站点目录下 `control-upgrades/<release>-r<old>-r<new>/console/receipt.json` 作为 `consoleReceipt`。同目录 `pki/console-root.crt` 为已验证的原公开 CA。中断在退出记录与发布回执之间时，用同一退出见证再次执行 `finish`。
