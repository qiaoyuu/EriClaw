"""
Sandbox — 命令执行抽象层

支持两种模式：
- host: 直接在宿主机执行命令
- docker: 在 Docker 容器内执行命令
"""

import asyncio
import os
import signal
import subprocess
import sys


# ── Sandbox 解析 & 验证 ──

def parse_sandbox_arg(value: str) -> dict:
    if value == "host":
        return {"type": "host"}
    if value.startswith("docker:"):
        container = value[len("docker:"):]
        if not container:
            print("错误: Docker sandbox 需要容器名, 例如 docker:eriClaw-sandbox")
            sys.exit(1)
        return {"type": "docker", "container": container}
    print(f"错误: 无效的 sandbox 类型 '{value}'。使用 'host' 或 'docker:<容器名>'")
    sys.exit(1)


async def validate_sandbox(config: dict) -> None:
    if config["type"] == "host":
        return

    # 检查 Docker 是否可用
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        if proc.returncode != 0:
            raise FileNotFoundError
    except FileNotFoundError:
        print("错误: Docker 未安装或不在 PATH 中")
        sys.exit(1)

    # 检查容器是否存在且在运行
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "inspect", "-f", "{{.State.Running}}", config["container"],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if stdout.decode().strip() != "true":
            print(f"错误: 容器 '{config['container']}' 不在运行状态")
            print(f"启动容器: docker start {config['container']}")
            sys.exit(1)
    except Exception:
        print(f"错误: 容器 '{config['container']}' 不存在")
        sys.exit(1)

    print(f"  Docker 容器 '{config['container']}' 运行中")


# ── Executor Factory ──

def create_executor(config: dict, cwd: str | None = None):
    if config["type"] == "host":
        return HostExecutor(cwd=cwd)
    return DockerExecutor(config["container"])


# ── Host Executor ──

MAX_OUTPUT_BYTES = 10 * 1024 * 1024  # 10MB

class ExecResult:
    def __init__(self, stdout: str, stderr: str, code: int):
        self.stdout = stdout
        self.stderr = stderr
        self.code = code


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """跨平台终止进程树"""
    if sys.platform == "win32":
        # Windows: 使用 taskkill /T /F 杀死进程树
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
            )
        except Exception:
            # 回退
            try:
                proc.kill()
            except Exception:
                pass
    else:
        # Unix: 使用 killpg 杀死进程组
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class HostExecutor:
    def __init__(self, cwd: str | None = None):
        self.cwd = cwd

    async def exec(self, command: str, options: dict | None = None) -> ExecResult:
        options = options or {}
        timeout = options.get("timeout")
        signal_obj = options.get("signal")

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                shell=True,
                cwd=self.cwd,
                # Unix: 创建新进程组，使子进程属于同一个组
                start_new_session=True if sys.platform != "win32" else False,
            )
        except Exception as e:
            return ExecResult("", str(e), -1)

        try:
            async with asyncio.timeout(timeout) if timeout else _no_timeout():
                stdout_bytes, stderr_bytes = await proc.communicate()
        except asyncio.TimeoutError:
            _kill_process_tree(proc)
            return ExecResult("", f"命令超时 ({timeout}秒)", -1)
        except asyncio.CancelledError:
            _kill_process_tree(proc)
            raise

        stdout = self._truncate_output(stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else "")
        stderr = self._truncate_output(stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else "")

        return ExecResult(stdout, stderr, proc.returncode or 0)

    def _truncate_output(self, text: str) -> str:
        if len(text) > MAX_OUTPUT_BYTES:
            return text[-MAX_OUTPUT_BYTES:]
        return text

    def get_workspace_path(self, host_path: str) -> str:
        return host_path


class _no_timeout:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


# ── Docker Executor ──

class DockerExecutor:
    def __init__(self, container: str):
        self.container = container

    async def exec(self, command: str, options: dict | None = None) -> ExecResult:
        docker_cmd = f"docker exec {self.container} sh -c {_shell_escape(command)}"
        host_executor = HostExecutor()
        return await host_executor.exec(docker_cmd, options)

    def get_workspace_path(self, host_path: str) -> str:
        return "/workspace"


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"
