"""Offline evidence for the release packager. The input digest comes from trusted CI."""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import tarfile
import zipfile


CONTROL = 'github.com/william-lbn/control-plane/api'
MODULE = 'github.com/neondatabase/autoscaling'
FORK = 'github.com/william-lbn/autoscaling'
PROGRAMS = ('control-api', 'control-worker')
PREFIX = 'opt/neon-control/'
DOCKERFILE = 'cb653dc70d8045743c3798e3dcbb5f85990733aa862cd8934e14704338faf7a7'
BUILD = 'build/result.json'
HARBOR = 'harbor/result.json'
MANIFEST = 'harbor/api-manifest.json'
LOCKS = tuple(f'{root}/api/go.{suffix}' for root in ('parent', 'source') for suffix in ('mod', 'sum'))
FILES = {BUILD, HARBOR, MANIFEST, 'source/Dockerfile.api', 'control-sdk.zip', *LOCKS}
MIB = 1 << 20
OCI = 'application/vnd.oci.image.'
DOCKER = 'application/vnd.docker.'


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pinned(value, length=64):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % length, value) and len(set(value)) > 1


def document(data):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), 'duplicate JSON key')
        return obj
    def invalid(_):
        raise ValueError('invalid JSON number')
    obj = json.loads(data.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid)
    require(isinstance(obj, dict), 'JSON object required')
    return obj


def read(root, path, digest, limit=8*MIB, size=None):
    # All relative names are constants or constructed from checked content digests.
    require(pinned(digest), 'missing external pin')
    file = root / path
    require(file.resolve(strict=True) == file, 'aliased input')
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit
                and (size is None or info.st_size == size), 'invalid input file or size')
        data = stream.read(info.st_size + 1)
    require(len(data) == info.st_size and sha(data) == digest, 'input digest mismatch')
    return data


def locks(previous, sdk, old_mod, old_sum, new_mod, new_sum):
    for row in (previous, sdk):
        require(set(row) == {'module', 'replacementModule', 'version', 'sum', 'goModSum',
                             'git_commit', 'tree', 'zipSHA256'}
                and row['module'] == MODULE and row['replacementModule'] == FORK
                and all(pinned(row[k], 40) for k in ('git_commit', 'tree')) and pinned(row['zipSHA256'])
                and re.fullmatch(r'v0\.0\.0-\d{14}-' + row['git_commit'][:12], row['version'])
                and all(re.fullmatch(r'h1:[A-Za-z0-9+/]{43}=', row[k]) for k in ('sum', 'goModSum')),
                'invalid SDK identity')
    # 相同 SDK 重建 API 也必须独立验证最终二进制。此路径不允许只改一项校验和。
    unchanged = previous == sdk
    require(unchanged or previous['git_commit'] != sdk['git_commit'], 'changed metadata on same SDK commit')
    before, after = [(f"replace {MODULE} => {FORK} " + s['version'] + '\n').encode()
                     for s in (previous, sdk)]
    require(old_mod.splitlines(True).count(before) == new_mod.splitlines(True).count(after) == 1
            and old_mod.replace(before, after, 1) == new_mod
            and new_mod.splitlines()[0] == ('module ' + CONTROL).encode(), 'unexpected go.mod change')
    refs = [s.split() for s in new_mod.decode().splitlines() if MODULE in s or FORK in s]
    require(len(refs) == 2 and len(refs[0]) == 2 and refs[0][0] == MODULE
            and re.fullmatch(r'v0\.0\.0-\d{14}-[a-f0-9]{12}', refs[0][1])
            and refs[1] == after.decode().split(), 'ambiguous direct dependency')
    def lines(row):
        return [(FORK + ' ' + row['version'] + suffix + ' ' + row[key] + '\n').encode()
                for suffix, key in (('', 'sum'), ('/go.mod', 'goModSum'))]
    old, new = lines(previous), lines(sdk)
    require(all(old_sum.splitlines(True).count(line) == 1 for line in old)
            and b''.join(old) in old_sum
            and (new_sum == old_sum if unchanged else
                 (not any(s.startswith(tuple(line.rsplit(b' ', 1)[0] + b' ' for line in new))
                          for s in old_sum.splitlines())
                  and old_sum.replace(b''.join(old), b''.join(old + new), 1) == new_sum)),
            'unexpected go.sum change')
    return refs[0][1]


def sdk_archive(data, sdk):
    require(sha(data) == sdk['zipSHA256'], 'wrong SDK archive')
    prefix = FORK + '@' + sdk['version'] + '/'
    hashes = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        require(len({i.filename.casefold() for i in entries}) == len(entries)
                and sum(i.file_size for i in entries) <= 500*MIB, 'SDK archive inventory')
        for info in entries:
            name = info.filename
            path = name[len(prefix):]
            require(name.startswith(prefix) and info.orig_filename == name
                    and not set(path.split('/')) & {'', '.', '..', 'vendor'}
                    and not set(path) & {'\\', '\r', '\n'} and not path.endswith('/go.mod')
                    and stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG), 'invalid module path')
            raw = archive.read(info)
            if path == 'go.mod':
                require(raw.splitlines()[:1] == [('module ' + MODULE).encode()], 'SDK module path')
            hashes[name] = sha(raw)
    def h1(rows):
        body = ''.join(rows[name] + '  ' + name + '\n' for name in sorted(rows))
        return 'h1:' + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
    require(h1(hashes) == sdk['sum'] and prefix + 'go.mod' in hashes
            and h1({'go.mod': hashes[prefix + 'go.mod']}) == sdk['goModSum'], 'SDK h1 mismatch')


def go_block(data):
    """Static linux/amd64 ELF, Go inline metadata, never executed."""
    require(64 < len(data) <= 256*MIB and data[:7] == b'\x7fELF\x02\x01\x01', 'ELF header')
    kind, machine, version, entry, base = struct.unpack_from('<HHIQQ', data, 16)
    size, count = struct.unpack_from('<HH', data, 54)
    require((kind, machine, version, size) == (2, 62, 1, 56) and 0 < count < 4096
            and 64 <= base <= len(data) - size*count, 'ELF program headers')
    executable = False
    locations = []
    marker = b'\xff Go buildinf:'
    for i in range(count):
        typ, flags, pos, addr, _, n, mem, _ = struct.unpack_from('<IIQQQQQQ', data, base + size*i)
        require(typ not in (2, 3) and pos+n <= len(data), 'dynamic or malformed executable')
        if typ != 1:
            continue
        require(n <= mem and flags & 3 != 3, 'ELF segment')
        executable |= bool(flags & 1) and addr <= entry < addr+n
        if flags & 3 == 2:
            where = data.find(marker, pos, pos+n)
            if where >= 0:
                require(data.find(marker, where+1, pos+n) == -1, 'duplicate build info')
                locations.append((where, pos+n))
    require(executable and len(locations) == 1, 'ambiguous Go build information')
    off, end = locations[0]
    require(off % 16 == 0 and off+32 <= end and data[off+14:off+16] == b'\x08\x02', 'Go encoding')
    def take(pos):
        length = 0
        for i in range(5):
            require(pos < end, 'truncated build info')
            byte = data[pos]
            pos += 1
            length |= (byte & 127) << (i * 7)
            if byte < 128:
                require(0 < length <= 2*MIB and pos+length <= end, 'Go data bounds')
                return data[pos:pos+length], pos+length
        raise ValueError('Go data length')
    tool, cursor = take(off+32)
    details, _ = take(cursor)
    require(re.fullmatch(rb'go1\.\d+\.\d+', tool) and len(details) > 32
            and details[-17:-16] == b'\n', 'Go metadata framing')
    return details[16:-16]


def embedded(block, name, sdk, required):
    rows = [line.split() for line in block.decode().splitlines() if line.strip()]
    require(name in PROGRAMS and [r for r in rows if r[0] == 'path'] == [['path', CONTROL+'/cmd/'+name]]
            and [r for r in rows if r[0] == 'mod'] == [['mod', CONTROL, '(devel)']], 'wrong Go program')
    dep = ['dep', MODULE, required]
    replacement = ['=>', FORK, sdk['version'], sdk['sum']]
    refs = [i for i, row in enumerate(rows) if row[0] in ('dep', '=>') and row[1] in (MODULE, FORK)]
    require(len(refs) == 2 and refs[1] == refs[0]+1 and rows[refs[0]:refs[1]+1] == [dep, replacement]
            and (refs[1]+1 == len(rows) or rows[refs[1]+1][0] != '=>'), 'wrong embedded SDK')
    settings = [row[1] for row in rows if row[0] == 'build']
    for expected in ('GOARCH=amd64', 'GOOS=linux', 'CGO_ENABLED=0', '-trimpath=true'):
        key = expected.split('=')[0] + '='
        require([s for s in settings if s.startswith(key)] == [expected], 'wrong build settings')
    require(not any(s.startswith('vcs') for s in settings), 'unexpected VCS settings')
    return dict(command='./cmd/'+name, module=dep[1], replacementModule=replacement[1],
                version=replacement[2], sum=replacement[3])


def layer_bytes(data, media, diff_id):
    if media in (OCI+'layer.v1.tar+gzip', DOCKER+'image.rootfs.diff.tar.gzip'):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(320*MIB+1)
    else:
        require(media in (OCI+'layer.v1.tar', DOCKER+'image.rootfs.diff.tar'), 'unsupported compression')
    require(0 < len(data) <= 320*MIB and len(data) % 512 == 0 and 'sha256:'+sha(data) == diff_id,
            'uncompressed layer mismatch')
    return data


def layer_entries(data, inventory):
    """This scratch image uses COPY only. Reject ambiguous overlays instead of emulating them."""
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:', errorlevel=2) as archive:
        for entry in archive:
            path = entry.name
            parts = path.split('/')
            regular = entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
            require(not set(parts) & {'', '.', '..'} and not any(p.startswith('.wh.') for p in parts)
                    and not set(path) & {'\\', '\n', '\r', '\x00'} and not entry.linkname
                    and (regular or entry.isdir()) and entry.sparse is None
                    and not set(entry.pax_headers) - {'mtime', 'atime', 'ctime'}
                    and path not in seen and len(inventory) < 100000, 'unsupported tar entry')
            seen.add(path)
            for n in range(1, len(parts)):
                parent = '/'.join(parts[:n])
                require(inventory.setdefault(parent, 'dir') == 'dir', 'masked ancestor')
            if entry.isdir():
                require(entry.size == 0 and inventory.setdefault(path, 'dir') == 'dir', 'directory shadow')
                continue
            require(path not in inventory and 0 <= entry.size <= 256*MIB, 'overwritten file')
            inventory[path] = 'file'
            if path in {PREFIX+n for n in PROGRAMS}:
                require(entry.uid == entry.gid == 0 and entry.mode & 0o7777 in (0o755, 0o555)
                        and entry.size > 64, 'unexpected program permissions')
                with archive.extractfile(entry) as f:
                    raw = f.read()
                require(len(raw) == entry.size, 'short executable')
                yield parts[-1], raw
        require(len(data) - archive.offset >= 1024 and not any(memoryview(data)[archive.offset:]),
                'missing end markers or trailing tar payload')


def verify_records(plan, build, harbor, manifest):
    files = plan['files']
    commit, tree = plan['controlCommit'], plan['controlTree']
    require(pinned(commit, 40) and pinned(tree, 40) and build['status'] == 'BUILT_VERIFIED'
            and harbor['status'] == 'PUBLISHED_VERIFIED' and harbor['cluster_deployed'] is False
            and harbor['build_sha256'] == files[BUILD] and harbor['commit'] == build['commit'] == commit
            and harbor['tree'] == build['source']['tree'] == tree
            and pinned(harbor['chart_tree'], 40) and harbor['chart_tree'] == build['source']['control_chart_tree']
            and pinned(build['integration_tests_sha256'])
            and build['integration_tests_sha256'] == harbor['integration_tests_sha256'], 'build linkage')
    require(manifest['schemaVersion'] == 2 and manifest['mediaType'] in
            (OCI+'manifest.v1+json', DOCKER+'distribution.manifest.v2+json')
            and 'manifests' not in manifest and 'subject' not in manifest and 'artifactType' not in manifest
            and manifest['config']['mediaType'] in (OCI+'config.v1+json', DOCKER+'container.image.v1+json')
            and isinstance(manifest['layers'], list) and 2 <= len(manifest['layers']) <= 32, 'API manifest')
    image = harbor['images']['api']
    digest = 'sha256:'+files[MANIFEST]
    host, _, ref = image['reference'].partition('/')
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*(?::\d+)?', host) and host.lower() != 'registry.invalid'
            and host == plan['registry']
            and ref == 'neon/dsga403-control-api@' + digest and image['digest'] == digest
            and image['source_commit'] == commit and image['staging_and_harbor_identical'] is True
            and image['config'] == manifest['config']['digest'] == build['images']['api']['config_id']
            and image['blobs_verified'] == len({d['digest'] for d in [manifest['config'], *manifest['layers']]}),
            'wrong Harbor API receipt')


def programs(root, manifest, sdk, required):
    def blob(d, limit):
        require(re.fullmatch('sha256:[0-9a-f]{64}', d['digest']) and type(d['size']) is int
                and 'data' not in d and 'urls' not in d, 'invalid OCI descriptor')
        digest = d['digest'][7:]
        return read(root, 'blobs/sha256/'+digest, digest, limit, d['size'])
    config = document(blob(manifest['config'], 8*MIB))
    runtime, rootfs = config['config'], config['rootfs']
    diff_ids = rootfs['diff_ids']
    require(config['os'] == 'linux' and config['architecture'] == 'amd64'
            and rootfs['type'] == 'layers' and isinstance(diff_ids, list) and len(diff_ids) == len(manifest['layers'])
            and runtime['Entrypoint'] == ['/'+PREFIX+'control-api'] and runtime['User'] == '65532:65532'
            and not runtime.get('Cmd') and not runtime.get('Volumes'), 'unsupported runtime configuration')
    inventory, results = {}, {}
    for desc, diff_id in zip(manifest['layers'], diff_ids, strict=True):
        layer = layer_bytes(blob(desc, 320*MIB), desc['mediaType'], diff_id)
        in_layer = []
        for name, data in layer_entries(layer, inventory):
            in_layer.append(name)
            info = embedded(go_block(data), name, sdk, required)
            results[name] = dict(elfSHA256=sha(data), **info)
        require(len(in_layer) <= 1, 'combined program layer')
    require(tuple(results) == PROGRAMS and len({r['elfSHA256'] for r in results.values()}) == 2,
            'missing, reordered or duplicate control binaries')
    return results


def receipt(plan, result):
    files = plan['files']
    return dict(controlCommit=plan['controlCommit'], controlTree=plan['controlTree'],
                apiBuildSHA256=files[BUILD], apiManifestSHA256=files[MANIFEST],
                apiHarborSHA256=files[HARBOR], apiDockerfileSHA256=files['source/Dockerfile.api'],
                goModSHA256=files['source/api/go.mod'], goSumSHA256=files['source/api/go.sum'],
                sdk=plan['sdk'], programs=result)


def produce(root, pin_sha256):
    """Return a receipt only after verifying all immutable inputs and every layer."""
    root = Path(root).absolute()
    require(root.is_dir() and root.resolve(strict=True) == root, 'expected local immutable input directory')
    plan = document(read(root, 'inputs.json', pin_sha256, MIB))
    require(set(plan) == {'controlCommit', 'controlTree', 'previous', 'sdk', 'files', 'registry'}
            and set(plan['files']) == FILES and plan['files']['source/Dockerfile.api'] == DOCKERFILE,
            'unexpected source profile')
    files, sdk = plan['files'], plan['sdk']
    require(sdk['zipSHA256'] == files['control-sdk.zip'], 'different selected module')
    read(root, 'source/Dockerfile.api', DOCKERFILE)
    build, harbor, manifest = [document(read(root, p, files[p])) for p in (BUILD, HARBOR, MANIFEST)]
    verify_records(plan, build, harbor, manifest)
    required = locks(plan['previous'], sdk, *(read(root, k, files[k]) for k in LOCKS))
    sdk_archive(read(root, 'control-sdk.zip', sdk['zipSHA256'], 500*MIB), sdk)
    result = programs(root, manifest, sdk, required)
    return receipt(plan, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--inputs-sha256', required=True)
    parser.add_argument('--out', type=Path, required=True, help='existing trusted empty output directory')
    args = parser.parse_args()
    receipt = produce(args.root, args.inputs_sha256)
    data = (json.dumps(receipt, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()
    out = args.out.absolute()
    require(out.resolve(strict=True) == out and out.is_dir() and not out.is_relative_to(args.root.absolute()),
            'separate output directory required')
    with (out/'control-sdk.json').open('xb') as f:
        f.write(data)
    print(sha(data))


if __name__ == '__main__':
    main()
