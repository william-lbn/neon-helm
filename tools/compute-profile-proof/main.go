// Command compute-profile-proof replays a retained Linux qualification export offline.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"

	vmv1 "github.com/neondatabase/autoscaling/neonvm/apis/neonvm/v1"
	"github.com/neondatabase/autoscaling/pkg/api/runnercpu"
	"github.com/neondatabase/autoscaling/pkg/dsga/budgetclaims"
	"github.com/neondatabase/autoscaling/pkg/dsga/hostguard"
	"github.com/neondatabase/autoscaling/pkg/dsga/journal"
	"github.com/neondatabase/autoscaling/pkg/dsga/vmguard"
	core "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	typed "k8s.io/client-go/kubernetes/typed/core/v1"
)

// The SDK reads only the selected, pinned original ConfigMap.
type frozenCore struct {
	typed.CoreV1Interface
	claim *core.ConfigMap
}
type frozenMap struct {
	typed.ConfigMapInterface
	namespace string
	claim     *core.ConfigMap
}

func (c frozenCore) ConfigMaps(namespace string) typed.ConfigMapInterface {
	return frozenMap{namespace: namespace, claim: c.claim}
}
func (c frozenMap) Get(_ context.Context, name string, _ meta.GetOptions) (*core.ConfigMap, error) {
	if c.claim.Namespace != c.namespace || c.claim.Name != name {
		return nil, fmt.Errorf("original claim absent")
	}
	return c.claim.DeepCopy(), nil
}

type proof struct {
	VM            vmv1.VirtualMachine
	Pod           core.Pod
	Node          core.Node
	Birth         core.ConfigMap
	Qualification core.ConfigMap
	CPU           runnercpu.Observation
	Nonce         string
}

// Compare quantities before accepting their byte counts. Value alone rounds
// fractional bytes and can overflow for quantities outside the int64 range.
func runnerMemory(r core.ResourceRequirements) (int64, int64, bool) {
	request, limit := r.Requests.Memory(), r.Limits.Memory()
	mem, capBytes := request.Value(), limit.Value()
	ok := mem > 0 && mem == capBytes && request.Cmp(*limit) == 0 &&
		request.Cmp(*resource.NewQuantity(mem, resource.DecimalSI)) == 0
	return mem, capBytes, ok
}

func verified(p *proof) (map[string]any, error) {
	vm, pod, node, obs := &p.VM, &p.Pod, &p.Node, p.CPU
	b := vm.Spec.DSGABootstrap
	if b == nil || !b.Ready || b.RuntimeContractVersion != 1 || vm.Generation <= 0 || vm.DeletionTimestamp != nil || vm.Status.Phase != vmv1.VmRunning || vm.Status.RestartCount != 0 {
		return nil, fmt.Errorf("running original fixed-CPU VM required")
	}
	bind := journal.Binding{Namespace: vm.Namespace, Name: vm.Name, VMUID: vm.UID, Incarnation: b.Incarnation}
	snapshot, err := journal.Inspect(vm, bind)
	if err != nil {
		return nil, err
	}
	model := snapshot.State()
	initial, err := model.InitialBudgetFor()
	if err != nil {
		return nil, err
	}
	if model.ServiceClosure != nil || model.InitialHeld.Admission == nil || model.InitialHeld.Admission.Phase != journal.Settled {
		return nil, fmt.Errorf("original initial admission is not settled")
	}
	rd, err := budgetclaims.New(frozenCore{claim: &p.Qualification}, bind)
	if err != nil {
		return nil, err
	}
	q, err := rd.Qualification(context.Background(), initial.Qualification)
	if err != nil {
		return nil, err
	}
	if err = initial.MatchQualification(q); err != nil {
		return nil, err
	}
	birth, _, err := vmguard.InspectBirth(&p.Birth, bind, &initial.RunnerBirth)
	if err != nil {
		return nil, err
	}
	own := meta.GetControllerOf(pod)
	if own == nil || own.Kind != "VirtualMachine" || own.APIVersion != vmv1.SchemeGroupVersion.String() || own.Name != vm.Name || own.UID != vm.UID || pod.Namespace != vm.Namespace || pod.Name != vm.Status.PodName || pod.Name != initial.RunnerPodName || string(pod.UID) != initial.RunnerPodUID || pod.ResourceVersion == "" || pod.DeletionTimestamp != nil || pod.Status.Phase != core.PodRunning || pod.Spec.NodeName != node.Name || node.Name != initial.NodeName || string(node.UID) != initial.NodeUID || node.DeletionTimestamp != nil {
		return nil, fmt.Errorf("original Pod or Node identity changed")
	}
	max, committed, err := vm.Spec.DSGARuntimeCPUBudget()
	if err != nil {
		return nil, err
	}
	fact, err := hostguard.InspectCPUCommitment(node, bind, pod.Name, string(pod.UID), max, committed)
	if err != nil {
		return nil, err
	}
	whole, err := hostguard.PodCPURequest(pod)
	if err != nil || uint64(whole) > fact.CommittedMillicores {
		return nil, fmt.Errorf("node does not cover complete Pod CPU")
	}
	if err = hostguard.InspectInitialVM(node, bind, pod.Name, string(pod.UID), initial.VMMemoryBytes); err != nil {
		return nil, err
	}
	floor, err := hostguard.PodMemoryFloor(node, pod)
	if err != nil {
		return nil, err
	}
	var ledger hostguard.Model
	if err = json.Unmarshal([]byte(node.Annotations[hostguard.LedgerAnnotation]), &ledger); err != nil {
		return nil, err
	}
	placement, err := ledger.Placement(string(pod.UID))
	if err != nil {
		return nil, err
	}
	if ledger.Profile == nil || ledger.Profile.ID != initial.HostProfileID || placement.HostOverheadBytes != initial.HostOverheadBytes ||
		ledger.Profile.VMOverheadBytes != initial.HostOverheadBytes || birth.Identity.RunnerPodUID != initial.RunnerPodUID ||
		birth.Identity.NodeUID != initial.NodeUID || birth.Identity.MinimumBytes != initial.VMMemoryBytes || birth.Identity.MaximumBytes != initial.VMMemoryBytes {
		return nil, fmt.Errorf("original Host profile, overhead or Runner birth geometry differs")
	}
	if err = obs.Validate(); err != nil {
		return nil, err
	}
	cpus, slots := vm.Spec.Guest.CPUs, vm.Spec.Guest.MemorySlots
	sz := vm.Spec.Guest.MemorySlotSize.Value()
	cpu, err := obs.Millicores()
	if err != nil {
		return nil, err
	}
	want := runnercpu.Identity{VMUID: string(vm.UID), Incarnation: b.Incarnation, ComputeInstanceID: b.ComputeInstanceID, RunnerPodUID: initial.RunnerPodUID, NodeUID: initial.NodeUID, RunnerBootID: birth.Identity.RunnerBootID}
	if obs.Pending || p.Nonce == "" || obs.ObservationNonce != p.Nonce || obs.Identity != want || obs.Generation != vm.Generation || obs.NodeCommitment != fact || obs.MaximumMillicores != max || obs.CommittedMillicores != committed || cpu != max || cpu != committed || cpus.Min != cpus.Use || cpus.Min != cpus.Max || uint32(cpus.Min) != cpu || slots.Min != slots.Use || slots.Min != slots.Max || slots.Min < 1 || slots.Max > 512 || sz < 8<<20 || sz%(8<<20) != 0 || sz > int64(initial.VMMemoryBytes) || uint64(initial.VMMemoryBytes)%uint64(sz) != 0 || uint64(initial.VMMemoryBytes)/uint64(sz) != uint64(slots.Min) {
		return nil, fmt.Errorf("exact fixed VM shape and original quota or Node witness differ")
	}
	condition := false
	for _, c := range vm.Status.Conditions {
		if string(c.Type) == "DSGACPUEntitlementReady" && c.Status == meta.ConditionTrue && c.ObservedGeneration == vm.Generation {
			condition = true
		}
	}
	living := false
	for _, s := range pod.Status.ContainerStatuses {
		if s.Name == "neonvm-runner" && s.State.Running != nil && s.RestartCount == 0 && s.ContainerID != "" {
			living = true
		}
	}
	if !condition || !living || vm.Spec.RunnerImage == nil || vm.Spec.Guest.KernelImage == nil {
		return nil, fmt.Errorf("original Runner identity or published CPU condition unavailable")
	}
	for _, c := range pod.Spec.Containers {
		if c.Name != "neonvm-runner" {
			continue
		}
		req, e1 := vmv1.ExactRuntimeMillicores(*c.Resources.Requests.Cpu())
		lim, e2 := vmv1.ExactRuntimeMillicores(*c.Resources.Limits.Cpu())
		mem, memLimit, memoryOK := runnerMemory(c.Resources)
		if e1 != nil || e2 != nil || req != cpu || lim != cpu || c.Image != *vm.Spec.RunnerImage || !memoryOK {
			return nil, fmt.Errorf("original Runner resource request differs")
		}
		return map[string]any{"cpu": cpu, "memory": uint64(initial.VMMemoryBytes), "slot": sz, "limits": initial.PGAggregate.Bootstrap.Limits, "podMemory": mem, "podMemoryLimit": memLimit, "podFloor": uint64(floor), "guest": vm.Spec.Guest.RootDisk.Image, "runner": c.Image, "kernel": *vm.Spec.Guest.KernelImage, "compute": b.ComputeInstanceID, "incarnation": b.Incarnation, "namespace": vm.Namespace, "initialBuffers": uint64(initial.Shared.Observed.LowBuffers), "maxBuffers": uint64(initial.Shared.Observed.MaximumBuffers), "qualificationSHA256": initial.Qualification.SHA256}, nil
	}
	return nil, fmt.Errorf("original Runner container absent")
}
func main() {
	raw, err := io.ReadAll(io.LimitReader(os.Stdin, 8<<20+1))
	if err == nil && len(raw) > 8<<20 {
		err = fmt.Errorf("input too large")
	}
	var p proof
	if err == nil {
		err = json.NewDecoder(bytes.NewReader(raw)).Decode(&p)
	}
	var result map[string]any
	if err == nil {
		result, err = verified(&p)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if err = json.NewEncoder(os.Stdout).Encode(result); err != nil {
		panic(err)
	}
}
