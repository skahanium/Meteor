"""测试全局夹具：隔离会话状态目录，防止测试污染本机 ~/.local/state/meteor。"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_session_state_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """把默认的 XDG_STATE_HOME / LOCALAPPDATA 指到独立临时目录。

    不带 ``--state-dir`` 的 CLI 测试（如 ``test_app_cli.py`` 与子进程测试）
    会在运行时自动落盘会话；若不隔离，每次跑 pytest 都会把真实用户的
    ``~/.local/state/meteor/sessions`` 塞满临时测试会话。
    使用与 ``tmp_path`` 独立的父目录，同时避免触发"状态目录在工作区之内"的宪法层拒绝。
    """
    isolated = tmp_path_factory.mktemp("meteor-state")
    monkeypatch.setenv("XDG_STATE_HOME", str(isolated))
    monkeypatch.setenv("LOCALAPPDATA", str(isolated))
