"""Project one independently reviewed Compact build onto a private site catalog.

No cluster access or workload submission. A site can choose one released ID,
not substitute any of the assembly, resource, kernel or PG inputs.
"""
from copy import deepcopy
import re

from standard_business_flavor import validate_flavor
from standard_cache_capacity import GRANULE, MAX_BYTES
from standard_compute_profiles import MIB, identity, valid_runner_memory
from standard_compute_sizing import QUANTUM, _bounds, _cpu_steps, _runner
from standard_release_profile import document, pinned, require

REQUEST = "neon-shared-compact-compute-pilot/v1"
CONTRACT = "neon-compact-compute-pilot/v1"
VERSION = "neon-compact-compute-material/v1"
MEASURED = "neon-compact-compute-material/v2"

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


def compact_cpu(value):
    # Existing Compact boot protocol limit. This is a capability check,
    # never the requested CPU or the set of publicly offered choices.
    return positive(value) % QUANTUM == 0 and value <= 1000


def runner_envelope(release, observations, directory):
    """Reduce only a reviewed, digest-bound coverage set from the same release.

    Init is a whole-Pod peak. Runtime excludes resident Guest RAM and therefore
    needs a separately attributed upper bound. Never infer either from requests,
    instantaneous RSS, or by subtracting configured RAM from a Pod counter.
    """
    require(pinned(release["runnerObservationsSHA256"]), "Missing observation approval")
    keys(observations, "apiVersion assemblySHA256 sourceLockSHA256 architecture runner kernel guest "
         "postgresVersion memoryMiB minCpuMilli maxCpuMilli hostOverheadBytes safetyMarginBytes runs")
    require(observations["apiVersion"] == "neon-runner-observations/v1" and
            observations["architecture"] == GUEST_PLATFORM.split("/")[1] and
            all(observations[k] == release[k] for k in ("sourceLockSHA256", "assemblySHA256", "runner", "kernel", "guest")),
            "Runner observations belong to a different release")
    for name in ("runner", "kernel", "guest"):
        image(observations[name])
    shape = release["shape"]
    low = positive(observations["minCpuMilli"])
    high = positive(observations["maxCpuMilli"])
    pg = positive(observations["postgresVersion"])
    mib = positive(observations["memoryMiB"])
    runs = observations["runs"]
    require(low <= positive(shape["cpuMilli"]) <= high and compact_cpu(low) and compact_cpu(high)
            and compact_cpu(shape["cpuMilli"]) and
            mib == positive(shape["memoryMiB"]) and pg == positive(shape["postgresVersion"]) and
            type(runs) is list and len(runs) == len(range(low, high + 1, QUANTUM)),
            "Missing qualification for the selected size")
    consumed, observed = set(), set()
    init_peak = runtime_peak = 0
    for run in runs:
        keys(run, "cpuMilli bootSHA256 loadSHA256 vmUID podUID initPeakBytes runtimeOverheadBytes "
                  "oomEvents complete")
        cpu = positive(run["cpuMilli"])
        require(cpu in range(low, high + 1, QUANTUM) and cpu not in observed and run["complete"] is True and
                type(run["oomEvents"]) is int and run["oomEvents"] == 0, "Incomplete or repeated Runner measurement")
        observed.add(cpu)
        for key in ("bootSHA256", "loadSHA256", "vmUID", "podUID"):
            value = run[key]
            valid = pinned(value) if key.endswith("SHA256") else (
                isinstance(value, str) and re.fullmatch("[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", value)
                and pinned(value.replace("-", ""), 32))
            require(valid and value not in consumed, "Duplicate or missing Runner original")
            consumed.add(value)
        for phase, metric in (("boot", "initPeakBytes"), ("load", "runtimeOverheadBytes")):
            # File names are derived only from digests. Read the independent
            # observations, never accept a peak copied into the summary alone.
            digest = run[phase + "SHA256"]
            record, _ = document(directory / (digest + ".json"), digest)
            keys(record, "apiVersion phase assemblySHA256 runner kernel guest postgresVersion "
                         "cpuMilli memoryMiB vmUID podUID complete oomEvents " + metric)
            require(record["apiVersion"] == "neon-runner-phase/v1" and record["phase"] == phase
                    and record["complete"] is True and type(record["oomEvents"]) is int and record["oomEvents"] == 0
                    and all(record[k] == observations[k] for k in ("assemblySHA256", "runner", "kernel", "guest"))
                    and all(record[k] == run[k] for k in ("vmUID", "podUID"))
                    and positive(record["cpuMilli"]) == cpu and positive(record["memoryMiB"]) == mib
                    and positive(record["postgresVersion"]) == pg and positive(record[metric]) == positive(run[metric]),
                    "Runner phase record differs from approved summary")
        init_peak = max(init_peak, positive(run["initPeakBytes"]))
        runtime_peak = max(runtime_peak, positive(run["runtimeOverheadBytes"]))
    return dict(protocol_version=1, evidence_sha256=release["runnerObservationsSHA256"],
                architecture=observations["architecture"], runner_image=release["runner"],
                kernel_image=release["kernel"], guest_image=release["guest"], postgres_version=pg,
                min_cpu_milli=low, max_cpu_milli=high, guest_bytes=mib*MIB, init_peak_bytes=init_peak,
                runtime_overhead_bytes=runtime_peak, safety_margin_bytes=positive(observations["safetyMarginBytes"]),
                host_overhead_bytes=positive(observations["hostOverheadBytes"]))


def required_runner_memory(envelope, cpu, guest):
    keys(envelope, "protocol_version evidence_sha256 architecture runner_image kernel_image guest_image "
                   "postgres_version min_cpu_milli max_cpu_milli guest_bytes init_peak_bytes "
                   "runtime_overhead_bytes safety_margin_bytes host_overhead_bytes")
    require(positive(envelope["protocol_version"]) == 1 and pinned(envelope["evidence_sha256"])
            and positive(envelope["guest_bytes"]) == positive(guest)
            and compact_cpu(cpu) and compact_cpu(envelope["min_cpu_milli"]) and compact_cpu(envelope["max_cpu_milli"])
            and positive(envelope["min_cpu_milli"]) <= cpu <= positive(envelope["max_cpu_milli"]),
            "Unqualified Runner selection")
    margin = positive(envelope["safety_margin_bytes"])
    return positive(max(guest + positive(envelope["host_overhead_bytes"]),
                        positive(envelope["init_peak_bytes"]) + margin,
                        guest + positive(envelope["runtime_overhead_bytes"]) + margin))


def released(path, pin, request):
    """Read only the named non-secret packer outputs beside the approved descriptor."""
    require(pinned(pin) and pin == request["compactReleaseSHA256"], "Missing independent Compact approval")
    release, _ = document(path, pin)
    measured = release.get("apiVersion") == MEASURED
    keys(release, "apiVersion sourceLockSHA256 assemblySHA256 guest kernel runner qualifier "
                  "guestManifestSHA256 kernelManifestSHA256 shape" + (" runnerObservationsSHA256" if measured else ""))
    require(release["apiVersion"] in (VERSION, MEASURED) and pinned(release["sourceLockSHA256"])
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
    native, _ = document(directory / "native-build.json", assembly["native_birth_manifest_sha256"])
    helper = native["array_helper"]
    require(positive(native["pg_major"]) == positive(release["shape"]["postgresVersion"])
            and native["runtime_closure"]["system_manifest_sha256"] == assembly["system_manifest_sha256"]
            and positive(helper["protocol_version"]) == 1 and pinned(helper["sha256"]),
            "Compact native helper or system manifest differs from the selected build")
    for role in ("guest", "kernel"):
        # The exact registry response bytes, not a JSON re-encoding.
        name = role + "ManifestSHA256"
        require(pinned(release[name]) and image(release[role])[1] == "sha256:" + release[name],
                "Manifest reference mismatch")
        manifest, _ = document(directory / (role + "-manifest.json"), release[name])
        require(manifest.get("schemaVersion") == 2 and
                (bool(manifest.get("layers")) or bool(manifest.get("manifests"))), "Invalid registry manifest")
    verify_build(release, assembly, inputs, readback, system)
    require("runner_envelope" not in assembly, "Unexpected Runner evidence in assembly")
    if measured:
        observations, _ = document(directory / "runner-observations.json", release["runnerObservationsSHA256"])
        # Do not modify the signed receipt or let the request set the memory budget.
        assembly = dict(assembly, runner_envelope=runner_envelope(release, observations, directory))
    return release, dict(assembly, verified_helper=helper), pin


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


def ordinary_hstates(pools):
    # The approved kernel, not the site's default VM, determines the hstates.
    # Match resourceguard.Limits validation. Ordinary memory reserves no huge pages.
    require(type(pools) is list and 1 <= len(pools) <= 32, "Invalid HugeTLB inventory")
    previous = 0
    for pool in pools:
        keys(pool, "page_size_kb pages")
        size = decimal(pool["page_size_kb"])
        require(previous < size <= ((1 << 64) - 1) // 1024 and pool["pages"] == "0",
                "Invalid or nonzero ordinary HugeTLB pool")
        previous = size


def geometry(spec, vm, physical, envelope=None):
    keys(spec, "id postgresVersion cpuMilli memoryMiB memorySlotBytes runnerMemoryBytes budget "
               "resourceLimits compactBoot postgresBirth split" + (" arrayHelper" if "arrayHelper" in spec else ""))
    cpu, mib, slot = (positive(spec[k]) for k in ("cpuMilli", "memoryMiB", "memorySlotBytes"))
    mem, pod = mib * MIB, positive(spec["runnerMemoryBytes"])
    require(compact_cpu(cpu) and mib < 1 << 31 and slot % (8*MIB) == 0
            and mem % slot == 0 and 1 <= mem // slot <= 512 and
            (valid_runner_memory(pod, pod, mem) if envelope is None else
             pod == required_runner_memory(envelope, cpu, mem)),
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
    ordinary_hstates(vm["resource_limits"]["huge_pools"])
    ordinary_hstates(limits["huge_pools"])
    require(normal % GRANULE == system % GRANULE == address % GRANULE == minimum % slot == 0 and
            low % 8192 == high % 8192 == 0 and 16 * 8192 <= low <= high and low <= normal and
            high // 8192 <= ((1 << 31) - 1) // 2 and 0 < (minimum - reserve) // 1024 < 1 << 31 and
            reserve + high <= minimum <= mem and system <= outside and normal + outside <= minimum
            and tasks <= ceiling and address > 0, "Inconsistent physical, task or buffer budget")
    split = spec["split"]
    keys(split, "private_memory_max_bytes initial_arrays_memory_max_bytes private_pids_max_tasks")
    private, arrays = decimal(split["private_memory_max_bytes"]), decimal(split["initial_arrays_memory_max_bytes"])
    require(private % GRANULE == arrays % GRANULE == 0 and private + arrays <= normal
            and decimal(split["private_pids_max_tasks"]) < tasks, "Root role ceilings exceed the approved limit")
    check_normal_floor(spec, arrays)
    return cpu, mib, slot, pod


def check_normal_floor(spec, arrays):
    """Reject infeasible releases before signing and before projection.

    kernelcore is a placement target. The Guard remains authoritative for
    present pages, allocator watermarks and the complete Outside charge.
    """
    core = decimal(spec["compactBoot"]["kernel_core_kib"]) * 1024
    private = decimal(spec["split"]["private_memory_max_bytes"])
    normal = decimal(spec["resourceLimits"]["memory_max_bytes"])
    # Same four page-counter batches as resourceguard.compactGuardBudget.
    base_page = 4096
    gap = 4 * 128 * base_page
    require(core % base_page == 0 and private + arrays + core + gap <= normal,
            "Startup partition exceeds the normal memory budget including kernel and counters")


def startup_charge(spec, native):
    """Guest accounting in bytes for the immutable helper and its four startup maps."""
    require(positive(native["pg_major"]) == positive(spec["postgresVersion"])
            and positive(native["array_helper_protocol_version"]) == 1 and "array_provider" not in native,
            "Expected the ordinary native helper")
    address, lock, reserve = (decimal(native["array_helper_" + name + "_bytes"])
                              for name in ("address_space_max", "memlock_upper", "reserve"))
    page = positive(native["page_bytes"])
    elements = native["element_bytes"]
    require(page == 4096 and type(elements) is list and len(elements) == 4 and
            page <= lock <= MIB and lock < address < reserve and address >= MIB and
            address % page == lock % page == reserve % page == 0, "Invalid ordinary helper memory contract")
    start, remainder = divmod(positive(spec["budget"]["bootstrap_buffer_bytes"]), 8192)
    require(start > 0 and not remainder, "Invalid startup buffer count")
    # The four allocations are mapped separately. Rounding the sum undercounts partial pages.
    initial = sum(((start * positive(width) + page - 1) // page) * page for width in elements)
    return positive(initial + reserve)


def bind_startup_partition(shape, native):
    """Issue a new shape before signing. Never resize a signed descriptor during projection."""
    spec = deepcopy(shape)
    require("arrayHelper" not in spec, "Cannot replace a signed helper binding")
    split = spec["split"]
    current = decimal(split["initial_arrays_memory_max_bytes"])
    private = decimal(split["private_memory_max_bytes"])
    normal = decimal(spec["resourceLimits"]["memory_max_bytes"])
    required = startup_charge(spec, native)
    capacity = max(current, ((required + GRANULE - 1) // GRANULE) * GRANULE)
    require(current % GRANULE == private % GRANULE == normal % GRANULE == 0 and
            private + capacity <= normal, "Startup partition exceeds the normal memory budget")
    check_normal_floor(spec, capacity)
    split["initial_arrays_memory_max_bytes"] = str(capacity)
    spec["arrayHelper"] = {name: native[name] for name in ARRAY_BINDING}
    return spec


ARRAY_BINDING = ("array_helper_address_space_max_bytes", "array_helper_memlock_upper_bytes",
                 "array_helper_reserve_bytes", "array_helper_elf_sha256")


def native_budget(spec, native, assembly):
    """Only the signed shape can tighten the verified helper. Preserve the file-charge margin."""
    if "verified_helper" in assembly:
        helper = assembly["verified_helper"]
        require(helper["path"] == native["array_helper_path"] and helper["sha256"] == native["array_helper_elf_sha256"]
                and positive(helper["protocol_version"]) == 1, "Installed helper differs from the Guest")
    policy = deepcopy(native)
    if "arrayHelper" in spec:
        limits = spec["arrayHelper"]
        keys(limits, " ".join(ARRAY_BINDING))
        require(pinned(limits["array_helper_elf_sha256"]) and
                limits["array_helper_elf_sha256"] == native["array_helper_elf_sha256"] and
                limits["array_helper_memlock_upper_bytes"] == native["array_helper_memlock_upper_bytes"],
                "Compact release cannot modify the installed helper identity or locked memory")
        original = decimal(native["array_helper_address_space_max_bytes"])
        selected = decimal(limits["array_helper_address_space_max_bytes"])
        if original != selected:
            require("verified_helper" in assembly and selected < original,
                    "Only a verified helper can use a smaller address space")
        require(decimal(limits["array_helper_reserve_bytes"]) - selected ==
                decimal(native["array_helper_reserve_bytes"]) - original,
                "Helper file charge must stay unchanged")
        policy.update(limits)
    require(startup_charge(spec, policy) <= decimal(spec["split"]["initial_arrays_memory_max_bytes"]),
            "Ordinary startup arrays and helper exceed the selected split")
    start = spec["budget"]["bootstrap_buffer_bytes"] // 8192
    policy.update(build_manifest_sha256=assembly["native_birth_manifest_sha256"],
                  max_buffers=spec["budget"]["maximum_buffer_bytes"] // 8192, startup_buffers=start)
    return policy


def _standard_source(row):
    """Accept installed ordinary parents, never inherit their CPU grants."""
    vm = row["creation"]["vm"]
    version = positive(vm["protocol_version"])
    if version == 5:
        return "runtime_contract_version" not in vm
    if version != 6 or "compute_sizing" not in row or vm.get("runtime_contract_version") != 1:
        return False
    sizing = row["compute_sizing"]
    require(type(sizing) is dict and {"default_bounds", "runner_floor"} <= sizing.keys()
            and not sizing.keys() - {"default_bounds", "runner_floor", "automatic_cpu"},
            "Missing or unknown committed parent sizing")
    lo, hi, low, high = _bounds(row["bounds"])
    left, right, first, last = _bounds(sizing["default_bounds"])
    floor = _runner(sizing["runner_floor"], lo, low)
    top = _runner(vm["runner_pod_resources"], hi, high)
    limits = vm["resource_limits"]
    if "automatic_cpu" in sizing:
        _cpu_steps(sizing["automatic_cpu"], row["bounds"])
    return (positive(vm["runtime_contract_version"]) == 1 and lo <= left <= right <= hi
            and low <= first <= last <= high and (left == right or "automatic_cpu" in sizing)
            and floor[0] == floor[1] <= top[0] == top[1] <= 64000
            and decimal(limits["system_memory_max_bytes"]) < decimal(limits["outside_upper_bytes"])
            and limits["huge_pools"] and all(p["pages"] == "0" for p in limits["huge_pools"]))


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
            _standard_source(row) and vm["architecture"] == "amd64" and
            not ({"compact_boot", "private_prewarm", "runner_envelope"} & vm.keys())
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
    envelope = assembly.get("runner_envelope")
    require(("runner_envelope" in assembly) == (envelope is not None) ==
            (release.get("apiVersion") == MEASURED) == ("runnerObservationsSHA256" in release),
            "Missing or unexpected measured Runner envelope")
    if envelope is not None:
        require(envelope["evidence_sha256"] == release["runnerObservationsSHA256"]
                and envelope["architecture"] == vm["architecture"] and positive(envelope["postgres_version"]) == pg
                and all(envelope[k+"_image"] == release[k] for k in ("guest", "runner", "kernel")),
                "Runner evidence mismatch")
        vm["runner_envelope"] = deepcopy(envelope)
    cpu, mib, slot, pod = geometry(spec, vm, physical, envelope)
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
    projected = native_budget(spec, native, assembly)
    narrowed = projected["array_helper_address_space_max_bytes"] != native["array_helper_address_space_max_bytes"]
    native.update(projected)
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
    if narrowed:
        # This binding goes to the private pilot, never to the tenant request.
        binding["arrayHelper"] = deepcopy(spec["arrayHelper"])
    return result, binding
