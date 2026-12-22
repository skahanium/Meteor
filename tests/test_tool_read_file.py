"""核心原语 read_file 的单元测试与管道集成测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meteor.cancel import CancelError, CancelToken
from meteor.tools import (
    ToolContext,
    ToolRegistry,
    execute_tool_call,
    make_read_file_tool,
)
from meteor.types import ToolCallBlock


def make_ctx(workspace: Path, cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(agent_id="root", workspace=workspace, cancel=cancel or CancelToken())


async def call_read(
    workspace: Path,
    args: dict[str, object],
    *,
    cancel: CancelToken | None = None,
    max_output_chars: int = 20_000,
):
    registry = ToolRegistry((make_read_file_tool(),))
    call = ToolCallBlock(
        id="call_read_1",
        name="read_file",
        arguments_raw=json.dumps(args, ensure_ascii=False),
    )
    return await execute_tool_call(
        call,
        registry,
        make_ctx(workspace, cancel=cancel),
        max_output_chars=max_output_chars,
    )


class TestReadFileBasics:
    async def test_reads_relative_utf8_file_with_line_numbers_and_metadata(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "notes.md"
        target.write_text("牛奶\n鸡蛋\n咖啡豆\n", encoding="utf-8")

        result = await call_read(tmp_path, {"path": "notes.md"})
        assert result.is_error is False
        assert "notes.md | 行 1-3 / 共 3 行" in result.content
        assert "   1 | 牛奶" in result.content
        assert "   2 | 鸡蛋" in result.content
        assert "   3 | 咖啡豆" in result.content
        assert "后方还有" not in result.content
        # metadata["path"] 自 M2-1 起是 Path 对象（供 M4 活锁检测跨平台比较）
        assert result.metadata is not None
        assert result.metadata == {
            "path": target.resolve(),
            "offset": 1,
            "limit": 200,
            "start_line": 1,
            "end_line": 3,
            "total_lines": 3,
        }
        assert isinstance(result.metadata["path"], Path)

    async def test_reads_absolute_path_and_paginates(self, tmp_path: Path) -> None:
        target = tmp_path / "lines.txt"
        target.write_text("\n".join(f"line-{i}" for i in range(1, 11)) + "\n", encoding="utf-8")

        page1 = await call_read(tmp_path, {"path": str(target), "offset": 3, "limit": 4})
        assert page1.is_error is False
        assert "行 3-6 / 共 10 行" in page1.content
        assert "   3 | line-3" in page1.content
        assert "   6 | line-6" in page1.content
        assert "line-2" not in page1.content
        assert "line-7" not in page1.content
        assert "后方还有 4 行，可传 offset=7 继续读取" in page1.content
        assert page1.metadata is not None
        assert page1.metadata["start_line"] == 3
        assert page1.metadata["end_line"] == 6

    async def test_empty_file_returns_clear_message(self, tmp_path: Path) -> None:
        (tmp_path / "empty.txt").write_text("", encoding="utf-8")
        result = await call_read(tmp_path, {"path": "empty.txt"})
        assert result.is_error is False
        assert "空文件" in result.content
        assert result.metadata is not None
        assert result.metadata["total_lines"] == 0

    async def test_invalid_utf8_bytes_decoded_with_replacement(self, tmp_path: Path) -> None:
        (tmp_path / "latin.txt").write_bytes(b"ok\n\xff\xfe\nend\n")
        result = await call_read(tmp_path, {"path": "latin.txt"})
        assert result.is_error is False
        assert "ok" in result.content
        assert "end" in result.content


class TestReadFileErrors:
    async def test_missing_file(self, tmp_path: Path) -> None:
        result = await call_read(tmp_path, {"path": "missing.py"})
        assert result.is_error is True
        assert "不存在" in result.content

    async def test_directory_rejected(self, tmp_path: Path) -> None:
        subdir = tmp_path / "pkg"
        subdir.mkdir()
        result = await call_read(tmp_path, {"path": "pkg"})
        assert result.is_error is True
        assert "目录" in result.content

    async def test_binary_file_rejected(self, tmp_path: Path) -> None:
        binary = tmp_path / "image.bin"
        binary.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        result = await call_read(tmp_path, {"path": "image.bin"})
        assert result.is_error is True
        assert "二进制" in result.content
        assert result.metadata is not None
        assert result.metadata["binary"] is True

    async def test_offset_past_eof(self, tmp_path: Path) -> None:
        (tmp_path / "short.txt").write_text("a\nb\n", encoding="utf-8")
        result = await call_read(tmp_path, {"path": "short.txt", "offset": 5})
        assert result.is_error is True
        assert "超出文件总行数" in result.content

    async def test_invalid_schema_args_blocked_by_pipeline(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
        r1 = await call_read(tmp_path, {"path": "a.txt", "offset": 0})
        assert r1.is_error is True and "$.offset" in r1.content

        r2 = await call_read(tmp_path, {"path": "a.txt", "limit": True})
        assert r2.is_error is True and "$.limit" in r2.content

        r3 = await call_read(tmp_path, {"path": "a.txt", "extra": 1})
        assert r3.is_error is True and "$.extra" in r3.content

    async def test_cancelled_token_raises_cancel_error(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
        token = CancelToken()
        token.cancel("停止读文件")
        with pytest.raises(CancelError, match="停止读文件"):
            await call_read(tmp_path, {"path": "a.txt"}, cancel=token)
