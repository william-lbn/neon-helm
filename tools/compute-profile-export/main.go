// Command compute-profile-export captures original qualification objects over a read-only client.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	vmtyped "github.com/neondatabase/autoscaling/neonvm/client/clientset/versioned/typed/neonvm/v1"
	"github.com/neondatabase/autoscaling/pkg/dsga/cpureader"
	"github.com/neondatabase/autoscaling/pkg/dsga/journal"
	"github.com/neondatabase/autoscaling/pkg/dsga/vmguard"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	typed "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/tools/clientcmd"
)

func capture(ctx context.Context, kube, ns, name, uid string) (map[string]any, string, error) {
	config, err := clientcmd.BuildConfigFromFlags("", kube)
	if err != nil {
		return nil, "", err
	}
	core, err := typed.NewForConfig(config)
	if err != nil {
		return nil, "", err
	}
	vms, err := vmtyped.NewForConfig(config)
	if err != nil {
		return nil, "", err
	}
	reader, err := cpureader.New(core, vms)
	if err != nil {
		return nil, "", err
	}
	get := meta.GetOptions{}
	for attempt := 0; attempt < 5; attempt++ {
		vm, err := vms.VirtualMachines(ns).Get(ctx, name, get)
		if err != nil {
			return nil, "", err
		}
		b := vm.Spec.DSGABootstrap
		if string(vm.UID) != uid || b == nil || b.RuntimeContractVersion != 1 {
			return nil, "", fmt.Errorf("original VM UID or fixed CPU birth differs")
		}
		binding := journal.Binding{Namespace: ns, Name: name, VMUID: vm.UID, Incarnation: b.Incarnation}
		snap, err := journal.Inspect(vm, binding)
		if err != nil {
			return nil, "", err
		}
		initial, err := snap.State().InitialBudgetFor()
		if err != nil {
			return nil, "", err
		}
		pod, err := core.Pods(ns).Get(ctx, vm.Status.PodName, get)
		if err != nil {
			return nil, "", err
		}
		birth, err := core.ConfigMaps(ns).Get(ctx, vmguard.BindingName(binding), get)
		if err != nil {
			return nil, "", err
		}
		qual, err := core.ConfigMaps(ns).Get(ctx, initial.Qualification.Claim.Name, get)
		if err != nil {
			return nil, "", err
		}
		node, err := core.Nodes().Get(ctx, pod.Spec.NodeName, get)
		if err != nil {
			return nil, "", err
		}
		cpu, err := reader.Observe(ctx, binding, b.ComputeInstanceID)
		if err != nil {
			return nil, "", err
		}
		if cpu.NodeCommitment.NodeResourceVersion != node.ResourceVersion {
			continue
		}
		after, err := vms.VirtualMachines(ns).Get(ctx, name, get)
		if err != nil {
			return nil, "", err
		}
		if after.UID != vm.UID || after.Generation != vm.Generation || after.Status.PodName != vm.Status.PodName {
			continue
		}
		return map[string]any{"vm": vm, "node": node, "pod": pod, "birth": birth, "qualification": qual, "cpu": cpu}, cpu.ObservationNonce, nil
	}
	return nil, "", fmt.Errorf("original CPU and node snapshots did not overlap; repeat this read")
}

func run() error {
	kube := flag.String("kubeconfig", "", "explicit read-only qualification kubeconfig")
	ns := flag.String("namespace", "", "original namespace")
	name := flag.String("vm", "", "original VM name")
	uid := flag.String("uid", "", "original VM UID")
	original := flag.String("plan", "", "private original operation dsga_creation JSON")
	commit := flag.String("control-commit", "", "original released CP commit")
	out := flag.String("out", "", "new private output directory")
	flag.Parse()
	if *kube == "" || *ns == "" || *name == "" || *uid == "" || *original == "" || *out == "" || len(*commit) != 40 {
		return fmt.Errorf("missing original binding or release input")
	}
	if _, e := hex.DecodeString(*commit); e != nil {
		return e
	}
	fd, e := os.Open(*original)
	if e != nil {
		return e
	}
	defer fd.Close()
	plan, e := io.ReadAll(io.LimitReader(fd, (8<<20)+1))
	if e != nil {
		return e
	}
	if len(plan) > 8<<20 {
		return fmt.Errorf("plan too large")
	}
	var id struct {
		PostgresVersion uint32 `json:"postgres_version"`
		FlavorID        string `json:"flavor_id"`
		Compute         string `json:"compute_instance_id"`
		Incarnation     string `json:"incarnation"`
	}
	if e = json.Unmarshal(plan, &id); e != nil {
		return e
	}
	ctx, cancel := context.WithTimeout(context.Background(), 75*time.Second)
	defer cancel()
	docs, nonce, e := capture(ctx, *kube, *ns, *name, *uid)
	if e != nil {
		return e
	}
	if e = os.Mkdir(*out, 0700); e != nil {
		return e
	}
	files := map[string]any{}
	save := func(role string, data []byte) error {
		sum := sha256.Sum256(data)
		path := role + ".json"
		if err := os.WriteFile(filepath.Join(*out, path), data, 0600); err != nil {
			return err
		}
		files[role] = map[string]string{"path": path, "sha256": hex.EncodeToString(sum[:])}
		return nil
	}
	if e = save("plan", plan); e != nil {
		return e
	}
	for role, doc := range docs {
		raw, err := json.Marshal(doc)
		if err != nil {
			return err
		}
		if err = save(role, raw); err != nil {
			return err
		}
	}
	manifest := map[string]any{"apiVersion": "neon-qualified-compute/v1", "controlCommit": *commit,
		"profiles": []any{map[string]any{"id": id.FlavorID, "postgresVersion": id.PostgresVersion, "nonce": nonce, "sources": files}}}
	raw, e := json.MarshalIndent(manifest, "", "  ")
	if e != nil {
		return e
	}
	return os.WriteFile(filepath.Join(*out, "manifest.json"), append(raw, '\n'), 0600)
}
func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
