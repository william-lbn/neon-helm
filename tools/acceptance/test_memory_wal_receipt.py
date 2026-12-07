import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from memory_cycle import PHASES
from memory_wal_receipt import WalProofError, verify_committed_receipt


class WalReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        (self.directory / "application-probe").mkdir()
        self.app = {
            "runID": "my-writer-run", "status": "completed", "committedSequence": 7,
            "verification": {"status": "PASS"},
            "lastCommit": {"runID": "my-writer-run", "sequence": 7, "synchronousCommit": "on",
                           "transactionSync": "on", "transactionXID": "155", "insertLSN": "0/50",
                           "flushLSN": "0/62"},
        }
        binding = {"writer": {"vmUID": "vm-one", "computeInstanceID": "compute-one"}}
        self.management = {
            "status": "completed", "vmUID": "vm-one", "pgInstance": {"compute_instance_id": "compute-one"},
            "walBindingSHA256": self.write("wal-binding.private.json", binding),
            "applicationProbe": {"runID": self.app["runID"]},
            "phases": {phase: {"sqlProbe": {"committedSequence": 6}} for phase in PHASES},
        }
        self.seal_app()
        env = patch.dict("os.environ", KUBECONFIG="/fixture/kubeconfig")
        env.start()
        self.addCleanup(env.stop)

    def write(self, filename, value):
        data = json.dumps(value).encode()
        (self.directory / filename).write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def seal_app(self):
        self.management["applicationProbe"]["receiptSHA256"] = self.write("application-probe/receipt.json", self.app)
        self.write("receipt.json", self.management)

    def test_original_marker_bound_is_frozen_and_original_proof_is_preserved(self):
        with patch("memory_wal_receipt.verify_wal", return_value={"status": "PASS", "observations": [1, 2, 3]}) as read:
            result = verify_committed_receipt(self.directory)
            self.assertEqual(read.call_args.args[-2:], ("0/50", "0/62"))
            self.assertEqual(result["commitSequence"], 7)
            with self.assertRaisesRegex(WalProofError, "already_exists"):
                verify_committed_receipt(self.directory)
            read.assert_called_once()

    def test_wrong_receipt_or_marker_refused_before_read(self):
        self.app["runID"] = "foreign"
        self.seal_app()
        with patch("memory_wal_receipt.verify_wal") as read:
            with self.assertRaisesRegex(WalProofError, "do_not_match"):
                verify_committed_receipt(self.directory)
            self.app["runID"] = self.app["lastCommit"]["runID"]
            self.app["lastCommit"]["transactionSync"] = "off"
            self.seal_app()
            with self.assertRaisesRegex(WalProofError, "synchronous_commit_missing"):
                verify_committed_receipt(self.directory)
            read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
