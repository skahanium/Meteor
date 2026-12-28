"""核心原语：``bash``（ADR-0016）。

通用逃生舱与自造工具（L1/L2）的底座。核心工程保障：

* **跨平台委托**：命令构造与杀进程树全部委托给 ``ShellProvider``；
* **取消与超时双触发**：运行期并行监听 ``ctx.cancel.wait()`` 与超时上限，
  任一触发立刻杀整棵进程树（不残留孤儿进程、不锁死 stdout/stderr 管道）；
* **清晰返回**：合并 stdout/stderr，非零退出码标 ``is_error=True`` 并附带退出码；
* **两层拦截各管一段**（M6-3）：收窄（``child_env`` 白名单）是第一道——"没给的东西
  就用不了"；操作系统沙箱是第二道——"给了的也不许越界用"。沙箱不可用时原样执行，
  **降级不是失败**。
"""

from __future__ import annotations

import asyncio
from typing import Any

from meteor.cancel import CancelError
from meteor.tools.base import Tool, ToolAccess, ToolContext, ToolResult
from meteor.tools.shell import ShellProvider, apply_sandbox, default_shell_provider

__all__ = [
    "DEFAULT_BASH_TIMEOUT",
    "MAX_BASH_TIMEOUT",
    "MAX_GRANT_ITEMS",
    "BASH_SCHEMA",
    "make_bash_tool",
]

DEFAULT_BASH_TIMEOUT = 60.0
MAX_BASH_TIMEOUT = 600.0
#: 单次命令最多申请多少个越界值——人只该为少数几个具体值点头。
MAX_GRANT_ITEMS = 8

#: 越界被第 2 级（操作系统沙箱）拒绝时，输出里常见的字样（小写匹配）。
#: Seatbelt 的拒绝表现为 ``Operation not permitted`` / ``Permission denied``；
#: 结构性违规（缺放行项）会让进程直接被信号杀死（``returncode < 0``）。
_SANDBOX_DENIAL_MARKERS: tuple[str, ...] = (
    "operation not permitted",
    "permission denied",
    "sandbox-exec",
)

#: 第 3 级（隔离环境）下常见的拒绝字样——容器 / 微虚拟机的拒绝输出不一定是 Seatbelt
#: 那三种（M7-14：只报告、不谎报后端）。
_ISOLATION_DENIAL_MARKERS: tuple[str, ...] = (
    "operation not permitted",
    "permission denied",
    "access denied",
    "read-only file system",
)

#: 沙箱拒绝时给模型的说明——与判定拒绝同款（可读、说清"这不是命令写错了"）。
#: 三种文案：有申请通道的档位告诉模型"可以申请授权"，只读档位如实说"申请也不会放行写"
#: ——后者若也写"可以申请"，模型就会白跑一轮审批（M6-5）。
#: ``{phrase}`` / ``{enforcer}`` 由实际生效的级别与后端填（**不能写死 macOS Seatbelt**：
#: 第 3 级在隔离环境里跑，说成 Seatbelt 就是谎报）。
_SANDBOX_HINT = (
    "提示：{phrase}——"
    "工作区与本次获批路径之外的读写、未获批的网络都会被{enforcer}直接拒绝。"
    "这不是命令写错了。如果你确实需要访问那个路径或主机，"
    "请在调用 bash 时用 grant_paths / grant_hosts 列出**具体值**申请一次性授权"
    "（只对这一次调用有效）；否则请改用边界内的做法。"
)
_SANDBOX_HINT_READ_ONLY = (
    "提示：{phrase}，当前档位为 read-only——"
    "只读由{enforcer}强制，写操作一律被拒绝。**申请授权也不会放行写**"
    "（只读档位不开放写的申请通道）；请改用只读的做法。"
)
_SANDBOX_HINT_WRITE_ISOLATED = (
    "提示：{phrase}，当前智能体启用了写隔离——"
    "只能写自己的隔离目录（默认档 .meteor/agents/<agent_id>/，工程档 .meteor/worktrees/<agent_id>/），"
    "主工作区与其余路径只读。这是写隔离的预期行为；产物由父智能体审查后合并。"
)


def _level_of(sandbox: Any) -> int:
    """提供者的实际级别——拿不到就按第 1 级（保守：宁可不提示，也不谎称有沙箱）。"""
    level = getattr(sandbox, "level", 1)
    return level if isinstance(level, int) and not isinstance(level, bool) else 1


def _backend_phrase(sandbox: Any) -> tuple[str, str]:
    """``(在哪一层哪个后端里跑, 谁在强制)``——提示文案的第一句必须与实际一致。"""
    level = _level_of(sandbox)
    name = str(getattr(sandbox, "name", "") or "未知后端")
    if level >= 3:
        return f"本次命令在隔离环境内执行（{name}）", "隔离环境"
    if name == "seatbelt":
        return "本次命令在操作系统沙箱内执行（macOS Seatbelt）", "操作系统"
    return f"本次命令在操作系统沙箱内执行（{name}）", "操作系统"


def _sandbox_denial_hint(
    text: str,
    exit_code: int,
    *,
    sandbox: Any,
    read_only: bool = False,
    write_isolated: bool = False,
) -> str | None:
    """失败输出看起来像"被沙箱拒绝"时返回可读说明，否则 ``None``。

    只在**沙箱真的生效**时调用（第 1 级没有这回事，提示会是谎报）。
    ``read_only`` 为真时用只读档位的文案——不说"可以申请授权"，因为申请了也没用；
    ``write_isolated`` 为真时说明写隔离档：只能写私有目录，主工作区只读。
    文案里的"在哪一层、哪个后端"按 ``sandbox`` 实际填（第 2 级 Seatbelt / 第 3 级隔离环境）。
    """
    if read_only:
        template = _SANDBOX_HINT_READ_ONLY
    elif write_isolated:
        template = _SANDBOX_HINT_WRITE_ISOLATED
    else:
        template = _SANDBOX_HINT
    phrase, enforcer = _backend_phrase(sandbox)
    hint = template.format(phrase=phrase, enforcer=enforcer)
    if exit_code < 0:  # 被信号杀死——沙箱下常见于结构性违规
        return hint
    lowered = text.lower()
    markers = _ISOLATION_DENIAL_MARKERS if _level_of(sandbox) >= 3 else _SANDBOX_DENIAL_MARKERS
    if any(marker in lowered for marker in markers):
        return hint
    return None

BASH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "command": {
            "type": "string",
            "minLength": 1,
            "description": "要执行的 shell 命令（工作目录为当前工作区）",
        },
        "timeout": {
            "type": "number",
            "exclusiveMinimum": 0,
            "maximum": MAX_BASH_TIMEOUT,
            "description": f"超时秒数（默认 {int(DEFAULT_BASH_TIMEOUT)}，上限 {int(MAX_BASH_TIMEOUT)}）",
        },
        "grant_paths": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "maxItems": MAX_GRANT_ITEMS,
            "description": (
                "需要越界访问的具体文件路径（二段式授权）。每条命令都要人批准，"
                "批准只对这一次有效；宪法层路径（如 ~/.ssh）即使申请也会被拒绝。"
            ),
        },
        "grant_hosts": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "maxItems": MAX_GRANT_ITEMS,
            "description": (
                "需要访问的具体主机名（二段式授权）。批准的是具体主机，不是所有网络；"
                "且只在本次命令内有效。"
            ),
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}


def _format_output(stdout_bytes: bytes, stderr_bytes: bytes) -> str:
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    if stdout and stderr:
        sep = "" if stdout.endswith("\n") else "\n"
        return f"{stdout}{sep}[stderr]\n{stderr}"
    if stdout:
        return stdout
    if stderr:
        return f"[stderr]\n{stderr}"
    return "（无输出）"


async def _drain_after_kill(
    comm_task: asyncio.Task[tuple[bytes, bytes]],
) -> tuple[bytes, bytes]:
    """进程树被杀后短暂回收已缓冲输出并确保管道关闭，超时则直接取消读取任务。"""
    try:
        return await asyncio.wait_for(comm_task, timeout=0.5)
    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
        if not comm_task.done():
            comm_task.cancel()
            try:
                await comm_task
            except (asyncio.CancelledError, Exception):
                pass
        return b"", b""


def make_bash_tool(
    shell: ShellProvider | None = None,
    *,
    default_timeout: float = DEFAULT_BASH_TIMEOUT,
) -> Tool:
    """构造内置 ``bash`` 原语工具。"""
    provider = shell or default_shell_provider()

    async def execute(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ctx.cancel.raise_if_cancelled()
        command = str(args["command"])
        timeout = float(args.get("timeout", default_timeout))

        # 第 2 级（M6-3）：有沙箱且管道给了策略时包一层 ``sandbox-exec``；
        # 没有就原样执行——降级不是失败，行为与 M5 完全一致。
        sandbox = ctx.sandbox
        sandbox_meta: dict[str, Any] = {}
        sandboxed = False
        if sandbox is not None and ctx.sandbox_policy is not None:
            sandbox_meta = {"sandbox": sandbox.name, "sandbox_level": sandbox.level}
            # 只有第 2 级及以上**真的生效**时才能说"被操作系统沙箱拒绝"——
            # 第 1 级说这句就是谎报（ADR-0007 代价第三条）。第 3 级（隔离环境）
            # 比第 2 级更强，口径相同（">= 2"）。
            sandboxed = _level_of(sandbox) >= 2
        argv = apply_sandbox(provider.build_argv(command), sandbox, ctx.sandbox_policy)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=ctx.workspace,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # 收窄（ADR-0007 第 1 级）：只传白名单里的环境变量。
            # 不传 env 时子进程会继承 harness 的**全部**环境变量——包括 API key。
            # 沙箱是第二道，这一道不因沙箱生效而放松。
            env=provider.child_env(),
            **provider.spawn_kwargs(),
        )

        comm_task: asyncio.Task[tuple[bytes, bytes]] = asyncio.create_task(proc.communicate())
        cancel_task: asyncio.Task[str] = asyncio.create_task(ctx.cancel.wait())

        try:
            done, _pending = await asyncio.wait(
                {comm_task, cancel_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )

            # 1. 协作取消优先：立刻杀整棵进程树并向上抛 CancelError
            if cancel_task in done and comm_task not in done:
                reason = cancel_task.result()
                await provider.kill_process_tree(proc)
                await _drain_after_kill(comm_task)
                raise CancelError(reason)

            # 2. 超时：杀整棵进程树并把已有部分输出带回给模型
            if not done:
                cancel_task.cancel()
                await _silence_task(cancel_task)
                await provider.kill_process_tree(proc)
                out_bytes, err_bytes = await _drain_after_kill(comm_task)
                partial = _format_output(out_bytes, err_bytes)
                content = f"错误：命令执行超过 {timeout:g} 秒已超时并终止。\n{partial}"
                return ToolResult(
                    content=content,
                    is_error=True,
                    metadata={
                        "command": command,
                        "exit_code": None,
                        "timed_out": True,
                        "shell": provider.name,
                        **sandbox_meta,
                    },
                )

            # 3. 命令正常结束
            cancel_task.cancel()
            await _silence_task(cancel_task)
            stdout_bytes, stderr_bytes = comm_task.result()
            exit_code = proc.returncode if proc.returncode is not None else 0
            text = _format_output(stdout_bytes, stderr_bytes)
            if exit_code != 0:
                sep = "" if text.endswith("\n") else "\n"
                text = f"{text}{sep}[退出码：{exit_code}]"
                if sandboxed:
                    boundary = ctx.boundary
                    hint = _sandbox_denial_hint(
                        text, exit_code,
                        sandbox=sandbox,
                        read_only=boundary is not None and boundary.mode == "read-only",
                        write_isolated=(
                            boundary is not None
                            and boundary.write_root is not None
                            and boundary.mode != "read-only"
                        ),
                    )
                    if hint is not None:
                        text = f"{text}\n{hint}"

            return ToolResult(
                content=text,
                is_error=(exit_code != 0),
                metadata={
                    "command": command,
                    "exit_code": exit_code,
                    "timed_out": False,
                    "shell": provider.name,
                    **sandbox_meta,
                },
            )
        except asyncio.CancelledError:
            cancel_task.cancel()
            await _silence_task(cancel_task)
            await provider.kill_process_tree(proc)
            await _drain_after_kill(comm_task)
            raise
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
                await _silence_task(cancel_task)

    return Tool(
        name="bash",
        description=(
            "在工作区执行一条 shell 命令并返回 stdout 与 stderr。"
            "适合运行测试、搜索、Git 命令或临时脚本；常规读取单个文件请优先使用 read_file。"
        ),
        parameters=BASH_SCHEMA,
        execute=execute,
        # 诚实声明：无法静态解析一条自由文本命令会碰什么（ADR-0016）。
        # 判定因此走 ask / 二段式显式授权，而不是假装能靠字符串匹配放行。
        access=ToolAccess(action="exec", opaque=True),
    )


async def _silence_task(task: asyncio.Task[Any]) -> None:
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass
