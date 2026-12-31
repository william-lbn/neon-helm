"""Bind the private SQL wake protocol to a trusted qualified-site release.

The issuer supplies the original build.json, harbor.json and manifest.json for
api, adapter and proxy under the usual site-control-<commit prefix> directory.
Adapter and Proxy need their own receipts in the API publication format.
The issuer also pins source.neonCommit/neonTree, extends workloadCommits and
workloadImages, and approves encode(sql_wake_artifacts(lock, originals)) as
sql-wake/artifacts.json. Pin all ten files in both existing evidence maps.
Site settings cannot supply any of these records or choose their location.
"""
from hashlib import sha256
import json
from pathlib import Path
import re

from standard_contract import safe_path
from standard_release_profile import (digest, document, encode, pinned, published_reference,
                                      require, require_document)


APPROVAL = 'sql-wake/artifacts.json'
ROLES = {'api': ('apiWorker', 'dsga403-control-api'),
         'adapter': ('adapter', 'neon-candidate-control-adapter'),
         'proxy': ('proxy', 'neon-proxy')}
RECORDS = tuple(f'{role}/{file}.json' for role in ROLES for file in ('build', 'harbor', 'manifest'))


def _publication(role, docs, pins, commit, tree, descriptor):
    build, harbor, manifest = (docs[f'{role}/{name}.json'] for name in ('build', 'harbor', 'manifest'))
    image = harbor['images'][role]
    reference = image['reference']
    registry = reference.split('/', 1)[0]
    manifest_id = 'sha256:' + pins[f'{role}/manifest.json']
    require(registry and registry.lower() != 'registry.invalid' and
            build['status'] == 'BUILT_VERIFIED' and harbor['status'] == 'PUBLISHED_VERIFIED' and
            harbor['build_sha256'] == pins[f'{role}/build.json'] and
            harbor['commit'] == build['commit'] == image['source_commit'] == commit and
            harbor['tree'] == build['source']['tree'] == tree and
            harbor['opt_in_helm_commit'] == descriptor['siteToolSource'] and
            pinned(build['integration_tests_sha256']) and
            harbor['integration_tests_sha256'] == build['integration_tests_sha256'] and
            image['staging_and_harbor_identical'] is True and image['digest'] == manifest_id and
            reference.endswith('@' + manifest_id), 'SQL wake publication source or digest differs')
    if role == 'api':
        require(harbor['chart_tree'] == build['source']['control_chart_tree'] == descriptor['controlChartTree'],
                'SQL wake control chart differs')
    require(manifest['schemaVersion'] == 2 and isinstance(manifest['layers'], list) and manifest['layers'] and
            image['config'] == manifest['config']['digest'] == build['images'][role]['config_id'],
            'SQL wake image configuration differs')
    blobs = {part['digest'] for part in [manifest['config'], *manifest['layers']]}
    require(all(digest(d) for d in blobs) and manifest_id not in blobs and
            type(image['blobs_verified']) is int and image['blobs_verified'] == len(blobs),
            'SQL wake publication readback differs')
    return published_reference(reference, registry, ROLES[role][1])


def sql_wake_artifacts(lock, originals):
    """Construct the release approval from nine original byte strings, without writing the lock."""
    try:
        release, desc = lock['dualFlavorRelease'], lock['controlRelease']
        source = release['source']
        cp, cp_tree = source['controlPlaneCommit'], source['controlPlaneTree']
        neon, neon_tree = source['neonCommit'], source['neonTree']
        require(all(pinned(v, 40) for v in (cp, cp_tree, neon, neon_tree, desc['controlChartTree'],
                                            desc['siteToolSource'], desc['helmCommit'])) and
                cp == lock['controlPlaneCommit'] == desc['controlPlaneCommit'] and
                cp_tree == desc['controlInputs']['controlTree'] and
                source['auditedControlChartTree'] == desc['controlChartTree'] and
                lock['helmCommit'] == desc['helmCommit'] and cp != neon and
                release['workloadImages'] == desc['workloadImages'], 'SQL wake release source differs')
        require(set(originals) == set(RECORDS), 'Expected the three SQL wake publications')
        pins = {name: sha256(raw).hexdigest() for name, raw in originals.items()}
        docs = {name: json.loads(raw, object_pairs_hook=require_document) for name, raw in originals.items()}
        images = {}
        for role, (key, _) in ROLES.items():
            commit, tree = (neon, neon_tree) if role == 'proxy' else (cp, cp_tree)
            ref = _publication(role, docs, pins, commit, tree, desc)
            require(source['workloadCommits'][key] == commit and release['workloadImages'][key] == ref,
                    'SQL wake workload differs from source or image pin')
            images[key] = ref
        return dict(apiVersion='neon-standard-sql-wake-artifacts/v1', controlPlaneCommit=cp,
                    controlPlaneTree=cp_tree, neonCommit=neon, neonTree=neon_tree,
                    siteToolSource=desc['siteToolSource'], controlChartTree=desc['controlChartTree'],
                    workloadImages=images, evidenceSHA256={k: pins[k] for k in RECORDS})
    except (KeyError, TypeError, AttributeError) as err:
        raise ValueError('Incomplete SQL wake publication') from err


def _verify(lock, registry, values, read, *, image_project='neon'):
    try:
        release, desc = lock['dualFlavorRelease'], lock['controlRelease']
        commit = lock['controlPlaneCommit']
        require(pinned(commit, 40), 'Invalid SQL wake source')
        prefix = 'docs/standard/evidence/site-control-' + commit[:12] + '/'
        records = {}
        for name in (APPROVAL, *RECORDS):
            pin = desc['evidenceSHA256'][name]
            require(pinned(pin) and release['evidenceSHA256'][prefix + name] == pin,
                    'SQL wake release evidence inventories differ')
            raw = read(prefix + name)
            require(sha256(raw).hexdigest() == pin, 'SQL wake release evidence changed')
            records[name] = raw
        approval = records.pop(APPROVAL)
        expected = sql_wake_artifacts(lock, records)
        require(approval == encode(expected), 'SQL wake approval differs from the original publications')
        actual = {'apiWorker': values['control']['api']['image']['reference'],
                  'adapter': values['adapter']['image'],
                  'proxy': values['core']['global']['componentImages']['proxy']}
        require(isinstance(registry, str) and re.fullmatch(r'[^/@\s]+', registry) and
                registry.lower() != 'registry.invalid' and
                isinstance(image_project, str) and
                re.fullmatch(r'[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*', image_project) and
                all(actual[k] == registry + '/' + image_project + '/' + ref.split('/', 2)[2]
                    for k, ref in expected['workloadImages'].items()), 'SQL wake site images differ')
        return sha256(approval).hexdigest()
    except (KeyError, TypeError, AttributeError, OSError, RuntimeError) as err:
        raise ValueError('Missing or invalid SQL wake release evidence') from err


def verify_sql_wake_artifacts(lock, registry, values, *, image_project):
    """Call only for enabled sites after checking the operation input lock."""
    root = Path(__file__).resolve().parents[1]
    return _verify(lock, registry, values, lambda path: document(safe_path(root / path))[1],
                   image_project=image_project)
