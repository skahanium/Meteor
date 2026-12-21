"""树形协作取消原语（CancelToken）的单元测试。"""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref

import pytest

from meteor.cancel import CancelError, CancelToken


class TestCancelBasics:
    def test_initial_state(self) -> None:
        token = CancelToken()
        assert token.is_cancelled is False
        assert token.reason is None
        token.raise_if_cancelled()

    def test_cancel_sets_state_and_is_idempotent(self) -> None:
        token = CancelToken()
        assert token.cancel("用户按下 Ctrl-C") is True
        assert token.is_cancelled is True
        assert token.reason == "用户按下 Ctrl-C"

        # 重复取消返回 False，且保留最初的原因。
        assert token.cancel("第二次取消") is False
        assert token.reason == "用户按下 Ctrl-C"

    def test_raise_if_cancelled(self) -> None:
        token = CancelToken()
        token.cancel("预算耗尽")
        with pytest.raises(CancelError) as exc_info:
            token.raise_if_cancelled()
        assert exc_info.value.reason == "预算耗尽"
        assert str(exc_info.value) == "预算耗尽"


class TestCancelTree:
    def test_parent_cancel_cascades_to_descendants(self) -> None:
        root = CancelToken()
        child = root.child()
        grandchild = child.child()

        root.cancel("根取消")

        assert child.is_cancelled is True
        assert child.reason == "根取消"
        assert grandchild.is_cancelled is True
        assert grandchild.reason == "根取消"

    def test_child_cancel_does_not_affect_parent_or_sibling(self) -> None:
        root = CancelToken()
        child_a = root.child()
        child_b = root.child()

        child_a.cancel("单个工具超时")

        assert child_a.is_cancelled is True
        assert root.is_cancelled is False
        assert child_b.is_cancelled is False

    def test_child_of_already_cancelled_parent_starts_cancelled(self) -> None:
        root = CancelToken()
        root.cancel("早就停了")

        child = root.child()
        assert child.is_cancelled is True
        assert child.reason == "早就停了"

    def test_short_lived_child_is_garbage_collected(self) -> None:
        """短命的工具子令牌结束后应自动回收，不能被父令牌强引用泄漏。"""
        root = CancelToken()
        child = root.child()
        ref = weakref.ref(child)
        del child
        gc.collect()
        assert ref() is None


class TestCancelCallbacks:
    def test_callback_fires_once_with_reason(self) -> None:
        token = CancelToken()
        seen: list[str] = []
        token.on_cancel(seen.append)

        token.cancel("停止")
        token.cancel("再停")

        assert seen == ["停止"]

    def test_callback_fires_immediately_when_already_cancelled(self) -> None:
        token = CancelToken()
        token.cancel("已停")
        seen: list[str] = []
        token.on_cancel(seen.append)
        assert seen == ["已停"]

    def test_unsubscribe_prevents_callback(self) -> None:
        token = CancelToken()
        seen: list[str] = []
        unsubscribe = token.on_cancel(seen.append)
        unsubscribe()
        unsubscribe()  # 重复反注册安全

        token.cancel("停止")
        assert seen == []

    def test_callback_error_still_cascades_and_runs_remaining_callbacks(self) -> None:
        root = CancelToken()
        child = root.child()
        seen: list[str] = []

        def boom(_reason: str) -> None:
            raise RuntimeError("回调出错")

        root.on_cancel(boom)
        root.on_cancel(seen.append)

        with pytest.raises(RuntimeError, match="回调出错"):
            root.cancel("崩了也要传播")

        assert root.is_cancelled is True
        assert child.is_cancelled is True
        assert child.reason == "崩了也要传播"
        assert seen == ["崩了也要传播"]


class TestCancelAsyncWait:
    async def test_wait_unblocks_on_cancel(self) -> None:
        token = CancelToken()

        async def trigger() -> None:
            await asyncio.sleep(0.01)
            token.cancel("异步取消")

        task = asyncio.create_task(trigger())
        reason = await asyncio.wait_for(token.wait(), timeout=1.0)
        await task
        assert reason == "异步取消"

    async def test_wait_returns_immediately_if_already_cancelled(self) -> None:
        token = CancelToken()
        token.cancel("立即返回")
        reason = await asyncio.wait_for(token.wait(), timeout=0.1)
        assert reason == "立即返回"

    async def test_multiple_waiters_all_wake_up(self) -> None:
        token = CancelToken()
        waiters = [asyncio.create_task(token.wait()) for _ in range(3)]
        await asyncio.sleep(0)
        token.cancel("广播唤醒")
        results = await asyncio.wait_for(asyncio.gather(*waiters), timeout=1.0)
        assert results == ["广播唤醒", "广播唤醒", "广播唤醒"]


class TestCancelEdgeCases:
    def test_empty_reason_normalizes_consistently(self) -> None:
        token = CancelToken()
        token.cancel("")
        assert token.reason == "cancelled"

    def test_child_callback_error_does_not_block_sibling_or_parent_callbacks(self) -> None:
        root = CancelToken()
        child_a = root.child()
        child_b = root.child()
        seen: list[str] = []

        def boom(_reason: str) -> None:
            raise RuntimeError("子节点回调失败")

        child_a.on_cancel(boom)
        child_b.on_cancel(lambda r: seen.append(f"child_b:{r}"))
        root.on_cancel(lambda r: seen.append(f"root:{r}"))

        with pytest.raises(RuntimeError, match="子节点回调失败"):
            root.cancel("全局取消")

        assert child_a.is_cancelled is True
        assert child_b.is_cancelled is True
        assert seen == ["child_b:全局取消", "root:全局取消"]

    async def test_cancel_from_worker_thread_wakes_wait(self) -> None:
        token = CancelToken()

        def trigger() -> None:
            token.cancel("跨线程取消")

        waiter = asyncio.create_task(token.wait())
        await asyncio.sleep(0.01)
        thread = threading.Thread(target=trigger)
        thread.start()
        reason = await asyncio.wait_for(waiter, timeout=1.0)
        thread.join(timeout=1.0)
        assert reason == "跨线程取消"
