"""为固定内存普通页目录预留缓存切换的同时峰值。只生成发行输入，原生签发仍独立复核。"""
import argparse
import copy
import hashlib
import json
from pathlib import Path

GRANULE = 64 << 10
MAX_BYTES = (1 << 63) - 1


def require(ok, message):
    if not ok:
        raise ValueError(message)


def number(n, minimum=1):
    if type(n) is str and n.isascii() and n.isdecimal() and str(int(n)) == n:
        n = int(n)
    require(type(n) is int and minimum <= n <= MAX_BYTES, "整数的类型、编码或范围错误")
    return n


def ceiling(n, unit):
    return number(((n + unit - 1) // unit) * unit)


def plan(creation):
    """以原冷启动父上限保留所有未知费用，仅增加已知的 P/A 峰值差。"""
    vm = creation["vm"]
    guest = vm["generic_guest"]
    supply = guest["supply"]
    cache = supply["cache_allocation"]
    require(cache["protocol_version"] == 1, "不支持的缓存合同")
    limits = vm["resource_limits"]
    parent, = supply["targets"]
    n0 = number(limits["memory_max_bytes"])
    size = number(parent["vm_memory_bytes"])
    require(n0 == number(parent["normal_memory_max_bytes"]) and n0 % GRANULE == 0,
            "出生与签发的普通页上限不一致或未对齐")
    require(all(number(p["pages"], 0) == 0 for p in limits["huge_pools"]), "不能混用大页预算")

    def policy(name):
        value, = (t["policy"] for t in guest["policy_templates"]["templates"] if t["asset"] == name)
        return value

    split = policy("dsga-normal-split.json")
    abi = policy("dsga-native-birth.json")
    private = number(split["private_memory_max_bytes"])
    arrays = number(split["initial_arrays_memory_max_bytes"])
    floor = number(split["private_base_floor_bytes"])
    require(floor <= private and private + arrays <= n0, "冷启动分区超过原承诺")
    require(abi["pg_major"] == creation["postgres_version"], "版本与原生布局不一致")
    page = number(abi["page_bytes"])
    elements = [number(n) for n in abi["element_bytes"]]
    require(len(elements) == 4 and page == 4096, "缺少普通页四数组的布局")
    start, maximum = number(abi["startup_buffers"]), number(abi["max_buffers"])
    reserve = number(abi["array_helper_reserve_bytes"])
    by_id, cold, vectors = {}, set(), set()
    require(1 <= len(cache["targets"]) <= 32 and len(cache["transitions"]) <= 128, "目录规模越界")
    for item in cache["targets"]:
        name = item["id"]
        buffers = number(item["buffers"])
        lfc = number(item["lfc_limit_bytes"], 0)
        require(type(name) is str and name and name not in by_id and (buffers, lfc) not in vectors,
                "目标名称或向量重复")
        require(number(item["vm_memory_bytes"]) == size and start <= buffers <= maximum
                and lfc % (1 << 20) == 0, "缓存目标不符合原 VM、数组或文件缓存范围")
        p = ceiling(floor + lfc, GRANULE)
        a = ceiling(reserve + sum(ceiling(buffers * n, page) for n in elements), GRANULE)
        by_id[name] = (p, a, buffers)
        vectors.add((buffers, lfc))
        if buffers == start and lfc == 0:
            cold.add(name)
    require(len(cold) == 1, "须有唯一的冷启动目标")
    peak = max(private + arrays, *(p + a for p, a, _ in by_id.values()))
    seen = set()
    for edge in cache["transitions"]:
        src, dst = edge["from"], edge["to"]
        require(src in by_id and dst in by_id and (src, dst) not in seen, "切换路径缺失目标或重复")
        seen.add((src, dst))
        p, a, b = by_id[src]
        q, d, e = by_id[dst]
        require(b != e, "当前协议只支持共享缓冲区随之改变的路径")
        # 从冷启动切出时，旧 P/A 上限仍在原账本中。两个维度分别取大值。
        if src in cold:
            p, a = max(p, private), max(a, arrays)
        peak = max(peak, max(p, q) + max(a, d))
    retained = n0 - private - arrays
    normal = ceiling(peak + retained, GRANULE)
    require(normal + number(limits["outside_upper_bytes"]) <= size, "父预算与外部预留超过 VM")
    return normal


def generate(raw, expected_digest):
    require(hashlib.sha256(raw).hexdigest() == expected_digest, "必须使用锁定的冷启动目录")
    source = json.loads(raw)
    result = copy.deepcopy(source)
    count = 0
    for row in result["releases"]:
        c = row["creation"]
        vm = c["vm"]
        supply = vm.get("generic_guest", {}).get("supply", {})
        if supply.get("cache_allocation") is None:
            continue
        bounds = row["bounds"]
        require(bounds["min_memory_mib"] == bounds["max_memory_mib"]
                and number(bounds["min_memory_mib"]) << 20 == number(supply["targets"][0]["vm_memory_bytes"]),
                "只支持固定内存且与签发目标一致的缓存规格")
        normal = plan(c)
        vm["resource_limits"]["memory_max_bytes"] = str(normal)
        supply["targets"][0]["normal_memory_max_bytes"] = str(normal)
        count += 1
    require(count > 0, "目录中没有需要规划的缓存规格")
    return (json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("cold_catalog", type=Path)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--out", required=True, type=Path)
    args = cli.parse_args()
    raw = generate(args.cold_catalog.read_bytes(), args.sha256)
    with args.out.open("xb") as output:
        output.write(raw)
    print(hashlib.sha256(raw).hexdigest())
