#!/usr/bin/env python3
"""Build deterministic review scopes and certify completed snapshot coverage."""
import argparse
import ast
from bisect import bisect_right
from collections import Counter
from contextlib import contextmanager, redirect_stdout, suppress
from difflib import SequenceMatcher
from functools import lru_cache
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import posixpath
import weakref

LIB_DIR = Path(__file__).resolve().parent / 'lib'
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))
from review_limits import (AGY_SOURCE_READ_LINES, CLAUDE_MAX_TURNS,
                           MANDATORY_REPOSITORY_READ_LIMIT, MANIFEST_MAX_BYTES,
                           CODEX_READ_LINES, CODEX_SOURCE_READ_LINES,
                           PROVIDER_TURN_RESERVE, READ_LINES,
                           REPOSITORY_EXPANSION_CALL_LIMIT,
                           REPOSITORY_REFUTATION_CALL_RESERVE,
                           mandatory_repository_read_limit_for_seat,
                           repository_expansion_call_limit_for_seat,
                           repository_refutation_call_reserve_for_model)
from session_inputs import session_input_lock, validate_standard_inputs
from roster import (codex_catalog, codex_catalog_path, cursor_sdk_identity,
                    validate_cursor_sdk_qualification)
from workhorse import (AGY_CHAIN as WORKHORSE_AGY_CHAIN, CHAIN as WORKHORSE_CHAIN,
                       ORDER as WORKHORSE_ORDER, SEAT, escalation_row,
                       overlay_roster, plan_seat, roster_family, select_codex_family, share_row)
import context_budget
import repo_instructions

BUNDLES = ('correctness-boundaries', 'security-state-api',
           'concurrency-resources-performance', 'tests-observability-maintenance-regression')
PLAN_BUNDLES = ('plan-completeness', 'plan-soundness', 'plan-simplicity', 'plan-tests')
SOURCE_CONTEXT_LIMIT = 16 * 1024
AGY_SOURCE_CONTEXT_LIMIT = 8 * 1024
# An owner is measured for splitting only when its patch alone would fill this share of the window.
SHARE_MEASURE_PERCENT = 25
SOURCE_SEGMENT_VISIBLE_LIMIT = 16 * 1024
SOURCE_SEGMENT_SINGLE_LINE_VISIBLE_LIMIT = 32 * 1024
AGY_SOURCE_SEGMENT_VISIBLE_LIMIT = 8 * 1024
AGY_SOURCE_SEGMENT_SINGLE_LINE_VISIBLE_LIMIT = 8 * 1024
SOURCE_SEGMENT_LINE_LIMIT = READ_LINES
SOURCE_SEGMENT_PREFIX_RESERVE = 8
CLAUDE_SOURCE_SEGMENT_BATCH_LIMIT = 4
SOURCE_SEGMENT_BATCH_VISIBLE_LIMIT = 60 * 1024
PATCH_CHUNK_RAW_LIMIT = 24 * 1024
PATCH_CHUNK_VISIBLE_LIMIT = 30 * 1024
AGY_PATCH_CHUNK_RAW_LIMIT = 8 * 1024
AGY_PATCH_CHUNK_VISIBLE_LIMIT = 8 * 1024
PATCH_CHUNK_LINE_LIMIT = 1000
PATCH_CHUNK_PREFIX_RESERVE = 8
PLAN_MAX_BYTES = 256 * 1024
PLAN_CLOSURE_MAX_BYTES = 8 * 1024 * 1024
PLAN_SEARCH_MAX_BYTES = 32 * 1024
PLAN_SEARCH_MAX_RESULTS = 80
PLAN_SEARCH_OVERFLOW_RESULTS = PLAN_SEARCH_MAX_RESULTS + 1
PLAN_SEARCH_TIMEOUT_DEFAULT = 30
SOURCE_PACKET_BATCH_LIMIT = 1
SOURCE_ANCHOR_RADIUS = 8
DECLARATION_PAIR_LIMIT = 4096
DECLARATION_PAIR_TOKEN_LIMIT = 1_000_000
SOURCE_CONTEXT_REASONS = ('declaration', 'production-caller', 'related-test',
                          'gate', 'extra-caller', 'extra-test')
NAVIGATION_ROW_LIMIT = 1024
NAVIGATION_TOTAL_LIMIT = 16384
AGY_NAVIGATION_TOTAL_LIMIT = 8 * 1024
SAFE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
DIFF = ['diff', '--no-ext-diff', '--no-textconv', '--no-renames',
        '--no-indent-heuristic', '--diff-algorithm=myers', '--no-color',
        '--unified=3', '--binary', '--full-index', '--src-prefix=a/', '--dst-prefix=b/']
PATCH_INDEX_HEADER = re.compile(
    rb'(diff --git [^\n]+\n(?:(?:old mode|new mode|new file mode|deleted file mode) [0-7]{6}\n)*)'
    rb'index ([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})( [0-7]{6})?\n')
OVERSIZED_BLOB = object()
OBJECT_ID = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
OBJECT_QUERIES = {}
ACTIVE_PLAN_SEARCHES = set()
SOURCE_CONTEXT_RECONSTRUCTION_MEMO: dict[tuple[str, ...], dict] = {}


def is_replacement_label(parent_label, child_label):
    if child_label == parent_label + 'x':
        return True
    prefix = parent_label + 'x'
    suffix = child_label[len(prefix):] if child_label.startswith(prefix) else ''
    return (bool(suffix) and suffix.isdecimal() and int(suffix) >= 2
            and SAFE_NAME.fullmatch(child_label) is not None)


def same_model_failure_binding(session, label, seat, executor, expected=None):
    attempts = attempt_module()
    stem = f'r{label}-{seat}'
    prompt = session / (stem + '.prompt.md')
    exit_path, result = session / (stem + '.exit'), session / (stem + '.json')
    live = (exit_path, result, prompt)
    if expected is not None and set(expected) == {path.name for path in live}:
        if attempts.completed_launch(session, label, seat, prompt) and attempts.incomplete_proof(result):
            return {path.name: digest(attempts.private_bytes(path)) for path in live}
        retirement = attempts.incomplete_proof_retirement(session, label, seat)
        if retirement is not None:
            prompt_sha = digest(attempts.private_bytes(prompt))
            result_sha = digest(attempts.private_bytes(result))
            if retirement['prompt_sha256'] == prompt_sha and retirement['result_sha256'] == result_sha:
                return {exit_path.name: digest(b'0\n'), result.name: result_sha, prompt.name: prompt_sha}
        return {}
    paths = attempts.terminal_failure_artifacts(session, label, seat, prompt, executor)
    return {path.relative_to(session).as_posix(): digest(attempts.private_bytes(path)) for path in paths}


def phase_bundles(phase):
    return PLAN_BUNDLES if phase == 'plan' else BUNDLES


def read_batch_limit(adapter):
    return 2 if adapter in ('claude', 'codex') else 1


def source_segment_batch_limit(adapter):
    return (CLAUDE_SOURCE_SEGMENT_BATCH_LIMIT if adapter == 'claude'
            else read_batch_limit(adapter))


_AGY_READ_LINE_LIMIT = AGY_SOURCE_READ_LINES


@contextmanager
def _with_agy_read_line_limit(limit):
    global _AGY_READ_LINE_LIMIT
    previous = _AGY_READ_LINE_LIMIT
    _AGY_READ_LINE_LIMIT = limit
    try:
        yield
    finally:
        _AGY_READ_LINE_LIMIT = previous


def read_line_limit(adapter):
    if adapter == 'codex':
        return CODEX_SOURCE_READ_LINES
    if adapter == 'agy':
        return _AGY_READ_LINE_LIMIT
    return READ_LINES


def patch_line_limit(adapter):
    return CODEX_READ_LINES if adapter == 'codex' else READ_LINES


def read_tool_name(adapter):
    return ('Read' if adapter in ('agent', 'claude', 'cursor-agent') else
            'council_read' if adapter == 'cursor-sdk' else 'read_file')


def source_context_limit(adapter):
    """Return the per-shard visible byte limit for `adapter` (`agy` caps run_command stdout at ~10 KiB)."""
    return AGY_SOURCE_CONTEXT_LIMIT if adapter == 'agy' else SOURCE_CONTEXT_LIMIT


def source_segment_limits(adapter):
    """Return `(visible_limit, single_line_limit)` for required source segments on `adapter`."""
    if adapter == 'agy':
        return AGY_SOURCE_SEGMENT_VISIBLE_LIMIT, AGY_SOURCE_SEGMENT_SINGLE_LINE_VISIBLE_LIMIT
    return SOURCE_SEGMENT_VISIBLE_LIMIT, SOURCE_SEGMENT_SINGLE_LINE_VISIBLE_LIMIT


def patch_chunk_limits(adapter):
    """Return `(raw_limit, visible_limit)` for assigned patch chunks on `adapter`."""
    if adapter == 'agy':
        return AGY_PATCH_CHUNK_RAW_LIMIT, AGY_PATCH_CHUNK_VISIBLE_LIMIT
    return PATCH_CHUNK_RAW_LIMIT, PATCH_CHUNK_VISIBLE_LIMIT


def navigation_total_limit(adapters):
    """Return the `r*-evidence.md` byte limit for the assigned seat `adapters`."""
    return AGY_NAVIGATION_TOTAL_LIMIT if 'agy' in set(adapters) else NAVIGATION_TOTAL_LIMIT


def plan_search_timeout(environment):
    value = environment.get('REV_PLAN_SEARCH_TIMEOUT', str(PLAN_SEARCH_TIMEOUT_DEFAULT))
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+', value):
        raise ValueError('REV_PLAN_SEARCH_TIMEOUT must be an integer from 1 to 300')
    timeout = int(value)
    if not 1 <= timeout <= 300:
        raise ValueError('REV_PLAN_SEARCH_TIMEOUT must be an integer from 1 to 300')
    return timeout


PREPARE_TIMEOUT_DEFAULT = 1200
PREPARE_PROGRESS = {
    'active': False,
    'stage': 'start',
    'deadline': None,
    'timed_out': False,
    'refusals': None,
}


class PrepareTimeout(ValueError):
    pass


class CapacityRefusal(Exception):
    def __init__(self, limit, count, target, windows):
        self.limit = limit
        self.count = count
        self.target = target
        self.windows = windows
        super().__init__('capacity refusal')


def prepare_timeout(environment):
    value = environment.get('REV_PREPARE_TIMEOUT', str(PREPARE_TIMEOUT_DEFAULT))
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+', value):
        raise ValueError('REV_PREPARE_TIMEOUT must be an integer from 1 to 3600')
    timeout = int(value)
    if not 1 <= timeout <= 3600:
        raise ValueError('REV_PREPARE_TIMEOUT must be an integer from 1 to 3600')
    return timeout


def prepare_stage(stage):
    if not PREPARE_PROGRESS.get('active'):
        return
    PREPARE_PROGRESS['stage'] = stage
    print('evidence: stage ' + stage, file=sys.stderr, flush=True)
    deadline = PREPARE_PROGRESS.get('deadline')
    if deadline is not None and time.monotonic() > deadline:
        PREPARE_PROGRESS['timed_out'] = True
        raise PrepareTimeout('preparation timed out during ' + stage)


def evidence_modes(environment, parent=None):
    chunk_explicit = 'REV_PATCH_CHUNKS' in environment
    source_explicit = 'REV_SOURCE_CONTEXT' in environment
    chunk_mode = environment.get('REV_PATCH_CHUNKS', 'auto')
    source_mode = environment.get('REV_SOURCE_CONTEXT', '0')
    if chunk_mode not in ('auto', '0', '1'):
        raise ValueError('REV_PATCH_CHUNKS must be auto, 0, or 1')
    if source_mode not in ('0', '1'):
        raise ValueError('REV_SOURCE_CONTEXT must be 0 or 1')
    if parent is None:
        return chunk_mode, source_mode == '1'
    parent_chunk_mode = parent.get('patch_chunks_mode')
    parent_source_enabled = parent.get('source_context', {}).get('enabled')
    if (parent_chunk_mode not in ('auto', '0', '1')
            or type(parent_source_enabled) is not bool):
        raise ValueError('parent evidence modes are invalid')
    if chunk_explicit and chunk_mode != parent_chunk_mode:
        raise ValueError('repair patch chunk setting conflicts with parent assignment')
    if source_explicit and (source_mode == '1') is not parent_source_enabled:
        raise ValueError('repair source context setting conflicts with parent assignment')
    return parent_chunk_mode, parent_source_enabled


def unenforced_adapter(adapter):
    return adapter in ('agent', 'cursor-agent')


def with_workhorse(session, roster, seats_in_play):
    """Plan panels may seat the workhorse, and a repair may seat the chain substitute.

    Neither row is added to the frozen review roster. A name is overlaid only when
    this panel's assignments actually use it.
    """
    names = set(seats_in_play or [])
    if SEAT in names:
        roster = overlay_roster(roster, plan_seat(session), names)
    if any(isinstance(name, str) and name.startswith('escalate-') for name in names):
        roster = overlay_roster(roster, escalation_row(session), names)
    return roster


def replacement_executor_row(manifest):
    row = manifest.get('replacement_executor')
    if row is None:
        return None
    required = {'seat', 'family', 'adapter', 'model', 'effort', 'extra'}
    assignments = manifest.get('assignments')
    if (manifest.get('phase') != 'repair' or not isinstance(row, dict)
            or set(row) != required or not isinstance(assignments, dict)
            or len(assignments) != 1):
        raise ValueError('invalid replacement executor')
    seat = next(iter(assignments))
    assignment = assignments[seat]
    family = row.get('family')
    model = row.get('model')
    effort = row.get('effort')
    agy_host = os.environ.get('REVIEW_COUNCIL_HOST') == 'agy'
    allowed_chain = WORKHORSE_AGY_CHAIN if agy_host else WORKHORSE_CHAIN
    allowed_adapters = ('codex', 'claude', 'agy') if agy_host else ('codex', 'claude')
    if (row.get('seat') != seat
            or family is not None and family not in allowed_chain
            or not isinstance(row.get('adapter'), str)
            or (model is not None and (not isinstance(model, str) or not model))
            or (effort is not None and (not isinstance(effort, str) or not effort))
            or (family is not None and (model is None or effort is None))
            or row.get('extra') is not False or not isinstance(assignment, dict)
            or assignment.get('adapter') != row.get('adapter')
            or row.get('adapter') not in allowed_adapters
            or roster_family(row) != family):
        raise ValueError('replacement executor does not match its assignment')
    return dict(row)


def replacement_executor_metadata(row):
    if not isinstance(row, dict):
        raise ValueError('replacement executor must be an enforced chain seat')
    family = roster_family(row)
    allowed_adapters = (('codex', 'claude', 'agy')
                        if os.environ.get('REVIEW_COUNCIL_HOST') == 'agy'
                        else ('codex', 'claude'))
    if (row.get('adapter') not in allowed_adapters
            or row.get('extra') is not False):
        raise ValueError('replacement executor must be an enforced chain seat')
    value = {key: row.get(key) for key in ('seat', 'adapter', 'model', 'effort', 'extra')}
    value['family'] = family
    return value


def with_manifest_workhorse(session, roster, manifest):
    seats = set(manifest.get('assignments') or {})
    row = replacement_executor_row(manifest)
    if row is None:
        return with_manifest_shares(with_workhorse(session, roster, seats), manifest)
    roster = overlay_roster(roster, row, seats)
    return with_workhorse(session, roster, seats - {row['seat']})


def validate_share_records(manifest):
    """Return the physical shares of each frozen logical assignment."""
    shares = manifest.get('shares')
    partitioned = manifest.get('partitioned_shares', False)
    if ('partitioned_shares' in manifest and (partitioned is not True or not shares
            or manifest.get('phase') != 'verification'
            or not manifest.get('source_context', {}).get('patch_backed_navigation_reused'))):
        raise ValueError('invalid path-partitioned capacity shares')
    if shares is None:
        return {}
    owner = manifest.get('mechanical_owner')
    if (not isinstance(shares, dict) or not shares or not isinstance(owner, str)
            or (not partitioned and set(shares) != {owner})
            or manifest.get('phase') not in ('discovery', 'risk', 'verification')
            or manifest.get('fallback_reason')):
        raise ValueError('invalid capacity shares')
    for logical, record in shares.items():
        if not SAFE_NAME.fullmatch(logical) or not isinstance(record, dict) or set(record) != {'seats', 'components'}:
            raise ValueError('invalid capacity share record')
        seats = record['seats']
        components = record['components']
        if (not isinstance(seats, list) or len(seats) < 2
                or seats != [f'{logical}-s{index}' for index in range(1, len(seats) + 1)]
                or any(not SAFE_NAME.fullmatch(seat) for seat in seats)
                or not isinstance(components, list) or not components
                or any(not isinstance(value, str) for value in components)):
            raise ValueError('invalid capacity share record')
    return shares


def with_manifest_shares(roster, manifest):
    """The launch roster of a split panel: each share uses its frozen logical seat."""
    shares = validate_share_records(manifest)
    if not shares:
        return roster
    rows = list(roster['seats'])
    roster_ids = {row['seat'] for row in rows}
    for owner, record in shares.items():
        base = next((row for row in roster['seats'] if row.get('seat') == owner and not row.get('extra')), None)
        if base is None:
            raise ValueError('capacity share owner is absent from the frozen core roster')
        if roster_ids.intersection(record['seats']):
            raise ValueError('capacity share alias collides with the frozen roster')
        rows.extend(share_row(base, seat) for seat in record['seats'])
    return dict(roster, seats=rows)


def integration_seats(assigned, owner):
    """The seats that carry the integration role: the full-state owner, its capacity shares when
    the owner was split, or else the first assignment of a panel that lacks its owner."""
    if owner in assigned:
        return {owner}
    shares = {seat for seat, assignment in assigned.items() if assignment.get('share_of') == owner}
    return shares or {next(iter(assigned))}


def logical_assignments(manifest, shares):
    assigned = manifest['assignments']
    if not shares:
        return assigned
    logical = {seat: assignment for seat, assignment in assigned.items()
               if 'share_of' not in assignment}
    logical.update({seat: assigned[record['seats'][0]] for seat, record in shares.items()})
    return logical


def launch_seats(manifest, roster):
    """(launch seat, roster seat) pairs in roster order; a split owner is replaced by its shares."""
    assigned = manifest['assignments']
    shares = validate_share_records(manifest)
    rows = []
    for row in roster['seats']:
        seat = row.get('seat')
        if row.get('share_of'):
            continue
        if seat in assigned:
            rows.append((seat, seat))
        elif seat in shares:
            rows.extend((name, seat) for name in shares[seat]['seats'])
    named = {name for name, _ in rows}
    return rows + [(seat, seat) for seat in sorted(set(assigned) - named)]


def executor_row_for_manifest(session, manifest, seat):
    row = replacement_executor_row(manifest)
    if row is not None:
        if row['seat'] != seat:
            raise ValueError('replacement parent assignment does not match its executor')
        return row
    roster = read_json(session / 'roster.json')
    roster = with_manifest_workhorse(session, roster, manifest)
    return next((candidate for candidate in roster['seats']
                 if candidate.get('seat') == seat), None)


def replacement_root_manifest(session, manifest, fresh=False, seen=None, offline=False):
    current = manifest
    visited = set()
    while current.get('phase') == 'repair':
        if current.get('label') in visited:
            raise ValueError('cyclic replacement lineage')
        visited.add(current.get('label'))
        binding = current.get('parent_assignment')
        if not isinstance(binding, dict) or not isinstance(binding.get('manifest'), str):
            raise ValueError('repair manifest has no parent assignment')
        current, _ = validated_manifest(
            session / binding['manifest'], fresh=fresh, seen=seen, offline=offline,
            replay_plan_searches=False)
    return current


def session_chain(session):
    """Normal replacement chain for this session, including hydrogen/neon only on agy."""
    if os.environ.get('REVIEW_COUNCIL_HOST') != 'agy':
        return WORKHORSE_CHAIN
    try:
        record = json.loads((Path(session) / 'workhorse.json').read_text(encoding='utf-8'))
        if isinstance(record, dict) and record.get('host') == 'agy':
            return WORKHORSE_AGY_CHAIN
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    try:
        panel = json.loads((Path(session) / 'panel-request.json').read_text(encoding='utf-8'))
        chain = panel.get('chain') if isinstance(panel, dict) else None
        if isinstance(chain, list) and tuple(chain) == WORKHORSE_AGY_CHAIN:
            return WORKHORSE_AGY_CHAIN
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    return WORKHORSE_CHAIN


def validate_replacement_edge(parent_row, child_row, parent_is_repair=False, chain=None, same_model_retry=False):
    active_chain = WORKHORSE_CHAIN if chain is None else tuple(chain)
    order = ('cursor-grok',) + active_chain if 'cursor-grok' not in active_chain else active_chain
    parent_family = roster_family(parent_row) if parent_row else None
    child_family = roster_family(child_row) if child_row else None
    if child_family not in active_chain:
        if parent_is_repair:
            raise ValueError('nested replacement executor must remain on the default model chain')
        raise ValueError('replacement executor must be on the default model chain')
    if same_model_retry:
        if parent_is_repair:
            raise ValueError('same-model retry requires an original failed assignment')
        if (parent_family != child_family or any(
                parent_row.get(key) != child_row.get(key) for key in ('adapter', 'model', 'effort'))):
            raise ValueError('same-model retry must preserve the adapter, model, and effort')
        return
    if parent_family is None:
        if parent_is_repair:
            raise ValueError('nested replacement parent is not on the default model chain')
        return
    if (parent_family not in order or child_family not in active_chain
            or order.index(child_family) <= order.index(parent_family)):
        raise ValueError('replacement executor must advance the default model chain')


def validate_live_roster_adapters(roster):
    if (not isinstance(roster, dict) or not isinstance(roster.get('seats'), list)
            or any(not isinstance(row, dict) for row in roster['seats'])):
        raise ValueError('invalid roster shape')
    unsupported = sorted({str(row.get('adapter')) for row in roster['seats']
                          if row.get('adapter') not in ('codex', 'gemini', 'claude', 'agent', 'cursor-sdk', 'agy')})
    if unsupported:
        raise ValueError('unsupported or retired roster adapter: ' + ', '.join(unsupported))


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, indent=2) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


SOURCE_CONTEXT_WIRE_VERSION = 4
SOURCE_CONTEXT_HASH_WIRE_VERSION = 5
SOURCE_CONTEXT_PATH_WIRE_VERSION = 6
SOURCE_CONTEXT_RANGE_WIRE_VERSION = 7
SOURCE_CONTEXT_CONTENT_WIRE_VERSION = 8
PACKED_RANGE_FIELDS = ('path', 'line_start', 'line_end', 'reasons', 'component_set',
                       'source_identity', 'content_sha256', 'priority')
PACKED_RANGE_KEYS = frozenset(PACKED_RANGE_FIELDS)
SOURCE_HASH_FIELDS = ('blob_mode', 'blob_oid', 'blob_tree', 'hunk_binding_sha256')


def wire_source_context(context, *, version=SOURCE_CONTEXT_WIRE_VERSION):
    """Store per-seat sets and compact repeated proof records in later versions."""
    identities = {}
    paths = {}
    content_hashes = {}
    indexed_paths = version >= SOURCE_CONTEXT_PATH_WIRE_VERSION
    packed_ranges = version >= SOURCE_CONTEXT_RANGE_WIRE_VERSION
    indexed_content = version >= SOURCE_CONTEXT_CONTENT_WIRE_VERSION

    def swap(row, sets, pack=False):
        row = dict(row)
        row['component_set'] = sets.setdefault(tuple(row.pop('component_ids')), len(sets))
        if version >= SOURCE_CONTEXT_HASH_WIRE_VERSION:
            identity = tuple(row.pop(field) for field in SOURCE_HASH_FIELDS)
            row['source_identity'] = identities.setdefault(identity, len(identities))
        if indexed_paths:
            row['path'] = paths.setdefault(row['path'], len(paths))
        if indexed_content:
            row['content_sha256'] = content_hashes.setdefault(row['content_sha256'], len(content_hashes))
        if pack and packed_ranges and row.keys() == PACKED_RANGE_KEYS:
            return [row[field] for field in PACKED_RANGE_FIELDS]
        return row

    seats = {}
    for seat, packet in context['seats'].items():
        sets = {}
        stored = dict(packet)
        stored['omitted_source_ranges'] = [
            swap(row, sets, pack=True) for row in packet['omitted_source_ranges']]
        stored['required_source_ranges'] = [swap(row, sets) for row in packet['required_source_ranges']]
        stored['shards'] = [dict(shard, ranges=[swap(row, sets, pack=True) for row in shard['ranges']])
                            for shard in packet['shards']]
        stored['component_sets'] = [list(ids) for ids in sets]
        seats[seat] = stored
    stored = dict(context, schema_version=version, seats=seats)
    if version >= SOURCE_CONTEXT_HASH_WIRE_VERSION:
        stored['source_identities'] = [list(identity) for identity in identities]
    if indexed_paths:
        stored['source_paths'] = list(paths)
    if indexed_content:
        stored['source_content_hashes'] = list(content_hashes)
    return stored


def expand_source_context(context):
    """Inverse of wire_source_context. A schema 3 context already carries its component_ids."""
    if not isinstance(context, dict) or context.get('schema_version') not in (
            SOURCE_CONTEXT_WIRE_VERSION, SOURCE_CONTEXT_HASH_WIRE_VERSION,
            SOURCE_CONTEXT_PATH_WIRE_VERSION, SOURCE_CONTEXT_RANGE_WIRE_VERSION,
            SOURCE_CONTEXT_CONTENT_WIRE_VERSION):
        return context
    if not isinstance(context.get('seats'), dict):
        raise ValueError('invalid source context seats')
    interned = context['schema_version'] >= SOURCE_CONTEXT_HASH_WIRE_VERSION
    indexed_paths = context['schema_version'] >= SOURCE_CONTEXT_PATH_WIRE_VERSION
    packed_ranges = context['schema_version'] >= SOURCE_CONTEXT_RANGE_WIRE_VERSION
    indexed_content = context['schema_version'] >= SOURCE_CONTEXT_CONTENT_WIRE_VERSION
    identities = context.get('source_identities')
    paths = context.get('source_paths')
    content_hashes = context.get('source_content_hashes')
    if not interned and 'source_identities' in context:
        raise ValueError('unexpected source context identity table')
    if interned and (not isinstance(identities, list) or any(
            not isinstance(row, list) or len(row) != len(SOURCE_HASH_FIELDS)
            or row[0] not in ('100644', '100755')
            or any(not isinstance(value, str) or not OBJECT_ID.fullmatch(value) for value in row[1:3])
            or not isinstance(row[3], str) or not re.fullmatch('[0-9a-f]{64}', row[3])
            for row in identities)):
        raise ValueError('invalid source context identity table')
    if not indexed_paths and 'source_paths' in context:
        raise ValueError('unexpected source context path table')
    if indexed_paths and (not isinstance(paths, list)
                          or any(not isinstance(path, str) or not within(path, '.') for path in paths)
                          or len(paths) != len(set(paths))):
        raise ValueError('invalid source context path table')
    if not indexed_content and 'source_content_hashes' in context:
        raise ValueError('unexpected source context content hash table')
    if indexed_content and (not isinstance(content_hashes, list)
                            or any(not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value)
                                   for value in content_hashes)
                            or len(content_hashes) != len(set(content_hashes))):
        raise ValueError('invalid source context content hash table')

    def swap(row, sets, seat, unpack=False):
        if unpack and packed_ranges and isinstance(row, list):
            if len(row) != len(PACKED_RANGE_FIELDS):
                raise ValueError('invalid packed source context range: ' + seat)
            row = dict(zip(PACKED_RANGE_FIELDS, row))
        index = row.get('component_set') if isinstance(row, dict) else None
        if type(index) is not int or not 0 <= index < len(sets) or 'component_ids' in row:
            raise ValueError('invalid source context component set: ' + seat)
        row = dict(row)
        del row['component_set']
        row['component_ids'] = list(sets[index])
        if interned:
            identity = row.pop('source_identity', None)
            if type(identity) is not int or not 0 <= identity < len(identities) or any(
                    field in row for field in SOURCE_HASH_FIELDS):
                raise ValueError('invalid source context range identity: ' + seat)
            row.update(zip(SOURCE_HASH_FIELDS, identities[identity]))
        if indexed_paths:
            index = row.get('path')
            if type(index) is not int or not 0 <= index < len(paths):
                raise ValueError('invalid source context range path: ' + seat)
            row['path'] = paths[index]
        if indexed_content:
            index = row.get('content_sha256')
            if type(index) is not int or not 0 <= index < len(content_hashes):
                raise ValueError('invalid source context content hash reference: ' + seat)
            row['content_sha256'] = content_hashes[index]
        return row

    seats = {}
    for seat, packet in context['seats'].items():
        sets = packet.get('component_sets') if isinstance(packet, dict) else None
        if (not isinstance(sets, list) or any(not isinstance(ids, list) for ids in sets)
                or not isinstance(packet.get('omitted_source_ranges'), list)
                or not isinstance(packet.get('required_source_ranges'), list)
                or not isinstance(packet.get('shards'), list)
                or any(not isinstance(shard, dict) or not isinstance(shard.get('ranges'), list)
                       for shard in packet['shards'])):
            raise ValueError('invalid source context component sets: ' + seat)
        expanded = {key: value for key, value in packet.items() if key != 'component_sets'}
        expanded['omitted_source_ranges'] = [
            swap(row, sets, seat, unpack=True) for row in packet['omitted_source_ranges']]
        expanded['required_source_ranges'] = [
            swap(row, sets, seat) for row in packet['required_source_ranges']]
        expanded['shards'] = [dict(shard, ranges=[swap(row, sets, seat, unpack=True) for row in shard['ranges']])
                              for shard in packet['shards']]
        seats[seat] = expanded
    expanded = {key: value for key, value in context.items()
                if key not in ('source_identities', 'source_paths', 'source_content_hashes')}
    return dict(expanded, schema_version=3, seats=seats)


def expand_manifest(manifest):
    return dict(manifest, source_context=expand_source_context(manifest.get('source_context')))


def manifest_contributors(stored, count=3):
    sizes = {}
    for key, value in stored.items():
        if key == 'source_context':
            for seat, packet in value['seats'].items():
                for field, part in packet.items():
                    sizes[f'source_context.seats.{seat}.{field}'] = len(encoded(part))
        else:
            sizes[key] = len(encoded(value))
    return sorted(sizes.items(), key=lambda item: (-item[1], item[0]))[:count]


def manifest_bytes(manifest):
    """The manifest as stored, refused when over the bound every seat reader enforces."""
    stored = dict(manifest, source_context=wire_source_context(manifest['source_context']))
    raw = encoded(stored)
    if len(raw) > MANIFEST_MAX_BYTES and manifest.get('partitioned_shares'):
        for version in (SOURCE_CONTEXT_WIRE_VERSION, SOURCE_CONTEXT_HASH_WIRE_VERSION,
                        SOURCE_CONTEXT_PATH_WIRE_VERSION, SOURCE_CONTEXT_RANGE_WIRE_VERSION,
                        SOURCE_CONTEXT_CONTENT_WIRE_VERSION):
            if version != SOURCE_CONTEXT_WIRE_VERSION:
                stored['source_context'] = wire_source_context(manifest['source_context'], version=version)
            raw = (json.dumps(stored, sort_keys=True, ensure_ascii=True, separators=(',', ':')) + '\n').encode()
            if len(raw) <= MANIFEST_MAX_BYTES:
                break
    if len(raw) > MANIFEST_MAX_BYTES:
        largest = ', '.join(f'{name} ({size} bytes)' for name, size in manifest_contributors(stored))
        raise ValueError(f'evidence manifest is {len(raw)} bytes, over the {MANIFEST_MAX_BYTES} '
                         f'byte bound; largest: {largest}; review a narrower scope')
    return raw


def _source_context_reconstruction_key(repo, session, manifest, manifest_sha256,
                                       canonical_changes, canonical_delta) -> tuple[str, ...]:
    session = Path(session).resolve()
    manifest_path = (session / f"r{manifest['label']}-evidence.manifest.json").resolve()
    changes_sha256 = digest(encoded(canonical_changes)) if canonical_changes is not None else 'none'
    delta_sha256 = digest(encoded(canonical_delta)) if canonical_delta is not None else 'none'
    predecessor_sha256 = (digest(encoded(manifest.get('predecessor')))
                          if manifest.get('predecessor') is not None else 'none')
    return (str(session), str(manifest_path), manifest_sha256, str(Path(repo.root).resolve()),
            manifest['base_tree'], manifest['snapshot_tree'], manifest['phase'],
            'enabled' if manifest['source_context']['enabled'] else 'disabled',
            str(read_line_limit('agy')), changes_sha256, delta_sha256, predecessor_sha256)


def patch_display_lines(raw):
    return raw.count(b'\n') + (1 if raw and not raw.endswith(b'\n') else 0)


def predicted_source_visible_bytes(raw):
    return len(raw) + patch_display_lines(raw) * SOURCE_SEGMENT_PREFIX_RESERVE


def split_lf_lines(raw):
    parts = raw.split(b'\n')
    return [part + b'\n' for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def split_lf_text(text):
    parts = text.split('\n')
    return parts[:-1] + ([parts[-1]] if parts[-1] else [])


def partition_patch_chunks(raw, *, raw_limit=PATCH_CHUNK_RAW_LIMIT,
                           visible_limit=PATCH_CHUNK_VISIBLE_LIMIT):
    """Split valid UTF-8 patch bytes into gapless, model-output-safe chunks."""
    if not raw:
        return []
    raw.decode('utf-8')
    if b'\0' in raw:
        raise ValueError('patch chunk input contains NUL')
    chunks = []
    start = 0
    size = len(raw)
    while start < size:
        hard_end = min(size, start + raw_limit)
        while hard_end > start and hard_end < size and raw[hard_end] & 0xC0 == 0x80:
            hard_end -= 1
        if hard_end == start:
            raise ValueError('UTF-8 scalar exceeds patch chunk limit')
        maximum = start
        last_newline = None
        cursor = start
        lines = 0
        in_line = False
        while cursor < hard_end:
            lead = raw[cursor]
            width = (1 if lead < 0x80 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4)
            next_cursor = cursor + width
            if next_cursor > hard_end:
                break
            if lead == 0x0A:
                if not in_line:
                    lines += 1
                in_line = False
            elif not in_line:
                lines += 1
                in_line = True
            visible = next_cursor - start + lines * PATCH_CHUNK_PREFIX_RESERVE
            if lines > PATCH_CHUNK_LINE_LIMIT or visible > visible_limit:
                break
            maximum = next_cursor
            if lead == 0x0A:
                last_newline = next_cursor
            cursor = next_cursor
        if maximum == start:
            raise ValueError('patch chunk constraints cannot fit one UTF-8 scalar')
        end = last_newline if last_newline is not None else maximum
        content = raw[start:end]
        display_lines = patch_display_lines(content)
        chunks.append({
            'index': len(chunks) + 1,
            'byte_start': start,
            'byte_end': end,
            'bytes': len(content),
            'display_lines': display_lines,
            'predicted_visible_bytes': len(content) + display_lines * PATCH_CHUNK_PREFIX_RESERVE,
            'starts_mid_line': start > 0 and raw[start - 1:start] != b'\n',
            'ends_mid_line': end < size and raw[end - 1:end] != b'\n',
            'sha256': digest(content),
            'content': content,
        })
        start = end
    return chunks


def patch_chunk_mode(raw, chunks, setting, *, visible_limit=PATCH_CHUNK_VISIBLE_LIMIT):
    if isinstance(setting, bool):
        setting = 'auto' if setting else '0'
    if setting not in ('auto', '0', '1'):
        raise ValueError('invalid patch chunk setting')
    if setting == '0' or not raw or b'\0' in raw:
        return 'windows'
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        return 'windows'
    if setting == '1':
        return 'chunks' if chunks else 'windows'
    lines = split_lf_lines(raw)
    windows = max(1, (len(lines) + 239) // 240)
    for start in range(0, len(lines), 240):
        window = lines[start:start + 240]
        predicted_visible = sum(map(len, window)) + len(window) * PATCH_CHUNK_PREFIX_RESERVE
        if predicted_visible > visible_limit:
            return 'chunks' if chunks else 'windows'
    return 'chunks' if chunks and len(chunks) * 10 <= windows * 9 else 'windows'


def partition_source_segments(lines, line_start, line_end, *,
                              visible_limit=SOURCE_SEGMENT_VISIBLE_LIMIT,
                              single_line_limit=SOURCE_SEGMENT_SINGLE_LINE_VISIBLE_LIMIT):
    """Partition one immutable source range into bounded, gapless line segments."""
    segments = []
    cursor = line_start
    while cursor <= line_end:
        segment_start = cursor
        raw = b''
        while cursor <= line_end and cursor - segment_start < SOURCE_SEGMENT_LINE_LIMIT:
            candidate = raw + lines[cursor - 1]
            line_count = cursor - segment_start + 1
            predicted = len(candidate) + line_count * SOURCE_SEGMENT_PREFIX_RESERVE
            if predicted > visible_limit:
                if not raw and predicted <= single_line_limit:
                    raw = candidate
                    cursor += 1
                break
            raw = candidate
            cursor += 1
        if cursor == segment_start:
            raise ValueError('required source line exceeds visible segment limit')
        segments.append({
            'index': len(segments) + 1,
            'line_start': segment_start,
            'line_end': cursor - 1,
            'raw_bytes': len(raw),
            'predicted_visible_bytes': len(raw) + (cursor - segment_start) * SOURCE_SEGMENT_PREFIX_RESERVE,
            'content_sha256': digest(raw),
        })
    return segments


def source_segment_requires_standalone_turn(segment):
    return (segment['line_start'] == segment['line_end']
            and segment['predicted_visible_bytes'] > SOURCE_SEGMENT_VISIBLE_LIMIT)


def source_segment_turn_count(required_source_ranges, batch_limit, byte_limit=None):
    segments = [segment for required in required_source_ranges
                for segment in required['segments']]
    turns = 0
    batch_count = 0
    batch_bytes = 0
    for segment in segments:
        if source_segment_requires_standalone_turn(segment):
            turns += int(batch_count > 0) + 1
            batch_count = 0
            batch_bytes = 0
            continue
        segment_bytes = segment['predicted_visible_bytes']
        if batch_count and (batch_count >= batch_limit
                            or (byte_limit is not None
                                and batch_bytes + segment_bytes > byte_limit)):
            turns += 1
            batch_count = 0
            batch_bytes = 0
        batch_count += 1
        batch_bytes += segment_bytes
    return turns + int(batch_count > 0)


PATCH_HUNK_HEADER = re.compile(rb'@@ -[0-9]+(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@')


def patch_new_side_index(raw):
    """Map each `diff --git` header line of a patch to {new-side line: (patch line, bytes)}.

    A block this parser cannot read exactly, or a header that repeats, maps to None."""
    lines = split_lf_lines(raw)
    blocks = {}
    index = 0
    while index < len(lines):
        header = lines[index]
        index += 1
        if not header.startswith(b'diff --git '):
            continue
        mapped = {}
        in_hunks = False
        while index < len(lines) and not lines[index].startswith(b'diff --git '):
            match = PATCH_HUNK_HEADER.match(lines[index])
            if match is None:
                if in_hunks:
                    mapped = None
                index += 1
                continue
            in_hunks = True
            index += 1
            old_left = int(match.group(1) or b'1')
            new_left = int(match.group(3) or b'1')
            position = int(match.group(2))
            last_new = None
            while mapped is not None and index < len(lines) and (
                    old_left or new_left or lines[index].startswith(b'\\')):
                line = lines[index]
                kind = line[:1]
                if not line.endswith(b'\n') or kind not in (b' ', b'-', b'+', b'\\'):
                    mapped = None
                    break
                index += 1
                if kind == b'\\':
                    if last_new is not None:
                        patch_line, content = mapped[last_new]
                        mapped[last_new] = (patch_line, content[:-1])
                    last_new = None
                    continue
                if kind in (b' ', b'-'):
                    old_left -= 1
                if kind in (b' ', b'+'):
                    new_left -= 1
                    mapped[position] = (index, line[1:])
                    last_new = position
                    position += 1
                else:
                    last_new = None
                if old_left < 0 or new_left < 0:
                    mapped = None
            if old_left or new_left:
                mapped = None
            if mapped is None:
                break
        blocks[header] = None if header in blocks else mapped
    return blocks


def patch_proof_span(index, row, source_lines):
    """The first and last assigned-patch lines whose new side is exactly `row`'s snapshot lines."""
    header = (b'diff --git ' + diff_quote('a/' + row['path']) + b' '
              + diff_quote('b/' + row['path']) + b'\n')
    mapped = index.get(header)
    if not mapped:
        return None
    covered = [mapped.get(line) for line in range(row['line_start'], row['line_end'] + 1)]
    if not covered or None in covered or b''.join(content for _, content in covered) != b''.join(
            source_lines[row['line_start'] - 1:row['line_end']]):
        return None
    return covered[0][0], covered[-1][0]


def patch_proof(index, row, source_lines):
    span = patch_proof_span(index, row, source_lines)
    if span is None or not row.get('segments'):
        return None
    first = row['segments'][0]
    return {'patch_line_start': span[0], 'patch_line_end': span[1],
            'target': {key: first[key] for key in ('line_start', 'line_end', 'content_sha256')}}


def patch_sets_for(scopes, patch_bodies, prefix, setting):
    sets = {}
    artifacts = {}
    identities = {}
    for seat, assignment in scopes.items():
        raw = patch_bodies[seat]
        identity = assignment['patch_sha256']
        raw_limit, visible_limit = patch_chunk_limits(assignment.get('adapter'))
        key = (identity, raw_limit, visible_limit)
        if key not in identities:
            try:
                chunks = (partition_patch_chunks(raw, raw_limit=raw_limit, visible_limit=visible_limit)
                          if setting != '0' and setting is not False else [])
            except (UnicodeDecodeError, ValueError):
                chunks = []
            mode = patch_chunk_mode(raw, chunks, setting, visible_limit=visible_limit)
            set_id = f'p{len(identities) + 1:02d}'
            rows = []
            if mode == 'chunks':
                for chunk in chunks:
                    name = f"{prefix}-patch-{set_id}-{chunk['index']:03d}.txt"
                    content = chunk.pop('content')
                    rows.append({'artifact': name, **chunk})
                    artifacts[name] = content
            sets[set_id] = {
                'patch_sha256': identity,
                'patch_bytes': len(raw),
                'patch_lines': len(split_lf_lines(raw)),
                'read_mode': mode,
                'chunks': rows,
            }
            identities[key] = set_id
        set_id = identities[key]
        patch_set = sets[set_id]
        if (patch_set['patch_bytes'] != len(raw) or patch_set['patch_lines'] != len(split_lf_lines(raw))
                or patch_set['patch_sha256'] != digest(raw)):
            raise ValueError('assigned patch hash collision')
        assignment['patch_set'] = set_id
        assignment['patch_read_mode'] = patch_set['read_mode']
    return sets, artifacts


def digest_git_blob(data, oid_length):
    content = ('blob ' + str(len(data))).encode() + b'\0' + data
    return (hashlib.sha256(content) if oid_length == 64 else hashlib.sha1(content)).hexdigest()


def decode_json(raw):
    return json.loads(raw.decode('utf-8'), parse_constant=lambda s: (_ for _ in ()).throw(ValueError(s)))


def read_json(path):
    return decode_json(Path(path).read_bytes())


def publish(path, data):
    fd, name = tempfile.mkstemp(prefix='.evidence-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def scope(session):
    values = {}
    for line in (session / 'scope.env').read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        key, sep, value = line.partition('=')
        if not sep or not re.fullmatch(r'REV_[A-Z_]+', key) or key in values:
            raise ValueError('invalid scope metadata')
        parts = shlex.split(value)
        if len(parts) != 1:
            raise ValueError('invalid scope value')
        values[key] = parts[0]
    if not all(values.get(k) for k in ('REV_ROOT', 'REV_BASE', 'REV_SCOPE')):
        raise ValueError('scope requires root, base and scope')
    return values


def validate_pinned_pr_checkout(values, progress=None):
    pr_number = values.get('REV_PR_NUMBER')
    pr_repo = values.get('REV_PR_REPO')
    pinned_head = values.get('REV_PR_HEAD')
    pinned_base = values.get('REV_PR_BASE_HEAD')
    pinned_base_ref = values.get('REV_PR_BASE_REF')
    if not any((pr_number, pr_repo, pinned_head, pinned_base, pinned_base_ref)):
        return
    if (not pr_number or not re.fullmatch(r'[1-9][0-9]*', pr_number)
            or not pr_repo or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', pr_repo)
            or not pinned_head or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', pinned_head)
            or not pinned_base or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', pinned_base)
            or not pinned_base_ref):
        raise ValueError('invalid pinned PR identity')
    if progress is not None and (not isinstance(progress, dict)
            or any(not isinstance(progress.get(key), str)
                   or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', progress[key])
                   for key in ('head', 'live_head'))):
        raise ValueError('invalid explicit PR progression identity')
    root = str(Path(values['REV_ROOT']).resolve())
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'

    def git(*args):
        result = subprocess.run(['git', '-C', root, *args], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    current_head = git('rev-parse', '--verify', 'HEAD')
    if current_head != (progress['head'] if progress else pinned_head):
        raise ValueError(f'checked out HEAD does not match pinned PR #{pr_number} head')
    current_branch = git('symbolic-ref', '--quiet', '--short', 'HEAD')
    if current_branch != values.get('REV_BRANCH'):
        raise ValueError(f'checked out branch does not match pinned PR #{pr_number}')
    status = git('status', '--porcelain')
    if status is None:
        raise ValueError(f'cannot verify pinned PR #{pr_number} checkout status')
    if status and progress is None:
        raise ValueError(f'pinned PR #{pr_number} checkout has uncommitted changes')
    base_branch = values.get('REV_BASE_BRANCH')
    if not base_branch:
        raise ValueError('pinned PR identity has no base branch')
    if pinned_base_ref not in ('refs/remotes/origin/' + base_branch,
                               'refs/heads/' + base_branch):
        raise ValueError('pinned PR identity has an invalid local base ref')
    current_base = git('rev-parse', '--verify', '--end-of-options', pinned_base_ref + '^{commit}')
    if current_base != pinned_base:
        raise ValueError(f'local base for pinned PR #{pr_number} no longer matches its recorded base head')
    gh_env = dict(env)
    gh_env.pop('GH_REPO', None)
    gh_env['GH_HOST'] = 'github.com'
    gh_env['GH_PROMPT_DISABLED'] = '1'
    try:
        result = subprocess.run(
            ['gh', 'pr', 'view', pr_number, '--repo', pr_repo, '--json',
             'number,url,state,headRefName,headRefOid,baseRefName,baseRefOid'],
            env=gh_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f'cannot revalidate pinned PR #{pr_number}: {error}') from error
    if result.returncode != 0:
        detail = result.stderr.strip() or 'gh exited with status ' + str(result.returncode)
        raise ValueError(f'cannot revalidate pinned PR #{pr_number}: {detail}')
    try:
        live = json.loads(result.stdout)
        live_number = live['number']
        live_url = live['url']
        match = re.fullmatch(
            r'https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?',
            live_url, re.IGNORECASE)
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError(f'cannot revalidate pinned PR #{pr_number}: invalid GitHub metadata') from error
    live_repo = match.group(1) + '/' + match.group(2) if match is not None else None
    live_heads = {progress['live_head']} if progress else {pinned_head}
    if progress and progress.get('published_head') == progress['head']:
        live_heads.add(progress['head'])
    if (isinstance(live_number, bool) or not isinstance(live_number, int)
            or match is None or int(match.group(3)) != live_number
            or live_number != int(pr_number)
            or live_repo.lower() != pr_repo.lower()
            or live.get('state') != 'OPEN'
            or live.get('headRefName') != values.get('REV_BRANCH')
            or live.get('headRefOid') not in live_heads
            or live.get('baseRefName') != base_branch
            or live.get('baseRefOid') != pinned_base):
        raise ValueError(f'live PR #{pr_number} identity no longer matches preflight scope')


def pr_progress_prior(session, binding, seen=None, offline=False):
    match = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9._-]*):([0-9a-f]{64})', binding or '')
    if match is None:
        raise ValueError('PR progression requires an exact prior label and manifest SHA-256')
    path = session / f'r{match.group(1)}-evidence.manifest.json'
    if digest(attempt_module().private_bytes(path)) != match.group(2):
        raise ValueError('PR progression prior manifest hash mismatch')
    manifest, actual = validated_manifest(path, fresh=False, seen=seen, offline=offline)
    if actual != match.group(2) or digest(attempt_module().private_bytes(path)) != actual:
        raise ValueError('PR progression prior manifest changed during validation')
    return manifest


def pr_progress_head(session, manifest):
    binding = manifest.get('pr_progress')
    if binding is None:
        return scope(session)['REV_PR_HEAD']
    return json.loads(attempt_module().private_bytes(session / binding['artifact']))['head']


def pr_index_tree(repo):
    rows = repo.git('ls-files', '--stage', '-z')
    for row in rows.split(b'\0'):
        if row and row.split(b'\t', 1)[0].split()[-1] != b'0':
            raise ValueError('PR progression refuses an unmerged index')
    descriptor, name = tempfile.mkstemp(prefix='.pr-progress-index-', dir=repo.session)
    os.close(descriptor)
    os.unlink(name)
    environment = dict(repo.env, GIT_INDEX_FILE=name)
    try:
        repo.git('read-tree', '--empty', env=environment)
        repo.git('update-index', '-z', '--index-info', data=rows, env=environment)
        return repo.git('write-tree', env=environment).decode().strip()
    finally:
        for path in (name, name + '.lock'):
            if os.path.lexists(path):
                os.unlink(path)


def pr_progress_changes(repo, prior, head, index, snapshot):
    old_head = pr_progress_head(repo.session, prior)
    paths = set()
    for commit in repo.git('rev-list', old_head + '..' + head).decode().splitlines():
        paths.update(os.fsdecode(path) for path in repo.git(
            'diff-tree', '--root', '-m', '--no-commit-id', '--no-renames',
            '--name-only', '-r', '-z', commit).split(b'\0') if path)
    prior_binding = prior.get('pr_progress')
    prior_index = (json.loads(attempt_module().private_bytes(repo.session / prior_binding['artifact']))['index_tree']
                   if prior_binding else repo.tree(old_head))
    trees = [repo.entries(tree) for tree in (prior['snapshot_tree'], prior_index, repo.tree(head), index, snapshot)]
    for left, right in zip(trees, trees[1:]):
        paths.update(path for path in left.keys() | right.keys() if left.get(path) != right.get(path))
    return [{'path': path, **{name: list(entries[path]) if path in entries else None
                             for name, entries in zip(('prior', 'prior_index', 'head', 'index', 'snapshot'), trees)}}
            for path in sorted(paths)]


def pr_progress_ancestry(repo, prior, head, live_head):
    original = repo.scope.get('REV_PR_HEAD')
    if repo.selected != '.' or not original:
        raise ValueError('PR progression requires a pinned whole-branch PR scope')
    for older, newer in ((original, live_head), (live_head, head), (pr_progress_head(repo.session, prior), head)):
        repo.git('merge-base', '--is-ancestor', older, newer)


def pr_progress_idle(session):
    attempt_api = attempt_module()
    terminal = set()
    for marker in session.glob('r*.started'):
        stem = marker.name.removesuffix('.started')
        if not SAFE_NAME.fullmatch(stem) or '-' not in stem[1:]:
            raise ValueError('invalid PR progression launch marker')
        marker_raw = attempt_api.private_bytes(marker)
        try:
            exit_raw = attempt_api.private_bytes(session / (stem + '.exit'))
        except FileNotFoundError:
            raise ValueError('PR progression found an unresolved provider launch: ' + stem) from None
        try:
            exit_code = exit_raw.strip().decode('ascii')
        except UnicodeError:
            raise ValueError('invalid PR progression launch exit: ' + stem) from None
        if exit_code not in attempt_api.RECORDED_EXITS:
            raise ValueError('invalid PR progression launch exit: ' + stem)
        try:
            rows = marker_raw.decode('utf-8').splitlines()
        except UnicodeError:
            raise ValueError('invalid PR progression launch marker') from None
        if rows and rows[0] == 'agent':
            task_id = rows[1] if len(rows) == 2 else ''
            if (not task_id or len(task_id) > 512
                    or any(ord(character) < 32 or ord(character) == 127 for character in task_id)):
                raise ValueError('invalid PR progression Agent task marker')
            terminal.add(stem)
        elif (len(rows) != 3 or rows[0] != 'cli'
              or not re.fullmatch(r'[1-9][0-9]*', rows[1]) or not rows[2].strip()):
            raise ValueError('invalid PR progression launch marker')
    directory = session / 'attempts'
    if directory.is_symlink():
        raise ValueError('redirected PR progression attempt directory')
    for path in directory.glob('*.json'):
        attempt = json.loads(attempt_api.private_bytes(path))
        if any(not isinstance(attempt.get(key), str) or not SAFE_NAME.fullmatch(attempt[key])
               for key in ('panel', 'seat')):
            raise ValueError('invalid PR progression launch identity')
        stem = f"r{attempt['panel']}-{attempt['seat']}"
        prompt = session / (stem + '.prompt.md')
        prompt_hash = digest(attempt_api.private_bytes(prompt))
        identity = {key: attempt.get(key) for key in ('panel', 'seat', 'prompt_sha256')}
        expected = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest() + '.json'
        if identity['prompt_sha256'] != prompt_hash or path.name != expected:
            raise ValueError('PR progression attempt does not bind its canonical prompt identity')
        calls = attempt.get('calls')
        launches = attempt.get('launches', [])
        if (type(calls) is not int or calls < 0 or not isinstance(launches, list)
                or any(type(code) is not int or str(code) not in attempt_api.RECORDED_EXITS
                       for code in launches)
                or len(launches) > calls):
            raise ValueError('invalid PR progression launch lifecycle')
        completed = attempt.get('completed_calls')
        legacy_fields = {'panel', 'seat', 'prompt_sha256', 'calls', 'launches'}
        if 'lifecycle_version' in attempt and (type(attempt['lifecycle_version']) is not int
                                              or attempt['lifecycle_version'] != 2):
            raise ValueError('unknown provider launch lifecycle version')
        if attempt.get('lifecycle_version') == 2:
            if set(attempt) - legacy_fields != {'lifecycle_version', 'completed_calls', 'active_launch', 'last_launch'}:
                raise ValueError('invalid bound provider lifecycle fields')
            last = attempt.get('last_launch')
            if (type(completed) is not int or completed != calls or attempt.get('active_launch') is not None
                    or (calls and (not launches or not isinstance(last, str)
                                   or re.fullmatch(r'[0-9a-f]{32}', last) is None))):
                raise ValueError('PR progression refuses an unfinished provider launch')
        elif (set(attempt) != legacy_fields or completed is not None or calls != len(launches) or not calls):
            raise ValueError('ambiguous legacy provider lifecycle; PR progression refuses to infer completion')
        else:
            exit_path = session / (stem + '.exit')
            if (not exit_path.exists()
                    or attempt_api.private_bytes(exit_path).strip() != str(launches[-1]).encode()):
                raise ValueError('legacy managed launch has no matching terminal exit evidence')
        if calls:
            terminal.add(stem)
    for path in session.glob('r*-*.stream.ndjson'):
        if not attempt_api.safe_regular(path):
            raise ValueError('redirected provider stream lifecycle evidence')
        if path.name.removesuffix('.stream.ndjson') not in terminal:
            raise ValueError('provider stream has no unambiguous canonical terminal lifecycle')


def pr_progress_observation(session, binding, live_head, published_head=None, require_idle=True):
    if not isinstance(live_head, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', live_head):
        raise ValueError('PR progression requires an exact live PR head')
    prior = pr_progress_prior(session, binding)
    repo = Repository(session)
    head = repo.git('rev-parse', '--verify', 'HEAD').decode().strip()
    identity = {'head': head, 'live_head': live_head}
    validate_pinned_pr_checkout(repo.scope, dict(identity, published_head=published_head))
    pr_progress_ancestry(repo, prior, head, live_head)
    if require_idle:
        pr_progress_idle(session)
    snapshot, unsafe = repo.snapshot()
    if unsafe:
        raise ValueError('PR progression snapshot cannot be represented safely')
    index = pr_index_tree(repo)
    changes = pr_progress_changes(repo, prior, head, index, snapshot)
    return dict(identity, schema_version=1, scope_sha256=digest(attempt_module().private_bytes(session / 'scope.env')),
                prior=binding, snapshot_tree=snapshot, index_tree=index,
                paths=[row['path'] for row in changes], changes=changes)


def prepare_pr_progress(args, session):
    names = ('from', 'head', 'live_head', 'tree', 'path', 'reason')
    values = {name: getattr(args, 'pr_progress_' + name, None) for name in names}
    if not any(values.values()):
        return None
    if not all(values.values()):
        raise ValueError('prepare requires a complete explicit PR progression declaration')
    observation = pr_progress_observation(session, values['from'], values['live_head'])
    if (values['head'] != observation['head'] or values['tree'] != observation['snapshot_tree']
            or sorted(values['path']) != observation['paths']):
        raise ValueError('PR progression declared head, snapshot or exact paths do not match observation')
    if not isinstance(values['reason'], str) or not values['reason'].strip() or len(values['reason']) > 2048:
        raise ValueError('PR progression requires a bounded controller ownership reason')
    if values['from'].split(':', 1)[0] == args.label:
        raise ValueError('PR progression cannot replace its own prior generation')
    return dict(observation, label=args.label, phase=args.phase, reason=values['reason'])


def validate_pr_progress(session, manifest, seen, fresh, offline):
    binding = manifest.get('pr_progress')
    if (not isinstance(binding, dict) or set(binding) != {'artifact', 'sha256'}
            or binding['artifact'] != f"r{manifest['label']}-pr-progress.json"):
        raise ValueError('invalid PR progression artifact binding')
    raw = attempt_module().private_bytes(session / binding['artifact'])
    if digest(raw) != binding['sha256']:
        raise ValueError('PR progression artifact hash mismatch')
    record = json.loads(raw)
    fields = {'schema_version', 'scope_sha256', 'prior', 'head', 'live_head', 'snapshot_tree',
              'index_tree', 'paths', 'changes', 'label', 'phase', 'reason'}
    if (not isinstance(record, dict) or set(record) != fields or type(record['schema_version']) is not int or record['schema_version'] != 1
            or record['label'] != manifest['label'] or record['phase'] != manifest['phase']
            or record['snapshot_tree'] != manifest['snapshot_tree']
            or record['scope_sha256'] != manifest['inputs']['scope.env']
            or not isinstance(record['reason'], str) or not record['reason'].strip()
            or len(record['reason']) > 2048):
        raise ValueError('invalid PR progression generation binding')
    for field in ('head', 'live_head', 'snapshot_tree', 'index_tree'):
        if not isinstance(record[field], str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', record[field]):
            raise ValueError('invalid PR progression Git identity')
    if (not isinstance(record['paths'], list) or not record['paths']
            or any(not isinstance(path, str) or not within(path, '.') for path in record['paths'])
            or record['paths'] != sorted(set(record['paths']))):
        raise ValueError('invalid PR progression path declaration')
    if (not isinstance(record['changes'], list)
            or [row.get('path') if isinstance(row, dict) else None for row in record['changes']] != record['paths']):
        raise ValueError('invalid PR progression change metadata')
    for row in record['changes']:
        if set(row) != {'path', 'prior', 'prior_index', 'head', 'index', 'snapshot'}:
            raise ValueError('invalid PR progression path metadata')
        for name in ('prior', 'prior_index', 'head', 'index', 'snapshot'):
            entry = row[name]
            if entry is not None and (not isinstance(entry, list) or len(entry) != 2
                    or entry[0] not in ('100644', '100755', '120000', '160000')
                    or not isinstance(entry[1], str)
                    or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', entry[1])):
                raise ValueError('invalid PR progression mode/blob identity')
    prior = pr_progress_prior(session, record['prior'], seen, offline)
    if prior['inputs'] != manifest['inputs'] or prior['base_tree'] != manifest['base_tree']:
        raise ValueError('PR progression changes its frozen inputs or base')
    if not offline:
        repo = Repository(session)
        pr_progress_ancestry(repo, prior, record['head'], record['live_head'])
        changes = pr_progress_changes(repo, prior, record['head'], record['index_tree'], record['snapshot_tree'])
        if changes != record['changes'] or record['paths'] != [row['path'] for row in changes]:
            raise ValueError('PR progression historical path identities changed')
        if fresh:
            observed = pr_progress_observation(session, record['prior'], record['live_head'], record['head'], require_idle=False)
            if any(record[key] != value for key, value in observed.items()):
                raise ValueError('PR progression checkout or index changed after prepare')
    return record


def inspect_pr_progress(args):
    session = Path(args.session).resolve()
    with session_input_lock(session):
        validate_standard_inputs(session, require_all=True)
        print(json.dumps(pr_progress_observation(session, args.prior, args.live_head), sort_keys=True))


def publish_pr_generation(path, raw):
    descriptor, name = tempfile.mkstemp(prefix='.pr-generation-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(name, path)
        except FileExistsError:
            if attempt_module().private_bytes(path) != raw:
                raise ValueError('cannot overwrite an immutable PR progression generation')
    finally:
        os.unlink(name)


def git_quote(path):
    escaped = []
    for value in os.fsencode(path):
        if value in (34, 92):
            escaped.append('\\' + chr(value))
        elif 32 <= value < 127:
            escaped.append(chr(value))
        else:
            escaped.append('\\%03o' % value)
    return '"' + ''.join(escaped) + '"'


def literal_scope(value, root):
    if value in ('branch', 'uncommitted'):
        return '.'
    path = Path(value)
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError:
            raise ValueError('scope lies outside repository')
    if '..' in path.parts:
        raise ValueError('scope must be a literal repository path')
    return path.as_posix().rstrip('/') or '.'


def within(path, selected):
    return bool(path and not Path(path).is_absolute() and '..' not in Path(path).parts
                and (selected == '.' or path == selected or path.startswith(selected + '/')))


def source_range_path_allowed(row, scope):
    """A path scope bounds findings and assigned evidence, not a context read."""
    path = row.get('path') if isinstance(row, dict) else None
    if isinstance(row, dict) and row.get('origin') == 'tool':
        return within(path, '.')
    return within(path, scope)


STANDARD_INPUTS = ('scope.env', 'roster.json', 'files.txt', 'untracked.txt')


def input_hashes(session, contract_name=None):
    result = {}
    names = list(STANDARD_INPUTS)
    if contract_name is not None:
        names.append(contract_name)
    for name in names:
        path = session / name
        if path.exists() and not path.is_file():
            raise ValueError('input must be a regular file: ' + name)
        result[name] = digest(path.read_bytes()) if path.exists() else None
    return result


def provider_contract_input(session):
    values = scope(session)
    script = Path(__file__).with_name('rev-contract-check.py')
    result = subprocess.run([
        sys.executable, str(script), '--root', values['REV_ROOT'], '--session', str(session),
        '--base', values['REV_BASE'], '--roster', str(session / 'roster.json'), '--verify-only',
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        reason = result.stderr.strip()
        if reason.startswith('contract replay: '):
            reason = reason[len('contract replay: '):]
        raise ValueError(reason or 'provider contract verification failed')
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines or lines[-1] in (
            'contract replay: unrelated repository',
            'contract replay: no provider boundary changes'):
        return None
    path = Path(lines[-1]).resolve()
    try:
        path.relative_to(session)
    except ValueError as error:
        raise ValueError('provider contract receipt is outside the session') from error
    match = re.fullmatch(r'contract-pass-([0-9a-f]{64})\.json', path.name)
    metadata = path.lstat()
    if (not match or path.parent != session or path.is_symlink()
            or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1):
        raise ValueError('invalid provider contract receipt path')
    raw = path.read_bytes()
    receipt = read_json(path)
    if (not isinstance(receipt, dict) or receipt.get('schema_version') != 2
            or receipt.get('key') != match.group(1)):
        raise ValueError('invalid provider contract receipt identity')
    return path.name, digest(raw)


def contract_binding_from_inputs(session, inputs):
    extra = set(inputs) - set(STANDARD_INPUTS)
    if not extra:
        return None
    if len(extra) != 1:
        raise ValueError('invalid provider contract input binding')
    name = next(iter(extra))
    match = re.fullmatch(r'contract-pass-([0-9a-f]{64})\.json', name)
    value = inputs.get(name)
    path = session / name
    try:
        metadata = path.lstat()
    except OSError as error:
        raise ValueError('invalid provider contract input binding') from error
    if (not match or not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)
            or path.is_symlink() or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or digest(path.read_bytes()) != value):
        raise ValueError('invalid provider contract input binding')
    receipt = read_json(path)
    if (not isinstance(receipt, dict) or receipt.get('schema_version') != 2
            or receipt.get('key') != match.group(1)):
        raise ValueError('invalid provider contract input binding')
    return name, value


def blob_is_binary(blob):
    if blob is None or blob is OVERSIZED_BLOB:
        return False
    if b'\0' in blob:
        return True
    try:
        blob.decode('utf-8')
    except UnicodeDecodeError:
        return True
    return False


def git_binary_patch(patch):
    text = b'\n' + patch
    return b'\nGIT binary patch\n' in text or b'\nBinary files ' in text


def binary_file_pointer(header, path, before, after):
    """Replace a binary diff with the path, size, and sha256 of each side."""
    rows = [header.rstrip(b'\n'), b'Binary-File-Pointer', b'path ' + os.fsencode(path)]
    for label, blob in (('before', before), ('after', after)):
        if blob is None:
            rows.append(f'{label} absent'.encode())
        elif blob is OVERSIZED_BLOB:
            rows.append(f'{label} oversized'.encode())
        else:
            rows.append(f'{label} size {len(blob)}'.encode())
            rows.append(f'{label} sha256 {digest(blob)}'.encode())
    return b'\n'.join(rows) + b'\n'


def diff_quote(path):
    raw = os.fsencode(path)
    escapes = {7: '\\a', 8: '\\b', 9: '\\t', 10: '\\n', 11: '\\v', 12: '\\f', 13: '\\r', 34: '\\"', 92: '\\\\'}
    if all(32 <= n < 127 and n not in (34, 92) for n in raw):
        return raw
    return ('"' + ''.join(escapes.get(n, chr(n) if 32 <= n < 127 else '\\%03o' % n) for n in raw) + '"').encode()


def git_patch_blocks(patch):
    return (block for block in re.split(rb'(?m)(?=^diff --git )', patch) if block)


def split_patch(patch, paths):
    headers = {b'diff --git ' + diff_quote('a/' + p) + b' ' + diff_quote('b/' + p): p for p in paths}
    result = {}
    for block in git_patch_blocks(patch):
        header = block.split(b'\n', 1)[0]
        if header not in headers:
            raise ValueError('patch contains an unknown or out-of-scope path')
        name = headers[header]
        result[name] = result.get(name, b'') + block
    if set(result) != set(paths):
        raise ValueError('patch path inventory is incomplete')
    return result


def patch_matches(recorded, patches):
    """Replay older patch headers against full Git object IDs without changing their bytes."""
    offset = 0
    for _, patch in patches:
        if recorded.startswith(patch, offset):
            offset += len(patch)
            continue
        if patch.partition(b'\n')[2].startswith(b'Binary-File-Pointer\n'):
            return False
        for block in git_patch_blocks(patch):
            if recorded.startswith(block, offset):
                offset += len(block)
                continue
            full = PATCH_INDEX_HEADER.match(block)
            old = PATCH_INDEX_HEADER.match(recorded, offset)
            if (not full or not old or full[1] != old[1] or full[4] != old[4]
                    or not full[2].startswith(old[2]) or not full[3].startswith(old[3])):
                return False
            body = block[full.end():]
            if not recorded.startswith(body, old.end()):
                return False
            offset = old.end() + len(body)
    return offset == len(recorded)


def object_query(args):
    """`cat-file blob` or `ls-tree` of objects named by hash, optionally limited to paths."""
    if not args or args[0] not in ('cat-file', 'ls-tree'):
        return False
    operands = list(args[1:])
    if '--' in operands:
        operands = operands[:operands.index('--')]
    names = [word for word in operands if not word.startswith('-')]
    if args[0] == 'cat-file':
        return len(names) == 2 and names[0] == 'blob' and bool(OBJECT_ID.fullmatch(names[1]))
    return len(names) == 1 and bool(OBJECT_ID.fullmatch(names[0]))


def close_blob_reader(process):
    if process is None:
        return
    for stream in (process.stdin, process.stdout):
        with suppress(OSError):
            stream.close()
    if process.poll() is None:
        process.kill()
    process.wait()


class Repository:
    def __init__(self, session):
        self.session = session
        self.scope = scope(session)
        self.root = Path(self.scope['REV_ROOT']).resolve()
        self.selected = literal_scope(self.scope['REV_SCOPE'], self.root)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_OPTIONAL_LOCKS='0', GIT_LITERAL_PATHSPECS='1', LC_ALL='C')
        objects = self.git('rev-parse', '--git-path', 'objects').decode().strip()
        objects = (self.root / objects).resolve()
        self.objects = session / 'evidence-objects'
        if self.objects.is_symlink():
            raise ValueError('object storage must not be a symlink')
        self.objects.mkdir(mode=0o700, exist_ok=True)
        if self.objects.resolve().parent != session or self.objects.resolve() == objects or objects in self.objects.resolve().parents:
            raise ValueError('object storage must belong to the session')
        for directory, dirs, files in os.walk(self.objects, followlinks=False):
            for name in dirs + files:
                path = Path(directory) / name
                if path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
                    raise ValueError('redirected object storage entry: ' + name)
                if not (path.is_file() or path.is_dir()):
                    raise ValueError('unsupported object storage entry: ' + name)
        self.env.update(GIT_OBJECT_DIRECTORY=str(self.objects),
                        GIT_ALTERNATE_OBJECT_DIRECTORIES=git_quote(str(objects)))
        self.blob_cache = {}
        self.blob_reader = None

    def scoped(self, path):
        return within(path, self.selected)

    def git(self, *args, data=None, env=None):
        key = None
        if data is None and env is None and object_query(args):
            # A tree or blob named by hash answers the same until the object stores change.
            key = (str(self.root), self.env['GIT_OBJECT_DIRECTORY'],
                   self.env['GIT_ALTERNATE_OBJECT_DIRECTORIES'], args)
            if key in OBJECT_QUERIES:
                return OBJECT_QUERIES[key]
            if args[:2] == ('cat-file', 'blob'):
                body = self.batch_blob(args[2])
                if body is not None:
                    OBJECT_QUERIES[key] = body
                    return body
        result = subprocess.run(['git', '-C', str(self.root), *args], input=data,
                                env=env or self.env, capture_output=True)
        if result.returncode:
            raise ValueError('git ' + args[0] + ': ' + result.stderr.decode(errors='replace').strip())
        if key is not None:
            OBJECT_QUERIES[key] = result.stdout
        return result.stdout

    def tree(self, ref):
        return self.git('rev-parse', '--verify', '--end-of-options', ref + '^{tree}').decode().strip()

    def entries(self, tree):
        entries = {}
        for row in self.git('ls-tree', '-rz', tree).split(b'\0'):
            if row:
                meta, path = row.split(b'\t', 1)
                mode, kind, oid = meta.decode().split()
                entries[os.fsdecode(path)] = (mode, oid)
        return entries

    def snapshot(self, ref=None):
        head = self.tree('HEAD')
        anchor = self.tree(self.scope['REV_BASE']) if self.selected != '.' else head
        entries = self.entries(anchor)
        if ref:
            target = self.tree(ref)
            if self.selected == '.':
                return target, []
            current = self.entries(target)
            overlay = {p: e for p, e in current.items() if self.scoped(p)}
            paths = {p for p in entries.keys() | current.keys() if self.scoped(p)}
        else:
            current = {}
            for row in self.git('ls-files', '--stage', '-z').split(b'\0'):
                if not row:
                    continue
                metadata, name = row.split(b'\t', 1); mode, oid, stage = metadata.decode().split()
                if stage != '0':
                    raise ValueError('unmerged index cannot be represented safely')
                current[os.fsdecode(name)] = (mode, oid)
            sparse = {os.fsdecode(row[2:]) for row in self.git('ls-files', '-t', '-z').split(b'\0') if row.startswith(b'S ')}
            paths = set(entries) | set(current) | set(self.entries(head))
            paths.update(os.fsdecode(p) for p in self.git('ls-files', '-z', '--others', '--exclude-standard').split(b'\0') if p)
            paths = {p for p in paths if self.scoped(p)}
            overlay = {}; regular = []; modes = {}; symlinks = []
            for name in sorted(paths):
                path = self.root / name
                if path == self.session or self.session in path.parents:
                    if name in entries:
                        raise ValueError('session overlaps a tracked snapshot path')
                    continue
                ancestors = list(path.parents); ancestors = ancestors[:ancestors.index(self.root)]
                if any(p.is_symlink() or not p.is_dir() for p in reversed(ancestors)):
                    continue
                entry = current.get(name, entries.get(name))
                if entry and entry[0] == '160000':
                    if name not in current and not os.path.lexists(path):
                        continue
                    overlay[name] = ('160000', self.gitlink(name, entry[1]))
                    continue
                try:
                    mode = path.lstat().st_mode
                except (FileNotFoundError, NotADirectoryError):
                    if name in sparse and entry:
                        overlay[name] = entry
                    continue
                if stat.S_ISREG(mode):
                    regular.append(name); modes[name] = '100755' if mode & 0o111 else '100644'
                elif stat.S_ISLNK(mode):
                    body = os.fsencode(os.readlink(path))
                    oid = digest_git_blob(body, len(head))
                    overlay[name] = ('120000', oid)
                    if entries.get(name) != overlay[name]:
                        symlinks.append((name, body, oid))
                elif stat.S_ISDIR(mode):
                    continue
                else:
                    raise ValueError('unsupported special snapshot path: ' + name)
            hashes = self.hash_paths(regular)
            overlay.update({name: (modes[name], hashes[name]) for name in regular})
            differing = [name for name in regular if entries.get(name) != overlay[name]]
            if self.hash_paths(differing, write=True) != {name: hashes[name] for name in differing}:
                raise ValueError('worktree changed during snapshot')
            for name, body, oid in symlinks:
                if self.git('hash-object', '-w', '--no-filters', '--stdin', data=body).decode().strip() != oid:
                    raise ValueError('symlink changed during snapshot')
        fd, index = tempfile.mkstemp(prefix='.evidence-index-', dir=self.session)
        os.close(fd); os.unlink(index)
        env = dict(self.env, GIT_INDEX_FILE=index)
        try:
            self.git('read-tree', anchor, env=env)
            updates = []
            for name in sorted(paths):
                if entries.get(name) != overlay.get(name):
                    updates.append(b'0 ' + b'0' * len(head) + b'\t' + os.fsencode(name) + b'\0')
            for name in sorted(overlay):
                if entries.get(name) != overlay[name]:
                    mode, oid = overlay[name]
                    updates.append((mode + ' ' + oid + '\t').encode() + os.fsencode(name) + b'\0')
            if updates:
                self.git('update-index', '-z', '--index-info', data=b''.join(updates), env=env)
            return self.git('write-tree', env=env).decode().strip(), []
        finally:
            for path in (index, index + '.lock'):
                if os.path.exists(path):
                    os.unlink(path)

    def gitlink(self, name, fallback):
        root = self.root / name
        if not os.path.lexists(root):
            return fallback
        if not root.is_dir() or root.is_symlink():
            raise ValueError('unsupported gitlink worktree: ' + name)
        if not (root / '.git').exists():
            if any(root.iterdir()):
                raise ValueError('uninitialized gitlink has local contents: ' + name)
            return fallback
        env = {k: v for k, v in self.env.items() if k not in ('GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES')}
        def read(*args, data=None):
            result = subprocess.run(['git', '-C', str(root), *args], env=env, input=data, capture_output=True)
            if result.returncode:
                raise ValueError('cannot inspect gitlink: ' + name)
            return result.stdout
        commit = read('rev-parse', 'HEAD').decode().strip()
        tree = {}
        for row in read('ls-tree', '-rz', 'HEAD').split(b'\0'):
            if row:
                meta, path = row.split(b'\t', 1); mode, _, oid = meta.decode().split()
                tree[os.fsdecode(path)] = (mode, oid)
        indexed = {}
        for row in read('ls-files', '--stage', '-z').split(b'\0'):
            if row:
                meta, path = row.split(b'\t', 1); mode, oid, stage = meta.decode().split()
                if stage != '0':
                    raise ValueError('dirty gitlink: ' + name)
                indexed[os.fsdecode(path)] = (mode, oid)
        if indexed != tree or read('ls-files', '--others', '--exclude-standard', '-z'):
            raise ValueError('dirty gitlink: ' + name)
        regular = []
        for path, (mode, oid) in tree.items():
            item = root / path
            if any(p.is_symlink() for p in item.parents if p != root and root in p.parents):
                raise ValueError('dirty gitlink: ' + name)
            if mode == '120000' and item.is_symlink():
                if digest_git_blob(os.fsencode(os.readlink(item)), len(commit)) != oid:
                    raise ValueError('dirty gitlink: ' + name)
            elif mode in ('100644', '100755') and item.is_file() and not item.is_symlink():
                actual_mode = '100755' if item.stat().st_mode & 0o111 else '100644'
                if mode != actual_mode:
                    raise ValueError('dirty gitlink: ' + name)
                regular.append(path)
            else:
                raise ValueError('unsupported or dirty nested gitlink: ' + name)
        if regular:
            hashes = read('hash-object', '--no-filters', '--stdin-paths', data=('\n'.join(git_quote(str(root / p)) for p in regular) + '\n').encode()).decode().splitlines()
            if len(hashes) != len(regular) or any(tree[p][1] != oid for p, oid in zip(regular, hashes)):
                raise ValueError('dirty gitlink: ' + name)
        return commit

    def hash_paths(self, paths, write=False):
        if not paths:
            return {}
        args = ['hash-object', '--no-filters', '--stdin-paths']
        if write:
            args.append('-w')
        data = ('\n'.join(git_quote(str(self.root / path)) for path in paths) + '\n').encode()
        hashes = self.git(*args, data=data).decode().splitlines()
        if len(hashes) != len(paths):
            raise ValueError('incomplete worktree hash batch')
        return dict(zip(paths, hashes))

    def blob(self, entry):
        if not entry or entry[0] == '160000':
            return b''
        if entry[1] not in self.blob_cache:
            body = self.batch_blob(entry[1])
            self.blob_cache[entry[1]] = (
                self.git('cat-file', 'blob', entry[1]) if body is None else body)
        return self.blob_cache[entry[1]]

    def batch_blob(self, oid):
        """A blob through one long-lived `git cat-file --batch`, or None for anything else, which
        the one-shot `git cat-file blob` then answers or refuses exactly as before."""
        if not isinstance(oid, str) or not OBJECT_ID.fullmatch(oid):
            return None
        process = self.blob_reader
        try:
            if process is None:
                process = self.blob_reader = subprocess.Popen(
                    ['git', '-C', str(self.root), 'cat-file', '--batch'], env=self.env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                weakref.finalize(self, close_blob_reader, process)
            process.stdin.write(oid.encode() + b'\n')
            process.stdin.flush()
            fields = process.stdout.readline().split()
            if fields == [oid.encode(), b'missing']:
                return None
            if len(fields) != 3 or fields[0] != oid.encode() or not fields[2].isdigit():
                raise ValueError('invalid batch blob response')
            body = process.stdout.read(int(fields[2]))
            if len(body) != int(fields[2]) or process.stdout.read(1) != b'\n':
                raise ValueError('incomplete batch blob')
        except (OSError, ValueError):
            self.blob_reader = None
            close_blob_reader(process)
            return None
        return body if fields[1] == b'blob' else None

    def preload(self, entries, max_bytes=2_000_000):
        for path, body in self.iter_blobs(entries, max_bytes=max_bytes):
            self.blob_cache[entries[path][1]] = body

    def iter_blobs(self, entries, max_bytes=2_000_000):
        process = subprocess.Popen(['git', '-C', str(self.root), 'cat-file', '--batch'],
                                   env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for path, (mode, oid) in sorted(entries.items()):
                if mode == '160000':
                    continue
                process.stdin.write((oid + '\n').encode()); process.stdin.flush()
                fields = process.stdout.readline().split()
                if len(fields) != 3 or fields[0].decode() != oid or fields[1] != b'blob':
                    raise ValueError('invalid batch blob response')
                size = int(fields[2]); remaining = size; chunks = []
                while remaining:
                    chunk = process.stdout.read(min(remaining, 65536))
                    if not chunk:
                        raise ValueError('incomplete batch blob')
                    if max_bytes is None or size <= max_bytes:
                        chunks.append(chunk)
                    remaining -= len(chunk)
                if process.stdout.read(1) != b'\n':
                    raise ValueError('invalid batch blob terminator')
                yield path, b''.join(chunks) if max_bytes is None or size <= max_bytes else OVERSIZED_BLOB
            process.stdin.close()
            if process.wait() != 0:
                raise ValueError('batch blob reader failed')
        finally:
            if process.poll() is None:
                process.terminate(); process.wait()
            process.stdout.close(); process.stderr.close()
            if not process.stdin.closed:
                process.stdin.close()

    def materialize_regular(self, tree, destination, paths=None):
        entries = self.entries(tree)
        if paths is not None:
            selected = set(paths)
            if not selected <= set(entries):
                raise ValueError('materialized path is absent from tree')
            entries = {path: entry for path, entry in entries.items() if path in selected}
        process = subprocess.Popen(['git', '-C', str(self.root), 'cat-file', '--batch'],
                                   env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        try:
            for path, (mode, oid) in sorted(entries.items()):
                if mode not in ('100644', '100755'):
                    continue
                parts = Path(path).parts
                if not parts or path.startswith('/') or '..' in parts:
                    raise ValueError('unsafe snapshot path')
                process.stdin.write((oid + '\n').encode())
                process.stdin.flush()
                fields = process.stdout.readline().split()
                if len(fields) != 3 or fields[0].decode() != oid or fields[1] != b'blob':
                    raise ValueError('invalid materialized blob response')
                size = int(fields[2])
                target = destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    raise ValueError('snapshot paths collide while materializing')
                with target.open('wb') as stream:
                    remaining = size
                    while remaining:
                        chunk = process.stdout.read(min(remaining, 65536))
                        if not chunk:
                            raise ValueError('incomplete materialized blob')
                        stream.write(chunk)
                        remaining -= len(chunk)
                if process.stdout.read(1) != b'\n':
                    raise ValueError('invalid materialized blob terminator')
            process.stdin.close()
            if process.wait() != 0:
                raise ValueError('snapshot materialization failed')
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()
            process.stdout.close()
            process.stderr.close()
            if not process.stdin.closed:
                process.stdin.close()

    def changes(self, old, new):
        before, after = self.entries(old), self.entries(new)
        patches = []; hunks = []; categories = {}; unsafe = []
        changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p) and self.scoped(p))
        self.preload({str(i): entry for i, entry in enumerate({e for p in changed for e in (before.get(p), after.get(p)) if e})})
        whole = self.git('-c', 'core.quotePath=true', *DIFF, old, new, '--', self.selected) if changed else b''
        by_path = split_patch(whole, changed)
        for path in changed:
            left, right = before.get(path), after.get(path)
            if left == right:
                continue
            patch = by_path[path]
            left_blob = self.blob(left) if left else None
            right_blob = self.blob(right) if right else None
            if (blob_is_binary(left_blob) or blob_is_binary(right_blob)
                    or git_binary_patch(patch)):
                patch = binary_file_pointer(
                    patch.split(b'\n', 1)[0], path, left_blob, right_blob)
            body = self.blob(right or left)
            mode = (right or left)[0]
            sides = [classify(path, self.blob(entry), entry[0]) for entry in (left, right) if entry]
            category = sides[0] if len(set(sides)) == 1 else 'semantic'
            categories[path] = category
            kind = 'add' if left is None else 'delete' if right is None else 'modify'
            text = patch.decode('utf-8', errors='replace')
            matches = list(re.finditer(r'^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@[^\n]*\n', text, re.M))
            unsupported = (any(entry and (entry[0] not in ('100644', '100755')
                                         or self.blob(entry) is OVERSIZED_BLOB
                                         or b'\0' in self.blob(entry)) for entry in (left, right))
                           or body is OVERSIZED_BLOB or (left and right and left[0] != right[0])
                           or '\ufffd' in text)
            safe_empty = kind in ('add', 'delete') and body == b'' and not matches and not unsupported
            opaque = unsupported or not matches
            if opaque:
                categories[path] = 'semantic'
                atom = {'kind': kind, 'path': path, 'before': left, 'after': right}
                hunks.append({'path': path, 'kind': 'opaque', 'sha256': digest(encoded(atom))})
                if not safe_empty:
                    unsafe.append(path)
            else:
                line_count = len(split_lf_lines(right_blob)) if right_blob is not None else 0
                for i, match in enumerate(matches):
                    hbody = text[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(text)]
                    atom = {'kind': kind, 'path': path, 'body': hbody}
                    old_position = int(re.search(r'-(\d+)', match.group()).group(1))
                    new_position = int(re.search(r'\+(\d+)', match.group()).group(1))
                    changed_lines = []; base_changed_lines = []
                    replacement_groups = []; group_base = []; group_added = []
                    for line in hbody.split('\n'):
                        if line.startswith(' ') and (group_base or group_added):
                            if group_base:
                                replacement_groups.append({'base_lines': group_base,
                                                           'added_lines': group_added})
                            group_base = []; group_added = []
                        if line.startswith(('+', '-')):
                            # A tail deletion leaves new_position one past the last line; anchor it on
                            # the last surviving line, as a mid-file deletion anchors on the next one.
                            # An emptied file keeps its line 0, which proof windows skip.
                            changed_lines.append(
                                old_position if kind == 'delete' else min(new_position, line_count))
                        if line.startswith('-'):
                            base_changed_lines.append(old_position)
                            group_base.append(old_position)
                        if line.startswith('+'):
                            group_added.append(new_position)
                        if line.startswith((' ', '-')):
                            old_position += 1
                        if line.startswith((' ', '+')):
                            new_position += 1
                    if group_base:
                        replacement_groups.append({'base_lines': group_base,
                                                   'added_lines': group_added})
                    hunks.append({'path': path, 'kind': kind, 'sha256': digest(encoded(atom)),
                                  'header': match.group().strip(),
                                  'changed_lines': sorted(set(changed_lines)),
                                  'base_changed_lines': sorted(set(base_changed_lines)),
                                  'replacement_groups': replacement_groups})
            patches.append((path, patch))
        return patches, hunks, categories, unsafe


def classify(path, body, mode):
    parts = Path(path).parts; name = parts[-1]; lower = path.lower()
    if mode not in ('100644', '100755') or body is OVERSIZED_BLOB or b'\0' in body:
        return 'semantic'
    try:
        text = body.decode('utf-8')
    except UnicodeDecodeError:
        return 'semantic'
    if any(p.lower() in ('fixtures', 'fixture', 'golden', 'goldens', 'vendor', 'vendored', 'patches') for p in parts):
        return 'semantic'
    if name in ('Cargo.lock', 'package-lock.json', 'npm-shrinkwrap.json', 'pnpm-lock.yaml', 'yarn.lock', 'go.sum', 'Package.resolved', '.terraform.lock.hcl'):
        return 'lockfile'
    if any(p.lower() in ('__snapshots__', 'snapshots') for p in parts[:-1]) or name.endswith('.snap'):
        return 'snapshot'
    locale_roots = {'locale', 'locales', '_locales', 'i18n', 'l10n', 'translations'}
    if any(p.lower() in locale_roots for p in parts[:-1]):
        locale_tag = re.compile(r'[a-z]{2}(?:[-_][A-Za-z0-9]+)*\Z')
        direct_locale = any(i + 1 < len(parts) and locale_tag.fullmatch(parts[i + 1])
                            for i, part in enumerate(parts[:-1]) if part.lower() in locale_roots)
        if Path(path).suffix.lower() in ('.po', '.pot', '.ftl', '.strings', '.stringsdict', '.arb') or (Path(path).suffix.lower() in ('.json', '.yaml', '.yml') and (locale_tag.fullmatch(Path(path).stem) or direct_locale)):
            return 'locale'
    if (any(p.lower() in ('generated', '__generated__') for p in parts[:-1])
            or re.search(r'\.(generated\.[^.]+|min\.(js|css)|map)$', lower)
            or re.search(r'(?im)^.{0,8}(?:@generated|generated (?:file|by)|code generated by|do not edit)\b', '\n'.join(split_lf_text(text)[:8]))):
        return 'generated'
    return 'semantic'


def brace_code(source, extension):
    masked = list(source)
    index = 0
    after_string = False
    while index < len(source):
        start = index
        char = source[index]
        if source.startswith('//', index):
            end = source.find('\n', index)
            index = len(source) if end < 0 else end
        elif source.startswith('/*', index):
            depth = 1; index += 2
            while index < len(source) and depth:
                if extension == '.rs' and source.startswith('/*', index):
                    depth += 1; index += 2
                elif source.startswith('*/', index):
                    depth -= 1; index += 2
                else:
                    index += 1
            if depth:
                return None
        elif extension == '.rs' and (raw := re.compile(r'(?:br|r)(#*)"').match(source, index)):
            delimiter = '"' + raw.group(1)
            end = source.find(delimiter, raw.end())
            if end < 0:
                return None
            index = end + len(delimiter)
        elif extension in ('.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx', '.h') and (raw := re.compile(r'R"([^\s()\\]{0,16})\(').match(source, index)):
            delimiter = ')' + raw.group(1) + '"'
            end = source.find(delimiter, raw.end())
            if end < 0:
                return None
            index = end + len(delimiter)
        elif char in ('"', "'", '`'):
            if char == "'" and extension == '.rs':
                lifetime = re.compile(r"'[A-Za-z_][\w]*").match(source, index)
                if lifetime and source[lifetime.end():lifetime.end() + 1] != "'":
                    index = lifetime.end()
                    continue
            index += 1
            while index < len(source) and source[index] != char:
                index += 2 if source[index] == '\\' else 1
            if index >= len(source):
                return None
            index += 1
            after_string = True
        elif char == '/' and extension in ('.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx'):
            prefix = ''.join(masked[max(0, index - 24):index]).rstrip()
            regex_start = not after_string and (
                not prefix or prefix.endswith('=>') or prefix[-1] in '=([{,:;!&|?~%^+*-'
                or re.search(r'\b(?:return|throw|yield|case)\s*$', prefix))
            if not regex_start:
                after_string = False
                index += 1
                continue
            index += 1; in_class = False
            while index < len(source):
                current = source[index]
                if current == '\\':
                    index += 2; continue
                if current == '[':
                    in_class = True
                elif current == ']':
                    in_class = False
                elif current == '/' and not in_class:
                    break
                elif current == '\n':
                    return None
                index += 1
            if index >= len(source):
                return None
            index += 1
        elif char == '#' and extension in ('.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx') and not source[source.rfind('\n', 0, index) + 1:index].strip():
            end = source.find('\n', index)
            index = len(source) if end < 0 else end
        else:
            if not char.isspace():
                after_string = False
            index += 1
            continue
        for position in range(start, index):
            if masked[position] != '\n':
                masked[position] = ' '
    return ''.join(masked)


def brace_spans(lines, extension):
    source = '\n'.join(lines)
    code = brace_code(source, extension)
    if code is None:
        return []
    line_starts = [0] + [match.end() for match in re.finditer('\n', code)]
    identifier = r'(?P<name>[A-Za-z_$][\w$]*)'
    named = [
        re.compile(r'\b(?:const|let|var)\s+' + identifier + r'\b[^;{}]*=\s*(?:async\s+)?(?:[^;{}]*=>\s*|function\s*[^;{}]*)$'),
        re.compile(r'\bfunction\s*\*?\s+' + identifier + r'\s*(?:<[^;{}]*>)?\s*\('),
        re.compile(r'\bfn\s+' + identifier + r'\s*(?:<[^;{}]*>)?\s*\('),
        re.compile(r'\bfunc\s+(?:\([^()]*\)\s*)?' + identifier + r'\s*(?:\[[^\]]*\])?\s*\('),
    ]
    generic = re.compile(identifier + r'\s*\(')
    controls = {'if', 'for', 'while', 'switch', 'catch', 'with', 'synchronized',
                'match', 'sizeof', 'alignof', 'noexcept', 'decltype', 'requires',
                'function', 'func', 'fn'}
    spans = []; stack = []; boundary = 0
    for position, char in enumerate(code):
        if char == '{':
            header = code[boundary:position]
            names = [(m.group('name'), boundary + m.start('name'))
                     for pattern in named for m in pattern.finditer(header)]
            if header.count('(') != header.count(')'):
                names = []
            elif not names:
                container = bool(stack and stack[-1][2])
                for match in generic.finditer(header):
                    name = match.group('name'); prefix = header[:match.start()].strip()
                    if name in controls or prefix.endswith('.') or (not prefix and not container):
                        continue
                    if set(re.findall(r'\b\w+\b', prefix)) & controls:
                        continue
                    if not re.fullmatch(r'[\w\s$:<>,*&.\[\]~@]*', prefix) or re.search(r'\b(?:return|throw|new|await|yield)\b', prefix):
                        continue
                    depth = 1; end = match.end()
                    while end < len(header) and depth:
                        if header[end] == '(':
                            depth += 1
                        elif header[end] == ')':
                            depth -= 1
                        end += 1
                    if depth or not re.fullmatch(r'[\w\s$:<>,*&.\[\]()\-]*', header[end:]):
                        continue
                    names.append((name, boundary + match.start('name')))
            container = not names and bool(re.search(r'\b(?:class|struct|impl|interface)\b|(?:=|:)\s*$', header))
            stack.append((position, names, container))
            boundary = position + 1
        elif char == '}':
            if not stack:
                return []
            _, names, _ = stack.pop()
            for name, start in names:
                spans.append((bisect_right(line_starts, start), bisect_right(line_starts, position), name))
            boundary = position + 1
        elif char == ';':
            boundary = position + 1
    return [] if stack else spans


def source_tree_entries(repo, tree, cache):
    if tree not in cache:
        cache[tree] = repo.entries(tree)
    return cache[tree]


def facts(repo, tree, hunks, categories, base_tree=None, entries_by_tree=None):
    entries_by_tree = {} if entries_by_tree is None else entries_by_tree
    entries = {p: e for p, e in source_tree_entries(repo, tree, entries_by_tree).items()
               if repo.scoped(p)}
    base_entries = ({p: e for p, e in source_tree_entries(repo, base_tree, entries_by_tree).items()
                     if repo.scoped(p)}
                    if base_tree else {})
    seed_paths = {h['path'] for h in hunks}
    texts = {}
    for blob_tree, tree_entries in ((tree, entries), (base_tree, base_entries)):
        if not blob_tree:
            continue
        selected = {p: e for p, e in tree_entries.items() if p in seed_paths}
        for path, raw in repo.iter_blobs(selected):
            if selected[path][0] not in ('100644', '100755'):
                continue
            if raw is OVERSIZED_BLOB or b'\0' in raw:
                continue
            try:
                texts[(path, blob_tree)] = split_lf_text(raw.decode('utf-8'))
            except UnicodeDecodeError:
                continue
    symbols = []; seen = set()
    declaration = re.compile(r'^\s*(?:(?:export|pub|public|private|static|async)\s+)*(?:def|fn|function|class|struct|enum|interface|type|const|let|func)\s+([A-Za-z_$][\w$]*)')
    declarations = {}
    cross_file_cache = {}

    def is_cross_file(path, blob_tree, row):
        key = (path, blob_tree)
        if key not in cross_file_cache:
            cross_file_cache[key] = cross_file_symbols(
                path, texts.get(key, []), declarations.get(key, []))
        return (row[0], row[2]) in cross_file_cache[key]

    current_seeds = {}; base_seeds = {}
    hunks_by_path = {}
    for hunk in hunks:
        hunks_by_path.setdefault(hunk['path'], []).append(hunk)
        current_seeds.setdefault(hunk['path'], []).append(hunk.get('changed_lines') or [0])
        if hunk.get('base_changed_lines'):
            base_seeds.setdefault(hunk['path'], []).append(hunk['base_changed_lines'])

    def selected_symbols(path, blob_tree, hunk_lines):
        lines = texts.get((path, blob_tree), [])
        declaration_key = (path, blob_tree)
        if declaration_key not in declarations:
            rows = [(i, i, m.group(1)) for i, line in enumerate(lines, 1)
                    for m in [declaration.search(line)] if m]
            if Path(path).suffix == '.py':
                try:
                    rows = [(node.lineno, node.end_lineno, node.name)
                            for node in ast.walk(ast.parse('\n'.join(lines)))
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
                except SyntaxError:
                    pass
            elif Path(path).suffix in ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.rs', '.go', '.java', '.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx'):
                rows.extend(brace_spans(lines, Path(path).suffix))
            declarations[declaration_key] = sorted(rows)
        candidates = declarations[declaration_key]
        selected = set()
        cursor = 0
        active = {}
        outside = set()
        for line in sorted({line for changed in hunk_lines for line in changed}):
            while cursor < len(candidates) and candidates[cursor][0] <= line:
                start, end, name = candidates[cursor]
                active[(start, name)] = end
                cursor += 1
            active = {key: end for key, end in active.items() if end >= line}
            if active:
                (start, name), end = max(active.items(), key=lambda item: (
                    item[0][0], -item[1], item[0][1]))
                selected.add((start, end, name))
                selected.update(row for row in candidates
                                if row[2] and row[0] <= line <= row[1]
                                and is_cross_file(path, blob_tree, row))
            else:
                outside.add(line)
        for changed in hunk_lines:
            anchors = sorted(set(changed) & outside)
            if not anchors:
                continue
            anchor = min(max(1, anchors[len(anchors) // 2]), max(1, len(lines)))
            previous_end = max((end for start, end, _ in candidates if end < anchor), default=0)
            next_start = min((start for start, _, _ in candidates if start > anchor),
                             default=max(1, len(lines)) + 1)
            selected.add((max(previous_end + 1, anchor - SOURCE_ANCHOR_RADIUS),
                          min(next_start - 1, max(1, len(lines)), anchor + SOURCE_ANCHOR_RADIUS), None))
        if not selected:
            selected.add((1, min(max(1, len(lines)), 1 + SOURCE_ANCHOR_RADIUS), None))
        return selected

    for path, hunk_lines in sorted(current_seeds.items()):
        blob_tree = tree if (path, tree) in texts else base_tree
        if (path, blob_tree) not in texts:
            continue
        selected = selected_symbols(path, blob_tree, hunk_lines)
        for origin, end, name in sorted(selected, key=lambda item: (item[0], item[2] or '')):
            key = (path, origin, end, name, blob_tree)
            if key not in seen:
                seen.add(key)
                symbols.append({'path': path, 'line': origin, 'line_end': end,
                                'name': name,
                                'cross_file': bool(name and is_cross_file(
                                    path, blob_tree, (origin, end, name))),
                                'kind': ('lexical declaration' if name else 'changed-line anchor')
                                if blob_tree == tree else
                                ('deleted lexical declaration' if name else
                                 'deleted changed-line anchor'),
                                'blob_tree': blob_tree})
    for path, hunk_lines in sorted(base_seeds.items()):
        if (path, base_tree) not in texts:
            continue
        removed_lines = {line for changed in hunk_lines for line in changed}
        selected = selected_symbols(path, base_tree, hunk_lines)
        base_candidates = sorted(set(declarations[(path, base_tree)]))
        current_candidates = sorted(set(declarations.get((path, tree), [])))
        replaced = set()
        base_lines = texts[(path, base_tree)]
        current_lines = texts.get((path, tree), [])
        token_cache = {}

        def declaration_tokens(lines, row):
            cache_key = (id(lines), row)
            if cache_key in token_cache:
                return token_cache[cache_key]
            start, end, _ = row
            container = ''
            for line in reversed(lines[max(0, start - 41):start - 1]):
                if re.search(r'\b(?:class|struct|impl|interface|enum|namespace|module)\b', line):
                    container = line
                    break
            source = '\n'.join([container, *lines[start - 1:end]])
            token_cache[cache_key] = re.findall(
                r'[A-Za-z_$][\w$]*|\d+|[^\s\w]', source)
            return token_cache[cache_key]

        for hunk in hunks_by_path[path]:
            for group in hunk.get('replacement_groups', []):
                old_rows = [row for row in base_candidates if row[0] in group['base_lines']]
                new_rows = [row for row in current_candidates if row[0] in group['added_lines']]
                names = sorted({row[2] for row in old_rows} & {row[2] for row in new_rows})
                for name in names:
                    old = {row for row in old_rows if row[2] == name}
                    new = {row for row in new_rows if row[2] == name}
                    if len(old) == len(new) == 1:
                        replaced.update(old)
                        continue
                    if len(old) * len(new) > DECLARATION_PAIR_LIMIT:
                        continue
                    old_tokens = {row: declaration_tokens(base_lines, row) for row in old}
                    new_tokens = {row: declaration_tokens(current_lines, row) for row in new}
                    token_work = (sum(map(len, old_tokens.values())) * len(new)
                                  + sum(map(len, new_tokens.values())) * len(old))
                    if token_work > DECLARATION_PAIR_TOKEN_LIMIT:
                        continue
                    scores = {(old_row, new_row): SequenceMatcher(
                        None, old_tokens[old_row], new_tokens[new_row]).ratio()
                              for old_row in old for new_row in new}
                    while old and new:
                        old_best = {row: max(scores[(row, candidate)] for candidate in new)
                                    for row in old}
                        new_best = {row: max(scores[(candidate, row)] for candidate in old)
                                    for row in new}
                        choices = [
                            (old_row, new_row) for old_row in old for new_row in new
                            if scores[(old_row, new_row)] == old_best[old_row]
                            and sum(scores[(old_row, candidate)] == old_best[old_row]
                                    for candidate in new) == 1
                            and scores[(old_row, new_row)] == new_best[new_row]
                            and sum(scores[(candidate, new_row)] == new_best[new_row]
                                    for candidate in old) == 1]
                        if not choices:
                            break
                        for old_row, new_row in choices:
                            replaced.add(old_row); old.remove(old_row); new.remove(new_row)
        for origin, end, name in sorted(selected, key=lambda item: (item[0], item[2] or '')):
            if name is None and path in entries:
                continue
            if name is not None:
                if origin not in removed_lines:
                    continue
                if (origin, end, name) in replaced:
                    continue
            key = (path, origin, end, name, base_tree)
            if key not in seen:
                seen.add(key); symbols.append({'path': path, 'line': origin, 'line_end': end,
                                               'name': name,
                                               'cross_file': bool(name and is_cross_file(
                                                   path, base_tree, (origin, end, name))),
                                               'kind': 'deleted lexical declaration'
                                               if name else 'deleted changed-line anchor',
                                               'blob_tree': base_tree})
    calls = []; tests = []; gates = []; dependencies = set(); unresolved_imports = {}
    names = {s['name'] for s in symbols if s['name']}
    definitions = {}
    for symbol in symbols:
        if symbol['name']:
            definitions.setdefault(symbol['name'], []).append(symbol)
    def stem_key(path, test=False):
        stem = Path(path).stem
        if test:
            stem = stem.replace('test_', '').replace('_test', '')
        suffix = Path(path).suffix.lower()
        family = ('ts-js' if is_ts_js_path(path) else 'c-family'
                  if suffix in {'.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx', '.m', '.mm'}
                  else suffix)
        return stem, family

    changed_stems = {stem_key(p) for p in categories}
    tokens = re.compile(r'\b[A-Za-z_$][\w$]*\b')
    call_tokens = re.compile(r'\b([A-Za-z_$][\w$]*)\s*\(')
    base_url_configs = source_base_urls(repo, entries)
    source_config_cache = {}
    candidate_file_cache = {}
    wildcard_lines_cache = {}
    reexport_source = lru_cache(maxsize=256)(ts_reexport_source)

    def wildcard_source_lines(path):
        if path not in wildcard_lines_cache:
            entry = entries.get(path)
            raw = repo.blob(entry) if entry is not None else OVERSIZED_BLOB
            if (not is_ts_js_path(path) or raw is OVERSIZED_BLOB or b'\0' in raw):
                wildcard_lines_cache[path] = None
            else:
                try:
                    wildcard_lines_cache[path] = split_lf_text(raw.decode('utf-8'))
                except UnicodeDecodeError:
                    wildcard_lines_cache[path] = None
        return wildcard_lines_cache[path]

    @lru_cache(maxsize=4096)
    def reexport_route(start, target, name, imported_name=None):
        root = (start, imported_name or name)
        if root == (target, name):
            return [], [], {start}, False
        queue = [root]
        parents = {root: None}
        unresolved_route = False
        found = None
        while queue and len(parents) <= 256:
            current = queue.pop(0)
            lines = wildcard_source_lines(current[0])
            if lines is None:
                unresolved_route = True
                continue
            configs, _ = source_configs_for_path(current[0], base_url_configs)
            for reference, next_name, source_ranges in ts_reexport_references(
                    lines, current[1], reexport_source):
                if reference is None:
                    unresolved_route = True
                    continue
                children = resolve_import_candidates(current[0], reference, entries, configs)
                if len(children) != 1:
                    unresolved_route = True
                for child in children:
                    node = (child, next_name)
                    if node == (target, name):
                        if found is not None:
                            continue
                        parents[node] = (current, source_ranges)
                        edges = []
                        while node != root:
                            previous, ranges = parents[node]
                            edges.append((previous[0], node[0], ranges))
                            node = previous
                        edges.reverse()
                        route_symbols = [
                            {'path': source, 'line_start': first,
                             'line_end': last, 'name': name, 'blob_tree': tree}
                            for source, _, ranges in edges for first, last in ranges]
                        route_paths = {start, target}
                        route_paths.update(source for source, _, _ in edges)
                        route_paths.update(destination for _, destination, _ in edges)
                        route_dependencies = [
                            (source, destination, 'local-import')
                            for source, destination, _ in edges]
                        found = (route_symbols, route_dependencies, route_paths)
                        continue
                    if node in parents:
                        ancestor = current
                        while ancestor is not None:
                            if ancestor == node:
                                unresolved_route = True
                                break
                            ancestor = parents[ancestor][0] if parents[ancestor] else None
                    elif child in entries:
                        if len(parents) < 256:
                            parents[node] = (current, source_ranges)
                            queue.append(node)
                        else:
                            unresolved_route = True
        return (*(found or ([], [], set())), unresolved_route or bool(queue))

    for path, raw in repo.iter_blobs(entries):
        if entries[path][0] not in ('100644', '100755') or raw is OVERSIZED_BLOB or b'\0' in raw:
            continue
        try:
            lines = split_lf_text(raw.decode('utf-8'))
        except UnicodeDecodeError:
            continue
        is_test = is_test_path(path) and not is_prose_path(path)
        related = stem_key(path, test=True) in changed_stems
        code_file = is_source_file(path)
        if is_test and not code_file:
            lexical_targets = {symbol['path']
                               for name in set(tokens.findall('\n'.join(lines))) & names
                               for symbol in definitions[name]
                               if symbol.get('cross_file') and symbol['path'] != path}
            related = related or bool(lexical_targets)
            dependencies.update((path, target, 'related-test') for target in lexical_targets)
        imported_targets = set()
        bindings = []
        config_ranges = []
        typed_imports = False
        if code_file:
            if Path(path).suffix.lower() == '.rs':
                bindings = rust_import_bindings(path, lines, entries, repo)
                for binding in bindings:
                    imported_targets.update(binding['candidate_targets'])
                    dependencies.update((path, target, 'local-import')
                                        for target in binding['candidate_targets'] if target != path)
            else:
                typed_imports = is_ts_js_path(path)
                applicable_configs, ambiguous_config = (
                    source_configs_for_path(
                        path, base_url_configs, entries, repo, source_config_cache)
                    if typed_imports else ([], False))
                config_ranges = [source_range for config in applicable_configs
                                 for source_range in config['source_ranges']]
                imported_refs = import_references(path, lines)
                reference_targets = {}
                for imported in imported_refs:
                    targets = resolve_import_candidates(path, imported, entries, applicable_configs)
                    if not targets and not typed_imports and base_entries:
                        targets = resolve_import_candidates(
                            path, imported, base_entries, applicable_configs)
                    reference_targets[imported] = targets
                    imported_targets.update(targets)
                    ambiguous = len(targets) > 1 or (ambiguous_config and not imported.startswith('.'))
                    dependencies.update((path, target,
                                         'ambiguous-import' if ambiguous else 'local-import')
                                        for target in targets if target != path)
                if typed_imports:
                    bindings = ts_import_bindings(lines)
                    for binding in bindings:
                        binding['candidate_targets'] = reference_targets.get(
                            binding['reference'], resolve_import_candidates(
                                path, binding['reference'], entries, applicable_configs))
                        binding['config_ranges'] = config_ranges

            bindings_by_local = {}
            module_alias_source = None
            for binding in bindings:
                imported_name = binding['imported_name']
                resolved = set(binding.get('candidate_targets') or [])
                resolved_ts_import = (typed_imports and len(resolved) == 1
                                      and not (ambiguous_config
                                               and not binding['reference'].startswith('.')))
                if binding.get('module_alias'):
                    separator = binding.get('member_separator') or '::'
                    if module_alias_source is None:
                        module_alias_source = '\n'.join(lines)
                    alias_symbols = [symbol for rows in definitions.values() for symbol in rows
                                     if symbol.get('cross_file') and symbol['path'] != path]
                    member_names = module_alias_member_names(
                        module_alias_source, binding['local_name'], separator,
                        {symbol['name'] for symbol in alias_symbols})
                    alias_candidates = [symbol for symbol in alias_symbols
                                        if symbol['name'] in member_names]
                    candidates = [symbol for symbol in alias_candidates
                                  if symbol['path'] in resolved]
                    if not candidates:
                        candidates = alias_candidates
                elif binding.get('default_import'):
                    candidates = [symbol for rows in definitions.values() for symbol in rows
                                  if symbol.get('cross_file') and symbol['path'] in resolved
                                  and symbol['path'] != path]
                else:
                    candidate_rows = (definitions.values() if resolved_ts_import
                                      else [definitions.get(imported_name, [])])
                    candidates = [symbol for rows in candidate_rows for symbol in rows
                                  if symbol.get('cross_file') and symbol['path'] != path]
                matching = [symbol for symbol in candidates if symbol['path'] in resolved
                            and (binding.get('module_alias') or binding.get('default_import')
                                 or symbol['name'] == imported_name)]
                if matching:
                    candidates = matching
                elif resolved_ts_import:
                    candidates = [symbol for symbol in candidates if any(
                        route[0] or route[3]
                        for target in resolved
                        for route in [reexport_route(
                            target, symbol['path'], symbol['name'],
                            symbol['name'] if binding.get('module_alias') else imported_name)])]
                binding['candidate_symbols'] = [] if binding.get('default_import') else [
                    {'path': symbol['path'], 'line_start': symbol['line'],
                     'line_end': symbol['line_end'], 'name': symbol['name'],
                     'blob_tree': symbol['blob_tree']}
                    for symbol in candidates]
                candidate_names = ({symbol['name'] for symbol in candidates}
                                   if (resolved_ts_import or binding.get('module_alias')
                                       or binding.get('default_import'))
                                   else {imported_name})
                candidate_search_ranges = []
                unreadable_candidate_targets = []
                candidate_targets = set(binding.get('candidate_targets') or [])
                route_paths = set()
                candidate_route_symbols = []
                if binding.get('default_import'):
                    candidate_targets.update(symbol['path'] for symbol in candidates)
                for target in sorted(candidate_targets if candidates else ()):
                    if (not binding.get('default_import')
                            and any(symbol['path'] == target
                                    for symbol in binding['candidate_symbols'])):
                        continue
                    if target not in candidate_file_cache:
                        raw_candidate = repo.blob(entries[target]) if target in entries else OVERSIZED_BLOB
                        if raw_candidate is OVERSIZED_BLOB or b'\0' in raw_candidate:
                            candidate_file_cache[target] = (None, None, set())
                        else:
                            try:
                                candidate_lines = split_lf_text(raw_candidate.decode('utf-8'))
                            except UnicodeDecodeError:
                                candidate_file_cache[target] = (None, None, set())
                            else:
                                candidate_declaration = re.compile(
                                    r'^\s*(?:(?:export|pub|public|private|static|async)\s+)*'
                                    r'(?:def|fn|function|class|struct|enum|interface|type|const|let|func)\s+'
                                    r'([A-Za-z_$][\w$]*)')
                                rows = [(index, index, match.group(1))
                                        for index, line in enumerate(candidate_lines, 1)
                                        for match in [candidate_declaration.search(line)] if match]
                                if Path(target).suffix.lower() in {
                                        '.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.rs',
                                        '.go', '.java', '.c', '.h', '.cpp', '.cc', '.cxx',
                                        '.hpp', '.hh', '.hxx'}:
                                    rows.extend(brace_spans(candidate_lines, Path(target).suffix))
                                rows = sorted(set(rows))
                                exported = cross_file_symbols(target, candidate_lines, rows)
                                exported_rows = [{'path': target, 'line_start': start,
                                                  'line_end': end, 'name': name}
                                                 for start, end, name in rows
                                                 if (start, name) in exported]
                                candidate_file_cache[target] = (
                                    exported_rows, len(candidate_lines),
                                    ts_default_export_names(candidate_lines)
                                    if is_ts_js_path(target) else set())
                    target_rows, line_count, default_names = candidate_file_cache[target]
                    if target_rows is None or not line_count:
                        unreadable_candidate_targets.append(target)
                        continue
                    target_symbols = [row for row in target_rows
                                      if row['name'] in candidate_names
                                      and (not binding.get('default_import')
                                           or row['name'] in default_names)]
                    binding['candidate_symbols'].extend(target_symbols)
                    route_symbols = []
                    unresolved_routes = False
                    if (not target_symbols and typed_imports
                            and not binding.get('default_import')):
                        for symbol in candidates:
                            if symbol['name'] not in candidate_names:
                                continue
                            rows, route_edges, paths, needs_search = reexport_route(
                                target, symbol['path'], symbol['name'],
                                symbol['name'] if binding.get('module_alias') else imported_name)
                            unresolved_routes = unresolved_routes or needs_search
                            if rows:
                                route_symbols.extend(rows)
                                candidate_route_symbols.extend(rows)
                                route_paths.update(paths)
                                imported_targets.update(paths)
                                dependencies.update(route_edges)
                    binding['candidate_symbols'].extend(route_symbols)
                    if not target_symbols and (not route_symbols or unresolved_routes) and line_count:
                        candidate_search_ranges.append({
                            'path': target, 'line_start': 1,
                            'line_end': line_count,
                        })
                binding['candidate_symbols'] = sorted(
                    {encoded(row): row for row in binding['candidate_symbols']}.values(),
                    key=lambda row: (row['path'], row['line_start'], row['line_end'], row['name']))
                binding['unresolved'] = (
                    binding.get('unresolved', False)
                    or not binding.get('candidate_targets')
                    or len(binding.get('candidate_targets') or []) > 1
                    or (binding.get('default_import')
                        and len(binding['candidate_symbols']) != 1)
                    or (typed_imports and ambiguous_config
                        and not binding['reference'].startswith('.'))
                    or (bool(candidates) and not any(
                        symbol['path'] in resolved for symbol in candidates))
                ) if Path(path).suffix.lower() != '.rs' else (
                    binding.get('unresolved', False) or not binding.get('candidate_targets')
                    or (bool(candidates) and not any(
                        symbol['path'] in resolved for symbol in candidates))
                )
                obligation = None
                path_mapped = (typed_imports and ts_paths_mapping_matches(
                    binding['reference'], applicable_configs))
                if candidates and (binding['unresolved']
                                   or binding['local_name'] != imported_name
                                   or binding.get('module_alias')
                                   or path_mapped):
                    candidate_targets = sorted(set(binding.get('candidate_targets') or [])
                                               | {symbol['path'] for symbol in candidates}
                                               | route_paths)
                    obligation = {
                        'path': path,
                        'reference': binding['reference'],
                        'imported_name': imported_name,
                        'local_name': binding['local_name'],
                        'line_start': binding['line_start'],
                        'line_end': binding['line_end'],
                        'candidate_targets': candidate_targets,
                        'candidate_symbols': binding['candidate_symbols'],
                        'candidate_route_symbols': sorted(
                            {encoded(row): row for row in candidate_route_symbols}.values(),
                            key=lambda row: (row['path'], row['line_start'], row['line_end'], row['name'])),
                        'candidate_search_ranges': candidate_search_ranges,
                        'unreadable_candidate_targets': sorted(unreadable_candidate_targets),
                        'config_ranges': binding.get('config_ranges', []),
                        'reason': binding.get('reason') or (
                            'path-mapped import matching a changed export'
                            if path_mapped and not binding['unresolved']
                            and binding['local_name'] == imported_name
                            else 'unresolved or ambiguous import matching a changed export'
                            if binding['unresolved'] else 'aliased import matching a changed export'),
                    }
                    unresolved_imports[encoded(obligation)] = obligation
                    binding['obligation'] = obligation
                    for symbol in candidates:
                        dependencies.add((path, symbol['path'], 'ambiguous-import'))
                        dependencies.update((symbol['path'], target, 'ambiguous-import')
                                            for target in candidate_targets
                                            if target != symbol['path'])
                        dependencies.update((symbol['path'], row['path'], 'ambiguous-import')
                                            for row in obligation['config_ranges'])
                bindings_by_local.setdefault(binding['local_name'], []).append(binding)
        for i, line in enumerate(lines, 1):
            matches = set(tokens.findall(line)) & names if code_file else set()
            for name in matches:
                targets = {symbol['path'] for symbol in definitions[name]
                           if symbol.get('cross_file') and symbol['path'] in imported_targets
                           and symbol['path'] != path}
                dependencies.update((path, target, 'lexical-reference') for target in targets)
                unresolved_target = any(
                    binding.get('unresolved')
                    and (binding['imported_name'] == name
                         or any(symbol.get('name') == name
                                for symbol in binding.get('candidate_symbols', [])))
                    for rows in bindings_by_local.values() for binding in rows)
                if is_test and (targets or unresolved_target):
                    related = True
            for call_name in sorted(set(call_tokens.findall(line)) if code_file else set()):
                call_bindings = bindings_by_local.get(call_name, [])
                qualified_module_bindings = []
                bound_call = bool(call_bindings)
                if call_name in definitions:
                    for rows in bindings_by_local.values():
                        for binding in rows:
                            if (binding.get('module_alias')
                                    and re.search(r'\b' + re.escape(binding['local_name'])
                                                  + r'\s*' + re.escape(
                                                      binding.get('member_separator') or '::')
                                                  + r'\s*' + re.escape(call_name)
                                                  + r'\s*\(', line)):
                                bound_call = True
                                if any(symbol['name'] == call_name
                                       for symbol in binding.get('candidate_symbols', [])):
                                    qualified_module_bindings.append(binding)
                names_to_record = {call_name} if call_name in definitions else set()
                names_to_record.update(symbol['name'] for binding in call_bindings
                                       for symbol in binding['candidate_symbols'])
                for name in sorted(names_to_record):
                    matching_bindings = [binding for binding in call_bindings
                                         if (binding['imported_name'] == name
                                             and binding.get('unresolved'))
                                         or any(symbol['name'] == name
                                                for symbol in binding['candidate_symbols'])]
                    if name == call_name:
                        matching_bindings.extend(qualified_module_bindings)
                    live_definitions = [
                        symbol for symbol in definitions.get(name, [])
                        if symbol.get('kind') != 'deleted lexical declaration']
                    resolved = any(
                        symbol['path'] == path
                        or (symbol.get('cross_file') and symbol['path'] in imported_targets)
                        for symbol in live_definitions)
                    unresolved_target = any(binding.get('unresolved')
                                            for binding in matching_bindings)
                    unbound_candidate = (not resolved and not bound_call and any(
                        (symbol.get('kind') == 'deleted lexical declaration'
                         and symbol['path'] == path)
                        or (symbol['path'] != path and symbol.get('cross_file'))
                        for symbol in definitions.get(name, [])))
                    if not resolved and not matching_bindings and not unbound_candidate:
                        continue
                    call = {'path': path, 'line': i, 'name': name,
                            'kind': 'lexical name( match, not resolved dispatch'}
                    if qualified_module_bindings and name == call_name:
                        binding = qualified_module_bindings[0]
                        call['local_name'] = (binding['local_name']
                                              + (binding.get('member_separator') or '::') + name)
                    elif call_name != name:
                        call['local_name'] = call_name
                    if matching_bindings:
                        binding = matching_bindings[0]
                        call['import_line_start'] = binding['line_start']
                        call['import_line_end'] = binding['line_end']
                    if unresolved_target:
                        call['resolution'] = 'unresolved import search required'
                    elif unbound_candidate:
                        call['resolution'] = 'unresolved name search required'
                    if call not in calls:
                        calls.append(call)
                    if is_test and (resolved or matching_bindings or unbound_candidate):
                        related = True
        if is_test and related:
            tests.append({'path': path, 'basis': 'test path with lexical reference or same stem'})
            key = stem_key(path, test=True)
            dependencies.update((path, changed, 'related-test') for changed in categories
                                if stem_key(changed) == key and changed != path)
        basename = Path(path).name
        config = bool(re.search(r'(?:^|[.])(eslint|prettier|vitest|jest|nyc|coverage|ruff|mypy|pytest|tsconfig)', basename))
        if basename in ('package.json', 'Cargo.toml', 'pyproject.toml', 'Makefile', 'makefile', 'justfile', 'Justfile', 'go.mod') or path.startswith('.github/workflows/') or config:
            gates.append({'path': path, 'kind': 'gate candidate'})
            for i, line in enumerate(lines, 1):
                if re.search(r'\b(test|lint|check|typecheck|coverage|run)\b|^[\w-]+:', line):
                    gates.append({'path': path, 'line': i, 'command': line.strip(), 'kind': 'lexical gate candidate'})
    return {'symbols': symbols, 'call_sites': calls, 'related_tests': tests, 'gates': gates,
            'unresolved_imports': [unresolved_imports[key] for key in sorted(unresolved_imports)],
            'dependencies': [{'source': a, 'target': b, 'kind': kind} for a, b, kind in sorted(dependencies)],
            'limitations': ['Lexical navigation only; open source to prove findings.',
                            'Dynamic dispatch and unsupported declarations require file-scope search.',
                            'Cross-file symbol context follows recognized exports and resolved imports.',
                            'TypeScript wildcard re-exports follow exact source-line routes when resolved.',
                            'TypeScript config inheritance and paths mappings are bounded lexical resolutions.',
                            'Binary and files over 2000000 bytes have no lexical index.']}


def is_test_path(path):
    return bool(re.search(r'(^|/)(__tests__|tests?|specs?)(/|_)|(?:test|spec)[._]|[._](?:test|spec)\.', path, re.I))


def resolve_import(path, reference, entries, base_urls=()):
    matches = resolve_import_candidates(path, reference, entries, base_urls)
    return matches[0] if len(matches) == 1 else None


def resolve_import_candidates(path, reference, entries, base_urls=()):
    if reference.startswith('.'):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(path), reference))
    else:
        base = reference.replace('.', '/') if Path(path).suffix == '.py' else reference
    bases = [base]
    if not reference.startswith('.') and Path(path).suffix != '.py':
        configs = [row for row in base_urls if isinstance(row, dict)]
        roots = {row['base_url'] for row in configs if row.get('base_url')}
        for config in configs:
            for pattern, targets in config.get('paths', {}).items():
                if '*' in pattern:
                    before, after = pattern.split('*', 1)
                    if not reference.startswith(before) or not reference.endswith(after):
                        continue
                    middle = reference[len(before):len(reference) - len(after) if after else None]
                elif reference == pattern:
                    middle = None
                else:
                    continue
                for target in targets:
                    if '*' in target:
                        mapped = target.replace('*', middle or '', 1)
                    elif middle is None:
                        mapped = target
                    else:
                        continue
                    root = config.get('base_url') or config['directory']
                    bases.append(posixpath.normpath(posixpath.join(root, mapped)))
        bases.extend(posixpath.normpath(posixpath.join(root, reference)) for root in roots)
        if base_urls and not configs:
            bases.extend(posixpath.normpath(posixpath.join(root, reference)) for root in base_urls)
    candidates = []
    suffixes = ('.ts', '.tsx', '.js', '.jsx', '.py', '.rs', '.go', '.java', '.c', '.h', '.cpp')
    if is_ts_js_path(path):
        suffixes = ('.d.ts',) + suffixes
    for suffix in suffixes:
        for base in bases:
            candidates.extend((base + suffix, base + '/index' + suffix))
    candidates.extend(base + '/__init__.py' for base in bases)
    return sorted({candidate for candidate in candidates if candidate in entries})


def import_references(path, lines):
    source = '\n'.join(lines)
    references = re.findall(
        r"""(?:from\s+|require\s*\(\s*|import\s*(?:\(\s*)?)["']([^"']+)["']""",
        source)
    if Path(path).suffix == '.py':
        references += re.findall(r'\b(?:from|import)\s+([\w.]+)', source)
    return references


def ts_wildcard_references(lines):
    pattern = re.compile(
        r'^[ \t]*export[ \t]+(?:type[ \t]+)?\*[ \t]*(?:\n[ \t]*)?'
        r'from[ \t]*(["\'])([^"\']+)\1[ \t]*;?[ \t]*(?://[^\n]*)?$',
        re.M)
    source = '\n'.join(line[:-1] if line.endswith('\r') else line for line in lines)
    return [(source.count('\n', 0, match.start()) + 1, match.group(2))
            for match in pattern.finditer(source)]


def ts_reexport_source(source):
    code = brace_code(source, '.ts')
    return code, (ts_import_bindings(source.split('\n'), code) if code is not None else [])


def ts_reexport_references(lines, name, prepare_source=None):
    source = '\n'.join(lines)
    code, bindings = (prepare_source or ts_reexport_source)(source)
    if code is None:
        return [(None, name, [(1, max(1, len(lines)))])]
    code_lines = code.split('\n')
    references = [(reference, name, [(line, line)])
                  for line, reference in ts_wildcard_references(lines)
                  if code_lines[line - 1].lstrip().startswith('export')]
    pattern = re.compile(
        r"\bexport\s+(?:type\s+)?\{([^}]*)\}(?:\s*from\s*(['\"])([^'\"]+)\2)?", re.S)
    for keyword in re.finditer(r'\bexport\b', code):
        match = pattern.match(source, keyword.start())
        if match is None:
            continue
        line = source.count('\n', 0, match.start()) + 1
        for item in match.group(1).split(','):
            item = re.sub(r'/\*.*?\*/|//[^\n]*', '', item, flags=re.S).strip()
            names = re.fullmatch(
                r'(?:type\s+)?([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?', item)
            if not names:
                if item:
                    references.append((None, name, [(line, line)]))
                continue
            local_name = names.group(1)
            if (names.group(2) or local_name) != name:
                continue
            if match.group(3) and local_name != 'default':
                references.append((match.group(3), local_name, [(line, line)]))
                continue
            imports = [binding for binding in bindings if binding['local_name'] == local_name]
            if (match.group(3) or len(imports) != 1 or imports[0].get('module_alias')
                    or imports[0].get('default_import')):
                references.append((None, name, [(line, line)]))
            else:
                binding = imports[0]
                references.append((binding['reference'], binding['imported_name'],
                                   [(line, line), (binding['line_start'], binding['line_end'])]))
    return references


def ts_import_bindings(lines, code=None):
    source = '\n'.join(lines)
    bindings = []
    default_pattern = re.compile(
        r"\bimport\s+(?:type\s+)?([A-Za-z_$][\w$]*)"
        r"(?:\s*,\s*(?:\*\s+as\s+[A-Za-z_$][\w$]*|\{[^}]*\}))?"
        r"\s*from\s*(['\"])([^'\"]+)\2", re.S)
    for match in default_pattern.finditer(source):
        if code is not None and code[match.start():match.start() + 6] != 'import':
            continue
        line_start = source.count('\n', 0, match.start()) + 1
        line_end = source.count('\n', 0, match.end()) + 1
        bindings.append({'reference': match.group(3), 'imported_name': 'default',
                         'local_name': match.group(1), 'default_import': True,
                         'line_start': line_start, 'line_end': line_end})
    namespace_pattern = re.compile(
        r"\bimport\s+(?:type\s+)?(?:[A-Za-z_$][\w$]*\s*,\s*)?"
        r"\*\s+as\s+([A-Za-z_$][\w$]*)\s*from\s*(['\"])([^'\"]+)\2")
    for match in namespace_pattern.finditer(source):
        if code is not None and code[match.start():match.start() + 6] != 'import':
            continue
        line_start = source.count('\n', 0, match.start()) + 1
        line_end = source.count('\n', 0, match.end()) + 1
        bindings.append({'reference': match.group(3), 'imported_name': '*',
                         'local_name': match.group(1), 'module_alias': True,
                         'member_separator': '.', 'line_start': line_start,
                         'line_end': line_end})
    pattern = re.compile(
        r"\bimport\s+(?:type\s+)?(?:[A-Za-z_$][\w$]*\s*,\s*)?"
        r"\{([^}]*)\}\s*from\s*(['\"])([^'\"]+)\2",
        re.S)
    for match in pattern.finditer(source):
        if code is not None and code[match.start():match.start() + 6] != 'import':
            continue
        line_start = source.count('\n', 0, match.start()) + 1
        line_end = source.count('\n', 0, match.end()) + 1
        for item in match.group(1).split(','):
            item = re.sub(r'/\*.*?\*/|//[^\n]*', '', item, flags=re.S).strip()
            item = re.sub(r'^type\s+', '', item)
            names = re.fullmatch(r'([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?', item)
            if not names:
                continue
            imported_name, local_name = names.group(1), names.group(2) or names.group(1)
            bindings.append({'reference': match.group(3), 'imported_name': imported_name,
                             'local_name': local_name, 'line_start': line_start,
                             'line_end': line_end})
    return bindings


def ts_default_export_names(lines):
    source = '\n'.join(lines)
    names = set(re.findall(
        r'\bexport\s+default\s+(?:(?:async\s+)?function\s*\*?\s+|class\s+)'
        r'([A-Za-z_$][\w$]*)', source))
    names.update(re.findall(
        r'\bexport\s+default\s+([A-Za-z_$][\w$]*)\s*(?=;|$)', source, re.M))
    for body in re.findall(r'\bexport\s*\{([^}]*)\}', source, re.S):
        for item in body.split(','):
            match = re.fullmatch(
                r'\s*([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?\s*', item)
            if match and match.group(2) == 'default':
                names.add(match.group(1))
    return names


def is_ts_js_path(path):
    return Path(path).suffix.lower() in {'.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx'}


def source_base_urls(repo, entries):
    configs = []
    for path, entry in entries.items():
        basename = Path(path).name
        if not re.fullmatch(r'(?:tsconfig|jsconfig)(?:[-.][\w.-]+)?\.json', basename):
            continue
        raw = repo.blob(entry)
        if raw is OVERSIZED_BLOB or b'\0' in raw:
            continue
        try:
            source = raw.decode('utf-8')
        except UnicodeDecodeError:
            continue
        def strings(name):
            match = re.search(r'"' + name + r'"\s*:\s*\[([^\]]*)\]', source, re.S)
            return re.findall(r'"([^"\n]+)"', match.group(1)) if match else []
        base_match = re.search(r'"baseUrl"\s*:\s*"([^"]+)"', source)
        paths_match = re.search(r'"paths"\s*:\s*\{([^{}]*)\}', source, re.S)
        paths = {}
        if paths_match:
            paths = {key: re.findall(r'"([^"\n]+)"', values)
                     for key, values in re.findall(
                         r'"([^"\n]+)"\s*:\s*\[([^\]]*)\]', paths_match.group(1), re.S)}
        extends_match = re.search(r'"extends"\s*:\s*"([^"]+)"', source)
        lines = split_lf_text(source)
        source_ranges = []
        for match in re.finditer(r'"(?:baseUrl|paths|extends|files|include|exclude)"\s*:', source):
            value_start = match.end()
            while value_start < len(source) and source[value_start].isspace():
                value_start += 1
            line_end_offset = source.find('\n', value_start)
            if line_end_offset < 0:
                line_end_offset = len(source)
            opener = source[value_start:value_start + 1]
            end_offset = line_end_offset
            if opener in ('{', '['):
                stack = []
                quote = None
                escaped = False
                for index in range(value_start, len(source)):
                    char = source[index]
                    if quote:
                        if escaped:
                            escaped = False
                        elif char == '\\':
                            escaped = True
                        elif char == quote:
                            quote = None
                        continue
                    if char in ('"', "'"):
                        quote = char
                    elif char in ('{', '['):
                        stack.append('}' if char == '{' else ']')
                    elif char in ('}', ']') and stack:
                        if char == stack[-1]:
                            stack.pop()
                            if not stack:
                                end_offset = index + 1
                                break
            line_start = source.count('\n', 0, match.start()) + 1
            line_end = source.count('\n', 0, end_offset) + 1
            source_ranges.append({'path': path, 'line_start': line_start,
                                  'line_end': max(line_start, line_end)})
        source_ranges.sort(key=lambda row: (row['line_start'], row['line_end']))
        compact_ranges = []
        for row in source_ranges:
            if compact_ranges and row['line_start'] <= compact_ranges[-1]['line_end'] + 1:
                compact_ranges[-1]['line_end'] = max(compact_ranges[-1]['line_end'], row['line_end'])
            else:
                compact_ranges.append(dict(row))
        source_ranges = compact_ranges
        if not source_ranges:
            source_ranges = [{'path': path, 'line_start': 1,
                              'line_end': min(READ_LINES, max(1, len(lines)))}]
        directory = posixpath.dirname(path)
        configs.append({
            'path': path,
            'directory': directory,
            'base_url': (posixpath.normpath(posixpath.join(directory, base_match.group(1)))
                         if base_match else (directory or '.') if paths else None),
            'paths': paths,
            'extends': extends_match.group(1) if extends_match else None,
            'files': strings('files'),
            'include': strings('include'),
            'exclude': strings('exclude'),
            'has_files': bool(re.search(r'"files"\s*:', source)),
            'has_include': bool(re.search(r'"include"\s*:', source)),
            'has_exclude': bool(re.search(r'"exclude"\s*:', source)),
            'source_ranges': source_ranges,
        })
    return configs


def ts_config_pattern_matches(path, pattern):
    pattern = posixpath.normpath(pattern.replace('\\', '/'))
    if pattern == '.':
        return path != '..' and not path.startswith('../')
    if not any(char in pattern for char in '*?'):
        return path == pattern or path.startswith(pattern.rstrip('/') + '/')
    expression = ['^']
    index = 0
    while index < len(pattern):
        if pattern.startswith('**/', index):
            expression.append('(?:.*/)?')
            index += 3
        elif pattern.startswith('**', index):
            expression.append('.*')
            index += 2
        elif pattern[index] == '*':
            expression.append('[^/]*')
            index += 1
        elif pattern[index] == '?':
            expression.append('[^/]')
            index += 1
        else:
            expression.append(re.escape(pattern[index]))
            index += 1
    expression.append('$')
    return bool(re.match(''.join(expression), path))


def source_config_chain(config, by_path):
    expanded = {config['path']: config}
    unresolved_extends = False
    pending = [config]
    while pending:
        config = pending.pop()
        reference = config.get('extends')
        if not reference:
            continue
        base = posixpath.normpath(posixpath.join(config['directory'], reference))
        candidates = [base]
        if not posixpath.splitext(base)[1]:
            candidates.extend((base + '.json', posixpath.join(base, 'tsconfig.json')))
        parent = next((by_path[candidate] for candidate in candidates if candidate in by_path), None)
        if parent is None:
            unresolved_extends = True
            continue
        if parent['path'] not in expanded:
            expanded[parent['path']] = parent
            pending.append(parent)
    return list(expanded.values()), unresolved_extends


def source_config_patterns(config, configs, field):
    chain, _ = source_config_chain(config, {row['path']: row for row in configs})
    has_field = 'has_' + field
    for owner in chain:
        if owner.get(has_field):
            return owner.get(field) or [], owner.get('directory') or '.'
    if field == 'include' and any(owner.get('has_files') for owner in chain):
        return [], config.get('directory') or '.'
    if field == 'include':
        return ['**/*'], config.get('directory') or '.'
    if field == 'files':
        return [], config.get('directory') or '.'
    return ['node_modules', 'bower_components', 'jspm_packages'], config.get('directory') or '.'


def source_config_is_root(path, config, configs):
    if not is_ts_js_path(path):
        return False
    chain, _ = source_config_chain(config, {row['path']: row for row in configs})
    files, files_directory = source_config_patterns(config, configs, 'files')
    if any(posixpath.normpath(posixpath.join(files_directory, pattern.replace('\\', '/'))) == path
           for pattern in files):
        return True
    if not any(owner.get('has_include') for owner in chain):
        if any(owner.get('has_files') for owner in chain):
            return False
        project_path = posixpath.relpath(path, config.get('directory') or '.')
        if project_path == '..' or project_path.startswith('../'):
            return False
    includes, include_directory = source_config_patterns(config, configs, 'include')
    include_path = posixpath.relpath(path, include_directory)
    if not any(ts_config_pattern_matches(include_path, pattern) for pattern in includes):
        return False
    excludes, exclude_directory = source_config_patterns(config, configs, 'exclude')
    exclude_path = posixpath.relpath(path, exclude_directory)
    return not any(ts_config_pattern_matches(exclude_path, pattern) for pattern in excludes)


def source_config_import_closure(config, configs, entries, repo, cache):
    if config['path'] in cache:
        return cache[config['path']]
    chain, _ = source_config_chain(config, {row['path']: row for row in configs})
    roots = sorted(path for path in entries
                   if source_config_is_root(path, config, configs))
    reached = set(roots)
    pending = list(roots)
    while pending:
        source_path = pending.pop()
        raw = repo.blob(entries[source_path])
        if raw is OVERSIZED_BLOB or b'\0' in raw:
            continue
        try:
            source_lines = split_lf_text(raw.decode('utf-8'))
        except UnicodeDecodeError:
            continue
        for reference in import_references(source_path, source_lines):
            for target in resolve_import_candidates(source_path, reference, entries, chain):
                if is_ts_js_path(target) and target not in reached:
                    reached.add(target)
                    pending.append(target)
    cache[config['path']] = reached
    return reached


def source_configs_for_path(path, configs, entries=None, repo=None, cache=None):
    applicable = []
    cache = {} if cache is None else cache
    for config in configs:
        if source_config_is_root(path, config, configs):
            applicable.append(config)
        elif entries is not None and repo is not None and path in source_config_import_closure(
                config, configs, entries, repo, cache):
            applicable.append(config)
    if not applicable:
        return [], False
    values = []
    unresolved_extends = False
    by_path = {config['path']: config for config in configs}
    for config in applicable:
        chain, unresolved = source_config_chain(config, by_path)
        unresolved_extends = unresolved_extends or unresolved
        for inherited in chain:
            if inherited['path'] not in {row['path'] for row in values}:
                values.append(inherited)
    roots = {config['base_url'] for config in values if config.get('base_url')}
    return values, unresolved_extends or len(roots) > 1 or len(applicable) > 1


def ts_paths_mapping_matches(reference, configs):
    for config in configs:
        for pattern in config.get('paths', {}):
            if not any(char in pattern for char in '*?'):
                if reference == pattern:
                    return True
            elif ts_config_pattern_matches(reference, pattern):
                return True
    return False


def rust_package(path, entries, repo):
    directories = [posixpath.dirname(path)]
    while directories[-1] not in ('', '.'):
        parent = posixpath.dirname(directories[-1])
        if parent == directories[-1]:
            break
        directories.append(parent)
    for directory in directories:
        manifest = posixpath.join(directory, 'Cargo.toml') if directory else 'Cargo.toml'
        if manifest not in entries:
            continue
        raw = repo.blob(entries[manifest])
        if raw is OVERSIZED_BLOB or b'\0' in raw:
            continue
        try:
            source = raw.decode('utf-8')
        except UnicodeDecodeError:
            continue
        package = re.search(r'(?ms)^\[package\]\s*(.*?)(?=^\[|\Z)', source)
        name = re.search(r'^\s*name\s*=\s*["\']([^"\']+)', package.group(1), re.M) if package else None
        return directory, posixpath.join(directory, 'src').strip('/'), \
            name.group(1).replace('-', '_') if name else None
    return None


def rust_module_parts(path, source_root):
    if source_root.endswith('.rs'):
        if path == source_root:
            return []
        source_root = posixpath.dirname(source_root)
    if path == source_root + '/lib.rs' or path == source_root + '/main.rs':
        return []
    if not path.startswith(source_root.rstrip('/') + '/'):
        return None
    relative = path[len(source_root.rstrip('/')) + 1:]
    parts = relative.split('/')
    filename = parts.pop()
    if filename not in ('mod.rs', 'lib.rs', 'main.rs'):
        parts.append(posixpath.splitext(filename)[0])
    return parts


def rust_module_file(source_root, module_parts, entries):
    if source_root.endswith('.rs'):
        if not module_parts:
            return [source_root] if source_root in entries else []
        source_root = posixpath.dirname(source_root)
    base = posixpath.join(source_root, *module_parts) if module_parts else source_root
    candidates = ([base + '.rs', base + '/mod.rs'] if module_parts
                 else [base + '/lib.rs', base + '/main.rs'])
    matches = sorted(candidate for candidate in candidates if candidate in entries)
    return matches


def rust_code_without_comments_or_literals(source):
    masked = list(source)

    def blank(start, end):
        for position in range(start, end):
            if source[position] != '\n':
                masked[position] = ' '

    index = 0
    while index < len(source):
        if source.startswith('//', index):
            end = source.find('\n', index)
            end = len(source) if end < 0 else end
            blank(index, end)
            index = end
            continue
        if source.startswith('/*', index):
            start = index
            depth = 1
            index += 2
            while index < len(source) and depth:
                if source.startswith('/*', index):
                    depth += 1
                    index += 2
                elif source.startswith('*/', index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            blank(start, index)
            continue
        raw_prefix = re.match(r'(?:br|r)(#{0,255})"', source[index:])
        if raw_prefix:
            start = index
            terminator = '"' + raw_prefix.group(1)
            content_start = index + raw_prefix.end()
            closing = source.find(terminator, content_start)
            index = len(source) if closing < 0 else closing + len(terminator)
            blank(start, index)
            continue
        if source[index] == '"':
            start = index
            index += 1
            while index < len(source):
                if source[index] == '\\':
                    index += 2
                elif source[index] == '"':
                    index += 1
                    break
                else:
                    index += 1
            blank(start, min(index, len(source)))
            continue
        if source[index] == "'":
            cursor = index + 1
            if cursor < len(source) and source[cursor] != '\n':
                if source[cursor] == '\\':
                    cursor += 1
                    if cursor < len(source) and source[cursor] == 'u' \
                            and cursor + 1 < len(source) and source[cursor + 1] == '{':
                        closing = source.find('}', cursor + 2)
                        cursor = len(source) if closing < 0 else closing + 1
                    else:
                        cursor += 1
                else:
                    cursor += 1
                if cursor < len(source) and source[cursor] == "'":
                    blank(index, cursor + 1)
                    index = cursor + 1
                    continue
        index += 1
    return ''.join(masked)


def split_rust_use_items(source):
    items = []
    depth = 0
    start = 0
    for index, char in enumerate(source):
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
        elif char == ',' and depth == 0:
            items.append(source[start:index].strip())
            start = index + 1
    tail = source[start:].strip()
    if tail:
        items.append(tail)
    return items


def expand_rust_use_tree(source):
    opening = source.find('{')
    if opening < 0:
        return [source.strip()]
    depth = 0
    closing = None
    for index in range(opening, len(source)):
        if source[index] == '{':
            depth += 1
        elif source[index] == '}':
            depth -= 1
            if depth == 0:
                closing = index
                break
    if closing is None:
        return []
    prefix = source[:opening].strip()
    suffix = source[closing + 1:].strip()
    expanded = []
    for child in split_rust_use_items(source[opening + 1:closing]):
        if child == 'self':
            value = prefix.rstrip(':')
        else:
            value = prefix + child
        if suffix:
            value += suffix if suffix.startswith('::') else '::' + suffix
        expanded.extend(expand_rust_use_tree(value))
    return expanded


def rust_module_candidates(module_reference, path, source_root, package_name, current, entries,
                           repo):
    parts = (rust_module_path_parts(module_reference, package_name, current)
             if module_reference else [])
    if parts is None:
        return []
    modules = rust_module_graph(source_root, entries, repo)['modules']
    prefixes = [()] if not parts else [tuple(parts[:count]) for count in range(1, len(parts) + 1)]
    return sorted({node['path'] for prefix in prefixes for node in modules.get(prefix, [])})


def rust_module_path_parts(reference, package_name, current):
    parts = reference.split('::') if reference else []
    if not parts:
        return None
    root = parts.pop(0)
    if root == 'crate' or (package_name and root == package_name):
        base = []
    elif root == 'self':
        base = list(current or [])
    elif root == 'super':
        base = list(current or [])
        if not base:
            return None
        base.pop()
        while parts and parts[0] == 'super':
            if not base:
                return None
            base.pop()
            parts.pop(0)
    else:
        return None
    return base + parts


def rust_module_path_attribute(source, code, offset):
    attributes = re.search(r'(?s)((?:#\[[^\]]*\]\s*)+)$', code[:offset])
    if attributes is None:
        return None
    for attribute in re.finditer(r'#\[\s*path\s*=\s*[^\]]*\]', attributes.group(1)):
        start = attributes.start(1) + attribute.start()
        end = attributes.start(1) + attribute.end()
        match = re.fullmatch(r'#\[\s*path\s*=\s*["\']([^"\']+)["\']\s*\]', source[start:end])
        if match:
            return match.group(1)
    return None


def rust_module_graph(source_root, entries, repo):
    cached = getattr(repo, 'rust_module_graph_cache', None)
    if cached is None or cached[0] is not entries:
        cached = (entries, {})
        repo.rust_module_graph_cache = cached
    if source_root in cached[1]:
        return cached[1][source_root]
    graph = {'modules': {}, 'contexts': {}}
    file_sources = {}
    pending = []
    for root in rust_module_file(source_root, [], entries):
        directory = posixpath.dirname(root)
        pending.append({'path': root, 'parts': (), 'directory': directory,
                        'path_directory': directory, 'start': 0, 'end': None, 'ancestors': ()})
    declaration = re.compile(
        r'\b(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+'
        r'(?P<name>[A-Za-z_]\w*)\s*(?P<kind>;|\{)|(?P<brace>[{}])')
    while pending:
        node = pending.pop()
        path = node['path']
        graph['modules'].setdefault(node['parts'], []).append(node)
        if path not in entries or path in node['ancestors']:
            continue
        if path not in file_sources:
            raw = repo.blob(entries[path])
            if raw is OVERSIZED_BLOB or b'\0' in raw:
                file_sources[path] = None
            else:
                try:
                    source = raw.decode('utf-8')
                except UnicodeDecodeError:
                    file_sources[path] = None
                else:
                    code = rust_code_without_comments_or_literals(source)
                    stack = []
                    closings = {}
                    for brace in re.finditer(r'[{}]', code):
                        if brace.group() == '{':
                            stack.append(brace.start())
                        elif stack:
                            closings[stack.pop()] = brace.start()
                    file_sources[path] = source, code, closings
        if file_sources[path] is None:
            continue
        source, code, closings = file_sources[path]
        if node['end'] is None:
            node['end'] = len(code)
        graph['contexts'].setdefault(path, []).append(node)
        cursor = node['start']
        while cursor < node['end']:
            match = declaration.search(code, cursor, node['end'])
            if match is None:
                break
            if match.group('brace'):
                cursor = closings.get(match.start(), node['end']) + 1
                continue
            parts = node['parts'] + (match.group('name'),)
            attribute = rust_module_path_attribute(source, code, match.start())
            if match.group('kind') == '{':
                opening = match.end() - 1
                closing = closings.get(opening)
                if closing is None:
                    break
                directory = posixpath.normpath(posixpath.join(
                    node['path_directory'] if attribute is not None else node['directory'],
                    attribute if attribute is not None else match.group('name')))
                pending.append({'path': path, 'parts': parts, 'directory': directory,
                                'path_directory': directory, 'start': opening + 1,
                                'end': closing, 'ancestors': node['ancestors']})
                cursor = closing + 1
                continue
            if attribute is not None:
                targets = [posixpath.normpath(posixpath.join(node['path_directory'], attribute))]
            else:
                base = posixpath.join(node['directory'], match.group('name'))
                expected = [base + '.rs', base + '/mod.rs']
                targets = [target for target in expected if target in entries] or expected
            for target in targets:
                directory = (posixpath.dirname(target) if posixpath.basename(target) == 'mod.rs'
                             else posixpath.splitext(target)[0])
                pending.append({'path': target, 'parts': parts, 'directory': directory,
                                'path_directory': posixpath.dirname(target), 'start': 0,
                                'end': None, 'ancestors': node['ancestors'] + (path,)})
            cursor = match.end()
    cached[1][source_root] = graph
    return graph


def rust_module_import_targets(reference, source_root, package_name, current, entries, repo):
    module_parts = rust_module_path_parts(reference, package_name, current)
    if not module_parts:
        return []
    modules = rust_module_graph(source_root, entries, repo)['modules']
    return sorted({node['path'] for node in modules.get(tuple(module_parts), [])})


def rust_import_contexts(path, source_root, entries, repo, offset):
    cached = getattr(repo, 'rust_import_context_cache', None)
    if cached is None or cached[0] is not entries:
        cached = (entries, {})
        repo.rust_import_context_cache = cached
    contexts_by_root = cached[1]
    if source_root not in contexts_by_root:
        test_directory = posixpath.join(posixpath.dirname(source_root), 'tests')
        roots = rust_module_file(source_root, [], entries)
        for candidate in sorted(entries):
            if not candidate.startswith(test_directory + '/') or not candidate.endswith('.rs'):
                continue
            relative = candidate[len(test_directory) + 1:]
            if '/' not in relative or (relative.count('/') == 1 and relative.endswith('/main.rs')):
                roots.append(candidate)
        contexts = {}
        for root in roots:
            for parent, nodes in rust_module_graph(root, entries, repo)['contexts'].items():
                contexts.setdefault(parent, []).extend((root, node) for node in nodes)
        contexts_by_root[source_root] = contexts
    matches = [(root, node) for root, node in contexts_by_root[source_root].get(path, [])
               if node['start'] <= offset < node['end']]
    contexts = [(root, list(node['parts'])) for root, node in matches
                if not any(other_root == root and other['start'] >= node['start']
                           and other['end'] <= node['end']
                           and (other['start'], other['end']) != (node['start'], node['end'])
                           for other_root, other in matches)]
    if not contexts and path.startswith(source_root.rstrip('/') + '/'):
        contexts.append((source_root, rust_module_parts(path, source_root)))
    return contexts


def rust_import_bindings(path, lines, entries, repo):
    package = rust_package(path, entries, repo)
    source = rust_code_without_comments_or_literals('\n'.join(lines))
    bindings = []
    for match in re.finditer(r'\buse\s+([^;]+);', source, re.S):
        statement = match.group(1).strip()
        line_start = source.count('\n', 0, match.start()) + 1
        line_end = source.count('\n', 0, match.end()) + 1
        for leaf in expand_rust_use_tree(statement):
            alias = re.fullmatch(r'(.+?)\s+as\s+([A-Za-z_]\w*)', leaf)
            reference = alias.group(1).strip() if alias else leaf.strip()
            local_alias = alias.group(2) if alias else None
            parts = reference.split('::')
            if not parts or parts[-1] == 'self':
                continue
            imported_name = parts[-1]
            module_reference = '::'.join(parts[:-1])
            if package is None:
                if parts[0] not in ('crate', 'self', 'super'):
                    continue
                targets = []
                reason = 'unresolved Rust package or use-tree path'
                module_alias = False
            else:
                _package_dir, source_root, package_name = package
                library_root = source_root + '/lib.rs'
                contexts = ([(library_root if library_root in entries else source_root, [])]
                            if package_name and parts[0] == package_name
                            else rust_import_contexts(path, source_root, entries, repo, match.start()))
                targets = set()
                module_alias = False
                for crate_root, current in contexts:
                    module_targets = rust_module_import_targets(
                        reference, crate_root, package_name, current, entries, repo)
                    module_alias = module_alias or bool(module_targets)
                    targets.update(module_targets or rust_module_candidates(
                        module_reference, path, crate_root, package_name, current, entries, repo))
                targets = sorted(targets)
                if module_alias and local_alias is None:
                    local_alias = imported_name
                reason = 'unresolved Rust use-tree path' if not targets else None
            bindings.append({
                'reference': reference,
                'imported_name': imported_name,
                'local_name': local_alias or imported_name,
                'module_alias': module_alias,
                'member_separator': '::' if module_alias else None,
                'line_start': line_start,
                'line_end': line_end,
                'candidate_targets': targets,
                'unresolved': not targets,
                'reason': reason,
            })
    return bindings


def module_alias_member_names(source, alias, separator, candidate_names):
    member = re.compile(r'\b' + re.escape(alias) + r'\s*' + re.escape(separator)
                        + r'\s*([A-Za-z_$][\w$]*)\b')
    return set(member.findall(source)) & candidate_names


def is_source_file(path):
    return Path(path).suffix.lower() in {
        '.py', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.rs', '.go',
        '.java', '.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx'}


def cross_file_symbols(path, lines, rows):
    if is_test_path(path) or not is_source_file(path):
        return set()
    suffix = Path(path).suffix.lower()
    if suffix == '.py':
        try:
            tree = ast.parse('\n'.join(lines))
        except SyntaxError:
            return set()
        return {(node.lineno, node.name) for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and not node.name.startswith('_')}
    if suffix in ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'):
        code = brace_code('\n'.join(lines), suffix)
        if code is None:
            return set()
        depths = []
        depth = 0
        for line in code.splitlines(keepends=True):
            depths.append(depth)
            depth += line.count('{') - line.count('}')
        exported_names = {name for body in re.findall(
            r'\bexport\s*\{([^}]*)\}', '\n'.join(lines), re.S)
                          for name in re.findall(r'[A-Za-z_$][\w$]*', body)}
        exported_names.update(ts_default_export_names(lines))
        result = set()
        for start, _, name in rows:
            if not name:
                continue
            declaration = lines[start - 1] if start <= len(lines) else ''
            if (start <= len(depths) and depths[start - 1] == 0 and (name in exported_names
                    or re.search(r'\bexport\b[^;\n]*\b' + re.escape(name) + r'\b', declaration))):
                result.add((start, name))
        return result
    result = set()
    brace_source = None
    brace_depths = []
    if suffix in ('.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx'):
        brace_source = brace_code('\n'.join(lines), suffix)
        if brace_source is not None:
            depth = 0
            for line in brace_source.splitlines(keepends=True):
                brace_depths.append(depth)
                depth += line.count('{') - line.count('}')
    for start, _, name in rows:
        if not name:
            continue
        declaration = '\n'.join(lines[max(0, start - 4):start + 3])
        if suffix == '.rs' and re.search(r'\bpub(?:\s*\([^)]*\))?', declaration):
            result.add((start, name))
        elif suffix == '.go' and name[:1].isupper() and re.search(r'\bfunc\b', declaration):
            result.add((start, name))
        elif suffix == '.java' and re.search(r'\b(?:public|protected)\b', declaration):
            result.add((start, name))
        elif suffix in ('.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hh', '.hxx'):
            if (start <= len(brace_depths) and brace_depths[start - 1] == 0
                    and not re.search(r'\bstatic\b', declaration)):
                result.add((start, name))
    return result


def strict_search_words(words):
    """Parse one supported rg/grep expression without guessing option arity."""
    tool = words[0] if words else ''
    if tool not in ('rg', 'grep'):
        raise ValueError('search must use rg or grep')
    value_options = {'--glob'} if tool == 'rg' else {'--exclude-dir'}
    boolean_options = {'--line-number', '--null', '--with-filename'}
    boolean_short = set('Hn')
    option_values = {option: [] for option in value_options}
    flags = set()
    recursive = tool == 'rg'
    line_number = False
    null_output = False
    if tool == 'rg':
        boolean_options.update(('--hidden', '--no-ignore'))
    else:
        boolean_options.add('--recursive')
        boolean_short.add('r')
    short_value_options = tuple(option for option in value_options
                                if option.startswith('-') and not option.startswith('--'))
    expressions = []
    operands = []
    index = 1
    while index < len(words):
        word = words[index]
        if word == '--':
            operands.extend(words[index + 1:])
            break
        if word in ('-e', '--regexp'):
            index += 1
            if index >= len(words):
                raise ValueError('search lacks a pattern')
            expressions.append(words[index])
            index += 1
            continue
        if word.startswith('--regexp='):
            expressions.append(word.split('=', 1)[1])
            index += 1
            continue
        if word in value_options:
            if index + 1 >= len(words):
                raise ValueError('search has an incomplete option')
            option_values[word].append(words[index + 1])
            index += 2
            continue
        matched_value = next((option for option in value_options
                              if word.startswith(option + '=')), None)
        if matched_value is not None:
            option_values[matched_value].append(word.split('=', 1)[1])
            index += 1
            continue
        if any(word.startswith(option) and word != option for option in short_value_options):
            index += 1
            continue
        if word in boolean_options:
            flags.add(word)
            recursive = recursive or word == '--recursive'
            line_number = line_number or word == '--line-number'
            null_output = null_output or word == '--null'
            index += 1
            continue
        if (word.startswith('-') and not word.startswith('--') and word != '-'
                and set(word[1:]) <= boolean_short):
            recursive = recursive or 'r' in word[1:]
            line_number = line_number or 'n' in word[1:]
            index += 1
            continue
        if word.startswith('-'):
            raise ValueError('search contains an unsupported option: ' + word)
        operands.append(word)
        index += 1
    if len(expressions) > 1:
        raise ValueError('search contains multiple expressions')
    if expressions:
        pattern = expressions[0]
        paths = operands
    else:
        if not operands:
            raise ValueError('search lacks a pattern')
        pattern = operands[0]
        paths = operands[1:]
    if not pattern or len(pattern.encode()) > 1024 or '\0' in pattern:
        raise ValueError('search has an invalid pattern')
    if not recursive:
        raise ValueError('grep search must be recursive')
    if not line_number:
        raise ValueError('search must include line numbers')
    if not null_output:
        raise ValueError('search must use NUL-delimited filenames')
    if paths != ['.']:
        raise ValueError('search must cover the exact repository root')
    engine = 'rg' if tool == 'rg' else 'grep-bre'
    if tool == 'rg':
        if not {'--hidden', '--no-ignore'} <= flags or option_values['--glob'] != ['!.git/**']:
            raise ValueError('rg search must cover hidden and ignored worktree files except .git')
        domain = 'rg-complete-worktree'
    else:
        if option_values['--exclude-dir'] != ['.git']:
            raise ValueError('grep search must exclude only .git')
        domain = 'grep-complete-worktree'
    return {'engine': engine, 'domain': domain, 'pattern': pattern}, paths


def plan_search_argv(contract):
    pattern = contract['pattern']
    if contract['engine'] == 'rg':
        return ['rg', '--hidden', '--no-ignore', '--glob', '!.git/**', '--null', '-n',
                '--', pattern, '.']
    return ['grep', '--exclude-dir=.git', '--null', '-r', '-n', '--', pattern, '.']


def plan_search_shell_command(contract):
    argv = plan_search_argv(contract)
    pattern_index = len(argv) - 2
    pattern = "'" + argv[pattern_index].replace("'", "'\\''") + "'"
    return ' '.join((shlex.join(argv[:pattern_index]), pattern,
                     shlex.join(argv[pattern_index + 1:])))


def ripgrep_executable(environment):
    """The binary plan searches execute as `rg`: REV_RG, then PATH, then Claude Code's embedded ripgrep."""
    if environment.get('REV_RG'):
        return environment['REV_RG']
    found = shutil.which('rg', path=environment.get('PATH'))
    if found:
        return found
    # In Claude Code `rg` is a shell function that runs the claude binary under argv0 `rg`.
    embedded = environment.get('CLAUDE_CODE_EXECPATH')
    if embedded:
        try:
            version = subprocess.run(['rg', '--version'], executable=embedded, env=environment,
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            version = None
        if version is not None and any(line.startswith(b'ripgrep')
                                       for line in version.stdout.splitlines()):
            return embedded
    raise ValueError('ripgrep binary not found on PATH; set REV_RG to a ripgrep executable')


def plan_declares_ripgrep(raw):
    """True when a plan's found-by clause already parses as ripgrep.

    A missing binary has to fail before stage lines, because a refused prepare's
    stderr is the evidence error alone. An unparseable clause returns false so
    the plan parser reports that clause instead.
    """
    try:
        text = raw.decode('utf-8')
    except UnicodeError:
        return False
    for match in re.finditer(r'\(\s*found\s+by:\s*(.+?)\)', text, re.I | re.S):
        try:
            contract = plan_search_contract('Sites: . (found by: ' + match.group(1).strip() + ')')
        except ValueError:
            continue
        if contract['engine'] == 'rg':
            return True
    return False


def plan_search_paths(raw):
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as error:
        raise ValueError('plan search output is not UTF-8') from error
    lines = split_lf_text(text)
    if len(lines) >= PLAN_SEARCH_OVERFLOW_RESULTS:
        raise ValueError('plan search output is saturated')
    paths = set()
    for line in lines:
        match = re.match(r'^(?:\./)?(.+?)\0[1-9][0-9]*:', line)
        if not match:
            raise ValueError('plan search output is malformed')
        path = posixpath.normpath(match.group(1))
        if path in ('', '.', '..') or path.startswith('../') or path.startswith('/'):
            raise ValueError('plan search output escapes the repository')
        paths.add(path)
    return sorted(paths)


def process_group_exists(group):
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_plan_search(process):
    group = process.pid
    for chosen_signal in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(group, chosen_signal)
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        deadline = time.monotonic() + 0.25
        while process_group_exists(group) and time.monotonic() < deadline:
            time.sleep(0.01)
        if not process_group_exists(group):
            break
    try:
        process.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait()


@contextmanager
def plan_search_signal_handlers():
    previous = {}

    def cancel(signum, _frame):
        for process in tuple(ACTIVE_PLAN_SEARCHES):
            terminate_plan_search(process)
        raise SystemExit(128 + signum)

    for signum in (signal.SIGHUP, signal.SIGTERM):
        previous[signum] = signal.getsignal(signum)
        signal.signal(signum, cancel)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def prepare_deadline(seconds):
    previous = signal.getsignal(signal.SIGALRM)

    def handle(_signum, _frame):
        PREPARE_PROGRESS['timed_out'] = True
        for process in tuple(ACTIVE_PLAN_SEARCHES):
            terminate_plan_search(process)
        raise PrepareTimeout(
            'preparation timed out during ' + str(PREPARE_PROGRESS.get('stage') or 'start'))

    signal.signal(signal.SIGALRM, handle)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def run_plan_search(command, directory, environment, deadline, executable=None):
    process = None
    selector = selectors.DefaultSelector()
    completed = False
    try:
        change_mask = getattr(signal, 'pthread_sigmask', None)
        previous_mask = (change_mask(signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGTERM})
                         if change_mask is not None else None)
        try:
            process = subprocess.Popen(
                command, executable=executable, cwd=directory, env=environment,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            ACTIVE_PLAN_SEARCHES.add(process)
        finally:
            if previous_mask is not None:
                change_mask(signal.SIG_SETMASK, previous_mask)
        for stream, kind in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, kind)
        output = bytearray()
        errors = bytearray()
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('plan search timed out')
            ready = selector.select(remaining)
            if not ready:
                raise ValueError('plan search timed out')
            for key, _ in ready:
                chunk = os.read(key.fileobj.fileno(), 4096)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                target = output if key.data == 'stdout' else errors
                target.extend(chunk)
                if len(target) > PLAN_SEARCH_MAX_BYTES:
                    if key.data == 'stdout':
                        raise ValueError('plan search output exceeds the byte limit')
                    raise ValueError('plan search command failed')
                if key.data == 'stdout' \
                        and patch_display_lines(output) >= PLAN_SEARCH_OVERFLOW_RESULTS:
                    raise ValueError('plan search output is saturated')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('plan search timed out')
        try:
            status = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as error:
            raise ValueError('plan search timed out') from error
        if status not in (0, 1) or errors:
            raise ValueError('plan search command failed')
        completed = True
        return bytes(output), status
    finally:
        selector.close()
        if process is not None:
            if not completed:
                terminate_plan_search(process)
            ACTIVE_PLAN_SEARCHES.discard(process)
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except OSError:
                    pass


def plan_excluded_paths(fields_text):
    """Paths named in an Excluded field: ';'-separated `<path> - <reason>` entries.

    Semicolons separate entries so a reason may contain commas, which the Sites field
    already uses to separate locations. A reason is mandatory: a bare path would let an
    author skip a site without ever saying why, which is the whole point of the field.
    """
    found = set()
    for entry in fields_text.split(';'):
        entry = entry.strip()
        if not entry:
            continue
        # The path is the first whitespace-delimited word and the separator is the ' - '
        # immediately after it. Anything else is refused by name rather than silently
        # attributed to a prefix of what the author wrote.
        words = entry.split(None, 1)
        token = words[0].strip('`')
        if not token:
            raise ValueError(f'no path in excluded entry "{entry}"')
        separator = re.fullmatch(r'-(?:\s+(.*))?', words[1], re.S) if len(words) > 1 else None
        if len(words) > 1 and separator is None:
            raise ValueError(f'excluded entry is not <path> - <reason>: "{entry}"')
        reason = (separator.group(1) or '') if separator else ''
        if not reason.strip():
            raise ValueError(f'no reason for excluded path "{token}"')
        # A prefix strip, never lstrip('./'): that is a character class and would turn
        # .github/workflows/ci.yml into a path nobody can find.
        found.add(re.sub(r'^\./', '', token))
    return found


def reconcile_plan_sites(declared, excluded, paths):
    """Return search hits the plan names nowhere. Raise on a phantom exclusion.

    `declared` is every path the cluster names in any field, not only Sites: a cluster's
    own test file usually matches its search pattern, and it is already declared under
    Test/Tests/Regression, so making the author exclude it by name would train exclusions
    to be written mechanically.

    Every set here is already repository-relative - hits through plan_search_paths,
    declared through plan_field_paths, exclusions through plan_excluded_paths - so nothing
    is normalized again. A dot-path stays whole and compares as itself.
    """
    hits = set(paths)
    phantom = sorted(path for path in excluded if path not in hits)
    if phantom:
        raise ValueError('plan cluster excludes a path the search did not find: ' + phantom[0])
    named = set(declared) | set(excluded)
    return sorted(hit for hit in hits if hit not in named)


def prepare_plan_searches(repo, snapshot, clusters, prefix, base_tree=None):
    prepared = []
    artifacts = {}
    search_env = {key: value for key, value in repo.env.items()
                  if key not in ('GREP_OPTIONS', 'GREP_COLORS', 'RIPGREP_CONFIG_PATH')}
    search_env.update(NO_COLOR='1', TERM='dumb')
    ripgrep = (ripgrep_executable(search_env)
               if any(cluster['search_contract']['engine'] == 'rg' for cluster in clusters) else None)
    timeout = plan_search_timeout(os.environ)
    with tempfile.TemporaryDirectory(prefix='.evidence-search-', dir=repo.session) as directory:
        root = Path(directory)
        snapshot_root = root / 'snapshot'
        snapshot_root.mkdir()
        repo.materialize_regular(snapshot, snapshot_root)
        search_roots = [snapshot_root]
        if base_tree is not None:
            snapshot_entries = repo.entries(snapshot)
            base_only = sorted(
                path for path, entry in repo.entries(base_tree).items()
                if path not in snapshot_entries and entry[0] in ('100644', '100755'))
            if base_only:
                base_root = root / 'base-only'
                base_root.mkdir()
                repo.materialize_regular(base_tree, base_root, base_only)
                search_roots.append(base_root)
        deadline = time.monotonic() + timeout
        for cluster in clusters:
            contract = cluster['search_contract']
            results = [run_plan_search(
                plan_search_argv(contract), search_root, search_env, deadline,
                ripgrep if contract['engine'] == 'rg' else None)
                       for search_root in search_roots]
            body = b''.join(sorted(
                line for raw, _ in results for line in split_lf_lines(raw)))
            if len(body) > PLAN_SEARCH_MAX_BYTES:
                raise ValueError('plan search output exceeds the byte limit')
            status = 0 if any(result_status == 0 for _, result_status in results) else 1
            paths = plan_search_paths(body) if body else []
            sites = {row['path'] for row in cluster['paths'] if row['field'] == 'sites'}
            if not sites <= set(paths):
                raise ValueError('plan search output omits a named site')
            declared = {row['path'] for row in cluster['paths']}
            unreconciled = reconcile_plan_sites(declared, cluster.get('excluded', set()), paths)
            if unreconciled:
                raise ValueError('plan search found a site the cluster neither fixes nor excludes: '
                                 + unreconciled[0])
            name = f'{prefix}-plan-search-{cluster["id"]}.txt'
            proof = {'artifact': name, 'status': status, 'saturated': False,
                     'bytes': len(body), 'sha256': digest(body), 'paths': paths}
            prepared.append(dict(cluster, search_proof=proof))
            artifacts[name] = body
    return prepared, artifacts


def plan_search_contract(text):
    match = re.search(r'\(\s*found\s+by:\s*(.+)\)\s*$', text, re.I)
    if not match:
        raise ValueError('plan cluster Sites field lacks a found by search')
    command = match.group(1).strip()
    if command.startswith('`'):
        if len(command) < 2 or not command.endswith('`'):
            raise ValueError('plan cluster has a malformed found by search')
        command = command[1:-1]
    try:
        contract, paths = strict_search_words(shlex.split(command))
    except (ValueError, UnicodeError) as error:
        raise ValueError('plan cluster has a malformed found by search') from error
    if paths != ['.']:
        raise ValueError('plan cluster found by search must cover the exact repository root')
    pattern = contract['pattern']
    if not pattern or len(pattern.encode()) > 1024 or '\0' in pattern:
        raise ValueError('plan cluster found by search has an invalid pattern')
    try:
        re.compile(pattern)
    except re.error as error:
        raise ValueError('plan cluster found by search pattern is invalid') from error
    return contract


def plan_search_pattern(text):
    return plan_search_contract(text)['pattern']


def validate_plan_range(line_start, line_end, line_count=None, location=None):
    if line_start is None and line_end is None:
        return
    if (type(line_start) is not int or type(line_end) is not int
            or line_start < 1 or line_end < line_start):
        raise ValueError(f'invalid line range "{location}"')
    if line_count is not None and line_end > line_count:
        raise ValueError(f'line range is outside pinned source "{location}"')


def plan_path_boundary(text, start, end):
    before = text[start - 1] if start else ''
    if before and not (before.isspace() or before in '([{,;'):
        return False
    if end == len(text):
        return True
    after = text[end]
    if after.isspace() or after in ',;)]}':
        return True
    return after == '.' and (end + 1 == len(text) or text[end + 1].isspace())


def plan_location_suffix(text, end):
    match = re.match(r':(\d+)(?:-(\d+))?', text[end:])
    if not match:
        return None, None, end
    line_start = int(match.group(1))
    line_end = int(match.group(2)) if match.group(2) else line_start
    return line_start, line_end, end + match.end()


def plan_path_resolution(token, entries):
    if token.startswith('./') and token[2:] in entries:
        return token[2:], 'direct'
    if token in entries:
        return token, 'direct'
    if '/' in token:
        raise ValueError(f'path does not exist in pinned snapshot "{token}"')
    candidates = sorted(path for path in entries if Path(path).name == token)
    if len(candidates) != 1:
        reason = 'ambiguous' if candidates else 'missing'
        raise ValueError(f'{reason} basename in pinned snapshot "{token}"')
    return candidates[0], 'basename'


def plan_field_paths(text, entries):
    """Resolve every path-like token in a plan field against the pinned tree."""
    entries = set(entries)
    quoted_paths = list(re.finditer(r'`([^`\n]+)`(?::(\d+)(?:-(\d+))?)?', text))
    escape_text = list(text)
    for quoted in quoted_paths:
        start, end = quoted.span()
        escape_text[start:end] = ['\n' if char == '\n' else ' '
                               for char in text[start:end]]
    escape_text = ''.join(escape_text)
    for escape in re.finditer(r'(?<!\S)\S*?(?<![\w@.-])(?:/|\.\.?/)\S*', escape_text):
        token = escape.group(0).rstrip(',;)]}')
        root_relative = token[2:] if token.startswith('./') else ''
        root_relative = re.sub(r':\d+(?:-\d+)?$', '', root_relative)
        if not root_relative or root_relative not in entries:
            raise ValueError(f'path escape "{escape.group(0)}"')
    candidates = []
    protected = []

    for quoted in quoted_paths:
        protected.append(quoted.span())
        token = quoted.group(1)
        line_start = int(quoted.group(2)) if quoted.group(2) else None
        line_end = int(quoted.group(3)) if quoted.group(3) else line_start
        if line_start is None:
            inside = re.fullmatch(r'(.+):(\d+)(?:-(\d+))?', token)
            if inside and token not in entries:
                token = inside.group(1)
                line_start = int(inside.group(2))
                line_end = int(inside.group(3)) if inside.group(3) else line_start
        try:
            path, resolution = plan_path_resolution(token, entries)
        except ValueError:
            if '/' in token or '.' in token:
                raise
            continue
        validate_plan_range(line_start, line_end, location=quoted.group(0))
        candidates.append((quoted.start(), quoted.end(), token, path, resolution,
                           line_start, line_end))

    occupied = list(protected)
    root_relative = re.compile(
        r'(?<![\w@.-])(\./(?:[\w@.-]+/)*[\w@.-]+)'
        r'(?::(\d+)(?:-(\d+))?)?')
    for match in root_relative.finditer(text):
        start, end = match.span()
        if any(left <= start < right or left < end <= right
               for left, right in occupied):
            continue
        if not plan_path_boundary(text, start, end):
            continue
        token = match.group(1)
        path, resolution = plan_path_resolution(token, entries)
        line_start = int(match.group(2)) if match.group(2) else None
        line_end = int(match.group(3)) if match.group(3) else line_start
        validate_plan_range(line_start, line_end, location=text[start:end])
        candidates.append((start, end, token, path, resolution, line_start, line_end))
        occupied.append((start, end))

    for token in sorted((path for path in entries if '/' in path),
                        key=lambda value: (-len(value), value)):
        start = 0
        while True:
            start = text.find(token, start)
            if start < 0:
                break
            path_end = start + len(token)
            line_start, line_end, end = plan_location_suffix(text, path_end)
            if (not any(left <= start < right or left < end <= right
                        for left, right in occupied)
                    and plan_path_boundary(text, start, end)):
                validate_plan_range(line_start, line_end, location=text[start:end])
                candidates.append((start, end, token, token, 'direct', line_start, line_end))
                occupied.append((start, end))
            start = path_end

    basename_paths = {}
    for path in entries:
        basename_paths.setdefault(Path(path).name, []).append(path)
    for token in sorted(basename_paths, key=lambda value: (-len(value), value)):
        start = 0
        while True:
            start = text.find(token, start)
            if start < 0:
                break
            path_end = start + len(token)
            line_start, line_end, end = plan_location_suffix(text, path_end)
            if (not any(left <= start < right or left < end <= right
                        for left, right in occupied)
                    and plan_path_boundary(text, start, end)):
                paths = sorted(basename_paths[token])
                if token in entries:
                    path, resolution = token, 'direct'
                elif len(paths) != 1:
                    raise ValueError(f'ambiguous basename in pinned snapshot "{token}"')
                else:
                    path, resolution = paths[0], 'basename'
                validate_plan_range(line_start, line_end, location=text[start:end])
                candidates.append((start, end, token, path, resolution,
                                   line_start, line_end))
                occupied.append((start, end))
            start = path_end

    token_re = re.compile(
        r'(?<![\w@.-])((?:[\w@.-]+/)+[\w@.-]+'
        r'|[\w@-]+(?:\.[\w@.-]+)+'
        r'|Makefile|makefile|Justfile|justfile|Dockerfile|Containerfile)'
        r'(?::(\d+)(?:-(\d+))?)?')
    for match in token_re.finditer(text):
        if any(left <= match.start() and match.end() <= right for left, right in occupied):
            continue
        token = match.group(1)
        plan_path_resolution(token, entries)
        raise ValueError(f'unparsed path "{token}"')

    rows = []
    bound_spans = []
    candidates.sort(key=lambda row: row[0])
    for index, match in enumerate(candidates):
        start, end, token, path, resolution, line_start, line_end = match
        bound_spans.append((start, end))
        row = {'path': path, 'line_start': line_start, 'line_end': line_end,
               'token': token, 'resolution': resolution}
        if row not in rows:
            rows.append(row)
        next_start = candidates[index + 1][0] if index + 1 < len(candidates) else len(text)
        for shorthand in re.finditer(
                r'(?:^|[,;])\s*:(\d+)(?:-(\d+))?\b', text[end:next_start]):
            bound_spans.append((end + shorthand.start(), end + shorthand.end()))
            extra_start = int(shorthand.group(1))
            extra_end = int(shorthand.group(2)) if shorthand.group(2) else extra_start
            validate_plan_range(extra_start, extra_end, location=shorthand.group(0).lstrip(',; '))
            extra = dict(row, line_start=extra_start, line_end=extra_end)
            if extra not in rows:
                rows.append(extra)
    for number in re.finditer(r'(?<![\w.]):?\d+(?:-\d+)?(?![\w.])', text):
        if not any(start <= number.start() and number.end() <= end for start, end in bound_spans):
            raise ValueError(f'unparsed line range "{number.group(0)}"')
    return rows


def validate_plan_source_location(repo, entries, row):
    try:
        entry = entries[row['path']]
    except KeyError as error:
        raise ValueError(f'path is absent from pinned source "{row["path"]}"') from error
    body = repo.blob(entry)
    if (entry[0] not in ('100644', '100755') or body is OVERSIZED_BLOB or b'\0' in body):
        raise ValueError(f'path is opaque or oversized "{row["path"]}"')
    try:
        lines = split_lf_text(body.decode('utf-8'))
    except UnicodeDecodeError as error:
        raise ValueError(f'path is not UTF-8 "{row["path"]}"') from error
    location = f"{row['path']}:{row['line_start']}"
    if row['line_end'] != row['line_start']:
        location += f"-{row['line_end']}"
    validate_plan_range(row['line_start'], row['line_end'], len(lines), location)


def plan_field_refusal(cluster_id, field, error):
    name = field.capitalize()
    form = ('<path>[:<start>[-<end>]], ... (found by: <search>)' if field == 'sites'
            else '<path> - <reason>; <path> - <reason>' if field == 'excluded'
            else '<path> - <what fails today>')
    return ValueError(f'plan cluster {cluster_id} field {name}: {error}; expected {name}: {form}')


def reject_plan_artifact_collision(entries, label):
    name = f'r{label}-plan.md'
    if name in entries:
        raise ValueError('repository path collides with generated plan artifact: ' + name)


def plan_sections(raw):
    if not raw or len(raw) > PLAN_MAX_BYTES or b'\0' in raw:
        raise ValueError('plan snapshot is empty, opaque, or oversized')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as error:
        raise ValueError('plan snapshot is not UTF-8') from error
    headings = list(re.finditer(r'(?m)^##\s+(C-[A-Za-z0-9][A-Za-z0-9-]*)\b[^\n]*$', text))
    if not headings:
        raise ValueError('plan contains no parseable clusters')
    sections = {}
    for heading, following in zip(headings, headings[1:] + [None]):
        cluster_id = heading[1]
        if cluster_id in sections:
            raise ValueError('duplicate plan cluster identifier')
        start = heading.start()
        end = following.start() if following else len(text)
        fields = {}; current = None
        for line in split_lf_text(text[heading.end():end]):
            if not line.strip():
                continue
            field = re.match(r'^([A-Za-z][A-Za-z ]*):\s*(.*)$', line)
            if field:
                key = ' '.join(field.group(1).lower().split())
                if key in fields:
                    raise ValueError('duplicate plan cluster field: ' + key)
                fields[key] = field.group(2).strip(); current = key
            elif current is not None and (line[:1].isspace() or line.lstrip().startswith(('-', '*'))):
                fields[current] = (fields[current] + ' ' + line.strip()).strip()
            else:
                raise ValueError('unparsed plan cluster content: ' + cluster_id)
        sections[cluster_id] = (
            text[start:end], text.count('\n', 0, start) + 1,
            text.count('\n', 0, end) + int(text[end - 1:end] != '\n'), fields)
    return text[:headings[0].start()], sections


def parse_plan(raw, entries):
    _, sections = plan_sections(raw)
    clusters = []
    for cluster_id, (_, _, _, fields) in sections.items():
        required = {'findings', 'rule', 'sites', 'prediction'}
        if not required <= set(fields) or not any(key in fields for key in ('test', 'tests', 'regression')):
            raise ValueError('incomplete plan cluster: ' + cluster_id)
        path_rows = []
        for field_name in ('sites', 'test', 'tests', 'regression'):
            if field_name not in fields:
                continue
            field_text = fields[field_name]
            if field_name == 'sites':
                search = re.search(r'\(\s*found\s+by:', field_text, re.I)
                if search:
                    field_text = field_text[:search.start()].rstrip()
            else:
                # Only the leading test path is a location; the rest of the field is prose.
                field_text = re.match(r'(?:`[^`\n]+`\S*|\S+)?', field_text).group(0)
            try:
                resolved = plan_field_paths(field_text, entries)
                if not resolved:
                    raise ValueError(f'no resolvable path "{field_text}"')
            except ValueError as error:
                raise plan_field_refusal(cluster_id, field_name, error) from None
            for row in resolved:
                item = dict(row, field=field_name)
                if item not in path_rows:
                    path_rows.append(item)
        search_contract = plan_search_contract(fields['sites'])
        try:
            excluded = plan_excluded_paths(fields.get('excluded', ''))
        except ValueError as error:
            raise plan_field_refusal(cluster_id, 'excluded', error) from None
        clusters.append({'id': cluster_id, 'search_pattern': search_contract['pattern'],
                         'search_contract': search_contract, 'paths': path_rows,
                         'excluded': sorted(excluded)})
    return clusters


def plan_closure_paths(clusters, dependencies, changed):
    resolved = {row['path'] for cluster in clusters for row in cluster['paths']}
    closure = resolved & set(changed)
    for edge in dependencies:
        if edge['kind'] not in ('local-import', 'ambiguous-import'):
            continue
        if edge['source'] in resolved and edge['target'] in changed:
            closure.add(edge['target'])
        if edge['target'] in resolved and edge['source'] in changed:
            closure.add(edge['source'])
    return sorted(closure)


def plan_mentions_clusters(sections, cluster_ids, other_ids, other_paths):
    names = other_paths | {Path(path).name for path in other_paths}
    ids = '|'.join(re.escape(cluster_id) for cluster_id in other_ids)
    paths = '|'.join(re.escape(path) for path in sorted(names, key=lambda path: (-len(path), path)))
    return any(re.search(r'(?<![\w-])(?:' + ids + r')(?![\w-])', sections[cluster_id][0], re.I)
               or re.search(r'(?<![\w/.-])(?:\./)?(?:' + paths + r')(?![\w/-]|\.(?=\w))',
                            sections[cluster_id][0])
               for cluster_id in cluster_ids)


def plan_reuse_reference(session, label, raw, clusters, boundary, seat, evidence, seen=None):
    match = re.fullmatch(r'([0-9]+p)([2-9]|[1-9][0-9]+)', label)
    if match is None or len(clusters) < 2:
        return None
    root, generation = match.groups()
    number = int(generation) - 1
    previous_label = root + (str(number) if number > 1 else '')
    previous_name = f'r{previous_label}-evidence.manifest.json'
    try:
        prior, prior_hash = validated_manifest(
            session / previous_name, fresh=False, seen=seen, replay_plan_searches=False)
        if (prior['phase'] != 'plan' or prior['schema_version'] != 4
                or prior.get('unenforced_seats') or prior['mechanical_owner'] != seat
                or set(prior['assignments']) != {seat}
                or any(prior.get(key) != value for key, value in boundary.items())):
            return None
        previous_plan = prior['plan']
        previous = {cluster['id']: cluster for cluster in previous_plan['clusters']}
        old_prefix, old = plan_sections((session / previous_plan['artifact']).read_bytes())
        prefix, current = plan_sections(raw)
        if (prefix != old_prefix or list(old) != list(previous) or list(current) != list(old)
                or list(current) != [cluster['id'] for cluster in clusters]):
            return None
        if any(entry[3].get('interacts with', '').lower() not in ('none', 'none.')
               for entry in [*old.values(), *current.values()]):
            return None
        refreshed = [cluster['id'] for cluster in clusters
                     if current[cluster['id']][0] != old[cluster['id']][0]]
        carried = [cluster for cluster in clusters if cluster['id'] not in refreshed]
        if not refreshed or not carried:
            return None

        def comparable(cluster):
            return {**cluster, 'search_proof': {key: value for key, value in
                    cluster['search_proof'].items() if key != 'artifact'}}

        if any(comparable(cluster) != comparable(previous[cluster['id']]) for cluster in carried):
            return None

        def cluster_paths(group):
            group = list(group)
            return {path for cluster in group for path in cluster['search_proof']['paths']} | {
                row['path'] for cluster in group for row in cluster['paths']}

        affected = cluster_paths(cluster for cluster in clusters if cluster['id'] in refreshed)
        affected |= cluster_paths(previous[cluster_id] for cluster_id in refreshed)
        protected = cluster_paths(carried)
        carried_ids = [cluster['id'] for cluster in carried]
        if any(plan_mentions_clusters(sections, refreshed, carried_ids, protected)
               or plan_mentions_clusters(sections, carried_ids, refreshed, affected)
               for sections in (old, current)):
            return None
        neighbours = {}
        for edge in evidence['dependencies']:
            source, target = edge['source'], edge['target']
            neighbours.setdefault(source, set()).add(target)
            neighbours.setdefault(target, set()).add(source)
        connected = affected.copy()
        pending = list(connected)
        while pending:
            for path in neighbours.get(pending.pop(), ()):
                if path not in connected:
                    connected.add(path)
                    pending.append(path)
        if (connected & protected or any(row['path'] in connected | protected
                                        for row in evidence['unresolved_imports'])):
            return None

        hashes = validate_results(session, prior, prior_hash)
        result_path = session / f'r{previous_label}-{seat}.json'
        result_raw = attempt_module().private_bytes(result_path)
        if digest(result_raw) != hashes[result_path.name]:
            return None
        # Every prior objection must face the current reviewer. Ambiguous findings
        # make the whole plan fresh, including citations that span more than one cluster.
        for finding in json.loads(result_raw)['findings']:
            if finding['severity'] == 'P3':
                continue
            if finding['file'] == previous_plan['artifact']:
                if not any(old[cluster_id][1] <= finding['line_start']
                           <= finding['line_end'] <= old[cluster_id][2]
                           for cluster_id in refreshed):
                    return None
            elif finding['file'] not in affected:
                return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, UnicodeError):
        return None
    return {'manifest': previous_name, 'manifest_sha256': prior_hash,
            'results': hashes, 'clusters': carried_ids}


IMPORT_NAVIGATION_GUIDANCE = (
    'Trace an unresolved or aliased import when the changed export is in your assigned patch '
    'or when you need it to verify an assigned change. Other assignments use the same index.'
)


def markdown(data, total_limit=NAVIGATION_TOTAL_LIMIT):
    sections = []
    for section in ('symbols', 'call_sites', 'related_tests', 'unresolved_imports', 'gates', 'instructions'):
        rows = data[section]
        label = ('Unresolved or aliased imports'
                 if section == 'unresolved_imports'
                 else section.replace('_', ' ').title())
        sections.append((label, rows, digest(encoded(rows)), []))

    def packet():
        lines = ['# Evidence navigation index', '',
                 'Verify claims in the assigned source. Follow the prompt for additional readable evidence.']
        for label, rows, row_hash, selected in sections:
            lines.extend(['', label + ':'])
            if label == 'Unresolved or aliased imports' and rows:
                lines.append(IMPORT_NAVIGATION_GUIDANCE)
            lines.extend(selected)
            lines.append(f'Omitted: {len(rows) - len(selected)}; complete list SHA-256: {row_hash}.')
        lines.extend(['', *data['limitations']])
        return ('\n'.join(lines) + '\n').encode()

    result = packet()
    if len(result) > total_limit:
        raise ValueError('navigation packet exceeds byte limit')
    for _, rows, _, selected in sections:
        for row in rows[:12]:
            rendered = json.dumps(row, sort_keys=True, ensure_ascii=True)
            if len(rendered.encode()) > NAVIGATION_ROW_LIMIT:
                continue
            selected.append('- ' + rendered)
            candidate = packet()
            if len(candidate) > total_limit:
                selected.pop()
                continue
            result = candidate
    return result


def numeric_panel_binding(session, label, roster, number, minimum, panel):
    if (type(number) is not int or number < 1 or str(number) != label
            or type(minimum) is not int or minimum < 1):
        raise ValueError('invalid numeric round or minimum')
    rows = roster.get('seats') if isinstance(roster, dict) else None
    if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
            or any(not SAFE_NAME.fullmatch(str(row.get('seat', ''))) for row in rows)
            or len({row['seat'] for row in rows}) != len(rows)):
        raise ValueError('invalid numeric roster')
    core = [row for row in rows if not row.get('extra')]
    launched = [row for row in rows if not row.get('extra') or row.get('round') == number]
    if not any(row.get('adapter') == 'cursor-sdk' for row in launched):
        raise ValueError('numeric evidence requires cursor-sdk')
    if len(core) < 3:
        raise ValueError('numeric panel requires at least three core seats')
    if any(row.get('mode') for row in launched):
        raise ValueError('cursor-sdk numeric extra mode is unsupported')
    panel = Path(panel)
    if panel.parent.resolve() != session or panel.name != f'r{label}-panel.tsv':
        raise ValueError('numeric panel must be its exact session artifact')
    raw = attempt_module().private_bytes(panel)
    text = raw.decode('utf-8')
    if '\r' in text or '\0' in text:
        raise ValueError('invalid numeric panel text')
    assignments = []
    for line in text.splitlines():
        columns = line.split('\t')
        if len(columns) != 3 or any(not value for value in columns):
            raise ValueError('numeric panel needs seat, lens and emphasis')
        assignments.append(tuple(columns))
    if [row[0] for row in assignments] != [row['seat'] for row in launched]:
        raise ValueError('numeric panel does not match its ordered launched seats')
    return {'round': number, 'min_rounds': minimum, 'panel': panel.name,
            'panel_sha256': digest(raw), 'launched_seats': [row[0] for row in assignments]}, assignments, raw


def assignments(args, roster):
    if not isinstance(roster, dict) or not isinstance(roster.get('seats'), list) or any(not isinstance(s, dict) for s in roster['seats']):
        raise ValueError('invalid roster shape')
    seats = [s['seat'] for s in roster['seats'] if not s.get('extra')]
    if not seats or len(set(seats)) != len(seats) or any(not SAFE_NAME.fullmatch(s) for s in seats):
        raise ValueError('invalid core roster')
    if args.phase == 'numeric':
        if args.assignment or args.full_seat:
            raise ValueError('numeric assignments come only from the bound panel')
        _, rows, _ = numeric_panel_binding(
            Path(args.session).resolve(), args.label, roster, args.numeric_round,
            args.numeric_min_rounds, args.numeric_panel)
        return {seat: lens for seat, lens, _ in rows}, seats[0]
    chosen = {}
    for assignment in args.assignment:
        seat, sep, bundle = assignment.partition('=')
        if not sep or seat not in seats or not bundle:
            raise ValueError('invalid assignment')
        values = chosen.get(seat, '').split('+') if seat in chosen else []
        values.extend(bundle.split('+'))
        chosen[seat] = '+'.join(dict.fromkeys(values))
    if not chosen and args.phase == 'plan':
        raise ValueError('plan panel requires explicit canonical assignments')
    if not chosen:
        chosen = {s: 'simplicity' if args.phase == 'discovery' else 'unassigned' for s in seats}
    if args.phase not in ('repair', 'plan') and set(chosen) != set(seats):
        raise ValueError('panel assignments must include every core seat')
    owner = args.full_seat
    chosen = {s: chosen[s] for s in seats if s in chosen}
    validate_assignment_topology(chosen, seats, args.phase)
    bundles = phase_bundles(args.phase)
    regression_owner = next((s for s, b in chosen.items() if bundles[-1] in b.split('+')), None)
    if args.phase == 'plan':
        regression_owner = next((s for s, b in chosen.items() if PLAN_BUNDLES[0] in b.split('+')), None)
    if args.phase in ('risk', 'verification', 'plan') and owner is not None and owner != regression_owner:
        raise ValueError('full seat conflicts with regression bundle owner')
    if owner is None:
        owner = regression_owner
        if args.phase in ('discovery', 'repair'):
            owner = next(iter(chosen))
    if owner is not None and owner not in chosen:
        raise ValueError('full seat must be assigned')
    if args.phase == 'repair' and len(chosen) != 1:
        raise ValueError('repair requires exactly one full seat')
    return chosen, owner


def bundle_coverage(chosen, bundles=BUNDLES):
    return set(b for value in chosen.values() for b in value.split('+')) == set(bundles)


def single_seat_plan(chosen):
    """A one-seat plan panel is one plan-completeness seat that owns every cluster."""
    return list(chosen.values()) == [PLAN_BUNDLES[0]]


def canonical_bundle_topology(seats, bundles=BUNDLES):
    if len(seats) < 3:
        return None
    if tuple(bundles) == PLAN_BUNDLES:
        if len(seats) == 3:
            return {seats[0]: PLAN_BUNDLES[0] + '+' + PLAN_BUNDLES[3],
                    seats[1]: PLAN_BUNDLES[1], seats[2]: PLAN_BUNDLES[2]}
        topology = [[PLAN_BUNDLES[index]] for index in range(4)]
        topology.extend([[PLAN_BUNDLES[1 + (index - 4) % 3]]
                         for index in range(4, len(seats))])
        return {seat: '+'.join(values) for seat, values in zip(seats, topology)}
    topology = [[bundles[index % len(bundles)]] for index in range(len(seats))]
    if len(seats) == 3:
        topology[0].append(bundles[3])
    return {seat: '+'.join(values) for seat, values in zip(seats, topology)}


def validate_assignment_topology(chosen, seats, phase):
    if phase == 'repair':
        return
    if phase == 'plan':
        expected = canonical_bundle_topology(seats, PLAN_BUNDLES)
        if single_seat_plan(chosen) or chosen == expected:
            return
        panel = ' '.join(seat + '=' + bundle for seat, bundle in (expected or {}).items())
        raise ValueError('plan assignment does not match canonical seat topology; expected '
                         + (panel + ' or ' if panel else '') + 'one <seat>=' + PLAN_BUNDLES[0])
    if len(seats) < 3:
        raise ValueError('review panel requires at least three core seats')
    if phase == 'numeric':
        return
    if phase == 'discovery':
        if chosen != {seat: 'simplicity' for seat in seats}:
            raise ValueError('invalid discovery seat topology')
        return
    if set(chosen.values()) == {'unassigned'}:
        return
    if chosen != canonical_bundle_topology(seats, phase_bundles(phase)):
        raise ValueError('risk bundle assignment does not match canonical seat topology')


instruction_directories = repo_instructions.instruction_directories
instruction_owner_and_rank = repo_instructions.instruction_owner_and_rank
allowed_instruction_paths = repo_instructions.allowed_instruction_paths
selected_instruction_paths = repo_instructions.selected_instruction_paths


def read_snapshot_instruction(repo, entries, name):
    current = name
    seen = set()
    ancestor_error = 'redirected repository instruction ancestor: ' + name
    error = 'applicable instruction file is not readable text: ' + name

    def check_dir(rel):
        if entries.get(rel, (None,))[0] == '120000':
            raise ValueError(ancestor_error)
        if rel in entries or not any(key.startswith(rel + '/') for key in entries):
            raise ValueError(error)

    for _ in range(16):
        if repo_instructions.has_snapshot_symlinked_ancestor(entries, current):
            raise ValueError(ancestor_error)
        entry = entries.get(current)
        if entry is None:
            raise ValueError(error)
        mode = entry[0]
        if mode == '120000':
            if entry[1] not in repo.blob_cache:
                repo.preload({current: entry})
            raw_target = repo.blob(entry)
            if raw_target is OVERSIZED_BLOB:
                raise ValueError(error)
            target = repo_instructions.decode_instruction_bytes(raw_target, error)
            seen.add(current)
            current = repo_instructions.resolve_relative_symlink_target(
                current, target, check_dir, error)
            if current in seen:
                raise ValueError(error)
            continue
        if mode not in ('100644', '100755'):
            raise ValueError(error)
        if entry[1] not in repo.blob_cache:
            repo.preload({current: entry})
        raw = repo.blob(entry)
        if raw is OVERSIZED_BLOB or len(raw) > 2_000_000:
            raise ValueError(error)
        return raw
    raise ValueError(error)


def instruction_coverage_paths(evidence, changed, clusters=None):
    paths = set(changed)
    paths.update(hunk['path'] for hunk in evidence.get('source_context_hunks', []))
    for field in ('symbols', 'call_sites', 'related_tests', 'unresolved_imports', 'gates'):
        paths.update(row['path'] for row in evidence.get(field, []) if isinstance(row, dict))
    for edge in evidence.get('dependencies', []):
        if isinstance(edge, dict):
            paths.update(edge.get(key) for key in ('source', 'target') if edge.get(key))
    paths.update(row['path'] for cluster in clusters or [] for row in cluster['paths'])
    return sorted(paths)


def instructions(repo, snapshot, paths, worktree=True):
    entries = repo.entries(snapshot)
    wanted = selected_instruction_paths(
        paths, (lambda name: os.path.lexists(repo.root / name)) if worktree else entries.__contains__)
    rows = []; packet = []; seen_by_owner = set()
    if not worktree:
        missing = {name: entries[name] for name in wanted if entries[name][1] not in repo.blob_cache}
        if missing:
            repo.preload(missing)
    for name in wanted:
        raw = (repo_instructions.read_worktree_instruction(repo.root, name) if worktree
               else read_snapshot_instruction(repo, entries, name))
        if raw is None:
            continue
        text = repo_instructions.decode_instruction_bytes(
            raw, 'applicable instruction file is not readable text: ' + name)
        sha = digest(raw)
        owner, _, _ = instruction_owner_and_rank(name)
        owner_key = (owner.as_posix(), sha)
        if owner_key in seen_by_owner:
            continue
        seen_by_owner.add(owner_key)
        rows.append({'path': name, 'sha256': sha})
        packet.append('# ' + name + '\n\n' + text.rstrip() + '\n')
    return rows, ('\n'.join(packet)).encode()


def is_prose_path(path):
    return Path(path).suffix.lower() in {
        '.adoc', '.asc', '.markdown', '.md', '.mdx', '.org', '.rst', '.text', '.txt'}


def components_for(patches, dependencies, chosen, owner, findings=None, prior_owners=None):
    changed = set(patches)
    parents = {path: path for path in changed}
    def leader(path):
        while parents[path] != path:
            parents[path] = parents[parents[path]]; path = parents[path]
        return path
    def join(source, target):
        left, right = leader(source), leader(target)
        parents[max(left, right)] = min(left, right)
    edges = [{'source': source, 'target': target, 'kind': kind}
             for source, target, kind in sorted({
                 (edge['source'], edge['target'], edge['kind']) for edge in dependencies})]
    production = {path for path in changed if not is_test_path(path) and not is_prose_path(path)}
    for edge in edges:
        if (edge['kind'] in ('local-import', 'ambiguous-import')
                and edge['source'] in production
                and edge['target'] in production):
            join(edge['source'], edge['target'])
    for test in sorted(path for path in changed if is_test_path(path)):
        targets = {edge['target'] for edge in edges
                   if edge['source'] == test
                   and edge['kind'] in ('local-import', 'ambiguous-import', 'related-test')
                   and edge['target'] in production}
        if len(targets) == 1:
            join(test, next(iter(targets)))
    groups = {}
    for path in sorted(changed):
        groups.setdefault(leader(path), []).append(path)
    specialists = [seat for seat in chosen if seat != owner]
    loads = {seat: 0 for seat in specialists}; result = []
    for root, files in groups.items():
        files = sorted(files)
        component_edges = [edge for edge in edges
                           if edge['source'] in files or edge['target'] in files]
        boundary = sorted(set(files) | {edge[key] for edge in component_edges
                                       for key in ('source', 'target')})
        result.append({'id': digest(encoded(files)), 'files': files, 'boundary': boundary,
                       'edges': component_edges,
                       'words': sum(len(patches[p].split()) for p in files), 'specialists': [],
                       'prior_owners': [], 'full_state_owner': owner})
    for component in sorted(result, key=lambda c: (-c['words'], c['files'])):
        if prior_owners is not None:
            prior = sorted({s for s in prior_owners.get(component['id'], []) if s in chosen})
        else:
            prior = sorted({s for finding in (findings or []) if finding['file'] in component['boundary']
                            for s in finding['owners'] if s in chosen})
        component['prior_owners'] = prior
        targets = [s for s in specialists if s in prior]
        if not targets and specialists:
            targets = [min(specialists, key=lambda s: loads[s])]
        component['specialists'] = targets
        for seat in targets:
            loads[seat] += component['words']
    if result:
        smallest = min(result, key=lambda c: (c['words'], c['files']))
        for seat in specialists:
            if not any(seat in c['specialists'] for c in result):
                smallest['specialists'].append(seat)
    return sorted(result, key=lambda c: c['files'])


def family_context_budget(family, roster):
    """The context one chain family may fill, from its roster row or else the Codex catalog."""
    if family in ('sonnet', 'opus'):
        return context_budget.seat_budget_tokens('claude', family)
    if family in ('hydrogen', 'neon'):
        return context_budget.seat_budget_tokens('agy', family)
    row = next((row for row in roster['seats'] if roster_family(row) == family), None)
    if row is not None:
        return context_budget.seat_budget_tokens(row.get('adapter'), row.get('model'))
    try:
        listed, error = codex_catalog(codex_catalog_path())
        picked = None if error else select_codex_family(listed, family)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return context_budget.seat_budget_tokens('codex', picked[0]) if picked else None


def chain_context_floor(session, roster, owner_budget):
    """The least context any seat on the replacement chain may fill. A share carries any seat's
    assignment after a replacement, so it must fit the smallest window; unknown windows are left out."""
    try:
        chain = read_json(session / 'panel-request.json').get('chain')
    except (OSError, ValueError, AttributeError):
        chain = None
    if not isinstance(chain, list) or any(not isinstance(family, str) for family in chain):
        chain = list(WORKHORSE_CHAIN)
    budgets = [owner_budget] + [budget for budget in (
        family_context_budget(family, roster) for family in chain) if budget]
    return min(budgets)


def patch_chunk_sizes(size, raw_limit=PATCH_CHUNK_RAW_LIMIT):
    full, rest = divmod(size, raw_limit)
    return [raw_limit] * full + ([rest] if rest else [])


def component_context_costs(components, patches, packet, raw_limit=PATCH_CHUNK_RAW_LIMIT):
    """Tokens each component adds to a seat that holds it: its patch reads and the required source
    segments that prove it, shared among the components of a range. Source packets are not
    attributed: every share has its own, which the caller reserves."""
    cost = {component['id']: 0.0 for component in components}
    for component in components:
        size = sum(len(patches[path]) for path in component['files'])
        cost[component['id']] += sum(
            context_budget.read_tokens(chunk, 'patch')
            for chunk in patch_chunk_sizes(size, raw_limit))
    for row in packet['required_source_ranges']:
        segments = sum(context_budget.read_tokens(segment['raw_bytes'], 'segment')
                       for segment in row['segments'])
        for component_id in row['component_ids']:
            cost[component_id] += segments / len(row['component_ids'])
    for shard in packet['shards']:
        if shard.get('compact'):
            ids = {component_id for row in shard['ranges'] for component_id in row['component_ids']}
            for component_id in ids:
                cost[component_id] += context_budget.read_tokens(shard['bytes'], 'packet') / len(ids)
    return cost


def pack_capacity_shares(components, costs, mechanical, capacity):
    """First-fit-decreasing packing of components into the fewest shares of at most `capacity`
    tokens. A component prefers the first fitting share that already holds a boundary neighbour;
    mechanical files fill the lightest share. Returns [(component ids, extra paths)] or the
    component whose own cost exceeds `capacity`."""
    owner_of = {path: component['id'] for component in components for path in component['files']}
    neighbours = {component['id']: {owner_of[path] for path in component['boundary']
                                    if path in owner_of} - {component['id']}
                  for component in components}
    bins = []
    for component in sorted(components, key=lambda c: (-costs[c['id']], c['files'])):
        cost = costs[component['id']]
        if cost > capacity:
            return component
        fitting = [row for row in bins if row['used'] + cost <= capacity]
        near = [row for row in fitting if row['ids'] & neighbours[component['id']]]
        row = (near or fitting or [None])[0]
        if row is None:
            row = {'ids': set(), 'paths': [], 'used': 0.0}
            bins.append(row)
        row['ids'].add(component['id'])
        row['used'] += cost
    for path, cost in mechanical:
        row = min(bins, key=lambda value: value['used'], default=None)
        if row is None or row['used'] + cost > capacity:
            row = {'ids': set(), 'paths': [], 'used': 0.0}
            bins.append(row)
        row['paths'].append(path)
        row['used'] += cost
    return [(row['ids'], row['paths']) for row in bins]


class ContextCapacityError(ValueError):
    def __init__(self, message, repack=False, delta_source=None):
        super().__init__(message)
        self.repack = repack
        self.delta_source = delta_source


def context_capacity_refusal(seat, projected, budget, files, cost=None, repack=False,
                             delta_source=None):
    """Refuse an assignment no seat on the chain can hold, naming what cannot be split further."""
    PREPARE_PROGRESS['refusals'] = [{
        'seat': seat, 'kind': 'context-capacity', 'budget_tokens': budget,
        'projected_tokens': projected, 'files': files}]
    detail = (f'; {", ".join(files)} alone needs ~{cost} tokens and cannot be split'
              if cost is not None else '')
    raise ContextCapacityError(
        f'seat {seat} needs ~{projected} tokens of context before review, over {budget}{detail}',
        repack, delta_source)


def split_full_state_owner(session, roster, owner, scope, components, patches, categories,
                           patch_set, measure, instruction_bytes=0, specialist_costs=None,
                           force_measure=False, reuse_patch_navigation=False):
    """(shares, budget) when the full-state owner's assignment would overflow the least context any
    seat on its replacement chain may fill, else (None, None): the owner's components and mechanical
    files packed into the fewest capacity shares. `measure` plans the owner's source context.
    A model whose window is unknown is never split, as the launch check never refuses it."""
    owner_budget = context_budget.seat_budget_tokens(scope['adapter'], scope.get('model'))
    if owner_budget is None or not components:
        return None, None
    budget = chain_context_floor(session, roster, owner_budget)
    if reuse_patch_navigation:
        groups = {}
        for component in components:
            groups.setdefault(component['specialists'][0], []).append(component)
        shares = [{'components': [component['id'] for component in group],
                   'paths': sorted(path for component in group for path in component['files'])}
                  for group in groups.values()]
        raw_limit, _ = patch_chunk_limits(scope['adapter'])
        mechanical = sorted(
            (path, sum(context_budget.read_tokens(chunk, 'patch')
                       for chunk in patch_chunk_sizes(len(patch), raw_limit)))
            for path, patch in patches.items() if categories[path] != 'semantic')
        capacity = budget - context_budget.fixed_context_tokens(instruction_bytes)
        shares.extend({'components': [], 'paths': sorted(paths)} for _, paths in
                      pack_capacity_shares([], {}, mechanical, capacity))
        return (shares, budget) if len(shares) > 1 else (None, None)
    patch_tokens = scope['patch_bytes'] / context_budget.READ_BYTES_PER_TOKEN
    extra_tokens = context_budget.extra_instruction_tokens(instruction_bytes)
    if not force_measure and (patch_tokens + extra_tokens) * 100 <= budget * SHARE_MEASURE_PERCENT:
        return None, None
    prepare_stage('context-budget')
    packet = measure()['seats'][owner]
    projected = context_budget.projected_context_tokens(
        patch_read_sizes(scope, patch_set), [shard['bytes'] for shard in packet['shards']],
        [segment['raw_bytes'] for row in packet['required_source_ranges']
         for segment in row['segments']],
        instruction_bytes=instruction_bytes)
    if projected <= budget:
        return None, None
    if specialist_costs is not None:
        groups = {}
        for component in components:
            specialist = component['specialists'][0]
            groups.setdefault(specialist, []).append(component)
        if len(groups) > 1:
            weights = specialist_costs()
            paths = {seat: [path for component in group for path in component['files']]
                     for seat, group in groups.items()}
            mechanical = (path for path in patches if categories[path] != 'semantic')
            for path in sorted(mechanical, key=lambda name: (-len(patches[name]), name)):
                seat = min(groups, key=lambda name: (weights[name], name))
                paths[seat].append(path)
                weights[seat] += sum(context_budget.read_tokens(chunk, 'patch')
                                     for chunk in patch_chunk_sizes(len(patches[path]),
                                                                   PATCH_CHUNK_RAW_LIMIT))
            return [{'components': [component['id'] for component in group],
                     'paths': sorted(paths[seat])} for seat, group in groups.items()], budget
    percent = 100 + context_budget.PROJECTION_HEADROOM_PERCENT
    shard_limit = source_context_limit(scope.get('adapter'))
    chunk_raw_limit, _ = patch_chunk_limits(scope.get('adapter'))
    # Each share is an integration seat with up to three full source packets of its own.
    packets = 3 * context_budget.read_tokens(shard_limit, 'packet')
    capacity = budget * 100 / percent - context_budget.fixed_context_tokens(instruction_bytes) - packets
    costs = component_context_costs(components, patches, packet, chunk_raw_limit)
    mechanical = sorted(
        (path, sum(context_budget.read_tokens(chunk, 'patch')
                   for chunk in patch_chunk_sizes(len(patch), chunk_raw_limit)))
        for path, patch in patches.items() if categories[path] != 'semantic')
    packed = pack_capacity_shares(components, costs, mechanical, capacity)
    if isinstance(packed, dict):
        context_capacity_refusal(owner, projected, budget, packed['files'],
                                 math.ceil(costs[packed['id']]))
    if len(packed) < 2:
        return None, None
    by_id = {component['id']: component for component in components}
    shares = []
    for ids, extra in packed:
        files = {path for component_id in ids for path in by_id[component_id]['files']}
        shares.append({
            'components': [component['id'] for component in components if component['id'] in ids],
            'paths': sorted(files | set(extra))})
    return shares, budget


def apply_capacity_shares(session, prefix, owner, scopes, patches, shares):
    """Replace a logical assignment with one assignment per share, each holding the
    patches of its own paths. Returns the new scopes, their patch bodies and patch artifacts."""
    owner_scope = scopes[owner]
    result = {}
    bodies = {}
    artifacts = {}
    for seat, assignment in scopes.items():
        if seat != owner:
            result[seat] = assignment
            continue
        for index, share in enumerate(shares, 1):
            name = f'{owner}-s{index}'
            body = b''.join(patches[path] for path in share['paths'])
            artifacts[f'{prefix}-{name}.patch'] = body
            bodies[name] = body
            result[name] = {
                key: value for key, value in owner_scope.items()
                if key in ('bundle', 'bundles', 'adapter', 'model', 'emphasis')}
            result[name].update(
                scope='share', full_state=False, components=share['components'],
                patch=str(session / f'{prefix}-{name}.patch'), patch_sha256=digest(body),
                patch_bytes=len(body), patch_lines=len(split_lf_lines(body)),
                share_of=owner, share_paths=share['paths'])
    return result, bodies, artifacts


def bisect_capacity_paths(paths, components, patches):
    """Keep components whole where possible, splitting a single oversized component by path."""
    groups = [sorted(set(paths) & set(component['files'])) for component in components]
    groups = [group for group in groups if group]
    grouped = {path for group in groups for path in group}
    groups.extend([path] for path in paths if path not in grouped)
    if len(groups) == 1:
        groups = [[path] for path in paths]
    if len(groups) < 2:
        return None
    weights = [sum(len(patches[path]) for path in group) for group in groups]
    prefix = 0
    total = sum(weights)
    cuts = []
    for index, weight in enumerate(weights[:-1], 1):
        prefix += weight
        cuts.append((abs(total - 2 * prefix), index))
    _, cut = min(cuts)
    result = []
    for portion in (groups[:cut], groups[cut:]):
        claims = {path for group in portion for path in group}
        result.append({'paths': sorted(claims), 'components': [component['id']
                       for component in components if claims.intersection(component['files'])]})
    return result


def partition_interfaces(primary, logical_paths, components, historical=None):
    """For each owned component, bind opposite endpoints of every dependency across this cut."""
    primary = set(primary)
    outside = set(logical_paths) - primary
    interfaces = {}
    for component in components:
        owned = primary.intersection(component['files'])
        if not owned:
            continue
        peers = set()
        for edge in component['edges'] if historical is None else historical:
            if edge['source'] in owned and edge['target'] in outside:
                peers.add(edge['target'])
            if edge['target'] in owned and edge['source'] in outside:
                peers.add(edge['source'])
        if peers:
            interfaces[component['id']] = sorted(peers)
    return interfaces


def historical_partition_edges(repo, base_tree, paths, current_edges):
    """Find base-only imports between changed paths that can be divided across proof runs."""
    entries = repo.entries(base_tree)
    selected = {path: entries[path] for path in paths if path in entries and is_source_file(path)
                and entries[path][0] in ('100644', '100755')}
    existing = {(edge['source'], edge['target']) for edge in current_edges
                if edge['kind'] in ('local-import', 'ambiguous-import')}
    configs = source_base_urls(repo, entries)
    cache = {}
    removed = set()
    for path, raw in repo.iter_blobs(selected):
        if raw is OVERSIZED_BLOB or b'\0' in raw:
            raise ValueError('historical partition dependency cannot be represented: ' + path)
        try:
            lines = split_lf_text(raw.decode('utf-8'))
        except UnicodeDecodeError as error:
            raise ValueError('historical partition dependency cannot be represented: ' + path) from error
        if Path(path).suffix.lower() == '.rs':
            targets = {target for binding in rust_import_bindings(path, lines, entries, repo)
                       for target in binding['candidate_targets']}
        else:
            applicable, _ = (source_configs_for_path(path, configs, entries, repo, cache)
                             if is_ts_js_path(path) else ([], False))
            targets = {target for ref in import_references(path, lines)
                       for target in resolve_import_candidates(path, ref, entries, applicable)}
        removed.update((path, target) for target in targets if target in selected and target != path
                       and (path, target) not in existing)
    return [{'source': source, 'target': target} for source, target in sorted(removed)]


def plan_cluster_assignments(chosen, owner, clusters):
    specialists = [seat for seat in chosen if seat != owner]
    assigned = {seat: [] for seat in chosen}
    assigned[owner] = [cluster['id'] for cluster in clusters]
    for index, cluster in enumerate(clusters if specialists else []):
        assigned[specialists[index % len(specialists)]].append(cluster['id'])
    return assigned


def split_plan_cluster_assignments(chosen, owner, clusters):
    delta = plan_cluster_assignments(chosen, owner, clusters)
    proof = {seat: list(cluster_ids) for seat, cluster_ids in delta.items()}
    delta[owner] = []
    specialists = [seat for seat in chosen if seat != owner]
    for index, seat in enumerate(specialists):
        if not proof[seat]:
            proof[seat] = [clusters[index % len(clusters)]['id']]
    return proof, delta


def plan_delta_paths(chosen, owner, clusters, delta_assignments, dependencies, changed):
    specialists = [seat for seat in chosen if seat != owner]
    closure_by_cluster = {
        cluster['id']: set(plan_closure_paths([cluster], dependencies, changed))
        for cluster in clusters
    }
    result = {seat: [] for seat in chosen}
    for path in sorted(changed):
        candidates = [seat for seat in specialists
                      if any(path in closure_by_cluster[cluster_id]
                             for cluster_id in delta_assignments[seat])]
        if candidates:
            target = min(candidates, key=lambda seat: (
                sum(len(changed[value].split()) for value in result[seat]),
                specialists.index(seat)))
            result[target].append(path)
    return result


def plan_components_for(patches, dependencies, chosen, owner, clusters, routed=True,
                        cluster_assignments=None):
    components = components_for(patches, dependencies, chosen, owner)
    if not routed or len(chosen) == 1:
        specialists = [seat for seat in chosen if seat != owner]
        required = {row['path'] for cluster in clusters for row in cluster['paths']}
        for component in components:
            component['specialists'] = specialists.copy()
            component['prior_owners'] = []
            component['boundary'] = sorted(set(component['boundary']) | required)
        return components
    split_contract = cluster_assignments is not None
    assigned = cluster_assignments or plan_cluster_assignments(chosen, owner, clusters)
    specialist_order = [seat for seat in chosen if seat != owner]
    changed = set(patches)
    cluster_paths = {
        cluster['id']: set(plan_closure_paths([cluster], dependencies, changed))
        for cluster in clusters
    }
    routed_components = []
    for component in components:
        ids = [cluster['id'] for cluster in clusters
               if set(component['files']) & cluster_paths[cluster['id']]]
        cluster_owner = {cluster_id: seat for seat in specialist_order
                         for cluster_id in assigned[seat]}
        owners = [seat for seat in specialist_order
                  if any(cluster_id in assigned[seat] for cluster_id in ids)]
        files_by_owner = {seat: [] for seat in owners}
        if not split_contract:
            for path in component['files']:
                candidates = [cluster_owner[cluster_id] for cluster_id in ids
                              if path in cluster_paths[cluster_id]]
                candidates = [seat for seat in owners if seat in candidates]
                if candidates:
                    target = min(candidates, key=lambda seat: (
                        sum(len(patches[value].split()) for value in files_by_owner[seat]),
                        specialist_order.index(seat)))
                    files_by_owner[target].append(path)
        for seat in owners:
            owned_ids = [cluster_id for cluster_id in ids if cluster_id in assigned[seat]]
            if split_contract:
                files = sorted(path for path in component['files']
                               if any(path in cluster_paths[cluster_id] for cluster_id in owned_ids))
            else:
                if not files_by_owner[seat]:
                    candidates = sorted(path for cluster_id in owned_ids
                                        for path in set(component['files']) & cluster_paths[cluster_id])
                    if candidates:
                        files_by_owner[seat].append(candidates[0])
                files = sorted(set(files_by_owner[seat]))
            if not files:
                continue
            required = {row['path'] for cluster in clusters if cluster['id'] in owned_ids
                        for row in cluster['paths']}
            edges = [edge for edge in component['edges']
                     if edge['source'] in files or edge['target'] in files]
            boundary = set(files) | required
            boundary.update(edge[key] for edge in edges for key in ('source', 'target'))
            routed_components.append({
                'id': digest(encoded({'files': files, 'specialist': seat,
                                      'clusters': owned_ids})),
                'files': files,
                'boundary': sorted(boundary),
                'edges': edges,
                'words': sum(len(patches[path].split()) for path in files),
                'specialists': [seat],
                'prior_owners': [],
                'full_state_owner': owner,
            })
    return sorted(routed_components, key=lambda component: component['files'])


def hunk_binding(component_ids, component_by_id, hunks_by_path):
    return digest(encoded([
        {'component_id': component_id,
         'hunk_sha256': sorted(value for path in component_by_id[component_id]['files']
                               for value in hunks_by_path.get(path, []))}
        for component_id in sorted(component_ids)
    ]))


def plan_mandatory_source_windows(manifest, packet):
    """Cluster source windows the seat opens itself, in the order the prompt lists them.

    Every cited cluster row is either delivered as a prepared segment or a packet entry, or
    falls inside one of these windows, so reading them all closes the cluster obligation.
    """
    if manifest.get('phase') != 'plan':
        return []
    return list(packet.get('mandatory_source_windows') or [])


def merge_repository_windows(ranges, line_limit=READ_LINES, bridge_gaps=True):
    by_path = {}
    for path, start, end in ranges:
        by_path.setdefault(path, []).append((start, end))
    result = []
    for path, values in sorted(by_path.items()):
        union = []
        for start, end in sorted(values):
            if union and start <= union[-1][1] + 1:
                union[-1] = (union[-1][0], max(union[-1][1], end))
            else:
                union.append((start, end))
        windows = []
        for start, end in union:
            while start <= end:
                windows.append((start, min(end, start + line_limit - 1)))
                start += line_limit
        merged = []
        for start, end in windows:
            if bridge_gaps and merged and end - merged[-1][0] + 1 <= line_limit:
                merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        result.extend((path, start, end) for start, end in merged)
    return result


def plan_source_requirements(assignment, plan_clusters):
    assigned = set(assignment.get('plan_clusters', []))
    return [row for cluster in plan_clusters or [] if cluster['id'] in assigned
            for row in cluster['paths']]


def uncovered_plan_ranges(assignment, plan_clusters, delivered):
    missing = []
    for required in plan_source_requirements(assignment, plan_clusters):
        matching = [row for row in delivered if row['path'] == required['path']]
        if required['line_start'] is None:
            if not matching:
                missing.append((required['path'], 1, 1))
            continue
        intervals = [(required['line_start'], required['line_end'])]
        for row in sorted(matching, key=lambda value: (value['line_start'], value['line_end'])):
            remaining = []
            for start, end in intervals:
                if row['line_end'] < start or row['line_start'] > end:
                    remaining.append((start, end))
                    continue
                if start < row['line_start']:
                    remaining.append((start, row['line_start'] - 1))
                if row['line_end'] < end:
                    remaining.append((row['line_end'] + 1, end))
            intervals = remaining
        missing.extend((required['path'], start, end) for start, end in intervals)
    return missing


def mandatory_repository_windows(assignment, plan_clusters, delivered):
    return merge_repository_windows(
        uncovered_plan_ranges(assignment, plan_clusters, delivered),
        read_line_limit(assignment['adapter']))


def published_mandatory_windows(assignment, plan_clusters, delivered):
    """The cluster source windows a plan seat opens itself, as published manifest rows."""
    if not plan_clusters:
        return []
    return [{'path': path, 'line_start': start, 'line_end': end}
            for path, start, end in mandatory_repository_windows(
                assignment, plan_clusters, delivered)]


def repository_window_rows(windows):
    return [{'path': path, 'line_start': start, 'line_end': end} for path, start, end in windows]


def repository_target_brief(target):
    if target is None:
        return None
    return {'path': target['path'], 'line_start': target['line_start'],
            'line_end': target['line_end']}


def format_capacity_refusal(seat, limit, count, target, windows):
    if target is None:
        target_text = 'none'
    else:
        target_text = '%s:%d-%d' % (target['path'], target['line_start'], target['line_end'])
    if windows:
        window_text = ';'.join('%s:%d-%d' % (row['path'], row['line_start'], row['line_end'])
                               for row in windows)
    else:
        window_text = 'none'
    return ('mandatory source reads exceed repository capacity: %s limit=%d count=%d '
            'target=%s windows=%s' % (seat, limit, count, target_text, window_text))


def format_proof_refusal(seat, limit, count, target, windows, partitions):
    text = format_capacity_refusal(seat, limit, count, target, windows).replace(
        'mandatory source reads exceed repository capacity',
        'proof reads exceed repository capacity', 1)
    rendered = ';'.join(','.join(partition['paths']) + ':' + str(partition['reads'])
                        for partition in partitions)
    return text + ' partitions=' + (rendered or 'none')


def seat_assigned_files(assignment, components):
    if assignment.get('full_state'):
        return {path for component in components for path in component['files']}
    ids = set(assignment.get('components') or [])
    files = {path for component in components if component['id'] in ids
             for path in component['files']}
    return files & set(assignment['share_paths']) if 'share_paths' in assignment else files


def source_components_for_assignment(assignment, components):
    selected = set(assignment['components'])
    result = [component for component in components if component['id'] in selected]
    if 'share_paths' not in assignment:
        return result
    primary = set(assignment['share_paths'])
    interfaces = assignment.get('partition_interfaces', {})
    historical = assignment.get('historical_partition_interfaces', {})
    for index, component in enumerate(result):
        files = set(component['files'])
        peers = interfaces.get(component['id'], [])
        old_peers = historical.get(component['id'], [])
        if files <= primary and not peers and not old_peers:
            continue
        owned = files & primary
        boundary = (set(component['boundary']) if files <= primary else
                    owned | {edge[key] for edge in component['edges']
                             if edge['source'] in owned or edge['target'] in owned
                             for key in ('source', 'target')})
        result[index] = dict(component, files=sorted(owned), boundary=sorted(boundary),
                             partition_peers=peers, historical_partition_peers=old_peers)
    return result


def code_proof_obligations(assignment, components, evidence, packet, snapshot=None,
                           base_tree=None, with_tree=False):
    """Post-index reads for edited assertions, consumers, and sibling tests.

    Delivered source packets already satisfy a range. What remains is what the
    seat must still open after the evidence index, inside the frozen budget.
    """
    files = seat_assigned_files(assignment, components)
    snapshot = snapshot or evidence.get('snapshot_tree')
    base_tree = base_tree or evidence.get('base_tree')
    line_limit = read_line_limit(assignment['adapter'])
    delivered = [row for shard in packet.get('shards') or [] for row in shard.get('ranges') or []]
    delivered += list(packet.get('required_source_ranges') or [])
    symbols = {}
    for symbol in evidence.get('symbols') or []:
        name = symbol.get('name')
        path = symbol.get('path')
        if name and path:
            symbols.setdefault(name, set()).add(path)
    component_by_id = {component['id']: component for component in components}
    ranges = []
    owners = {}

    def add(path, start, end, owner_paths, blob_tree=None):
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            return
        blob_tree = blob_tree or snapshot
        matching = [row for row in delivered
                    if blob_tree is None or row.get('blob_tree') == blob_tree]
        if source_target_covered(
                {'path': path, 'line_start': start, 'line_end': end}, matching):
            return
        ranges.append((path, start, end, blob_tree) if with_tree else (path, start, end))
        owner_key = (path, blob_tree) if with_tree else path
        owners.setdefault(owner_key, set()).update(owner for owner in owner_paths if owner)

    for obligation in evidence.get('unresolved_imports') or []:
        candidate_symbols = obligation.get('candidate_symbols') or []
        owner_paths = {symbol['path'] for symbol in candidate_symbols
                       if symbol.get('path') in files}
        if not owner_paths:
            continue
        add(obligation.get('path'), obligation.get('line_start'),
            obligation.get('line_end'), owner_paths, obligation.get('blob_tree'))
        for symbol in candidate_symbols:
            add(symbol.get('path'), symbol.get('line_start'),
                symbol.get('line_end'), owner_paths, symbol.get('blob_tree'))
        for source_range in obligation.get('candidate_route_symbols') or []:
            add(source_range.get('path'), source_range.get('line_start'),
                source_range.get('line_end'), owner_paths, source_range.get('blob_tree'))
        for source_range in obligation.get('config_ranges') or []:
            add(source_range.get('path'), source_range.get('line_start'),
                source_range.get('line_end'), owner_paths, source_range.get('blob_tree'))
        for source_range in obligation.get('candidate_search_ranges') or []:
            add(source_range.get('path'), source_range.get('line_start'),
                source_range.get('line_end'), owner_paths, source_range.get('blob_tree'))
        symbol_paths = {symbol.get('path') for symbol in candidate_symbols}
        searched_paths = {row.get('path')
                          for row in obligation.get('candidate_search_ranges') or []}
        for path in obligation.get('candidate_targets') or []:
            if path not in symbol_paths | searched_paths:
                add(path, 1, line_limit, owner_paths)

    for hunk in evidence.get('hunks') or []:
        path = hunk.get('path')
        if path not in files or not is_test_path(path):
            continue
        pending = sorted({line for line in hunk.get('changed_lines') or []
                          if type(line) is int and line >= 1})
        cursor = 0
        while cursor < len(pending):
            start = pending[cursor]
            last = start
            while cursor < len(pending) and pending[cursor] <= start + line_limit - 1:
                last = pending[cursor]
                cursor += 1
            add(path, start, last, {path}, base_tree if hunk.get('kind') == 'delete' else snapshot)
    for row in packet.get('omitted_source_ranges') or []:
        reasons = row.get('reasons') or []
        caller_names = [reason.split(':', 1)[1] for reason in reasons
                        if reason.startswith(('production-caller:', 'extra-caller:'))]
        test_ids = [reason.split(':', 1)[1] for reason in reasons
                    if reason.startswith(('related-test:', 'extra-test:'))]
        if not caller_names and not test_ids:
            continue
        owner_paths = set()
        for component_id in row.get('component_ids') or []:
            component = component_by_id.get(component_id)
            if component is not None:
                owner_paths.update(path for path in component['files'] if path in files)
        for name in caller_names:
            owner_paths.update(path for path in symbols.get(name, ()) if path in files)
        for component_id in test_ids:
            component = component_by_id.get(component_id)
            if component is not None:
                owner_paths.update(path for path in component['files'] if path in files)
        if not owner_paths:
            owner_paths.add(row['path'])
        add(row['path'], row['line_start'], row['line_end'], owner_paths, row.get('blob_tree'))
    return ranges, owners


def unrepresentable_import_proofs(assignment, components, evidence):
    files = seat_assigned_files(assignment, components)
    rows = []
    for obligation in evidence.get('unresolved_imports') or []:
        owns_candidate = any(symbol.get('path') in files
                             for symbol in obligation.get('candidate_symbols') or [])
        unreadable = obligation.get('unreadable_candidate_targets') or []
        if owns_candidate and unreadable:
            rows.append({'import_path': obligation['path'], 'reference': obligation['reference'],
                         'targets': sorted(unreadable)})
    return sorted(rows, key=lambda row: (row['import_path'], row['reference'], row['targets']))


def partition_proof_windows(windows, owners, limit=MANDATORY_REPOSITORY_READ_LIMIT):
    """Group proof windows into path scopes that each fit the discovery budget."""
    grouped = {}
    order = []
    for path, start, end in windows:
        owner = tuple(sorted(owners.get(path) or (path,)))
        if owner not in grouped:
            grouped[owner] = []
            order.append(owner)
        grouped[owner].append((path, start, end))
    pieces = []
    for owner in order:
        rows = grouped[owner]
        if len(rows) <= limit:
            pieces.append((owner, rows))
            continue
        for offset in range(0, len(rows), limit):
            pieces.append((owner, rows[offset:offset + limit]))
    built = []
    current_rows = []
    current_owners = []
    current_count = 0

    def flush():
        nonlocal current_rows, current_owners, current_count
        if not current_rows:
            return
        paths = sorted(set(current_owners) | {path for path, _start, _end in current_rows})
        built.append({
            'paths': paths,
            'reads': len(current_rows),
            'windows': repository_window_rows(current_rows),
        })
        current_rows = []
        current_owners = []
        current_count = 0

    for owner, rows in pieces:
        if current_count + len(rows) > limit:
            flush()
        current_rows.extend(rows)
        current_owners.extend(owner)
        current_count += len(rows)
    flush()
    return built


def plan_capacity_windows(assignment, plan_clusters, delivered, target):
    line_limit = read_line_limit(assignment['adapter'])
    windows = mandatory_repository_windows(assignment, plan_clusters, delivered)
    if target is None:
        return windows
    return merge_repository_windows([
        *windows, (target['path'], target['line_start'], target['line_end'])], line_limit)


def grouped_plan_source_promotions(assignment, plan_clusters, delivered, omitted,
                                   segment_cost, snapshot=None, count_target=False,
                                   promote_row=None):
    """Promote omitted ranges until repository reads fit the published limit.

    compile_task_capacity merges one current-source target into the plan windows.
    Stopping when the plan windows alone fit leaves that target as an extra read.
    """
    selected = set()

    def view(chosen):
        promoted_rows = []
        for index in sorted(chosen):
            row = omitted[index]
            if promote_row is not None:
                row = promote_row(index, row)
            promoted_rows.append(row)
        covered = list(delivered) + promoted_rows
        remaining = [omitted[index] for index in range(len(omitted)) if index not in chosen]
        source_target = None
        if count_target and snapshot is not None and plan_clusters is not None:
            plain = [row for row in covered if not row.get('segments')]
            required = [row for row in covered if row.get('segments')]
            packet = {
                'omitted_source_ranges': remaining,
                'shards': [{'ranges': plain}] if plain else [],
                'required_source_ranges': required,
            }
            source_target = repository_source_target(packet, snapshot)
        windows = plan_capacity_windows(assignment, plan_clusters, covered, source_target)
        return windows, source_target, covered

    while True:
        windows, source_target, covered = view(selected)
        mandatory_limit = mandatory_repository_read_limit_for_seat(
            count_target, source_target, assignment.get('model'))
        if len(windows) <= mandatory_limit:
            return sorted(selected)
        missing = uncovered_plan_ranges(assignment, plan_clusters, covered)
        direct = merge_repository_windows(missing, read_line_limit(assignment['adapter']))
        choices = []
        for path, window_start, window_end in direct:
            intervals = sorted([
                (max(start, window_start), min(end, window_end))
                for missing_path, start, end in missing
                if missing_path == path and start <= window_end and end >= window_start
            ])
            targets = []
            for start, end in intervals:
                if targets and start <= targets[-1][1] + 1:
                    targets[-1] = (targets[-1][0], max(targets[-1][1], end))
                else:
                    targets.append((start, end))
            group = set()
            target_index = 0
            cursor = targets[0][0] if targets else None
            while cursor is not None:
                candidates = [
                    (row['line_end'], -row.get('priority', index), -index, index)
                    for index, row in enumerate(omitted)
                    if index not in selected and row['path'] == path
                    and row['line_start'] <= cursor <= row['line_end']
                ]
                if not candidates:
                    group = set()
                    break
                index = max(candidates)[-1]
                group.add(index)
                cursor = omitted[index]['line_end'] + 1
                while target_index < len(targets) and targets[target_index][1] < cursor:
                    target_index += 1
                if target_index == len(targets):
                    cursor = None
                elif cursor < targets[target_index][0]:
                    cursor = targets[target_index][0]
            if not group:
                continue
            trial_windows, _, _ = view(selected | group)
            reduction = len(windows) - len(trial_windows)
            if reduction <= 0:
                continue
            cost = sum(segment_cost(index, omitted[index]) for index in group)
            priorities = tuple(sorted(omitted[index].get('priority', index) for index in group))
            choices.append((-reduction, cost, priorities, path, window_start, window_end,
                            tuple(sorted(group))))
        if source_target is not None:
            indexes = [index for index, row in enumerate(omitted)
                       if row is source_target and index not in selected]
            if len(indexes) == 1:
                index = indexes[0]
                group = {index}
                trial_windows, _, _ = view(selected | group)
                reduction = len(windows) - len(trial_windows)
                if reduction > 0:
                    priorities = (omitted[index].get('priority', index),)
                    choices.append((-reduction, segment_cost(index, omitted[index]), priorities,
                                    source_target['path'], source_target['line_start'],
                                    source_target['line_end'], tuple(sorted(group))))
        if not choices:
            raise CapacityRefusal(
                mandatory_limit, len(windows),
                repository_target_brief(source_target), repository_window_rows(windows))
        selected.update(min(choices)[-1])


def repository_source_target(packet, snapshot):
    """Choose one executable current-source obligation without discarding history."""
    def eligible(row):
        return (row['blob_tree'] == snapshot
                and any(not reason.startswith('gate:') for reason in row['reasons']))

    omitted = [row for row in packet['omitted_source_ranges'] if eligible(row)]
    delivered = [row for shard in packet['shards'] for row in shard['ranges']]
    delivered += packet['required_source_ranges']
    rows = omitted or [row for row in delivered if eligible(row)]
    if not rows:
        return None
    row = min(rows, key=lambda value: (
        value['priority'], value['path'], value['blob_tree'], value['line_start'],
        value['line_end']))
    if row.get('segments'):
        segment = row['segments'][0]
        row = dict(row, **{key: segment[key] for key in (
            'line_start', 'line_end', 'content_sha256')})
    elif row.get('patch_proof') and not row.get('reused_navigation'):
        row = dict(row, **row['patch_proof']['target'])
    return row


def repository_source_read_required(packet, enabled, snapshot, assignment=None):
    if not enabled:
        return bool(packet['components'])
    rows = [row for shard in packet['shards'] for row in shard['ranges']]
    rows += packet['required_source_ranges']
    needs_read = (bool((assignment or {}).get('plan_clusters'))
                  or any(packet['omitted'].values()) or any(
                      'declaration:changed-line-anchor' in row['reasons'] for row in rows))
    return needs_read and repository_source_target(packet, snapshot) is not None


def source_target_covered(target, ranges):
    cursor = target['line_start']
    for row in sorted((row for row in ranges if row['path'] == target['path']),
                      key=lambda row: (row['line_start'], row['line_end'])):
        if row['line_end'] < cursor:
            continue
        if row['line_start'] > cursor:
            return False
        cursor = max(cursor, row['line_end'] + 1)
        if cursor > target['line_end']:
            return True
    return False


def source_context_inputs(repo, snapshot, base_tree, evidence, components, plan_clusters=None,
                          entries_by_tree=None, blob_lines=None):
    entries_by_tree = {} if entries_by_tree is None else entries_by_tree
    entries = source_tree_entries(repo, snapshot, entries_by_tree)
    base_entries = source_tree_entries(repo, base_tree, entries_by_tree)
    paths = {path for component in components for path in component['files']}
    changed_paths = set(paths)
    paths.update(row['path'] for row in evidence.get('symbols', []))
    boundaries = {path for component in components for path in component['boundary']}
    paths.update(row['path'] for kind in ('symbols', 'call_sites', 'related_tests', 'unresolved_imports')
                 for row in evidence.get(kind, []) if row['path'] in boundaries)
    for obligation in evidence.get('unresolved_imports') or []:
        owns_candidate = any(symbol.get('path') in changed_paths
                             for symbol in obligation.get('candidate_symbols') or [])
        paths.update(path for path in obligation.get('candidate_targets') or []
                     if path in boundaries or owns_candidate)
        paths.update(row['path'] for row in obligation.get('candidate_route_symbols') or []
                     if row.get('path') in entries)
        paths.update(symbol['path'] for symbol in obligation.get('candidate_symbols') or []
                     if symbol.get('path') in boundaries or owns_candidate)
        if owns_candidate:
            paths.add(obligation['path'])
        paths.update(row['path'] for field in ('config_ranges', 'candidate_search_ranges')
                     for row in obligation.get(field) or []
                     if row.get('path') in boundaries or owns_candidate)
    paths.update(gate['path'] for gate in evidence['gates'])
    paths.update(site['path'] for cluster in plan_clusters or [] for site in cluster['paths'])
    if isinstance(repo, Repository):
        uncached = {entry[1]: entry for tree in (entries, base_entries)
                    for path, entry in tree.items() if path in paths
                    and entry[0] in ('100644', '100755') and entry[1] not in repo.blob_cache}
        if uncached:
            repo.preload(uncached, max_bytes=None)
    blobs = {entry: repo.blob(entry) for tree in (entries, base_entries)
             for path, entry in tree.items() if path in paths and entry[0] in ('100644', '100755')}
    return entries, base_entries, blobs, {} if blob_lines is None else blob_lines


def source_context_hunks(hunks, delta_hunks, delta_categories):
    cumulative_paths = {hunk['path'] for hunk in hunks}
    return hunks + [hunk for hunk in delta_hunks
                    if hunk['path'] not in cumulative_paths
                    and delta_categories[hunk['path']] == 'semantic']


def source_context_evidence(repo, snapshot, evidence, entries_by_tree=None):
    if 'source_context_hunks' not in evidence:
        return evidence
    cumulative_paths = {hunk['path'] for hunk in evidence['hunks']}
    delta_hunks = [hunk for hunk in evidence['source_context_hunks']
                   if hunk['path'] not in cumulative_paths]
    # Delta old-line coordinates belong to the predecessor, not the review base.
    delta_facts = facts(repo, snapshot, delta_hunks, {hunk['path'] for hunk in delta_hunks},
                        entries_by_tree=entries_by_tree)
    result = dict(evidence, hunks=evidence['source_context_hunks'])
    for field in ('symbols', 'call_sites', 'related_tests', 'gates', 'unresolved_imports'):
        known = {encoded(row) for row in evidence[field]}
        result[field] = evidence[field] + [row for row in delta_facts[field]
                                          if encoded(row) not in known]
    return result


def json_content_bytes(content):
    return len(content) + sum(
        1 if match[0] in '"\\\b\f\n\r\t' else 5 if ord(match[0]) <= 0xffff else 11
        for match in re.finditer(r'["\\\x00-\x1f]|[^\x00-\x7e]', content))


def source_payload(snapshot, base_tree, seat, index, count, values, compact=False):
    if compact:
        values = [{key: row[key] for key in ('path', 'line_start', 'line_end', 'content')}
                  for row in values]
    return {'schema_version': 2 if compact else 1, 'snapshot_tree': snapshot, 'base_tree': base_tree,
            'seat': seat, 'shard_index': index, 'shard_count': count, 'entries': values}


def source_payload_metrics(snapshot, base_tree, seat, index, count, values, content_bytes, compact=False):
    # Escaped source strings add bytes, but no physical JSON lines, to this template.
    raw = encoded(source_payload(snapshot, base_tree, seat, index, count, values, compact=compact))
    return len(raw) + content_bytes, predicted_source_visible_bytes(raw) + content_bytes


def source_shard_entries(shard, payload):
    if not shard.get('compact'):
        return payload['entries']
    entries = []
    if len(payload['entries']) != len(shard['ranges']):
        raise ValueError('compact source packet range count mismatch')
    for item, row in zip(payload['entries'], shard['ranges']):
        if (not isinstance(item, dict) or set(item) != {'path', 'line_start', 'line_end', 'content'}
                or any(item[key] != row[key] for key in ('path', 'line_start', 'line_end'))):
            raise ValueError('compact source packet range identity mismatch')
        entries.append(dict(row, content=item['content']))
    return entries


def compact_source_packets(snapshot, base_tree, seat, limit, shards, required, source_choice):
    """Pack exact snapshot source segments using the existing bounded packet reader."""
    upper_count = len(shards) + sum(len(row['segments']) for row in required)
    priority = max([row['priority'] for rows in shards for row in rows] + [-1]) + 1

    def fits(values):
        raw = encoded(source_payload(snapshot, base_tree, seat, upper_count, upper_count,
                                     values, compact=True))
        return predicted_source_visible_bytes(raw) <= limit

    packed, current, retained = [], [], []
    for row in required:
        if row['blob_tree'] != snapshot or not row['segments']:
            retained.append(row)
            continue
        _, lines, _ = source_choice(row['path'], snapshot)[1]
        identity = {key: value for key, value in row.items() if key not in (
            'segments', 'required_payload_bytes', 'required_payload_predicted_visible_bytes')}
        entries = []
        for segment in row['segments']:
            start, end = segment['line_start'], segment['line_end']
            entries.append(dict(identity, line_start=start, line_end=end,
                                content_sha256=segment['content_sha256'],
                                content=b''.join(lines[start - 1:end]).decode()))
        if not all(fits([entry]) for entry in entries):
            retained.append(row)
            continue
        for entry in entries:
            if current and not fits([*current, entry]):
                packed.append(current)
                current = []
            current.append(dict(entry, priority=priority))
            priority += 1
    if current:
        packed.append(current)
    return packed, retained


def plan_source_context(snapshot, base_tree, evidence, components, assigned, owner, prefix,
                        source_inputs, enabled=True, plan_clusters=None, patch_bodies=None,
                        compact=False, reuse_patch_navigation=False, compact_navigation_packets=False):
    """Plan canonical ranges and packing from frozen inputs without artifact bodies.

    A required range whose snapshot lines all lie in the new side of the seat's own assigned
    patch is proven by those patch lines, which the seat must read in full, so it gets no
    source segments."""
    entries, base_entries, blobs, blob_lines = source_inputs
    source_lines_cache = dict(blob_lines)
    hunks_by_path = {}
    for hunk in evidence['hunks']:
        hunks_by_path.setdefault(hunk['path'], []).append(hunk['sha256'])
    integration = (set() if owner is None
                   else integration_seats(assigned, owner))
    component_by_id = {component['id']: component for component in components}
    calls_by_name = {}
    for call in evidence['call_sites']:
        calls_by_name.setdefault(call['name'], []).append(call)
    tests_by_path = {test['path']: test for test in evidence['related_tests']}
    symbols_by_path = {}
    for symbol in evidence['symbols']:
        symbols_by_path.setdefault(symbol['path'], []).append(symbol)
    result = {'schema_version': 3, 'enabled': enabled, 'snapshot_tree': snapshot,
              'base_tree': base_tree, 'max_shard_bytes': SOURCE_CONTEXT_LIMIT,
              'packet_batch_limit': SOURCE_PACKET_BATCH_LIMIT, 'seats': {}}
    if compact:
        result['compact_proofs'] = True
    if reuse_patch_navigation:
        result['patch_backed_navigation_reused'] = True
    if compact_navigation_packets:
        result['compact_navigation_packets'] = True

    generated_caller_cache = {}
    def unchanged_generated_caller(path):
        if path not in generated_caller_cache:
            entry = entries.get(path)
            generated_caller_cache[path] = bool(
                entry and entry[0] in ('100644', '100755') and entry == base_entries.get(path)
                and classify(path, blobs[entry], entry[0]) == 'generated')
        return generated_caller_cache[path]

    source_choice_cache = {}
    interface_reason = 'declaration:partition-interface'
    mandatory_reasons = {'declaration:code-proof', interface_reason}
    def source_choice(path, preferred_tree=None):
        cache_key = (path, preferred_tree)
        if cache_key in source_choice_cache:
            return source_choice_cache[cache_key]
        choices = [(entries.get(path), snapshot), (base_entries.get(path), base_tree)]
        if preferred_tree == base_tree:
            choices.reverse()
        choices = [(entry, tree) for entry, tree in choices
                   if entry and entry[0] in ('100644', '100755')]
        if not choices:
            source_choice_cache[cache_key] = ('nontext', None)
            return source_choice_cache[cache_key]
        readable = []
        saw_binary = False
        for entry, blob_tree in choices:
            raw = blobs[entry]
            if raw is OVERSIZED_BLOB:
                continue
            if b'\0' in raw:
                saw_binary = True
                continue
            try:
                raw.decode('utf-8')
            except UnicodeDecodeError:
                saw_binary = True
                continue
            if entry not in source_lines_cache:
                source_lines_cache[entry] = split_lf_lines(raw)
            readable.append((entry, source_lines_cache[entry], blob_tree))
        choice = next((value for value in readable if value[1]), readable[0] if readable else None)
        kind = 'source' if choice else 'nontext' if saw_binary else 'unrepresentable'
        source_choice_cache[cache_key] = (kind, choice)
        return source_choice_cache[cache_key]

    for seat, assignment in assigned.items():
        prepare_stage('source-context ' + seat)
        component_ids = set(assignment['components'])
        relevant = source_components_for_assignment(assignment, components)
        hunk_ids = sorted({value for component in relevant for path in component['files']
                           for value in hunks_by_path.get(path, [])})
        if not enabled:
            result['seats'][seat] = {'role': 'integration' if seat in integration else 'specialist',
                                     'components': sorted(component_ids), 'hunk_sha256': hunk_ids,
                                     'shards': [], 'omitted': {kind: 0 for kind in SOURCE_CONTEXT_REASONS},
                                     'omitted_source_ranges': [],
                                     'required_source_ranges': [],
                                     'mandatory_source_windows': published_mandatory_windows(
                                         assignment, plan_clusters, []),
                                     'source_read_required': bool(component_ids)}
            continue
        tiers = {kind: [] for kind in SOURCE_CONTEXT_REASONS}
        relevant_by_path = {}
        for component in relevant:
            for path in component['boundary']:
                relevant_by_path.setdefault(path, []).append(component)

        def mapped(path, candidates=None):
            values = relevant_by_path.get(path, [])
            if candidates is None:
                return values
            ids = {component['id'] for component in candidates}
            return [component for component in values if component['id'] in ids]

        def add(kind, reason, path, line_start, line_end, mapped_components,
                preferred_tree=None):
            ids = sorted(component['id'] for component in mapped_components)
            hashes = {value for component in mapped_components for changed in component['files']
                      for value in hunks_by_path.get(changed, [])}
            if ids and hashes:
                tiers[kind].append({'path': path, 'line_start': line_start, 'line_end': line_end,
                                    'reason': reason, 'component_ids': ids,
                                    'preferred_tree': preferred_tree})

        for symbol in evidence['symbols']:
            symbol_components = mapped(symbol['path'])
            entry = entries.get(symbol['path'])
            if (not symbol_components and seat in integration and entry
                    and entry[0] in ('100644', '100755')
                    and classify(symbol['path'], blobs[entry], entry[0]) == 'generated'):
                symbol_components = relevant
            if not symbol_components:
                continue
            name = symbol['name'] or 'changed-line-anchor'
            add('declaration', 'declaration:' + name, symbol['path'], symbol['line'], symbol['line_end'],
                symbol_components, symbol.get('blob_tree'))
            if not symbol['name']:
                continue
            calls = [call for call in calls_by_name.get(symbol['name'], [])
                     if not is_test_path(call['path'])
                     and (call['path'], call['line']) != (symbol['path'], symbol['line'])]
            # Incidental source-map matches must not become mandatory source-segment reads.
            calls = [call for call in calls if mapped(call['path'], symbol_components)
                     and not unchanged_generated_caller(call['path'])]
            if calls:
                call = calls[0]
                add('production-caller', 'production-caller:' + symbol['name'], call['path'],
                    call['line'] - 2, call['line'] + 2, mapped(call['path'], symbol_components))
            for call in calls[1:]:
                add('extra-caller', 'extra-caller:' + symbol['name'], call['path'],
                    call['line'] - 2, call['line'] + 2, mapped(call['path'], symbol_components))

        for obligation in evidence.get('unresolved_imports') or []:
            owner_paths = {symbol.get('path') for symbol in obligation.get('candidate_symbols') or []}
            route_components = [component for component in relevant
                                if owner_paths & set(component['files'])]
            for route in obligation.get('candidate_route_symbols') or []:
                add('declaration', 'declaration:import-route:' + route['name'],
                    route['path'], route['line_start'], route['line_end'], route_components,
                    route.get('blob_tree'))

        for component in relevant:
            # Both sides of a cut retain a proved view of the opposite endpoint's interface.
            for peer in component.get('partition_peers', []):
                symbols = symbols_by_path.get(peer) or [{'line': 1, 'line_end': 16}]
                for symbol in symbols:
                    add('declaration', interface_reason, peer,
                        symbol['line'], symbol['line_end'], [component], symbol.get('blob_tree'))
            for peer in component.get('historical_partition_peers', []):
                symbols = [symbol for symbol in symbols_by_path.get(peer, [])
                           if symbol.get('blob_tree') == base_tree] or [{'line': 1, 'line_end': 16}]
                for symbol in symbols:
                    add('declaration', interface_reason, peer, symbol['line'], symbol['line_end'],
                        [component], base_tree)
            tests = [tests_by_path[path] for path in component['boundary'] if path in tests_by_path]
            if tests:
                test = tests[0]
                add('related-test', 'related-test:' + component['id'], test['path'], 1, 16, [component])
            for test in tests[1:]:
                add('extra-test', 'extra-test:' + component['id'], test['path'], 1, 16, [component])

        for gate in evidence['gates']:
            line = gate.get('line', 1)
            gate_components = mapped(gate['path']) or relevant
            add('gate', 'gate:' + gate['path'] + ':' + str(gate.get('line', 'file')),
                gate['path'], line - 2 if 'line' in gate else 1,
                line + 2 if 'line' in gate else 16, gate_components)

        seat_cluster_ids = set(assignment.get('plan_clusters', []))
        for cluster in (cluster for cluster in plan_clusters or []
                        if cluster['id'] in seat_cluster_ids):
            for site in cluster['paths']:
                site_components = mapped(site['path']) or relevant
                line_start = site['line_start'] or 1
                line_end = site['line_end'] or 16
                add('declaration', 'declaration:plan-site:' + cluster['id'], site['path'],
                    max(1, line_start - 4), line_end + 4, site_components)

        candidates = []
        for kind in SOURCE_CONTEXT_REASONS:
            for row in sorted(tiers[kind], key=lambda item: (item['path'], item['line_start'],
                                                              item['line_end'], item['reason'],
                                                              item['preferred_tree'] or '')):
                candidates.append(row)
        def context_rank(row):
            reason = row['reason']
            if reason.startswith('declaration:plan-site:'):
                return 0
            if reason.startswith('declaration:') and reason != 'declaration:changed-line-anchor':
                return 0
            if reason.startswith('production-caller:'):
                return 1
            if reason.startswith('related-test:'):
                return 2
            if reason.startswith('extra-caller:'):
                return 3
            if reason.startswith('extra-test:'):
                return 4
            if reason.startswith('gate:'):
                return 5
            return 6
        candidates.sort(key=lambda row: (context_rank(row), row['path'], row['line_start'],
                                         row['line_end'], row['reason'],
                                         row['preferred_tree'] or ''))
        for priority, row in enumerate(candidates):
            row['priority'] = priority
        omitted = {kind: 0 for kind in SOURCE_CONTEXT_REASONS}
        required_ranges = []
        omitted_source_ranges = []
        source_rows = {}
        nontext_paths = set()
        unrepresentable_paths = set()
        changed_paths = {path for component in relevant for path in component['files']}
        source_keys = {(row['path'], row['preferred_tree']) for row in candidates}
        source_keys.update((path, None) for path in changed_paths)
        for path, preferred_tree in sorted(source_keys, key=lambda item: (item[0], item[1] or '')):
            kind, choice = source_choice(path, preferred_tree)
            source_key = (path, preferred_tree)
            if kind == 'nontext':
                nontext_paths.add(source_key)
                continue
            if choice is not None:
                source_rows[source_key] = choice
            else:
                unrepresentable_paths.add(source_key)

        prepared = []
        for row in candidates:
            source_key = (row['path'], row['preferred_tree'])
            source = source_rows.get(source_key)
            is_interface = row['reason'] == interface_reason
            if is_interface and (not source or (row['preferred_tree'] and source[2] != row['preferred_tree'])):
                raise ValueError('required partition interface cannot be represented: ' + row['path'])
            if not source:
                if source_key in nontext_paths:
                    continue
                if seat in integration:
                    raise ValueError('required source range cannot be represented: ' + row['path'])
                omitted[row['reason'].split(':', 1)[0]] += 1
                continue
            entry, lines, blob_tree = source
            start = max(1, row['line_start']); end = min(len(lines), max(start, row['line_end']))
            if not lines or start > len(lines):
                if is_interface:
                    raise ValueError('required partition interface has no exact source lines: ' + row['path'])
                continue
            prepared.append(dict(
                {key: value for key, value in row.items() if key != 'preferred_tree'},
                line_start=start, line_end=end, blob_mode=entry[0], blob_oid=entry[1],
                blob_tree=blob_tree))

        if plan_clusters is None and not unrepresentable_import_proofs(
                assignment, components, evidence):
            obligations, proof_owners = code_proof_obligations(
                assignment, components, evidence, {
                    'omitted_source_ranges': [dict(row, reasons=[row['reason']])
                                              for row in prepared],
                }, snapshot=snapshot, base_tree=base_tree, with_tree=True)
            obligations_by_tree = {}
            for path, start, end, proof_tree in obligations:
                obligations_by_tree.setdefault(proof_tree, []).append((path, start, end))
            for proof_tree, ranges in sorted(obligations_by_tree.items()):
                for path, start, end in merge_repository_windows(
                        ranges, read_line_limit(assignment['adapter']), bridge_gaps=not compact):
                    kind, source = source_choice(path, proof_tree)
                    if kind != 'source' or source is None or source[2] != proof_tree:
                        raise ValueError('required code proof cannot be represented: ' + path)
                    entry, lines, blob_tree = source
                    if start > len(lines) or end > len(lines):
                        raise ValueError('required code proof lies outside source: ' + path)
                    owner_paths = proof_owners[(path, proof_tree)]
                    ids = sorted(component['id'] for component in relevant
                                 if owner_paths.intersection(component['files']))
                    if not ids:
                        raise ValueError('required code proof has no assigned owner: ' + path)
                    prepared.append({
                        'path': path, 'line_start': start, 'line_end': end,
                        'reason': 'declaration:code-proof', 'component_ids': ids,
                        'priority': len(candidates) + len(prepared),
                        'blob_mode': entry[0], 'blob_oid': entry[1], 'blob_tree': blob_tree,
                    })

        represented = {component['id'] for component in relevant for row in prepared
                       if row['path'] in component['files']
                       and component['id'] in row['component_ids']}
        required_components = {component['id'] for component in relevant
                               if any((path, None) in unrepresentable_paths
                                      or ((path, None) in source_rows and source_rows[(path, None)][1])
                                      for path in component['files'])}
        missing = sorted(required_components - represented)
        if seat in integration and missing:
            details = [component['id'] + ':' + ','.join(component['files'])
                       for component in relevant if component['id'] in missing]
            raise ValueError('assigned semantic component has no representable changed-source context: '
                             + ';'.join(details))

        prepared_by_path = {}
        for row in prepared:
            prepared_by_path.setdefault((row['path'], row['blob_tree']), []).append(row)
        merged = []
        for (path, blob_tree), rows in sorted(prepared_by_path.items()):
            target = None
            for row in sorted(rows, key=lambda value: (
                    value['line_start'], value['line_end'], value['priority'])):
                if target is None or row['line_start'] > target['line_end']:
                    target = {'path': path, 'line_start': row['line_start'], 'line_end': row['line_end'],
                              'reason_rows': [(row['priority'], row['reason'])],
                              'component_ids': set(row['component_ids']), 'priority': row['priority'],
                              'blob_mode': row['blob_mode'], 'blob_oid': row['blob_oid'],
                              'blob_tree': blob_tree}
                    merged.append(target)
                    continue
                target['line_end'] = max(target['line_end'], row['line_end'])
                target['reason_rows'].append((row['priority'], row['reason']))
                target['component_ids'].update(row['component_ids'])
                target['priority'] = min(target['priority'], row['priority'])

        context_entries = []
        content_costs = {}
        for row in sorted(merged, key=lambda value: value['priority']):
            _, lines, _ = source_choice(row['path'], row['blob_tree'])[1]
            content = b''.join(lines[row['line_start'] - 1:row['line_end']]).decode('utf-8')
            reason_priority = {}
            for priority, reason in row['reason_rows']:
                reason_priority[reason] = min(priority, reason_priority.get(reason, priority))
            ids = sorted(row['component_ids'])
            content_costs[(row['path'], row['blob_tree'], row['line_start'], row['line_end'])] = (
                json_content_bytes(content))
            context_entries.append({'path': row['path'], 'line_start': row['line_start'],
                                    'line_end': row['line_end'],
                                    'reasons': [reason for reason, _ in sorted(
                                        reason_priority.items(), key=lambda item: (item[1], item[0]))],
                                    'component_ids': ids,
                                    'hunk_binding_sha256': hunk_binding(ids, component_by_id, hunks_by_path),
                                    'blob_oid': row['blob_oid'], 'blob_mode': row['blob_mode'],
                                    'blob_tree': row['blob_tree'],
                                    'content_sha256': digest(content.encode()),
                                    'priority': row['priority']})

        adapter = assignment.get('adapter')
        shard_limit = source_context_limit(adapter)
        segment_visible_limit, segment_single_line_limit = source_segment_limits(adapter)
        limit = 3 if seat in integration or plan_clusters is not None else 1
        shards = []; current = []; current_visible_bytes = 0

        count_bound = (limit + sum(row['line_end'] - row['line_start'] + 1 for row in context_entries)
                       if compact else limit)

        def payload_metrics(index, values, count=count_bound, compact_packet=False):
            extra = sum(content_costs[(row['path'], row['blob_tree'], row['line_start'],
                                       row['line_end'])] for row in values if row)
            return source_payload_metrics(snapshot, base_tree, seat, index, count,
                                          [dict(row, content='') if row else {} for row in values], extra,
                                          compact=compact_packet)

        for row in context_entries:
            index = len(shards) + 1
            single_payload_bytes, single_payload_visible_bytes = payload_metrics(index, [row])
            if current:
                continuation_visible_bytes = (
                    payload_metrics(index, [{}, row])[1]
                    - payload_metrics(index, [{}])[1])
                trial_visible_bytes = current_visible_bytes + continuation_visible_bytes
            else:
                trial_visible_bytes = single_payload_visible_bytes
            if trial_visible_bytes <= shard_limit:
                current.append(row)
                current_visible_bytes = trial_visible_bytes
                continue
            if current and len(shards) + 1 < limit:
                shards.append(current); current = []
                index = len(shards) + 1
                single_payload_bytes, single_payload_visible_bytes = payload_metrics(index, [row])
                if single_payload_visible_bytes <= shard_limit:
                    current = [row]
                    current_visible_bytes = single_payload_visible_bytes
                    continue
            if compact:
                single_payload_bytes, single_payload_visible_bytes = payload_metrics(1, [row], 1)
            individually_oversized = single_payload_visible_bytes > shard_limit
            for reason in row['reasons']:
                omitted[reason.split(':', 1)[0]] += 1
            if individually_oversized:
                required = {key: value for key, value in row.items() if key != 'content'}
                required['required_payload_bytes'] = single_payload_bytes
                required['required_payload_predicted_visible_bytes'] = single_payload_visible_bytes
                _, source_lines, _ = source_choice(row['path'], row['blob_tree'])[1]
                try:
                    required['segments'] = partition_source_segments(
                        source_lines, row['line_start'], row['line_end'],
                        visible_limit=segment_visible_limit,
                        single_line_limit=segment_single_line_limit)
                except ValueError as error:
                    # A minified or generated line cannot become a bounded segment.
                    # Dropping that range keeps the rest of the code panel launchable.
                    # Plan sites stay a hard refusal: their windows are still mandatory.
                    if interface_reason in row['reasons']:
                        raise ValueError('required partition interface cannot be represented: ' + row['path']) from error
                    if (plan_clusters is not None or mandatory_reasons.intersection(row['reasons'])
                            or str(error) != 'required source line exceeds visible segment limit'):
                        raise
                else:
                    required_ranges.append(required)
            else:
                omitted_source_ranges.append({
                    key: value for key, value in row.items() if key != 'content'})
        if current:
            shards.append(current)

        delivered = [
            {key: value for key, value in row.items() if key != 'content'}
            for shard in shards for row in shard
        ] + list(required_ranges)

        promotion_cache = {}
        def promotion(index, row):
            if index in promotion_cache:
                return promotion_cache[index]
            _, source_lines, _ = source_choice(row['path'], row['blob_tree'])[1]
            payload_bytes, visible_bytes = payload_metrics(1, [row], 1)
            required = dict(
                row,
                required_payload_bytes=payload_bytes,
                required_payload_predicted_visible_bytes=visible_bytes,
                segments=partition_source_segments(
                    source_lines, row['line_start'], row['line_end'],
                    visible_limit=segment_visible_limit,
                    single_line_limit=segment_single_line_limit),
            )
            promotion_cache[index] = required
            return required

        needs_target = plan_clusters is not None and (
            bool(assignment.get('plan_clusters')) or any(omitted.values()) or any(
                'declaration:changed-line-anchor' in row.get('reasons', [])
                for row in delivered + omitted_source_ranges))
        try:
            if plan_clusters is None:
                promoted_indices = {
                    index for index, row in enumerate(omitted_source_ranges)
                    if mandatory_reasons.intersection(row['reasons'])}
            else:
                promoted_indices = set(grouped_plan_source_promotions(
                    assignment, plan_clusters, delivered, omitted_source_ranges,
                    lambda index, row: len(promotion(index, row)['segments']),
                    snapshot=snapshot, count_target=needs_target, promote_row=promotion))
        except CapacityRefusal as refusal:
            PREPARE_PROGRESS['refusals'] = [{
                'seat': seat, 'limit': refusal.limit, 'count': refusal.count,
                'target': refusal.target, 'windows': refusal.windows,
            }]
            raise ValueError(format_capacity_refusal(
                seat, refusal.limit, refusal.count, refusal.target, refusal.windows)) from None
        retained = []
        for index, row in enumerate(omitted_source_ranges):
            if index in promoted_indices:
                required = promotion(index, row)
                required_ranges.append(required)
                delivered.append(required)
            else:
                retained.append(row)
        omitted_source_ranges = retained
        patch_index = (patch_new_side_index(patch_bodies[seat])
                       if patch_bodies is not None else {})

        def bind_patch_proof(required):
            kind, choice = source_choice(required['path'], required['blob_tree'])
            if (required['blob_tree'] != snapshot or kind != 'source' or choice[2] != snapshot
                    or choice[0] != (required['blob_mode'], required['blob_oid'])):
                return False
            proof = patch_proof(patch_index, required, choice[1])
            if proof is None:
                return False
            required['patch_proof'] = proof
            required['segments'] = []
            return True

        for required in required_ranges:
            bind_patch_proof(required)
        original_navigation = shards
        if reuse_patch_navigation:
            retained_shards = []
            for shard in shards:
                kept = []
                for row in shard:
                    # Keep these cache keys distinct from the omitted rows' nonnegative indices.
                    required = (promotion(-1 - row['priority'], row)
                                if row['blob_tree'] == snapshot else None)
                    if required is None or not bind_patch_proof(required):
                        kept.append(row)
                        continue
                    required['reused_navigation'] = True
                    required_ranges.append(required)
                if kept:
                    retained_shards.append(kept)
            shards = retained_shards
        required_ranges.sort(key=lambda row: (row['path'], row['blob_tree'], row['line_start'],
                                              row['line_end'], row['priority']))
        navigation_count = len(shards)
        plain_navigation_count = navigation_count
        if compact_navigation_packets:
            # Compact packets are snapshot-side and follow every full packet with historical text.
            plain_navigation_count = max(
                (index for index, shard in enumerate(shards, 1)
                 if any(row['blob_tree'] != snapshot for row in shard)), default=0)
        if compact:
            extra, required_ranges = compact_source_packets(
                snapshot, base_tree, seat, shard_limit, original_navigation, required_ranges, source_choice)
            shards.extend(extra)
        shard_rows = []
        count = len(shards)
        for index, values in enumerate(shards, 1):
            name = f'{prefix}-{seat}-source-context-{index}.json'
            ranges = [{key: value for key, value in row.items() if key != 'content'} for row in values]
            is_compact = index > plain_navigation_count
            if index > navigation_count:
                raw = encoded(source_payload(snapshot, base_tree, seat, index, count, values, compact=True))
                payload_bytes, visible_bytes = len(raw), predicted_source_visible_bytes(raw)
            else:
                payload_bytes, visible_bytes = payload_metrics(index, values, count, compact_packet=is_compact)
            shard = {'artifact': name, 'bytes': payload_bytes, 'predicted_visible_bytes': visible_bytes,
                     'entries': len(values), 'ranges': ranges}
            if is_compact:
                shard['compact'] = True
            shard_rows.append(shard)
        for range_index, required in enumerate(required_ranges, 1):
            for segment in required['segments']:
                name = (f'{prefix}-{seat}-source-segment-{range_index:03d}-'
                        f"{segment['index']:03d}.txt")
                segment['artifact'] = name
        # The promotion loop above already bounded what the seat must still open by hand.
        # Publish that exact window list: deriving it from every cited cluster row is what
        # two plan seats got wrong, each stopping a few windows short of the obligation.
        mandatory_source_windows = published_mandatory_windows(
            assignment, plan_clusters, delivered)
        result['seats'][seat] = {'role': 'integration' if seat in integration else 'specialist',
                                 'components': sorted(component_ids), 'hunk_sha256': hunk_ids,
                                 'shards': shard_rows, 'omitted': omitted,
                                 'omitted_source_ranges': omitted_source_ranges,
                                 'required_source_ranges': required_ranges,
                                 'mandatory_source_windows': mandatory_source_windows,
                                 'source_read_required': False}
        packet = result['seats'][seat]
        packet['source_read_required'] = repository_source_read_required(
            packet, enabled, snapshot, assignment)
    return result


def source_context(repo, snapshot, base_tree, evidence, components, assigned, owner, prefix,
                   enabled=True, plan_clusters=None, patch_bodies=None, compact=False,
                   reuse_patch_navigation=False, compact_navigation_packets=False):
    if enabled:
        evidence = source_context_evidence(repo, snapshot, evidence)
    inputs = (source_context_inputs(repo, snapshot, base_tree, evidence, components, plan_clusters)
              if enabled else ({}, {}, {}, {}))
    context = plan_source_context(snapshot, base_tree, evidence, components, assigned, owner,
                                  prefix, inputs, enabled, plan_clusters, patch_bodies, compact,
                                  reuse_patch_navigation, compact_navigation_packets)
    blobs = inputs[2]
    lines = dict(inputs[3])

    def content(row):
        key = (row['blob_mode'], row['blob_oid'])
        if key not in lines:
            lines[key] = split_lf_lines(blobs[key])
        return b''.join(lines[key][row['line_start'] - 1:row['line_end']])

    artifacts = {}
    for seat, packet in context['seats'].items():
        for index, shard in enumerate(packet['shards'], 1):
            values = [dict(row, content=content(row).decode()) for row in shard['ranges']]
            raw = encoded(source_payload(snapshot, base_tree, seat, index, len(packet['shards']),
                                         values, compact=shard.get('compact', False)))
            if (len(raw), predicted_source_visible_bytes(raw)) != (
                    shard['bytes'], shard['predicted_visible_bytes']):
                raise ValueError('source packet packing mismatch')
            shard['sha256'] = digest(raw)
            artifacts[shard['artifact']] = raw
        for required in packet['required_source_ranges']:
            for segment in required['segments']:
                artifacts[segment['artifact']] = content(dict(
                    required, line_start=segment['line_start'], line_end=segment['line_end']))
    return context, artifacts


def patch_read_sizes(assignment, patch_set):
    """Byte size of every read that delivers an assigned patch: its chunks, or equal windows."""
    if patch_set['read_mode'] == 'chunks':
        return [chunk['bytes'] for chunk in patch_set['chunks']]
    calls = (assignment['patch_lines'] + patch_line_limit(assignment['adapter']) - 1) \
        // patch_line_limit(assignment['adapter'])
    return [-(-assignment['patch_bytes'] // calls)] * calls if calls else []


def compile_task_capacity(assignments, patch_sets, context, plan_clusters=None,
                          evidence=None, components=None, model_budgets=True,
                          context_budgets=None, instruction_bytes=0):
    """The per-seat read and turn budget of every assignment. A `context_budgets` map, seat to the
    context tokens its model may fill (or None when unknown), also records each seat's projected
    context, so an assignment no window can hold is visible and refusable at preparation."""
    seats = {}
    for seat, assignment in assignments.items():
        patch_set = patch_sets[assignment['patch_set']]
        patch_limit = patch_line_limit(assignment['adapter'])
        line_limit = read_line_limit(assignment['adapter'])
        patch_calls = (len(patch_set['chunks']) if patch_set['read_mode'] == 'chunks'
                       else (assignment['patch_lines'] + patch_limit - 1) // patch_limit)
        batch = read_batch_limit(assignment['adapter'])
        packet = context['seats'][seat]
        packet_calls = len(packet['shards'])
        segment_calls = sum(len(row['segments']) for row in packet['required_source_ranges'])
        delivered = [row for shard in packet['shards'] for row in shard['ranges']]
        delivered += packet['required_source_ranges']
        window_row_list = []
        target_value = None
        repository_target = None
        if plan_clusters is not None:
            target = (repository_source_target(packet, context['snapshot_tree'])
                      if packet.get('source_read_required') and context.get('snapshot_tree') else None)
            repository_target = target
            direct_windows = plan_capacity_windows(assignment, plan_clusters, delivered, target)
            direct_calls = len(direct_windows)
            window_row_list = repository_window_rows(direct_windows)
            target_value = repository_target_brief(target)
        elif packet.get('source_read_required'):
            target = (repository_source_target(packet, context['snapshot_tree'])
                      if context.get('snapshot_tree') else None)
            repository_target = target
            direct_calls = ((target['line_end'] - target['line_start'] + line_limit) // line_limit
                            if target is not None else 1)
            if target is not None:
                start = target['line_start']
                while start <= target['line_end']:
                    end = min(target['line_end'], start + line_limit - 1)
                    window_row_list.append({
                        'path': target['path'], 'line_start': start, 'line_end': end})
                    start = end + 1
            target_value = repository_target_brief(target)
        else:
            direct_calls = 0
        if model_budgets:
            expansion_limit = repository_expansion_call_limit_for_seat(
                packet.get('source_read_required', False), repository_target,
                assignment.get('model'))
            refutation_reserve = repository_refutation_call_reserve_for_model(
                assignment.get('model'))
            mandatory_limit = expansion_limit - refutation_reserve
        else:
            expansion_limit = REPOSITORY_EXPANSION_CALL_LIMIT
            refutation_reserve = REPOSITORY_REFUTATION_CALL_RESERVE
            mandatory_limit = MANDATORY_REPOSITORY_READ_LIMIT
        proof_partitions = None
        unrepresentable_imports = (
            unrepresentable_import_proofs(assignment, components, evidence)
            if evidence is not None and components is not None else [])
        if plan_clusters is None and evidence is not None and components is not None:
            obligations, owners = code_proof_obligations(
                assignment, components, evidence, packet)
            obligation_windows = merge_repository_windows(obligations, line_limit)
            if obligation_windows:
                merged = merge_repository_windows([
                    *obligation_windows,
                    *((row['path'], row['line_start'], row['line_end'])
                      for row in window_row_list),
                ], line_limit)
                direct_calls = len(merged)
                window_row_list = repository_window_rows(merged)
                proof_partitions = (partition_proof_windows(merged, owners, mandatory_limit)
                                    if direct_calls > mandatory_limit else [])
            else:
                proof_partitions = []
        patch_batch = batch if patch_set['read_mode'] == 'chunks' else 1
        patch_turns = (patch_calls + patch_batch - 1) // patch_batch
        source_segment_batch = source_segment_batch_limit(assignment['adapter'])
        source_segment_bytes = (SOURCE_SEGMENT_BATCH_VISIBLE_LIMIT
                                if assignment['adapter'] == 'claude' else None)
        segment_turns = source_segment_turn_count(
            packet['required_source_ranges'], source_segment_batch, source_segment_bytes)
        direct_batch = 2 if assignment['adapter'] == 'claude' else 1
        direct_turns = (direct_calls + direct_batch - 1) // direct_batch
        projected = (patch_turns + packet_calls + segment_turns + direct_turns
                     + 1 + refutation_reserve
                     + 1 + PROVIDER_TURN_RESERVE)
        seats[seat] = {
            'patch_proof_calls': patch_calls,
            'patch_proof_turns': patch_turns,
            'source_packet_calls': packet_calls,
            'source_packet_turns': packet_calls,
            'source_segment_calls': segment_calls,
            'source_segment_turns': segment_turns,
            'mandatory_repository_reads': direct_calls,
            'mandatory_repository_read_turns': direct_turns,
            'mandatory_window_rows': window_row_list,
            'repository_source_target': target_value,
            'evidence_index_turns': 1,
            'repository_refutation_turns': refutation_reserve,
            'final_result_turns': 1,
            'projected_turns': projected,
            'provider_turn_limit': CLAUDE_MAX_TURNS if assignment['adapter'] == 'claude' else None,
            'unrepresentable_import_proofs': unrepresentable_imports,
        }
        if model_budgets:
            seats[seat].update(
                repository_expansion_call_limit=expansion_limit,
                repository_refutation_call_reserve=refutation_reserve,
                mandatory_repository_read_limit=mandatory_limit,
            )
        if proof_partitions is not None:
            seats[seat]['proof_partitions'] = proof_partitions
        if context_budgets is not None:
            patch_backed_navigation = (context.get('patch_backed_navigation_reused', False)
                                       and assignment['adapter'] == 'codex')
            reference_tokens = 0
            if patch_backed_navigation:
                references = [context_budget.PATCH_REFERENCE_HEADING]
                references.extend(
                    context_budget.compact_patch_reference(
                        row['path'], row['line_start'], row['line_end'],
                        row['patch_proof']['patch_line_start'], row['patch_proof']['patch_line_end'])
                    for row in packet['required_source_ranges'] if row.get('patch_proof'))
                reference_tokens = math.ceil(context_budget.context_tokens(
                    b'\n'.join(references) + b'\n', context_budget.PROMPT_BYTES_PER_TOKEN))
            seats[seat]['projected_context_tokens'] = context_budget.projected_context_tokens(
                patch_read_sizes(assignment, patch_set),
                [shard['bytes'] for shard in packet['shards']],
                [segment['raw_bytes'] for row in packet['required_source_ranges']
                 for segment in row['segments']],
                headroom=not patch_backed_navigation,
                instruction_bytes=instruction_bytes) + reference_tokens
            seats[seat]['context_budget_tokens'] = context_budgets.get(seat)
    capacity = {
        'schema_version': 2 if model_budgets else 1,
        'repository_expansion_call_limit': REPOSITORY_EXPANSION_CALL_LIMIT,
        'repository_refutation_call_reserve': REPOSITORY_REFUTATION_CALL_RESERVE,
        'mandatory_repository_read_limit': MANDATORY_REPOSITORY_READ_LIMIT,
        'provider_turn_reserve': PROVIDER_TURN_RESERVE,
        'seats': seats,
    }
    if context_budgets is not None and instruction_bytes > context_budget.INSTRUCTION_BASELINE_BYTES:
        capacity['instruction_bytes'] = instruction_bytes
    return capacity


def capacity_refusal_rows(capacity):
    rows = []
    for seat, row in capacity['seats'].items():
        limit = row.get('mandatory_repository_read_limit',
                        capacity['mandatory_repository_read_limit'])
        if row['mandatory_repository_reads'] > limit:
            item = {
                'seat': seat, 'limit': limit, 'count': row['mandatory_repository_reads'],
                'target': row.get('repository_source_target'),
                'windows': row.get('mandatory_window_rows') or [],
            }
            if row.get('proof_partitions'):
                item['partitions'] = row['proof_partitions']
            rows.append(item)
    return rows


def task_capacity_errors(capacity):
    errors = []
    for seat, row in capacity['seats'].items():
        limit = row.get('mandatory_repository_read_limit',
                        capacity['mandatory_repository_read_limit'])
        if row.get('unrepresentable_import_proofs'):
            errors.append('task has unreadable import candidates for ' + seat)
        if row['mandatory_repository_reads'] > limit:
            windows = row.get('mandatory_window_rows') or []
            target = row.get('repository_source_target')
            count = row['mandatory_repository_reads']
            partitions = row.get('proof_partitions') or []
            if partitions:
                errors.append(format_proof_refusal(
                    seat, limit, count, target, windows, partitions))
            else:
                errors.append(format_capacity_refusal(seat, limit, count, target, windows))
        turn_limit = row['provider_turn_limit']
        if turn_limit is not None and row['projected_turns'] > turn_limit:
            errors.append('task exceeds provider turn capacity: ' + seat)
    return errors


def assigned_patch_bodies(session, manifest):
    bodies = {}
    for seat, assignment in manifest['assignments'].items():
        path = Path(assignment['patch'])
        if path.parent.resolve() != Path(session).resolve() or path.is_symlink():
            raise ValueError('assigned patch is outside the evidence session: ' + seat)
        bodies[seat] = path.read_bytes()
        if digest(bodies[seat]) != assignment['patch_sha256']:
            raise ValueError('assigned patch changed after prepare: ' + seat)
    return bodies


def validate_source_context_bytes(repo, session, manifest, entries_by_tree=None, blob_lines=None):
    """Bind recorded source packet ranges to their exact snapshot blobs."""
    context = manifest['source_context']
    entries_by_tree = {} if entries_by_tree is None else entries_by_tree
    blob_lines = {} if blob_lines is None else blob_lines

    def expected_bytes(row):
        tree = row['blob_tree']
        # Not setdefault: its eager default ran a whole-tree ls-tree per source row.
        if tree not in entries_by_tree:
            entries_by_tree[tree] = repo.entries(tree)
        entries = entries_by_tree[tree]
        if entries.get(row['path']) != (row['blob_mode'], row['blob_oid']):
            raise ValueError('source context blob identity mismatch: ' + row['path'])
        key = (row['blob_mode'], row['blob_oid'])
        if key not in blob_lines:
            raw = repo.blob(key)
            if raw is OVERSIZED_BLOB:
                raise ValueError('source context blob is oversized: ' + row['path'])
            blob_lines[key] = split_lf_lines(raw)
        if not 1 <= row['line_start'] <= row['line_end'] <= len(blob_lines[key]):
            raise ValueError('source context blob identity mismatch: ' + row['path'])
        return b''.join(blob_lines[key][row['line_start'] - 1:row['line_end']])

    patch_indexes = {}
    for seat, packet in context['seats'].items():
        seat_adapter = manifest.get('assignments', {}).get(seat, {}).get('adapter')
        segment_visible_limit, segment_single_line_limit = source_segment_limits(seat_adapter)
        for shard in packet['shards']:
            payload = read_json(session / shard['artifact'])
            for row in source_shard_entries(shard, payload):
                if expected_bytes(row) != row['content'].encode():
                    raise ValueError('source context content does not match snapshot: ' + row['path'])
        for row in packet['omitted_source_ranges']:
            if digest(expected_bytes(row)) != row['content_sha256']:
                raise ValueError('omitted source content does not match snapshot: ' + row['path'])
        for row in packet['required_source_ranges']:
            parent = expected_bytes(row)
            source_entry = {
                key: value for key, value in row.items()
                if key not in ('required_payload_bytes',
                               'required_payload_predicted_visible_bytes', 'segments',
                               'patch_proof', 'reused_navigation')}
            source_entry['content'] = ''
            payload_bytes, visible_bytes = source_payload_metrics(
                context['snapshot_tree'], context['base_tree'], seat, 1, 1, [source_entry],
                json_content_bytes(parent.decode()))
            if (payload_bytes != row['required_payload_bytes']
                    or visible_bytes != row['required_payload_predicted_visible_bytes']):
                raise ValueError('required source payload size does not match snapshot: ' + row['path'])
            key = (row['blob_mode'], row['blob_oid'])
            canonical = partition_source_segments(
                blob_lines[key], row['line_start'], row['line_end'],
                visible_limit=segment_visible_limit,
                single_line_limit=segment_single_line_limit)
            if 'patch_proof' in row:
                if seat not in patch_indexes:
                    patch_indexes[seat] = patch_new_side_index(
                        assigned_patch_bodies(session, {'assignments': {
                            seat: manifest['assignments'][seat]}})[seat])
                if (patch_proof(patch_indexes[seat], dict(row, segments=canonical),
                                blob_lines[key]) != row['patch_proof']
                        or digest(parent) != row['content_sha256']):
                    raise ValueError('patch-proven source range does not match the assigned '
                                     'patch: ' + row['path'])
                continue
            recorded = [{key: value for key, value in segment.items() if key != 'artifact'}
                        for segment in row['segments']]
            if recorded != canonical:
                raise ValueError('required source segments are not canonical: ' + row['path'])
            rebuilt_hash = hashlib.sha256()
            rebuilt_bytes = 0
            for segment in row['segments']:
                part = expected_bytes(dict(row, line_start=segment['line_start'],
                                           line_end=segment['line_end']))
                artifact = session / segment['artifact']
                if (len(part) != segment['raw_bytes']
                        or digest(part) != segment['content_sha256']
                        or artifact.read_bytes() != part
                        or len(part) + (segment['line_end'] - segment['line_start'] + 1) \
                        * SOURCE_SEGMENT_PREFIX_RESERVE != segment['predicted_visible_bytes']):
                    raise ValueError('required source segment does not match snapshot: ' + row['path'])
                rebuilt_hash.update(part)
                rebuilt_bytes += len(part)
            if (rebuilt_bytes != len(parent) or rebuilt_hash.hexdigest() != digest(parent)
                    or digest(parent) != row['content_sha256']):
                raise ValueError('required source content does not match snapshot: ' + row['path'])


def validate_source_context_snapshot(repo, session, manifest, canonical_changes=None,
                                     canonical_delta=None, manifest_sha256=None):
    context = manifest['source_context']
    mirror = replacement_mirror(session, manifest)
    entries_by_tree = {}
    blob_lines = {}
    validate_source_context_bytes(repo, session, manifest, entries_by_tree, blob_lines)
    if context['enabled']:
        clusters = manifest.get('plan', {}).get('clusters')
        key = (_source_context_reconstruction_key(
            repo, session, manifest, manifest_sha256, canonical_changes, canonical_delta)
            if manifest_sha256 is not None else None)
        cached = SOURCE_CONTEXT_RECONSTRUCTION_MEMO.get(key) if key is not None else None
        if cached is None:
            if canonical_changes is None:
                _, hunks, categories, _ = repo.changes(
                    manifest['base_tree'], manifest['snapshot_tree'])
            else:
                hunks, categories = canonical_changes
            context_hunks = hunks
            if (manifest['phase'] == 'verification' and not manifest['fallback_reason']
                    and verification_specialist_mode(
                        manifest['assignments'], manifest['mechanical_owner']) == 'delta'):
                if canonical_delta is None:
                    prior = prior_coverage(
                        session, repo, manifest['base_tree'], manifest['predecessor'])
                    if prior['status'] != 'valid':
                        raise ValueError('invalid source context predecessor: ' + str(prior['reason']))
                    _, delta_hunks, delta_categories, _ = repo.changes(
                        prior['coverage']['snapshot_tree'], manifest['snapshot_tree'])
                else:
                    delta_hunks, delta_categories = canonical_delta
                context_hunks = source_context_hunks(hunks, delta_hunks, delta_categories)
            expected_hunks = context_hunks if context_hunks != hunks else None
            if mirror is not None:
                expected_hunks = mirrored_context_hunks(mirror, True)
        else:
            expected_hunks = cached['source_context_hunks']
        recorded = read_json(session / f"r{manifest['label']}-evidence.json")
        if recorded.get('source_context_hunks') != expected_hunks:
            raise ValueError('source context hunks do not match the actual snapshot delta')
        if cached is None:
            canonical_facts = facts(repo, manifest['snapshot_tree'], hunks, categories,
                                    manifest['base_tree'], entries_by_tree)
            partition_proof = None
            if manifest.get('partitioned_shares'):
                dependencies = canonical_facts['dependencies']
                partition_proof = (dependencies, historical_partition_edges(
                    repo, manifest['base_tree'], manifest['semantic_paths'], dependencies))
        else:
            partition_proof = cached.get('partition_proof')
        if partition_proof is not None:
            dependencies, history = partition_proof
            if recorded['dependencies'] != dependencies:
                raise ValueError('partition dependencies do not match the frozen snapshot')
            if manifest['partition_history'] != history:
                raise ValueError('historical partition dependencies do not match the frozen base')
        if cached is None:
            canonical_facts['hunks'] = hunks
            if expected_hunks is not None:
                canonical_facts['source_context_hunks'] = expected_hunks
            canonical_facts = source_context_evidence(
                repo, manifest['snapshot_tree'], canonical_facts, entries_by_tree)
            roster = read_json(session / 'roster.json')
            roster = with_manifest_workhorse(session, roster, manifest)
            ordered_assignments = {
                row['seat']: manifest['assignments'][row['seat']]
                for row in roster['seats']
                if row.get('seat') in manifest['assignments']}
            inputs = source_context_inputs(
                repo, manifest['snapshot_tree'], manifest['base_tree'], canonical_facts,
                manifest['components'], clusters, entries_by_tree, blob_lines)
            canonical = plan_source_context(
                manifest['snapshot_tree'], manifest['base_tree'], canonical_facts,
                manifest['components'], ordered_assignments,
                source_packet_owner(manifest, mirror),
                'r' + manifest['label'], inputs, True, clusters,
                assigned_patch_bodies(session, manifest), compact=context.get('compact_proofs', False),
                reuse_patch_navigation=context.get('patch_backed_navigation_reused', False),
                compact_navigation_packets=context.get('compact_navigation_packets', False))
        else:
            canonical = cached['canonical']
        identity_keys = ('path', 'blob_tree', 'blob_oid', 'blob_mode', 'line_start',
                         'line_end', 'content_sha256')

        def target_identity(packet):
            target = repository_source_target(packet, manifest['snapshot_tree'])
            return {key: target[key] for key in identity_keys} if target is not None else None

        for seat, packet in context['seats'].items():
            expected = canonical['seats'][seat]
            if clusters is None:
                shards = [{key: value for key, value in shard.items() if key != 'sha256'}
                          for shard in packet['shards']]
                if (shards != expected['shards'] or any(
                        packet[field] != expected[field]
                        for field in ('omitted', 'omitted_source_ranges',
                                      'required_source_ranges'))):
                    raise ValueError('code source proofs do not match canonical snapshot: ' + seat)
            if target_identity(packet) != target_identity(expected):
                raise ValueError('source context target does not match canonical snapshot: ' + seat)
            if packet['source_read_required'] is not expected['source_read_required']:
                raise ValueError('invalid source context read requirement: ' + seat)
        if cached is None and key is not None:
            SOURCE_CONTEXT_RECONSTRUCTION_MEMO[key] = {
                'canonical': canonical,
                'source_context_hunks': expected_hunks,
                'partition_proof': partition_proof,
            }


def generation_stem(manifest, generations, seat):
    """The file stem of an assignment's chosen result: a replacement runs under its own seat."""
    row = (generations or {}).get(seat)
    return f"r{row['label']}-{row['seat']}" if row else f"r{manifest['label']}-{seat}"


MIRRORED_SCOPES = ('full', 'semantic', 'share')


def replacement_mirror(session, manifest):
    """The failed parent assignment a replacement reproduces, or None.

    A replacement of a full, semantic or share assignment takes its scope, components
    and patch instead of the full cumulative state. A delta or closure parent, and a manifest
    prepared before the binding carried `mirrors_parent`, keep the full-scope child.
    """
    binding = manifest.get('parent_assignment')
    if not isinstance(binding, dict) or binding.get('mirrors_parent') is not True:
        return None
    parent = read_json(session / binding['manifest'])
    assignment = parent['assignments'][binding['seat']]
    if assignment['scope'] not in MIRRORED_SCOPES:
        return None
    return {'manifest': parent, 'seat': binding['seat'], 'assignment': assignment,
            'evidence_path': session / f"r{parent['label']}-evidence.json"}


def mirrored_components(mirror, executor, owner):
    ids = set(mirror['assignment']['components'])
    narrow = not mirror['assignment']['full_state']
    return [dict(component, full_state_owner=owner, prior_owners=[],
                 specialists=[executor] if narrow and component['id'] in ids else [])
            for component in mirror['manifest']['components']]


def mirrored_context_hunks(mirror, enabled):
    if mirror is None or not enabled:
        return None
    return read_json(mirror['evidence_path']).get('source_context_hunks')


def source_packet_owner(manifest, mirror):
    """The seat holding the integration packet role, None when the parent was a specialist."""
    if mirror is not None and (
            mirror['manifest']['source_context']['seats'][mirror['seat']]['role'] != 'integration'):
        return None
    return manifest['mechanical_owner']


def replacement_assignment_matches(binding, parent, child):
    if binding.get('mirrors_parent') is True and parent['scope'] in MIRRORED_SCOPES:
        return all(child.get(key) == parent.get(key) for key in (
            'scope', 'full_state', 'components', 'patch_sha256', 'patch_bytes', 'patch_lines',
            'share_of', 'share_paths', 'partition_interfaces', 'historical_partition_interfaces'))
    return child['scope'] == 'full'


def finding_ownership(session, manifest, generations=None):
    found = {}
    for seat in manifest['assignments']:
        for finding in read_json(session / (generation_stem(manifest, generations, seat) + '.json'))['findings']:
            path = finding['file']
            if not within(path, manifest['scope']):
                raise ValueError('finding outside literal review scope: ' + path)
            identity = digest(encoded({'file': path, 'claim': ' '.join(finding['claim'].split())}))
            row = found.setdefault(identity, {'id': identity, 'file': path, 'claim': finding['claim'], 'owners': []})
            if seat not in row['owners']:
                row['owners'].append(seat)
    return [dict(found[key], owners=sorted(found[key]['owners'])) for key in sorted(found)]


def validate_share_assignments(manifest, full, components, mirror):
    """Each original logical assignment is fully covered by its physical shares."""
    assigned = manifest['assignments']
    shares = validate_share_records(manifest)
    members = {seat for seat, assignment in assigned.items() if 'share_of' in assignment}
    if not shares:
        if members and not (mirror is not None and mirror['assignment']['scope'] == 'share'):
            raise ValueError('capacity share without a share record')
        return
    owner = manifest['mechanical_owner']
    if (set(shares) & set(assigned)
            or members != {seat for record in shares.values() for seat in record['seats']}):
        raise ValueError('capacity shares do not replace their logical assignments')
    if (manifest['phase'] == 'verification'
            and verification_specialist_mode(assigned, owner) == 'delta'):
        raise ValueError('capacity shares do not apply to delta verification')
    partitioned = manifest.get('partitioned_shares', False)
    history = manifest.get('partition_history')
    semantic_paths = set(manifest['semantic_paths'])
    if partitioned and (not isinstance(history, list) or any(
            not isinstance(edge, dict) or set(edge) != {'source', 'target'}
            or edge['source'] not in semantic_paths or edge['target'] not in semantic_paths
            or edge['source'] == edge['target'] for edge in history)):
        raise ValueError('invalid historical partition dependencies')
    for logical, record in shares.items():
        relevant = [c for c in components if logical == owner or logical in c['specialists']]
        if record['components'] != [c['id'] for c in relevant]:
            raise ValueError('capacity shares do not cover their logical components: ' + logical)
        expected = (set(full) if logical == owner else
                    {path for component in relevant for path in component['files']})
        if logical == owner and semantic_paths != {
                path for component in relevant for path in component['files']}:
            raise ValueError('capacity share paths do not follow its components: ' + logical)
        bundle = assigned[record['seats'][0]].get('bundle')
        claimed = set()
        for seat in record['seats']:
            assignment = assigned[seat]
            paths = assignment.get('share_paths')
            if (assignment['share_of'] != logical or assignment['scope'] != 'share'
                    or assignment.get('bundle') != bundle or not isinstance(paths, list) or not paths
                    or any(not isinstance(path, str) for path in paths)
                    or paths != sorted(set(paths)) or not set(paths) <= expected or claimed & set(paths)):
                raise ValueError('invalid capacity share: ' + seat)
            included = [c for c in relevant if set(c['files']) & set(paths)]
            if (assignment.get('components') != [c['id'] for c in included]
                    or (not partitioned and any(not set(c['files']) <= set(paths) for c in included))):
                raise ValueError('capacity share paths do not follow its components: ' + seat)
            if (partitioned and assignment.get('partition_interfaces')
                    != partition_interfaces(paths, expected, relevant)):
                raise ValueError('capacity share dependency interfaces do not match its cut: ' + seat)
            if (partitioned and assignment.get('historical_partition_interfaces')
                    != partition_interfaces(paths, expected, relevant, history)):
                raise ValueError('capacity share historical interfaces do not match its cut: ' + seat)
            if not partitioned and ({'partition_interfaces', 'historical_partition_interfaces'} & assignment.keys()):
                raise ValueError('capacity share dependency interfaces require path partitions: ' + seat)
            if Path(assignment['patch']).read_bytes() != b''.join(full[path] for path in paths):
                raise ValueError('capacity share patch coverage mismatch: ' + seat)
            claimed.update(paths)
        if claimed != expected:
            raise ValueError('capacity shares do not partition their logical assignment: ' + logical)


def validate_components(session, manifest, evidence):
    selected = literal_scope(scope(session)['REV_SCOPE'], Path(scope(session)['REV_ROOT']))
    if manifest.get('scope') != selected:
        raise ValueError('manifest literal scope mismatch')
    for field in ('paths', 'semantic_paths', 'delta_paths'):
        paths = manifest.get(field)
        if not isinstance(paths, list) or any(not isinstance(p, str) or not within(p, selected) for p in paths) or paths != sorted(set(paths)):
            raise ValueError('invalid scoped path inventory: ' + field)
    prefix = 'r' + manifest['label']
    full = split_patch((session / f'{prefix}-full.patch').read_bytes(), manifest['paths'])
    semantic = split_patch((session / f'{prefix}-semantic.patch').read_bytes(), manifest['semantic_paths'])
    delta = split_patch((session / f'{prefix}-delta.patch').read_bytes(), manifest['delta_paths'])
    if not set(semantic) <= set(full) or any(full[p] != patch for p, patch in semantic.items()):
        raise ValueError('semantic patch does not match full patch')
    for field in ('symbols', 'call_sites', 'related_tests', 'gates', 'unresolved_imports'):
        if not isinstance(evidence.get(field), list) or any(not isinstance(r, dict) or not within(r.get('path'), selected) for r in evidence[field]):
            raise ValueError('evidence fact outside literal scope: ' + field)
    for obligation in evidence['unresolved_imports']:
        candidate_targets = obligation.get('candidate_targets')
        if (not isinstance(candidate_targets, list)
                or any(not isinstance(path, str) or not within(path, selected)
                       for path in candidate_targets)):
            raise ValueError('invalid import candidate targets')
        for field in ('candidate_symbols', 'candidate_route_symbols',
                      'candidate_search_ranges', 'config_ranges'):
            rows = obligation.get(field, [] if field == 'candidate_route_symbols' else None)
            if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not within(row.get('path'), selected)
                    or type(row.get('line_start')) is not int
                    or type(row.get('line_end')) is not int
                    or row['line_start'] < 1 or row['line_end'] < row['line_start']
                    for row in rows):
                raise ValueError('invalid import proof ranges: ' + field)
        unreadable = obligation.get('unreadable_candidate_targets')
        if (not isinstance(unreadable, list)
                or any(not isinstance(path, str) or not within(path, selected)
                       for path in unreadable)):
            raise ValueError('invalid unreadable import candidates')
    edges = evidence.get('dependencies')
    if not isinstance(edges, list) or any(not isinstance(e, dict) or not within(e.get('source'), selected)
                                         or not within(e.get('target'), selected) or not isinstance(e.get('kind'), str) for e in edges):
        raise ValueError('invalid dependency edge')
    components = manifest.get('components')
    if not isinstance(components, list) or any(not isinstance(c, dict) for c in components):
        raise ValueError('invalid dependency components')
    assigned = manifest['assignments']; owner = manifest['mechanical_owner']
    roster = read_json(session / 'roster.json')
    roster = with_manifest_workhorse(session, roster, manifest)
    logical = logical_assignments(manifest, validate_share_records(manifest))
    ordered = {row['seat']: logical[row['seat']] for row in roster['seats']
               if row['seat'] in logical and not row.get('share_of')}
    adaptive = (not manifest['fallback_reason'] and manifest['phase'] not in ('repair', 'numeric')
                and len(assigned) > 1)
    mirror = replacement_mirror(session, manifest)
    if manifest['phase'] == 'plan':
        routed_plan = any('plan_clusters' in assignment for assignment in assigned.values())
        closure_paths = manifest.get('plan', {}).get('closure_paths', [])
        closure = split_patch((session / f'{prefix}-plan-closure.patch').read_bytes(), closure_paths)
        if (not closure or set(closure) != set(closure_paths)
                or any(path not in full or full[path] != body for path, body in closure.items())):
            raise ValueError('plan closure patch does not match full patch')
        basis = closure
        proof_assignments = ({seat: assignment['plan_clusters']
                              for seat, assignment in assigned.items()}
                             if manifest['schema_version'] == 4 else None)
        expected = plan_components_for(
            basis, edges, ordered, owner, manifest['plan']['clusters'], routed_plan,
            proof_assignments)
    else:
        verification_mode = (verification_specialist_mode(assigned, owner)
                             if adaptive and manifest['phase'] == 'verification' else None)
        basis = delta if verification_mode == 'delta' else semantic
        expected = (mirrored_components(mirror, next(iter(assigned)), owner) if mirror is not None
                    else components_for(basis, edges, ordered, owner))
    if len(components) != len(expected):
        raise ValueError('component count mismatch')
    for component, reference in zip(components, expected):
        for key in ('id', 'files', 'boundary', 'edges', 'words', 'full_state_owner'):
            if component.get(key) != reference[key]:
                raise ValueError('component structure mismatch: ' + key)
        for key in ('specialists', 'prior_owners'):
            values = component.get(key)
            if not isinstance(values, list) or any(not isinstance(s, str) or s not in logical for s in values) or len(set(values)) != len(values):
                raise ValueError('invalid component ownership: ' + key)
        if adaptive and (not component['specialists'] or owner in component['specialists']):
            raise ValueError('semantic component lacks independent specialist')
        if manifest['phase'] != 'verification' and component['prior_owners']:
            raise ValueError('prior owners only belong to verification')
    if manifest['phase'] == 'plan':
        if components != plan_components_for(
                basis, edges, ordered, owner, manifest['plan']['clusters'], routed_plan,
                proof_assignments):
            raise ValueError('plan component routing is not canonical')
    else:
        # Not a finding on each first file: that file can sit in a neighbour's boundary. The owners
        # themselves are checked against the predecessor's findings when not offline.
        claimed = {c['id']: c['prior_owners'] for c in components}
        if components != (expected if mirror is not None else components_for(
                basis, edges, ordered, owner, prior_owners=claimed)):
            raise ValueError('component routing is not canonical')
    if adaptive and not components:
        raise ValueError('adaptive scope requires semantic components')
    plan_owned_paths = None
    if manifest['phase'] == 'plan' and manifest['schema_version'] == 4:
        patch_basis = (delta if manifest['plan']['delta_mode'] == 'receipt-delta'
                       else full)
        delta_assignments = {
            seat: assignment['delta_clusters'] for seat, assignment in assigned.items()}
        plan_owned_paths = plan_delta_paths(
            ordered, owner, manifest['plan']['clusters'], delta_assignments,
            edges, patch_basis)
    validate_share_assignments(manifest, full, components, mirror)
    for seat, assignment in assigned.items():
        if assignment.get('share_of') is not None:
            continue
        ids = [c['id'] for c in components if assignment['full_state'] or seat in c['specialists']]
        if assignment.get('components') != ids:
            raise ValueError('assignment component coverage mismatch')
        if not assignment['full_state']:
            if manifest['phase'] == 'plan' and manifest['schema_version'] == 4:
                paths = plan_owned_paths[seat]
                if assignment.get('delta_paths') != paths:
                    raise ValueError('plan delta path ownership mismatch')
            else:
                paths = {p for c in components if seat in c['specialists'] for p in c['files']}
            empty_plan_assignment = (manifest['phase'] == 'plan'
                                     and (manifest['schema_version'] == 4
                                          or assignment.get('plan_clusters') == []))
            expected_patch = b''.join(
                patch_basis[p] if manifest['phase'] == 'plan'
                and manifest['schema_version'] == 4 else basis[p]
                for p in sorted(paths))
            if ((not paths and not empty_plan_assignment)
                    or Path(assignment['patch']).read_bytes() != expected_patch):
                raise ValueError('specialist patch coverage mismatch: ' + seat)
    coverage_paths = instruction_coverage_paths(
        evidence, manifest['paths'], manifest.get('plan', {}).get('clusters'))
    instruction_paths = allowed_instruction_paths(coverage_paths)
    rows = manifest.get('instructions')
    if not isinstance(rows, list):
        raise ValueError('invalid applicable repository instructions')
    seen_slots = set()
    seen_digests = set()
    sort_keys = []
    for r in rows:
        if (not isinstance(r, dict) or set(r) != {'path', 'sha256'}
                or r.get('path') not in instruction_paths
                or not re.fullmatch('[0-9a-f]{64}', str(r.get('sha256')))):
            raise ValueError('invalid applicable repository instructions')
        owner, slot, rank = instruction_owner_and_rank(r['path'])
        slot_key = (owner.as_posix(), slot)
        digest_key = (owner.as_posix(), r['sha256'])
        if slot_key in seen_slots or digest_key in seen_digests:
            raise ValueError('invalid applicable repository instructions')
        seen_slots.add(slot_key)
        seen_digests.add(digest_key)
        sort_keys.append((len(owner.parts), owner.as_posix(), rank))
    if sort_keys != sorted(sort_keys):
        raise ValueError('invalid applicable repository instructions')


def validate_source_context(session, manifest, evidence):
    context = manifest.get('source_context')
    if expand_source_context(evidence.get('source_context')) != context or not isinstance(context, dict):
        raise ValueError('evidence/manifest mismatch: source_context')
    if set(context) - {'compact_proofs', 'patch_backed_navigation_reused', 'compact_navigation_packets'} != {
            'schema_version', 'enabled', 'snapshot_tree', 'base_tree',
                        'max_shard_bytes', 'packet_batch_limit', 'seats'}:
        raise ValueError('invalid source context structure')
    compact_proofs = context.get('compact_proofs', False)
    reuse_patch_navigation = context.get('patch_backed_navigation_reused', False)
    if (context['schema_version'] != 3 or type(context['enabled']) is not bool
            or ('compact_proofs' in context and (compact_proofs is not True
                or not context['enabled'] or manifest['phase'] == 'plan'))
            or ('patch_backed_navigation_reused' in context and (reuse_patch_navigation is not True
                or not compact_proofs or manifest['phase'] in ('numeric', 'plan')))
            or ('compact_navigation_packets' in context and (
                context['compact_navigation_packets'] is not True or not reuse_patch_navigation
                or manifest['phase'] not in ('verification', 'repair')))
            or context['snapshot_tree'] != manifest['snapshot_tree']
            or context['base_tree'] != manifest['base_tree']
            or context['max_shard_bytes'] != SOURCE_CONTEXT_LIMIT
            or context['packet_batch_limit'] != SOURCE_PACKET_BATCH_LIMIT
            or not isinstance(context['seats'], dict)
            or set(context['seats']) != set(manifest['assignments'])):
        raise ValueError('invalid source context identity')
    assigned = manifest['assignments']; components = manifest['components']
    component_by_id = {component['id']: component for component in components}
    owner = manifest['mechanical_owner'] if manifest['mechanical_owner'] in assigned else next(iter(assigned))
    integration = integration_seats(assigned, manifest['mechanical_owner'])
    mirror = replacement_mirror(session, manifest)
    if mirror is not None:
        if reuse_patch_navigation != mirror['manifest']['source_context'].get(
                'patch_backed_navigation_reused', False):
            raise ValueError('patch-backed navigation does not reproduce the parent assignment')
        if evidence.get('source_context_hunks') != mirrored_context_hunks(mirror, context['enabled']):
            raise ValueError('source context hunks do not reproduce the parent assignment')
    elif reuse_patch_navigation and any(a['adapter'] != 'codex' for a in assigned.values()):
        raise ValueError('patch-backed navigation fallback requires a Codex panel')
    elif 'source_context_hunks' in evidence and (
            not context['enabled'] or manifest['phase'] != 'verification'
            or manifest['fallback_reason']
            or verification_specialist_mode(assigned, owner) != 'delta'):
        raise ValueError('supplementary source context hunks require enabled delta verification')
    hunk_by_path = {}
    for hunk in evidence.get('source_context_hunks', evidence['hunks']):
        hunk_by_path.setdefault(hunk['path'], []).append(hunk['sha256'])
    seen_ranges = {}
    binding_cache = {}
    for seat, assignment in assigned.items():
        packet = context['seats'].get(seat)
        # mandatory_source_windows is optional, so a manifest written before it existed
        # (a stored fixture, or a restored receipt) still validates.
        if not isinstance(packet, dict) or set(packet) - {'mandatory_source_windows'} != {
                'role', 'components', 'hunk_sha256', 'shards', 'omitted',
                'omitted_source_ranges', 'required_source_ranges', 'source_read_required'}:
            raise ValueError('invalid source context seat: ' + seat)
        if 'mandatory_source_windows' in packet:
            windows = packet['mandatory_source_windows']
            capacity = manifest.get('task_capacity', {})
            capacity_row = capacity.get('seats', {}).get(seat, {})
            mandatory_limit = (mandatory_repository_read_limit_for_seat(
                packet['source_read_required'], capacity_row.get('repository_source_target'),
                assignment.get('model')) if capacity.get('schema_version') == 2
                else MANDATORY_REPOSITORY_READ_LIMIT)
            if not isinstance(windows, list) or len(windows) > mandatory_limit:
                raise ValueError('invalid mandatory source windows: ' + seat)
            for row in windows:
                if (not isinstance(row, dict) or set(row) != {'path', 'line_start', 'line_end'}
                        or not within(row['path'], manifest['scope'])
                        or type(row['line_start']) is not int or type(row['line_end']) is not int
                        or row['line_start'] < 1 or row['line_end'] < row['line_start']
                        or row['line_end'] - row['line_start'] + 1
                        > read_line_limit(assignment['adapter'])):
                    raise ValueError('invalid mandatory source window: ' + seat)
        expected_components = sorted(assignment['components'])
        relevant = source_components_for_assignment(assignment, components)
        expected_hunks = sorted({value for component in relevant for path in component['files']
                                 for value in hunk_by_path.get(path, [])})
        role = (mirror['manifest']['source_context']['seats'][mirror['seat']]['role']
                if mirror is not None else 'integration' if seat in integration else 'specialist')
        if (packet['role'] != role
                or packet['components'] != expected_components or packet['hunk_sha256'] != expected_hunks):
            raise ValueError('source context assignment mismatch: ' + seat)
        omitted = packet['omitted']
        if (not isinstance(omitted, dict) or set(omitted) != set(SOURCE_CONTEXT_REASONS)
                or any(type(value) is not int or value < 0 for value in omitted.values())
                or type(packet['source_read_required']) is not bool):
            raise ValueError('invalid source context omissions: ' + seat)
        shards = packet['shards']
        shard_limit = source_context_limit(assignment.get('adapter'))
        segment_visible_limit, segment_single_line_limit = source_segment_limits(
            assignment.get('adapter'))
        if not context['enabled'] and (
                shards or packet['omitted_source_ranges'] or any(omitted.values())):
            raise ValueError('disabled source context contains packet data: ' + seat)
        limit = 3 if packet['role'] == 'integration' or manifest['phase'] == 'plan' else 1
        if not isinstance(shards, list):
            raise ValueError('source context shard count exceeded: ' + seat)
        priorities = []
        navigation_count = 0
        seen_compact = False
        for index, shard in enumerate(shards, 1):
            if not isinstance(shard, dict) or set(shard) - {'compact'} != {
                    'artifact', 'sha256', 'bytes', 'predicted_visible_bytes', 'entries', 'ranges'}:
                raise ValueError('invalid source context shard metadata: ' + seat)
            compact = shard.get('compact', False)
            if 'compact' in shard and (compact is not True or not compact_proofs):
                raise ValueError('invalid compact source packet marker: ' + seat)
            if compact:
                seen_compact = True
            else:
                navigation_count += 1
                if seen_compact or navigation_count > limit:
                    raise ValueError('source context shard count or order invalid: ' + seat)
            name = f"r{manifest['label']}-{seat}-source-context-{index}.json"
            if (shard['artifact'] != name or not re.fullmatch(r'[0-9a-f]{64}', str(shard['sha256']))
                    or type(shard['bytes']) is not int or shard['bytes'] > shard_limit
                    or type(shard['predicted_visible_bytes']) is not int
                    or shard['predicted_visible_bytes'] > shard_limit
                    or type(shard['entries']) is not int or shard['entries'] < 1
                    or not isinstance(shard['ranges'], list)):
                raise ValueError('invalid source context shard bounds: ' + seat)
            raw = (session / name).read_bytes()
            if (len(raw) != shard['bytes'] or digest(raw) != shard['sha256']
                    or predicted_source_visible_bytes(raw) != shard['predicted_visible_bytes']):
                raise ValueError('source context shard hash mismatch: ' + name)
            payload = read_json(session / name)
            if (not isinstance(payload, dict)
                    or set(payload) != {'schema_version', 'snapshot_tree', 'base_tree', 'seat',
                                        'shard_index', 'shard_count', 'entries'}
                    or payload['schema_version'] != (2 if compact else 1)
                    or payload['snapshot_tree'] != manifest['snapshot_tree']
                    or payload['base_tree'] != manifest['base_tree'] or payload['seat'] != seat
                    or payload['shard_index'] != index or payload['shard_count'] != len(shards)
                    or not isinstance(payload['entries'], list) or len(payload['entries']) != shard['entries']):
                raise ValueError('invalid source context shard payload: ' + name)
            ranges = []
            for entry in source_shard_entries(shard, payload):
                keys = {'path', 'line_start', 'line_end', 'reasons', 'component_ids', 'hunk_binding_sha256',
                        'blob_oid', 'blob_mode', 'blob_tree', 'content_sha256', 'priority', 'content'}
                if not isinstance(entry, dict) or set(entry) != keys:
                    raise ValueError('invalid source context range structure: ' + name)
                if (not within(entry['path'], manifest['scope'])
                        or type(entry['line_start']) is not int or type(entry['line_end']) is not int
                        or entry['line_start'] < 1 or entry['line_end'] < entry['line_start']
                        or type(entry['priority']) is not int or entry['priority'] < 0
                        or not isinstance(entry['content'], str)
                        or digest(entry['content'].encode()) != entry['content_sha256']
                        or len(split_lf_lines(entry['content'].encode())) != entry['line_end'] - entry['line_start'] + 1
                        or entry['blob_mode'] not in ('100644', '100755')
                        or entry['blob_tree'] not in (context['snapshot_tree'], context['base_tree'])
                        or (compact and entry['blob_tree'] != context['snapshot_tree'])
                        or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', str(entry['blob_oid']))):
                    raise ValueError('invalid source context range: ' + name)
                reasons = entry['reasons']; component_ids = entry['component_ids']
                binding_key = tuple(component_ids) if isinstance(component_ids, list) else None
                if (binding_key is not None and binding_key not in binding_cache
                        and set(component_ids) <= set(expected_components)):
                    binding_cache[binding_key] = hunk_binding(
                        component_ids, component_by_id, hunk_by_path)
                binding_hash = binding_cache.get(binding_key)
                if (not isinstance(reasons, list) or not reasons or len(reasons) != len(set(reasons))
                        or any(reason.split(':', 1)[0] not in SOURCE_CONTEXT_REASONS for reason in reasons)
                        or not isinstance(component_ids, list) or not component_ids
                        or component_ids != sorted(set(component_ids)) or not set(component_ids) <= set(expected_components)
                        or entry.get('hunk_binding_sha256') != binding_hash):
                    raise ValueError('invalid source context mapping: ' + name)
                priorities.append(entry['priority'])
                seen_ranges.setdefault((seat, entry['path'], entry['blob_tree']), []).append(
                    (entry['line_start'], entry['line_end']))
                ranges.append({key: value for key, value in entry.items() if key != 'content'})
            if ranges != shard['ranges']:
                raise ValueError('source context manifest range mismatch: ' + name)
        if priorities != sorted(priorities) or len(priorities) != len(set(priorities)):
            raise ValueError('source context priority order mismatch: ' + seat)
        omitted_ranges = packet['omitted_source_ranges']
        omitted_keys = {'path', 'line_start', 'line_end', 'reasons', 'component_ids',
                        'hunk_binding_sha256', 'blob_oid', 'blob_mode', 'blob_tree',
                        'content_sha256', 'priority'}
        if (not isinstance(omitted_ranges, list)
                or omitted_ranges != sorted(omitted_ranges, key=lambda row: row.get('priority', -1))):
            raise ValueError('noncanonical omitted source ranges: ' + seat)
        for row in omitted_ranges:
            component_ids = row.get('component_ids') if isinstance(row, dict) else None
            binding_key = tuple(component_ids) if isinstance(component_ids, list) else None
            if (binding_key is not None and binding_key not in binding_cache
                    and set(component_ids) <= set(expected_components)):
                binding_cache[binding_key] = hunk_binding(
                    component_ids, component_by_id, hunk_by_path)
            if (not isinstance(row, dict) or set(row) != omitted_keys
                    or not within(row.get('path'), manifest['scope'])
                    or type(row.get('line_start')) is not int
                    or type(row.get('line_end')) is not int
                    or row['line_start'] < 1 or row['line_end'] < row['line_start']
                    or type(row.get('priority')) is not int or row['priority'] < 0
                    or row.get('blob_mode') not in ('100644', '100755')
                    or row.get('blob_tree') not in (context['snapshot_tree'], context['base_tree'])
                    or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', str(row.get('blob_oid')))
                    or not re.fullmatch(r'[0-9a-f]{64}', str(row.get('content_sha256')))
                    or not isinstance(row.get('reasons'), list) or not row['reasons']
                    or len(row['reasons']) != len(set(row['reasons']))
                    or any(reason.split(':', 1)[0] not in SOURCE_CONTEXT_REASONS
                           for reason in row['reasons'])
                    or component_ids != sorted(set(component_ids or []))
                    or not component_ids or not set(component_ids) <= set(expected_components)
                    or row.get('hunk_binding_sha256') != binding_cache.get(binding_key)):
                raise ValueError('invalid omitted source range: ' + seat)
            seen_ranges.setdefault((seat, row['path'], row['blob_tree']), []).append(
                (row['line_start'], row['line_end']))
        required = packet['required_source_ranges']
        range_keys = {'path', 'line_start', 'line_end', 'reasons', 'component_ids', 'hunk_binding_sha256',
                      'blob_oid', 'blob_mode', 'blob_tree', 'content_sha256', 'priority',
                      'required_payload_bytes', 'required_payload_predicted_visible_bytes', 'segments'}
        patch_proof_keys = {'patch_line_start', 'patch_line_end', 'target'}
        if (not isinstance(required, list)
                or required != sorted(required, key=lambda row: (
                    row.get('path', ''), row.get('blob_tree', ''), row.get('line_start', 0),
                    row.get('line_end', 0), row.get('priority', 0)))):
            raise ValueError('noncanonical required source ranges: ' + seat)
        for range_index, row in enumerate(required, 1):
            component_ids = row.get('component_ids')
            binding_key = tuple(component_ids) if isinstance(component_ids, list) else None
            if (binding_key is not None and binding_key not in binding_cache
                    and set(component_ids) <= set(expected_components)):
                binding_cache[binding_key] = hunk_binding(
                    component_ids, component_by_id, hunk_by_path)
            binding_hash = binding_cache.get(binding_key)
            payload_entry = {
                key: value for key, value in row.items()
                if key not in ('required_payload_bytes',
                               'required_payload_predicted_visible_bytes', 'segments',
                               'patch_proof', 'reused_navigation')}
            payload_entry['content'] = ''
            payload_lines = patch_display_lines(encoded({
                'schema_version': 1, 'snapshot_tree': context['snapshot_tree'],
                'base_tree': context['base_tree'], 'seat': seat, 'shard_index': 1,
                'shard_count': 1, 'entries': [payload_entry]}))
            if (not isinstance(row, dict) or set(row) - {'patch_proof', 'reused_navigation'} != range_keys
                    or ('reused_navigation' in row and (row['reused_navigation'] is not True
                        or not reuse_patch_navigation or 'patch_proof' not in row))
                    or not within(row.get('path'), manifest['scope'])
                    or type(row.get('line_start')) is not int or type(row.get('line_end')) is not int
                    or row['line_start'] < 1 or row['line_end'] < row['line_start']
                    or type(row.get('priority')) is not int or row['priority'] < 0
                    or row.get('blob_mode') not in ('100644', '100755')
                    or row.get('blob_tree') not in (context['snapshot_tree'], context['base_tree'])
                    or type(row.get('required_payload_bytes')) is not int
                    or row['required_payload_bytes'] < 1
                    or type(row.get('required_payload_predicted_visible_bytes')) is not int
                    or row['required_payload_predicted_visible_bytes']
                    != row['required_payload_bytes'] \
                    + payload_lines * SOURCE_SEGMENT_PREFIX_RESERVE
                    or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', str(row.get('blob_oid')))
                    or not re.fullmatch(r'[0-9a-f]{64}', str(row.get('content_sha256')))
                    or not isinstance(row.get('reasons'), list) or not row['reasons']
                    or len(row['reasons']) != len(set(row['reasons']))
                    or any(reason.split(':', 1)[0] not in SOURCE_CONTEXT_REASONS for reason in row['reasons'])
                    or component_ids != sorted(set(component_ids or []))
                    or not component_ids or not set(component_ids) <= set(expected_components)
                    or row.get('hunk_binding_sha256') != binding_hash):
                raise ValueError('invalid required source range: ' + seat)
            segments = row['segments']
            segment_keys = {'index', 'line_start', 'line_end', 'raw_bytes',
                            'predicted_visible_bytes', 'content_sha256', 'artifact'}
            if 'patch_proof' in row:
                proof = row['patch_proof']
                target = proof.get('target') if isinstance(proof, dict) else None
                if (segments != [] or row['blob_tree'] != context['snapshot_tree']
                        or not isinstance(proof, dict) or set(proof) != patch_proof_keys
                        or type(proof['patch_line_start']) is not int
                        or type(proof['patch_line_end']) is not int
                        or not 1 <= proof['patch_line_start'] <= proof['patch_line_end']
                        <= assignment['patch_lines']
                        or not isinstance(target, dict)
                        or set(target) != {'line_start', 'line_end', 'content_sha256'}
                        or target['line_start'] != row['line_start']
                        or type(target['line_end']) is not int
                        or not row['line_start'] <= target['line_end'] <= row['line_end']
                        or not re.fullmatch(r'[0-9a-f]{64}', str(target['content_sha256']))):
                    raise ValueError('invalid patch-proven source range: ' + seat)
                seen_ranges.setdefault((seat, row['path'], row['blob_tree']), []).append(
                    (row['line_start'], row['line_end']))
                continue
            if (not isinstance(segments, list) or not segments
                    or [segment.get('index') for segment in segments] != list(range(1, len(segments) + 1))
                    or segments[0].get('line_start') != row['line_start']
                    or segments[-1].get('line_end') != row['line_end']):
                raise ValueError('invalid required source segments: ' + seat)
            cursor = row['line_start']
            for segment in segments:
                expected_name = (f"r{manifest['label']}-{seat}-source-segment-{range_index:03d}-"
                                 f"{segment.get('index', 0):03d}.txt")
                artifact = session / expected_name
                try:
                    metadata = artifact.lstat()
                    artifact_safe = (not artifact.is_symlink() and artifact.is_file()
                                     and metadata.st_nlink == 1)
                    raw = artifact.read_bytes() if artifact_safe else b''
                except OSError:
                    artifact_safe = False
                    raw = b''
                if (not isinstance(segment, dict) or set(segment) != segment_keys
                        or type(segment.get('line_start')) is not int
                        or type(segment.get('line_end')) is not int
                        or segment['line_start'] != cursor
                        or segment['line_end'] < segment['line_start']
                        or segment['line_end'] - segment['line_start'] + 1 > SOURCE_SEGMENT_LINE_LIMIT
                        or type(segment.get('raw_bytes')) is not int or segment['raw_bytes'] < 1
                        or type(segment.get('predicted_visible_bytes')) is not int
                        or segment['predicted_visible_bytes'] != segment['raw_bytes'] \
                        + (segment['line_end'] - segment['line_start'] + 1) * SOURCE_SEGMENT_PREFIX_RESERVE
                        or segment['predicted_visible_bytes'] > (
                            segment_single_line_limit
                            if segment['line_start'] == segment['line_end']
                            else segment_visible_limit)
                        or not re.fullmatch(r'[0-9a-f]{64}', str(segment.get('content_sha256')))
                        or segment.get('artifact') != expected_name or not artifact_safe
                        or len(raw) != segment.get('raw_bytes')
                        or digest(raw) != segment.get('content_sha256')):
                    raise ValueError('invalid required source segment: ' + seat)
                cursor = segment['line_end'] + 1
            if cursor != row['line_end'] + 1:
                raise ValueError('incomplete required source segments: ' + seat)
            seen_ranges.setdefault((seat, row['path'], row['blob_tree']), []).append(
                (row['line_start'], row['line_end']))
        represented_omissions = [row for row in required if not row.get('reused_navigation')] + omitted_ranges
        required_counts = Counter(
            reason.split(':', 1)[0] for row in represented_omissions for reason in row['reasons'])
        if any(required_counts[key] > omitted[key] for key in SOURCE_CONTEXT_REASONS):
            raise ValueError('source omission ranges exceed omitted identities')
        expected_read_required = repository_source_read_required(
            packet, context['enabled'], context['snapshot_tree'], assignment)
        if packet['source_read_required'] is not expected_read_required:
            raise ValueError('invalid source context read requirement: ' + seat)
    for ranges in seen_ranges.values():
        ordered = sorted(ranges)
        for left, right in zip(ordered, ordered[1:]):
            if right[0] <= left[1]:
                raise ValueError('overlapping source context ranges were not merged')


def validate_patch_sets(session, manifest, expected_artifacts):
    sets = manifest.get('patch_sets')
    enabled = manifest.get('patch_chunks_enabled')
    mode = manifest.get('patch_chunks_mode')
    effective = manifest.get('patch_chunks_effective_mode')
    if (not isinstance(sets, dict) or type(enabled) is not bool
            or mode not in ('auto', '0', '1') or effective not in ('auto', '0', '1')
            or enabled is not (mode != '0')
            or (mode != 'auto' and effective != mode)
            or (mode == 'auto' and effective not in ('auto', '1'))):
        raise ValueError('invalid patch set manifest structure')
    expected_ids = [f'p{index:02d}' for index in range(1, len(sets) + 1)]
    if list(sets) != expected_ids:
        raise ValueError('noncanonical patch set order')
    used = []
    identities = {}
    set_limits = {}
    for seat, assignment in manifest['assignments'].items():
        set_id = assignment.get('patch_set')
        mode = assignment.get('patch_read_mode')
        if set_id not in sets or mode not in ('chunks', 'windows'):
            raise ValueError('invalid assignment patch set: ' + seat)
        patch_set = sets[set_id]
        if mode != patch_set.get('read_mode'):
            raise ValueError('assignment patch mode mismatch: ' + seat)
        if (assignment['patch_sha256'], assignment['patch_bytes'], assignment['patch_lines']) != (
                patch_set.get('patch_sha256'), patch_set.get('patch_bytes'), patch_set.get('patch_lines')):
            raise ValueError('assignment patch set identity mismatch: ' + seat)
        limits = patch_chunk_limits(assignment.get('adapter'))
        if set_id in set_limits and set_limits[set_id] != limits:
            raise ValueError('patch set mixes incompatible adapter limits: ' + set_id)
        set_limits[set_id] = limits
        key = (assignment['patch_sha256'], *limits)
        if key in identities and identities[key] != set_id:
            raise ValueError('identical assigned patches use different patch sets')
        identities[key] = set_id
        used.append(set_id)
    if set(used) != set(sets):
        raise ValueError('unused patch set')
    for set_id, patch_set in sets.items():
        if not isinstance(patch_set, dict) or set(patch_set) != {
                'patch_sha256', 'patch_bytes', 'patch_lines', 'read_mode', 'chunks'}:
            raise ValueError('invalid patch set: ' + set_id)
        matching = next(assignment for assignment in manifest['assignments'].values()
                        if assignment['patch_set'] == set_id)
        raw_limit, visible_limit = set_limits[set_id]
        raw = Path(matching['patch']).read_bytes()
        if (patch_set['patch_sha256'] != digest(raw)
                or type(patch_set['patch_bytes']) is not int or patch_set['patch_bytes'] != len(raw)
                or type(patch_set['patch_lines']) is not int
                or patch_set['patch_lines'] != len(split_lf_lines(raw))
                or patch_set['read_mode'] not in ('chunks', 'windows')
                or not isinstance(patch_set['chunks'], list)):
            raise ValueError('invalid patch set identity: ' + set_id)
        try:
            partitioned = (partition_patch_chunks(raw, raw_limit=raw_limit, visible_limit=visible_limit)
                           if effective != '0' else [])
        except (UnicodeDecodeError, ValueError):
            partitioned = []
        expected_mode = patch_chunk_mode(raw, partitioned, effective, visible_limit=visible_limit)
        if patch_set['read_mode'] != expected_mode:
            raise ValueError('invalid patch set mode: ' + set_id)
        if expected_mode == 'windows':
            if patch_set['chunks']:
                raise ValueError('window patch set contains chunks: ' + set_id)
            continue
        if len(patch_set['chunks']) != len(partitioned):
            raise ValueError('patch chunk count mismatch: ' + set_id)
        reconstructed = []
        for index, (row, expected) in enumerate(zip(patch_set['chunks'], partitioned), 1):
            if not isinstance(row, dict) or set(row) != {
                    'artifact', 'index', 'byte_start', 'byte_end', 'bytes', 'display_lines',
                    'predicted_visible_bytes', 'starts_mid_line', 'ends_mid_line', 'sha256'}:
                raise ValueError('invalid patch chunk metadata: ' + set_id)
            content = expected.pop('content')
            name = f"r{manifest['label']}-patch-{set_id}-{index:03d}.txt"
            artifact = session / name
            try:
                metadata = artifact.lstat()
            except OSError as error:
                raise ValueError('missing patch chunk artifact: ' + name) from error
            if (row.get('artifact') != name or row != {'artifact': name, **expected}
                    or not stat.S_ISREG(metadata.st_mode) or artifact.is_symlink()
                    or metadata.st_nlink != 1 or artifact.read_bytes() != content
                    or row['bytes'] > raw_limit
                    or row['display_lines'] > PATCH_CHUNK_LINE_LIMIT
                    or row['predicted_visible_bytes'] > visible_limit):
                raise ValueError('invalid patch chunk artifact: ' + name)
            expected_artifacts.add(name)
            reconstructed.append(content)
        if b''.join(reconstructed) != raw:
            raise ValueError('patch chunks do not reconstruct assigned patch: ' + set_id)


def validate_plan(session, manifest, evidence, check_source, replay_searches=True,
                  offline=False, seen=None):
    plan = manifest.get('plan')
    if (manifest['schema_version'] not in (3, 4)
            or evidence.get('plan') != plan or not isinstance(plan, dict)):
        raise ValueError('invalid plan manifest binding')
    plan_keys = {'source', 'source_sha256', 'artifact', 'sha256', 'bytes', 'clusters',
                 'closure_paths'}
    if manifest['schema_version'] == 4:
        plan_keys |= {'routing_version', 'delta_mode', 'delta_reason', 'common_artifacts'}
        if 'reuse' in plan:
            plan_keys.add('reuse')
    if set(plan) != plan_keys:
        raise ValueError('invalid plan manifest structure')
    if manifest['schema_version'] == 4:
        common = [f"r{manifest['label']}-evidence.md"]
        if (plan['routing_version'] != 1
                or plan['delta_mode'] not in ('receipt-delta', 'cumulative-closure')
                or plan['common_artifacts'] != common
                or (plan['delta_mode'] == 'receipt-delta' and plan['delta_reason'] is not None)
                or (plan['delta_mode'] == 'cumulative-closure'
                    and (not isinstance(plan['delta_reason'], str) or not plan['delta_reason']))):
            raise ValueError('invalid receipt-relative plan routing')
    artifact_name = f"r{manifest['label']}-plan.md"
    source = Path(plan['source'])
    try:
        source.relative_to(session)
    except (TypeError, ValueError):
        raise ValueError('plan source is outside the session')
    artifact = session / artifact_name
    artifact_metadata = artifact.lstat(); raw = artifact.read_bytes()
    if (plan['artifact'] != artifact_name or plan['source_sha256'] != plan['sha256']
            or not re.fullmatch(r'[0-9a-f]{64}', str(plan['sha256']))
            or type(plan['bytes']) is not int or plan['bytes'] != len(raw)
            or plan['sha256'] != digest(raw) or artifact.is_symlink()
            or not stat.S_ISREG(artifact_metadata.st_mode) or artifact_metadata.st_nlink != 1):
        raise ValueError('plan snapshot identity mismatch')
    clusters = plan['clusters']
    if not isinstance(clusters, list) or not clusters:
        raise ValueError('invalid plan clusters')
    ids = []
    for cluster in clusters:
        base_keys = {'id', 'search_pattern', 'search_contract', 'paths', 'excluded'}
        if (not isinstance(cluster, dict) or set(cluster) not in (
                base_keys, base_keys | {'search_proof'})
                or not isinstance(cluster['id'], str) or not re.fullmatch(r'C-[A-Za-z0-9][A-Za-z0-9-]*', cluster['id'])
                or not isinstance(cluster['search_pattern'], str) or not cluster['search_pattern']
                or not isinstance(cluster['excluded'], list)
                or any(not isinstance(path, str) or not path for path in cluster['excluded'])
                or cluster['excluded'] != sorted(set(cluster['excluded']))
                or not isinstance(cluster['search_contract'], dict)
                or set(cluster['search_contract']) != {'engine', 'domain', 'pattern'}
                or cluster['search_contract'].get('engine') not in ('rg', 'grep-bre')
                or cluster['search_contract'].get('domain') != {
                    'rg': 'rg-complete-worktree',
                    'grep-bre': 'grep-complete-worktree',
                }.get(cluster['search_contract'].get('engine'))
                or cluster['search_contract'].get('pattern') != cluster['search_pattern']
                or not isinstance(cluster['paths'], list) or not cluster['paths']):
            raise ValueError('invalid plan cluster structure')
        ids.append(cluster['id'])
        proof = cluster.get('search_proof')
        if proof is not None:
            name = f"r{manifest['label']}-plan-search-{cluster['id']}.txt"
            artifact = session / name
            try:
                metadata = artifact.lstat()
                body = artifact.read_bytes()
            except OSError as error:
                raise ValueError('missing plan search artifact: ' + name) from error
            if (not isinstance(proof, dict) or set(proof) != {
                    'artifact', 'status', 'saturated', 'bytes', 'sha256', 'paths'}
                    or proof.get('artifact') != name
                    or proof.get('status') not in (0, 1)
                    or proof.get('saturated') is not False
                    or type(proof.get('bytes')) is not int or proof['bytes'] != len(body)
                    or proof.get('sha256') != digest(body)
                    or proof.get('paths') != plan_search_paths(body)
                    or artifact.is_symlink() or not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_nlink != 1):
                raise ValueError('invalid plan search proof: ' + cluster['id'])
        for row in cluster['paths']:
            if isinstance(row, dict):
                try:
                    validate_plan_range(row.get('line_start'), row.get('line_end'))
                except ValueError as error:
                    raise ValueError('invalid plan cluster path') from error
            if (not isinstance(row, dict) or set(row) != {
                    'path', 'line_start', 'line_end', 'token', 'resolution', 'field'}
                    or not within(row.get('path'), manifest['scope'])
                    or row.get('resolution') not in ('direct', 'basename')
                    or row.get('field') not in ('sites', 'test', 'tests', 'regression')
                    or not isinstance(row.get('token'), str) or not row['token']):
                raise ValueError('invalid plan cluster path')
        if proof is not None:
            sites = {row['path'] for row in cluster['paths'] if row['field'] == 'sites'}
            if not sites <= set(proof['paths']):
                raise ValueError('plan search proof omits a named site: ' + cluster['id'])
            # Re-checked here because the replay that would catch it is skipped on the
            # render and verify-panel paths.
            declared = {row['path'] for row in cluster['paths']}
            if reconcile_plan_sites(declared, cluster['excluded'], proof['paths']):
                raise ValueError('plan search proof leaves a site unreconciled: ' + cluster['id'])
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate plan cluster identifier')
    if any('search_proof' in cluster for cluster in clusters) \
            and not all('search_proof' in cluster for cluster in clusters):
        raise ValueError('mixed prepared and legacy plan searches')
    assignments = manifest['assignments']
    roster = read_json(session / 'roster.json')
    roster = with_manifest_workhorse(session, roster, manifest)
    roster_order = [row['seat'] for row in roster['seats']
                    if row.get('seat') in assignments]
    ordered_assignments = {seat: assignments[seat] for seat in roster_order}
    carried = set()
    if 'reuse' in plan:
        reuse = plan['reuse']
        owner = manifest['mechanical_owner']
        if (not isinstance(reuse, dict) or set(reuse) != {
                'manifest', 'manifest_sha256', 'results', 'clusters'}
                or set(assignments) != {owner} or manifest.get('unenforced_seats')
                or 'plan_clusters' not in assignments[owner]
                or not isinstance(reuse['clusters'], list)
                or not reuse['clusters'] or len(reuse['clusters']) >= len(ids)
                or not all(isinstance(cluster_id, str) for cluster_id in reuse['clusters'])
                or reuse['clusters'] != [cluster_id for cluster_id in ids if cluster_id in reuse['clusters']]):
            raise ValueError('invalid plan cluster reuse')
        carried = set(reuse['clusters'])
        if not offline:
            boundary = {key: manifest[key] for key in
                        ('snapshot_tree', 'base_tree', 'scope', 'source', 'inputs', 'instructions')}
            if reuse != plan_reuse_reference(
                    session, manifest['label'], raw, clusters, boundary, owner, evidence, seen):
                raise ValueError('plan cluster reuse proof is missing, stale, or no longer independent')
    if any('plan_clusters' in assignment for assignment in assignments.values()):
        if manifest['schema_version'] == 4:
            expected_assignments, expected_delta = split_plan_cluster_assignments(
                ordered_assignments, manifest['mechanical_owner'], clusters)
        else:
            expected_assignments = plan_cluster_assignments(
                ordered_assignments, manifest['mechanical_owner'], clusters)
            expected_delta = None
        for seat, assignment in assignments.items():
            if assignment.get('plan_clusters') != [
                    cluster_id for cluster_id in expected_assignments[seat] if cluster_id not in carried]:
                raise ValueError('invalid plan cluster assignment: ' + seat)
            if (expected_delta is not None
                    and assignment.get('delta_clusters') != expected_delta[seat]):
                raise ValueError('invalid plan delta ownership: ' + seat)
            if (manifest['schema_version'] == 4 and seat != manifest['mechanical_owner']
                    and not assignment['plan_clusters']):
                raise ValueError('plan specialist lacks a proof cluster: ' + seat)
        if manifest['schema_version'] == 4:
            clusters_by_id = {cluster['id']: cluster for cluster in clusters}
            for seat, assignment in assignments.items():
                required = {Path(assignment['patch']).name}
                required.update(chunk['artifact'] for chunk in
                                manifest['patch_sets'][assignment['patch_set']]['chunks'])
                source_packet = manifest['source_context']['seats'][seat]
                required.update(shard['artifact'] for shard in source_packet['shards'])
                required.update(segment['artifact']
                                for source_range in source_packet['required_source_ranges']
                                for segment in source_range['segments'])
                if assignment.get('required_artifacts') != sorted(required):
                    raise ValueError('invalid plan assignment artifact set: ' + seat)
        if len(assignments) > 1 and all('search_proof' in cluster for cluster in clusters):
            clusters_by_id = {cluster['id']: cluster for cluster in clusters}
            prepared_bytes = sum(
                clusters_by_id[cluster_id]['search_proof']['bytes']
                for assignment in assignments.values()
                for cluster_id in assignment['plan_clusters'])
            if (sum(assignment['patch_bytes'] for assignment in assignments.values())
                    + prepared_bytes
                    > len((session / f"r{manifest['label']}-full.patch").read_bytes())
                    * len(assignments) * 9 // 10):
                raise ValueError('routed plan inputs save less than 10 percent')
    closure_paths = plan['closure_paths']
    if (not isinstance(closure_paths, list) or closure_paths != sorted(set(closure_paths))
            or not closure_paths or any(path not in manifest['paths'] for path in closure_paths)):
        raise ValueError('invalid plan closure paths')
    if check_source:
        try:
            metadata = source.lstat()
        except OSError as error:
            raise ValueError('plan source unavailable') from error
        source_raw = source.read_bytes()
        if (source.is_symlink() or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or source_raw != raw or digest(source_raw) != plan['source_sha256']):
            raise ValueError('plan source changed after prepare')
        repo = Repository(session)
        base_entries = repo.entries(manifest['base_tree'])
        snapshot_entries = repo.entries(manifest['snapshot_tree'])
        entry_map = dict(base_entries); entry_map.update(snapshot_entries)
        entries = set(entry_map)
        reject_plan_artifact_collision(entries, manifest['label'])
        parsed = parse_plan(raw, entries)
        if parsed != [
                {key: value for key, value in cluster.items() if key != 'search_proof'}
                for cluster in clusters]:
            raise ValueError('plan cluster parse changed')
        for cluster in parsed:
            for row in cluster['paths']:
                try:
                    validate_plan_source_location(repo, entry_map, row)
                except ValueError as error:
                    raise plan_field_refusal(cluster['id'], row['field'], error) from None
        if replay_searches and all('search_proof' in cluster for cluster in clusters):
            expected_clusters, expected_artifacts = prepare_plan_searches(
                repo, manifest['snapshot_tree'], parsed, f"r{manifest['label']}",
                manifest['base_tree'])
            if expected_clusters != clusters or any(
                    (session / name).read_bytes() != body
                    for name, body in expected_artifacts.items()):
                raise ValueError('plan search proof changed')
        expected_closure = plan_closure_paths(clusters, evidence['dependencies'], manifest['paths'])
        if expected_closure != closure_paths:
            raise ValueError('plan closure dependency mismatch')
    # The prompt renders these windows verbatim as read instructions and the audit enforces
    # the obligation they close, so a stale or trimmed list fails here rather than after a
    # whole plan panel has run.
    for seat, packet in manifest['source_context']['seats'].items():
        if 'mandatory_source_windows' not in packet:
            continue
        delivered = packet['required_source_ranges'] + [
            dict(row) for shard in packet['shards'] for row in shard['ranges']]
        if packet['mandatory_source_windows'] != published_mandatory_windows(
                manifest['assignments'][seat], clusters, delivered):
            raise ValueError('mandatory source windows do not close the plan: ' + seat)


_VALIDATED_MANIFEST_CACHE = None


def _manifest_has_agy_seat(path):
    try:
        manifest = read_json(Path(path).resolve())
    except (OSError, ValueError, TypeError):
        return False
    assignments = manifest.get('assignments') if isinstance(manifest, dict) else None
    return isinstance(assignments, dict) and any(
        isinstance(row, dict) and row.get('adapter') == 'agy'
        for row in assignments.values())


def validated_manifest(path, fresh=True, seen=None, offline=False, replay_plan_searches=True):
    """Validate local evidence; offline mode never accesses Git or predecessor results."""
    global _VALIDATED_MANIFEST_CACHE
    owns_cache = _VALIDATED_MANIFEST_CACHE is None
    if owns_cache:
        _VALIDATED_MANIFEST_CACHE = {}

    def run_pass():
        try:
            return _validated_manifest(path, fresh, seen, offline, replay_plan_searches)
        except (OSError, KeyError, TypeError, AttributeError, IndexError, RecursionError) as error:
            raise ValueError('invalid manifest: ' + str(error)) from error

    try:
        cache_key = None
        stronger_key = None
        if not fresh:
            try:
                resolved_path = str(Path(path).resolve())
                if resolved_path not in (seen or ()):
                    raw_sha = digest(Path(resolved_path).read_bytes())
                    cache_key = (
                        resolved_path, raw_sha, fresh, offline, replay_plan_searches,
                    )
                    if not replay_plan_searches:
                        stronger_key = (resolved_path, raw_sha, fresh, offline, True)
            except OSError:
                cache_key = None
        if cache_key is not None:
            if cache_key in _VALIDATED_MANIFEST_CACHE:
                return _VALIDATED_MANIFEST_CACHE[cache_key]
            if stronger_key is not None and stronger_key in _VALIDATED_MANIFEST_CACHE:
                return _VALIDATED_MANIFEST_CACHE[stronger_key]

        with _with_agy_read_line_limit(AGY_SOURCE_READ_LINES):
            try:
                result = run_pass()
            except ValueError as primary_error:
                if not _manifest_has_agy_seat(path):
                    raise
                with _with_agy_read_line_limit(READ_LINES):
                    try:
                        result = run_pass()
                    except ValueError:
                        raise primary_error from None
        if cache_key is not None:
            _VALIDATED_MANIFEST_CACHE[cache_key] = result
        return result
    finally:
        if owns_cache:
            _VALIDATED_MANIFEST_CACHE = None


def _validated_manifest(path, fresh, seen, offline, replay_plan_searches):
    path = Path(path).resolve()
    raw = path.read_bytes()
    manifest = decode_json(raw)
    manifest_sha256 = digest(raw)
    session = path.parent
    seen = set() if seen is None else set(seen)
    if str(path) in seen:
        raise ValueError('cyclic coverage predecessor')
    seen.add(str(path))
    if not isinstance(manifest, dict):
        raise ValueError('manifest must be an object')
    manifest = expand_manifest(manifest)
    for field in ('source', 'assignments', 'artifacts', 'inputs', 'word_counts', 'mechanical', 'source_context'):
        if not isinstance(manifest.get(field), dict):
            raise ValueError('invalid manifest object: ' + field)
    for field in ('snapshot_unsafe', 'delta_unsafe'):
        if not isinstance(manifest.get(field), list) or any(not isinstance(s, str) for s in manifest[field]):
            raise ValueError('invalid manifest list: ' + field)
    for field in ('label', 'phase', 'session', 'snapshot_tree', 'base_tree'):
        if not isinstance(manifest.get(field), str):
            raise ValueError('invalid manifest string: ' + field)
    if manifest.get('fallback_reason') is not None and (not isinstance(manifest['fallback_reason'], str) or not manifest['fallback_reason']):
        raise ValueError('invalid fallback reason')
    if type(manifest.get('schema_version')) is not int or manifest['schema_version'] not in (2, 3, 4) or manifest['session'] != str(session):
        raise ValueError('invalid manifest session/version')
    if any(not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', manifest[key]) for key in ('snapshot_tree', 'base_tree')):
        raise ValueError('invalid manifest tree identifier')
    if not SAFE_NAME.fullmatch(manifest['label']) or path.name != f"r{manifest['label']}-evidence.manifest.json":
        raise ValueError('invalid manifest label')
    if manifest['phase'] not in ('discovery', 'risk', 'verification', 'repair', 'plan', 'numeric'):
        raise ValueError('invalid manifest phase')
    if (manifest['phase'] == 'plan') != (manifest['schema_version'] in (3, 4)):
        raise ValueError('manifest phase/version mismatch')
    expected = {f"r{manifest['label']}-{suffix}" for suffix in
                ('full.patch', 'semantic.patch', 'delta.patch', 'evidence.json', 'evidence.md', 'instructions.md')}
    numeric = None
    if manifest['phase'] == 'numeric':
        value = manifest.get('numeric')
        if not isinstance(value, dict):
            raise ValueError('missing numeric panel binding')
        numeric, numeric_rows, _ = numeric_panel_binding(
            session, manifest['label'], read_json(session / 'roster.json'), value.get('round'),
            value.get('min_rounds'), session / str(value.get('panel', '')))
        if value != numeric:
            raise ValueError('numeric panel binding changed')
        expected.add(numeric['panel'])
    elif 'numeric' in manifest:
        raise ValueError('numeric binding belongs only to numeric evidence')
    if manifest['phase'] == 'plan':
        expected.update((f"r{manifest['label']}-plan.md", f"r{manifest['label']}-plan-closure.patch"))
        expected.update(cluster['search_proof']['artifact'] for cluster in manifest['plan']['clusters']
                        if 'search_proof' in cluster)
    source = manifest['source']
    if source not in ({'mode': 'worktree'},) and not (source.get('mode') == 'ref' and isinstance(source.get('ref'), str) and source['ref']):
        raise ValueError('invalid snapshot source')
    assigned = manifest['assignments']
    if not assigned:
        raise ValueError('missing assignments')
    for seat, assignment in assigned.items():
        if not isinstance(assignment, dict) or not isinstance(assignment.get('bundle'), str) or not assignment['bundle']:
            raise ValueError('invalid assignment structure')
        mode = assignment['scope']
        if (not SAFE_NAME.fullmatch(seat) or mode not in ('full', 'semantic', 'delta', 'closure', 'share')
                or ('share_of' in assignment) is not (mode == 'share')
                or (mode != 'share' and {'partition_interfaces', 'historical_partition_interfaces'} & assignment.keys())):
            raise ValueError('invalid assignment')
        suffix = ('full' if mode == 'full' else
                  'plan-closure' if mode == 'closure' and 'plan_clusters' not in assignment else seat)
        expected_path = str(session / f"r{manifest['label']}-{suffix}.patch")
        expected.add(Path(expected_path).name)
        if assignment['patch'] != expected_path or assignment['full_state'] is not (mode == 'full'):
            raise ValueError('assignment patch/full-state mismatch')
        patch = (session / Path(expected_path).name).read_bytes()
        if (assignment.get('patch_sha256') != digest(patch)
                or type(assignment.get('patch_bytes')) is not int or assignment['patch_bytes'] != len(patch)
                or type(assignment.get('patch_lines')) is not int
                or assignment['patch_lines'] != len(split_lf_lines(patch))):
            raise ValueError('assignment patch identity mismatch')
        if assignment.get('bundles') != assignment['bundle'].split('+') or len(set(assignment['bundles'])) != len(assignment['bundles']):
            raise ValueError('assignment bundle list mismatch')
    for packet in manifest['source_context'].get('seats', {}).values():
        for shard in packet.get('shards', []):
            expected.add(shard['artifact'])
        for required in packet.get('required_source_ranges', []):
            for segment in required.get('segments', []):
                expected.add(segment['artifact'])
    if 'pr_progress' in manifest:
        validate_pr_progress(session, manifest, seen, fresh and not offline, offline)
        expected.add(manifest['pr_progress']['artifact'])
    validate_patch_sets(session, manifest, expected)
    contract_binding = contract_binding_from_inputs(session, manifest['inputs'])
    expected_inputs = set(STANDARD_INPUTS)
    if contract_binding is not None:
        expected_inputs.add(contract_binding[0])
    if set(manifest['artifacts']) != expected or set(manifest['inputs']) != expected_inputs:
        raise ValueError('invalid manifest artifact set')
    roster = read_json(session / 'roster.json')
    if not isinstance(roster, dict) or not isinstance(roster.get('seats'), list) or any(not isinstance(s, dict) for s in roster['seats']):
        raise ValueError('invalid roster shape')
    shares = validate_share_records(manifest)
    roster = with_manifest_workhorse(session, roster, manifest)
    if fresh and not offline and provider_contract_input(session) != contract_binding:
        raise ValueError('provider contract input changed after prepare')
    core = {s['seat'] for s in roster['seats'] if not s.get('extra') and not s.get('share_of')}
    core_order = [s['seat'] for s in roster['seats'] if not s.get('extra') and not s.get('share_of')]
    # A split owner is not launched; its shares are. Roles and topology still follow the owner.
    launched = (core - set(shares)) | {seat for record in shares.values() for seat in record['seats']}
    collapsed = logical_assignments(manifest, shares)
    if manifest.get('partitioned_shares') and set(collapsed) != core:
        raise ValueError('partitioned verification does not cover the frozen core roster')
    bundles_by_seat = {seat: assignment['bundle'] for seat, assignment in assigned.items()}
    expected_seats = set(numeric['launched_seats']) if numeric is not None else launched
    if not set(assigned) <= expected_seats or (
            manifest['phase'] != 'repair' and set(assigned) != expected_seats
            and not (manifest['phase'] == 'plan' and single_seat_plan(bundles_by_seat))):
        raise ValueError('assignment roster mismatch')
    stored_capacity = manifest.get('task_capacity')
    model_budgets = (isinstance(stored_capacity, dict)
                     and stored_capacity.get('schema_version') == 2)
    adapters = {s['seat']: s.get('adapter', '') for s in roster['seats']}
    if any(a.get('adapter') != adapters[s] for s, a in assigned.items()):
        raise ValueError('assignment adapter mismatch')
    for seat, assignment in assigned.items():
        row = next(row for row in roster['seats'] if row['seat'] == seat)
        if model_budgets and assignment.get('model') != row.get('model'):
            raise ValueError('assignment model mismatch')
        if adapters[seat] == 'cursor-sdk' and ('cursor_sdk' in row or 'cursor_sdk' in assignment):
            identity = cursor_sdk_identity(row)
            if any(assignment.get(key) != value for key, value in identity.items()):
                raise ValueError('cursor-sdk assignment identity mismatch')
    # unenforced_seats decides whose read audit is skipped, so it is DERIVED here and compared,
    # never taken on the manifest's word. Declared and untyped, a hand-edited list could name a
    # CLI seat, or be a bare string whose `in` test degrades to a substring match.
    view = manifest.get('dependency_view')
    if 'dependency_view' in manifest and (
            not isinstance(view, dict) or set(view) != {'path', 'crates'}
            or view['path'] != str(session / 'deps') or not isinstance(view['crates'], list)
            or any(not isinstance(crate, str) or not CRATE_NAME.fullmatch(crate)
                   for crate in view['crates'])
            or view['crates'] != sorted(set(view['crates']))):
        raise ValueError('invalid dependency view')
    expected_unenforced = sorted(seat for seat in assigned if unenforced_adapter(adapters[seat]))
    declared_unenforced = manifest.get('unenforced_seats', [])
    if (not isinstance(declared_unenforced, list)
            or any(not isinstance(x, str) for x in declared_unenforced)
            or declared_unenforced != expected_unenforced):
        raise ValueError('unenforced_seats does not match the roster')
    validate_assignment_topology({seat: collapsed[seat]['bundle'] for seat in core_order if seat in collapsed},
                                 [seat for seat in core_order if seat in collapsed], manifest['phase'])
    if numeric is not None:
        if manifest['mechanical_owner'] != core_order[0]:
            raise ValueError('numeric integration owner changed')
        for seat, lens, emphasis in numeric_rows:
            if assigned[seat]['bundle'] != lens or assigned[seat].get('emphasis') != emphasis:
                raise ValueError('numeric lens or emphasis changed')
    for name, meta in manifest['artifacts'].items():
        if not isinstance(meta, dict):
            raise ValueError('invalid artifact metadata')
        if Path(name).name != name or digest((session / name).read_bytes()) != meta['sha256']:
            raise ValueError('evidence artifact hash mismatch: ' + name)
        if type(meta.get('words')) is not int or meta['words'] != len((session / name).read_bytes().split()):
            raise ValueError('evidence artifact word count mismatch: ' + name)
    for name, actual in input_hashes(
            session, contract_binding[0] if contract_binding is not None else None).items():
        if actual != manifest['inputs'][name]:
            raise ValueError('evidence input changed: ' + name)
    evidence = read_json(session / f"r{manifest['label']}-evidence.json")
    if not isinstance(evidence, dict):
        raise ValueError('evidence must be an object')
    for field in ('assignments', 'mechanical_owner', 'mechanical', 'phase', 'snapshot_tree',
                  'base_tree', 'fallback_reason', 'predecessor', 'delta_unsafe', 'components',
                  'scope', 'paths', 'semantic_paths', 'delta_paths', 'instructions'):
        if field not in manifest or evidence.get(field) != manifest[field]:
            raise ValueError('evidence/manifest mismatch: ' + field)
    if evidence.get('numeric') != numeric:
        raise ValueError('evidence/manifest mismatch: numeric')
    if evidence.get('replacement_executor') != manifest.get('replacement_executor'):
        raise ValueError('evidence/manifest mismatch: replacement_executor')
    binding = manifest.get('parent_assignment')
    if evidence.get('parent_assignment') != binding:
        raise ValueError('evidence/manifest mismatch: parent_assignment')
    if binding is not None:
        keys = {'manifest', 'manifest_sha256', 'seat', 'snapshot_tree', 'roster_sha256',
                'assignment_sha256', 'bundle', 'adapter', 'model', 'effort',
                'patch_chunks_mode', 'source_context_enabled'}
        if (manifest['phase'] != 'repair' or not isinstance(binding, dict)
                or set(binding) - {'mirrors_parent', 'same_model_retry', 'terminal_failure'} != keys
                or binding.get('mirrors_parent', True) is not True
                or binding.get('same_model_retry', True) is not True
                or ('same_model_retry' in binding) != ('terminal_failure' in binding)
                or not isinstance(binding.get('manifest'), str)
                or Path(binding['manifest']).name != binding['manifest']
                or not SAFE_NAME.fullmatch(str(binding.get('seat', '')))):
            raise ValueError('invalid parent assignment binding')
        parent, parent_hash = validated_manifest(
            session / binding['manifest'], fresh=fresh, seen=seen, offline=offline,
            replay_plan_searches=False)
        seat = binding['seat']
        if seat not in parent['assignments']:
            raise ValueError('invalid parent assignment binding')
        parent_assignment = parent['assignments'][seat]
        roster_seat = executor_row_for_manifest(session, parent, seat)
        expected_binding = {
            'manifest': f"r{parent['label']}-evidence.manifest.json",
            'manifest_sha256': parent_hash,
            'seat': seat,
            'snapshot_tree': parent['snapshot_tree'],
            'roster_sha256': parent['inputs']['roster.json'],
            'assignment_sha256': digest(encoded(parent_assignment)),
            'bundle': parent_assignment['bundle'],
            'adapter': parent_assignment['adapter'],
            'model': roster_seat.get('model') if roster_seat else None,
            'effort': roster_seat.get('effort') if roster_seat else None,
            'patch_chunks_mode': parent['patch_chunks_mode'],
            'source_context_enabled': parent['source_context']['enabled'],
        }
        if 'mirrors_parent' in binding:
            expected_binding['mirrors_parent'] = True
        same_model_retry = 'same_model_retry' in binding
        if same_model_retry:
            expected_binding['same_model_retry'] = True
            terminal = binding['terminal_failure']
            if (not isinstance(terminal, dict) or not terminal
                    or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)
                           for value in terminal.values())):
                raise ValueError('invalid same-model retry terminal failure evidence')
            expected_binding['terminal_failure'] = terminal
        executor, child_assignment = next(iter(assigned.items()))
        child_executor = replacement_executor_row(manifest)
        root = replacement_root_manifest(session, parent, fresh=fresh, seen=seen, offline=offline)
        if root['phase'] == 'plan' or not is_replacement_label(root['label'], manifest['label']):
            raise ValueError('replacement label must be in the root assignment namespace')
        if (parent['phase'] == 'repair' or same_model_retry) and child_executor is None:
            raise ValueError('nested replacement requires immutable executor metadata')
        if child_executor is not None:
            validate_replacement_edge(
                roster_seat, child_executor, parent_is_repair=parent['phase'] == 'repair',
                chain=session_chain(session), same_model_retry=same_model_retry)
        if (binding != expected_binding or len(assigned) != 1 or executor == seat
                or unenforced_adapter(child_assignment['adapter'])
                or not replacement_assignment_matches(binding, parent_assignment, child_assignment)
                or child_assignment['bundle'] != parent_assignment['bundle']
                or child_assignment.get('emphasis') != parent_assignment.get('emphasis')
                or manifest['snapshot_tree'] != parent['snapshot_tree']
                or manifest['base_tree'] != parent['base_tree']
                or manifest['source'] != parent['source']
                or manifest['inputs']['roster.json'] != parent['inputs']['roster.json']
                or manifest['patch_chunks_mode'] != parent['patch_chunks_mode']
                or manifest['source_context']['enabled'] is not parent['source_context']['enabled']):
            raise ValueError('repair child does not match its parent assignment')
        if (fresh and same_model_retry and same_model_failure_binding(
                session, parent['label'], seat, executor, terminal) != terminal):
            raise ValueError('same-model retry terminal failure evidence changed')
    elif manifest['phase'] != 'repair' and 'parent_assignment' in manifest:
        raise ValueError('parent assignment belongs only to repair evidence')
    phase = manifest['phase']; owner = manifest['mechanical_owner']; fallback = manifest['fallback_reason']
    bundles = [a['bundle'] for a in assigned.values()]
    regression = [s for s in adapters if s in collapsed and BUNDLES[-1] in collapsed[s]['bundles']]
    if phase == 'discovery' and any(b != 'simplicity' for b in bundles):
        raise ValueError('invalid discovery bundle')
    if phase in ('risk', 'verification') and bundle_coverage({s: a['bundle'] for s, a in assigned.items()}):
        if owner != regression[0]:
            raise ValueError('full owner must own regression bundle')
    elif phase in ('risk', 'verification') and not fallback:
        raise ValueError('missing bundle assignment')
    if phase == 'repair' and len(assigned) != 1:
        raise ValueError('repair must have one full-state seat')
    if phase == 'plan':
        completeness = [s for s in adapters if s in assigned and PLAN_BUNDLES[0] in assigned[s]['bundles']]
        if (fallback or completeness != [owner] or not (
                bundle_coverage(bundles_by_seat, PLAN_BUNDLES) or single_seat_plan(bundles_by_seat))):
            raise ValueError('invalid plan assignment coverage')
        specialist_scope = ('closure' if manifest['schema_version'] == 3 else
                            'delta' if manifest['plan']['delta_mode'] == 'receipt-delta'
                            else 'closure')
        if any(a['scope'] != ('full' if seat == owner else specialist_scope)
               for seat, a in assigned.items()):
            raise ValueError('plan panel scope mismatch')
    elif fallback or phase in ('repair', 'numeric'):
        if (any(a['scope'] != 'full' for a in assigned.values())
                and not (phase == 'repair' and replacement_mirror(session, manifest) is not None)):
            raise ValueError('fallback and repair require all-full scope')
    else:
        if owner not in collapsed:
            raise ValueError('missing full-state owner')
        other = verification_specialist_mode(assigned, owner) if phase == 'verification' else 'semantic'
        if any(a['scope'] != ('share' if 'share_of' in a else 'full' if s == owner else other)
               for s, a in assigned.items()):
            raise ValueError('phase-inconsistent scope assignment')
    if manifest['snapshot_unsafe'] and not fallback:
        raise ValueError('unsafe snapshot requires full fallback')
    prefix = 'r' + manifest['label']
    words = {kind: len((session / f'{prefix}-{kind}.patch').read_bytes().split()) for kind in ('full', 'semantic', 'delta')}
    words['evidence'] = sum(len((session / f'{prefix}-{name}.md').read_bytes().split()) for name in ('evidence', 'instructions'))
    words['source_context'] = sum(
        len((session / artifact).read_bytes().split())
        for packet in manifest['source_context']['seats'].values()
        for artifact in ([shard['artifact'] for shard in packet['shards']]
                         + [segment['artifact'] for required in packet['required_source_ranges']
                            for segment in required['segments']]))
    words['assigned_patch'] = sum(len(Path(a['patch']).read_bytes().split()) for a in assigned.values())
    if phase == 'plan':
        words['plan'] = len((session / f'{prefix}-plan.md').read_bytes().split())
        words['closure'] = len((session / f'{prefix}-plan-closure.patch').read_bytes().split())
        if (all('search_proof' in cluster for cluster in manifest['plan']['clusters'])
                and all('plan_clusters' in assignment for assignment in assigned.values())):
            clusters_by_id = {cluster['id']: cluster for cluster in manifest['plan']['clusters']}
            words['prepared_search'] = sum(
                len((session / clusters_by_id[cluster_id]['search_proof']['artifact']).read_bytes().split())
                for assignment in assigned.values()
                for cluster_id in assignment['plan_clusters'])
    words['avoided'] = max(0, len(assigned) * words['full'] - words['assigned_patch']
                           - len(assigned) * words['evidence'] - words['source_context']
                           - words.get('prepared_search', 0))
    if manifest['word_counts'] != words or any(type(n) is not int for n in manifest['word_counts'].values()):
        raise ValueError('manifest word counts mismatch')
    validate_components(session, manifest, evidence)
    validate_source_context(session, manifest, evidence)
    canonical_delta = None
    verification_mode = (verification_specialist_mode(assigned, owner)
                         if phase == 'verification' and not fallback else None)
    if verification_mode == 'delta':
        if not isinstance(manifest['predecessor'], dict):
            raise ValueError('delta verification requires an explicit predecessor')
        reference = manifest['predecessor']
        if (set(reference) != {'receipt', 'sha256'} or not isinstance(reference.get('receipt'), str)
                or Path(reference['receipt']).name != reference['receipt']
                or not re.fullmatch(r'[0-9a-f]{64}', str(reference.get('sha256')))):
            raise ValueError('invalid delta predecessor reference')
        delta = (session / f'{prefix}-delta.patch').read_bytes()
        if manifest['delta_unsafe'] or not delta or words['delta'] + words['evidence'] >= words['semantic']:
            raise ValueError('delta is unsafe, incomplete, empty, or not smaller')
        if not offline:
            repo = Repository(session)
            prior = prior_coverage(session, repo, manifest['base_tree'], manifest['predecessor'], seen)
            previous = prior['coverage']
            if prior['status'] != 'valid' or previous['snapshot_tree'] == manifest['snapshot_tree']:
                raise ValueError('invalid delta predecessor: ' + str(prior['reason']))
            changes, delta_hunks, categories, unsafe = repo.changes(previous['snapshot_tree'], manifest['snapshot_tree'])
            canonical_delta = delta_hunks, categories
            actual = [(name, patch) for name, patch in changes if categories[name] == 'semantic']
            if unsafe or not patch_matches(delta, actual):
                raise ValueError('delta is unsafe or incomplete')
            chosen = {row['seat']: assigned[row['seat']] for row in roster['seats']
                      if row['seat'] in assigned and not row.get('share_of')}
            basis = {name: patch for name, patch in changes if categories[name] == 'semantic'}
            if manifest['components'] != components_for(
                    basis, evidence['dependencies'], chosen, owner,
                    previous.get('routing_findings', previous.get('findings'))):
                raise ValueError('component ownership does not match predecessor findings')
    elif phase == 'plan' and manifest['schema_version'] == 4:
        reference = manifest['predecessor']
        receipt_mode = manifest['plan']['delta_mode'] == 'receipt-delta'
        if receipt_mode and not isinstance(reference, dict):
            raise ValueError('receipt-relative plan requires an explicit predecessor')
        if reference is not None:
            if (not isinstance(reference, dict) or set(reference) != {'receipt', 'sha256'}
                    or not isinstance(reference.get('receipt'), str)
                    or Path(reference['receipt']).name != reference['receipt']
                    or not re.fullmatch(r'[0-9a-f]{64}', str(reference.get('sha256')))):
                raise ValueError('invalid plan predecessor reference')
            if not offline:
                repo = Repository(session)
                prior = prior_coverage(
                    session, repo, manifest['base_tree'], reference, seen)
                previous = prior['coverage']
                if prior['status'] != 'valid':
                    raise ValueError('invalid plan predecessor: ' + str(prior['reason']))
                changes, _, categories, unsafe = repo.changes(
                    previous['snapshot_tree'], manifest['snapshot_tree'])
                actual = [(name, patch) for name, patch in changes if categories[name] == 'semantic']
                if not patch_matches((session / f'{prefix}-delta.patch').read_bytes(), actual):
                    raise ValueError('plan predecessor delta changed')
                if receipt_mode and unsafe:
                    raise ValueError('receipt-relative plan delta is unsafe or opaque')
                if not receipt_mode and not unsafe:
                    raise ValueError('cumulative plan routing does not match its predecessor')
        elif receipt_mode:
            raise ValueError('receipt-relative plan predecessor is missing')
    elif manifest['predecessor'] is not None:
        raise ValueError('predecessor only belongs to delta verification or schema-4 plan evidence')
    if phase == 'plan':
        validate_plan(session, manifest, evidence, fresh and not offline, replay_plan_searches,
                      offline=offline, seen=seen)
    stored_rows = stored_capacity.get('seats') if isinstance(stored_capacity, dict) else None
    projected = isinstance(stored_rows, dict) and any(
        isinstance(row, dict) and 'projected_context_tokens' in row for row in stored_rows.values())
    context_budgets = ({seat: row.get('context_budget_tokens') for seat, row in stored_rows.items()}
                       if projected else None)
    if context_budgets is not None and any(
            budget is not None and (type(budget) is not int or budget < 1)
            for budget in context_budgets.values()):
        raise ValueError('invalid context budget in the task capacity')
    actual_instruction_bytes = (
        len((session / f'{prefix}-instructions.md').read_bytes())
        if f'{prefix}-instructions.md' in manifest.get('artifacts', {}) else 0)
    # Pre-0.10.7 sessions with >18.5KB AGENTS.md rules omitted instruction_bytes in task_capacity.
    legacy_agents_only = (
        isinstance(stored_capacity, dict)
        and 'instruction_bytes' not in stored_capacity
        and all(Path(row['path']).name in ('AGENTS.override.md', 'AGENTS.md')
                for row in manifest.get('instructions', [])))
    capacity_instruction_bytes = (
        0 if (actual_instruction_bytes > context_budget.INSTRUCTION_BASELINE_BYTES
              and legacy_agents_only)
        else actual_instruction_bytes)
    expected_capacity = compile_task_capacity(
        assigned, manifest['patch_sets'], manifest['source_context'],
        manifest['plan']['clusters'] if phase == 'plan' else None,
        None if phase == 'plan' else evidence,
        None if phase == 'plan' else manifest['components'],
        model_budgets=model_budgets, context_budgets=context_budgets,
        instruction_bytes=capacity_instruction_bytes)
    if manifest.get('task_capacity') != expected_capacity:
        raise ValueError('invalid task capacity contract')
    capacity_failures = task_capacity_errors(expected_capacity)
    if capacity_failures:
        raise ValueError(capacity_failures[0])
    canonical_changes = None
    if fresh and not offline:
        repo = Repository(session)
        current, unsafe = repo.snapshot(manifest['source'].get('ref'))
        if current != manifest['snapshot_tree'] or unsafe != manifest['snapshot_unsafe']:
            raise ValueError('snapshot changed after prepare')
        if repo.tree(repo.scope['REV_BASE']) != manifest['base_tree']:
            raise ValueError('manifest base does not match pinned review base')
        patches, hunks, categories, _ = repo.changes(manifest['base_tree'], current)
        canonical_changes = hunks, categories
        if (not patch_matches((session / f'{prefix}-full.patch').read_bytes(), patches)
                or sorted(categories) != manifest['paths'] or hunks != evidence.get('hunks')
                or sorted(p for p in categories if categories[p] == 'semantic') != manifest['semantic_paths']):
            raise ValueError('cumulative patch does not cover the actual snapshot')
        rows, packet = instructions(
            repo, current,
            instruction_coverage_paths(
                evidence, categories, manifest.get('plan', {}).get('clusters')),
            manifest['source']['mode'] == 'worktree')
        if rows != manifest['instructions'] or packet != (session / f'{prefix}-instructions.md').read_bytes():
            raise ValueError('repository instruction coverage mismatch')
    if not offline:
        if not fresh:
            repo = Repository(session)
        validate_source_context_snapshot(
            repo, session, manifest, canonical_changes, canonical_delta, manifest_sha256)
    return manifest, manifest_sha256


def validate_panel_coverage(manifest):
    if manifest['snapshot_unsafe']:
        raise ValueError('unsupported snapshot cannot establish complete coverage')
    if (not any(a['full_state'] for a in manifest['assignments'].values())
            and manifest['mechanical_owner'] not in validate_share_records(manifest)):
        raise ValueError('missing full-state coverage')
    phase = manifest['phase']
    bundles = [a['bundle'] for a in manifest['assignments'].values()]
    if phase == 'repair':
        raise ValueError('standalone repair cannot certify parent panel coverage')
    chosen = {s: a['bundle'] for s, a in manifest['assignments'].items()}
    if phase == 'plan' and not (bundle_coverage(chosen, PLAN_BUNDLES) or single_seat_plan(chosen)):
        raise ValueError('plan validation requires all four plan lenses or one plan-completeness seat')
    if phase not in ('discovery', 'plan', 'numeric') and not bundle_coverage(chosen):
        raise ValueError('coverage requires all four bundles')


def audit_gate(manifest, manifest_hash, phase, seat, stem, assignment, prompt, result,
               result_data, audit_path, result_raw=None):
    """Run the receipt's read-audit gate for one seat, raising on the first failure.

    Lifted out of validate_results unchanged so an UNENFORCED seat can run the same gate
    without it deciding the receipt. A second, parallel implementation would drift, and a
    would-have-passed verdict produced by a different gate would measure nothing.
    """
    component_by_id = {component['id']: component for component in manifest['components']}
    stream = Path(str(stem) + '.stream.ndjson')
    if result_raw is None:
        result_raw = attempt_module().private_bytes(result)
    audit = read_json(audit_path)
    narrow = assignment['scope'] != 'full'
    zero_tool_plan = (phase == 'plan' and assignment.get('plan_clusters') == []
                      and assignment['patch_bytes'] == 0)
    advisories = audit.get('advisories', []) if isinstance(audit, dict) else None
    if (not isinstance(audit, dict) or type(audit.get('schema_version')) is not int or audit['schema_version'] != 2
            or audit.get('status') != 'valid' or audit.get('narrow') is not narrow
            or audit.get('adapter') != assignment['adapter'] or audit.get('violations') != []
            or not isinstance(advisories, list)
            or any(not isinstance(item, dict) or set(item) != {'code', 'tool'}
                   or not isinstance(item.get('code'), str) or not item['code']
                   or not isinstance(item.get('tool'), str) or not item['tool']
                   for item in advisories)
            or audit.get('prompt_sha256') != digest(prompt.read_bytes())
            or audit.get('stream_sha256') != digest(stream.read_bytes())
            or audit.get('result_sha256') != digest(result_raw)
            or audit.get('evidence_manifest_sha256') != manifest_hash):
        raise ValueError('invalid or stale read audit: ' + seat)
    if (any(type(audit.get(key)) is not int or audit[key] < 0 for key in
            ('tool_calls', 'tool_turns', 'tool_output_bytes', 'max_tool_output_bytes',
             'recognized_tool_calls', 'source_read_calls', 'packet_shards', 'packet_bytes',
                 'packet_ranges', 'opened_source_ranges', 'finding_citations',
                 'assigned_patch_bytes', 'assigned_patch_lines', 'assigned_patch_reads',
                 'required_source_ranges_covered'))
            or (audit['recognized_tool_calls'] < 1 and not zero_tool_plan)
            or audit['recognized_tool_calls'] > audit['tool_calls']
            or audit['max_tool_output_bytes'] > audit['tool_output_bytes']
            or audit['packet_bytes'] > audit['tool_output_bytes']
            or (assignment['patch_bytes'] > 0 and audit['assigned_patch_reads'] < 1)
            or (assignment['patch_bytes'] == 0 and audit['assigned_patch_reads'] != 0)
            or audit['assigned_patch_reads'] > audit['tool_calls']
            or audit.get('assigned_patch_sha256') != assignment['patch_sha256']
            or audit['assigned_patch_bytes'] != assignment['patch_bytes']
            or audit['assigned_patch_lines'] != assignment['patch_lines']
            or audit['assigned_patch_bytes'] > audit['tool_output_bytes']):
        raise ValueError('invalid read audit counters: ' + seat)
    patch_counter_fields = (
        'patch_proof_calls', 'patch_proof_turns', 'patch_proof_visible_bytes',
        'expected_patch_chunks', 'opened_patch_chunks')
    if (any(type(audit.get(key)) is not int or audit[key] < 0
            for key in patch_counter_fields)
            or audit.get('patch_proof_mode') != assignment['patch_read_mode']
            or audit['patch_proof_calls'] != audit['assigned_patch_reads']
            or audit['patch_proof_turns'] > audit['patch_proof_calls']
            or audit['patch_proof_visible_bytes'] > audit['tool_output_bytes']):
        raise ValueError('invalid patch proof counters: ' + seat)
    patch_ranges = audit.get('assigned_patch_ranges')
    if (not isinstance(patch_ranges, list)
            or any(not isinstance(row, dict) or set(row) != {'line_start', 'line_end'}
                   or type(row.get('line_start')) is not int or type(row.get('line_end')) is not int
                   or row['line_start'] < 1 or row['line_end'] < row['line_start']
                   or row['line_end'] - row['line_start'] + 1 > 240
                   or row['line_end'] > assignment['patch_lines'] for row in patch_ranges)
            or patch_ranges != sorted(patch_ranges, key=lambda row: (row['line_start'], row['line_end']))
            or len({(row['line_start'], row['line_end']) for row in patch_ranges}) != len(patch_ranges)):
        raise ValueError('invalid assigned patch audit ranges: ' + seat)
    if assignment['patch_read_mode'] == 'chunks':
        expected_chunks = len(manifest['patch_sets'][assignment['patch_set']]['chunks'])
        if (patch_ranges or audit['expected_patch_chunks'] != expected_chunks
                or audit['opened_patch_chunks'] != expected_chunks
                or audit['patch_proof_calls'] != expected_chunks):
            raise ValueError('assigned patch chunk audit is incomplete: ' + seat)
    else:
        cursor = 1
        for row in patch_ranges:
            if row['line_start'] > cursor:
                raise ValueError('assigned patch audit has an uncovered line gap: ' + seat)
            cursor = max(cursor, row['line_end'] + 1)
        if cursor != assignment['patch_lines'] + 1 or audit['assigned_patch_reads'] < len(patch_ranges):
            raise ValueError('assigned patch audit is incomplete: ' + seat)
    ranges = audit.get('source_ranges')
    if (not isinstance(ranges, list) or any(not isinstance(row, dict) or set(row) != {
            'path', 'line_start', 'line_end', 'origin'} or not source_range_path_allowed(row, manifest['scope'])
            or type(row.get('line_start')) is not int or type(row.get('line_end')) is not int
            or row['line_start'] < 1 or row['line_end'] < row['line_start']
            or (row.get('origin') == 'tool' and row['line_end'] - row['line_start'] + 1 > 240)
            or row.get('origin') not in ('packet', 'tool', 'patch') for row in ranges)):
        raise ValueError('invalid read audit source ranges: ' + seat)
    canonical = sorted(ranges, key=lambda row: (row['path'], row['line_start'], row['line_end'], row['origin']))
    identities = {(row['path'], row['line_start'], row['line_end'], row['origin']) for row in ranges}
    if ranges != canonical or len(identities) != len(ranges):
        raise ValueError('noncanonical read audit source ranges: ' + seat)
    packet_ranges = [row for row in ranges if row['origin'] == 'packet']
    tool_ranges = [row for row in ranges if row['origin'] == 'tool']
    context = manifest['source_context']['seats'][seat]
    opened = context['shards']
    packet_keys = {(row['path'], row['line_start'], row['line_end']) for row in packet_ranges}
    expected_packet_keys = {
        (row['path'], row['line_start'], row['line_end'])
        for shard in opened for row in shard['ranges']
        if row['blob_tree'] == manifest['snapshot_tree']}
    if packet_keys != expected_packet_keys:
        raise ValueError('read audit packet ranges do not match complete assigned shards: ' + seat)
    proof_keys = {'path', 'line_start', 'line_end', 'blob_tree', 'blob_oid', 'content_sha256'}
    proofs = audit.get('required_source_range_proofs')
    if (not isinstance(proofs, list)
            or any(not isinstance(row, dict) or set(row) != proof_keys
                   or not within(row.get('path'), manifest['scope'])
                   or type(row.get('line_start')) is not int or type(row.get('line_end')) is not int
                   or row['line_start'] < 1 or row['line_end'] < row['line_start']
                   or row.get('blob_tree') not in (manifest['snapshot_tree'], manifest['base_tree'])
                   or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', str(row.get('blob_oid')))
                   or not re.fullmatch(r'[0-9a-f]{64}', str(row.get('content_sha256')))
                   for row in proofs)):
        raise ValueError('invalid required source range proofs: ' + seat)
    proof_order = lambda row: (row['path'], row['line_start'], row['line_end'], row['blob_tree'],
                               row['blob_oid'], row['content_sha256'])
    if proofs != sorted(proofs, key=proof_order) or len({proof_order(row) for row in proofs}) != len(proofs):
        raise ValueError('noncanonical required source range proofs: ' + seat)
    expected_proofs = sorted(({
        key: row[key] for key in proof_keys
    } for row in context['required_source_ranges']), key=proof_order)
    if any(proof not in expected_proofs for proof in proofs):
        raise ValueError('required source range proof identity mismatch: ' + seat)
    patch_keys = {(row['path'], row['line_start'], row['line_end'])
                  for row in ranges if row['origin'] == 'patch'}
    if patch_keys != {(row['path'], row['line_start'], row['line_end'])
                      for row in context['required_source_ranges'] if 'patch_proof' in row
                      and {key: row[key] for key in proof_keys} in proofs}:
        raise ValueError('read audit patch-proven ranges do not match their proofs: ' + seat)
    required_covered = sum(
        proof in proofs and (required['blob_tree'] != manifest['snapshot_tree']
                            or source_target_covered(required, tool_ranges)
                            or 'patch_proof' in required)
        for required, proof in zip(sorted(context['required_source_ranges'], key=proof_order),
                                   expected_proofs))
    historical_segments = sum(
        len(required['segments']) for required in context['required_source_ranges']
        if required['blob_tree'] != manifest['snapshot_tree']
        and {key: required[key] for key in proof_keys} in proofs)
    target = (repository_source_target(context, manifest['snapshot_tree'])
              if manifest['source_context']['enabled'] else None)
    post_index_ranges = audit.get('post_index_source_ranges', [])
    if (not isinstance(post_index_ranges, list)
            or any(row not in tool_ranges for row in post_index_ranges)
            or post_index_ranges != [row for row in tool_ranges if row in post_index_ranges]):
        raise ValueError('read audit evidence coverage mismatch: ' + seat)
    plan_name = f"r{manifest['label']}-plan.md" if phase == 'plan' else None
    source_findings = [finding for finding in result_data['findings']
                       if finding['file'] != plan_name]
    cited = sum(any(row['path'] == finding['file']
                    and row['line_start'] <= finding['line_end']
                    and finding['line_start'] <= row['line_end'] for row in ranges)
                for finding in source_findings)
    boundary_paths = {path for component_id in context['components']
                      for path in component_by_id[component_id]['boundary']}
    boundary_intersected = any(row['path'] in boundary_paths for row in tool_ranges)
    required_intersected = any(
        row['path'] == required['path']
        and row['line_start'] <= required['line_end']
        and required['line_start'] <= row['line_end']
        for row in tool_ranges for required in context['required_source_ranges']
        if required['blob_tree'] == manifest['snapshot_tree'])
    source_requirement_met = (
        source_target_covered(target, post_index_ranges) if target is not None
        else boundary_intersected or required_intersected)
    if (audit['packet_shards'] != len(opened)
            or audit['packet_bytes'] != sum(shard['bytes'] for shard in opened)
            or audit['packet_ranges'] != sum(len(shard['ranges']) for shard in opened)
            or audit['opened_source_ranges'] != len(tool_ranges)
            or bool(tool_ranges or historical_segments) != bool(audit['source_read_calls'])
            or audit['source_read_calls'] < historical_segments
            or (not audit.get('citation_reaudit') is True and context['source_read_required']
                and (audit['source_read_calls'] < 1
                     or not source_requirement_met))
            or (not audit.get('citation_reaudit') is True
                and audit['required_source_ranges_covered'] != required_covered)
            or (not audit.get('citation_reaudit') is True
                and audit['required_source_ranges_covered'] != len(proofs))
            or (not audit.get('citation_reaudit') is True
                and required_covered != len(context['required_source_ranges']))
            or (not audit.get('citation_reaudit') is True and proofs != expected_proofs)
            or audit['finding_citations'] != cited
            or cited != len(source_findings)):
        raise ValueError('read audit evidence coverage mismatch: ' + seat)
    if phase == 'plan':
        search_proofs = audit.get('plan_cluster_search_proofs')
        source_proofs = audit.get('plan_cluster_source_proofs')
        assigned_cluster_ids = set(assignment.get(
            'plan_clusters', [cluster['id'] for cluster in manifest['plan']['clusters']]))
        clusters = [cluster for cluster in manifest['plan']['clusters']
                    if cluster['id'] in assigned_cluster_ids]
        expected_searches = [(cluster['id'], cluster['search_contract']) for cluster in clusters]
        actual_searches = [(row.get('cluster'), row.get('search_contract')) for row in search_proofs or []
                           if isinstance(row, dict)]
        expected_sources = [(cluster['id'], row['path'], row['line_start'], row['line_end'])
                            for cluster in clusters for row in cluster['paths']]
        actual_sources = [(row.get('cluster'), row.get('path'),
                           row.get('line_start'), row.get('line_end'))
                          for row in source_proofs or [] if isinstance(row, dict)]
        expected_plan_citations = [
            {'line_start': finding['line_start'], 'line_end': finding['line_end']}
            for finding in result_data['findings'] if finding['file'] == plan_name]
        def plan_range_covered(proof):
            if proof['line_start'] is None:
                return bool(proof['ranges'])
            cursor = proof['line_start']
            for source_range in sorted(proof['ranges'], key=lambda value: (
                    value['line_start'], value['line_end'])):
                if source_range['line_end'] < cursor:
                    continue
                if source_range['line_start'] > cursor:
                    return False
                cursor = max(cursor, source_range['line_end'] + 1)
                if cursor > proof['line_end']:
                    return True
            return cursor > proof['line_end']
        if (audit.get('plan_sha256') != manifest['plan']['sha256']
                or audit.get('plan_artifact_sha256') != manifest['plan']['sha256']
                or audit.get('plan_citation_ranges') != expected_plan_citations
                or audit.get('plan_finding_citations') != len(expected_plan_citations)
                or cited + len(expected_plan_citations) != len(result_data['findings'])
                or actual_searches != expected_searches
                or not all(set(row) == {
                    'cluster', 'search_contract', 'call_id', 'output_sha256'}
                           and isinstance(row['call_id'], str) and row['call_id']
                           and re.fullmatch(r'[0-9a-f]{64}', str(row['output_sha256']))
                           for row in search_proofs or [])
                or any(cluster.get('search_proof') is not None and (
                    row.get('call_id') != 'prepared:' + cluster['search_proof']['artifact']
                    or row.get('output_sha256') != cluster['search_proof']['sha256'])
                       for cluster, row in zip(clusters, search_proofs or []))
                or actual_sources != expected_sources
                or not all(set(row) == {
                    'cluster', 'path', 'line_start', 'line_end', 'ranges'}
                           and isinstance(row['ranges'], list) and row['ranges']
                           and all(source_range in ranges for source_range in row['ranges'])
                           and all(source_range['path'] == row['path']
                                   for source_range in row['ranges'])
                           and plan_range_covered(row)
                           for row in source_proofs or [])):
            raise ValueError('read audit plan proof mismatch: ' + seat)
    elif (audit.get('plan_artifact_sha256') is not None
          or audit.get('plan_citation_ranges') not in (None, [])
          or audit.get('plan_finding_citations') not in (None, 0)):
        raise ValueError('non-plan audit contains plan citation coverage: ' + seat)


UNENFORCED_AUDIT_FLAG = 'REV_UNENFORCED_AUDIT'
UNENFORCED_AUDIT_SUFFIX = '.unenforced-audit.json'
UNENFORCED_AUDIT_CACHE_SUFFIX = '.unenforced-audit.cache'
# Both receipt-path children are short-lived, take every input as an argument, and now run per
# selected seat on every verify-panel, receipt and predecessor walk. Inheriting this process's
# stdin is what lets one block forever, and neither bounds its own work on a pathological input,
# so each gets closed stdin or captured result bytes followed by EOF, plus a deadline.
CHILD_TIMEOUT_SECONDS = 300


def unenforced_audit_key(command, manifest_hash, inputs):
    """Hash every input the advisory audit and its gate read, or None when one is unreadable."""
    code = Path(__file__).resolve()
    sources = [code, *sorted((code.parent / 'lib').glob('*.py')),
               *sorted((code.parent.parent / 'schema').glob('*.json'))]
    paths = {flag: str(Path(command[command.index(flag) + 1]).resolve())
             for flag in ('--root', '--deps', '--session') if flag in command}
    try:
        return digest(encoded({
            'command': command, 'resolved': paths, 'manifest_sha256': manifest_hash,
            'python': sys.version, 'inputs': [digest(path.read_bytes()) for path in inputs],
            'code': [[str(path.relative_to(code.parent.parent)), digest(path.read_bytes())]
                     for path in sources]}))
    except OSError:
        return None


def cached_audit_matches(cache, key, audit):
    try:
        return key is not None and json.loads(cache.read_bytes()) == {
            'schema_version': 1, 'key': key, 'audit_sha256': digest(audit.read_bytes())}
    except (OSError, ValueError, RecursionError):
        return False


def file_identity(path):
    try:
        metadata = path.stat()
    except OSError:
        return None
    return metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size


def unenforced_verdict(session, manifest, manifest_hash, phase, seat, stem, assignment,
                       prompt, result, result_data, result_raw=None):
    """Audit an unenforced seat's transcript and report whether it WOULD have passed the gate.

    Nothing here gates: every path returns a verdict, including the ones where the auditor
    cannot run. Whether an Agent transcript can clear the gate is unmeasured, and gating on an
    unmeasured pass rate would trade one blanket refusal for another; recording it is how that
    rate gets measured.

    The audit lands on a name that neither rev-attempt.py's hard-failure scan
    (`r*-*.read-audit.json`, `r*-*.audit.json`) nor rev-profile.py's metric scan globs. An
    invalid advisory audit under either name would stop the session or move a measurement,
    which is gating by another route. Its cache entry takes such a name for the same reason.

    It runs only when REV_UNENFORCED_AUDIT is `1`. Every verify-panel, receipt and predecessor
    walk reaches every Agent seat of every earlier round, and each audit spawned walks its own
    panel's predecessors again, so a round-3 receipt ran 148 audits and loaded machines hit the
    timeout. When it runs, an unchanged audit is reused rather than recomputed.
    """
    stream = Path(str(stem) + '.stream.ndjson')
    audit_path = Path(str(stem) + UNENFORCED_AUDIT_SUFFIX)
    verdict = {'audit': audit_path.name, 'audit_sha256': None, 'status': None,
               'would_pass': False, 'reason': None}
    if os.environ.get(UNENFORCED_AUDIT_FLAG) != '1':
        verdict['reason'] = f'advisory read audit is off; set {UNENFORCED_AUDIT_FLAG}=1 to run it'
        return verdict
    if not stream.is_file():
        verdict['reason'] = 'no transcript'
        return verdict
    command = [sys.executable, str(Path(__file__).parent / 'lib' / 'review-read-audit.py'),
               'audit', '--adapter', assignment['adapter'], '--raw', str(stream),
               '--prompt', str(prompt), '--root', scope(session)['REV_ROOT'],
               '--session', str(session), '--out', str(audit_path),
               # --out is not the enforced name, so the result cannot be inferred from it.
               '--result', str(result)]
    deps = os.environ.get('REV_DEPS_DIR') or (manifest.get('dependency_view') or {}).get('path')
    if deps:
        command += ['--deps', deps]
    cache = Path(str(stem) + UNENFORCED_AUDIT_CACHE_SUFFIX)
    key = unenforced_audit_key(command, manifest_hash, (prompt, stream, result))
    if not cached_audit_matches(cache, key, audit_path):
        before = file_identity(audit_path)
        try:
            completed = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL,
                                       timeout=CHILD_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            verdict['reason'] = f'read audit did not run: timed out after {CHILD_TIMEOUT_SECONDS}s'
            return verdict
        except OSError as error:
            verdict['reason'] = 'read audit did not run: ' + str(error)
            return verdict
        if not audit_path.is_file():
            verdict['reason'] = 'read audit did not run: exit ' + str(completed.returncode)
            return verdict
        # Recorded only when this run wrote the audit and its inputs held still while it read them;
        # a crashed child leaves the previous audit behind, which must not be filed under this key.
        if (key is not None and file_identity(audit_path) != before
                and unenforced_audit_key(command, manifest_hash, (prompt, stream, result)) == key):
            try:
                publish(cache, encoded({'schema_version': 1, 'key': key,
                                        'audit_sha256': digest(audit_path.read_bytes())}))
            except OSError:
                pass
    verdict['audit_sha256'] = digest(audit_path.read_bytes())
    try:
        audit = read_json(audit_path)
        if isinstance(audit, dict) and isinstance(audit.get('status'), str):
            verdict['status'] = audit['status']
        audit_gate(manifest, manifest_hash, phase, seat, stem, assignment, prompt, result,
                   result_data, audit_path, result_raw)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            RecursionError) as error:
        verdict['reason'] = str(error)
    else:
        verdict['would_pass'] = True
    return verdict


def validate_results(session, manifest, manifest_hash, seats=None, verdicts=None):
    result_hashes = {}
    component_by_id = {component['id']: component for component in manifest['components']}
    if seats is None:
        validate_panel_coverage(manifest)
        selected = list(manifest['assignments'])
    else:
        selected = list(seats)
        if (not selected or len(set(selected)) != len(selected)
                or any(seat not in manifest['assignments'] for seat in selected)):
            raise ValueError('invalid result generation selection')
    phase = manifest['phase']
    validator = Path(__file__).parent / 'lib' / 'validate-findings.py'
    attempt = attempt_module()
    for seat in selected:
        if manifest['assignments'][seat]['adapter'] == 'cursor-sdk':
            roster = read_json(session / 'roster.json')
            row = next(row for row in roster['seats'] if row.get('seat') == seat)
            identity = cursor_sdk_identity(row)
            if any(manifest['assignments'][seat].get(key) != value for key, value in identity.items()):
                raise ValueError('cursor-sdk result identity mismatch')
            validate_cursor_sdk_qualification(row)
        stem = session / f"r{manifest['label']}-{seat}"
        result = Path(str(stem) + '.json'); exit_path = Path(str(stem) + '.exit')
        prompt = Path(str(stem) + '.prompt.md')
        if exit_path.read_text().strip() != '0':
            raise ValueError('seat failed: ' + seat)
        result_raw = attempt.private_bytes(result)
        token = 'Evidence manifest SHA-256: ' + manifest_hash
        if token not in prompt.read_text().splitlines():
            raise ValueError('prompt manifest hash mismatch: ' + seat)
        try:
            valid = subprocess.run([sys.executable, str(validator), '/dev/stdin'],
                                   capture_output=True, input=result_raw,
                                   timeout=CHILD_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            # main() does not catch SubprocessError, so an uncaught one would surface as a
            # traceback rather than a refusal.
            raise ValueError('result validation timed out: ' + seat) from None
        if valid.returncode:
            raise ValueError('invalid result: ' + seat)
        result_data = json.loads(result_raw)
        if attempt.incomplete_summary(result_data):
            raise ValueError('incomplete proof: ' + seat)
        if attempt.semantic_rejection(session, manifest['label'], seat) is not None:
            raise ValueError('semantic rejection: ' + seat)
        assignment = manifest['assignments'][seat]
        # An agent seat produces no read audit by construction (Claude Code subagents ignore the
        # hook frontmatter the enforced transcript depends on). Its result, exit status and
        # prompt-hash binding are still checked above; only the audit is skipped, and the manifest
        # records the seat as unenforced so no caller can read this panel as certified.
        if seat in manifest.get('unenforced_seats', []):
            if not unenforced_adapter(assignment['adapter']):
                raise ValueError('unenforced seat is not an agent adapter: ' + seat)
            # Everything that DOES exist is HASHED into the receipt. That is not a binding: of
            # these four, only the prompt is tied to this manifest, by the manifest-hash line
            # checked above. The result, exit and transcript are recorded and never compared to
            # this panel, so one filed under the wrong seat or round is not detected. The enforced
            # path gets that binding from the read audit, which names manifest, prompt, stream and
            # result in one record; an unenforced seat has no such record.
            result_hashes[result.name] = digest(result_raw)
            for artifact in (exit_path, prompt):
                result_hashes[artifact.name] = digest(artifact.read_bytes())
            agent_stream = Path(str(stem) + '.stream.ndjson')
            if agent_stream.exists():
                result_hashes[agent_stream.name] = digest(agent_stream.read_bytes())
            verdict = unenforced_verdict(session, manifest, manifest_hash, phase, seat, stem,
                                         assignment, prompt, result, result_data, result_raw)
            if verdicts is not None:
                verdicts[seat] = verdict
            continue
        audit_path = Path(str(stem) + '.read-audit.json')
        stream = Path(str(stem) + '.stream.ndjson')
        audit_gate(manifest, manifest_hash, phase, seat, stem, assignment, prompt, result,
                   result_data, audit_path, result_raw)
        for artifact in (audit_path, stream):
            result_hashes[artifact.name] = digest(artifact.read_bytes())
        result_hashes[result.name] = digest(result_raw)
        for artifact in (exit_path, prompt):
            result_hashes[artifact.name] = digest(artifact.read_bytes())
    return result_hashes


def result_generation(session, manifest, manifest_hash, seat):
    verdicts = {}
    hashes = validate_results(session, manifest, manifest_hash, [seat], verdicts)
    stem = f"r{manifest['label']}-{seat}"
    roster = read_json(session / 'roster.json')
    roster = with_manifest_workhorse(session, roster, manifest)
    roster_seat = next(row for row in roster['seats'] if row.get('seat') == seat)
    assignment = manifest['assignments'][seat]
    row = {
        'label': manifest['label'],
        'seat': seat,
        'manifest': f"r{manifest['label']}-evidence.manifest.json",
        'manifest_sha256': manifest_hash,
        'snapshot_tree': manifest['snapshot_tree'],
        'roster_sha256': manifest['inputs']['roster.json'],
        'assignment_sha256': digest(encoded(assignment)),
        'bundle': assignment['bundle'],
        'adapter': assignment['adapter'],
        'model': roster_seat.get('model'),
        'effort': roster_seat.get('effort'),
        'prompt_sha256': hashes[stem + '.prompt.md'],
        'stream_sha256': hashes.get(stem + '.stream.ndjson'),
        'result_sha256': hashes[stem + '.json'],
        'audit_sha256': hashes.get(stem + '.read-audit.json'),
        'enforced': seat not in manifest.get('unenforced_seats', []),
        'exit_sha256': hashes[stem + '.exit'],
    }
    if assignment['adapter'] == 'cursor-sdk':
        identity = cursor_sdk_identity(roster_seat)
        if any(assignment.get(key) != value for key, value in identity.items()):
            raise ValueError('cursor-sdk receipt identity mismatch')
        row.update(identity)
    # Only an unenforced seat carries one, so an all-CLI generation row is byte-identical to the
    # rows this receipt format already published.
    if seat in verdicts:
        row['unenforced_audit'] = verdicts[seat]
    return hashes, row


def verification_specialist_mode(assignments, owner):
    modes = {('semantic' if assignment['scope'] == 'share' else assignment['scope'])
             for seat, assignment in assignments.items()
             if seat != owner and assignment.get('share_of') != owner}
    if len(modes) != 1 or not modes <= {'semantic', 'delta'}:
        raise ValueError('verification specialists must use one authenticated scope')
    return modes.pop()


def prior_coverage(session, repo, base_tree, reference=None, seen=None):
    try:
        if reference is None:
            head_path = session / 'coverage-head.json'
            try:
                metadata = head_path.lstat()
            except FileNotFoundError:
                return {'status': 'absent', 'coverage': None, 'reason': None}
            if (stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_nlink != 1):
                raise ValueError('invalid coverage head')
            head = read_json(head_path)
        else:
            head = reference
        if not isinstance(head, dict) or set(head) != {'receipt', 'sha256'} or not isinstance(head['receipt'], str):
            raise ValueError('invalid coverage reference')
        name = head['receipt']
        if Path(name).name != name:
            raise ValueError('invalid receipt name')
        raw = (session / name).read_bytes()
        if digest(raw) != head['sha256']:
            raise ValueError('receipt hash mismatch')
        receipt = json.loads(raw)
        validate_receipt_lineage(session, name, raw)
        if not isinstance(receipt, dict) or not isinstance(receipt.get('manifest'), str) or Path(receipt['manifest']).name != receipt['manifest']:
            raise ValueError('invalid receipt manifest')
        manifest, mh = validated_manifest(session / receipt['manifest'], fresh=False, seen=seen)
        if manifest['phase'] == 'numeric':
            raise ValueError('numeric receipts are not adaptive predecessors')
        if receipt['manifest_sha256'] != mh or receipt['snapshot_tree'] != manifest['snapshot_tree'] or manifest['base_tree'] != base_tree:
            raise ValueError('receipt snapshot/base mismatch')
        if receipt.get('schema_version') == 2:
            replacements = receipt.get('replacements')
            generations = receipt.get('selected_generations')
            if (not isinstance(replacements, dict) or not isinstance(generations, dict)
                    or any(not isinstance(seat, str) or not isinstance(label, str)
                           for seat, label in replacements.items())):
                raise ValueError('invalid composite receipt')
            values = [seat + '=' + label for seat, label in sorted(replacements.items())]
            selected_manifest, selected_hash, results, selected, canonical = verify_panel_selection(
                session, manifest['label'], values, fresh=False, seen=seen)
            if (selected_manifest != manifest or selected_hash != mh or results != receipt.get('results')
                    or selected != generations or canonical != replacements):
                raise ValueError('composite receipt generations changed')
        else:
            if validate_results(session, manifest, mh) != receipt['results']:
                raise ValueError('receipt results changed')
            selected = None
        ownership = finding_ownership(session, manifest, selected)
        if receipt.get('findings') != ownership:
            receipt['findings'] = []
            receipt['ownership_fallback_reason'] = 'missing or invalid prior finding ownership'
        if manifest.get('partitioned_shares'):
            aliases = {seat: assignment.get('share_of', seat)
                       for seat, assignment in manifest['assignments'].items()}
            receipt['routing_findings'] = [dict(finding, owners=sorted({aliases[seat] for seat in finding['owners']}))
                                           for finding in receipt['findings']]
        repo.tree(receipt['snapshot_tree'])
        return {'status': 'valid', 'coverage': dict(receipt, coverage_reference=head), 'reason': None}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError) as error:
        return {'status': 'invalid', 'coverage': None,
                'reason': 'invalid coverage predecessor: ' + str(error)}


def current_coverage_head(session):
    path = session / 'coverage-head.json'
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if (stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1 or not metadata.st_mode & 0o444):
        raise ValueError('invalid coverage head')
    try:
        head = read_json(path)
    except (OSError, ValueError, TypeError, UnicodeError) as error:
        raise ValueError('invalid coverage head') from error
    if (not isinstance(head, dict) or set(head) != {'receipt', 'sha256'}
            or not isinstance(head.get('receipt'), str)
            or Path(head['receipt']).name != head['receipt']
            or not re.fullmatch(r'[0-9a-f]{64}', str(head.get('sha256')))):
        raise ValueError('invalid coverage head')
    return head


CRATE_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*')


def locked_registry_crates(raw):
    """`<name>-<version>` for every Cargo.lock [[package]] carrying a registry checksum."""
    crates = set()
    for block in re.split(r'^\[\[package\]\][ \t]*$', raw.decode('utf-8', 'replace'), flags=re.M)[1:]:
        fields = dict(re.findall(r'^(name|version|checksum) = "([^"\n]*)"', block, re.M))
        if fields.get('checksum') and all(CRATE_NAME.fullmatch(fields.get(key, ''))
                                          for key in ('name', 'version')):
            crates.add(fields['name'] + '-' + fields['version'])
    return sorted(crates)


def dependency_view(repo, session, snapshot):
    """Link each crate the snapshot's Cargo.lock pins into $S/deps; None without a lockfile.

    A user-supplied REV_DEPS_DIR is the dependency root instead, so no view is built."""
    if os.environ.get('REV_DEPS_DIR'):
        return None
    entry = repo.entries(snapshot).get('Cargo.lock')
    if entry is None or entry[0] not in ('100644', '100755'):
        return None
    home = Path(os.environ.get('CARGO_HOME') or Path.home() / '.cargo')
    registry = home / 'registry' / 'src'
    indexes = sorted(path for path in registry.iterdir() if path.is_dir()) if registry.is_dir() else []
    wanted = {}
    for crate in locked_registry_crates(repo.git('cat-file', 'blob', entry[1])):
        source = next((index / crate for index in indexes if (index / crate).is_dir()), None)
        if source is not None:
            wanted[crate] = str(source)
    view = session / 'deps'
    if view.is_symlink() or (view.exists() and not view.is_dir()):
        raise ValueError('dependency view must be a session directory')
    view.mkdir(mode=0o700, exist_ok=True)
    for child in view.iterdir():
        if not child.is_symlink():
            raise ValueError('unexpected dependency view entry: ' + child.name)
        if os.readlink(child) != wanted.get(child.name):
            child.unlink()
    for crate, source in wanted.items():
        if not (view / crate).is_symlink():
            os.symlink(source, view / crate)
    return {'path': str(view), 'crates': sorted(wanted)}


def attempt_module():
    spec = importlib.util.spec_from_file_location(
        'rev_attempt', Path(__file__).resolve().parent / 'lib' / 'rev-attempt.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def discard_prepare_diagnostic(session, label):
    path = Path(session) / ('prepare-diagnostic-' + label + '.json')
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return
    path.unlink()


def write_prepare_diagnostic(args, error):
    label = getattr(args, 'label', None)
    session = getattr(args, 'session', None)
    if not isinstance(label, str) or SAFE_NAME.fullmatch(label) is None or not session:
        return
    try:
        root = Path(session).resolve()
    except OSError:
        return
    if not root.is_dir():
        return
    payload = {
        'schema_version': 1,
        'kind': 'prepare-diagnostic',
        'certifying': False,
        'label': label,
        'phase': getattr(args, 'phase', None),
        'stage': PREPARE_PROGRESS.get('stage') or 'start',
        'timed_out': bool(PREPARE_PROGRESS.get('timed_out')) or isinstance(error, PrepareTimeout),
        'error': str(error),
        'refusals': PREPARE_PROGRESS.get('refusals') or [],
    }
    try:
        publish(root / ('prepare-diagnostic-' + label + '.json'), encoded(payload))
    except OSError:
        return


def prepare(args):
    SOURCE_CONTEXT_RECONSTRUCTION_MEMO.clear()
    PREPARE_PROGRESS['active'] = True
    PREPARE_PROGRESS['stage'] = 'start'
    PREPARE_PROGRESS['timed_out'] = False
    PREPARE_PROGRESS['refusals'] = None
    PREPARE_PROGRESS['deadline'] = None
    try:
        timeout = prepare_timeout(os.environ)
        PREPARE_PROGRESS['deadline'] = time.monotonic() + timeout
        session = Path(args.session).resolve()
        with prepare_deadline(timeout):
            with session_input_lock(session):
                validate_standard_inputs(session, require_all=True)
                try:
                    return _prepare_with_capacity_retries(args, session)
                except ContextCapacityError as error:
                    if error.delta_source is None:
                        raise
                    PREPARE_PROGRESS['refusals'] = None
                    prepare_stage('cumulative verification after delta capacity refusal')
                    return _prepare_with_capacity_retries(args, session, error.delta_source)
    finally:
        PREPARE_PROGRESS['active'] = False


def _prepare_with_capacity_retries(args, session, cumulative_source=None):
    def attempt(**options):
        return _prepare_locked(args, session, cumulative_source=cumulative_source, **options)

    try:
        return attempt()
    except ContextCapacityError:
        if (args.phase not in ('discovery', 'risk', 'verification')
                or os.environ.get('REV_SOURCE_CONTEXT') != '1'):
            raise
    PREPARE_PROGRESS['refusals'] = None
    prepare_stage('compact source proof retry')
    try:
        return attempt(compact=True)
    except ContextCapacityError as error:
        # Delta routing disables both capacity shares and patch-backed navigation.
        if error.delta_source is not None:
            raise
        previous_error = error
        if error.repack:
            PREPARE_PROGRESS['refusals'] = None
            prepare_stage('compact source proof repartition')
            try:
                return attempt(compact=True, group_shares=False)
            except ContextCapacityError as repartition_error:
                previous_error = repartition_error
        roster = read_json(session / 'roster.json')['seats']
        codex_panel = (os.environ.get('REVIEW_COUNCIL_HOST', 'codex') == 'codex'
                       and all(seat['adapter'] == 'codex' for seat in roster if not seat.get('extra')))
        if not codex_panel:
            raise previous_error from None
        previous_refusals = PREPARE_PROGRESS['refusals']
        PREPARE_PROGRESS['refusals'] = None
        prepare_stage('patch-backed source navigation retry')
        try:
            return attempt(compact=True, reuse_patch_navigation=True)
        except ContextCapacityError:
            if args.phase == 'verification':
                PREPARE_PROGRESS['refusals'] = None
                prepare_stage('compact snapshot navigation retry')
                return attempt(compact=True, reuse_patch_navigation=True, compact_navigation_packets=True)
            PREPARE_PROGRESS['refusals'] = previous_refusals
            raise previous_error from None


def _prepare_locked(args, session, compact=False, group_shares=True, reuse_patch_navigation=False,
                    cumulative_source=None, compact_navigation_packets=False):
    full_plan_review = getattr(args, 'full_plan_review', False)
    if full_plan_review and args.phase != 'plan':
        raise ValueError('--full-plan-review belongs only to plan evidence')
    parent_value = getattr(args, 'parent_assignment', None)
    progress = prepare_pr_progress(args, session)
    if parent_value is None or progress is not None:
        validate_pinned_pr_checkout(scope(session), progress)
    repo = Repository(session)
    roster = read_json(session / 'roster.json')
    validate_live_roster_adapters(roster)
    named = []
    for assignment in args.assignment or []:
        seat, separator, _bundle = assignment.partition('=')
        if separator:
            named.append(seat)
    roster = with_workhorse(session, roster, named)
    numeric_values = tuple(getattr(args, name, None) for name in
                           ('numeric_round', 'numeric_min_rounds', 'numeric_panel'))
    numeric = None; numeric_rows = []; numeric_raw = None
    if args.phase == 'numeric':
        if any(value is None for value in numeric_values):
            raise ValueError('numeric phase requires round, minimum and panel')
        numeric, numeric_rows, numeric_raw = numeric_panel_binding(
            session, args.label, roster, *numeric_values)
    elif any(value is not None for value in numeric_values):
        raise ValueError('numeric arguments belong only to numeric evidence')
    parent_assignment = None
    parent_manifest = None
    parent_manifest_hash = None
    replacement_executor = None
    mirror = None
    inherited_progress = None
    same_model_retry = getattr(args, 'same_model_retry', False)
    if same_model_retry and not parent_value:
        raise ValueError('same-model retry requires a parent assignment')
    if parent_value is not None:
        parent_label, separator, parent_seat = parent_value.partition(':')
        if (not parent_value or args.phase != 'repair' or not separator
                or not SAFE_NAME.fullmatch(parent_label)
                or not SAFE_NAME.fullmatch(parent_seat) or parent_label == args.label):
            raise ValueError('invalid parent assignment')
        parent_manifest, parent_manifest_hash = validated_manifest(
            session / f'r{parent_label}-evidence.manifest.json')
        if parent_manifest['phase'] == 'plan':
            raise ValueError('plan parent assignments require whole-panel recovery')
        if parent_seat not in parent_manifest['assignments']:
            raise ValueError('invalid parent assignment')
        root_manifest = replacement_root_manifest(session, parent_manifest, fresh=True)
        if root_manifest['phase'] == 'plan':
            raise ValueError('plan parent assignments require whole-panel recovery')
        if not is_replacement_label(root_manifest['label'], args.label):
            raise ValueError('replacement label must be in the root assignment namespace')
        if progress is None:
            binding = root_manifest.get('pr_progress')
            if binding is None:
                validate_pinned_pr_checkout(repo.scope)
            else:
                raw = attempt_module().private_bytes(session / binding['artifact'])
                if digest(raw) != binding['sha256']:
                    raise ValueError('PR progression artifact hash mismatch')
                inherited_progress = json.loads(raw)
    checkout_progress = progress or inherited_progress
    chunk_mode, source_context_enabled = evidence_modes(os.environ, parent_manifest)
    if parent_manifest is not None:
        compact = parent_manifest['source_context'].get('compact_proofs', False)
        reuse_patch_navigation = parent_manifest['source_context'].get('patch_backed_navigation_reused', False)
        compact_navigation_packets = parent_manifest['source_context'].get('compact_navigation_packets', False)
    source_head = args.head
    pinned_pr_number = repo.scope.get('REV_PR_NUMBER')
    pinned_pr_head = checkout_progress['head'] if checkout_progress else repo.scope.get('REV_PR_HEAD')
    if (pinned_pr_number and args.head is not None
            and args.head != pinned_pr_head):
        raise ValueError(
            f'explicit source selector conflicts with pinned PR #{pinned_pr_number} head')
    if parent_manifest is not None:
        parent_source = parent_manifest['source']
        parent_head = parent_source.get('ref') if parent_source['mode'] == 'ref' else None
        if args.head is not None and args.head != parent_head:
            raise ValueError('explicit source selector conflicts with parent assignment')
        source_head = parent_head
    if (pinned_pr_number and source_head is not None
            and source_head != pinned_pr_head):
        raise ValueError(
            f'parent source conflicts with pinned PR #{pinned_pr_number} head')
    if args.phase == 'plan':
        if not getattr(args, 'plan', None) or not getattr(args, 'plan_sha256', None):
            raise ValueError('plan phase requires --plan and --plan-sha256')
        plan_input = Path(args.plan)
        try:
            plan_input_metadata = plan_input.lstat()
        except OSError as error:
            raise ValueError('plan source is unavailable') from error
        plan_source = plan_input.resolve(strict=True)
        if (stat.S_ISLNK(plan_input_metadata.st_mode) or plan_input_metadata.st_nlink != 1
                or plan_source.parent != session
                or plan_source.is_symlink() or not plan_source.is_file()
                or not re.fullmatch(r'[0-9a-f]{64}', args.plan_sha256)):
            raise ValueError('plan source must be a regular session file with an exact SHA-256')
        plan_raw = plan_source.read_bytes()
        if digest(plan_raw) != args.plan_sha256:
            raise ValueError('stale plan hash')
        state_path = session / 'state.json'
        try:
            state_metadata = state_path.lstat()
        except FileNotFoundError:
            registered_plans = {}
        else:
            if (stat.S_ISLNK(state_metadata.st_mode) or not stat.S_ISREG(state_metadata.st_mode)
                    or state_metadata.st_nlink != 1):
                raise ValueError('invalid plan generation state')
            state = read_json(state_path)
            registered_plans = state.get('plans', {}) if isinstance(state, dict) else None
            if not isinstance(registered_plans, dict):
                raise ValueError('invalid registered plan generations')
        manifest_path = session / f'r{args.label}-evidence.manifest.json'
        if args.label in registered_plans and os.path.lexists(manifest_path):
            raise ValueError('plan generation label is already registered; use a fresh label')
        if args.label in registered_plans:
            skip_prefix = f'Plan panel r{args.label} - SKIPPED:'
            try:
                prior_skip = any(
                    line.startswith(skip_prefix) and line[len(skip_prefix):].strip()
                    for line in (session / 'findings.md').read_text(
                        encoding='utf-8', errors='replace').splitlines())
            except FileNotFoundError:
                prior_skip = False
            if prior_skip:
                raise ValueError('skipped plan generation label is immutable; use a fresh label')
        if plan_declares_ripgrep(plan_raw):
            ripgrep_executable(os.environ)
    else:
        if getattr(args, 'plan', None) or getattr(args, 'plan_sha256', None):
            raise ValueError('--plan belongs only to the plan phase')
        plan_source = None; plan_raw = None
    chosen, owner = assignments(args, roster)
    nav_limit = navigation_total_limit(
        row.get('adapter', '') for row in roster['seats'] if row['seat'] in chosen)
    # An agent seat cannot produce an enforced read transcript, so a panel that includes one cannot
    # be CERTIFIED. That is not a reason to refuse the panel: the value of evidence mode is its
    # structure - bounded assignments, hash-bound patch and source packets, per-cluster closure
    # obligations on a plan - and that structure works on an agent seat. The panel runs and the seat
    # is recorded unenforced, so nothing downstream can mistake it for a certified gate.
    # This covers CODE panels as well as plan panels. The host used to skip preparation for a whole
    # code panel holding an agent row, and since Claude rows resolve to `agent` on every host that
    # does not seat the Claude CLI, that skip meant no code panel ever ran in evidence mode. The
    # seat's audit is not gated on, because the agent pass rate is unmeasured and gating on an
    # unmeasured pass rate would trade one blanket refusal for another.
    unenforced_seats = sorted(row['seat'] for row in roster['seats']
                              if unenforced_adapter(row.get('adapter')) and row.get('seat') in chosen)
    if parent_manifest is not None:
        parent = parent_manifest['assignments'][parent_seat]
        executor = next(iter(chosen)) if len(chosen) == 1 else None
        if executor == parent_seat:
            raise ValueError('replacement executor must differ from the parent seat')
        if executor is None or chosen[executor] != parent['bundle']:
            raise ValueError('repair assignment does not match its parent')
        executor_row = next((row for row in roster['seats'] if row.get('seat') == executor), None)
        if executor_row is None or unenforced_adapter(executor_row.get('adapter')):
            # An Agent result cannot be bound against copying, so it cannot stand in for another seat.
            raise ValueError('replacement executor must be an enforced seat')
        parent_executor = executor_row_for_manifest(session, parent_manifest, parent_seat)
        existing = session / f'r{args.label}-evidence.manifest.json'
        prior = (json.loads(attempt_module().private_bytes(existing, MANIFEST_MAX_BYTES))
                 if existing.exists() else None)
        prior_binding = (prior.get('parent_assignment') or {}) if prior is not None else {}
        terminal = (same_model_failure_binding(session, parent_label, parent_seat, executor,
                                               prior_binding.get('terminal_failure'))
                    if same_model_retry else attempt_module().terminal_failure(
                        session, parent_label, parent_seat,
                        session / f'r{parent_label}-{parent_seat}.prompt.md', replacement_seat=executor))
        if not terminal:
            raise ValueError('parent assignment has no recorded terminal failure')
        replacement_executor = replacement_executor_metadata(executor_row)
        validate_replacement_edge(
            parent_executor, replacement_executor,
            parent_is_repair=parent_manifest['phase'] == 'repair',
            chain=session_chain(session), same_model_retry=same_model_retry)
        if same_model_retry:
            suffix = '-evidence.manifest.json'
            for path in session.glob(f'r{parent_label}x*-evidence.manifest.json'):
                if path == existing or not is_replacement_label(parent_label, path.name[1:-len(suffix)]):
                    continue
                other = json.loads(attempt_module().private_bytes(path, MANIFEST_MAX_BYTES)).get('parent_assignment') or {}
                if (other.get('same_model_retry') is True
                        and other.get('manifest_sha256') == parent_manifest_hash
                        and other.get('seat') == parent_seat):
                    raise ValueError('same-model retry already prepared for this assignment')
        if prior is not None:
            if (prior_binding.get('manifest') != f'r{parent_label}-evidence.manifest.json'
                    or prior_binding.get('manifest_sha256') != parent_manifest_hash
                    or prior_binding.get('seat') != parent_seat
                    or prior_binding.get('same_model_retry', False) != same_model_retry
                    or prior.get('replacement_executor') != replacement_executor
                    or list(prior.get('assignments') or {}) != [executor]):
                raise ValueError('replacement label is already bound to another parent assignment')
            validated_manifest(existing)
            discard_prepare_diagnostic(session, args.label)
            print(existing)
            return
        roster_seat = parent_executor
        if roster_seat is None:
            raise ValueError('parent assignment seat is absent from roster')
        parent_assignment = {
            'manifest': f'r{parent_label}-evidence.manifest.json',
            'manifest_sha256': parent_manifest_hash,
            'seat': parent_seat,
            'snapshot_tree': parent_manifest['snapshot_tree'],
            'roster_sha256': parent_manifest['inputs']['roster.json'],
            'assignment_sha256': digest(encoded(parent)),
            'bundle': parent['bundle'],
            'adapter': parent['adapter'],
            'model': roster_seat.get('model'),
            'effort': roster_seat.get('effort'),
            'patch_chunks_mode': chunk_mode,
            'source_context_enabled': source_context_enabled,
            'mirrors_parent': True,
        }
        if same_model_retry:
            parent_assignment['same_model_retry'] = True
            parent_assignment['terminal_failure'] = terminal
        if parent['scope'] in MIRRORED_SCOPES:
            mirror = {'manifest': parent_manifest, 'seat': parent_seat, 'assignment': parent,
                      'evidence_path': session / f'r{parent_label}-evidence.json'}
    contract_input = provider_contract_input(session)
    inputs = input_hashes(session, contract_input[0] if contract_input else None)
    for name in ('files.txt', 'untracked.txt'):
        if inputs[name] is not None:
            for path in (session / name).read_text().splitlines():
                if path and not repo.scoped(path):
                    raise ValueError('inventory path outside literal scope: ' + path)
    base_tree = repo.tree(repo.scope['REV_BASE'])
    source = {'mode': 'ref', 'ref': source_head} if source_head else {'mode': 'worktree'}
    unknown_ref = False
    prepare_stage('snapshot')
    try:
        snapshot, snapshot_unsafe = repo.snapshot(source_head)
    except ValueError:
        if not source_head:
            raise
        snapshot, snapshot_unsafe = repo.snapshot()
        source = {'mode': 'worktree'}
        unknown_ref = True
    prepare_stage('changes')
    patches, hunks, categories, opaque = repo.changes(base_tree, snapshot)
    if mirror is not None:
        parent_patch = f"r{parent_manifest['label']}-full.patch"
        frozen_patch = (session / parent_patch).read_bytes()
        if (digest(frozen_patch) != parent_manifest['artifacts'][parent_patch]['sha256']
                or not patch_matches(frozen_patch, patches)):
            raise ValueError('repair patch does not match its frozen parent')
        patches = list(split_patch(frozen_patch, categories).items())
    prepare_stage('facts')
    data = facts(repo, snapshot, hunks, categories, base_tree)
    deps_view = dependency_view(repo, session, snapshot)
    plan_clusters = None
    if args.phase == 'plan':
        snapshot_entries = repo.entries(snapshot); base_entries = repo.entries(base_tree)
        plan_entry_map = dict(base_entries); plan_entry_map.update(snapshot_entries)
        reject_plan_artifact_collision(plan_entry_map, args.label)
        prepare_stage('plan-parse')
        plan_clusters = parse_plan(plan_raw, set(plan_entry_map))
        for cluster in plan_clusters:
            for row in cluster['paths']:
                try:
                    if not repo.scoped(row['path']):
                        raise ValueError(f'path is outside literal scope "{row["path"]}"')
                    validate_plan_source_location(repo, plan_entry_map, row)
                except ValueError as error:
                    raise plan_field_refusal(cluster['id'], row['field'], error) from None
        if snapshot_unsafe:
            raise ValueError('unsupported snapshot cannot support receipt-relative plan evidence')
    data['instructions'], instruction_packet = instructions(
        repo, snapshot, instruction_coverage_paths(data, categories, plan_clusters),
        source['mode'] == 'worktree')
    data.update(hunks=hunks, mechanical={p: c for p, c in categories.items() if c != 'semantic'},
                mechanical_owner=owner)
    prefix = f'r{args.label}'
    plan_search_artifacts = {}
    if args.phase == 'plan':
        prepare_stage('plan-search')
        plan_clusters, plan_search_artifacts = prepare_plan_searches(
            repo, snapshot, plan_clusters, prefix, base_tree)
    full = b''.join(patch for _, patch in patches)
    semantic = b''.join(patch for path, patch in patches if categories[path] == 'semantic')
    packet = markdown(data, total_limit=nav_limit)
    prepare_stage('prior-coverage')
    prior = (prior_coverage(session, repo, base_tree) if args.phase in ('verification', 'plan')
             else {'status': 'absent', 'coverage': None, 'reason': None})
    previous = prior['coverage']
    source_binding = (base_tree, snapshot, source, snapshot_unsafe, inputs, progress,
                      previous['coverage_reference'] if previous else None)
    if cumulative_source is not None and source_binding != cumulative_source:
        raise ValueError('verification source changed after delta capacity refusal')
    fallback = prior['reason']
    delta = b''; delta_unsafe = []; delta_categories = {}; delta_hunks = []; changes = []
    if previous and args.phase in ('verification', 'plan'):
        changes, delta_hunks, delta_categories, delta_unsafe = repo.changes(previous['snapshot_tree'], snapshot)
        delta = b''.join(patch for path, patch in changes if delta_categories[path] == 'semantic')
    use_delta = False
    if args.phase == 'verification':
        if not bundle_coverage(chosen) or owner is None:
            fallback = 'missing bundle or full-state assignment'
        elif prior['status'] == 'invalid':
            fallback = prior['reason']
        elif not previous or cumulative_source is not None:
            pass
        elif previous['snapshot_tree'] == snapshot:
            pass
        elif snapshot_unsafe or delta_unsafe:
            fallback = 'unsafe or opaque delta'
        elif not delta:
            pass
        elif len(delta.split()) + len(packet.split()) + len(instruction_packet.split()) >= len(semantic.split()):
            pass
        else:
            delta_data = data
            delta_instructions = instruction_packet
            delta_packet = packet
            if source_context_enabled and not unknown_ref:
                context_hunks = source_context_hunks(hunks, delta_hunks, delta_categories)
                if context_hunks != hunks:
                    delta_data = dict(data, source_context_hunks=context_hunks)
                    delta_data['instructions'], delta_instructions = instructions(
                        repo, snapshot, instruction_coverage_paths(delta_data, categories),
                        source['mode'] == 'worktree')
                    delta_packet = markdown(delta_data, total_limit=nav_limit)
            if len(delta.split()) + len(delta_packet.split()) + len(delta_instructions.split()) >= len(semantic.split()):
                if delta_data is not data and delta_instructions != instruction_packet:
                    raise ValueError('source context instruction expansion exceeds delta budget')
            else:
                data = delta_data; instruction_packet = delta_instructions
                fallback = None; use_delta = True
    elif args.phase != 'plan':
        fallback = None
    if args.phase == 'risk' and (not bundle_coverage(chosen) or owner is None):
        fallback = 'missing bundle or full-state assignment'
    if snapshot_unsafe:
        fallback = 'snapshot contains unsupported files'; use_delta = False
    if unknown_ref:
        fallback = 'unknown reviewed ref; full current worktree required'; use_delta = False
    if mirror is not None and source_context_enabled and not unknown_ref:
        # A replacement proves the same hunks its parent was given, so a delta owner stays small.
        context_hunks = mirrored_context_hunks(mirror, True)
        if context_hunks is not None:
            data = dict(data, source_context_hunks=context_hunks)
            data['instructions'], instruction_packet = instructions(
                repo, snapshot, instruction_coverage_paths(data, categories),
                source['mode'] == 'worktree')
    plan_delta_mode = None
    plan_delta_reason = None
    if args.phase == 'plan':
        if prior['status'] != 'valid':
            plan_delta_mode = 'cumulative-closure'
            plan_delta_reason = prior['reason'] or 'coverage predecessor is absent'
        elif snapshot_unsafe or delta_unsafe:
            plan_delta_mode = 'cumulative-closure'
            plan_delta_reason = 'coverage predecessor delta is unsafe or opaque'
        else:
            plan_delta_mode = 'receipt-delta'
        fallback = None
    basis = {p: patch for p, patch in (changes if use_delta else patches)
             if (delta_categories if use_delta else categories)[p] == 'semantic'}
    closure_paths = []
    plan_patch_basis = None
    if args.phase == 'plan':
        changed = {path: patch for path, patch in patches}
        closure_paths = plan_closure_paths(plan_clusters, data['dependencies'], changed)
        if not closure_paths:
            raise ValueError('plan closure contains no changed paths')
        if set(closure_paths) & set(opaque):
            raise ValueError('plan closure contains opaque changed paths')
        basis = {path: changed[path] for path in closure_paths}
        closure_raw = b''.join(basis[path] for path in sorted(basis))
        if len(closure_raw) > PLAN_CLOSURE_MAX_BYTES:
            raise ValueError('plan closure is oversized')
        if plan_delta_mode == 'receipt-delta':
            plan_patch_basis = {path: patch for path, patch in changes
                                if delta_categories[path] == 'semantic'}
        else:
            plan_patch_basis = changed
    if not basis and not fallback and args.phase not in ('repair', 'numeric'):
        fallback = 'no semantic components'; use_delta = False
    if use_delta:
        reuse_patch_navigation = False
    reuse = None
    if args.phase == 'plan':
        plan_assignments, plan_delta_assignments = split_plan_cluster_assignments(
            chosen, owner, plan_clusters)
        owner_row = next(row for row in roster['seats'] if row['seat'] == owner)
        if not full_plan_review and len(chosen) == 1 and not unenforced_adapter(owner_row['adapter']):
            boundary = {'snapshot_tree': snapshot, 'base_tree': base_tree, 'scope': repo.selected,
                        'source': source, 'inputs': inputs, 'instructions': data['instructions']}
            reuse = plan_reuse_reference(
                session, args.label, plan_raw, plan_clusters, boundary, owner, data)
            if reuse:
                plan_assignments[owner] = [cluster_id for cluster_id in plan_assignments[owner]
                                           if cluster_id not in reuse['clusters']]
        components = plan_components_for(
            basis, data['dependencies'], chosen, owner, plan_clusters,
            cluster_assignments=plan_assignments)
    else:
        plan_assignments = {}; plan_delta_assignments = {}
        components = components_for(
            basis, data['dependencies'], chosen, owner,
            previous.get('routing_findings', previous.get('findings')) if use_delta else None)
        if mirror is not None:
            components = mirrored_components(mirror, executor, owner)
    scopes = {}
    specialist_artifacts = {}
    patch_bodies = {}
    plan_owned_paths = (plan_delta_paths(
        chosen, owner, plan_clusters, plan_delta_assignments,
        data['dependencies'], plan_patch_basis) if args.phase == 'plan' else {})
    adapters = {s['seat']: s.get('adapter', '') for s in roster['seats']}
    for seat, bundle in chosen.items():
        mode = 'full' if seat == owner or args.phase in ('repair', 'numeric') else 'semantic'
        if args.phase == 'plan':
            mode = ('full' if seat == owner else
                    'delta' if plan_delta_mode == 'receipt-delta' else 'closure')
        if args.phase == 'verification':
            mode = ('full' if seat == owner else 'delta' if use_delta else 'semantic')
            if fallback:
                mode = 'full'
        if fallback and args.phase != 'verification':
            mode = 'full'
        if mirror is not None:
            mode = mirror['assignment']['scope']
        name = f'{prefix}-full.patch' if mode == 'full' else f'{prefix}-{seat}.patch'
        component_ids = [c['id'] for c in components if mode == 'full' or seat in c['specialists']]
        roster_seat = next(row for row in roster['seats'] if row['seat'] == seat)
        if mode != 'full':
            if mode == 'share':
                patch_map = dict(patches)
                specialist_artifacts[name] = b''.join(patch_map[p] for p in parent['share_paths'])
            elif args.phase == 'plan':
                paths = plan_owned_paths[seat]
                specialist_artifacts[name] = b''.join(
                    plan_patch_basis[p] for p in paths)
            else:
                paths = {p for c in components if seat in c['specialists'] for p in c['files']}
                specialist_artifacts[name] = b''.join(basis[p] for p in sorted(paths))
        patch_body = full if mode == 'full' else specialist_artifacts[name]
        patch_bodies[seat] = patch_body
        scopes[seat] = {'bundle': bundle, 'bundles': bundle.split('+'), 'scope': mode,
                        'full_state': mode == 'full', 'adapter': adapters[seat], 'components': component_ids,
                        'model': roster_seat.get('model'),
                        'patch': str(session / name), 'patch_sha256': digest(patch_body),
                        'patch_bytes': len(patch_body), 'patch_lines': len(split_lf_lines(patch_body))}
        if adapters[seat] == 'cursor-sdk' and 'cursor_sdk' in roster_seat:
            scopes[seat].update(cursor_sdk_identity(roster_seat))
        if mode == 'share':
            scopes[seat].update(share_of=parent['share_of'], share_paths=parent['share_paths'])
            for field in ('partition_interfaces', 'historical_partition_interfaces'):
                if field in parent:
                    scopes[seat][field] = parent[field]
        if mirror is not None and not replacement_assignment_matches(
                parent_assignment, mirror['assignment'], scopes[seat]):
            raise ValueError('repair child does not match its parent assignment')
        if numeric is not None:
            scopes[seat]['emphasis'] = next(row[2] for row in numeric_rows if row[0] == seat)
        elif parent_manifest is not None and 'emphasis' in parent:
            scopes[seat]['emphasis'] = parent['emphasis']
        if args.phase == 'plan':
            scopes[seat]['plan_clusters'] = plan_assignments[seat]
            scopes[seat]['delta_clusters'] = plan_delta_assignments[seat]
            scopes[seat]['delta_paths'] = sorted(paths) if mode != 'full' else []
    if (reuse_patch_navigation and parent_manifest is None
            and any(scope['adapter'] != 'codex' for scope in scopes.values())):
        raise ValueError('patch-backed navigation fallback requires a Codex panel')
    patch_sets, patch_chunk_artifacts = patch_sets_for(
        scopes, patch_bodies, prefix, chunk_mode)
    prepared_search_bytes = 0
    prepared_search_words = 0
    if args.phase == 'plan':
        clusters_by_id = {cluster['id']: cluster for cluster in plan_clusters}
        for assignment in scopes.values():
            for cluster_id in assignment['plan_clusters']:
                proof = clusters_by_id[cluster_id]['search_proof']
                raw = plan_search_artifacts[proof['artifact']]
                prepared_search_bytes += len(raw)
                prepared_search_words += len(raw.split())
        if len(chosen) > 1 and (sum(len(body) for body in patch_bodies.values()) + prepared_search_bytes
                                > len(full) * len(chosen) * 9 // 10):
            raise ValueError('routed plan inputs save less than 10 percent')
    data['assignments'] = scopes
    predecessor = (previous['coverage_reference']
                   if previous and (use_delta or args.phase == 'plan') else None)
    data.update(phase=args.phase, snapshot_tree=snapshot, base_tree=base_tree,
                fallback_reason=fallback, predecessor=predecessor, delta_unsafe=delta_unsafe,
                scope=repo.selected, paths=sorted(categories),
                semantic_paths=sorted(p for p in categories if categories[p] == 'semantic'),
                delta_paths=sorted(p for p in delta_categories if delta_categories[p] == 'semantic'),
                components=components)
    if numeric is not None:
        data['numeric'] = numeric
    if parent_assignment is not None:
        if (snapshot != parent_manifest['snapshot_tree'] or base_tree != parent_manifest['base_tree']
                or source != parent_manifest['source'] or inputs['roster.json'] != parent_assignment['roster_sha256']):
            raise ValueError('repair child does not match its parent panel boundary')
        data['parent_assignment'] = parent_assignment
        data['replacement_executor'] = replacement_executor
    if args.phase == 'plan':
        plan_name = prefix + '-plan.md'
        data['plan'] = {'source': str(plan_source), 'source_sha256': args.plan_sha256,
                        'artifact': plan_name, 'sha256': digest(plan_raw), 'bytes': len(plan_raw),
                        'clusters': plan_clusters, 'closure_paths': closure_paths,
                        'routing_version': 1, 'delta_mode': plan_delta_mode,
                        'delta_reason': plan_delta_reason,
                        'common_artifacts': [prefix + '-evidence.md']}
        if reuse:
            data['plan']['reuse'] = reuse
    shares = {}
    share_budgets = {}
    partitioned_shares = False
    partition_history = None
    logical_scopes = {seat: assignment.copy() for seat, assignment in scopes.items()}
    logical_bodies = patch_bodies.copy()
    logical_patch_artifacts = specialist_artifacts.copy()
    patch_map = dict(patches)

    def specialist_context_costs():
        specialists = {seat: scope for seat, scope in scopes.items() if seat != owner}
        context, _ = source_context(repo, snapshot, base_tree, data, components, specialists,
                                    None, prefix, True, patch_bodies=patch_bodies, compact=True)
        limits = {seat: context_budget.seat_budget_tokens(scope['adapter'], scope.get('model'))
                  for seat, scope in specialists.items()}
        measured = compile_task_capacity(specialists, patch_sets, context, context_budgets=limits,
                                         instruction_bytes=len(instruction_packet))
        return {seat: row['projected_context_tokens'] for seat, row in measured['seats'].items()}

    def install_shares():
        nonlocal scopes, patch_bodies, specialist_artifacts, patch_sets, patch_chunk_artifacts
        scopes = {seat: assignment.copy() for seat, assignment in logical_scopes.items()}
        patch_bodies = logical_bodies.copy()
        specialist_artifacts = logical_patch_artifacts.copy()
        for logical, parts in shares.items():
            patch_bodies.pop(logical)
            if logical != owner:
                specialist_artifacts.pop(Path(scopes[logical]['patch']).name)
            scopes, bodies, artifacts = apply_capacity_shares(
                session, prefix, logical, scopes, patch_map, parts)
            if partitioned_shares:
                logical_paths = {path for part in parts for path in part['paths']}
                for index, part in enumerate(parts, 1):
                    alias = scopes[f'{logical}-s{index}']
                    alias['partition_interfaces'] = partition_interfaces(part['paths'], logical_paths, components)
                    alias['historical_partition_interfaces'] = partition_interfaces(
                        part['paths'], logical_paths, components, partition_history)
            patch_bodies.update(bodies)
            specialist_artifacts.update(artifacts)
        patch_sets, patch_chunk_artifacts = patch_sets_for(scopes, patch_bodies, prefix, chunk_mode)
        data['assignments'] = scopes

    def context_overflows(task_capacity, budgets):
        for seat, assignment in scopes.items():
            share_of = assignment.get('share_of')
            budget = share_budgets[share_of] if share_of in share_budgets else budgets[seat]
            if budget is None:
                continue
            projected = task_capacity['seats'][seat].get('projected_context_tokens')
            if can_partition and assignment['adapter'] == 'codex':
                # Count the launcher's hash cost without changing recorded capacity projections.
                rate = context_budget.PACKET_BYTES_PER_TOKEN
                projected += math.ceil(sum(
                    context_budget.context_tokens(source_artifacts[shard['artifact']], rate) - shard['bytes'] / rate
                    for shard in data['source_context']['seats'][seat]['shards']))
            if projected > budget:
                yield seat, projected, budget

    def split_overflows(overflows):
        by_logical = {}
        for seat, _, _ in overflows:
            assignment = scopes[seat]
            logical = assignment.get('share_of', seat)
            paths = (assignment.get('share_paths') or (sorted(patch_map) if assignment['full_state']
                     else sorted(seat_assigned_files(assignment, components))))
            parts = bisect_capacity_paths(paths, components, patch_map)
            if parts is None:
                return False
            by_logical.setdefault(logical, {})[tuple(paths)] = parts
        for logical, replacements in by_logical.items():
            current = shares.get(logical)
            if current is None:
                [parts] = replacements.values()
            else:
                parts = [piece for part in current
                         for piece in replacements.get(tuple(part['paths']), [part])]
            shares[logical] = parts
            if logical not in share_budgets:
                assignment = logical_scopes[logical]
                budget = context_budget.seat_budget_tokens(assignment['adapter'], assignment['model'])
                share_budgets[logical] = chain_context_floor(session, roster, budget)
        return True

    if (args.phase in ('discovery', 'risk', 'verification') and parent_manifest is None
            and not fallback and not use_delta and scopes[owner]['full_state'] and len(chosen) > 1):
        owner_shares, share_budget = split_full_state_owner(
            session, roster, owner, scopes[owner], components, patch_map, categories,
            patch_sets[scopes[owner]['patch_set']],
            lambda: source_context(
                repo, snapshot, base_tree, data, components, {owner: scopes[owner]}, owner,
                prefix, source_context_enabled, None, patch_bodies, compact)[0],
            instruction_bytes=len(instruction_packet),
            specialist_costs=specialist_context_costs if compact and group_shares else None,
            force_measure=compact, reuse_patch_navigation=reuse_patch_navigation)
        if owner_shares:
            shares[owner] = owner_shares
            share_budgets[owner] = share_budget
            install_shares()
    patch_chunks_effective_mode = chunk_mode
    budget_evidence = None if plan_clusters is not None else data
    budget_components = None if plan_clusters is not None else components
    can_partition = (args.phase == 'verification' and reuse_patch_navigation and not fallback
                     and not use_delta and parent_manifest is None and len(logical_scopes) > 1)
    while True:
        prepare_stage('source-context')
        data['source_context'], source_artifacts = source_context(
            repo, snapshot, base_tree, data, components, scopes,
            source_packet_owner({'mechanical_owner': owner}, mirror), prefix, source_context_enabled,
            plan_clusters, patch_bodies, compact, reuse_patch_navigation, compact_navigation_packets)
        prepare_stage('capacity')
        context_budgets = {seat: context_budget.seat_budget_tokens(assignment['adapter'], assignment.get('model'))
                           for seat, assignment in scopes.items()}
        task_capacity = compile_task_capacity(
            scopes, patch_sets, data['source_context'], plan_clusters,
            budget_evidence, budget_components, context_budgets=context_budgets,
            instruction_bytes=len(instruction_packet))
        if not can_partition or task_capacity_errors(task_capacity):
            break
        overflows = list(context_overflows(task_capacity, context_budgets))
        if not overflows or not split_overflows(overflows):
            break
        partitioned_shares = True
        if partition_history is None:
            partition_history = historical_partition_edges(repo, base_tree, data['semantic_paths'], data['dependencies'])
        prepare_stage('partitioned verification capacity retry')
        install_shares()
    capacity_failures = task_capacity_errors(task_capacity)
    if chunk_mode == 'auto' and any(
            failure.startswith('task exceeds provider turn capacity: ')
            for failure in capacity_failures):
        forced_sets, forced_artifacts = patch_sets_for(
            scopes, patch_bodies, prefix, '1')
        forced_capacity = compile_task_capacity(
            scopes, forced_sets, data['source_context'], plan_clusters,
            budget_evidence, budget_components, context_budgets=context_budgets,
            instruction_bytes=len(instruction_packet))
        if not task_capacity_errors(forced_capacity):
            patch_sets = forced_sets
            patch_chunk_artifacts = forced_artifacts
            task_capacity = forced_capacity
            capacity_failures = []
            patch_chunks_effective_mode = '1'
    if capacity_failures:
        PREPARE_PROGRESS['refusals'] = capacity_refusal_rows(task_capacity)
        if use_delta and not any(row['unrepresentable_import_proofs']
                                 for row in task_capacity['seats'].values()):
            raise ContextCapacityError(capacity_failures[0], delta_source=source_binding)
        if (args.phase == 'verification' and not compact and source_context_enabled
                and PREPARE_PROGRESS['refusals'] and not any(
                    row['unrepresentable_import_proofs'] for row in task_capacity['seats'].values())):
            raise ContextCapacityError(capacity_failures[0])
        raise ValueError(capacity_failures[0])
    enforced_budgets = (context_budgets if source_context_enabled and (
        compact or args.phase in ('discovery', 'risk', 'verification')) else dict.fromkeys(scopes))
    for seat, projected, budget in context_overflows(task_capacity, enforced_budgets):
        assignment = scopes[seat]
        paths = assignment.get('share_paths') or sorted(seat_assigned_files(assignment, components))
        context_capacity_refusal(seat, projected, budget, paths,
                                 repack=bool(compact and group_shares and assignment.get('share_of')),
                                 delta_source=source_binding if use_delta else None)
    if args.phase == 'plan':
        clusters_by_id = {cluster['id']: cluster for cluster in plan_clusters}
        for seat, assignment in scopes.items():
            required = {Path(assignment['patch']).name}
            patch_set = patch_sets[assignment['patch_set']]
            required.update(chunk['artifact'] for chunk in patch_set['chunks'])
            source_packet = data['source_context']['seats'][seat]
            required.update(shard['artifact'] for shard in source_packet['shards'])
            required.update(segment['artifact']
                            for source_range in source_packet['required_source_ranges']
                            for segment in source_range['segments'])
            assignment['required_artifacts'] = sorted(required)
    packet = markdown(data, total_limit=nav_limit)
    artifacts = {prefix + '-full.patch': full, prefix + '-semantic.patch': semantic,
                 prefix + '-delta.patch': delta, prefix + '-evidence.json': encoded(data),
                 prefix + '-evidence.md': packet, prefix + '-instructions.md': instruction_packet,
                 **specialist_artifacts, **source_artifacts, **patch_chunk_artifacts,
                 **plan_search_artifacts}
    if args.phase == 'plan':
        artifacts[prefix + '-plan.md'] = plan_raw
        artifacts[prefix + '-plan-closure.patch'] = closure_raw
    if progress is not None:
        if snapshot != progress['snapshot_tree']:
            raise ValueError('PR progression source differs from declared snapshot')
        artifacts[prefix + '-pr-progress.json'] = encoded(progress)
    if numeric is not None:
        artifacts[numeric['panel']] = numeric_raw
    words = {'full': len(full.split()), 'semantic': len(semantic.split()), 'delta': len(delta.split()),
             'evidence': len(packet.split()) + len(instruction_packet.split())}
    words['source_context'] = sum(len(raw.split()) for raw in source_artifacts.values())
    words['assigned_patch'] = sum(len(artifacts[Path(a['patch']).name].split()) for a in scopes.values())
    if args.phase == 'plan':
        words['plan'] = len(plan_raw.split())
        words['closure'] = len(artifacts[prefix + '-plan-closure.patch'].split())
        words['prepared_search'] = prepared_search_words
    words['avoided'] = max(0, len(scopes) * words['full'] - words['assigned_patch']
                           - len(scopes) * words['evidence'] - words['source_context']
                           - words.get('prepared_search', 0))
    manifest = {'schema_version': 4 if args.phase == 'plan' else 2, 'session': str(session), 'label': args.label,
                'phase': args.phase, 'snapshot_tree': snapshot, 'base_tree': base_tree,
                'source': source, 'snapshot_unsafe': snapshot_unsafe, 'assignments': scopes,
                'predecessor': predecessor, 'delta_unsafe': delta_unsafe,
                'mechanical_owner': owner, 'mechanical': data['mechanical'], 'fallback_reason': fallback,
                'scope': repo.selected, 'paths': data['paths'], 'semantic_paths': data['semantic_paths'],
                'delta_paths': data['delta_paths'], 'components': components, 'instructions': data['instructions'],
                'source_context': data['source_context'],
                'patch_chunks_mode': chunk_mode,
                'patch_chunks_effective_mode': patch_chunks_effective_mode,
                'patch_chunks_enabled': chunk_mode != '0', 'patch_sets': patch_sets,
                'task_capacity': task_capacity,
                'word_counts': words, 'inputs': inputs,
                'artifacts': {name: {'sha256': digest(raw), 'words': len(raw.split())} for name, raw in artifacts.items()}}
    if shares:
        manifest['shares'] = {logical: {
            'seats': [f'{logical}-s{index}' for index in range(1, len(parts) + 1)],
            'components': logical_scopes[logical]['components']}
            for logical, parts in shares.items()}
    if partitioned_shares:
        manifest['partitioned_shares'] = True
        manifest['partition_history'] = partition_history
    if progress is not None:
        manifest['pr_progress'] = {'artifact': prefix + '-pr-progress.json',
                                   'sha256': digest(encoded(progress))}
    if args.phase == 'plan':
        manifest['plan'] = data['plan']
    if numeric is not None:
        manifest['numeric'] = numeric
    if deps_view is not None:
        manifest['dependency_view'] = deps_view
    # Recorded on EVERY manifest, so a consumer never has to infer enforcement from the roster.
    # A non-empty list means those seats cannot supply a read audit and the panel is not certified.
    manifest['unenforced_seats'] = unenforced_seats
    if parent_assignment is not None:
        manifest['parent_assignment'] = parent_assignment
        manifest['replacement_executor'] = replacement_executor
    manifest_raw = manifest_bytes(manifest)
    manifest_path = session / (prefix + '-evidence.manifest.json')
    receipt_path = session / (prefix + '-coverage.receipt.json')
    if receipt_path.exists() and (not manifest_path.exists() or manifest_path.read_bytes() != manifest_raw):
        raise ValueError('cannot replace an already receipted manifest')
    frozen = progress is not None
    if manifest_path.exists():
        old_raw = attempt_module().private_bytes(manifest_path)
        old = json.loads(old_raw)
        if (old.get('parent_assignment') or {}).get('same_model_retry') is True:
            if old_raw != manifest_raw:
                raise ValueError('cannot overwrite an immutable same-model retry generation')
            frozen = True
        frozen = frozen or 'pr_progress' in old
    for path in session.glob('r*-pr-progress.json'):
        prior = json.loads(attempt_module().private_bytes(path)).get('prior', '')
        frozen = frozen or prior.split(':', 1)[0] == args.label
    if frozen and manifest_path.exists() and attempt_module().private_bytes(manifest_path) != manifest_raw:
        raise ValueError('cannot overwrite an immutable PR progression generation')
    if checkout_progress is not None:
        observed = pr_progress_observation(
            session, checkout_progress['prior'], checkout_progress['live_head'],
            published_head=inherited_progress['head'] if inherited_progress is not None else None,
            require_idle=inherited_progress is None)
        if any(checkout_progress[key] != value for key, value in observed.items()):
            raise ValueError('PR progression changed during preparation')
    writer = publish_pr_generation if frozen or same_model_retry else publish
    prepare_stage('publish')
    for name, raw in artifacts.items():
        if numeric is not None and name == numeric['panel']:
            continue
        writer(session / name, raw)
    if numeric is not None and attempt_module().private_bytes(session / numeric['panel']) != numeric_raw:
        raise ValueError('numeric panel changed during preparation')
    writer(manifest_path, manifest_raw)
    discard_prepare_diagnostic(session, args.label)
    print(manifest_path)


def source_snapshot_entries(manifest, seats):
    context = manifest['source_context']
    if context['enabled'] or not any(
            context['seats'].get(seat, {}).get('source_read_required') for seat in seats):
        return None
    repository = Repository(Path(manifest['session']))
    return repository.entries(manifest['snapshot_tree'])


def render(args):
    manifest, mh = validated_manifest(
        args.manifest, fresh=not args.offline, offline=args.offline,
        replay_plan_searches=False)
    snapshot_entries = source_snapshot_entries(manifest, [args.seat])
    render_seat(manifest, mh, args.seat, args.plan_source, snapshot_entries)


def render_panel(args):
    """Render every seat from one manifest read; validate-prompt binds the embedded hash."""
    raw = Path(args.manifest).read_bytes()
    manifest = expand_manifest(json.loads(raw))
    mh = digest(raw)
    output = Path(args.output_dir)
    if output.is_symlink() or not output.is_dir():
        raise ValueError('fragment output is not a directory')
    if len(set(args.seats)) != len(args.seats):
        raise ValueError('duplicate panel seat')
    if args.phase is not None and args.phase != manifest['phase']:
        raise ValueError('evidence manifest phase is ' + str(manifest['phase']) + ', not ' + args.phase)
    if manifest['phase'] == 'numeric' and args.seats != manifest['numeric']['launched_seats']:
        raise ValueError('numeric render must include its exact ordered launched seats')
    snapshot_entries = source_snapshot_entries(manifest, args.seats)
    for seat in args.seats:
        if not SAFE_NAME.fullmatch(seat):
            raise ValueError('invalid panel seat: ' + seat)
        fragment = io.StringIO()
        with redirect_stdout(fragment):
            render_seat(manifest, mh, seat, args.plan_source, snapshot_entries)
        (output / seat).write_bytes(fragment.getvalue().encode(sys.stdout.encoding, sys.stdout.errors))
    print(manifest['phase'])


def render_seat(manifest, mh, seat, plan_source, snapshot_entries=None):
    assignment = manifest['assignments'].get(seat)
    if assignment is None:
        raise ValueError('seat not assigned')
    expected_plan = (Path(manifest['session']) / manifest['plan']['artifact']
                     if manifest['phase'] == 'plan' else None)
    if expected_plan is None:
        if plan_source:
            raise ValueError('--plan-source belongs only to plan evidence')
    elif not plan_source or Path(plan_source).resolve() != expected_plan:
        raise ValueError('plan evidence requires its immutable plan snapshot')
    print('Evidence manifest SHA-256: ' + mh)
    if 'pr_progress' in manifest:
        binding = manifest['pr_progress']
        record = json.loads(attempt_module().private_bytes(Path(manifest['session']) / binding['artifact']))
        print('Explicit controller-owned PR progression: ' + json.dumps(
            dict(binding, head=record['head'], live_head=record['live_head'],
                 snapshot_tree=record['snapshot_tree'], prior=record['prior'], reason=record['reason']), sort_keys=True))
    print('Assigned scope: ' + assignment['scope'])
    if manifest['phase'] != 'plan' and manifest['scope'] != '.':
        print(
            f"The frozen snapshot overlays only {manifest['scope']} from the reviewed checkout. "
            'Live sibling files can differ from the snapshot or be absent. Read them only for context. '
            'Cite the scoped cause in the frozen source. Record a defect entirely in a live sibling file in the summary.'
        )
    print('Assigned risk bundle: ' + assignment['bundle'])
    capacity = (manifest.get('task_capacity', {}).get('seats', {}).get(seat)
                if isinstance(manifest.get('task_capacity'), dict) else None)
    context = manifest['source_context']['seats'][seat]
    source_target = (capacity.get('repository_source_target')
                     if isinstance(capacity, dict) else None)
    expansion_limit = repository_expansion_call_limit_for_seat(
        context['source_read_required'], source_target, assignment.get('model'))
    refutation_reserve = repository_refutation_call_reserve_for_model(
        assignment.get('model'))
    if isinstance(capacity, dict):
        expansion_limit = capacity.get('repository_expansion_call_limit', expansion_limit)
        refutation_reserve = capacity.get('repository_refutation_call_reserve', refutation_reserve)
    mandatory_limit = expansion_limit - refutation_reserve
    print('Repository expansion-call budget: ' + str(expansion_limit)
          + ' total; finish required reads by call ' + str(mandatory_limit)
          + ' and reserve calls ' + str(mandatory_limit + 1) + '-'
          + str(expansion_limit) + ' for refutation.')
    if isinstance(capacity, dict):
        limit = capacity.get('provider_turn_limit')
        limit_text = (str(limit) if isinstance(limit, int)
                      else 'none registered; estimate is advisory')
        projected_turns = capacity['projected_turns'] + refutation_reserve - capacity[
            'repository_refutation_turns']
        print('Prepared workload estimate: ' + str(projected_turns)
              + ' turns; patch proof ' + str(capacity['patch_proof_calls']) + ' reads/'
              + str(capacity['patch_proof_turns']) + ' turns; source packets '
              + str(capacity['source_packet_calls']) + ' reads; required source segments '
              + str(capacity['source_segment_calls']) + ' reads/'
              + str(capacity['source_segment_turns']) + ' turns; mandatory repository reads '
              + str(capacity['mandatory_repository_reads']) + ' reads/'
              + str(capacity['mandatory_repository_read_turns']) + ' turns; evidence index '
              + str(capacity['evidence_index_turns']) + ' turn; refutation reserve '
              + str(refutation_reserve) + ' turns; final result '
              + str(capacity['final_result_turns']) + ' turn; provider hard limit ' + limit_text)
    patch_mode = assignment['patch_read_mode']
    if (manifest['schema_version'] == 4 and manifest['phase'] == 'plan'
            and seat != manifest['mechanical_owner']):
        primary = None
        if assignment['patch_bytes']:
            if patch_mode == 'chunks':
                primary = str(Path(manifest['session']) /
                              manifest['patch_sets'][assignment['patch_set']]['chunks'][0]['artifact'])
            else:
                primary = assignment['patch']
        if primary is None:
            patch_name = Path(assignment['patch']).name
            candidates = [name for name in assignment['required_artifacts']
                          if name != patch_name]
            first_evidence = (candidates[0] if candidates
                              else manifest['plan']['common_artifacts'][0])
            primary = str(Path(manifest['session']) / first_evidence)
        read_limit = patch_line_limit(assignment['adapter'])
        if assignment['adapter'] in ('codex', 'agy'):
            if assignment['patch_bytes'] and patch_mode != 'chunks':
                primary_action = ("run sed -n '1," + str(min(read_limit, assignment['patch_lines']))
                                  + "p' " + shlex.quote(primary))
            else:
                primary_action = 'run ' + shlex.join(['cat', '--', primary])
        else:
            tool = read_tool_name(assignment['adapter'])
            if assignment['patch_bytes'] and patch_mode != 'chunks':
                primary_action = (
                    'use ' + tool + ' with offset 1 and limit ' + str(read_limit)
                    + ' on ' + primary)
            else:
                primary_action = 'use ' + tool + ' to read ' + primary + ' in full'
        print('Plan specialist first-call contract: ' + primary_action
              + ' as exactly one native primary-artifact read. Do not run a directory command, '
              + 'search, or compound shell command before or with this read.')
    if manifest['phase'] == 'plan':
        plan = manifest['plan']
        print('Immutable plan snapshot SHA-256: ' + plan['sha256'])
        if 'reuse' in plan:
            print('Prior audited cluster proof: ' + ', '.join(plan['reuse']['clusters']) + '.')
            print('Review the revised clusters and check their interaction with the full inline plan. '
                  'Report any shared rule or dependency that requires reopening a carried cluster.')
        cluster_ids = set(assignment.get('plan_clusters', [
            cluster['id'] for cluster in plan['clusters']]))
        for cluster in (cluster for cluster in plan['clusters']
                        if cluster['id'] in cluster_ids):
            proof = cluster.get('search_proof')
            if proof is None:
                command = (plan_search_shell_command(cluster['search_contract'])
                           + ' | head -' + str(PLAN_SEARCH_OVERFLOW_RESULTS))
                print('Required cluster sibling search: ' + cluster['id'] + ' run ' + command
                      + ' from repository root; at most 80 result lines are accepted, and an '
                      + '81st line invalidates proof.')
            else:
                body = (Path(manifest['session']) / proof['artifact']).read_text()
                print('Prepared cluster sibling search: ' + cluster['id'] + ' '
                      + proof['artifact'] + ' SHA-256 ' + proof['sha256'])
                print('Prepared cluster search output: ' + cluster['id'] + ' '
                      + json.dumps(body, ensure_ascii=True, separators=(',', ':')))
            for row in cluster['paths']:
                location = row['path']
                if row['line_start'] is not None:
                    location += ':' + str(row['line_start'])
                    if row['line_end'] != row['line_start']:
                        location += '-' + str(row['line_end'])
                print('Required cluster source: ' + cluster['id'] + ' ' + location
                      + ' resolution ' + row['resolution'] + ' field ' + row['field'])
        for row in plan_mandatory_source_windows(manifest, context):
            print('Mandatory cluster source window: ' + row['path'] + ':'
                  + str(row['line_start']) + '-' + str(row['line_end']))
    print('Assigned patch read mode: ' + patch_mode)
    first_action = None
    if patch_mode == 'chunks':
        patch_set = manifest['patch_sets'][assignment['patch_set']]
        batch_limit = read_batch_limit(assignment['adapter'])
        print('Patch chunk batch limit: ' + str(batch_limit))
        print('Canonical assigned patch: ' + assignment['patch'] + ' SHA-256 '
              + assignment['patch_sha256'] + ' bytes ' + str(assignment['patch_bytes']))
        total = len(patch_set['chunks'])
        for chunk in patch_set['chunks']:
            print('Assigned patch chunk ' + str(chunk['index']) + '/' + str(total) + ': '
                  + str(Path(manifest['session']) / chunk['artifact']) + ' bytes '
                  + str(chunk['byte_start']) + '-' + str(chunk['byte_end']) + ' SHA-256 '
                  + chunk['sha256'])
        first = str(Path(manifest['session']) / patch_set['chunks'][0]['artifact'])
        if assignment['adapter'] == 'codex':
            first_action = ('run ' + shlex.join(['cat', '--', first])
                            + '. Continue in exact order, with up to two separate cat commands '
                            + 'in one completed explicit model turn. Each command reads one chunk.')
        elif assignment['adapter'] == 'agy':
            first_action = ('run ' + shlex.join(['cat', '--', first])
                            + '. Continue in exact order, reading one chunk per call.')
        else:
            tool = read_tool_name(assignment['adapter'])
            first_action = ('use ' + tool + ' to read ' + str(batch_limit)
                            + ' consecutive listed chunk' + ('' if batch_limit == 1 else 's')
                            + ' in full; continue in exact order.')
    else:
        patch_read_lines = patch_line_limit(assignment['adapter'])
        print('Read the entire assigned patch in bounded windows of at most '
              + str(patch_read_lines) + ' lines, ending at line '
              + str(assignment['patch_lines']) + ': '
              + assignment['patch'])
        if assignment['patch_lines'] == 0:
            print('Assigned patch is empty; no assigned-patch read is required.')
        elif assignment['adapter'] in ('codex', 'agy'):
            end = min(patch_read_lines, assignment['patch_lines'])
            first_action = ("run sed -n '1," + str(end) + "p' "
                            + shlex.quote(assignment['patch'])
                            + '; continue with consecutive windows of at most '
                            + str(patch_read_lines) + ' lines through line '
                            + str(assignment['patch_lines']) + ', then stop.')
        else:
            tool = read_tool_name(assignment['adapter'])
            first_action = ('use ' + tool + ' with offset 1 and limit 240 on '
                            + assignment['patch'] + '; continue with consecutive windows.')
    if first_action is not None:
        print('First assigned-patch action: ' + first_action
              + ' Do not read the evidence index, source context, or original source until '
              + 'the assigned patch is complete.')
    if assignment['adapter'] == 'codex':
        print('Codex ordered proof reads: up to 2 consecutive patch chunks, required source '
              + 'segments, or evidence-index reads in a completed explicit model turn. Issue '
              + 'each read through its own native command in exact order.')
        print('A required source segment over 16 KiB because it is one line must be read alone.')
    print('Source context enabled: ' + str(manifest['source_context']['enabled']).lower())
    if manifest['source_context']['enabled']:
        print('Post-patch evidence order: read every listed source-context packet and required '
              + 'source segment in exact order before the evidence index or original source.')
        if context['shards']:
            print('Source context packet batch limit: '
                  + str(manifest['source_context']['packet_batch_limit']))
            first_packet = str(Path(manifest['session']) / context['shards'][0]['artifact'])
            if assignment['adapter'] in ('codex', 'agy'):
                packet_action = 'run ' + shlex.join(['cat', '--', first_packet])
            else:
                tool = read_tool_name(assignment['adapter'])
                packet_action = 'use ' + tool + ' to read ' + first_packet + ' in full'
            print('First source-context action: ' + packet_action
                  + ' as the only source-context packet read in this turn; continue with one '
                  + 'listed packet per turn in exact order.')
        for shard in context['shards']:
            print('Source context packet: ' + str(Path(manifest['session']) / shard['artifact']))
        if manifest['source_context'].get('patch_backed_navigation_reused'):
            print('Patch-backed navigation reused: true')
        for row in context['required_source_ranges']:
            identity = (row['path'] + ':' + str(row['line_start']) + '-'
                        + str(row['line_end']) + ' tree ' + row['blob_tree'] + ' blob ' + row['blob_oid']
                        + ' content SHA-256 '
                        + row['content_sha256'] + ' reasons ' + json.dumps(row['reasons'], ensure_ascii=True))
            if row.get('patch_proof'):
                print('Patch-proven source range: ' + identity + '; assigned patch lines '
                      + str(row['patch_proof']['patch_line_start']) + '-'
                      + str(row['patch_proof']['patch_line_end'])
                      + ' deliver these exact lines, so it has no source segment to read.')
                continue
            print('Required source range: ' + identity)
            total = len(row['segments'])
            for segment in row['segments']:
                path = str(Path(manifest['session']) / segment['artifact'])
                if assignment['adapter'] in ('codex', 'agy'):
                    action = 'run ' + shlex.join(['cat', '--', path])
                else:
                    tool = read_tool_name(assignment['adapter'])
                    action = 'use ' + tool + ' to read ' + path + ' in full'
                print('Required source segment ' + str(segment['index']) + '/' + str(total)
                      + ': ' + action + ' raw bytes ' + str(segment['raw_bytes'])
                      + ' visible bytes ' + str(segment['predicted_visible_bytes'])
                      + ' content SHA-256 ' + segment['content_sha256'])
            print('Required source segment batch limit: '
                  + str(source_segment_batch_limit(assignment['adapter'])))
        if (assignment['adapter'] == 'claude'
                and any(row.get('segments') for row in context['required_source_ranges'])):
            print('Claude source read batching: issue up to four consecutive required source segment reads in one assistant message, in listed order, only when each response is at most 32 KiB and their combined visible output is at most 60 KiB; keep the turn source-only without patch chunks or the evidence index. Read a final singleton or an oversized single-line segment alone.')
        print('Source read required: ' + str(context['source_read_required']).lower())
    else:
        print('Post-patch evidence order: read the evidence index before original source.')
        print('Source read required: ' + str(context['source_read_required']).lower())
    print('Evidence navigation index: '
          + str(Path(manifest['session']) / f"r{manifest['label']}-evidence.md"))
    print(IMPORT_NAVIGATION_GUIDANCE)
    omitted_ranges = context['omitted_source_ranges'] if manifest['source_context']['enabled'] else []
    row = (repository_source_target(context, manifest['snapshot_tree'])
           if manifest['source_context']['enabled'] else None)
    if row is not None and (omitted_ranges or context['source_read_required']):
        target_kind = 'Required' if context['source_read_required'] else 'Optional'
        print(target_kind + ' post-index original-source target: ' + row['path'] + ':'
              + str(row['line_start']) + '-' + str(row['line_end']) + ' tree '
              + row['blob_tree'] + ' blob ' + row['blob_oid'] + ' content SHA-256 '
              + row['content_sha256'] + ' reasons '
              + json.dumps(row['reasons'], ensure_ascii=True))
        print('Additional omitted source identities retained in manifest: '
              + str(len(omitted_ranges) - int(row in omitted_ranges))
              + '. Read them only for a concrete question that could prove or refute a finding.')
    elif manifest['source_context']['enabled'] and row is None:
        print('No eligible current snapshot source target: assigned semantic source ranges '
              + 'are historical-only or absent from the frozen snapshot; '
              + 'every listed historical packet and source segment remains required.')
    elif not manifest['source_context']['enabled'] and context['source_read_required']:
        if snapshot_entries is None:
            snapshot_entries = source_snapshot_entries(manifest, [seat])
        component_ids = set(context['components'])
        boundary_paths = sorted({
            path for component in manifest['components']
            if component['id'] in component_ids for path in component['boundary']
            if path in snapshot_entries and snapshot_entries[path][0] in ('100644', '100755')
        })
        if not boundary_paths:
            raise ValueError('required source read has no readable current-snapshot component boundary: ' + seat)
        print('Required post-index original-source boundary: ' + boundary_paths[0])
        print('Read one bounded window from this assigned boundary after the evidence index; '
              + 'read additional paths only for a concrete unresolved question.')
    print('Mechanical owner: ' + str(manifest['mechanical_owner']))
    if context['shards']:
        print('Prepared source-context packet lines are exact source bytes from the frozen repository '
              + 'tree; they already verify every plan site they cover and may support finding citations; '
              + 'do not reopen a covered range unless a concrete unresolved question requires context '
              + 'outside it. Required source reads for uncovered sites remain mandatory.')
    else:
        print('Required original-source reads and finding citations remain mandatory; complete each '
              + 'listed bounded read before expanding beyond it for a concrete unresolved question.')


def verify(args):
    manifest, mh = validated_manifest(args.manifest)
    print(str(Path(manifest['session']) / f"r{manifest['label']}-evidence.manifest.json") + ' ' + mh)


def list_launch_seats(args):
    """Print `<launch seat><TAB><roster seat>` for every seat to launch, a split owner's shares in
    place of the owner. Panel TSV rows, state and wait loops take their seats from here."""
    manifest, _ = validated_manifest(
        args.manifest, fresh=False, offline=True, replay_plan_searches=False)
    session = Path(manifest['session'])
    roster = with_manifest_workhorse(session, read_json(session / 'roster.json'), manifest)
    for launch, base in launch_seats(manifest, roster):
        print(launch + '\t' + base)


def same_source(args):
    def load(path):
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or value.get('schema_version') not in (2, 3, 4)
                or not isinstance(value.get('scope'), str)
                or not isinstance(value.get('paths'), list)
                or any(not isinstance(item, str) for item in value['paths'])
                or not isinstance(value.get('source'), dict)
                or not isinstance(value.get('snapshot_unsafe'), list)
                or any(not isinstance(item, str) for item in value['snapshot_unsafe'])
                or any(not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value.get(field, ''))
                       for field in ('snapshot_tree', 'base_tree'))):
            raise ValueError('invalid source identity manifest')
        return value

    parent = load(args.parent)
    candidate = load(args.candidate)
    fields = ('snapshot_tree', 'base_tree', 'scope', 'paths', 'source', 'snapshot_unsafe')
    changed = [field for field in fields if parent.get(field) != candidate.get(field)]
    if changed:
        raise ValueError('source identity changed: ' + ', '.join(changed))
    print(parent['snapshot_tree'])


def parse_replacements(values):
    replacements = {}
    for value in values or []:
        seat, separator, label = value.partition('=')
        if (not separator or not SAFE_NAME.fullmatch(seat)
                or not SAFE_NAME.fullmatch(label)):
            raise ValueError('invalid replacement assignment')
        if seat in replacements:
            raise ValueError('duplicate replacement seat: ' + seat)
        replacements[seat] = label
    return replacements


def replacement_chain_to_root(session, root_manifest, root_hash, root_seat, final_label,
                              fresh=True, seen=None):
    if not is_replacement_label(root_manifest['label'], final_label):
        raise ValueError('replacement label is outside the root assignment namespace')
    current_path = session / f'r{final_label}-evidence.manifest.json'
    current, current_hash = validated_manifest(
        current_path, fresh=fresh, seen=seen, replay_plan_searches=False)
    final_manifest, final_hash = current, current_hash
    chain = []
    visited = set()
    while True:
        if (current['label'] in visited or current['phase'] != 'repair'
                or not is_replacement_label(root_manifest['label'], current['label'])):
            raise ValueError('invalid replacement chain')
        visited.add(current['label'])
        binding = current.get('parent_assignment')
        if not isinstance(binding, dict):
            raise ValueError('replacement chain is missing its parent assignment')
        parent_path = session / binding['manifest']
        parent, parent_hash = validated_manifest(
            parent_path, fresh=fresh, seen=seen, replay_plan_searches=False)
        parent_seat = binding['seat']
        is_root = parent['label'] == root_manifest['label']
        if is_root:
            if parent_hash != root_hash or parent_seat != root_seat:
                raise ValueError('replacement child is bound to another parent assignment')
        elif parent['phase'] != 'repair':
            raise ValueError('replacement chain does not lead to the selected root panel')
        executor = next(iter(current['assignments']))
        if binding.get('same_model_retry'):
            terminal = binding['terminal_failure']
            if same_model_failure_binding(session, parent['label'], parent_seat, executor, terminal) != terminal:
                raise ValueError('same-model retry terminal failure evidence changed')
        elif not attempt_module().terminal_failure(
                session, parent['label'], parent_seat,
                session / f"r{parent['label']}-{parent_seat}.prompt.md", replacement_seat=executor):
            raise ValueError('replacement parent assignment has no recorded terminal failure')
        chain.append((current_path, current, current_hash))
        if is_root:
            return final_manifest, final_hash, next(iter(final_manifest['assignments'])), chain
        current_path, current, current_hash = parent_path, parent, parent_hash


def verify_panel_selection(session, label, replacement_values=None, fresh=True, seen=None,
                           verdicts=None):
    manifest_path = session / f'r{label}-evidence.manifest.json'
    manifest, mh = validated_manifest(
        manifest_path, fresh=fresh, seen=seen, replay_plan_searches=False)
    replacements = parse_replacements(replacement_values)
    if not replacements:
        results = validate_results(session, manifest, mh, verdicts=verdicts)
        final_manifest, final_hash = validated_manifest(
            manifest_path, fresh=fresh, seen=seen, replay_plan_searches=False)
        if final_hash != mh or final_manifest != manifest:
            raise ValueError('panel manifest changed during verification')
        return manifest, mh, results, None, replacements
    validate_panel_coverage(manifest)
    if not set(replacements) <= set(manifest['assignments']):
        raise ValueError('replacement seat is absent from parent panel')
    if len(set(replacements.values())) != len(replacements):
        raise ValueError('replacement child labels must be unique')
    if any(not is_replacement_label(label, child_label)
           for child_label in replacements.values()):
        raise ValueError('replacement labels must be ' + label + 'x or use unique numeric suffixes')
    results = {}
    generations = {}
    children = {}
    used_chain_labels = set()
    for seat in manifest['assignments']:
        child_label = replacements.get(seat)
        if child_label is None:
            hashes, generation = result_generation(session, manifest, mh, seat)
        else:
            try:
                result_generation(session, manifest, mh, seat)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
                    RecursionError, UnicodeError):
                # Validate the requested child binding before checking this root seat's failure.
                pass
            else:
                raise ValueError('replacement parent assignment is already valid: ' + seat)
            child, child_hash, executor, lineage = replacement_chain_to_root(
                session, manifest, mh, seat, child_label, fresh=fresh, seen=seen)
            chain_labels = {item[1]['label'] for item in lineage}
            if len(chain_labels) != len(lineage) or used_chain_labels & chain_labels:
                raise ValueError('replacement child labels must be unique across assignment chains')
            used_chain_labels.update(chain_labels)
            hashes, generation = result_generation(session, child, child_hash,
                                                   executor)
            for _, ancestor, _ in lineage:
                binding = ancestor['parent_assignment']
                parent = read_json(session / binding['manifest'])
                record = attempt_module().semantic_rejection(session, parent['label'], binding['seat'])
                if record is not None:
                    path = attempt_module().semantic_rejection_path(session, parent['label'], binding['seat'])
                    hashes[path.name] = digest(attempt_module().private_bytes(path))
            children[seat] = lineage
        overlap = set(results) & set(hashes)
        if overlap:
            raise ValueError('mixed result generations: ' + ', '.join(sorted(overlap)))
        results.update(hashes)
        generations[seat] = generation
        if verdicts is not None and 'unenforced_audit' in generation:
            verdicts[seat] = generation['unenforced_audit']
    final_manifest, final_hash = validated_manifest(
        manifest_path, fresh=fresh, seen=seen, replay_plan_searches=False)
    if final_hash != mh or final_manifest != manifest:
        raise ValueError('panel manifest changed during verification')
    for seat, lineage in children.items():
        for child_path, child, child_hash in lineage:
            final_child, final_child_hash = validated_manifest(
                child_path, fresh=fresh, seen=seen, replay_plan_searches=False)
            if final_child_hash != child_hash or final_child != child:
                raise ValueError('replacement manifest changed during verification: ' + seat)
    return manifest, mh, results, generations, replacements


def verify_panel_data(session, label):
    manifest, mh, results, _, _ = verify_panel_selection(session, label)
    return manifest, mh, results


def selected_advisories(session, manifest, generations):
    rows = {}
    # An unenforced seat has no enforced read audit to carry advisories: the receipt skipped it, and
    # in production nothing wrote the file at all. Reading it here would have failed the whole
    # receipt for a seat the panel deliberately does not enforce.
    unenforced = set(manifest.get('unenforced_seats', []))
    for seat in manifest['assignments']:
        if seat in unenforced:
            continue
        audit = read_json(session / (generation_stem(manifest, generations, seat) + '.read-audit.json'))
        advisories = audit.get('advisories', [])
        if advisories:
            rows[seat] = advisories
    return rows


def verify_panel(args):
    session = Path(args.session).resolve()
    verdicts = {}
    manifest, mh, results, generations, replacements = verify_panel_selection(
        session, args.label, args.replacement, verdicts=verdicts)
    data = {'manifest': f'r{args.label}-evidence.manifest.json',
            'manifest_sha256': mh, 'phase': manifest['phase'], 'results': results,
            'advisories': selected_advisories(session, manifest, generations)}
    if manifest.get('plan', {}).get('reuse'):
        data['plan_reuse'] = manifest['plan']['reuse']
    if verdicts:
        data['unenforced_audits'] = verdicts
    if generations is not None:
        data.update(replacements=replacements, selected_generations=generations)
    print(json.dumps(data, sort_keys=True, separators=(',', ':')))


def coverage_receipt_data(session, manifest, mh, results, generations, replacements, verdicts):
    data = {'schema_version': 1, 'manifest': f"r{manifest['label']}-evidence.manifest.json", 'manifest_sha256': mh,
            'snapshot_tree': manifest['snapshot_tree'], 'base_tree': manifest['base_tree'],
            'phase': manifest['phase'], 'assignments': manifest['assignments'], 'results': results,
            'advisories': selected_advisories(session, manifest, generations),
            'findings': finding_ownership(session, manifest, generations)}
    if verdicts:
        data['unenforced_audits'] = verdicts
    if generations is not None:
        data.update(schema_version=2, replacements=replacements,
                    selected_generations=generations)
    return data


def rejected_receipt_generations(session, receipt, rejection_names=None):
    attempt = attempt_module()
    rejected = []
    generations = receipt.get('selected_generations')
    label = re.fullmatch(r'r(.+)-evidence\.manifest\.json', receipt.get('manifest', ''))
    if label is None:
        raise ValueError('invalid rejected receipt manifest')
    for seat in receipt['assignments']:
        selected = generations.get(seat) if isinstance(generations, dict) else None
        panel = selected['label'] if selected else label.group(1)
        executor = selected['seat'] if selected else seat
        rejection_name = attempt.semantic_rejection_path(session, panel, executor).name
        if rejection_names is not None and rejection_name not in rejection_names:
            continue
        record = attempt.semantic_rejection(session, panel, executor)
        if record is None:
            continue
        generation = record['generation']
        if selected is not None and generation != selected:
            raise ValueError('semantic rejection does not bind the sealed generation')
        if selected is None and (generation['manifest'] != receipt['manifest']
                                 or generation['manifest_sha256'] != receipt['manifest_sha256']):
            raise ValueError('semantic rejection does not bind the sealed manifest')
        stem = f'r{panel}-{executor}'
        for suffix, key in (('.json', 'result_sha256'), ('.prompt.md', 'prompt_sha256'),
                            ('.exit', 'exit_sha256'), ('.stream.ndjson', 'stream_sha256'),
                            ('.read-audit.json', 'audit_sha256')):
            if generation.get(key) != receipt['results'].get(stem + suffix):
                raise ValueError('semantic rejection does not bind the sealed artifacts')
        rejected.append(attempt.semantic_rejection_path(session, panel, executor).name)
    return rejected


def validate_receipt_lineage(session, name, raw, seen=None):
    receipt = json.loads(raw)
    match = re.fullmatch(r'r([A-Za-z0-9][A-Za-z0-9._-]*)-evidence\.manifest\.json',
                        receipt.get('manifest', ''))
    if match is None or Path(name).name != name:
        raise ValueError('invalid coverage receipt manifest')
    label = match.group(1)
    canonical = f'r{label}-coverage.receipt.json'
    previous = receipt.get('supersedes')
    if previous is None:
        if name != canonical:
            raise ValueError('coverage successor has no predecessor')
        return
    if name != f'r{label}-coverage.receipt-{digest(raw)}.json':
        raise ValueError('invalid content-addressed coverage successor')
    visited = set(seen or ())
    if name in visited:
        raise ValueError('cyclic coverage successor')
    visited.add(name)
    if (not isinstance(previous, dict) or set(previous) != {'receipt', 'sha256', 'rejections'}
            or not isinstance(previous['receipt'], str)
            or Path(previous['receipt']).name != previous['receipt']):
        raise ValueError('invalid coverage predecessor binding')
    old_raw = attempt_module().private_bytes(session / previous['receipt'])
    if digest(old_raw) != previous['sha256']:
        raise ValueError('coverage predecessor hash mismatch')
    old = json.loads(old_raw)
    if any(receipt.get(key) != old.get(key) for key in (
            'manifest', 'manifest_sha256', 'snapshot_tree', 'base_tree', 'phase', 'assignments')):
        raise ValueError('coverage successor changes its root panel identity')
    validate_receipt_lineage(session, previous['receipt'], old_raw, visited)
    bindings = previous['rejections']
    if (not isinstance(bindings, dict) or not bindings
            or any(not isinstance(name, str) or not isinstance(value, str)
                   or not re.fullmatch(r'[0-9a-f]{64}', value) for name, value in bindings.items())):
        raise ValueError('invalid coverage successor rejection bindings')
    rejected = rejected_receipt_generations(session, old, bindings)
    expected = {name: digest(attempt_module().private_bytes(session / name)) for name in rejected}
    if previous['rejections'] != expected:
        raise ValueError('coverage successor rejection provenance changed')


def receipt_path_for_label(session, label):
    paths = [session / f'r{label}-coverage.receipt.json']
    paths.extend(session.glob(f'r{label}-coverage.receipt-*.json'))
    predecessors = set()
    for path in paths:
        raw = attempt_module().private_bytes(path)
        validate_receipt_lineage(session, path.name, raw)
        previous = json.loads(raw).get('supersedes')
        if previous is not None:
            predecessors.add(previous['receipt'])
    leaves = [path for path in paths if path.name not in predecessors]
    if len(leaves) != 1:
        raise ValueError('ambiguous coverage successor history')
    return leaves[0]


def current_coverage_data(session):
    status = {'eligible': False, 'reason': None}
    try:
        head = current_coverage_head(session)
        if head is None:
            raise ValueError('coverage head is absent')
        path = session / head['receipt']
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError('coverage receipt must be a regular session file')
        raw = path.read_bytes()
        if digest(raw) != head['sha256']:
            raise ValueError('coverage receipt hash mismatch')
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get('schema_version')) is not int \
                or data['schema_version'] not in (1, 2):
            raise ValueError('invalid coverage receipt schema')
        name = data.get('manifest')
        match = re.fullmatch(r'r([A-Za-z0-9][A-Za-z0-9._-]*)-evidence\.manifest\.json', name or '')
        if not match:
            raise ValueError('invalid coverage receipt manifest')
        validate_receipt_lineage(session, path.name, raw)
        manifest_path = session / name
        metadata = manifest_path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError('coverage manifest must be a regular session file')
        replacements = data.get('replacements', {})
        if not isinstance(replacements, dict):
            raise ValueError('invalid coverage replacement selection')
        values = [seat + '=' + label for seat, label in sorted(replacements.items())]
        verdicts = {}
        manifest, mh, results, generations, canonical = verify_panel_selection(
            session, match.group(1), values, verdicts=verdicts)
        if manifest['phase'] != 'verification':
            raise ValueError('latest panel is not verification')
        if manifest.get('unenforced_seats') or verdicts:
            raise ValueError('verification reuse requires enforced CLI generations')
        expected = coverage_receipt_data(session, manifest, mh, results, generations, canonical, verdicts)
        if 'supersedes' in data:
            expected['supersedes'] = data['supersedes']
        if encoded(data) != encoded(expected):
            raise ValueError('coverage receipt metadata or results changed')
        selected = generations or {seat: result_generation(session, manifest, mh, seat)[1]
                                   for seat in manifest['assignments']}
        if any(not row['enforced'] for row in selected.values()):
            raise ValueError('verification reuse requires enforced CLI generations')
        repo = Repository(session)
        current, unsafe = repo.snapshot()
        if current != manifest['snapshot_tree'] or unsafe:
            raise ValueError('current material source differs from verification')
        if manifest['source']['mode'] == 'ref':
            evidence = read_json(session / f"r{manifest['label']}-evidence.json")
            _, _, categories, _ = repo.changes(manifest['base_tree'], current)
            rows, packet = instructions(repo, current, instruction_coverage_paths(evidence, categories), True)
            if rows != manifest['instructions'] or packet != (session / f"r{manifest['label']}-instructions.md").read_bytes():
                raise ValueError('current repository instructions differ from verification')
        if current_coverage_head(session) != head or path.read_bytes() != raw:
            raise ValueError('coverage head changed during verification')
        status.update(eligible=True, receipt=path.name, sha256=head['sha256'],
                      phase=manifest['phase'], label=manifest['label'],
                      snapshot_tree=manifest['snapshot_tree'], base_tree=manifest['base_tree'],
                      selected_generations=selected)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError) as error:
        status['reason'] = str(error)
    return status


def current_coverage(args):
    print(json.dumps(current_coverage_data(Path(args.session).resolve()), sort_keys=True))


def reject_result(args):
    session = Path(args.session).resolve()
    with session_input_lock(session):
        manifest, mh = validated_manifest(session / f'r{args.label}-evidence.manifest.json')
        if args.seat not in manifest['assignments']:
            raise ValueError('rejected seat is absent from panel')
        attempt = attempt_module()
        existing = attempt.semantic_rejection(session, args.label, args.seat)
        if existing is None:
            _, generation = result_generation(session, manifest, mh, args.seat)
        else:
            generation = existing['generation']
        if any(generation[key] != value for key, value in (
                ('manifest_sha256', args.manifest_sha256), ('prompt_sha256', args.prompt_sha256),
                ('result_sha256', args.result_sha256))):
            raise ValueError('semantic rejection identity mismatch')
        record = {'schema_version': 1, 'label': args.label, 'seat': args.seat,
                  'generation': generation, 'obligation': args.obligation,
                  'evidence': args.evidence, 'reason': args.reason}
        stem = session / f'r{args.label}-{args.seat}'
        prompt = attempt.private_bytes(Path(str(stem) + '.prompt.md')).decode('utf-8')
        result = json.loads(attempt.private_bytes(Path(str(stem) + '.json')))
        if (any(not value.strip() for value in (args.obligation, args.evidence, args.reason))
                or args.obligation not in prompt or args.evidence not in result['summary']):
            raise ValueError('semantic rejection must quote its prompt obligation and result evidence')
        attempt.publish_semantic_rejection(session, args.label, args.seat, encoded(record))
        attempt.semantic_rejection(session, args.label, args.seat)
        print(attempt.semantic_rejection_path(session, args.label, args.seat))


def receipt(args):
    session = Path(args.session).resolve()
    with session_input_lock(session):
        receipt_locked(args, session)


def receipt_locked(args, session):
    verdicts = {}
    manifest, mh, results, generations, replacements = verify_panel_selection(
        session, args.label, args.replacement, verdicts=verdicts)
    if manifest['phase'] == 'plan':
        raise ValueError('plan panels never advance code coverage')
    data = coverage_receipt_data(session, manifest, mh, results, generations, replacements, verdicts)
    path = session / f'r{args.label}-coverage.receipt.json'; raw = encoded(data)
    head = current_coverage_head(session) if manifest['phase'] != 'numeric' else None
    if path.exists() or path.is_symlink():
        path = receipt_path_for_label(session, args.label)
        previous_raw = attempt_module().private_bytes(path)
        previous = json.loads(previous_raw)
        if previous.get('supersedes') is not None:
            data['supersedes'] = previous['supersedes']
            raw = encoded(data)
        if previous_raw != raw:
            rejected = rejected_receipt_generations(session, previous)
            if not rejected:
                raise ValueError('coverage receipt is immutable')
            data['supersedes'] = {'receipt': path.name, 'sha256': digest(previous_raw),
                                  'rejections': {name: digest(attempt_module().private_bytes(session / name))
                                                 for name in rejected}}
            raw = encoded(data)
            path = session / f'r{args.label}-coverage.receipt-{digest(raw)}.json'
            validate_receipt_lineage(session, path.name, raw)
    created = not path.exists() and not path.is_symlink()
    if not created:
        if attempt_module().private_bytes(path) != raw:
            raise ValueError('coverage receipt is immutable')
    else:
        publish(path, raw)
    predecessor = data.get('supersedes') or manifest['predecessor']
    predecessor_head = ({key: predecessor[key] for key in ('receipt', 'sha256')}
                        if isinstance(predecessor, dict) else None)
    if manifest['phase'] != 'numeric' and (created or head == predecessor_head):
        publish(session / 'coverage-head.json', encoded({'receipt': path.name, 'sha256': digest(raw)}))
    print(path)


def first_receipt_tree(session):
    labels = sorted(int(match.group(1)) for match in (
        re.fullmatch(r'r([0-9]+)-coverage\.receipt\.json', path.name) for path in session.iterdir())
        if match)
    if not labels:
        raise ValueError('no code round receipt to anchor the review base')
    return read_json(session / f'r{labels[0]}-coverage.receipt.json')['snapshot_tree']


def review_origin(args):
    """Count the round's chosen citations that land on lines the review itself changed."""
    session = Path(args.session).resolve()
    receipt = read_json(receipt_path_for_label(session, args.label))
    manifest, mh = validated_manifest(session / receipt['manifest'], fresh=False,
                                      replay_plan_searches=False)
    if receipt.get('manifest_sha256') != mh or receipt.get('snapshot_tree') != manifest['snapshot_tree']:
        raise ValueError('receipt does not match its manifest')
    base = args.base_tree or first_receipt_tree(session)
    repo = Repository(session)
    _, hunks, _, _ = repo.changes(base, receipt['snapshot_tree'])
    after = repo.entries(receipt['snapshot_tree'])
    whole, changed = set(), {}
    for hunk in hunks:
        body = repo.blob(after[hunk['path']]) if hunk['path'] in after else b''
        total = len(split_lf_lines(body))
        if hunk['kind'] == 'opaque' or total == 0:
            whole.add(hunk['path'])
            continue
        # A deletion is anchored where it happened; clamp line 0 and EOF+1 to a surviving line.
        changed.setdefault(hunk['path'], set()).update(
            min(max(line, 1), total) for line in hunk['changed_lines'])
    citations = 0
    for seat in manifest['assignments']:
        stem = generation_stem(manifest, receipt.get('selected_generations'), seat)
        raw = (session / (stem + '.json')).read_bytes()
        if receipt['results'].get(stem + '.json') != digest(raw):
            raise ValueError('result changed after the receipt: ' + stem)
        for finding in json.loads(raw)['findings']:
            lines = changed.get(finding['file'], ())
            if finding['file'] in whole or any(
                    finding['line_start'] <= line <= finding['line_end'] for line in lines):
                citations += 1
    print(json.dumps({'label': args.label, 'review_base_tree': base, 'citations': citations},
                     sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prep = commands.add_parser('prepare')
    prep.add_argument('session'); prep.add_argument('label')
    prep.add_argument('--phase', required=True, choices=('discovery', 'risk', 'verification', 'repair', 'plan', 'numeric'))
    prep.add_argument('--head'); prep.add_argument('--assignment', action='append', default=[])
    prep.add_argument('--full-seat')
    prep.add_argument('--plan'); prep.add_argument('--plan-sha256')
    prep.add_argument('--full-plan-review', action='store_true')
    prep.add_argument('--parent-assignment')
    prep.add_argument('--same-model-retry', action='store_true',
                      help='Prepare one explicitly authorized exact-model retry of a failed original assignment.')
    for name in ('from', 'head', 'live-head', 'tree', 'reason'):
        prep.add_argument('--pr-progress-' + name)
    prep.add_argument('--pr-progress-path', action='append', default=[])
    inspect = commands.add_parser('pr-progress-inspect')
    inspect.add_argument('session'); inspect.add_argument('--from', dest='prior', required=True)
    inspect.add_argument('--live-head', required=True)
    prep.add_argument('--numeric-round', type=int); prep.add_argument('--numeric-min-rounds', type=int)
    prep.add_argument('--numeric-panel')
    reject = commands.add_parser('reject-result')
    reject.add_argument('session'); reject.add_argument('label'); reject.add_argument('seat')
    for name in ('manifest-sha256', 'prompt-sha256', 'result-sha256', 'obligation', 'evidence', 'reason'):
        reject.add_argument('--' + name, required=True)
    rend = commands.add_parser('render'); rend.add_argument('manifest'); rend.add_argument('seat')
    rend.add_argument('--offline', action='store_true')
    rend.add_argument('--plan-source')
    rend_panel = commands.add_parser('render-panel')
    rend_panel.add_argument('manifest'); rend_panel.add_argument('seats', nargs='+')
    rend_panel.add_argument('--output-dir', required=True)
    rend_panel.add_argument('--plan-source'); rend_panel.add_argument('--phase')
    check = commands.add_parser('verify'); check.add_argument('manifest')
    launch = commands.add_parser('seats'); launch.add_argument('manifest')
    source = commands.add_parser('same-source')
    source.add_argument('parent'); source.add_argument('candidate')
    panel = commands.add_parser('verify-panel'); panel.add_argument('session'); panel.add_argument('label')
    panel.add_argument('--replacement', action='append', default=[])
    rec = commands.add_parser('receipt'); rec.add_argument('session'); rec.add_argument('label')
    rec.add_argument('--replacement', action='append', default=[])
    current = commands.add_parser('current-coverage'); current.add_argument('session')
    origin = commands.add_parser('review-origin')
    origin.add_argument('session'); origin.add_argument('label'); origin.add_argument('--base-tree')
    args = parser.parse_args()
    try:
        if hasattr(args, 'label') and not SAFE_NAME.fullmatch(args.label):
            raise ValueError('invalid label')
        with plan_search_signal_handlers():
            {'prepare': prepare, 'pr-progress-inspect': inspect_pr_progress, 'render': render, 'render-panel': render_panel,
             'verify': verify, 'seats': list_launch_seats, 'same-source': same_source,
             'verify-panel': verify_panel, 'receipt': receipt, 'current-coverage': current_coverage,
             'reject-result': reject_result,
             'review-origin': review_origin}[args.command](args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError) as error:
        if getattr(args, 'command', None) == 'prepare':
            write_prepare_diagnostic(args, error)
        print('evidence: ' + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
