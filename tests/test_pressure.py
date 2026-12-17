"""Offline tests. Fixtures are synthetic. No captured readings."""

from __future__ import annotations

import contextlib
import gc
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from pressure.blp import mmhg, parse_feature, parse_intermediate, parse_measurement, sfloat
from pressure.categories import aha_category, concern, esc_category, pulse_band
from pressure.collector import drain
from pressure.commands import handle
from pressure.fake import FakeLink, measurement
from pressure.policy import CONNECT_TIMEOUT_SECONDS, arms_session, beacon_class, should_connect, should_drain
from pressure.store import STATUS_KEYS, Store
from pressure.trends import in_evening, in_morning, notices, period_contrast


def _store() -> tuple[Store, Path]:
    root = Path(tempfile.mkdtemp())
    return Store(root / "data", root / "state"), root


class ParseTests(unittest.TestCase):
    def test_specials_and_round_trip(self) -> None:
        self.assertEqual(sfloat(0x07FE), "+inf")
        self.assertEqual(sfloat(0x07FF), "NaN")
        payload = measurement(122, 78, (2024, 8, 15, 18, 5, 55), 84, status=0x0004)
        parsed = parse_measurement(payload)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["taken_at"], "2024-08-15T18:05:55")
        self.assertEqual(mmhg(parsed), (122, 78))
        self.assertEqual(parsed["pulse"], 84)
        self.assertEqual(parsed["user_byte"], 1)
        self.assertEqual(parsed["status"], 0x0004)
        self.assertEqual(parsed["mean"], "+inf")
        self.assertEqual(parsed["tail"], "")

    def test_vendor_tail_and_short_packet(self) -> None:
        payload = measurement(118, 76, (2024, 1, 2, 3, 4, 5), 60, tail=bytes.fromhex("090000000004"))
        parsed = parse_measurement(payload)
        assert parsed is not None
        self.assertEqual(parsed["tail"], "090000000004")
        self.assertIsNone(parse_measurement(b"\x1e\x00\x00"))
        self.assertIsNone(parse_measurement(bytes.fromhex("03005410")))

    def test_kpa_is_not_treated_as_mmhg(self) -> None:
        payload = measurement(16, 10, (2024, 1, 2, 3, 4, 5), 60, kpa=True)
        parsed = parse_measurement(payload)
        assert parsed is not None
        systolic, diastolic = mmhg(parsed)
        self.assertEqual(systolic, 120)
        self.assertEqual(diastolic, 75)

    def test_intermediate_is_not_a_stored_layout(self) -> None:
        self.assertEqual(parse_intermediate(bytes.fromhex("007800"))["units"], "mmHg")
        self.assertEqual(parse_feature(bytes.fromhex("2f00"))["multiple_bonds"], True)
        self.assertFalse(parse_feature(bytes.fromhex("2f00"))["position"])


class PolicyTests(unittest.TestCase):
    def test_transfer_connects_and_the_lookalikes_do_not(self) -> None:
        service = ["00001810-0000-1000-8000-00805f9b34fb"]
        tail_transfer = bytes.fromhex("001122334455a1030001c3")
        tail_idle = bytes.fromhex("00112233445532010040c3")
        window_64 = {105: bytes.fromhex("020501640080"), 76: tail_transfer}
        window_42 = {105: bytes.fromhex("020501420080"), 76: tail_transfer}
        start_stale_tail = {105: bytes.fromhex("010501640080"), 76: tail_transfer}
        start_idle_tail = {105: bytes.fromhex("010501420080"), 76: tail_idle}
        idle_stale_payload = {105: bytes.fromhex("020501420080"), 76: tail_idle}
        prefix_03 = {105: bytes.fromhex("0306fe640080"), 76: tail_transfer}
        generic = {76: b"\x00"}
        for window in (window_64, window_42):
            self.assertEqual(beacon_class(window), "transfer")
            self.assertTrue(should_connect(service, window))
            self.assertTrue(should_drain(service, window, "transfer"))
        for start in (start_stale_tail, start_idle_tail):
            self.assertEqual(beacon_class(start), "start" if start is start_stale_tail else "idle")
            self.assertFalse(should_connect(service, start))
        self.assertEqual(beacon_class(idle_stale_payload), "idle")
        self.assertFalse(should_connect(service, idle_stale_payload))
        self.assertEqual(beacon_class({76: tail_idle}), "idle")
        no_tail_window = {105: bytes.fromhex("020501420080")}
        self.assertEqual(beacon_class(no_tail_window), "aandd-other")
        self.assertFalse(should_connect(service, no_tail_window))
        self.assertEqual(beacon_class(prefix_03), "aandd-other")
        self.assertFalse(should_connect(service, prefix_03))
        self.assertEqual(beacon_class({76: tail_transfer}), "aandd-other")
        self.assertFalse(should_connect(service, {76: tail_transfer}))
        self.assertEqual(beacon_class(generic), "generic")
        self.assertTrue(should_connect(service, generic))
        self.assertFalse(should_connect(["0000180f-0000-1000-8000-00805f9b34fb"], {}))
        self.assertFalse(should_drain(service, generic, "transfer"))
        self.assertTrue(should_drain(service, generic, "generic"))
        as_bytes = {105: bytearray.fromhex("020501420080"), 76: bytearray.fromhex("001122334455a1030001c3")}
        self.assertEqual(beacon_class(as_bytes), "transfer")
        self.assertTrue(arms_session("start") and arms_session("transfer"))
        self.assertFalse(arms_session("idle") or arms_session("aandd-other"))
        self.assertEqual(CONNECT_TIMEOUT_SECONDS, 6.0)


class CategoryTests(unittest.TestCase):
    def test_aha_boundaries(self) -> None:
        self.assertEqual(aha_category(119, 79), "normal")
        self.assertEqual(aha_category(120, 79), "elevated")
        self.assertEqual(aha_category(129, 79), "elevated")
        self.assertEqual(aha_category(129, 80), "stage1")
        self.assertEqual(aha_category(130, 79), "stage1")
        self.assertEqual(aha_category(140, 90), "stage2")
        self.assertEqual(aha_category(180, 90), "stage2")
        self.assertEqual(aha_category(181, 80), "severe")
        self.assertEqual(aha_category(120, 121), "severe")
        self.assertEqual(aha_category(None, 80), "unknown")

    def test_esc_takes_the_higher_side(self) -> None:
        self.assertEqual(esc_category(119, 69), "nonelevated")
        self.assertEqual(esc_category(119, 70), "elevated")
        self.assertEqual(esc_category(120, 60), "elevated")
        self.assertEqual(esc_category(139, 89), "elevated")
        self.assertEqual(esc_category(140, 60), "hypertension")
        self.assertEqual(esc_category(118, 90), "hypertension")
        self.assertEqual(esc_category(181, 70), "hypertension")

    def test_stage_one_stays_off_the_bar(self) -> None:
        self.assertEqual(concern("stage1"), "none")
        self.assertEqual(concern("elevated"), "none")
        self.assertEqual(concern("stage2"), "watch")
        self.assertEqual(concern("hypertension"), "watch")
        self.assertEqual(concern("severe"), "severe")

    def test_pulse_band_is_the_resting_range(self) -> None:
        self.assertEqual(pulse_band(59), "below")
        self.assertEqual(pulse_band(60), "usual")
        self.assertEqual(pulse_band(100), "usual")
        self.assertEqual(pulse_band(101), "above")


class StoreTests(unittest.TestCase):
    def test_duplicate_binding_and_the_panel_summary(self) -> None:
        store, root = _store()
        patient = store.add_patient("North")
        address = "aa:bb:cc:dd:ee:ff"
        store.trust(address, "Synthetic")
        store.bind(address, 1, patient)
        payload = measurement(128, 82, (2024, 6, 1, 7, 30, 0), 70)
        parsed = parse_measurement(payload)
        assert parsed is not None
        parsed["raw"] = payload.hex()
        self.assertTrue(store.add_reading(address, parsed, "standard"))
        self.assertFalse(store.add_reading(address, parsed, "standard"))
        shown = store.summary(patient, "aha")
        self.assertNotIn("morning_category", shown["contrast"])
        self.assertEqual(shown["hero"]["category"], "stage1")
        self.assertEqual(shown["hero"]["systolic"], 128)
        self.assertEqual(shown["hero"]["explain"], "Systolic 128 is elevated; diastolic 82 is stage 1.")
        self.assertEqual(shown["patient"], "North")
        store.write_status(state="idle", beacon="none", link=False, error="")
        document = json.loads((root / "state" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(set(document), set(STATUS_KEYS))
        self.assertEqual(document["concern"], "none")
        mode = (root / "data" / "pressure.sqlite").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_unassigned_severe_raises_the_bar_without_a_number(self) -> None:
        store, root = _store()
        payload = measurement(182, 100, (2024, 6, 1, 8, 0, 0), 90, user=2)
        parsed = parse_measurement(payload)
        assert parsed is not None
        parsed["raw"] = payload.hex()
        store.add_reading("aa:bb:cc:dd:ee:01", parsed, "vendor")
        store.write_status(state="idle")
        document = json.loads((root / "state" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(document["concern"], "severe")
        self.assertEqual(document["unassigned"], 1)
        self.assertNotIn("182", json.dumps(document))

    def test_trust_command_returns_only_the_tail(self) -> None:
        store, _root = _store()
        store.remember_pending("seen", "00:11:22:33:44:55", "Cuff", "transfer")
        body = handle(store, {"op": "trust", "token": "seen"})
        self.assertTrue(body["ok"])
        self.assertEqual(body["tail"], "4455")
        self.assertNotIn("address", body)
        self.assertTrue(store.is_trusted("00:11:22:33:44:55"))
        self.assertEqual(store.setting("last_address"), "00:11:22:33:44:55")

    def test_bind_uses_the_last_trusted_address(self) -> None:
        store, _root = _store()
        patient = store.add_patient("North")
        store.trust("aa:bb:cc:dd:ee:10", "Synthetic")
        body = handle(store, {"op": "bind", "user_byte": 2, "patient": patient})
        self.assertTrue(body["ok"])
        self.assertEqual(store.patient_for("aa:bb:cc:dd:ee:10", 2), patient)

    def test_device_detail_hides_serial_and_the_address_suffix(self) -> None:
        store, _root = _store()
        store.remember_pending("seen", "aa:bb:cc:dd:ee:11", "UA-810BLE_EE0011", "transfer")
        seen = handle(store, {"op": "seen"})["seen"]
        self.assertEqual(seen["name"], "UA-810BLE")
        self.assertNotIn("ee0011", json.dumps(seen).lower())
        store.remember_pending("mac", "00:11:22:33:44:85", "00:11:22:33:44:55", "transfer")
        mac_name = handle(store, {"op": "seen"})["seen"]["name"]
        self.assertEqual(mac_name, "Blood pressure monitor")
        self.assertNotIn("44:55", mac_name)
        store.trust("aa:bb:cc:dd:ee:11", "UA-810BLE_EE0011")
        store.update_device("aa:bb:cc:dd:ee:11", model="UA-810BLE", serial="SECRET", battery=80, firmware="1.01")
        hidden = store.devices_public(False)[0]
        self.assertNotIn("serial", hidden)
        self.assertNotIn("name", hidden)
        self.assertEqual(hidden["tail"], "ee11")
        self.assertEqual(hidden["model"], "UA-810BLE")
        shown = store.devices_public(True)[0]
        self.assertEqual(shown["serial"], "SECRET")
        self.assertNotIn("address", shown)


class ClockTests(unittest.TestCase):
    def test_october_vector(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from pressure.radio import clock_payload

        moment = datetime(2026, 10, 17, 13, 46, 52, tzinfo=ZoneInfo("America/Toronto"))
        self.assertEqual(clock_payload(moment).hex(), "ea070a110d2e34060001")

    def test_pair_ignores_an_unimplemented_or_existing_bond(self) -> None:
        import asyncio

        from pressure.radio import _BleakLink

        class Client:
            def __init__(self, error: Exception | None) -> None:
                self.error = error

            async def pair(self) -> None:
                if self.error:
                    raise self.error

        async def run() -> None:
            await _BleakLink(Client(NotImplementedError())).pair()
            await _BleakLink(Client(RuntimeError("Already Exists"))).pair()

        asyncio.run(run())
        with self.assertRaises(RuntimeError):
            asyncio.run(_BleakLink(Client(RuntimeError("Authentication Failed"))).pair())


class FakeBus:
    """Stands in for bluez.SystemBus: one adapter whose properties are read from `states` in order (the last
    repeats; None means bluetoothd has no adapter yet), a bluetoothd owner, Device1 properties by path, and
    the signal callback the watchdog registers."""

    ADAPTER = "/org/bluez/hci0"

    def __init__(self, states: list, log: list[str], owner: str | None = ":1.7") -> None:
        self.states = states
        self.log = log
        self.owner = owner
        self.asked = 0
        self.devices: dict[str, dict] = {}
        self.changed = None
        self.bus = object()

    def next_state(self):
        self.asked += 1
        self.log.append("ask")
        return self.states[min(self.asked, len(self.states)) - 1]

    async def open(self) -> None:
        self.log.append("bus-open")

    def close(self) -> None:
        self.log.append("bus-close")

    async def managed_objects(self) -> dict:
        state = self.next_state()
        return {} if state is None else {self.ADAPTER: {"org.bluez.Adapter1": {**state, "Roles": ["central"]}}}

    async def object_listed(self, path: str):
        return self.next_state() is not None

    async def get_all(self, path: str, interface: str):
        if interface == "org.bluez.Adapter1":
            return self.next_state()
        self.log.append(f"read:{path}")
        return self.devices.get(path)

    async def name_owner(self):
        return self.owner

    async def watch(self, adapter_path: str, changed) -> None:
        self.log.append(f"watch:{adapter_path}")
        self.changed = changed


class WatchdogTests(unittest.TestCase):
    """The sidecar must exit, so Service.qml starts a fresh one, when its scan ends underneath it."""

    UP = {"Powered": True, "Discovering": True}
    LOST = {"Powered": True, "Discovering": False}
    OFF = {"Powered": False, "Discovering": False}

    def run_radio(
        self, states: list, seconds: float = 0.5, fail_resume: bool = False, trigger=None, shadow=None,
        mode: str = "", bus=None, registrar=None, connect_error: BaseException | None = None,
        prepare=None, check_seconds: float = 0.01, client=None, fail_stop: bool = False, synced: bool = False,
        clock_error: BaseException | None = None,
    ):
        import asyncio
        import types
        from unittest import mock

        import pressure.radio as radio

        store, _root = _store()
        if prepare:
            prepare(store)
        log: list[str] = []
        made_bus = bus(states, log) if bus else FakeBus(states, log)
        self.bus = made_bus

        class Scanner:
            def __init__(self, detection_callback, bluez=None) -> None:
                self.callback = detection_callback
                log.append(f"scanner:{(bluez or {}).get('adapter')}")

            async def start(self) -> None:
                if fail_resume and "start" in log:
                    raise RuntimeError("org.bluez.Error.NotReady")
                log.append("start")
                if trigger:
                    trigger(self.callback, store)

            async def stop(self) -> None:
                log.append("stop")
                if fail_stop:
                    raise RuntimeError("org.bluez.Error.Failed")

        class Client:
            def __init__(self, *_args, **kwargs) -> None:
                log.append(f"client:{(kwargs.get('bluez') or {}).get('adapter')}")

            async def __aenter__(self):
                log.append("connect")
                raise connect_error or RuntimeError("le-connection-abort-by-local")

            async def __aexit__(self, *_exc) -> None:
                return None

        async def unsynced() -> bool:
            if clock_error:
                raise clock_error
            return synced

        bleak = types.ModuleType("bleak")
        bleak.BleakScanner = Scanner
        bleak.BleakClient = client or Client
        chosen = mode or ("shadow" if shadow else "active")
        with (
            mock.patch.dict("sys.modules", {"bleak": bleak}),
            mock.patch.object(radio, "computer_clock_synced", unsynced),
            mock.patch.object(radio, "SCAN_CHECK_SECONDS", check_seconds),
        ):
            try:
                asyncio.run(asyncio.wait_for(radio.radio_loop(
                    store, {}, chosen, made_bus,
                    (lambda _path, _bus: shadow(store, log)) if shadow else None,
                    (lambda _path, _bus: registrar(store, log, made_bus)) if registrar else None,
                ), seconds))
            except TimeoutError:
                return "kept-scanning", log, store
            except radio.ScanLost:
                return "lost", log, store
        return "returned", log, store

    def test_verdicts(self) -> None:
        from pressure.bluez import scan_lost

        self.assertTrue(scan_lost(self.LOST))
        for adapter in (None, {}, self.UP, self.OFF, {"Powered": True}):
            self.assertFalse(scan_lost(adapter), adapter)

    def test_a_lost_scan_ends_the_radio_with_telemetry(self) -> None:
        result, log, store = self.run_radio([self.UP, self.UP, self.UP, self.LOST])
        self.assertEqual(result, "lost")
        self.assertEqual(log.count("start"), 1)
        self.assertIn("scan-lost", [row["kind"] for row in store.telemetry_public(False)])

    def test_a_healthy_or_unavailable_adapter_keeps_waiting(self) -> None:
        for later in (self.UP, self.OFF):
            # A loaded machine may need longer to ask four times.
            for seconds in (0.2, 2.0, 20.0):
                result, log, _store_ = self.run_radio([self.UP, later], seconds=seconds)
                self.assertEqual(result, "kept-scanning", later)
                if log.count("ask") > 3:
                    break
            self.assertGreater(log.count("ask"), 3)

    def test_an_adapter_that_left_the_bus_is_a_loss(self) -> None:
        result, _log, store = self.run_radio([self.UP, None], seconds=0.5)
        self.assertEqual(result, "lost")
        self.assertEqual([row["body"] for row in store.telemetry_public(False) if row["kind"] == "scan-lost"],
                         [{"mode": "active", "reason": "adapter-gone"}])

    def test_the_scan_starts_only_once_the_adapter_is_powered(self) -> None:
        result, log, _store_ = self.run_radio([None, self.OFF, self.UP], seconds=0.2)
        self.assertEqual(result, "kept-scanning")
        self.assertEqual([entry for entry in log if entry in {"ask", "start"}][:4], ["ask", "ask", "ask", "start"])

    def test_a_scan_that_will_not_resume_after_a_sync_ends_the_radio(self) -> None:
        address = "aa:bb:cc:dd:ee:01"
        window = {105: bytes.fromhex("020501640080"), 76: bytes.fromhex("001122334455a1030001c3")}

        def transfer_window(callback, store) -> None:
            store.trust(address, "Synthetic")
            device = type("Device", (), {"address": address, "name": "UA-810BLE"})()
            advert = type("Advert", (), {"manufacturer_data": window, "service_uuids": [], "local_name": ""})()
            callback(device, advert)

        result, log, store = self.run_radio([self.UP], seconds=3.0, fail_resume=True, trigger=transfer_window)
        self.assertEqual(result, "lost")
        kinds = [row["kind"] for row in store.telemetry_public(False)]
        self.assertIn("connect-end", kinds)
        self.assertIn("scan-lost", kinds)

    def test_a_radio_failure_ends_the_sidecar(self) -> None:
        import asyncio
        from unittest import mock

        import pressure.sidecar as sidecar
        from pressure.radio import ScanLost

        async def lost(*_args) -> None:
            raise ScanLost("test")

        async def forever(*_args) -> None:
            await asyncio.Event().wait()

        store, root = _store()
        with mock.patch.object(sidecar, "_radio", lost), mock.patch.object(sidecar, "_commands_clean", forever):
            with self.assertRaises(Exception) as caught:
                asyncio.run(asyncio.wait_for(sidecar.serve(store, root / "state"), 2.0))
        self.assertTrue(any(isinstance(item, ScanLost) for item in getattr(caught.exception, "exceptions", [])))


class TrendTests(unittest.TestCase):
    def test_contrast_waits_for_four_on_each_side(self) -> None:
        few = [{"taken_at": "2024-01-01T07:00:00", "systolic": 150, "diastolic": 95, "irregular": False}]
        self.assertFalse(period_contrast(few, "aha")["ready"])
        readings = []
        for day, morning, evening in (
            (1, 150, 118),
            (2, 148, 116),
            (3, 152, 120),
            (4, 146, 119),
        ):
            readings.append({"taken_at": f"2024-02-{day:02d}T07:00:00", "systolic": morning, "diastolic": 92, "irregular": False})
            readings.append({"taken_at": f"2024-02-{day:02d}T19:00:00", "systolic": evening, "diastolic": 76, "irregular": False})
        contrast = period_contrast(readings, "aha")
        self.assertTrue(contrast["ready"])
        self.assertTrue(contrast["wider"])
        self.assertTrue(in_morning(4) and in_morning(9) and not in_morning(10))
        self.assertTrue(in_evening(18) and in_evening(1) and not in_evening(17) and not in_evening(2))
        self.assertNotIn("morning-evening", notices(readings, "aha"))
        self.assertIn("morning-evening", notices(readings, "aha", clock_known=True))


class AgeTests(unittest.TestCase):
    def test_under_13_is_not_classified_and_does_not_light_the_bar(self) -> None:
        from pressure.categories import CHILD, categorise, label

        self.assertEqual(categorise(150, 95, CHILD), "unclassified")
        self.assertEqual(label("unclassified", CHILD), "Not classified under 13")
        self.assertEqual(categorise(None, None, CHILD), "unknown")
        store, _root = _store()
        address = "00:00:00:00:00:0b"
        patient = store.add_patient("Child")
        store.bind(address, 1, patient)
        parsed = parse_measurement(measurement(150, 95, (2024, 7, 1, 9, 0, 0), 80))
        parsed["raw"] = "aa"
        store.add_reading(address, parsed, "standard")
        self.assertEqual(store.summary(patient, "aha")["hero"]["category"], "stage2")
        response = handle(store, {"op": "set_under_13", "patient": patient, "under_13": True})
        self.assertTrue(response["patients"][0]["under_13"])
        summary = store.summary(patient, "aha")
        self.assertEqual(summary["hero"]["category"], "unclassified")
        self.assertEqual(summary["hero"]["category_label"], "Not classified under 13")
        self.assertEqual(summary["map"]["regions"], [])
        self.assertEqual(summary["trend"]["strips"]["systolic"]["lanes"], [])
        store.write_status(state="idle", beacon="none", link=False, error="")
        self.assertEqual(json.loads(store.status_path.read_text(encoding="utf-8"))["concern"], "none")


class ViewTests(unittest.TestCase):
    def test_lanes_are_equal_height_and_linear_inside(self) -> None:
        from pressure.view import lane_fraction, lanes

        systolic = lanes("aha", "systolic")
        self.assertEqual([lane["key"] for lane in systolic], ["normal", "elevated", "stage1", "stage2", "severe"])
        self.assertEqual(lane_fraction(120, systolic), 0.2)
        self.assertEqual(lane_fraction(125, systolic), 0.3)
        self.assertEqual(lane_fraction(400, systolic), 1.0)
        self.assertEqual(lane_fraction(10, systolic), 0.0)
        self.assertEqual([lane["key"] for lane in lanes("aha", "diastolic")], ["normal", "stage1", "stage2", "severe"])
        self.assertEqual([lane["low"] for lane in lanes("esc", "diastolic")], [50, 70, 90])
        self.assertEqual([lane["label"] for lane in lanes("aha", "pulse")], ["Below 60", "60–100", "Above 100"])

    def test_map_regions_nest_and_skip_the_missing_diastolic_band(self) -> None:
        from pressure.view import map_regions

        regions = {region["key"]: region for region in map_regions("aha")}
        self.assertEqual((regions["severe"]["x"], regions["severe"]["y"]), (1.0, 1.0))
        self.assertEqual(regions["elevated"]["x"], regions["normal"]["x"])
        self.assertGreater(regions["elevated"]["y"], regions["normal"]["y"])
        self.assertEqual([region["key"] for region in map_regions("esc")], ["hypertension", "elevated", "nonelevated"])

    def test_sentences_follow_the_spec(self) -> None:
        from pressure.view import sentence

        readings = [{"systolic": value, "diastolic": 85, "pulse": 72} for value in (118, 132, 134, 136, 128)]
        self.assertEqual(sentence(readings, "systolic", "aha"), "3 of the last 5 systolic readings were in the stage 1 band, median 132.")
        self.assertEqual(sentence(readings, "diastolic", "aha"), "5 of the last 5 diastolic readings were in the stage 1 band, median 85.")
        self.assertTrue(sentence(readings, "pulse", "aha").startswith("5 of the last 5 pulse readings were within 60–100 bpm, median 72."))
        self.assertEqual(sentence(readings, "systolic", "child"), "Median 132 over the last 5 readings.")
        spread = [{"systolic": value} for value in (138, 152, 186)]
        self.assertEqual(sentence(spread, "systolic", "aha"), "The last 3 systolic readings span the stage 1 to severe bands, median 152.")
        self.assertEqual(sentence([], "systolic", "aha"), "")

    def test_time_axis_slots_days_and_breaks_long_gaps(self) -> None:
        from pressure.view import time_axis

        readings = [
            {"taken_at": "2026-06-21T21:11:00"},
            {"taken_at": "2026-10-17T13:06:55"},
            {"taken_at": "2026-10-17T13:16:34"},
            {"taken_at": "2026-10-18T08:05:22"},
        ]
        axis = time_axis(readings)
        self.assertEqual([day["day"] for day in axis["days"]], [21, 17, 18])
        self.assertEqual([day["month"] for day in axis["days"]], ["Jun", "Oct", ""])
        self.assertEqual(len(axis["breaks"]), 1)
        self.assertEqual(axis["days"][-1]["x1"], 1.0)
        xs = [point["x"] for point in axis["points"]]
        self.assertEqual(xs, sorted(xs))
        self.assertTrue(axis["days"][0]["x1"] < axis["breaks"][0] < axis["days"][1]["x0"])

    def test_the_crisis_line_lights_the_bar_under_13(self) -> None:
        store, _root = _store()
        address = "00:00:00:00:00:0c"
        patient = store.add_patient("Child")
        store.set_under_13(patient, True)
        store.bind(address, 1, patient)
        parsed = parse_measurement(measurement(185, 95, (2024, 7, 1, 9, 0, 0), 80))
        parsed["raw"] = "bb"
        store.add_reading(address, parsed, "standard")
        summary = store.summary(patient, "aha")
        self.assertTrue(summary["hero"]["crisis"])
        self.assertIn("severe-latest", summary["notices"])
        store.write_status(state="idle", beacon="none", link=False, error="")
        self.assertEqual(json.loads(store.status_path.read_text(encoding="utf-8"))["concern"], "severe")

    def test_hours_carry_the_range_per_hour(self) -> None:
        from pressure.view import hours

        readings = [
            {"taken_at": "2026-10-18T08:05:00", "systolic": 128, "diastolic": 80},
            {"taken_at": "2026-10-18T08:40:00", "systolic": 141, "diastolic": 76},
            {"taken_at": "2026-10-18T20:00:00", "systolic": 118, "diastolic": 72},
        ]
        profile = hours(readings, "aha")
        self.assertEqual((profile[8]["sys_min"], profile[8]["sys_max"], profile[8]["dia_min"], profile[8]["dia_max"]), (128, 141, 76, 80))
        self.assertTrue(profile[8]["urgent"])
        self.assertFalse(profile[20]["urgent"])
        self.assertNotIn("sys_min", profile[3])

    def test_kicker_and_sync_record(self) -> None:
        from datetime import date

        from pressure.view import kicker

        self.assertEqual(kicker("2026-10-18T08:14:00", date(2026, 10, 18)), "Latest · today 08:14")
        self.assertEqual(kicker("2026-10-17T20:34:16", date(2026, 10, 18)), "Latest · yesterday 20:34")
        self.assertEqual(kicker("2026-06-21T21:11:00", date(2026, 10, 18)), "Latest · Jun 21 21:11")
        store, _root = _store()
        self.assertIsNone(store.last_sync())
        store.record_sync(3)
        self.assertEqual(store.last_sync()["stored"], 3)


class DemoTests(unittest.TestCase):
    def test_demo_seed_covers_the_screenshot_states(self) -> None:
        from datetime import datetime

        from pressure.demo import seed

        store, _root = _store()
        seed(store, datetime.now().replace(hour=16, minute=0, second=0))
        people = {person["alias"]: person for person in store.patients()}
        self.assertEqual(sorted(people), ["Alex", "Jordan", "Sam"])
        self.assertTrue(people["Sam"]["under_13"])
        self.assertTrue(store.summary(people["Jordan"]["id"], "aha")["hero"]["crisis"])
        self.assertTrue(store.summary(people["Alex"]["id"], "aha")["hero"]["kicker"].startswith("Latest · today"))
        self.assertEqual(store.setting("synthetic"), "1")


class SetupTests(unittest.TestCase):
    def test_missing_bleak_leaves_the_panel_working_and_says_setup(self) -> None:
        import asyncio
        import sys

        from pressure import sidecar

        store, _root = _store()
        live: dict = {}
        saved = sys.modules.get("bleak", "absent")
        sys.modules["bleak"] = None  # an import of bleak now raises ImportError
        try:
            asyncio.run(asyncio.wait_for(sidecar._radio(store, live), 2))
        finally:
            if saved == "absent":
                del sys.modules["bleak"]
            else:
                sys.modules["bleak"] = saved
        self.assertEqual(live["state"], "setup")
        status = json.loads(store.status_path.read_text(encoding="utf-8"))
        self.assertEqual((status["state"], status["error"]), ("setup", sidecar.BLEAK_MISSING))
        self.assertTrue(handle(store, {"op": "summary"})["ok"])


class IdentityTests(unittest.TestCase):
    def test_every_path_uses_the_manifest_id(self) -> None:
        import argparse

        from pressure import sidecar

        root = Path(__file__).resolve().parent.parent
        plugin_id = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["id"]
        data, state = sidecar._dirs(argparse.Namespace(data=None, state=None))
        self.assertEqual((data.name, state.name), (plugin_id, plugin_id))
        for name in ("Service.qml", "Panel.qml", "BarWidget.qml", "pressure/run"):
            text = (root / name).read_text(encoding="utf-8")
            self.assertIn(plugin_id, text, name)
            self.assertNotIn("jmcanana.pressure", text, name)


class PanelPrivacyTests(unittest.TestCase):
    # Every process the QML may start, by its exact literal argument list. Commands and personal
    # data go through files in the private state directory, never through a command line.
    ALLOWED_COMMANDS = {
        '["sh", "-c", "wl-copy --type image/png < \\"$1\\"", "sh", root.sharePath]',
        '["wl-copy", "--", root.setupText]',
        '[root.pluginDir + "pressure/run", "--state", root.stateDir, "--data", root.dataDir]',
    }
    PROCESS_BLOCKS = 2

    def violations(self, text: str) -> list[str]:
        """Launch forms that are not one of the allowlisted literal command lines."""
        found = []
        for match in re.finditer(r"(?:\.command\s*=|\bcommand\s*:)\s*(\S)", text):
            if match.group(1) != "[":
                found.append("non-literal command: " + text[match.start():match.start() + 60])
                continue
            # The literal must end its statement, so it cannot be extended (".concat(...)").
            literal = re.match(r"(\[[^\]]*\])[ \t]*(?:\n|;|\}|$)", text[match.start(1):])
            if literal is None or literal.group(1) not in self.ALLOWED_COMMANDS:
                found.append("unlisted command: " + text[match.start():match.start() + 60])
        for launcher in (r"\.\s*exec\s*\(", r"execDetached", r"startDetached", r"property:\s*\"command\"", r"openUrlExternally"):
            if re.search(launcher, text):
                found.append("launcher: " + launcher)
        return found

    def test_only_allowlisted_processes_exist(self) -> None:
        root = Path(__file__).resolve().parent.parent
        sources = {qml: qml.read_text(encoding="utf-8") for qml in sorted(root.rglob("*.qml"))}
        problems = [f"{qml.name}: {issue}" for qml, text in sources.items() for issue in self.violations(text)]
        self.assertEqual(problems, [])
        blocks = sum(len(re.findall(r"\bProcess\s*\{", text)) for text in sources.values())
        self.assertEqual(blocks, self.PROCESS_BLOCKS)
        panel = sources[root / "Panel.qml"]
        self.assertIn("commandFile.setText(JSON.stringify(body))", panel)
        self.assertIn('      body.id = root.sessionTag + "-" + root.commandId\n', panel)
        # The editor takes the keyboard when it opens: without a click, typing went to the panel's shortcuts.
        self.assertIn("  onEditingChanged: Qt.callLater(root.focusEditor)\n", panel)
        self.assertIn("      aliasInput.forceActiveFocus()\n", panel)
        self.assertIn("      blocked: root.editing\n", panel)
        # The two definitions the allowlisted command lines use, pinned exactly.
        self.assertIn('  readonly property string sharePath: root.stateDir + "/pressure-share.png"\n', panel)
        self.assertIn(
            '  readonly property string setupText: "python3 -m venv --clear \\"" + root.dataDir + "/venv\\" && \\""'
            ' + root.dataDir + "/venv/bin/pip\\" install \\"bleak==3.0.2\\""\n',
            panel,
        )
        self.assertIn(
            '  readonly property string dataDir: root.xdgDir("XDG_DATA_HOME", "/.local/share") + "/jmcanana.blood-pressure"\n',
            panel,
        )
        self.assertEqual(len(re.findall(r"property string (?:sharePath|setupText|dataDir)\b", panel)), 3)

    def test_the_scan_catches_every_form(self) -> None:
        planted = [
            'enqueue.command = ["python3", "e.py", JSON.stringify(body)]',
            'Process { command: ["python3", "e.py", JSON.stringify(body)] }',
            'Quickshell.execDetached(["python3", "e.py", JSON.stringify(body)])',
            'clipboard.exec(["python3", "e.py", JSON.stringify(body)])',
            'Process { command: root.writerArgs }',
            'var argv = ["python3", JSON.stringify(body)]; clipboard.command = argv',
            'Process { startDetached() }',
            'clipboard.exec (["python3", JSON.stringify(body)])',
            'clipboard.command = ["wl-copy", "--", root.setupText].concat([JSON.stringify(root.queue)])',
            'Binding { target: clipboard; property: "command"; value: ["python3", JSON.stringify(body)] }',
            'Qt.openUrlExternally("mailto:?body=" + root.summary.patient)',
        ]
        for text in planted:
            self.assertTrue(self.violations(text), text)

    def test_the_sidecar_claims_and_answers_a_command(self) -> None:
        import asyncio

        from pressure import sidecar

        store, root = _store()
        state = root / "state"
        (state / "command.json").write_text(json.dumps({"op": "patients", "id": "7"}), encoding="utf-8")

        async def run():
            task = asyncio.create_task(sidecar._commands_clean(store, state, {}))
            for _ in range(50):
                await asyncio.sleep(0.05)
                if (state / "response.json").exists():
                    break
            task.cancel()

        asyncio.run(run())
        self.assertEqual(json.loads((state / "response.json").read_text(encoding="utf-8"))["id"], "7")
        self.assertFalse((state / "command.json").exists())
        self.assertFalse((state / "command.claimed").exists())

    def test_a_claim_left_by_a_crash_is_handled_first(self) -> None:
        import asyncio

        from pressure import sidecar

        store, root = _store()
        state = root / "state"
        (state / "command.claimed").write_text(json.dumps({"op": "patients", "id": "left"}), encoding="utf-8")
        state.chmod(0o755)

        async def run():
            task = asyncio.create_task(sidecar._commands_clean(store, state, {}))
            for _ in range(50):
                await asyncio.sleep(0.05)
                if (state / "response.json").exists():
                    break
            task.cancel()

        asyncio.run(run())
        self.assertTrue((state / "response.json").exists())
        self.assertEqual(json.loads((state / "response.json").read_text(encoding="utf-8"))["id"], "left")
        self.assertFalse((state / "command.claimed").exists())
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)

    def test_a_command_written_while_one_is_handled_is_not_lost(self) -> None:
        import asyncio
        from unittest import mock

        from pressure import sidecar

        store, root = _store()
        state = root / "state"
        (state / "command.json").write_text(json.dumps({"op": "patients", "id": "1"}), encoding="utf-8")
        handled: list[str] = []
        real_handle = sidecar.handle
        real_unlink = Path.unlink
        planted = {"done": False}

        def recording_handle(store_arg, command):
            handled.append(str(command.get("id")))
            return real_handle(store_arg, command)

        def unlink_after_a_new_command(path, *args, **kwargs):
            if not planted["done"]:
                planted["done"] = True
                (state / "command.json").write_text(json.dumps({"op": "patients", "id": "2"}), encoding="utf-8")
            return real_unlink(path, *args, **kwargs)

        async def run():
            task = asyncio.create_task(sidecar._commands_clean(store, state, {}))
            for _ in range(60):
                await asyncio.sleep(0.05)
                if len(handled) >= 2:
                    break
            task.cancel()

        with mock.patch.object(sidecar, "handle", recording_handle), mock.patch.object(Path, "unlink", unlink_after_a_new_command):
            asyncio.run(run())
        self.assertEqual(handled, ["1", "2"])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        # It went between the two looks, or this system has no /proc.
        return not Path("/proc/self/stat").exists()
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _wait_for(check, seconds: float = 60.0) -> bool:
    """The deadline only bounds a failure, and a loaded machine can take many seconds to start a sidecar."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


class LifetimeTests(unittest.TestCase):
    """A shell restart once left the old sidecar running beside the new one, both scanning and both
    writing the same database."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        # A bleak that cannot import keeps these sidecars off the radio on a machine that has it.
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "bleak.py").write_text("raise ImportError('no radio in tests')\n", encoding="utf-8")
        self.env = dict(os.environ, PYTHONPATH=str(stub), XDG_DATA_HOME=str(self.root / "xdg"))
        self.shells: list[subprocess.Popen] = []
        self.sidecars: list[int] = []

    def tearDown(self) -> None:
        for shell in self.shells:
            if shell.poll() is None:
                shell.kill()
            shell.wait()
            shell.stdout.close()
        for pid in self.sidecars:
            if _alive(pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)

    def start(self, name: str) -> tuple[subprocess.Popen, int, Path]:
        """Start pressure/run under a stand-in shell, as Service.qml does; return the shell, the sidecar pid
        and the sidecar's stdout."""
        run = Path(__file__).resolve().parent.parent / "pressure" / "run"
        out = self.root / f"{name}.out"
        shell = subprocess.Popen(
            ["bash", "-c", '"$0" --state "$1" --data "$2" > "$3" & echo $!; wait',
             str(run), str(self.root / "state"), str(self.root / "data"), str(out)],
            stdout=subprocess.PIPE, text=True, env=self.env,
        )
        self.shells.append(shell)
        pid = int(shell.stdout.readline())
        self.sidecars.append(pid)
        return shell, pid, out

    @staticmethod
    def ready(out: Path) -> bool:
        return out.exists() and "ready" in out.read_text(encoding="utf-8")

    def test_a_sidecar_exits_when_its_shell_dies(self) -> None:
        shell, pid, out = self.start("one")
        self.assertTrue(_wait_for(lambda: self.ready(out)), "sidecar never started")
        shell.kill()
        shell.wait()
        self.assertTrue(_wait_for(lambda: not _alive(pid)), "sidecar outlived its shell")
        status = json.loads((self.root / "state" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "idle")

    def test_a_second_sidecar_waits_until_the_first_has_gone(self) -> None:
        first_shell, first, first_out = self.start("first")
        self.assertTrue(_wait_for(lambda: self.ready(first_out)), "first sidecar never started")
        _second_shell, second, second_out = self.start("second")
        self.assertFalse(_wait_for(lambda: self.ready(second_out), seconds=2.5), "two sidecars ran at once")
        self.assertTrue(_alive(second))
        first_shell.kill()
        first_shell.wait()
        self.assertTrue(_wait_for(lambda: not _alive(first)), "first sidecar outlived its shell")
        self.assertTrue(_wait_for(lambda: self.ready(second_out)), "second sidecar never took over")

    def test_the_lock_admits_one_holder_at_a_time(self) -> None:
        from pressure import sidecar

        lock = self.root / "sidecar.lock"
        held = sidecar._try_lock(lock)
        self.assertIsNotNone(held)
        self.assertIsNone(sidecar._try_lock(lock))
        os.close(held)
        again = sidecar._try_lock(lock)
        self.assertIsNotNone(again)
        os.close(again)
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_a_signal_lets_the_sidecar_clean_up_and_exit(self) -> None:
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=number.name):
                shell, pid, out = self.start(number.name)
                self.assertTrue(_wait_for(lambda: self.ready(out)), "sidecar never started")
                os.kill(pid, number)
                self.assertTrue(_wait_for(lambda: not _alive(pid)), "sidecar ignored the signal")
                status = json.loads((self.root / "state" / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(status["state"], "idle")
                shell.wait()

    def test_work_ends_normally_without_a_parent_to_watch(self) -> None:
        import asyncio

        from pressure import sidecar

        finished: list[bool] = []

        async def work():
            finished.append(True)

        asyncio.run(sidecar._run_until_stopped(work(), None))
        self.assertEqual(finished, [True])

    def test_cleanup_that_hangs_is_abandoned(self) -> None:
        import asyncio
        from unittest import mock

        from pressure import sidecar

        abandoned: list[float] = []
        began = time.monotonic()

        async def work():
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(30)  # a disconnect that never returns

        with mock.patch.object(sidecar, "CLEANUP_SECONDS", 0.2), \
                mock.patch.object(sidecar, "_abandon", lambda: abandoned.append(time.monotonic() - began)):
            asyncio.run(sidecar._run_until_stopped(work(), parent_pid=-1))  # -1 is never our parent
        self.assertEqual(len(abandoned), 1)
        self.assertLess(abandoned[0], 2.0)

    def test_the_lock_outlasts_the_radio_cleanup(self) -> None:
        """gather released the lock while the radio was still disconnecting, and asyncio.run's second
        cancel then waited on that disconnect with no deadline."""
        import asyncio
        from unittest import mock

        from pressure import sidecar

        state = self.root / "state"
        lock_path = state / "sidecar.lock"
        events: list[str] = []
        abandoned: list[bool] = []

        def lock_state() -> str:
            probe = sidecar._try_lock(lock_path)
            if probe is None:
                return "held"
            os.close(probe)
            return "free"

        async def slow_radio(store, live):
            try:
                await asyncio.sleep(30)
            finally:
                for _ in range(10):  # a disconnect that also absorbs a second cancel
                    await asyncio.shield(asyncio.sleep(0.05))
                events.append(f"radio stopped, lock {lock_state()}")

        async def hung_radio(store, live):
            try:
                await asyncio.sleep(30)
            finally:
                while True:
                    try:
                        await asyncio.sleep(30)
                    except asyncio.CancelledError:
                        pass

        async def stop_soon(parent_pid, stop):
            await asyncio.sleep(0.3)

        def run_sidecar() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(sidecar._run_until_stopped(sidecar.supervise(self.root / "data", state), None))
                events.append(f"sidecar returned, lock {lock_state()}")
            finally:
                for task in asyncio.all_tasks(loop):
                    task.get_coro().close()
                loop.close()

        with mock.patch.object(sidecar, "_stop_requested", stop_soon), mock.patch.object(sidecar, "_radio", slow_radio):
            run_sidecar()
        self.assertEqual(events, ["radio stopped, lock held", "sidecar returned, lock free"])

        with mock.patch.object(sidecar, "_stop_requested", stop_soon), mock.patch.object(sidecar, "_radio", hung_radio), \
                mock.patch.object(sidecar, "CLEANUP_SECONDS", 0.3), \
                mock.patch.object(sidecar, "_abandon", lambda: abandoned.append(True)), \
                mock.patch.object(logging.getLogger("asyncio"), "disabled", True):
            run_sidecar()
            gc.collect()  # the abandoned tasks are reported as destroyed while pending; that is the point
        self.assertEqual(abandoned, [True])

    def test_a_waiting_sidecar_names_the_holder_once(self) -> None:
        import asyncio
        import contextlib
        import io
        from unittest import mock

        from pressure import sidecar

        state = self.root / "state"
        state.mkdir()
        held = sidecar._try_lock(state / "sidecar.lock")
        said = io.StringIO()

        async def run():
            waiting = asyncio.create_task(sidecar._single_instance(state))
            await asyncio.sleep(0.5)
            self.assertFalse(waiting.done())
            os.close(held)
            os.close(await asyncio.wait_for(waiting, 2))

        with mock.patch.object(sidecar, "LOCK_QUIET_SECONDS", 0.1), \
                mock.patch.object(sidecar, "LOCK_RETRY_SECONDS", 0.05), contextlib.redirect_stderr(said):
            asyncio.run(run())
        self.assertEqual(said.getvalue(), f"waiting for sidecar {os.getpid()} to exit\n")

    def test_self_check_and_demo_refuse_directories_in_use(self) -> None:
        from pressure import sidecar

        state = self.root / "state"
        state.mkdir()
        held = sidecar._try_lock(state / "sidecar.lock")
        try:
            for flag in ("--self-check", "--demo"):
                with self.subTest(flag=flag), self.assertRaises(SystemExit) as refused:
                    sidecar.main([flag, "--data", str(self.root / "data"), "--state", str(state)])
                self.assertEqual(str(refused.exception), sidecar.ALREADY_RUNNING)
        finally:
            os.close(held)
        self.assertFalse((self.root / "data" / "pressure.sqlite").exists())


class DrainTests(unittest.TestCase):
    def test_burst_is_stored_and_the_clock_stays_unwritten(self) -> None:
        store, _root = _store()
        store.add_patient("North")
        address = "00:00:00:00:00:02"
        store.bind(address, 1, 1)
        standard = measurement(118, 76, (2024, 7, 1, 9, 0, 0), 60)
        vendor = measurement(140, 90, (2024, 7, 2, 9, 0, 0), 70, tail=bytes.fromhex("0100000000"))

        async def run():
            link = FakeLink(
                [
                    ("00002a35-0000-1000-8000-00805f9b34fb", standard),
                    ("11127003-b364-11e4-ab27-0800200c9a66", vendor),
                ],
                uuids=[
                    "00002a35-0000-1000-8000-00805f9b34fb",
                    "00002a2b-0000-1000-8000-00805f9b34fb",
                    "11127003-b364-11e4-ab27-0800200c9a66",
                ],
            )
            result = await drain(link, store, address, quiet_seconds=0.12, first_wait=1.0)
            return link, result

        import asyncio

        link, result = asyncio.run(run())
        self.assertEqual(result["stored"], 2)
        self.assertFalse(result["clock_set"])
        self.assertEqual(link.writes, [])
        self.assertIn("00002a35-0000-1000-8000-00805f9b34fb", link.subscribed)
        self.assertIn("11127003-b364-11e4-ab27-0800200c9a66", link.subscribed)
        self.assertNotIn("00002a2b-0000-1000-8000-00805f9b34fb", link.subscribed)
        self.assertFalse(result["cuff_released"])
        readings = store.readings_for(1)
        self.assertEqual([item["source"] for item in readings], ["standard", "vendor"])
        self.assertEqual(readings[1]["tail"], "0100000000")

    def test_drain_stays_quiet_after_subscribing(self) -> None:
        from pressure.blp import AND_VENDOR_INDICATE, AND_VENDOR_NOTIFY, AND_VENDOR_READ, BP_FEATURE, BP_MEASUREMENT

        store, _root = _store()
        record = measurement(118, 76, (2024, 7, 1, 9, 0, 0), 60)

        async def run():
            link = FakeLink(
                [(BP_MEASUREMENT, record)],
                uuids=[BP_MEASUREMENT, BP_FEATURE, AND_VENDOR_INDICATE, AND_VENDOR_NOTIFY, AND_VENDOR_READ],
            )
            result = await drain(link, store, "00:00:00:00:00:04", quiet_seconds=0.12, first_wait=0.4)
            return link, result

        import asyncio

        link, result = asyncio.run(run())
        self.assertEqual(result["stored"], 1)
        self.assertEqual(link.reads, [])
        self.assertEqual(link.writes, [])
        self.assertEqual(sorted(link.subscribed), sorted([BP_MEASUREMENT, AND_VENDOR_INDICATE]))

    def test_device_reads_wait_for_the_backlog_and_repeat_only_the_battery(self) -> None:
        from pressure.blp import BATTERY, BP_MEASUREMENT

        store, _root = _store()
        address = "00:00:00:00:00:06"
        records = [(BP_MEASUREMENT, measurement(118, 76, (2024, 7, day, 9, 0, 0), 60)) for day in (1, 2, 3)]

        async def run():
            link = FakeLink(
                list(records),
                uuids=[BP_MEASUREMENT],
                responses={
                    "00002a24-0000-1000-8000-00805f9b34fb": b"UA-810BLE",
                    "00002a26-0000-1000-8000-00805f9b34fb": b"PUA0810_1.01",
                },
            )
            result = await drain(link, store, address, quiet_seconds=0.6, first_wait=0.4, tail_after=0.2)
            return link, result

        import asyncio

        link, result = asyncio.run(run())
        self.assertEqual(result["stored"], 3)
        self.assertEqual(link.reads[0], BATTERY)
        self.assertIn("00002a24-0000-1000-8000-00805f9b34fb", link.reads)
        self.assertTrue(store.device_known(address))
        store.update_device("00:00:00:00:00:09", model="UA-810BLE", firmware="PUA0810_1.01")
        self.assertFalse(store.device_known("00:00:00:00:00:09"))
        link, _result = asyncio.run(run())
        self.assertEqual(link.reads, [BATTERY, "00002a2b-0000-1000-8000-00805f9b34fb"])

    def test_device_reads_never_land_between_records(self) -> None:
        from pressure.blp import BP_MEASUREMENT

        store, _root = _store()
        records = [(BP_MEASUREMENT, measurement(118, 76, (2024, 7, day, 9, 0, 0), 60)) for day in (1, 2, 3)]

        async def run():
            link = FakeLink(list(records), uuids=[BP_MEASUREMENT], spacing=0.3)
            await drain(link, store, "00:00:00:00:00:07", quiet_seconds=1.0, first_wait=0.4, tail_after=0.6)
            return link

        import asyncio

        link = asyncio.run(run())
        self.assertEqual(link.events[:3], ["record", "record", "record"])
        self.assertIn("read", link.events)

    def test_a_failed_clock_read_still_reads_the_device(self) -> None:
        from pressure.blp import BP_MEASUREMENT, CURRENT_TIME

        class ClockFails(FakeLink):
            async def read(self, uuid: str) -> bytes:
                if uuid.lower() == CURRENT_TIME:
                    raise RuntimeError("clock")
                return await super().read(uuid)

        store, _root = _store()
        record = measurement(118, 76, (2024, 7, 1, 9, 0, 0), 60)

        async def run():
            link = ClockFails([(BP_MEASUREMENT, record)], uuids=[BP_MEASUREMENT])
            await drain(link, store, "00:00:00:00:00:0a", quiet_seconds=0.6, first_wait=0.4, tail_after=0.2)
            return link

        import asyncio

        link = asyncio.run(run())
        for uuid in ("00002a24", "00002a26", "00002a49"):
            self.assertTrue(any(read.startswith(uuid) for read in link.reads), uuid)

    def test_clock_read_decides_the_check_and_writes_nothing(self) -> None:
        from datetime import datetime, timedelta

        from pressure.blp import BP_MEASUREMENT, CURRENT_TIME
        from pressure.radio import clock_payload

        record = measurement(118, 76, (2024, 7, 1, 9, 0, 0), 60)
        for offset, expected in ((timedelta(0), "1"), (timedelta(hours=1), "0"), (timedelta(hours=-1), "0")):
            store, _root = _store()

            async def run():
                link = FakeLink(
                    [(BP_MEASUREMENT, record)],
                    uuids=[BP_MEASUREMENT],
                    responses={CURRENT_TIME: clock_payload(datetime.now().astimezone() + offset)},
                )
                await drain(link, store, "00:00:00:00:00:08", quiet_seconds=0.6, first_wait=0.4, tail_after=0.2)
                return link

            import asyncio

            link = asyncio.run(run())
            self.assertEqual(store.setting("clock_checked"), expected)
            self.assertEqual(store.summary(None, "aha")["clock_skew_minutes"], None if expected == "1" else 60)
            self.assertEqual(link.writes, [])


    def test_unparsed_vendor_keeps_the_bytes_and_intermediate_is_not_a_row(self) -> None:
        from pressure.blp import AND_VENDOR_INDICATE, BP_INTERMEDIATE

        store, _root = _store()
        raw = bytes.fromhex("1e0100")

        async def run():
            link = FakeLink(
                [
                    (AND_VENDOR_INDICATE, raw),
                    (BP_INTERMEDIATE, bytes.fromhex("00")),
                ],
                uuids=[AND_VENDOR_INDICATE, BP_INTERMEDIATE],
            )
            return await drain(link, store, "00:00:00:00:00:05", quiet_seconds=0.12, first_wait=0.4)

        import asyncio

        result = asyncio.run(run())
        self.assertEqual(result["stored"], 0)
        self.assertEqual(store.count_readings(), 0)
        revealed = store.telemetry_public(True)
        hidden = store.telemetry_public(False)
        unparsed = [item for item in revealed if item["kind"] == "unparsed"]
        self.assertEqual(unparsed[0]["body"]["raw"], raw.hex())
        self.assertTrue(all("raw" not in item["body"] for item in hidden))


class ClockSetTests(unittest.TestCase):
    """The cuff keeps its own clock and stamps each reading with it; it does not follow daylight saving."""

    def drain_with_clock(self, offset, link_class=FakeLink, known=True):
        import asyncio
        from datetime import datetime

        from pressure.blp import BP_MEASUREMENT, CURRENT_TIME
        from pressure.radio import clock_payload

        store, _root = _store()
        address = "00:00:00:00:00:0b"
        if known:
            store.update_device(address, model="UA-810BLE", firmware="PUA0810_1.01", features=47)
        records = [(BP_MEASUREMENT, measurement(118, 76, (2024, 7, day, 9, 0, 0), 60)) for day in (1, 2)]
        sent: list[bytes] = []

        def now_payload() -> bytes:
            sent.append(clock_payload(datetime.now().astimezone()))
            return sent[-1]

        async def run():
            link = link_class(
                records,
                uuids=[BP_MEASUREMENT],
                responses={CURRENT_TIME: clock_payload(datetime.now().astimezone() + offset)},
            )
            result = await drain(link, store, address, quiet_seconds=0.6, first_wait=0.4, tail_after=0.2,
                                 clock_source=now_payload)
            return link, result

        link, result = asyncio.run(run())
        return store, link, result, sent

    def test_an_hour_off_is_set_after_the_records_and_read_back(self) -> None:
        from datetime import timedelta

        from pressure.blp import CURRENT_TIME

        store, link, result, sent = self.drain_with_clock(timedelta(hours=1))
        self.assertTrue(result["clock_set"])
        self.assertEqual(link.writes, [(CURRENT_TIME, sent[0])])
        self.assertEqual(link.events, ["record", "record", "read", "read", "write", "read"])
        self.assertEqual(result["stored"], 2)
        self.assertEqual(store.setting("clock_checked"), "1")
        self.assertIsNone(store.summary(None, "aha")["clock_skew_minutes"])

    def test_readings_stamped_by_an_off_clock_leave_the_time_of_day_views(self) -> None:
        """Setting the clock reopens the morning and evening comparison; the readings the wrong clock
        stamped in that same sync must not enter it."""
        from datetime import timedelta

        from pressure.trends import period_contrast

        for offset, source in ((timedelta(hours=1), "cuff-off"), (timedelta(0), "cuff")):
            with self.subTest(offset=offset):
                store, _link, _result, _sent = self.drain_with_clock(offset)
                readings = store.readings_for(None)
                self.assertEqual({item["time_source"] for item in readings}, {source})
                shown = store.summary(None, "aha")
                self.assertEqual(shown["n"], 2)
                self.assertEqual(sum(bucket["n"] for bucket in shown["hours"]), 0 if source == "cuff-off" else 2)
                self.assertEqual(period_contrast(readings, "aha")["morning_n"], 0 if source == "cuff-off" else 2)

    ADDRESS = "00:00:00:00:00:0e"

    def sync(self, store, *stamps, clock=None, **link_options) -> list[str]:
        """One sync of readings with these stamps from a cuff whose clock is `clock` off this computer's, or cannot
        be read when None. Returns every stored reading's time source, oldest row first."""
        import asyncio
        from datetime import datetime

        from pressure.blp import BP_MEASUREMENT, CURRENT_TIME
        from pressure.radio import clock_payload

        records = [(BP_MEASUREMENT, measurement(118, 76, stamp.timetuple()[:6], 60)) for stamp in stamps]
        if isinstance(clock, bytes):
            link_options["responses"] = {CURRENT_TIME: clock}
        elif clock is not None:
            link_options["responses"] = {CURRENT_TIME: clock_payload(datetime.now().astimezone() + clock)}
        else:
            link_options["fail_reads"] = True
        link = FakeLink(records, uuids=[BP_MEASUREMENT], **link_options)
        asyncio.run(drain(link, store, self.ADDRESS, quiet_seconds=0.3, first_wait=0.3, tail_after=0.1))
        return [row["time_source"] for row in store._db.execute("SELECT time_source FROM reading ORDER BY id")]

    def test_a_sync_that_could_not_read_the_clock_is_settled_by_the_next(self) -> None:
        from datetime import datetime, timedelta

        day, hour, none = timedelta(days=1), timedelta(hours=1), timedelta(0)
        now = datetime.now()
        # A cuff trusted before the beacon was kept has none on record.
        for beacon in ("transfer", "generic", ""):
            for clock, settled in ((hour, "cuff-off"), (none, "cuff")):
                with self.subTest(beacon=beacon, clock=clock):
                    store, _root = _store()
                    store.trust(self.ADDRESS, "Synthetic", beacon)
                    self.assertEqual(self.sync(store, now - 3 * day), ["cuff-unchecked"])
                    shown = store.summary(None, "aha")
                    self.assertEqual((sum(bucket["n"] for bucket in shown["hours"]), shown["clock_waiting"]), (0, 1))
                    other = parse_measurement(measurement(118, 76, (2024, 8, 1, 9, 0, 0), 60))
                    store.add_reading("00:00:00:00:00:0f", {**other, "raw": "other"}, "standard")
                    # Another monitor's reading keeps waiting for its own clock.
                    self.assertEqual(self.sync(store, now - 2 * day, clock=clock), [settled, "cuff-unchecked", settled])

    def test_a_monitor_without_a_clock_has_its_stamps_taken_as_they_are(self) -> None:
        from datetime import datetime, timedelta

        store, _root = _store()
        store.trust(self.ADDRESS, "Synthetic", "generic")
        self.assertEqual(self.sync(store, datetime.now() - timedelta(days=3), clockless=True), ["cuff"])

    def test_a_stamp_from_before_the_clock_was_corrected_elsewhere_is_not_taken_as_right(self) -> None:
        """The cuff's own menu, another device or a daylight-saving change can correct the clock between syncs."""
        from datetime import datetime, timedelta

        hour, none = timedelta(hours=1), timedelta(0)
        for wrong in (-hour, hour, bytes(10)):
            with self.subTest(wrong=wrong):
                store, _root = _store()
                store.trust(self.ADDRESS, "Synthetic", "transfer")
                now = datetime.now()
                off = wrong if isinstance(wrong, timedelta) else -hour
                self.assertEqual(self.sync(store, now + off, clock=wrong), ["cuff-off"])
                # Taken before the correction and after it, and first delivered now that the clock is right.
                late = now + off + timedelta(seconds=1)
                self.assertEqual(self.sync(store, late, now, clock=none), ["cuff-off", "cuff-off", "cuff"])
                # Later right reads do not move the moment it was corrected.
                since = store._clock_right_since(self.ADDRESS)
                self.assertEqual(self.sync(store, now + timedelta(seconds=2), clock=none)[-1], "cuff")
                self.assertEqual(store._clock_right_since(self.ADDRESS), since)

    def test_a_stamp_that_is_no_date_or_is_later_than_its_arrival_is_off(self) -> None:
        from pressure.store import _stamp_fits

        self.assertFalse(_stamp_fits("2024-13-01T09:00:00", "", "2024-12-01T09:00:00+00:00"))
        self.assertFalse(_stamp_fits("2024-12-03T09:00:00", "", "2024-12-01T09:00:00+00:00"))
        self.assertTrue(_stamp_fits("2024-11-01T09:00:00", "", "2024-12-01T09:00:00+00:00"))

    def test_an_update_starts_each_monitor_from_its_own_clock_reads(self) -> None:
        from datetime import datetime

        from pressure.store import CLOCK_WRONG, Store, _local

        right, wrong, unknown = ("clock-read", {"matched": True}), ("clock-read", {"matched": False}), ("clock-unknown", {})
        corrected = "2026-11-02T13:00:00+00:00"
        cases = {
            "never read": ([], ""),
            "always right": ([right, right], ""),
            "last wrong": ([right, wrong], CLOCK_WRONG),
            "last unknown": ([right, unknown], CLOCK_WRONG),
            "corrected": ([wrong, (*right, corrected), right], _local(corrected).isoformat()),
        }
        store, _root = _store()
        # The whole computer's last answer was wrong; it must not reach a monitor that never gave one.
        store.put_setting("clock_checked", "0")
        for number, (reads, _since) in enumerate(cases.values()):
            store.trust(f"00:00:00:00:01:{number:02x}", "Synthetic", "generic")
            for kind, body, *at in reads:
                store.add_telemetry(f"00:00:00:00:01:{number:02x}", kind, body)
                if at:
                    store._db.execute("UPDATE telemetry SET at = ? WHERE id = last_insert_rowid()", at)
                    store._db.commit()
        store._db.execute("ALTER TABLE device DROP COLUMN clock_right_since")
        store.close()
        updated = Store(store.data_dir, store.state_dir)
        for number, (name, (_reads, since)) in enumerate(cases.items()):
            with self.subTest(name):
                self.assertEqual(updated._clock_right_since(f"00:00:00:00:01:{number:02x}"), since)
        # The monitor without a clock has its next reading taken as it is.
        updated.trust(self.ADDRESS, "Synthetic", "generic")
        self.assertEqual(self.sync(updated, datetime.now(), clockless=True), ["cuff"])

    def test_no_reading_is_right_while_the_clock_was_last_found_wrong(self) -> None:
        from pressure.store import CLOCK_WRONG, _stamp_fits

        self.assertFalse(_stamp_fits("2024-12-01T09:00:00", CLOCK_WRONG, "2024-12-02T09:00:00+00:00"))

    def test_the_clock_read_keeps_why_the_clock_was_changed(self) -> None:
        from datetime import datetime

        from pressure.collector import _check_clock
        from pressure.radio import clock_payload

        store, _root = _store()
        payload = clock_payload(datetime.now().astimezone())
        self.assertTrue(_check_clock(payload, store, self.ADDRESS))
        self.assertTrue(_check_clock(payload[:7], store, self.ADDRESS))
        bodies = [event["body"] for event in store.telemetry_public(True) if event["kind"] == "clock-read"]
        self.assertEqual([body.get("adjust_reason") for body in bodies], [None, payload[9]])

    def test_the_link_knows_which_characteristics_the_monitor_offers(self) -> None:
        import types

        from pressure.blp import BATTERY, CURRENT_TIME
        from pressure.radio import _BleakLink

        characteristic = types.SimpleNamespace(uuid=CURRENT_TIME.upper(), properties=["read"])
        service = types.SimpleNamespace(characteristics=[characteristic])
        link = _BleakLink(types.SimpleNamespace(services=[service]))
        self.assertTrue(link.offers(CURRENT_TIME))
        self.assertFalse(link.offers(BATTERY))

    def test_a_record_after_the_tail_began_is_marked_too(self) -> None:
        import asyncio
        from datetime import datetime, timedelta

        from pressure.blp import BP_MEASUREMENT, CURRENT_TIME
        from pressure.radio import clock_payload

        store, _root = _store()
        records = [(BP_MEASUREMENT, measurement(118, 76, (2024, 7, day, 9, 0, 0), 60)) for day in (1, 2)]

        async def run():
            link = FakeLink(records, uuids=[BP_MEASUREMENT], spacing=0.35,
                            responses={CURRENT_TIME: clock_payload(datetime.now().astimezone() + timedelta(hours=1))})
            await drain(link, store, "00:00:00:00:00:0d", quiet_seconds=0.6, first_wait=0.4, tail_after=0.2,
                        clock_source=lambda: clock_payload(datetime.now().astimezone()))
            return link

        link = asyncio.run(run())
        self.assertLess(link.events.index("write"), len(link.events) - 1 - link.events[::-1].index("record"))
        self.assertEqual([item["time_source"] for item in store.readings_for(None)], ["cuff-off", "cuff-off"])

    def test_an_unknown_clock_is_set_and_a_short_read_is_not(self) -> None:
        import asyncio

        from pressure.blp import BP_MEASUREMENT, CURRENT_TIME

        record = measurement(118, 76, (2024, 7, 1, 9, 0, 0), 60)
        payload = bytes(10)
        for value, expect_write in ((bytes(10), True), (bytes([0, 0, 1, 1, 0, 0, 0, 1, 0, 1]), True), (b"\x00\x00", False)):
            with self.subTest(value=value.hex()):
                store, _root = _store()

                async def run():
                    link = FakeLink([(BP_MEASUREMENT, record)], uuids=[BP_MEASUREMENT], responses={CURRENT_TIME: value})
                    await drain(link, store, "00:00:00:00:00:0c", quiet_seconds=0.6, first_wait=0.4, tail_after=0.2,
                                clock_source=lambda: payload)
                    return link

                link = asyncio.run(run())
                self.assertEqual(bool(link.writes), expect_write)
                kinds = [event["kind"] for event in store.telemetry_public(True)]
                self.assertEqual("clock-unknown" in kinds, expect_write)
                self.assertEqual(store.summary(None, "aha")["clock_unset"], expect_write)

    def test_a_matching_clock_is_left_alone(self) -> None:
        from datetime import timedelta

        for offset in (timedelta(0), timedelta(seconds=90), timedelta(seconds=-90)):
            with self.subTest(offset=offset):
                _store_, link, result, _sent = self.drain_with_clock(offset)
                self.assertEqual(link.writes, [])
                self.assertFalse(result["clock_set"])

    def test_the_clock_goes_before_the_identity_reads(self) -> None:
        from datetime import timedelta

        from pressure.blp import BATTERY, CURRENT_TIME

        _store_, link, result, _sent = self.drain_with_clock(timedelta(minutes=-5), known=False)
        self.assertTrue(result["clock_set"])
        self.assertEqual(link.reads[:3], [BATTERY, CURRENT_TIME, CURRENT_TIME])
        self.assertEqual(link.events.index("write"), 4)
        self.assertIn("00002a24-0000-1000-8000-00805f9b34fb", link.reads[3:])

    def test_a_refused_or_ignored_write_is_reported_and_the_drain_goes_on(self) -> None:
        from datetime import timedelta

        class Refuses(FakeLink):
            async def write(self, uuid: str, payload: bytes) -> None:
                raise RuntimeError("write not permitted")

        class Ignores(FakeLink):
            async def write(self, uuid: str, payload: bytes) -> None:
                self.writes.append((uuid.lower(), payload))

        class ReadbackFails(FakeLink):
            async def read(self, uuid: str) -> bytes:
                if self.writes and uuid.lower().startswith("00002a2b"):
                    raise RuntimeError("link dropped after the write")
                return await super().read(uuid)

        cases = ((Refuses, "clock-write-failed"), (Ignores, "clock-write"), (ReadbackFails, "clock-readback-failed"))
        for link_class, telemetry in cases:
            with self.subTest(link=link_class.__name__):
                store, link, result, _sent = self.drain_with_clock(timedelta(hours=1), link_class, known=False)
                self.assertFalse(result["clock_set"])
                self.assertEqual(result["stored"], 2)
                self.assertEqual(store.setting("clock_checked"), "0")
                self.assertEqual(store.summary(None, "aha")["clock_skew_minutes"], 60)
                self.assertIn("00002a24-0000-1000-8000-00805f9b34fb", link.reads)
                kinds = [event["kind"] for event in store.telemetry_public(True)]
                self.assertIn(telemetry, kinds)


class ComputerClockTests(unittest.TestCase):
    """An unsynchronized computer must never overwrite a correct cuff."""

    def ask(self, value=True, hang=False, missing=False) -> bool:
        import asyncio
        import enum
        import sys
        import types
        from unittest import mock

        from pressure import radio

        class MessageType(enum.Enum):
            METHOD_RETURN = 2
            ERROR = 3

        class Message:
            def __init__(self, **fields) -> None:
                self.fields = fields

        class Bus:
            def __init__(self, bus_type=None) -> None:
                self.bus_type = bus_type

            async def connect(self):
                return self

            async def call(self, message):
                if hang:
                    await asyncio.sleep(30)
                assert message.fields["member"] == "GetAll"
                variant = types.SimpleNamespace(value=value)
                return types.SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN, body=[{"NTPSynchronized": variant}]
                )

            def disconnect(self) -> None:
                return None

        package = types.ModuleType("dbus_fast")
        package.BusType = types.SimpleNamespace(SYSTEM="system")
        package.Message = Message
        package.MessageType = MessageType
        aio = types.ModuleType("dbus_fast.aio")
        aio.MessageBus = Bus
        modules = {"dbus_fast": None, "dbus_fast.aio": None} if missing else {"dbus_fast": package, "dbus_fast.aio": aio}
        with mock.patch.dict(sys.modules, modules), mock.patch.object(radio, "NTP_CHECK_SECONDS", 0.2):
            return asyncio.run(radio.computer_clock_synced())

    def test_only_a_synchronized_clock_counts(self) -> None:
        self.assertTrue(self.ask(True))
        self.assertFalse(self.ask(False))
        self.assertFalse(self.ask(hang=True))
        self.assertFalse(self.ask(missing=True))


class ReviewTests(unittest.TestCase):
    def test_a_replaced_sighting_cannot_be_trusted(self) -> None:
        store, _root = _store()
        store.remember_pending("old", "00:11:22:33:44:01", "First", "transfer")
        store.remember_pending("new", "00:11:22:33:44:02", "Second", "transfer")
        stale = handle(store, {"op": "trust", "token": "old"})
        self.assertFalse(stale["ok"])
        fresh = handle(store, {"op": "trust", "token": "new"})
        self.assertTrue(fresh["ok"])
        self.assertEqual(fresh["tail"], "4402")
        self.assertFalse(store.is_trusted("00:11:22:33:44:01"))

    def test_a_repeated_sighting_keeps_its_token_and_a_changed_one_does_not(self) -> None:
        store, _root = _store()
        store.remember_pending("first", "00:11:22:33:44:03", "Cuff", "transfer")
        store.remember_pending("second", "00:11:22:33:44:03", "Cuff", "transfer")
        self.assertEqual(store.pending_public()["token"], "first")
        store.remember_pending("third", "00:11:22:33:44:03", "Cuff renamed", "transfer")
        self.assertEqual(store.pending_public()["token"], "third")

    def test_a_generic_advert_needs_its_own_confirm(self) -> None:
        store, _root = _store()
        store.remember_pending("tok", "00:11:22:33:44:66", "Other", "generic")
        refused = handle(store, {"op": "trust", "token": "tok"})
        self.assertFalse(refused["ok"])
        self.assertFalse(store.is_trusted("00:11:22:33:44:66"))
        accepted = handle(store, {"op": "trust", "token": "tok", "confirm_generic": True})
        self.assertTrue(accepted["ok"])
        self.assertEqual(accepted["beacon"], "generic")

    def test_bind_names_the_monitor_and_the_bar_ignores_who_is_on_screen(self) -> None:
        store, root = _store()
        first = store.add_patient("North")
        second = store.add_patient("South")
        address = "aa:bb:cc:dd:ee:21"
        other = "aa:bb:cc:dd:ee:22"
        store.trust(address, "Synthetic")
        store.trust(other, "Other")
        unnamed = handle(store, {"op": "bind", "user_byte": 1, "patient": first})
        self.assertFalse(unnamed["ok"])
        mild = measurement(118, 76, (2024, 7, 1, 9, 0, 0), 60, user=1)
        severe = measurement(182, 100, (2024, 7, 2, 9, 0, 0), 90, user=2)
        for payload in (mild, severe):
            parsed = parse_measurement(payload)
            assert parsed is not None
            parsed["raw"] = payload.hex()
            store.add_reading(address, parsed, "standard")
        moved = handle(store, {"op": "bind", "tail": "ee21", "user_byte": 2, "patient": second})
        self.assertTrue(moved["ok"])
        self.assertEqual(store.readings_for(second)[0]["systolic"], 182)
        handle(store, {"op": "bind", "tail": "ee21", "user_byte": 1, "patient": first})
        self.assertEqual(store.count_unassigned(), 0)
        store.put_setting("active_patient", str(first))
        store.write_status(state="idle")
        looking_at_first = json.loads((root / "state" / "status.json").read_text(encoding="utf-8"))["concern"]
        store.put_setting("active_patient", str(second))
        store.write_status(state="idle")
        looking_at_second = json.loads((root / "state" / "status.json").read_text(encoding="utf-8"))["concern"]
        self.assertEqual(looking_at_first, "severe")
        self.assertEqual(looking_at_second, "severe")


class QuietScanTests(unittest.TestCase):
    """The November 18 review: the launcher's Python check, one path rule, one "seen" write per sighting,
    the failure type on a connect, and the exit code that tells Service.qml a scan was lost."""

    WINDOW = {105: bytes.fromhex("020501640080"), 76: bytes.fromhex("001122334455a1030001c3")}

    def fake_venv(self, root: Path, script: str) -> Path:
        """A data directory whose venv python is a shell script standing in for an old or broken Python."""
        python = root / "data" / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/bash\n" + script, encoding="utf-8")
        python.chmod(0o755)
        return root / "data"

    def launch(self, data: Path, state: Path) -> subprocess.CompletedProcess:
        run = Path(__file__).resolve().parent.parent / "pressure" / "run"
        return subprocess.run([str(run), "--state", str(state), "--data", str(data)],
                              capture_output=True, text=True, timeout=20)

    def test_an_old_python_is_reported_in_the_status_and_not_started(self) -> None:
        root = Path(tempfile.mkdtemp())
        data = self.fake_venv(root, 'case "$2" in *print*) echo 3.10 ;; *) exit 1 ;; esac\n')
        result = self.launch(data, root / "state")
        self.assertEqual(result.returncode, 4)
        self.assertNotIn("ready", result.stdout)
        status = json.loads((root / "state" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(set(status), set(STATUS_KEYS))
        self.assertEqual(status["state"], "setup")
        self.assertIn("python 3.10 is too old", status["error"])
        self.assertEqual(oct((root / "state" / "status.json").stat().st_mode & 0o777), "0o600")

    def test_a_python_that_will_not_run_is_named_as_missing(self) -> None:
        root = Path(tempfile.mkdtemp())
        data = self.fake_venv(root, "exit 127\n")
        result = self.launch(data, root / "state")
        self.assertEqual(result.returncode, 4)
        status = json.loads((root / "state" / "status.json").read_text(encoding="utf-8"))
        self.assertIn("python3 was not found", status["error"])

    def test_the_venv_is_looked_for_under_the_data_directory_passed(self) -> None:
        root = Path(tempfile.mkdtemp())
        data = self.fake_venv(root, 'case "$2" in *print*) echo 3.10 ;; *) exit 1 ;; esac\n')
        # XDG_DATA_HOME points elsewhere; the venv under --data is the one used, so the old one is caught.
        env = dict(os.environ, XDG_DATA_HOME=str(root / "elsewhere"))
        run = Path(__file__).resolve().parent.parent / "pressure" / "run"
        result = subprocess.run([str(run), "--state", str(root / "state"), "--data", str(data)],
                                capture_output=True, text=True, timeout=20, env=env)
        self.assertEqual(result.returncode, 4)

    def test_xdg_directories_are_honoured_and_relative_ones_ignored(self) -> None:
        import argparse
        from unittest import mock

        from pressure import sidecar

        empty = argparse.Namespace(data=None, state=None)
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/srv/d", "XDG_STATE_HOME": "/srv/s"}):
            self.assertEqual(sidecar._dirs(empty), (Path("/srv/d/jmcanana.blood-pressure"), Path("/srv/s/jmcanana.blood-pressure")))
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "relative", "XDG_STATE_HOME": ""}):
            data, state = sidecar._dirs(empty)
        self.assertEqual(data, Path.home() / ".local/share/jmcanana.blood-pressure")
        self.assertEqual(state, Path.home() / ".local/state/jmcanana.blood-pressure")
        root = Path(__file__).resolve().parent.parent
        for name in ("Service.qml", "Panel.qml", "BarWidget.qml"):
            text = (root / name).read_text(encoding="utf-8")
            self.assertIn('"XDG_STATE_HOME"', text, name)
            self.assertNotIn('home + "/.local/state/jmcanana', text, name)

    def test_a_repeating_untrusted_advert_writes_the_status_once(self) -> None:
        writes: list[str] = []

        def twenty_adverts(callback, store) -> None:
            original = store.write_status

            def counted(**fields) -> None:
                writes.append(str(fields.get("state")))
                original(**fields)

            store.write_status = counted
            device = type("Device", (), {"address": "aa:bb:cc:dd:ee:09", "name": "UA-810BLE"})()
            advert = type("Advert", (), {"manufacturer_data": self.WINDOW, "service_uuids": [], "local_name": ""})()
            for _ in range(20):
                callback(device, advert)
            store.write_status(state="scanning", beacon="none", link=False, error="")
            callback(device, advert)
            callback(device, advert)

        _result, _log, store = WatchdogTests().run_radio([WatchdogTests.UP], seconds=0.3, trigger=twenty_adverts)
        # 20 adverts give one "seen"; after another write moved the status, the next advert restores it.
        # The last "scanning" is the radio's own write once the scanner has started.
        self.assertEqual(writes, ["seen", "scanning", "seen", "scanning"])
        self.assertIsNotNone(store.pending_public())

    def test_a_failed_connect_records_the_error_type_only(self) -> None:
        def trusted_window(callback, store) -> None:
            store.trust("aa:bb:cc:dd:ee:01", "Synthetic")
            device = type("Device", (), {"address": "aa:bb:cc:dd:ee:01", "name": "UA-810BLE"})()
            advert = type("Advert", (), {"manufacturer_data": self.WINDOW, "service_uuids": [], "local_name": ""})()
            callback(device, advert)

        # The resume is refused so the trigger, which runs at every scanner start, fires once.
        _result, _log, store = WatchdogTests().run_radio(
            [WatchdogTests.UP], seconds=2.0, fail_resume=True, trigger=trusted_window
        )
        ends = [row["body"] for row in store.telemetry_public(False) if row["kind"] == "connect-end"]
        self.assertTrue(ends)
        self.assertEqual((ends[0]["outcome"], ends[0]["error"]), ("failed", "RuntimeError"))
        self.assertNotIn("le-connection-abort", json.dumps(ends))

    def test_a_lost_scan_exits_with_the_code_service_restarts_at_once(self) -> None:
        from unittest import mock

        from pressure import sidecar
        from pressure.radio import ScanLost

        async def lost(*_args) -> None:
            raise ScanLost("test")

        with mock.patch.object(sidecar, "supervise", lost), self.assertRaises(SystemExit) as caught:
            sidecar.main(["--data", tempfile.mkdtemp(), "--state", tempfile.mkdtemp()])
        self.assertEqual(caught.exception.code, sidecar.SCAN_LOST_EXIT)
        service = (Path(__file__).resolve().parent.parent / "Service.qml").read_text(encoding="utf-8")
        self.assertIn(f"readonly property int scanLostExit: {sidecar.SCAN_LOST_EXIT}\n", service)

    def test_a_lost_scan_beside_another_failure_still_exits_three(self) -> None:
        from unittest import mock

        from pressure import sidecar
        from pressure.radio import ScanLost

        async def both(*_args) -> None:
            raise ExceptionGroup("tasks", [ValueError("command"), ExceptionGroup("radio", [ScanLost("lost")])])

        async def other(*_args) -> None:
            raise ExceptionGroup("tasks", [ValueError("command")])

        with mock.patch.object(sidecar, "supervise", both), self.assertRaises(SystemExit) as caught:
            sidecar.main(["--data", tempfile.mkdtemp(), "--state", tempfile.mkdtemp()])
        self.assertEqual(caught.exception.code, sidecar.SCAN_LOST_EXIT)
        with mock.patch.object(sidecar, "supervise", other), self.assertRaises(ExceptionGroup):
            sidecar.main(["--data", tempfile.mkdtemp(), "--state", tempfile.mkdtemp()])

    def test_run_ignores_a_relative_xdg_value(self) -> None:
        home = Path(tempfile.mkdtemp())
        data = home / ".local" / "share" / "jmcanana.blood-pressure"
        python = data / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/bash\ncase "$2" in *print*) echo 3.10 ;; *) exit 1 ;; esac\n', encoding="utf-8")
        python.chmod(0o755)
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME="relative/data", XDG_STATE_HOME="relative/state")
        run = Path(__file__).resolve().parent.parent / "pressure" / "run"
        result = subprocess.run([str(run)], capture_output=True, text=True, timeout=20, env=env, cwd=str(home))
        self.assertEqual(result.returncode, 4)
        self.assertTrue((home / ".local" / "state" / "jmcanana.blood-pressure" / "status.json").exists())
        self.assertFalse((home / "relative").exists())


class FakeRegistrar:
    """Stands in for BluezRegistrar: records calls, and refuses a label on request."""

    def __init__(self, log: list[str], refuse: str = "") -> None:
        self.log = log
        self.refuse = refuse
        self.callbacks: dict[str, tuple] = {}
        self.patterns: dict[str, tuple] = {}

    async def open(self) -> None:
        self.log.append("open")

    async def register(self, label, pattern, found, released, activated):
        from pressure.shadow import MonitorRefused

        if label == self.refuse:
            raise MonitorRefused("org.bluez.Error.Failed")
        self.log.append(f"arm:{label}")
        self.callbacks[label] = (found, released)
        self.activated = activated
        self.patterns[label] = pattern
        return label

    async def unregister(self, handle) -> None:
        self.log.append(f"disarm:{handle}")

    async def close(self) -> None:
        self.log.append("close")


class ShadowTests(unittest.TestCase):
    """Phase 0 of passive scanning: listeners beside the active scan that change nothing in the sync."""

    CUFF = "aa:bb:cc:dd:ee:01"
    CUFF_PATH = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01"

    def make(self, refuse: str = ""):
        from pressure.shadow import Shadow

        store, _root = _store()
        store.trust(self.CUFF, "Synthetic")
        log: list[str] = []
        now = {"t": 1000.0}
        registrar = FakeRegistrar(log, refuse)
        return Shadow(store, registrar, clock=lambda: now["t"]), store, registrar, log, now

    def kinds(self, store) -> list[str]:
        return [row["kind"] for row in store.telemetry_public(True)]

    def test_the_patterns_sit_at_the_offsets_the_capture_gives(self) -> None:
        import asyncio

        from pressure.shadow import PATTERNS

        shadow, _store_, registrar, log, _now = self.make()
        asyncio.run(shadow.arm())
        self.assertEqual(log, ["open", "arm:company", "arm:window", "arm:tail", "arm:ibeacon"])
        self.assertEqual(registrar.patterns["company"], (0, 0xFF, b"\x69\x00"))
        # The window's payload starts 02 and the START burst's 01 (policy.py), right after the company id.
        self.assertEqual(registrar.patterns["window"], (0, 0xFF, b"\x69\x00\x02"))
        # 2 company bytes, 02 15, and a 16-byte UUID put the iBeacon's major, minor and power at 20.
        self.assertEqual(registrar.patterns["tail"], (20, 0xFF, bytes.fromhex("a1030001c3")))
        self.assertEqual(registrar.patterns["ibeacon"], (0, 0xFF, bytes.fromhex("4c000215")))
        self.assertEqual(set(PATTERNS), {"company", "window", "tail", "ibeacon"})

    def test_only_the_trusted_cuff_is_stored_and_others_are_only_counted(self) -> None:
        import asyncio

        shadow, store, registrar, _log, now = self.make()
        asyncio.run(shadow.arm())
        found, _released = registrar.callbacks["company"]
        found("company", self.CUFF_PATH)
        found("company", "/org/bluez/hci0/dev_11_22_33_44_55_66")
        found("company", "/org/bluez/hci0/dev_11_22_33_44_55_66")
        found("ibeacon", "/org/bluez/hci0/dev_11_22_33_44_55_66")
        rows = store.telemetry_public(True)
        seen = [row for row in rows if row["kind"] == "monitor-seen"]
        self.assertEqual([(row["body"]["monitor"], row["tail"]) for row in seen], [("company", "ee01")])
        self.assertNotIn("5566", json.dumps(rows))
        now["t"] += 3600
        asyncio.run(shadow.tick())
        others = [row["body"] for row in store.telemetry_public(True) if row["kind"] == "monitor-others"]
        self.assertEqual(others, [{"company": 1, "ibeacon": 1}])
        self.assertNotIn("5566", json.dumps(store.telemetry_public(True)))

    def test_a_refusal_turns_the_shadow_off_and_unregisters_what_was_armed(self) -> None:
        import asyncio

        shadow, store, _registrar, log, now = self.make(refuse="tail")
        asyncio.run(shadow.arm())
        self.assertFalse(shadow.enabled)
        self.assertIn("disarm:company", log)
        refused = [row["body"] for row in store.telemetry_public(True) if row["kind"] == "monitor-refused"]
        self.assertEqual(refused, [{"error": "MonitorRefused", "name": "org.bluez.Error.Failed"}])
        now["t"] += 1000
        asyncio.run(shadow.tick())
        self.assertEqual(log.count("arm:company"), 1)

    def test_it_rearms_only_after_a_release(self) -> None:
        import asyncio

        from pressure.shadow import REARM_SECONDS

        shadow, store, registrar, log, now = self.make()
        asyncio.run(shadow.arm())
        now["t"] += REARM_SECONDS * 5
        asyncio.run(shadow.tick())
        self.assertEqual(log.count("arm:company"), 1)
        _found, released = registrar.callbacks["tail"]
        released("tail")
        self.assertIn("monitor-released", self.kinds(store))
        asyncio.run(shadow.tick())
        self.assertEqual(log.count("arm:tail"), 2)
        # The released monitor is unregistered before it is registered again (BlueZ: AlreadyExists).
        self.assertLess(log.index("disarm:tail"), len(log) - 1 - log[::-1].index("arm:tail"))
        self.assertEqual(set(shadow.handles), {"company", "window", "tail", "ibeacon"})
        self.assertEqual(shadow.released_labels, set())

    def test_every_advert_is_counted_and_one_row_is_stored_per_episode(self) -> None:
        import asyncio

        from pressure.shadow import EPISODE_SECONDS

        shadow, store, registrar, _log, now = self.make()
        asyncio.run(shadow.arm())
        found, _released = registrar.callbacks["company"]
        for _ in range(40):
            found("company", self.CUFF_PATH)
        now["t"] += EPISODE_SECONDS - 1
        found("company", self.CUFF_PATH)
        seen = [row for row in store.telemetry_public(True) if row["kind"] == "monitor-seen"]
        self.assertEqual(len(seen), 1)
        now["t"] += 1
        found("company", self.CUFF_PATH)
        seen = [row for row in store.telemetry_public(True) if row["kind"] == "monitor-seen"]
        self.assertEqual(len(seen), 2)
        asyncio.run(shadow.disarm())
        reports = [row["body"] for row in store.telemetry_public(True) if row["kind"] == "monitor-reports"]
        self.assertEqual(reports, [{"monitor": "company", "reports": 42}])
        asyncio.run(shadow.disarm())
        self.assertEqual(len([row for row in store.telemetry_public(True) if row["kind"] == "monitor-reports"]), 1)

    def test_activate_is_the_positive_control(self) -> None:
        import asyncio

        shadow, store, registrar, _log, _now = self.make()
        asyncio.run(shadow.arm())
        registrar.activated("company")
        registrar.activated("window")
        active = [row["body"]["monitor"] for row in store.telemetry_public(True) if row["kind"] == "monitor-active"]
        self.assertEqual(sorted(active), ["company", "window"])

    def test_a_trial_ends_by_itself_after_thirty_minutes(self) -> None:
        import asyncio

        from pressure.shadow import TRIAL_SECONDS

        shadow, store, _registrar, log, now = self.make()
        asyncio.run(shadow.arm())
        now["t"] += TRIAL_SECONDS - 1
        asyncio.run(shadow.tick())
        self.assertTrue(shadow.handles)
        now["t"] += 1
        asyncio.run(shadow.tick())
        self.assertEqual(shadow.handles, {})
        self.assertFalse(shadow.enabled)
        self.assertIn("shadow-ended", self.kinds(store))
        self.assertIn("disarm:ibeacon", log)
        asyncio.run(shadow.arm())
        self.assertEqual(log.count("arm:company"), 1)
        # One trial per "shadow" written: the next sidecar (after a lost scan, say) runs active.
        from pressure.shadow import scan_mode

        self.assertEqual(scan_mode(store.state_dir), "active")
        self.assertEqual(oct((store.state_dir / "scan-mode").stat().st_mode & 0o777), "0o600")

    def test_an_arm_after_the_box_closed_ends_the_trial_instead(self) -> None:
        import asyncio

        from pressure.shadow import TRIAL_SECONDS

        shadow, store, _registrar, log, now = self.make()
        asyncio.run(shadow.arm())
        asyncio.run(shadow.disarm())
        now["t"] += TRIAL_SECONDS
        asyncio.run(shadow.arm())
        self.assertEqual(log.count("arm:company"), 1)
        self.assertFalse(shadow.enabled)
        self.assertIn("shadow-ended", self.kinds(store))

    def test_the_apple_shape_is_noted_once_per_run(self) -> None:
        shadow, store, _registrar, _log, _now = self.make()
        shadow.note_apple_shape(self.CUFF, bytes(23))
        shadow.note_apple_shape(self.CUFF, bytes(23))
        shapes = [row["body"] for row in store.telemetry_public(True) if row["kind"] == "apple-shape"]
        self.assertEqual(shapes, [{"length": 23}])

    def test_the_mode_file_chooses_and_defaults_to_active(self) -> None:
        from pressure.shadow import scan_mode

        state = Path(tempfile.mkdtemp())
        self.assertEqual(scan_mode(state), "active")
        for written, expected in (("shadow\n", "shadow"), ("active", "active"), ("passive", "passive"), ("quiet", "active"), ("", "active")):
            (state / "scan-mode").write_text(written, encoding="utf-8")
            self.assertEqual(scan_mode(state), expected, written)

    def test_the_listeners_step_aside_for_every_connect(self) -> None:
        from pressure.shadow import Shadow

        address = ShadowTests.CUFF
        window = QuietScanTests.WINDOW

        def trusted_window(callback, store) -> None:
            store.trust(address, "Synthetic")
            device = type("Device", (), {"address": address, "name": "UA-810BLE"})()
            advert = type("Advert", (), {"manufacturer_data": window, "service_uuids": [], "local_name": ""})()
            callback(device, advert)

        result, log, store = WatchdogTests().run_radio(
            [WatchdogTests.UP], seconds=2.0, fail_resume=True, trigger=trusted_window,
            shadow=lambda store, log: Shadow(store, FakeRegistrar(log)),
        )
        self.assertEqual(result, "lost")
        # The scanner starts (the trigger finds the window), the listeners arm, then for the connect the scanner
        # stops and every listener is unregistered before the client is made.
        first_stop = log.index("stop")
        connect = log.index("client:hci0")
        self.assertLess(log.index("arm:ibeacon"), first_stop)
        self.assertEqual(log[first_stop + 1:connect], ["disarm:company", "disarm:window", "disarm:tail", "disarm:ibeacon"])
        kinds = [row["kind"] for row in store.telemetry_public(False)]
        self.assertIn("connect-end", kinds)
        self.assertIn("apple-shape", kinds)

    def test_the_sidecar_runs_the_shadow_only_when_the_mode_file_says_shadow(self) -> None:
        import asyncio
        import types
        from unittest import mock

        import pressure.radio as radio
        from pressure import sidecar

        seen: list = []

        async def loop(store, live, mode="active") -> None:
            seen.append(mode)

        for written, expected in (("", "active"), ("active", "active"), ("shadow", "shadow")):
            store, root = _store()
            if written:
                (store.state_dir / "scan-mode").write_text(written, encoding="utf-8")
            with mock.patch.dict("sys.modules", {"bleak": types.ModuleType("bleak")}), \
                    mock.patch.object(radio, "radio_loop", loop):
                asyncio.run(sidecar._radio(store, {}))
            self.assertEqual(seen[-1], expected, written)
            self.assertEqual(store.scan_mode, expected)
            modes = [row["body"]["mode"] for row in store.telemetry_public(False) if row["kind"] == "scan-mode"]
            self.assertEqual(modes, [expected])


if __name__ == "__main__":
    unittest.main()
