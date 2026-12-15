"""可独立启动，也可由统一工具选择页延迟导入。"""
import sys


def main():
    from PyQt5.QtWidgets import QApplication, QMessageBox
    from .gui.main_window import MainWindow
    app = QApplication.instance() or QApplication(sys.argv)
    try:
        from .gui.login_dialog import choose_storage
        storage = choose_storage()
        if storage is None:
            return 0
        window = MainWindow(storage)
    except Exception as exc:
        from .infrastructure.local_logs import application_logger
        try:
            application_logger().exception('主控老化工具启动失败')
        except OSError:
            pass  # 日志目录不可写时仍须显示原始启动错误。
        QMessageBox.critical(None, '主控老化工具启动失败', str(exc))
        return 1
    window.show()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
