"""Protect core for PM agents: the launcher and the client sandbox settings it shares."""

import errno
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys

import first_run
from initiative_store import APPROVAL_HOME
import session_journal
from storage import STUDIO
import workspace

CODEX_PROFILE = "oryx"
# Codex prompts that could run a command outside its sandbox or widen it stay closed.
CODEX_APPROVALS = {"sandbox_approval": False, "rules": False, "mcp_elicitations": True,
                   "request_permissions": False, "skill_approval": False}
# Clients load these local instruction files from the checkout root.
CLIENT_INSTRUCTIONS = ("CLAUDE.local.md", "AGENTS.override.md")
CODEX_SYSTEM_CONFIG = Path("/etc/codex/config.toml")
# Hooks run Git in Studio outside the client sandbox. Git config and hooks can run commands.
STUDIO_READ_ONLY = (APPROVAL_HOME, ".git/config", ".git/config.worktree", ".git/hooks", ".git/commondir")


def codex_filesystem(studio):
    """Codex's own write boundary. Studio is writable. Approval receipts and Git executables stay read-only."""
    return {":root": "read", ":tmpdir": "write", ":slash_tmp": "write", str(studio): "write",
            **{str(studio / name): "read" for name in STUDIO_READ_ONLY}}


def toml_table(values):
    return "\n".join(f"{json.dumps(key)} = {json.dumps(value)}" for key, value in values.items())


def codex_config():
    """The project .codex/config.toml: the launcher's boundary relative to the workspace root."""
    filesystem = codex_filesystem(PurePosixPath(STUDIO))
    approvals = ", ".join(f"{key} = {json.dumps(value)}" for key, value in CODEX_APPROVALS.items())
    return (f'default_permissions = "{CODEX_PROFILE}"\n'
            f"approval_policy = {{ granular = {{ {approvals} }} }}\n\n"
            f"[permissions.{CODEX_PROFILE}.filesystem]\n"
            + toml_table({k: v for k, v in filesystem.items() if k.startswith(":")})
            + f'\n\n[permissions.{CODEX_PROFILE}.filesystem.":workspace_roots"]\n'
            + toml_table({k: v for k, v in filesystem.items() if not k.startswith(":")}) + "\n")


def claude_sandbox(core):
    """The project Claude Code sandbox. Deny wins over allow, so list each core entry."""
    denied = [f"./{name}" for name in sorted({*core, ".git"})]
    denied += [*(f"./{STUDIO}/{name}" for name in STUDIO_READ_ONLY), *(f"./{name}" for name in CLIENT_INSTRUCTIONS)]
    return {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "filesystem": {"denyWrite": denied}}


def launcher_protected(root):
    """Probe the launcher's OS boundary. Opening without truncation leaves the file intact."""
    if os.environ.get("PM_HUB_PROTECTED_ROOT") != str(root):
        return False
    try:
        fd = os.open(root / "AGENTS.md", os.O_WRONLY)
    except OSError as exc:
        return exc.errno in {errno.EROFS, errno.EACCES, errno.EPERM}
    os.close(fd)
    return False


def _json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"Cannot read {path}") from exc


def claude_unprotected(root, payload, sandbox):
    """Return why the client sandbox does not protect core for this shell command, or None."""
    if os.environ.get("CLAUDE_CODE_REMOTE"):
        return "Hosted Claude Code sessions run commands without the local sandbox."
    inputs = payload.get("tool_input")
    if isinstance(inputs, dict) and inputs.get("dangerouslyDisableSandbox") is True:
        return "Run the command inside the sandbox."
    try:
        if _json(root / ".claude/settings.json").get("sandbox") != sandbox:
            return "Restore the sandbox in .claude/settings.json."
        if "sandbox" in _json(root / ".claude/settings.local.json"):
            return "Remove the sandbox settings from .claude/settings.local.json."
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        user = _json(home / "settings.json").get("sandbox", {})
        if not isinstance(user, dict) or user.get("excludedCommands") or (user.get("filesystem") or {}).get("disabled"):
            return f"Remove excluded commands and disabled filesystem isolation from {home / 'settings.json'}."
    except (ValueError, AttributeError):
        return "Repair the Claude Code settings files."
    return None


def codex_unprotected(root, payload):
    """Return why Codex's own sandbox does not protect core for this shell command, or None."""
    if payload.get("permission_mode") == "bypassPermissions":
        return "Run Codex with its sandbox."
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        if (root / ".codex/config.toml").read_text(encoding="utf-8") != codex_config():
            return "Restore .codex/config.toml."
        for path in (home / "config.toml", CODEX_SYSTEM_CONFIG):
            # The older sandbox_mode setting replaces permission profiles in every config layer.
            if path.exists() and re.search(r"(?m)^[^#\n]*\bsandbox_mode\b", path.read_text(encoding="utf-8")):
                return f"Remove sandbox_mode from {path}."
    except (OSError, UnicodeError):
        return "Repair the Codex configuration files."
    return None


def shell_unprotected(root, client, payload, sandbox):
    """Return None when an OS boundary keeps core read-only for this shell command."""
    if launcher_protected(root):
        return None
    if client == "codex":
        return codex_unprotected(root, payload)
    if client != "claude":
        return "Start the session from Claude Code or Codex."
    if payload.get("tool_name") != "Bash":
        return "Use the Bash tool. It runs inside the Claude Code sandbox."
    return claude_unprotected(root, payload, sandbox)


def launch(root, client, *, context_statusline=False, setup=False):
    if context_statusline and client != "claude":
        raise ValueError("The optional native status line requires Claude Code")
    binary = shutil.which(client)
    if not binary:
        raise ValueError(f"Install {client} before starting a protected session")
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        raise ValueError("Use Linux, WSL2, or macOS for protected PM sessions")
    sandbox = "sandbox-exec" if sys.platform == "darwin" else "bwrap"
    if not shutil.which(sandbox):
        raise ValueError(f"Install {sandbox} to run a protected PM session")
    try:
        first_run.prepare(root, explicit=setup)
    except EOFError as exc:
        raise ValueError("Workspace setup ended. Run the launcher again to resume.") from exc
    # Upgrade and acquire the shared lock once before making core read-only.
    subprocess.run([sys.executable, str(root / "tools/pm.py"), "align"], cwd=root, check=True)
    private = workspace.repo(root, "workspace")
    approvals = private / APPROVAL_HOME
    if approvals.resolve() != approvals or approvals.exists() and not approvals.is_dir():
        raise ValueError("Use a regular Studio directory for PM approval receipts")
    if not approvals.exists():
        if os.environ.get("PM_HUB_SHARED_GROUP"):
            raise ValueError("Provision the shared PM approval directory before starting the agent")
        if session_journal.read_only_mount(private):
            raise ValueError("Provision the PM approval directory before launching an agent from read-only Studio")
        approvals.mkdir(mode=0o700, exist_ok=True)
    if approvals.resolve() != approvals or not approvals.is_dir():
        raise ValueError("The PM approval directory must exist before starting the protected agent")
    journals = session_journal.protected_home(private)
    journal = None
    if journals is not None and not session_journal.read_only_mount(journals):
        try:
            # Reserve this checkout's directory. Recording still needs explicit consent.
            journal = session_journal.location(private, provision=True)
        except (OSError, ValueError):
            pass  # A verified namespace with an unverified checkout gets a complete mask.
    if sys.platform == "darwin":
        # A path filter is inherited by the shell and by scripts it starts.
        core_path = json.dumps(str(root), ensure_ascii=False)
        work_path = json.dumps(str(private), ensure_ascii=False)
        profile = ('(version 1)(allow default)(deny file-write* '
                   f'(require-all (subpath {core_path}) (require-not (subpath {work_path}))))'
                   f'(deny file-write-unlink (literal {work_path}))')
        approval_path = json.dumps(str(approvals), ensure_ascii=False)
        profile += f"(deny file-write* (subpath {approval_path}))"
        if journals is not None:
            journals_path = json.dumps(str(journals), ensure_ascii=False)
        if journal:
            journal_path = json.dumps(str(journal), ensure_ascii=False)
            profile += (f"(deny file-read* file-write* (require-all (subpath {journals_path}) "
                        f"(require-not (literal {journals_path})) (require-not (subpath {journal_path}))))"
                        f"(deny file-write* (literal {journals_path}))"
                        f"(deny file-write-unlink (literal {journal_path}))")
        elif journals is not None:
            profile += f"(deny file-read* file-write* (subpath {journals_path}))"
        command = ["sandbox-exec", "-p", profile, binary]
    else:
        command = ["bwrap", "--die-with-parent", "--unshare-pid", "--bind", "/", "/",
                   "--dev", "/dev", "--proc", "/proc", "--ro-bind", str(root), str(root),
                   "--bind", str(private), str(private)]
        command.extend(["--ro-bind", str(approvals), str(approvals)])
        # Expose a verified checkout directory only. A failed identity check leaves the empty mask in place.
        if journals is not None:
            command.extend(["--perms", "0700", "--tmpfs", str(journals)])
            if journal:
                command.extend(["--bind", str(journal), str(journal)])
            command.extend(["--remount-ro", str(journals)])
        command.extend(["--chdir", str(root), "--", binary])
    if client == "codex":
        # A generic workspace-write profile tries to create protected mount
        # points inside the outer checkout. Scope Codex's own writer to studio/.
        filesystem = codex_filesystem(private)
        if journal:
            filesystem[str(journal)] = "write"
        policy = "permissions.pm_hub.filesystem={" + ", ".join(
            f"{json.dumps(path, ensure_ascii=False)}={json.dumps(access)}" for path, access in filesystem.items()) + "}"
        command.extend(["-c", 'default_permissions="pm_hub"', "-c", policy])
    else:
        # The launcher's OS sandbox protects core. A nested client sandbox may be unavailable.
        settings = {"sandbox": {"enabled": False}}
        if context_statusline:
            collector = shlex.join([sys.executable, str(root / "tools/context_advice.py"), "claude-statusline"])
            settings["statusLine"] = {"type": "command", "command": collector}
        command.extend(["--settings", json.dumps(settings)])
    env = dict(os.environ, PM_HUB_PROTECTED_ROOT=str(root), PM_HUB_CLIENT=client,
               ORYX_JOURNAL_CLIENT=client, PYTHONDONTWRITEBYTECODE="1")
    os.chdir(root)
    os.execvpe(command[0], command, env)
