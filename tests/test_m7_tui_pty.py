"""真实伪终端冒烟：TUI 在真 TTY 里的行为（**默认跳过**，显式执行）。

为什么需要它：Textual 的测试驱动（``run_test()`` / ``pilot.press``）逐键等待，测不出
"一次读入一串字节"的时序——``enter`` 绑定在按键冒泡到屏幕之后才触发，手快 / 粘贴 /
连按回车时两条命令会被拼成一行（``/snapshot`` + ``/exit`` → 未知命令 ``/snapshot/exit``，
``/exit`` 失效）。这类缺陷只有在真实 pty 里才暴露。

显式执行：

    METEOR_PTY_SMOKE=1 pdm run pytest -q tests/test_m7_tui_pty.py

每个用例起一个 ``python -m meteor``（不带 ``-p``）子进程，stdin / stdout 接到伪终端，
对着 ``FakeModel`` 跑。等待一律用 ``select`` + 单调时钟，不靠 sleep 猜时序。
"""

from __future__ import annotations

import os
import re
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from meteor.context import read_events_readonly, validate_log
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies, parse_script

fcntl = pytest.importorskip("fcntl")
pty = pytest.importorskip("pty")
termios = pytest.importorskip("termios")

pytestmark = pytest.mark.skipif(
    not os.environ.get("METEOR_PTY_SMOKE"),
    reason="真实伪终端冒烟：METEOR_PTY_SMOKE=1 pdm run pytest -q tests/test_m7_tui_pty.py",
)

#: 终端控制序列（CSI / OSC / 单字符转义），剥掉之后才能在输出里找文字。
_ANSI = re.compile(
    r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]"
    + r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    + r"|\x1b[()][B0]"
    + r"|\x1b[=>78MDEHc]"
)

_ANSWER = "假模型回答：你好。"


def _flat(data: bytes) -> str:
    """剥掉控制序列与空白后的屏幕文字（Textual 逐格写控制序列，文字本身连续）。"""
    text = _ANSI.sub("", data.decode("utf-8", "replace"))
    return re.sub(r"\s+", "", text)


class _Term:
    """一个接在伪终端上的 ``meteor`` 子进程（不带 ``-p``）。"""

    def __init__(self, argv: list[str]) -> None:
        self._master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        env = dict(os.environ)
        env.update(TERM="xterm-256color", COLUMNS="120", LINES="40")
        env.pop("DEEPSEEK_API_KEY", None)
        env.pop("METEOR_API_KEY", None)
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
            # 让子进程把这台伪终端当控制终端（Textual 之后的按键 / 尺寸查询都靠它）
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
        )
        os.close(slave)
        self.buf = bytearray()

    def _read_once(self, timeout: float = 0.2) -> bool:
        ready, _, _ = select.select([self._master], [], [], timeout)
        if not ready:
            return False
        try:
            chunk = os.read(self._master, 65536)
        except OSError:
            return False
        if not chunk:
            return False
        self.buf.extend(chunk)
        return True

    def pump(self, until: str, timeout: float = 25.0) -> bool:
        """读到屏幕文字里出现 ``until`` 为止；子进程提前退出则返回 ``False``。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._read_once()
            if until in _flat(bytes(self.buf)):
                return True
            if self.proc.poll() is not None:
                break
        return until in _flat(bytes(self.buf))

    def send(self, data: bytes) -> None:
        os.write(self._master, data)

    def wait_exit(self, timeout: float = 12.0) -> int | None:
        """等子进程退出并返回退出码；超时则杀掉并返回 ``None``。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.proc.poll() is None:
            self._read_once()
        code = self.proc.poll()
        if code is None:
            self.proc.kill()
            self.proc.wait()
        else:
            while self._read_once(0.2):
                pass
        return code

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    @property
    def text(self) -> str:
        return _flat(bytes(self.buf))


def _argv(base_url: str, tmp_path: Path) -> list[str]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    # 状态目录必须在工作区之外（宪法层约定：会话日志 / 快照不落在工作区里）
    return [
        sys.executable, "-m", "meteor",
        "--base-url", base_url,
        "--workspace", str(workspace),
        "--state-dir", str(tmp_path / "state"),
    ]


def _log_problems(tmp_path: Path) -> list[str]:
    problems: list[str] = []
    for path in sorted((tmp_path / "state").rglob("*.jsonl")):
        events, _warnings = read_events_readonly(path)
        problems.extend(validate_log(events))
    return problems


def _start(fake: FakeModel, tmp_path: Path) -> _Term:
    term = _Term(_argv(fake.base_url, tmp_path))
    assert term.pump("F1"), "TUI 没有在伪终端里起来（页脚应显示 F1 批准 / F2 拒绝）"
    return term


def test_two_lines_in_one_burst_are_submitted_separately(tmp_path: Path) -> None:
    """一次读入 ``/help`` + ``/snapshot``：两行各自提交，各自的输出都上屏。"""
    with FakeModel(parse_replies([{"text": _ANSWER}])) as fake:
        term = _start(fake, tmp_path)
        term.send(b"/help\r/snapshot\r")
        assert term.pump("显示本帮助"), "第一行 /help 的输出没有上屏"
        assert term.pump("status=idle"), "第二行 /snapshot 的输出没有上屏"
        assert "未知命令" not in term.text, "两行被拼成了一行"
        term.send(b"/exit\r")
        code = term.wait_exit()
    assert code == 0


def test_exit_in_a_burst_still_exits(tmp_path: Path) -> None:
    """一次读入 ``/snapshot`` + ``/exit``：第二行是退出命令，不能被并进第一行。"""
    with FakeModel(parse_replies([{"text": _ANSWER}])) as fake:
        term = _start(fake, tmp_path)
        term.send(b"/snapshot\r/exit\r")
        code = term.wait_exit()
    assert code == 0, f"退出码 {code}；屏幕文字尾部：{term.text[-300:]}"
    assert "未知命令" not in term.text, "/exit 被并进了上一行"


def test_turn_runs_and_input_state_ctrl_c_does_not_exit(tmp_path: Path) -> None:
    """真实一轮对话 + 输入态 Ctrl-C 清空当前行（不退出），``/exit`` 正常退出。"""
    with FakeModel(parse_replies([{"text": _ANSWER}])) as fake:
        term = _start(fake, tmp_path)
        term.send("你好\r".encode())
        assert term.pump(_ANSWER), "模型回答没有出现在屏幕上"
        term.send(b"\x03")
        assert term.pump("已清空当前输入"), "输入态 Ctrl-C 应清空输入并给出提示"
        assert term.alive, "输入态 Ctrl-C 不能退出"
        term.send(b"/exit\r")
        code = term.wait_exit()
    assert code == 0
    assert _log_problems(tmp_path) == []


def test_running_turn_ctrl_c_cancels_then_exit(tmp_path: Path) -> None:
    """运行态 Ctrl-C：协作取消当前轮（留 ``agent_cancelled``），界面留在会话里。"""
    script = parse_script(
        [{"type": "fault", "fault": "timeout", "seconds": 15}, {"text": "不该到这里"}]
    )
    with FakeModel(script) as fake:
        term = _start(fake, tmp_path)
        term.send("慢一点\r".encode())
        assert term.pump("运行中"), "这一轮没有真正开始（树面板应显示运行中）"
        term.send(b"\x03")
        assert term.pump("已请求取消当前轮"), "运行态第一次 Ctrl-C 应请求协作取消"
        assert term.pump("已取消", 12.0), "轮次应被取消并显示"
        assert term.alive, "取消后界面留在会话里"
        term.send(b"/exit\r")
        code = term.wait_exit()
    assert code == 0
    kinds = [
        event.event_type
        for path in sorted((tmp_path / "state").rglob("*.jsonl"))
        for event in read_events_readonly(path)[0]
    ]
    assert "agent_cancelled" in kinds, "取消要如实记进日志"
    assert _log_problems(tmp_path) == []


def test_stdout_not_a_tty_refuses_with_exit_code_2(tmp_path: Path) -> None:
    """stdin 是终端、stdout 不是：明确拒绝并给出路（退出码 2），不进入 Textual。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with FakeModel(parse_replies([{"text": _ANSWER}])) as fake:
        master, slave = pty.openpty()
        env = dict(os.environ, TERM="xterm-256color")
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "meteor",
                "--base-url", fake.base_url,
                "--workspace", str(workspace),
                "--state-dir", str(tmp_path / "state"),
            ],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        os.close(slave)
        out, err = proc.communicate(timeout=60)
        os.close(master)
    text = _flat(out + err)
    assert proc.returncode == 2
    assert "标准输出不是终端" in text and "-p" in text
