"""PySide6 화면. 매매 루프는 별도 스레드의 asyncio에서 돈다."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from PySide6.QtCore import QObject, Qt, QTime, Signal
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from . import store
from .broker import Broker, Listener
from .engine import KST
from .runner import Runner
from .settings import Settings

# 한국 증시 관례: 이익은 빨강, 손실은 파랑.
UP, DOWN = QColor("#d64545"), QColor("#2f6fd6")


class Bridge(QObject):
    """매매 스레드에서 화면 스레드로 넘기는 신호."""

    changed = Signal(dict)
    logged = Signal(str)
    opened = Signal(list)
    failed = Signal(str)
    closed = Signal()


class Worker:
    """asyncio 루프를 돌리는 스레드와 그 안의 Runner."""

    def __init__(self) -> None:
        self.bridge = Bridge()
        self.loop = asyncio.new_event_loop()
        self.runner: Runner | None = None
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def run(self, work: Coroutine[Any, Any, None]) -> None:
        async def guarded() -> None:
            try:
                await work
            except Exception as exc:
                self.bridge.failed.emit(str(exc) or type(exc).__name__)

        asyncio.run_coroutine_threadsafe(guarded(), self.loop)

    async def connect(
        self,
        make_broker: Callable[[Listener], Broker],
        settings: Settings,
        state: store.StateFile | None,
    ) -> None:
        runner = Runner(make_broker, settings, state, self._publish, self.bridge.logged.emit)
        self.runner = runner
        try:
            await runner.open()
        except Exception:
            self.runner = None
            await runner.close()
            self.bridge.closed.emit()
            raise
        self.bridge.opened.emit(runner.conditions)

    async def disconnect(self) -> None:
        runner, self.runner = self.runner, None
        if runner is not None:
            await runner.close()
        self.bridge.closed.emit()

    def shutdown(self) -> None:
        async def finish() -> None:
            # 연결하는 도중에 닫을 수도 있으므로 남은 작업까지 정리한다.
            others = asyncio.all_tasks() - {asyncio.current_task()}
            await self.disconnect()
            for task in others:
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)

        with contextlib.suppress(TimeoutError):
            asyncio.run_coroutine_threadsafe(finish(), self.loop).result(timeout=15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)

    def _publish(self) -> None:
        if self.runner is None:
            return
        engine = self.runner.engine
        # 화면 스레드가 매매 중인 객체를 직접 읽지 않도록 값만 복사해 넘긴다.
        self.bridge.changed.emit(
            {
                "connected": self.runner.broker.connected,
                "buying": engine.buying,
                "needs_check": engine.needs_check,
                "realized": engine.state.realized,
                "total": engine.total_profit,
                "buys": engine.state.buys,
                "positions": [
                    (p.code, p.name, p.qty, p.avg_price, p.last_price, p.profit, p.profit_rate)
                    for p in engine.state.positions.values()
                ],
                "candidates": [
                    (c.code, c.time, c.name, c.price, c.status)
                    for c in reversed(engine.candidates.values())
                ],
                "orders": [
                    (o.created[11:19], o.side, o.name, o.qty, o.filled, o.price, o.status, o.reason)
                    for o in reversed(engine.state.orders.values())
                ],
            }
        )


class KeyDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("모의투자 앱 키")
        app_key, app_secret = store.load_keys()
        self.app_key = QLineEdit(app_key)
        self.app_secret = QLineEdit(app_secret)
        for field in (self.app_key, self.app_secret):
            field.setEchoMode(QLineEdit.EchoMode.Password)
            field.setMinimumWidth(360)
        note = QLabel(
            "키움 REST API 포털에서 받은 모의투자용 키를 넣으세요.\n"
            "키는 이 컴퓨터의 키체인에만 저장합니다."
        )
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        form = QFormLayout(self)
        form.addRow(note)
        form.addRow("앱 키", self.app_key)
        form.addRow("시크릿 키", self.app_secret)
        form.addRow(buttons)

    def _save(self) -> None:
        app_key, app_secret = self.app_key.text().strip(), self.app_secret.text().strip()
        if not app_key or not app_secret:
            QMessageBox.warning(self, "앱 키", "앱 키와 시크릿 키를 모두 입력하세요.")
            return
        store.save_keys(app_key, app_secret)
        self.accept()


class SettingsPanel(QWidget):
    def __init__(self, settings: Settings) -> None:
        super().__init__()
        s = settings
        self.auto_buy = self._check("조건 포착 시 자동매수", s.auto_buy)
        self.auto_sell = self._check("조건에 따라 자동매도", s.auto_sell)
        self.max_positions = self._int(1, 10, s.max_positions, "종목")
        self.amount_per_stock = self._int(1, 10_000, s.amount_per_stock // 10_000, "만원")
        self.max_buys_per_day = self._int(1, 1_000, s.max_buys_per_day, "회")
        self.allow_rebuy = self._check("판 종목 다시 매수", s.allow_rebuy)
        self.buy_start = self._time(s.buy_start)
        self.buy_end = self._time(s.buy_end)
        self.buy_type = self._type(s.buy_type)
        self.buy_ticks = self._int(-10, 10, s.buy_ticks, "호가")
        self.cancel_after = self._int(10, 600, s.cancel_after, "초")
        self.sell_type = self._type(s.sell_type)
        self.take_profit = self._percent(s.take_profit)
        self.stop_loss = self._percent(s.stop_loss)
        self.trailing_start = self._percent(s.trailing_start)
        self.trailing_drop = self._percent(s.trailing_drop)
        self.daily_loss_limit = self._int(0, 100_000, s.daily_loss_limit // 10_000, "만원")
        self.daily_loss_limit.setSpecialValueText("사용 안 함")
        self.sell_at_close = self._check("장 마감 전 전량 매도", s.sell_at_close)
        self.close_time = self._time(s.close_time)
        self.apply = QPushButton("설정 저장")

        layout = QVBoxLayout(self)
        layout.addWidget(
            self._group(
                "매수",
                self.auto_buy,
                ("보유 종목 수", self.max_positions),
                ("종목당 금액", self.amount_per_stock),
                ("하루 매수", self.max_buys_per_day),
                ("시작", self.buy_start),
                ("종료", self.buy_end),
                ("주문 유형", self.buy_type),
                ("현재가 대비", self.buy_ticks),
                ("미체결 취소", self.cancel_after),
                self.allow_rebuy,
            )
        )
        layout.addWidget(
            self._group(
                "매도",
                self.auto_sell,
                ("이익실현", self.take_profit),
                ("손실제한", self.stop_loss),
                ("트레일링 시작", self.trailing_start),
                ("고점 대비 하락", self.trailing_drop),
                ("주문 유형", self.sell_type),
                ("당일 손실 한도", self.daily_loss_limit),
                self.sell_at_close,
                ("마감 매도 시각", self.close_time),
            )
        )
        layout.addWidget(self.apply)
        layout.addStretch()

    def value(self) -> Settings:
        settings = Settings(
            auto_buy=self.auto_buy.isChecked(),
            auto_sell=self.auto_sell.isChecked(),
            max_positions=self.max_positions.value(),
            amount_per_stock=self.amount_per_stock.value() * 10_000,
            max_buys_per_day=self.max_buys_per_day.value(),
            allow_rebuy=self.allow_rebuy.isChecked(),
            buy_start=self.buy_start.time().toString("HH:mm"),
            buy_end=self.buy_end.time().toString("HH:mm"),
            buy_type=self.buy_type.currentData(),
            buy_ticks=self.buy_ticks.value(),
            sell_type=self.sell_type.currentData(),
            take_profit=self.take_profit.value(),
            stop_loss=self.stop_loss.value(),
            trailing_start=self.trailing_start.value(),
            trailing_drop=self.trailing_drop.value(),
            cancel_after=self.cancel_after.value(),
            daily_loss_limit=self.daily_loss_limit.value() * 10_000,
            sell_at_close=self.sell_at_close.isChecked(),
            close_time=self.close_time.time().toString("HH:mm"),
        )
        settings.validate()
        return settings

    @staticmethod
    def _group(title: str, *rows: QWidget | tuple[str, QWidget]) -> QGroupBox:
        box = QGroupBox(title)
        form = QFormLayout(box)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        for row in rows:
            if isinstance(row, tuple):
                form.addRow(*row)
            else:
                form.addRow(row)
        return box

    @staticmethod
    def _check(text: str, value: bool) -> QCheckBox:
        box = QCheckBox(text)
        box.setChecked(value)
        return box

    @staticmethod
    def _int(low: int, high: int, value: int, unit: str) -> QSpinBox:
        box = QSpinBox()
        box.setRange(low, high)
        box.setGroupSeparatorShown(True)
        box.setSuffix(f" {unit}")
        box.setValue(value)
        return box

    @staticmethod
    def _percent(value: float) -> QDoubleSpinBox:
        box = QDoubleSpinBox()
        box.setRange(0, 30)
        box.setSingleStep(0.1)
        box.setSuffix(" %")
        box.setSpecialValueText("사용 안 함")
        box.setValue(value)
        return box

    @staticmethod
    def _time(value: str) -> QTimeEdit:
        box = QTimeEdit(QTime.fromString(value, "HH:mm"))
        box.setDisplayFormat("HH:mm")
        return box

    @staticmethod
    def _type(value: str) -> QComboBox:
        box = QComboBox()
        box.addItem("지정가", "limit")
        box.addItem("시장가", "market")
        box.setCurrentIndex(box.findData(value))
        return box


class Table(QTableWidget):
    def __init__(self, headers: list[str]) -> None:
        super().__init__(0, len(headers))
        self.setHorizontalHeaderLabels(headers)
        self.verticalHeader().hide()
        self.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

    def fill(self, keys: list[str], rows: list[list[str]], colors: list[QColor | None]) -> None:
        selected = self.selected()
        self.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                item = QTableWidgetItem(text)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, keys[r])
                if text[:1].isdigit() or text[:1] in "+-":
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                color = colors[r]
                if color is not None and text[:1] in "+-":
                    item.setForeground(color)
                self.setItem(r, c, item)
        self.clearSelection()
        if selected and selected in keys:
            self.selectRow(keys.index(selected))

    def selected(self) -> str:
        rows = self.selectionModel().selectedRows()
        return rows[0].data(Qt.ItemDataRole.UserRole) if rows else ""


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Top-Traders 조건매매 (모의투자)")
        self.resize(1180, 760)
        self.worker = Worker()
        self._online = False
        self._snapshot: dict[str, Any] = {}

        problem = ""
        try:
            settings = store.load_settings()
        except (ValueError, TypeError) as exc:
            settings, problem = Settings(), f"저장된 설정을 읽지 못해 기본값을 씁니다: {exc}"

        self.mode = QComboBox()
        self.mode.addItem("데모 (키 없이 가상 시세)", "demo")
        self.mode.addItem("키움 모의투자", "mock")
        self.keys_button = QPushButton("앱 키")
        self.connect_button = QPushButton("연결")
        self.condition = QComboBox()
        self.condition.setMinimumWidth(200)
        self.start_button = QPushButton("매매 시작")
        self.sell_all_button = QPushButton("전량 매도")
        self.check_button = QPushButton("확인 완료")
        self.status = QLabel("연결 안 됨")
        self.profit = QLabel()

        top = QHBoxLayout()
        for widget in (self.mode, self.keys_button, self.connect_button):
            top.addWidget(widget)
        top.addSpacing(16)
        top.addWidget(QLabel("조건식"))
        for widget in (self.condition, self.start_button, self.sell_all_button, self.check_button):
            top.addWidget(widget)
        top.addStretch()
        info = QHBoxLayout()
        info.addWidget(self.status)
        info.addStretch()
        info.addWidget(self.profit)

        self.panel = SettingsPanel(settings)
        scroll = QScrollArea()
        scroll.setWidget(self.panel)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(self.panel.sizeHint().width() + 24)

        self.positions = Table(["종목", "수량", "매입가", "현재가", "손익", "수익률"])
        self.candidates = Table(["시각", "종목", "현재가", "상태"])
        self.orders = Table(["시각", "구분", "종목", "체결/주문", "가격", "상태", "사유"])
        self.sell_button = QPushButton("선택 종목 매도")
        self.buy_button = QPushButton("선택 종목 매수")
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2_000)

        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(self._section("보유 종목", self.positions, self.sell_button))
        right.addWidget(self._section("포착 종목", self.candidates, self.buy_button))
        right.addWidget(self._section("주문", self.orders))
        right.addWidget(self._section("기록", self.log))
        body = QSplitter()
        body.addWidget(scroll)
        body.addWidget(right)
        body.setStretchFactor(1, 1)

        root = QWidget()
        layout = QVBoxLayout(root)
        layout.addLayout(top)
        layout.addLayout(info)
        layout.addWidget(body, 1)
        self.setCentralWidget(root)

        self.keys_button.clicked.connect(self._edit_keys)
        self.connect_button.clicked.connect(self._toggle_connection)
        self.start_button.clicked.connect(self._toggle_trading)
        self.sell_all_button.clicked.connect(self._sell_all)
        self.check_button.clicked.connect(self._clear_checks)
        self.sell_button.clicked.connect(lambda: self._trade_selected(self.positions, "sell"))
        self.buy_button.clicked.connect(lambda: self._trade_selected(self.candidates, "buy"))
        self.panel.apply.clicked.connect(self._save_settings)
        bridge = self.worker.bridge
        bridge.changed.connect(self._show)
        bridge.logged.connect(self._write_log)
        bridge.opened.connect(self._opened)
        bridge.failed.connect(self._failed)
        bridge.closed.connect(self._closed)

        self._refresh_buttons()
        if problem:
            self._write_log(problem)

    @staticmethod
    def _section(title: str, body: QWidget, button: QPushButton | None = None) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        header.addWidget(QLabel(f"<b>{title}</b>"))
        header.addStretch()
        if button is not None:
            header.addWidget(button)
        layout.addLayout(header)
        layout.addWidget(body)
        return box

    # --- 조작 ---

    def _edit_keys(self) -> bool:
        return KeyDialog(self).exec() == QDialog.DialogCode.Accepted

    def _toggle_connection(self) -> None:
        if self._online:
            if self._confirm_leave("연결을 끊으면"):
                self.connect_button.setEnabled(False)
                self.worker.run(self.worker.disconnect())
            return
        try:
            settings = self.panel.value()
        except ValueError as exc:
            self._failed(str(exc))
            return
        if self.mode.currentData() == "demo":
            work = self.worker.connect(Broker.demo, settings, None)
        else:
            if not all(store.load_keys()) and not self._edit_keys():
                return
            app_key, app_secret = store.load_keys()
            work = self.worker.connect(
                lambda listener: Broker.mock(app_key, app_secret, listener),
                settings,
                store.StateFile(app_key),
            )
        self.connect_button.setEnabled(False)
        self.mode.setEnabled(False)
        self.status.setText("연결 중…")
        self.worker.run(work)

    def _toggle_trading(self) -> None:
        runner = self.worker.runner
        if runner is None:
            return
        if self._snapshot.get("buying"):
            self.worker.run(runner.stop())
        elif self._save_settings():
            self.worker.run(runner.start(self.condition.currentData()))

    def _sell_all(self) -> None:
        runner = self.worker.runner
        text = "이 앱으로 산 종목을 모두 매도하고 새 매수를 멈출까요?"
        if runner is not None and self._ask("전량 매도", text):
            self.worker.run(runner.sell_all())

    def _clear_checks(self) -> None:
        runner = self.worker.runner
        text = (
            "영웅문에서 주문과 잔고를 확인했나요?\n"
            "계속하면 확인이 필요한 주문을 끝난 것으로 처리합니다."
        )
        if runner is not None and self._ask("확인 완료", text):
            self.worker.run(runner.clear_checks())

    def _trade_selected(self, table: Table, side: str) -> None:
        runner, code = self.worker.runner, table.selected()
        if runner is not None and code:
            self.worker.run(runner.sell(code) if side == "sell" else runner.buy(code))

    def _save_settings(self) -> bool:
        try:
            settings = self.panel.value()
        except ValueError as exc:
            self._failed(str(exc))
            return False
        store.save_settings(settings)
        if self.worker.runner is not None:
            self.worker.run(self.worker.runner.update_settings(settings))
        return True

    def _ask(self, title: str, text: str) -> bool:
        answer = QMessageBox.question(self, title, text)
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_leave(self, lead: str) -> bool:
        count = len(self._snapshot.get("positions", []))
        if not self._online or not count:
            return True
        text = f"{count}종목을 보유 중입니다. {lead} 손절과 자동매도도 멈춥니다. 계속할까요?"
        return self._ask("보유 종목 있음", text)

    # --- 표시 ---

    def _opened(self, conditions: list[tuple[str, str]]) -> None:
        self._online = True
        self.condition.clear()
        for seq, name in conditions:
            self.condition.addItem(name, seq)
        if not conditions:
            self._write_log("저장된 조건식이 없습니다. 영웅문4에서 조건식을 만들어 저장하세요.")
        self._refresh_buttons()

    def _closed(self) -> None:
        self._online = False
        self._snapshot = {}
        self.condition.clear()
        for table in (self.positions, self.candidates, self.orders):
            table.setRowCount(0)
        self.profit.clear()
        self._refresh_buttons()

    def _failed(self, message: str) -> None:
        self._write_log(message)
        QMessageBox.warning(self, "Top-Traders", message)

    def _write_log(self, message: str) -> None:
        self.log.appendPlainText(f"{datetime.now(KST):%H:%M:%S}  {message}")

    def _show(self, snap: dict[str, Any]) -> None:
        self._snapshot = snap
        positions = snap["positions"]
        self.positions.fill(
            [p[0] for p in positions],
            [
                [name, f"{qty:,}", f"{avg:,.0f}", f"{last:,}", f"{profit:+,.0f}", f"{rate:+.2f}%"]
                for _code, name, qty, avg, last, profit, rate in positions
            ],
            [UP if p[5] > 0 else DOWN if p[5] < 0 else None for p in positions],
        )
        candidates = snap["candidates"]
        self.candidates.fill(
            [c[0] for c in candidates],
            [[at, name, f"{price:,}", status] for _code, at, name, price, status in candidates],
            [None] * len(candidates),
        )
        orders = snap["orders"]
        self.orders.fill(
            [""] * len(orders),
            [
                [
                    at,
                    "매수" if side == "buy" else "매도",
                    name,
                    f"{filled:,}/{qty:,}",
                    f"{price:,}" if price else "시장가",
                    status,
                    reason,
                ]
                for at, side, name, qty, filled, price, status, reason in orders
            ],
            [None] * len(orders),
        )
        self.profit.setText(
            f"오늘 매수 {snap['buys']}회   실현손익 {snap['realized']:+,.0f}원   "
            f"합계 {snap['total']:+,.0f}원 (수수료·세금 제외)"
        )
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        snap, online = self._snapshot, self._online
        buying = bool(snap.get("buying"))
        self.mode.setEnabled(not online)
        self.keys_button.setEnabled(not online)
        self.connect_button.setEnabled(True)
        self.connect_button.setText("연결 끊기" if online else "연결")
        self.condition.setEnabled(online and not buying)
        self.start_button.setText("매수 중지" if buying else "매매 시작")
        self.start_button.setEnabled(online and self.condition.count() > 0)
        self.sell_all_button.setEnabled(online and bool(snap.get("positions")))
        self.sell_button.setEnabled(online)
        self.buy_button.setEnabled(online)
        self.check_button.setVisible(bool(snap.get("needs_check")))
        if not online:
            text = "연결 안 됨"
        elif not snap.get("connected", True):
            text = "연결이 끊겨 다시 연결하는 중"
        elif snap.get("needs_check"):
            text = "확인이 필요한 주문이 있어 매수를 멈췄습니다"
        else:
            text = "매매 중" if buying else "연결됨, 매수 중지"
        self.status.setText(text)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._confirm_leave("앱을 닫으면"):
            event.ignore()
            return
        self.worker.shutdown()
        event.accept()


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("Top-Traders")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
