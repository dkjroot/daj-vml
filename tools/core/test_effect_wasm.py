"""Transaction, isolation and termination conformance with compiled bodies."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from domain_library import Catalogue
from library_io import read
from one_wasm import Image
from task_demo import SHOP, SOURCE, shutdown
from task_runtime import Cancelled
from task_scope import compile_scope
from test_transaction import CHILD, ARGS, NAME
from transaction import Store
from transaction_lab import check_transactions, images, example, MANIFEST
from tree import Diagnostic


class Effects(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Catalogue.load(MANIFEST)
        cls.images = images(cls.lib)
        cls.plan = compile_scope(read(SOURCE), Catalogue.load(SHOP), wasm=True)

    def test_protocol(self):
        self.assertEqual(check_transactions(self.lib, compiled=self.images), 386)
        for grant in (None, "Other"):
            with self.assertRaisesRegex(Diagnostic, "CAPABILITY"):
                Image(self.lib, NAME, grant=grant)
        with self.assertRaisesRegex(Diagnostic, "CAPABILITY"):
            Image(self.lib, "rename", grant="Docs")

    def test_isolation_and_failure(self):
        with Store(self.lib, "Docs", example()["db"], compiled=self.images) as store:
            original = store.snapshot()
            a = store.begin(NAME, "a", ARGS)
            b = store.begin(NAME, "b", dict(ARGS, title=123))
            store.stage(a)
            store.stage(b)
            self.assertEqual(store.snapshot(), original)
            self.assertEqual(store.commit(a)["status"], "committed")
            self.assertEqual(store.commit(b)["reason"], "conflict")
            before = store.snapshot()
            with patch.object(self.images[NAME], "invoke", side_effect=RuntimeError("simulated trap")):
                with self.assertRaisesRegex(RuntimeError, "simulated trap"):
                    store.invoke(NAME, "c", ARGS)
            self.assertEqual(store.snapshot()["state"], before["state"])
            self.assertFalse(store.live)

    def test_process_death(self):
        for point, code in (("during", 42), ("after", 43)):
            with TemporaryDirectory() as folder:
                path = Path(folder) / "store.sqlite"
                child = subprocess.run([sys.executable, "-c", CHILD, str(path), point, "wasm"],
                                       cwd=Path(__file__).parent, capture_output=True, text=True, timeout=30)
                self.assertEqual(child.returncode, code, child.stderr)
                with Store(self.lib, "Docs", path=path, compiled=self.images) as store:
                    store.recover()
                    self.assertEqual(store.snapshot()["generation"], int(point == "after"))
                    result = store.invoke(NAME, "alice", ARGS)
                    self.assertEqual(result.get("replayed", False), point == "after")
                    self.assertEqual(result["result"], {"ok": 8})
                    self.assertEqual(len(store.snapshot()["audit"]), 1)

    def test_workers(self):
        for interrupt, counts in [(False, dict(completed=2, failed=4)),
                                  (True, dict(completed=1, failed=1, cancelled=4))]:
            result = shutdown(self.plan, interrupt)
            self.assertTrue(result["clean"] and result["after"]["joined"])
            self.assertEqual(result["after"]["collected"], 6)
            self.assertEqual(result["outcomes"], counts)
        checked, guaranteed = (job.handler for job in self.plan.tasks)
        cancel = Event()
        cancel.set()
        with self.assertRaises(Cancelled):
            checked.run(dict(quantity=1, unit=10, discount=0), cancel)
        self.assertEqual(guaranteed.run(dict(gross=10, discount=50), cancel), ("completed", 5))
