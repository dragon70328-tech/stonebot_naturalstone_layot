from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from typing import Any

from ..config import Settings
from ..domain.errors import AssistantUnavailable
from .codex_desktop import CodexDesktopRegistry


@dataclass
class CodexRunResult:
    message: str
    thread_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


class LocalCodexRunner:
    """调用当前操作系统用户已安装并登录的 Codex；不接管模型密钥或用户配置。"""

    provider = "local-codex"

    def __init__(self, settings: Settings, desktop_registry: CodexDesktopRegistry | None = None):
        self.settings = settings
        self.desktop_registry = desktop_registry or CodexDesktopRegistry()

    def command(self) -> list[str] | None:
        configured = self.settings.codex_command.strip()
        if configured:
            candidate = Path(configured)
            if candidate.is_file():
                return [str(candidate)]
            try:
                parts = shlex.split(configured, posix=False)
            except ValueError:
                parts = []
            return parts or None
        executable = shutil.which("codex")
        if not executable:
            home = Path.home()
            candidates: list[Path] = []
            if os.name == "nt":
                appdata, local = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
                if appdata:
                    candidates.extend([Path(appdata) / "npm" / "codex.cmd", Path(appdata) / "npm" / "codex.exe"])
                if local:
                    candidates.extend([Path(local) / "Programs" / "Codex" / "codex.exe", Path(local) / "Microsoft" / "WindowsApps" / "codex.exe"])
            else:
                candidates.extend([home / ".local" / "bin" / "codex", Path("/usr/local/bin/codex"), Path("/opt/homebrew/bin/codex")])
            executable = next((str(item) for item in candidates if item.is_file()), None)
        if not executable:
            return None
        npm_root = Path(executable).parent
        node = shutil.which("node")
        launcher = npm_root / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        if node and launcher.is_file():
            return [node, str(launcher)]
        if executable.lower().endswith((".cmd", ".bat")):
            return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", executable]
        return [executable]

    @property
    def available(self) -> bool:
        return self.command() is not None

    def run(self, workdir: Path, prompt: str, *, thread_id: str = "", project_root: Path | None = None, session_name: str = "") -> CodexRunResult:
        command = self.command()
        if not command:
            raise AssistantUnavailable("未找到本地 Codex CLI；请确认 codex 已安装并在 PATH 中")
        workdir.mkdir(parents=True, exist_ok=True)
        working_root = (project_root or workdir).resolve()
        if not working_root.is_dir():
            raise AssistantUnavailable(f"NatureStone 项目工作目录不存在：{working_root}")
        reply_file = workdir / "codex_last_message.txt"
        reply_file.unlink(missing_ok=True)
        if thread_id:
            # 只续接 NatureStone 自己保存的线程 ID；不会使用 --last、resume 选择器或删除任何会话。
            args = [*command, "exec", "resume", thread_id, "--json", "--skip-git-repo-check", "-o", str(reply_file), "-"]
        else:
            # 正常持久会话：cwd 为 NatureStone 项目目录，Codex 界面会把它保留在该项目下。
            args = [
                *command,
                "exec",
                "--json",
                "--color",
                "never",
                "--sandbox",
                "workspace-write",
                "--skip-git-repo-check",
                "-C",
                str(working_root),
                "-o",
                str(reply_file),
                "-",
            ]
        # 保留用户的 CODEX_HOME 及其配置/登录，但剔除父 Codex 会话注入的线程、管道和插件环境，
        # 否则子进程会被误认为桌面主代理的一部分，无法作为独立本机 Codex 使用自带工具。
        env = {key: value for key, value in os.environ.items() if not key.startswith("CODEX_") or key == "CODEX_HOME"}
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            completed = subprocess.run(
                args,
                input=prompt,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                cwd=str(working_root),
                env=env,
                timeout=self.settings.codex_timeout_seconds,
                creationflags=creationflags,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssistantUnavailable(f"本地 Codex 执行超过 {self.settings.codex_timeout_seconds} 秒，已终止") from exc
        except OSError as exc:
            raise AssistantUnavailable(f"无法启动本地 Codex：{exc}") from exc

        events: list[dict[str, Any]] = []
        for line in completed.stdout.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(item)
        returned_thread_id = thread_id
        usage: dict[str, Any] = {}
        fallback_message = ""
        for event in events:
            event_type = event.get("type")
            if event_type == "thread.started":
                returned_thread_id = str(event.get("thread_id", "")) or returned_thread_id
            elif event_type == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = event["usage"]
            elif event_type == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                    fallback_message = str(item["text"])
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise AssistantUnavailable(f"本地 Codex 执行失败（退出码 {completed.returncode}）：{detail[-1200:]}")
        message = reply_file.read_text(encoding="utf-8", errors="replace").strip() if reply_file.is_file() else fallback_message.strip()
        if not message:
            raise AssistantUnavailable("本地 Codex 已结束，但没有返回可显示的回复")
        if not thread_id and returned_thread_id:
            self.desktop_registry.register_thread(returned_thread_id, working_root, title=session_name or "NatureStone · 图纸任务")
        return CodexRunResult(message=message[:8000], thread_id=returned_thread_id, usage=usage)
