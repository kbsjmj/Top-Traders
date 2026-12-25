import keyring
import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from top_traders import broker as broker_module
from top_traders import store
from top_traders.app import MainWindow
from top_traders.engine import State
from top_traders.settings import Settings


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(broker_module, "DEMO_CAPTURE_INTERVAL", 0.05)
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    yield window
    if window.worker._thread.is_alive():
        window.close()
    app.processEvents()


def spin(milliseconds):
    """실제 앱처럼 exec()로 돈다. QTest.qWait은 GIL을 놓지 않아 매매 스레드가 멈춘다."""
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()


def wait(check):
    for _ in range(200):
        if check():
            return
        spin(50)
    raise AssertionError("시간 안에 조건을 만족하지 못했습니다")


def test_demo_session(window):
    window.connect_button.click()
    wait(lambda: window.condition.count() > 0)
    window.start_button.click()
    wait(lambda: window.positions.rowCount() >= 3)
    assert window.status.text() == "매매 중"
    window.positions.selectRow(0)
    code = window.positions.selected()
    window.sell_button.click()
    wait(lambda: code not in [p[0] for p in window._snapshot["positions"]])
    window.start_button.click()
    wait(lambda: window.start_button.text() == "매매 시작")
    window.sell_all_button.click()
    wait(lambda: window.positions.rowCount() == 0)
    window.connect_button.click()
    wait(lambda: window.connect_button.text() == "연결")


def test_closing_while_connecting(window):
    window.connect_button.click()
    window.close()
    assert not window.worker._thread.is_alive()


def test_settings_round_trip(window):
    window.panel.stop_loss.setValue(1.5)
    window.panel.amount_per_stock.setValue(50)
    window.panel.apply.click()
    saved = store.load_settings()
    assert (saved.stop_loss, saved.amount_per_stock) == (1.5, 500_000)


def test_default_form_matches_default_settings(window):
    assert window.panel.value() == Settings()


def test_state_file_is_separate_per_key():
    first, second = store.StateFile("a"), store.StateFile("b")
    first.save(State(buys=3))
    assert first.load().buys == 3
    assert second.load().buys == 0


def test_keys_go_to_keychain_only(monkeypatch, home):
    vault = {}
    monkeypatch.setattr(keyring, "set_password", lambda s, n, v: vault.update({(s, n): v}))
    monkeypatch.setattr(keyring, "get_password", lambda s, n: vault.get((s, n)))
    store.save_keys("my-key", "my-secret")
    assert store.load_keys() == ("my-key", "my-secret")
    assert not list(home.iterdir())
