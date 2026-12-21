"""前端层（app/）：只订阅事件流，不读核心内部状态（ADR-0011）。

M1 提供两个独立消费者：
* ``json_mode``：逐行输出自描述 JSONL 事件，供脚本、管道与测试消费；
* ``repl``：基于 ``prompt-toolkit`` 与 ``rich`` 的交互式终端界面。

两者共享 ``turn.run_turn_with_sigint``（Ctrl-C → 协作取消），但 ``json_mode``
不导入 ``repl``，因此在无终端环境（CI、管道）下不会加载 ``prompt_toolkit``。
"""

from meteor.app.json_mode import JsonEventWriter, run_json_mode
from meteor.app.turn import run_turn_with_sigint

__all__ = ["JsonEventWriter", "run_json_mode", "run_turn_with_sigint"]
