"""Kill the sidecar at every step and start it again: each change must land exactly once, and no reading stamped by
a wrong cuff clock may look right.

The child process dies by os._exit, so nothing is flushed, rolled back or cleaned up by Python. Synthetic data only.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import traceback
import unittest
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from unittest import mock

from pressure import sidecar
from pressure.blp import BP_MEASUREMENT, CURRENT_TIME
from pressure.collector import drain
from pressure.fake import FakeLink, measurement
from pressure.radio import clock_payload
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


def _write_command(root: Path, command: dict, name: str = "command.json") -> None:
    (root / "state" / name).write_text(json.dumps(command), encoding="utf-8")


def _leave_as_0_1_4_died(root: Path, command: dict) -> None:
    """The change saved and on record in the old file, but its claim not yet removed."""
    store = Store(root / "data", root / "state")
    store.add_patient(command["alias"])
    store.close()
    record = [["s-earlier", True, ""], [command["id"], True, ""]]
    (root / "state" / "commands.done").write_text(json.dumps(record), encoding="utf-8")
    _write_command(root, command, "command.claimed")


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
        except BaseException:
            traceback.print_exc()
        finally:
            sys.stderr.flush()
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


def _sync(root: Path, pulses: tuple[int, ...], fatal: int = 0) -> int:
    """One sync in a child process, with a cuff an hour behind until its clock is set. Returns the exit code."""
    child = os.fork()
    if child == 0:
        code = 1
        try:
            store = Store(root / "data", root / "state")
            store._db = _SteppedConnection(store._db, _Steps(fatal))
            clock_was_set = root / "clock-was-set"

            class Cuff(FakeLink):
                """Sends one record, the rest once its clock has been read, and hangs up: no step waits on a timer
                that a loaded machine could miss."""

                async def _pump(self) -> None:
                    records = self.packets
                    self.packets = records[:1]
                    await super()._pump()
                    while CURRENT_TIME not in self.reads:
                        await asyncio.sleep(0.01)
                    self.packets = records[1:]
                    await super()._pump()
                    self.connected = False

                async def write(self, uuid: str, payload: bytes) -> None:
                    await super().write(uuid, payload)
                    clock_was_set.touch()

            off = timedelta(0) if clock_was_set.exists() else timedelta(hours=-1)
            stamp = (datetime.now() + off).timetuple()[:6]
            link = Cuff(
                [(BP_MEASUREMENT, measurement(118, 76, stamp, pulse)) for pulse in pulses],
                uuids=[BP_MEASUREMENT],
                responses={CURRENT_TIME: clock_payload(datetime.now().astimezone() + off)},
            )
            now = partial(clock_payload, datetime.now().astimezone())
            asyncio.run(drain(link, store, CUFF, quiet_seconds=60, first_wait=60, tail_after=0.05, clock_source=now))
            code = 0
        except BaseException:
            traceback.print_exc()
        finally:
            sys.stderr.flush()
            os._exit(code)
    _pid, status = os.waitpid(child, 0)
    return os.waitstatus_to_exitcode(status)


@unittest.skipUnless(hasattr(os, "fork"), "needs fork")
class CrashTests(unittest.TestCase):
    def _root(self) -> Path:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        _seed(root)
        return root

    def _sweep(self, command: dict, leave=_write_command, ok: bool = True) -> dict:
        """Kill before step 1, 2, … until a run finishes untouched. Returns what an unkilled run leaves."""
        clean = self._root()
        leave(clean, command)
        self.assertEqual(_serve(clean), 0)
        wanted = _contents(clean)
        fatal = 1
        while True:
            with self.subTest(op=command["op"], killed_before_step=fatal):
                root = self._root()
                leave(root, command)
                code = _serve(root, fatal)
                if code == KILLED:
                    self.assertEqual(_serve(root), 0)
                    # The panel heard nothing, so it sends the same command again.
                    _write_command(root, command)
                    self.assertEqual(_serve(root), 0)
                self.assertIn(code, (0, KILLED))
                self.assertEqual(_contents(root), wanted)
                self.assertFalse((root / "state" / "commands.done").exists())
                answer = json.loads((root / "state" / "response.json").read_text(encoding="utf-8"))
                self.assertEqual(answer["ok"], ok, answer)
            if code != KILLED:
                break
            fatal += 1
        self.assertGreater(fatal, 8, "the kill never reached the writes")
        return wanted

    def test_each_change_lands_once_wherever_the_sidecar_dies(self) -> None:
        before = _contents(self._root())
        for op, fields in CHANGES.items():
            wanted = self._sweep({"op": op, "id": f"s-{op}", **fields})
            changed = {table for table in wanted if wanted[table] != before[table]} - {"command_done"}
            self.assertTrue(changed, f"{op} changed nothing, so this would prove nothing")

    def test_a_failing_change_fails_the_same_wherever_the_sidecar_dies(self) -> None:
        before = _contents(self._root())
        wanted = self._sweep({"op": "rename_patient", "id": "s-none", "patient": 99, "alias": "East"}, ok=False)
        self.assertEqual(wanted["patient"], before["patient"])
        self.assertEqual([row["error"] for row in wanted["command_done"]], ["unknown patient"])

    def test_an_update_from_0_1_4_lands_once_wherever_the_sidecar_dies(self) -> None:
        wanted = self._sweep({"op": "add_patient", "id": "s-add", "alias": "South"}, leave=_leave_as_0_1_4_died)
        self.assertEqual([row["alias"] for row in wanted["patient"]], ["North", "West", "South"])
        self.assertEqual([row["id"] for row in wanted["command_done"]], ["s-earlier", "s-add"])

    def test_a_wrong_time_never_looks_right_wherever_the_sync_dies(self) -> None:
        fatal = 1
        late_reading_seen = False
        while True:
            with self.subTest(killed_before_step=fatal):
                root = self._root()
                # The second record comes after the clock has been read and set.
                code = _sync(root, (61, 62), fatal)
                self.assertIn(code, (0, KILLED))
                first = [row["time_source"] for row in _contents(root)["reading"]]
                self.assertNotIn("cuff", first)
                late_reading_seen |= len(first) == 2 and (root / "clock-was-set").exists()
                was_set = (root / "clock-was-set").exists()
                self.assertEqual(_sync(root, (63,)), 0)
                second = [row["time_source"] for row in _contents(root)["reading"]]
                self.assertEqual(second, ["cuff-off"] * len(first) + ["cuff" if was_set else "cuff-off"])
            if code != KILLED:
                break
            fatal += 1
        self.assertEqual(len(first), 2)
        self.assertTrue(late_reading_seen)

    def test_every_command_that_changes_something_is_covered(self) -> None:
        import re

        source = Path(sidecar.__file__).with_name("commands.py").read_text(encoding="utf-8")
        ops = set(re.findall(r'if op == "(\w+)"', source))
        self.assertTrue(ops)
        self.assertEqual(ops - sidecar.READ_OPS, set(CHANGES))


if __name__ == "__main__":
    unittest.main()
