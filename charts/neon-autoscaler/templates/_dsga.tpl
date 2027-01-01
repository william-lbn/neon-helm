{{- define "neon-autoscaler.dsga.agentConfig" -}}
{{- $config := .Files.Get "files/agent-config.json" | fromJson -}}
{{- if .Values.dsga.enabled -}}
{{- $a := .Values.dsga.agent -}}
{{- $dsga := dict "gatewayURL" $a.gatewayURL "managementCAFile" "/etc/neon-dsga/management/ca.crt" "projectedTokenFile" "/var/run/secrets/neon-dsga/token" "requestTimeoutSeconds" $a.requestTimeoutSeconds "computeTimeoutSeconds" $a.computeTimeoutSeconds "pollIntervalSeconds" $a.pollIntervalSeconds "prepareQualifications" $a.prepareQualifications "automaticMemory" $a.automaticMemory -}}
{{- range $key := list "cpuDemand" "cpuSamplingBudget" "cpuActions" -}}
{{- if hasKey $a $key -}}
{{- $_ := set $dsga $key (index $a $key) -}}
{{- end -}}
{{- end -}}
{{- include "neon-autoscaler.tenant.configure" (dict "agent" $a "config" $dsga) -}}
{{- if $a.prewarmOwner.publicKey -}}
{{- $_ := set $dsga "prewarmOwnerPublicKey" $a.prewarmOwner.publicKey -}}
{{- end -}}
{{- if $a.cacheShadow -}}
{{- $_ := set $dsga "cacheShadow" $a.cacheShadow -}}
{{- end -}}
{{- if $a.runtimeSelectionNamespace -}}
{{- $_ := set $dsga "runtimeSelectionNamespace" $a.runtimeSelectionNamespace -}}
{{- end -}}
{{- if $a.resourceReadSocket.enabled -}}
{{- $_ := set $dsga "resourceReadSocketPath" (printf "%s/%s" $a.resourceReadSocket.mountDirectory $a.resourceReadSocket.name) -}}
{{- end -}}
{{- if $a.controlSocket.enabled -}}
{{- $_ := set $dsga "controlSocketPath" (printf "%s/%s" $a.controlSocket.mountDirectory $a.controlSocket.name) -}}
{{- end -}}
{{- $_ := set $config "dsga" $dsga -}}
{{- end -}}
{{- $config | toPrettyJson -}}
{{- end -}}

{{- define "neon-autoscaler.dsga.schedulerConfig" -}}
{{- $config := .Files.Get "files/scheduler-plugin-config.json" | fromJson -}}
{{- if and .Values.dsga.enabled .Values.dsga.scheduler.enabled -}}
{{- $_ := set $config "dsgaHost" (dict "nodes" .Values.dsga.scheduler.nodes) -}}
{{- end -}}
{{- $config | toPrettyJson -}}
{{- end -}}

{{- define "neon-autoscaler.dsga.decimal" -}}
{{- $value := .value -}}
{{- if or (not (kindIs "string" $value)) (not (regexMatch "^[1-9][0-9]{0,19}$" (toString $value))) -}}
{{- fail "DSGA byte values must be positive canonical decimal strings, never JSON/YAML numbers" -}}
{{- end -}}
{{- if or (gt (len $value) (len .maximum)) (and (eq (len $value) (len .maximum)) (gt $value .maximum)) -}}
{{- fail "DSGA decimal exceeds its exact integer range" -}}
{{- end -}}
{{- end -}}

{{- /* Huge-page fields are exact byte strings. Zero is allowed for capacity and reservations. */ -}}
{{- define "neon-autoscaler.dsga.poolBytes" -}}
{{- if not (and (kindIs "string" .) (eq . "0")) -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" . "maximum" "9223372036854775807") -}}
{{- end -}}
{{- end -}}

{{- define "neon-autoscaler.dsga.physicalBudget" -}}
{{- $n := . -}}
{{- $p := $n.kubernetes_budget -}}
{{- if or (not (kindIs "string" $p.kubelet_version)) (not (regexMatch "^v1[.]36[.]6([+][^ \t\r\n]*)?$" $p.kubelet_version)) (ne $p.resource_semantics "kubernetes-v1.36.6-container-resource-intersection-v1") -}}
{{- fail "Host physical budget requires supported kubelet version and resource semantics" -}}
{{- end -}}
{{- range $bytes := list $p.capacity_bytes $p.allocatable_bytes $p.system_reservation_bytes -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $bytes "maximum" "9223372036854775807") -}}
{{- end -}}
{{- if or (gt (int64 $p.allocatable_bytes) (int64 $p.capacity_bytes)) (ge (int64 $p.system_reservation_bytes) (int64 $p.allocatable_bytes)) -}}
{{- fail "Host physical budget normal reservation must fit original allocatable memory" -}}
{{- end -}}
{{- /* Check each pool independently. The kubelet has already deducted pools from normal memory. */ -}}
{{- $available := dict -}}
{{- range $axis, $pools := list $p.huge_pools $n.system_huge_pools -}}
{{- if or (not (kindIs "slice" $pools)) (gt (len $pools) 16) -}}{{- fail "Host physical budget requires two explicit bounded pool vectors" -}}{{- end -}}
{{- $previous := int64 0 -}}
{{- range $pool := $pools -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $pool.page_size_bytes "maximum" "9223372036854775807") -}}
{{- $page := int64 $pool.page_size_bytes -}}
{{- if or (lt $page 4096) (le $page $previous) -}}{{- fail "Host physical budget requires strictly ordered page sizes of at least 4096 bytes" -}}{{- end -}}
{{- $factor := $page -}}
{{- range until 62 -}}
{{- if eq (mod $factor 2) 0 -}}{{- $factor = div $factor 2 -}}{{- end -}}
{{- end -}}
{{- if ne $factor 1 -}}{{- fail "Host physical budget requires power-of-two page sizes" -}}{{- end -}}
{{- $previous = $page -}}
{{- if eq $axis 0 -}}
{{- include "neon-autoscaler.dsga.poolBytes" $pool.capacity_bytes -}}
{{- include "neon-autoscaler.dsga.poolBytes" $pool.allocatable_bytes -}}
{{- $capacity := int64 $pool.capacity_bytes -}}{{- $alloc := int64 $pool.allocatable_bytes -}}
{{- if or (ne (mod $capacity $page) 0) (ne (mod $alloc $page) 0) (gt $alloc $capacity) -}}
{{- fail "Host physical budget requires page-aligned capacity and allocatable bytes" -}}
{{- end -}}
{{- $_ := set $available $pool.page_size_bytes $alloc -}}
{{- else -}}
{{- include "neon-autoscaler.dsga.poolBytes" $pool.bytes -}}
{{- $bytes := int64 $pool.bytes -}}
{{- if or (not (hasKey $available $pool.page_size_bytes)) (ne (mod $bytes $page) 0) (gt $bytes (index $available $pool.page_size_bytes)) -}}
{{- fail "Host physical budget system reservation must fit a matching original page pool" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{/* CPU 观测和调额共用进程预算。站点只声明节奏，不声明用户的 CPU 档位。 */}}
{{- define "neon-autoscaler.dsga.cpuGuard" -}}
{{- $d := .Values.dsga -}}
{{- $agent := $d.agent -}}
{{- if or (hasKey $agent "cpuDemand") (hasKey $agent "cpuSamplingBudget") (hasKey $agent "cpuActions") -}}
{{- if not (and $d.enabled $agent.runtimeSelectionNamespace $agent.resourceReadSocket.enabled $agent.cpuDemand $agent.cpuSamplingBudget) -}}
{{- fail "CPU observation requires DSGA, platform runtime selection, a resource reader, demand and a shared budget" -}}
{{- end -}}
{{- $policy := $agent.cpuDemand -}}
{{- $budget := $agent.cpuSamplingBudget -}}
{{- $poll := int64 $agent.pollIntervalSeconds -}}
{{- $interval := int64 $policy.sampleIntervalSeconds -}}
{{- $read := int64 $policy.maximumReadSeconds -}}
{{- $grow := int64 $policy.growWindowSeconds -}}
{{- if or (gt $poll $interval) (lt (int64 $policy.maximumSampleGapSeconds) (add $interval (mul 2 $read) $poll)) -}}
{{- fail "CPU interval cannot cover the polling cadence and both reads" -}}
{{- end -}}
{{- if or (lt $grow $interval) (le (int64 $policy.shrinkWindowSeconds) $grow) (lt (int64 $policy.cooldownSeconds) $interval) (ge (int64 $policy.shrinkThresholdPermille) (int64 $policy.growThresholdPermille)) -}}
{{- fail "Inconsistent CPU demand thresholds or windows" -}}
{{- end -}}
{{- $start := int64 $budget.minStartIntervalSeconds -}}
{{- if or (lt $start 1) (gt $start $interval) (gt (int64 $budget.maxConcurrent) (add 1 (div (sub $read 1) $start))) -}}
{{- fail "CPU sampling concurrency or spacing exceeds the shared budget" -}}
{{- end -}}
{{- if and $agent.cpuActions $agent.cpuActions.enabled (le $read $poll) -}}
{{- fail "CPU actions need time for the serial Owner check within the same read deadline" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "neon-autoscaler.dsga.guard" -}}
{{- include "neon-autoscaler.dsga.cpuGuard" . -}}
{{- include "neon-autoscaler.tenant.guard" . -}}
{{- $d := .Values.dsga -}}
{{- if ne (int $d.pgVersion) 17 -}}{{- fail "DSGA qualification is PG17 only" -}}{{- end -}}
{{- $resource := $d.agent.resourceReadSocket -}}
{{- $control := $d.agent.controlSocket -}}
{{- if and $d.agent.cacheShadow (not $d.enabled) -}}
{{- fail "Cache shadow observation requires DSGA enabled" -}}
{{- end -}}
{{- if $d.agent.runtimeSelectionNamespace -}}
{{- if or (not $d.enabled) (not $resource.enabled) (eq $d.agent.runtimeSelectionNamespace $d.vmNamespace) -}}
{{- fail "Dynamic runtime selection requires a separate platform namespace and original resource reader" -}}
{{- end -}}
{{- end -}}

{{- if and $control.enabled (not $d.enabled) -}}{{- fail "Agent full control socket requires DSGA enabled" -}}{{- end -}}
{{- if $control.enabled -}}
{{- range $directory := list $control.hostDirectory $control.mountDirectory -}}
{{- if or (not (kindIs "string" $directory)) (not (regexMatch "^/run/neon-dsga-[A-Za-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9_.-]+)*$" (toString $directory))) (regexMatch "(^|/)\\.\\.?(/|$)" (toString $directory)) -}}
{{- fail "Agent full control socket requires canonical private /run/neon-dsga-* directories" -}}{{- end -}}
{{- end -}}
{{- if or (not (kindIs "string" $control.name)) (not (regexMatch "^[A-Za-z0-9][A-Za-z0-9_.-]*[.]sock$" (toString $control.name))) (gt (len (printf "%s/%s" $control.mountDirectory $control.name)) 100) -}}
{{- fail "Agent full control socket requires a short original socket filename" -}}{{- end -}}
{{- if $resource.enabled -}}
{{- if or (eq $control.hostDirectory $resource.hostDirectory) (hasPrefix (printf "%s/" $control.hostDirectory) $resource.hostDirectory) (hasPrefix (printf "%s/" $resource.hostDirectory) $control.hostDirectory) (eq $control.mountDirectory $resource.mountDirectory) (hasPrefix (printf "%s/" $control.mountDirectory) $resource.mountDirectory) (hasPrefix (printf "%s/" $resource.mountDirectory) $control.mountDirectory) -}}
{{- fail "Agent full control and resource-read socket directories must be separate and non-overlapping" -}}{{- end -}}
{{- end -}}
{{- end -}}

{{- if and $resource.enabled (not $d.enabled) -}}{{- fail "Agent resource-read socket requires DSGA enabled" -}}{{- end -}}
{{- if $resource.enabled -}}
{{- range $directory := list $resource.hostDirectory $resource.mountDirectory -}}
{{- if or (not (kindIs "string" $directory)) (not (regexMatch "^(/[A-Za-z0-9_.-]+)+$" (toString $directory))) (regexMatch "(^|/)\\.\\.?(/|$)" (toString $directory)) -}}
{{- fail "Agent resource-read socket requires canonical absolute private directories" -}}{{- end -}}
{{- end -}}
{{- if or (not (kindIs "string" $resource.name)) (not (regexMatch "^[A-Za-z0-9][A-Za-z0-9_.-]*[.]sock$" (toString $resource.name))) (gt (len (printf "%s/%s" $resource.mountDirectory $resource.name)) 100) -}}
{{- fail "Agent resource-read socket requires a short original socket filename" -}}{{- end -}}
{{- end -}}
{{- if $d.enabled -}}
{{- if .Values.compatibility.allowUntestedKubernetes -}}
{{- fail "DSGA forbids compatibility.allowUntestedKubernetes" -}}{{- end -}}
{{- $minor := trimSuffix "+" (toString .Capabilities.KubeVersion.Minor) -}}
{{- if ne $minor (toString .Values.compatibility.expectedKubernetesMinor) -}}
{{- fail "DSGA Kubernetes minor must match the explicitly configured actual target" -}}{{- end -}}
{{- $a := $d.agent -}}
{{- if or (not (regexMatch "^https://[A-Za-z0-9.-]+(:[1-9][0-9]{0,4})?/?$" $a.gatewayURL)) (not $a.managementCASecret) -}}
{{- fail "DSGA requires a trusted HTTPS gateway root URL and existing public management CA Secret" -}}
{{- end -}}
{{- if ne $a.tokenAudience "neon-dsga-credential-broker" -}}{{- fail "DSGA projected token must use the dedicated credential-broker audience" -}}{{- end -}}
{{- if or (lt (int $a.requestTimeoutSeconds) 1) (gt (int $a.requestTimeoutSeconds) 30) (lt (int $a.computeTimeoutSeconds) 90) (gt (int $a.computeTimeoutSeconds) 120) (lt (int $a.pollIntervalSeconds) 1) (gt (int $a.pollIntervalSeconds) 60) (lt (int $a.tokenExpirationSeconds) 600) (gt (int $a.tokenExpirationSeconds) 3600) -}}
{{- fail "DSGA timeouts/token lifetime exceed bounded runtime contracts" -}}{{- end -}}
{{- $expected := $d.hostIdentities | default dict -}}
{{- if not (kindIs "map" $expected) -}}{{- fail "DSGA hostIdentities must be an explicit observed Node UID map" -}}{{- end -}}
{{- if or (lt (len $expected) 1) (gt (len $expected) 16) -}}{{- fail "DSGA hostIdentities requires 1..16 explicit observed Nodes" -}}{{- end -}}
{{- range $name, $uid := $expected -}}
{{- if or (gt (len $name) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)*$" $name)) (not (kindIs "string" $uid)) (not (regexMatch "^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$" (toString $uid))) -}}
{{- fail "DSGA hostIdentities requires DNS Node names and observed UUIDs" -}}{{- end -}}
{{- end -}}
{{- $seen := dict -}}{{- $domains := dict -}}{{- $leaseUIDs := dict -}}
{{- if ne (len $d.scheduler.nodes) (len $expected) -}}{{- fail "DSGA Host domains must exactly cover hostIdentities with explicit Node/Lease/profile/system-budget inputs" -}}{{- end -}}
{{- range $n := $d.scheduler.nodes -}}
{{- $name := $n.binding.node_name -}}
{{- if or (not (hasKey $expected $name)) (hasKey $seen $name) (ne $n.binding.node_uid (index $expected $name)) -}}
{{- fail "DSGA Host Node identity must match the explicit observed hostIdentities map exactly once" -}}{{- end -}}
{{- $_ := set $seen $name true -}}
{{- if or (not $n.binding.namespace) (not $n.binding.lease_name) (not $n.binding.lease_uid) -}}{{- fail "DSGA Host domains require actual original Lease identity; Helm never invents or creates it" -}}{{- end -}}
{{- $domain := printf "%s/%s" $n.binding.namespace $n.binding.lease_name -}}
{{- if or (hasKey $domains $domain) (hasKey $leaseUIDs $n.binding.lease_uid) -}}{{- fail "DSGA Host Lease domains and original UIDs must be distinct" -}}{{- end -}}
{{- $_ := set $domains $domain true -}}{{- $_ := set $leaseUIDs $n.binding.lease_uid true -}}
{{- if or (not $n.profile.id) (ne $n.profile.scheduler_name "autoscale-scheduler") -}}{{- fail "DSGA Host profile must be explicit for autoscale-scheduler" -}}{{- end -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $n.system_bytes "maximum" "18446744073709551615") -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $n.profile.vm_overhead_bytes "maximum" "18446744073709551615") -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $n.profile.pod_overhead_bytes "maximum" "18446744073709551615") -}}
{{- /* 显式 Host K8s 容量策略不是全 Host 内核物理认证；Guest 资格另行完整核验。 */ -}}
{{- if and (hasKey $n "placement_floor_upgrade_mode") (or (ne $n.placement_floor_upgrade_mode "original-ordinary-placement-snapshot-v1") (hasKey $n "cpu_accounting_upgrade_mode") (hasKey $n "memory_accounting_upgrade_mode") (hasKey $n.profile "cpu_accounting_version") (hasKey $n.profile "host_memory_accounting_version") (not (hasKey $n "kubernetes_budget"))) -}}{{- fail "Original ordinary placement transition requires an existing memory-only profile and budget" -}}{{- end -}}
{{- if and (hasKey $n "cpu_accounting_upgrade_mode") (or (ne $n.cpu_accounting_upgrade_mode "original-placement-snapshot-v1") (not (hasKey $n.profile "cpu_accounting_version")) (not (hasKey $n "kubernetes_budget"))) -}}{{- fail "Existing Host upgrade requires original placement snapshot and CPU policy" -}}{{- end -}}
{{- $physical := hasKey $n.profile "host_memory_accounting_version" -}}
{{- if $physical -}}
{{- if or (ne (toString $n.profile.host_memory_accounting_version) "1") (not (hasKey $n.profile "cpu_accounting_version")) (not (hasKey $n "kubernetes_budget")) (not (hasKey $n "system_huge_pools")) -}}
{{- fail "Host physical budget requires the original CPU profile, budget and system pools" -}}
{{- end -}}
{{- if and (hasKey $n "memory_accounting_upgrade_mode") (ne $n.memory_accounting_upgrade_mode "original-physical-placement-snapshot-v1") -}}
{{- fail "Host physical budget requires the original physical placement snapshot for upgrades" -}}
{{- end -}}
{{- else if or (hasKey $n "system_huge_pools") (hasKey $n "memory_accounting_upgrade_mode") -}}
{{- fail "Historical Host profiles cannot set physical system reservations or upgrades" -}}
{{- end -}}
{{- if hasKey $n "kubernetes_budget" -}}
{{- $p := $n.kubernetes_budget -}}
{{- $cpu := hasKey $n.profile "cpu_accounting_version" -}}
{{- if or (not $p) (ne (int $p.protocol_version) (ternary 3 (ternary 2 1 $cpu) $physical)) (ne $p.scope "kubernetes-node-memory-budget-v1") (ne $p.node_name $name) (ne $p.node_uid $n.binding.node_uid) (ne $p.system_reservation_bytes $n.system_bytes) -}}
{{- fail "DSGA Kubernetes budget must match the explicit original Node and system reservation" -}}
{{- end -}}
{{- range $bytes := list $p.capacity_bytes $p.allocatable_bytes $p.system_reservation_bytes -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $bytes "maximum" "18446744073709551615") -}}
{{- end -}}
{{- /* Profile 为 Go 固定 struct 字段顺序；不可对 map toJson 后改变摘要合同。 */ -}}
{{- $profileRaw := printf "{\"id\":%s,\"scheduler_name\":%s,\"vm_overhead_bytes\":%s,\"pod_overhead_bytes\":%s}" (toJson $n.profile.id) (toJson $n.profile.scheduler_name) (toJson $n.profile.vm_overhead_bytes) (toJson $n.profile.pod_overhead_bytes) -}}
{{- if $cpu -}}
{{- range $m := list $p.capacity_cpu_millicores $p.allocatable_cpu_millicores $n.profile.system_cpu_millicores -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $m "maximum" "9223372036854775807") -}}
{{- end -}}
{{- if or (ne (int $n.profile.cpu_accounting_version) 1) (gt (int64 $p.allocatable_cpu_millicores) (int64 $p.capacity_cpu_millicores)) (ge (int64 $n.profile.system_cpu_millicores) (int64 $p.allocatable_cpu_millicores)) -}}{{- fail "Host CPU reserve exceeds its original capacity" -}}{{- end -}}
{{- $profileRaw = printf "{\"cpu_accounting_version\":1,\"system_cpu_millicores\":%s,%s" (toJson $n.profile.system_cpu_millicores) (trimPrefix "{" $profileRaw) -}}
{{- end -}}
{{- if $physical -}}
{{- include "neon-autoscaler.dsga.physicalBudget" $n -}}
{{- $profileRaw = printf "{\"host_memory_accounting_version\":1,%s" (trimPrefix "{" $profileRaw) -}}
{{- else if or (hasKey $p "huge_pools") (hasKey $p "resource_semantics") (hasKey $p "kubelet_version") -}}
{{- fail "Historical Kubernetes policies cannot set physical memory fields" -}}
{{- end -}}
{{- if ne $p.profile_sha256 (sha256sum $profileRaw) -}}{{- fail "DSGA Kubernetes budget must match the original Host profile SHA256" -}}{{- end -}}
{{- /* Capacity/Allocatable 的实际 Node 漂移与防超卖算术由 AS 生产入口核验。 */ -}}
{{- end -}}
{{- end -}}
{{- range $vmUID, $p := $a.automaticMemory -}}
{{- if not (hasKey $a.prepareQualifications $vmUID) -}}{{- fail "Automatic DSGA memory requires the same original VM UID qualification" -}}{{- end -}}
{{- if or (lt (int $p.maximumSampleGapSeconds) (int $p.sampleIntervalSeconds)) (lt (int $p.growWindowSeconds) (int $p.sampleIntervalSeconds)) (le (int $p.shrinkWindowSeconds) (int $p.growWindowSeconds)) (lt (int $p.cooldownSeconds) (int $p.sampleIntervalSeconds)) (ge (int $p.shrinkThresholdPermille) (int $p.growThresholdPermille)) (ge (int $p.growThresholdPermille) (int $p.emergencyThresholdPermille)) -}}
{{- fail "Automatic DSGA memory windows/thresholds violate the source policy ordering" -}}{{- end -}}
{{- $lastMemory := "" -}}{{- $lastBuffers := 0 -}}
{{- range $t := $p.targets -}}
{{- include "neon-autoscaler.dsga.decimal" (dict "value" $t.vmMemoryBytes "maximum" "9223372036854775807") -}}
{{- if $lastMemory -}}
{{- if or (lt (len $t.vmMemoryBytes) (len $lastMemory)) (and (eq (len $t.vmMemoryBytes) (len $lastMemory)) (lt $t.vmMemoryBytes $lastMemory)) (lt (int $t.buffers) $lastBuffers) (and (eq $t.vmMemoryBytes $lastMemory) (eq (int $t.buffers) $lastBuffers)) -}}
{{- fail "Automatic DSGA memory targets must be exact ordered non-reversing specifications" -}}{{- end -}}
{{- end -}}
{{- $lastMemory = $t.vmMemoryBytes -}}{{- $lastBuffers = int $t.buffers -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
