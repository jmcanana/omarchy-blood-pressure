"""Kill the sidecar's command loop at every step and start it again: each change must land exactly once.

The child process dies by os._exit, so nothing is flushed, rolled back or cleaned up by Python. Synthetic data only.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pressure import sidecar
from pressure.store import Store

CUFF = "aa:bb:cc:dd:ee:01"
OTHER = "aa:bb:cc:dd:ee:02"
KILLED = 9
# Each command that changes something, run on a store seeded by _seed.
CHANGES = {
    "add_patient": {"alias": "South"},
    "rename_patient": {"patient": 1, "alias": "East"},
    "set_under_13": {"patient": 1, "under_13": True},
    "set_active": {"patient": 2},
    "bind": {"tail": "ee01", "user_byte": 1, "patient": 2},
    "trust": {"token": "t-1"},
    "dismiss_seen": {"token": "t-1"},
    "guideline": {"guideline": "esc"},
}
TIMES = {"created_at", "last_seen", "seen_at"}


class _Steps:
    """Counts the steps that can leave a trace on disk, and dies just before number `fatal`."""

    def __init__(self, fatal: int) -> None:
        self.fatal = fatal
        self.taken = 0

    def step(self) -> None:
        self.taken += 1
        if self.taken == self.fatal:
            os._exit(KILLED)

    def before(self, function):
        def stepped(*args, **kwargs):
            self.step()
            return function(*args, **kwargs)

        return stepped


class _SteppedConnection:
    """The store's connection, with a step before every statement and commit."""

    def __init__(self, connection: sqlite3.Connection, steps: _Steps) -> None:
        self._connection = connection
        self.execute = steps.before(connection.execute)
        self.commit = steps.before(connection.commit)

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


def _seed(root: Path) -> None:
    store = Store(root / "data", root / "state")
    store.add_patient("North")
    store.add_patient("West")
    store.trust(CUFF, "Synthetic", "transfer")
    store.remember_pending("t-1", OTHER, "Synthetic", "transfer")
    store.close()


def _write_command(root: Path, op: str) -> None:
    command = {"op": op, "id": f"s-{op}", **CHANGES[op]}
    (root / "state" / "command.json").write_text(json.dumps(command), encoding="utf-8")


def _serve(root: Path, fatal: int = 0) -> int:
    """Run the command loop in a child process until it has nothing left to do. Returns the child's exit code."""
    child = os.fork()
    if child == 0:
        code = 1
        try:
            store = Store(root / "data", root / "state")
            steps = _Steps(fatal)
            store._db = _SteppedConnection(store._db, steps)

            async def idle(_seconds: float) -> None:
                os._exit(0)

            with (
                mock.patch.object(sidecar.os, "replace", steps.before(os.replace)),
                mock.patch.object(Path, "replace", steps.before(Path.replace)),
                mock.patch.object(Path, "unlink", steps.before(Path.unlink)),
                mock.patch.object(sidecar, "write_response", steps.before(sidecar.write_response)),
                mock.patch.object(sidecar.asyncio, "sleep", idle),
            ):
                asyncio.run(sidecar._commands_clean(store, root / "state", {}))
        finally:
            os._exit(code)
    _pid, status = os.waitpid(child, 0)
    return os.waitstatus_to_exitcode(status)


def _contents(root: Path) -> dict:
    """Every row of every table, without the clock columns."""
    database = sqlite3.connect(root / "data" / "pressure.sqlite")
    database.row_factory = sqlite3.Row
    tables = [row["name"] for row in database.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    found = {
        table: [
            {key: row[key] for key in row.keys() if key not in TIMES}
            for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
        ]
        for table in tables
    }
    database.close()
    return found


@unittest.skipUnless(hasattr(os, "fork"), "needs fork")
class CrashTests(unittest.TestCase):
    def _root(self) -> Path:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        _seed(root)
        return root

    def test_each_change_lands_once_wherever_the_sidecar_dies(self) -> None:
        for op in CHANGES:
            clean = self._root()
            before = _contents(clean)
            _write_command(clean, op)
            self.assertEqual(_serve(clean), 0)
            wanted = _contents(clean)
            self.assertNotEqual(before, wanted, f"{op} changed nothing, so this would prove nothing")
            fatal = 1
            while True:
                with self.subTest(op=op, killed_before_step=fatal):
                    root = self._root()
                    _write_command(root, op)
                    code = _serve(root, fatal)
                    if code == KILLED:
                        self.assertEqual(_serve(root), 0)
                        # The panel heard nothing, so it sends the same command again.
                        _write_command(root, op)
                        self.assertEqual(_serve(root), 0)
                    self.assertIn(code, (0, KILLED))
                    self.assertEqual(_contents(root), wanted)
                    answer = json.loads((root / "state" / "response.json").read_text(encoding="utf-8"))
                    self.assertTrue(answer["ok"], answer)
                if code != KILLED:
                    break
                fatal += 1
            self.assertGreater(fatal, 8, "the kill never reached the writes")

    def test_every_command_that_changes_something_is_covered(self) -> None:
        import re

        source = Path(sidecar.__file__).with_name("commands.py").read_text(encoding="utf-8")
        ops = set(re.findall(r'if op == "(\w+)"', source))
        self.assertTrue(ops)
        self.assertEqual(ops - sidecar.READ_OPS, set(CHANGES))


if __name__ == "__main__":
    unittest.main()
