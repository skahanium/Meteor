"""前端层（app/）：只订阅事件流，不读核心内部状态（ADR-0011）。

两个独立消费者（ADR-0011）：
* ``json_mode``：逐行输出自描述 JSONL 事件，供脚本、管道与测试消费；
* ``tui``：基于 Textual 的交互式终端界面（M7-12 起替代已退役的 REPL）。

另有 ``stream_render``：``-p`` 单次任务模式把事件流打印到终端。
``json_mode`` 不导入 ``tui``，因此在无终端环境（CI、管道）下不会加载 Textual。
"""

from meteor.app.json_mode import JsonEventWriter, run_json_mode
from meteor.app.turn import run_turn_with_sigint

__all__ = ["JsonEventWriter", "run_json_mode", "run_turn_with_sigint"]
