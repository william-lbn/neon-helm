#!/usr/bin/env python3
"""Bind a Console upgrade contract to a previously settled control revision and its original business probes."""
import argparse
import json
import os
from pathlib import Path

from standard_contract import atomic_json, lock_state, private_state, safe_path
from standard_console_activation import digest
from standard_control_upgrade import require


def derive(previous, template_raw, preview_raw, certificate_raw, effective, window, migrations):
    plan = json.loads(preview_raw)
    template = json.loads(template_raw)
    original = plan['original']
    catalog = previous['catalogs']['candidate']
    package = previous['packages'].get('effectiveControl', previous['packages']['candidate'])
    require(plan['status'] == 'server-previewed' and plan['apiVersion'] == 'neon-control-upgrade-preview/v1'
            and plan['scope'] == 'control-release' and not plan['clusterChanged'] and not plan['candidateCatalog']['changed']
            and previous['stage'] == 'maintenance-exit-recorded' and previous['exit']['reference']
            and previous['binding']['contractSHA256'] == digest(template_raw)
            and previous['verified']['revision'] == previous['targetRevision'] == original['revision']
            and plan['targetRevision'] == original['revision'] + 1
            and previous['verified']['manifestDigest'] == original['manifestDigest']
            and all(previous['original'][k] == original[k] for k in ('clusterUID','namespaceUID','namespace','release'))
            and catalog['uid'] == original['catalogUID'] and catalog['sha256'] == original['catalogSHA256']
            and plan['candidateCatalog'] == {'name':catalog['name'],'sha256':catalog['sha256'],'changed':False},
            'Previous settlement, original business contract or preview belongs to a different revision')
    require(package['inventorySHA256'] == digest((effective/'SHA256SUMS').read_bytes())
            and package['sourceLockSHA256'] == digest((effective/'standard-source-lock.json').read_bytes()),
            'Expected the package that actually supplied the running control release')
    require(plan['consoleActivation']['certificateReceiptSHA256'] == digest(certificate_raw)
            and json.loads(certificate_raw)['status'] == 'certificate-ready', 'Console certificate receipt changed')
    require(isinstance(window,dict) and isinstance(window.get('reference'),str) and window['reference'].strip()
            and window['reference'] != template['maintenance']['reference']
            and all(type(window.get(k)) in (int,float) for k in ('startUnix','endUnix'))
            and window['startUnix'] < window['endUnix'], 'A separately identified maintenance window is required')
    require(isinstance(migrations,list) and all(type(v) is int and v > 0 for v in migrations)
            and migrations == sorted(set(migrations)) and not set(migrations).intersection(previous['verified']['migrations'])
            and (not migrations or (isinstance(window.get('backupReference'),str) and window['backupReference'].strip())),
            'Reviewed forward migrations or backup reference differs')
    result = {k:template[k] for k in ('businessSQL','metadata','protectedResources')}
    if 'businessSQLClient' in template:
        result['businessSQLClient'] = template['businessSQLClient']
    result.update(previewSHA256=digest(preview_raw), originalPackage=str(effective), maintenance=window, forwardMigrations=migrations)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('previous-receipt','previous-contract','preview','certificate-state','effective-control-package',
                 'maintenance-file','forward-migrations-file','out'):
        p.add_argument('--'+name, type=Path, required=True)
    args = p.parse_args()
    os.umask(0o077)
    cert = private_state(args.certificate_state, readonly=True)
    out = private_state(args.out)
    read = lambda path: safe_path(path).read_bytes()
    with lock_state(out):
        result = derive(json.loads(read(args.previous_receipt)), read(args.previous_contract), read(args.preview/'preview.json'),
                        read(cert/'receipt.json'), safe_path(args.effective_control_package),
                        json.loads(read(args.maintenance_file)), json.loads(read(args.forward_migrations_file)))
        result['consoleCertificateState'] = str(cert)
        dest = safe_path(out/'contract.json')
        if dest.exists():
            require(json.loads(read(dest)) == result, 'Another operation owns this contract directory')
        else:
            atomic_json(dest, result)
        print(json.dumps({'status':'contract-bound','previewSHA256':result['previewSHA256'],'contractSHA256':digest(read(dest))}))


if __name__ == '__main__':
    main()
