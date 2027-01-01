import json
from pathlib import Path

from spec_hub.runtime.settings import Profile


def executable(binary):
    # npm's batch shim cannot safely forward arbitrary multiline prompts through cmd.exe.
    path = Path(binary)
    if path.suffix.lower() in (".cmd", ".bat", ".ps1"):
        package = path.parent / "node_modules/@openai/codex"
        exe = next(package.glob("**/bin/codex.exe"), None)
        if not exe:
            raise FileNotFoundError("未找到 Codex 原生可执行文件，请检查 CLI 安装")
        return str(exe)
    return binary


def command(base_cmd: str, profile: Profile, thread_id: str | None,
            append_system_prompt: str | None, initial_input: str | None) -> list[str]:
    spawn_cmd = [executable(base_cmd), "--no-daemon"]
    if thread_id:
        spawn_cmd.extend(["resume", thread_id])
    spawn_cmd.extend(profile.cli_args())
    if append_system_prompt:
        spawn_cmd.extend(["-c", "developer_instructions=" + json.dumps(
            append_system_prompt, ensure_ascii=False)])
    if initial_input:
        spawn_cmd.extend(["--", initial_input.rstrip("\r\n")])
    return spawn_cmd
