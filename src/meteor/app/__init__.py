"""前端层（app/）：只订阅事件流，不读核心内部状态（ADR-0011）。

M1 提供两个独立消费者：
* ``json_mode``：逐行输出自描述 JSONL 事件，供脚本、管道与测试消费；
* ``repl``：基于 ``prompt-toolkit`` 与 ``rich`` 的交互式终端界面。
"""

from meteor.app.json_mode import JsonEventWriter, run_json_mode
from meteor.app.repl import ReplRenderer, run_repl

__all__ = ["JsonEventWriter", "run_json_mode", "ReplRenderer", "run_repl"]
