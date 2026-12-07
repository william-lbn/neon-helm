"""Bind acceptance to the installed Catalog or its settled standard Helm successor."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess

from standard_contract import input_manifest, private_state, safe_path
from standard_control_upgrade import manifest_digest


def original_install_inputs(site_file, site, installed, package=None):
    """Re-read the original release tools, values and Charts locked by this installation."""
    original = installed['inputSet']
    chart = safe_path(site_file.parent / site['releases']['control']['chart'])
    local = Path(__file__).resolve().parents[1]
    candidates = [safe_path(package)] if package is not None else [local, *chart.parents]
    for root in dict.fromkeys(candidates):
        tool = safe_path(root / 'tools/standard_contract.py')
        if not tool.is_file():
            continue
        # Locate the right release cheaply before re-reading the full input set.
        for name in ('SHA256SUMS', 'standard-source-lock.json'):
            expected = original['files'].get('release/' + name)
            path = safe_path(root / name)
            if expected and (not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
                break
        else:
            if input_manifest(site_file, site, tool) == original:
                return root
    raise RuntimeError('Original installation input set differs; provide --installed-package for the original release')


def catalog_for_acceptance(receipt_file, installed, entry, catalog, namespace_uid, helm_read=None):
    ns, release = entry['namespace'], entry['release']
    meta = catalog['metadata']
    if meta.get('deletionTimestamp') or meta['namespace'] != ns:
        raise RuntimeError('The live Catalog belongs to another namespace or is being deleted')
    original = [r for r in installed['createdResources'] if r['kind'] == 'Secret'
                and r['namespace'] == ns and r['name'] == meta['name']]
    if original:
        if len(original) == 1 and original[0]['uid'] == meta['uid']:
            return {'source': 'install', 'uid': meta['uid']}
        raise RuntimeError('The original Catalog Secret was replaced')

    def read_helm(*args):
        return subprocess.check_output(['helm', *args, '-n', ns], timeout=35)
    helm_read = helm_read or read_helm
    history = json.loads(helm_read('history', release, '-o', 'json'))
    latest = history[-1]
    revision = int(latest['revision'])
    if latest['status'] != 'deployed' or revision < 2 or catalog.get('immutable') is not True:
        raise RuntimeError('Expected a deployed Control revision and immutable Catalog')
    install = private_state(receipt_file.parent, readonly=True)
    if install.name != 'install' or receipt_file.name != 'receipt.json':
        raise RuntimeError('Expected the original standard install receipt')
    operation_dir = private_state(install.parent / 'control-upgrades' / f'{release}-r{revision-1}-r{revision}', readonly=True)
    state = json.loads(safe_path(operation_dir / 'receipt.json').read_bytes())
    op = state['original']
    selected = state['catalogs']['candidate']
    live_hash = hashlib.sha256(base64.b64decode(catalog['data']['catalog.json'], validate=True)).hexdigest()
    if not (state['stage'] == 'maintenance-exit-recorded' and state.get('exit')
            and int(state['targetRevision']) == revision and state['previousRevision'] == op['revision'] == revision-1
            and latest.get('description') == 'neon-control-upgrade ' + state['id']
            and (op['clusterUID'], op['namespaceUID'], op['namespace'], op['release']) ==
                (installed['clusterUID'], namespace_uid, ns, release)
            and (meta['name'], meta['uid'], live_hash) == (selected['name'], selected['uid'], selected['sha256'])
            and manifest_digest(helm_read('get','manifest',release,'--revision',str(revision)), ns) ==
                state['verified']['manifestDigest']):
        raise RuntimeError('Live Catalog or Helm state differs from the settled Control upgrade')
    if json.loads(helm_read('history', release, '-o', 'json'))[-1] != latest:
        raise RuntimeError('The Control release changed during Catalog verification')
    return {'source': 'standard-control-upgrade', 'operation': state['id'], 'revision': revision,
            'uid': meta['uid'], 'sha256': live_hash}
