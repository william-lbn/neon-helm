#!/usr/bin/env python3
"""Follow one already accepted Compact pilot through the installed HTTPS console."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import urllib.request

from standard_compute_acceptance import (
    QUERIES, TRANSPORT, active_receipt, check_sql_step, digest, journal_state, match_selection, operation_state,
    sql_receipt,
)
from standard_console import console_client
from standard_contract import lock_state, private_state, safe_path
from standard_release_profile import document, encode, pinned, require, require_document


def credential(directory, name, limit):
    path = safe_path(directory / name)
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
            and not info.st_mode & 0o077 and 0 < info.st_size <= limit, "Private original credential required")
    raw = path.read_bytes()
    require(len(raw) == info.st_size, "Changed credential")
    value = raw.decode().removesuffix("\n")
    require(value and "\r" not in value and "\n" not in value, "Invalid credential")
    return value


def persist(path, value):
    """Never replace a submitted intent, partial response or earlier success."""
    raw = encode(value)
    with safe_path(path).open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    require(path.read_bytes() == raw, "Receipt readback failed")
    return digest(raw)


def site_client(args, request):
    config, raw = document(safe_path(args.site))
    receipt = safe_path(args.receipt)
    install, _ = document(receipt)
    site = request["site"]
    ns, release = site["namespace"], site["release"]
    require(install["status"] == "installed" and install["site"] == config["name"]
            and digest(raw) == install["inputSHA256"] and install["clusterUID"] == site["clusterUID"]
            and config["namespaces"]["workload"] == ns and config["releases"]["control"]["release"] == release
            and any(r["kind"] == "Namespace" and r["name"] == ns and r["uid"] == site["namespaceUID"]
                    for r in install["createdResources"]), "Original installation differs")
    env = dict(os.environ, KUBECONFIG=config["kubeconfig"])

    def run(*command):
        return subprocess.check_output(command, env=env, timeout=45, stderr=subprocess.DEVNULL)

    def kube(*command):
        # Even for migrated console certificates, only metadata is needed.
        if "secret" in command:
            template = ('{{.metadata.uid}} {{.immutable}} {{.type}} '
                        '{{if .metadata.deletionTimestamp}}deleting{{else}}present{{end}}')
            uid, immutable, kind, state = run("kubectl", "--request-timeout=15s", *command,
                                          "-o", "go-template="+template).decode().split()
            require(state == "present", "Credential is being retired")
            return dict(metadata=dict(uid=uid), immutable=immutable == "true", type=kind)
        return json.loads(run("kubectl", "--request-timeout=15s", *command, "-o", "json"),
                          object_pairs_hook=require_document)

    def helm(*command):
        return json.loads(run(os.environ.get("HELM_BIN", "helm"), *command, "-n", ns, "-o", "json"),
                          object_pairs_hook=require_document)

    require(kube("get", "namespace", "kube-system")["metadata"]["uid"] == site["clusterUID"]
            and kube("get", "namespace", ns)["metadata"]["uid"] == site["namespaceUID"], "Different site")
    history = helm("history", release)[-1]
    require(history["status"] == "deployed" and int(history["revision"]) == site["revision"], "Release changed")
    values = helm("get", "values", release, "--all")
    require(values["web"].get("tlsSecret") and values["api"]["pgTLSMode"] == TRANSPORT
            and values["api"]["pgCASecret"], "Verified console and proxy TLS required")
    for role in ("api", "worker"):
        ref = site[role]
        dep = kube("-n", ns, "get", "deployment", ref["name"])
        container, = [item for item in dep["spec"]["template"]["spec"]["containers"] if item["name"] == role]
        require(dep["metadata"]["uid"] == ref["uid"] and not dep["metadata"].get("deletionTimestamp")
                and dep["metadata"]["generation"] == dep["status"]["observedGeneration"]
                and dep["spec"]["replicas"] == dep["status"]["updatedReplicas"] == dep["status"]["availableReplicas"] > 0
                and container["image"] == site["image"], "Control release in transition")
    ref = request["credentialSecret"]
    live = kube("-n", ns, "get", "secret", ref["name"])
    require(live["immutable"] and live["metadata"]["uid"] == ref["uid"], "Original pilot credential changed")
    origin, _, client = console_client(receipt, values, dict(namespace=ns, release=release), kube)
    require(origin.startswith("https://"), "Only the verified console origin is allowed")
    return origin, client


def request_json(client, origin, token, path, body=None):
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(origin + path, headers=headers, data=encode(body) if body else None)
    with client.open(request, timeout=210 if body else 30) as reply:
        require(reply.status == 200 and reply.url == origin + path, "Unexpected response")
        raw = reply.read((1 << 20)+1)
    require(0 < len(raw) <= 1 << 20, "Invalid receipt size")
    value = json.loads(raw, object_pairs_hook=require_document)
    require(type(value) is dict, "Expected object")
    return value


def read_progress(record, operation):
    folder = safe_path(record / "sql")
    reservation = safe_path(record / "sql-intent.json")
    if not folder.exists():
        require(not reservation.exists(), "Missing SQL directory for original reservation")
        return journal_state(operation, None)
    private_state(folder, readonly=True)
    if not reservation.exists():
        require(not any(folder.iterdir()), "No original reservation for SQL results")
        return journal_state(operation, {})
    expected = dict(operationID=operation["operationID"], operationStatus="succeeded",
                    sqlIntent=False, operationSHA256=digest(encode(operation)))
    require(document(reservation)[1] == encode(expected), "Original SQL reservation differs")
    files = {}
    for path in folder.iterdir():
        value, raw = document(safe_path(path))
        require(encode(value) == raw, "Non-canonical SQL record")
        files[path.name] = value
    return journal_state(operation, files)


def follow(args):
    require(all(pinned(pin) for pin in (args.request_sha256, args.values_sha256, args.accepted_sha256)),
            "Independently pinned original receipts required")
    request, _ = document(safe_path(args.request), args.request_sha256)
    values, _ = document(safe_path(args.values), args.values_sha256)
    accepted, _ = document(safe_path(args.accepted), args.accepted_sha256)
    order = match_selection(request, values, accepted)
    op = order["operationID"]
    if args.action == "sql":
        require(args.confirm_sql_for == op and pinned(args.operation_sha256), "Original readback approval required")
    else:
        require(args.confirm_sql_for is None and args.operation_sha256 is None, "Observation cannot submit SQL")
    root = private_state(safe_path(args.receipt).parent, readonly=True)
    require(root.name == "install" and args.receipt.name == "receipt.json", "Original install directory required")
    home = private_state(root.parent, readonly=True)
    creds = private_state(args.credentials, readonly=True)
    record = private_state(private_state(home / "compact-acceptance") / op)
    contract = values["contract"]
    project = "/api/v1/projects/" + order["projectID"]
    endpoint = project + "/endpoints/" + order["endpointID"]
    with lock_state(record):
        client_origin, client = site_client(args, request)
        token = credential(creds, "owner-token", 512)
        require(re.fullmatch(r"[!-~]+", token), "Invalid token format")

        def inspect():
            current = request_json(client, client_origin, token, project + "/operations/" + op)
            state = operation_state(order, contract["actor"], current)
            if state != "succeeded":
                return state, None
            detail = request_json(client, client_origin, token, endpoint)
            return state, active_receipt(order, contract, current, detail)

        state, ready = inspect()
        progress = dict(operationID=op, operationStatus=state,
                        sqlIntent=any((record/name).exists() for name in ("sql", "sql-intent.json")))
        if ready is None:
            require(args.action == "observe", "Creation not successful")
            return progress
        path = record / "operation.json"
        if args.action == "observe" and not path.exists():
            persist(path, ready)
        _, previous = document(path, args.operation_sha256)
        require(previous == encode(ready), "Different original birth")
        progress["operationSHA256"] = digest(previous)
        status = read_progress(record, ready)
        if args.action == "observe":
            return dict(progress, **status)
        require(status["sql"] == "NOT_STARTED", "Never repeat an original SQL reservation")

        # The only writer uses the original, site-scoped path. Persist a
        # durable reservation before any SQL, even the identity SELECT.
        password = credential(creds, "database-password", 257)
        folder = record / "sql"
        folder.mkdir(mode=0o700)
        persist(record / "sql-intent.json", progress)
        for index, (name, statement) in enumerate(QUERIES):
            require(inspect()[1] == ready, "Original writer, shape or admission changed")
            persist(folder / (name+"-intent.json"), dict(operationSHA256=digest(previous),
                    statementSHA256=digest(statement.encode()), index=index))
            result = request_json(client, client_origin, token, endpoint + "/query",
                                  dict(sql=statement, password=password))
            persist(folder / (name+".json"), check_sql_step(index, result, order["postgresVersion"]))
        require(inspect()[1] == ready, "Original writer changed during SQL verification")
        steps = [document(folder / (name+".json"))[0] for name, _ in QUERIES]
        proof = sql_receipt(ready, steps)
        pin = persist(folder / "receipt.json", proof)
        status = read_progress(record, ready)
        require(status["sql"] == "PASS" and status["sqlSHA256"] == pin, "Receipt not independently readable")
        return dict(progress, sqlIntent=True, **status)


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("action", choices=("observe", "sql"))
    for field in ("site", "receipt", "credentials", "request", "values", "accepted"):
        cli.add_argument("--"+field, type=Path, required=True)
    for field in ("request", "values", "accepted"):
        cli.add_argument("--"+field+"-sha256", required=True)
    cli.add_argument("--confirm-sql-for")
    cli.add_argument("--operation-sha256")
    os.umask(0o077)
    try:
        result = follow(cli.parse_args())
    except Exception as error:
        # HTTP exceptions, local paths and malformed API fields may hold
        # private material. Never print them or retry a write automatically.
        print(json.dumps(dict(status="CHECK_ORIGINAL", reason=type(error).__name__)), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
