"""Panneau Guides avec le vrai navigateur intégré : liens « nouvelle fenêtre », cookies de session gardés, marque-pages, www."""
import http.server
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
TMP = os.environ.get("GUIDES_TMP") or tempfile.mkdtemp(prefix="guides-test-")
os.environ["GUIDES_TMP"] = TMP
os.environ["XDG_DATA_HOME"] = TMP + "/data"
os.environ["XDG_CONFIG_HOME"] = TMP + "/config"
os.environ.pop("NOTREFU_MIRROR_NO_WEB", None)

from PySide6.QtCore import QPoint, QSettings, Qt, QUrl  # noqa: E402
from PySide6.QtCore import QEvent, QPointF  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from notrefu_mirror import guides  # noqa: E402

PAGE = b"""<html><body style="margin:0">
<a id=a href="/blank" target="_blank" style="position:absolute;left:0;top:0;width:200px;height:40px;display:block;background:#ccc">lien blank</a>
<button id=b onclick="window.open('/popup')" style="position:absolute;left:0;top:60px;width:200px;height:40px">popup</button>
</body></html>"""


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/":
            self._send(PAGE)
        elif self.path == "/login":
            self._send(b"ok", {"Set-Cookie": "phrase=abc123; Path=/"})  # cookie de SESSION (sans date d'expiration)
        elif self.path == "/who":
            self._send(("cookie=" + (self.headers.get("Cookie") or "")).encode())
        else:
            self._send(("page " + self.path).encode())

    def _send(self, body, hdr=None):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for k, v in (hdr or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)


app = QApplication.instance() or QApplication(sys.argv)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"


def click(widget, pos):
    """Vrai clic de souris (QtTest n'est pas embarqué) : nécessaire, un script sans geste de l'utilisateur ne peut pas ouvrir de fenêtre."""
    f = QPointF(pos)
    g = QPointF(widget.mapToGlobal(pos))
    for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton), (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        app.sendEvent(widget, QMouseEvent(kind, f, g, Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier))
        app.processEvents()


def pump(cond, t=15):
    end = time.time() + t
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def make_panel():
    qs = QSettings(TMP + "/s.ini", QSettings.Format.IniFormat)
    qs.setValue("guides/sites", '[{"name": "Test", "url": "%s/"}]' % BASE)
    p = guides.GuidesPanel(qs)
    p.resize(900, 700)
    p.show()
    return p


def body_text(p):
    out = []
    p.view.page().toPlainText(out.append)
    pump(lambda: out)
    return out[0] if out else ""


class WebPanel(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        srv.shutdown()
        shutil.rmtree(TMP, ignore_errors=True)

    def test_a_new_window_links_open_in_panel(self):
        p = make_panel()
        self.assertIsNotNone(p.view, "navigateur intégré indisponible")
        self.assertTrue(pump(lambda: p.view.url().path() == "/" and not p.view.page().isLoading()))
        click(p.view.focusProxy(), QPoint(30, 20))  # <a target=_blank>
        self.assertTrue(pump(lambda: p.view.url().path() == "/blank"), p.view.url().toString())
        p.view.setUrl(QUrl(BASE + "/"))
        self.assertTrue(pump(lambda: p.view.url().path() == "/" and not p.view.page().isLoading()))
        click(p.view.focusProxy(), QPoint(30, 80))  # window.open()
        self.assertTrue(pump(lambda: p.view.url().path() == "/popup"), p.view.url().toString())
        p.shutdown()

    def test_b_session_cookie_survives_restart(self):
        """Deux lancements successifs (processus séparés, même dossier de données) : le cookie de session est rejoué le lendemain."""
        import subprocess
        env = dict(os.environ, GUIDES_BASE=BASE)
        outs = []
        for phase in ("set", "get"):
            r = subprocess.run([sys.executable, os.path.abspath(__file__), phase], env=env, capture_output=True, text=True, timeout=60)
            outs.append(r.stdout)
        self.assertIn("RESULT:cookie=", outs[1], outs)
        self.assertIn("phrase=abc123", outs[0].split("RESULT:")[-1].split("\n")[0])  # 1er lancement : connexion faite
        self.assertIn("phrase=abc123", outs[1].split("RESULT:")[-1].split("\n")[0], "le cookie de session n'a pas été gardé")


class Logic(unittest.TestCase):
    def test_www_is_same_site(self):
        self.assertEqual(guides.host_key("www.papycha.fr"), "papycha.fr")
        self.assertEqual(guides.host_key("https://papycha.fr/quetes/"), "papycha.fr")
        self.assertEqual(guides.host_key("https://www.PAPYCHA.fr/x"), "papycha.fr")

    def test_old_default_papycha_url_migrated(self):
        qs = QSettings(TMP + "/m.ini", QSettings.Format.IniFormat)
        qs.setValue("guides/sites", '[{"name": "Papycha", "url": "https://www.papycha.fr/"}, {"name": "X", "url": "https://x.org/"}]')
        s = guides.load_sites(qs)
        self.assertEqual(s[0]["url"], "https://papycha.fr/")
        self.assertEqual(s[1]["url"], "https://x.org/")
        self.assertEqual(guides.DEFAULT_SITES[0]["url"], "https://papycha.fr/")

    def test_bookmarks(self):
        qs = QSettings(TMP + "/b.ini", QSettings.Format.IniFormat)
        m = guides.add_bookmark([], "Dofus Cawotte — étape 3", "https://papycha.fr/quete-1/")
        m = guides.add_bookmark(m, "Autre", "https://papycha.fr/quete-2/")
        m = guides.add_bookmark(m, "Dofus Cawotte — étape 3 (suite)", "https://papycha.fr/quete-1/")  # même adresse : titre mis à jour
        self.assertEqual([b["url"] for b in m], ["https://papycha.fr/quete-1/", "https://papycha.fr/quete-2/"])
        guides.save_bookmarks(qs, m)
        qs.sync()
        self.assertEqual(guides.load_bookmarks(QSettings(TMP + "/b.ini", QSettings.Format.IniFormat)), m)  # relu d'un lancement à l'autre
        big = []
        for i in range(guides.MAX_BOOKMARKS + 10):
            big = guides.add_bookmark(big, f"t{i}", f"https://a.fr/{i}")
        self.assertEqual(len(big), guides.MAX_BOOKMARKS)
        qs.setValue("guides/bookmarks", '[{"title":"x","url":"javascript:alert(1)"},{"title":"ok","url":"https://a.fr/"}]')
        self.assertEqual([b["title"] for b in guides.load_bookmarks(qs)], ["ok"])  # schéma non http(s) refusé


def _phase(which: str, base: str) -> None:
    """Un « lancement » complet de l'appli : ouvre le panneau sur /, demande /who, affiche ce que le serveur a reçu, ferme."""
    global BASE
    BASE = base
    p = make_panel()
    pump(lambda: p.view.url().path() == "/" and not p.view.page().isLoading())
    if which == "set":  # premier lancement : on « se connecte » (le serveur pose le cookie de session)
        p.view.setUrl(QUrl(base + "/login"))
        pump(lambda: p.view.url().path() == "/login" and not p.view.page().isLoading())
    p.view.setUrl(QUrl(base + "/who"))
    pump(lambda: p.view.url().path() == "/who" and not p.view.page().isLoading())
    print("RESULT:" + body_text(p).replace("\n", " "), flush=True)
    p.shutdown()
    for _ in range(40):
        app.processEvents()
        time.sleep(0.02)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("set", "get"):
        _phase(sys.argv[1], os.environ["GUIDES_BASE"])
        os._exit(0)
    unittest.main()
