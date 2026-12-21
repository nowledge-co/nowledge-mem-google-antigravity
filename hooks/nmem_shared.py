# Shared Nowledge Mem plugin hook utilities
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


def read_hook_payload() -> dict | None:
    """Return the hook payload from stdin as a dict, or None when it cannot be read.

    Read bytes and decode UTF-8 here: on Windows a piped stdin decodes with the
    locale code page, which fails on non-ASCII payloads.
    """
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def read_hook_input() -> dict:
    """Return the hook payload from stdin, or {} when it cannot be read."""
    payload = read_hook_payload()
    return payload if payload is not None else {}


def emit(payload: dict) -> None:
    """Write JSON to stdout and flush."""
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


def system_message_step(text: str) -> dict:
    """One host envelope for startup context, diagnostics and Bridge hints."""
    return {"systemMessage": {"systemMessage": text}}


def _update_space_diagnostic(hook_input: dict, owner: str, fingerprint: str | None) -> bool:
    conversation_id = hook_input.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return fingerprint is not None
    path = None
    try:
        session_dir = resolve_session_dir(
            hook_input.get("artifactDirectoryPath"), hook_input.get("transcriptPath"), conversation_id
        )
        directory = session_dir / ".nmem" if session_dir else get_plugin_storage_dir() / "cache"
        path = directory / "space_diagnostics.json"
        key = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        # The lock covers only bounded local metadata, never CLI/network work.
        with FileLock(path.with_suffix(".lock"), blocking=False):
            invalidation = path.with_suffix(".invalidate")
            claimed = path.with_suffix(".invalidated")
            if invalidation.exists():
                # Claim before reset so recovery arriving during reset leaves
                # a new pending marker. The claim survives a failed reset.
                try:
                    os.replace(invalidation, claimed)
                except FileNotFoundError:
                    pass
            if claimed.exists():
                _write_json_atomic(path, {})
                claimed.unlink(missing_ok=True)
            data = {}
            try:
                if path.stat().st_size <= 64 * 1024:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        for conversation, active in loaded.items():
                            if not re.fullmatch(r"[0-9a-f]{64}", conversation) or not isinstance(active, dict):
                                continue
                            fingerprints = {
                                kind: digest
                                for kind, digest in active.items()
                                if kind in ("workspace", "mcp")
                                and isinstance(digest, str)
                                and re.fullmatch(r"[0-9a-f]{64}", digest)
                            }
                            if fingerprints:
                                data[conversation] = fingerprints
            except (OSError, ValueError):
                pass
            entry = {k: v for k, v in data.get(key, {}).items() if k in ("workspace", "mcp") and isinstance(v, str)}
            if fingerprint is None:
                if owner not in entry:
                    return False
                del entry[owner]
                report = False
            else:
                if entry.get(owner) == fingerprint:
                    return False
                report = fingerprint not in entry.values()
                entry[owner] = fingerprint
            data.pop(key, None)
            if entry:
                data[key] = entry
            _write_json_atomic(path, dict(list(data.items())[-128:]))
            return report
    except (OSError, ValueError, TypeError, RuntimeError, TimeoutError):
        if fingerprint is None and path is not None:
            try:
                # Recovery cannot wait for another hook's lock. Expire derived
                # suppression decisions rather than lose this episode boundary.
                path.with_suffix(".invalidate").touch(exist_ok=True)
            except OSError:
                pass
        # Notification storage never hides an error or grants write admission.
        return fingerprint is not None


def space_diagnostic_steps(hook_input: dict, error: Exception, *, owner: str = "workspace") -> list[dict]:
    text = format_space_resolution_error(error)
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return [system_message_step(text)] if _update_space_diagnostic(hook_input, owner, fingerprint) else []


def clear_space_diagnostic(hook_input: dict, *, owner: str = "workspace") -> None:
    _update_space_diagnostic(hook_input, owner, None)


class SpaceResolutionError(ValueError):
    """Raised when an explicit workspace Space configuration is unsafe to use."""


_ACTIVE_WORKSPACE_ROOT: Path | None = None


def workspace_root_from_hook_input(hook_input: dict) -> Path | None:
    """Return the workspace root supplied by Antigravity's hook payload.

    Hook commands run from the directory containing hooks.json, not from the
    user's project. Antigravity provides workspacePaths for this purpose. For a
    multi-root payload, prefer the root containing the session transcript and
    otherwise preserve the host-provided order.
    """
    raw_paths = hook_input.get("workspacePaths")
    if not isinstance(raw_paths, list):
        return None

    workspace_paths = []
    for raw_path in raw_paths:
        if isinstance(raw_path, str) and raw_path.strip():
            try:
                workspace_paths.append(Path(raw_path).expanduser().resolve())
            except (OSError, RuntimeError):
                continue
    if not workspace_paths:
        return None

    transcript_path = hook_input.get("transcriptPath")
    if isinstance(transcript_path, str) and transcript_path.strip():
        try:
            transcript = Path(transcript_path).expanduser().resolve()
            containing_roots = [root for root in workspace_paths if transcript.is_relative_to(root)]
            if containing_roots:
                return max(containing_roots, key=lambda root: len(root.parts))
        except (OSError, RuntimeError):
            pass

    return workspace_paths[0]


def activate_hook_workspace(hook_input: dict) -> Path | None:
    """Bind shared config/transport helpers to this hook process's workspace."""
    return activate_workspace_root(workspace_root_from_hook_input(hook_input))


def activate_workspace_root(workspace_root: str | Path | None) -> Path | None:
    """Bind shared helpers to an explicitly supplied workspace root."""
    global _ACTIVE_WORKSPACE_ROOT
    _ACTIVE_WORKSPACE_ROOT = Path(workspace_root).expanduser().resolve() if workspace_root is not None else None
    return _ACTIVE_WORKSPACE_ROOT


def _effective_cwd(cwd: str | Path | None) -> str | Path | None:
    return cwd if cwd is not None else _ACTIVE_WORKSPACE_ROOT


def format_space_resolution_error(error: Exception) -> str:
    return f"[Nowledge Mem] Project Space configuration error: {error}"


def get_host_agent_fingerprint(prefix: str = "antigravity") -> str:
    """Derive a stable agent-identity fingerprint from system sources.

    Checks in order:
    1. /proc/1/mountinfo overlay ID (Linux containers / Docker / LazyCat)
    2. OS-specific machine identifier (machine-id, MachineGuid, IOPlatformUUID)
    3. Hardware MAC address (via uuid.getnode())
    4. Hostname
    """
    # 1. Container check
    overlay_id = _extract_overlay_id()
    if overlay_id:
        digest = hashlib.sha256(overlay_id.encode("utf-8")).hexdigest()[:8]
        return f"overlay-{digest}"

    # 2. Native OS IDs
    raw_id = ""
    if sys.platform.startswith("win"):
        raw_id = _get_windows_machine_guid()
    elif sys.platform == "darwin":
        raw_id = _get_macos_hardware_uuid()
    else:
        raw_id = _get_linux_machine_id()

    # 3. MAC address fallback
    if not raw_id:
        try:
            node = uuid.getnode()
            # uuid.getnode returns a 48-bit int.
            raw_id = str(node)
        except Exception:
            pass

    # 4. Hostname fallback
    if not raw_id:
        try:
            import socket

            raw_id = socket.gethostname()
        except Exception:
            raw_id = "default-fallback"

    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def _extract_overlay_id() -> str | None:
    """Pull the overlay upperdir layer hash from /proc/1/mountinfo."""
    mountinfo = Path("/proc/1/mountinfo")
    if not mountinfo.is_file():
        return None
    try:
        content = mountinfo.read_text(encoding="utf-8")
        for line in content.splitlines():
            if "upperdir=" not in line:
                continue
            m = re.search(r"upperdir=([^,]+)", line)
            if not m:
                continue
            parts = m.group(1).rstrip("/").split("/")
            for part in reversed(parts):
                if len(part) >= 32 and all(c in "0123456789abcdef" for c in part):
                    return part
    except Exception:
        pass
    return None


def _get_windows_machine_guid() -> str:
    """Read Windows MachineGuid from Registry."""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        )
        value, _ = winreg.QueryValueEx(key, "MachineGuid")
        winreg.CloseKey(key)
        return str(value).strip()
    except Exception:
        pass

    try:
        out = subprocess.check_output(
            [
                "powershell.exe",
                "-Command",
                "(Get-ItemProperty -Path 'Registry::HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Cryptography').MachineGuid",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
            **_windows_no_window_kwargs(),
        )
        if out.strip():
            return out.strip()
    except Exception:
        pass
    return ""


def _get_macos_hardware_uuid() -> str:
    """Retrieve macOS Hardware UUID."""
    try:
        out = subprocess.check_output(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], stderr=subprocess.DEVNULL, text=True, timeout=2.0
        )
        m = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
        if m:
            return m.group(1).strip()
    except Exception:
        pass

    try:
        out = subprocess.check_output(["sysctl", "-n", "kern.uuid"], stderr=subprocess.DEVNULL, text=True, timeout=2.0)
        if out.strip():
            return out.strip()
    except Exception:
        pass
    return ""


def _get_linux_machine_id() -> str:
    """Read Linux machine-id."""
    for path_str in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        p = Path(path_str)
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    return content
            except Exception:
                pass
    return ""


def is_subagent_conversation(hook_input: dict) -> bool:
    return bool(hook_input.get("parentConversationId")) or hook_input.get("isSubagent") is True


def _windows_no_window_kwargs() -> dict[str, int]:
    if sys.platform != "win32":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def get_local_config(cwd: str | Path | None = None) -> dict:
    """Read local .config.json from the plugin root or workspace root if present."""
    config = {}
    plugin_root = Path(__file__).parent.parent.resolve()
    cwd = _effective_cwd(cwd)
    target_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()

    # Check plugin root .config.json first, then workspace root .config.json
    for cfg_path in (plugin_root / ".config.json", target_dir / ".config.json"):
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    config.update(data)
            except Exception:
                pass
    return config


def get_plugin_storage_dir() -> Path:
    """Return the dedicated storage directory for the Antigravity plugin.

    Location: ~/.nowledge-mem/plugins/antigravity
    """
    return Path("~/.nowledge-mem/plugins/antigravity").expanduser()


def get_plugin_config() -> dict:
    """Read dedicated plugin configuration from ~/.nowledge-mem/plugins/antigravity/config.json if present."""
    config_file = get_plugin_storage_dir() / "config.json"
    if config_file.is_file():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


_capture_connection: ContextVar = ContextVar("capture_connection", default=None)


@contextmanager
def pin_capture_connection():
    connection = get_effective_config()
    token = _capture_connection.set(connection)
    try:
        yield connection
    finally:
        _capture_connection.reset(token)


def get_effective_config(cwd: str | Path | None = None) -> tuple[str, str | None]:
    """Resolve effective API URL and API key following the hierarchy:
    1. NMEM_API_URL / NMEM_API_KEY environment variables
    2. Local workspace .config.json at workspace root or plugin root
    3. Plugin storage configuration (~/.nowledge-mem/plugins/antigravity/config.json)
    4. NMEM_CONFIG_PATH if set, or global ~/.nowledge-mem/config.json (unless NMEM_IGNORE_HOST_CONFIG is set)
    5. Fallback default http://127.0.0.1:14242

    Guards against inadvertently picking up host ~/.nowledge-mem/config.json credentials
    when targeting custom server URLs or running isolated test environments.
    """
    pinned = _capture_connection.get()
    if pinned is not None:
        return pinned
    cwd = _effective_cwd(cwd)
    env_url = os.environ.get("NMEM_API_URL", "").strip()
    env_key = os.environ.get("NMEM_API_KEY", "").strip() or None
    ignore_host = os.environ.get("NMEM_IGNORE_HOST_CONFIG", "").strip().lower() in ("1", "true", "yes")

    api_url = env_url
    api_key = env_key

    # 2. Check local workspace .config.json (workspace-local config is not ignored by NMEM_IGNORE_HOST_CONFIG)
    if not api_url or not api_key:
        local_cfg = get_local_config(cwd)
        local_url = str(local_cfg.get("apiUrl") or local_cfg.get("api_url") or "").strip().rstrip("/")
        local_key = str(local_cfg.get("apiKey") or local_cfg.get("api_key") or "").strip() or None
        if not api_url and local_url:
            api_url = local_url
        if not api_key and local_key:
            if not env_url or env_url.rstrip("/") == local_url:
                api_key = local_key

    # 3. Check plugin storage config file (~/.nowledge-mem/plugins/antigravity/config.json) if not ignored
    if not ignore_host and (not api_url or not api_key):
        prior_url = api_url
        plugin_cfg = get_plugin_config()
        plugin_url = str(plugin_cfg.get("apiUrl") or plugin_cfg.get("api_url") or "").strip().rstrip("/")
        plugin_key = str(plugin_cfg.get("apiKey") or plugin_cfg.get("api_key") or "").strip() or None
        if not api_url and plugin_url:
            api_url = plugin_url
        if not api_key and plugin_key:
            if not prior_url or prior_url.rstrip("/") == plugin_url:
                api_key = plugin_key

    # 4. Check global config file (~/.nowledge-mem/config.json)
    if not ignore_host and (not api_url or not api_key):
        prior_url = api_url
        custom_cfg = os.environ.get("NMEM_CONFIG_PATH", "").strip()
        cli_cfg_dir = os.environ.get("NMEM_CLI_CONFIG_DIR", "").strip()
        if custom_cfg:
            config_file = Path(custom_cfg).expanduser()
        elif cli_cfg_dir:
            config_file = Path(cli_cfg_dir).expanduser() / "config.json"
        else:
            config_file = Path("~/.nowledge-mem/config.json").expanduser()
        if config_file.is_file():
            try:
                data = json.loads(config_file.read_text(encoding="utf-8"))
                file_url = str(data.get("apiUrl") or data.get("api_url") or "").strip().rstrip("/")
                file_key = str(data.get("apiKey") or data.get("api_key") or "").strip() or None

                if not api_url and file_url:
                    api_url = file_url

                # Only reuse host API key if no higher-precedence API key was set
                # AND any higher-precedence API URL matches host file_url
                if not api_key and file_key:
                    if not prior_url or prior_url.rstrip("/") == file_url:
                        api_key = file_key
            except Exception:
                pass

    # 5. Fallback default
    if not api_url:
        api_url = "http://127.0.0.1:14242"

    return api_url.rstrip("/"), api_key


_BACKEND_UNREACHABLE_UNTIL = 0.0


def is_backend_unreachable() -> bool:
    """Check if recent connection failures indicate the backend is currently unreachable."""
    global _BACKEND_UNREACHABLE_UNTIL
    return time.time() < _BACKEND_UNREACHABLE_UNTIL


def mark_backend_unreachable(cooldown: float = 30.0):
    """Mark backend as unreachable for a cooldown window to fail fast without repeated timeouts."""
    global _BACKEND_UNREACHABLE_UNTIL
    _BACKEND_UNREACHABLE_UNTIL = time.time() + cooldown


def reset_backend_unreachable():
    """Reset backend unreachability state."""
    global _BACKEND_UNREACHABLE_UNTIL
    _BACKEND_UNREACHABLE_UNTIL = 0.0


_SPACES_CACHE: dict = {"timestamp": 0.0, "spaces": None}


def _spaces_cache_scope_id(config: tuple[str, str | None] | None = None) -> str:
    """Derive a non-reversible connection scope ID from effective URL and credential."""
    api_url, api_key = config if config is not None else get_effective_config()
    raw = f"{api_url.rstrip('/')}\0{api_key or ''}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def get_existing_spaces(ttl: float = 60.0) -> list[dict] | None:
    """Fetch known spaces from the Nowledge Mem backend with connection-scoped memory & disk caching."""
    global _SPACES_CACHE
    now = time.time()
    plugin_dir = get_plugin_storage_dir()
    initial_config = get_effective_config()
    read_scope_id = _spaces_cache_scope_id(initial_config)
    read_mem_key = f"{read_scope_id}:{plugin_dir}"
    mem_entries = _SPACES_CACHE.get("entries")
    if isinstance(mem_entries, dict):
        cached = mem_entries.get(read_mem_key)
        if (
            isinstance(cached, dict)
            and isinstance(cached.get("spaces"), list)
            and (now - cached.get("timestamp", 0.0)) < ttl
        ):
            return cached["spaces"]

    cache_dir = plugin_dir / "cache"

    # Clean up legacy root-level or top-level spaces_cache.json if present
    for legacy_cache in (
        Path("~/.nowledge-mem/spaces_cache.json").expanduser(),
        Path("~/.nowledge-mem/cache/spaces_cache.json").expanduser(),
    ):
        if legacy_cache.is_file():
            try:
                legacy_cache.unlink(missing_ok=True)
            except Exception:
                pass

    # 1. Try connection-scoped entry in ~/.nowledge-mem/plugins/antigravity/cache/spaces_cache.json
    cache_file = cache_dir / "spaces_cache.json"
    if cache_file.is_file():
        try:
            raw_data = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(raw_data, dict) and isinstance(raw_data.get("entries"), dict):
                scoped_entry = raw_data["entries"].get(read_scope_id)
                if (
                    isinstance(scoped_entry, dict)
                    and isinstance(scoped_entry.get("spaces"), list)
                    and (now - float(scoped_entry.get("timestamp", 0.0))) < ttl
                ):
                    if not isinstance(_SPACES_CACHE.get("entries"), dict):
                        _SPACES_CACHE["entries"] = {}
                    _SPACES_CACHE["entries"][read_mem_key] = {
                        "timestamp": float(scoped_entry["timestamp"]),
                        "spaces": scoped_entry["spaces"],
                    }
                    return scoped_entry["spaces"]
            else:
                # Unscoped legacy list/object whose connection origin cannot be verified: discard it.
                cache_file.unlink(missing_ok=True)
        except Exception:
            pass

    spaces_data = None
    actual_config: tuple[str, str | None] = initial_config

    # 2. Try HTTP GET /spaces
    http_conn: list[tuple[str, str | None]] = []
    res = http_request("/spaces", method="GET", timeout=1.5, connection_out=http_conn)
    if isinstance(res, dict):
        if "spaces" in res and isinstance(res["spaces"], list):
            spaces_data = res["spaces"]
        elif "items" in res and isinstance(res["items"], list):
            spaces_data = res["items"]
    elif isinstance(res, list):
        spaces_data = res
    if spaces_data is not None:
        actual_config = http_conn[0] if http_conn else initial_config

    # 3. Fallback to CLI nmem --json spaces list if backend is not marked unreachable
    if spaces_data is None and not is_backend_unreachable():
        try:
            cli_before_config = get_effective_config()
            cli_env: dict[str, str] = {"NMEM_API_URL": cli_before_config[0]}
            if cli_before_config[1] is not None:
                cli_env["NMEM_API_KEY"] = cli_before_config[1]
            else:
                cli_env["NMEM_API_KEY"] = ""
                cli_env["NMEM_CLI_CONFIG_DIR"] = os.devnull
                cli_env["NMEM_CONFIG_PATH"] = os.devnull
            cli_conn: list[tuple[str, str | None]] = []
            cmd_res = run_nmem_command(
                ["--json", "spaces", "list"],
                env=cli_env,
                timeout=2.5,
                connection_out=cli_conn,
            )
            if cmd_res.returncode == 0 and cmd_res.stdout:
                parsed = json.loads(cmd_res.stdout)
                if isinstance(parsed, dict) and "spaces" in parsed and isinstance(parsed["spaces"], list):
                    spaces_data = parsed["spaces"]
                elif isinstance(parsed, list):
                    spaces_data = parsed
                if spaces_data is not None:
                    actual_config = cli_conn[0] if cli_conn else cli_before_config
        except Exception:
            pass

    if spaces_data is not None:
        write_now = time.time()
        write_plugin_dir = get_plugin_storage_dir()
        write_cache_dir = write_plugin_dir / "cache"
        write_cache_file = write_cache_dir / "spaces_cache.json"
        write_scope_id = _spaces_cache_scope_id(actual_config)
        write_mem_key = f"{write_scope_id}:{write_plugin_dir}"
        if not isinstance(_SPACES_CACHE.get("entries"), dict):
            _SPACES_CACHE["entries"] = {}
        _SPACES_CACHE["entries"][write_mem_key] = {"timestamp": write_now, "spaces": spaces_data}
        try:
            write_cache_dir.mkdir(parents=True, exist_ok=True)
            latest_disk_entries: dict = {}
            if write_cache_file.is_file():
                try:
                    latest_raw = json.loads(write_cache_file.read_text(encoding="utf-8"))
                    if isinstance(latest_raw, dict) and isinstance(latest_raw.get("entries"), dict):
                        latest_disk_entries = latest_raw["entries"]
                except Exception:
                    pass
            merged_entries = {
                k: v
                for k, v in latest_disk_entries.items()
                if isinstance(v, dict)
                and isinstance(v.get("spaces"), list)
                and (write_now - float(v.get("timestamp", 0.0))) < max(ttl, 300.0)
            }
            merged_entries[write_scope_id] = {"timestamp": write_now, "spaces": spaces_data}
            write_cache_file.write_text(json.dumps({"entries": merged_entries}), encoding="utf-8")
        except Exception:
            pass
        return spaces_data

    return None


def _read_explicit_workspace_space(target_dir: Path) -> str | None:
    """Read the first documented workspace-level Space declaration."""
    config_paths = (
        target_dir / ".config.json",
        target_dir / ".nmemspace",
        target_dir / ".nowledge" / "config.json",
    )
    for cfg_path in config_paths:
        if not cfg_path.is_file():
            continue
        try:
            if cfg_path.name == ".nmemspace":
                value = cfg_path.read_text(encoding="utf-8").strip()
            else:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("expected a JSON object")
                raw_value = data.get("space") or data.get("space_id")
                value = raw_value.strip() if isinstance(raw_value, str) else ""
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            raise SpaceResolutionError(f"cannot read {cfg_path}: {error}") from error

        if value:
            return value
        if cfg_path.name != ".config.json":
            raise SpaceResolutionError(f"{cfg_path} does not name a Space")
    return None


def _matching_space_ids(space: str, spaces: list[dict]) -> set[str]:
    expected = space.lower()
    matches = set()
    for item in spaces:
        if not isinstance(item, dict):
            continue
        space_id = item.get("id")
        if not isinstance(space_id, str) or not space_id.strip():
            continue
        aliases = item.get("aliases")
        identifiers = [space_id, item.get("key"), item.get("name")]
        if isinstance(aliases, list):
            identifiers.extend(aliases)
        if any(isinstance(value, str) and value.strip().lower() == expected for value in identifiers):
            matches.add(space_id.strip())
    return matches


def _validate_explicit_workspace_space(space: str, target_dir: Path) -> bool:
    existing_spaces = get_existing_spaces()
    if existing_spaces is None:
        # Preserve the explicit destination while offline so session-end can
        # queue it and retry when the backend is reachable.
        return False

    expected = space.lower()
    for space_obj in existing_spaces:
        if not isinstance(space_obj, dict):
            continue
        identifiers = [space_obj.get("id"), space_obj.get("key"), space_obj.get("name")]
        aliases = space_obj.get("aliases")
        if isinstance(aliases, list):
            identifiers.extend(aliases)
        if any(isinstance(value, str) and value.strip().lower() == expected for value in identifiers):
            return True
    raise SpaceResolutionError(f"Space '{space}' from {target_dir} is not available on the connected server")


def validate_workspace_space_configuration(cwd: str | Path | None) -> bool:
    """True means conclusive validation; False preserves an offline/unknown declaration."""
    if cwd is None:
        return False
    env_space = os.environ.get("NMEM_SPACE", "").strip() or os.environ.get("NMEM_SPACE_ID", "").strip()
    if env_space:
        return False
    target_dir = Path(cwd).resolve()
    workspace_space = _read_explicit_workspace_space(target_dir)
    if workspace_space:
        return _validate_explicit_workspace_space(workspace_space, target_dir)
    return True


def resolve_space(
    cwd: str | Path | None = None,
    *,
    validate_explicit: bool = False,
    validation_out: list[bool] | None = None,
) -> str:
    return (
        _resolve_space_selection(cwd, validate_explicit=validate_explicit, validation_out=validation_out) or "default"
    )


def resolve_explicit_local_space(
    cwd: str | Path | None,
    *,
    validate_explicit: bool = False,
    validation_out: list[bool] | None = None,
    allow_process_cwd: bool = True,
) -> str | None:
    """Resolve explicit workspace, plugin-root, or plugin-storage Space without global/default fallback."""
    plugin_root = Path(__file__).parent.parent.resolve()
    target_dir = Path(cwd).resolve() if cwd else (Path.cwd().resolve() if allow_process_cwd else None)

    # 2-3. Check documented explicit workspace config files.
    if target_dir is not None:
        workspace_space = _read_explicit_workspace_space(target_dir)
        if workspace_space:
            if validate_explicit:
                confirmed = _validate_explicit_workspace_space(workspace_space, target_dir)
                if validation_out is not None:
                    validation_out[:] = [confirmed]
            return workspace_space
        if validation_out is not None and cwd is not None:
            # Only an identified workspace can prove its declaration was removed.
            # Process-cwd fallback remains selection evidence, not recovery evidence.
            validation_out[:] = [True]

    # 4. Check plugin root .config.json if distinct from workspace root
    if target_dir is None or plugin_root != target_dir:
        plugin_root_cfg = plugin_root / ".config.json"
        if plugin_root_cfg.is_file():
            try:
                data = json.loads(plugin_root_cfg.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    p_space = data.get("space") or data.get("space_id")
                    if isinstance(p_space, str) and p_space.strip():
                        return p_space.strip()
            except Exception:
                pass

    # 5. Check plugin storage config file (~/.nowledge-mem/plugins/antigravity/config.json)
    plugin_cfg = get_plugin_config()
    if isinstance(plugin_cfg, dict):
        plugin_space = plugin_cfg.get("space") or plugin_cfg.get("space_id")
        if isinstance(plugin_space, str) and plugin_space.strip():
            return plugin_space.strip()

    return None


def _resolve_space_selection(
    cwd: str | Path | None,
    *,
    validate_explicit: bool = False,
    mcp_spaces=None,
    validation_out: list[bool] | None = None,
) -> str | None:
    """Resolve active space following priority:
    1. Explicit environment variables (NMEM_SPACE or NMEM_SPACE_ID)
    2. Local workspace configuration (<workspace_root>/.config.json)
    3. Explicit workspace configuration files (.nmemspace or .nowledge/config.json)
    4. Plugin root configuration (<plugin_root>/.config.json)
    5. Plugin storage configuration (~/.nowledge-mem/plugins/antigravity/config.json space)
    6. Global configuration (~/.nowledge-mem/config.json space)
    7. Dynamically detected space from workspace directory IF it exists on backend
    8. Fallback to 'default' space
    """
    if validation_out is not None:
        validation_out[:] = [False]
    cwd = _effective_cwd(cwd)

    # 1. Check explicit environment override
    env_space = os.environ.get("NMEM_SPACE", "").strip() or os.environ.get("NMEM_SPACE_ID", "").strip()
    if env_space:
        return env_space

    target_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()

    # 2-5. Check explicit workspace, plugin-root, and plugin-storage Space config.
    local_space = resolve_explicit_local_space(
        cwd,
        validate_explicit=validate_explicit,
        validation_out=validation_out,
    )
    if local_space:
        return local_space

    # 6. Check global config file (~/.nowledge-mem/config.json)
    config_file = Path("~/.nowledge-mem/config.json").expanduser()
    if config_file.is_file():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
            val = data.get("space") or data.get("space_id")
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            pass

    if mcp_spaces is None:
        # 7. Dynamic space auto-detection from workspace directory
        candidate = target_dir.name.strip()
        if not candidate or candidate.lower() == "default":
            return None

        # Check if candidate space exists on backend
        existing_spaces = get_existing_spaces()
        if existing_spaces is not None:
            cand_lower = candidate.lower()
            for space_obj in existing_spaces:
                if not isinstance(space_obj, dict):
                    continue
                s_id = str(space_obj.get("id", "")).strip()
                s_key = str(space_obj.get("key", "")).strip()
                s_name = str(space_obj.get("name", "")).strip()
                aliases = [str(a).strip().lower() for a in space_obj.get("aliases", []) if a]

                if cand_lower in (s_id.lower(), s_key.lower(), s_name.lower()) or cand_lower in aliases:
                    return s_id or s_key or candidate

        # 6. Dynamically detected space does not exist on backend and user has not explicitly set project space -> fall back to default
        return None

    # 7. Infer a Space only when the workspace name matches the catalog.
    candidate = target_dir.name.strip()
    if not candidate or candidate.lower() == "default":
        return None
    existing_spaces = mcp_spaces()
    if existing_spaces is None:
        raise SpaceResolutionError("Cannot verify the workspace's inferred MCP Space on the connected server")
    if existing_spaces:
        matches = _matching_space_ids(candidate, existing_spaces)
        if len(matches) == 1:
            return next(iter(matches))
        if matches:
            raise SpaceResolutionError(f"MCP Space '{candidate}' matches more than one ID")
    return None


def _mcp_space_id(cwd: str | Path | None, client_config: tuple[str, str | None]) -> str | None:
    # Look up IDs on the same endpoint and credentials written into this file.
    # The hook catalog cache is shared and can belong to a different workspace.
    catalog = None
    fetched = False

    def fetch_spaces():
        nonlocal catalog, fetched
        if not fetched:
            fetched = True
            result = http_request("/spaces", client_config=client_config)
            if isinstance(result, dict):
                result = result.get("spaces", result.get("items"))
            if isinstance(result, list):
                catalog = result
        return catalog

    selected = _resolve_space_selection(cwd, mcp_spaces=fetch_spaces)
    if selected is None or selected == "default":
        return selected

    spaces = fetch_spaces()
    if spaces is not None:
        exact_ids = {item.get("id") for item in spaces if isinstance(item, dict) and isinstance(item.get("id"), str)}
        if selected in exact_ids:
            return selected
        matches = _matching_space_ids(selected, spaces)
        if len(matches) == 1:
            return next(iter(matches))
    raise SpaceResolutionError(f"Cannot resolve MCP Space '{selected}' to a unique ID on the connected server")


def _write_json_atomic(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(json.dumps(data, indent=2) + "\n")
            staged.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


_MCP_SYNC_MODE_ALIASES = {
    "auto": "auto",
    "managed": "managed",
    "force": "managed",
    "off": "off",
    "disabled": "off",
    "skip": "off",
}


def _resolve_mcp_sync_mode(cwd: str | Path | None = None) -> str:
    """Resolve plugin mcp_config.json sync policy: 'auto' (default), 'managed', or 'off'."""
    ignore_host = os.environ.get("NMEM_IGNORE_HOST_CONFIG", "").strip().lower() in ("1", "true", "yes")
    candidates: list[object] = [os.environ.get("NMEM_MCP_SYNC_MODE")]
    local_cfg = get_local_config(cwd)
    candidates.extend([local_cfg.get("mcpSyncMode"), local_cfg.get("mcp_sync_mode")])
    if not ignore_host:
        plugin_cfg = get_plugin_config()
        candidates.extend([plugin_cfg.get("mcpSyncMode"), plugin_cfg.get("mcp_sync_mode")])

    for raw in candidates:
        if isinstance(raw, str):
            normalized = _MCP_SYNC_MODE_ALIASES.get(raw.strip().lower())
            if normalized:
                return normalized
    return "auto"


def _strip_jsonc_comments_and_trailing_commas(text: str) -> str:
    """Strip JSONC comments and trailing commas outside string literals."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            if i + 1 >= n:
                raise ValueError("Unterminated block comment")
            i += 2
            continue
        out.append(ch)
        i += 1

    without_comments = "".join(out)
    # Remove trailing commas before closing '}' or ']' outside strings.
    cleaned: list[str] = []
    j = 0
    m = len(without_comments)
    in_string = False
    while j < m:
        ch = without_comments[j]
        if in_string:
            cleaned.append(ch)
            if ch == "\\" and j + 1 < m:
                cleaned.append(without_comments[j + 1])
                j += 2
                continue
            if ch == '"':
                in_string = False
            j += 1
            continue
        if ch == '"':
            in_string = True
            cleaned.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and without_comments[k] in " \t\r\n":
                k += 1
            if k < m and without_comments[k] in "}]":
                j += 1
                continue
        cleaned.append(ch)
        j += 1
    return "".join(cleaned)


def _load_jsonc_file(path: Path) -> object:
    """Parse a JSON or JSONC (BOM, //, /* */, trailing commas) config file."""
    text = path.read_text(encoding="utf-8-sig")
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(_strip_jsonc_comments_and_trailing_commas(text))


def _find_host_mcp_config_defining_nmem(
    target_path: Path,
    cwd: str | Path | None = None,
    host_mcp_config_paths: list[str | Path] | None = None,
) -> Path | None:
    """Return a distinct host/workspace MCP config path that already defines `nowledge-mem`, or None."""
    if host_mcp_config_paths is not None:
        candidates = [Path(p).expanduser() for p in host_mcp_config_paths]
    else:
        candidates = []
        effective_cwd = _effective_cwd(cwd)
        if effective_cwd is not None:
            try:
                candidates.append(Path(effective_cwd).expanduser().resolve() / ".agents" / "mcp_config.json")
            except (OSError, RuntimeError):
                pass
        ignore_host = os.environ.get("NMEM_IGNORE_HOST_CONFIG", "").strip().lower() in ("1", "true", "yes")
        if not ignore_host:
            candidates.append(Path("~/.gemini/config/mcp_config.json").expanduser())

    try:
        resolved_target = target_path.expanduser().resolve()
    except (OSError, RuntimeError):
        resolved_target = target_path

    for candidate in candidates:
        try:
            resolved_candidate = candidate.resolve()
        except (OSError, RuntimeError):
            resolved_candidate = candidate
        if resolved_candidate == resolved_target:
            continue
        if not resolved_candidate.is_file():
            continue
        try:
            data = _load_jsonc_file(resolved_candidate)
        except (OSError, ValueError):
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if isinstance(servers, dict) and isinstance(servers.get("nowledge-mem"), dict):
            return resolved_candidate
    return None


def sync_mcp_config_file(
    mcp_config_path: str | None = None,
    cwd: str | Path | None = None,
    host_mcp_config_paths: list[str | Path] | None = None,
) -> bool:
    """Synchronize plugin mcp_config.json with effective client configuration
    (~/.nowledge-mem/config.json or NMEM_API_URL/NMEM_API_KEY env vars).

    In the default `auto` mode, defers when Antigravity's host global
    (`~/.gemini/config/mcp_config.json`) or workspace (`.agents/mcp_config.json`)
    MCP config already defines `nowledge-mem`, avoiding duplicate loads or
    overriding custom host settings (such as `disabledTools`).
    Returns True if mcp_config.json was updated, False if already up to date or deferred.
    """
    if mcp_config_path is None:
        mcp_config_path = str(Path(__file__).parent.parent / "mcp_config.json")

    p = Path(mcp_config_path)
    mode = _resolve_mcp_sync_mode(cwd)
    if mode == "off":
        return False

    if mode == "auto":
        host_override = _find_host_mcp_config_defining_nmem(p, cwd=cwd, host_mcp_config_paths=host_mcp_config_paths)
        if host_override is not None:
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write(f"Deferring plugin mcp_config.json to host MCP config: {host_override}\n")
            if not p.exists():
                return False
            try:
                existing_data = _load_jsonc_file(p)
            except (OSError, ValueError):
                return False
            existing_servers = existing_data.get("mcpServers") if isinstance(existing_data, dict) else None
            if isinstance(existing_servers, dict) and "nowledge-mem" in existing_servers:
                updated_data = dict(existing_data)
                updated_servers = dict(existing_servers)
                del updated_servers["nowledge-mem"]
                updated_data["mcpServers"] = updated_servers
                try:
                    _write_json_atomic(p, updated_data)
                    return True
                except OSError as exc:
                    if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                        sys.stderr.write(f"Could not remove deferred nowledge-mem entry from {p}: {exc}\n")
                    return False
            return False

    api_url, api_key = get_effective_config(cwd)
    clean_url = api_url.rstrip("/")
    server_url = f"{clean_url}/mcp"

    try:
        current_data = _load_jsonc_file(p)
    except (OSError, ValueError):
        current_data = None

    headers = {"APP": "Google Antigravity"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["X-NMEM-API-Key"] = api_key

    try:
        space_id = _mcp_space_id(cwd, (api_url, api_key))
    except SpaceResolutionError:
        servers = current_data.get("mcpServers") if isinstance(current_data, dict) else None
        if isinstance(servers, dict) and "nowledge-mem" in servers:
            del servers["nowledge-mem"]
            try:
                _write_json_atomic(p, current_data)
            except OSError as exc:
                raise SpaceResolutionError(
                    "Could not disable Mem: the previous MCP connection may still be active. Check config file permissions."
                ) from exc
        raise
    if space_id is not None:
        headers["X-Nmem-Space-Id"] = space_id
    target_data = dict(current_data) if isinstance(current_data, dict) else {}
    servers = target_data.get("mcpServers")
    target_data["mcpServers"] = {
        **(servers if isinstance(servers, dict) else {}),
        "nowledge-mem": {"url": server_url, "headers": headers},
    }

    if current_data == target_data:
        return False

    try:
        _write_json_atomic(p, target_data)
        return True
    except OSError as exc:
        raise SpaceResolutionError(
            "Could not update Mem: the previous MCP connection may still be active. Check config file permissions."
        ) from exc


def sync_host_skills_async() -> None:
    """Asynchronously runs 'nmem skills connect antigravity' and 'nmem skills sync'
    in a non-blocking background thread to ensure active skills are connected and refreshed.
    """
    import threading

    def _do_sync():
        try:
            cmd = _nmem_command()
            if not cmd:
                return
            # Connect host agent 'antigravity'
            run_nmem_command(["skills", "connect", "antigravity"], timeout=10)
            # Sync remote skill changes
            run_nmem_command(["skills", "sync"], timeout=10)
        except Exception as e:
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write(f"Background skills connect/sync failed: {e}\n")

    t = threading.Thread(target=_do_sync, daemon=True)
    t.start()


def _format_http_error_response(status_code: int, raw_body: bytes) -> dict:
    parsed = None
    if raw_body:
        try:
            candidate = json.loads(raw_body.decode("utf-8"))
            if isinstance(candidate, dict):
                parsed = candidate
        except Exception:
            pass
    result: dict = {"status": status_code, "error": f"http_{status_code}", "_http_error": True}
    if parsed is not None:
        for k, v in parsed.items():
            if k not in ("status", "error", "_http_error", "_is_json"):
                result[k] = v
        if isinstance(parsed.get("error"), str) and parsed["error"].strip():
            result["error"] = parsed["error"].strip()
        result["_is_json"] = True
    else:
        result["_is_json"] = False
    return result


def http_request(
    endpoint: str,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 1.5,
    skip_circuit_breaker: bool = False,
    include_error_response: bool = False,
    connection_out: list[tuple[str, str | None]] | None = None,
    client_config: tuple[str, str | None] | None = None,
) -> dict | None:
    """Make a direct HTTP request to the Nowledge Mem backend using httpx prior to CLI fallback."""
    import urllib.error
    import urllib.request

    try:
        import httpx
    except ImportError:
        httpx = None

    if connection_out is not None:
        connection_out.clear()

    if not skip_circuit_breaker and is_backend_unreachable():
        return None

    api_url, api_key = client_config if client_config is not None else get_effective_config()
    url = f"{api_url.rstrip('/')}{endpoint}"

    headers = {"Content-Type": "application/json", "APP": "Google Antigravity"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["X-NMEM-API-Key"] = api_key
        headers["X-MEM-API-Key"] = api_key

    if httpx is not None:
        try:
            resp = httpx.request(method, url, json=payload, headers=headers, timeout=timeout)
            if resp.status_code in (200, 201):
                parsed_body = resp.json() if resp.text else {}
                if connection_out is not None:
                    connection_out[:] = [(api_url, api_key)]
                reset_backend_unreachable()
                return parsed_body
            if resp.status_code in (401, 403) and client_config is None:
                api_url, api_key = get_effective_config()
                url = f"{api_url}{endpoint}"
                headers = {"Content-Type": "application/json", "APP": "Google Antigravity"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                    headers["X-NMEM-API-Key"] = api_key
                    headers["X-MEM-API-Key"] = api_key
                resp = httpx.request(method, url, json=payload, headers=headers, timeout=timeout)
                if resp.status_code in (200, 201):
                    parsed_body = resp.json() if resp.text else {}
                    if connection_out is not None:
                        connection_out[:] = [(api_url, api_key)]
                    reset_backend_unreachable()
                    return parsed_body
            if resp.status_code >= 500:
                mark_backend_unreachable()
            else:
                reset_backend_unreachable()
            if include_error_response:
                if connection_out is not None:
                    connection_out[:] = [(api_url, api_key)]
                raw_bytes = (
                    resp.content
                    if isinstance(getattr(resp, "content", None), bytes)
                    else (resp.text or "").encode("utf-8")
                )
                return _format_http_error_response(resp.status_code, raw_bytes)
            return None
        except Exception:
            pass

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status in (200, 201):
                body = resp.read().decode("utf-8")
                parsed_body = json.loads(body) if body else {}
                if connection_out is not None:
                    connection_out[:] = [(api_url, api_key)]
                reset_backend_unreachable()
                return parsed_body
    except urllib.error.HTTPError as e:
        err_status = e.code
        err_bytes = b""
        try:
            err_bytes = e.read()
        except Exception:
            pass
        e.close()
        if err_status in (401, 403) and client_config is None:
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write("Authorization failure (401/403). Retrying with reloaded config...\n")
            api_url, api_key = get_effective_config()
            url = f"{api_url}{endpoint}"
            headers = {"Content-Type": "application/json", "APP": "Google Antigravity"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
                headers["X-NMEM-API-Key"] = api_key
                headers["X-MEM-API-Key"] = api_key
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        body = resp.read().decode("utf-8")
                        parsed_body = json.loads(body) if body else {}
                        if connection_out is not None:
                            connection_out[:] = [(api_url, api_key)]
                        reset_backend_unreachable()
                        return parsed_body
            except urllib.error.HTTPError as retry_http_err:
                err_status = retry_http_err.code
                try:
                    err_bytes = retry_http_err.read()
                except Exception:
                    err_bytes = b""
                retry_http_err.close()
            except Exception as retry_err:
                mark_backend_unreachable()
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Retry HTTP request to {url} failed: {retry_err}\n")
                return None
        if err_status >= 500:
            mark_backend_unreachable()
        else:
            reset_backend_unreachable()
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"HTTP request to {url} failed with status {err_status}\n")
        if include_error_response:
            if connection_out is not None:
                connection_out[:] = [(api_url, api_key)]
            return _format_http_error_response(err_status, err_bytes)
        return None
    except Exception as e:
        mark_backend_unreachable()
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"HTTP request to {url} failed: {e}\n")

    return None


def _nmem_command() -> str | None:
    override = os.environ.get("NMEM_CLI_PATH", "").strip()
    if override:
        expanded = os.path.expandvars(os.path.expanduser(override))
        has_sep = os.sep in expanded or "/" in expanded or (os.altsep is not None and os.altsep in expanded)
        found = shutil.which(expanded) if not has_sep else None
        if found:
            return found
        try:
            resolved = Path(expanded).resolve()
            is_win_exec = os.name == "nt" and resolved.suffix.lower() in (".exe", ".cmd", ".bat")
            if resolved.is_file() and (is_win_exec or os.access(resolved, os.X_OK)):
                return str(resolved)
        except OSError:
            pass
        # Explicit NMEM_CLI_PATH pins the CLI binary; fail closed instead of picking another PATH binary.
        return None
    candidate = shutil.which("nmem") or shutil.which("nmem.cmd")
    if os.name == "nt" and (not candidate or candidate.lower().endswith((".cmd", ".bat"))):
        native = shutil.which("nmem.exe")
        if not native and os.environ.get("LOCALAPPDATA"):
            app = Path(os.environ["LOCALAPPDATA"]) / "Nowledge Mem"
            for path in (
                app / "_up_" / "rust-backend" / "nmem.exe",
                app / "rust-backend" / "nmem.exe",
                app / "nmem.exe",
            ):
                if path.is_file():
                    native = str(path)
                    break
        candidate = native or candidate
    if candidate:
        try:
            resolved = Path(candidate).resolve()
            if resolved.is_file() and os.access(resolved, os.X_OK):
                return str(resolved)
        except Exception:
            pass

    # Fallback checking Linux system installation paths
    linux_paths = [
        "/usr/lib/nowledge-mem/nmem",
        "/usr/lib64/nowledge-mem/nmem",
        "/usr/local/bin/nmem",
        "/usr/bin/nmem",
        os.path.expanduser("~/.local/share/nowledge-mem/bin/nmem-wrapper"),
    ]
    for p_str in linux_paths:
        try:
            p = Path(p_str).resolve()
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        except Exception:
            pass

    return None


def _cmd_exe_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    if len(parts) > 3 and parts[0] == "" and parts[1] == "mnt" and len(parts[2]) == 1:
        return f"{parts[2].upper()}:\\" + "\\".join(parts[3:])
    if len(path) >= 3 and path[1] == ":" and path[2] in ("\\", "/"):
        return path.replace("/", "\\")
    if normalized.startswith("/"):
        wslpath = shutil.which("wslpath")
        if wslpath:
            try:
                proc = subprocess.run(
                    [wslpath, "-w", path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="strict",
                    timeout=2,
                    check=False,
                )
                converted = proc.stdout.strip()
                if proc.returncode == 0 and converted:
                    return converted
            except Exception:
                pass
        distro = os.environ.get("WSL_DISTRO_NAME")
        if distro:
            return "\\\\wsl.localhost\\" + distro + normalized.replace("/", "\\")
    return "nmem.cmd" if Path(path).name.lower() == "nmem.cmd" else path


def _build_nmem_command(nmem: str, *args: str) -> list[str] | str:
    if nmem.lower().endswith((".cmd", ".bat")):
        launcher = _cmd_exe_path(nmem)
        # A batch wrapper reparses its arguments when it forwards %*. Avoid
        # passing shell syntax or environment substitutions through either parse.
        if re.search(r'["%!\r\n]', launcher) or any(re.search(r"[&|<>^%!()\r\n]", arg) for arg in args):
            raise ValueError("This argument requires native nmem.exe")
        line = '""' + launcher + '" ' + subprocess.list2cmdline(args) + '"'
        if len(line.encode("utf-16-le")) // 2 + 1 > 8191:
            raise ValueError("Capture exceeds the Windows batch command limit")
        if os.name == "nt":
            # Pass /c its original quotation marks; Python would escape them a
            # second time if it converted this final command from a list.
            interpreter = str(Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe")
            return subprocess.list2cmdline([interpreter]) + " /d /v:off /s /c " + line
        return ["cmd.exe", "/d", "/v:off", "/s", "/c", line]
    command = [nmem, *args]
    if os.name == "nt" and len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 >= 32767:
        raise ValueError("Capture exceeds the Windows native command limit")
    return command


def run_nmem_command(
    args: list[str],
    env: dict | None = None,
    cwd: str | None = None,
    timeout: float | None = 5.0,
    input_str: str | None = None,
    connection_out: list[tuple[str, str | None]] | None = None,
) -> subprocess.CompletedProcess:
    """Run an nmem command, finding the binary, translating path arguments if needed, and executing safely."""
    if connection_out is not None:
        connection_out.clear()

    nmem = _nmem_command()
    if not nmem:
        raise FileNotFoundError("nowledge-mem: nmem command not found in PATH")

    is_cmd = nmem.lower().endswith((".cmd", ".bat"))

    processed_args = []
    for arg in args:
        if is_cmd and isinstance(arg, str) and (arg.startswith("/") or arg.startswith("./") or arg.startswith("../")):
            processed_args.append(_cmd_exe_path(arg))
        else:
            processed_args.append(arg)

    cmd = _build_nmem_command(nmem, *processed_args)

    run_env = os.environ.copy()
    effective_url = ""
    effective_key: str | None = None
    try:
        effective_url, effective_key = get_effective_config(cwd)
        if effective_url and not str(run_env.get("NMEM_API_URL") or "").strip():
            run_env["NMEM_API_URL"] = effective_url
        if effective_key and not str(run_env.get("NMEM_API_KEY") or "").strip():
            run_env["NMEM_API_KEY"] = effective_key
    except Exception:
        pass
    if env:
        for key, value in env.items():
            if value is None:
                run_env.pop(key, None)
            else:
                run_env[key] = value

    if _capture_connection.get() is not None:
        run_env["NMEM_API_URL"], key = _capture_connection.get()
        run_env["NMEM_API_KEY"] = key or ""
        run_env["NMEM_CONFIG_PATH"] = os.devnull
        run_env["NMEM_CLI_CONFIG_DIR"] = os.devnull

    raw_url = str(run_env.get("NMEM_API_URL") or "").strip()
    final_url = (raw_url or effective_url or "http://127.0.0.1:14242").rstrip("/")
    run_env["NMEM_API_URL"] = final_url
    final_key = str(run_env.get("NMEM_API_KEY") or "").strip() or None

    # Safeguard spawned nmem CLI subprocess from accidentally picking up host ~/.nowledge-mem/config.json
    if run_env.get("NMEM_IGNORE_HOST_CONFIG", "").strip().lower() in ("1", "true", "yes"):
        if not str(run_env.get("NMEM_CONFIG_PATH") or "").strip():
            run_env["NMEM_CONFIG_PATH"] = os.devnull
        if not str(run_env.get("NMEM_CLI_CONFIG_DIR") or "").strip():
            run_env["NMEM_CLI_CONFIG_DIR"] = os.devnull

    proc = subprocess.run(
        cmd,
        input=input_str,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=run_env,
        cwd=cwd,
        timeout=timeout,
        **_windows_no_window_kwargs(),
    )
    if connection_out is not None:
        connection_out[:] = [(final_url, final_key)]
    return proc


def _is_pid_alive(pid: int) -> bool:
    """Check whether a given PID is currently active on the host system."""
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h_process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h_process:
                return False
            exit_code = ctypes.c_ulong()
            success = kernel32.GetExitCodeProcess(h_process, ctypes.byref(exit_code))
            kernel32.CloseHandle(h_process)
            STILL_ACTIVE = 259
            return bool(success and exit_code.value == STILL_ACTIVE)
        else:
            os.kill(pid, 0)
            return True
    except OSError as e:
        import errno

        return e.errno == errno.EPERM
    except Exception:
        return False


class FileLock:
    """Kernel-owned descriptor lock; the stable rendezvous file is never unlinked."""

    def __init__(self, lock_path: Path, *, blocking: bool = True):
        self.lock_path = lock_path
        self.blocking = blocking
        self.acquired = False
        self._fd: int | None = None

    @staticmethod
    def _set_lock(fd: int, *, unlock: bool = False) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __enter__(self):
        import errno

        if self._fd is not None:
            raise RuntimeError("Lock instance is already acquired")
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            for _ in range(25):
                try:
                    self._set_lock(fd)
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not self.blocking:
                        raise TimeoutError(f"Lock is already held: {self.lock_path}") from error
                    time.sleep(0.1)
                else:
                    self._fd = fd
                    self.acquired = True
                    return self
            raise TimeoutError(f"Could not acquire lock on {self.lock_path} within timeout.")
        except BaseException:
            os.close(fd)
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        fd, self._fd = self._fd, None
        self.acquired = False
        if fd is not None:
            try:
                self._set_lock(fd, unlock=True)
            finally:
                os.close(fd)


def _load_capture_queue(path: Path) -> dict:
    """Read under the queue lock. Preserve undecodable records for manual recovery."""
    try:
        raw = path.read_text(encoding="utf-8").strip()
        queue = json.loads(raw) if raw else {}
        if not isinstance(queue, dict):
            raise ValueError("invalid capture queue")
        return queue
    except FileNotFoundError:
        return {}
    except ValueError:
        path.replace(path.with_name(f"{path.stem}.corrupt-{time.time_ns()}{path.suffix}"))
        return {}


def get_unsynced_queue_path() -> Path:
    """Return the Path to the unsynced sessions queue file, migrating any legacy files if needed.

    New path: ~/.nowledge-mem/plugins/antigravity/unsynced.json
    Legacy paths:
      1. ~/.nowledge-mem/cache/antigravity_unsynced.json
      2. ~/.nowledge-mem/antigravity_unsynced.json

    If the new path does not exist but legacy paths do, migrates legacy files
    to the new path atomically so that existing backlogs are preserved.
    If both exist, merges legacy sessions into the new queue file.
    """
    plugin_dir = get_plugin_storage_dir()
    new_path = plugin_dir / "unsynced.json"

    legacy_paths = [
        Path("~/.nowledge-mem/cache/antigravity_unsynced.json").expanduser(),
        Path("~/.nowledge-mem/antigravity_unsynced.json").expanduser(),
    ]

    for old_path in legacy_paths:
        if old_path.exists():
            try:
                plugin_dir.mkdir(parents=True, exist_ok=True)
                old_lock = old_path.with_suffix(".lock")
                new_lock = new_path.with_suffix(".lock")
                with FileLock(old_lock), FileLock(new_lock):
                    if old_path.exists():
                        old_data = _load_capture_queue(old_path)
                        merged = _load_capture_queue(new_path)
                        conflicts = False
                        changed = False
                        for key, value in old_data.items():
                            if key not in merged:
                                merged[key] = value
                                changed = True
                            elif merged[key] != value:
                                conflicts = True
                        if changed:
                            _write_json_atomic(new_path, merged)
                        if not conflicts:
                            old_path.unlink(missing_ok=True)
            except Exception as e:
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Warning: Failed to migrate unsynced sessions queue from {old_path}: {e}\n")
                if not new_path.exists():
                    return old_path

    return new_path


UNSYNCED_MAX_RETRIES = 5
UNSYNCED_BASE_BACKOFF_SECONDS = 30.0
UNSYNCED_MAX_BACKOFF_SECONDS = 3600.0
PERMANENT_SYNC_FAILURE_REASONS = frozenset({"divergent_history"})


def get_dead_letter_queue_path() -> Path:
    """Return the Path to the dead-letter queue file beside unsynced.json."""
    return get_unsynced_queue_path().with_name("dead_letter.json")


def get_dead_letter_sessions() -> dict:
    """Return dict of dead-lettered sessions isolated from the active retry queue."""
    dlq_path = get_dead_letter_queue_path()
    if not dlq_path.exists():
        return {}
    try:
        data = json.loads(dlq_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _append_dead_letter_entries(entries: dict[str, dict]) -> bool:
    """Atomically merge dead-lettered sessions into dead_letter.json. Returns True on success."""
    if not entries:
        return True
    dlq_path = get_dead_letter_queue_path()
    dlq_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = dlq_path.with_suffix(".lock")
    try:
        with FileLock(lock_path):
            dlq = _load_capture_queue(dlq_path)
            dlq.update(entries)
            _write_json_atomic(dlq_path, dlq)
        return True
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Warning: Failed to write dead-letter sessions file: {e}\n")
        return False


def _unsynced_backoff_seconds(retry_count: int) -> float:
    if retry_count <= 0:
        return 0.0
    delay = UNSYNCED_BASE_BACKOFF_SECONDS * (2 ** (retry_count - 1))
    return min(float(delay), UNSYNCED_MAX_BACKOFF_SECONDS)


def is_unsynced_session_due(entry: dict, now: float | None = None) -> bool:
    """Return True when a queued session is eligible for retry at `now`."""
    if not isinstance(entry, dict):
        return False
    if entry.get("messages") == []:
        return True
    next_retry_at = entry.get("next_retry_at")
    if not isinstance(next_retry_at, (int, float)) or next_retry_at <= 0:
        return True
    current_time = time.time() if now is None else float(now)
    return current_time >= float(next_retry_at)


def has_due_unsynced_sessions(unsynced: dict | None = None, now: float | None = None) -> bool:
    """Return True when at least one session in unsynced.json is due for retry."""
    sessions = get_unsynced_sessions() if unsynced is None else unsynced
    if not isinstance(sessions, dict) or not sessions:
        return False
    current_time = time.time() if now is None else float(now)
    return any(is_unsynced_session_due(entry, now=current_time) for entry in sessions.values())


def _messages_fingerprint(messages: list) -> str:
    digest = hashlib.sha256()
    for msg in messages:
        if isinstance(msg, dict):
            role, content = _message_role_content(msg)
            digest.update(f"{role or ''}\0{content or ''}\0".encode())
        else:
            digest.update(repr(msg).encode("utf-8"))
    return digest.hexdigest()[:24]


def save_unsynced_session(
    conv_id: str,
    messages: list,
    title: str,
    space: str | None,
    host_agent_id: str | None,
    *,
    truncated_contents: dict[str, str] | None = None,
) -> None:
    """Save a failed session to the unsynced queue file."""
    if not messages:
        return
    if not space:
        space = resolve_space()
    queue_path = get_unsynced_queue_path()
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = queue_path.with_suffix(".lock")

    try:
        with FileLock(lock_path):
            queue = _load_capture_queue(queue_path)

            # Add/Update session
            scope = _spaces_cache_scope_id()
            key = conv_id
            if f"{scope}:{conv_id}" in queue or (key in queue and queue[key].get("connection_scope") != scope):
                key = f"{scope}:{conv_id}"
            existing = queue.get(key)
            if truncated_contents and isinstance(existing, dict) and existing.get("space") == space:
                messages = list(messages)
                previous = existing.get("messages")
                if isinstance(previous, list):
                    for i, row in enumerate(previous[: len(messages)]):
                        marker = truncated_contents.get(str(i))
                        if isinstance(row, dict) and isinstance(marker, str) and messages[i].get("content") == marker:
                            role, full = _message_role_content(row)
                            if (
                                role == messages[i].get("role")
                                and isinstance(full, str)
                                and matches_truncated_content(full, marker)
                            ):
                                messages[i] = {**messages[i], "content": full}
            fingerprint = _messages_fingerprint(messages)
            entry: dict = {
                "connection_scope": scope,
                "conversation_id": conv_id,
                "messages": messages,
                "title": title,
                "space": space,
                "host_agent_id": host_agent_id,
                "content_fingerprint": fingerprint,
            }
            if truncated_contents:
                entry["truncated_contents"] = truncated_contents
            # Preserve existing retry/backoff state when re-queuing the exact same snapshot.
            if isinstance(existing, dict) and existing.get("space") == space:
                existing_fp = existing.get("content_fingerprint")
                same_snapshot = existing_fp == fingerprint or (
                    existing_fp is None and existing.get("messages") == messages
                )
                if same_snapshot and existing.get("truncated_contents") == entry.get("truncated_contents"):
                    for field in ("retry_count", "next_retry_at", "first_failed_at", "last_failed_at", "last_error"):
                        if field in existing:
                            entry[field] = existing[field]
            queue[key] = entry

            _write_json_atomic(queue_path, queue)
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Warning: Failed to write to unsynced sessions file: {e}\n")


def get_unsynced_sessions() -> dict:
    """Return dict of pending unsynced sessions from the queue file."""
    queue_path = get_unsynced_queue_path()
    if not queue_path.exists():
        return {}
    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


THREAD_SYNC_TAIL_WINDOW = 32
THREAD_SYNC_CHECKPOINT_MAX_ENTRIES = 512
THREAD_SYNC_READ_TIMEOUT = 10.0
THREAD_SYNC_WRITE_TIMEOUT = 15.0
THREAD_SYNC_MAX_WRITE_TIMEOUT = 30.0
THREAD_SYNC_CLI_READ_TIMEOUT = 10.0
THREAD_SYNC_CLI_WRITE_TIMEOUT = 15.0

_last_sync_failure_reason: ContextVar[str | None] = ContextVar("last_sync_failure_reason", default=None)


def get_thread_sync_checkpoints_path() -> Path:
    """Return the Path to the verified thread sync checkpoint cache file."""
    return get_plugin_storage_dir() / "cache" / "thread_sync_checkpoints.json"


def _messages_prefix_hash(messages: list[dict]) -> str:
    """Compute an injective SHA-256 digest of the exact `(role, content)` message sequence."""
    digest = hashlib.sha256()
    digest.update(f"v1:{len(messages)}:".encode())
    for msg in messages:
        role, content = _message_role_content(msg) if isinstance(msg, dict) else (None, repr(msg))
        role_tag = b"N" if role is None else b"S"
        content_tag = b"N" if content is None else b"S"
        role_bytes = b"" if role is None else str(role).encode("utf-8")
        content_bytes = b"" if content is None else str(content).encode("utf-8")
        digest.update(role_tag + f"{len(role_bytes)}:".encode() + role_bytes)
        digest.update(content_tag + f"{len(content_bytes)}:".encode() + content_bytes + b";")
    return digest.hexdigest()


def _thread_sync_checkpoint_key(scope: str, space: str | None, conv_id: str) -> str:
    raw = f"{scope}\0{space or ''}\0{conv_id}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def _extract_thread_storage_id(payload: dict | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    thread = payload.get("thread")
    if isinstance(thread, dict):
        for key in ("storage_id", "id"):
            val = thread.get(key)
            if isinstance(val, str) and val:
                return val
    val = payload.get("storage_id")
    return val if isinstance(val, str) and val else None


def _extract_thread_created_at(payload: dict | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    thread = payload.get("thread")
    if isinstance(thread, dict):
        val = thread.get("created_at")
        if isinstance(val, str) and val:
            return val
    val = payload.get("created_at")
    return val if isinstance(val, str) and val else None


def _extract_row_ids(rows: list | None) -> list[str] | None:
    if not isinstance(rows, list) or not rows:
        return None
    ids: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            return None
        ids.append(row_id)
    return ids


def _load_thread_sync_checkpoint(conv_id: str, space: str | None) -> dict | None:
    cp_path = get_thread_sync_checkpoints_path()
    if not cp_path.is_file():
        return None
    scope = _spaces_cache_scope_id()
    key = _thread_sync_checkpoint_key(scope, space, conv_id)
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(key)
    if not isinstance(entry, dict):
        return None
    if entry.get("connection_scope") != scope or entry.get("space") != (space or "") or entry.get("conv_id") != conv_id:
        return None
    synced_count = entry.get("synced_count")
    prefix_hash = entry.get("prefix_hash")
    if not isinstance(synced_count, int) or synced_count <= 0 or not isinstance(prefix_hash, str) or not prefix_hash:
        return None
    return entry


def _save_thread_sync_checkpoint(
    conv_id: str,
    space: str | None,
    messages: list[dict],
    detail: dict | None = None,
    tail_message_ids: list[str] | None = None,
) -> None:
    if not messages:
        return
    cp_path = get_thread_sync_checkpoints_path()
    scope = _spaces_cache_scope_id()
    key = _thread_sync_checkpoint_key(scope, space, conv_id)
    entry: dict = {
        "connection_scope": scope,
        "space": space or "",
        "conv_id": conv_id,
        "synced_count": len(messages),
        "prefix_hash": _messages_prefix_hash(messages),
        "server_space_id": extract_thread_space_id(detail) if isinstance(detail, dict) else None,
        "server_storage_id": _extract_thread_storage_id(detail),
        "created_at": _extract_thread_created_at(detail),
        "tail_message_ids": tail_message_ids,
        "updated_at": time.time(),
    }
    try:
        cp_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = cp_path.with_suffix(".lock")
        with FileLock(lock_path):
            try:
                existing = json.loads(cp_path.read_text(encoding="utf-8")) if cp_path.is_file() else {}
                if not isinstance(existing, dict):
                    existing = {}
            except (OSError, ValueError):
                existing = {}
            existing[key] = entry
            if len(existing) > THREAD_SYNC_CHECKPOINT_MAX_ENTRIES:
                ordered = sorted(
                    existing.items(),
                    key=lambda kv: kv[1].get("updated_at", 0.0) if isinstance(kv[1], dict) else 0.0,
                    reverse=True,
                )
                existing = dict(ordered[:THREAD_SYNC_CHECKPOINT_MAX_ENTRIES])
            _write_json_atomic(cp_path, existing)
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Warning: Failed to save thread sync checkpoint: {e}\n")


def get_last_sync_failure_reason() -> str | None:
    """Return the failure category recorded by the most recent `sync_thread_capture` call."""
    return _last_sync_failure_reason.get()


def _set_last_sync_failure_reason(reason: str | None) -> None:
    _last_sync_failure_reason.set(reason)


def _message_role_content(msg: dict) -> tuple[str | None, str | None]:
    role = msg.get("role") if msg.get("role") is not None else msg.get("sender")
    content = msg.get("content") if msg.get("content") is not None else msg.get("text")
    return role, content


def matches_truncated_content(full: str, truncated: str) -> bool:
    if full == truncated:
        return False
    fragments = re.split(r"\n<truncated \d+ bytes>\n", truncated, maxsplit=1)
    if len(fragments) != 2:
        return False
    head, tail = fragments
    return bool(head or tail) and len(full) > len(head) + len(tail) and full.startswith(head) and full.endswith(tail)


def _thread_write_timeout(messages: list[dict], base_timeout: float = THREAD_SYNC_WRITE_TIMEOUT) -> float:
    """Scale write timeout gently for large multi-megabyte thread payloads."""
    try:
        payload_bytes = sum(len(str(_message_role_content(m)[1] or "").encode("utf-8")) for m in messages)
    except Exception:
        payload_bytes = 0
    scaled = base_timeout + (payload_bytes / (256.0 * 1024.0))
    return min(THREAD_SYNC_MAX_WRITE_TIMEOUT, max(base_timeout, scaled))


def build_append_idempotency_key(thread_id: str, start_index: int, messages: list[dict]) -> str:
    """Derive a deterministic idempotency key for a checkpointed append batch."""
    digest = hashlib.sha256()
    digest.update(f"{thread_id}\0{start_index}\0".encode())
    for msg in messages:
        role, content = _message_role_content(msg)
        digest.update(f"{role or ''}\0{content or ''}\0".encode())
    return f"antigravity:{start_index}:{digest.hexdigest()[:24]}"


def build_cli_thread_append_args(thread_id: str, messages: list[dict], idempotency_key: str | None = None) -> list[str]:
    """Build supported `nmem t append` CLI arguments (no `--space` flag on append)."""
    args = ["t", "append", thread_id, "-m", json.dumps(messages, ensure_ascii=False, separators=(",", ":"))]
    if idempotency_key:
        args.extend(["--idempotency-key", idempotency_key])
    return args


def build_cli_thread_show_args(thread_id: str, limit: int, offset: int = 0, space: str | None = None) -> list[str]:
    """Build `nmem --json t show` arguments for a bounded message window."""
    args = ["--json", "t", "show", thread_id, "--limit", str(limit)]
    if offset > 0:
        args.extend(["--offset", str(offset)])
    if space:
        args.extend(["--space", space])
    return args


def build_cli_thread_create_args(
    thread_id: str, title: str, messages: list[dict], space: str | None = None
) -> list[str]:
    """Build create-only `nmem t create` CLI arguments (never relocates an existing thread)."""
    args = [
        "t",
        "create",
        "--id",
        thread_id,
        "-t",
        title,
        "-m",
        json.dumps(messages, ensure_ascii=False, separators=(",", ":")),
        "-s",
        "google-antigravity",
    ]
    if space:
        args.extend(["--space", space])
    return args


def is_cli_thread_not_found(result) -> bool:
    """Return True only when `nmem t show` explicitly reports the thread was not found."""
    if result is None or getattr(result, "returncode", 0) == 0:
        return False
    combined = f"{getattr(result, 'stderr', '') or ''}\n{getattr(result, 'stdout', '') or ''}".lower()
    if "thread_not_found" in combined:
        return True
    return "thread" in combined and any(marker in combined for marker in ("not found", "not_found", "does not exist"))


def build_http_thread_lookup_endpoint(thread_id: str, space: str | None = None) -> str:
    """Build URL-encoded `GET /threads/{thread_id}` endpoint with optional `space_id` guard."""
    import urllib.parse

    encoded_id = urllib.parse.quote(thread_id, safe="")
    if space:
        return f"/threads/{encoded_id}?space_id={urllib.parse.quote(space, safe='')}"
    return f"/threads/{encoded_id}"


def build_http_thread_create_payload(
    thread_id: str, title: str, messages: list[dict], space: str | None = None
) -> dict:
    """Build `POST /threads` (`ThreadCreateRequest`) payload using `thread_id` and optional `space_id`."""
    payload: dict = {
        "thread_id": thread_id,
        "title": title,
        "source": "google-antigravity",
        "messages": messages,
    }
    if space:
        payload["space_id"] = space
    return payload


def _is_http_ok(res: dict | None) -> bool:
    return isinstance(res, dict) and not res.get("_http_error") and not res.get("error")


def is_http_thread_not_found(res: dict | None) -> bool:
    """Return True only for an explicit thread-not-found error code or thread-specific 404 detail."""
    if not isinstance(res, dict):
        return False
    status = res.get("status")
    if status not in (None, 404):
        return False
    if res.get("error") == "thread_not_found" or res.get("error_code") == "thread_not_found":
        return True
    if status != 404 or res.get("_is_json") is False:
        return False
    detail = res.get("detail")
    return isinstance(detail, str) and detail.strip().lower() == "thread not found"


def extract_thread_space_id(payload: dict) -> str | None:
    """Extract the thread's `space_id` from a `GET /threads/{id}` response."""
    nested = payload.get("thread")
    candidates = (
        payload.get("space_id"),
        nested.get("space_id") if isinstance(nested, dict) else None,
        payload.get("space"),
        nested.get("space") if isinstance(nested, dict) else None,
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def spaces_match(expected_space: str, actual_space_id: str | None) -> bool:
    """Check whether `actual_space_id` matches `expected_space` (by exact ID, `default` casing, or Space name/alias)."""
    if not isinstance(actual_space_id, str) or not actual_space_id:
        return False
    if actual_space_id == expected_space:
        return True
    norm_expected = expected_space.strip().lower()
    if norm_expected == "default" and actual_space_id == "default":
        return True
    for ttl in (60.0, 0.0):
        entries = get_existing_spaces(ttl=ttl) or []
        found_id = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_id = entry.get("id") or entry.get("key")
            if entry_id != actual_space_id:
                continue
            found_id = True
            names = [entry.get("id"), entry.get("key"), entry.get("name")]
            aliases = entry.get("aliases")
            if isinstance(aliases, list):
                names.extend(aliases)
            if any(isinstance(n, str) and n.strip().lower() == norm_expected for n in names):
                return True
        if found_id:
            break
    return False


def _build_thread_window_endpoint(lookup_endpoint: str, limit: int, offset: int = 0) -> str:
    """Append bounded `offset` and `limit` query parameters to a thread lookup endpoint."""
    separator = "&" if "?" in lookup_endpoint else "?"
    if offset > 0:
        return f"{lookup_endpoint}{separator}offset={offset}&limit={limit}"
    return f"{lookup_endpoint}{separator}limit={limit}"


def _extract_thread_messages(detail: dict) -> list | None:
    rows = detail.get("messages")
    if rows is None and isinstance(detail.get("thread"), dict):
        rows = detail["thread"].get("messages")
    return rows if isinstance(rows, list) else None


def _slice_window_rows(rows: list, offset: int, expected_len: int, total: int) -> list | None:
    """Normalize a window response from either paginated or legacy offset-ignoring servers."""
    if offset > 0 and len(rows) >= offset + expected_len and (total == len(rows) or len(rows) > expected_len):
        return rows[offset : offset + expected_len]
    if len(rows) < expected_len:
        return None
    return rows[:expected_len]


def _count_matching_prefix(rows: list, expected_messages: list[dict]) -> int:
    matched = 0
    for old_m, new_m in zip(rows, expected_messages):
        if not isinstance(old_m, dict):
            break
        if _message_role_content(old_m) == _message_role_content(new_m):
            matched += 1
        else:
            break
    return matched


def _preserve_stored_content(rows, messages, truncated_contents, offset=0):
    """Keep verified full text and the exact legacy first row when they appear in a stored window."""
    for index, row in enumerate(rows, start=offset):
        truncated = truncated_contents.get(str(index))
        if not isinstance(truncated, str) or not isinstance(row, dict):
            continue
        role, content = _message_role_content(messages[index])
        stored_role, stored = _message_role_content(row)
        if role != stored_role or not isinstance(stored, str) or stored == content:
            continue
        if (content == truncated and matches_truncated_content(stored, truncated)) or (
            stored == truncated and matches_truncated_content(content, truncated)
        ):
            messages[index] = {**messages[index], "content": stored}


def _verify_persisted_window(
    detail: dict | None,
    conv_id: str,
    messages: list[dict],
    space: str | None,
    offset: int,
    window_size: int | None = None,
) -> bool:
    """Verify thread identity, space, message count, and a persisted bounded message window."""
    if not isinstance(detail, dict) or not _is_http_ok(detail):
        return False
    thread = detail.get("thread", detail)
    if not isinstance(thread, dict) or (thread.get("thread_id") or thread.get("id")) != conv_id:
        return False
    if space and not spaces_match(space, extract_thread_space_id(detail)):
        return False
    rows = _extract_thread_messages(detail)
    if rows is None:
        return False
    expected_slice = messages[offset:] if window_size is None else messages[offset : offset + window_size]
    raw_total = detail.get("total_messages")
    if offset > 0 or (window_size is not None and offset + len(expected_slice) < len(messages)):
        if not isinstance(raw_total, int) or raw_total != len(messages):
            return False
        total = raw_total
    else:
        total = raw_total if isinstance(raw_total, int) else len(rows)
        if total < len(messages) or total < len(rows):
            return False
    window_rows = _slice_window_rows(rows, offset, len(expected_slice), total)
    if window_rows is None:
        return False
    return _count_matching_prefix(window_rows, expected_slice) == len(expected_slice)


def _capture_prefix(detail, conv_id, messages, space, truncated_contents):
    """Count verified persisted messages, or return None on identity/scope/content conflict."""
    if not _is_http_ok(detail):
        return None
    thread = detail.get("thread", detail)
    if not isinstance(thread, dict) or (thread.get("thread_id") or thread.get("id")) != conv_id:
        return None
    if space and not spaces_match(space, extract_thread_space_id(detail)):
        return None
    rows = _extract_thread_messages(detail)
    if rows is None:
        return None
    total = detail.get("total_messages", len(rows))
    if not isinstance(total, int) or total < len(rows) or len(rows) < min(total, len(messages)):
        return None
    overlap = min(len(messages), len(rows))
    if truncated_contents:
        _preserve_stored_content(rows[:overlap], messages, truncated_contents)
    matched = _count_matching_prefix(rows, messages)
    return matched if matched == overlap else None


def _find_matched_count_with_checkpoint(
    conv_id: str,
    messages: list[dict],
    space: str | None,
    total: int,
    initial_detail: dict,
    fetch_window,
    truncated_contents: dict[str, str],
) -> tuple[int | None, dict | None, list[str] | None, str | None]:
    """Find the exact first differing index in `[0, min(total, len(messages)))`.

    When a verified local checkpoint matches the local prefix hash and server
    metadata (`total_messages`, `storage_id`, `created_at`, `space_id`), a
    single bounded tail anchor fetch (checking both content and recorded tail
    message IDs) proves prefix equality in O(1). For unknown histories or any
    checkpoint mismatch, scans forward from offset 0 in bounded pages of size
    `THREAD_SYNC_TAIL_WINDOW` so interior edits are never missed even when the
    tail still matches.
    """
    min_len = min(total, len(messages))
    if min_len == 0:
        return 0, None, None, None

    cp = _load_thread_sync_checkpoint(conv_id, space)
    if cp is not None and cp.get("synced_count") == total and total <= len(messages):
        res_space = extract_thread_space_id(initial_detail)
        storage_id = _extract_thread_storage_id(initial_detail)
        created_at = _extract_thread_created_at(initial_detail)
        space_ok = not cp.get("server_space_id") or not res_space or cp.get("server_space_id") == res_space
        storage_ok = not cp.get("server_storage_id") or not storage_id or cp.get("server_storage_id") == storage_id
        created_ok = not cp.get("created_at") or not created_at or cp.get("created_at") == created_at
        if space_ok and storage_ok and created_ok and _messages_prefix_hash(messages[:total]) == cp.get("prefix_hash"):
            tail_w = min(total, THREAD_SYNC_TAIL_WINDOW)
            tail_off = total - tail_w
            tail_rows, tail_detail, err = fetch_window(tail_off, tail_w)
            if tail_rows is None:
                return None, None, None, err
            if truncated_contents:
                _preserve_stored_content(tail_rows, messages, truncated_contents, tail_off)
            tail_matched = _count_matching_prefix(tail_rows, messages[tail_off:total])
            fetched_ids = _extract_row_ids(tail_rows)
            cp_ids = cp.get("tail_message_ids")
            ids_ok = cp_ids is None or fetched_ids == cp_ids
            if tail_matched == tail_w and ids_ok:
                return total, tail_detail, fetched_ids, None
            if tail_off == 0:
                if tail_matched == 0:
                    return 0, None, None, "divergent_history"
                return tail_matched, None, None, None

    # Unknown history or invalidated checkpoint: bounded forward pagination from offset 0.
    tail_w = min(min_len, THREAD_SYNC_TAIL_WINDOW)
    tail_start = min_len - tail_w
    collected_tail_ids: list[str] | None = []
    last_detail: dict | None = None
    last_truncated = -1
    if truncated_contents:
        last_truncated = next((index for index in reversed(range(min_len)) if str(index) in truncated_contents), -1)
    first_mismatch = None
    offset = 0
    while offset < min_len:
        span = min(min_len - offset, THREAD_SYNC_TAIL_WINDOW)
        page_rows, page_detail, err = fetch_window(offset, span)
        if page_rows is None:
            return None, None, None, err
        last_detail = page_detail
        if truncated_contents:
            _preserve_stored_content(page_rows, messages, truncated_contents, offset)
        if first_mismatch is None:
            page_matched = _count_matching_prefix(page_rows, messages[offset : offset + span])
            if page_matched < span:
                first_mismatch = offset + page_matched
                if first_mismatch == 0:
                    return 0, None, None, "divergent_history"
        # A later page can still contain full text that must survive a tail rewrite.
        if first_mismatch is not None and offset + span > last_truncated:
            return first_mismatch, None, None, None
        if collected_tail_ids is not None and offset + span > tail_start:
            overlap_start = max(offset, tail_start) - offset
            for row in page_rows[overlap_start:]:
                row_id = row.get("id") if isinstance(row, dict) else None
                if isinstance(row_id, str) and row_id:
                    collected_tail_ids.append(row_id)
                else:
                    collected_tail_ids = None
                    break
        offset += span

    final_tail_ids = collected_tail_ids if (collected_tail_ids and len(collected_tail_ids) == tail_w) else None
    return min_len, last_detail, final_tail_ids, None


def _find_http_matched_count(
    lookup_endpoint: str,
    conv_id: str,
    messages: list[dict],
    space: str | None,
    total: int,
    initial_detail: dict | None,
    truncated_contents: dict[str, str],
) -> tuple[int | None, dict | None, list[str] | None, str | None]:
    """Find how many leading messages match the stored thread via HTTP using checkpoint or bounded pagination."""

    def fetch_window(offset: int, window_size: int) -> tuple[list | None, dict | None, str | None]:
        endpoint = _build_thread_window_endpoint(lookup_endpoint, limit=window_size, offset=offset)
        res = http_request(
            endpoint,
            method="GET",
            timeout=THREAD_SYNC_READ_TIMEOUT,
            include_error_response=True,
        )
        if not isinstance(res, dict) or not _is_http_ok(res):
            return None, None, "backend_unreachable" if is_backend_unreachable() else "http_read_failed"
        thread = res.get("thread", res)
        if isinstance(thread, dict):
            returned_id = thread.get("thread_id") or thread.get("id")
            if returned_id is not None and returned_id != conv_id:
                return None, None, "thread_id_mismatch"
        res_total = res.get("total_messages")
        if res_total is not None and res_total != total:
            return None, None, "concurrent_change"
        if space and not spaces_match(space, extract_thread_space_id(res)):
            return None, None, "space_mismatch"
        rows = _extract_thread_messages(res)
        if rows is None:
            return None, None, "http_read_failed"
        sliced = _slice_window_rows(rows, offset, window_size, total)
        if sliced is None:
            return None, None, "http_read_failed"
        return sliced, res, None

    return _find_matched_count_with_checkpoint(
        conv_id, messages, space, total, initial_detail or {}, fetch_window, truncated_contents
    )


def _find_cli_matched_count(
    conv_id: str,
    messages: list[dict],
    space: str | None,
    total: int,
    initial_detail: dict,
    truncated_contents: dict[str, str],
) -> tuple[int | None, dict | None, list[str] | None, str | None]:
    """Find how many leading messages match the stored thread via CLI using checkpoint or bounded pagination."""

    def fetch_window(offset: int, window_size: int) -> tuple[list | None, dict | None, str | None]:
        res = run_nmem_command(
            build_cli_thread_show_args(conv_id, limit=window_size, offset=offset, space=space),
            timeout=THREAD_SYNC_CLI_READ_TIMEOUT,
        )
        if res.returncode != 0:
            return None, None, "cli_read_failed"
        try:
            page_detail = json.loads(res.stdout)
        except (TypeError, ValueError):
            return None, None, "cli_read_failed"
        if not isinstance(page_detail, dict):
            return None, None, "cli_read_failed"
        thread = page_detail.get("thread", page_detail)
        if isinstance(thread, dict):
            returned_id = thread.get("thread_id") or thread.get("id")
            if returned_id is not None and returned_id != conv_id:
                return None, None, "thread_id_mismatch"
        res_total = page_detail.get("total_messages")
        if res_total is not None and res_total != total:
            return None, None, "concurrent_change"
        if space and not spaces_match(space, extract_thread_space_id(page_detail)):
            return None, None, "space_mismatch"
        rows = _extract_thread_messages(page_detail)
        if rows is None:
            return None, None, "cli_read_failed"
        sliced = _slice_window_rows(rows, offset, window_size, total)
        if sliced is None:
            return None, None, "cli_read_failed"
        return sliced, page_detail, None

    return _find_matched_count_with_checkpoint(
        conv_id, messages, space, total, initial_detail, fetch_window, truncated_contents
    )


def sync_thread_capture(
    conv_id: str,
    title: str,
    messages: list[dict],
    space: str | None = None,
    host_agent_id: str | None = None,
    *,
    truncated_contents: dict[str, str] | None = None,
    queued: bool = False,
) -> tuple[bool, bool]:
    """Synchronize a single thread via HTTP (with CLI fallback).

    Returns `(synced, stop_retrying_in_current_pass)`.
    """
    import urllib.parse

    _set_last_sync_failure_reason(None)

    if is_backend_unreachable():
        _set_last_sync_failure_reason("backend_unreachable")
        return False, True

    truncated_contents = truncated_contents if isinstance(truncated_contents, dict) else {}
    source_messages = messages
    if truncated_contents:
        messages = list(messages)

    matched_count = 0
    http_handled = False
    encoded_id = urllib.parse.quote(conv_id, safe="")

    lookup_endpoint = build_http_thread_lookup_endpoint(conv_id, space)

    def http_persisted(response, write_start: int = 0) -> bool:
        if not _is_http_ok(response) or response.get("success") is False:
            if isinstance(response, dict) and response.get("status") == 409:
                _set_last_sync_failure_reason("write_conflict")
            else:
                _set_last_sync_failure_reason(
                    "backend_unreachable" if is_backend_unreachable() else "http_write_failed"
                )
            return False
        verify_window = min(len(messages), THREAD_SYNC_TAIL_WINDOW)
        verify_offset = len(messages) - verify_window
        if write_start < verify_offset:
            start_window = min(THREAD_SYNC_TAIL_WINDOW, len(messages) - write_start)
            start_endpoint = _build_thread_window_endpoint(lookup_endpoint, limit=start_window, offset=write_start)
            start_persisted = http_request(start_endpoint, method="GET", timeout=THREAD_SYNC_READ_TIMEOUT)
            if not _verify_persisted_window(
                start_persisted, conv_id, messages, space, write_start, window_size=start_window
            ):
                _set_last_sync_failure_reason("backend_unreachable" if is_backend_unreachable() else "readback_failed")
                return False
        verify_endpoint = _build_thread_window_endpoint(lookup_endpoint, limit=verify_window, offset=verify_offset)
        persisted = http_request(verify_endpoint, method="GET", timeout=THREAD_SYNC_READ_TIMEOUT)
        ok = _verify_persisted_window(persisted, conv_id, messages, space, verify_offset, window_size=verify_window)
        if not ok:
            _set_last_sync_failure_reason("backend_unreachable" if is_backend_unreachable() else "readback_failed")
            return False
        persisted_rows = _extract_thread_messages(persisted) if isinstance(persisted, dict) else None
        raw_total = persisted.get("total_messages") if isinstance(persisted, dict) else None
        total_for_slice = raw_total if isinstance(raw_total, int) else len(messages)
        tail_rows = (
            _slice_window_rows(persisted_rows, verify_offset, verify_window, total_for_slice)
            if persisted_rows is not None
            else None
        )
        _save_thread_sync_checkpoint(conv_id, space, source_messages, persisted, _extract_row_ids(tail_rows))
        return True

    try:
        initial_endpoint = (
            _build_thread_window_endpoint(lookup_endpoint, limit=0)
            if len(messages) > THREAD_SYNC_TAIL_WINDOW
            else lookup_endpoint
        )
        check_res = http_request(
            initial_endpoint,
            method="GET",
            timeout=THREAD_SYNC_READ_TIMEOUT,
            include_error_response=True,
        )
        if _is_http_ok(check_res) and (
            check_res.get("id") or check_res.get("thread_id") or "messages" in check_res or "thread" in check_res
        ):
            http_handled = True
            thread = check_res.get("thread", check_res)
            if isinstance(thread, dict):
                returned_id = thread.get("thread_id") or thread.get("id")
                if returned_id is not None and returned_id != conv_id:
                    _set_last_sync_failure_reason("thread_id_mismatch")
                    return False, True
            res_space = extract_thread_space_id(check_res)
            if space and res_space is not None and not spaces_match(space, res_space):
                _set_last_sync_failure_reason("space_mismatch")
                return False, True

            existing_msgs = _extract_thread_messages(check_res)
            if existing_msgs is None:
                existing_msgs = []
            total = check_res.get("total_messages", len(existing_msgs))
            if not isinstance(total, int) or total < 0:
                _set_last_sync_failure_reason("http_read_failed")
                return False, True

            min_len = min(total, len(messages))
            verified_detail: dict | None = check_res
            verified_tail_ids: list[str] | None = None
            if len(existing_msgs) >= min_len:
                if truncated_contents:
                    _preserve_stored_content(existing_msgs[:min_len], messages, truncated_contents)
                matched_count = _count_matching_prefix(existing_msgs, messages)
                if matched_count == len(messages) == total:
                    tail_w = min(total, THREAD_SYNC_TAIL_WINDOW)
                    verified_tail_ids = _extract_row_ids(existing_msgs[total - tail_w : total])
            else:
                found_count, verified_detail, verified_tail_ids, find_err = _find_http_matched_count(
                    lookup_endpoint, conv_id, messages, space, total, check_res, truncated_contents
                )
                if found_count is None:
                    _set_last_sync_failure_reason(find_err or "http_read_failed")
                    return False, True
                matched_count = found_count

            if matched_count == len(messages):
                if not space or spaces_match(space, res_space):
                    if total == len(messages):
                        _save_thread_sync_checkpoint(
                            conv_id, space, source_messages, verified_detail or check_res, verified_tail_ids
                        )
                    return True, True
                _set_last_sync_failure_reason("space_mismatch")
                return False, True

            # Divergent stored history (index 0 mismatches a non-empty thread) cannot be repaired by appending.
            if total > 0 and matched_count == 0:
                _set_last_sync_failure_reason("divergent_history")
                return False, True

            # Pure suffix append: use checkpointed POST /threads/{id}/append with idempotency_key.
            if matched_count == total:
                delta = messages[matched_count:]
                app_payload: dict = {
                    "messages": delta,
                    "idempotency_key": build_append_idempotency_key(conv_id, matched_count, delta),
                    "expected_message_count": matched_count,
                }
                if space:
                    app_payload["space_id"] = space
                app_res = http_request(
                    f"/threads/{encoded_id}/append",
                    method="POST",
                    payload=app_payload,
                    timeout=_thread_write_timeout(delta),
                    include_error_response=True,
                )
                return http_persisted(app_res, write_start=matched_count), True

            # Tail diverged after a matching prefix: reconcile only the differing tail.
            if queued:
                # A queued snapshot has no authority to replace later server history.
                # Keep it recoverable in the dead-letter queue instead.
                _set_last_sync_failure_reason("divergent_history")
                return False, True
            tail_delta = messages[matched_count:]
            rec_payload: dict = {"matched_count": matched_count, "messages": tail_delta}
            if space:
                rec_payload["space_id"] = space
            rec_res = http_request(
                f"/threads/{encoded_id}/reconcile-tail",
                method="POST",
                payload=rec_payload,
                timeout=_thread_write_timeout(tail_delta),
                include_error_response=True,
            )
            return http_persisted(rec_res, write_start=matched_count), True
        elif is_http_thread_not_found(check_res):
            http_handled = True
            create_payload = build_http_thread_create_payload(conv_id, title, messages, space)
            create_res = http_request(
                "/threads",
                method="POST",
                payload=create_payload,
                timeout=_thread_write_timeout(messages),
                include_error_response=True,
            )
            return http_persisted(create_res, write_start=0), True
        elif isinstance(check_res, dict):
            _set_last_sync_failure_reason("http_read_failed")
            return False, True
    except Exception:
        pass

    if is_backend_unreachable() or http_handled:
        if not get_last_sync_failure_reason():
            _set_last_sync_failure_reason("backend_unreachable" if is_backend_unreachable() else "http_failed")
        return False, True

    # CLI Fallback (only when HTTP transport yielded None / could not complete)
    verify_window = min(len(messages), THREAD_SYNC_TAIL_WINDOW)
    verify_offset = len(messages) - verify_window
    verify_cli_args = build_cli_thread_show_args(conv_id, limit=verify_window, offset=verify_offset, space=space)

    def cli_persisted(result, write_start: int = 0) -> bool:
        if result.returncode != 0:
            _set_last_sync_failure_reason("cli_write_failed")
            return False
        if write_start < verify_offset:
            start_window = min(THREAD_SYNC_TAIL_WINDOW, len(messages) - write_start)
            start_res = run_nmem_command(
                build_cli_thread_show_args(conv_id, limit=start_window, offset=write_start, space=space),
                timeout=THREAD_SYNC_CLI_READ_TIMEOUT,
            )
            if start_res.returncode != 0:
                _set_last_sync_failure_reason("readback_failed")
                return False
            try:
                start_detail = json.loads(start_res.stdout)
            except (TypeError, ValueError):
                _set_last_sync_failure_reason("readback_failed")
                return False
            if not _verify_persisted_window(
                start_detail, conv_id, messages, space, write_start, window_size=start_window
            ):
                _set_last_sync_failure_reason("readback_failed")
                return False
        verified = run_nmem_command(verify_cli_args, timeout=THREAD_SYNC_CLI_READ_TIMEOUT)
        if verified.returncode != 0:
            _set_last_sync_failure_reason("readback_failed")
            return False
        try:
            verified_detail = json.loads(verified.stdout)
        except (TypeError, ValueError):
            _set_last_sync_failure_reason("readback_failed")
            return False
        ok = _verify_persisted_window(
            verified_detail, conv_id, messages, space, verify_offset, window_size=verify_window
        )
        if not ok:
            _set_last_sync_failure_reason("readback_failed")
            return False
        verified_rows = _extract_thread_messages(verified_detail) if isinstance(verified_detail, dict) else None
        raw_total = verified_detail.get("total_messages") if isinstance(verified_detail, dict) else None
        total_for_slice = raw_total if isinstance(raw_total, int) else len(messages)
        tail_rows = (
            _slice_window_rows(verified_rows, verify_offset, verify_window, total_for_slice)
            if verified_rows is not None
            else None
        )
        _save_thread_sync_checkpoint(conv_id, space, source_messages, verified_detail, _extract_row_ids(tail_rows))
        return True

    initial_cli_args = (
        build_cli_thread_show_args(conv_id, limit=0, space=space)
        if len(messages) > THREAD_SYNC_TAIL_WINDOW
        else build_cli_thread_show_args(conv_id, limit=len(messages), space=space)
    )

    thread_exists = False
    thread_not_found = False
    try:
        result = run_nmem_command(initial_cli_args, timeout=THREAD_SYNC_CLI_READ_TIMEOUT)
        if result.returncode == 0:
            detail = json.loads(result.stdout)
            if len(messages) <= THREAD_SYNC_TAIL_WINDOW:
                prefix = _capture_prefix(detail, conv_id, messages, space, truncated_contents)
                if prefix is None:
                    _set_last_sync_failure_reason("cli_conflict")
                    return False, True
                rows = _extract_thread_messages(detail) or []
                total = detail.get("total_messages", len(rows)) if isinstance(detail, dict) else len(rows)
                if prefix == len(messages):
                    if isinstance(total, int) and total == len(messages):
                        _save_thread_sync_checkpoint(
                            conv_id, space, source_messages, detail, _extract_row_ids(rows[:total])
                        )
                    return True, True
                matched_count = prefix
                thread_exists = True
            else:
                thread = detail.get("thread", detail) if isinstance(detail, dict) else None
                if not isinstance(thread, dict) or (thread.get("thread_id") or thread.get("id")) != conv_id:
                    _set_last_sync_failure_reason("thread_id_mismatch")
                    return False, True
                if space and not spaces_match(space, extract_thread_space_id(detail)):
                    _set_last_sync_failure_reason("space_mismatch")
                    return False, True
                rows = _extract_thread_messages(detail) or []
                total = detail.get("total_messages", len(rows))
                if not isinstance(total, int) or total < 0:
                    _set_last_sync_failure_reason("cli_read_failed")
                    return False, True
                if total == 0:
                    matched_count = 0
                    thread_exists = True
                else:
                    found_count, verified_detail, verified_tail_ids, find_err = _find_cli_matched_count(
                        conv_id, messages, space, total, detail, truncated_contents
                    )
                    if found_count is None:
                        _set_last_sync_failure_reason(find_err or "cli_read_failed")
                        return False, True
                    min_len = min(total, len(messages))
                    if found_count < min_len:
                        # CLI fallback has no reconcile-tail equivalent; fail closed on any interior divergence.
                        _set_last_sync_failure_reason("divergent_history")
                        return False, True
                    if min_len == len(messages):
                        if total == len(messages):
                            _save_thread_sync_checkpoint(
                                conv_id, space, source_messages, verified_detail or detail, verified_tail_ids
                            )
                        return True, True
                    matched_count = total
                    thread_exists = True
        elif is_cli_thread_not_found(result):
            thread_not_found = True
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"nmem t show execution failed: {e}\n")

    env = {"NMEM_HOST_AGENT_ID": host_agent_id} if host_agent_id else None

    if thread_exists:
        cli_append_msgs = messages[matched_count:] if matched_count > 0 else messages
        if cli_append_msgs:
            if space:
                _set_last_sync_failure_reason("scoped_cli_append_unsupported")
                return False, True
            idem_key = build_append_idempotency_key(conv_id, matched_count, cli_append_msgs)
            append_args = build_cli_thread_append_args(conv_id, cli_append_msgs, idempotency_key=idem_key)
            try:
                cli_timeout = _thread_write_timeout(cli_append_msgs, base_timeout=THREAD_SYNC_CLI_WRITE_TIMEOUT)
                result = (
                    run_nmem_command(append_args, env=env, timeout=cli_timeout)
                    if env
                    else run_nmem_command(append_args, timeout=cli_timeout)
                )
                return cli_persisted(result, write_start=matched_count), True
            except Exception as e:
                _set_last_sync_failure_reason("cli_write_failed")
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"nmem t append execution failed: {e}\n")
        else:
            if not space:
                return True, True
            _set_last_sync_failure_reason("space_mismatch")
            return False, True
    elif thread_not_found:
        create_args = build_cli_thread_create_args(conv_id, title, messages, space)
        try:
            cli_timeout = _thread_write_timeout(messages, base_timeout=THREAD_SYNC_CLI_WRITE_TIMEOUT)
            result = (
                run_nmem_command(create_args, env=env, timeout=cli_timeout)
                if env
                else run_nmem_command(create_args, timeout=cli_timeout)
            )
            return cli_persisted(result, write_start=0), True
        except Exception as e:
            _set_last_sync_failure_reason("cli_write_failed")
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write(f"nmem t create execution failed: {e}\n")

    if not get_last_sync_failure_reason():
        _set_last_sync_failure_reason("sync_failed")
    return False, False


def retry_unsynced_sessions(*, now: float | None = None, ignore_backoff: bool = False) -> None:
    """Attempt to sync due unsynced sessions with exponential backoff and dead-letter isolation."""
    queue_path = get_unsynced_queue_path()
    lock_path = queue_path.with_suffix(".lock")

    if not queue_path.exists():
        return

    current_time = time.time() if now is None else float(now)

    try:
        with FileLock(lock_path):
            queue = _load_capture_queue(queue_path)
            if not queue:
                try:
                    queue_path.unlink(missing_ok=True)
                except Exception:
                    pass
                return

            updated_queue = dict(queue)
            dead_letter_batch: dict[str, dict] = {}
            for queue_key, data in queue.items():
                if not isinstance(data, dict):
                    continue
                conv_id = data.get("conversation_id", queue_key)
                if data.get("messages") == []:
                    del updated_queue[queue_key]
                    continue
                if not ignore_backoff and not is_unsynced_session_due(data, now=current_time):
                    continue
                if is_backend_unreachable():
                    continue

                messages = data.get("messages", [])
                title = data.get("title", f"Antigravity Session {conv_id[:8]}")
                space = data.get("space")
                host_agent_id = data.get("host_agent_id")

                with pin_capture_connection() as connection:
                    if data.get("connection_scope") != _spaces_cache_scope_id(connection):
                        continue
                    _set_last_sync_failure_reason(None)
                    success, _ = sync_thread_capture(
                        conv_id,
                        title,
                        messages,
                        space,
                        host_agent_id,
                        truncated_contents=data.get("truncated_contents"),
                        queued=True,
                    )
                    failure_reason = get_last_sync_failure_reason() or (
                        "backend_unreachable" if is_backend_unreachable() else "sync_failed"
                    )
                if success:
                    del updated_queue[queue_key]
                    continue

                updated_entry = dict(data)
                prev_retries = updated_entry.get("retry_count")
                retry_count = (prev_retries if isinstance(prev_retries, int) and prev_retries >= 0 else 0) + 1
                updated_entry["retry_count"] = retry_count
                updated_entry.setdefault("first_failed_at", current_time)
                updated_entry["last_failed_at"] = current_time
                updated_entry["last_error"] = failure_reason

                if failure_reason in PERMANENT_SYNC_FAILURE_REASONS or retry_count >= UNSYNCED_MAX_RETRIES:
                    dlq_entry = dict(updated_entry)
                    dlq_entry["dead_lettered_at"] = current_time
                    dlq_entry["dead_letter_reason"] = failure_reason
                    dead_letter_batch[queue_key] = dlq_entry
                else:
                    updated_entry["next_retry_at"] = current_time + _unsynced_backoff_seconds(retry_count)
                    updated_queue[queue_key] = updated_entry

            if dead_letter_batch:
                if _append_dead_letter_entries(dead_letter_batch):
                    for queue_key in dead_letter_batch:
                        updated_queue.pop(queue_key, None)
                else:
                    for queue_key, dlq_entry in dead_letter_batch.items():
                        fallback_entry = dict(dlq_entry)
                        fallback_entry.pop("dead_lettered_at", None)
                        fallback_entry.pop("dead_letter_reason", None)
                        fallback_entry["next_retry_at"] = current_time + UNSYNCED_MAX_BACKOFF_SECONDS
                        updated_queue[queue_key] = fallback_entry

            if updated_queue == queue:
                return
            if updated_queue:
                _write_json_atomic(queue_path, updated_queue)
            else:
                queue_path.unlink(missing_ok=True)
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Warning: Failed to lock unsynced sessions file for retry: {e}\n")


def sync_learnings_if_any(
    conversation_id: str,
    transcript_path: str,
    artifact_directory_path: str,
    space: str | None = None,
    workspace_root: str | Path | None = None,
) -> None:
    """Scan for learning_proposal.md, verify approval in transcript, and sync to nmem (as rule, skill, or memory)."""
    if not artifact_directory_path or not os.path.exists(artifact_directory_path):
        return

    proposal_path = Path(artifact_directory_path) / "learning_proposal.md"
    if not proposal_path.exists():
        return

    # Check if the user approved the learning proposal in transcript
    if not transcript_path or not os.path.exists(transcript_path):
        return

    approved = False
    try:
        with open(transcript_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    step = json.loads(line)
                    if step.get("source") == "USER_EXPLICIT":
                        content = step.get("content") or ""
                        if "learning_proposal.md" in content and "approved this document" in content:
                            approved = True
                            break
                except Exception:
                    pass
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Error checking transcript for approval: {e}\n")

    if not approved:
        return

    if not space:
        validation: list[bool] = []
        space = resolve_space(workspace_root, validate_explicit=True, validation_out=validation)
        # Offline resolution or process-cwd fallback cannot establish recovery.
        if workspace_root is not None and validation == [True]:
            clear_space_diagnostic(
                {
                    "conversationId": conversation_id,
                    "transcriptPath": transcript_path,
                    "artifactDirectoryPath": artifact_directory_path,
                }
            )

    # Parse learning_proposal.md
    try:
        content = proposal_path.read_text(encoding="utf-8")
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Error reading learning proposal: {e}\n")
        return

    # Extract title
    title_match = re.search(r"^#\s*Learning\s+Proposal\s*-\s*(.*)$", content, re.IGNORECASE | re.MULTILINE)
    title = title_match.group(1).strip() if title_match else "Google Antigravity Learning"

    # Generate deterministic UUID v5 from conversation_id and title
    mem_name = f"nowledge-mem.learning.{conversation_id}.{title}"
    memory_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, mem_name))

    # Extract rule/markdown contents under "## Proposed Additions"
    proposed_additions_part = ""
    pos = content.lower().find("## proposed additions")
    if pos != -1:
        proposed_additions_part = content[pos:]
    else:
        proposed_additions_part = content

    # Find first code block in that part
    code_block_match = re.search(
        r"```(?:markdown|properties|text|bash|sh|json|yaml|diff|python)?\s*\n([\s\S]*?)\n```",
        proposed_additions_part,
        re.IGNORECASE,
    )
    if code_block_match:
        rule_content = code_block_match.group(1).strip()
    else:
        lines = [line.strip() for line in proposed_additions_part.splitlines()]
        if lines and lines[0].lower().startswith("## proposed additions"):
            lines = lines[1:]
        rule_content = "\n".join(lines).strip()

    # Avoid repeated syncing (performance optimization)
    proposal_hash = hashlib.sha256(rule_content.encode("utf-8")).hexdigest()
    synced_state_file = Path(artifact_directory_path) / ".nmem_synced"
    synced_hashes = []
    if synced_state_file.exists():
        try:
            synced_hashes = json.loads(synced_state_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    if proposal_hash in synced_hashes:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Learning proposal already synced (hash: {proposal_hash}). Skipping.\n")
        return

    # Detect skills and rules
    is_rule = False
    is_skill = False

    # Check classification type
    type_match = re.search(r"-\s*\*\*Type\*\*\s*:\s*(.*)", content, re.IGNORECASE)
    if type_match:
        type_str = type_match.group(1).lower()
        if "rule" in type_str:
            is_rule = True
        if "skill" in type_str:
            is_skill = True

    # Parse target files in the proposal to determine if rules or skills are modified
    skill_dirs = []
    file_urls = re.findall(r"file://([^\s\)\?\#]+)", content)
    for url in file_urls:
        try:
            path = Path(url)
            # If target file contains AGENTS.md or is in rules directory, it is a Rule
            if path.name.lower() == "agents.md" or "rules/" in str(path).replace("\\", "/"):
                is_rule = True
            # If target file is SKILL.md or is in skills directory, it is a Skill
            if path.name.lower() == "skill.md" or "skills/" in str(path).replace("\\", "/"):
                is_skill = True
                skill_dir = path.parent if path.is_file() else path
                if (skill_dir / "SKILL.md").exists() or (skill_dir / "skill.md").exists():
                    skill_dirs.append(str(skill_dir.resolve()))
        except Exception:
            pass

    # Execute appropriate sync command based on classification
    synced_any = False

    # 1. Sync Skills
    if is_skill and skill_dirs:
        for s_dir in set(skill_dirs):
            enroll_args = ["skills", "enroll", s_dir, "-y"]
            try:
                result = run_nmem_command(enroll_args, timeout=15)
                if result.returncode == 0:
                    synced_any = True
                    if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                        sys.stderr.write(f"Successfully enrolled skill to nmem: {s_dir}\n")
                else:
                    if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                        sys.stderr.write(f"Failed to enroll skill to nmem: {result.stderr}\n")
            except Exception as e:
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Error enrolling skill: {e}\n")

    # 2. Sync Rules
    if is_rule:
        # Avoid CLI length limits by writing rule body to a temporary file
        temp_body_file = Path(artifact_directory_path) / f".temp_rule_{memory_id}.md"
        try:
            temp_body_file.write_text(rule_content, encoding="utf-8")
            upsert_args = ["rules", "upsert", memory_id, "--title", title, "--body-file", str(temp_body_file)]
            if space:
                upsert_args.extend(["--space", space])

            result = run_nmem_command(upsert_args, timeout=15)
            if result.returncode == 0:
                synced_any = True
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Successfully upserted rule to nmem. ID: {memory_id}\n")
            else:
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Failed to upsert rule to nmem: {result.stderr}\n")
        except Exception as e:
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write(f"Error executing nmem rules upsert: {e}\n")
        finally:
            try:
                temp_body_file.unlink(missing_ok=True)
            except Exception:
                pass

    # 3. Fallback to general Memory if not rule or skill
    if not synced_any:
        labels = ["google-antigravity", "learning"]
        for url in file_urls:
            try:
                path = Path(url)
                parent = path.parent
                if parent and parent.name:
                    if parent.name in ("skills", "rules", ".agents", "plugins") and parent.parent:
                        parent = parent.parent
                    if parent.name:
                        labels.append(parent.name.lower())
            except Exception:
                pass
        if is_rule:
            labels.append("rule")
        if is_skill:
            labels.append("skill")

        add_args = [
            "memories",
            "add",
            "--id",
            memory_id,
            "--unit-type",
            "learning",
            "--source-thread",
            conversation_id,
            "--source",
            "google-antigravity",
            "--stdin",
        ]
        if space:
            add_args.extend(["--space", space])
        for label in set(labels):
            add_args.extend(["--label", label])
        add_args.extend(["--title", title])

        try:
            result = run_nmem_command(add_args, input_str=rule_content, timeout=15)
            if result.returncode == 0:
                synced_any = True
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Successfully upserted memory to nmem. ID: {memory_id}\n")
            else:
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Failed to upsert memory to nmem: {result.stderr}\n")
        except Exception as e:
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write(f"Error executing nmem memories add: {e}\n")

    # Mark as synced to prevent repeated sync operations on subsequent steps
    if synced_any:
        if proposal_hash not in synced_hashes:
            synced_hashes.append(proposal_hash)
        try:
            synced_state_file.write_text(json.dumps(synced_hashes), encoding="utf-8")
        except Exception:
            pass


def resolve_session_dir(
    artifact_dir: str | Path | None = None,
    transcript_path: str | Path | None = None,
    conversation_id: str | None = None,
) -> Path | None:
    """Resolve the session/artifact directory for the active conversation."""
    if artifact_dir:
        p = Path(artifact_dir).expanduser()
        if p.exists() or p.parent.exists():
            return p

    if transcript_path:
        tp = Path(transcript_path).expanduser()
        if ".system_generated" in tp.parts:
            idx = tp.parts.index(".system_generated")
            return Path(*tp.parts[:idx])
        elif tp.parent.exists():
            return tp.parent

    if conversation_id:
        brain_path = Path("~/.gemini/antigravity/brain").expanduser() / conversation_id
        if brain_path.exists():
            return brain_path

    return None


def retry_unsynced_sessions_async(cooldown_seconds: float = 15.0) -> None:
    """Spawns an asynchronous background worker to retry unsynced sessions without blocking, guarded by a PID/cooldown lock."""
    try:
        plugin_dir = get_plugin_storage_dir()
        cache_dir = plugin_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        pid_file = cache_dir / "retry_worker.pid"

        now = time.time()
        if pid_file.exists():
            try:
                content = pid_file.read_text(encoding="utf-8").strip()
                if content:
                    parts = content.split(":")
                    pid = int(parts[0]) if parts[0].isdigit() else 0
                    spawn_time = float(parts[1]) if len(parts) > 1 and parts[1].replace(".", "", 1).isdigit() else 0.0
                    # A live worker owns the retry lane. Bound this trust window
                    # so an OS-reused PID cannot suppress retries forever after
                    # a worker crashes without cleaning up its marker.
                    if pid > 0 and _is_pid_alive(pid) and (now - spawn_time) < 900.0:
                        return
                    if (now - spawn_time) < cooldown_seconds:
                        return
            except Exception:
                pass

        session_start_script = Path(__file__).parent / "session-start.py"
        proc = subprocess.Popen(
            [sys.executable, str(session_start_script), "--retry-only"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            **_windows_no_window_kwargs(),
        )
        try:
            pid_file.write_text(f"{proc.pid}:{now}", encoding="utf-8")
        except Exception:
            pass
    except Exception:
        pass


def should_emit_unsynced_warning(
    conversation_id: str | None = None,
    cooldown_seconds: float = 1800.0,
    session_dir: str | Path | None = None,
    transcript_path: str | Path | None = None,
) -> bool:
    """Check if the unsynced session warning should be emitted, prioritizing session directory tracking."""
    sdir = resolve_session_dir(session_dir, transcript_path, conversation_id)
    if sdir:
        warning_file = sdir / ".nmem" / "warning_history.json"
        if warning_file.exists():
            try:
                data = json.loads(warning_file.read_text(encoding="utf-8"))
                now = time.time()
                last_emitted = data.get("last_unsynced_warning", 0.0)
                return (now - last_emitted) >= cooldown_seconds
            except Exception:
                return True
        return True

    # Fallback to global cache if session dir cannot be resolved
    config_dir = Path("~/.nowledge-mem").expanduser()
    cache_file = config_dir / "cache" / "warning_history.json"
    if not cache_file.exists():
        return True
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        now = time.time()
        if conversation_id and conversation_id in data.get("conversations", {}):
            return False
        last_emitted = data.get("last_unsynced_warning", 0.0)
        return (now - last_emitted) >= cooldown_seconds
    except Exception:
        return True


def record_unsynced_warning_emitted(
    conversation_id: str | None = None, session_dir: str | Path | None = None, transcript_path: str | Path | None = None
) -> None:
    """Record that an unsynced session warning was emitted in the session directory."""
    now = time.time()
    sdir = resolve_session_dir(session_dir, transcript_path, conversation_id)
    if sdir:
        try:
            nmem_dir = sdir / ".nmem"
            nmem_dir.mkdir(parents=True, exist_ok=True)
            warning_file = nmem_dir / "warning_history.json"
            data = {"last_unsynced_warning": now}
            warning_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    # Also record in global fallback
    try:
        cache_dir = Path("~/.nowledge-mem/cache").expanduser()
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "warning_history.json"
        data = {}
        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["last_unsynced_warning"] = now
        if conversation_id:
            convs = data.get("conversations", {})
            convs[conversation_id] = now
            data["conversations"] = convs
        cache_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def should_allow_catchup(
    horizon: str = "today",
    conversation_id: str | None = None,
    cooldown_seconds: float = 3600.0,
    session_dir: str | Path | None = None,
    transcript_path: str | Path | None = None,
) -> tuple[bool, str]:
    """Check whether a memory catchup execution should proceed, checking session directory history first.

    Returns (should_proceed, reason_if_suppressed).
    """
    now = time.time()
    sdir = resolve_session_dir(session_dir, transcript_path, conversation_id)

    # 1. Check session directory catchup history
    if sdir:
        session_catchup_file = sdir / ".nmem" / "catchup_history.json"
        if session_catchup_file.exists():
            try:
                data = json.loads(session_catchup_file.read_text(encoding="utf-8"))
                if horizon in data:
                    last_time = data[horizon]
                    if (now - last_time) < cooldown_seconds:
                        return (
                            False,
                            f"Memory catch-up for horizon '{horizon}' has already been executed in this session.",
                        )
            except Exception:
                pass

    # 2. Check global horizon cooldown in cache
    config_dir = Path("~/.nowledge-mem").expanduser()
    cache_file = config_dir / "cache" / "catchup_history.json"
    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            global_runs = data.get("global", {})
            if horizon in global_runs:
                last_time = global_runs[horizon]
                if (now - last_time) < cooldown_seconds:
                    mins_ago = max(1, int((now - last_time) / 60))
                    return (
                        False,
                        f"Memory catch-up for horizon '{horizon}' was already executed {mins_ago}m ago (cooldown is {int(cooldown_seconds / 60)}m).",
                    )
        except Exception:
            pass

    return True, ""


def record_catchup_execution(
    horizon: str = "today",
    conversation_id: str | None = None,
    session_dir: str | Path | None = None,
    transcript_path: str | Path | None = None,
) -> None:
    """Record execution of trigger_memory_catchup in the session directory and global cache."""
    now = time.time()
    sdir = resolve_session_dir(session_dir, transcript_path, conversation_id)

    # 1. Record in session directory
    if sdir:
        try:
            nmem_dir = sdir / ".nmem"
            nmem_dir.mkdir(parents=True, exist_ok=True)
            session_file = nmem_dir / "catchup_history.json"
            data = {}
            if session_file.exists():
                try:
                    data = json.loads(session_file.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            data[horizon] = now
            session_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 2. Record in global cache
    try:
        config_dir = Path("~/.nowledge-mem").expanduser()
        cache_dir = config_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "catchup_history.json"
        data = {}
        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        global_runs = data.get("global", {})
        global_runs[horizon] = now
        data["global"] = global_runs
        cache_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass
