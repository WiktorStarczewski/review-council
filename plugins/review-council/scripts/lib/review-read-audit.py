#!/usr/bin/env python3
"""Enforce bounded reviewer reads as a hook or audit an adapter NDJSON stream."""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import signal
import stat
import sys
import tempfile
import time

LIB_DIR = Path(__file__).resolve().parent
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))
from review_limits import (AGY_SOURCE_READ_LINES, CODEX_READ_LINES, CODEX_SOURCE_READ_LINES,
                           READ_LINES, repository_expansion_call_limit_for_seat)
SEARCH_RESULTS = 80
SEARCH_RESULT_SENTINEL = SEARCH_RESULTS + 1
OUTPUT_BYTES = 32 * 1024
PATCH_TURN_OUTPUT_BYTES = 60 * 1024
# Pacing codes count byte-proved reads after the fact and never withdraw credit from them.
PACING_CODES = {
    'patch-chunk-batch-too-large', 'required-source-segment-batch-too-large',
    'evidence-proof-batch-too-large', 'source-packet-batch-too-large',
}
ADVISORY_CODES = PACING_CODES | {
    'discovery-output-too-large', 'duplicate-patch-chunk', 'duplicate-required-source-segment',
    'evidence-read-order',
    'missing-evidence-index', 'repository-expansion-call-limit',
    'redundant-assigned-patch-read', 'source-output-mismatch', 'unbounded-shell-output',
    'unsupported-source-range',
    'tool-output-too-large', 'tool-turn-output-too-large', 'unbounded-read', 'unbounded-search',
    'unsupported-source-batch', 'source-batch-lines-too-large', 'overlapping-source-batch',
    'source-batch-output-mismatch',
}
# A finding may cite a range that only the still-unread evidence covers, so its code is a gap too.
READABLE_GAP_CODES = {
    'missing-evidence-index', 'missing-source-packet', 'missing-assigned-patch-chunk',
    'missing-assigned-patch-range', 'missing-required-source-segment',
    'missing-required-source-read', 'missing-required-source-range', 'no-recognized-review-tools',
    'unsubstantiated-finding-range',
}
STOP_GATE_BLOCKS = 3
STOP_GATE_LISTED = 12
# The stop gate answers within this share of its hook timeout, before the CLI gives up on it.
STOP_GATE_BUDGET_SHARE = 0.9
READ_GATE_VERSION = 2
EVIDENCE_CACHE_VERSION = 1
GIT_OBJECT_COMMANDS = {'cat-file', 'diff', 'ls-tree', 'rev-parse'}
GIT_OBJECT_NAME = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})(?:\^\{tree\})?')
PROOF_KINDS = ('chunk', 'segment', 'index')
# claude 2.1.121 reports a PreToolUse exit-2 block only as this result; 2.1.328 adds tool_result_meta.
LEGACY_HOOK_DENIAL = re.compile(
    r'PreToolUse:[A-Za-z]+ hook error: \[[^\]\r\n]*/review-read-audit\.py hook [^\]\r\n]*\]: '
    r'review read blocked: [a-z0-9-]+(?:; [^\r\n]*)?\n?')
CLAUDE_EMPTY_READ = '<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>'
READ_TOOLS = {'read', 'read_file'}
SEARCH_TOOLS = {'grep', 'search_file_content', 'search_files', 'code_search'}
SHELL_TOOLS = {'bash', 'shell', 'run_shell_command', 'run_terminal_command', 'command_execution', 'run_command'}
AGY_SANDBOX_NOTICE = (
    r'There were sandbox errors that may or may not be related to the failure\. '
    r'If you think the failure is because of running in the sandbox, you can run the '
    r'command again with `BypassSandbox` set to true to request explicit user permission\.\n\n'
)
AGY_COMMAND_OUTPUT = re.compile(
    r'^(?:Created At: [^\n]*\n)?(?:Completed At: [^\n]*\n)?'
    r'Command exited with code (-?[0-9]+)\.\n\n'
    r'(' + AGY_SANDBOX_NOTICE + r')?'
    r'(?:Command output:\n([\s\S]*)|No output from the command\.?)\Z')
DISCOVERY_TOOLS = {'glob', 'list_directory'}
RECOGNIZED_TOOLS = READ_TOOLS | SEARCH_TOOLS | SHELL_TOOLS | DISCOVERY_TOOLS
TERMINAL_TOOLS = {'structuredoutput'}
SOURCE_PACKET_NAME = re.compile(r'^r[0-9A-Za-z._-]+-source-context-[1-9][0-9]*\.json$')
SOURCE_SEGMENT_NAME = re.compile(
    r'^r[0-9A-Za-z._-]+-[0-9A-Za-z._-]+-source-segment-[0-9]{3}-[0-9]{3}\.txt$')
PATCH_CHUNK_NAME = re.compile(r'^r[0-9A-Za-z._-]+-patch-p[0-9]{2}-[0-9]{3}\.txt$')
FULL_ARTIFACT = re.compile(r'^r[0-9A-Za-z._-]+(?:-[0-9A-Za-z._-]+)?\.prompt\.md$|^r[0-9A-Za-z._-]+-(?:evidence|instructions|plan)\.md$')
SESSION_ARTIFACT = re.compile(r'^r[0-9A-Za-z._-]+(?:-[0-9A-Za-z._-]+)?(?:\.prompt\.md|\.patch)$|^r[0-9A-Za-z._-]+-(?:evidence|instructions|plan)\.(?:md|json)$')
EVIDENCE_MANIFEST_PREFIX = 'Evidence manifest SHA-256:'
EVIDENCE_MANIFEST_DECLARATION = re.compile(
    r'Evidence manifest SHA-256: ([0-9a-f]{64})')
PROMPT_ARTIFACT_PREFIXES = (
    'Canonical assigned patch:', 'Assigned patch chunk ', 'Evidence navigation index:',
    'Source context packet:', 'Required source segment ', 'Exact frozen assigned patch:',
    'Read the entire assigned patch in bounded windows',
)
SEARCH_COMMANDS = {'rg', 'ripgrep', 'ag', 'grep', 'egrep', 'fgrep'}
DISCOVERY_COMMANDS = {'find', 'ls', 'tree', 'fd'}
CONTENT_COMMANDS = {
    'cat', 'less', 'more', 'awk', 'nl', 'sort', 'uniq', 'cut', 'jq', 'yq',
    'bat', 'strings', 'xxd', 'od', 'diff', 'head', 'tail', 'sed',
}
UNSUPPORTED_FILE_COMMANDS = {'column', 'paste', 'comm'}
PINNED_OBJECT = re.compile(r'([0-9a-f]{40}|[0-9a-f]{64}):(.+)')
# macOS /usr/bin/git is an xcrun shim; inside the codex sandbox it prints these on stderr before
# git runs, and codex merges stderr into the command output.
XCRUN_DIAGNOSTIC = re.compile(
    r'(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ xcodebuild\[\d+:\d+\] |git: (?:warning|error): )[^\n]*\n')
METADATA_COMMANDS = {
    ':', '[', 'basename', 'cd', 'date', 'df', 'dirname', 'du', 'echo', 'env', 'false',
    'file', 'git', 'md5', 'printf', 'pwd', 'read', 'readlink', 'realpath', 'shasum',
    'shasum256', 'sleep', 'stat', 'test', 'tr', 'true', 'type', 'wc', 'which',
}
SOURCE_COMMANDS = SEARCH_COMMANDS | DISCOVERY_COMMANDS | CONTENT_COMMANDS


def load_readonly_policy():
    path = Path(__file__).with_name('readonly-bash-guard.py')
    spec = importlib.util.spec_from_file_location('review_council_readonly_bash_guard', path)
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot load read-only shell policy')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


READONLY_POLICY = load_readonly_policy()
if READONLY_POLICY.READ_CMDS != (SOURCE_COMMANDS | UNSUPPORTED_FILE_COMMANDS | METADATA_COMMANDS):
    raise RuntimeError('read-only shell command classification is incomplete')
_EVIDENCE_MODULE = None
_EVIDENCE_READS = []
_EVIDENCE_HOOK = []


def _load_evidence_module():
    global _EVIDENCE_MODULE
    if _EVIDENCE_MODULE is None:
        script = Path(__file__).resolve().parent.parent / 'rev-evidence.py'
        spec = importlib.util.spec_from_file_location('review_council_audit_evidence', script)
        if spec is None or spec.loader is None:
            raise ValueError('evidence validator unavailable')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _EVIDENCE_MODULE = module
    return _EVIDENCE_MODULE


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def resolved(path, cwd):
    value = os.path.expandvars(os.path.expanduser(str(path)))
    if re.search(r'\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^}]*\})', value):
        raise ValueError('unresolved path variable')
    item = Path(value)
    if any(len(os.fsencode(part)) > 255 for part in item.parts):
        raise OSError('path component exceeds portable filesystem limit')
    return (item if item.is_absolute() else Path(cwd) / item).resolve(strict=False)


def inside(path, roots):
    return any(path == root or root in path.parents for root in roots)


def full_artifact(path, session):
    return session is not None \
        and bool(FULL_ARTIFACT.fullmatch(path.name) or SOURCE_PACKET_NAME.fullmatch(path.name)) \
        and path.parent == session


def complete_read_artifact(path, session):
    return full_artifact(path, session) or (
        session is not None
        and bool(PATCH_CHUNK_NAME.fullmatch(path.name) or SOURCE_SEGMENT_NAME.fullmatch(path.name))
        and path.parent == session)


def session_artifact(path, session):
    return session is not None \
        and bool(SESSION_ARTIFACT.fullmatch(path.name) or SOURCE_PACKET_NAME.fullmatch(path.name)
                 or PATCH_CHUNK_NAME.fullmatch(path.name) or SOURCE_SEGMENT_NAME.fullmatch(path.name)) \
        and path.parent == session


def prompt_permissions(prompt, root, session, *, text=None):
    """Return exact prompt-authorized paths and paths that may be read in full."""
    prompt = Path(prompt).resolve() if text is None else Path(prompt)
    authorized = {prompt}
    complete = {prompt}
    try:
        lines = (prompt.read_text() if text is None else text).splitlines()
    except OSError:
        return authorized, complete
    try:
        scope_start = lines.index('## Scope') + 1
    except ValueError:
        scope_start = 0
        scope_end = len(lines)
    else:
        scope_end = next((index for index in range(scope_start, len(lines))
                          if lines[index].startswith('## ')), len(lines))
    documents = False
    for line in lines[scope_start:scope_end]:
        if line == 'Documents to review (read them in full):':
            documents = True
            continue
        if documents:
            if line.startswith('- '):
                try:
                    path = resolved(line[2:], root)
                except (OSError, ValueError):
                    continue
                authorized.add(path)
                complete.add(path)
                continue
            if line:
                documents = False
        if not line.startswith(PROMPT_ARTIFACT_PREFIXES):
            continue
        matches = re.findall(
            r'(?<![0-9A-Za-z.])(/.*?)(?= SHA-256| bytes(?: |$)| raw bytes| in full(?: |$)|; continue|$)',
            line)
        if not matches:
            continue
        try:
            path = resolved(matches[-1], root)
        except (OSError, ValueError):
            continue
        if path.parent != session:
            continue
        authorized.add(path)
        if (FULL_ARTIFACT.fullmatch(path.name) or SOURCE_PACKET_NAME.fullmatch(path.name)
                or PATCH_CHUNK_NAME.fullmatch(path.name) or SOURCE_SEGMENT_NAME.fullmatch(path.name)):
            complete.add(path)
    return authorized, complete


def validate_prompt_artifact_set(manifest, seat, prompt, root, session, *, text=None):
    """Reject schema-4 plan prompts that authorize the wrong session artifacts."""
    if not isinstance(manifest, dict):
        return
    if manifest.get('schema_version') != 4 or manifest.get('phase') != 'plan':
        return
    session = Path(session).resolve()
    prompt = Path(prompt).resolve() if text is None else Path(prompt)
    if Path(manifest.get('session', '')).resolve() != session:
        raise ValueError('prompt session does not match the evidence manifest')
    try:
        names = (manifest['assignments'][seat]['required_artifacts']
                 + manifest['plan']['common_artifacts'])
    except (KeyError, TypeError) as error:
        raise ValueError('prompt artifact contract is missing') from error
    if (not all(isinstance(name, str) and name and Path(name).name == name for name in names)
            or len(names) != len(set(names))):
        raise ValueError('prompt artifact contract is invalid')
    expected = {session / name for name in names}
    authorized, _ = prompt_permissions(prompt, root, session, text=text)
    actual = {path for path in authorized if path != prompt and path.parent == session}
    if actual != expected:
        missing = sorted(path.name for path in expected - actual)
        surplus = sorted(path.name for path in actual - expected)
        detail = []
        if missing:
            detail.append('missing ' + ','.join(missing))
        if surplus:
            detail.append('surplus ' + ','.join(surplus))
        raise ValueError('prompt artifact authorization mismatch: ' + '; '.join(detail))


def evidence_manifest_declaration(prompt_lines):
    declarations = [line for line in prompt_lines if line.startswith(EVIDENCE_MANIFEST_PREFIX)]
    if not declarations:
        return False, None
    if len(declarations) != 1:
        return True, None
    match = EVIDENCE_MANIFEST_DECLARATION.fullmatch(declarations[0])
    return True, match.group(1) if match is not None else None


def validate_prompt(args):
    """Validate the manifest once, then bind each --seat to the --prompt at the same position."""
    root = Path(args.root).resolve()
    session = Path(args.session).resolve()
    manifest_path = Path(args.manifest).resolve()
    if len(args.seat) != len(args.prompt) or len(set(args.seat)) != len(args.seat):
        raise ValueError('prompts need one distinct seat each')
    prompts = [Path(prompt).resolve() for prompt in args.prompt]
    for prompt in prompts:
        try:
            metadata = prompt.lstat()
        except OSError as error:
            raise ValueError('prompt is unavailable') from error
        if prompt.is_symlink() or not prompt.is_file() or metadata.st_nlink != 1:
            raise ValueError('prompt must be one regular file')
    manifest, manifest_hash = _load_evidence_module().validated_manifest(
        manifest_path, replay_plan_searches=False)
    if Path(manifest['session']).resolve() != session:
        raise ValueError('prompt session does not match the evidence manifest')
    for seat, prompt in zip(args.seat, prompts):
        try:
            validate_seat_prompt(manifest, manifest_hash, seat, prompt, root, session)
        except ValueError as error:
            raise ValueError(seat + ': ' + str(error)) from error
    for prompt in prompts:
        print(prompt)
    return 0


def validate_seat_prompt(manifest, manifest_hash, seat, prompt, root, session, *, text=None):
    if seat not in manifest['assignments']:
        raise ValueError('prompt seat is absent from evidence manifest')
    text = prompt.read_text() if text is None else text
    lines = text.splitlines()
    if lines.count('## Scope') != 1:
        raise ValueError('prompt must contain exactly one scope heading')
    evidence_scoped, declared_hash = evidence_manifest_declaration(lines)
    if not evidence_scoped or declared_hash != manifest_hash:
        raise ValueError('prompt does not bind the evidence manifest exactly once')
    validate_assignment_prompt_binding(manifest, seat, lines)
    validate_plan_prompt_binding(manifest, seat, prompt, _load_evidence_module(), text=text)
    validate_prompt_artifact_set(manifest, seat, prompt, root, session, text=text)


def session_path_allowed(path, session, authorized, dependency=None):
    if session is None or authorized is None or not (path == session or session in path.parents):
        return True
    if path in authorized:
        return True
    return dependency is not None and (path == dependency or dependency in path.parents)


def complete_path_allowed(path, session, complete):
    return path in complete if complete is not None else complete_read_artifact(path, session)


def allowed_roots(root, session=None, deps=None):
    roots = [Path(root).resolve()]
    if session:
        roots.append(Path(session).resolve())
    if deps:
        dependency_dir = Path(deps).resolve()
        roots.append(dependency_dir)
        if dependency_dir.is_dir():
            for child in dependency_dir.iterdir():
                try:
                    roots.append(child.resolve(strict=True))
                except OSError:
                    continue
    return roots


def violation(code, tool):
    return {'code': code, 'tool': tool}


def tool_path(data):
    for key in ('file_path', 'path', 'target_file', 'absolute_path', 'glob'):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def positive_bound(data, keys, maximum):
    for key in keys:
        if key in data:
            value = data[key]
            if isinstance(value, bool):
                return False
            try:
                value = int(value)
            except (TypeError, ValueError):
                return False
            return 1 <= value <= maximum
    return False


def explicit_offset(data):
    for key in ('offset', 'start_line', 'line_start'):
        if key in data:
            value = data[key]
            if isinstance(value, bool):
                return False
            try:
                return int(value) >= 1
            except (TypeError, ValueError):
                return False
    return False


def split_shell(text):
    parts = []
    current = []
    quote = None
    escaped = False
    i = 0
    while i < len(text):
        char = text[i]
        if escaped:
            current.append(char)
            escaped = False
            i += 1
            continue
        if char == '\\' and quote != "'":
            current.append(char)
            escaped = True
            i += 1
            continue
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            i += 1
            continue
        pair = text[i:i + 2]
        if pair in ('&&', '||'):
            parts.append((''.join(current).strip(), pair))
            current = []
            i += 2
            continue
        if char in ('|', ';', '\n'):
            parts.append((''.join(current).strip(), char))
            current = []
            i += 1
            continue
        current.append(char)
        i += 1
    if quote:
        raise ValueError('unbalanced shell quote')
    parts.append((''.join(current).strip(), ''))
    return [(part, separator) for part, separator in parts if part]


def strip_shell_comments(text):
    """Drop what the shell never executes: an unquoted `#` that starts a word, to end of line.

    Reviewers annotate calls with a comment line, and a quote or `<` inside that comment
    must not decide how the executed command is judged."""
    kept = []
    quote = None
    escaped = False
    i = 0
    while i < len(text):
        char = text[i]
        if escaped:
            escaped = False
        elif char == '\\' and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == '#' and (i == 0 or text[i - 1] in ' \t\n;&|()'):
            while i < len(text) and text[i] != '\n':
                i += 1
            continue
        kept.append(char)
        i += 1
    return ''.join(kept)


def unwrap_shell(command):
    try:
        words = shlex.split(command)
    except ValueError:
        return strip_shell_comments(command)
    if len(words) == 3 and Path(words[0]).name in ('bash', 'sh', 'zsh', 'dash', 'ksh') and words[1] in ('-c', '-lc'):
        return strip_shell_comments(words[2])
    return strip_shell_comments(command)


def contains_unquoted(text, needle):
    quote = None
    escaped = False
    for char in text:
        if escaped:
            escaped = False
            continue
        if char == '\\' and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == needle:
            return True
    return False


def contains_shell_expansion(text):
    quote = None
    escaped = False
    word_start = True
    for char in text:
        if escaped:
            escaped = False
            word_start = False
            continue
        if char == '\\' and quote != "'":
            escaped = True
            continue
        if quote == "'":
            if char == "'":
                quote = None
            word_start = False
            continue
        if quote == '"':
            if char == '"':
                quote = None
            elif char in '$`':
                return True
            word_start = False
            continue
        if char in ("'", '"'):
            quote = char
            word_start = False
        elif char.isspace():
            word_start = True
        elif char == '=' and word_start:
            return True
        elif char in '*?[]{}$`~()^#':
            return True
        else:
            word_start = False
    return False


def command_words(segment):
    words = shlex.split(segment)
    while words:
        if '=' in words[0] and not words[0].startswith(('/', './', '../')):
            key = words[0].split('=', 1)[0]
            if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                words.pop(0)
                continue
        name = Path(words[0]).name
        if words[0] == '!' or name in ('command', 'time', 'nice'):
            words.pop(0)
            continue
        if name == 'env':
            words.pop(0)
            while words and ('=' in words[0] or words[0].startswith('-')):
                words.pop(0)
            continue
        break
    return words


def path_candidates(words, root):
    candidates = []
    pattern_indexes = search_pattern_indexes(words)
    for index, token in enumerate(words[1:], 1):
        if index in pattern_indexes:
            continue
        if token in ('-', '--') or token.startswith(('http://', 'https://')) or '>/dev/null' in token:
            continue
        value = token.split('=', 1)[1] if token.startswith('--') and '=' in token else token
        if value.startswith('-') or re.fullmatch(r'\d+(?:,\d+)?[a-zA-Z]*', value):
            continue
        looks_like_path = value.startswith(('/', '~', './', '../', '$')) or '/' in value
        if not looks_like_path:
            try:
                looks_like_path = (Path(root) / value).exists()
            except OSError:
                looks_like_path = False
        if looks_like_path:
            candidates.append(value)
    return candidates


def search_pattern_indexes(words):
    if not words or Path(words[0]).name not in SEARCH_COMMANDS:
        return set()
    value_options = {
        '-A', '-B', '-C', '-g', '-m', '-t', '-T', '--after-context', '--before-context',
        '--context', '--encoding', '--glob', '--max-count', '--type', '--type-not',
    }
    patterns = set(); explicit = False; positional = False; index = 1
    while index < len(words):
        value = words[index]
        if value in ('-e', '--regexp'):
            if index + 1 < len(words):
                patterns.add(index + 1)
            explicit = True; index += 2; continue
        if value.startswith('--regexp='):
            explicit = True; index += 1; continue
        if value in value_options:
            index += 2; continue
        if value.startswith('-'):
            index += 1; continue
        if not explicit and not positional:
            patterns.add(index); positional = True
        index += 1
    return patterns


def shell_line_limit(words, root, session, default):
    if session is None:
        return default
    for candidate in path_candidates(words, root):
        try:
            target = resolved(candidate, root)
        except (OSError, ValueError):
            continue
        if target.parent == session and FULL_ARTIFACT.fullmatch(target.name):
            return READ_LINES
    return default


def line_limiter(words, maximum=READ_LINES):
    if not words:
        return False
    name = Path(words[0]).name
    if name == 'fd':
        value = None
        for index, word in enumerate(words[1:], 1):
            if word in ('--max-results', '--max-result') and index + 1 < len(words):
                if re.fullmatch(r'[0-9]+', words[index + 1]) is None:
                    return False
                value = int(words[index + 1])
            elif word.startswith(('--max-results=', '--max-result=')):
                raw = word.split('=', 1)[1]
                if re.fullmatch(r'[0-9]+', raw) is None:
                    return False
                value = int(raw)
        return value is not None and 1 <= value <= maximum
    if name in SEARCH_COMMANDS:
        value = None
        for index, word in enumerate(words[1:], 1):
            if word in ('-m', '--max-count') and index + 1 < len(words):
                if re.fullmatch(r'[0-9]+', words[index + 1]) is None:
                    return False
                value = int(words[index + 1])
            elif word.startswith('--max-count='):
                raw = word.split('=', 1)[1]
                if re.fullmatch(r'[0-9]+', raw) is None:
                    return False
                value = int(raw)
            elif re.fullmatch(r'-m[0-9]+', word):
                value = int(word[2:])
        return value is not None and 1 <= value <= maximum
    if name in ('head', 'tail'):
        value = None
        for index, word in enumerate(words[1:], 1):
            if re.fullmatch(r'-\d+', word):
                value = int(word[1:])
            elif word in ('-n', '--lines') and index + 1 < len(words):
                if re.fullmatch(r'[0-9]+', words[index + 1]) is None:
                    return False
                value = int(words[index + 1])
            elif word.startswith('--lines='):
                raw = word.split('=', 1)[1]
                if re.fullmatch(r'[0-9]+', raw) is None:
                    return False
                value = int(raw)
        return value is not None and 1 <= value <= maximum
    if name == 'sed' and '-n' in words:
        for word in words[1:]:
            match = re.fullmatch(r'(\d+),(\d+)p', word)
            if match and 0 <= int(match.group(2)) - int(match.group(1)) < maximum:
                return True
    return False


def head_result_limiter(words, maximum):
    if not words or Path(words[0]).name != 'head':
        return False
    if len(words) == 2 and re.fullmatch(r'-\d+', words[1]):
        return line_limiter(words, maximum)
    if len(words) == 3 and words[1] in ('-n', '--lines') \
            and re.fullmatch(r'[0-9]+', words[2]):
        return line_limiter(words, maximum)
    if len(words) == 2 and re.fullmatch(r'--lines=[0-9]+', words[1]):
        return line_limiter(words, maximum)
    return False


def limiter_range(words, total_lines=None, maximum=READ_LINES):
    if not words:
        return None
    name = Path(words[0]).name
    if name == 'sed' and '-n' in words:
        for word in words[1:]:
            match = re.fullmatch(r'(\d+),(\d+)p', word)
            if match and 0 <= int(match.group(2)) - int(match.group(1)) < maximum:
                return int(match.group(1)), int(match.group(2))
        return None
    if name not in ('head', 'tail'):
        return None
    count = None
    for index, word in enumerate(words[1:], 1):
        if re.fullmatch(r'-\d+', word):
            count = int(word[1:])
        elif word in ('-n', '--lines') and index + 1 < len(words) \
                and re.fullmatch(r'[0-9]+', words[index + 1]):
            count = int(words[index + 1])
        elif word.startswith('--lines=') and re.fullmatch(r'[0-9]+', word.split('=', 1)[1]):
            count = int(word.split('=', 1)[1])
    if count is None or not 1 <= count <= maximum:
        return None
    if name == 'head':
        return 1, count
    if total_lines is None:
        return None
    return max(1, total_lines - count + 1), total_lines


def cached_file(path, cache=None):
    path = Path(path).resolve()
    if cache is not None and path in cache:
        return cache[path]
    raw = path.read_bytes()
    value = raw, split_lf_lines(raw)
    if cache is not None:
        cache[path] = value
    return value


def file_line_count(path, cache=None):
    raw, _ = cached_file(path, cache)
    return raw.count(b'\n') + (1 if raw and not raw.endswith(b'\n') else 0)


def repository_file_candidates(words, root, session=None):
    found = []
    for candidate in path_candidates(words, root):
        try:
            target = resolved(candidate, root)
            target.relative_to(root)
        except (OSError, ValueError):
            continue
        if session_artifact(target, session):
            continue
        try:
            if target.is_file():
                found.append(target)
        except OSError:
            continue
    return found


def canonical_range(path, start, end, root, origin='tool', cache=None):
    try:
        relative = path.relative_to(root).as_posix()
        total = file_line_count(path, cache)
    except (OSError, ValueError):
        return None
    start = max(1, start)
    end = min(end, total)
    if start > end:
        return None
    return {'path': relative, 'line_start': start, 'line_end': end, 'origin': origin}


def pinned_object_read(pipeline, line_limit=READ_LINES):
    """Parse `git show <full oid>:<path> | sed -n 'A,Bp'` (or `| head -n N`) into its oid and range.

    The limiter must read only the pipe: a file operand would make it print another file."""
    if len(pipeline) != 2 or not pipeline[0] or Path(pipeline[0][0]).name != 'git':
        return None
    words = pipeline[0][1:]
    if words[:1] == ['--no-pager']:
        words = words[1:]
    match = PINNED_OBJECT.fullmatch(words[1]) if len(words) == 2 and words[0] == 'show' else None
    if match is None or posixpath.normpath(match.group(2)) != match.group(2) \
            or match.group(2).startswith(('/', '../')) or match.group(2) == '..':
        return None
    limiter = pipeline[1]
    options = limiter[1:]
    if not limiter or Path(limiter[0]).name not in ('sed', 'head') \
            or len(options) != sum(1 for word in options if word.startswith('-')
                                   or re.fullmatch(r'\d+(?:,\d+p)?', word)):
        return None
    selected = limiter_range(limiter, maximum=line_limit)
    if selected is None:
        return None
    return match.group(1), match.group(2), selected[0], selected[1]


def shell_source_ranges(command, root, cache=None, session=None, line_limit=READ_LINES):
    """Return exact current-source ranges and whether a source read was unparseable.

    A pinned-object read carries its oid as `tree`; the audit verifies it against that frozen
    tree alone and grants no range for any object but the manifest snapshot tree."""
    try:
        parts = split_shell(unwrap_shell(command))
        parsed = [(command_words(part), separator) for part, separator in parts]
    except ValueError:
        return [], True
    pipelines = []
    current = []
    for words, separator in parsed:
        current.append(words)
        if separator != '|':
            pipelines.append(current)
            current = []
    if current:
        pipelines.append(current)
    ranges = []
    unparseable = False
    direct_source = {'cat', 'less', 'more', 'awk', 'nl', 'bat', 'strings', 'xxd', 'od', 'sed', 'head', 'tail'}
    transparent = {'cat'}
    for pipeline in pipelines:
        pinned = pinned_object_read(pipeline, line_limit)
        if pinned is not None:
            ranges.append({'path': pinned[1], 'line_start': pinned[2], 'line_end': pinned[3],
                           'origin': 'tool', 'tree': pinned[0]})
            continue
        for position, words in enumerate(pipeline):
            if not words or Path(words[0]).name not in direct_source:
                continue
            files = repository_file_candidates(words, root, session)
            if not files:
                continue
            if len(files) != 1:
                unparseable = True
                continue
            name = Path(words[0]).name
            total_lines = file_line_count(files[0], cache)
            selected = limiter_range(words, total_lines, line_limit) if len(pipeline) == 1 else None
            if selected is None and name in transparent and position == 0 and len(pipeline) == 2:
                selected = limiter_range(pipeline[1], total_lines, line_limit)
            if selected is None:
                unparseable = True
                continue
            for path in files:
                item = canonical_range(path, selected[0], selected[1], root, cache=cache)
                if item is not None:
                    ranges.append(item)
    return ranges, unparseable


def direct_source_range(name, data, root, cache=None, session=None):
    if name.lower() not in READ_TOOLS:
        return None
    raw_path = tool_path(data)
    if raw_path is None:
        return None
    target = resolved(raw_path, root)
    if session_artifact(target, session):
        return None
    try:
        target.relative_to(root)
    except ValueError:
        return None
    offset = next((data[key] for key in ('offset', 'start_line', 'line_start') if key in data), None)
    limit = next((data[key] for key in ('limit', 'line_limit', 'max_lines') if key in data), None)
    try:
        return canonical_range(target, int(offset), int(offset) + int(limit) - 1, root, cache=cache)
    except (TypeError, ValueError):
        return None


def git_source(words, line_limit=READ_LINES):
    index = 1
    while index < len(words) and words[index].startswith('-'):
        if words[index] in ('-C', '-c'):
            index += 2
        else:
            index += 1
    if index >= len(words):
        return False
    subcommand = words[index]
    rest = words[index + 1:]
    if subcommand in ('diff', 'show'):
        return True
    if subcommand == 'log':
        patch = any(word in ('-p', '--patch', '--stat') for word in rest)
        count = None
        for position, word in enumerate(rest):
            if re.fullmatch(r'-\d+', word):
                count = int(word[1:])
            elif word in ('-n', '--max-count') and position + 1 < len(rest):
                try:
                    count = int(rest[position + 1])
                except ValueError:
                    pass
            elif word.startswith(('-n', '--max-count=')):
                try:
                    count = int(word.split('=', 1)[-1] if '=' in word else word[2:])
                except ValueError:
                    pass
        return patch or count is None or count > line_limit
    if subcommand == 'blame':
        for position, word in enumerate(rest):
            value = rest[position + 1] if word == '-L' and position + 1 < len(rest) else word[2:] if word.startswith('-L') else ''
            match = re.fullmatch(r'(\d+),(\d+)', value)
            if match and 0 <= int(match.group(2)) - int(match.group(1)) < line_limit:
                return False
        return True
    return subcommand in ('grep', 'ls-files', 'ls-tree', 'cat-file', 'status', 'shortlog', 'branch', 'tag', 'remote')


def shell_search_producer(words):
    if not words:
        return False
    name = Path(words[0]).name
    if name in SEARCH_COMMANDS:
        return True
    if name != 'git':
        return False
    index = 1
    while index < len(words) and words[index].startswith('-'):
        index += 2 if words[index] in ('-C', '-c') else 1
    return index < len(words) and words[index] == 'grep'


def shell_discovery_producer(words):
    return bool(words) and Path(words[0]).name in DISCOVERY_COMMANDS


def result_producer_call(name, data):
    normalized = name.lower()
    if normalized in SEARCH_TOOLS | DISCOVERY_TOOLS:
        return True
    if normalized not in SHELL_TOOLS:
        return False
    command = data.get('command')
    if not isinstance(command, str):
        return False
    try:
        parts = split_shell(unwrap_shell(command))
        return any(shell_search_producer(command_words(part))
                   or shell_discovery_producer(command_words(part)) for part, _ in parts)
    except ValueError:
        return False


def too_many_results(name, data, value):
    if not result_producer_call(name, data):
        return False
    text = output_text(value)
    return text is None or len(split_lf_text(text)) > SEARCH_RESULTS


def repository_expansion_call(name, data, root, session):
    normalized = name.lower()
    if normalized in SEARCH_TOOLS | DISCOVERY_TOOLS:
        return True
    try:
        opened = paths_opened_by_call(name, data, root)
    except (OSError, ValueError):
        opened = []
    if any((path == root or root in path.parents) and not session_artifact(path, session)
           for path in opened):
        return True
    if opened and all(session_artifact(path, session) for path in opened):
        return False
    if normalized not in SHELL_TOOLS:
        return False
    command = data.get('command')
    if not isinstance(command, str):
        return False
    try:
        parts = split_shell(unwrap_shell(command))
        words = [command_words(part) for part, _ in parts]
    except ValueError:
        return True
    return any(shell_search_producer(row) or (row and (
        Path(row[0]).name in SOURCE_COMMANDS or
        (Path(row[0]).name == 'git' and git_source(row)))) for row in words)


def strict_search_words(words):
    return _load_evidence_module().strict_search_words(words)


def search_pattern(words):
    try:
        return strict_search_words(words)[0]['pattern']
    except (ValueError, UnicodeError):
        return None


def repository_search_pattern(name, data, root):
    normalized = name.lower()
    if normalized in SEARCH_TOOLS:
        return None
    if normalized not in SHELL_TOOLS:
        return None
    command = data.get('command')
    if not isinstance(command, str):
        return None
    try:
        if contains_unquoted(command, '>') or contains_unquoted(command, '<'):
            return None
        parts = split_shell(unwrap_shell(command))
        if (len(parts) != 2 or parts[0][1] != '|' or parts[1][1]
                or command_words(parts[1][0]) != ['head', '-' + str(SEARCH_RESULT_SENTINEL)]):
            return None
        if contains_shell_expansion(parts[0][0]):
            return None
        contract, paths = strict_search_words(command_words(parts[0][0]))
        if paths == ['.']:
            return contract
    except (OSError, ValueError):
        return None
    return None


def shell_violations(command, roots, root, session, authorized=None, complete=None, cache=None,
                     dependency=None, read_limit=READ_LINES, plan_search_commands=None):
    tool = 'Bash'
    command = unwrap_shell(command)
    # A refused program must never hide behind a shape code, several of which are advisories.
    try:
        READONLY_POLICY.validate(command, inspect_compound=True)
    except Exception:
        return [violation('unsupported-shell-command', tool)]
    if contains_unquoted(command, '<'):
        return [violation('unsupported-shell-input-redirection', tool)]
    try:
        parts = split_shell(command)
        parsed = [(command_words(part), separator) for part, separator in parts]
    except ValueError:
        return [violation('unsupported-shell-shape', tool)]
    pipelines = []
    current = []
    for item in parsed:
        current.append(item[0])
        if item[1] != '|':
            pipelines.append(current)
            current = []
    if current:
        pipelines.append(current)
    # Every operand is scoped before a batch code, several of which are advisories, is recorded.
    for words, _ in parsed:
        for candidate in path_candidates(words, root):
            try:
                path = resolved(candidate, root)
            except (OSError, ValueError):
                return [violation('unresolved-path-variable', tool)]
            if not session_path_allowed(path, session, authorized, dependency):
                return [violation('unnamed-session-artifact', tool)]
            if not inside(path, roots) and not (authorized is not None and path in authorized) \
                    and not session_artifact(path, session):
                return [violation('path-outside-scope', tool)]
    quiet = {'cd', ':', 'true', 'false', 'test', '[', 'sleep'}
    producer_pipelines = sum(any(words and Path(words[0]).name not in quiet for words in pipeline)
                             for pipeline in pipelines)
    if producer_pipelines > 1:
        return [violation('unsupported-source-batch', tool)]
    try:
        READONLY_POLICY.validate(command)
    except Exception:
        return [violation('unsupported-shell-command', tool)]
    if any(token in command for token in ('`', '$(')):
        return [violation('unsupported-shell-shape', tool)]
    for words, _ in parsed:
        if words and words[0] in ('for', 'while', 'until', 'if', 'then', 'do', 'case', '{'):
            return [violation('unsupported-shell-shape', tool)]
    exact_plan_search = command in (plan_search_commands or ())
    for pipeline in pipelines:
        for position, words in enumerate(pipeline):
            if not words:
                continue
            name = Path(words[0]).name
            prior_search = any(shell_search_producer(previous)
                               for previous in pipeline[:position])
            prior_discovery = any(shell_discovery_producer(previous)
                                  for previous in pipeline[:position])
            sentinel_limiter = head_result_limiter(words, SEARCH_RESULT_SENTINEL) \
                and not head_result_limiter(words, SEARCH_RESULTS)
            if name == 'head' and sentinel_limiter \
                    and not (prior_search and exact_plan_search):
                return [violation('unbounded-shell-output', tool)]
            if name in UNSUPPORTED_FILE_COMMANDS and path_candidates(words, root):
                return [violation('unsupported-source-range', tool)]
            is_source = name in SOURCE_COMMANDS or (
                name == 'git' and git_source(words, read_limit))
            source_limit = shell_line_limit(words, root, session, read_limit)
            if name == 'head' and (prior_search or prior_discovery):
                result_limit = SEARCH_RESULT_SENTINEL if prior_search and exact_plan_search \
                    else SEARCH_RESULTS
                if not head_result_limiter(words, result_limit):
                    return [violation('unbounded-shell-output', tool)]
                is_source = False
            elif name in ('head', 'tail', 'sed'):
                stream_limiter = (
                    name in ('head', 'tail') and (
                        len(words) == 2 and re.fullmatch(r'-[0-9]+|--lines=[0-9]+', words[1])
                        or len(words) == 3 and words[1] in ('-n', '--lines')
                        and re.fullmatch(r'[0-9]+', words[2]))
                    or name == 'sed' and len(words) == 3 and words[1] == '-n'
                    and re.fullmatch(r'[0-9]+,[0-9]+p', words[2]))
                limiter_maximum = source_limit
                if position and stream_limiter:
                    previous = pipeline[position - 1]
                    if shell_search_producer(previous):
                        limiter_maximum = SEARCH_RESULT_SENTINEL
                    elif shell_discovery_producer(previous):
                        limiter_maximum = SEARCH_RESULTS
                is_source = not line_limiter(words, limiter_maximum)
            if name == 'cat':
                try:
                    operands = [resolved(value, root) for value in path_candidates(words, root)]
                except OSError:
                    return [violation('unresolved-path-variable', tool)]
                if operands and all(complete_path_allowed(path, session, complete)
                                    for path in operands):
                    is_source = False
            result_producer = shell_search_producer(words) or shell_discovery_producer(words)
            maximum = SEARCH_RESULTS if result_producer else source_limit
            bounded_here = result_producer and line_limiter(words, maximum)
            downstream_maximum = (SEARCH_RESULT_SENTINEL if exact_plan_search
                                  and shell_search_producer(words) else maximum)
            downstream_bounded = any(
                head_result_limiter(later, downstream_maximum) if result_producer else
                line_limiter(later, downstream_maximum)
                for later in pipeline[position + 1:])
            if is_source and not bounded_here and not downstream_bounded:
                return [violation('unbounded-shell-output', tool)]
    _, unparseable = shell_source_ranges(command, root, cache, session, read_limit)
    if unparseable:
        return [violation('unsupported-source-range', tool)]
    return []


def validate_call(name, data, roots, root, session, authorized=None, complete=None, cache=None,
                  dependency=None, *, target=None, read_limit=READ_LINES,
                  plan_search_commands=None):
    normalized = name.lower()
    path = tool_path(data)
    if path is not None:
        try:
            target = resolved(path, root) if target is None else target
        except (OSError, ValueError):
            return [violation('unresolved-path-variable', name)]
        if not session_path_allowed(target, session, authorized, dependency):
            return [violation('unnamed-session-artifact', name)]
        if not inside(target, roots) and not (authorized is not None and target in authorized) \
                and not session_artifact(target, session):
            return [violation('path-outside-scope', name)]
    if normalized in READ_TOOLS:
        if path is None:
            return [violation('missing-read-path', name)]
        try:
            may_read_complete = complete_path_allowed(target, session, complete)
        except OSError:
            return [violation('unresolved-path-variable', name)]
        if may_read_complete:
            return []
        if not explicit_offset(data) or not positive_bound(
                data, ('limit', 'line_limit', 'max_lines'), read_limit):
            return [violation('unbounded-read', name)]
        return []
    elif normalized in SEARCH_TOOLS:
        if not positive_bound(data, ('head_limit', 'max_results', 'limit'), SEARCH_RESULTS):
            return [violation('unbounded-search', name)]
        return []
    elif normalized in DISCOVERY_TOOLS:
        return [violation('unbounded-search', name)]
    elif normalized in SHELL_TOOLS:
        command = data.get('command')
        if not isinstance(command, str) or not command.strip():
            return [violation('missing-shell-command', name)]
        return shell_violations(
            command, roots, root, session, authorized, complete, cache, dependency, read_limit,
            plan_search_commands)
    elif normalized in TERMINAL_TOOLS:
        return []
    return [violation('unrecognized-review-tool', name)]


def compaction_violation(adapter, event):
    """The Claude CLI replaced the seat's context with a summary, discarding what the audit credited."""
    meta = event.get('compact_metadata')
    meta = meta if isinstance(meta, dict) else {}
    counts = [str(meta[key]) if type(meta.get(key)) is int and meta[key] >= 0 else 'unknown'
              for key in ('pre_tokens', 'post_tokens')]
    found = violation('context-compacted', adapter)
    found['detail'] = 'context compacted: pre_tokens %s, post_tokens %s' % tuple(counts)
    return found


def agy_step_call_id(step_update):
    index = step_update.get('step_index')
    if type(index) is int:
        return 'agy-step-' + str(index)
    if isinstance(index, str) and index:
        return index
    return None


def extract_calls(adapter, event):
    calls = []
    adapter = 'claude' if adapter == 'agent' else adapter
    if adapter == 'codex':
        item = event.get('item') or {}
        if event.get('type') in ('item.started', 'item.completed') and item.get('type') == 'command_execution':
            calls.append((item.get('id'), 'command_execution', {'command': item.get('command')}))
    elif adapter == 'grok' and event.get('type') == 'tool_call':
        data = event.get('rawInput') or event.get('input') or event.get('parameters') or {}
        if not isinstance(data, dict):
            data = {}
        if event.get('toolName') in ('shell', 'Bash') and 'command' not in data:
            data = dict(data, command=event.get('title'))
        calls.append((event.get('toolCallId'), event.get('toolName', ''), data))
    elif adapter == 'gemini' and event.get('type') == 'tool_use':
        calls.append((event.get('tool_id'), event.get('tool_name', ''), event.get('parameters') or {}))
    elif adapter == 'claude' and event.get('type') == 'assistant':
        for block in (event.get('message') or {}).get('content', []):
            if isinstance(block, dict) and block.get('type') == 'tool_use':
                calls.append((block.get('id'), block.get('name', ''), block.get('input') or {}))
    elif adapter == 'cursor-sdk' and event.get('type') == 'tool_call' \
            and event.get('status') == 'running':
        if cursor_reader_call(event):
            calls.append((event.get('call_id'), 'read_file', event['args']['args']))
    elif adapter == 'agy' and event.get('event') == 'step_update':
        su = event.get('step_update')
        if isinstance(su, dict) and su.get('step_type') == 'tool':
            ti = su.get('tool_info')
            if isinstance(ti, dict):
                name = ti.get('name') or su.get('tool_name') or ''
                params = ti.get('parameters')
                data = dict(params) if isinstance(params, dict) else {}
                if name == 'run_command' and 'command' not in data \
                        and isinstance(data.get('CommandLine'), str):
                    data['command'] = data['CommandLine']
                calls.append((agy_step_call_id(su), name, data))
    return calls


def cursor_reader_call(event):
    args = event.get('args')
    return (event.get('name') == 'mcp' and isinstance(args, dict)
            and set(args) == {'providerIdentifier', 'toolName', 'args'}
            and args['providerIdentifier'] == 'custom-user-tools'
            and args['toolName'] == 'council_read' and isinstance(args['args'], dict))


def cursor_reader_text(event):
    result = event.get('result')
    if (event.get('status') != 'completed' or not cursor_reader_call(event)
            or not isinstance(result, dict) or set(result) != {'status', 'value'}
            or result['status'] != 'success'):
        raise ValueError('invalid reader completion')
    value = result['value']
    if (not isinstance(value, dict) or set(value) != {'content', 'isError'}
            or value['isError'] is not False or not isinstance(value['content'], list)
            or len(value['content']) != 1):
        raise ValueError('invalid reader content')
    block = value['content'][0]
    if (not isinstance(block, dict) or set(block) != {'text'}
            or not isinstance(block['text'], dict) or set(block['text']) != {'text'}
            or not isinstance(block['text']['text'], str)):
        raise ValueError('invalid reader text')
    block['text']['text'].encode('utf-8')
    return block['text']['text']


def cursor_read_request(data):
    if (not isinstance(data, dict) or set(data) - {'path', 'offset', 'limit'}
            or not isinstance(data.get('path'), str) or not data['path']
            or '\0' in data['path']):
        raise ValueError('invalid reader request')
    bounded = 'offset' in data or 'limit' in data
    if bounded and (type(data.get('offset')) is not int or data['offset'] < 1
                    or type(data.get('limit')) is not int or not 1 <= data['limit'] <= READ_LINES):
        raise ValueError('invalid reader bounds')
    if '..' in Path(data['path']).parts:
        raise ValueError('noncanonical reader path')
    return data


def cursor_model_selection(value):
    return (isinstance(value, dict) and not set(value) - {'id', 'params', 'maxMode'}
            and isinstance(value.get('id'), str) and bool(value['id'])
            and ('maxMode' not in value or type(value['maxMode']) is bool)
            and ('params' not in value or (isinstance(value['params'], list) and all(
                isinstance(row, dict) and set(row) == {'id', 'value'}
                and isinstance(row['id'], str) and isinstance(row['value'], str)
                for row in value['params']))))


class CursorSDKTranscript:
    """Bind controller delivery to raw SDK calls without inventing model turns."""

    def __init__(self):
        self.identity = None
        self.model = None
        self.running = {}
        self.callbacks = {}
        self.completed = set()
        self.terminal = False

    def observe(self, event):
        if not isinstance(event, dict) or self.terminal:
            raise ValueError('invalid SDK event order')
        kind = event.get('type')
        if kind == 'system':
            if (self.identity is not None or event.get('subtype') != 'init'
                    or not cursor_model_selection(event.get('model'))
                    or not isinstance(event.get('tools'), list)
                    or any(tool not in ('GetMcpTools', 'CallMcpTool') for tool in event['tools'])):
                raise ValueError('invalid SDK initialization')
            identity = event.get('agent_id'), event.get('run_id')
            if not all(isinstance(item, str) and item for item in identity):
                raise ValueError('missing SDK identity')
            self.identity = identity
            self.model = event['model']
            return
        if self.identity is None:
            if kind != 'status' or event.get('status') not in ('CREATING', 'RUNNING'):
                raise ValueError('missing SDK initialization')
            identity = event.get('agent_id'), event.get('run_id')
            if not all(isinstance(item, str) and item for item in identity):
                raise ValueError('missing SDK identity')
            self.identity = identity
        call_id = event.get('call_id')
        if kind == 'council_read_result':
            if not isinstance(call_id, str) or not call_id:
                raise ValueError('missing SDK callback identity')
            running = self.running.get(call_id)
            if (call_id in self.callbacks or call_id in self.completed
                    or event.get('session_id') != self.identity[0]
                    or (running is not None and (not cursor_reader_call(running)
                        or event.get('input') != running['args']['args']))
                    or not isinstance(event.get('text_sha256'), str)
                    or re.fullmatch(r'[0-9a-f]{64}', event['text_sha256']) is None):
                raise ValueError('unpaired SDK callback')
            cursor_read_request(event.get('input'))
            self.callbacks[call_id] = event
            return
        if (event.get('agent_id'), event.get('run_id')) != self.identity:
            raise ValueError('changed SDK identity')
        if kind == 'tool_call':
            if not isinstance(call_id, str) or not call_id:
                raise ValueError('missing SDK call identity')
            truncated = event.get('truncated', {})
            if (not isinstance(truncated, dict) or set(truncated) - {'args', 'result'}
                    or any(value is not False for value in truncated.values())):
                raise ValueError('truncated SDK tool call')
            reader = cursor_reader_call(event)
            discovery = (event.get('name') == 'GetMcpTools'
                         and event.get('args') == {'providerIdentifier': 'custom-user-tools'})
            if reader:
                cursor_read_request(event['args']['args'])
            elif not discovery:
                raise ValueError('unexpected SDK tool')
            if event.get('status') == 'running':
                if call_id in self.running or 'result' in event:
                    raise ValueError('duplicate SDK invocation')
                callback = self.callbacks.get(call_id)
                if callback is not None and (not reader or callback['input'] != event['args']['args']):
                    raise ValueError('unpaired SDK callback')
                self.running[call_id] = event
                return
            running = self.running.get(call_id)
            if (event.get('status') != 'completed' or running is None
                    or call_id in self.completed or running.get('name') != event.get('name')
                    or running.get('args') != event.get('args')):
                raise ValueError('unpaired SDK completion')
            if reader:
                text = cursor_reader_text(event)
                callback = self.callbacks.get(call_id)
                if callback is None or callback['text_sha256'] != hashlib.sha256(text.encode()).hexdigest():
                    raise ValueError('SDK delivery mismatch')
            else:
                self.validate_discovery(event)
            self.completed.add(call_id)
            return
        if kind == 'result':
            if (event.get('status') != 'finished'
                    or not cursor_model_selection(event.get('model'))
                    or (self.model is not None and event.get('model') != self.model)
                    or event.get('id') != self.identity[1]):
                raise ValueError('invalid SDK terminal result')
            self.model = event['model']
            self.terminal = True
            return
        if kind in ('assistant', 'user'):
            message = event.get('message')
            if (not isinstance(message, dict) or not isinstance(message.get('content'), list)
                    or any(not isinstance(block, dict) or block.get('type') != 'text'
                           or not isinstance(block.get('text'), str) for block in message['content'])):
                raise ValueError('unexpected SDK message content')
        elif kind == 'status':
            if event.get('status') not in ('CREATING', 'RUNNING', 'FINISHED'):
                raise ValueError('failed SDK run')
        elif kind not in ('thinking', 'usage'):
            raise ValueError('unexpected SDK event')

    @staticmethod
    def validate_discovery(event):
        result = event.get('result')
        if (not isinstance(result, dict) or set(result) != {'status', 'value'}
                or result['status'] != 'success' or not isinstance(result['value'], dict)
                or set(result['value']) != {'tools'}):
            raise ValueError('invalid SDK discovery result')
        tools = result['value']['tools']
        if not isinstance(tools, list) or len(tools) != 1:
            raise ValueError('unexpected SDK discovery inventory')
        tool = tools[0]
        if (not isinstance(tool, dict) or set(tool) != {'name', 'description', 'inputSchema'}
                or tool['name'] != 'council_read'
                or tool['description'] != 'Read one authorized artifact or bounded source range'
                or tool['inputSchema'] != cursor_reader_schema()):
            raise ValueError('unexpected SDK discovery tool')

    def finish(self):
        readers = {call_id for call_id, event in self.running.items() if cursor_reader_call(event)}
        if (not self.terminal or self.completed != set(self.running)
                or set(self.callbacks) != readers):
            raise ValueError('incomplete SDK transport proof')


def cursor_reader_schema():
    return {'type': 'object', 'properties': {
        'path': {'type': 'string'}, 'offset': {'type': 'integer', 'minimum': 1},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': READ_LINES}},
        'required': ['path'], 'additionalProperties': False}


def output_bytes(value):
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode())
    if isinstance(value, list):
        total = 0
        for item in value:
            if isinstance(item, dict):
                content = item.get('text', item.get('content', item))
                total += output_bytes(content)
            else:
                total += output_bytes(item)
        return total
    return len(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def output_text(value):
    """Extract delivered textual bytes from known provider result envelopes."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            text = output_text(item)
            if text is None:
                return None
            parts.append(text)
        return ''.join(parts)
    if not isinstance(value, dict):
        return None
    file_content = value.get('FileContent')
    if isinstance(file_content, dict) and isinstance(file_content.get('content'), str):
        return file_content['content']
    if value.get('type') in ('text', 'content'):
        for key in ('text', 'content'):
            if key in value:
                return output_text(value[key])
    for key in ('output', 'content', 'result', 'text'):
        if key in value:
            return output_text(value[key])
    return None


def claude_hook_output(name, value):
    """Return model-visible text and a conservative result count for PostToolUse."""
    if isinstance(value, str):
        return value, len(split_lf_text(value))
    if not isinstance(value, dict):
        raise ValueError('unsupported hook response')
    normalized = name.lower()
    if normalized in READ_TOOLS:
        file = value.get('file')
        if value.get('type') != 'text' or not isinstance(file, dict):
            raise ValueError('unsupported read hook response')
        content = file.get('content')
        start = file.get('startLine')
        count = file.get('numLines')
        total = file.get('totalLines')
        if (not isinstance(content, str) or type(start) is not int or start < 1
                or type(count) is not int or count < 0 or type(total) is not int or total < count):
            raise ValueError('invalid read hook response')
        provider_lines = content.split('\n')
        logical_lines = split_lf_text(content)
        if len(provider_lines) == count:
            lines = provider_lines
        elif len(logical_lines) == count:
            lines = logical_lines
        else:
            raise ValueError('read hook line count mismatch')
        rendered = '\n'.join(str(start + index) + '\t' + line
                             for index, line in enumerate(lines))
        return rendered, len(lines)
    if normalized in SEARCH_TOOLS:
        mode = value.get('mode')
        truncated = value.get('truncated', False)
        if type(truncated) is not bool:
            raise ValueError('invalid search truncation marker')
        # The CLI reports totalLines/totalFiles before head_limit and adds appliedLimit when it
        # cuts the result, so only the visible results count then.
        applied = value.get('appliedLimit')
        if applied is not None and (type(applied) is not int or applied < 0):
            raise ValueError('invalid search hook count')
        if isinstance(value.get('content'), str):
            text = value['content']
            observed = len(split_lf_text(text))
            counters = [value.get(key) for key in ('numLines', 'totalLines')
                        if value.get(key) is not None]
        elif isinstance(value.get('filenames'), list) and all(
                isinstance(path, str) for path in value['filenames']):
            text = '\n'.join(value['filenames'])
            observed = len(value['filenames'])
            counters = [value.get(key) for key in ('numFiles', 'totalFiles')
                        if value.get(key) is not None]
        else:
            raise ValueError('unsupported search hook response')
        if any(type(counter) is not int or counter < 0 for counter in counters):
            raise ValueError('invalid search hook count')
        count = max([observed, *([] if applied is not None else counters)])
        if truncated or value.get('countIsComplete') is False:
            count = max(count, SEARCH_RESULT_SENTINEL)
        if mode is not None and not isinstance(mode, str):
            raise ValueError('invalid search hook mode')
        return text, count
    if normalized in SHELL_TOOLS:
        stdout = value.get('stdout')
        stderr = value.get('stderr')
        if not isinstance(stdout, str) or not isinstance(stderr, str):
            raise ValueError('unsupported shell hook response')
        separator = '\n' if stdout and stderr and not stdout.endswith('\n') else ''
        text = stdout + separator + stderr
        return text, len(split_lf_text(text))
    raise ValueError('unsupported hook tool')


def search_result_paths(value):
    text = output_text(value)
    if text is None:
        return None
    lines = split_lf_text(text)
    if not lines or len(lines) > SEARCH_RESULTS:
        return None
    error = re.compile(
        r'^(?:rg|ripgrep|grep|egrep|fgrep):(?:\s|$).*'
        r'(?:error|invalid|unrecognized|unknown option|is a directory|permission denied|'
        r'operation not permitted|no such file|not found|input/output error|i/o error)',
        re.IGNORECASE)
    shell_error = re.compile(
        r'^(?:(?:/bin/)?(?:ba|z|da)?sh|fish|env):.*(?:command not found|no such file|not found)'
        r'|^(?:\./|/|[^:\s]+/)[^:]*:\s*(?:no such file|not found)',
        re.IGNORECASE)
    paths = set()
    for line in lines:
        if error.search(line) or shell_error.search(line):
            return None
        match = re.match(r'^(?:\./)?(.+?)\0([1-9][0-9]*):', line)
        if not match:
            return None
        path = posixpath.normpath(match.group(1))
        if path in ('', '.', '..') or path.startswith('../') or path.startswith('/'):
            return None
        paths.add(path)
    return paths


def search_output_failed(value):
    return search_result_paths(value) is None


def output_digest(value):
    text = output_text(value)
    raw = text.encode() if text is not None else json.dumps(
        value, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def extract_outputs(adapter, event):
    adapter = 'claude' if adapter == 'agent' else adapter
    if adapter == 'cursor-sdk' and event.get('type') == 'tool_call' \
            and event.get('status') == 'completed' and cursor_reader_call(event):
        return [(event.get('call_id'), True, cursor_reader_text(event), None)]
    if adapter == 'codex':
        item = event.get('item') or {}
        if event.get('type') == 'item.completed' and item.get('type') == 'command_execution':
            for key in ('aggregated_output', 'output'):
                if key in item:
                    success = type(item.get('exit_code')) is int and item['exit_code'] == 0 \
                        and item.get('status') != 'failed'
                    return [(item.get('id'), success, item[key], None)]
    elif adapter == 'grok' and event.get('type') == 'tool_call_update' \
            and event.get('status') in ('completed', 'failed'):
        content = event.get('content')
        visible = output_text(content)
        if 'content' in event and content not in (None, [], {}) and visible is not None:
            value = visible
        elif 'rawOutput' in event:
            raw = event['rawOutput']
            value = output_text(raw)
            if value is None:
                value = raw
        else:
            return []
        return [(event.get('toolCallId'), event.get('status') == 'completed', value, None)]
    elif adapter == 'gemini' and event.get('type') == 'tool_result':
        for key in ('output', 'content', 'result'):
            if key in event:
                return [(event.get('tool_id'), event.get('status') == 'success', event[key], None)]
    elif adapter == 'claude' and event.get('type') == 'user':
        found = []
        metadata = event.get('tool_result_meta')
        legacy = 'tool_result_meta' not in event
        metadata = metadata if isinstance(metadata, list) else []
        blocks = [block for block in (event.get('message') or {}).get('content', [])
                  if isinstance(block, dict) and block.get('type') == 'tool_result']
        for block in blocks:
            matches = [row for row in metadata if isinstance(row, dict)
                       and row.get('id') == block.get('tool_use_id')]
            non_execution = (len(matches) == 1
                             and matches[0].get('non_execution_kind') == 'permission-rule')
            if legacy:
                non_execution = len(blocks) == 1 and legacy_hook_denial(
                    block, event.get('tool_use_result'))
            found.append((block.get('tool_use_id'), block.get('is_error') is not True,
                          block.get('content'), non_execution))
        return found
    elif adapter == 'agy' and event.get('event') == 'step_update':
        su = event.get('step_update')
        if isinstance(su, dict) and su.get('step_type') == 'tool' and su.get('state') == 'DONE':
            ti = su.get('tool_info')
            if isinstance(ti, dict) and 'output' in ti:
                name = ti.get('name') or su.get('tool_name') or ''
                raw = ti['output']
                if name == 'run_command' and isinstance(raw, str):
                    parsed = parse_agy_command_output(raw)
                    if parsed is not None:
                        code, body = parsed
                        return [(agy_step_call_id(su), code == 0, body, None)]
                    text = re.sub(r'\r+\n', '\n', raw)
                    return [(agy_step_call_id(su), False, text, None)]
                return [(agy_step_call_id(su), isinstance(raw, str), raw, None)]
    return []


def legacy_hook_denial(block, echoed):
    """Whether a claude CLI without tool_result_meta reports that this hook blocked the call."""
    content = block.get('content')
    return (isinstance(content, str) and echoed == 'Error: ' + content
            and LEGACY_HOOK_DENIAL.fullmatch(content) is not None)


def claude_nonexecuted_exploration(adapter, name, data, output):
    normalized = name.lower()
    if (adapter not in ('claude', 'agent')
            or normalized not in READ_TOOLS | SEARCH_TOOLS | SHELL_TOOLS):
        return False
    if output.get('success') is not False:
        return False
    if output.get('non_execution') is not True:
        return False
    visible = output_text(output.get('value'))
    if not isinstance(visible, str):
        return False
    if re.fullmatch(
            r'PreToolUse:' + re.escape(name) + r' hook error: [^\r\n]+\n?', visible) is None:
        return False
    if normalized in SHELL_TOOLS:
        command = data.get('command')
        if not isinstance(command, str) or not command.strip():
            return False
        try:
            READONLY_POLICY.validate(command)
        except (READONLY_POLICY.Blocked, OSError, TypeError, ValueError):
            return False
    return True


CODEX_NOT_FOUND = re.compile(r'(?:/bin/)?[a-z]*sh:[0-9]+: command not found: (\S+)\n?')
CODEX_PIPE_STAGE = r'((?<!\|)\|\s*)%s(?=\s|$|[|;&])'
MISSING_FILE_READ_COMMANDS = {'cat', 'head', 'tail', 'sed'}
MISSING_FILE_SHELL_ERROR = re.compile(
    r'^(?:[^:\s]*/)?(cat|head|tail|sed): .+?: No such file or directory$')
MISSING_FILE_READ_ERROR = re.compile(
    r'^(?:<tool_use_error>)?(?:'
    r'File does not exist\.?'
    r'|ENOENT: no such file or directory[^\r\n]*'
    r'|[^\r\n]*: No such file or directory'
    r')(?:</tool_use_error>)?$')
AUTHORIZED_SEGMENT_PREFIX = re.compile(
    r'^(r[0-9A-Za-z._-]+-[0-9A-Za-z._-]+-source-segment-)[0-9]{3,}-[0-9]{3,}\.txt$')
AUTHORIZED_CHUNK_PREFIX = re.compile(
    r'^(r[0-9A-Za-z._-]+-patch-p[0-9]{2}-)[0-9]{3,}\.txt$')
AUTHORIZED_PACKET_PREFIX = re.compile(
    r'^(r[0-9A-Za-z._-]+-source-context-)[1-9][0-9]*\.json$')


def codex_exit_code(adapter, event):
    item = event.get('item') if adapter == 'codex' else None
    code = item.get('exit_code') if isinstance(item, dict) else None
    return code if type(code) is int else None


def parse_agy_command_output(raw):
    """Return `(exit_code, output_body)` from an Antigravity `run_command` wrapper, or `None`."""
    if not isinstance(raw, str):
        return None
    match = AGY_COMMAND_OUTPUT.fullmatch(re.sub(r'\r+\n', '\n', raw))
    if match is None:
        return None
    code = int(match.group(1))
    # Only accept the sandbox-error notice on non-zero exits; never mask a failure onto exit 0.
    if code == 0 and match.group(2):
        return None
    return code, (match.group(3) if match.group(3) is not None else '')


def agy_exit_code(adapter, event):
    if adapter != 'agy' or event.get('event') != 'step_update':
        return None
    su = event.get('step_update')
    if not (isinstance(su, dict) and su.get('step_type') == 'tool' and su.get('state') == 'DONE'):
        return None
    ti = su.get('tool_info')
    if not isinstance(ti, dict):
        return None
    name = ti.get('name') or su.get('tool_name') or ''
    if name != 'run_command':
        return None
    parsed = parse_agy_command_output(ti.get('output'))
    return parsed[0] if parsed is not None else None


def osa_distance(left, right, limit):
    """Optimal String Alignment distance with early exit above `limit`."""
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    rows, cols = len(left), len(right)
    dp = [[0] * (cols + 1) for _ in range(rows + 1)]
    for row in range(rows + 1):
        dp[row][0] = row
    for col in range(cols + 1):
        dp[0][col] = col
    for row in range(1, rows + 1):
        row_min = cols + rows
        for col in range(1, cols + 1):
            cost = 0 if left[row - 1] == right[col - 1] else 1
            best = min(dp[row - 1][col] + 1, dp[row][col - 1] + 1, dp[row - 1][col - 1] + cost)
            if (row > 1 and col > 1 and left[row - 1] == right[col - 2]
                    and left[row - 2] == right[col - 1]):
                best = min(best, dp[row - 2][col - 2] + 1)
            dp[row][col] = best
            if best < row_min:
                row_min = best
        if row_min > limit and row == cols:
            return limit + 1
    return dp[rows][cols]


def unresolved_path_lexists(raw_path, root):
    expanded = os.path.expandvars(os.path.expanduser(str(raw_path)))
    raw_target = Path(expanded) if Path(expanded).is_absolute() else Path(root) / expanded
    return os.path.lexists(os.path.normpath(str(raw_target)))


def path_has_parent_traversal(raw_path):
    """Reject literal or expanded `..` components so traversal never counts as a typo."""
    expanded = os.path.expandvars(os.path.expanduser(str(raw_path)))
    return '..' in Path(str(raw_path)).parts or '..' in Path(expanded).parts


def authorized_session_artifact_typo(target, session, authorized):
    if session is None or not authorized or target in authorized or os.path.lexists(target):
        return False
    if target.parent == session:
        segment_prefixes = set()
        chunk_prefixes = set()
        packet_prefixes = set()
        for path in authorized:
            if path.parent != session:
                continue
            if match := AUTHORIZED_SEGMENT_PREFIX.fullmatch(path.name):
                segment_prefixes.add(match.group(1))
            elif match := AUTHORIZED_CHUNK_PREFIX.fullmatch(path.name):
                chunk_prefixes.add(match.group(1))
            elif match := AUTHORIZED_PACKET_PREFIX.fullmatch(path.name):
                packet_prefixes.add(match.group(1))
        name = target.name
        return (any(re.fullmatch(re.escape(prefix) + r'[0-9]+(?:-[0-9]+)?\.txt', name)
                    for prefix in segment_prefixes)
                or any(re.fullmatch(re.escape(prefix) + r'[0-9]+\.txt', name)
                       for prefix in chunk_prefixes)
                or any(re.fullmatch(re.escape(prefix) + r'[0-9]+\.json', name)
                       for prefix in packet_prefixes))
    # Also tolerate a small typo in one nonexistent session ancestor directory for an exact artifact.
    if (session / target.name) not in authorized or os.path.lexists(target.parent):
        return False
    target_parts = target.parent.parts
    session_parts = session.parts
    if len(target_parts) != len(session_parts) or not target_parts or target_parts[0] != session_parts[0]:
        return False
    diffs = [index for index, (actual, expected) in enumerate(zip(target_parts, session_parts))
             if actual != expected]
    if len(diffs) != 1:
        return False
    diff_index = diffs[0]
    actual, expected = target_parts[diff_index], session_parts[diff_index]
    if len(expected) < 6:
        return False
    max_distance = 1 if len(expected) < 12 else 2
    if osa_distance(actual, expected, max_distance) > max_distance:
        return False
    return not os.path.lexists(Path(*target_parts[:diff_index + 1]))


def missing_session_artifact_read(adapter, name, data, output, root, session, authorized):
    """Whether this failed call only attempted a non-existent typoed name from this seat's own
    authorized chunk, packet, or source-segment series, returning one missing-file error line."""
    if (output.get('success') is not False or output.get('non_execution') is True
            or session is None or not authorized):
        return False
    normalized = name.lower()
    if normalized in SHELL_TOOLS:
        if output.get('exit_code') not in (None, 1, 2):
            return False
        command = data.get('command')
        if not isinstance(command, str) or not command.strip():
            return False
        unwrapped = unwrap_shell(command)
        try:
            READONLY_POLICY.validate(unwrapped, inspect_compound=True)
            READONLY_POLICY.validate(unwrapped)
        except Exception:
            return False
        if (contains_unquoted(unwrapped, '<') or contains_unquoted(unwrapped, '>')
                or contains_shell_expansion(unwrapped)
                or any(token in unwrapped for token in ('`', '$('))):
            return False
        try:
            parts = split_shell(unwrapped)
            if len(parts) != 1 or parts[0][1] != '':
                return False
            words = command_words(parts[0][0])
        except ValueError:
            return False
        if not words:
            return False
        cmd = Path(words[0]).name
        if cmd not in MISSING_FILE_READ_COMMANDS or '-' in words[1:]:
            return False
        candidates = path_candidates(words, root)
        if len(candidates) != 1:
            return False
        raw_path = candidates[0]
        if path_has_parent_traversal(raw_path):
            return False
        try:
            target = resolved(raw_path, root)
        except (OSError, ValueError):
            return False
        if unresolved_path_lexists(raw_path, root) or not authorized_session_artifact_typo(
                target, session, authorized):
            return False
        visible = output_text(output.get('value'))
        if not isinstance(visible, str):
            return False
        lines = [line for line in re.sub(r'\r+\n', '\n', visible).splitlines() if line]
        if adapter in ('claude', 'agent') and len(lines) == 2 \
                and re.fullmatch(r'Exit code [12]', lines[0]):
            lines = lines[1:]
        if len(lines) != 1:
            return False
        match = MISSING_FILE_SHELL_ERROR.fullmatch(lines[0])
        return bool(match is not None and match.group(1) == cmd
                    and (raw_path in lines[0] or str(target) in lines[0]))
    if normalized in READ_TOOLS:
        raw_path = tool_path(data)
        if not isinstance(raw_path, str) or not raw_path or path_has_parent_traversal(raw_path):
            return False
        try:
            target = resolved(raw_path, root)
        except (OSError, ValueError):
            return False
        if unresolved_path_lexists(raw_path, root) or not authorized_session_artifact_typo(
                target, session, authorized):
            return False
        visible = output_text(output.get('value'))
        if not isinstance(visible, str):
            return False
        lines = [line for line in re.sub(r'\r+\n', '\n', visible).splitlines() if line]
        return len(lines) == 1 and MISSING_FILE_READ_ERROR.fullmatch(lines[0]) is not None
    return False


def codex_command_not_found(adapter, name, data, output):
    """Whether this Codex call ran nothing, since a later pipeline stage was not a command: the
    shell exited 127 with its single not-found line naming a word that follows a `|`. The call
    earns no credit and raises no code only if the command stays read-only with that word
    replaced by `true`, so a refused program or a second command is still refused."""
    if adapter != 'codex' or name != 'command_execution':
        return False
    if output.get('success') is not False or output.get('exit_code') != 127:
        return False
    visible = output_text(output.get('value'))
    command = data.get('command')
    if not isinstance(visible, str) or not isinstance(command, str):
        return False
    found = CODEX_NOT_FOUND.fullmatch(visible)
    if found is None:
        return False
    replaced, count = re.subn(CODEX_PIPE_STAGE % re.escape(found.group(1)), r'\1true',
                              unwrap_shell(command))
    if count == 0:
        return False
    try:
        READONLY_POLICY.validate(replaced, inspect_compound=True)
        READONLY_POLICY.validate(replaced)
    except Exception:
        return False
    return True


def byte_exempt(name, data, root, session, complete=None, *, target=None):
    if name.lower() not in READ_TOOLS:
        return False
    path = tool_path(data)
    try:
        if path is None:
            return False
        target = resolved(path, root) if target is None else target
        if complete is not None:
            return target in complete and not SOURCE_PACKET_NAME.fullmatch(target.name)
        return full_artifact(target, session) and not SOURCE_PACKET_NAME.fullmatch(target.name)
    except (OSError, ValueError):
        return False


def publish(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + target.name + '.', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def load_evidence_manifest(session, declared_hash, prompt, root, *, fresh=False,
                           replay_plan_searches=True, cache=None):
    matches = [path for path in session.glob('r*-evidence.manifest.json')
               if path.is_file() and digest(path) == declared_hash]
    if len(matches) != 1:
        raise ValueError('evidence manifest hash does not resolve uniquely')
    path = matches[0]
    module = _load_evidence_module()
    if cache is None:
        manifest, manifest_hash = module.validated_manifest(
            path, fresh=fresh, replay_plan_searches=replay_plan_searches)
    else:
        manifest, manifest_hash = cached_validated_manifest(
            module, path, cache, fresh=fresh, replay_plan_searches=replay_plan_searches)
    if manifest_hash != declared_hash:
        raise ValueError('evidence manifest hash changed during validation')
    repository = module.Repository(session)
    if repository.root != root:
        raise ValueError('evidence repository root mismatch')
    prefix = 'r' + manifest['label'] + '-'
    suffix = '.prompt.md'
    if not prompt.name.startswith(prefix) or not prompt.name.endswith(suffix):
        raise ValueError('prompt name does not identify manifest seat')
    seat = prompt.name[len(prefix):-len(suffix)]
    if seat not in manifest['assignments']:
        raise ValueError('prompt seat is absent from evidence manifest')
    return manifest, manifest_hash, seat, repository


def _path_state(path):
    try:
        metadata = os.lstat(path)
    except OSError:
        return None
    kind = stat.S_IFMT(metadata.st_mode)
    changed = metadata.st_mtime_ns if kind in (stat.S_IFREG, stat.S_IFLNK) else None
    return [kind, metadata.st_nlink, metadata.st_size, changed]


def _file_binding(path, state):
    if state is None:
        return ['absent']
    if state[0] == stat.S_IFLNK:
        return ['link', os.readlink(path)] + (
            [digest(path)] if os.path.isfile(path) else [])
    if state[0] == stat.S_IFREG:
        return ['file', state[1], state[2], digest(path)]
    return ['kind', state[0]]


def _directory_binding(path):
    try:
        with os.scandir(path) as entries:
            return sorted([entry.name] + _path_state(entry.path)[:2] for entry in entries)
    except (OSError, TypeError):
        return None


def _object_read_command(argv):
    """Whether a command reads only Git objects named by hash, or is the findings validator over
    its standard input: either returns the same bytes for as long as its inputs are unchanged."""
    words = [os.fsdecode(word) for word in ([argv] if isinstance(argv, (str, bytes)) else argv)]
    if (len(words) == 3 and words[2] == '/dev/stdin'
            and Path(words[1]).resolve() == LIB_DIR / 'validate-findings.py'):
        return True
    if len(words) < 4 or Path(words[0]).name != 'git' or words[1] != '-C':
        return False
    rest = words[3:]
    while len(rest) > 1 and rest[0] == '-c':
        rest = rest[2:]
    if not rest or rest[0] not in GIT_OBJECT_COMMANDS:
        return False
    operands = rest[1:]
    if '--' in operands:
        operands = operands[:operands.index('--')]
    if rest[0] == 'rev-parse' and operands in (['--git-path', 'objects'],):
        return True
    names = [word for word in operands if not word.startswith('-')]
    return ((rest[0] != 'rev-parse' or '--verify' in operands)
            and all(GIT_OBJECT_NAME.fullmatch(word) or (rest[0], word) == ('cat-file', 'blob')
                    for word in names))


def _evidence_read_event(event, args):
    if not _EVIDENCE_READS:
        return
    reads = _EVIDENCE_READS[-1]
    try:
        if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
            path = os.path.abspath(os.fsdecode(args[0]))
            if path not in reads['files']:
                reads['files'][path] = _path_state(path)
        elif event in ('os.listdir', 'os.scandir'):
            target = '.' if args[0] is None else args[0]
            if isinstance(target, int):
                reads['cacheable'] = False
            else:
                reads['directories'].add(os.path.abspath(os.fsdecode(target)))
        elif event == 'subprocess.Popen':
            reads['cacheable'] = reads['cacheable'] and _object_read_command(args[1])
        elif event in ('os.system', 'os.spawn', 'os.exec'):
            reads['cacheable'] = False
    except Exception:
        reads['cacheable'] = False


def _evidence_cache_identity(path, fresh, replay_plan_searches):
    plugin = LIB_DIR.parent.parent
    code = hashlib.sha256()
    for source in sorted([*plugin.glob('scripts/*.py'), *plugin.glob('scripts/lib/*.py'),
                          *plugin.glob('schema/*.json')]):
        code.update(str(source.relative_to(plugin)).encode() + b'\0' + source.read_bytes() + b'\0')
    return {'version': EVIDENCE_CACHE_VERSION, 'manifest': str(path), 'fresh': fresh,
            'replay_plan_searches': replay_plan_searches, 'code_sha256': code.hexdigest(),
            'environment': sorted([key, value] for key, value in os.environ.items()
                                  if key.startswith(('REV_', 'REVIEW_COUNCIL_')))}


def _evidence_cache_hit(cache, identity):
    try:
        entry = json.loads(Path(cache).read_text())
        if entry['identity'] != identity:
            return None
        for path, *binding in entry['files']:
            if _file_binding(path, _path_state(path)) != binding:
                return None
        for path, listing in entry['directories']:
            if _directory_binding(path) != listing:
                return None
        return entry['manifest_sha256']
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _evidence_cache_entry(identity, manifest_hash, reads):
    if not reads['cacheable']:
        return None
    files = []
    try:
        for path, opened in sorted(reads['files'].items()):
            if '__pycache__' in Path(path).parts:
                continue
            state = _path_state(path)
            if state != opened:
                return None
            files.append([path] + _file_binding(path, state))
        directories = [[path, _directory_binding(path)] for path in sorted(reads['directories'])]
    except OSError:
        return None
    return {'identity': identity, 'manifest_sha256': manifest_hash, 'files': files,
            'directories': directories}


def cached_validated_manifest(module, path, cache, *, fresh=False, replay_plan_searches=True):
    """Validate a manifest once per attempt for the in-run replays, exactly as the audit would.

    The entry binds the bytes of every file the validation opened and every directory it listed,
    so any changed input is validated again. Only a passing validation is kept; a cache fault
    falls back to validating.
    """
    def validate():
        return module.validated_manifest(
            path, fresh=fresh, replay_plan_searches=replay_plan_searches)

    if not hasattr(sys, 'addaudithook'):
        return validate()
    try:
        identity = _evidence_cache_identity(path, fresh, replay_plan_searches)
        lock = os.open(str(cache) + '.lock', os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return validate()
    try:
        # The seat's warm-up holds this while it validates; a replay waits for its entry.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            return validate()
        manifest_hash = _evidence_cache_hit(cache, identity)
        if manifest_hash is not None:
            raw = Path(path).read_bytes()
            if hashlib.sha256(raw).hexdigest() == manifest_hash:
                return module.expand_manifest(module.decode_json(raw)), manifest_hash
        if not _EVIDENCE_HOOK:
            sys.addaudithook(_evidence_read_event)
            _EVIDENCE_HOOK.append(True)
        reads = {'files': {}, 'directories': set(), 'cacheable': True}
        _EVIDENCE_READS.append(reads)
        try:
            manifest, manifest_hash = validate()
        finally:
            _EVIDENCE_READS.pop()
        entry = _evidence_cache_entry(identity, manifest_hash, reads)
        if entry is not None:
            with contextlib.suppress(OSError):
                publish(cache, entry)
        return manifest, manifest_hash
    finally:
        os.close(lock)


def evidence_cache(args):
    """Validate a seat's evidence into its attempt cache while the seat reads."""
    started = time.monotonic()
    try:
        prompt = Path(args.prompt).resolve()
        _, declared = evidence_manifest_declaration(prompt.read_text().splitlines())
        if declared is None:
            raise ValueError('the prompt declares no evidence manifest')
        load_evidence_manifest(Path(args.session).resolve(), declared, prompt,
                               Path(args.root).resolve(), cache=args.cache)
    except (AttributeError, ImportError, KeyError, OSError, TypeError, ValueError) as error:
        print(f'read audit evidence cache: not filled ({error})', file=sys.stderr)
        return 0
    print(f'read audit evidence cache: evidence validated in '
          f'{time.monotonic() - started:.0f} s', file=sys.stderr)
    return 0


def compiled_plan_search_command(cluster, module):
    return (module.plan_search_shell_command(cluster['search_contract'])
            + ' | head -' + str(SEARCH_RESULT_SENTINEL))


def assigned_plan_search_commands(manifest, seat, module):
    if manifest is None or manifest.get('phase') != 'plan':
        return set()
    assignment = manifest['assignments'][seat]
    assigned = set(assignment.get(
        'plan_clusters', [cluster['id'] for cluster in manifest['plan']['clusters']]))
    return {
        compiled_plan_search_command(cluster, module)
        for cluster in manifest['plan']['clusters']
        if cluster['id'] in assigned and cluster.get('search_proof') is None
    }


def validate_plan_prompt_binding(manifest, seat, prompt, module, *, text=None):
    if manifest is None or manifest.get('phase') != 'plan':
        return
    session = Path(manifest['session'])
    plan = manifest['plan']
    text = Path(prompt).read_text() if text is None else text
    plan_path = session / plan['artifact']
    lines = plan_path.read_text().splitlines()
    numbered = '\n'.join(f'{index:6d}\t{line}' for index, line in enumerate(lines, 1))
    required_once = [
        'Immutable plan snapshot SHA-256: ' + plan['sha256'],
        'The immutable snapshot is embedded below with source line numbers.',
        numbered,
    ]
    prepared_outputs = []
    assignment = manifest['assignments'][seat]
    first_call = plan_specialist_first_call_contract(manifest, seat, session)
    if first_call is not None:
        required_once.append(first_call)
    assigned = set(assignment.get('plan_clusters', [cluster['id'] for cluster in plan['clusters']]))
    for cluster in plan['clusters']:
        cluster_id = cluster['id']
        if cluster_id not in assigned:
            forbidden = [
                'Prepared cluster sibling search: ' + cluster_id + ' ',
                'Required cluster sibling search: ' + cluster_id + ' ',
                'Required cluster source: ' + cluster_id + ' ',
                'Prepared cluster search output: ' + cluster_id + ' ',
            ]
            if any(token in text for token in forbidden):
                raise ValueError('prompt contains an unassigned plan cluster')
            continue
        proof = cluster.get('search_proof')
        if proof is None:
            command = compiled_plan_search_command(cluster, module)
            required_once.append(
                'Required cluster sibling search: ' + cluster_id + ' run ' + command
                + ' from repository root; at most 80 result lines are accepted, and an 81st '
                + 'line invalidates proof.')
        else:
            body = (session / proof['artifact']).read_text()
            required_once.append(
                'Prepared cluster sibling search: ' + cluster_id + ' ' + proof['artifact']
                + ' SHA-256 ' + proof['sha256'])
            prepared_outputs.append((
                cluster_id, json.dumps(body, ensure_ascii=True, separators=(',', ':'))))
        for row in cluster['paths']:
            location = row['path']
            if row['line_start'] is not None:
                location += ':' + str(row['line_start'])
                if row['line_end'] != row['line_start']:
                    location += '-' + str(row['line_end'])
            required_once.append(
                'Required cluster source: ' + cluster_id + ' ' + location
                + ' resolution ' + row['resolution'] + ' field ' + row['field'])
    for row in module.plan_mandatory_source_windows(
            manifest, manifest['source_context']['seats'][seat]):
        required_once.append(
            'Mandatory cluster source window: ' + row['path'] + ':'
            + str(row['line_start']) + '-' + str(row['line_end']))
    output_prefix = 'Prepared cluster search output: '
    observed_outputs = [line for line in text.splitlines() if line.startswith(output_prefix)]
    bound_outputs = [output_prefix + cluster_id + ' ' + body
                     for cluster_id, body in prepared_outputs]
    legacy_outputs = [output_prefix + body for _, body in prepared_outputs]
    if sorted(observed_outputs) == sorted(bound_outputs):
        required_once.extend(bound_outputs)
    elif (len(set(legacy_outputs)) == len(legacy_outputs)
          and sorted(observed_outputs) == sorted(legacy_outputs)):
        # Historical prompts can bind unique raw tokens without rewriting their hashes.
        required_once.extend(legacy_outputs)
    else:
        raise ValueError('prompt omits or duplicates bound plan evidence')
    if any(not token or text.count(token) != 1 for token in required_once):
        raise ValueError('prompt omits or duplicates bound plan evidence')
    if first_call is not None:
        prompt_lines = text.splitlines()
        first_index = prompt_lines.index(first_call)
        competing = (
            'Prepared cluster sibling search:', 'Required cluster sibling search:',
            'Required cluster source:', 'Mandatory cluster source window:',
            'Assigned patch read mode:',
            'Canonical assigned patch:', 'Read the entire assigned patch',
            'Source context packet:', 'Required source segment ',
            'Evidence navigation index:',
        )
        competing_indices = [index for index, line in enumerate(prompt_lines)
                             if line.startswith(competing)]
        if competing_indices and first_index >= min(competing_indices):
            raise ValueError('plan specialist first-call contract is not first')


def validate_assignment_prompt_binding(manifest, seat, prompt_lines):
    if manifest is None:
        return
    assignment = manifest['assignments'][seat]
    required = (
        'Assigned scope: ' + assignment['scope'],
        'Assigned risk bundle: ' + assignment['bundle'],
        '## Your lens this round: ' + assignment['bundle'],
    )
    if any(prompt_lines.count(line) != 1 for line in required):
        raise ValueError('prompt omits or duplicates its assigned scope, bundle, or lens')
    if 'emphasis' in assignment:
        lines = [line for line in prompt_lines if line.startswith('Round emphasis:')]
        if lines != ['Round emphasis: ' + assignment['emphasis']]:
            raise ValueError('prompt omits, changes or duplicates its numeric emphasis')


def paths_opened_by_call(name, data, root):
    raw = []
    path = tool_path(data)
    if path is not None:
        raw.append(path)
    if name.lower() in SHELL_TOOLS:
        command = data.get('command')
        if isinstance(command, str):
            try:
                for part, _ in split_shell(unwrap_shell(command)):
                    raw.extend(path_candidates(command_words(part), root))
            except ValueError:
                pass
    paths = []
    for value in raw:
        try:
            target = resolved(value, root)
        except (OSError, ValueError):
            continue
        if target not in paths:
            paths.append(target)
    return paths


def read_limit_for_call(adapter, name, data, root, assigned_patch):
    if adapter != 'codex':
        return READ_LINES
    if assigned_patch is not None:
        try:
            patch = Path(assigned_patch).resolve()
        except (OSError, TypeError, ValueError):
            patch = None
        if patch is not None and patch in paths_opened_by_call(name, data, root):
            return CODEX_READ_LINES
    return CODEX_SOURCE_READ_LINES


def assigned_patch_path(manifest, seat, prompt_lines, root, session):
    if manifest is not None and seat in manifest.get('assignments', {}):
        raw_path = manifest['assignments'][seat].get('patch')
    else:
        prefix = 'Exact frozen assigned patch: '
        matches = [line[len(prefix):] for line in prompt_lines if line.startswith(prefix)]
        raw_path = matches[0] if len(matches) == 1 else None
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        path = resolved(raw_path, root)
    except (OSError, TypeError, ValueError):
        return None
    return path if path.parent == Path(session).resolve() else None


def complete_packet_read(name, data, packet, root):
    normalized = name.lower()
    if normalized in READ_TOOLS:
        raw_path = tool_path(data)
        if raw_path is None or any(key in data for key in (
                'offset', 'start_line', 'line_start', 'limit', 'line_limit', 'max_lines')):
            return False
        try:
            return resolved(raw_path, root) == packet
        except (OSError, ValueError):
            return False
    if normalized not in SHELL_TOOLS:
        return False
    command = data.get('command')
    if not isinstance(command, str):
        return False
    try:
        parts = split_shell(unwrap_shell(command))
        if len(parts) != 1 or parts[0][1] != '':
            return False
        words = command_words(parts[0][0])
        if not words or Path(words[0]).name != 'cat':
            return False
        return (repository_file_candidates(words, root, packet.parent) == []
                and paths_opened_by_call(name, data, root) == [packet])
    except (OSError, ValueError):
        return False


def partial_whole_read(name, data, root, session):
    """Return the violation and path of a native call that cannot credit a whole-read artifact."""
    raw_path = tool_path(data)
    if name.lower() not in READ_TOOLS | SEARCH_TOOLS or raw_path is None:
        return None
    target = resolved(raw_path, root)
    if target.parent != session or complete_packet_read(name, data, target, root):
        return None
    if PATCH_CHUNK_NAME.fullmatch(target.name):
        found = violation('partial-patch-chunk', name)
    elif SOURCE_PACKET_NAME.fullmatch(target.name):
        found = violation('partial-source-packet', name)
    elif SOURCE_SEGMENT_NAME.fullmatch(target.name):
        found = violation('partial-required-source-segment', name)
    else:
        return None
    return found, target


def read_gate_header(prompt, session):
    """Return a seat's whole-read evidence in manifest order, for the call-time read gate."""
    prompt = Path(prompt).resolve()
    session = Path(session).resolve()
    _, manifest_hash = evidence_manifest_declaration(prompt.read_text().splitlines())
    if manifest_hash is None:
        raise ValueError('the prompt declares no evidence manifest')
    matches = [path for path in session.glob('r*-evidence.manifest.json')
               if path.is_file() and digest(path) == manifest_hash]
    if len(matches) != 1:
        raise ValueError('evidence manifest hash does not resolve uniquely')
    manifest = json.loads(matches[0].read_text())
    prefix = 'r' + manifest['label'] + '-'
    if not prompt.name.startswith(prefix) or not prompt.name.endswith('.prompt.md'):
        raise ValueError('prompt name does not identify manifest seat')
    seat = prompt.name[len(prefix):-len('.prompt.md')]
    assignment = manifest['assignments'][seat]
    context = manifest['source_context']['seats'][seat]
    chunks = (manifest['patch_sets'][assignment['patch_set']]['chunks']
              if assignment['patch_read_mode'] == 'chunks' else [])
    module = _load_evidence_module()
    return {
        'gate': READ_GATE_VERSION,
        'chunks': [str(session / row['artifact']) for row in chunks],
        'packets': [str(session / shard['artifact']) for shard in context['shards']],
        'segments': [str(session / segment['artifact'])
                     for required in context['required_source_ranges']
                     for segment in required['segments']],
        'index': str(session / f"r{manifest['label']}-evidence.md"),
        'proof_batch': module.read_batch_limit('claude'),
        'segment_batch': module.source_segment_batch_limit('claude'),
    }


def read_gate_init(args):
    """Start an attempt's read-gate state: the evidence order, and no credited read yet."""
    try:
        header = read_gate_header(args.prompt, args.session)
    except (AttributeError, ImportError, KeyError, OSError, TypeError, ValueError) as error:
        print(f'read gate off: {error}', file=sys.stderr)
        return 1
    publish(args.state, header)
    return 0


def read_gate_state(path):
    """Return the gate header and its credits, (path, call id) in order, or None to fail open."""
    try:
        lines = Path(path).read_bytes().split(b'\n')
        rows = [json.loads(line) for line in lines[:-1]]
    except (OSError, ValueError):
        return None
    if (lines[-1] or not rows or not isinstance(rows[0], dict)
            or rows[0].get('gate') != READ_GATE_VERSION):
        return None
    credits = []
    for row in rows[1:]:
        if not isinstance(row, dict) or not isinstance(row.get('credit'), str):
            return None
        credits.append((row['credit'], row.get('id')))
    return rows[0], credits


def read_gate_append(path, row):
    # One O_APPEND write per row; no O_CREAT, so a missing state stays missing and the gate open.
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        os.write(descriptor, (json.dumps(row, sort_keys=True, separators=(',', ':')) + '\n').encode())
    finally:
        os.close(descriptor)


def proof_kind(name, data, target, header, root):
    """Classify a call as the ordered proof read the audit paces: a chunk, segment or index read."""
    if name.lower() not in READ_TOOLS or target is None:
        return None
    path = str(target)
    if path in header['chunks'] or path in header['segments']:
        if not complete_packet_read(name, data, target, root):
            return None
        return 'chunk' if path in header['chunks'] else 'segment'
    if path == header['index'] and (
            complete_packet_read(name, data, target, root) or bounded_complete_index_read(
                name, data, target, root, file_line_count(target))):
        return 'index'
    return None


def claude_turn(raw, call_id):
    """Return the earlier calls of the stream turn holding `call_id`, with their outputs.

    Reads back from the end of the stream only as far as that turn's start. None when the call is
    not in the stream yet.
    """
    if not isinstance(call_id, str) or not call_id:
        return None
    with open(raw, 'rb') as stream:
        end = stream.seek(0, os.SEEK_END)
        span = 1 << 18
        while True:
            start = max(0, end - span)
            stream.seek(start)
            lines = stream.read(end - start).split(b'\n')[1 if start else 0:-1]
            events = [json.loads(line) for line in lines if line.strip()]
            outputs = {}
            for event in events:
                for output_id, success, value, non_execution in extract_outputs('claude', event):
                    outputs[output_id] = {'success': success, 'value': value,
                                          'non_execution': non_execution}
            turn, calls, bounded = None, [], False
            for event in events:
                if event.get('type') != 'assistant':
                    continue
                message = event.get('message') or {}
                if message.get('id') != turn:
                    bounded = turn is not None or start == 0
                    turn, calls = message.get('id'), []
                for block in message.get('content') or []:
                    if not isinstance(block, dict) or block.get('type') != 'tool_use':
                        continue
                    if block.get('id') == call_id:
                        if bounded:
                            return [(row.get('id'), row.get('name', ''), row.get('input') or {},
                                     outputs.get(row.get('id'))) for row in calls]
                        break
                    calls.append(block)
            if start == 0:
                return None
            span *= 4


def read_gate_credits(raw, header, rows, root, session, complete):
    """Return the audit's credit per gated read, {path: call id}, its voided calls and the stream.

    The audit voids every call of a turn whose output passes OUTPUT_BYTES without an exempt shape,
    assessing again while that voids a new credit (`assessed`); the next read of that file then
    earns the credit. Only settled turns are judged, never the turn of the stream's last call nor
    one holding a read the audit may credit that the gate has no credit for, so the gate voids no
    credit the audit keeps.
    """
    calls, outputs = {}, {}
    for number, line in enumerate(Path(raw).read_bytes().split(b'\n')[:-1], 1):
        if not line.strip():
            continue
        event = json.loads(line)
        turn = (event.get('turn_id') or event.get('turnId') or event.get('message_id')
                or (event.get('message') or {}).get('id') or f'event-{number}')
        for call_id, name, data in extract_calls('claude', event):
            calls.setdefault(call_id, (name, data, str(turn)))
        for call_id, success, value, non_execution in extract_outputs('claude', event):
            if call_id in calls:
                outputs.setdefault(call_id, {'success': success, 'value': value,
                                             'bytes': output_bytes(value),
                                             'non_execution': non_execution})
    for call_id in [call_id for call_id, (name, data, _) in calls.items() if call_id in outputs
                    and claude_nonexecuted_exploration('claude', name, data, outputs[call_id])]:
        del calls[call_id], outputs[call_id]
    if any(call_id is None for _, call_id in rows):
        first = {}
        for path, call_id in rows:
            first.setdefault(path, call_id)
        return first, set(), calls, outputs
    credited_by = {}
    for path, call_id in rows:
        credited_by.setdefault(call_id, path)
    turns = {}
    for call_id, (_, _, turn) in calls.items():
        turns.setdefault(turn, []).append(call_id)

    def unrecorded(call_id):
        name, data, _ = calls[call_id]
        path, output = tool_path(data), outputs.get(call_id)
        return (call_id not in credited_by and path is not None and output is not None
                and output['success']
                and proof_kind(name, data, resolved(path, root), header, root) is not None)

    open_turn = calls[next(reversed(calls))][2] if calls else None
    judged = [turn for turn, call_ids in turns.items()
              if turn != open_turn and not any(map(unrecorded, call_ids))]
    voided = set()
    while True:
        seen, proofs, segments, credited = set(), set(), set(), set()
        for call_id in calls:
            path = credited_by.get(call_id)
            if path is None or call_id in voided:
                continue
            if path in header['chunks'] or path in header['segments']:
                if path in seen:
                    continue
                seen.add(path)
            credited.add(call_id)
            if path not in header['packets']:
                proofs.add(call_id)
            if path in header['segments']:
                segments.add(call_id)
        rejected = set()
        for turn in judged:
            output_calls = [call_id for call_id in turns[turn] if call_id in outputs]
            size = sum(outputs[call_id]['bytes'] for call_id in output_calls)
            if (size <= OUTPUT_BYTES
                    or (len(output_calls) == 1 and byte_exempt(
                        *calls[output_calls[0]][:2], root, session, complete))
                    or ordered_proof_turn_exempt(header['proof_batch'], output_calls, proofs, size)
                    or source_only_segment_turn('claude', turns[turn], outputs, segments,
                                                header['segment_batch'])):
                continue
            rejected.update(turns[turn])
        if not rejected & credited:
            break
        voided |= rejected & credited
    kept = {}
    for call_id in [*calls, *credited_by]:
        if call_id in credited_by and call_id not in voided:
            kept.setdefault(credited_by[call_id], call_id)
    return kept, voided | rejected, calls, outputs


def stream_requested(calls, outputs, voided, paths, root):
    """Whether a call names one of `paths` and is still pending, or ran and was not voided."""
    wanted = set(paths)
    for call_id, (_, data, _) in calls.items():
        path, output = tool_path(data), outputs.get(call_id)
        if (path is not None and str(resolved(path, root)) in wanted
                and (output is None or (output['success'] and call_id not in voided))):
            return True
    return False


def next_required_read(header, credited):
    items = [*header['chunks'], *header['packets'], *header['segments'], header['index']]
    following = next((item for item in items if item not in credited), None)
    return f'; read {following} next' if following else ''


def read_gate_reason(args, name, data, call_id, root, complete=None):
    """Return the violation and remedy for a call the audit cannot credit in order, else None.

    The gate fails open: without its state, the call's stream turn or a definite gap, the call is
    allowed and the post-run audit decides as it would without the gate.
    """
    if not getattr(args, 'gate', None) or not getattr(args, 'raw', None):
        return None
    state = read_gate_state(args.gate)
    if state is None:
        return None
    header, rows = state
    raw_path = tool_path(data)
    target = resolved(raw_path, root) if raw_path is not None else None
    kind = proof_kind(name, data, target, header, root)
    turn = claude_turn(args.raw, call_id)
    if kind is None and not turn:
        return None
    credited, voided, calls, outputs = read_gate_credits(
        args.raw, header, rows, root, Path(args.session).resolve(), complete)
    turn_ids = {row[0] for row in turn or []}
    kinds = []
    seen = {path for path, credit in credited.items() if credit not in turn_ids}
    for _, prior_name, prior_data, output in turn or []:
        if output is not None and claude_nonexecuted_exploration(
                'claude', prior_name, prior_data, output):
            continue
        prior_path = tool_path(prior_data)
        prior_target = resolved(prior_path, root) if prior_path is not None else None
        prior_kind = proof_kind(prior_name, prior_data, prior_target, header, root)
        if output is not None and not output['success']:
            prior_kind = None
        if prior_kind in ('chunk', 'segment'):
            if str(prior_target) in seen:
                prior_kind = None
            seen.add(str(prior_target))
        kinds.append(prior_kind)
    # The audit credits a chunk or segment once and only advises on a repeat, which is no proof read.
    if kind in ('chunk', 'segment') and str(target) in seen:
        kind = None
    if kind in ('chunk', 'segment'):
        chunk = kind == 'chunk'
        sequence = header['chunks'] if chunk else header['segments']
        gaps = [path for path in sequence[:sequence.index(str(target))] if path not in credited]
        if gaps and not stream_requested(calls, outputs, voided, gaps, root):
            return (violation('reordered-patch-chunks' if chunk
                              else 'reordered-required-source-segments', name),
                    f'read {gaps[0]} next, then continue in prompt order')
    if turn is None or any(credit is None for _, credit in rows):
        return None
    proofs = sum(prior in PROOF_KINDS for prior in kinds)
    if kind is not None:
        source_only = kind == 'segment' and all(prior == 'segment' for prior in kinds) \
            and len(kinds) + 1 <= header['segment_batch']
        if proofs + 1 > header['proof_batch'] and not source_only:
            return (violation('evidence-proof-batch-too-large', name),
                    f'this turn already holds {proofs} ordered proof reads; read {target} in a'
                    ' later turn')
    elif proofs > header['proof_batch']:
        return (violation('evidence-proof-batch-too-large', name),
                f'this turn holds {proofs} required source segment reads, which must be its only'
                ' calls; make this call in a later turn' + next_required_read(header, credited))
    return None


def read_gate_credit(args, event, name, data, root):
    """Record a delivered whole read that the audit would credit, from PostToolUse."""
    if not getattr(args, 'gate', None) or name.lower() not in READ_TOOLS:
        return
    state = read_gate_state(args.gate)
    if state is None:
        return
    header = state[0]
    target = resolved(tool_path(data), root)
    kind = proof_kind(name, data, target, header, root)
    if (kind is None and str(target) in header['packets']
            and complete_packet_read(name, data, target, root)):
        kind = 'packet'
    if kind is None:
        return
    visible, _ = claude_hook_output(name, event.get('tool_response'))
    if kind == 'segment' and len(visible.encode()) > OUTPUT_BYTES:
        return
    if delivered_matches_bytes('claude', name, visible, target.read_bytes(), 1):
        read_gate_append(args.gate, {'credit': str(target), 'id': event.get('tool_use_id')})


def line_range_bytes(path, start, end, cache=None):
    _, lines = cached_file(path, cache)
    return byte_range_lines(lines, start, end)


def byte_range(raw, start, end):
    return byte_range_lines(split_lf_lines(raw), start, end)


def split_lf_lines(raw):
    parts = raw.split(b'\n')
    return [part + b'\n' for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def split_lf_text(text, keepends=False):
    parts = text.split('\n')
    if keepends:
        return [part + '\n' for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    return parts[:-1] + ([parts[-1]] if parts[-1] else [])


def byte_range_lines(lines, start, end):
    if end < start:
        return b''
    return b''.join(lines[start - 1:end])


def strip_number_prefixes(text, start, separator):
    cleaned = []
    for index, line in enumerate(split_lf_text(text, keepends=True), start):
        prefix = str(index) + separator
        cleaned.append(line[len(prefix):] if line.startswith(prefix) else line)
    return ''.join(cleaned)


def delivered_matches(adapter, name, output, path, start, end, cache=None):
    return delivered_matches_bytes(
        adapter, name, output, line_range_bytes(path, start, end, cache), start)


def delivered_matches_bytes(adapter, name, output, expected, start):
    text = output_text(output)
    if text is None:
        return False
    if adapter == 'cursor-sdk':
        return text.encode('utf-8') == expected
    if adapter in ('claude', 'agent') and name.lower() in READ_TOOLS \
            and expected == b'' and text == CLAUDE_EMPTY_READ:
        return True
    candidates = [text]
    normalized = []
    if name.lower() in READ_TOOLS:
        expected_lines = len(split_lf_lines(expected))
        delivered_lines = len(split_lf_text(text))
        if adapter == 'grok':
            grok_omitted_terminal_blank = (
                expected.endswith(b'\n\n') and delivered_lines + 1 == expected_lines)
            if delivered_lines == expected_lines or grok_omitted_terminal_blank:
                normalized.append(strip_number_prefixes(text, start, '→'))
        elif adapter in ('claude', 'agent'):
            rendered = [text]
            final_prefix = str(start + expected_lines - 1) + '\t'
            if expected.endswith(b'\n\n') and text.endswith(final_prefix):
                rendered.append(text + '\n')
            for candidate in rendered:
                if len(split_lf_text(candidate)) in (expected_lines, expected_lines + 1):
                    normalized.append(strip_number_prefixes(candidate, start, '\t'))
        candidates.extend(normalized)
        if adapter == 'grok' or not expected.endswith(b'\n\n'):
            candidates.extend(candidate + '\n' for candidate in list(candidates))
    expected_variants = (
        (expected, re.sub(rb'\r+\n', b'\n', expected)) if adapter == 'agy' else (expected,)
    )
    return any(candidate.encode() in expected_variants for candidate in candidates)


def delivered_matches_source_ranges(adapter, name, output, ranges, root, cache=None):
    if not ranges:
        return False
    expected = b''.join(line_range_bytes(
        Path(root) / row['path'], row['line_start'], row['line_end'], cache)
                         for row in ranges)
    return delivered_matches_bytes(adapter, name, output, expected,
                                   ranges[0]['line_start'])


def manifest_blob(repository, row, cache):
    tree = row['blob_tree']
    oid = row['blob_oid']
    path = row['path']
    key = (tree, oid, path, row['blob_mode'])
    if key in cache:
        return cache[key]
    listed = repository.git('ls-tree', '-z', tree, '--', path)
    records = [record for record in listed.split(b'\0') if record]
    if len(records) != 1:
        raise ValueError('required source tree path is ambiguous')
    header, listed_path = records[0].split(b'\t', 1)
    mode, kind, listed_oid = header.decode().split()
    if (listed_path.decode() != path or mode != row['blob_mode'] or kind != 'blob'
            or listed_oid != oid):
        raise ValueError('required source blob identity mismatch')
    raw = repository.git('cat-file', 'blob', oid)
    cache[key] = raw, split_lf_lines(raw)
    return cache[key]


def regular_file_bytes(path, *, single_link=False):
    """Open resolved components without following a late symlink or blocking on a FIFO."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError('reader path must be absolute')
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
        with os.fdopen(descriptor, 'rb') as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or (single_link and metadata.st_nlink != 1):
                raise ValueError('reader target is not a regular file')
            return stream.read()
    finally:
        os.close(directory)


def parse_required_post_index_source_target(prompt_lines):
    prefix = 'Required post-index original-source target: '
    rows = [line[len(prefix):] for line in prompt_lines if line.startswith(prefix)]
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError('review prompt has multiple required post-index source targets')
    match = re.fullmatch(
        r'(.+):([1-9][0-9]*)-([1-9][0-9]*) tree ([0-9a-f]{40}|[0-9a-f]{64}) '
        r'blob ([0-9a-f]{40}|[0-9a-f]{64}) content SHA-256 ([0-9a-f]{64}) reasons (.+)',
        rows[0])
    if match is None:
        raise ValueError('required post-index source target is malformed')
    path, start, end, tree, blob, content_sha256, reasons = match.groups()
    relative = Path(path)
    if (relative.is_absolute() or '\\' in path or relative.as_posix() != path
            or not path or any(part in ('', '.', '..') for part in relative.parts)):
        raise ValueError('required post-index source target path is not repository-relative')
    try:
        reasons = json.loads(reasons)
    except json.JSONDecodeError as error:
        raise ValueError('required post-index source target reasons are malformed') from error
    if not isinstance(reasons, list) or any(not isinstance(item, str) for item in reasons):
        raise ValueError('required post-index source target reasons are malformed')
    return {
        'path': path,
        'line_start': int(start),
        'line_end': int(end),
        'blob_tree': tree,
        'blob_oid': blob,
        'content_sha256': content_sha256,
        'reasons': reasons,
    }


def validate_required_post_index_source_target(target, root):
    if target is None:
        return None
    root = Path(root).resolve()
    path = root / target['path']
    if not inside(resolved(path, root), [root]):
        raise ValueError('required post-index source target escapes the repository')
    raw = regular_file_bytes(path.absolute())
    lines = split_lf_lines(raw)
    start, end = target['line_start'], target['line_end']
    if end < start or end > len(lines):
        raise ValueError('required post-index source target range is unavailable')
    content = byte_range_lines(lines, start, end)
    if hashlib.sha256(content).hexdigest() != target['content_sha256']:
        raise ValueError('required post-index source target content changed')
    return target


def required_evidence_index_path(prompt_lines, session):
    prefix = 'Evidence navigation index: '
    rows = [line[len(prefix):] for line in prompt_lines if line.startswith(prefix)]
    if len(rows) != 1:
        raise ValueError('required source target must name one evidence navigation index')
    session = Path(session).resolve()
    index = resolved(rows[0], session)
    if (index.parent != session or not re.fullmatch(r'r[0-9A-Za-z._-]+-evidence\.md',
                                                    index.name)):
        raise ValueError('evidence navigation index is outside the review session')
    regular_file_bytes(index)
    return index


def evidence_index_call_matches(adapter, name, data, output, path, root):
    if path not in paths_opened_by_call(name, data, root):
        return False
    total_lines = file_line_count(path)
    complete = (complete_packet_read(name, data, path, root)
                or bounded_complete_index_read(name, data, path, root, total_lines))
    return complete and delivered_matches(adapter, name, output, path, 1, total_lines)


class CouncilReaderContext:
    """One initialized controller boundary for callback reads and exact audit replay."""

    def __init__(self, root, session, prompt, deps=None, manifest=None, manifest_sha256=None,
                 seat=None, *, evidence=None, prompt_sha256=None):
        self.root = Path(root).resolve()
        self.session = Path(session).resolve()
        self.prompt = Path(prompt).resolve()
        self.prompt_raw = regular_file_bytes(self.prompt, single_link=True)
        self.prompt_sha256 = hashlib.sha256(self.prompt_raw).hexdigest()
        self.prompt_text = self.prompt_raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        if prompt_sha256 is not None and prompt_sha256 != self.prompt_sha256:
            raise ValueError('reader prompt binding mismatch')
        self.manifest_path = Path(manifest).resolve() if manifest else None
        self.manifest = None
        self.manifest_sha256 = None
        self.seat = None
        self.repository = None
        declared, declared_hash = evidence_manifest_declaration(self.prompt_text.splitlines())
        if declared:
            if self.manifest_path is None or declared_hash != manifest_sha256:
                raise ValueError('reader manifest binding mismatch')
            raw_manifest = regular_file_bytes(self.manifest_path)
            if hashlib.sha256(raw_manifest).hexdigest() != manifest_sha256:
                raise ValueError('reader manifest changed')
            # Replay the frozen online audit contract instead of resnapshotting mutable source.
            loaded = evidence or load_evidence_manifest(
                self.session, manifest_sha256, self.prompt, self.root,
                replay_plan_searches=False)
            self.manifest, self.manifest_sha256, self.seat, self.repository = loaded
            if (self.manifest_sha256 != manifest_sha256 or self.seat != seat
                    or self.manifest_path != self.session / (
                        'r' + self.manifest['label'] + '-evidence.manifest.json')):
                raise ValueError('reader assignment binding mismatch')
            validate_seat_prompt(self.manifest, manifest_sha256, seat,
                                 self.prompt, self.root, self.session, text=self.prompt_text)
        elif any(value is not None for value in (manifest, manifest_sha256, seat)):
            raise ValueError('reader has unexpected evidence binding')
        if deps is None and self.manifest is not None:
            deps = (self.manifest.get('dependency_view') or {}).get('path')
        self.dependency = Path(deps).resolve() if deps else None
        self.roots = allowed_roots(self.root, self.session, deps)
        self.authorized, self.complete = prompt_permissions(
            self.prompt, self.root, self.session, text=self.prompt_text)
        self.single_link_paths = {self.prompt}
        if self.manifest is not None:
            self.single_link_paths.update(
                path for path in self.authorized if path.parent == self.session and (
                    PATCH_CHUNK_NAME.fullmatch(path.name) or SOURCE_SEGMENT_NAME.fullmatch(path.name)))
            if self.manifest.get('phase') == 'plan':
                self.single_link_paths.add(self.session / self.manifest['plan']['artifact'])
        self.cache = {self.prompt: (self.prompt_raw, split_lf_lines(self.prompt_raw))}
        self.entries = self.repository.entries(self.manifest['snapshot_tree']) \
            if self.repository is not None else {}
        for path in self.authorized:
            if path.parent != self.session or path == self.prompt:
                continue
            raw = regular_file_bytes(path, single_link=path in self.single_link_paths)
            expected = (self.manifest or {}).get('artifacts', {}).get(path.name)
            if expected is not None and hashlib.sha256(raw).hexdigest() != expected['sha256']:
                raise ValueError('reader artifact changed')
            self.cache[path] = raw, split_lf_lines(raw)

    def read(self, request):
        request = cursor_read_request(request)
        if hashlib.sha256(regular_file_bytes(
                self.prompt, single_link=True)).hexdigest() != self.prompt_sha256:
            raise ValueError('reader prompt changed')
        if self.manifest_path is not None and hashlib.sha256(
                regular_file_bytes(self.manifest_path)).hexdigest() != self.manifest_sha256:
            raise ValueError('reader manifest changed')
        target = resolved(request['path'], self.root)
        canonical_request = dict(request, path=str(target))
        failures = validate_call('read_file', canonical_request, self.roots, self.root, self.session,
                                 self.authorized, self.complete, self.cache, self.dependency,
                                 target=target)
        if failures:
            raise ValueError('reader authorization refused')
        lexical = Path(os.path.expandvars(os.path.expanduser(request['path'])))
        lexical = lexical if lexical.is_absolute() else self.root / lexical
        dependency = self.dependency is not None and (
            inside(lexical, [self.dependency]) or inside(target, [
                path for path in self.roots if path != self.root and path != self.session]))
        if lexical != target and not dependency and target not in self.authorized:
            raise ValueError('reader mutable path alias')
        source = 'dependency' if dependency else 'context'
        entry = None
        if target not in self.authorized and inside(target, [self.root]) and not dependency \
                and not inside(target, [self.session]) and self.repository is not None:
            entry = self.entries.get(target.relative_to(self.root).as_posix())
            if entry is None or entry[0] not in ('100644', '100755'):
                raise ValueError('reader target is not frozen source')
            source = 'snapshot'
            if target not in self.cache:
                raw = self.repository.blob(entry)
                self.cache[target] = raw, split_lf_lines(raw)
        elif target in self.authorized:
            source = 'artifact'
        if source != 'snapshot':
            raw = regular_file_bytes(target, single_link=target in self.single_link_paths)
            if target in self.cache and raw != self.cache[target][0]:
                raise ValueError('reader context changed')
            self.cache[target] = raw, split_lf_lines(raw)
        raw, lines = self.cache[target]
        content = byte_range_lines(lines, request['offset'], request['offset'] + request['limit'] - 1) \
            if 'offset' in request else raw
        if len(content) > OUTPUT_BYTES and not byte_exempt(
                'read_file', canonical_request, self.root, self.session, self.complete, target=target):
            raise ValueError('reader output exceeds byte limit')
        text = content.decode('utf-8')
        metadata = {
            'input': dict(request), 'path': str(target), 'source': source,
            'text_sha256': hashlib.sha256(content).hexdigest(),
            'prompt_sha256': self.prompt_sha256, 'manifest_sha256': self.manifest_sha256,
            'seat': self.seat,
        }
        if entry is not None:
            metadata.update(snapshot_tree=self.manifest['snapshot_tree'], blob_oid=entry[1])
        return {'text': text, 'meta': metadata}


def target_file_candidates(words, target, root):
    found = []
    for candidate in path_candidates(words, root):
        try:
            path = resolved(candidate, root)
        except (OSError, ValueError):
            continue
        if path == target:
            found.append(path)
        elif path.is_file():
            found.append(path)
    return found


def shell_target_ranges(command, target, root, total_lines=None):
    """Return bounded line ranges selected from one exact non-repository artifact."""
    try:
        parts = split_shell(unwrap_shell(command))
        parsed = [(command_words(part), separator) for part, separator in parts]
    except ValueError:
        return []
    pipelines = []
    current = []
    for words, separator in parsed:
        current.append(words)
        if separator != '|':
            pipelines.append(current)
            current = []
    if current:
        pipelines.append(current)
    if total_lines is None:
        total_lines = file_line_count(target)
    ranges = []
    transparent = {'cat'}
    direct = {'cat', 'less', 'more', 'nl', 'bat', 'strings', 'xxd', 'od', 'sed', 'head', 'tail'}
    for pipeline in pipelines:
        for position, words in enumerate(pipeline):
            if not words or Path(words[0]).name not in direct:
                continue
            files = target_file_candidates(words, target, root)
            if files != [target]:
                continue
            name = Path(words[0]).name
            selected = limiter_range(words, total_lines) if len(pipeline) == 1 else None
            if selected is None and name in transparent and position == 0 and len(pipeline) == 2:
                selected = limiter_range(pipeline[1], total_lines)
            if selected is None:
                continue
            start, end = selected
            if total_lines == 0:
                ranges.append((1, 0))
            else:
                start = max(1, start)
                end = min(total_lines, end)
                if start <= end:
                    ranges.append((start, end))
    return ranges


def assigned_patch_ranges_for_call(name, data, patch, root, total_lines):
    normalized = name.lower()
    if normalized in READ_TOOLS:
        raw_path = tool_path(data)
        if raw_path is None:
            return []
        try:
            if resolved(raw_path, root) != patch:
                return []
            offset = next((data[key] for key in ('offset', 'start_line', 'line_start') if key in data), None)
            limit = next((data[key] for key in ('limit', 'line_limit', 'max_lines') if key in data), None)
            start = 1 if offset is None else int(offset)
            if start < 1:
                return []
            if not total_lines:
                return [(1, 0)]
            # An offset past the file stays inverted so the caller can reject it.
            end = total_lines if limit is None else min(total_lines, start + int(limit) - 1)
            return [(start, end)]
        except (OSError, TypeError, ValueError):
            return []
    if normalized in SHELL_TOOLS:
        command = data.get('command')
        if isinstance(command, str):
            return shell_target_ranges(command, patch, root, total_lines)
    return []


def bounded_index_ranges(name, data, path, root, total_lines):
    """Return bounded single-command line ranges read from `path`."""
    if name.lower() in SHELL_TOOLS:
        try:
            parts = split_shell(unwrap_shell(data.get('command', '')))
            if len(parts) != 1 or parts[0][1]:
                return []
        except (TypeError, ValueError):
            return []
    return assigned_patch_ranges_for_call(name, data, path, root, total_lines)


def bounded_complete_index_read(name, data, path, root, total_lines):
    ranges = bounded_index_ranges(name, data, path, root, total_lines)
    if total_lines == 0:
        return complete_packet_read(name, data, path, root)
    return ranges == [(1, total_lines)]


def evidence_index_call_range(adapter, name, data, output, path, root, total_lines, cache=None):
    """Return verified `(start, end)` range read from `path` in one call, or `[]`."""
    if path not in paths_opened_by_call(name, data, root):
        return []
    if complete_packet_read(name, data, path, root):
        if delivered_matches(adapter, name, output, path, 1, total_lines, cache):
            return [(1, total_lines)] if total_lines > 0 else [(0, 0)]
        return []
    if total_lines == 0:
        return []
    ranges = bounded_index_ranges(name, data, path, root, total_lines)
    if len(ranges) != 1:
        return []
    start, end = ranges[0]
    if end < start or not delivered_matches(adapter, name, output, path, start, end, cache):
        return []
    return [(start, end)]


def collect_evidence_index_reads(adapter, calls, outputs, blocked, evidence_index, root,
                                 cache=None):
    """Return paced calls, byte-verified calls, the completion call, and missing ranges."""
    total_lines = file_line_count(evidence_index, cache)
    paced_calls = set()
    verified_calls = set()
    covered = []
    complete_call = None
    for call_id, (name, data, _) in calls.items():
        output = outputs.get(call_id)
        if output is None or not output['success']:
            continue
        matched = evidence_index_call_range(
            adapter, name, data, output['value'], evidence_index, root, total_lines, cache)
        if not matched:
            continue
        paced_calls.add(call_id)
        if call_id in blocked:
            continue
        verified_calls.add(call_id)
        if total_lines == 0:
            if complete_call is None:
                complete_call = call_id
            continue
        covered.extend(matched)
        if complete_call is None and ranges_cover_file(covered, total_lines):
            complete_call = call_id
    return paced_calls, verified_calls, complete_call, uncovered_ranges(covered, total_lines)


def post_index_ranges(calls, verified_call_ranges, index_complete_call):
    """Return sorted unique source ranges read after `index_complete_call` in a later turn."""
    if index_complete_call is None:
        return []
    call_positions = {call_id: position for position, call_id in enumerate(calls)}
    index_position = call_positions[index_complete_call]
    index_turn = calls[index_complete_call][2]
    ranges = [
        {key: row[key] for key in ('path', 'line_start', 'line_end', 'origin')}
        for call_id, rows in verified_call_ranges.items()
        if call_positions[call_id] > index_position and calls[call_id][2] != index_turn
        for row in rows
    ]
    return sorted(
        {tuple(row.items()): row for row in ranges}.values(),
        key=lambda row: (row['path'], row['line_start'], row['line_end'], row['origin']),
    )


def plan_specialist_primary(manifest, seat, session):
    """Return the schema-4 specialist's mandatory first artifact and read mode."""
    assignment = manifest['assignments'][seat]
    if assignment['patch_bytes']:
        if assignment['patch_read_mode'] == 'chunks':
            chunks = manifest['patch_sets'][assignment['patch_set']]['chunks']
            if not chunks:
                raise ValueError('chunked plan patch has no primary chunk')
            return session / chunks[0]['artifact'], 'full', None
        limit = CODEX_READ_LINES if assignment['adapter'] == 'codex' else READ_LINES
        return Path(assignment['patch']), 'window', min(limit, assignment['patch_lines'])
    patch_name = Path(assignment['patch']).name
    candidates = [name for name in assignment['required_artifacts'] if name != patch_name]
    artifact = candidates[0] if candidates else manifest['plan']['common_artifacts'][0]
    return session / artifact, 'full', None


def plan_specialist_first_call_contract(manifest, seat, session):
    """Return the exact first-call instruction bound into a schema-4 plan prompt."""
    if (manifest.get('schema_version') != 4 or manifest.get('phase') != 'plan'
            or seat == manifest.get('mechanical_owner')):
        return None
    assignment = manifest['assignments'][seat]
    primary, mode, window_end = plan_specialist_primary(manifest, seat, Path(session))
    if assignment['adapter'] in ('codex', 'agy'):
        if mode == 'window':
            action = "run sed -n '1," + str(window_end) + "p' " + shlex.quote(str(primary))
        else:
            action = 'run ' + shlex.join(['cat', '--', str(primary)])
    else:
        tool = ('Read' if assignment['adapter'] in ('agent', 'claude', 'cursor-agent') else
                'council_read' if assignment['adapter'] == 'cursor-sdk' else 'read_file')
        if mode == 'window':
            action = ('use ' + tool + ' with offset 1 and limit ' + str(READ_LINES)
                      + ' on ' + str(primary))
        else:
            action = 'use ' + tool + ' to read ' + str(primary) + ' in full'
    return ('Plan specialist first-call contract: ' + action
            + ' as exactly one native primary-artifact read. Do not run a directory command, '
            + 'search, or compound shell command before or with this read.')


def exact_single_shell_read(data, primary, mode, window_end, root):
    command = data.get('command')
    if not isinstance(command, str):
        return False
    try:
        parts = split_shell(unwrap_shell(command))
        if len(parts) != 1 or parts[0][1] != '':
            return False
        words = command_words(parts[0][0])
        expected = (['cat', '--', str(primary)] if mode == 'full' else
                    ['sed', '-n', f'1,{window_end}p', str(primary)])
        if len(words) != len(expected) or Path(words[0]).name != expected[0] \
                or words[1:-1] != expected[1:-1]:
            return False
        return resolved(words[-1], root) == resolved(primary, root)
    except (OSError, TypeError, ValueError):
        return False


def exact_native_first_read(adapter, name, data, primary, mode, window_end, root):
    normalized = name.lower()
    if adapter in ('codex', 'agy'):
        return normalized in SHELL_TOOLS \
            and exact_single_shell_read(data, primary, mode, window_end, root)
    expected_tool = 'read' if adapter in ('claude', 'agent', 'cursor-agent') else 'read_file'
    if normalized != expected_tool:
        return False
    raw_path = tool_path(data)
    try:
        if raw_path is None or resolved(raw_path, root) != resolved(primary, root):
            return False
    except (OSError, ValueError):
        return False
    bounds = ('offset', 'start_line', 'line_start', 'limit', 'line_limit', 'max_lines')
    if mode == 'full':
        return not any(key in data for key in bounds)
    try:
        offset = next(data[key] for key in ('offset', 'start_line', 'line_start') if key in data)
        limit = next(data[key] for key in ('limit', 'line_limit', 'max_lines') if key in data)
        return type(offset) is int and offset == 1 and type(limit) is int and limit == READ_LINES
    except StopIteration:
        return False


def validate_plan_first_call(manifest, seat, adapter, calls, root, session):
    if (not isinstance(manifest, dict)
            or manifest.get('schema_version') != 4 or manifest.get('phase') != 'plan'
            or seat == manifest.get('mechanical_owner')):
        return []
    if not calls:
        return [violation('invalid-plan-first-call', adapter)]
    name, data, _ = next(iter(calls.values()))
    primary, mode, window_end = plan_specialist_primary(manifest, seat, session)
    if exact_native_first_read(adapter, name, data, primary, mode, window_end, root):
        return []
    return [violation('invalid-plan-first-call', name)]


def without_xcrun_preamble(value):
    text = output_text(value)
    if text is None:
        return value
    position = 0
    while match := XCRUN_DIAGNOSTIC.match(text, position):
        position = match.end()
    return text[position:]


def pinned_snapshot_ranges(call_ranges, entries, repository):
    """Clamp snapshot-tree rows to their frozen blobs; None when a path is absent from the tree."""
    rows = []
    for row in call_ranges:
        entry = entries.get(row['path'])
        if entry is None:
            return None
        end = min(row['line_end'], len(split_lf_lines(repository.blob(entry))))
        if row['line_start'] <= end:
            rows.append({'path': row['path'], 'line_start': row['line_start'], 'line_end': end,
                         'origin': 'tool'})
    return rows


def ranges_cover_file(ranges, total_lines):
    if total_lines == 0:
        return ranges == []
    cursor = 1
    for start, end in sorted(set(ranges)):
        if start > cursor:
            return False
        cursor = max(cursor, end + 1)
    return cursor == total_lines + 1


def ranges_cover_file_in_order(ranges, total_lines):
    if total_lines == 0:
        return ranges == []
    cursor = 1
    for start, end in ranges:
        if start != cursor or end < start:
            return False
        cursor = end + 1
    return cursor == total_lines + 1


def evidence_order_violations(calls, outputs, patch_calls, packet_paths, segment_paths,
                              evidence_index, root, session, verified_ranges):
    """Enforce the ordered patch, context, segment, index, and expansion phases."""
    packet_order = {path: index for index, path in enumerate(packet_paths)}
    segment_order = {path: index for index, path in enumerate(segment_paths)}
    previous = (-1, -1)
    previous_turn = None
    for call_id, (name, data, turn) in calls.items():
        output = outputs.get(call_id)
        if output is None or not output['success']:
            continue
        phases = []
        if call_id in patch_calls:
            phases.append((0, 0))
        opened = paths_opened_by_call(name, data, root)
        for path in opened:
            if path in packet_order:
                phases.append((1, packet_order[path]))
            elif path in segment_order:
                phases.append((2, segment_order[path]))
            elif path == evidence_index:
                phases.append((3, 0))
        if (verified_ranges.get(call_id)
                or repository_expansion_call(name, data, root, session)):
            phases.append((4, 0))
        for phase in phases:
            if (phase < previous
                    or (phase[0] == 4 and previous[0] != 4 and previous_turn is not None
                        and turn == previous_turn)):
                return [violation('evidence-read-order', 'audit')]
            previous = phase
            previous_turn = turn
    return []


def evidence_phase_barrier_ok(calls, outputs, patch_calls, packet_paths, segment_paths,
                              evidence_index, root, session, verified_ranges):
    """Return whether coarse phases (patch, context, segment, post-segment) never regress."""
    packet_set = set(packet_paths)
    segment_set = set(segment_paths)
    previous = -1
    for call_id, (name, data, _turn) in calls.items():
        output = outputs.get(call_id)
        if output is None or not output['success']:
            continue
        phases = []
        if call_id in patch_calls:
            phases.append(0)
        for path in paths_opened_by_call(name, data, root):
            if path in packet_set:
                phases.append(1)
            elif path in segment_set:
                phases.append(2)
            elif path == evidence_index:
                phases.append(3)
        if (verified_ranges.get(call_id)
                or repository_expansion_call(name, data, root, session)):
            phases.append(3)
        for phase in phases:
            if phase < previous:
                return False
            previous = phase
    return True


def required_ranges_contiguous(observed_segments):
    """Return whether each required range's observed segments appear in one contiguous run."""
    seen = set()
    current = None
    for required_index, _ in observed_segments:
        if required_index != current:
            if current is not None:
                seen.add(current)
            if required_index in seen:
                return False
            current = required_index
    return True


def turn_batch_violations(calls, call_ids, limit, code, adapter):
    turns = {}
    for call_id in call_ids:
        if call_id in calls:
            turns[calls[call_id][2]] = turns.get(calls[call_id][2], 0) + 1
    return [violation(code, adapter)] if any(count > limit for count in turns.values()) else []


def ranges_intersect(left, right):
    return (left['path'] == right['path']
            and left['line_start'] <= right['line_end']
            and right['line_start'] <= left['line_end'])


def source_read_requirement_violations(context, boundary_paths, tool_ranges, adapter,
                                       snapshot=None, post_index_ranges=None):
    if not context['source_read_required']:
        return []
    target = (_load_evidence_module().repository_source_target(context, snapshot)
              if snapshot is not None else None)
    if target is not None:
        covered = _load_evidence_module().source_target_covered(
            target, post_index_ranges or [])
        return [] if covered else [violation('missing-required-source-read', adapter)]
    required = context['required_source_ranges']
    boundary_reads = [row for row in tool_ranges if row['path'] in boundary_paths]
    required_reads = [row for row in tool_ranges
                      if any(ranges_intersect(row, wanted) for wanted in required)]
    missing = not (boundary_reads or required_reads)
    if context['role'] == 'specialist' and required and not required_reads:
        missing = True
    return [violation('missing-required-source-read', adapter)] if missing else []


def ordered_proof_turn_exempt(batch_limit, output_calls, proof_calls, size):
    return (batch_limit > 1
            and size <= PATCH_TURN_OUTPUT_BYTES
            and 1 < len(output_calls) <= batch_limit
            and all(call_id in proof_calls for call_id in output_calls))


def source_segment_batch_exempt(adapter, call_ids, outputs, source_segment_calls, limit):
    if (adapter != 'claude'
            or not 2 < len(call_ids) <= limit
            or any(call_id not in source_segment_calls or call_id not in outputs
                   or not outputs[call_id]['success']
                   or outputs[call_id]['bytes'] > OUTPUT_BYTES
                   for call_id in call_ids)):
        return False
    return sum(outputs[call_id]['bytes'] for call_id in call_ids) <= PATCH_TURN_OUTPUT_BYTES


def source_only_segment_turn(adapter, turn_calls, outputs, required_segment_call_ids, limit):
    return source_segment_batch_exempt(
        adapter, turn_calls, outputs, required_segment_call_ids, limit)


def intervals_cover(intervals, start, end):
    """Whether half-open `intervals` together cover [start, end)."""
    cursor = start
    for left, right in sorted(intervals):
        if left > cursor:
            break
        cursor = max(cursor, right)
    return cursor >= end


def required_range_covered(required, ranges):
    cursor = required['line_start']
    for row in sorted((row for row in ranges if row['path'] == required['path']
                       and row['line_end'] >= cursor and row['line_start'] <= required['line_end']),
                      key=lambda row: (row['line_start'], row['line_end'])):
        if row['line_start'] > cursor:
            return False
        cursor = max(cursor, row['line_end'] + 1)
        if cursor > required['line_end']:
            return True
    return cursor > required['line_end']


def result_for_audit(args):
    # The result is normally the sibling of --out, which only works while --out is the enforced
    # `r<label>-<seat>.read-audit.json`. An unenforced seat's audit is deliberately written under a
    # name no attempt-state or profiling glob matches, so it names its result explicitly; without
    # that, result_sha256 comes back null and the audit can never be valid whatever the transcript
    # proves, which would pin an ungated would-have-passed verdict to false by construction.
    explicit = getattr(args, 'result', None)
    if explicit:
        result = Path(explicit)
    else:
        out = Path(args.out)
        suffix = '.read-audit.json'
        if not out.name.endswith(suffix) or not out.name.startswith('r'):
            return None, None
        result = out.with_name(out.name[:-len(suffix)] + '.json')
    document = json.loads(result.read_text())
    if not isinstance(document, dict) or not isinstance(document.get('findings'), list):
        raise ValueError('invalid review result structure')
    return result, document


CITATION_SALVAGE_CODES = {
    'missing-required-source-read',
    'evidence-read-order',
    'discovery-output-too-large',
}


def should_salvage_citations(findings, source_ranges, violations):
    """Keep a result whose every finding cites a source range the seat read.

    Only a missed required read, a disordered evidence pass, or an oversized
    search can be set aside. A byte mismatch or an unbounded read still fails.
    """
    codes = {item.get('code') for item in violations}
    return bool(
        isinstance(findings, list) and findings and codes
        and codes <= CITATION_SALVAGE_CODES
        and all(intersects(item, source_ranges) for item in findings))


def intersects(finding, ranges):
    path = finding.get('file')
    start = finding.get('line_start')
    end = finding.get('line_end')
    if (not isinstance(path, str) or not path or type(start) is not int or type(end) is not int
            or start < 1 or end < start):
        return False
    return any(row['path'] == path and start <= row['line_end'] and row['line_start'] <= end
               for row in ranges)


def prompt_plan_search_commands(prompt, root, session):
    if not prompt:
        return set()
    prompt = Path(prompt).resolve()
    try:
        text = prompt.read_text()
        lines = text.splitlines()
        if not any(line.startswith('Immutable plan snapshot SHA-256:') for line in lines):
            return set()
        declared, manifest_hash = evidence_manifest_declaration(lines)
        if not declared or manifest_hash is None:
            return set()
        manifest, _, seat, _ = load_evidence_manifest(session, manifest_hash, prompt, root)
        validate_assignment_prompt_binding(manifest, seat, lines)
        module = _load_evidence_module()
        validate_plan_prompt_binding(manifest, seat, prompt, module, text=text)
        return assigned_plan_search_commands(manifest, seat, module)
    except (AttributeError, ImportError, KeyError, OSError, TypeError, ValueError,
            json.JSONDecodeError):
        return set()


def hook(args):
    name = ''
    data = {}
    remedy = ''
    try:
        event = json.load(sys.stdin)
        name = event.get('tool_name', '')
        data = event.get('tool_input') or {}
        root = Path(args.root).resolve()
        session = Path(args.session).resolve()
        authorized, complete = prompt_permissions(args.prompt, root, session) \
            if args.prompt else (None, None)
        dependency = Path(args.deps).resolve() if args.deps else None
        roots = allowed_roots(root, session, args.deps)
        plan_search_commands = prompt_plan_search_commands(args.prompt, root, session) \
            if name.lower() in SHELL_TOOLS else set()
        failures = validate_call(
            name, data, roots, root, session, authorized, complete, {}, dependency,
            plan_search_commands=plan_search_commands)
        partial = None if failures else partial_whole_read(name, data, root, session)
        if partial is not None:
            failures = [partial[0]]
            remedy = f'; read {partial[1]} completely in one Read call with no offset or limit'
        elif not failures:
            try:
                gated = read_gate_reason(
                    args, name, data, event.get('tool_use_id'), root, complete)
            except Exception:
                gated = None
            if gated is not None:
                failures = [gated[0]]
                remedy = '; ' + gated[1]
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        failures = [violation('invalid-hook-payload', 'unknown')]
    if failures:
        reason = 'review read blocked: ' + failures[0]['code'] + remedy
        print(reason, file=sys.stderr)
        if name.lower() in SHELL_TOOLS:
            command = data.get('command')
            try:
                if not isinstance(command, str) or not command.strip():
                    raise READONLY_POLICY.Blocked('missing command')
                READONLY_POLICY.validate(command)
            except (READONLY_POLICY.Blocked, OSError, TypeError, ValueError):
                READONLY_POLICY.emit_pretool_deny(reason, terminal=True)
                return 0
        return 2
    return 0


def post_hook(args):
    code = 'invalid-hook-payload'
    try:
        event = json.load(sys.stdin)
        name = event.get('tool_name', '')
        data = event.get('tool_input') or {}
        root = Path(args.root).resolve()
        session = Path(args.session).resolve()
        authorized, complete = prompt_permissions(args.prompt, root, session) \
            if args.prompt else (None, None)
        dependency = Path(args.deps).resolve() if args.deps else None
        plan_search_commands = prompt_plan_search_commands(args.prompt, root, session) \
            if name.lower() in SHELL_TOOLS else set()
        failures = validate_call(
            name, data, allowed_roots(root, session, args.deps), root, session,
            authorized, complete, {}, dependency,
            plan_search_commands=plan_search_commands)
        if failures:
            code = failures[0]['code']
            blocked = True
        else:
            try:
                visible, result_count = claude_hook_output(name, event.get('tool_response'))
            except (TypeError, ValueError):
                code = 'unsupported-hook-response'
                blocked = True
            else:
                size = len(visible.encode())
                excessive_results = result_producer_call(name, data) \
                    and result_count > SEARCH_RESULTS
                if excessive_results:
                    code = 'discovery-output-too-large'
                else:
                    code = 'tool-output-too-large'
                blocked = excessive_results or (
                    size > OUTPUT_BYTES and not byte_exempt(
                        name, data, root, session, complete))
        if not blocked:
            try:
                read_gate_credit(args, event, name, data, root)
            except Exception:
                # An unrecorded credit could later deny a read in order, so stop gating instead.
                with contextlib.suppress(Exception):
                    read_gate_append(args.gate, {'broken': True})
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        blocked = True
    if blocked:
        reason = 'review read blocked: ' + code
        print(reason, file=sys.stderr)
        READONLY_POLICY.emit_terminal_stop(reason)
        return 0
    return 0


def settled_claude_stream(raw, target):
    """Copy the complete events of a live stream, without tool calls that have no result yet.

    Returns whether a StructuredOutput call was accepted, which ends a --json-schema run.
    """
    events = [json.loads(line) for line in Path(raw).read_bytes().split(b'\n')[:-1]
              if line.strip()]
    results = {block.get('tool_use_id'): block for event in events if event.get('type') == 'user'
               for block in (event.get('message') or {}).get('content') or []
               if isinstance(block, dict) and block.get('type') == 'tool_result'}
    submitted = any(
        isinstance(block, dict) and block.get('type') == 'tool_use'
        and block.get('name') == 'StructuredOutput' and block.get('id') in results
        and results[block['id']].get('is_error') is not True
        for event in events if event.get('type') == 'assistant'
        for block in (event.get('message') or {}).get('content') or [])
    with open(target, 'w', encoding='utf-8') as stream:
        for event in events:
            content = (event.get('message') or {}).get('content')
            if event.get('type') == 'assistant' and isinstance(content, list):
                content = [block for block in content if not (
                    isinstance(block, dict) and block.get('type') == 'tool_use'
                    and block.get('id') not in results)]
                if not content:
                    continue
                event = dict(event, message=dict(event['message'], content=content))
            stream.write(json.dumps(event) + '\n')
    return submitted


def stop_gate_reason(args, event):
    stopping = event.get('hook_event_name') == 'Stop'
    if not stopping and event.get('tool_name') != 'StructuredOutput':
        return None
    submitted = event.get('tool_input')
    # The prompt asks a seat out of capacity for this result; sending it back defeats that reserve.
    if (isinstance(submitted, dict) and isinstance(submitted.get('summary'), str)
            and submitted['summary'].startswith('INCOMPLETE PROOF')):
        return None
    try:
        state = json.loads(Path(args.state).read_text())
    except FileNotFoundError:
        state = {'blocks': 0}
    blocks = state.get('blocks') if isinstance(state, dict) else None
    if type(blocks) is not int or not 0 <= blocks < STOP_GATE_BLOCKS:
        return None
    progress = {}
    with tempfile.TemporaryDirectory(prefix='review-stop-gate-') as directory:
        result = Path(directory) / 'result.json'
        # The submitted object is the result stream-summary.py publishes, so the replay applies
        # the post-run audit's citation salvage. A Stop carries no result.
        result.write_text(json.dumps({'findings': []} if stopping else submitted) + '\n')
        raw = Path(directory) / 'stream.ndjson'
        if settled_claude_stream(args.raw, raw) and stopping:
            return None
        with contextlib.redirect_stdout(sys.stderr):
            _, unique = assessed(argparse.Namespace(
                adapter=args.adapter, raw=str(raw), prompt=args.prompt, root=args.root,
                session=args.session, seat=args.seat, deps=args.deps, result=str(result),
                out=str(Path(directory) / 'audit.json'),
                evidence_cache=getattr(args, 'evidence_cache', None)), progress)
    missing = progress.get('missing') or []
    if (not unique or not missing or not progress.get('recoverable')
            or not set(progress.get('fatal', [])) <= READABLE_GAP_CODES):
        return None
    continuation = event.get('stop_hook_active') is True if stopping else blocks > 0
    if continuation and state.get('missing') == missing:
        return None
    publish(args.state, {'blocks': blocks + 1, 'missing': missing})
    listed = missing[:STOP_GATE_LISTED]
    more = len(missing) - len(listed)
    # An original-source item is read by line range, never whole; only session files are whole.
    bounded = [item for item in listed if item.startswith('original source ')]
    if not bounded:
        how = ('Read each listed session file completely in one Read call with no offset or limit,'
               ' keeping to the batch limits in your prompt')
    elif len(bounded) == len(listed):
        how = ('Read each listed original source range with a bounded Read (offset and limit), or'
               ' drop the finding that cites it')
    else:
        how = ('Read each listed session file completely in one Read call with no offset or limit,'
               ' keeping to the batch limits in your prompt, and each listed original source range'
               ' with a bounded Read (offset and limit), or drop the finding that cites it')
    return (
        f'review stop blocked ({blocks + 1} of {STOP_GATE_BLOCKS}): the read audit will reject '
        'this review because required evidence is unread. Read these next, in this order: '
        + '; '.join(listed)
        + (f'; then the {more} further missing reads in prompt order' if more else '')
        + f'. {how}, then return your complete result again with StructuredOutput.')


class StopGateDeadline(BaseException):
    """The replay ran past its budget; no handler inside the audit may absorb it."""


def stop_hook(args):
    """Gate a Claude seat's end, its StructuredOutput call or its Stop, on the audit's own replay.

    Any error allows the end, so the post-run audit decides exactly as it would without the gate.
    A replay that would outlast the hook timeout allows it too, and says so in the seat log.
    """
    timeout = getattr(args, 'timeout', None)
    budget = timeout * STOP_GATE_BUDGET_SHARE if timeout else None
    event = {}

    def expired(_signum, _frame):
        raise StopGateDeadline

    previous = None
    try:
        if budget:
            previous = signal.signal(signal.SIGALRM, expired)
            signal.setitimer(signal.ITIMER_REAL, budget)
        try:
            event = json.load(sys.stdin)
            event = event if isinstance(event, dict) else {}
            reason = stop_gate_reason(args, event)
        finally:
            if budget:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, signal.SIG_DFL if previous is None else previous)
    except StopGateDeadline:
        ending = 'Stop' if event.get('hook_event_name') == 'Stop' else 'StructuredOutput call'
        note = (f'review stop gate: the read-audit replay ran past its {budget:.0f} s budget of'
                f' the {timeout} s hook timeout, so this {ending} was allowed unchecked; the'
                ' post-run audit still decides\n')
        try:
            with open(args.log, 'a', encoding='utf-8') as stream:
                stream.write(note)
        except (OSError, TypeError):
            sys.stderr.write(note)
        return 0
    except Exception:
        return 0
    if reason is None:
        return 0
    if event.get('hook_event_name') == 'Stop':
        print(json.dumps({'decision': 'block', 'reason': reason},
                         sort_keys=True, separators=(',', ':')))
    else:
        READONLY_POLICY.emit_pretool_deny(reason)
    return 0


def agy_stream_cursor(raw_path):
    """Extract the conversation ID and highest integer step_index from an agy NDJSON stream."""
    conversation_id = None
    max_step = -1
    try:
        with open(raw_path, encoding='utf-8') as stream:
            for line in stream:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                su = event.get('step_update')
                if isinstance(su, dict):
                    cid = su.get('conversation_id')
                    if isinstance(cid, str) and cid:
                        conversation_id = cid
                    idx = su.get('step_index')
                    if type(idx) is int and idx > max_step:
                        max_step = idx
                res = event.get('result')
                if isinstance(res, dict):
                    cid = res.get('conversation_id')
                    if isinstance(cid, str) and cid:
                        conversation_id = cid
    except OSError:
        return None, -1
    return conversation_id, max_step


def format_agy_missing_action(item):
    """Translate an audit missing-read entry into a bounded agy shell command instruction."""
    source_range = re.fullmatch(
        r'original source (.+) lines ([1-9][0-9]*)-([1-9][0-9]*) with a bounded Read \(offset and limit\)',
        item)
    if source_range is not None:
        path, start, end = source_range.group(1), int(source_range.group(2)), int(source_range.group(3))
        if end - start + 1 <= AGY_SOURCE_READ_LINES:
            return (f"run `sed -n '{start},{end}p' {shlex.quote(path)}` "
                    '(if long lines cause `run_command` to truncate near ~10 KiB, split into smaller non-truncated `sed -n` windows under ~8 KiB each)')
        return (f'run consecutive `sed -n` windows (at most {AGY_SOURCE_READ_LINES} lines and under ~8 KiB each) '
                f'covering lines {start}-{end} of {shlex.quote(path)}')
    boundary = re.fullmatch(r'original source (.+) with a bounded Read \(offset and limit\)', item)
    if boundary is not None:
        path = boundary.group(1)
        return (f"run `sed -n '1,{AGY_SOURCE_READ_LINES}p' {shlex.quote(path)}` "
                f'(keep each `sed -n` window at most {AGY_SOURCE_READ_LINES} lines and under ~8 KiB)')
    patch_range = re.fullmatch(r'(.+) lines ([1-9][0-9]*)-([1-9][0-9]*)', item)
    if patch_range is not None:
        path, start, end = patch_range.group(1), int(patch_range.group(2)), int(patch_range.group(3))
        if end - start + 1 <= READ_LINES:
            return (f"run `sed -n '{start},{end}p' {shlex.quote(path)}` "
                    '(keep under ~8 KiB; split into smaller windows if `run_command` truncates)')
        return (f'run consecutive `sed -n` windows (at most {READ_LINES} lines and under ~8 KiB each) '
                f'covering lines {start}-{end} of {shlex.quote(path)}')
    if re.fullmatch(r'r[0-9A-Za-z._-]+-evidence\.md', Path(item).name):
        return (f'run `cat -- {shlex.quote(item)}` '
                '(or consecutive non-truncated `sed -n` windows under ~8 KiB each if `run_command` truncates)')
    return f'run `cat -- {shlex.quote(item)}` in full'


def agy_gap_check(args):
    """Emit a continuation payload when an agy run has only recoverable unread evidence gaps."""
    try:
        submitted = json.loads(Path(args.result).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 0
    if not isinstance(submitted, dict) or not isinstance(submitted.get('findings'), list):
        return 0
    summary = submitted.get('summary')
    if isinstance(summary, str) and summary.startswith('INCOMPLETE PROOF'):
        return 0
    conversation_id, max_step = agy_stream_cursor(args.raw)
    if not conversation_id:
        return 0
    progress = {}
    with tempfile.TemporaryDirectory(prefix='review-agy-gap-') as directory:
        with contextlib.redirect_stdout(sys.stderr):
            _, unique = assessed(argparse.Namespace(
                adapter='agy', raw=args.raw, prompt=args.prompt, root=args.root,
                session=args.session, seat=args.seat, deps=args.deps, result=args.result,
                out=str(Path(directory) / 'audit.json'),
                evidence_cache=getattr(args, 'evidence_cache', None)), progress)
    missing = progress.get('missing') or []
    if (not unique or not missing or not progress.get('recoverable')
            or not set(progress.get('fatal', [])) <= READABLE_GAP_CODES):
        return 0
    listed = missing[:STOP_GATE_LISTED]
    more = len(missing) - len(listed)
    actions = [format_agy_missing_action(item) for item in listed]
    prompt = (
        'Your prior response left required evidence unread or uncredited by the read audit. '
        'Remember: if `run_command` outputs "The tool\'s output was truncated due to being too long", '
        'that call receives zero audit credit and must be re-read in narrower non-truncated windows '
        'under ~8 KiB. Complete these missing reads next, in order, using standalone `run_command` '
        'calls under 400 characters and under ~8 KiB stdout each: '
        + '; '.join(actions)
        + (f'; then the {more} further missing reads in prompt order' if more else '')
        + '. After completing these reads (or dropping any finding whose citation cannot be verified), '
        'return your complete JSON result matching the required schema.'
    )
    print(json.dumps({
        'conversation_id': conversation_id,
        'max_step_index': max_step,
        'prompt': prompt,
    }, sort_keys=True, separators=(',', ':')))
    return 0


def roster_model_for_seat(session, seat=None):
    roster_path = session / 'roster.json'
    try:
        with roster_path.open(encoding='utf-8') as stream:
            roster = json.load(stream)
        seats = roster.get('seats')
        if not isinstance(seats, list):
            return None
        if seat is None:
            if len(seats) != 1:
                return None
            seat = seats[0].get('seat')
        if not isinstance(seat, str) or not seat:
            return None
        from workhorse import lookup_launch
        return lookup_launch(str(roster_path), seat).get('model')
    except (AttributeError, ImportError, KeyError, OSError, TypeError, ValueError):
        return None


def assessed(args, progress=None):
    # A call raising any violation but a pacing count earns no credit. Credit granted before its
    # violation surfaced (an oversized turn is judged last) is revoked by assessing again. Only
    # newly revoked calls continue the loop, so it ends after at most one pass per call.
    blocked = set()
    while True:
        result, unique, revoked = assess(args, blocked, progress)
        if revoked <= blocked:
            return result, unique
        blocked |= revoked


def audit(args):
    result, unique = assessed(args)
    publish(args.out, result)
    return 2 if unique else 0


def uncovered_ranges(ranges, total_lines):
    gaps = []
    cursor = 1
    for start, end in sorted(set(ranges)):
        if end < start:
            continue
        if start > cursor:
            gaps.append((cursor, start - 1))
        cursor = max(cursor, end + 1)
    if cursor <= total_lines:
        gaps.append((cursor, total_lines))
    return gaps


def required_source_item(target, boundary=None):
    if target is not None:
        return (f"original source {target['path']} lines {target['line_start']}-{target['line_end']}"
                ' with a bounded Read (offset and limit)')
    if boundary is not None:
        return f'original source {boundary} with a bounded Read (offset and limit)'
    return None


def citation_repair_commands(citations, repository, entries):
    """Return the exact reads for one correction turn if each current range matches frozen source."""
    commands = []
    total_bytes = 0
    for path, start, end in dict.fromkeys(citations):
        entry = entries.get(path)
        if (not entry or entry[0] not in ('100644', '100755') or not repository.scoped(path)
                or type(start) is not int or type(end) is not int
                or not 1 <= start <= end < start + CODEX_SOURCE_READ_LINES
                or path.startswith('-') or not path.isprintable()):
            return []
        source = repository.root / path
        try:
            if source.resolve(strict=True) != source or not source.is_file() \
                    or source.stat().st_size > 2_000_000:
                return []
            frozen = split_lf_lines(repository.blob(entry))
            if end > len(frozen):
                return []
            exact = byte_range_lines(frozen, start, end)
            exact.decode('utf-8')
            if b'\0' in exact or line_range_bytes(source, start, end) != exact:
                return []
        except (OSError, RuntimeError, ValueError):
            return []
        total_bytes += len(exact)
        if total_bytes > OUTPUT_BYTES:
            return []
        commands.append(shlex.join(['sed', '-n', f'{start},{end}p', path]))
    return commands


def assess(args, blocked, progress=None):
    """Audit one transcript; `progress` receives the missing reads in protocol order."""
    blocked = set(blocked)
    missing = []
    index_gaps = {}
    recoverable = True
    credited = set()
    root = Path(args.root).resolve()
    session = Path(args.session).resolve()
    prompt = Path(args.prompt).resolve()
    try:
        prompt_lines = prompt.read_text().splitlines()
    except OSError:
        prompt_lines = []
    evidence_module = _load_evidence_module()
    adapter_read_batch_limit = evidence_module.read_batch_limit(args.adapter)
    source_segment_batch_limit = evidence_module.source_segment_batch_limit(args.adapter)
    authorized, complete_paths = prompt_permissions(prompt, root, session)
    dependency = Path(args.deps).resolve() if args.deps else None
    roots = allowed_roots(root, session, args.deps)
    source_cache = {}
    failures = []

    if not prompt_lines:
        failures.append(violation('missing-prompt', args.adapter))
    evidence_scoped, declared_manifest_hash = evidence_manifest_declaration(prompt_lines)
    if evidence_scoped and declared_manifest_hash is None:
        failures.append(violation('invalid-evidence-manifest-declaration', args.adapter))
    calls = {}
    outputs = {}
    turns = {}
    implicit_turn = 0
    implicit_output_seen = False
    codex_turn_sequence = 0
    codex_active_turn = None
    codex_turn_calls = {}
    codex_completed_turns = set()
    codex_output_turns = {}
    codex_call_keys_by_id = {}
    sdk_transcript = CursorSDKTranscript() if args.adapter == 'cursor-sdk' else None
    try:
        with open(args.raw, encoding='utf-8') as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    failures.append(violation('malformed-transcript', args.adapter))
                    continue
                if (args.adapter in ('claude', 'agent') and isinstance(event, dict)
                        and event.get('type') == 'system'
                        and event.get('subtype') == 'compact_boundary'):
                    failures.append(compaction_violation(args.adapter, event))
                if args.adapter == 'codex':
                    event_type = event.get('type')
                    if event_type == 'turn.started':
                        codex_turn_sequence += 1
                        codex_active_turn = 'codex-explicit-' + str(codex_turn_sequence)
                        codex_turn_calls[codex_active_turn] = []
                    elif event_type == 'turn.completed' and codex_active_turn is not None:
                        codex_completed_turns.add(codex_active_turn)
                        codex_active_turn = None
                if sdk_transcript is not None:
                    try:
                        sdk_transcript.observe(event)
                    except (AttributeError, KeyError, TypeError, ValueError, UnicodeError):
                        failures.append(violation('cursor-sdk-transport-proof', args.adapter))
                        continue
                try:
                    event_calls = extract_calls(args.adapter, event)
                    event_outputs = extract_outputs(args.adapter, event)
                except (AttributeError, TypeError, ValueError):
                    failures.append(violation('unsupported-transcript-shape', args.adapter))
                    continue
                for call_id, name, data in event_calls:
                    if not isinstance(call_id, str) or not call_id:
                        failures.append(violation('missing-tool-call-id', args.adapter))
                        continue
                    if not isinstance(name, str) or not name or not isinstance(data, dict):
                        failures.append(violation('invalid-tool-call-shape', args.adapter))
                        continue
                    if args.adapter == 'codex' and event.get('type') == 'item.completed':
                        prior_call_keys = codex_call_keys_by_id.get(call_id, [])
                        current_call_key = (codex_active_turn, call_id)
                        matched_call_key = None
                        if codex_active_turn is not None and current_call_key in calls:
                            matched_call_key = current_call_key
                        elif codex_active_turn is None and prior_call_keys:
                            pending_call_keys = [key for key in prior_call_keys
                                                 if key not in outputs]
                            if len(pending_call_keys) == 1:
                                matched_call_key = pending_call_keys[0]
                            elif not pending_call_keys and len(prior_call_keys) == 1:
                                matched_call_key = prior_call_keys[0]
                            else:
                                failures.append(violation('duplicate-tool-call', args.adapter))
                                continue
                        if matched_call_key is not None:
                            if calls[matched_call_key][:2] != (name, data):
                                failures.append(violation('duplicate-tool-call', args.adapter))
                            continue
                    explicit_turn = event.get('turn_id') or event.get('turnId') or event.get('message_id')
                    if sdk_transcript is not None:
                        explicit_turn = (event.get('step_id') or event.get('stepId')
                                         or event.get('turn_id') or event.get('turnId'))
                    if args.adapter in ('claude', 'agent') and not explicit_turn:
                        explicit_turn = (event.get('message') or {}).get('id')
                    if args.adapter == 'codex' and codex_active_turn is not None:
                        turn = codex_active_turn
                    elif args.adapter == 'codex':
                        implicit_turn += 1
                        turn = 'codex-implicit-' + str(implicit_turn)
                    elif explicit_turn:
                        turn = str(explicit_turn)
                    elif args.adapter in ('codex', 'grok', 'gemini', 'cursor-sdk', 'agy'):
                        if implicit_output_seen:
                            implicit_turn += 1
                            implicit_output_seen = False
                        turn = 'implicit-' + str(implicit_turn)
                    else:
                        turn = f'event-{line_number}'
                    call_key = ((turn, call_id)
                                if args.adapter == 'codex' and turn == codex_active_turn
                                else call_id)
                    if call_key in calls:
                        if calls[call_key][:2] != (name, data):
                            failures.append(violation('duplicate-tool-call', args.adapter))
                        continue
                    calls[call_key] = (name, data, turn)
                    turns.setdefault(turn, []).append(call_key)
                    if args.adapter == 'codex':
                        codex_call_keys_by_id.setdefault(call_id, []).append(call_key)
                    if args.adapter == 'codex' and turn == codex_active_turn:
                        codex_turn_calls[turn].append(call_key)
                for call_id, success, value, non_execution in event_outputs:
                    if not isinstance(call_id, str) or not call_id:
                        failures.append(violation('missing-tool-call-id', args.adapter))
                        continue
                    if args.adapter == 'codex' and codex_active_turn is not None:
                        call_key = (codex_active_turn, call_id)
                    elif args.adapter == 'codex':
                        prior_call_keys = codex_call_keys_by_id.get(call_id, [])
                        pending_call_keys = [key for key in prior_call_keys if key not in outputs]
                        if len(pending_call_keys) == 1:
                            call_key = pending_call_keys[0]
                        elif not pending_call_keys and len(prior_call_keys) == 1:
                            call_key = prior_call_keys[0]
                        else:
                            call_key = call_id
                    else:
                        call_key = call_id
                    if call_key not in calls:
                        failures.append(violation('orphan-tool-output', args.adapter))
                        continue
                    if call_key in outputs:
                        failures.append(violation('duplicate-tool-output', args.adapter))
                        continue
                    if args.adapter == 'codex':
                        codex_output_turns[call_key] = codex_active_turn
                    outputs[call_key] = {'success': success, 'value': value,
                                         'bytes': output_bytes(value),
                                         'non_execution': non_execution,
                                         'exit_code': (codex_exit_code(args.adapter, event)
                                                       if args.adapter == 'codex'
                                                       else agy_exit_code(args.adapter, event))}
                    if calls[call_key][2].startswith('implicit-'):
                        implicit_output_seen = True
    except UnicodeError:
        failures.append(violation('malformed-transcript', args.adapter))
    except OSError:
        failures.append(violation('missing-transcript', args.adapter))
    if args.adapter == 'codex':
        for turn, call_ids in codex_turn_calls.items():
            for index, call_id in enumerate(call_ids):
                output = outputs.get(call_id)
                paired_output = (
                    turn in codex_completed_turns
                    and codex_output_turns.get(call_id) == turn
                    and output is not None and output['success']
                    and output['non_execution'] is not True)
                if not paired_output:
                    name, data, _ = calls[call_id]
                    calls[call_id] = (name, data, f'{turn}-unpaired-{index}')
        turns = {}
        for call_id, (_, _, turn) in calls.items():
            turns.setdefault(turn, []).append(call_id)
    if sdk_transcript is not None:
        try:
            sdk_transcript.finish()
        except ValueError:
            failures.append(violation('cursor-sdk-transport-proof', args.adapter))
    attempted_calls = dict(calls)
    skipped = {
        call_id for call_id, (name, data, _) in calls.items()
        if call_id in outputs
        and (claude_nonexecuted_exploration(args.adapter, name, data, outputs[call_id])
             or codex_command_not_found(args.adapter, name, data, outputs[call_id])
             or missing_session_artifact_read(
                 args.adapter, name, data, outputs[call_id], root, session, authorized))
    }
    for call_id in skipped:
        calls.pop(call_id, None)
        outputs.pop(call_id, None)
    turns = {
        turn: [call_id for call_id in call_ids if call_id not in skipped]
        for turn, call_ids in turns.items()
        if any(call_id not in skipped for call_id in call_ids)
    }
    manifest = None
    manifest_hash = None
    seat = None
    evidence_repository = None
    plan_search_commands = set()
    if declared_manifest_hash is not None:
        try:
            manifest, manifest_hash, seat, evidence_repository = load_evidence_manifest(
                session, declared_manifest_hash, prompt, root,
                cache=getattr(args, 'evidence_cache', None))
        except (AttributeError, ImportError, KeyError, OSError, TypeError, ValueError,
                json.JSONDecodeError):
            failures.append(violation('invalid-source-context', args.adapter))
        else:
            assignment_prompt_bound = False
            plan_prompt_bound = False
            try:
                validate_assignment_prompt_binding(manifest, seat, prompt_lines)
                assignment_prompt_bound = True
            except (KeyError, TypeError, ValueError):
                failures.append(violation('invalid-assignment-prompt-binding', args.adapter))
            try:
                validate_plan_prompt_binding(manifest, seat, prompt, _load_evidence_module())
                plan_prompt_bound = True
            except (KeyError, OSError, TypeError, ValueError):
                failures.append(violation('invalid-plan-prompt-binding', args.adapter))
            if assignment_prompt_bound and plan_prompt_bound:
                try:
                    plan_search_commands = assigned_plan_search_commands(
                        manifest, seat, _load_evidence_module())
                except (KeyError, TypeError, ValueError):
                    failures.append(violation('invalid-plan-prompt-binding', args.adapter))
            try:
                validate_prompt_artifact_set(manifest, seat, prompt, root, session)
            except (KeyError, OSError, TypeError, ValueError):
                failures.append(violation('invalid-prompt-artifact-set', args.adapter))
            try:
                failures.extend(validate_plan_first_call(
                    manifest, seat, args.adapter, attempted_calls, root, session))
            except (KeyError, OSError, TypeError, ValueError):
                failures.append(violation('invalid-plan-first-call', args.adapter))
    assigned_patch = assigned_patch_path(manifest, seat, prompt_lines, root, session)
    frozen_entries = {}
    if evidence_repository is not None:
        try:
            for tree in dict.fromkeys((manifest['snapshot_tree'], manifest['base_tree'])):
                frozen_entries[tree] = evidence_repository.entries(tree)
        except (KeyError, OSError, TypeError, ValueError):
            failures.append(violation('invalid-source-context', args.adapter))
            frozen_entries = {}
    snapshot_tree = manifest.get('snapshot_tree') if manifest is not None else None
    sdk_reader = None
    if sdk_transcript is not None:
        try:
            sdk_reader = CouncilReaderContext(
                root, session, prompt, args.deps,
                manifest=session / ('r' + manifest['label'] + '-evidence.manifest.json')
                if manifest is not None else None,
                manifest_sha256=manifest_hash, seat=seat,
                evidence=(manifest, manifest_hash, seat, evidence_repository)
                if manifest is not None else None)
            source_cache = sdk_reader.cache
            roots = sdk_reader.roots
            dependency = sdk_reader.dependency
            authorized, complete_paths = sdk_reader.authorized, sdk_reader.complete
            if manifest is not None:
                roster = json.loads(regular_file_bytes(session / 'roster.json'))
                selected = [row for row in roster['seats'] if row.get('seat') == seat]
                if (len(selected) != 1
                        or selected[0].get('model_selection') != sdk_transcript.model):
                    raise ValueError('SDK model does not match frozen assignment')
        except (AttributeError, KeyError, OSError, TypeError, ValueError, UnicodeError):
            failures.append(violation('cursor-sdk-reader-binding', args.adapter))
    full_scope = any(line == 'Assigned scope: full' for line in prompt_lines)
    narrow = evidence_scoped and not full_scope
    turn_sizes = {}
    recognized_tool_calls = 0
    tool_ranges = []
    source_read_call_ids = set()
    verified_call_ranges = {}
    pending_source_ranges = []
    for call_id, (name, data, turn) in calls.items():
        read_limit = read_limit_for_call(args.adapter, name, data, root, assigned_patch)
        call_failures = validate_call(
            name, data, roots, root, session, authorized, complete_paths, source_cache,
            dependency, read_limit=read_limit,
            plan_search_commands=plan_search_commands)
        failures.extend(call_failures)
        if call_failures:
            blocked.add(call_id)
        if name.lower() in RECOGNIZED_TOOLS:
            recognized_tool_calls += 1
        if call_id not in outputs:
            failures.append(violation('missing-tool-output', name))
            continue
        output = outputs[call_id]
        size = output['bytes']
        turn_sizes[turn] = turn_sizes.get(turn, 0) + size
        if size > OUTPUT_BYTES and not byte_exempt(name, data, root, session, complete_paths):
            failures.append(violation('tool-output-too-large', name))
            blocked.add(call_id)
        if not output['success']:
            continue
        if sdk_transcript is not None:
            try:
                if sdk_reader is None:
                    raise ValueError('missing SDK reader context')
                expected = sdk_reader.read(data)
                if output['value'] != expected['text']:
                    raise ValueError('SDK delivered different source bytes')
            except (KeyError, OSError, TypeError, ValueError, UnicodeError):
                failures.append(violation('cursor-sdk-delivery-mismatch', name))
                blocked.add(call_id)
                continue
        if too_many_results(name, data, output['value']):
            failures.append(violation('discovery-output-too-large', name))
        call_ranges = []
        try:
            direct = direct_source_range(name, data, root, source_cache, session) \
                if sdk_transcript is None or expected['meta']['source'] != 'dependency' else None
            if direct is not None:
                call_ranges.append(direct)
            if name.lower() in SHELL_TOOLS:
                shell_ranges, unparseable = shell_source_ranges(
                    data.get('command', ''), root, source_cache, session, read_limit)
                call_ranges.extend(shell_ranges)
                if unparseable:
                    failures.append(violation('unsupported-source-range', name))
        except (OSError, TypeError, ValueError):
            failures.append(violation('unsupported-source-range', name))
        if call_ranges:
            pending_source_ranges.append((call_id, name, output['value'], call_ranges))
    zero_tool_plan = False
    if manifest is not None and seat in manifest.get('assignments', {}):
        assignment = manifest['assignments'][seat]
        zero_tool_plan = (manifest.get('phase') == 'plan'
                          and assignment.get('plan_clusters') == []
                          and assignment.get('patch_bytes') == 0)
    if recognized_tool_calls == 0 and not zero_tool_plan:
        failures.append(violation('no-recognized-review-tools', args.adapter))

    for call_id, name, value, call_ranges in pending_source_ranges:
        if call_id in blocked:
            continue
        expected_values = []
        trees = ({snapshot_tree: frozen_entries[snapshot_tree]}
                 if snapshot_tree in frozen_entries else {})
        if any('tree' in row for row in call_ranges):
            # The base or any other revision is context only: never a receipt, never a citation.
            if snapshot_tree not in frozen_entries \
                    or any(row.get('tree', snapshot_tree) != snapshot_tree for row in call_ranges):
                continue
            trees = {snapshot_tree: frozen_entries[snapshot_tree]}
            try:
                call_ranges = pinned_snapshot_ranges(
                    call_ranges, trees[snapshot_tree], evidence_repository)
            except (OSError, ValueError):
                call_ranges = None
            if call_ranges is None:
                failures.append(violation('source-output-mismatch', name))
                continue
            if not call_ranges:
                continue
            value = without_xcrun_preamble(value)
        try:
            if trees:
                for tree, entries in trees.items():
                    chunks = []
                    for row in call_ranges:
                        entry = entries.get(row['path'])
                        if entry is None:
                            break
                        raw = evidence_repository.blob(entry)
                        chunks.append(byte_range_lines(
                            split_lf_lines(raw), row['line_start'], row['line_end']))
                    else:
                        expected_values.append(b''.join(chunks))
            elif not evidence_scoped:
                expected_values.append(b''.join(line_range_bytes(
                    root / row['path'], row['line_start'], row['line_end'], source_cache)
                                                for row in call_ranges))
            matched = any(delivered_matches_bytes(
                args.adapter, name, value, expected, call_ranges[0]['line_start'])
                          for expected in expected_values)
        except (OSError, UnicodeError, ValueError):
            matched = False
        if matched:
            credited.add(call_id)
            source_read_call_ids.add(call_id)
            call_ranges = [{key: row[key] for key in (
                'path', 'line_start', 'line_end', 'origin')} for row in call_ranges]
            verified_call_ranges[call_id] = call_ranges
            tool_ranges.extend(call_ranges)
        else:
            failures.append(violation('source-output-mismatch', name))
            if sdk_transcript is not None:
                failures.append(violation('cursor-sdk-delivery-mismatch', name))

    packet_ranges = []
    post_index_source_ranges = []
    packet_range_count = 0
    packet_bytes = 0
    packet_shards = 0
    assigned_patch_sha256 = None
    assigned_patch_bytes = 0
    assigned_patch_lines = 0
    assigned_patch_reads = 0
    assigned_patch_ranges = []
    patch_proof_mode = None
    patch_proof_calls = 0
    patch_proof_turns = 0
    patch_proof_visible_bytes = 0
    expected_patch_chunks = 0
    opened_patch_chunks = 0
    exact_patch_chunk_calls = set()
    exact_evidence_index_calls = set()
    required_segment_call_ids = set()
    oversized_required_segment_calls = set()
    # Byte-proved ordered reads, credited or not: the pacing counts are taken over these.
    paced_chunk_calls = []
    paced_packet_calls = set()
    paced_index_calls = set()
    paced_segment_calls = []
    # A read the model repeats inside one turn is one proof read, as the read gate already counts it.
    paced_packet_reads = set()
    paced_index_turns = set()
    paced_chunk_reads = set()
    paced_segment_reads = set()
    repeated_chunk_calls = set()
    required_source_ranges = []
    required_source_role = None
    required_source_range_proofs = []
    patch_source_ranges = []
    plan_sha256 = None
    plan_cluster_search_proofs = []
    plan_cluster_source_proofs = []
    plan_artifact_sha256 = None
    plan_citation_ranges = []
    plan_finding_citations = 0
    manifest_blob_cache = {}
    budget_model = None
    budget_source_required = False
    budget_source_target = None
    if manifest is not None:
        try:
            context = manifest['source_context']['seats'][seat]
            budget_model = manifest['assignments'][seat].get('model')
            budget_source_required = context['source_read_required']
            seat_capacity = manifest.get('task_capacity', {}).get('seats', {}).get(seat, {})
            budget_source_target = seat_capacity.get('repository_source_target')
            required_source_ranges = context.get('required_source_ranges', [])
            required_source_role = context.get('role')
            required_segment_paths = {
                session / segment['artifact']: (required_index, required, segment)
                for required_index, required in enumerate(required_source_ranges)
                for segment in required['segments']
            }
            assigned = context['shards']
            assigned_paths = {session / shard['artifact']: shard for shard in assigned}
            evidence_index = session / f"r{manifest['label']}-evidence.md"
            paced_index_matches, verified_index_calls, index_complete_call, uncovered = (
                collect_evidence_index_reads(
                    args.adapter, calls, outputs, blocked, evidence_index, root, source_cache))
            index_gaps[str(evidence_index)] = uncovered
            for call_id in calls:
                if call_id in paced_index_matches:
                    turn = calls[call_id][2]
                    if turn not in paced_index_turns:
                        paced_index_turns.add(turn)
                        paced_index_calls.add(call_id)
                if call_id in verified_index_calls:
                    credited.add(call_id)
                    exact_evidence_index_calls.add(call_id)
            if index_complete_call is None:
                failures.append(violation('missing-evidence-index', args.adapter))
                missing.append((3, str(evidence_index)))
            opened_packets = set()
            for call_id, (name, data, turn) in calls.items():
                if call_id not in outputs:
                    continue
                output = outputs[call_id]
                if not output['success']:
                    continue
                for path in paths_opened_by_call(name, data, root):
                    if SOURCE_PACKET_NAME.fullmatch(path.name) and path.parent == session:
                        if path not in assigned_paths:
                            failures.append(violation('unassigned-source-packet', name))
                        else:
                            complete = complete_packet_read(name, data, path, root)
                            exact_output = complete and delivered_matches(
                                args.adapter, name, output['value'], path, 1, file_line_count(path))
                            if not complete:
                                failures.append(violation('partial-source-packet', name))
                            if complete and not exact_output:
                                failures.append(violation('source-packet-output-mismatch', name))
                            if exact_output and (turn, path) not in paced_packet_reads:
                                paced_packet_reads.add((turn, path))
                                paced_packet_calls.add(call_id)
                            if exact_output and call_id not in blocked:
                                credited.add(call_id)
                                opened_packets.add(path)
            for path in assigned_paths:
                if path not in opened_packets:
                    failures.append(violation('missing-source-packet', args.adapter))
                    missing.append((1, str(path)))
            for path in sorted(opened_packets):
                shard = assigned_paths[path]
                packet_shards += 1
                packet_bytes += shard['bytes']
                packet_range_count += len(shard['ranges'])
                for row in shard['ranges']:
                    if row['blob_tree'] == snapshot_tree:
                        packet_ranges.append({'path': row['path'], 'line_start': row['line_start'],
                                              'line_end': row['line_end'], 'origin': 'packet'})
            failures.extend(turn_batch_violations(
                calls, paced_packet_calls,
                manifest['source_context']['packet_batch_limit'],
                'source-packet-batch-too-large', args.adapter))

            assignment = manifest['assignments'][seat]
            assigned_patch = Path(assignment['patch']).resolve(strict=True)
            assigned_patch_raw = assigned_patch.read_bytes()
            assigned_patch_line_index = split_lf_lines(assigned_patch_raw)
            assigned_patch_sha256 = hashlib.sha256(assigned_patch_raw).hexdigest()
            assigned_patch_bytes = len(assigned_patch_raw)
            assigned_patch_lines = len(assigned_patch_line_index)
            if (assigned_patch_sha256 != assignment['patch_sha256']
                    or assigned_patch_bytes != assignment['patch_bytes']
                    or assigned_patch_lines != assignment['patch_lines']):
                raise ValueError('assigned patch changed after manifest validation')
            patch_proof_mode = assignment['patch_read_mode']
            if patch_proof_mode == 'chunks':
                patch_set = manifest['patch_sets'][assignment['patch_set']]
                expected_chunks = patch_set['chunks']
                expected_patch_chunks = len(expected_chunks)
                chunk_by_path = {session / row['artifact']: row for row in expected_chunks}
                observed = []
                exact_calls = []
                seen_chunk_paths = set()
                for call_id, (name, data, turn) in calls.items():
                    output = outputs.get(call_id)
                    if output is None or not output['success']:
                        continue
                    opened = paths_opened_by_call(name, data, root)
                    for path in opened:
                        if path.parent == session and PATCH_CHUNK_NAME.fullmatch(path.name):
                            if path not in chunk_by_path:
                                failures.append(violation('unassigned-patch-chunk', name))
                                continue
                            duplicate = path in seen_chunk_paths
                            row = chunk_by_path[path]
                            complete = complete_packet_read(name, data, path, root)
                            if not complete:
                                failures.append(violation('partial-patch-chunk', name))
                                continue
                            try:
                                metadata = path.lstat()
                                safe = (not path.is_symlink() and metadata.st_nlink == 1
                                        and path.is_file() and path.stat().st_size == row['bytes'])
                            except OSError:
                                safe = False
                            if not safe:
                                failures.append(violation('redirected-patch-chunk', name))
                                continue
                            if not delivered_matches_bytes(
                                    args.adapter, name, output['value'], path.read_bytes(), 1):
                                failures.append(violation('assigned-patch-output-mismatch', name))
                                continue
                            if duplicate or (turn, path) in paced_chunk_reads:
                                repeated_chunk_calls.add(call_id)
                                failures.append(violation('duplicate-patch-chunk', name))
                                continue
                            paced_chunk_reads.add((turn, path))
                            paced_chunk_calls.append((call_id, turn))
                            if call_id in blocked:
                                continue
                            credited.add(call_id)
                            seen_chunk_paths.add(path)
                            observed.append(row['index'])
                            exact_calls.append((call_id, turn, output['bytes']))
                            exact_patch_chunk_calls.add(call_id)
                expected_order = [row['index'] for row in expected_chunks]
                if observed != sorted(observed):
                    failures.append(violation('reordered-patch-chunks', args.adapter))
                if observed != expected_order:
                    failures.append(violation('missing-assigned-patch-chunk', args.adapter))
                    missing.extend((0, str(session / row['artifact'])) for row in expected_chunks
                                   if row['index'] not in observed)
                    recoverable = recoverable and observed == expected_order[:len(observed)]
                assigned_patch_reads = len(exact_calls)
                patch_proof_calls = assigned_patch_reads
                patch_proof_turns = len({turn for _, turn, _ in exact_calls})
                patch_proof_visible_bytes = sum(size for _, _, size in exact_calls)
                opened_patch_chunks = len(observed)
                batch_limit = adapter_read_batch_limit
                for turn in {turn for _, turn in paced_chunk_calls}:
                    if sum(call_turn == turn for _, call_turn in paced_chunk_calls) > batch_limit:
                        failures.append(violation('patch-chunk-batch-too-large', args.adapter))
                patch_line_offsets = [0]
                for line in assigned_patch_line_index:
                    patch_line_offsets.append(patch_line_offsets[-1] + len(line))
                credited_chunks = [
                    (row['byte_start'], row['byte_end']) for row in expected_chunks
                    if row['index'] in observed and (session / row['artifact']).read_bytes()
                    == assigned_patch_raw[row['byte_start']:row['byte_end']]]

                def patch_lines_read(start, end):
                    return intervals_cover(credited_chunks, patch_line_offsets[start - 1],
                                           patch_line_offsets[end])
            else:
                verified_patch_ranges = []
                proof_call_ids = set()
                proof_turns = set()
                for call_id, (name, data, turn) in calls.items():
                    output = outputs.get(call_id)
                    if output is None or not output['success']:
                        continue
                    requested = assigned_patch_ranges_for_call(
                        name, data, assigned_patch, root, assigned_patch_lines)
                    if len(requested) > 1:
                        failures.append(violation('ambiguous-assigned-patch-read', name))
                        continue
                    for start, end in requested:
                        if end < start and ranges_cover_file(
                                verified_patch_ranges, assigned_patch_lines):
                            failures.append(violation('redundant-assigned-patch-read', name))
                            continue
                        expected_patch = byte_range_lines(assigned_patch_line_index, start, end)
                        if delivered_matches_bytes(
                                args.adapter, name, output['value'], expected_patch, start):
                            if call_id in blocked:
                                continue
                            credited.add(call_id)
                            assigned_patch_reads += 1
                            verified_patch_ranges.append((start, end))
                            proof_call_ids.add(call_id)
                            proof_turns.add(turn)
                            patch_proof_visible_bytes += output['bytes']
                        else:
                            failures.append(violation('assigned-patch-output-mismatch', name))
                if not ranges_cover_file(verified_patch_ranges, assigned_patch_lines):
                    failures.append(violation('missing-assigned-patch-range', args.adapter))
                    missing.extend((0, f'{assigned_patch} lines {start}-{end}') for start, end
                                   in uncovered_ranges(verified_patch_ranges, assigned_patch_lines))
                elif not ranges_cover_file_in_order(verified_patch_ranges, assigned_patch_lines):
                    failures.append(violation('evidence-read-order', args.adapter))
                assigned_patch_ranges = [
                    {'line_start': start, 'line_end': end}
                    for start, end in sorted(set(verified_patch_ranges)) if end >= start
                ]
                patch_proof_calls = len(proof_call_ids)
                patch_proof_turns = len(proof_turns)
                credited_windows = [(start, end + 1) for start, end in verified_patch_ranges
                                    if end >= start]

                def patch_lines_read(start, end):
                    return intervals_cover(credited_windows, start, end + 1)

            patch_index = None
            observed_required_segments = []
            required_segment_call_ids = set()
            observed_by_required = {index: [] for index in range(len(required_source_ranges))}
            seen_required_segments = set()
            for call_id, (name, data, turn) in calls.items():
                output = outputs.get(call_id)
                if output is None or not output['success']:
                    continue
                for path in paths_opened_by_call(name, data, root):
                    if path.parent != session or not SOURCE_SEGMENT_NAME.fullmatch(path.name):
                        continue
                    assigned_segment = required_segment_paths.get(path)
                    if assigned_segment is None:
                        failures.append(violation('unassigned-required-source-segment', name))
                        continue
                    required_index, required, segment = assigned_segment
                    identity = (required_index, segment['index'])
                    duplicate = identity in seen_required_segments
                    if not complete_packet_read(name, data, path, root):
                        failures.append(violation('partial-required-source-segment', name))
                        continue
                    if output['bytes'] > OUTPUT_BYTES:
                        failures.append(violation('tool-output-too-large', name))
                        blocked.add(call_id)
                        continue
                    try:
                        metadata = path.lstat()
                        safe = (not path.is_symlink() and metadata.st_nlink == 1
                                and path.is_file() and metadata.st_size == segment['raw_bytes'])
                        raw = path.read_bytes() if safe else b''
                    except OSError:
                        safe = False
                        raw = b''
                    if not safe:
                        failures.append(violation('redirected-required-source-segment', name))
                        continue
                    if (hashlib.sha256(raw).hexdigest() != segment['content_sha256']
                            or not delivered_matches_bytes(
                                args.adapter, name, output['value'], raw, 1)):
                        failures.append(violation('required-source-output-mismatch', name))
                        continue
                    if duplicate or (turn, identity) in paced_segment_reads:
                        failures.append(violation('duplicate-required-source-segment', name))
                        continue
                    paced_segment_reads.add((turn, identity))
                    if evidence_module.source_segment_requires_standalone_turn(segment):
                        oversized_required_segment_calls.add(call_id)
                    paced_segment_calls.append((call_id, turn))
                    if call_id in blocked:
                        continue
                    credited.add(call_id)
                    seen_required_segments.add(identity)
                    observed_by_required[required_index].append(segment['index'])
                    observed_required_segments.append(identity)
                    required_segment_call_ids.add(call_id)
                    if required['blob_tree'] == snapshot_tree:
                        tool_ranges.append({'path': required['path'],
                                            'line_start': segment['line_start'],
                                            'line_end': segment['line_end'], 'origin': 'tool'})
                    source_read_call_ids.add(call_id)
            for required_index, required in enumerate(required_source_ranges):
                try:
                    blob, blob_line_index = manifest_blob(
                        evidence_repository, required, manifest_blob_cache)
                    expected_required = byte_range_lines(
                        blob_line_index, required['line_start'], required['line_end'])
                    if hashlib.sha256(expected_required).hexdigest() != required['content_sha256']:
                        raise ValueError('required source content hash mismatch')
                    if 'patch_proof' in required:
                        if patch_index is None:
                            patch_index = evidence_module.patch_new_side_index(assigned_patch_raw)
                        proof = required['patch_proof']
                        span = (proof['patch_line_start'], proof['patch_line_end'])
                        if (required['segments']
                                or required['blob_tree'] != snapshot_tree
                                or evidence_module.patch_proof_span(
                                    patch_index, required, blob_line_index) != span):
                            raise ValueError('patch-proven source range differs from the patch')
                        if patch_lines_read(*span):
                            required_source_range_proofs.append({
                                key: required[key] for key in (
                                    'path', 'line_start', 'line_end', 'blob_tree', 'blob_oid',
                                    'content_sha256')
                            })
                            patch_source_ranges.append({
                                'path': required['path'], 'line_start': required['line_start'],
                                'line_end': required['line_end'], 'origin': 'patch'})
                        continue
                    expected_segments = required['segments']
                    observed = observed_by_required[required_index]
                    for segment in expected_segments:
                        expected = byte_range_lines(
                            blob_line_index, segment['line_start'], segment['line_end'])
                        if (len(expected) != segment['raw_bytes']
                                or hashlib.sha256(expected).hexdigest() != segment['content_sha256']
                                or (session / segment['artifact']).read_bytes() != expected):
                            raise ValueError('required source segment identity mismatch')
                    expected_order = [row['index'] for row in expected_segments]
                    if observed != sorted(observed):
                        failures.append(violation('reordered-required-source-segments', args.adapter))
                    if observed != expected_order:
                        failures.append(violation('missing-required-source-segment', args.adapter))
                        missing.extend((2, str(session / segment['artifact']))
                                       for segment in expected_segments
                                       if segment['index'] not in observed)
                    if observed == expected_order:
                        required_source_range_proofs.append({
                            key: required[key] for key in (
                                'path', 'line_start', 'line_end', 'blob_tree', 'blob_oid',
                                'content_sha256')
                        })
                except (KeyError, OSError, TypeError, ValueError, UnicodeError):
                    failures.append(violation('invalid-required-source-identity', args.adapter))
            expected_segment_order = [
                (required_index, segment.get('index'))
                for required_index, required in enumerate(required_source_ranges)
                for segment in required['segments']]
            within_range_ordered = all(
                observed_by_required[required_index] == [row['index'] for row in required['segments']]
                for required_index, required in enumerate(required_source_ranges)
                if 'patch_proof' not in required)
            all_segments_complete = (
                len(required_source_range_proofs) == len(required_source_ranges)
                and len(observed_required_segments) == len(expected_segment_order)
                and set(observed_required_segments) == set(expected_segment_order))
            order_patch_calls = exact_patch_chunk_calls if patch_proof_mode == 'chunks' \
                else proof_call_ids
            order_packet_paths = list(assigned_paths)
            order_segment_paths = [
                session / segment['artifact']
                for required in required_source_ranges for segment in required['segments']
            ]
            cross_range_complete_in_phase = (
                all_segments_complete
                and within_range_ordered
                and required_ranges_contiguous(observed_required_segments)
                and evidence_phase_barrier_ok(
                    calls, outputs, order_patch_calls, order_packet_paths,
                    order_segment_paths, evidence_index, root, session, verified_call_ranges))
            if (observed_required_segments != sorted(observed_required_segments)
                    and not cross_range_complete_in_phase):
                failures.append(violation('reordered-required-source-segments', args.adapter))
            # A gap before a credited segment is final unless phase-2 cross-range reads are complete.
            recoverable = recoverable and (
                observed_required_segments == expected_segment_order[:len(observed_required_segments)]
                or cross_range_complete_in_phase)
            for turn in {turn for _, turn in paced_segment_calls}:
                turn_calls = turns.get(turn, [])
                source_only_batch = source_only_segment_turn(
                    args.adapter, turn_calls, outputs, required_segment_call_ids,
                    source_segment_batch_limit)
                segment_count = sum(call_turn == turn for _, call_turn in paced_segment_calls)
                if (segment_count > source_segment_batch_limit
                        or (segment_count > adapter_read_batch_limit and not source_only_batch)):
                    failures.append(violation('required-source-segment-batch-too-large', args.adapter))
            failures.extend(evidence_order_violations(
                calls, outputs, order_patch_calls, order_packet_paths, order_segment_paths,
                evidence_index, root, session,
                verified_call_ranges))
            ordered_proof_calls = ({call_id for call_id, _ in paced_chunk_calls}
                                   | {call_id for call_id, _ in paced_segment_calls}
                                   | paced_index_calls)
            for turn in turns:
                proof_reads = [call_id for call_id in turns[turn]
                               if call_id in ordered_proof_calls]
                source_only_batch = source_only_segment_turn(
                    args.adapter, turns[turn], outputs, required_segment_call_ids,
                    source_segment_batch_limit)
                if len(proof_reads) > adapter_read_batch_limit and not source_only_batch:
                    failures.append(violation('evidence-proof-batch-too-large', args.adapter))
                if (len(turns[turn]) > 1
                        and any(call_id in oversized_required_segment_calls
                                for call_id in proof_reads)):
                    failures.append(violation(
                        'oversized-required-source-segment-batched', args.adapter))
            required_source_range_proofs.sort(key=lambda row: (
                row['path'], row['line_start'], row['line_end'], row['blob_tree'],
                row['blob_oid'], row['content_sha256']))
            component_ids = set(context['components'])
            boundary_paths = {
                path for component in manifest['components']
                if component['id'] in component_ids for path in component['boundary']
            }
            post_index_source_ranges = post_index_ranges(
                calls, verified_call_ranges, index_complete_call)
            source_failures = source_read_requirement_violations(
                context, boundary_paths, tool_ranges, args.adapter, snapshot_tree,
                post_index_source_ranges)
            failures.extend(source_failures)
            if source_failures:
                # Without a current-tree target, any component boundary read in the snapshot
                # counts; the prompt names the first, and a deleted one cannot be read.
                readable = sorted(path for path in boundary_paths if frozen_entries.get(
                    snapshot_tree, {}).get(path, ('',))[0] in ('100644', '100755'))
                item = required_source_item(
                    evidence_module.repository_source_target(context, snapshot_tree)
                    if snapshot_tree is not None else None, next(iter(readable), None))
                if item is not None:
                    missing.append((4, item))
        except (KeyError, OSError, TypeError, ValueError):
            failures.append(violation('invalid-source-context', args.adapter))

    if manifest is None:
        try:
            target = validate_required_post_index_source_target(
                parse_required_post_index_source_target(prompt_lines), root)
            if target is not None:
                evidence_index = required_evidence_index_path(prompt_lines, session)
                _, _, index_complete_call, _ = collect_evidence_index_reads(
                    args.adapter, calls, outputs, blocked, evidence_index, root, source_cache)
                if index_complete_call is None:
                    failures.append(violation('missing-evidence-index', args.adapter))
                    missing.append((3, str(evidence_index)))
                post_index_source_ranges = post_index_ranges(
                    calls, verified_call_ranges, index_complete_call)
                if not _load_evidence_module().source_target_covered(
                        target, post_index_source_ranges):
                    failures.append(violation('missing-required-source-read', args.adapter))
                    missing.append((4, required_source_item(target)))
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            failures.append(violation('missing-required-source-read', args.adapter))

    for turn, size in turn_sizes.items():
        if size <= OUTPUT_BYTES:
            continue
        output_calls = [call_id for call_id in turns.get(turn, []) if call_id in outputs]
        ordinary_exempt = (len(output_calls) == 1 and byte_exempt(
            calls[output_calls[0]][0], calls[output_calls[0]][1],
            root, session, complete_paths))
        proof_exempt = ordered_proof_turn_exempt(
            adapter_read_batch_limit, output_calls,
            exact_patch_chunk_calls
            | repeated_chunk_calls
            | required_segment_call_ids
            | exact_evidence_index_calls,
            size) or source_only_segment_turn(
                args.adapter, turns.get(turn, []), outputs,
                required_segment_call_ids, source_segment_batch_limit)
        if not ordinary_exempt and not proof_exempt:
            failures.append(violation('tool-turn-output-too-large', args.adapter))
            blocked.update(turns.get(turn, []))

    source_ranges = []
    for row in [*packet_ranges, *tool_ranges, *patch_source_ranges]:
        if row not in source_ranges:
            source_ranges.append(row)
    source_ranges.sort(key=lambda row: (row['path'], row['line_start'], row['line_end'], row['origin']))
    source_read_calls = len(source_read_call_ids)
    source_read_batches = 0
    required_source_ranges_covered = len(required_source_range_proofs)
    if required_source_role == 'integration' \
            and required_source_ranges_covered != len(required_source_ranges):
        failures.append(violation('missing-required-source-range', args.adapter))
    if manifest is not None and manifest.get('phase') == 'plan':
        try:
            plan = manifest['plan']; plan_sha256 = plan['sha256']
            assigned_cluster_ids = set(assignment.get(
                'plan_clusters', [cluster['id'] for cluster in plan['clusters']]))
            assigned_clusters = [cluster for cluster in plan['clusters']
                                 if cluster['id'] in assigned_cluster_ids]
            plan_artifact_sha256 = plan['sha256']
            searches = []
            for call_id, (name, data, _) in calls.items():
                output = outputs.get(call_id)
                if output is None or not output['success'] or call_id in blocked:
                    continue
                result_text = output_text(output['value'])
                if result_text is None or len(split_lf_text(result_text)) > SEARCH_RESULTS:
                    continue
                result_paths = search_result_paths(output['value'])
                contract = None if result_paths is None else repository_search_pattern(name, data, root)
                if contract is not None:
                    searches.append((call_id, contract, output_digest(output['value']), result_paths))
            for cluster in assigned_clusters:
                site_paths = {row['path'] for row in cluster['paths'] if row['field'] == 'sites'}
                prepared = cluster.get('search_proof')
                if prepared is not None:
                    plan_cluster_search_proofs.append({
                        'cluster': cluster['id'], 'search_contract': cluster['search_contract'],
                        'call_id': 'prepared:' + prepared['artifact'],
                        'output_sha256': prepared['sha256']})
                else:
                    matches = [(call_id, result_hash) for call_id, contract, result_hash, result_paths in searches
                               if contract == cluster['search_contract'] and site_paths <= result_paths]
                    if not matches:
                        failures.append(violation('missing-plan-cluster-search', args.adapter))
                    else:
                        call_id, result_hash = matches[0]
                        plan_cluster_search_proofs.append({
                            'cluster': cluster['id'], 'search_contract': cluster['search_contract'],
                            'call_id': call_id, 'output_sha256': result_hash})
                for required in cluster['paths']:
                    relevant = [row for row in source_ranges if row['path'] == required['path']
                                and (required['line_start'] is None
                                     or (row['line_start'] <= required['line_end']
                                         and required['line_start'] <= row['line_end']))]
                    covered = (bool(relevant) if required['line_start'] is None
                               else required_range_covered(required, relevant))
                    if not covered:
                        failures.append(violation('missing-plan-cluster-source', args.adapter))
                        continue
                    plan_cluster_source_proofs.append({
                        'cluster': cluster['id'], 'path': required['path'],
                        'line_start': required['line_start'], 'line_end': required['line_end'],
                        'ranges': relevant})
        except (KeyError, TypeError, ValueError):
            failures.append(violation('invalid-plan-evidence', args.adapter))
    if manifest is None:
        budget_model = roster_model_for_seat(session, getattr(args, 'seat', None))
        receipted_expansion_limit = None
    else:
        receipted_expansion_limit = (
            manifest.get('task_capacity', {}).get('seats', {}).get(seat, {})
            .get('repository_expansion_call_limit')
        )
    expansion_calls = [
        call_id for call_id, (name, data, _) in calls.items()
        if repository_expansion_call(name, data, root, session)
    ]
    expansion_limit = (
        receipted_expansion_limit if type(receipted_expansion_limit) is int
        else repository_expansion_call_limit_for_seat(
            budget_source_required, budget_source_target, budget_model)
    )
    if len(expansion_calls) > expansion_limit:
        failures.append(violation('repository-expansion-call-limit', args.adapter))
    result_path = None
    result = None
    result_hash = None
    finding_citations = 0
    citation_gaps = []
    try:
        result_path, result = result_for_audit(args)
        if result_path is not None:
            result_hash = digest(result_path)
            plan_name = f"r{manifest['label']}-plan.md" if manifest is not None \
                and manifest.get('phase') == 'plan' else None
            plan_lines = len(split_lf_lines((session / plan_name).read_bytes())) if plan_name else 0
            for finding in result['findings']:
                if plan_name is not None and finding.get('file') == plan_name:
                    start = finding.get('line_start'); end = finding.get('line_end')
                    if (type(start) is int and type(end) is int
                            and 1 <= start <= end <= plan_lines):
                        plan_finding_citations += 1
                        plan_citation_ranges.append({'line_start': start, 'line_end': end})
                    else:
                        failures.append(violation('invalid-plan-finding-range', args.adapter))
                elif intersects(finding, source_ranges):
                    finding_citations += 1
                else:
                    failures.append(violation('unsubstantiated-finding-range', args.adapter))
                    citation_gaps.append((finding.get('file'), finding.get('line_start'),
                                          finding.get('line_end')))
                    # A bounded Read of the cited lines credits them: the stop gate asks for it.
                    cited = {'path': finding.get('file'), 'line_start': finding.get('line_start'),
                             'line_end': finding.get('line_end')}
                    if (isinstance(cited['path'], str) and cited['path']
                            and type(cited['line_start']) is int
                            and type(cited['line_end']) is int
                            and 1 <= cited['line_start'] <= cited['line_end']):
                        gap = (5, required_source_item(cited))
                        if gap not in missing:
                            missing.append(gap)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        failures.append(violation('invalid-review-result', args.adapter))
    unique = []
    for item in failures:
        if item not in unique:
            unique.append(item)
    advisories = []
    fatal = unique
    if manifest is not None:
        # A repeated segment earns no credit and no proof-read count, so alone it only advises.
        codex_fatal = {'evidence-proof-batch-too-large', 'source-packet-batch-too-large'}
        claude_fatal = {'evidence-proof-batch-too-large'}
        fatal = [item for item in unique
                 if item.get('code') not in ADVISORY_CODES
                 or (args.adapter == 'codex' and item.get('code') in codex_fatal)
                 or (args.adapter == 'claude' and item.get('code') in claude_fatal)]
        if not fatal:
            advisories = unique
            unique = []
    citation_reaudit = False
    reviewed = result if isinstance(result, dict) else None
    findings = reviewed.get('findings') if reviewed is not None else None
    if should_salvage_citations(findings, source_ranges, unique):
        advisories = list(unique)
        unique = []
        citation_reaudit = True
    if progress is not None:
        progress.update({
            'missing': [item for _, item in sorted(missing, key=lambda row: row[0])],
            'recoverable': recoverable,
            'index_gaps': index_gaps,
            'fatal': [item.get('code') for item in fatal] if unique else [],
        })
        if (getattr(args, 'citation_repair', False) and args.adapter == 'codex'
                and recoverable and manifest is not None and evidence_repository is not None
                and {item['code'] for item in unique} == {'unsubstantiated-finding-range'}
                and len(citation_gaps) <= expansion_limit - len(expansion_calls)):
            progress['citation_repair'] = citation_repair_commands(
                citation_gaps, evidence_repository, frozen_entries.get(snapshot_tree, {}))
    result = {
        'schema_version': 2,
        'status': 'invalid' if unique else 'valid',
        'evidence_scoped': evidence_scoped,
        'narrow': narrow,
        'adapter': args.adapter,
        'prompt_sha256': digest(args.prompt) if prompt.is_file() else None,
        'stream_sha256': digest(args.raw) if Path(args.raw).is_file() else None,
        'result_sha256': result_hash,
        'evidence_manifest_sha256': manifest_hash,
        'violations': unique,
        'advisories': advisories,
        'tool_calls': len(calls),
        'tool_turns': len(turns),
        'tool_output_bytes': sum(output['bytes'] for output in outputs.values()),
        'max_tool_output_bytes': max((output['bytes'] for output in outputs.values()), default=0),
        'recognized_tool_calls': recognized_tool_calls,
        'source_read_calls': source_read_calls,
        'source_read_batches': source_read_batches,
        'packet_shards': packet_shards,
        'packet_bytes': packet_bytes,
        'packet_ranges': packet_range_count,
        'post_index_source_ranges': post_index_source_ranges,
        'opened_source_ranges': sum(row['origin'] == 'tool' for row in source_ranges),
        'required_source_ranges_covered': required_source_ranges_covered,
        'required_source_range_proofs': required_source_range_proofs,
        'assigned_patch_sha256': assigned_patch_sha256,
        'assigned_patch_bytes': assigned_patch_bytes,
        'assigned_patch_lines': assigned_patch_lines,
        'assigned_patch_reads': assigned_patch_reads,
        'assigned_patch_ranges': assigned_patch_ranges,
        'patch_proof_mode': patch_proof_mode,
        'patch_proof_calls': patch_proof_calls,
        'patch_proof_turns': patch_proof_turns,
        'patch_proof_visible_bytes': patch_proof_visible_bytes,
        'expected_patch_chunks': expected_patch_chunks,
        'opened_patch_chunks': opened_patch_chunks,
        'plan_sha256': plan_sha256,
        'plan_cluster_search_proofs': plan_cluster_search_proofs,
        'plan_cluster_source_proofs': plan_cluster_source_proofs,
        'plan_artifact_sha256': plan_artifact_sha256,
        'plan_citation_ranges': plan_citation_ranges,
        'plan_finding_citations': plan_finding_citations,
        'finding_citations': finding_citations,
        'source_ranges': source_ranges,
    }
    if citation_reaudit:
        result['citation_reaudit'] = True
    return result, unique, blocked & credited


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    hooks = commands.add_parser('hook')
    hooks.add_argument('--root', required=True)
    hooks.add_argument('--session', required=True)
    hooks.add_argument('--prompt')
    hooks.add_argument('--deps')
    hooks.add_argument('--raw')
    hooks.add_argument('--gate')
    post_hooks = commands.add_parser('post-hook')
    post_hooks.add_argument('--root', required=True)
    post_hooks.add_argument('--session', required=True)
    post_hooks.add_argument('--prompt')
    post_hooks.add_argument('--deps')
    post_hooks.add_argument('--gate')
    gates = commands.add_parser('read-gate-init')
    gates.add_argument('--prompt', required=True)
    gates.add_argument('--root', required=True)
    gates.add_argument('--session', required=True)
    gates.add_argument('--state', required=True)
    stops = commands.add_parser('stop-hook')
    stops.add_argument('--adapter', default='claude', choices=('claude',))
    stops.add_argument('--raw', required=True)
    stops.add_argument('--prompt', required=True)
    stops.add_argument('--root', required=True)
    stops.add_argument('--session', required=True)
    stops.add_argument('--state', required=True)
    stops.add_argument('--seat')
    stops.add_argument('--deps')
    stops.add_argument('--evidence-cache')
    stops.add_argument('--log')
    stops.add_argument('--timeout', type=int)
    caches = commands.add_parser('evidence-cache')
    caches.add_argument('--prompt', required=True)
    caches.add_argument('--root', required=True)
    caches.add_argument('--session', required=True)
    caches.add_argument('--cache', required=True)
    agy_gaps = commands.add_parser('agy-gap-check')
    agy_gaps.add_argument('--raw', required=True)
    agy_gaps.add_argument('--prompt', required=True)
    agy_gaps.add_argument('--root', required=True)
    agy_gaps.add_argument('--session', required=True)
    agy_gaps.add_argument('--result', required=True)
    agy_gaps.add_argument('--seat')
    agy_gaps.add_argument('--deps')
    agy_gaps.add_argument('--evidence-cache')
    prompts = commands.add_parser('validate-prompt')
    prompts.add_argument('--root', required=True)
    prompts.add_argument('--session', required=True)
    prompts.add_argument('--manifest', required=True)
    prompts.add_argument('--seat', required=True, action='append')
    prompts.add_argument('--prompt', required=True, action='append')
    audits = commands.add_parser('audit')
    audits.add_argument('--adapter', required=True,
                        choices=('codex', 'grok', 'gemini', 'claude', 'agent', 'cursor-sdk', 'agy'))
    audits.add_argument('--result')
    audits.add_argument('--raw', required=True)
    audits.add_argument('--prompt', required=True)
    audits.add_argument('--root', required=True)
    audits.add_argument('--session', required=True)
    audits.add_argument('--seat')
    audits.add_argument('--deps')
    audits.add_argument('--out', required=True)
    args = parser.parse_args()
    if args.command == 'hook':
        return hook(args)
    if args.command == 'post-hook':
        return post_hook(args)
    if args.command == 'stop-hook':
        return stop_hook(args)
    if args.command == 'read-gate-init':
        return read_gate_init(args)
    if args.command == 'evidence-cache':
        return evidence_cache(args)
    if args.command == 'agy-gap-check':
        return agy_gap_check(args)
    if args.command == 'validate-prompt':
        try:
            return validate_prompt(args)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as error:
            print('prompt validation: ' + str(error), file=sys.stderr)
            return 2
    return audit(args)


if __name__ == '__main__':
    sys.exit(main())
