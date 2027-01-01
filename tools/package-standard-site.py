#!/usr/bin/env python3
"""从已提交源码和明确的Linux工具组装可核对的标准站点包，不收集运行凭据。"""
import argparse,gzip,hashlib,io,json,pathlib,shutil,subprocess,tarfile
from standard_contract import product_version, set_product_version, product_receipt

p=argparse.ArgumentParser()
p.add_argument('--product-version', type=product_version, help='Product release label, for example v0.1')
p.add_argument('--control-plane-source',required=True);p.add_argument('--runtime-bin',required=True);p.add_argument('--host-proof',required=True);p.add_argument('--out',required=True);release=p.add_mutually_exclusive_group();release.add_argument('--c1-release',type=pathlib.Path);release.add_argument('--dual-release',type=pathlib.Path)
p.add_argument('--qualified-compute',type=pathlib.Path,help='Pinned original fixed-shape qualification manifest')
a=p.parse_args();repo=pathlib.Path(__file__).resolve().parents[1];cp=pathlib.Path(a.control_plane_source).resolve();bins=pathlib.Path(a.runtime_bin).resolve();out=pathlib.Path(a.out).resolve()
if a.qualified_compute is not None and a.dual_release is None:
 p.error('--qualified-compute requires --dual-release')
def git(path,*args):return subprocess.check_output(['git','-C',str(path),*args],timeout=60)
_commits = {path:git(path,'rev-parse','HEAD').decode().strip() for path in (repo, cp)}
def verify_sources():
 for source, expected in _commits.items():
  if (git(source,'rev-parse','HEAD').decode().strip() != expected or
      git(source,'status','--porcelain','--untracked-files=no').strip()):
   raise RuntimeError('Standard source changed before receipt')
for path in (repo,cp):
 if git(path,'status','--porcelain','--untracked-files=no').strip():raise RuntimeError('Commit source changes before assembling a release bundle')
proof=json.loads(pathlib.Path(a.host_proof).read_text())
if proof['status']!='built-and-tested' or proof['testSkip'] or proof['testFail']:raise RuntimeError('Actual native Host test proof required')
out.mkdir(parents=True);bundle=out/'neon-standard';bundle.mkdir();control=out/'control-source';control.mkdir()
for source,target,paths in [(repo,bundle,['charts','tools','profiles/standard-site','docs/standard','locks/pg17-helm-crd-source.json','README.md']),(cp,control,['charts/neon-control-plane'])]:
 with tarfile.open(fileobj=io.BytesIO(git(source,'archive','--format=tar',_commits[source],*paths))) as t:t.extractall(target,filter='data')
shutil.copytree(control/'charts/neon-control-plane',bundle/'control-plane-chart/neon-control-plane');shutil.rmtree(control);(bundle/'bin').mkdir()
for name in ('helm','node','host-decommission-check'):
 file=bins/name
 if file.is_symlink() or not file.is_file() or file.open('rb').read(4)!=b'\x7fELF':raise RuntimeError('Explicit Linux runtime binaries required')
 shutil.copy2(file,bundle/'bin'/name);(bundle/'bin'/name).chmod(0o555)
c1_release = None
if a.c1_release is not None:
 from standard_release_profile import apply_c1_release
 c1_release = apply_c1_release(bundle, repo, cp, git, a.c1_release)
dual_release = None
if a.dual_release is not None:
 from standard_b3_release import apply_dual_release
 dual_release = apply_dual_release(bundle, repo, cp, git, a.dual_release)
qualified_compute = None
if a.qualified_compute is not None:
 from standard_compute_profiles import verify_release
 qualified_compute = verify_release(bundle/'profiles/standard-site', cp, dual_release, a.dual_release, a.qualified_compute, git)
for file in (bundle/'profiles/standard-site').rglob('*.json'):
 value=file.read_text()
 if ('-----BEGIN '+'PRIVATE KEY-----') in value or '-----BEGIN CERTIFICATE-----' in value:raise RuntimeError('Runtime credentials or PKI cannot enter reusable profiles')
lock={'helmCommit':_commits[repo],'controlPlaneCommit':_commits[cp],'autoscalingSDKCommit':proof['sdkSource'],'hostNativeTests':{'pass':proof['testPass'],'fail':proof['testFail'],'skip':proof['testSkip']},'runtimeBinaries':{n:hashlib.sha256((bundle/'bin'/n).read_bytes()).hexdigest() for n in ('helm','node','host-decommission-check')}}
if c1_release is not None:
 lock['c1Release'] = c1_release
if qualified_compute is not None:
 lock['qualifiedComputeProfiles'] = qualified_compute
if dual_release is not None:
 lock['dualFlavorRelease'] = dual_release
 lock['hostDecommissionSDKCommit'] = proof['sdkSource']
 lock['controlPlaneSDKCommit'] = dual_release['source']['controlPlaneSDK']['git_commit']
from standard_neonvm_crd import supply as crd_supply
lock['neonvmCRDs']=crd_supply(bundle)[2]
from standard_contract import verify_packaged_control_charts, standard_archive_members, verify_standard_archive
# 对照发行锁来自的两个提交复核实际封包，避免只检查兼容 Chart。
def committed_control_chart(source, commit):
 return git(source,'rev-parse',commit+':charts/neon-control-plane').decode().strip()
verify_packaged_control_charts(bundle, git, repo, cp,
    committed_control_chart(repo, lock['helmCommit']), committed_control_chart(cp, lock['controlPlaneCommit']))
verify_sources()
set_product_version(lock, a.product_version)
source_lock = (json.dumps(lock, indent=2) + '\n').encode()
(bundle/'standard-source-lock.json').write_bytes(source_lock)
files = sorted(p for p in bundle.rglob('*') if p.is_file())
inventory = ''.join(hashlib.sha256(f.read_bytes()).hexdigest() + '  ' + f.relative_to(bundle).as_posix() + '\n'
                    for f in files).encode()
(bundle/'SHA256SUMS').write_bytes(inventory)
# 不依赖 tar 自带成员名来定义有效清单，先固定本轮输入。
members = standard_archive_members(bundle, inventory, source_lock)
archive = out/'neon-standard.tgz'
def normalized(info):
 info.uid=info.gid=0;info.uname=info.gname='';info.mtime=0;return info
with archive.open('xb') as file,gzip.GzipFile(filename='',mode='wb',fileobj=file,mtime=0) as compressed,tarfile.open(fileobj=compressed,mode='w') as t:t.add(bundle,arcname='neon-standard',filter=normalized)
archive_digest = verify_standard_archive(archive, members)
verify_sources()
if ((bundle/'SHA256SUMS').read_bytes() != inventory or
    (bundle/'standard-source-lock.json').read_bytes() != source_lock):
 raise RuntimeError('Verified standard inventory changed before receipt')
with archive.open('rb') as final:
 if hashlib.file_digest(final, 'sha256').hexdigest() != archive_digest:
  raise RuntimeError('Verified standard archive changed before receipt')
 archive_size = final.seek(0, 2)
result={'status':'bundled','archive':str(archive),'sha256':archive_digest,'bytes':archive_size,'source':lock}
result.update(product_receipt(source_lock))
(out/'receipt.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
