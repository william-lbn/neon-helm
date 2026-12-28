"""Project one independently reviewed Compact build onto a private site catalog.

No cluster access or workload submission. A site can choose one released ID,
not substitute any of the assembly, resource, kernel or PG inputs.
"""
from copy import deepcopy
import re

from standard_business_flavor import validate_flavor
from standard_cache_capacity import GRANULE, MAX_BYTES
from standard_compute_profiles import MIB, identity, valid_runner_memory
from standard_release_profile import document, pinned, require

REQUEST = "neon-shared-compact-compute-pilot/v1"
CONTRACT = "neon-compact-compute-pilot/v1"
VERSION = "neon-compact-compute-material/v1"

# The packer and both independent readers identify an OS/architecture pair.
# Only the VM catalog uses the bare CPU architecture.
GUEST_PLATFORM = "linux/amd64"


def keys(obj, names):
    require(type(obj) is dict and set(obj) == set(names.split()), "Unexpected Compact fields")


def positive(value):
    require(type(value) is int and 0 < value <= MAX_BYTES, "Positive integer required")
    return value


def decimal(value):
    require(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value),
            "Expected unsigned decimal string")
    return positive(int(value))


def image(ref):
    require(type(ref) is str and re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}", ref)
            and pinned(ref[-64:]), "Digest-pinned carrier required")
    return ref.split("@", 1)


def released(path, pin, request):
    """Read only the named non-secret packer outputs beside the approved descriptor."""
    require(pinned(pin) and pin == request["compactReleaseSHA256"], "Missing independent Compact approval")
    release, _ = document(path, pin)
    keys(release, "apiVersion sourceLockSHA256 assemblySHA256 guest kernel runner qualifier "
                  "guestManifestSHA256 kernelManifestSHA256 shape")
    require(release["apiVersion"] == VERSION and pinned(release["sourceLockSHA256"])
            and release["sourceLockSHA256"] == request["sourceLockSHA256"], "Different site release")
    directory = path.parent
    require(pinned(release["assemblySHA256"]), "Missing assembly pin")
    assembly, _ = document(directory / "assembly-receipt.json", release["assemblySHA256"])
    files = assembly["files_sha256"]
    require(all(pinned(files[name]) for name in ("assembly-inputs.json", "normal-readback.json"))
            and all(pinned(assembly[name]) for name in ("system_manifest_sha256", "native_birth_manifest_sha256")),
            "Missing independent source, build or readback digest")
    inputs, _ = document(directory / "assembly-inputs.json", files["assembly-inputs.json"])
    readback, _ = document(directory / "normal-readback.json", files["normal-readback.json"])
    system, _ = document(directory / "dsga-normal-system-source.json", assembly["system_manifest_sha256"])
    document(directory / "native-build.json", assembly["native_birth_manifest_sha256"])
    for role in ("guest", "kernel"):
        # The exact registry response bytes, not a JSON re-encoding.
        name = role + "ManifestSHA256"
        require(pinned(release[name]) and image(release[role])[1] == "sha256:" + release[name],
                "Manifest reference mismatch")
        manifest, _ = document(directory / (role + "-manifest.json"), release[name])
        require(manifest.get("schemaVersion") == 2 and
                (bool(manifest.get("layers")) or bool(manifest.get("manifests"))), "Invalid registry manifest")
    verify_build(release, assembly, inputs, readback, system)
    return release, assembly, pin


def verify_build(release, assembly, inputs, readback, system):
    pg = positive(release["shape"]["postgresVersion"])
    guest = image(release["guest"])[1]
    kernel = image(release["kernel"])[1]
    physical = assembly["physical_kernel"]
    keys(physical, "profile_id kernel_release kernel_artifact_sha256 kernel_config_sha256 kernel_notes_sha256")
    require(assembly["kind"] == "normal-guest-assembly" and assembly["build_mode"] == "normal-split-v3"
            and positive(assembly["protocol_version"]) == 1 and "ordinary_guard" not in assembly
            and "ordinary_guard" not in inputs and inputs.get("base_sources")
            and assembly["image"].rsplit("@", 1)[-1] == guest and "@" in assembly["image"]
            and image(inputs["kernel_image"])[1] == kernel and guest != kernel
            and positive(assembly["postgres_major"]) == positive(inputs["postgres_major"]) == pg
            and physical == inputs["physical_kernel"] == system["kernel"]
            and physical["profile_id"] == assembly["physical_kernel_profile"]
            and physical["kernel_artifact_sha256"] == assembly["kernel_sha256"] == inputs["kernel_sha256"]
            and all(pinned(physical[k]) for k in physical if k.endswith("_sha256")),
            "Assembly does not bind the selected Guest, kernel and PG")
    runtime = assembly["runtime_elf_sha256"]
    keys(runtime, "compute_ctl neonvmd dsga_resource_guard")
    require(all(pinned(v) for v in runtime.values()) and
            all(pinned(assembly[k], 40) for k in ("compute_source", "guest_autoscaling_source",
                                                   "packaging_source", "postgres_source"))
            and (assembly["compute_source"], assembly["guest_autoscaling_source"]) ==
                (inputs["neon_source"], inputs["guest_autoscaling_source"]), "Missing source or ELF provenance")
    root, oci = readback["root"], readback["oci"]
    init = oci.get("root_disk_init")
    require(type(init) is dict and positive(init["protocol_version"]) == 1
            and init["commands"] == ["sh", "mv", "chown", "sysctl"]
            and init["outer_userspace_executed"] is True, "Missing native Guest init verification")
    require(readback["kind"] == "normal-guest-oci-readback" and positive(readback["protocol_version"]) == 1
            and pinned(inputs["builder_sha256"]) and readback["builder_sha256"] == inputs["builder_sha256"]
            and root["kind"] == "normal-guest-root-readback" and positive(root["protocol_version"]) == 1
            and root["architecture"] == oci["architecture"] == assembly["architecture"] == GUEST_PLATFORM
            and root["physical_kernel"] == physical and positive(root["postgres_major"]) == pg
            and root["runtime_elf_sha256"] == inputs["runtime_elf_sha256"] == runtime
            and root["postgres_elf_sha256"] == inputs["postgres_elf_sha256"] and pinned(root["postgres_elf_sha256"])
            and all(pinned(assembly[k]) and root[k] == assembly[k]
                    for k in ("native_birth_manifest_sha256", "system_manifest_sha256"))
            and oci["image_digest"] == guest and pinned(assembly["disk_sha256"])
            and oci["assets"]["disk.qcow2"][-1]["material"]["sha256"] == assembly["disk_sha256"]
            and oci["assets"]["vmlinuz"][-1]["material"]["sha256"] == assembly["kernel_sha256"],
            "Compact OCI readback differs from the release")


def geometry(spec, vm, physical):
    keys(spec, "id postgresVersion cpuMilli memoryMiB memorySlotBytes runnerMemoryBytes budget "
               "resourceLimits compactBoot postgresBirth split")
    cpu, mib, slot = (positive(spec[k]) for k in ("cpuMilli", "memoryMiB", "memorySlotBytes"))
    mem, pod = mib * MIB, positive(spec["runnerMemoryBytes"])
    require(cpu % 250 == 0 and cpu <= 1000 and mib < 1 << 31 and slot % (8*MIB) == 0
            and mem % slot == 0 and 1 <= mem // slot <= 512 and valid_runner_memory(pod, pod, mem),
            "Unsupported CPU, memory geometry or Runner budget")
    boot = spec["compactBoot"]
    version = positive(boot["protocol_version"])
    keys(boot, "protocol_version memory_bytes cpu_millicores kernel_core_kib kernel_sha256 pid_hard_limit" +
         (" concurrent_task_limit" if version == 2 else ""))
    core, pid = decimal(boot["kernel_core_kib"]), positive(boot["pid_hard_limit"])
    ceiling = positive(boot.get("concurrent_task_limit", pid))
    # Versioned SDK limits are protocol invariants, not site defaults.
    require(((version == 1 and 301 <= pid <= 512) or (version == 2 and pid == 4096 and ceiling == 300))
            and re.fullmatch(r"neon-linux-[a-z0-9._-]+-dsga-compact-fixed-v" + str(version), physical["profile_id"])
            and physical["kernel_release"].endswith("-dsga-compact-fixed-v" + str(version))
            and positive(boot["cpu_millicores"]) == cpu and decimal(boot["memory_bytes"]) == mem
            and core % 4 == 0 and core * 1024 < mem and boot["kernel_sha256"] == physical["kernel_artifact_sha256"],
            "Kernel, PID, VM or CPU binding differs")
    pg = spec["postgresBirth"]
    keys(pg, "protocol_version max_connections max_worker_processes")
    require(positive(pg["protocol_version"]) == 1 and 5 < positive(pg["max_connections"]) <= 100
            and positive(pg["max_worker_processes"]) <= 8, "Missing bounded PG startup")
    limits, budget = spec["resourceLimits"], spec["budget"]
    keys(budget, "minimum_guest_memory_bytes non_buffer_reserve_bytes bootstrap_buffer_bytes maximum_buffer_bytes")
    minimum, reserve, low, high = (positive(budget[k]) for k in ("minimum_guest_memory_bytes",
                                 "non_buffer_reserve_bytes", "bootstrap_buffer_bytes", "maximum_buffer_bytes"))
    keys(limits, "memory_max_bytes outside_upper_bytes system_memory_max_bytes address_space_max_bytes "
                 "pids_max_tasks huge_pools")
    normal, outside, system, tasks, address = (decimal(limits[k]) for k in ("memory_max_bytes",
        "outside_upper_bytes", "system_memory_max_bytes", "pids_max_tasks", "address_space_max_bytes"))
    require(limits["huge_pools"] == vm["resource_limits"]["huge_pools"] and
            len(limits["huge_pools"]) == 2 and
            {pool["page_size_kb"] for pool in limits["huge_pools"]} == {"2048", "1048576"} and
            all(pool["pages"] == "0" for pool in limits["huge_pools"]) and
            normal % GRANULE == system % GRANULE == address % GRANULE == minimum % slot == 0 and
            low % 8192 == high % 8192 == 0 and 16 * 8192 <= low <= high and low <= normal and
            high // 8192 <= ((1 << 31) - 1) // 2 and 0 < (minimum - reserve) // 1024 < 1 << 31 and
            reserve + high <= minimum <= mem and system <= outside and normal + outside <= minimum
            and tasks <= ceiling and address > 0, "Inconsistent physical, task or buffer budget")
    split = spec["split"]
    keys(split, "private_memory_max_bytes initial_arrays_memory_max_bytes private_pids_max_tasks")
    private, arrays = decimal(split["private_memory_max_bytes"]), decimal(split["initial_arrays_memory_max_bytes"])
    require(private % GRANULE == arrays % GRANULE == 0 and private + arrays <= normal
            and decimal(split["private_pids_max_tasks"]) < tasks, "Root role ceilings exceed the approved limit")
    return cpu, mib, slot, pod


def project(catalog, selection, material):
    release, assembly, pin = material
    spec = release["shape"]
    keys(selection, "postgresVersion id region")
    pg, flavor = positive(selection["postgresVersion"]), selection["id"]
    require(type(flavor) is str and flavor and pg == positive(spec["postgresVersion"]) and
            flavor == spec["id"] and flavor not in ("standard", "guest-hugetlb"),
            "Unknown Compact release selection")
    validate_flavor(flavor)
    result = deepcopy(catalog)
    rows = result["releases"]
    require(positive(result["protocol_version"]) == 3 and len(rows) < 32, "Incompatible catalog")
    matches = [row for row in rows if row["region"] == selection["region"] and identity(row) == (pg, "standard")]
    require(len(matches) == 1 and matches[0]["default_flavor"] is True
            and not any(row["region"] == selection["region"] and identity(row) == (pg, flavor) for row in rows),
            "Missing unique original standard profile or duplicate Compact release")
    row = deepcopy(matches[0])
    c = row["creation"]
    vm = c["vm"]
    guest = vm["generic_guest"]
    supply = guest["supply"]
    require(c["native_bootstrap_version"] == 3 and c["retained_catalog"] is True and
            vm["protocol_version"] == 5 and vm["architecture"] == "amd64" and
            not ({"compact_boot", "private_prewarm", "runtime_contract_version"} & vm.keys())
            and guest["protocol_version"] == 2 and supply["protocol_version"] == supply["qualified_birth_version"] == 1
            and not ({"cache_allocation", "huge_pool_ceiling"} & supply.keys())
            and guest["policy_templates"]["protocol_version"] == 1 and vm["runner_image"] == release["runner"]
            and supply["qualifier_image"] == release["qualifier"], "Incompatible site, Runner or issuer")
    for original, candidate in ((c["image"], release["guest"]), (vm["kernel_image"], release["kernel"])):
        require(image(original)[0] == image(candidate)[0] and original != candidate,
                "Carrier must use its installed repository and distinct Compact digest")
    pins = (pin, release["assemblySHA256"], assembly["native_birth_manifest_sha256"],
            release["guest"][-64:], release["kernel"][-64:])
    require(all(pinned(x) for x in pins) and len(set(pins)) == len(pins), "Invalid or reused Compact digest")
    physical = assembly["physical_kernel"]
    cpu, mib, slot, pod = geometry(spec, vm, physical)
    limits, budget = deepcopy(spec["resourceLimits"]), deepcopy(spec["budget"])
    assets = guest["policy_templates"]["templates"]
    policy = {entry["asset"]: entry["policy"] for entry in assets}
    require(len(assets) == len(policy) == 5, "Ambiguous templates")
    policy["dsga-physical-kernel.json"].update(physical)
    bootstrap = policy["dsga-kernel-bootstrap.json"]
    bootstrap["profile_id"] = physical["profile_id"]
    bootstrap["controls"]["pid_max"] = spec["compactBoot"]["pid_hard_limit"]
    policy["dsga-prebootstrap-system.json"].update(physical_profile_id=physical["profile_id"],
                                                boot_memory_upper_bytes=limits["system_memory_max_bytes"])
    policy["dsga-normal-split.json"].update(spec["split"], physical_profile_id=physical["profile_id"])
    native = policy["dsga-native-birth.json"]
    require(native["pg_major"] == pg and native["array_helper_protocol_version"] == 1,
            "Original native helper differs")
    native.update(build_manifest_sha256=assembly["native_birth_manifest_sha256"],
                  max_buffers=budget["maximum_buffer_bytes"]//8192, startup_buffers=budget["bootstrap_buffer_bytes"]//8192)
    row.pop("compute_sizing", None)
    row.update(default_flavor=False, bounds=dict(min_cpu_milli=cpu, max_cpu_milli=cpu,
                                                min_memory_mib=mib, max_memory_mib=mib))
    c.update(flavor_id=flavor, memory_slot_bytes=slot, budget=budget, image=release["guest"])
    vm.update(protocol_version=6, runtime_contract_version=1, kernel_image=release["kernel"],
              compact_boot=deepcopy(spec["compactBoot"]), resource_limits=limits,
              runner_pod_resources=dict(cpu_request_milli=cpu, cpu_limit_milli=cpu,
                                        memory_request_bytes=pod, memory_limit_bytes=pod))
    guest["postgres_birth"] = deepcopy(spec["postgresBirth"])
    # A Compact trial always has one physical target. Empty policy.Config
    # is deliberate and cannot advertise ordinary VM or cache elasticity.
    supply.update(automatic={}, targets=[dict(vm_memory_bytes=str(mib*MIB),
                                            normal_memory_max_bytes=limits["memory_max_bytes"])])
    rows.append(row)
    binding = dict(releaseSHA256=pin, assemblySHA256=release["assemblySHA256"],
                   nativeSHA256=assembly["native_birth_manifest_sha256"], guest=release["guest"], kernel=release["kernel"])
    return result, binding
