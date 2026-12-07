"""Bounded, single-session SQL evidence for an original memory-cycle run.

The driver owns the verified connection argv and credential bootstrap.  This
module never persists those inputs or raw process output, and never retries a
write whose outcome is unknown.  Independent verification uses a supplied,
read-only query callback after the original psql reaches EOF.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal


_LINE_LIMIT = 8192
_READ_BATCH = 128
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}\Z")
_EPOCH = re.compile(r"[0-9]{1,16}(?:\.[0-9]{1,6})?\Z")


class ProbeError(RuntimeError):
    """Only a fixed diagnostic code is exposed; never a command or server error."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _now():
    return datetime.now(timezone.utc).isoformat()


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _distinct_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProbeError("duplicate_protocol_field")
        result[key] = value
    return result


def _positive_int(value):
    if type(value) is not int or not 1 < value < 2**31:
        raise ProbeError("invalid_backend_identity")
    return value


def _epoch(value):
    if not isinstance(value, str) or not _EPOCH.fullmatch(value):
        raise ProbeError("invalid_start_epoch")
    return Decimal(value)


def _lsn(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", value):
        raise ProbeError("invalid_wal_lsn")
    high, low = (int(part, 16) for part in value.split("/"))
    return (high << 32) | low


def _sync_directory(path):
    # The acceptance driver runs on Linux.  Unsupported directory durability is
    # an error rather than a successful private receipt on a different platform.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _PrivateJournal:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.events_path = self.directory / "events.jsonl"
        self.receipt_path = self.directory / "receipt.json"
        self.fd = None
        self.revision = 0
        self.lock = threading.Lock()

    def create(self):
        # Refusing an existing directory is the local no-replay boundary.  An
        # interrupted attempt must be inspected by its original run ID.
        self.directory.mkdir(mode=0o700, parents=False, exist_ok=False)
        os.chmod(self.directory, 0o700)
        self.fd = os.open(self.events_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                          getattr(os, "O_NOFOLLOW", 0), 0o600)
        _sync_directory(self.directory)
        _sync_directory(self.directory.parent)

    def event(self, value):
        data = (_canonical(value) + "\n").encode("ascii")
        with self.lock:
            remaining = memoryview(data)
            while remaining:
                written = os.write(self.fd, remaining)
                if written <= 0:
                    raise OSError("receipt write did not progress")
                remaining = remaining[written:]
            os.fsync(self.fd)

    def receipt(self, value):
        data = (_canonical(value) + "\n").encode("ascii")
        with self.lock:
            self.revision += 1
            temporary = self.directory / ("receipt.%08d.tmp" % self.revision)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.receipt_path)
                _sync_directory(self.directory)
            except BaseException:
                # Preserve an ambiguous receipt temporary; never overwrite it
                # with a second attempt to make a failed durability step pass.
                raise

    def close(self):
        with self.lock:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None


class ContinuousSQLProbe:
    """One psql process and one sequential transaction at a time.

    ``argv`` must consume SQL from stdin (no psql -c). ``stdin_prefix`` contains
    only the driver's credential/CA bootstrap and must end with a newline.
    ``query_rows(sql, timeout_seconds)`` returns rows, not an HTTP envelope.
    """

    def __init__(self, argv, stdin_prefix, output_dir, *, max_seconds=1800,
                 interval_seconds=2, statement_timeout_seconds=20,
                 max_commits=2048, run_id=None, table=None):
        if (not isinstance(argv, (list, tuple)) or not 1 <= len(argv) <= 128 or
                any(not isinstance(x, str) or not x or "\0" in x or len(x) > 16384 for x in argv) or
                sum(len(x) for x in argv) > 65536):
            raise ProbeError("invalid_process_argv")
        if isinstance(stdin_prefix, str):
            stdin_prefix = stdin_prefix.encode("utf-8")
        if (not isinstance(stdin_prefix, bytes) or len(stdin_prefix) > 65536 or
                b"\0" in stdin_prefix or stdin_prefix and not stdin_prefix.endswith(b"\n")):
            raise ProbeError("invalid_stdin_prefix")
        if (type(max_seconds) not in (int, float) or not 1 <= max_seconds <= 7200 or
                type(interval_seconds) not in (int, float) or not 0.05 <= interval_seconds <= 30 or
                type(statement_timeout_seconds) is not int or not 1 <= statement_timeout_seconds <= 60 or
                type(max_commits) is not int or not 1 <= max_commits <= 4096):
            raise ProbeError("invalid_finite_probe_limits")
        self.run_id = run_id or uuid.uuid4().hex
        if not isinstance(self.run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", self.run_id):
            raise ProbeError("invalid_run_id")
        self.application_name = "neon-memory-app-" + self.run_id
        self.table = table or ("public.memory_app_probe_" + self.run_id)
        parts = self.table.split(".") if isinstance(self.table, str) else []
        if len(parts) != 2 or any(not _IDENTIFIER.fullmatch(part) for part in parts):
            raise ProbeError("invalid_probe_table")
        self._table_sql = ".".join('"' + part + '"' for part in parts)
        self._argv, self._prefix = tuple(argv), stdin_prefix
        self._max_seconds = float(max_seconds)
        self._interval = float(interval_seconds)
        self._statement_timeout = statement_timeout_seconds
        self._max_commits = max_commits
        self._journal = _PrivateJournal(output_dir)
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._done = threading.Event()
        self._stop = threading.Event()
        self._abort = threading.Event()
        self._stop_after = None
        self._frames = queue.Queue(maxsize=4)
        self._process = None
        self._thread = None
        self._reader_fault = None
        self._stderr_bytes = 0
        self._commit_xids = []  # At most max_commits bounded scalar witnesses.
        self._wire_prefix = ("NEON_MEMORY_PROBE_" + self.run_id + ":").encode("ascii")
        self._state = {
            "protocolVersion": 1, "status": "new", "runID": self.run_id,
            "applicationName": self.application_name, "table": self.table,
            "receiptPath": str(self._journal.receipt_path),
            "eventsPath": str(self._journal.events_path),
            "committedSequence": 0, "pendingSequence": None,
            "pendingCommand": None, "mayHaveUnconfirmedWrite": False,
            "session": None, "firstCommit": None, "lastCommit": None,
            "marks": [], "verification": {"status": "NOT_RUN"},
            "limits": {"maxSeconds": self._max_seconds, "maxCommits": max_commits,
                       "intervalSeconds": self._interval,
                       "statementTimeoutSeconds": statement_timeout_seconds},
            "failureCode": None, "processExitCode": None, "eofSent": False,
        }

    def _snapshot(self):
        with self._lock:
            return json.loads(_canonical(self._state))

    def _persist(self):
        self._journal.receipt(self._snapshot())

    def _payload(self, sequence):
        suffix = hashlib.sha256((self.run_id + ":" + str(sequence)).encode("ascii")).hexdigest()
        return self.run_id + ":%08d:" % sequence + suffix

    def _frame_sql(self, expression, source=""):
        return "SELECT '" + self._wire_prefix.decode("ascii") + "' || (" + expression + ")::text" + source + ";\n"

    def _identity_sql(self):
        return ("'backendPID',pg_backend_pid(),'backendStartEpoch',"
                "(SELECT extract(epoch FROM backend_start)::text FROM pg_stat_activity WHERE pid=pg_backend_pid()),"
                "'postmasterStartEpoch',extract(epoch FROM pg_postmaster_start_time())::text,"
                "'synchronousCommit',current_setting('synchronous_commit')")

    def _bootstrap_sql(self):
        timeout = str(self._statement_timeout * 1000)
        return ("\\set QUIET on\n\\set ON_ERROR_STOP on\n\\set ECHO none\n"
                "\\pset format unaligned\n\\pset tuples_only on\n"
                "SET statement_timeout='" + timeout + "ms';\n"
                "SET lock_timeout='" + timeout + "ms';\n"
                "SET idle_in_transaction_session_timeout='" + timeout + "ms';\n"
                "SET synchronous_commit=on;\nSET application_name='" + self.application_name + "';\n"
                "CREATE TABLE " + self._table_sql + " (sequence bigint PRIMARY KEY, payload text NOT NULL,"
                "writer_pid integer NOT NULL, writer_backend_start timestamptz NOT NULL,"
                "writer_postmaster_start timestamptz NOT NULL, writer_xid xid8 NOT NULL);\n" +
                self._frame_sql("json_build_object('event','ready'," + self._identity_sql() +
                                ",'tablePersistence',(SELECT relpersistence::text FROM pg_class WHERE oid='" +
                                self.table + "'::regclass),'applicationName',current_setting('application_name'))"))

    def _commit_sql(self, sequence):
        payload = self._payload(sequence)  # Generated ASCII, never caller SQL.
        return ("BEGIN;\nSET LOCAL synchronous_commit=on;\nINSERT INTO " + self._table_sql +
                " VALUES (" + str(sequence) + ",'" + payload + "',pg_backend_pid(),"
                "(SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()),"
                "pg_postmaster_start_time(),pg_current_xact_id());\n"
                "SELECT pg_backend_pid() AS pid,current_setting('synchronous_commit') AS sync,"
                "pg_current_xact_id()::text AS xid,pg_current_wal_insert_lsn()::text AS insert_lsn "
                "\\gset memory_probe_\nCOMMIT;\n" +
                self._frame_sql("json_build_object('event','commit','sequence',sequence::text,'payload',payload,"
                                "'writerPID',writer_pid,'writerBackendStartEpoch',extract(epoch FROM writer_backend_start)::text,"
                                "'writerPostmasterStartEpoch',extract(epoch FROM writer_postmaster_start)::text,"
                                "'writerXID',writer_xid::text,'transactionPID',:'memory_probe_pid'::integer,"
                                "'transactionSync',:'memory_probe_sync','transactionXID',:'memory_probe_xid',"
                                "'insertLSN',:'memory_probe_insert_lsn','flushLSN',pg_current_wal_flush_lsn()::text," +
                                self._identity_sql() + ")", " FROM " + self._table_sql +
                                " WHERE sequence=" + str(sequence)))

    def _stdout_reader(self, process):
        try:
            while True:
                raw = process.stdout.readline(_LINE_LIMIT + 1)
                if not raw:
                    item = None
                elif len(raw) > _LINE_LIMIT or not raw.endswith(b"\n"):
                    self._reader_fault = "oversized_or_unterminated_protocol_line"
                    return
                else:
                    item = raw
                try:
                    self._frames.put_nowait(item)
                except queue.Full:
                    self._reader_fault = "protocol_output_exceeds_finite_queue"
                    return
                if item is None:
                    return
        except Exception:
            self._reader_fault = "protocol_output_read_failed"

    def _stderr_reader(self, process):
        try:
            while True:
                data = process.stderr.read(4096)
                if not data:
                    return
                # Discard the bytes: psql/kubectl errors can include a connection
                # string or bootstrap input.  A count is enough for diagnostics.
                self._stderr_bytes += len(data)
        except Exception:
            return

    def _read_frame(self, timeout):
        deadline = min(self._deadline, time.monotonic() + timeout)
        while True:
            if self._abort.is_set():
                raise ProbeError("driver_aborted")
            if self._reader_fault:
                raise ProbeError(self._reader_fault)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProbeError("sql_ack_timeout")
            try:
                raw = self._frames.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if raw is None:
                raise ProbeError("sql_eof_before_ack")
            if not raw.strip():
                continue
            if not raw.startswith(self._wire_prefix):
                raise ProbeError("unexpected_protocol_output")
            try:
                frame = json.loads(raw[len(self._wire_prefix):], object_pairs_hook=_distinct_keys,
                                   parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            except Exception:
                raise ProbeError("invalid_protocol_json") from None
            if not isinstance(frame, dict):
                raise ProbeError("invalid_protocol_object")
            return frame

    def _send(self, sql):
        self._send_bytes(sql.encode("ascii"))

    def _send_bytes(self, data):
        if self._abort.is_set():
            raise ProbeError("driver_aborted")
        try:
            remaining = memoryview(data)
            while remaining:
                if self._abort.is_set():
                    raise ProbeError("driver_aborted")
                written = self._process.stdin.write(remaining)
                if written is None or written <= 0:
                    raise ProbeError("sql_write_outcome_unconfirmed")
                remaining = remaining[written:]
            self._process.stdin.flush()
        except ProbeError:
            raise
        except Exception:
            raise ProbeError("sql_write_outcome_unconfirmed") from None

    def _check_identity(self, frame):
        identity = (_positive_int(frame.get("backendPID")),
                    _epoch(frame.get("backendStartEpoch")),
                    _epoch(frame.get("postmasterStartEpoch")))
        if frame.get("synchronousCommit") != "on":
            raise ProbeError("synchronous_commit_changed")
        baseline = self._state["session"]
        if baseline is not None and identity != (
                baseline["backendPID"], _epoch(baseline["backendStartEpoch"]),
                _epoch(baseline["postmasterStartEpoch"])):
            raise ProbeError("original_sql_session_changed")

    def _finish_process(self, *, terminate):
        process = self._process
        if process is None:
            return
        if terminate and process.poll() is None:
            try:
                process.terminate()
            except Exception:
                pass
        try:
            process.wait(timeout=3 if terminate else 5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=3)
            except Exception:
                pass
            if not terminate:
                raise ProbeError("psql_eof_exit_timeout") from None
        finally:
            with self._lock:
                self._state["processExitCode"] = process.poll()

    def _close_local_streams(self):
        if self._process is not None and self._done.is_set():
            for stream in (self._process.stdin, self._process.stdout, self._process.stderr):
                try:
                    stream.close()
                except Exception:
                    pass

    def _worker(self):
        try:
            self._process = subprocess.Popen(self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, bufsize=0, shell=False)
            for target in (self._stdout_reader, self._stderr_reader):
                threading.Thread(target=target, args=(self._process,), daemon=True).start()
            with self._lock:
                self._state.update(pendingCommand="bootstrap", mayHaveUnconfirmedWrite=True)
                self._journal.event({"event": "bootstrap-intent", "runID": self.run_id, "at": _now()})
                self._persist()
            prefix, self._prefix = self._prefix, b""
            self._send_bytes(prefix)
            self._send(self._bootstrap_sql())
            ready = self._read_frame(self._statement_timeout + 20)
            if (set(ready) != {"event", "backendPID", "backendStartEpoch", "postmasterStartEpoch",
                              "synchronousCommit", "tablePersistence", "applicationName"} or
                    ready.get("event") != "ready" or ready.get("tablePersistence") != "p" or ready.get("applicationName") != self.application_name):
                raise ProbeError("logged_session_bootstrap_unconfirmed")
            self._check_identity(ready)
            with self._lock:
                self._state.update(session=ready, pendingCommand=None, mayHaveUnconfirmedWrite=False)
                self._journal.event(dict(ready, runID=self.run_id, at=_now()))
                self._persist()
            for sequence in range(1, self._max_commits + 1):
                if self._stop.is_set() and (self._stop_after is None or sequence > self._stop_after):
                    break
                if time.monotonic() >= self._deadline:
                    raise ProbeError("probe_duration_limit_reached")
                started_ns, at = time.monotonic_ns(), _now()
                with self._lock:
                    self._state.update(pendingCommand="commit", pendingSequence=sequence,
                                       mayHaveUnconfirmedWrite=True)
                    self._journal.event({"event": "commit-intent", "runID": self.run_id,
                                         "sequence": sequence, "payload": self._payload(sequence), "at": at})
                    self._persist()
                dispatched_ns, sent_at = time.monotonic_ns(), _now()
                self._send(self._commit_sql(sequence))
                frame = self._read_frame(self._statement_timeout + 5)
                self._check_identity(frame)
                session = self._state["session"]
                if (set(frame) != {"event", "sequence", "payload", "writerPID", "writerBackendStartEpoch",
                                   "writerPostmasterStartEpoch", "writerXID", "transactionPID", "transactionSync",
                                   "transactionXID", "insertLSN", "flushLSN", "backendPID", "backendStartEpoch",
                                   "postmasterStartEpoch", "synchronousCommit"} or
                        frame.get("event") != "commit" or frame.get("sequence") != str(sequence) or
                        frame.get("payload") != self._payload(sequence) or
                        type(frame.get("writerPID")) is not int or type(frame.get("transactionPID")) is not int or
                        frame.get("writerPID") != session["backendPID"] or
                        frame.get("transactionPID") != session["backendPID"] or
                        _epoch(frame.get("writerBackendStartEpoch")) != _epoch(session["backendStartEpoch"]) or
                        _epoch(frame.get("writerPostmasterStartEpoch")) != _epoch(session["postmasterStartEpoch"]) or
                        frame.get("transactionSync") != "on" or
                        not isinstance(frame.get("writerXID"), str) or
                        not re.fullmatch(r"[0-9]{1,20}", frame["writerXID"]) or
                        frame["writerXID"] != frame.get("transactionXID")):
                    raise ProbeError("commit_payload_or_transaction_identity_changed")
                flush, inserted = _lsn(frame.get("flushLSN")), _lsn(frame.get("insertLSN"))
                previous = self._state["lastCommit"]
                if inserted == 0 or flush < inserted or previous is not None and flush <= _lsn(previous["flushLSN"]):
                    raise ProbeError("commit_wal_flush_did_not_advance")
                record = dict(frame, event="commit-ack", sequence=sequence, runID=self.run_id,
                              intentAt=at, sentAt=sent_at, at=_now(),
                              intentPersistenceMs=(dispatched_ns - started_ns) / 1_000_000,
                              durationMs=(time.monotonic_ns() - dispatched_ns) / 1_000_000)
                with self._lock:
                    # Persist the real ack before issuing the next transaction.
                    self._journal.event(record)
                    self._commit_xids.append(frame["writerXID"])
                    self._state.update(committedSequence=sequence, pendingSequence=None,
                                       pendingCommand=None, mayHaveUnconfirmedWrite=False, lastCommit=record,
                                       status="running")
                    if self._state["firstCommit"] is None:
                        self._state["firstCommit"] = record
                    self._persist()
                self._ready.set()
                self._stop.wait(min(self._interval, max(0, self._deadline - time.monotonic())))
                if self._stop.is_set() and (self._stop_after is None or sequence >= self._stop_after):
                    break
            else:
                if not self._stop.is_set():
                    raise ProbeError("probe_commit_limit_reached")
            if self._abort.is_set():
                raise ProbeError("driver_aborted")
            if not self._stop.is_set():
                raise ProbeError("probe_duration_limit_reached")
            self._process.stdin.close()
            with self._lock:
                self._state["eofSent"] = True
            self._finish_process(terminate=False)
            if self._state["processExitCode"] != 0:
                raise ProbeError("psql_nonzero_after_eof")
            with self._lock:
                self._state["status"] = "stopped"
        except BaseException as error:
            # No server text, argv or exception repr enters any receipt.
            code = error.code if isinstance(error, ProbeError) else "local_probe_failure"
            with self._lock:
                self._state.update(status="unconfirmed" if self._state["mayHaveUnconfirmedWrite"] else "failed",
                                   failureCode=code)
            self._finish_process(terminate=True)
        finally:
            with self._lock:
                self._state.update(stoppedAt=_now(), durationMs=(time.monotonic() - self._started) * 1000,
                                   stderrBytes=self._stderr_bytes)
                try:
                    self._persist()
                except Exception:
                    self._state.update(status="unconfirmed", failureCode="receipt_durability_unconfirmed")
            self._ready.set()
            self._done.set()

    def start(self):
        with self._lock:
            if self._state["status"] != "new":
                raise ProbeError("original_probe_cannot_be_started_twice")
            try:
                self._journal.create()
            except Exception:
                raise ProbeError("private_original_receipt_directory_unavailable") from None
            self._started = time.monotonic()
            self._deadline = self._started + self._max_seconds
            self._state.update(status="starting", startedAt=_now())
            self._persist()
            self._thread = threading.Thread(target=self._worker, name="memory-app-probe", daemon=True)
            self._thread.start()
        if not self._ready.wait(min(self._max_seconds, self._statement_timeout + 20)):
            self.abort()
            raise ProbeError("first_commit_ack_timeout")
        result = self._snapshot()
        if result["committedSequence"] == 0 or result["status"] != "running":
            raise ProbeError(result["failureCode"] or "first_commit_unconfirmed")
        return result

    def mark(self, label):
        if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", label):
            raise ProbeError("invalid_phase_label")
        with self._lock:
            if self._state["status"] != "running" or self._done.is_set():
                raise ProbeError("continuous_probe_not_running_at_phase")
            if len(self._state["marks"]) >= 64 or any(x["label"] == label for x in self._state["marks"]):
                raise ProbeError("phase_marker_limit_or_duplicate")
            marker = {"event": "mark", "runID": self.run_id, "label": label, "at": _now(),
                      "committedSequence": self._state["committedSequence"],
                      "pendingSequence": self._state["pendingSequence"]}
            self._journal.event(marker)
            self._state["marks"].append(marker)
            self._persist()
            return dict(marker)

    def _verify(self, query_rows):
        snapshot = self._snapshot()
        expected, session = snapshot["committedSequence"], snapshot["session"]
        if not callable(query_rows) or session is None or expected <= 0:
            raise ProbeError("independent_verification_reader_unavailable")
        deadline = time.monotonic() + 60

        def read(sql):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProbeError("independent_verification_timeout")
            try:
                result = query_rows(sql, min(15, remaining))
            except Exception:
                raise ProbeError("independent_verification_query_failed") from None
            if not isinstance(result, list) or len(result) > _READ_BATCH:
                raise ProbeError("invalid_independent_verification_rows")
            return result

        header = read("SELECT count(*)::text,min(sequence)::text,max(sequence)::text,"
                      "pg_backend_pid(),extract(epoch FROM pg_postmaster_start_time())::text,"
                      "(SELECT extract(epoch FROM backend_start)::text FROM pg_stat_activity WHERE pid=pg_backend_pid()),"
                      "(SELECT relpersistence::text FROM pg_class WHERE oid='" + self.table + "'::regclass) FROM " + self._table_sql)
        if len(header) != 1 or not isinstance(header[0], (list, tuple)) or len(header[0]) != 7:
            raise ProbeError("invalid_independent_verification_header")
        count, first, last, reader_pid, postmaster, reader_start, persistence = header[0]
        if (count != str(expected) or first != "1" or last != str(expected) or persistence != "p" or
                _epoch(postmaster) != _epoch(session["postmasterStartEpoch"])):
            raise ProbeError("independent_committed_sequence_or_pg_start_differs")
        _positive_int(reader_pid)
        if (reader_pid, _epoch(reader_start)) == (session["backendPID"], _epoch(session["backendStartEpoch"])):
            raise ProbeError("independent_verification_reused_original_backend")
        digest = hashlib.sha256()
        for start in range(1, expected + 1, _READ_BATCH):
            end = min(start + _READ_BATCH, expected + 1)
            rows = read("SELECT sequence::text,payload,writer_pid,extract(epoch FROM writer_backend_start)::text,"
                        "extract(epoch FROM writer_postmaster_start)::text,writer_xid::text FROM " + self._table_sql +
                        " AS original_row WHERE original_row.sequence>=" + str(start) + " AND original_row.sequence<" + str(end) +
                        " ORDER BY original_row.sequence")
            if len(rows) != end - start:
                raise ProbeError("independent_verification_rows_missing_or_truncated")
            for sequence, row in enumerate(rows, start):
                if (not isinstance(row, (list, tuple)) or len(row) != 6 or row[0] != str(sequence) or
                        row[1] != self._payload(sequence) or row[2] != session["backendPID"] or
                        _epoch(row[3]) != _epoch(session["backendStartEpoch"]) or
                        _epoch(row[4]) != _epoch(session["postmasterStartEpoch"]) or
                        type(row[2]) is not int or row[5] != self._commit_xids[sequence - 1]):
                    raise ProbeError("independent_committed_payload_or_writer_differs")
                digest.update((_canonical(list(row)) + "\n").encode("ascii"))
        return {"status": "PASS", "rows": expected, "firstSequence": 1, "lastSequence": expected,
                "readerBackendPID": reader_pid, "readerBackendStartEpoch": reader_start,
                "postmasterStartEpoch": postmaster, "tablePersistence": persistence,
                "rowSHA256": digest.hexdigest(), "at": _now()}

    def stop_and_verify(self, query_rows):
        if self._thread is None:
            raise ProbeError("original_probe_not_started")
        with self._lock:
            if self._state["status"] == "completed":
                return self._snapshot()
            if not self._stop.is_set() and not self._done.is_set():
                # If a transaction began before the final phase marker, wait
                # for it and then send a fresh final barrier, never its replay.
                self._stop_after = max(self._state["committedSequence"],
                                       self._state["pendingSequence"] or 0) + 1
        self._stop.set()
        if not self._done.wait(2 * (self._statement_timeout + 5) + 5):
            self.abort()
            raise ProbeError("original_sql_stop_unconfirmed")
        with self._lock:
            if self._state["status"] == "completed":
                return self._snapshot()
            if self._state["status"] != "stopped" or self._state["mayHaveUnconfirmedWrite"]:
                self._close_local_streams()
                self._journal.close()
                return self._snapshot()
        try:
            verified = self._verify(query_rows)
            with self._lock:
                self._state.update(status="completed", verification=verified)
                self._journal.event({"event": "independent-verification", "runID": self.run_id, **verified})
                self._persist()
        except Exception as error:
            with self._lock:
                self._state.update(status="failed", failureCode=error.code if isinstance(error, ProbeError) else "independent_verification_failed",
                                   verification={"status": "FAIL"})
                self._persist()
        self._close_local_streams()
        self._journal.close()
        return self._snapshot()

    def abort(self):
        """Stop local transport; a sent/partly sent SQL command remains unknown."""
        self._abort.set()
        self._stop.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except Exception:
                pass
        if self._thread is not None:
            self._done.wait(7)
        with self._lock:
            if self._state["status"] not in ("completed", "unconfirmed"):
                self._state.update(status="unconfirmed" if self._state["mayHaveUnconfirmedWrite"] else "aborted",
                                   failureCode=self._state["failureCode"] or "driver_aborted")
            if self._thread is not None:
                try:
                    self._persist()
                except Exception:
                    self._state.update(status="unconfirmed", failureCode="receipt_durability_unconfirmed")
            self._close_local_streams()
            if self._thread is None or self._done.is_set():
                self._journal.close()
            return self._snapshot()
