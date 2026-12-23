"""Offline checks for the POS screen station. No ADB, printing or upload."""
import os
import tempfile
import unittest
from pathlib import Path
from queue import Empty
from unittest.mock import Mock, call, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QSettings
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from src.pos_check.core.flow import Flow, Report, SCREEN_COLORS, Stopped
from src.pos_check.gui.main_window import PosWindow
from src.pos_check.gui.worker import TestJob as ScreenJob


def fake_device():
    device = Mock(restore_pin=False)
    device.sn.return_value = 'POS1234'
    device.shell.return_value = 'POS'
    device.command.side_effect = lambda op, arg=None: {'value': arg if op == 'color' else 0}
    return device


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.device = fake_device()
        self.ui = Mock()
        self.ui.scan.return_value = 'POS1234'
        self.report = Report('screen', 'usb')
        self.flow = Flow(self.device, {'screen_mode': 'manual'}, self.report, self.ui)

    def test_auto_before_scan(self):
        self.flow.config = {'stress_seconds': 45}
        self.flow.run()
        self.assertTrue(self.report.passed)
        self.assertEqual(self.report.measured, ['SN', 'MODE', 'SCREEN', 'SCAN', 'EXIT'])
        self.assertEqual(self.device.command.call_args_list, [call('stress'), call('end')])
        self.ui.confirm.assert_called_once()
        self.ui.answer.assert_not_called()

    def test_failure_identifies_color_and_still_scans(self):
        self.ui.answer.side_effect = [True] * 4 + [False]
        self.flow.run()
        self.assertFalse(self.report.passed)
        self.assertIn('蓝色', self.report.items['SCREEN']['detail'])
        self.assertEqual(self.report.items['SCAN']['results'], 'PASS')
        self.assertEqual(self.device.command.call_args_list[-2:], [call('color', 4), call('end')])
        retry = Flow(self.device, self.flow.config, Report('screen', 'usb'), self.ui)
        self.ui.answer.side_effect = [True] * 9
        self.assertTrue(retry.run(target='SCREEN', previous=self.report).passed)
        self.ui.scan.assert_called_once()

    def test_stop_releases_stress_and_skips_scan(self):
        self.ui.answer.side_effect = Stopped('停止')
        self.flow.run()
        self.device.command.assert_called_with('end')
        self.device.close.assert_called_once()
        self.ui.scan.assert_not_called()
        self.assertFalse(self.report.passed)

    def test_long_wait_does_not_skip_color(self):
        job = ScreenJob('usb', 'screen', {}, '', '', Mock())
        job.answers = Mock()
        job.answers.get.side_effect = [Empty] * 601 + [True]
        keep_alive = Mock()
        self.assertTrue(job.answer('蓝色', keep_alive=keep_alive))
        self.assertEqual(keep_alive.call_count, 2)

    def test_wrong_color_response(self):
        self.device.command.side_effect = lambda *args: {'value': 0}
        self.flow.run()
        self.assertEqual(self.report.items['SCREEN']['results'], 'FAIL')
        self.ui.answer.assert_called_once()
        self.device.command.assert_called_with('end')

    def wait_for(self, state):
        for _ in range(200):
            QTest.qWait(10)
            if state():
                return
        self.fail('等待界面状态超时')

    @patch.object(PosWindow, 'first_show', lambda self: None)
    @patch('src.pos_check.gui.main_window.Store')
    @patch('src.pos_check.gui.worker.Device')
    def test_manual_buttons_gate_each_color_and_scan(self, device, store):
        app = QApplication.instance() or QApplication([])
        device.return_value = self.device
        with tempfile.TemporaryDirectory() as tmp:
            settings = QSettings(str(Path(tmp) / 'test.ini'), QSettings.IniFormat)
            with patch('src.pos_check.gui.main_window.QSettings', return_value=settings):
                window = PosWindow()
                window.cfg['mes']['upload'] = False
                window.show()
                app.processEvents()
                self.assertFalse(window.screen_mode.isVisible())
                window.station.setCurrentIndex(window.station.findData('screen'))
                window.device.addItem('POS', 'usb')
                self.assertTrue(window.screen_mode.isVisible())
                self.assertEqual(window.screen_mode.currentData(), 'auto')
                window.screen_mode.setCurrentIndex(window.screen_mode.findData('manual'))
                self.assertEqual(settings.value('screen_mode'), 'manual')
                window.start.click()
                try:
                    for index, color in enumerate(SCREEN_COLORS):
                        self.wait_for(window.yes.isVisible)
                        self.assertFalse(window.screen_mode.isEnabled())
                        self.assertFalse(window.scan.isVisible())
                        self.assertIn(color, window.prompt.text())
                        self.assertEqual(self.device.command.call_count, index + 1)
                        window.yes.click()
                        window.yes.click()  # A queued duplicate click must not approve the next color.
                    self.wait_for(window.scan.isVisible)
                    self.device.command.assert_called_with('end')
                    window.scan.setText('POS1234')
                    window.scanned()
                    self.wait_for(lambda: not window.job)
                    self.assertTrue(window.report.passed)
                    self.assertTrue(window.screen_mode.isEnabled())
                    store.return_value.save.assert_called_once()
                finally:
                    if window.job:
                        window.job.cancel.set()
                        self.wait_for(lambda: not window.job)
                    window.close()
