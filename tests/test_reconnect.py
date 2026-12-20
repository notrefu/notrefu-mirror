"""Reconnexion : délais stricts, état de l'appareil, nettoyage, abandon d'une tentative bloquée."""
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from notrefu_mirror import adb  # noqa: E402
from notrefu_mirror.engine import AdbTransport, ClientParams, EngineError, ScrcpyClient, _connect_first  # noqa: E402
from notrefu_mirror.session_logic import failure_reason  # noqa: E402


class FastEvent(threading.Event):
    def wait(self, timeout=None):  # les pauses du test ne doivent pas durer
        return self.is_set()


class FakeAdb(AdbTransport):
    """Transport dont les appels adb sont scriptés : `script(args)` renvoie du texte ou lève EngineError."""

    def __init__(self, script):
        super().__init__("adb", "server.jar", {})
        self.script, self.calls = script, []

    def _run(self, args, timeout=10):
        self.calls.append(list(args))
        return self.script(args)


class RunCmd(unittest.TestCase):
    def test_timeout_is_strict(self):
        t = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            adb.run_cmd([sys.executable, "-c", "import time; time.sleep(30)"], 1.0)
        self.assertLess(time.monotonic() - t, 6)

    def test_background_child_holding_output_does_not_hang(self):
        # adb relance son serveur en tâche de fond : subprocess.run(capture_output) attendait alors ce démon (Windows)
        code = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(25)']); print('ok')"
        t = time.monotonic()
        rc, out = adb.run_cmd([sys.executable, "-c", code], 10)
        self.assertEqual((rc, out.strip()), (0, "ok"))
        self.assertLess(time.monotonic() - t, 8)


class Parsers(unittest.TestCase):
    def test_device_state(self):
        out = "List of devices attached\nABC\toffline\n10.0.0.5:5555\tdevice\nXYZ\tunauthorized\n"
        self.assertEqual(adb.parse_device_state(out, "ABC"), "offline")
        self.assertEqual(adb.parse_device_state(out, "10.0.0.5:5555"), "device")
        self.assertEqual(adb.parse_device_state(out, "XYZ"), "unauthorized")
        self.assertEqual(adb.parse_device_state(out, "NOPE"), "missing")

    def test_servers_and_forwards(self):
        ps = "  PID ARGS\n 1 init\n 4321 app_process / com.genymobile.scrcpy.Server 5.0.1 scid=0000abcd log_level=info\n"
        self.assertEqual(adb.parse_scrcpy_servers(ps), [(4321, 0xABCD)])
        fw = "SER tcp:5001 localabstract:scrcpy_0000abcd\nSER tcp:5002 tcp:1234\n"
        self.assertEqual(adb.parse_scrcpy_forwards(fw), [("tcp:5001", 0xABCD)])

    def test_failure_reason(self):
        self.assertEqual(failure_reason("délai dépassé après 8 s : adb connect"), "délai dépassé")
        self.assertEqual(failure_reason("bind failed: Address already in use"), "port occupé")
        self.assertEqual(failure_reason("appareil hors ligne (offline)"), "appareil hors ligne")
        self.assertIn("non autorisé", failure_reason("error: device unauthorized"))


class ConnectDeadline(unittest.TestCase):
    def test_gives_up_quickly(self):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()  # port fermé
        t = time.monotonic()
        with self.assertRaises(EngineError) as cm:
            _connect_first("127.0.0.1", port, threading.Event(), lambda: True, timeout_s=0.6)
        self.assertIn("délai dépassé", str(cm.exception))
        self.assertLess(time.monotonic() - t, 4)


class Preflight(unittest.TestCase):
    def test_wifi_disconnect_before_connect(self):
        state = {"s": "offline"}

        def script(a):
            if a == ["devices"]:
                return f"List of devices attached\n10.0.0.5:5555\t{state['s']}"
            if a[:1] == ["connect"]:
                state["s"] = "device"
                return "connected to 10.0.0.5:5555"
            if a[-2:] == ["echo", "ok"]:
                return "ok"
            return ""

        t = FakeAdb(script)
        logs = []
        t.preflight("10.0.0.5:5555", logs.append, FastEvent())
        names = [c[0] for c in t.calls if c[0] in ("disconnect", "connect")]
        self.assertEqual(names, ["disconnect", "connect"])
        self.assertTrue(any("offline" in l for l in logs))

    def test_unauthorized_fails_with_reason(self):
        t = FakeAdb(lambda a: "List of devices attached\nUSB1\tunauthorized")
        with self.assertRaises(EngineError) as cm:
            t.preflight("USB1", lambda _l: None, FastEvent())
        self.assertIn("non autorisé", str(cm.exception))

    def test_missing_usb_device_fails_without_hanging(self):
        t = FakeAdb(lambda a: "List of devices attached\n")
        with self.assertRaises(EngineError) as cm:
            t.preflight("USB1", lambda _l: None, FastEvent())
        self.assertIn("introuvable", str(cm.exception))

    def test_ready_device_is_quick(self):
        def script(a):
            return "List of devices attached\nUSB1\tdevice" if a == ["devices"] else "ok"

        t = FakeAdb(script)
        t.preflight("USB1", lambda _l: None, FastEvent())
        self.assertEqual(len(t.calls), 2)


class Strays(unittest.TestCase):
    def test_only_orphans_are_cleaned(self):
        ps = " 10 app_process / com.genymobile.scrcpy.Server 5.0.1 scid=00000001\n 11 app_process / com.genymobile.scrcpy.Server 5.0.1 scid=00000002\n"

        def script(a):
            if a[-1] == "--list":
                return "S tcp:5001 localabstract:scrcpy_00000001\nS tcp:5002 localabstract:scrcpy_00000002"
            if "ps" in a:
                return ps
            return ""

        t = FakeAdb(script)
        AdbTransport._live_scids.add(1)  # session vivante
        try:
            t.cleanup_strays("S", lambda _l: None)
        finally:
            AdbTransport._live_scids.discard(1)
        removed = [c[-1] for c in t.calls if "--remove" in c]
        killed = [c[-1] for c in t.calls if c[-2:-1] == ["kill"]]
        self.assertEqual(removed, ["tcp:5002"])
        self.assertEqual(killed, ["11"])


class Abandon(unittest.TestCase):
    def test_hung_attempt_is_abandoned_and_silent(self):
        release = threading.Event()
        events = []

        class HangTransport:
            def open(self, params, scid, stop, log):
                release.wait(10)  # simule un adb bloqué
                raise EngineError("trop tard")

        c = ScrcpyClient(ClientParams(serial="X"), HangTransport(), on_state=lambda s, d: events.append(s))
        c.start()
        time.sleep(0.2)
        self.assertEqual(c.state, "starting")
        c.abandon()
        self.assertEqual(c.state, "error")
        release.set()
        self.assertTrue(c.wait_stopped(3))
        self.assertEqual(c.state, "error")
        self.assertEqual(events, ["starting"])


class StartGate(unittest.TestCase):
    """File de démarrage : le délai de tentative ne court pas pendant l'attente du verrou
    `_start_gates`, et « Arrêter » pendant cette attente annule tout proprement."""

    def test_gated_callback_waits_for_start_gate(self):
        serial = "GATE-SERIAL-TEST"
        gate = AdbTransport._gate(serial)
        self.assertTrue(gate.acquire(timeout=1), "verrou déjà pris ?")
        gated = threading.Event()
        t = FakeAdb(lambda a: (_ for _ in ()).throw(EngineError("arrêt test")))
        t.on_gated = gated.set
        stop = threading.Event()

        def run_open():
            try:
                t.open(ClientParams(serial=serial), 0x1234, stop, lambda _l: None)
            except EngineError:
                pass  # arrêt demandé quand on coupe le stop, un peu plus bas

        th = threading.Thread(target=run_open, daemon=True)
        th.start()
        try:
            time.sleep(0.35)
            self.assertFalse(gated.is_set(), "le signal ne doit pas partir pendant l'attente du verrou")
        finally:
            gate.release()
        try:
            self.assertTrue(gated.wait(3), "le signal doit partir une fois le verrou passé")
        finally:
            stop.set()
            th.join(3)
        self.assertFalse(th.is_alive())

    def test_attempt_timer_starts_on_gated_and_stop_cancels_wait(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        from notrefu_mirror.session_logic import ATTEMPT_TIMEOUT_S
        from notrefu_mirror.ui.common import _Runner
        from notrefu_mirror.ui.phone_panel import PhonePanel

        runner = _Runner()
        panel = PhonePanel(runner, "Test file")
        try:
            class FakeClient:
                state = "starting"

                def __init__(self):
                    self.stopped = False

                def stop(self, wait=0):
                    self.stopped = True

            fake = FakeClient()
            panel.client = fake
            panel._gen = 7
            panel._policy.reset()
            self.assertFalse(panel._attempt_timer.isActive())
            panel._on_gated(6)  # tentative remplacée : ignoré
            self.assertFalse(panel._attempt_timer.isActive())
            panel._on_gated(7)  # verrou passé pour la tentative en cours : le délai part
            self.assertTrue(panel._attempt_timer.isActive())
            self.assertGreater(panel._attempt_timer.remainingTime(), 0)
            self.assertLessEqual(panel._attempt_timer.remainingTime(), ATTEMPT_TIMEOUT_S * 1000 + 1000)
            panel.stop()  # « Arrêter » pendant l'attente : minuteur coupé, fil du client arrêté
            self.assertTrue(fake.stopped)
            self.assertFalse(panel._attempt_timer.isActive())
            panel._on_gated(7)  # signal en retard après l'arrêt : ne relance rien
            self.assertFalse(panel._attempt_timer.isActive())
        finally:
            panel.shutdown()
            runner.shutdown()
            panel.deleteLater()
            app.processEvents()


class SessionTime(unittest.TestCase):
    """Temps de session (infobulle avec CPU/RAM/batterie) : zéro à chaque démarrage de l'app,
    et temps réel écoulé entre les ticks plutôt qu'un +1 par tick."""

    def _panel(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        from notrefu_mirror.ui.common import _Runner
        from notrefu_mirror.ui.phone_panel import PhonePanel

        runner = _Runner()
        return app, runner, PhonePanel(runner, "Test temps")

    def test_apply_config_ignores_saved_playtime(self):
        from notrefu_mirror.session_config import SessionConfig

        app, runner, panel = self._panel()
        try:
            panel.play_seconds = 3661.0
            panel._play_mark = 123.0
            panel.apply_config(SessionConfig(playtime=9999))  # ancien total d'un lancement précédent
            self.assertEqual(panel.play_seconds, 0.0)
            self.assertIsNone(panel._play_mark)
        finally:
            panel.shutdown()
            runner.shutdown()
            panel.deleteLater()
            app.processEvents()

    def test_tick_counts_elapsed_time_not_ticks(self):
        from unittest import mock

        app, runner, panel = self._panel()
        try:
            class FakeClient:
                running = True
                state = "running"
                decoded_frames = 0
                rx_bytes = 0
                decode_ms = 0.0
                audio_state = ""

                def stop(self, wait=0):
                    pass

            fake = FakeClient()
            panel.client = fake
            panel.play_seconds = 0.0
            panel._play_mark = 100.0
            panel._fps_mark = (102.5, 0)
            with mock.patch("notrefu_mirror.ui.phone_panel.time.monotonic", return_value=102.5):
                panel.tick_stats()  # un tick en retard de 2,5 s doit compter 2,5 s, pas 1 s
            self.assertAlmostEqual(panel.play_seconds, 2.5)
            fake.running = False
            with mock.patch("notrefu_mirror.ui.phone_panel.time.monotonic", return_value=200.0):
                panel.tick_stats()  # arrêt : rien ne compte, et l'écart ne sera pas « rattrapé » à la reprise
            self.assertAlmostEqual(panel.play_seconds, 2.5)
            self.assertIsNone(panel._play_mark)
            fake.running = True
            panel._fps_mark = (201.5, 0)
            with mock.patch("notrefu_mirror.ui.phone_panel.time.monotonic", return_value=201.5):
                panel.tick_stats()  # reprise : ce tick-ci pose la référence, il ne compte rien
            self.assertAlmostEqual(panel.play_seconds, 2.5)
            panel._fps_mark = (203.0, 0)
            with mock.patch("notrefu_mirror.ui.phone_panel.time.monotonic", return_value=203.0):
                panel.tick_stats()
            self.assertAlmostEqual(panel.play_seconds, 4.0)
        finally:
            panel.client = None
            panel.shutdown()
            runner.shutdown()
            panel.deleteLater()
            app.processEvents()


class ErrorBadge(unittest.TestCase):
    """Onglet : un échec définitif se distingue d'un arrêt propre, et un arrêt voulu pendant
    l'attente du verrou n'est pas signalé comme une erreur."""

    def _panel(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        from notrefu_mirror.ui.common import _Runner
        from notrefu_mirror.ui.phone_panel import PhonePanel

        runner = _Runner()
        return app, runner, PhonePanel(runner, "Test badge")

    def test_terminal_error_sets_error_text_stopped_clears_it(self):
        app, runner, panel = self._panel()
        try:
            panel._policy.reset()  # jamais connecté : le 1er échec est définitif, pas une reconnexion
            panel._on_state("error", "délai dépassé : le serveur n'a pas répondu en 12 s")
            self.assertTrue(panel.error_text.startswith("délai dépassé"), panel.error_text)
            panel._on_state("running", "téléphone")
            self.assertEqual(panel.error_text, "")  # reconnecté : l'erreur est effacée
            panel.error_text = "ancien échec"
            panel._on_state("stopped", "")
            self.assertEqual(panel.error_text, "")  # arrêt propre : onglet neutre, pas « en erreur »
        finally:
            panel.shutdown()
            runner.shutdown()
            panel.deleteLater()
            app.processEvents()

    def test_manual_stop_during_start_is_not_an_error(self):
        app, runner, panel = self._panel()
        try:
            panel._policy.reset()
            panel._policy.connected()
            panel._policy.user_stop = True  # l'utilisateur vient de cliquer « Arrêter » pendant l'attente
            panel._on_state("error", "arrêt demandé")
            self.assertEqual(panel.error_text, "")
        finally:
            panel.shutdown()
            runner.shutdown()
            panel.deleteLater()
            app.processEvents()


class ClipboardFocus(unittest.TestCase):
    """Presse-papiers PC → téléphone : uniquement la session qui a le focus, pas toutes les vues visibles
    (grille / fenêtres détachées)."""

    def test_clip_to_phone_only_when_view_focused(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        from notrefu_mirror import protocol as P
        from notrefu_mirror.ui.common import _Runner
        from notrefu_mirror.ui.phone_panel import PhonePanel

        class StubView:
            def __init__(self, focused):
                self._focused = focused

            def isVisible(self):
                return True

            def hasFocus(self):
                return self._focused

        class FakeClient:
            running = True

            def __init__(self):
                self.sent = []

            def send(self, msg):
                self.sent.append(msg)

            def stop(self, wait=0):
                pass

        runner = _Runner()
        panel = PhonePanel(runner, "Test presse-papiers")
        try:
            QGuiApplication.clipboard().setText("texte PC")  # avant de brancher le faux client
            fake = FakeClient()
            panel.client = fake
            panel._control = True
            panel._clip_last = "ancien"
            panel.view = StubView(False)
            panel._clip_to_phone()  # vue visible mais sans le focus : rien ne part vers le téléphone
            self.assertEqual(fake.sent, [])
            panel.view = StubView(True)
            panel._clip_to_phone()  # vue qui a le focus : la copie part, pour cette session seulement
            self.assertEqual(fake.sent, [P.set_clipboard("texte PC")])
        finally:
            panel.client = None
            panel.view = None  # le StubView n'a pas de translator à relâcher au shutdown
            panel.shutdown()
            runner.shutdown()
            panel.deleteLater()
            app.processEvents()


class NotReadyBackoff(unittest.TestCase):
    def test_progressive_delay_then_cap(self):
        from notrefu_mirror.session_logic import ReconnectPolicy

        p = ReconnectPolicy()
        p.connected()
        d = [p.next_retry(True, "offline").delay_s for _ in range(5)]
        self.assertEqual(d, [3, 5, 8, 8, 8])

    def test_reset_when_device_ready_or_manual(self):
        from notrefu_mirror.session_logic import ReconnectPolicy

        p = ReconnectPolicy()
        p.connected()
        p.next_retry(True, "unauthorized"); p.next_retry(True, "offline")
        p.device_ready()
        self.assertEqual(p.next_retry(True, "offline").delay_s, 3)
        p.reset(); p.connected()
        self.assertEqual(p.next_retry(True, "offline").delay_s, 3)

    def test_other_states_keep_normal_delays(self):
        from notrefu_mirror.session_logic import ReconnectPolicy

        p = ReconnectPolicy()
        p.connected()
        self.assertEqual([p.next_retry(True, "device").delay_s for _ in range(3)], [3, 4, 5])
        self.assertEqual(p.next_retry(True, None).delay_s, 6)

    def test_jitter_spreads_sessions_on_same_phone(self):
        from notrefu_mirror.session_logic import JITTER_MAX_S, ReconnectPolicy

        delays = []
        for seed in ("Session 1", "Session 2", "Session 3", "Session 4", "Session 5", "Session 6"):
            p = ReconnectPolicy(seed)
            self.assertGreaterEqual(p.jitter_s, 0)
            self.assertLessEqual(p.jitter_s, JITTER_MAX_S)
            p.connected()
            d = p.next_retry(True, "device")  # 1re tentative : base 3 s + décalage propre à la session
            self.assertEqual(d.delay_s, 3 + p.jitter_s)
            delays.append(d.delay_s)
        self.assertGreater(len(set(delays)), 1, "les sessions doivent se répartir, pas retenter toutes ensemble")
        # même graine = même décalage (stable pendant toute la vie de la session) ; sans graine = délais inchangés
        self.assertEqual(ReconnectPolicy("même session").jitter_s, ReconnectPolicy("même session").jitter_s)
        self.assertEqual(ReconnectPolicy().jitter_s, 0)


if __name__ == "__main__":
    unittest.main()
