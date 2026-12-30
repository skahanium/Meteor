"""API Key 与配置档案的安全存储（ADR-0027）。

命名配置档案（profile）= 名字 + 密钥 + 可选的 ``base_url`` / ``model``。密钥默认写进
**系统钥匙串**（macOS Keychain / Windows Credential Manager / Linux Secret Service），
钥匙串不可用时（或显式要求 ``file``）回退到 ``~/.config/meteor/keys.toml`` 的
``[secrets]`` 表——该文件创建即 ``0600``、原子写入、拒绝符号链接。

安全不变量：

* 密钥只出现在钥匙串条目 / 0600 文件 / ``ChatCompletionsProvider`` 的请求头里；
  ``KeyProfile`` 只有指纹（sha256 前 8 位），``ProfileSettings`` 的 ``repr`` 不显示密钥；
* 任何错误消息都不包含密钥内容；
* 本模块**不依赖任何 ``meteor.*`` 模块**（只标准库 + 惰性导入 ``keyring``）——
  配置层、CLI 与 TUI 都可以复用它，架构守卫也会检查这一条。

macOS 上优先用 ``/usr/bin/security`` 读写钥匙串：写入时用 ``-T <当前解释器>`` 与
``-T /usr/bin/security`` 信任当前解释器与 security 命令本身，之后读取不再反复弹授权框；
密码通过伪终端提示输入（绝不进 argv / 进程列表）。钥匙串命令失败或超时时按
"钥匙串不可用"处理，``auto`` 模式回退到 0600 文件并在结果里如实说明原因。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pty
import re
import select
import stat
import subprocess
import sys
import tempfile
import termios
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "BackendError",
    "CredentialsError",
    "KeyProfile",
    "KeysStore",
    "ProfileSettings",
    "RemoveResult",
    "SecretBackend",
    "SetResult",
    "default_keys_path",
    "fingerprint_secret",
    "validate_profile_name",
    "validate_secret",
]

#: ``keys.toml`` 的格式版本。
KEYS_VERSION = 1
#: 钥匙串里的 service 名（与 account ``api_key:<profile>`` 配对）。
KEYRING_SERVICE = "meteor"
#: 钥匙串账户名前缀。
_ACCOUNT_PREFIX = "api_key:"
#: macOS 系统钥匙串命令行工具。
_SECURITY_CLI = "/usr/bin/security"
#: 允许的配置档案名：避免路径分隔符、空白与钥匙串账户注入。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: 写进 ``keys.toml`` 的存储类型。
_STORAGES = ("keyring", "file")
#: 调用方请求的存储类型（``auto`` = 先试钥匙串，失败回退文件）。
_REQUESTED_STORAGES = ("auto", "keyring", "file")
_PROFILE_KEYS = ("name", "storage", "base_url", "model", "fingerprint", "updated")


class CredentialsError(Exception):
    """密钥存储或配置档案操作失败（消息绝不包含密钥内容）。"""


class BackendError(CredentialsError):
    """系统钥匙串不可用或操作失败。"""


def default_keys_path(env: Mapping[str, str] | None = None) -> Path:
    """配置档案文件位置：``METEOR_KEYS_PATH`` 优先，否则 ``~/.config/meteor/keys.toml``。"""
    environ = os.environ if env is None else env
    raw = environ.get("METEOR_KEYS_PATH", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "meteor" / "keys.toml"


def validate_profile_name(name: str) -> str:
    """校验配置档案名（``[A-Za-z0-9][A-Za-z0-9._-]{0,63}``）。"""
    cleaned = name.strip()
    if not _NAME_RE.match(cleaned):
        raise CredentialsError(
            f"配置档案名非法：{name!r}——只允许字母、数字、点、下划线与连字符，"
            + "且以字母或数字开头、最长 64 个字符"
        )
    return cleaned


def validate_secret(secret: str) -> str:
    """校验 API Key：非空，且不含空白或控制字符（防 HTTP 头注入）。"""
    cleaned = secret.strip()
    if not cleaned:
        raise CredentialsError("API Key 不能为空")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in cleaned):
        raise CredentialsError("API Key 不能包含空白或控制字符")
    return cleaned


def _clean_base_url(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise CredentialsError("base_url 不能为空（要清除已有值请使用 /keys set 的对应操作）")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in cleaned):
        raise CredentialsError("base_url 不能包含空白或控制字符")
    return cleaned.rstrip("/")


def _clean_model(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise CredentialsError("model 不能为空")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in cleaned):
        raise CredentialsError("model 不能包含空白或控制字符")
    return cleaned


def fingerprint_secret(secret: str) -> str:
    """密钥指纹（sha256 前 8 位十六进制）——只用于识别，不泄露密钥。"""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:8]


def _account(name: str) -> str:
    return f"{_ACCOUNT_PREFIX}{name}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class KeyProfile:
    """一个配置档案的元信息（**不含密钥**）。"""

    name: str
    base_url: str | None = None
    model: str | None = None
    storage: str = "keyring"
    fingerprint: str = ""
    updated: str = ""


@dataclass(frozen=True)
class ProfileSettings:
    """解析后的生效档案：元信息 + 密钥（``repr`` 不显示密钥）。"""

    name: str
    api_key: str = field(default="", repr=False)
    base_url: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class SetResult:
    """``set_profile`` 的结果：新档案元信息、回退原因与警告。"""

    profile: KeyProfile
    fallback_reason: str = ""
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RemoveResult:
    """``remove_profile`` 的结果：删除的档案名与可能的残留警告。"""

    name: str
    warnings: tuple[str, ...] = ()


class SecretBackend:
    """系统钥匙串后端接口（测试可注入假后端，绝不触碰真实钥匙串）。"""

    name = "keyring"

    def set_secret(self, account: str, secret: str) -> None:
        raise NotImplementedError

    def get_secret(self, account: str) -> str | None:
        raise NotImplementedError

    def delete_secret(self, account: str) -> None:
        raise NotImplementedError


class SecurityCliBackend(SecretBackend):
    """macOS ``/usr/bin/security`` 后端：``-T`` 信任当前解释器与 security 自身。

    密码经伪终端提示输入（不进 argv），写入前先删除旧条目（``-U`` 在已有条目上
    可能卡在授权提示，不用它）。
    """

    name = "keyring"

    def __init__(self, executable: str = _SECURITY_CLI, *, timeout: float = 15.0) -> None:
        self.executable = executable
        self.timeout = timeout

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self.executable, *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackendError(f"无法调用系统钥匙串命令：{type(exc).__name__}") from exc

    def get_secret(self, account: str) -> str | None:
        result = self._run(
            ["find-generic-password", "-s", KEYRING_SERVICE, "-a", account, "-w"]
        )
        if result.returncode == 0:
            value = result.stdout
            return value[:-1] if value.endswith("\n") else value
        if result.returncode == 44:  # errSecItemNotFound
            return None
        raise BackendError(
            f"读取系统钥匙串失败（退出码 {result.returncode}）——"
            + "请确认已解锁登录钥匙串，或改用 file 存储"
        )

    def delete_secret(self, account: str) -> None:
        result = self._run(
            ["delete-generic-password", "-s", KEYRING_SERVICE, "-a", account]
        )
        if result.returncode in (0, 44):
            return
        raise BackendError(
            f"删除系统钥匙串条目失败（退出码 {result.returncode}）——请确认已解锁登录钥匙串"
        )

    def set_secret(self, account: str, secret: str) -> None:
        # 先删旧条目：add-generic-password -U 在已有条目上可能卡在授权提示。
        self.delete_secret(account)
        argv = [
            self.executable,
            "add-generic-password",
            "-s",
            KEYRING_SERVICE,
            "-a",
            account,
            "-T",
            sys.executable,
            "-T",
            self.executable,
            "-w",
        ]
        self._add_via_pty(argv, secret)

    def _add_via_pty(self, argv: list[str], secret: str) -> None:
        master, slave = pty.openpty()
        proc: subprocess.Popen[bytes] | None = None
        try:
            # 双重保险：即使 security 自己不关回显，伪终端也不回显密码。
            try:
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
            except termios.error:
                pass

            def _setup() -> None:
                os.setsid()
                try:
                    fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                except OSError:
                    pass

            proc = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                preexec_fn=_setup,
            )
            os.close(slave)
            slave = -1
            payload = (secret + "\n").encode("utf-8")
            sent = 0
            seen = b""
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.1)
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    # 提示语可能被拆到多次 read 里：在累计缓冲上判断。
                    seen += chunk
                    if sent == 0 and b"password data for new item" in seen:
                        os.write(master, payload)
                        sent = 1
                    elif sent == 1 and b"retype password" in seen:
                        os.write(master, payload)
                        sent = 2
                if proc.poll() is not None:
                    break
            if proc.poll() is None:
                proc.kill()
                proc.wait()
                raise BackendError("系统钥匙串写入超时（可能弹出了系统授权对话框）")
            if proc.returncode != 0:
                raise BackendError(f"系统钥匙串写入失败（退出码 {proc.returncode}）")
        except OSError as exc:
            raise BackendError(f"无法与系统钥匙串命令交互：{type(exc).__name__}") from exc
        finally:
            if slave != -1:
                try:
                    os.close(slave)
                except OSError:
                    pass
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            try:
                os.close(master)
            except OSError:
                pass


class KeyringModuleBackend(SecretBackend):
    """``keyring`` 库后端（Windows Credential Manager / Linux Secret Service 等）。"""

    name = "keyring"

    def _module(self) -> Any:
        try:
            import keyring
        except Exception as exc:  # noqa: BLE001 —— 未安装或导入失败一律按不可用处理
            raise BackendError(f"keyring 库不可用：{type(exc).__name__}") from exc
        try:
            backend = keyring.get_keyring()
        except Exception as exc:  # noqa: BLE001
            raise BackendError(f"无法初始化系统钥匙串：{type(exc).__name__}") from exc
        label = type(backend).__module__ + "." + type(backend).__name__
        lowered = label.lower()
        if "fail" in lowered or "null" in lowered:
            raise BackendError("系统钥匙串不可用（没有可用的钥匙串后端）")
        return keyring

    def set_secret(self, account: str, secret: str) -> None:
        keyring = self._module()
        try:
            keyring.set_password(KEYRING_SERVICE, account, secret)
        except Exception as exc:  # noqa: BLE001
            raise BackendError(f"系统钥匙串写入失败：{type(exc).__name__}") from exc

    def get_secret(self, account: str) -> str | None:
        keyring = self._module()
        try:
            value = keyring.get_password(KEYRING_SERVICE, account)
        except Exception as exc:  # noqa: BLE001
            raise BackendError(f"读取系统钥匙串失败：{type(exc).__name__}") from exc
        return None if value is None else str(value)

    def delete_secret(self, account: str) -> None:
        keyring = self._module()
        try:
            keyring.delete_password(KEYRING_SERVICE, account)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if name == "PasswordDeleteError":
                return  # 条目本来就不存在：删除是幂等的
            raise BackendError(f"删除系统钥匙串条目失败：{name}") from exc


def default_keyring_backend() -> SecretBackend:
    """按平台选钥匙串后端：macOS 用 ``security`` CLI，其他平台用 ``keyring`` 库。"""
    if sys.platform == "darwin" and Path(_SECURITY_CLI).exists():
        return SecurityCliBackend()
    return KeyringModuleBackend()


@dataclass
class _Doc:
    """``keys.toml`` 的内存表示。"""

    profiles: list[dict[str, Any]] = field(default_factory=list)
    secrets: dict[str, str] = field(default_factory=dict)
    active: str = ""


def _check_file_permissions(path: Path) -> None:
    """POSIX 上要求 ``keys.toml`` 只有属主可读写（0600）；Windows 依赖用户 ACL。"""
    if os.name != "posix":
        return
    try:
        info = path.lstat()
    except OSError as exc:
        raise CredentialsError(f"无法检查配置档案文件 {path}：{exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise CredentialsError(f"配置档案文件 {path} 是符号链接，拒绝读取")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise CredentialsError(
            f"配置档案文件 {path} 权限过宽（{mode:04o}）——它可能含明文 API Key；"
            + f"请执行 chmod 600 {path} 后重试"
        )
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise CredentialsError(f"配置档案文件 {path} 不属于当前用户，拒绝读取")


def _toml_str(value: str) -> str:
    """把字符串渲染成合法的 TOML 基本字符串（JSON 转义是 TOML 基本字符串的子集）。"""
    return json.dumps(value, ensure_ascii=False)


def _render_doc(doc: _Doc) -> str:
    lines: list[str] = [f"version = {KEYS_VERSION}"]
    if doc.active:
        lines.append(f"active = {_toml_str(doc.active)}")
    lines.append("")
    for profile in doc.profiles:
        lines.append("[[profiles]]")
        for key in _PROFILE_KEYS:
            value = profile.get(key)
            if value is None:
                continue
            lines.append(f"{key} = {_toml_str(str(value))}")
        lines.append("")
    if doc.secrets:
        lines.append("[secrets]")
        for name in sorted(doc.secrets):
            lines.append(f"{name} = {_toml_str(doc.secrets[name])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_doc(raw: dict[str, Any], path: Path) -> _Doc:
    version = raw.get("version", KEYS_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != KEYS_VERSION:
        raise CredentialsError(
            f"配置档案文件 {path} 的 version={version!r} 不受支持（当前支持 {KEYS_VERSION}）"
        )
    active = raw.get("active", "")
    if not isinstance(active, str):
        raise CredentialsError(f"配置档案文件 {path} 的 active 必须是字符串")

    raw_profiles = raw.get("profiles", [])
    if not isinstance(raw_profiles, list):
        raise CredentialsError(f"配置档案文件 {path} 的 profiles 必须是 [[profiles]] 表数组")
    profiles: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_profiles, start=1):
        if not isinstance(item, dict):
            raise CredentialsError(f"配置档案文件 {path} 的第 {index} 个档案必须是表")
        unknown = sorted(str(key) for key in item if key not in _PROFILE_KEYS)
        if unknown:
            raise CredentialsError(
                f"配置档案文件 {path} 的第 {index} 个档案含未知字段：{', '.join(unknown)}"
            )
        name = item.get("name")
        if not isinstance(name, str):
            raise CredentialsError(f"配置档案文件 {path} 的第 {index} 个档案缺少 name")
        try:
            name = validate_profile_name(name)
        except CredentialsError as exc:
            raise CredentialsError(f"配置档案文件 {path}：{exc}") from exc
        if name in seen:
            raise CredentialsError(f"配置档案文件 {path} 的档案名 {name!r} 重复")
        seen.add(name)
        storage = item.get("storage", "keyring")
        if storage not in _STORAGES:
            raise CredentialsError(
                f"配置档案文件 {path} 的档案 {name!r} 的 storage={storage!r} 非法"
                + f"（可用：{'、'.join(_STORAGES)}）"
            )
        for key in ("base_url", "model", "fingerprint", "updated"):
            value = item.get(key)
            if value is not None and not isinstance(value, str):
                raise CredentialsError(
                    f"配置档案文件 {path} 的档案 {name!r} 的 {key} 必须是字符串"
                )
        profiles.append(
            {
                "name": name,
                "storage": storage,
                "base_url": item.get("base_url"),
                "model": item.get("model"),
                "fingerprint": item.get("fingerprint", ""),
                "updated": item.get("updated", ""),
            }
        )

    raw_secrets = raw.get("secrets", {})
    if not isinstance(raw_secrets, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw_secrets.items()
    ):
        raise CredentialsError(f"配置档案文件 {path} 的 [secrets] 必须是字符串到字符串的表")

    if active and active not in seen:
        raise CredentialsError(
            f"配置档案文件 {path} 的 active={active!r} 不在 profiles 里"
        )
    return _Doc(profiles=profiles, secrets=dict(raw_secrets), active=active)


def _read_doc(path: Path, *, missing_ok: bool) -> _Doc:
    if path.is_symlink():
        raise CredentialsError(f"配置档案文件 {path} 是符号链接，拒绝读取")
    if path.parent.is_symlink():
        raise CredentialsError(f"配置档案目录 {path.parent} 是符号链接，拒绝读取")
    if not path.exists():
        if missing_ok:
            return _Doc()
        raise CredentialsError(f"配置档案文件不存在：{path}")
    _check_file_permissions(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CredentialsError(f"无法读取配置档案文件 {path}：{exc}") from exc
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CredentialsError(f"配置档案文件 {path} 不是合法 TOML：{exc}") from exc
    if not isinstance(raw, dict):
        raise CredentialsError(f"配置档案文件 {path} 顶层必须是表")
    return _parse_doc(raw, path)


def _write_doc(path: Path, doc: _Doc) -> None:
    if path.is_symlink():
        raise CredentialsError(f"配置档案文件 {path} 是符号链接，拒绝写入")
    parent = path.parent
    if parent.is_symlink():
        raise CredentialsError(f"配置档案目录 {parent} 是符号链接，拒绝写入")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CredentialsError(f"无法创建配置档案目录 {parent}：{exc}") from exc
    payload = _render_doc(doc)
    fd = -1
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".keys.", suffix=".tmp", dir=str(parent))
        tmp_path = Path(tmp_name)
        os.chmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd = -1
        with fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as exc:
        raise CredentialsError(f"无法写入配置档案文件 {path}：{exc}") from exc
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


class KeysStore:
    """命名配置档案存储：元信息 + 文件密钥在 ``keys.toml``，其余密钥在系统钥匙串。

    Args:
        path: ``keys.toml`` 路径（缺省按 :func:`default_keys_path`）。
        backend: 注入的钥匙串后端（测试用假后端）；``None`` 时按平台选择。
        env: 读取 ``METEOR_KEYS_PATH`` / ``METEOR_KEY_BACKEND`` 的环境映射（测试用）。
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        backend: SecretBackend | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._explicit_path = path
        self._backend = backend
        self._env = env

    def _environ(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return default_keys_path(env=self._environ())

    def _load(self, *, missing_ok: bool = True) -> _Doc:
        return _read_doc(self.path, missing_ok=missing_ok)

    def _backend_or_default(self) -> SecretBackend:
        if self._backend is not None:
            return self._backend
        return default_keyring_backend()

    def _requested_storage(self, storage: str) -> str:
        if storage not in _REQUESTED_STORAGES:
            raise CredentialsError(
                f"storage={storage!r} 非法（可用：{'、'.join(_REQUESTED_STORAGES)}）"
            )
        env_value = self._environ().get("METEOR_KEY_BACKEND", "").strip().lower()
        if env_value and env_value not in _REQUESTED_STORAGES:
            raise CredentialsError(
                f"METEOR_KEY_BACKEND={env_value!r} 非法（可用：{'、'.join(_REQUESTED_STORAGES)}）"
            )
        if storage == "auto" and env_value in ("keyring", "file"):
            return env_value
        return storage

    def list_profiles(self) -> tuple[KeyProfile, ...]:
        doc = self._load()
        return tuple(
            KeyProfile(
                name=str(item["name"]),
                base_url=item.get("base_url"),
                model=item.get("model"),
                storage=str(item.get("storage", "keyring")),
                fingerprint=str(item.get("fingerprint", "")),
                updated=str(item.get("updated", "")),
            )
            for item in doc.profiles
        )

    @property
    def active(self) -> str:
        return self._load().active

    def has_profile(self, name: str) -> bool:
        return any(item["name"] == name for item in self._load().profiles)

    def get_profile(self, name: str) -> KeyProfile:
        cleaned = validate_profile_name(name)
        for profile in self.list_profiles():
            if profile.name == cleaned:
                return profile
        raise CredentialsError(f"配置档案不存在：{cleaned}")

    def get_secret(self, name: str) -> str:
        cleaned = validate_profile_name(name)
        doc = self._load()
        item = next((p for p in doc.profiles if p["name"] == cleaned), None)
        if item is None:
            raise CredentialsError(f"配置档案不存在：{cleaned}")
        if item.get("storage") == "file":
            secret = doc.secrets.get(cleaned)
            if not secret:
                raise CredentialsError(f"配置档案 {cleaned} 的文件密钥缺失或为空")
            return secret
        secret = self._backend_or_default().get_secret(_account(cleaned))
        if secret is None:
            raise CredentialsError(
                f"配置档案 {cleaned} 的密钥不在系统钥匙串中（可能已被删除）——"
                + f"请重新执行 meteor keys set {cleaned}"
            )
        return secret

    def set_profile(
        self,
        name: str,
        secret: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        storage: str = "auto",
        activate: bool = False,
    ) -> SetResult:
        cleaned_name = validate_profile_name(name)
        cleaned_secret = validate_secret(secret)
        cleaned_base_url = _clean_base_url(base_url) if base_url is not None else None
        cleaned_model = _clean_model(model) if model is not None else None
        requested = self._requested_storage(storage)

        doc = self._load()
        existing = next((p for p in doc.profiles if p["name"] == cleaned_name), None)
        if existing is not None:
            if cleaned_base_url is None:
                cleaned_base_url = existing.get("base_url")
            if cleaned_model is None:
                cleaned_model = existing.get("model")
        old_storage = existing.get("storage") if existing is not None else None

        fallback_reason = ""
        warnings: list[str] = []
        chosen = requested
        if requested in ("auto", "keyring"):
            try:
                self._backend_or_default().set_secret(_account(cleaned_name), cleaned_secret)
                chosen = "keyring"
            except CredentialsError as exc:
                if requested == "keyring":
                    raise
                fallback_reason = str(exc)
                chosen = "file"

        try:
            if chosen == "file":
                doc.secrets[cleaned_name] = cleaned_secret
            else:
                doc.secrets.pop(cleaned_name, None)
            profile: dict[str, Any] = {
                "name": cleaned_name,
                "storage": chosen,
                "base_url": cleaned_base_url,
                "model": cleaned_model,
                "fingerprint": fingerprint_secret(cleaned_secret),
                "updated": _utc_now(),
            }
            if existing is not None:
                doc.profiles[doc.profiles.index(existing)] = profile
            else:
                doc.profiles.append(profile)
            if activate or not doc.active:
                doc.active = cleaned_name
            _write_doc(self.path, doc)
        except BaseException:
            # 元信息没写成功：把刚写进钥匙串的新密钥清掉，避免留下孤儿条目。
            if chosen == "keyring" and old_storage != "keyring":
                try:
                    self._backend_or_default().delete_secret(_account(cleaned_name))
                except CredentialsError:
                    pass
            raise

        if old_storage == "keyring" and chosen == "file":
            try:
                self._backend_or_default().delete_secret(_account(cleaned_name))
            except CredentialsError as exc:
                warnings.append(f"旧钥匙串条目可能残留：{exc}")

        return SetResult(
            profile=KeyProfile(
                name=cleaned_name,
                base_url=cleaned_base_url,
                model=cleaned_model,
                storage=chosen,
                fingerprint=str(profile["fingerprint"]),
                updated=str(profile["updated"]),
            ),
            fallback_reason=fallback_reason,
            warnings=tuple(warnings),
        )

    def set_active(self, name: str) -> KeyProfile:
        cleaned = validate_profile_name(name)
        doc = self._load()
        if not any(item["name"] == cleaned for item in doc.profiles):
            available = "、".join(str(item["name"]) for item in doc.profiles) or "（无）"
            raise CredentialsError(f"配置档案不存在：{cleaned}（可用：{available}）")
        doc.active = cleaned
        _write_doc(self.path, doc)
        return self.get_profile(cleaned)

    def remove_profile(self, name: str) -> RemoveResult:
        cleaned = validate_profile_name(name)
        doc = self._load()
        item = next((p for p in doc.profiles if p["name"] == cleaned), None)
        if item is None:
            raise CredentialsError(f"配置档案不存在：{cleaned}")
        warnings: list[str] = []
        if item.get("storage") == "file":
            doc.secrets.pop(cleaned, None)
        else:
            try:
                self._backend_or_default().delete_secret(_account(cleaned))
            except CredentialsError as exc:
                warnings.append(f"钥匙串条目删除失败（可能残留）：{exc}")
        doc.profiles.remove(item)
        if doc.active == cleaned:
            doc.active = str(doc.profiles[0]["name"]) if doc.profiles else ""
        _write_doc(self.path, doc)
        return RemoveResult(name=cleaned, warnings=tuple(warnings))
