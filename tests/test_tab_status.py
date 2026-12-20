"""Badge d'onglet : erreur ≠ arrêté, alerte santé visible même entre deux notifications."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from notrefu_mirror import phonehealth  # noqa: E402
from notrefu_mirror.health_monitor import HealthMonitor, tab_status  # noqa: E402


class TabStatus(unittest.TestCase):
    def test_stopped_is_muted(self):
        state, tip = tab_status(False, False, "80 %", 0)
        self.assertEqual(state, "muted")
        self.assertTrue(tip.startswith("Arrêté"))

    def test_terminal_error_is_danger_with_reason(self):
        state, tip = tab_status(False, False, "", 0, error_text="délai dépassé : le serveur n'a pas répondu")
        self.assertEqual(state, "danger")
        self.assertIn("En erreur", tip)
        self.assertIn("délai dépassé", tip)

    def test_running_with_health_alert_is_warn_not_ok(self):
        state, tip = tab_status(False, True, "15 % · 45,0 °C", 130,
                                alerts=["Batterie faible (15 %).", "Le téléphone chauffe (45 °C)."])
        self.assertEqual(state, "warn")
        self.assertIn("⚠ Batterie faible (15 %)", tip)
        self.assertIn("⚠ Le téléphone chauffe (45 °C)", tip)
        self.assertIn("Temps de session : 2 min", tip)

    def test_running_without_alert_is_ok(self):
        state, tip = tab_status(False, True, "80 % · 36,0 °C", 0)
        self.assertEqual(state, "ok")
        self.assertTrue(tip.startswith("Connecté"))

    def test_reconnecting_is_warn(self):
        state, tip = tab_status(True, True, "", 0, alerts=["Batterie faible (15 %)."])
        self.assertEqual(state, "warn")
        self.assertIn("Reconnexion en cours", tip)
        self.assertIn("Batterie faible (15 %)", tip)


class CurrentAlerts(unittest.TestCase):
    def test_badge_persists_between_notifications_and_clears_when_healthy(self):
        m = HealthMonitor()
        low = phonehealth.Health(level=15, charging=False)  # batterie faible (non grave)
        _text, first = m.finish("SER1", low, now=1000.0)
        self.assertEqual(len(first), 1)  # première notification
        self.assertEqual(m.current_alerts("SER1"), first)
        _text, again = m.finish("SER1", phonehealth.Health(level=15, charging=False), now=1010.0)
        self.assertEqual(again, [])  # en délai de répétition : pas de nouvelle notification…
        self.assertEqual(len(m.current_alerts("SER1")), 1)  # …mais le badge d'onglet reste
        m.finish("SER1", phonehealth.Health(level=80, charging=True), now=1020.0)
        self.assertEqual(m.current_alerts("SER1"), [])  # redevenu sain : le badge disparaît
        m.finish("SER1", low, now=1030.0)
        self.assertEqual(len(m.current_alerts("SER1")), 1)
        m.forget("SER1")
        self.assertEqual(m.current_alerts("SER1"), [])


if __name__ == "__main__":
    unittest.main()
