"""Package bootstrap: upgrades use new code; ordinary commands follow active runtime.

This module must load before C-Two contracts. Selection never strips an agent's
credential, and an explicit development-source or runtime pin remains explicit.
Service processes are started from the explicit allowlist below, never from the
whole Host session.
"""
from __future__ import annotations
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile

if __name__ == '__main__':
    # Absolute script execution makes this package's upgrade bootstrap independent
    # of inherited PYTHONPATH or an older runtime pin.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hey_my_buddy.environment import (
    WINDOWS_BASIC_ENVIRONMENT_KEYS,
    allowlisted_environment,
    merge_environment,
)

LAUNCH_KEYS = {'HMB_MAX_CONCURRENT': (1, 32)}
HOST_INTERNAL_KEYS = frozenset({
    'HMB_RUNTIME', 'HMB_RUNTIME_IDENTITY',
    'HMB_TASK_ID', 'HMB_ATTEMPT_ID', 'HMB_HARNESS_RECORD_FILE',
})

#: The environment a long-lived hey-my-buddy service process may inherit. The daemon, an
#: upgrade-started daemon and every execution process are built from this explicit
#: allowlist instead of the Host session: Claude Code ``CLAUDE_CODE_*`` session
#: variables and tokens, Codex session identity, Host identity, provider routing
#: overrides and attempt credentials never reach a service. Native harness
#: authentication stays with each harness's own native configuration directory.
SERVICE_ENVIRONMENT_KEYS = frozenset({
    # Process basics every child, native harness and interpreter needs.
    'HOME', 'PATH', 'USER', 'LOGNAME', 'USERNAME',
    *WINDOWS_BASIC_ENVIRONMENT_KEYS,
    'TMPDIR', 'TMP', 'TEMP',
    'LANG', 'LANGUAGE', 'TERM', 'COLORTERM',
    'LC_ALL', 'LC_CTYPE', 'LC_MESSAGES', 'LC_COLLATE', 'LC_NUMERIC', 'LC_TIME',
    'LC_MONETARY', 'LC_PAPER', 'LC_NAME', 'LC_ADDRESS', 'LC_TELEPHONE',
    'LC_MEASUREMENT', 'LC_IDENTIFICATION',
    'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
    # CA certificate paths: they name trust roots, never credentials.
    'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE',
    'NODE_EXTRA_CA_CERTS',
    # Native harness account configuration. Model authentication stays native.
    'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'ZCODE_DATA_BASE_DIR', 'DSH_HOME',
    # This program's private roots, interpreter selection and launch settings.
    'HMB_STATE_DIR', 'HMB_RUNTIME_ROOT', 'HMB_RUNTIME', 'HMB_RUNTIME_IDENTITY',
    'HMB_MAX_CONCURRENT', 'HMB_CONSOLE_PORT',
    'HMB_MODEL_CATALOG_FILE', 'HMB_DISABLE_PYPI_CHECK',
    'HMB_AGENT_SKILLS_DIR', 'HMB_CLAUDE_SKILLS_DIR', 'UV_BIN',
})

#: Extra variables only an explicit ``HMB_DEV_SOURCE=1`` session may pass into a
#: service. They select the checkout, its private test CLIs and its harness
#: fixtures for development and tests; a normal installation never reads them.
#: Test fixtures are named individually rather than passed through a ``HMB_*``
#: prefix rule.
DEVELOPMENT_ENVIRONMENT_KEYS = frozenset({
    'HMB_DEV_SOURCE', 'HMB_DSH_CLI', 'HMB_CLAUDE_CLI', 'HMB_CODEX_CLI', 'HMB_ZCODE_CLI', 'HMB_ANTIGRAVITY_CLI',
    'HMB_NODE',
    'HMB_CLAUDE_FIXTURE_CASE', 'HMB_CLAUDE_FIXTURE_STATE',
    'HMB_CODEX_FIXTURE_CASE', 'HMB_CODEX_FIXTURE_STATE', 'HMB_ZCODE_TEST_CASE',
})
HOST_ENDPOINT_KEYS = frozenset({
    'ANTHROPIC_BASE_URL', 'ANTHROPIC_BEDROCK_BASE_URL',
    'ANTHROPIC_BEDROCK_MANTLE_BASE_URL', 'ANTHROPIC_VERTEX_BASE_URL',
    'ANTHROPIC_AWS_BASE_URL', 'ANTHROPIC_FOUNDRY_BASE_URL',
    'OPENAI_BASE_URL', 'OPENAI_API_BASE', 'AZURE_OPENAI_ENDPOINT',
    'ANTHROPIC_BEDROCK_REGION_PREFIX', 'ANTHROPIC_CUSTOM_HEADERS',
    'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
    'AZURE_API_INGESTION_URL',
})
MODEL_ENDPOINT_PREFIXES = ('ANTHROPIC_', 'OPENAI_', 'AZURE_OPENAI_', 'GEMINI_', 'GOOGLE_GENAI_',
                           'ZAI_', 'ZCODE_', 'DEEPSEEK_', 'OPENROUTER_')


def is_model_endpoint(key: str) -> bool:
    return key in HOST_ENDPOINT_KEYS or (key.startswith(MODEL_ENDPOINT_PREFIXES)
                                         and key.endswith(('_BASE_URL', '_API_BASE', '_ENDPOINT')))


def clean_host_environment() -> None:
    """Scrub only a Host entry. An attempt credential always keeps Worker scope."""
    scoped = 'HMB_AGENT_CREDENTIAL_FILE' in os.environ
    os.environ.pop('HMB_AGENT_CREDENTIAL_FD', None)
    for key in list(os.environ):
        if (not scoped and key in HOST_INTERNAL_KEYS) or is_model_endpoint(key):
            os.environ.pop(key, None)


def _validate_agent_credential(value: object) -> dict:
    from hey_my_buddy.errors import BoardError
    from hey_my_buddy.paths import is_absolute_path
    if not isinstance(value, dict) or not isinstance(value.get('token'), str) or not value['token'].strip():
        raise BoardError('UNAUTHORIZED', 'The attempt credential file has no token')
    state = value.get('stateDir')
    if not isinstance(state, str) or not state or not is_absolute_path(state):
        raise BoardError('UNAUTHORIZED', 'The attempt credential file has no absolute stateDir')
    return value


def agent_credential_document() -> dict | None:
    """Read the private attempt credential named by this command, if present."""
    from hey_my_buddy.errors import BoardError
    path_value = os.environ.get('HMB_AGENT_CREDENTIAL_FILE')
    if path_value is None:
        return None
    if not path_value.strip():
        raise BoardError('UNAUTHORIZED', 'HMB_AGENT_CREDENTIAL_FILE is empty')
    try:
        value = read_private(Path(path_value).expanduser())
    except (BoardError, OSError, ValueError) as error:
        raise BoardError('UNAUTHORIZED', 'The attempt credential file is unreadable') from error
    return _validate_agent_credential(value)


def take_agent_credential_document() -> dict | None:
    """Consume the launcher's inherited private descriptor, or read a direct CLI file."""
    from hey_my_buddy.errors import BoardError
    descriptor = os.environ.pop('HMB_AGENT_CREDENTIAL_FD', None)
    if descriptor is None:
        return agent_credential_document()
    if 'HMB_AGENT_CREDENTIAL_FILE' not in os.environ or not descriptor.isdecimal():
        raise BoardError('UNAUTHORIZED', 'The attempt credential descriptor is invalid')
    try:
        fd = int(descriptor)
        if fd < 3:
            raise BoardError('UNAUTHORIZED', 'The attempt credential descriptor is invalid')
        from hey_my_buddy.private_dirs import validate_private_fd
        with os.fdopen(fd, 'rb') as stream:
            validate_private_fd(stream.fileno())
            raw = stream.read(65537)
        value = json.loads(raw)
    except (OSError, ValueError, OverflowError) as error:
        raise BoardError('UNAUTHORIZED', 'The attempt credential descriptor is unreadable') from error
    return _validate_agent_credential(value)


def credential_state_dir(value: dict | None = None) -> Path | None:
    return Path(value['stateDir']).resolve() if value is not None else None


def read_private(path: Path) -> dict | None:
    from hey_my_buddy.errors import BoardError
    from hey_my_buddy.private_dirs import open_regular_fd
    try:
        fd = open_regular_fd(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        data = json.loads(os.read(fd, 65537))
        if not isinstance(data, dict):
            raise ValueError('Expected an object')
        return data
    finally:
        os.close(fd)


def write_private(path: Path, value: dict) -> None:
    from hey_my_buddy.private_files import publish_bytes
    publish_bytes(path, json.dumps(value).encode("utf-8"))


def launch_defaults(state: Path) -> dict[str, str]:
    from hey_my_buddy.errors import BoardError
    value = read_private(state / 'launch-settings.json') or {}
    settings = value.get('environment', {})
    if not isinstance(settings, dict) or set(settings) - LAUNCH_KEYS.keys():
        raise BoardError('LAUNCH_SETTINGS_INVALID', 'Unknown persisted launch setting')
    result = {}
    for key, raw in settings.items():
        lower, upper = LAUNCH_KEYS[key]
        if not isinstance(raw, str) or not raw.isdecimal() or not lower <= int(raw) <= upper:
            raise BoardError('LAUNCH_SETTINGS_INVALID', 'Invalid persisted launch setting', field=key)
        result[key] = raw
    return result


def write_active_runtime(state: Path, target: Path, settings: dict[str, str] | None = None) -> None:
    write_private(state / 'active-runtime.json', {'format':1, 'runtimeDir':str(target), 'contentId':target.name})
    if settings is not None:
        write_private(state / 'launch-settings.json', {'environment':settings})


def entry_modules(target: Path) -> dict[str, str]:
    """Read the target runtime's literal entry table without importing it."""
    import ast
    from hey_my_buddy.errors import BoardError

    path = target / 'src' / 'hey_my_buddy' / 'install' / 'entrypoints.py'
    try:
        tree = ast.parse(path.read_bytes())
        assignment, = (statement for statement in tree.body if isinstance(statement, ast.Assign)
                       and any(isinstance(name, ast.Name) and name.id == 'ENTRY_MODULES'
                               for name in statement.targets))
        modules = ast.literal_eval(assignment.value)['hey_my_buddy']
        selected = {role: modules[role] for role in ('client', 'daemon', 'cli')}
        if not all(isinstance(module, str) and all(part.isidentifier() for part in module.split('.'))
                   for module in selected.values()):
            raise ValueError('invalid module name')
        return selected
    except (OSError, SyntaxError, KeyError, TypeError, ValueError) as error:
        raise BoardError('RUNTIME_LAYOUT_UNKNOWN', 'Runtime entry modules could not be read',
                         runtimeDir=str(target)) from error


def selected_runtime(state: Path, *, allow_overrides: bool = True) -> Path | None:
    from hey_my_buddy.errors import BoardError
    from hey_my_buddy.paths import is_absolute_path
    from hey_my_buddy.install import runtime
    if allow_overrides and os.environ.get('HMB_RUNTIME'):
        target = Path(os.environ['HMB_RUNTIME']).expanduser().resolve()
    elif allow_overrides and os.environ.get('HMB_DEV_SOURCE') == '1':
        return None
    else:
        try:
            pointer = read_private(state / 'active-runtime.json')
        except (ValueError, OSError) as error:
            raise BoardError('ACTIVE_RUNTIME_INVALID', 'Active runtime metadata is unreadable; rerun the fixed-version package install command') from error
        if pointer is not None:
            if not isinstance(pointer.get('runtimeDir'), str):
                raise BoardError('ACTIVE_RUNTIME_INVALID', 'Active runtime metadata is inconsistent')
            target = Path(pointer['runtimeDir'])
            if pointer.get('format') != 1 or pointer.get('contentId') != target.name:
                raise BoardError('ACTIVE_RUNTIME_INVALID', 'Active runtime metadata is inconsistent')
        else:
            if runtime.project_root().name == 'package':
                raise BoardError('ACTIVE_RUNTIME_MISSING', 'Installed runtime pointer is missing; rerun the fixed-version package install command')
            raise BoardError('DEV_SOURCE_REQUIRED', 'Source commands require HMB_DEV_SOURCE=1; use install for a stable runtime')
        if (not is_absolute_path(target) or target.parent.resolve() != runtime.runtime_root().resolve()
                or not re.fullmatch(r'[0-9a-f]{32}', target.name) or target.is_symlink()):
            raise BoardError('ACTIVE_RUNTIME_INVALID', 'Active runtime is outside the configured root')
    if not runtime.is_ready(target):
        raise BoardError('ACTIVE_RUNTIME_UNAVAILABLE', 'Selected runtime is not READY; rerun the fixed-version package install command')
    return target


def service_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Build a service process environment from the explicit allowlist only.

    The caller adds the private state/runtime selections, interpreter paths and
    ``PYTHONPATH`` it needs; nothing else from the Host session is copied. The
    development list is read only under an explicit ``HMB_DEV_SOURCE=1``.
    """
    allowed = SERVICE_ENVIRONMENT_KEYS
    if os.environ.get('HMB_DEV_SOURCE') == '1':
        allowed = allowed | DEVELOPMENT_ENVIRONMENT_KEYS
    environment = allowlisted_environment(os.environ, allowed)
    if 'HMB_CHECKS_TMPDIR' in os.environ or 'PYTEST_CURRENT_TEST' in os.environ:
        environment.setdefault('HMB_DISABLE_PYPI_CHECK', '1')
    if 'PATH' in environment and sys.prefix != sys.base_prefix:
        executable_directory = os.path.join(sys.prefix, 'Scripts' if os.name == 'nt' else 'bin')
        environment['PATH'] = os.pathsep.join(
            entry for entry in environment['PATH'].split(os.pathsep)
            if os.path.normcase(os.path.abspath(entry)) != os.path.normcase(os.path.abspath(executable_directory)))
    if overrides:
        merge_environment(environment, overrides)
    return environment


def runtime_environment(target: Path) -> dict[str, str]:
    # This is the CLI invocation path: preserve the scoped attempt credential
    # while discarding interpreter pins and retired Worker identity variables.
    env = {k:v for k,v in os.environ.items()
           if k not in {'PYTHONPATH', 'VIRTUAL_ENV', 'UV_PROJECT_ENVIRONMENT'}}
    env.update(HMB_RUNTIME=str(target), HMB_RUNTIME_IDENTITY='runtime:' + target.name)
    return env


def bootstrap_contract_version() -> str:
    # This bootstrap runs with the system Python before package dependencies exist.
    match = re.search(r'^CONTRACT_VERSION = "([^"]+)"',
                      (Path(__file__).resolve().parents[1] / 'protocol' / 'contracts.py').read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        from hey_my_buddy.errors import BoardError
        raise BoardError('BUILD_CONTRACT_INVALID', 'The package has no declared contract version')
    return match.group(1)


@contextmanager
def _inherited_credential(fd: int):
    # dup creates a CRT entry that the Windows venv launcher can carry onward;
    # setting the temporary file's native handle inheritable alone is insufficient.
    descriptor = os.dup(fd) if os.name == 'nt' else fd
    try:
        os.set_inheritable(descriptor, True)
        yield descriptor
    finally:
        if os.name == 'nt':
            os.close(descriptor)


def _exec_runtime(python: str, arguments: list[str], environment: dict[str, str]) -> None:
    if os.name == 'nt':
        # Windows CPython 3.12.13 crashed in execve with the inherited environment
        # in the stable-runtime probe. The CRT spawn path inherits this process's
        # environment and fd table. P_WAIT preserves the command's exit status;
        # each argument needs Win32 command-line quoting before the CRT joins it.
        import subprocess
        os.environ.clear()
        os.environ.update(environment)
        arguments = [subprocess.list2cmdline([argument]) for argument in arguments]
        raise SystemExit(os.spawnv(os.P_WAIT, python, arguments))
    else:
        os.execve(python, arguments, environment)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", newline="\n")
    args = list(sys.argv[1:] if argv is None else argv)
    state = None
    try:
        clean_host_environment()
        from hey_my_buddy.home import default_state_dir
        credential = agent_credential_document()
        scoped_state = credential_state_dir(credential)
        state = scoped_state or Path(os.environ.get('HMB_STATE_DIR') or default_state_dir()).expanduser()
        state = state.absolute() if os.name == 'nt' else state.resolve()
        if scoped_state is not None:
            os.environ['HMB_STATE_DIR'] = str(scoped_state)
        if args and args[0] not in {'install','--help','-h'}:
            marker = state / 'upgrade.json'
            if marker.exists():
                from hey_my_buddy.errors import BoardError
                raise BoardError('UPGRADE_IN_PROGRESS', 'Installation verification or recovery is in progress; rerun install to recover an interrupted installation, then retry the same command and identity')
            target = selected_runtime(state)
            if target is not None:
                from hey_my_buddy.install.runtime import runtime_python, runtime_pythonw
                interpreter = runtime_python(target)
                if os.name == 'nt' and Path(sys.executable).stem.lower() == 'pythonw':
                    from hey_my_buddy.errors import BoardError
                    from hey_my_buddy.paths import native_path
                    interpreter = runtime_pythonw(target)
                    if not native_path(interpreter).is_file():
                        raise BoardError('ACTIVE_RUNTIME_UNAVAILABLE', 'Selected runtime has no pythonw.exe; reinstall the runtime')
                python = str(interpreter)
                environment = runtime_environment(target)
                if credential is not None:
                    # The source file was read once. Transfer its validated contents
                    # through an anonymous private descriptor across exec, never argv/env.
                    with tempfile.TemporaryFile(mode='w+b', dir=state) as transfer:
                        transfer.write(json.dumps(credential).encode('utf-8'))
                        transfer.seek(0)
                        with _inherited_credential(transfer.fileno()) as descriptor:
                            environment['HMB_AGENT_CREDENTIAL_FD'] = str(descriptor)
                            _exec_runtime(python, [python, '-P', '-m', entry_modules(target)['cli'], *args], environment)
                _exec_runtime(python, [python, '-P', '-m', entry_modules(target)['cli'], *args], environment)
        from hey_my_buddy.cli.main import main as cli_main
        return cli_main(args, credential_document=credential)
    except Exception as error:
        from hey_my_buddy.errors import BoardError
        payload = error.payload() if isinstance(error, BoardError) else {'code':'LAUNCH_FAILED', 'message':str(error)}
        if sys.stdout is None and sys.stderr is None:
            from hey_my_buddy.home import default_state_dir
            from hey_my_buddy.private_dirs import open_regular_fd
            try:
                fd = open_regular_fd((state or default_state_dir()) / 'autostart.log',
                                     os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
                with os.fdopen(fd, 'wb') as log:
                    if hasattr(os, 'fchmod'):
                        os.fchmod(log.fileno(), 0o600)
                    message = ' '.join(f"{payload['code']}: {payload['message'][:2000]}".splitlines())
                    line = message.encode('utf-8', errors='replace')[:2047].decode('utf-8', errors='ignore')
                    log.write(line.encode('utf-8') + b'\n')
            except (OSError, BoardError):
                # A failed diagnostic must preserve the launcher exit status.
                pass
        else:
            print(json.dumps({'contractVersion': bootstrap_contract_version(), 'error':payload}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
