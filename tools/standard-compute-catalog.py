#!/usr/bin/env python3
"""Render additional qualified shapes against an existing Catalog without contacting Kubernetes."""
import argparse
import json
import os
from pathlib import Path

from standard_compute_profiles import identity, pool_binding, select_profiles, site_row, validate_additions
from standard_release_profile import document, encode, require

def project(profile, original, selections):
    from standard_compute_sizing import fresh_catalog
    template=fresh_catalog(profile,'runtime-catalog-template.json',dict(computeProfiles=selections),None)
    full=select_profiles(profile,template,selections)
    extra=full['releases'][len(template['releases']):]
    require(extra,'Expected at least one additional qualified profile')
    bases={identity(row):row for row in original['releases']}
    rows=list(original['releases'])
    for row in extra:
        pg,flavor=identity(row)
        require((pg,flavor) not in bases,'Selected profile is already active')
        rows.append(site_row(row,bases[(pg,'standard')]))
    candidate=dict(original,releases=rows)
    lock,_=document(profile.parents[1]/'standard-source-lock.json')
    validate_additions(pool_binding(lock),original,candidate)
    return candidate

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('package','original','settings','out'):
        parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args()
    os.umask(0o077)
    original,_=document(args.original)
    settings,_=document(args.settings)
    value=project(args.package/'profiles/standard-site',original,settings['computeProfiles'])
    with args.out.open('xb') as dst:
        dst.write(encode(value))
    print(json.dumps({'catalogRows':len(value['releases']),'clusterChanged':False}))
