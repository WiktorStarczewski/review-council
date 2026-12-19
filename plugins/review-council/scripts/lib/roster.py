#!/usr/bin/env python3
"""Build the review-council reviewer roster from whichever lab CLIs are installed and signed in.

    roster.sh [--json|--brief] [--probe] [--quota-failed-seat <seat>] [--write <file>]

Detection is CHEAP by default - a binary on PATH, one status command, a cache or credentials file -
because session start prints the `--brief` line on every startup and must never call a model.
`--probe` (preflight only) additionally sends a one-token "reply OK" to each CLI seat and drops the
seats that fail.

A panel is three seats. Fewer detected than that is never a refusal: Claude seats are padded in until
there are three, the roster is marked `degraded` with a one-sentence reason, and every line the user
sees carries it. Exit is 0 whenever a panel exists. Exit 5 marks retryable availability strictness,
including `min_labs` and unavailable exact seats. Exit 6 marks permanent configuration strictness.
The JSON is printed either way and `excluded[]` says why each CLI is missing. Standard library only.
"""

import hashlib
import hmac
import importlib.util
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from session_inputs import SessionInputsError, assert_unsealed, install_inputs

_HOME_SPEC = importlib.util.spec_from_file_location(
    'isolated_seat_home', Path(__file__).resolve().with_name('isolated-seat-home.py'))
_HOME_HELPER = importlib.util.module_from_spec(_HOME_SPEC)
_HOME_SPEC.loader.exec_module(_HOME_HELPER)

EFFORTS = ('max', 'xhigh', 'high')   # highest first; a mid tier is never seated
CLAUDE_EFFORT = 'xhigh'              # Anthropic review seats; the CLI's max tier is not used
CODEX_EFFORT = 'xhigh'               # OpenAI review seats; max stays available only as an explicit setting
DEFAULT_CODEX_MODELS = ['latest-sol', 'latest-luna']
CODEX_MODELS_MAX = 4                 # OpenAI seats codex_models may require, repeats included
PANEL = 3                            # seats a round needs; a thinner roster is padded, never refused
LOGIN_TIMEOUT = int(os.environ.get('REVIEW_COUNCIL_LOGIN_TIMEOUT', '20'))   # a wedged status command must not hang session start
PROBE_TIMEOUT = int(os.environ.get('REVIEW_COUNCIL_PROBE_TIMEOUT', '60'))
CODEX_VERSION_TIMEOUT = int(os.environ.get('REVIEW_COUNCIL_CODEX_VERSION_TIMEOUT', '5'))
CLAUDE_VERSION_TIMEOUT = int(os.environ.get('REVIEW_COUNCIL_CLAUDE_VERSION_TIMEOUT', '10'))
# The oldest claude CLI the Claude seat's read and stop gates are verified on.
CLAUDE_CLI_MIN_VERSION = '2.1.328'
CODEX_CATALOG_REFRESH_TIMEOUT = int(os.environ.get('REVIEW_COUNCIL_CATALOG_REFRESH_TIMEOUT', '30'))
_ACTIVE_PROCESSES = {}
_ACTIVE_LOCK = threading.RLock()
_CANCELLED = threading.Event()
_LAUNCH_STATE = threading.local()
_RESOLVED = {}   # one build()'s Anthropic adapter, and the claude CLI check `auto` ran to choose it

CODEX_HOST = os.environ.get('REVIEW_COUNCIL_HOST') == 'codex'
CURSOR_HOST = os.environ.get('REVIEW_COUNCIL_HOST') == 'cursor'
PI_HOST = os.environ.get('REVIEW_COUNCIL_HOST') == 'pi'
AGY_HOST = os.environ.get('REVIEW_COUNCIL_HOST') == 'agy'
LABS = {'codex': 'openai', 'gemini': 'google', 'agy': 'google',
        'agent': 'anthropic', 'claude': 'anthropic', 'cursor-sdk': 'xai'}
# the name an adapter answers to in the --brief line, in `excluded[].cli` and in config `exclude`
NAMES = {'codex': 'codex', 'gemini': 'gemini', 'agy': 'agy',
         'agent': 'claude', 'claude': 'claude', 'cursor-sdk': 'cursor-sdk'}
# detection order; build() seats the Anthropic slot on anthropic_adapter()
ORDER = ('codex', 'gemini', 'claude')
AGY_EFFORT = 'xhigh'
AGY_EFFORTS = ('max', 'xhigh', 'high', 'medium', 'low')
AGY_MODELS_MAX = 4
AGY_MODEL_RE = re.compile(r'^gemini-(?:(\d+(?:\.\d+)?)-)?(helium|neon)-(low|medium|high|xhigh|max)$')
AGY_CATALOG_TIMEOUT = int(os.environ.get('REVIEW_COUNCIL_AGY_CATALOG_TIMEOUT', str(LOGIN_TIMEOUT)))
# (adapter, seat, mode, round) - an extra pass is seated whenever its lab has a seat
EXTRAS = (('codex', 'codex-review', 'review', 3),)
# Parent Claude Code session identity. A nested `claude -p` that inherits it acts as part of that
# session; auth and provider selection (ANTHROPIC_*, CLAUDE_CONFIG_DIR, CLAUDE_CODE_USE_*) must survive.
CLAUDE_SESSION_ENV = (
    'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_CHILD_SESSION',
    'CLAUDE_CODE_SESSION_ATTENDED', 'CLAUDE_CODE_BRIDGE_SESSION_ID', 'CLAUDE_CODE_MESSAGING_SOCKET',
    'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDE_CODE_EXECPATH', 'CLAUDE_CODE_SSE_PORT', 'CLAUDE_PID',
    'CLAUDE_EFFORT', 'CLAUDE_PLUGIN_DATA', 'CLAUDE_PLUGIN_ROOT',
)

GEN = re.compile(r'^gpt-(\d+)(?:\.(\d+))?(?:-|$)')  # gpt-6-astra and gpt-5.6-sol

PROBE_CMD = {
    'claude': lambda m, e: ['claude', '-p', 'Reply with exactly OK', '--model', m,
                         '--effort', e,
                         '--permission-mode', 'plan', '--tools', '', '--setting-sources', '',
                         '--strict-mcp-config', '--no-session-persistence', '--max-turns', '1',
                         '--exclude-dynamic-system-prompt-sections', '--disable-slash-commands'],
    'codex':  lambda m, e: ['codex', 'exec', '--ephemeral', '--ignore-user-config',
                         '--skip-git-repo-check', '-c', 'project_doc_max_bytes=0',
                         '-s', 'read-only', '-m', m, '-c', 'model_reasoning_effort=' + e,
                         'Reply with exactly OK'],
    'gemini': lambda m, _e: ['gemini', '-p', 'Reply with exactly OK', '-m', m, '--approval-mode', 'plan',
                         '-o', 'json'],
    'agy': lambda m, _e: ['agy', '--model', m, '--output-format', 'stream-json',
                          '--disable-slash-commands', '--sandbox',
                          '--print-timeout', str(PROBE_TIMEOUT) + 's',
                          '--print=Reply with exactly OK'],
}


def env_path(var, default):
    """$var if set and non-empty, else the expanded default."""
    return os.environ.get(var) or os.path.expanduser(default)


def register_process(process):
    with _ACTIVE_LOCK:
        _ACTIVE_PROCESSES[process.pid] = process
        cancelled = _CANCELLED.is_set()
    if cancelled:
        terminate_process_group(process)
        unregister_process(process)
        return False
    return True


def unregister_process(process):
    with _ACTIVE_LOCK:
        _ACTIVE_PROCESSES.pop(process.pid, None)


def begin_process_launch():
    _LAUNCH_STATE.depth = getattr(_LAUNCH_STATE, 'depth', 0) + 1


def finish_process_launch():
    depth = _LAUNCH_STATE.depth - 1
    _LAUNCH_STATE.depth = depth
    if depth == 0 and hasattr(_LAUNCH_STATE, 'pending_signal'):
        signum = _LAUNCH_STATE.pending_signal
        del _LAUNCH_STATE.pending_signal
        cancel_active_process_groups()
        raise SystemExit(128 + signum)


def run(cmd, timeout, environment=None):
    """Run cmd with no stdin. → (rc, stdout, stderr); rc is None on timeout, 127 if it cannot start."""
    try:
        output_limit = int(os.environ.get('REVIEW_COUNCIL_PROVIDER_OUTPUT_BYTES', 1024 * 1024))
    except ValueError:
        output_limit = 1024 * 1024
    if output_limit < 256 or output_limit > 64 * 1024 * 1024:
        output_limit = 1024 * 1024
    p = None
    env = environment
    if cmd[0] == 'claude':
        env = {k: v for k, v in (environment or os.environ).items()
               if k not in CLAUDE_SESSION_ENV}
    elif cmd[0] == 'codex':
        env = {**(environment or os.environ),
               'CMUX_CODEX_HOOKS_DISABLED': '1',
               'CMUX_COMPUTER_USE_MCP_DISABLED': '1'}
    begin_process_launch()
    try:
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, start_new_session=True, env=env)
            registered = register_process(p)
        finally:
            finish_process_launch()
    except OSError as exc:
        return 127, '', str(exc)
    except BaseException:
        if p is not None:
            terminate_process_group(p)
            unregister_process(p)
            p.stdout.close()
            p.stderr.close()
        raise
    if not registered:
        p.stdout.close(); p.stderr.close()
        return 125, '', 'provider command cancelled'
    selector = selectors.DefaultSelector()
    streams = {p.stdout: bytearray(), p.stderr: bytearray()}
    total = 0
    failure = None
    try:
        for stream in streams:
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = 'timeout'
                break
            for key, _ in selector.select(min(0.05, remaining)):
                stream = key.fileobj
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    continue
                total += len(chunk)
                if total > output_limit:
                    failure = 'output'
                    break
                streams[stream].extend(chunk)
            if failure is not None:
                break
        if failure is None:
            remaining = max(0, deadline - time.monotonic())
            try:
                p.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                failure = 'timeout'
        if failure is None and process_group_alive(p.pid):
            failure = 'descendant'
    except BaseException:
        terminate_process_group(p)
        raise
    finally:
        if failure is not None:
            terminate_process_group(p)
        selector.close()
        for stream in streams:
            stream.close()
        unregister_process(p)
    if failure is not None:
        if failure == 'timeout':
            return None, '', ''
        if failure == 'descendant':
            return 125, '', 'provider command left a descendant process running'
        return 125, '', 'provider command output limit exceeded'
    dec = lambda b: (b or b'').decode('utf-8', 'replace')
    if os.environ.get('REVIEW_COUNCIL_DEBUG'):
        sys.stderr.write('roster debug: %s → rc=%s\n  stdout: %r\n  stderr: %r\n' % (
            ' '.join(cmd), p.returncode, dec(streams[p.stdout])[:400],
            dec(streams[p.stderr])[:400]))
    return p.returncode, dec(streams[p.stdout]), dec(streams[p.stderr])


def process_group_alive(pid):
    try:
        os.killpg(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def terminate_process_groups(processes):
    processes = list({process.pid: process for process in processes}.values())
    for process in processes:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and any(
            process_group_alive(process.pid) for process in processes):
        time.sleep(0.02)
    for process in processes:
        if process_group_alive(process.pid):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    for process in processes:
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)


def terminate_process_group(process):
    terminate_process_groups([process])


def cancel_active_process_groups():
    _CANCELLED.set()
    with _ACTIVE_LOCK:
        processes = list(_ACTIVE_PROCESSES.values())
    terminate_process_groups(processes)


def cancellation_signal(signum, _frame):
    _CANCELLED.set()
    if getattr(_LAUNCH_STATE, 'depth', 0):
        _LAUNCH_STATE.pending_signal = signum
        return
    cancel_active_process_groups()
    raise SystemExit(128 + signum)


def first_line(text, limit=200):
    for line in (text or '').splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ''


def make_seat(name, adapter, model, effort, mode=None, round_=None):
    s = {'seat': name, 'lab': LABS[adapter], 'adapter': adapter, 'model': model,
         'effort': effort, 'extra': mode is not None}
    if mode is not None:
        s['mode'] = mode
        s['round'] = round_
    return s


SDK_VERSION = '1.0.38'
SDK_PROVENANCE = {'transport': 'Cursor', 'model_lineage': ['Cursor', 'SpaceXAI'],
                  'laboratory': 'xai'}
SDK_EFFORT_IDS = ('reasoning', 'reasoning_effort', 'effort')


def cursor_sdk_selection(value):
    if (not isinstance(value, dict) or set(value) - {'id', 'params', 'maxMode'}
            or not isinstance(value.get('id'), str)
            or re.fullmatch(r'grok[-.a-zA-Z0-9_]{1,120}', value['id']) is None
            or 'maxMode' in value and type(value['maxMode']) is not bool
            or not isinstance(value.get('params'), list) or len(value['params']) > 16):
        raise ValueError('invalid cursor-sdk model selection')
    params = value['params']
    if (any(not isinstance(row, dict) or set(row) != {'id', 'value'}
            or not isinstance(row['id'], str)
            or re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', row['id']) is None
            or not isinstance(row['value'], str)
            or re.fullmatch(r'[a-zA-Z0-9_.-]{1,64}', row['value']) is None for row in params)
            or len({row['id'] for row in params}) != len(params)
            or [row['value'] for row in params if row['id'] in SDK_EFFORT_IDS] != ['xhigh']):
        raise ValueError('invalid cursor-sdk xhigh parameters')
    return copy.deepcopy(value)


def cursor_sdk_identity(seat):
    """Structural identity only; credit additionally requires authenticated qualification."""
    if not isinstance(seat, dict):
        raise ValueError('invalid cursor-sdk frozen identity')
    selected = cursor_sdk_selection(seat.get('model_selection'))
    identity = seat.get('cursor_sdk')
    keys = {'sdk_version', 'runtime_sha256', 'catalog_sha256', 'runtime_path',
            'qualification_path', 'qualification_sha256', 'provenance'}
    if (seat.get('adapter') != 'cursor-sdk' or seat.get('lab') != 'xai'
            or seat.get('model') != selected['id'] or seat.get('effort') != 'xhigh'
            or not isinstance(identity, dict) or set(identity) != keys
            or identity.get('sdk_version') != SDK_VERSION
            or identity.get('provenance') != SDK_PROVENANCE):
        raise ValueError('invalid cursor-sdk frozen identity')
    for key in ('runtime_sha256', 'catalog_sha256', 'qualification_sha256'):
        if not isinstance(identity[key], str) or re.fullmatch(r'[0-9a-f]{64}', identity[key]) is None:
            raise ValueError('invalid cursor-sdk identity hash')
    for key in ('runtime_path', 'qualification_path'):
        value = identity[key]
        if (not isinstance(value, str) or not value or not Path(value).is_absolute()
                or re.search(r'[\x00-\x1f\x7f]', value) or '..' in Path(value).parts):
            raise ValueError('invalid cursor-sdk controller path')
    return {'model_selection': selected, 'cursor_sdk': copy.deepcopy(identity)}


def cursor_sdk_bytes(path, private=False):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(descriptor, 'rb') as source:
        before = os.fstat(source.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or before.st_uid != os.getuid() or before.st_size > 2 * 1024 * 1024
                or private and before.st_mode & 0o077):
            raise ValueError('unsafe cursor-sdk qualification')
        raw = source.read(2 * 1024 * 1024 + 1)
        after = os.fstat(source.fileno())
        current = Path(path).lstat()
        def identity(row):
            return row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns, row.st_ctime_ns, row.st_nlink
        if (len(raw) > 2 * 1024 * 1024 or not stat.S_ISREG(current.st_mode)
                or identity(before) != identity(after) or identity(after) != identity(current)):
            raise ValueError('changed cursor-sdk qualification')
        return raw


def cursor_sdk_environment(seat):
    identity = cursor_sdk_identity(seat)['cursor_sdk']
    raw = cursor_sdk_bytes(identity['qualification_path'])
    if hashlib.sha256(raw).hexdigest() != identity['qualification_sha256']:
        raise ValueError('changed cursor-sdk qualification')
    runtime = Path(identity['runtime_path'])
    if not runtime.is_dir() or runtime.resolve() != runtime:
        raise ValueError('changed cursor-sdk runtime path')
    return {'REVIEW_COUNCIL_CURSOR_SDK_RUNTIME': str(runtime),
            'REVIEW_COUNCIL_CURSOR_SDK_QUALIFICATION': identity['qualification_path']}


def validate_cursor_sdk_qualification(seat):
    identity = cursor_sdk_identity(seat)
    metadata = identity['cursor_sdk']
    try:
        cursor_sdk_environment(seat)
        raw = cursor_sdk_bytes(metadata['qualification_path'], private=True)
        if hashlib.sha256(raw).hexdigest() != metadata['qualification_sha256']:
            raise ValueError()
        proof = json.loads(raw)
        signature = proof.pop('signature')
        secret = cursor_sdk_bytes(Path(metadata['runtime_path']) / '.qualification-key', private=True)
        payload = json.dumps(proof, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if (len(secret) != 32 or not isinstance(signature, str)
                or not hmac.compare_digest(signature, hmac.new(secret, payload, hashlib.sha256).hexdigest())
                or proof.get('kind') != 'cursor-sdk-live-qualification' or proof.get('version') != 1
                or proof.get('sdk_version') != metadata['sdk_version']
                or proof.get('runtime_sha256') != metadata['runtime_sha256']
                or proof.get('selection') != identity['model_selection']
                or proof.get('effort') != 'xhigh' or proof.get('provenance') != SDK_PROVENANCE
                or proof.get('platform') not in ('darwin', 'linux')
                or proof.get('arch') not in ('arm64', 'x64')
                or proof.get('helper') != '@cursor/sdk-%s-%s' % (proof.get('platform'), proof.get('arch'))
                or not isinstance(proof.get('evidence'), dict) or not proof['evidence']):
            raise ValueError()
        for name in ('raw', 'result', 'audit', 'manifest', 'prompt'):
            if proof.get(name) not in proof['evidence']:
                raise ValueError()
        for name, expected in proof['evidence'].items():
            if not isinstance(expected, str) or re.fullmatch(r'[0-9a-f]{64}', expected) is None:
                raise ValueError()
            descriptor = os.open(name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                                 | getattr(os, 'O_NONBLOCK', 0))
            with os.fdopen(descriptor, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or before.st_uid != os.getuid()):
                    raise ValueError()
                hasher = hashlib.sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    hasher.update(block)
                digest = hasher.hexdigest()
                after = os.fstat(stream.fileno())
                current = Path(name).lstat()
                def file_id(row):
                    return (row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns,
                            row.st_ctime_ns, row.st_nlink)
                if (not stat.S_ISREG(current.st_mode) or file_id(before) != file_id(after)
                        or file_id(after) != file_id(current) or digest != expected):
                    raise ValueError()
        audit_raw = cursor_sdk_bytes(proof['audit'])
        if hashlib.sha256(audit_raw).hexdigest() != proof['evidence'][proof['audit']]:
            raise ValueError()
        audit = json.loads(audit_raw)
        if (audit.get('status') != 'valid' or audit.get('adapter') != 'cursor-sdk'
                or audit.get('evidence_scoped') is not True or audit.get('narrow') is not False
                or audit.get('violations') != []):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        raise ValueError('cursor-sdk qualification is missing, invalid or changed') from None


def resolve_cursor_sdk_config(cfg, catalog, qualified_selection=None):
    """Resolve exact SDK selections without I/O, credentials or a provider turn."""
    effective = copy.deepcopy(cfg)
    if 'cursor_sdk_models' not in cfg:
        return effective, None, None
    requested = cfg['cursor_sdk_models']
    if (not isinstance(requested, list) or len(requested) > 4
            or any(not isinstance(value, str) or (value != 'latest-grok'
                   and re.fullmatch(r'grok[-.a-zA-Z0-9_]{1,120}', value) is None)
                   for value in requested)
            or cfg.get('cursor_sdk_effort', 'xhigh') != 'xhigh'):
        return effective, 'invalid cursor_sdk_models or cursor_sdk_effort: require exact Grok IDs and xhigh', 'config'
    if not requested:
        effective['cursor_sdk_model_selections'] = []
        return effective, None, None
    if (not isinstance(catalog, list) or not catalog or len(catalog) > 512
            or any(not isinstance(row, dict) or not isinstance(row.get('id'), str)
                   or not row['id'] or len(row['id']) > 256
                   or re.search(r'[\x00-\x1f\x7f]', row['id']) for row in catalog)
            or len({row['id'] for row in catalog}) != len(catalog)):
        return effective, 'cursor-sdk catalog unavailable or ambiguous', 'availability'
    models = {row['id']: row for row in catalog}
    selected = []
    for requested_id in requested:
        model_id = requested_id
        if model_id == 'latest-grok':
            generations = []
            for name in models:
                match = re.fullmatch(r'grok-([0-9]+(?:\.[0-9]+)*)(?:-[a-zA-Z0-9_]+)*', name)
                if match:
                    version = tuple(int(part) for part in match[1].split('.'))
                    while len(version) > 1 and version[-1] == 0:
                        version = version[:-1]
                    generations.append((version, name))
            newest = max((version for version, _ in generations), default=None)
            matches = [name for version, name in generations if version == newest]
            if len(matches) != 1:
                return effective, 'cursor-sdk newest Grok model unavailable or ambiguous', 'availability'
            model_id = matches[0]
        model = models.get(model_id)
        variants = model.get('variants') if model else None
        parameters = model.get('parameters') if model else None
        if (not isinstance(variants, list) or len(variants) > 128
                or not isinstance(parameters, list) or len(parameters) > 16):
            return effective, 'cursor-sdk model parameters unavailable: ' + model_id, 'availability'
        definitions = {}
        for parameter in parameters:
            if (not isinstance(parameter, dict) or not isinstance(parameter.get('id'), str)
                    or parameter['id'] in definitions or not isinstance(parameter.get('values'), list)
                    or len(parameter['values']) > 32
                    or any(not isinstance(row, dict) or not isinstance(row.get('value'), str)
                           for row in parameter['values'])):
                return effective, 'cursor-sdk parameter catalog ambiguous', 'availability'
            if len({row['value'] for row in parameter['values']}) != len(parameter['values']):
                return effective, 'cursor-sdk parameter catalog ambiguous', 'availability'
            definitions[parameter['id']] = {row['value'] for row in parameter['values']}
        choices = []
        for variant in variants:
            if not isinstance(variant, dict):
                continue
            value = {'id': model_id, 'params': variant.get('params')}
            if 'isMaxMode' in variant:
                value['maxMode'] = variant['isMaxMode']
            try:
                candidate = cursor_sdk_selection(value)
            except ValueError:
                continue
            if all(row['value'] in definitions.get(row['id'], set()) for row in candidate['params']):
                choices.append(candidate)
        if qualified_selection is not None:
            try:
                qualified = cursor_sdk_selection(qualified_selection)
            except ValueError:
                qualified = None
            matching = [value for value in choices if qualified is not None
                        and value['id'] == qualified['id']
                        and value['params'] == qualified['params']]
            choices = ([qualified] if len(matching) == 1
                       and bool(matching[0].get('maxMode')) == bool(qualified.get('maxMode'))
                       else [])
        if len(choices) != 1:
            return effective, 'cursor-sdk xhigh selection unavailable or ambiguous: ' + model_id, 'availability'
        selected.append(choices[0])
    effective['cursor_sdk_models'] = [row['id'] for row in selected]
    effective['cursor_sdk_model_selections'] = selected
    effective['cursor_sdk_effort'] = 'xhigh'
    return effective, None, None


def prepare_cursor_sdk_config(cfg):
    checked, error, cause = resolve_cursor_sdk_config(cfg, [])
    if cause == 'config' or not cfg.get('cursor_sdk_models'):
        return checked, error, cause
    runtime = os.environ.get('REVIEW_COUNCIL_CURSOR_SDK_RUNTIME')
    receipt = os.environ.get('REVIEW_COUNCIL_CURSOR_SDK_QUALIFICATION')
    if not runtime or not Path(runtime).is_dir():
        return cfg, 'cursor-sdk runtime unavailable', 'availability'
    if not receipt:
        return cfg, 'cursor-sdk qualification unavailable', 'availability'
    try:
        raw = cursor_sdk_bytes(receipt)
        proof = json.loads(raw)
        if (proof.get('kind') != 'cursor-sdk-live-qualification' or proof.get('version') != 1
                or proof.get('sdk_version') != SDK_VERSION
                or proof.get('effort') != 'xhigh' or proof.get('provenance') != SDK_PROVENANCE
                or re.fullmatch(r'[0-9a-f]{64}', str(proof.get('signature', ''))) is None):
            raise ValueError()
    except (OSError, ValueError, TypeError, AttributeError):
        return cfg, 'cursor-sdk qualification unavailable or invalid', 'availability'
    rc, stdout, stderr = run(['node', str(Path(__file__).with_name('cursor-sdk-driver.mjs')), 'catalog'],
                             CODEX_CATALOG_REFRESH_TIMEOUT)
    if rc != 0 and 'sdk_unauthenticated' in (stderr or '').splitlines():
        return cfg, 'cursor-sdk authentication unavailable; run cursor-sdk-driver.mjs login', 'availability'
    try:
        catalog = json.loads(stdout)
        if (rc != 0 or not isinstance(catalog, dict) or catalog.get('version') != 1
                or catalog.get('sdk_version') != SDK_VERSION
                or re.fullmatch(r'[0-9a-f]{64}', str(catalog.get('runtime_sha256', ''))) is None
                or catalog['runtime_sha256'] != proof.get('runtime_sha256')):
            raise ValueError()
    except (ValueError, TypeError):
        return cfg, 'cursor-sdk catalog or qualified runtime unavailable', 'availability'
    effective, error, cause = resolve_cursor_sdk_config(cfg, catalog.get('models'), proof.get('selection'))
    if error:
        return effective, error, cause
    if any(value != proof.get('selection') for value in effective['cursor_sdk_model_selections']):
        return cfg, 'cursor-sdk exact model lacks matching live qualification', 'availability'
    _RESOLVED['cursor_sdk_identity'] = {
        'sdk_version': SDK_VERSION, 'runtime_sha256': catalog['runtime_sha256'],
        'catalog_sha256': hashlib.sha256(stdout.encode()).hexdigest(),
        'runtime_path': str(Path(runtime).resolve()), 'qualification_path': str(Path(receipt).resolve()),
        'qualification_sha256': hashlib.sha256(raw).hexdigest(), 'provenance': copy.deepcopy(SDK_PROVENANCE),
    }
    _RESOLVED['cursor_sdk_catalog'] = catalog
    try:
        for index, value in enumerate(effective['cursor_sdk_model_selections'], 1):
            seat = make_seat('grok-%d' % index, 'cursor-sdk', value['id'], 'xhigh')
            seat.update(model_selection=value, cursor_sdk=_RESOLVED['cursor_sdk_identity'])
            validate_cursor_sdk_qualification(seat)
    except (OSError, ValueError, TypeError):
        _RESOLVED.pop('cursor_sdk_identity', None)
        _RESOLVED.pop('cursor_sdk_catalog', None)
        return cfg, 'cursor-sdk qualification is missing, invalid or changed', 'availability'
    return effective, None, None


def detect_cursor_sdk(cfg):
    seats = []
    for index, value in enumerate(cfg.get('cursor_sdk_model_selections', []), 1):
        seat = make_seat('grok' if index == 1 else 'grok-%d' % index,
                         'cursor-sdk', value['id'], 'xhigh')
        seat.update(model_selection=copy.deepcopy(value),
                    cursor_sdk=copy.deepcopy(_RESOLVED['cursor_sdk_identity']))
        cursor_sdk_identity(seat)
        seats.append(seat)
    return seats, None


# ---------------------------------------------------------------- detection

def reasoning_efforts(levels):
    got = []
    for lv in levels if isinstance(levels, list) else []:
        e = lv.get('effort') if isinstance(lv, dict) else lv
        if isinstance(e, str) and e:
            got.append(e)
    return got


def top_effort(levels):
    """The highest of max -> xhigh -> high the model supports, else None (never a mid tier)."""
    return next((e for e in EFFORTS if e in reasoning_efforts(levels)), None)


def codex_catalog(path):
    """Return listed GPT catalog entries plus a precise retryable cache diagnostic."""
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return [], 'Codex model cache unavailable: %s' % path
    except Exception:
        return [], 'Codex model cache unreadable: %s' % path
    models = data.get('models') if isinstance(data, dict) else None
    if not isinstance(models, list):
        return [], 'Codex model cache unreadable: %s' % path
    listed = []
    for m in models:
        if not isinstance(m, dict) or m.get('visibility') != 'list':
            continue
        slug = m.get('slug')
        gen = GEN.match(slug) if isinstance(slug, str) else None
        if gen:
            listed.append(((int(gen.group(1)), int(gen.group(2) or 0)), m, slug))
    if not listed:
        return [], 'no usable model in %s' % path
    return listed, None


def select_codex_models(listed, allowed=None, requested_effort=None):
    if isinstance(allowed, list):
        # A repeated slug is a repeated seat: codex_models lists each model once per seat it fills.
        by_slug = {slug: m for _, m, slug in listed}
        out = []
        for slug in allowed:
            if not isinstance(slug, str) or slug not in by_slug:
                continue
            levels = by_slug[slug].get('supported_reasoning_levels')
            effort = (requested_effort if requested_effort in reasoning_efforts(levels) else None) \
                     if requested_effort else top_effort(levels)
            if effort:
                out.append((slug, effort))
            if len(out) == CODEX_MODELS_MAX:
                break
        return out
    newest = max(gen for gen, _, _ in listed)
    current = [(m, slug) for gen, m, slug in listed if gen == newest]
    # `priority` orders the lab's own list (sol=1, terra=2, luna=3): lower ranks first.
    current.sort(key=lambda ms: ms[0].get('priority') if isinstance(ms[0].get('priority'), (int, float))
                 else float('inf'))
    out = []
    seen = set()
    for m, slug in current:
        if slug in seen:
            continue
        seen.add(slug)
        effort = top_effort(m.get('supported_reasoning_levels'))
        if effort:
            out.append((slug, effort))
        if len(out) == 2:
            break
    return out


def codex_suffix(slug):
    gen = GEN.match(slug)
    return slug[gen.end():] if gen else slug


def codex_models_setting(cfg):
    if 'codex_models' not in cfg:
        return None, None
    raw = cfg.get('codex_models')
    valid = (isinstance(raw, list) and 1 <= len(raw) <= CODEX_MODELS_MAX
             and all(isinstance(slug, str) and slug.strip() == slug and slug for slug in raw))
    if not valid:
        return None, 'invalid codex_models: expected 1 to %d non-empty model slug strings' % CODEX_MODELS_MAX
    return raw, None


def codex_config_needs_resolution(cfg):
    models = cfg.get('codex_models')
    return ('codex_effort' in cfg or isinstance(models, list) and any(
        isinstance(model, str) and model.startswith('latest-') for model in models))


def codex_catalog_path():
    return env_path('REVIEW_COUNCIL_CODEX_MODELS_CACHE',
                    os.path.join(env_path('CODEX_HOME', '~/.codex'), 'models_cache.json'))


def parse_codex_cli_version(text):
    labeled = re.search(r'codex-cli\s+(\S+)', text or '')
    if labeled:
        return labeled.group(1)
    generic = re.search(r'(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?)', text or '')
    return generic.group(1) if generic else None


def codex_cli_version():
    """Version of the `codex` binary on PATH, the one seats exec."""
    rc, out, err = run(['codex', '--version'], CODEX_VERSION_TIMEOUT)
    if rc != 0:
        detail = first_line(err) or first_line(out) or (
            'timed out' if rc is None else 'exit %s' % rc)
        return None, detail
    version = parse_codex_cli_version(out) or parse_codex_cli_version(err)
    if not version:
        return None, 'unparsed version output'
    return version, None


def cache_client_version(path):
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return None
    version = data.get('client_version') if isinstance(data, dict) else None
    if isinstance(version, str) and version.strip():
        return version.strip()
    return None


def codex_cache_version_error(cache_version, cli_version, detail):
    message = 'Codex model cache client_version %s does not match codex %s' % (
        cache_version or 'missing', cli_version or 'unknown')
    if detail:
        message += ': %s' % detail
    return message


def ensure_codex_cache_matches_cli(path):
    """The shared models cache is last-writer-wins across Codex clients.

    A latest-family selector names the seat binary's catalog only when
    client_version matches `codex --version`. One `codex debug models` rewrites
    that binary's copy. A cache that still differs is a retryable blocker and
    is not resolved.
    """
    cli_version, cli_error = codex_cli_version()
    if not cli_version:
        return codex_cache_version_error(
            cache_client_version(path), None, cli_error or 'codex --version failed')
    current = cache_client_version(path)
    if current == cli_version:
        return None
    rc, out, err = run(['codex', 'debug', 'models'], CODEX_CATALOG_REFRESH_TIMEOUT)
    if cache_client_version(path) == cli_version:
        return None
    if rc is None:
        detail = 'refresh timed out'
    elif rc != 0:
        detail = first_line(err) or first_line(out) or 'refresh exit %s' % rc
    else:
        left = cache_client_version(path)
        detail = 'refresh left client_version %s' % (left or 'missing')
    return codex_cache_version_error(current, cli_version, detail)


def load_codex_catalog():
    """Read the catalog once. Callers freeze a build by storing the result."""
    path = codex_catalog_path()
    if os.environ.get('REVIEW_COUNCIL_CODEX_MODELS_CACHE') or shutil.which('codex') is None:
        return codex_catalog(path)
    mismatch = ensure_codex_cache_matches_cli(path)
    if mismatch:
        return [], mismatch
    return codex_catalog(path)


def _resolve_codex_config(cfg, catalog):
    effective = dict(cfg)
    allowed, error = codex_models_setting(cfg)
    if error:
        return effective, error, 'config'
    effort = cfg.get('codex_effort')
    if 'codex_effort' in cfg and effort not in EFFORTS:
        return effective, 'invalid codex_effort: expected max, xhigh or high', 'config'
    listed, error = catalog
    if error:
        return effective, error, 'availability'
    resolved, by_selector = [], {}
    for selector in allowed or [slug for slug, _ in select_codex_models(listed)]:
        if selector in by_selector:
            resolved.append(by_selector[selector])
            continue
        if selector.startswith('latest-'):
            family = selector.removeprefix('latest-')
            matches = [(gen, slug) for gen, _, slug in listed if codex_suffix(slug) == family]
            if not matches:
                return effective, 'no visible Codex model for %s' % selector, 'availability'
            slug = max(matches)[1]
        else:
            slug = selector
        if slug in resolved:
            return effective, 'codex_models resolves to duplicate model %s' % slug, 'config'
        by_selector[selector] = slug
        resolved.append(slug)
    by_slug = {slug: model for _, model, slug in listed}
    unsupported_effort = []
    for slug in resolved:
        if slug not in by_slug:
            return effective, 'unknown Codex model slug: %s' % slug, 'config'
        levels = by_slug[slug].get('supported_reasoning_levels')
        if effort and effort not in reasoning_efforts(levels):
            unsupported_effort.append(slug)
            continue
        if not effort and top_effort(levels) is None:
            return effective, 'configured Codex model has no supported high effort: %s' % slug, 'config'
    if unsupported_effort:
        if len(unsupported_effort) == 1:
            return effective, 'configured Codex model %s does not support effort %s' \
                              % (unsupported_effort[0], effort), 'config'
        return effective, 'configured Codex models do not support effort %s: %s' \
                          % (effort, ', '.join(unsupported_effort)), 'config'
    effective['codex_models'] = resolved
    return effective, None, None


def resolve_codex_config(cfg, catalog_path=None):
    """Resolve latest-family selectors and an explicit effort.

    An explicit catalog path is read as given. The live shared cache is bound
    to the seat CLI before it is resolved.
    """
    if not codex_config_needs_resolution(cfg):
        return dict(cfg), None, None
    catalog = codex_catalog(catalog_path) if catalog_path else load_codex_catalog()
    return _resolve_codex_config(cfg, catalog)


def codex_seat_names(models):
    """Two models of one family carry their generation; a repeated model numbers its later seats.

    A number is never one another model's seat already carries, so gpt-6-luna listed twice beside
    gpt-6-luna-2 seats codex-luna, codex-luna-3 and codex-luna-2.
    """
    slugs = [slug for slug, _ in models]
    suffixes = [codex_suffix(slug) for slug in dict.fromkeys(slugs)]
    shared = {suffix for suffix in suffixes if suffixes.count(suffix) > 1}
    bases = []
    for slug in slugs:
        suffix = codex_suffix(slug)
        if suffix in shared:
            suffix = re.sub(r'[^a-zA-Z0-9]+', '-', slug.removeprefix('gpt-')).strip('-')
        bases.append('codex-' + suffix if suffix else 'codex')
    taken, names = set(bases), []
    for base in bases:
        name, number = base, 2
        if base in names:
            while '%s-%d' % (base, number) in taken:
                number += 1
            name = '%s-%d' % (base, number)
            taken.add(name)
        names.append(name)
    return names


NEGATIVE = ('not logged in', 'not signed in', 'login required', 'please log in',
            'run `codex login`', 'run codex login')


def status_check(cmd, positive):
    """Return (ok, reason, output), retaining the successful check output for callers that need it."""
    rc, out, err = run(cmd, LOGIN_TIMEOUT)
    if rc is None:
        return False, 'sign-in check timed out', ''
    low = (out + err).lower()
    if any(n in low for n in NEGATIVE):
        return False, 'not signed in', out + err
    if rc != 0:
        time.sleep(1)
        rc, out, err = run(cmd, LOGIN_TIMEOUT)
        if rc is None:
            return False, 'sign-in check timed out', ''
        low = (out + err).lower()
        if any(n in low for n in NEGATIVE):
            return False, 'not signed in', out + err
        if rc != 0:
            reason = first_line(err) or first_line(out) or 'exit %s' % rc
            return False, 'status check failed: %s' % reason, out + err
    if positive.lower() not in low:
        return False, 'not signed in', out + err
    return True, None, out + err


def detect_codex(cfg):
    # Defaults stay off the stored config. An explicit codex_models value is a
    # strict roster; an omission still seats the newest Sol and Luna at xhigh.
    local = with_council_defaults(cfg)
    selectors = local.get('codex_models') or []
    if any(isinstance(model, str) and model.startswith('latest-') for model in selectors) \
            or 'codex_effort' not in cfg:
        catalog = _RESOLVED.get('codex_catalog') or load_codex_catalog()
        local, error, _ = _resolve_codex_config(local, catalog)
        if error:
            return [], error
    allowed, config_error = codex_models_setting(local)
    if config_error:
        return [], config_error
    cache = codex_catalog_path()
    listed, catalog_error = (_RESOLVED.get('codex_catalog') or load_codex_catalog()) \
                            if allowed is not None else (None, None)
    if listed:
        by_slug = {slug: model for _, model, slug in listed}
        unknown = [slug for slug in allowed if slug not in by_slug]
        if unknown:
            label = 'slug' if len(unknown) == 1 else 'slugs'
            return [], 'unknown Codex model %s: %s' % (label, ', '.join(unknown))
        unsupported = [slug for slug in allowed
                       if top_effort(by_slug[slug].get('supported_reasoning_levels')) is None]
        if unsupported:
            label = 'model' if len(unsupported) == 1 else 'models'
            verb = 'has' if len(unsupported) == 1 else 'have'
            return [], 'configured Codex %s %s no supported high effort: %s' \
                       % (label, verb, ', '.join(unsupported))
    if shutil.which('codex') is None:
        return [], 'not installed'
    ok, reason, _ = status_check(['codex', 'login', 'status'], 'logged in')
    if not ok:
        return [], reason
    if listed is None:
        listed, catalog_error = _RESOLVED.get('codex_catalog') or load_codex_catalog()
    if catalog_error:
        return [], catalog_error
    models = select_codex_models(listed, allowed, local.get('codex_effort'))
    if not models:
        return [], 'no usable model in %s' % cache
    return [make_seat(name, 'codex', slug, effort)
            for name, (slug, effort) in zip(codex_seat_names(models), models)], None


def parse_agy_models(text):
    """Parse `agy models` lines into [(gen_tuple, family, effort, slug), ...]."""
    listed = []
    for line in (text or '').splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        slug = parts[0]
        match = AGY_MODEL_RE.fullmatch(slug)
        if not match:
            continue
        gen = tuple(int(part) for part in match.group(1).split('.')) if match.group(1) else (0,)
        listed.append((gen, match.group(2), match.group(3), slug))
    return listed


def agy_catalog():
    if shutil.which('agy') is None:
        return [], 'not installed'
    rc, out, err = run(['agy', 'models'], AGY_CATALOG_TIMEOUT)
    if rc is None:
        return [], 'agy models timed out'
    if rc != 0:
        detail = first_line(err) or first_line(out) or 'exit %s' % rc
        return [], 'agy models failed: %s' % detail
    listed = parse_agy_models(out)
    if not listed:
        return [], 'no usable helium/neon model in agy models'
    return listed, None


def agy_effort_setting(cfg):
    if 'agy_effort' not in cfg:
        return None, None
    if not AGY_HOST:
        return None, 'agy_effort requires REVIEW_COUNCIL_HOST=agy'
    effort = cfg.get('agy_effort')
    if effort not in AGY_EFFORTS:
        return None, 'invalid agy_effort: expected low, medium, high, xhigh or max'
    return effort, None


def agy_models_setting(cfg):
    if 'agy_models' not in cfg:
        return None, None
    raw = cfg.get('agy_models')
    valid = (isinstance(raw, list) and 1 <= len(raw) <= AGY_MODELS_MAX
             and all(isinstance(slug, str) and slug.strip() == slug and slug for slug in raw))
    if not valid:
        return None, 'invalid agy_models: expected 1 to %d non-empty model selector strings' % AGY_MODELS_MAX
    return raw, None


def select_agy_model(listed, family, requested_effort=None):
    matches = [(gen, effort, slug) for gen, fam, effort, slug in listed if fam == family]
    if not matches:
        return None
    newest = max(gen for gen, _, _ in matches)
    by_effort = {effort: slug for gen, effort, slug in matches if gen == newest}
    if requested_effort is not None:
        slug = by_effort.get(requested_effort)
        return (slug, requested_effort) if slug else None
    effort = next((item for item in EFFORTS if item in by_effort), None)
    return (by_effort[effort], effort) if effort else None


def resolve_agy_config(cfg, catalog=None):
    effective = dict(cfg)
    if not AGY_HOST:
        return effective, 'agy_models requires REVIEW_COUNCIL_HOST=agy', 'config'
    allowed, error = agy_models_setting(cfg)
    if error:
        return effective, error, 'config'
    effort, effort_error = agy_effort_setting(cfg)
    if effort_error:
        return effective, effort_error, 'config'
    listed, catalog_error = catalog if catalog is not None else agy_catalog()
    if catalog_error:
        return effective, catalog_error, 'availability'
    target_effort = effort or AGY_EFFORT
    by_slug = {slug: (family, eff) for _, family, eff, slug in listed}
    resolved = []
    by_selector = {}
    for selector in allowed:
        if selector in by_selector:
            resolved.append(by_selector[selector])
            continue
        if selector in ('latest-helium', 'latest-neon'):
            family = selector.removeprefix('latest-')
            picked = select_agy_model(listed, family, target_effort)
            if picked is None:
                return effective, 'no visible Antigravity model for %s at %s' % (selector, target_effort), 'availability'
            slug = picked[0]
        elif AGY_MODEL_RE.fullmatch(selector):
            if selector not in by_slug:
                return effective, 'unknown Antigravity model slug: %s' % selector, 'config'
            if effort is not None and by_slug[selector][1] != effort:
                return effective, 'configured Antigravity model %s does not match agy_effort %s' % (selector, effort), 'config'
            slug = selector
        else:
            return effective, 'invalid agy_models entry: %s' % selector, 'config'
        by_selector[selector] = slug
        resolved.append(slug)
    effective['agy_models'] = resolved
    return effective, None, None


def agy_seat_names(models):
    counts = {}
    names = []
    for slug in models:
        match = AGY_MODEL_RE.fullmatch(slug)
        family = match.group(2) if match else 'helium'
        base = 'gemini-' + family
        counts[base] = counts.get(base, 0) + 1
        names.append(base if counts[base] == 1 else '%s-%d' % (base, counts[base]))
    return names


def detect_agy(cfg):
    if not AGY_HOST:
        return [], 'agy seats require REVIEW_COUNCIL_HOST=agy'
    effort, effort_error = agy_effort_setting(cfg)
    if effort_error:
        return [], effort_error
    allowed, config_error = agy_models_setting(cfg)
    if config_error:
        return [], config_error
    if allowed is not None:
        seats = []
        for seat_name, slug in zip(agy_seat_names(allowed), allowed):
            match = AGY_MODEL_RE.fullmatch(slug)
            seat_effort = match.group(3) if match else (effort or AGY_EFFORT)
            seats.append(make_seat(seat_name, 'agy', slug, seat_effort))
        return seats, None
    listed, catalog_error = _RESOLVED.get('agy_catalog') or agy_catalog()
    if catalog_error:
        return [], catalog_error
    picked = select_agy_model(listed, 'helium', effort)
    if picked is None:
        if effort is not None:
            return [], 'no usable helium model at %s in agy models' % effort
        return [], 'no usable helium model in agy models'
    return [make_seat('gemini-helium', 'agy', picked[0], picked[1])], None


def detect_gemini(cfg):
    if shutil.which('gemini') is None:
        return [], 'not installed'
    creds = env_path('REVIEW_COUNCIL_GEMINI_CREDS', '~/.gemini/oauth_creds.json')
    if not os.environ.get('GEMINI_API_KEY') and not os.path.exists(creds):
        return [], 'not signed in'
    model = os.environ.get('REVIEW_COUNCIL_GEMINI_MODEL') or 'gemini-2.5-pro'
    return [make_seat('gemini', 'gemini', model, None)], None   # no effort knob on gemini


def claude_seat_count(cfg):
    if 'claude_models' in cfg and 'claude_seats' in cfg:
        return None, 'claude_models and claude_seats are mutually exclusive'
    if 'claude_seats' in cfg:
        value = cfg.get('claude_seats')
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 4:
            return None, 'invalid claude_seats: expected an integer from 0 to 4'
    else:
        value = 1
    if os.environ.get('REVIEW_COUNCIL_CLAUDE_SEAT') == '0' or cfg.get('claude_seat') is False:
        return 0, None
    return value, None


def claude_models_setting(cfg):
    if 'claude_models' in cfg and 'claude_seats' in cfg:
        return None, 'claude_models and claude_seats are mutually exclusive'
    if 'claude_models' not in cfg:
        return None, None
    raw = cfg.get('claude_models')
    valid = (isinstance(raw, list) and 1 <= len(raw) <= 2
             and all(model in ('opus', 'sonnet') for model in raw)
             and len(set(raw)) == len(raw))
    if not valid:
        return None, 'invalid claude_models: expected 1 or 2 unique values from opus and sonnet'
    return raw, None


def claude_model_seat_names(models):
    return list(models)


def opus_seats(adapter, count):
    return [make_seat('opus' if index == 0 else 'opus-%d' % (index + 1),
                      adapter, 'opus', CLAUDE_EFFORT) for index in range(count)]


def claude_seats(adapter, cfg):
    models, config_error = claude_models_setting(cfg)
    if config_error:
        return [], config_error
    count, config_error = claude_seat_count(cfg)
    if config_error:
        return [], config_error
    if count == 0:
        return [], 'disabled'
    if models is None:
        return opus_seats(adapter, count), None
    return [make_seat(name, adapter, model, CLAUDE_EFFORT)
            for name, model in zip(claude_model_seat_names(models), models)], None


def detect_agent(cfg):
    return claude_seats('agent', cfg)


def claude_cli_reason():
    """None when the claude CLI is installed and signed in, else why it cannot seat a reviewer."""
    if shutil.which('claude') is None:
        return 'not installed'
    rc, out, _ = run(['claude', 'auth', 'status', '--json'], LOGIN_TIMEOUT)
    if rc is None:
        return 'sign-in check timed out'
    try:
        status = json.loads(out)
    except ValueError:
        return 'sign-in check failed'
    if rc != 0 or not isinstance(status, dict) or status.get('loggedIn') is not True:
        return 'not signed in'
    return None


def parse_claude_cli_version(text):
    match = re.match(r'(\d+)\.(\d+)\.(\d+)(?:\s|$)', (text or '').strip())
    return '.'.join(match.groups()) if match else None


def claude_cli_version_key(version):
    return tuple(int(part) for part in version.split('.'))


def claude_cli_identity(path=None):
    """Return the resolved claude binary, the version it reports, and an error or None."""
    found = path or shutil.which('claude')
    if found is None:
        return None, None, 'claude CLI not found on PATH'
    found = os.path.realpath(found)
    environment = {k: v for k, v in os.environ.items() if k not in CLAUDE_SESSION_ENV}
    rc, out, _ = run([found, '--version'], CLAUDE_VERSION_TIMEOUT, environment)
    version = parse_claude_cli_version(out) if rc == 0 else None
    return found, version, None if version else 'claude CLI at %s reports no version' % found


def claude_launch_cli(roster_path):
    """Return the claude binary a seat runs and its version, refusing one the gates do not support.

    A roster written before binaries were recorded resolves PATH once, here at launch.
    """
    with open(roster_path, encoding='utf-8') as stream:
        recorded = json.load(stream).get('claude_cli')
    path = None
    if recorded is not None:
        path = recorded.get('path') if isinstance(recorded, dict) else None
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError('roster claude_cli has no absolute path')
    found, version, error = claude_cli_identity(path)
    if error:
        raise ValueError(error)
    if claude_cli_version_key(version) < claude_cli_version_key(CLAUDE_CLI_MIN_VERSION):
        raise ValueError('claude CLI %s at %s is older than %s'
                         % (version, found, CLAUDE_CLI_MIN_VERSION))
    return found, version


def build_claude_cli_reason():
    if 'cli' not in _RESOLVED:
        _RESOLVED['cli'] = claude_cli_reason()
    return _RESOLVED['cli']


def detect_claude(cfg):
    seats, reason = claude_seats('claude', cfg)
    if reason:
        return [], reason
    reason = _RESOLVED['cli'] if 'cli' in _RESOLVED else claude_cli_reason()
    if reason:
        return [], reason
    return seats, None


def claude_adapter_setting(cfg):
    """Return cli, agent or auto (REVIEW_COUNCIL_CLAUDE_ADAPTER wins) and a permanent config error."""
    name = 'REVIEW_COUNCIL_CLAUDE_ADAPTER'
    value = os.environ.get(name)
    if not value:
        name, value = 'claude_adapter', cfg.get('claude_adapter', 'auto')
    if value not in ('cli', 'agent', 'auto'):
        return None, 'invalid %s: expected cli, agent or auto' % name
    return value, None


def anthropic_adapter(cfg):
    """The adapter this build seats Anthropic reviewers on: `claude` (the CLI) or `agent` (the host's
    Agent tool). A Codex host has no Agent tool. `auto` prefers a signed-in CLI, whose evidence the
    host can audit, and checks it once per build."""
    if CODEX_HOST or CURSOR_HOST or PI_HOST or AGY_HOST:
        return 'claude'
    if 'adapter' not in _RESOLVED:
        setting, _ = claude_adapter_setting(cfg)
        # `cli` checks too, so detection and padding reuse the one sign-in answer.
        cli_ready = setting in ('cli', 'auto') and build_claude_cli_reason() is None
        _RESOLVED['adapter'] = 'claude' if setting == 'cli' or cli_ready else 'agent'
    return _RESOLVED['adapter']


def provider_order(cfg):
    order = ORDER
    if AGY_HOST and (cfg.get('agy_models') or 'panel_mode' not in cfg):
        order = ('agy',) + order
    if cfg.get('cursor_sdk_models'):
        order = order + ('cursor-sdk',)
    return tuple(anthropic_adapter(cfg) if LABS[adapter] == 'anthropic' else adapter
                 for adapter in order)


def plan_seats_setting(cfg):
    value = cfg.get('plan_seats', 'completeness')
    if value not in ('completeness', 'all'):
        return None, 'invalid plan_seats: expected completeness or all'
    return value, None


DETECT = {'codex': detect_codex, 'gemini': detect_gemini, 'agy': detect_agy,
          'agent': detect_agent, 'claude': detect_claude, 'cursor-sdk': detect_cursor_sdk}


# ---------------------------------------------------------------- config

def with_council_defaults(cfg):
    """Fill an omitted OpenAI roster with the newest Sol and Luna at xhigh."""
    cfg = dict(cfg)
    if 'codex_models' not in cfg:
        cfg['codex_models'] = list(DEFAULT_CODEX_MODELS)
    if 'codex_effort' not in cfg:
        cfg['codex_effort'] = CODEX_EFFORT
    return cfg


def load_config():
    """→ (config, error) - an unreadable or non-object file yields ({}, 'config unreadable')."""
    # REVIEW_COUNCIL_CONFIG wins, else ~/.config. CLAUDE_PLUGIN_DATA is deliberately NOT consulted: Claude Code
    # sets it per plugin and a Bash tool call can inherit ANOTHER plugin's value (seen: the codex plugin's).
    path = os.environ.get('REVIEW_COUNCIL_CONFIG') or os.path.expanduser('~/.config/review-council/config.json')
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, encoding='utf-8') as f:
            cfg = json.load(f)
    except Exception:
        return {}, 'config unreadable'
    if not isinstance(cfg, dict):
        return {}, 'config unreadable'
    return cfg, None


def excluded_names(cfg):
    raw = cfg.get('exclude')
    return {v.strip().lower() for v in raw if isinstance(v, str)} if isinstance(raw, list) else set()


def apply_pins(cfg, seats):
    pins = cfg.get('pin') if isinstance(cfg.get('pin'), dict) else {}
    for s in seats:
        pin = pins.get(s['seat'])
        if not isinstance(pin, dict):
            continue
        if isinstance(pin.get('model'), str) and pin['model']:
            s['model'] = pin['model']
        if isinstance(pin.get('effort'), str) and pin['effort']:
            s['effort'] = pin['effort']


def enforce_agy_models(cfg, seats, excluded):
    allowed, config_error = agy_models_setting(cfg)
    if allowed is None or config_error:
        return seats
    kept, left = [], {slug: allowed.count(slug) for slug in allowed}
    for seat in seats:
        if seat['adapter'] != 'agy':
            kept.append(seat)
            continue
        if seat['model'] not in allowed:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned model %s is outside agy_models' % seat['model']})
            continue
        if 'agy_effort' in cfg and seat.get('effort') != cfg['agy_effort']:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned effort %s does not match required agy_effort %s'
                                       % (seat.get('effort'), cfg['agy_effort'])})
            continue
        if not seat['extra'] and left[seat['model']] == 0:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned model %s duplicates another Antigravity seat' % seat['model']})
            continue
        if not seat['extra']:
            left[seat['model']] -= 1
        kept.append(seat)
    return kept


def enforce_codex_models(cfg, seats, excluded):
    allowed, config_error = codex_models_setting(cfg)
    if allowed is None or config_error:
        return seats
    kept, left = [], {slug: allowed.count(slug) for slug in allowed}
    for seat in seats:
        if seat['adapter'] != 'codex':
            kept.append(seat)
            continue
        if seat['model'] not in allowed:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned model %s is outside codex_models' % seat['model']})
            continue
        if 'codex_effort' in cfg and seat.get('effort') != cfg['codex_effort']:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned effort %s does not match required codex_effort %s'
                                       % (seat.get('effort'), cfg['codex_effort'])})
            continue
        if not seat['extra'] and left[seat['model']] == 0:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned model %s duplicates another Codex seat' % seat['model']})
            continue
        if not seat['extra']:
            left[seat['model']] -= 1
        kept.append(seat)
    return kept


def enforce_claude_models(cfg, seats, excluded):
    allowed, config_error = claude_models_setting(cfg)
    if allowed is None or config_error:
        return seats
    adapter = anthropic_adapter(cfg)
    required = dict(zip(claude_model_seat_names(allowed), allowed))
    kept, seen = [], set()
    for seat in seats:
        if seat['adapter'] != adapter:
            kept.append(seat)
            continue
        if seat['model'] not in allowed:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned model %s is outside claude_models'
                                       % seat['model']})
            continue
        if not seat['extra'] and seat['seat'] in required \
                and seat['model'] != required[seat['seat']]:
            excluded.append({
                'cli': seat['seat'],
                'reason': 'pinned model %s does not match required model %s'
                          % (seat['model'], required[seat['seat']]),
            })
            continue
        if not seat['extra'] and seat['model'] in seen:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned model %s duplicates another Claude seat'
                                       % seat['model']})
            continue
        if not seat['extra'] and seat.get('effort') != CLAUDE_EFFORT:
            excluded.append({'cli': seat['seat'],
                             'reason': 'pinned effort %s does not match required effort %s'
                                       % (seat.get('effort'), CLAUDE_EFFORT)})
            continue
        if not seat['extra']:
            seen.add(seat['model'])
        kept.append(seat)
    return kept


HTTP_STATUS_PREFIX = (
    r"\b(?:http(?:/\d+(?:\.\d+)?)?(?:\s+(?:status|error))?|"
    r"(?:http[_ -])?status(?:[_ -]?code)?)[\s\"':=]+"
)

AUTH_FAILURE = re.compile(
    r"not logged in|login required|please (?:log|sign) in|run codex login|to log in|"
    r"auth(?:entication)? (?:method|required)|unauthori[sz]ed|"
    + HTTP_STATUS_PREFIX + r"401\b",
    re.IGNORECASE,
)
QUOTA_FAILURE = re.compile(
    r"usage limit|rate limit|too many requests|quota exceeded|"
    r"resource_exhausted|capacity exhausted|credit balance|insufficient credits|"
    r"out of credits|hit your (?:[\w'-]+ ){0,3}limit|out of extra usage|"
    r"(?:(?:opus|sonnet|weekly|session|5-hour|daily|monthly) )+limit (?:reached|exceeded)|"
    + HTTP_STATUS_PREFIX + r"429\b",
    re.IGNORECASE,
)
CLAUDE_BILLING_FAILURE = re.compile(
    r"^error: Claude Code can't use your Claude subscription, usually because a payment is past due\b",
    re.IGNORECASE | re.MULTILINE,
)


def provider_stream_errors(adapter, output):
    errors = []
    if adapter not in ('codex', 'gemini', 'claude', 'agy'):
        return errors
    for line in (output or '').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if adapter == 'agy':
            result_obj = event.get('result') if event.get('event') == 'result' else None
            if (event.get('event') == 'error' or event.get('type') == 'error'
                    or (isinstance(result_obj, dict) and result_obj.get('status') not in (None, 'SUCCESS'))):
                errors.append(json.dumps(event, ensure_ascii=False))
            continue
        if event.get('type') == 'error' or event.get('is_error') is True \
                or event.get('subtype') == 'error':
            errors.append(json.dumps(event, ensure_ascii=False))
    return errors


def classify_provider_failure(adapter, stdout='', stderr='', summary_log=None):
    if summary_log is not None:
        lines = []
        for line in summary_log.splitlines():
            # A completed Codex turn supersedes errors from earlier retries or turns.
            if adapter == 'codex' and line.startswith('end usage='):
                lines.clear()
            # The adapter's own refusal reasons name artifacts whose numbers can look like 401.
            if re.match(r'^(?:text|exec|done): |^tool_call |^end usage=|'
                        r'^codex (?:adapter|proof staging): ', line):
                continue
            lines.append(line)
        cli_text = '\n'.join(lines)
    else:
        cli_text = '\n'.join([stderr or ''] + provider_stream_errors(adapter, stdout))
    if adapter == 'cursor-sdk':
        labels = set(cli_text.splitlines())
        if 'sdk_unauthenticated' in labels:
            return 'auth', 'authentication unavailable'
        if 'sdk_quota' in labels:
            return 'quota', 'quota exhausted'
    if adapter == 'claude' and CLAUDE_BILLING_FAILURE.search(cli_text):
        return 'quota', 'subscription billing unavailable'
    if AUTH_FAILURE.search(cli_text):
        return 'auth', 'authentication unavailable'
    if QUOTA_FAILURE.search(cli_text):
        return 'quota', 'quota exhausted'
    return 'other', 'unclassified provider failure'


def probe_seat(s):
    """Return (reason, class, sanitized cause), with reason None for an available seat."""
    if s['adapter'] == 'cursor-sdk':
        try:
            validate_cursor_sdk_qualification(s)
        except (OSError, ValueError, TypeError):
            return 'cursor-sdk qualification unavailable', 'other', 'qualification unavailable'
        return None, None, None
    command = PROBE_CMD[s['adapter']](s['model'], s.get('effort'))
    if s['adapter'] == 'codex':
        state_home = Path(env_path('CODEX_HOME', '~/.codex'))
        auth = state_home / 'auth.json'
        identity = 'probe:%s:%s:%s' % (os.getpid(), s['model'], time.monotonic_ns())
        try:
            with _HOME_HELPER.leased_home('codex', identity, auth if auth.is_file() else None) as home:
                rc, out, err = run(command, PROBE_TIMEOUT, {
                    **os.environ,
                    'CODEX_HOME': str(home),
                    'CMUX_CODEX_HOOKS_DISABLED': '1',
                    'CMUX_COMPUTER_USE_MCP_DISABLED': '1',
                })
        except (OSError, ValueError) as error:
            return 'probe isolation failed: ' + str(error), 'other', 'probe isolation failed'
    else:
        rc, out, err = run(command, PROBE_TIMEOUT)
    if rc is None:
        return 'probe timed out', 'other', 'probe timed out'
    if rc == 0:
        return None, None, None
    line = first_line(err) or first_line(out)
    failure_class, cause = classify_provider_failure(s['adapter'], out, err)
    reason = 'probe failed: %s' % line if line else 'probe failed'
    return reason, failure_class, cause


def quota_fallback_setting(cfg):
    value = cfg.get('quota_fallback', False)
    if not isinstance(value, bool):
        return False, 'invalid quota_fallback: expected true or false'
    return value, None


def fallback_target(source, seats, probe_results, unavailable=()):
    if source['lab'] == 'anthropic':
        candidates = [s for s in seats if not s['extra'] and s['adapter'] == 'codex'
                      and codex_suffix(s['model']) in ('terra', 'luna')]
        family = 'terra' if any(codex_suffix(s['model']) == 'terra' for s in candidates) else 'luna'
        candidates = [s for s in candidates if codex_suffix(s['model']) == family]
    elif source['lab'] == 'openai':
        candidates = [s for s in seats if not s['extra']
                      and s['adapter'] in ('agent', 'claude') and s['model'] == 'sonnet']
    else:
        return None
    for candidate in candidates:
        if candidate['seat'] in unavailable:
            continue
        key = (candidate['adapter'], candidate['model'], candidate.get('effort'))
        result = probe_results.get(key)
        if result is not None and result[0] is None:
            return candidate
    return None


def fallback_seat(target, source, used, counters):
    family = ('codex-' + codex_suffix(target['model'])) \
             if target['adapter'] == 'codex' else 'claude-sonnet'
    counters[family] = counters.get(family, 0) + 1
    name = '%s-fallback-%d' % (family, counters[family])
    while name in used:
        counters[family] += 1
        name = '%s-fallback-%d' % (family, counters[family])
    used.add(name)
    substitute = make_seat(name, target['adapter'], target['model'], target.get('effort'))
    substitute['padded'] = True
    substitute['substitutes_for'] = source['seat']
    return substitute


def quota_handoff_error(names, do_probe, fallback_enabled, seats):
    if not names:
        return None
    if not do_probe:
        return '--quota-failed-seat requires --probe'
    if not fallback_enabled:
        return '--quota-failed-seat requires quota_fallback: true'
    if len(set(names)) != len(names):
        return 'duplicate --quota-failed-seat value'
    current = {seat['seat']: seat for seat in seats}
    for name in names:
        seat = current.get(name)
        if seat is None or seat['extra'] or seat['lab'] not in ('openai', 'anthropic'):
            return ('invalid --quota-failed-seat %s: expected a current non-extra '
                    'OpenAI or Anthropic seat' % name)
    return None


def min_labs_setting(cfg):
    """Return the distinct-lab floor and a permanent error for an invalid explicit value."""
    if 'min_labs' not in cfg:
        return 1, None
    value = cfg.get('min_labs')
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return None, 'invalid min_labs: expected an integer of at least 1'
    return value, None


def configured_lab_capacity(cfg):
    """Conservative maximum number of real labs permitted by static configuration."""
    dropped = excluded_names(cfg)
    labs = set()
    for adapter in provider_order(cfg):
        lab = LABS[adapter]
        if {NAMES[adapter], adapter, lab} & dropped:
            continue
        if lab == 'anthropic':
            models, models_error = claude_models_setting(cfg)
            count, error = claude_seat_count(cfg)
            if models_error or error or count == 0:
                continue
            names = (set(claude_model_seat_names(models)) if models is not None else
                     {'opus' if index == 0 else 'opus-%d' % (index + 1)
                      for index in range(count)})
            if names and names <= dropped:
                continue
        labs.add(lab)
    return len(labs)


def agy_pin_conflict(cfg, allowed):
    pins = cfg.get('pin') if isinstance(cfg.get('pin'), dict) else {}
    left = {slug: allowed.count(slug) for slug in allowed}
    for seat, slug in zip(agy_seat_names(allowed), allowed):
        pin = pins.get(seat)
        model = pin.get('model') if isinstance(pin, dict) else None
        model = model if isinstance(model, str) and model else slug
        if model not in allowed:
            return seat, 'pinned model %s is outside agy_models' % model
        if left[model] == 0:
            return seat, 'pinned model %s duplicates another Antigravity seat' % model
        left[model] -= 1
    return None


def codex_pin_conflict(cfg, allowed):
    """Return a static exact-model pin conflict, even when Codex itself is unavailable."""
    pins = cfg.get('pin') if isinstance(cfg.get('pin'), dict) else {}
    left = {slug: allowed.count(slug) for slug in allowed}
    for seat, slug in zip(codex_seat_names([(slug, None) for slug in allowed]), allowed):
        pin = pins.get(seat)
        model = pin.get('model') if isinstance(pin, dict) else None
        model = model if isinstance(model, str) and model else slug
        if model not in allowed:
            return seat, 'pinned model %s is outside codex_models' % model
        if left[model] == 0:
            return seat, 'pinned model %s duplicates another Codex seat' % model
        left[model] -= 1
    return None


def opus_model(model):
    value = model.lower() if isinstance(model, str) else ''
    return value == 'opus' or value.startswith(('opus-', 'claude-opus-'))


def claude_pin_conflict(cfg, count):
    pins = cfg.get('pin') if isinstance(cfg.get('pin'), dict) else {}
    for index in range(count):
        seat = 'opus' if index == 0 else 'opus-%d' % (index + 1)
        pin = pins.get(seat)
        model = pin.get('model') if isinstance(pin, dict) else None
        if isinstance(model, str) and model and not opus_model(model):
            return seat, 'pinned model %s is outside the Opus family' % model
        effort = pin.get('effort') if isinstance(pin, dict) else None
        if cfg.get('panel_mode') == 'high' and isinstance(effort, str) \
                and effort and effort != CLAUDE_EFFORT:
            return seat, 'pinned effort %s does not match required effort %s' \
                         % (effort, CLAUDE_EFFORT)
    return None


def claude_models_pin_conflict(cfg, allowed):
    pins = cfg.get('pin') if isinstance(cfg.get('pin'), dict) else {}
    seen = set()
    for seat, default_model in zip(claude_model_seat_names(allowed), allowed):
        pin = pins.get(seat)
        model = pin.get('model') if isinstance(pin, dict) else None
        model = model if isinstance(model, str) and model else default_model
        effort = pin.get('effort') if isinstance(pin, dict) else None
        effort = effort if isinstance(effort, str) and effort else CLAUDE_EFFORT
        if model not in allowed:
            return seat, 'pinned model %s is outside claude_models' % model
        if model != default_model:
            return seat, 'pinned model %s does not match required model %s' \
                         % (model, default_model)
        if model in seen:
            return seat, 'pinned model %s duplicates another Claude seat' % model
        if effort != CLAUDE_EFFORT:
            return seat, 'pinned effort %s does not match required effort %s' \
                         % (effort, CLAUDE_EFFORT)
        seen.add(model)
    return None


def append_exclusion(excluded, cli, reason):
    entry = {'cli': cli, 'reason': reason}
    if entry not in excluded:
        excluded.append(entry)


def strict_winner(current_class, current_reason, candidate_class, candidate_reason):
    if candidate_class == 'config' and current_class != 'config':
        return candidate_class, candidate_reason
    if current_class is None:
        return candidate_class, candidate_reason
    return current_class, current_reason


def enforce_exact_seats(cfg, seats, excluded):
    """Refuse when an explicitly configured positive seat set did not survive selection.

    This runs before padding. A repeated fallback can make the panel runnable, but it cannot stand in
    for a model or independent run that the configuration explicitly required.
    """
    strict_class, strict_reason = None, None
    _, fallback_error = quota_fallback_setting(cfg)
    if fallback_error:
        append_exclusion(excluded, 'quota_fallback', 'strict: %s' % fallback_error)
        strict_class, strict_reason = 'config', fallback_error
    floor, floor_error = min_labs_setting(cfg)
    if floor_error:
        append_exclusion(excluded, 'min_labs', 'strict: %s' % floor_error)
        strict_class, strict_reason = 'config', floor_error
    else:
        capacity = configured_lab_capacity(cfg)
    if not floor_error and 'min_labs' in cfg and floor > capacity:
        reason = 'min_labs=%d exceeds %d configured lab(s)' % (floor, capacity)
        append_exclusion(excluded, 'min_labs', 'strict: %s' % reason)
        strict_class, strict_reason = 'config', reason
    for key, setting in (('claude_adapter', claude_adapter_setting),
                         ('plan_seats', plan_seats_setting)):
        _, setting_error = setting(cfg)
        if setting_error:
            append_exclusion(excluded, key, 'strict: %s' % setting_error)
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, 'config', setting_error)
    if cfg.get('cursor_sdk_models'):
        expected = cfg['cursor_sdk_model_selections']
        actual = []
        for seat in seats:
            if seat['adapter'] != 'cursor-sdk' or seat.get('extra'):
                continue
            try:
                actual.append(cursor_sdk_identity(seat)['model_selection'])
            except ValueError:
                strict_class, strict_reason = strict_winner(
                    strict_class, strict_reason, 'config', 'cursor-sdk pin changes the frozen identity')
        if actual != expected:
            dropped = excluded_names(cfg)
            configured_names = {'grok' if index == 1 else 'grok-%d' % index
                                for index in range(1, len(expected) + 1)}
            cause = 'config' if dropped & ({'cursor-sdk', 'xai'} | configured_names) else 'availability'
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, cause, 'cursor-sdk exact configured seats unavailable')
    if 'agy_models' in cfg and not AGY_HOST:
        reason = 'agy_models requires REVIEW_COUNCIL_HOST=agy'
        append_exclusion(excluded, 'agy_models', 'strict: %s' % reason)
        strict_class, strict_reason = strict_winner(
            strict_class, strict_reason, 'config', reason)
    _, agy_effort_error = agy_effort_setting(cfg)
    if agy_effort_error:
        append_exclusion(excluded, 'agy_effort', 'strict: %s' % agy_effort_error)
        strict_class, strict_reason = strict_winner(
            strict_class, strict_reason, 'config', agy_effort_error)
    allowed_agy, agy_error = agy_models_setting(cfg)
    if agy_error:
        append_exclusion(excluded, 'agy_models', 'strict: %s' % agy_error)
        strict_class, strict_reason = strict_winner(
            strict_class, strict_reason, 'config', agy_error)
    elif allowed_agy is not None and AGY_HOST:
        pin_conflict = agy_pin_conflict(cfg, allowed_agy)
        if pin_conflict:
            append_exclusion(excluded, pin_conflict[0], pin_conflict[1])
        required_names = set(agy_seat_names(allowed_agy))
        matched = {s.get('substitutes_for') for s in seats
                   if not s['extra'] and s.get('substitutes_for') in required_names}
        matched.update(s['seat'] for s in seats
                       if s['adapter'] == 'agy' and not s['extra']
                       and not s.get('padded') and s['seat'] in required_names
                       and s['model'] in allowed_agy)
        expected = {'agy', 'google'} | required_names
        config_reason = None
        if pin_conflict:
            config_reason = '%s: %s' % pin_conflict
        elif expected & excluded_names(cfg):
            config_reason = '%s: excluded by config' % sorted(expected & excluded_names(cfg))[0]
        else:
            for entry in excluded:
                cli, reason = entry.get('cli'), str(entry.get('reason', ''))
                if reason.startswith('pinned model ') or ('agy_effort' in cfg and
                                                         reason.startswith('pinned effort ')):
                    config_reason = '%s: %s' % (cli, reason)
                    break
                if reason.startswith(('unknown Antigravity model ', 'configured Antigravity model')):
                    config_reason = reason
                    break
                if reason == 'excluded by config' and cli in expected:
                    config_reason = '%s: %s' % (cli, reason)
                    break
        if len(matched) != len(allowed_agy):
            summary = 'agy_models requires %d matching seat(s), %d survived' \
                      % (len(allowed_agy), len(matched))
            append_exclusion(excluded, 'agy_models', 'strict: ' + summary)
            cause = 'config' if config_reason else 'availability'
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, cause, config_reason or summary)
        elif config_reason:
            append_exclusion(excluded, 'agy_models',
                             'strict: agy_models conflicts with pin configuration')
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, 'config', config_reason)

    allowed, config_error = codex_models_setting(cfg)
    if config_error:
        append_exclusion(excluded, 'codex_models', 'strict: %s' % config_error)
        strict_class, strict_reason = 'config', config_error
    elif allowed is not None:
        pin_conflict = codex_pin_conflict(cfg, allowed)
        if pin_conflict:
            append_exclusion(excluded, pin_conflict[0], pin_conflict[1])
        required_names = set(codex_seat_names([(slug, None) for slug in allowed]))
        matched = {s.get('substitutes_for') for s in seats
                   if not s['extra'] and s.get('substitutes_for') in required_names}
        matched.update(s['seat'] for s in seats
                       if s['adapter'] == 'codex' and not s['extra']
                       and not s.get('padded') and s['seat'] in required_names
                       and s['model'] in allowed)
        expected = {'codex', 'openai'} | required_names
        config_reason = None
        if pin_conflict:
            config_reason = '%s: %s' % pin_conflict
        elif expected & excluded_names(cfg):
            config_reason = '%s: excluded by config' % sorted(expected & excluded_names(cfg))[0]
        else:
            for entry in excluded:
                cli, reason = entry.get('cli'), str(entry.get('reason', ''))
                if reason.startswith('pinned model ') or ('codex_effort' in cfg and
                                                         reason.startswith('pinned effort ')):
                    config_reason = '%s: %s' % (cli, reason)
                    break
                if reason.startswith(('unknown Codex model ', 'configured Codex model')):
                    config_reason = reason
                    break
                if reason == 'excluded by config' and cli in expected:
                    config_reason = '%s: %s' % (cli, reason)
                    break
        if len(matched) != len(allowed):
            summary = 'codex_models requires %d matching seat(s), %d survived' \
                      % (len(allowed), len(matched))
            append_exclusion(excluded, 'codex_models', 'strict: ' + summary)
            cause = 'config' if config_reason else 'availability'
            reason = config_reason or summary
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, cause, reason)
        elif config_reason:
            append_exclusion(excluded, 'codex_models',
                             'strict: codex_models conflicts with pin configuration')
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, 'config', config_reason)

    allowed_claude, claude_models_error = claude_models_setting(cfg)
    if claude_models_error:
        append_exclusion(excluded, 'claude_models', 'strict: %s' % claude_models_error)
        strict_class, strict_reason = strict_winner(
            strict_class, strict_reason, 'config', claude_models_error)
    elif allowed_claude is not None:
        adapter = anthropic_adapter(cfg)
        pin_conflict = claude_models_pin_conflict(cfg, allowed_claude)
        if pin_conflict:
            append_exclusion(excluded, pin_conflict[0], pin_conflict[1])
        required_names = set(claude_model_seat_names(allowed_claude))
        matched = {s.get('substitutes_for') for s in seats
                   if not s['extra'] and s.get('substitutes_for') in required_names}
        matched.update(s['seat'] for s in seats
                       if s['adapter'] == adapter and not s['extra']
                       and not s.get('padded') and s['seat'] in required_names
                       and s['model'] in allowed_claude and s.get('effort') == CLAUDE_EFFORT)
        expected = {'claude', 'agent', 'anthropic'} | required_names
        if cfg.get('claude_seat') is False:
            config_reason = 'claude_models conflicts with claude_seat: false'
        elif os.environ.get('REVIEW_COUNCIL_CLAUDE_SEAT') == '0':
            config_reason = 'claude_models conflicts with REVIEW_COUNCIL_CLAUDE_SEAT=0'
        elif pin_conflict:
            config_reason = '%s: %s' % pin_conflict
        elif expected & excluded_names(cfg):
            config_reason = '%s: excluded by config' \
                            % sorted(expected & excluded_names(cfg))[0]
        else:
            config_reason = next(
                ('%s: %s' % (entry.get('cli'), entry.get('reason'))
                 for entry in excluded
                 if entry.get('cli') in expected
                 and (entry.get('reason') == 'excluded by config'
                      or str(entry.get('reason', '')).startswith(('pinned model ',
                                                                  'pinned effort ')))),
                None,
            )
        if len(matched) != len(allowed_claude):
            summary = 'claude_models requires %d matching seat(s), %d survived' \
                      % (len(allowed_claude), len(matched))
            append_exclusion(excluded, 'claude_models', 'strict: ' + summary)
            cause = 'config' if config_reason else 'availability'
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, cause, config_reason or summary)
        elif config_reason:
            append_exclusion(excluded, 'claude_models',
                             'strict: claude_models conflicts with configuration')
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, 'config', config_reason)

    raw_claude = cfg.get('claude_seats') if 'claude_seats' in cfg else None
    claude_disabled = (os.environ.get('REVIEW_COUNCIL_CLAUDE_SEAT') == '0'
                       or cfg.get('claude_seat') is False)
    valid_claude = (isinstance(raw_claude, int) and not isinstance(raw_claude, bool)
                    and 0 <= raw_claude <= 4)
    if 'claude_models' not in cfg and 'claude_seats' in cfg and not valid_claude:
        reason = 'invalid claude_seats: expected an integer from 0 to 4'
        append_exclusion(excluded, 'claude_seats', 'strict: %s' % reason)
        strict_class, strict_reason = strict_winner(
            strict_class, strict_reason, 'config', reason)
    valid_positive = ('claude_models' not in cfg and valid_claude and raw_claude > 0)
    high_count = valid_positive and cfg.get('panel_mode') == 'high'
    if high_count and claude_disabled:
        reason = ('claude_seats conflicts with claude_seat: false' if cfg.get('claude_seat') is False
                  else 'claude_seats conflicts with REVIEW_COUNCIL_CLAUDE_SEAT=0')
        append_exclusion(excluded, 'claude_seats', 'strict: ' + reason)
        strict_class, strict_reason = strict_winner(strict_class, strict_reason, 'config', reason)
    if valid_positive and not claude_disabled:
        adapter = anthropic_adapter(cfg)
        pin_conflict = claude_pin_conflict(cfg, raw_claude)
        if pin_conflict:
            append_exclusion(excluded, pin_conflict[0], pin_conflict[1])
        required_names = {
            'opus' if index == 0 else 'opus-%d' % (index + 1)
            for index in range(raw_claude)
        }
        matched = {s.get('substitutes_for') for s in seats
                   if not s['extra'] and s.get('substitutes_for') in required_names}
        matched.update(s['seat'] for s in seats
                       if s['adapter'] == adapter and not s['extra']
                       and not s.get('padded') and s['seat'] in required_names
                       and opus_model(s.get('model'))
                       and (not high_count or s.get('effort') == CLAUDE_EFFORT))
        if len(matched) != raw_claude:
            summary = 'claude_seats requires %d matching seat(s), %d survived' \
                      % (raw_claude, len(matched))
            append_exclusion(excluded, 'claude_seats', 'strict: ' + summary)
            expected = {'claude', 'agent', 'anthropic'} | required_names
            if pin_conflict:
                config_reason = '%s: %s' % pin_conflict
            elif expected & excluded_names(cfg):
                config_reason = '%s: excluded by config' \
                                % sorted(expected & excluded_names(cfg))[0]
            else:
                config_reason = next(
                    ('%s: excluded by config' % entry.get('cli') for entry in excluded
                     if entry.get('reason') == 'excluded by config'
                     and entry.get('cli') in expected),
                    None,
                )
            cause = 'config' if config_reason else 'availability'
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, cause, config_reason or summary)
        elif pin_conflict:
            append_exclusion(excluded, 'claude_seats',
                             'strict: claude_seats conflicts with pin configuration')
            strict_class, strict_reason = strict_winner(
                strict_class, strict_reason, 'config', '%s: %s' % pin_conflict)
    return strict_class, strict_reason


def valid_result_receipt_policy(policy):
    if not isinstance(policy, dict):
        return False
    version = policy.get('version')
    legacy = policy.get('legacy_no_exit_sha256')
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        return False
    if not isinstance(legacy, dict):
        return False
    return all(isinstance(name, str) and isinstance(digest, str)
               and re.fullmatch(r'[0-9a-fA-F]{64}', digest) is not None
               for name, digest in legacy.items())


def result_receipt_policy(roster_path):
    """Preserve a receipt policy or hash missing-receipt legacy results before upgrading it."""
    try:
        with open(roster_path, encoding='utf-8') as f:
            previous = json.load(f)
    except FileNotFoundError:
        if os.path.lexists(roster_path):
            return {'version': 1, 'legacy_no_exit_sha256': {}}
        previous = None
    except Exception:
        return {'version': 1, 'legacy_no_exit_sha256': {}}
    if previous is not None and not isinstance(previous, dict):
        return {'version': 1, 'legacy_no_exit_sha256': {}}
    if isinstance(previous, dict) and 'result_receipts' in previous:
        policy = previous['result_receipts']
        return policy if valid_result_receipt_policy(policy) \
            else {'version': 1, 'legacy_no_exit_sha256': {}}

    legacy = {}
    directory = os.path.dirname(os.path.abspath(roster_path))
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        names = []
    for name in names:
        if not re.match(r'^r[0-9]+[a-z]*-[^/]+\.json$', name, re.IGNORECASE):
            continue
        result_path = os.path.join(directory, name)
        exit_path = os.path.splitext(result_path)[0] + '.exit'
        if os.path.exists(exit_path) or not os.path.isfile(result_path):
            continue
        try:
            with open(result_path, 'rb') as f:
                legacy[name] = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            continue
    return {'version': 1, 'legacy_no_exit_sha256': legacy}


def _seat_family(seat):
    if not isinstance(seat, dict) or seat.get('extra'):
        return None
    adapter = seat.get('adapter')
    model = seat.get('model')
    if adapter == 'agy' and isinstance(model, str):
        match = AGY_MODEL_RE.fullmatch(model)
        if match:
            return match.group(2)
    if adapter == 'codex' and isinstance(model, str):
        suffix = codex_suffix(model)
        if suffix in ('sol', 'luna'):
            return suffix
    if adapter in ('claude', 'agent') and opus_model(model):
        return 'opus'
    if adapter in ('claude', 'agent') and model == 'sonnet':
        return 'sonnet'
    return None


def _fresh_seat_name(base, seats, clones):
    used = {seat.get('seat') for seat in seats} | {seat.get('seat') for seat in clones}
    name, number = base, 2
    while name in used:
        name = '%s-%d' % (base, number)
        number += 1
    return name


def _high_required_names(cfg):
    """Family to every seat name enforce_exact_seats requires for a high panel."""
    names = {}
    allowed, error = codex_models_setting(cfg)
    if allowed and not error:
        for slug, seat_name in zip(allowed, codex_seat_names([(slug, None) for slug in allowed])):
            family = codex_suffix(slug)
            if family in ('sol', 'luna'):
                names.setdefault(family, []).append(seat_name)
    claude, error = claude_models_setting(cfg)
    if claude and not error:
        for model, seat_name in zip(claude, claude_model_seat_names(claude)):
            names.setdefault(model, []).append(seat_name)
    elif claude is None and not error and 'claude_seats' in cfg:
        count, error = claude_seat_count(cfg)
        if count and not error:
            names['opus'] = [seat['seat'] for seat in opus_seats('agent', count)]
    return names


def substitute_high_pairs(kept, excluded, cfg):
    """Sol/Opus and legacy Sonnet/Luna seats cover their missing partner seats.

    Each missing required name gets a core clone with substitutes_for set to
    that name. If both families are down, nothing is invented.
    """
    if cfg.get('panel_mode') != 'high':
        return
    expected = _high_required_names(cfg)
    pairs = (('opus', 'sol'), ('sol', 'opus'), ('sonnet', 'luna'), ('luna', 'sonnet'))
    dropped = excluded_names(cfg)
    present = {}
    for seat in kept:
        family = _seat_family(seat)
        if family in expected and family not in present:
            present[family] = seat
    clones = []
    for family, partner in pairs:
        if partner not in present:
            continue
        for name in expected.get(family, ()):
            if name in dropped or family in dropped:
                continue
            if any(seat.get('seat') == name or seat.get('substitutes_for') == name
                   for seat in kept if not seat.get('extra')):
                continue
            if any(entry.get('cli') in (name, family) and entry.get('reason') == 'excluded by config'
                   for entry in excluded):
                continue
            source = present[partner]
            seat_name = _fresh_seat_name(source['seat'] + '-for-' + family, kept, clones)
            clone = dict(source)
            clone.pop('padded', None)
            clone['extra'] = False
            clone['seat'] = seat_name
            clone['substitutes_for'] = name
            clones.append(clone)
            append_exclusion(excluded, name, 'unavailable; %s substitutes' % seat_name)
    kept.extend(clones)


def pad(seats, excluded, cfg, probe_results):
    """Top the panel up to PANEL non-extra seats with Claude seats. → the number added.

    A machine with only Claude Code installed still gets a panel; it gets a WORSE one, and saying so is
    the whole point of the `degraded` flag. Padded seats are ordinary seats - dealt lenses like any
    other - so three Claude seats read the diff through three different lenses. `claude_seat: false`
    is overridden here rather than honoured into an empty panel: the config asks for one fewer voice,
    not for no review at all, and the override is recorded in `excluded[]`.
    """
    missing = PANEL - len([s for s in seats if not s['extra']])
    if missing <= 0:
        return 0
    if CODEX_HOST or CURSOR_HOST or PI_HOST or AGY_HOST:
        # These hosts have no implicit Anthropic agent. Reuse a surviving transport,
        # after exclusions and probes; independent runs are not independent labs.
        bases = [s for s in seats if not s['extra']]
        if not bases:
            return 0
        used = {s['seat'] for s in seats} | excluded_names(cfg)
        for i in range(missing):
            base = bases[i % len(bases)]
            n = 1
            name = '%s-%d' % (base['seat'], n)
            while name in used:
                n += 1
                name = '%s-%d' % (base['seat'], n)
            used.add(name)
            seats.append(dict(base, seat=name, padded=True))
        return missing
    # Whichever config turned the Claude lab off, padding overrides it - and says so. Silently
    # obeying would leave an empty panel; silently overriding would hide that the config was ignored.
    if cfg.get('claude_seat') is False:
        off = 'claude_seat: false overridden'
    elif os.environ.get('REVIEW_COUNCIL_CLAUDE_SEAT') == '0':
        off = 'REVIEW_COUNCIL_CLAUDE_SEAT=0 overridden'
    elif cfg.get('claude_seats') == 0:
        off = 'claude_seats: 0 overridden'
    elif {'claude', 'agent', 'anthropic'} & excluded_names(cfg):
        off = 'claude excluded by config, overridden'
    else:
        off = None
    if off:
        excluded.append({'cli': 'padding', 'reason': '%s - a panel needs %d seats' % (off, PANEL)})
    # The Agent tool needs no sign-in, so a CLI that is unusable or whose Opus probe just failed
    # never pads the floor, even under an explicit `claude_adapter: cli`.
    adapter = anthropic_adapter(cfg)
    probe = probe_results.get(('claude', 'opus', CLAUDE_EFFORT))
    if adapter == 'claude' and (build_claude_cli_reason() is not None
                                or probe is not None and probe[0] is not None):
        adapter = 'agent'
    used = {s['seat'] for s in seats}
    n = 0
    for _ in range(missing):
        n += 1
        name = 'claude-%d' % n
        while name in used:
            n += 1
            name = 'claude-%d' % n
        used.add(name)
        seat = make_seat(name, adapter, 'opus', CLAUDE_EFFORT)
        seat['padded'] = True
        seats.append(seat)
    return missing


def degradation(seats, padded):
    """→ (labs, degraded, sentence). Degraded = padded at all, or only one lab left to disagree."""
    labs = []
    for s in seats:
        if not s['extra'] and s['lab'] not in labs:
            labs.append(s['lab'])
    substitutions = [s for s in seats if not s['extra'] and s.get('substitutes_for')]
    if substitutions:
        detail = ', '.join('%s -> %s' % (s['substitutes_for'], s['seat'])
                           for s in substitutions)
        return labs, True, 'quota fallback: %s; reduced provider diversity' % detail
    if padded <= 0 and len(labs) > 1:
        return labs, False, None
    if CODEX_HOST or PI_HOST or AGY_HOST:
        if not labs:
            return labs, True, 'no usable reviewer CLI - sign in to a supported provider'
        detail = ('%d repeat CLI seats; ' % padded) if padded else ''
        return labs, True, 'available labs: %s - %sreduced panel diversity' % (', '.join(labs), detail)
    if labs == ['anthropic']:
        n = len([s for s in seats if not s['extra']])
        return labs, True, ('only Claude is available - %d Claude seats, no cross-lab decorrelation' % n)
    if padded:
        return labs, True, ('only %s available - padded with %d Claude %s'
                            % (', '.join(labs), padded, 'seat' if padded == 1 else 'seats'))
    return labs, True, 'only %s available - no cross-lab decorrelation' % ', '.join(labs)


# ---------------------------------------------------------------- assembly

def build(do_probe, quota_failed_seats=(), *, review_mode='code'):
    _RESOLVED.clear()
    cfg, cfg_error = load_config()
    return _build_from_config(cfg, cfg_error, do_probe, quota_failed_seats, review_mode=review_mode)


def _build_from_config(cfg, cfg_error, do_probe, quota_failed_seats=(), *, review_mode='code'):
    resolution_class = 'config'
    if not cfg_error and review_mode == 'documents' and cfg.get('cursor_sdk_models'):
        _, error, cause = resolve_cursor_sdk_config(cfg, [])
        cfg_error = (error if cause == 'config' else 'cursor-sdk document mode is unsupported')
    if not cfg_error and 'cursor_sdk_models' in cfg:
        cfg, cfg_error, resolution_class = prepare_cursor_sdk_config(cfg)
        if (cfg_error and resolution_class == 'availability'
                and cfg.get('panel_fallback') == 'luna' and cfg.get('panel_family') == 'grok'):
            import panel_request
            cfg = panel_request.luna_config(cfg, fallback=True)
            cfg_error = None
            resolution_class = 'config'
    if not cfg_error and 'agy_effort' in cfg and 'agy_models' not in cfg:
        _, cfg_error = agy_effort_setting(cfg)
        if cfg_error:
            resolution_class = 'config'
    if not cfg_error and 'agy_models' in cfg:
        _RESOLVED['agy_catalog'] = agy_catalog() if AGY_HOST else ([], None)
        cfg, cfg_error, resolution_class = resolve_agy_config(cfg, _RESOLVED['agy_catalog'])
        if (cfg_error and resolution_class == 'availability'
                and cfg.get('panel_fallback') == 'luna' and cfg.get('panel_family') == 'helium'):
            import panel_request
            cfg = panel_request.luna_config(cfg, fallback=True, fallback_from='agy')
            cfg_error = None
            resolution_class = 'config'
    if not cfg_error and codex_config_needs_resolution(cfg):
        _RESOLVED['codex_catalog'] = load_codex_catalog()
        cfg, cfg_error, resolution_class = _resolve_codex_config(cfg, _RESOLVED['codex_catalog'])
    if cfg_error:
        roster = {
            'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'seats': [],
            'labs': [],
            'padded': 0,
            'degraded': True,
            'degradation': ('configuration is unreadable - reviewer selection refused'
                            if cfg_error == 'config unreadable' else 'reviewer model selection refused'),
            'strict_class': resolution_class,
            'strict_reason': cfg_error,
            'excluded': [{'cli': 'config', 'reason': cfg_error}],
        }
        return roster, {}, resolution_class
    excluded = []
    if cfg.get('panel_grok_fallback'):
        excluded.append({'cli': 'grok', 'reason': 'cursor-sdk unavailable; normal panel fell back to luna'})
    if cfg.get('panel_agy_fallback'):
        excluded.append({'cli': 'agy', 'reason': 'agy unavailable; normal panel fell back to luna'})
    dropped = excluded_names(cfg)
    seats, adapter_of = [], {}

    for adapter in provider_order(cfg):
        name = NAMES[adapter]
        if {name, adapter, LABS[adapter]} & dropped:
            excluded.append({'cli': name, 'reason': 'excluded by config'})
            continue
        found, reason = DETECT[adapter](cfg)
        if reason:
            excluded.append({'cli': name, 'reason': reason})
        seats.extend(found)

    # Extras are built BEFORE exclusion and pins so config can address them by seat name
    # (`exclude: ["codex-review"]`, `pin: {"codex-review": ...}`), then follow their base lab through the probe.
    if cfg.get('extras') is not False:
        for adapter, name, mode, round_ in EXTRAS:
            base = next((s for s in seats if s['adapter'] == adapter and not s['extra']), None)
            if adapter == 'codex':
                base = next((s for s in seats if s['adapter'] == adapter and not s['extra']
                             and codex_suffix(s['model']) == 'sol'), base)
            if base:
                seats.append(make_seat(name, adapter, base['model'], base['effort'], mode, round_))

    for s in seats:
        adapter_of[s['seat']] = s['adapter']

    kept = []
    for s in seats:
        if s['seat'].lower() in dropped:
            excluded.append({'cli': s['seat'], 'reason': 'excluded by config'})
        else:
            kept.append(s)

    apply_pins(cfg, kept)
    kept = enforce_codex_models(cfg, kept, excluded)
    kept = enforce_agy_models(cfg, kept, excluded)
    kept = enforce_claude_models(cfg, kept, excluded)
    preferred_labs = {s['seat']: s['lab'] for s in kept if not s['extra']}

    fallback_enabled, _ = quota_fallback_setting(cfg)
    handoff_error = quota_handoff_error(
        quota_failed_seats, do_probe, fallback_enabled, kept)
    if handoff_error:
        append_exclusion(excluded, 'quota_fallback', 'strict: ' + handoff_error)
    static_class = None
    probe_results = {}
    if do_probe:
        static_excluded = [dict(entry) for entry in excluded]
        static_class, _ = enforce_exact_seats(cfg, kept, static_excluded)
    if handoff_error:
        static_class = 'config'
    if do_probe and static_class != 'config':
        survivors = []
        targets = {}
        for s in kept:
            key = (s['adapter'], s['model'], s.get('effort'))
            if s['adapter'] in PROBE_CMD or s['adapter'] == 'cursor-sdk':
                targets.setdefault(key, s)
        with ThreadPoolExecutor(max_workers=min(4, len(targets) or 1)) as pool:
            pending = {key: pool.submit(probe_seat, seat) for key, seat in targets.items()}
            try:
                probe_results = {key: pending[key].result() for key in targets}
            except BaseException:
                cancel_active_process_groups()
                for future in pending.values():
                    future.cancel()
                raise
        used = {s['seat'] for s in kept}
        counters = {}
        policy_failures = []
        forced_quota = set(quota_failed_seats)
        for s in kept:
            key = (s['adapter'], s['model'], s.get('effort'))
            result = (('probe failed', 'quota', 'quota exhausted')
                      if s['seat'] in forced_quota else probe_results.get(key))
            if result is None or result[0] is None:
                survivors.append(s)
                continue
            reason, failure_class, cause = result
            eligible = fallback_enabled and not s['extra'] and s['lab'] in ('openai', 'anthropic')
            if eligible and failure_class == 'quota':
                target = fallback_target(s, kept, probe_results, forced_quota)
                if target is not None:
                    substitute = fallback_seat(target, s, used, counters)
                    survivors.append(substitute)
                    adapter_of[substitute['seat']] = substitute['adapter']
                    excluded.append({
                        'cli': s['seat'],
                        'reason': 'probe %s; substituted by %s' % (cause, substitute['seat']),
                    })
                    continue
                reason = 'probe %s; fallback target unavailable' % cause
                policy_failures.append('%s has no usable fallback target' % s['seat'])
            elif eligible:
                policy_failures.append('%s failed outside the quota fallback policy' % s['seat'])
            excluded.append({'cli': s['seat'], 'reason': reason})
        kept = survivors
        if (cfg.get('panel_fallback') == 'luna' and cfg.get('panel_family') == 'helium'
                and not any(s['adapter'] == 'agy' for s in kept)):
            import panel_request
            fallback_cfg = panel_request.luna_config(cfg, fallback=True, fallback_from='agy')
            return _build_from_config(fallback_cfg, None, do_probe, quota_failed_seats,
                                      review_mode=review_mode)
    else:
        policy_failures = []
    # an extra rides on its lab: no surviving base seat → no extra
    kept = [s for s in kept if not s['extra'] or any(
        b['adapter'] == s['adapter'] and b['model'] == s['model'] and not b['extra']
        for b in kept)]
    substitute_high_pairs(kept, excluded, cfg)

    policy_class = None
    policy_reason = None
    if policy_failures:
        policy_class = 'availability'
        policy_reason = '; '.join(policy_failures)
        append_exclusion(excluded, 'quota_fallback', 'strict: ' + policy_reason)
    exact_class, exact_reason = enforce_exact_seats(cfg, kept, excluded)
    exact_class, exact_reason = strict_winner(
        'config' if handoff_error else None, handoff_error,
        exact_class, exact_reason)
    exact_class, exact_reason = strict_winner(
        policy_class, policy_reason, exact_class, exact_reason)

    # Padding comes LAST - after config, after exclusions, after the probe - so it replaces the seats
    # those steps actually removed rather than a count taken before they ran.
    pad(kept, excluded, cfg, probe_results)
    # A silent fallback would hide partial, unenforced evidence and plan coverage.
    if (not (CODEX_HOST or CURSOR_HOST or PI_HOST or AGY_HOST) and _RESOLVED.get('cli') and claude_adapter_setting(cfg)[0] == 'auto'
            and any(s['adapter'] == 'agent' for s in kept)):
        excluded.append({'cli': 'claude_adapter',
                         'reason': 'auto -> agent (claude CLI %s): evidence and plan panels have partial, unenforced coverage'
                                   % _RESOLVED['cli']})
    padded = len([s for s in kept if not s['extra'] and s.get('padded')])
    labs, degraded, sentence = degradation(kept, padded)

    # Strict mode counts the labs that were actually DETECTED. Padded Claude seats are not a second
    # opinion, so they must not satisfy a floor whose whole purpose is to demand one - with
    # `claude_seat: false` and one real lab, counting them would let `min_labs: 2` pass on one lab.
    # `floor > 1` keeps the default of 1 unable to refuse anything: a bare machine with the Claude seat
    # turned off has ZERO real labs and still gets a padded panel, which is the point of this task.
    floor, floor_error = min_labs_setting(cfg)
    real = [l for l in labs
            if any(s['lab'] == l and not s['extra'] and not s.get('padded') for s in kept)]
    quota_labs = {preferred_labs.get(s.get('substitutes_for')) for s in kept
                  if not s['extra'] and s.get('substitutes_for')}
    quota_labs.discard(None)
    quota_floor_met = (not floor_error and fallback_enabled and quota_labs
                       and len(set(real) | quota_labs) >= floor)
    labs_strict = (not floor_error and (floor > 1 or CODEX_HOST or CURSOR_HOST or PI_HOST or AGY_HOST)
                   and len(real) < floor and not quota_floor_met)
    if labs_strict:
        append_exclusion(excluded, 'min_labs',
                         'strict: %d lab(s) available, min_labs=%d' % (len(real), floor))
    elif not floor_error and len(real) < floor and quota_floor_met:
        append_exclusion(excluded, 'quota_fallback',
                         'min_labs=%d temporarily waived for quota substitution' % floor)
    labs_reason = (None if floor_error else
                   '%d lab(s) available, min_labs=%d' % (len(real), floor))
    strict_class = ('config' if exact_class == 'config' else
                    'availability' if exact_class or labs_strict else None)
    strict_reason = exact_reason if exact_class else (labs_reason if labs_strict else None)

    roster = {'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
              'seats': kept, 'labs': labs, 'padded': padded, 'degraded': degraded}
    if 'cursor_sdk_catalog' in _RESOLVED:
        roster['cursor_sdk_catalog'] = _RESOLVED['cursor_sdk_catalog']
    if degraded:
        roster['degradation'] = sentence
    if plan_seats_setting(cfg)[0] == 'all':
        roster['plan_seats'] = 'all'
    if strict_class:
        roster['strict_class'] = strict_class
        roster['strict_reason'] = strict_reason
    roster['excluded'] = excluded
    return roster, adapter_of, strict_class


def brief_line(roster, adapter_of):
    by_cli = {}
    for e in roster['excluded']:
        by_cli.setdefault(e['cli'], e['reason'])
    parts = []
    order = ORDER
    if any(row.get('adapter') == 'agy' for row in roster['seats']) \
            or any(row.get('cli') == 'agy' for row in roster['excluded']):
        order = ('agy',) + order
    if any(row.get('adapter') == 'cursor-sdk' for row in roster['seats']) \
            or any('cursor-sdk' in row.get('reason', '') for row in roster['excluded']):
        order = order + ('cursor-sdk',)
    for adapter in order:
        name = NAMES[adapter]
        # padded seats are not something this lab was detected offering - they belong to the DEGRADED clause
        seated = [s for s in roster['seats']
                  if NAMES[s['adapter']] == name and not s['extra'] and not s.get('padded')]
        if seated:
            models = ', '.join(s['model'] + ('@' + s['effort'] if s['effort'] else '') for s in seated)
            parts.append('%s ✓ (%s)' % (name, models))
        else:
            reason = by_cli.get(name) or next(
                (e['reason'] for e in roster['excluded']
                 if NAMES.get(adapter_of.get(e['cli'])) == name),
                'unavailable')
            # `claude ✗ disabled` beside `DEGRADED: only Claude is available` reads as a contradiction:
            # the detected seat IS off and padded seats of that lab are in the panel. Name them here.
            n = len([s for s in roster['seats']
                     if NAMES[s['adapter']] == name and not s['extra'] and s.get('padded')])
            if n:
                reason += ' (%d padded seat%s)' % (n, '' if n == 1 else 's')
            parts.append('%s ✗ %s' % (name, reason))
    if any(e.get('reason') == 'config unreadable' for e in roster['excluded']):
        parts.append('config unreadable (reviewer selection refused)')
    line = 'review-council seats: ' + ' · '.join(parts)
    if roster.get('degraded'):
        line += ' · DEGRADED: ' + (roster.get('degradation') or 'the panel is short of voices')
    if roster.get('strict_class'):
        line += ' · STRICT %s: %s' % (roster['strict_class'], roster.get('strict_reason'))
    return line


def usage(message):
    sys.stderr.write(
        'roster: %s\nusage: roster.sh [--json|--brief] [--probe] '
        '[--quota-failed-seat <seat>] [--write <file>] [--review-mode code|documents]\n' % message)
    return 1


def main(argv):
    if len(argv) == 2 and argv[0] == '--claude-cli':
        try:
            path, version = claude_launch_cli(argv[1])
        except (AttributeError, OSError, ValueError) as error:
            sys.stderr.write('%s\n' % error)
            return 1
        sys.stdout.write('%s\n%s\n' % (path, version))
        return 0
    if len(argv) == 3 and argv[0] == '--classify-log':
        try:
            with open(argv[2], encoding='utf-8', errors='replace') as stream:
                content = stream.read()
        except OSError:
            content = ''
        failure_class, _ = classify_provider_failure(argv[1], summary_log=content)
        sys.stdout.write(failure_class + '\n')
        return 0
    fmt, do_probe, write = 'json', False, None
    review_mode = 'code'
    quota_failed_seats = []
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == '--json':
            fmt = 'json'
        elif a == '--brief':
            fmt = 'brief'
        elif a == '--probe':
            do_probe = True
        elif a == '--review-mode':
            if not args or args[0] not in ('code', 'documents'):
                return usage('--review-mode needs code or documents')
            review_mode = args.pop(0)
        elif a == '--quota-failed-seat':
            if not args:
                return usage('--quota-failed-seat needs a seat')
            quota_failed_seats.append(args.pop(0))
        elif a == '--write':
            if not args:
                return usage('--write needs a file')
            write = args.pop(0)
        else:
            return usage('unknown argument %s' % a)

    if quota_failed_seats and not do_probe:
        return usage('--quota-failed-seat requires --probe')
    session_write = None
    if write:
        write_path = Path(write)
        resolved_write = write_path.resolve()
        if write_path.name == 'roster.json':
            session_write = write_path
        elif resolved_write.name == 'roster.json':
            session_write = resolved_write
        if session_write is not None:
            try:
                assert_unsealed(session_write.parent)
            except SessionInputsError as exc:
                sys.stderr.write('roster: cannot write %s: %s\n' % (write, exc))
                return 1
    if review_mode == 'code':
        roster, adapter_of, strict_class = build(do_probe, quota_failed_seats)
    else:
        roster, adapter_of, strict_class = build(do_probe, quota_failed_seats, review_mode=review_mode)
    if write:
        roster['result_receipts'] = result_receipt_policy(write)
        if any(row.get('adapter') == 'claude' for row in roster['seats']):
            path, version, _ = claude_cli_identity()
            if path is not None:
                roster['claude_cli'] = {'path': path, 'version': version}
    text = json.dumps(roster, indent=2, ensure_ascii=False) + '\n'
    if write:
        try:
            if session_write is not None:
                install_inputs(session_write.parent, {'roster.json': text.encode('utf-8')},
                               complete=False)
            else:
                tmp = write + '.new'
                with open(tmp, 'w', encoding='utf-8') as f:
                    f.write(text)
                os.replace(tmp, write)
        except (OSError, SessionInputsError) as exc:
            sys.stderr.write('roster: cannot write %s: %s\n' % (write, exc))
            return 1
    sys.stdout.write(text if fmt == 'json' else brief_line(roster, adapter_of) + '\n')
    if strict_class == 'config':
        return 6
    return 5 if strict_class == 'availability' else 0


if __name__ == '__main__':
    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, cancellation_signal)
    try:                                  # a C-locale shell must not break the ✓/✗/· line
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        cancel_active_process_groups()
        sys.exit(130)
