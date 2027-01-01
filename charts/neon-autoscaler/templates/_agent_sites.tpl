{{/* Derive filenames from the trusted map. No path, URL or key material from a VM is used. */}}
{{- define "neon-autoscaler.tenant.dir" -}}
{{- printf "/etc/neon-dsga/tenant-ca/%s" . -}}
{{- end -}}

{{- define "neon-autoscaler.tenant.volume" -}}
{{- printf "dsga-tenant-%s" (sha256sum . | trunc 32) -}}
{{- end -}}

{{- define "neon-autoscaler.tenant.configure" -}}
{{- $sites := dict -}}
{{- range $ns, $site := .agent.tenantSites -}}
{{- $entry := pick $site "namespaceUID" "gatewayService" "runtimeSelectionNamespace" "prewarmOwnerPublicKey" -}}
{{- $_ := set $entry "managementCAFile" (printf "%s/ca.crt" (include "neon-autoscaler.tenant.dir" $ns)) -}}
{{- $_ := set $sites $ns $entry -}}
{{- end -}}
{{- if $sites -}}
{{- $_ := set .config "tenantSites" $sites -}}
{{- if .agent.legacySiteNamespace -}}
{{- $_ := set .config "legacySiteNamespace" .agent.legacySiteNamespace -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* One read-only source must provide the originally configured public CA.
     Require the same Secret reference or the exact digest of the previous public mount. Never look up Secret payloads. */}}
{{- define "neon-autoscaler.tenant.existingCA" -}}
{{- $config := .config -}}
{{- $tenant := .tenant -}}
{{- $site := .site -}}
{{- $pod := .pod -}}
{{- $file := .file -}}
{{- $matches := list -}}
{{- $paths := list -}}
{{- range $container := $pod.containers -}}
{{- if eq $container.name "autoscaler-agent" -}}
{{- range $mount := $container.volumeMounts -}}
{{- $dir := printf "%s/" (trimSuffix "/" $mount.mountPath) -}}
{{- if or (eq $mount.mountPath $file) (hasPrefix $dir $file) -}}
{{- $paths = append $paths $mount.name -}}
{{- if or (not $mount.readOnly) $mount.subPathExpr -}}{{- fail "Tenant CA requires an unambiguous read-only source" -}}{{- end -}}
{{- $relative := trimPrefix $dir $file -}}
{{- if eq $mount.mountPath $file -}}
{{- $relative = required "Tenant CA file mount requires an explicit subPath" $mount.subPath -}}
{{- else if $mount.subPath -}}
{{- $relative = printf "%s/%s" $mount.subPath $relative -}}
{{- end -}}
{{- range $v := $pod.volumes -}}
{{- if eq $v.name $mount.name -}}
{{- $sources := list -}}
{{- if $v.configMap -}}
{{- /* The previous chart projected the public PEM from the release's config volume.
       Only transition that exact key to its content-addressed immutable Secret.
       The installer creates and verifies the object before requesting the upgrade. */ -}}
{{- $key := printf "%s.crt" $tenant -}}
{{- if or (ne $v.configMap.name $config.metadata.name) $v.configMap.optional $v.configMap.items $mount.subPath (ne $mount.mountPath "/etc/autoscaler-agent-config") (ne $relative $key) -}}
{{- fail "Existing tenant CA ConfigMap mount differs" -}}
{{- end -}}
{{- $pem := required "Missing original tenant public CA" (index $config.data $key) -}}
{{- if not (regexMatch "^(-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+\n-----END CERTIFICATE-----(\n|$))+$" $pem) -}}
{{- fail "Expected one public CA certificate in original tenant config" -}}
{{- end -}}
{{- $identity := printf "%s\n%s\n%s" $tenant $site.namespaceUID $pem | sha256sum -}}
{{- $matches = append $matches (list (printf "dsga-ca-%s" (trunc 54 $identity)) "ca.crt") -}}
{{- else if $v.secret -}}
{{- $sources = append $sources (dict "name" $v.secret.secretName "items" $v.secret.items) -}}
{{- else if $v.projected -}}
{{- range $projection := $v.projected.sources -}}
{{- if not $projection.secret -}}{{- fail "Mixed projected tenant CA source cannot be verified" -}}{{- end -}}
{{- $sources = append $sources $projection.secret -}}
{{- end -}}
{{- end -}}
{{- range $source := $sources -}}
{{- if $source.items -}}
{{- range $item := $source.items -}}
{{- if eq $relative $item.path -}}
{{- $matches = append $matches (list $source.name $item.key) -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- $matches = append $matches (list $source.name $relative) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if or (ne (len $paths) 1) (not (deepEqual $matches (list (list .site.managementCASecret .site.managementCAKey)))) -}}
{{- fail "Existing tenant CA source differs from the explicit Secret projection" -}}
{{- end -}}
{{- end -}}

{{- define "neon-autoscaler.tenant.upgrade" -}}
{{- $cm := lookup "v1" "ConfigMap" "kube-system" "autoscaler-agent-config" -}}
{{- $ds := lookup "apps/v1" "DaemonSet" "kube-system" "autoscaler-agent" -}}
{{- if not (and $cm $ds) -}}{{- fail "Agent upgrade requires the original objects and server-side lookup" -}}{{- end -}}
{{- range $name, $obj := dict "autoscaler-agent-config" $cm "autoscaler-agent" $ds -}}
{{- $m := $obj.metadata -}}
{{- $a := default dict $m.annotations -}}
{{- $labels := default dict $m.labels -}}
{{- if or (not $m.uid) $m.deletionTimestamp (ne $m.name $name) (ne $m.namespace "kube-system") (ne (index $a "meta.helm.sh/release-name") $.Release.Name) (ne (index $a "meta.helm.sh/release-namespace") $.Release.Namespace) (ne (index $labels "app.kubernetes.io/managed-by") "Helm") -}}
{{- fail "Agent upgrade cannot adopt foreign or terminating objects" -}}
{{- end -}}
{{- end -}}
{{- $raw := required "Original Agent config is absent" (index $cm.data "config.json") -}}
{{- $previous := fromJson $raw -}}
{{- if or (not $previous) (hasKey $previous "Error") -}}{{- fail "Invalid original Agent config" -}}{{- end -}}
{{- $old := default dict $previous.dsga -}}
{{- if or (not (kindIs "map" $old)) (and (hasKey $old "tenantSites") (not (kindIs "map" $old.tenantSites))) (and $old.legacySiteNamespace (not $old.tenantSites)) -}}
{{- fail "Original Agent tenant configuration is malformed" -}}
{{- end -}}
{{- $agent := .Values.dsga.agent -}}
{{- if $old.tenantSites -}}
{{- $pod := $ds.spec.template.spec -}}
{{- $sources := list -}}
{{- $paths := list -}}
{{- range $c := $pod.containers -}}
{{- if eq $c.name "autoscaler-agent" -}}
{{- range $env := $c.env -}}
{{- if eq $env.name "CONFIG_PATH" -}}{{- $paths = append $paths $env.value -}}{{- end -}}
{{- end -}}
{{- range $m := $c.volumeMounts -}}
{{- if and $m.readOnly (eq $m.mountPath "/etc/autoscaler-agent-config") (not $m.subPath) (not $m.subPathExpr) -}}
{{- range $v := $pod.volumes -}}
{{- if and (eq $m.name $v.name) $v.configMap (eq $v.configMap.name "autoscaler-agent-config") -}}
{{- if $v.configMap.items -}}
{{- range $item := $v.configMap.items -}}
{{- if eq $item.path "config.json" -}}{{- $sources = append $sources $item.key -}}{{- end -}}
{{- end -}}
{{- else -}}
{{- $sources = append $sources "config.json" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not (and (deepEqual $paths (list "/etc/autoscaler-agent-config/config.json")) (deepEqual $sources (list "config.json"))) -}}
{{- fail "Original Agent must mount the original ConfigMap" -}}
{{- end -}}
{{- $annotations := default dict $ds.spec.template.metadata.annotations -}}
{{- $checksum := index $annotations "checksum/runtime-config" -}}
{{- if and (ne $checksum (sha256sum $raw)) (ne $checksum (sha256sum (trimSuffix "\n" $raw))) -}}
{{- fail "Original Agent checksum differs from its ConfigMap" -}}
{{- end -}}
{{- if ne (default "" $old.legacySiteNamespace) (default "" $agent.legacySiteNamespace) -}}
{{- fail "Existing legacy site binding must be preserved" -}}
{{- end -}}
{{- range $ns, $entry := $old.tenantSites -}}
{{- $site := required "Existing tenant site cannot be dropped" (index (default dict $agent.tenantSites) $ns) -}}
{{- $desired := pick $site "namespaceUID" "gatewayService" "runtimeSelectionNamespace" "prewarmOwnerPublicKey" -}}
{{- if not (deepEqual (omit $entry "managementCAFile") $desired) -}}{{- fail "Original tenant site identity differs" -}}{{- end -}}
{{- include "neon-autoscaler.tenant.existingCA" (dict "pod" $ds.spec.template.spec "file" $entry.managementCAFile "site" $site "config" $cm "tenant" $ns) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "neon-autoscaler.tenant.guard" -}}
{{- $a := .Values.dsga.agent -}}
{{- if and $a.legacySiteNamespace (not $a.tenantSites) -}}{{- fail "Legacy site requires an explicit tenant site map" -}}{{- end -}}
{{- if $a.tenantSites -}}
{{- if not (and .Values.dsga.enabled $a.resourceReadSocket.enabled) -}}
{{- fail "Tenant sites require DSGA and a separate resource-read socket" -}}
{{- end -}}
{{- $keys := dict (default "" $a.prewarmOwner.publicKey) true -}}
{{- $selections := dict (default "" $a.runtimeSelectionNamespace) true -}}
{{- $volumes := dict -}}
{{- range $ns, $site := $a.tenantSites -}}
{{- if or (eq $ns (default "" $a.legacySiteNamespace)) (eq $ns $site.runtimeSelectionNamespace) -}}
{{- fail "Tenant namespace must differ from the legacy and runtime selection namespaces" -}}
{{- end -}}
{{- if or (hasKey $selections $site.runtimeSelectionNamespace) (hasKey $keys $site.prewarmOwnerPublicKey) -}}
{{- fail "Every tenant requires its own signer and runtime selection namespace" -}}
{{- end -}}
{{- $_ := set $keys $site.prewarmOwnerPublicKey true -}}
{{- $_ := set $selections $site.runtimeSelectionNamespace true -}}
{{- $dir := include "neon-autoscaler.tenant.dir" $ns -}}
{{- $reader := $a.resourceReadSocket.mountDirectory -}}
{{- if or (eq $dir $reader) (hasPrefix (printf "%s/" $reader) $dir) (hasPrefix (printf "%s/" $dir) $reader) -}}
{{- fail "Tenant CA directories cannot overlap the resource reader" -}}
{{- end -}}
{{- $volume := include "neon-autoscaler.tenant.volume" $ns -}}
{{- if hasKey $volumes $volume -}}{{- fail "Ambiguous tenant CA volume" -}}{{- end -}}
{{- $_ := set $volumes $volume true -}}
{{- end -}}
{{- end -}}
{{- if .Release.IsUpgrade -}}{{- include "neon-autoscaler.tenant.upgrade" . -}}{{- end -}}
{{- end -}}
