"""Stage the pinned ZSpace CLI and enroll it in a private NAS runtime directory."""
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import threading
import time
from urllib.parse import urlsplit

import requests


_FILENAME = "zspace-cli-v0.3.11-linux-x64"
_ORIGIN = "https://update.zenithspace.net/AgentToolkit/20261023/" + _FILENAME
_DIGEST = "97ed9ea7fdeb88129498838eac3493a546008d2ef4e20778fd4d5538016616a7"
_SIZE = 6956744


class NativeSetupError(ValueError):
    pass


def private_directory(path):
    folder = Path(path)
    folder.mkdir(mode=0o700, exist_ok=True)
    status = folder.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid() or status.st_mode & 0o077:
        raise ValueError("极空间授权目录应由本服务专用，且权限必须为私有。")
    return folder


def _verified(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size != _SIZE or
            stat.S_IMODE(info.st_mode) != 0o700):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest() == _DIGEST


def _combine(chunks, target):
    count = 0
    digest = hashlib.sha256()
    for chunk in chunks:
        count += len(chunk)
        if count > _SIZE:
            raise ValueError("官方下载文件超过固定版本的长度。")
        digest.update(chunk)
        target.write(chunk)
    if count != _SIZE or digest.hexdigest() != _DIGEST:
        raise ValueError("极空间 CLI 与官方版本校验信息不匹配。")
    target.flush()
    os.fchmod(target.fileno(), 0o700)
    os.fsync(target.fileno())


def ensure_cli(runtime_dir, source=None):
    """Return the exact verified Linux executable, staging it only if necessary."""
    folder = private_directory(runtime_dir)
    executable = folder / _FILENAME
    if _verified(executable):
        return executable

    with NamedTemporaryFile(dir=folder, prefix=".zspace-cli-", delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            if source:
                with Path(source).open("rb") as local:
                    _combine(iter(lambda: local.read(65536), b""), tmp)
            else:
                with requests.Session() as session:
                    session.trust_env = False
                    with session.get(_ORIGIN, timeout=(5, 12), allow_redirects=False,
                                     stream=True, headers={"Accept-Encoding": "identity"}) as response:
                        if response.status_code != 200:
                            raise ValueError("暂时无法取得极空间官方 CLI。")
                        _combine(response.iter_content(65536), tmp)
            os.replace(staged, executable)
        finally:
            staged.unlink(missing_ok=True)
    return executable


class NativeEnrollment:
    """An administrator-only, expiring wrapper around the real CLI stdin transaction."""

    def __init__(self, runtime_dir, setup_sha256, expires_at, profile="direct-pick-native", source=None):
        self.runtime_dir = Path(runtime_dir)
        self.executable = self.runtime_dir / _FILENAME
        self.cli_home = self.runtime_dir / "oauth"
        self.digest = setup_sha256 if isinstance(setup_sha256, str) else ""
        try:
            self.deadline = int(expires_at)
        except (TypeError, ValueError):
            self.deadline = 0
        self.profile = profile
        self.source = source
        self.lock = threading.Lock()
        self.process = None
        self.url = ""
        self.started = 0.0
        self.duration = 0
        self.completed = False
        self.attempts = 0

    def _check(self, secret):
        if (not re.fullmatch(r"[0-9a-f]{64}", self.digest) or time.time() >= self.deadline or
                not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,180}", secret) or
                not hmac.compare_digest(hashlib.sha256(secret.encode("ascii")).hexdigest(), self.digest)):
            raise NativeSetupError("原生下载授权入口未启用、已到期或验证信息无效。")

    def _args(self, action):
        return [str(self.executable), "--profile", self.profile, "--mode", "cloud", "--credential-store", "file", action]

    def _env(self):
        return {**os.environ, "ZSPACE_CLI_HOME": str(self.cli_home)}

    def _authorized(self):
        if not os.access(self.executable, os.X_OK):
            return False
        try:
            result = subprocess.run(self._args("status"), env=self._env(), capture_output=True, timeout=5)
            payload = json.loads(result.stdout)
            return result.returncode == 0 and payload.get("ok") is True and payload["data"].get("logged_in") is True
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.TimeoutExpired):
            return False

    @staticmethod
    def _authorization_event(process):
        deadline = time.monotonic() + 8
        data = bytearray()
        with selectors.DefaultSelector() as reader:
            reader.register(process.stdout, selectors.EVENT_READ)
            while b"\n" not in data and len(data) < 8192:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not reader.select(remaining):
                    break
                chunk = os.read(process.stdout.fileno(), 1024)
                if not chunk:
                    break
                data.extend(chunk)
        event = json.loads(data.partition(b"\n")[0])
        url = event.get("url") if isinstance(event, dict) and event.get("event") == "oauth_authorization" else None
        if not isinstance(url, str) or not url.isascii() or re.search(r"[\x00-\x20\x7f]", url):
            raise NativeSetupError("极空间 CLI 未提供可打开的官方授权链接。")
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc != "oauth.zconnect.cn" or parts.path != "/wbui/authorize" or
                not parts.query or parts.fragment):
            raise NativeSetupError("极空间 CLI 的授权地址不符合官方格式。")
        return url, min(180, max(1, int(event["expires_in"])))

    def _remaining(self):
        return max(0, min(int(self.deadline - time.time()), int(self.duration + self.started - time.monotonic())))

    def _stop(self):
        child, self.process = self.process, None
        self.url = ""
        if child is None:
            return
        try:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _pending(self):
        if self.process is None:
            return False
        if not self._remaining() or self.process.poll() is not None:
            self._stop()
            return False
        return True

    def status(self, secret):
        self._check(secret)
        with self.lock:
            pending = self._pending()
            return {"authorized": self.completed or self._authorized(), "pending": pending,
                    "expires_in": self._remaining() if pending else 0}

    def start(self, secret):
        self._check(secret)
        with self.lock:
            if self.completed or self._authorized():
                raise NativeSetupError("原生下载器已授权，设置入口已关闭。")
            if self._pending():
                return {"url": self.url, "expires_in": self._remaining()}
            if self.attempts >= 3:
                raise NativeSetupError("本次授权窗口的尝试次数已用完。")
            self.attempts += 1
            try:
                ensure_cli(self.runtime_dir, self.source)
                private_directory(self.cli_home)
                self.started = time.monotonic()
                self.process = subprocess.Popen(self._args("login") + ["--no-open", "--auth-code-stdin"], env=self._env(),
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self.url, self.duration = self._authorization_event(self.process)
                return {"url": self.url, "expires_in": self._remaining()}
            except (OSError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                self._stop()
                raise NativeSetupError("暂时无法打开极空间官方授权，请重试。") from error

    def submit(self, secret, code):
        self._check(secret)
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,100}", code.strip()):
            raise NativeSetupError("请填写极空间官方页面显示的一次性授权码。")
        with self.lock:
            if self.completed or not self._pending():
                raise NativeSetupError("原生下载授权窗口已结束，请重新打开授权页。")
            child = self.process
            try:
                child.communicate(input=code.strip().encode("ascii") + b"\n", timeout=min(25, self._remaining()))
                if child.returncode != 0 or not self._authorized():
                    raise NativeSetupError("极空间未接受授权，原生下载尚未启用。")
                self.completed = True
                return {"authorized": True}
            except (OSError, subprocess.TimeoutExpired) as error:
                raise NativeSetupError("极空间授权未在窗口内完成，请重新打开授权页。") from error
            finally:
                self._stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "login"))
    parser.add_argument("runtime_dir", type=Path)
    parser.add_argument("--source", type=Path, help="可以选择已内置的官方 Linux 程序，仍会重新校验。")
    parser.add_argument("--profile", default="direct-pick-native")
    opts = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", opts.profile):
        parser.error("极空间授权配置名称无效。")
    executable = ensure_cli(opts.runtime_dir, opts.source)
    home = private_directory(opts.runtime_dir / "oauth")
    if opts.operation == "prepare":
        print(executable)
        return
    if not sys.stdin.isatty():
        parser.error("请在极空间管理员的容器终端完成授权。")
    os.execve(str(executable), [str(executable), "--profile", opts.profile, "--mode", "cloud",
              "--credential-store", "file", "login", "--no-open"], {**os.environ, "ZSPACE_CLI_HOME": str(home)})


if __name__ == "__main__":
    main()
