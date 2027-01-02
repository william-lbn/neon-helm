"""Pure release and budget checks. No credentials, service clients or orders."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from standard_compute_compact import MIB, bind_startup_partition, project, verify_build


def inputs(pg=17, cpu=500, mib=1024, version=2):
    template = Path(__file__).resolve().parents[1] / "profiles/standard-site/runtime-catalog-template.json"
    base = json.loads(template.read_bytes())
    row, = (r for r in base["releases"] if r["creation"]["postgres_version"] == pg and
            r["creation"]["flavor_id"] == "standard")
    choice = dict(id="compact-trial", region=row["region"], postgresVersion=pg)
    vm = row["creation"]["vm"]
    limits = deepcopy(vm["resource_limits"])
    limits.update(memory_max_bytes=str(352*MIB), outside_upper_bytes=str(600*MIB),
                  system_memory_max_bytes=str(16*MIB), address_space_max_bytes=str(768*MIB), pids_max_tasks="128")
    budget = dict(minimum_guest_memory_bytes=(mib-48)*MIB, non_buffer_reserve_bytes=256*MIB,
                  bootstrap_buffer_bytes=2*MIB, maximum_buffer_bytes=128*MIB)
    split = dict(private_memory_max_bytes=str(128*MIB), initial_arrays_memory_max_bytes=str(128*MIB),
                 private_pids_max_tasks="64")
    boot = dict(protocol_version=version, cpu_millicores=cpu, memory_bytes=str(mib*MIB), kernel_core_kib="90112",
                kernel_sha256="a"*64, pid_hard_limit=301)
    if version == 2:
        boot.update(pid_hard_limit=4096, concurrent_task_limit=300)
    physical = dict(profile_id=f"neon-linux-6.12.26-dsga-compact-fixed-v{version}",
                    kernel_release=f"6.12.26-neon-dsga-compact-fixed-v{version}",
                    kernel_artifact_sha256="a"*64, kernel_config_sha256="b"*64, kernel_notes_sha256="c"*64)
    shape = dict(id=choice["id"], postgresVersion=pg, cpuMilli=cpu, memoryMiB=mib,
                 memorySlotBytes=16*MIB, runnerMemoryBytes=(mib+3072)*MIB, budget=budget,
                 resourceLimits=limits, split=split, compactBoot=boot,
                 postgresBirth=dict(protocol_version=1, max_connections=16, max_worker_processes=4))

    def updated(image, digit):
        return image.split("@")[0] + "@sha256:" + digit*64

    descriptor = dict(assemblySHA256="2"*64, shape=shape, guest=updated(row["creation"]["image"], "4"),
                      kernel=updated(vm["kernel_image"], "5"), runner=vm["runner_image"],
                      qualifier=vm["generic_guest"]["supply"]["qualifier_image"])
    assembly = dict(physical_kernel=physical, native_birth_manifest_sha256="3"*64)
    return base, choice, (descriptor, assembly, "1"*64)


class CompactRelease(unittest.TestCase):
    @staticmethod
    def array_case(pg=17):
        base, choice, material = inputs(pg)
        spec = material[0]["shape"]
        spec["split"]["initial_arrays_memory_max_bytes"] = str(48*MIB)
        spec["budget"]["maximum_buffer_bytes"] = 8*MIB
        row, = [r for r in base["releases"] if r["creation"]["postgres_version"] == pg
                and r["creation"]["flavor_id"] == "standard"]
        assets = row["creation"]["vm"]["generic_guest"]["policy_templates"]["templates"]
        native, = [t["policy"] for t in assets if t["asset"] == "dsga-native-birth.json"]
        spec["arrayHelper"] = dict(array_helper_address_space_max_bytes=str(32*MIB),
                                   array_helper_memlock_upper_bytes=str(MIB),
                                   array_helper_reserve_bytes=str(33*MIB),
                                   array_helper_elf_sha256=native["array_helper_elf_sha256"])
        material[1]["verified_helper"] = dict(protocol_version=1, path=native["array_helper_path"],
                                               sha256=native["array_helper_elf_sha256"])
        return base, choice, material

    @staticmethod
    def native(row):
        assets = row["creation"]["vm"]["generic_guest"]["policy_templates"]["templates"]
        policy, = [e["policy"] for e in assets if e["asset"] == "dsga-native-birth.json"]
        return policy

    def test_signed_helper_covers_both_compact_majors_without_changing_site(self):
        for pg in (17, 18):
            base, choice, material = self.array_case(pg)
            before = deepcopy(base)
            shape = material[0]["shape"]
            shape["compactBoot"]["kernel_core_kib"] = str(192*1024)
            shape["resourceLimits"]["memory_max_bytes"] = str(320*MIB)
            shape["split"]["private_memory_max_bytes"] = str(64*MIB)
            result, binding = project(base, choice, material)
            actual = self.native(result["releases"][-1])
            self.assertEqual(base, before)
            self.assertEqual(binding["arrayHelper"], shape["arrayHelper"])
            for field, value in shape["arrayHelper"].items():
                self.assertEqual(actual[field], value)
            self.assertEqual(result["releases"][-1]["creation"]["vm"]["resource_limits"], shape["resourceLimits"])

    def test_narrowing_requires_original_identity_and_unchanged_margin(self):
        for address, locked, reserve in ((32, 1, 34), (32, 1, 32), (65, 1, 66), (32, 0.5, 33)):
            base, choice, material = self.array_case()
            material[0]["shape"]["arrayHelper"].update(array_helper_address_space_max_bytes=str(address*MIB),
                array_helper_memlock_upper_bytes=str(int(locked*MIB)), array_helper_reserve_bytes=str(reserve*MIB))
            with self.assertRaises(ValueError):
                project(base, choice, material)
        base, choice, material = self.array_case()
        del material[1]["verified_helper"]
        with self.assertRaises(ValueError):
            project(base, choice, material)

    def test_rejects_leaf_only_allocation_before_signing_and_projection(self):
        base, choice, material = self.array_case()
        shape = material[0]["shape"]
        shape["compactBoot"]["kernel_core_kib"] = str(192*1024)
        shape["resourceLimits"]["memory_max_bytes"] = str(320*MIB)
        shape["split"]["private_memory_max_bytes"] = str(64*MIB)
        native = self.native(next(r for r in base["releases"] if r["creation"]["flavor_id"] == "standard" and
                                  r["creation"]["postgres_version"] == 17))
        del shape["arrayHelper"]
        with self.assertRaisesRegex(ValueError, "kernel and counters"):
            bind_startup_partition(shape, native)
        shape["split"]["initial_arrays_memory_max_bytes"] = str(67*MIB+65536)
        with self.assertRaisesRegex(ValueError, "kernel and counters"):
            project(base, choice, material)

    def test_issuer_counts_page_counter_gap_once_at_exact_limit(self):
        base, choice, material = self.array_case()
        shape = material[0]["shape"]
        shape["compactBoot"]["kernel_core_kib"] = str(174*1024)
        project(base, choice, material)
        shape["compactBoot"]["kernel_core_kib"] = str(174*1024+4)
        with self.assertRaisesRegex(ValueError, "kernel and counters"):
            project(base, choice, material)

    def test_partition_keeps_pilot_template_and_total_memory(self):
        for pg in (17, 18):
            base, choice, material = self.array_case(pg)
            row, = [r for r in base["releases"] if r["creation"]["postgres_version"] == pg
                    and r["creation"]["flavor_id"] == "standard"]
            original = self.native(row)
            raw = material[0]["shape"]
            del raw["arrayHelper"]
            before = deepcopy((base, raw))
            result = bind_startup_partition(raw, original)
            self.assertEqual(before, (base, raw))
            material[0]["shape"] = result
            projected, _ = project(base, choice, material)
            actual = self.native(projected["releases"][-1])
            mutable = {"build_manifest_sha256", "max_buffers", "startup_buffers"}
            self.assertEqual({k:v for k,v in actual.items() if k not in mutable},
                             {k:v for k,v in original.items() if k not in mutable})
            self.assertEqual(result["resourceLimits"], raw["resourceLimits"])
            self.assertEqual(result["memoryMiB"], raw["memoryMiB"])
            self.assertEqual(result["runnerMemoryBytes"], raw["runnerMemoryBytes"])
            self.assertEqual(result["split"]["private_memory_max_bytes"], raw["split"]["private_memory_max_bytes"])
            self.assertEqual(int(result["split"]["initial_arrays_memory_max_bytes"]), 67*MIB + 65536)

    def test_inherited_helper_cannot_overrun_compact_split(self):
        base, choice, material = self.array_case()
        del material[0]["shape"]["arrayHelper"]
        with self.assertRaisesRegex(ValueError, "exceed the selected split"):
            project(base, choice, material)

    def test_boundary_uses_four_individually_rounded_maps(self):
        from standard_compute_compact import startup_charge
        base, choice, material = self.array_case()
        spec = material[0]["shape"]
        native = self.native(next(r for r in base["releases"] if r["creation"]["flavor_id"] == "standard" and r["creation"]["postgres_version"] == 17))
        # For 256 buffers the four maps occupy 4, 512, 1 and 2 pages.
        self.assertEqual(startup_charge(spec, native), int(native["array_helper_reserve_bytes"]) + 519*4096)

    def test_rounding_happens_before_summing_nonintegral_maps(self):
        from standard_compute_compact import startup_charge
        base, choice, material = self.array_case()
        spec = material[0]["shape"]
        spec["budget"]["bootstrap_buffer_bytes"] = 257*8192
        native = self.native(next(r for r in base["releases"] if r["creation"]["flavor_id"] == "standard" and r["creation"]["postgres_version"] == 17))
        self.assertEqual(startup_charge(spec, native), int(native["array_helper_reserve_bytes"]) + 523*4096)

    def test_preserve_larger_partition_and_reject_overcommit(self):
        base, choice, material = self.array_case()
        spec = material[0]["shape"]
        native = self.native(next(r for r in base["releases"] if r["creation"]["flavor_id"] == "standard" and r["creation"]["postgres_version"] == 17))
        del spec["arrayHelper"]
        spec["split"]["initial_arrays_memory_max_bytes"] = str(112*MIB)
        issued = bind_startup_partition(spec, native)
        self.assertEqual(issued["split"], spec["split"])
        with self.assertRaises(ValueError):
            bind_startup_partition(issued, native)
        spec["split"]["initial_arrays_memory_max_bytes"] = str(48*MIB)
        spec["resourceLimits"]["memory_max_bytes"] = str(176*MIB)
        with self.assertRaisesRegex(ValueError, "exceeds the normal memory budget"):
            bind_startup_partition(spec, native)

    def test_charge_follows_original_helper_and_selected_buffer_count(self):
        base, choice, material = self.array_case()
        spec = material[0]["shape"]
        native = self.native(next(r for r in base["releases"] if r["creation"]["flavor_id"] == "standard" and r["creation"]["postgres_version"] == 17))
        native.update(spec.pop("arrayHelper"))
        spec["budget"]["bootstrap_buffer_bytes"] = 4*MIB
        spec["split"]["initial_arrays_memory_max_bytes"] = str(24*MIB)
        issued = bind_startup_partition(spec, native)
        self.assertEqual(int(issued["split"]["initial_arrays_memory_max_bytes"]), 37*MIB + 65536)
        self.assertEqual(issued["arrayHelper"]["array_helper_reserve_bytes"], str(33*MIB))

    def test_helper_contract_is_complete_and_canonical(self):
        for k, v in (("address_space_max", str(33*MIB)), ("memlock_upper", "04096"),
                     ("reserve", str(33*MIB + 1)), ("reserve", True), ("memlock_upper", str(2*MIB))):
            base, choice, material = self.array_case()
            material[0]["shape"]["arrayHelper"]["array_helper_" + k + "_bytes"] = v
            with self.assertRaises(ValueError):
                project(base, choice, material)
        for key in list(self.array_case()[2][0]["shape"]["arrayHelper"]):
            base, choice, material = self.array_case()
            del material[0]["shape"]["arrayHelper"][key]
            with self.assertRaises(ValueError):
                project(base, choice, material)

    def test_helper_is_bound_to_both_guest_and_template(self):
        for key, value in (("protocol_version", 2), ("path", "/another"), ("sha256", "c"*64)):
            base, choice, material = self.array_case()
            material[1]["verified_helper"][key] = value
            with self.assertRaises(ValueError):
                project(base, choice, material)
        base, choice, material = self.array_case()
        material[0]["shape"]["arrayHelper"]["array_helper_elf_sha256"] = "c"*64
        with self.assertRaises(ValueError):
            project(base, choice, material)

    def test_site_and_release_cannot_override_native_layout(self):
        for n in (0, 1):
            base, choice, material = self.array_case()
            target = (choice, material[0]["shape"]["arrayHelper"])[n]
            target["element_bytes"] = [1]*4
            with self.assertRaises(ValueError):
                project(base, choice, material)

    @staticmethod
    def committed_parent(pg=17):
        from standard_compute_ordinary_test import committed_offer
        from standard_compute_ordinary import COMMITTED_CONTRACT, ordinary_row
        base, choice, material = inputs(pg)
        row, = (r for r in base["releases"] if r["creation"]["postgres_version"] == pg
                and r["creation"]["flavor_id"] == "standard")
        offer = committed_offer(row)
        parent = ordinary_row(row, offer, offer["default_bounds"], contract=COMMITTED_CONTRACT)
        base["releases"][base["releases"].index(row)] = parent
        bounds = parent["bounds"]
        lo, hi = bounds["min_cpu_milli"], bounds["max_cpu_milli"]
        parent["compute_sizing"]["automatic_cpu"] = dict(step_millicores=hi-lo,
                qualified_millicores=[lo, hi], valid_for_seconds=60)
        return base, choice, material, parent

    def test_parent_grid_never_grants_elasticity_to_a_trial(self):
        for pg in (17, 18):
            base, choice, material, parent = self.committed_parent(pg)
            before = deepcopy(base)
            projected, _ = project(base, choice, material)
            self.assertEqual(projected["releases"][:-1], before["releases"])
            self.assertEqual(base, before)
            self.assertNotIn("compute_sizing", projected["releases"][-1])
            del parent["compute_sizing"]["automatic_cpu"]
            self.assertNotIn("compute_sizing", project(base, choice, material)[0]["releases"][-1])

    def test_parent_unsupported_runtime_and_unbacked_resources(self):
        for change in ("protocol", "contract", "floor", "ceiling", "outside", "pages", "grid", "sizing", "default"):
            base, choice, material, parent = self.committed_parent()
            vm = parent["creation"]["vm"]
            sizing = parent["compute_sizing"]
            limits = vm["resource_limits"]
            if change == "protocol":
                vm["protocol_version"] += 1
            elif change == "contract":
                del vm["runtime_contract_version"]
            elif change == "floor":
                sizing["runner_floor"]["cpu_limit_milli"] += 1
            elif change == "ceiling":
                vm["runner_pod_resources"]["cpu_limit_milli"] += 1
            elif change == "outside":
                limits["outside_upper_bytes"] = limits["system_memory_max_bytes"]
            elif change == "pages":
                limits["huge_pools"][0]["pages"] = "1"
            elif change == "grid":
                sizing["automatic_cpu"]["qualified_millicores"].pop()
            elif change == "sizing":
                del parent["compute_sizing"]
            else:
                sizing["default_bounds"]["max_cpu_milli"] += parent["bounds"]["max_cpu_milli"]
            with self.subTest(change=change), self.assertRaises(ValueError):
                project(base, choice, material)

    def test_parent_pin_remains_mandatory_on_both_majors(self):
        for pg in (17, 18):
            for field in ("runner", "qualifier"):
                base, choice, material, _ = self.committed_parent(pg)
                material[0][field] = material[0]["guest"]
                with self.assertRaises(ValueError):
                    project(base, choice, material)

    def test_both_majors_inherit_authority_and_distinct_resources(self):
        for pg, cpu, mib, version in ((17, 500, 1024, 1), (18, 750, 1280, 2)):
            base, choice, material = inputs(pg, cpu, mib, version)
            before = deepcopy(base)
            result, binding = project(base, choice, material)
            self.assertEqual(before, base)
            self.assertEqual(result["releases"][:-1], base["releases"])
            row = result["releases"][-1]
            self.assertFalse(row["default_flavor"])
            self.assertNotIn("compute_sizing", row)
            self.assertEqual(row["bounds"], dict(min_cpu_milli=cpu, max_cpu_milli=cpu,
                                                min_memory_mib=mib, max_memory_mib=mib))
            original, = (r["creation"] for r in before["releases"] if r["creation"]["postgres_version"] == pg
                         and r["creation"]["flavor_id"] == "standard")
            c = row["creation"]
            self.assertEqual(c["storage"], original["storage"])
            vm = c["vm"]
            for name in ("placement", "runner_image", "service_account"):
                self.assertEqual(vm[name], original["vm"][name])
            self.assertEqual(vm["runner_pod_resources"]["cpu_request_milli"], cpu)
            self.assertEqual(vm["runner_pod_resources"]["memory_request_bytes"], (mib+3072)*MIB)
            supply = vm["generic_guest"]["supply"]
            self.assertEqual(supply["automatic"], {})
            self.assertEqual(supply["targets"], [dict(vm_memory_bytes=str(mib*MIB),
                                                      normal_memory_max_bytes=str(352*MIB))])
            self.assertEqual(supply["host_leases"], original["vm"]["generic_guest"]["supply"]["host_leases"])
            self.assertEqual(binding["guest"], c["image"])
            self.assertEqual(binding["kernel"], vm["kernel_image"])
            self.assertEqual(binding["nativeSHA256"], "3"*64)

    def test_compact_pools_follow_approved_kernel_independently_for_each_major(self):
        for pg, sizes in ((17, ["2048"]), (18, ["64", "2048", "1048576"])):
            base, choice, material = inputs(pg)
            approved = [dict(page_size_kb=size, pages="0") for size in sizes]
            material[0]["shape"]["resourceLimits"]["huge_pools"] = approved
            before = deepcopy((base, choice, material))
            result, _ = project(base, choice, material)
            actual = result["releases"][-1]["creation"]["vm"]["resource_limits"]["huge_pools"]
            self.assertEqual(actual, approved)
            self.assertEqual(result["releases"][:-1], base["releases"])
            actual[0]["pages"] = "1"
            self.assertEqual((base, choice, material), before)

    def test_invalid_hstate_inventory_is_never_normalized(self):
        pool = dict(page_size_kb="2048", pages="0")
        for invalid in (None, [], {}, [None], [pool, pool], [pool, dict(pool, page_size_kb="64")],
                        [dict(pool, page_size_kb=str(i)) for i in range(1, 34)],
                        [dict(pool, extra=True)], [dict(pages="0")], [dict(page_size_kb="2048")]):
            base, choice, material = inputs()
            material[0]["shape"]["resourceLimits"]["huge_pools"] = invalid
            with self.assertRaises(ValueError):
                project(base, choice, material)

    def test_compact_hstate_size_must_be_canonical_and_fit_bytes(self):
        for size in ("0", "01", "-1", "+1", "1.0", "2048 ", 2048, True, str(1 << 54)):
            base, choice, material = inputs()
            material[0]["shape"]["resourceLimits"]["huge_pools"] = [dict(page_size_kb=size, pages="0")]
            with self.assertRaises(ValueError):
                project(base, choice, material)

    def test_ordinary_pools_never_accept_a_reservation_or_implicit_zero(self):
        for count in ("1", "-1", "00", "", 0, False, None):
            base, choice, material = inputs()
            material[0]["shape"]["resourceLimits"]["huge_pools"][0]["pages"] = count
            with self.assertRaises(ValueError):
                project(base, choice, material)

    def test_site_cannot_override_approved_hstates_or_reuse_reserved_memory(self):
        base, choice, material = inputs()
        with self.assertRaises(ValueError):
            project(base, dict(choice, huge_pools=[dict(page_size_kb="2048", pages="0")]), material)
        row, = (r for r in base["releases"] if r["creation"]["postgres_version"] == choice["postgresVersion"]
                and r["creation"]["flavor_id"] == "standard")
        row["creation"]["vm"]["resource_limits"]["huge_pools"][0]["pages"] = "1"
        with self.assertRaises(ValueError):
            project(base, choice, material)

    def test_selection_cannot_supply_site_values_or_another_major(self):
        base, choice, material = inputs()
        for patch in (dict(postgresVersion=18), dict(id="other"), dict(region="unapproved"),
                      dict(nodes=[]), dict(cpuMilli=1000), dict(guest=material[0]["guest"])):
            with self.assertRaises(ValueError):
                project(base, dict(choice, **patch), material)
        expanded, _ = project(base, choice, material)
        with self.assertRaises(ValueError):
            project(expanded, choice, material)

    def test_different_issuer_source_or_reused_authority(self):
        base, choice, (descriptor, assembly, pin) = inputs()
        for patch in (dict(assemblySHA256=pin), dict(assemblySHA256="0"*64),
                      dict(guest="other/site@sha256:" + "4"*64), dict(runner=descriptor["guest"]),
                      dict(qualifier=descriptor["guest"]), dict(kernel=descriptor["kernel"][:-64]+"4"*64)):
            with self.assertRaises(ValueError):
                project(base, choice, (dict(descriptor, **patch), assembly, pin))

    def test_physical_and_postgres_ceilings_are_checked_together(self):
        for group, key, value in (
                (None, "cpuMilli", True), (None, "memorySlotBytes", 24*MIB),
                (None, "runnerMemoryBytes", 4096*MIB-1), ("resourceLimits", "huge_pools", []),
                ("resourceLimits", "memory_max_bytes", str(400*MIB)), ("split", "private_pids_max_tasks", "128"),
                ("split", "initial_arrays_memory_max_bytes", str(225*MIB)),
                ("budget", "bootstrap_buffer_bytes", 8192), ("budget", "maximum_buffer_bytes", 800*MIB),
                ("postgresBirth", "max_connections", 5), ("postgresBirth", "max_worker_processes", 9)):
            base, choice, material = inputs()
            spec = material[0]["shape"]
            (spec[group] if group else spec)[key] = value
            with self.assertRaises(ValueError, msg=key):
                project(base, choice, material)

    def test_kernel_task_protocol_and_vm_cpu_cannot_drift(self):
        for key, value in (("protocol_version", 1), ("concurrent_task_limit", 301), ("pid_hard_limit", 300),
                           ("cpu_millicores", 750), ("memory_bytes", str(768*MIB)), ("kernel_sha256", "f"*64)):
            base, choice, material = inputs()
            material[0]["shape"]["compactBoot"][key] = value
            with self.assertRaises(ValueError, msg=key):
                project(base, choice, material)

    @staticmethod
    def evidence(pg=17):
        _, _, (release, assembly, _) = inputs(pg)
        physical = assembly["physical_kernel"]
        runtime = dict(compute_ctl="7"*64, neonvmd="8"*64, dsga_resource_guard="9"*64)
        assembly.update(kind="normal-guest-assembly", protocol_version=1, postgres_major=pg, architecture="linux/amd64",
                        build_mode="normal-split-v3", image=release["guest"], physical_kernel_profile=physical["profile_id"],
                        kernel_sha256="a"*64, system_manifest_sha256="c"*64, disk_sha256="d"*64,
                        compute_source="6"*40, guest_autoscaling_source="7"*40, packaging_source="8"*40,
                        postgres_source="9"*40, runtime_elf_sha256=runtime)
        source = dict(postgres_major=pg, physical_kernel=physical, kernel_image=release["kernel"], kernel_sha256="a"*64,
                      base_sources={"locked": "e"*40}, neon_source="6"*40, guest_autoscaling_source="7"*40,
                      builder_sha256="e"*64, runtime_elf_sha256=runtime, postgres_elf_sha256="f"*64)
        root = dict(kind="normal-guest-root-readback", protocol_version=1, architecture="linux/amd64", postgres_major=pg,
                    physical_kernel=physical, runtime_elf_sha256=deepcopy(runtime), postgres_elf_sha256="f"*64,
                    system_manifest_sha256="c"*64, native_birth_manifest_sha256="3"*64)
        assets = {"disk.qcow2": [{"material": {"sha256": "d"*64}}], "vmlinuz": [{"material": {"sha256": "a"*64}}]}
        oci = dict(architecture="linux/amd64", image_digest="sha256:"+"4"*64, assets=assets,
                   root_disk_init=dict(protocol_version=1, commands=["sh", "mv", "chown", "sysctl"],
                                       outer_userspace_executed=True))
        readback = dict(kind="normal-guest-oci-readback", protocol_version=1, builder_sha256="e"*64, root=root, oci=oci)
        system = dict(kernel=physical)
        return release, assembly, source, readback, system

    def test_guest_platform_must_be_an_exact_match(self):
        for pg in (17, 18):
            evidence = self.evidence(pg)
            _, assembly, _, readback, _ = evidence
            verify_build(*evidence)
            for part in (assembly, readback["root"], readback["oci"]):
                for invalid in ("amd64", "linux/arm64", "other/amd64", ""):
                    with self.subTest(pg=pg, invalid=invalid), self.assertRaises(ValueError):
                        part["architecture"] = invalid
                        verify_build(*evidence)
                part["architecture"] = "linux/amd64"
            for part in (assembly, readback["root"], readback["oci"]):
                part["architecture"] = "amd64"
            with self.assertRaises(ValueError):
                verify_build(*evidence)

    def test_native_init_requires_execution_and_all_commands(self):
        for invalid in (None, {"outer_userspace_executed": False}, {"outer_userspace_executed": 1},
                        {"commands": ["sh", "mv", "chown"]}, {"protocol_version": 2}):
            evidence = self.evidence()
            oci = evidence[3]["oci"]
            if invalid is None:
                del oci["root_disk_init"]
            else:
                oci["root_disk_init"].update(invalid)
            with self.subTest(patch=invalid), self.assertRaises(ValueError):
                verify_build(*evidence)

    def test_actual_disk_and_runtime_must_match_assembly(self):
        release, assembly, source, readback, system = self.evidence()
        root, oci = readback["root"], readback["oci"]
        assets = oci["assets"]
        verify_build(release, assembly, source, readback, system)
        for original, key in ((root["runtime_elf_sha256"], "compute_ctl"), (root, "native_birth_manifest_sha256"),
                              (assets["disk.qcow2"][0]["material"], "sha256"), (root, "postgres_elf_sha256"),
                              (oci, "image_digest"), (root, "postgres_major"), (source, "kernel_image")):
            saved = original[key]
            original[key] = 18 if key == "postgres_major" else "1"*64
            with self.assertRaises(ValueError, msg=key):
                verify_build(release, assembly, source, readback, system)
            original[key] = saved


class MeasuredRunnerBudgets(unittest.TestCase):
    """Contract-only inputs. These synthetic bytes never qualify a release."""

    def case(self, pg=17, cpu=500):
        from hashlib import sha256
        from tempfile import TemporaryDirectory
        from standard_compute_compact import MEASURED, runner_envelope
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        catalog, choice, (release, assembly, pin) = inputs(pg, cpu)
        release.update(sourceLockSHA256="7"*64, apiVersion=MEASURED)
        common = dict(assemblySHA256=release["assemblySHA256"], postgresVersion=pg,
                      memoryMiB=1024, runner=release["runner"], kernel=release["kernel"], guest=release["guest"])
        obs = dict(common, apiVersion="neon-runner-observations/v1", architecture="amd64",
                   sourceLockSHA256=release["sourceLockSHA256"], minCpuMilli=500, maxCpuMilli=750,
                   hostOverheadBytes=256*MIB, safetyMarginBytes=32*MIB, runs=[])
        for i, n in enumerate((500, 750)):
            identity = dict(vmUID="11111111-1111-4111-8111-%012d" % i, podUID="22222222-2222-4222-8222-%012d" % i,
                            cpuMilli=n, complete=True, oomEvents=0)
            run = dict(identity, initPeakBytes=(1240+i)*MIB, runtimeOverheadBytes=(242+i)*MIB)
            for phase, metric in (("boot", "initPeakBytes"), ("load", "runtimeOverheadBytes")):
                value = dict(common, **identity, apiVersion="neon-runner-phase/v1", phase=phase)
                value[metric] = run[metric]
                raw = json.dumps(value).encode()
                digest = sha256(raw).hexdigest()
                run[phase+"SHA256"] = digest
                (directory/(digest+".json")).write_bytes(raw)
            obs["runs"].append(run)
        release["runnerObservationsSHA256"] = sha256(json.dumps(obs).encode()).hexdigest()
        measured = runner_envelope(release, obs, directory)
        assembly["runner_envelope"] = measured
        release["shape"]["runnerMemoryBytes"] = (1024+243+32)*MIB
        return catalog, choice, (release, assembly, pin), obs, directory

    def test_measured_pod_binds_each_guest_and_covered_cpu(self):
        from standard_compute_promotion import fixed_cpu
        for major in (17, 18):
            for cpu in (500, 750):
                cat, choice, material, _, _ = self.case(major, cpu)
                original = deepcopy(cat)
                candidate, _ = project(cat, choice, material)
                self.assertEqual(original, cat)
                row, = (x for x in candidate["releases"] if x["creation"]["flavor_id"] == choice["id"])
                self.assertEqual(fixed_cpu(row), cpu)
                vm = row["creation"]["vm"]
                self.assertEqual(vm["runner_pod_resources"]["memory_request_bytes"], 1299*MIB)
                vm["runner_envelope"]["guest_image"] = vm["kernel_image"]
                with self.assertRaises(ValueError):
                    fixed_cpu(row)

    def test_only_exact_memory_and_identical_evidence_are_accepted(self):
        for key, value in (("memory", 1299*MIB-1), ("memory", 1299*MIB+1), ("evidence_sha256", "f"*64),
                           ("guest_bytes", 512*MIB), ("safety_margin_bytes", 2**63-1),
                           ("runtime_overhead_bytes", False), ("kernel_image", None), ("postgres_version", 18)):
            cat, choice, material, _, _ = self.case()
            release, assembly, _ = material
            if key == "memory":
                release["shape"]["runnerMemoryBytes"] = value
            else:
                assembly["runner_envelope"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                project(cat, choice, material)

    def test_coverage_cannot_be_inferred_from_endpoints_or_copied(self):
        from standard_compute_compact import runner_envelope
        _, _, (release, _, _), good, directory = self.case()
        for key, value in (("cpuMilli", 500), ("vmUID", good["runs"][0]["vmUID"]), ("complete", False),
                           ("oomEvents", 1), ("initPeakBytes", 1), ("loadSHA256", good["runs"][0]["loadSHA256"])):
            invalid = deepcopy(good)
            invalid["runs"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                runner_envelope(release, invalid, directory)
        for invalid in (dict(good, maxCpuMilli=1000), dict(good, guest=release["kernel"])):
            with self.assertRaises(ValueError):
                runner_envelope(release, invalid, directory)
        (directory/(good["runs"][1]["bootSHA256"]+".json")).write_bytes(b"{}")
        with self.assertRaises(ValueError):
            runner_envelope(release, good, directory)

    def test_boot_steady_and_host_are_independent_floors(self):
        from standard_compute_compact import required_runner_memory
        _, _, (_, assembly, _), _, _ = self.case()
        e = assembly["runner_envelope"]
        for key, n, expected in (("host_overhead_bytes", 384, 1408), ("init_peak_bytes", 1456, 1488),
                                 ("runtime_overhead_bytes", 288, 1344)):
            self.assertEqual(required_runner_memory(dict(e, **{key: n*MIB}), 500, 1024*MIB), expected*MIB)
        with self.assertRaises(ValueError):
            required_runner_memory(e, 1000, 1024*MIB)

    def test_legacy_projection_never_inherits_a_discount(self):
        cat, choice, (release, assembly, pin), _, _ = self.case()
        with self.assertRaises(ValueError):
            project(cat, choice, (release, {k: v for k, v in assembly.items() if k != "runner_envelope"}, pin))
        release.pop("runnerObservationsSHA256")
        release.pop("apiVersion")
        with self.assertRaises(ValueError):
            project(cat, choice, (release, assembly, pin))
        assembly.pop("runner_envelope")
        with self.assertRaises(ValueError):
            project(cat, choice, (release, assembly, pin))

    def test_promotion_uses_only_the_approved_rows_and_budget(self):
        from standard_compute_promotion import CHOICES, MODE, measured_rows
        rows = [project(*self.case(cpu=n)[:3])[0]["releases"][-1] for n in (500, 750)]
        offer, = measured_rows(CHOICES, rows).values()
        self.assertEqual(offer["bounds"]["min_cpu_milli"], 500)
        self.assertEqual(offer["bounds"]["max_cpu_milli"], 750)
        self.assertEqual(offer["compute_sizing"]["runner_floor"]["memory_limit_bytes"], 1299*MIB)
        one, = measured_rows(CHOICES, rows[:1]).values()
        self.assertEqual(one["bounds"], rows[0]["bounds"])
        self.assertNotIn("compute_sizing", one)
        with self.assertRaises(ValueError):
            measured_rows(MODE, rows[:1])
        rows[1]["creation"]["vm"]["runner_envelope"]["evidence_sha256"] = "9"*64
        with self.assertRaises(ValueError):
            measured_rows(CHOICES, rows)
