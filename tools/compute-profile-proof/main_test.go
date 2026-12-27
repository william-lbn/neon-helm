package main

import (
	"testing"

	core "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
)

func TestRunnerMemoryExactBudget(t *testing.T) {
	for _, tc := range []struct {
		request, limit string
		want           int64
	}{
		{"11Gi", "11264Mi", 11 << 30},
		{"11811160065", "11811160065000m", 11<<30 + 1},
		{"11Gi", "12Gi", 0},
		{"12Gi", "11Gi", 0},
		{"1024", "1Ki", 1024},
		{"11811160063999m", "11Gi", 0},
		{"11811160064001m", "11811160064001m", 0},
		{"18446744085520711680", "18446744085520711680", 0},
		{"11Gi", "", 0},
		{"", "11Gi", 0},
		{"0", "0", 0},
		{"-1", "-1", 0},
	} {
		var r core.ResourceRequirements
		if tc.request != "" {
			r.Requests = core.ResourceList{core.ResourceMemory: resource.MustParse(tc.request)}
		}
		if tc.limit != "" {
			r.Limits = core.ResourceList{core.ResourceMemory: resource.MustParse(tc.limit)}
		}
		request, limit, ok := runnerMemory(r)
		if ok != (tc.want > 0) || ok && (request != tc.want || limit != tc.want) {
			t.Errorf("request=%q limit=%q: got %d, %d, %t, want %d bytes or rejection for zero", tc.request, tc.limit, request, limit, ok, tc.want)
		}
	}
}
