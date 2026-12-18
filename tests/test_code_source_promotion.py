"""Full code scopes retain exact consumer and edited-assertion source proofs."""
import argparse
from collections import Counter
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_deleted_source_proof import SCRIPTS, SourceFixture, load_evidence


class PromotionFixture(SourceFixture):
    def __init__(self, directory):
        directory = Path(directory).resolve()
        self.root = directory / 'repo'
        self.session = directory / 'session'
        self.root.mkdir()
        self.session.mkdir()
        self.env = dict(os.environ, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='1')
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'core.hooksPath', str(directory / 'no-hooks'))
        self.write('unchanged.txt', 'preserve full branch context\n')
        self.label = '1'
        self.phase = 'discovery'
        self.seat = 'sol'

    def write(self, path, content):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content)

    def freeze(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        (self.session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(self.base)}\n'
            f'REV_ROOT={shlex.quote(str(self.root))}\nREV_SCOPE=branch\n')
        for name in ('files.txt', 'untracked.txt'):
            (self.session / name).write_text('')
        (self.session / 'roster.json').write_text(json.dumps({'seats': [
            {'seat': seat, 'adapter': 'codex'}
            for seat in ('sol', 'second', 'third', 'fourth')
        ]}))

    def prepare(self):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(self.session), self.label, '--phase', self.phase, '--full-seat', self.seat],
            env=self.env, text=True, capture_output=True, timeout=60)

    def load(self):
        self.manifest_path = self.session / 'r1-evidence.manifest.json'
        self.manifest = load_evidence().expand_manifest(
            json.loads(self.manifest_path.read_text()))
        self.context = self.manifest['source_context']['seats'][self.seat]
        self.prompt = self.session / 'r1-sol.prompt.md'
        assignment = self.manifest['assignments'][self.seat]
        subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(self.session), self.label,
             self.seat, assignment['bundle'], 'complete code source proof',
             '--evidence', str(self.manifest_path)],
            env=self.env, text=True, capture_output=True, check=True, timeout=60)


class CodeSourcePromotionTests(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory(prefix='code-source-promotion-')
        self.addCleanup(temporary.cleanup)
        return PromotionFixture(Path(temporary.name))

    def callers(self):
        fixture = self.fixture()
        declarations = []
        for index in range(15):
            declarations.append(f'def fn{index:02d}():\n    return "{"x" * 10000}"\n')
            fixture.write(f'src/use{index:02d}.py',
                          f'from src.lib import fn{index:02d}\n'
                          f'def use{index:02d}():\n    return fn{index:02d}("{"y" * 8000}")\n')
        fixture.write('src/lib.py', '\n'.join(declarations))
        fixture.freeze()
        fixture.write('src/lib.py', '\n'.join(declarations).replace('return "x', 'return "z'))
        return fixture

    def assert_full_proof(self, fixture, required_ranges):
        status_before = fixture.git('status', '--porcelain')
        process = fixture.prepare()
        self.assertEqual(process.returncode, 0, process.stderr)
        fixture.load()
        evidence = load_evidence()
        repository = evidence.Repository(fixture.session.resolve())
        snapshot, unsafe = repository.snapshot()
        self.assertEqual(unsafe, [])
        self.assertEqual(fixture.manifest['snapshot_tree'], snapshot)
        self.assertEqual(fixture.manifest['scope'], '.')
        self.assertEqual(fixture.git('status', '--porcelain'), status_before)
        self.assertIn('unchanged.txt', repository.entries(snapshot))
        expected_changes = ({'src/lib.py'} if (fixture.root / 'src/lib.py').exists()
                            else set(required_ranges))
        self.assertEqual(set(fixture.manifest['paths']), expected_changes)
        self.assertTrue(fixture.context['required_source_ranges'],
                        'the fixture must exercise mandatory segment promotion')
        delivered = [row for shard in fixture.context['shards'] for row in shard['ranges']]
        delivered += fixture.context['required_source_ranges']
        for path, (start, end) in required_ranges.items():
            self.assertTrue(evidence.source_target_covered(
                {'path': path, 'line_start': start, 'line_end': end}, delivered), path)
        for required in fixture.context['required_source_ranges']:
            self.assertEqual(required['blob_tree'], snapshot)
            raw = fixture.current_bytes(required).encode()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), required['content_sha256'])
            segments = b''.join((fixture.session / segment['artifact']).read_bytes()
                                for segment in required['segments'])
            if 'patch_proof' in required:
                patch = Path(fixture.manifest['assignments'][fixture.seat]['patch']).read_bytes()
                lines = evidence.split_lf_lines((fixture.root / required['path']).read_bytes())
                self.assertEqual((segments, evidence.patch_proof_span(
                    evidence.patch_new_side_index(patch), required, lines)),
                    (b'', (required['patch_proof']['patch_line_start'],
                           required['patch_proof']['patch_line_end'])))
                continue
            self.assertEqual(segments, raw)
        for capacity in fixture.manifest['task_capacity']['seats'].values():
            self.assertLessEqual(capacity['mandatory_repository_reads'], 12)
        facts = json.loads((fixture.session / 'r1-evidence.json').read_text())
        for seat, assignment in fixture.manifest['assignments'].items():
            packet = fixture.manifest['source_context']['seats'][seat]
            obligations, _ = evidence.code_proof_obligations(
                assignment, fixture.manifest['components'], facts, packet)
            self.assertEqual(obligations, [], 'every residual code proof must be delivered: ' + seat)
        evidence.validated_manifest(fixture.manifest_path)
        return evidence, repository

    def test_many_real_consumers_are_promoted_with_complete_branch_scope(self):
        fixture = self.callers()
        evidence, repository = self.assert_full_proof(
            fixture, {f'src/use{index:02d}.py': (1, 3) for index in range(15)})
        target = evidence.repository_source_target(fixture.context, fixture.manifest['snapshot_tree'])
        source = (target, None, fixture.current_bytes(target)) if target is not None else None
        status, audit = fixture.audit(source=source)
        self.assertEqual(status, 0, audit['violations'])
        fixture.receipt_gate(audit)
        omitted = fixture.context['required_source_ranges'][0]['segments'][0]['artifact']
        status, audit = fixture.audit(source=source, omitted_artifacts=(omitted,))
        self.assertNotEqual(status, 0)
        self.assertIn('missing-required-source-segment',
                      {row['code'] for row in audit['violations']})
        forged = copy.deepcopy(fixture.manifest)
        forged['source_context']['seats'][fixture.seat]['required_source_ranges'].pop()
        with self.assertRaises(ValueError):
            evidence.validate_source_context_snapshot(repository, fixture.session, forged)

    def test_edited_assertions_are_promoted_beyond_packet_and_manual_read_capacity(self):
        fixture = self.fixture()
        paths = [f'tests/test_{index:02d}.py' for index in range(26)]
        for index, path in enumerate(paths):
            fixture.write(path, f'def test_{index:02d}():\n    assert "old{"x" * 8000}"\n')
        fixture.freeze()
        for path in paths:
            fixture.write(path, (fixture.root / path).read_text().replace('assert "old', 'assert "new'))
        self.assert_full_proof(fixture, {path: (2, 2) for path in paths})

    def test_oversized_import_component_keeps_full_patch_coverage(self):
        fixture = self.fixture()
        paths = [f'src/module{index:02d}.py' for index in range(12)]
        for index, path in enumerate(paths):
            successor = index + 1 if index != len(paths) - 1 else index - 1
            fixture.write(path, f'from src.module{successor:02d} import read{successor:02d}\n'
                          f'def read{index:02d}():\n    return read{successor:02d}()\n')
        fixture.freeze()
        for path in paths:
            source = (fixture.root / path).read_text()
            body = ''.join(f'    value_{line:03d} = "{line:03d}-' + 'x' * 128 + '"\n'
                           for line in range(280))
            fixture.write(path, source.replace('    return', body + '    return'))
        model = 'gpt-6.2-sol'
        (fixture.session / 'roster.json').write_text(json.dumps({'seats': [
            {'seat': seat, 'adapter': 'codex', 'model': model, 'effort': 'xhigh'}
            for seat in ('sol', 'second', 'third', 'fourth')
        ] + [{'seat': 'unused', 'adapter': 'claude', 'model': 'sonnet',
              'effort': 'xhigh', 'extra': True}]}))
        catalog = fixture.session.parent / 'models.json'
        catalog.write_text(json.dumps({'models': [{
            'slug': model, 'visibility': 'list', 'context_window': 450_000,
            'effective_context_window_percent': 100,
        }]}))
        fixture.env['REVIEW_COUNCIL_CODEX_MODELS_CACHE'] = str(catalog)

        process = fixture.prepare()
        self.assertEqual(process.returncode, 0, process.stderr)
        evidence = load_evidence()
        manifest, _ = evidence.validated_manifest(Path(process.stdout.strip()))
        self.assertEqual(manifest['paths'], paths)
        coverage = {'integration': Counter(), 'specialist': Counter()}
        for seat, assignment in manifest['assignments'].items():
            packet = manifest['source_context']['seats'][seat]
            assigned = evidence.split_patch(Path(assignment['patch']).read_bytes(), paths)
            coverage[packet['role']].update(assigned.keys())
            capacity = manifest['task_capacity']['seats'][seat]
            self.assertLessEqual(capacity['projected_context_tokens'], capacity['context_budget_tokens'], seat)
        self.assertEqual(coverage['integration'], Counter(paths))
        self.assertEqual(sorted(coverage['specialist']), paths)

    def test_verification_admits_hex_heavy_source_packets(self):
        fixture = self.fixture()
        fixture.phase = 'verification'
        model = 'gpt-6.2-sol'
        logical = ('sol', 'second', 'third', 'fourth')
        paths = [f'src/node_{index:02d}.py' for index in range(8)]
        for index, path in enumerate(paths):
            imports = f'from src.node_{index - 1:02d} import read_{index - 1:02d}\n\n' if index else ''
            hex_lines = ''.join(f'    value_{line:03d} = "{line:032x}{"abcdef" * 8}"\n'
                                for line in range(120))
            tail = f'read_{index - 1:02d}()' if index else 'value_000'
            fixture.write(path, f'{imports}def read_{index:02d}():\n{hex_lines}    return {tail}\n')
        fixture.freeze()
        for index, path in enumerate(paths):
            original = (fixture.root / path).read_text()
            expansion = ''.join(f'    extra_{line:03d} = "{index:02d}-{line:03d}-{"x" * 80}"\n'
                                for line in range(165))
            fixture.write(path, f'{original.rstrip()} + "new"\n\n'
                          f'def feature_{index:02d}():\n{expansion}    return extra_000\n')
        roster = {'seats': [{'seat': seat, 'adapter': 'codex', 'model': model, 'effort': 'xhigh'}
                            for seat in logical]}
        (fixture.session / 'roster.json').write_text(json.dumps(roster))
        catalog = fixture.session.parent / 'models.json'
        fixture.env.update(REVIEW_COUNCIL_HOST='codex', REVIEW_COUNCIL_CODEX_MODELS_CACHE=str(catalog))

        def set_budget(limit):
            catalog.write_text(json.dumps({'models': [{
                'slug': model, 'visibility': 'list', 'context_window': -(-limit * 100 // 55),
                'effective_context_window_percent': 100,
            }]}))

        def command(*args):
            process = subprocess.run([str(arg) for arg in args], env=fixture.env,
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(process.returncode, 0, process.stderr)
            return process.stdout.strip()

        evidence = load_evidence()
        helper = SCRIPTS / 'lib' / 'codex-proof-stages.py'
        assignments = [f'{seat}={bundle}' for seat, bundle in zip(logical, evidence.BUNDLES, strict=True)]

        def admission(label, manifest):
            panel = fixture.session / f'r{label}-panel.tsv'
            seats = evidence.launch_seats(manifest, roster)
            panel.write_text(''.join(f'{seat}\t{manifest["assignments"][seat]["bundle"]}\tVerify source proof\n'
                                     for seat, _ in seats))
            mpath = fixture.session / f'r{label}-evidence.manifest.json'
            prompts = command(SCRIPTS / 'rev-prompt.sh', fixture.session, label, '--panel', panel,
                              '--phase', fixture.phase, '--evidence', mpath).splitlines()
            rows = {}
            for prompt, (seat, _) in zip(prompts, seats, strict=True):
                stages = fixture.session.parent / f'{label}-{seat}-stages'
                command(sys.executable, helper, '--prompt', prompt, '--seat', seat, '--model', model,
                        '--stage-dir', stages)
                rows[seat] = command(sys.executable, helper, '--capacity', stages, '--prompt', prompt,
                                     '--model', model).split('\t')
            return rows

        set_budget(10_000_000)
        options = argparse.Namespace(session=str(fixture.session), label='pilot', phase=fixture.phase,
                                     assignment=assignments, head=None, full_seat=logical[-1])
        with patch.dict(os.environ, fixture.env):
            evidence._prepare_locked(options, fixture.session, compact=True, reuse_patch_navigation=True)
        pilot_path = fixture.session / 'rpilot-evidence.manifest.json'
        pilot = evidence.expand_manifest(json.loads(pilot_path.read_bytes()))
        previous = admission('pilot', pilot)
        planned = max(row['projected_context_tokens'] for row in pilot['task_capacity']['seats'].values())
        strongest, tokens = max(((seat, int(row[1])) for seat, row in previous.items()),
                                key=lambda entry: entry[1])
        self.assertGreater(tokens, planned, f'fixture needs an exact packet overshoot: {strongest}')
        self.assertGreater(len(evidence.seat_assigned_files(
            pilot['assignments'][strongest], pilot['components'])), 1)

        set_budget(planned)
        args = [arg for value in assignments for arg in ('--assignment', value)]
        selected = command(sys.executable, SCRIPTS / 'rev-evidence.py', 'prepare', fixture.session,
                           fixture.label, '--phase', fixture.phase, '--full-seat', logical[-1], *args)
        manifest, _ = evidence.validated_manifest(Path(selected))
        self.assertTrue(manifest['source_context']['patch_backed_navigation_reused'])
        self.assertEqual(manifest['paths'], paths)
        self.assertEqual({owner for _, owner in evidence.launch_seats(manifest, roster)}, set(logical))
        for seat, verdict in admission(fixture.label, manifest).items():
            self.assertIn(verdict[0], ('fits', 'raise'),
                          f'prepared assignment exceeds exact Codex launch capacity: {seat}: {verdict}')

    def test_verification_admits_single_file_with_duplicate_navigation_metadata(self):
        fixture = self.fixture()
        fixture.phase = 'verification'
        logical = ('sol', 'second', 'third', 'fourth')
        model = 'gpt-6.2-sol'
        target = 'src/rule.py'
        fixture.write(target, 'def selected_rule(value):\n    return value + 1\n')
        for index in range(80):
            fixture.write(f'src/consumer_{index:02d}.py',
                          'from src.rule import selected_rule\n\n'
                          f'def consume_{index:02d}():\n    return selected_rule({index})\n')
        fixture.freeze()
        fixture.write(target, 'def selected_rule(value):\n    return value + 2\n')
        roster = {'seats': [{'seat': seat, 'adapter': 'codex', 'model': model, 'effort': 'xhigh'}
                            for seat in logical]}
        (fixture.session / 'roster.json').write_text(json.dumps(roster))
        catalog = fixture.session.parent / 'models.json'
        fixture.env.update(REVIEW_COUNCIL_HOST='codex', REVIEW_COUNCIL_CODEX_MODELS_CACHE=str(catalog))
        evidence = load_evidence()

        def set_budget(limit):
            catalog.write_text(json.dumps({'models': [{
                'slug': model, 'visibility': 'list', 'context_window': -(-limit * 100 // 55),
                'effective_context_window_percent': 100,
            }]}))

        assignments = [f'{seat}={bundle}' for seat, bundle in zip(logical, evidence.BUNDLES, strict=True)]
        options = argparse.Namespace(session=str(fixture.session), label='pilot', phase=fixture.phase,
                                     assignment=assignments, head=None, full_seat=logical[-1])
        set_budget(10_000_000)
        with patch.dict(os.environ, fixture.env):
            evidence._prepare_locked(options, fixture.session, compact=True, reuse_patch_navigation=True)
        pilot = evidence.expand_manifest(json.loads(
            (fixture.session / 'rpilot-evidence.manifest.json').read_bytes()))
        rate = evidence.context_budget.PACKET_BYTES_PER_TOKEN
        old_projections, compact_projections = [], []
        for seat, packet in pilot['source_context']['seats'].items():
            projected = pilot['task_capacity']['seats'][seat]['projected_context_tokens']
            hash_charge = 0
            savings = 0
            for shard in packet['shards']:
                raw = (fixture.session / shard['artifact']).read_bytes()
                old_cost = evidence.context_budget.context_tokens(raw, rate)
                hash_charge += old_cost - shard['bytes'] / rate
                if shard.get('compact'):
                    continue
                payload = json.loads(raw)
                self.assertTrue(all(row['blob_tree'] == pilot['snapshot_tree'] for row in shard['ranges']))
                compact = evidence.encoded(evidence.source_payload(
                    payload['snapshot_tree'], payload['base_tree'], seat, payload['shard_index'],
                    payload['shard_count'], payload['entries'], compact=True))
                savings += old_cost - evidence.context_budget.context_tokens(compact, rate)
            old_projections.append(projected + math.ceil(hash_charge))
            compact_projections.append(projected + math.ceil(hash_charge - savings))
        original = max(old_projections)
        compact = max(compact_projections)
        self.assertGreater(original - compact, 1000, 'fixture needs measurable navigation duplication')
        set_budget((original * 3 + compact) // 4)
        seat_args = [arg for value in assignments for arg in ('--assignment', value)]
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare', str(fixture.session), fixture.label,
             '--phase', fixture.phase, '--full-seat', logical[-1], *seat_args],
            env=fixture.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, 'lossless navigation should admit the exact singleton: ' + result.stderr)
        with patch.dict(os.environ, fixture.env):
            qualified, _ = evidence.validated_manifest(Path(result.stdout.strip()))
        self.assertEqual(qualified['paths'], [target])
        self.assertEqual(qualified['snapshot_tree'], pilot['snapshot_tree'])
        self.assertEqual(qualified['assignments'], {
            seat: {**row, 'patch': row['patch'].replace('rpilot-', 'r1-')}
            for seat, row in pilot['assignments'].items()})
        for seat, packet in qualified['source_context']['seats'].items():
            before = pilot['source_context']['seats'][seat]
            for field in ('required_source_ranges', 'omitted_source_ranges', 'mandatory_source_windows'):
                self.assertEqual(packet[field], before[field])
            self.assertEqual([shard['ranges'] for shard in packet['shards']],
                             [shard['ranges'] for shard in before['shards']])
            self.assertTrue(any(shard.get('compact') for shard in packet['shards']))

    def test_scattered_code_proofs_fit_without_dropping_required_ranges(self):
        fixture = self.fixture()
        paths = [f'tests/test_{index:02d}.py' for index in range(20)]
        for index, path in enumerate(paths):
            middle = ''.join(f'# unrelated {line:03d} ' + 'x' * 140 + '\n' for line in range(100))
            fixture.write(path, f'assert "old-first-{index}"\n' + middle + f'assert "old-last-{index}"\n')
        fixture.freeze()
        for path in paths:
            source = (fixture.root / path).read_text()
            fixture.write(path, source.replace('"old-', '"new-'))
        model = 'gpt-6.2-sol'
        (fixture.session / 'roster.json').write_text(json.dumps({'seats': [
            {'seat': seat, 'adapter': 'codex', 'model': model, 'effort': 'xhigh'}
            for seat in ('sol', 'second', 'third', 'fourth')
        ]}))
        catalog = fixture.session.parent / 'models.json'
        catalog.write_text(json.dumps({'models': [{
            'slug': model, 'visibility': 'list', 'context_window': 180_000,
            'effective_context_window_percent': 100,
        }]}))
        fixture.env['REVIEW_COUNCIL_CODEX_MODELS_CACHE'] = str(catalog)

        process = fixture.prepare()
        self.assertEqual(process.returncode, 0, process.stderr)
        evidence = load_evidence()
        manifest, _ = evidence.validated_manifest(Path(process.stdout.strip()))
        self.assertTrue(manifest['source_context']['compact_proofs'])
        self.assertEqual(manifest['paths'], paths)
        facts = json.loads((fixture.session / 'r1-evidence.json').read_text())
        for seat, assignment in manifest['assignments'].items():
            capacity = manifest['task_capacity']['seats'][seat]
            self.assertLessEqual(capacity['projected_context_tokens'], capacity['context_budget_tokens'], seat)
            packet = manifest['source_context']['seats'][seat]
            residual, _ = evidence.code_proof_obligations(assignment, manifest['components'], facts, packet)
            self.assertEqual(residual, [], seat)

    def test_verification_retries_exact_proofs_after_the_repository_read_limit(self):
        fixture = self.fixture()
        fixture.write('src/check.py', 'def ready():\n    return False\n')
        fixture.freeze()
        fixture.write('src/check.py', 'def ready():\n    return True\n')
        evidence = load_evidence()
        compile_capacity = evidence.compile_task_capacity

        def capacity(assignments, patches, context, *args, **kwargs):
            budgets = compile_capacity(assignments, patches, context, *args, **kwargs)
            if len(assignments) == 4 and not context.get('compact_proofs'):
                row = budgets['seats']['sol']
                row['mandatory_repository_reads'] = row['mandatory_repository_read_limit'] + 1
            return budgets

        options = argparse.Namespace(
            session=str(fixture.session), label='1', phase='verification', head=None, base=None,
            assignment=['sol=correctness-boundaries', 'second=security-state-api',
                        'third=concurrency-resources-performance',
                        'fourth=tests-observability-maintenance-regression'],
            full_seat='fourth', plan=None, plan_sha256=None,
        )
        with patch.dict(os.environ, fixture.env):
            with patch.object(evidence, 'compile_task_capacity', side_effect=capacity):
                evidence.prepare(options)
        manifest, _ = evidence.validated_manifest(fixture.session / 'r1-evidence.manifest.json')
        self.assertTrue(manifest['source_context']['compact_proofs'])
        self.assertEqual(manifest['paths'], ['src/check.py'])

    def test_patch_backed_navigation_keeps_equal_coordinate_historical_bytes(self):
        fixture = self.fixture()
        path = 'src/policy.py'
        old = 'def policy():\n    return "old"\n'
        new = 'def policy():\n    return "new"\n'
        fixture.write(path, old)
        fixture.freeze()
        fixture.write(path, new)
        evidence = load_evidence()
        repository = evidence.Repository(fixture.session)
        base = repository.tree(fixture.base)
        snapshot, unsafe = repository.snapshot()
        self.assertEqual(unsafe, [])
        patches, hunks, _, _ = repository.changes(base, snapshot)
        patch = dict(patches)[path]
        facts = {
            'hunks': hunks,
            'symbols': [
                {'name': 'policy', 'path': path, 'line': 1, 'line_end': 2, 'blob_tree': tree}
                for tree in (snapshot, base)
            ],
            'call_sites': [],
            'related_tests': [],
            'gates': [],
        }
        seat = fixture.seat
        components = evidence.components_for({path: patch}, [], {seat: 'simplicity'}, seat)
        assignment = {seat: {'adapter': 'codex', 'full_state': True,
                             'components': [components[0]['id']]}}
        inputs = evidence.source_context_inputs(repository, snapshot, base, facts, components)

        def plan(**options):
            return evidence.plan_source_context(
                snapshot, base, facts, components, assignment, seat, 'r1', inputs,
                patch_bodies={seat: patch}, compact=True, **options)

        def literal_shard_ranges(context):
            return [row for shard in context['seats'][seat]['shards'] for row in shard['ranges']]

        ordinary = plan()
        self.assertEqual({row['blob_tree'] for row in literal_shard_ranges(ordinary)}, {base, snapshot})
        reused = plan(reuse_patch_navigation=True)
        self.assertTrue(reused['patch_backed_navigation_reused'])
        self.assertFalse(reused['seats'][seat]['source_read_required'])
        patch_rows = reused['seats'][seat]['required_source_ranges']
        self.assertEqual(len(patch_rows), 1)
        current = patch_rows[0]
        self.assertEqual((current['path'], current['blob_tree'], current['line_start'], current['line_end']),
                         (path, snapshot, 1, 2))
        self.assertEqual(current['content_sha256'], hashlib.sha256(new.encode()).hexdigest())
        self.assertEqual(current['segments'], [])
        span = evidence.patch_proof_span(evidence.patch_new_side_index(patch), current,
                                        evidence.split_lf_lines(new.encode()))
        self.assertEqual(span, (current['patch_proof']['patch_line_start'],
                                current['patch_proof']['patch_line_end']))

        historical, = literal_shard_ranges(reused)
        self.assertEqual((historical['path'], historical['blob_tree'],
                          historical['line_start'], historical['line_end']), (path, base, 1, 2))
        self.assertEqual(historical['content_sha256'], hashlib.sha256(old.encode()).hexdigest())
        self.assertNotIn('patch_proof', historical)

    def test_reused_navigation_keeps_whole_mandatory_live_target(self):
        evidence = load_evidence()
        snapshot = 'a' * 40
        full_hash = 'b' * 64
        row = {
            'path': 'src/policy.py', 'blob_tree': snapshot, 'line_start': 1, 'line_end': 241,
            'priority': 0, 'content_sha256': full_hash, 'reused_navigation': True,
            'reasons': ['declaration:changed-line-anchor'], 'segments': [],
            'patch_proof': {'patch_line_start': 6, 'patch_line_end': 246,
                            'target': {'line_start': 1, 'line_end': 240, 'content_sha256': 'c' * 64}},
        }
        packet = {'shards': [], 'omitted_source_ranges': [], 'required_source_ranges': [row],
                  'omitted': {}}
        self.assertTrue(evidence.repository_source_read_required(packet, True, snapshot))
        target = evidence.repository_source_target(packet, snapshot)
        self.assertEqual((target['line_start'], target['line_end'], target['content_sha256']),
                         (1, 241, full_hash))

    def test_compact_packet_binds_snapshot_ranges_and_keeps_historical_segments(self):
        evidence = load_evidence()
        sources = {'src/first.py': [b'first\n'], 'src/second.py': [b'second\n']}

        def source_choice(path, tree):
            return 'source', (None, sources[path], tree)

        required = [{
            'path': path, 'blob_tree': tree, 'priority': index, 'line_start': 1, 'line_end': 1,
            'segments': [{'line_start': 1, 'line_end': 1,
                          'content_sha256': hashlib.sha256(sources[path][0]).hexdigest()}],
        } for index, (path, tree) in enumerate((
            ('src/first.py', 'head'), ('src/second.py', 'head'), ('src/first.py', 'base')))]
        packed, retained = evidence.compact_source_packets(
            'head', 'base', 'sol', 1024, [], required, source_choice)
        self.assertEqual(retained, required[-1:])
        self.assertEqual(len(packed), 1)
        payload = evidence.source_payload('head', 'base', 'sol', 1, 1, packed[0], compact=True)
        ranges = [{key: value for key, value in row.items() if key != 'content'} for row in packed[0]]
        shard = {'compact': True, 'ranges': ranges}
        self.assertEqual(evidence.source_shard_entries(shard, payload), packed[0])
        payload['entries'][1]['line_end'] = 2
        with self.assertRaisesRegex(ValueError, 'range identity mismatch'):
            evidence.source_shard_entries(shard, payload)

    def test_owner_share_can_hold_only_mechanical_paths(self):
        fixture = self.fixture()
        evidence = load_evidence()
        full = {'src/feature.py': b'code\n', 'yarn.lock': b'lockfile\n'}
        components = [{'id': 'feature', 'files': ['src/feature.py']}]
        seats = ['sol-s1', 'sol-s2']
        assignments = {}
        for seat, path, ids in zip(seats, full, (['feature'], [])):
            patch = fixture.session / f'{seat}.patch'
            patch.write_bytes(full[path])
            assignments[seat] = {'share_of': 'sol', 'scope': 'share', 'components': ids,
                                 'share_paths': [path], 'patch': str(patch)}
        manifest = {'phase': 'discovery', 'mechanical_owner': 'sol', 'paths': list(full),
                    'semantic_paths': ['src/feature.py'], 'assignments': assignments,
                    'shares': {'sol': {'seats': seats, 'components': ['feature']}}}
        evidence.validate_share_assignments(manifest, full, components, None)
        manifest['semantic_paths'].append('yarn.lock')
        with self.assertRaisesRegex(ValueError, 'capacity share paths do not follow its components'):
            evidence.validate_share_assignments(manifest, full, components, None)

    def test_locale_only_verification_share_has_bounded_mechanical_prompt(self):
        fixture = self.fixture()
        paths = ['public/_locales/en/en.json', 'public/_locales/en/messages.json']
        for path in paths:
            fixture.write(path, '{"alert": "Open $name$"}\n')
        fixture.write('src/alerts.py', 'def alert():\n    return False\n')
        fixture.freeze()
        for path in paths:
            fixture.write(path, '{"alert": "View $name$"}\n')
        fixture.write('src/alerts.py', 'def alert():\n    return True\n')
        evidence = load_evidence()
        model = 'gpt-6.2-sol'
        roster = {'seats': [{'seat': seat, 'adapter': 'codex', 'model': model, 'effort': 'xhigh'}
                            for seat in ('sol', 'second', 'third', 'fourth')]}
        (fixture.session / 'roster.json').write_text(json.dumps(roster))
        catalog = fixture.session.parent / 'models.json'
        catalog.write_text(json.dumps({'models': [{
            'slug': model, 'visibility': 'list', 'context_window': 800_000,
            'effective_context_window_percent': 100,
        }]}))
        fixture.env.update(REVIEW_COUNCIL_HOST='codex', REVIEW_COUNCIL_CODEX_MODELS_CACHE=str(catalog))
        assignments = [f'{row["seat"]}={bundle}' for row, bundle in zip(roster['seats'], evidence.BUNDLES, strict=True)]
        opts = argparse.Namespace(session=str(fixture.session), label=fixture.label, phase='verification',
                                  assignment=assignments, head=None, full_seat='fourth')
        with patch.dict(os.environ, fixture.env):
            evidence._prepare_locked(opts, fixture.session, compact=True, reuse_patch_navigation=True)
        mpath = fixture.session / 'r1-evidence.manifest.json'
        original = mpath.read_bytes()
        manifest = evidence.expand_manifest(json.loads(original))
        locale_seat, = (seat for seat, row in manifest['assignments'].items() if row.get('share_paths') == paths)
        semantic_seat, = (seat for seat, row in manifest['assignments'].items()
                          if row.get('share_paths') == ['src/alerts.py'])
        self.assertEqual(manifest['mechanical'], dict.fromkeys(paths, 'locale'))
        self.assertEqual(manifest['assignments'][locale_seat]['components'], [])

        panel = fixture.session / 'r1-panel.tsv'
        panel.write_text(''.join(f'{seat}\t{manifest["assignments"][seat]["bundle"]}\tReview the assigned change\n'
                                 for seat in (locale_seat, semantic_seat)))
        rendered = subprocess.run([str(SCRIPTS / 'rev-prompt.sh'), str(fixture.session), '1', '--panel', str(panel),
                                   '--phase', 'verification', '--vacuity', '--evidence', str(mpath)],
                                  env=fixture.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        locale_prompt, semantic_prompt = (Path(path).read_text() for path in rendered.stdout.splitlines())
        self.assertIn('## Mechanical share checks', locale_prompt, 'locale-only share lacks bounded mechanical checks')
        self.assertIn('placeholder parity', locale_prompt)
        self.assertIn('generator', locale_prompt)
        self.assertNotIn('Sibling-site completeness:', locale_prompt)
        self.assertNotIn('## Mechanical share checks', semantic_prompt)
        self.assertIn('Sibling-site completeness:', semantic_prompt)
        for prompt in (locale_prompt, semantic_prompt):
            self.assertIn('Evidence manifest SHA-256: ' + hashlib.sha256(original).hexdigest(), prompt)
            self.assertIn('Source read required:', prompt)
        self.assertEqual(mpath.read_bytes(), original)

    def test_partition_interface_cannot_lose_current_or_historical_bytes(self):
        evidence = load_evidence()
        current, historical = 'current', 'historical'
        owned, peer = 'src/owned.py', 'src/peer.py'
        owner_id = ('100644', 'owned-blob')
        component = {'id': 'cluster', 'files': [owned, peer], 'boundary': [owned, peer],
                     'edges': [{'source': owned, 'target': peer, 'kind': 'local-import'}]}
        assignment = {'adapter': 'codex', 'scope': 'share', 'share_paths': [owned],
                      'components': ['cluster'], 'partition_interfaces': {'cluster': [peer]}}
        for preferred, peer_body in ((current, b'x' * 40000 + b'\n'),
                                     (historical, b'x' * 40000 + b'\n'),
                                     (current, None), (current, b''), (historical, None)):
            with self.subTest(tree=preferred, missing=peer_body is None, length=len(peer_body or b'')):
                peer_id = ('100644', 'peer-blob')
                entries = {current: {owned: owner_id}, historical: {}}
                other_tree = historical if preferred == current else current
                blobs = {owner_id: b'owned_current = 1\n', ('100644', 'other-peer'): b'not_the_required_tree = 1\n'}
                entries[other_tree][peer] = ('100644', 'other-peer')
                if peer_body is not None:
                    entries[preferred][peer] = peer_id
                    blobs[peer_id] = peer_body
                facts = {'hunks': [{'path': owned, 'sha256': 'hunk'}], 'call_sites': [],
                         'related_tests': [], 'gates': [], 'symbols': [
                             {'path': peer, 'name': 'peer', 'line': 1, 'line_end': 1, 'blob_tree': preferred}]}
                with self.assertRaisesRegex(ValueError, 'required partition interface'):
                    evidence.plan_source_context(current, historical, facts, [component], {'sol-s1': assignment},
                                                 None, 'interface', (entries[current], entries[historical], blobs, {}),
                                                 compact=True, reuse_patch_navigation=True)

    def test_missing_import_target_still_refuses_before_manifest_publication(self):
        fixture = self.fixture()
        fixture.write('Cargo.toml', '[package]\nname = "fixture_game"\nversion = "0.1.0"\n')
        fixture.write('src/lib.rs', 'pub mod missing;\npub mod consumer;\n')
        fixture.write('src/consumer.rs',
                      'use crate::missing as options;\n'
                      'pub fn consume() -> usize { options::read_options() }\n')
        fixture.write('src/other.rs', 'pub fn read_options() -> usize { 1 }\n')
        fixture.freeze()
        fixture.write('src/other.rs', 'pub fn read_options() -> usize { 2 }\n')
        process = fixture.prepare()
        self.assertEqual(process.returncode, 2, process.stderr)
        self.assertIn('unreadable import candidates', process.stderr)
        self.assertFalse((fixture.session / 'r1-evidence.manifest.json').exists())
        diagnostic = json.loads((fixture.session / 'prepare-diagnostic-1.json').read_text())
        self.assertFalse(diagnostic['certifying'])

    def test_deleted_import_candidate_retains_its_exact_historical_segments(self):
        fixture = self.fixture()
        fixture.write('Cargo.toml', '[package]\nname = "fixture_game"\nversion = "0.1.0"\n')
        fixture.write('src/lib.rs', 'pub mod options;\npub mod consumer;\n')
        fixture.write('src/options.rs',
                      'pub fn keep() -> usize { 1 }\n\n\n'
                      'pub fn retired() -> usize {\n    2 // ' + 'x' * 20000 + '\n}\n')
        fixture.write('src/consumer.rs',
                      'use crate::options as opts;\n'
                      'pub fn consume() -> usize { opts::retired() }\n')
        fixture.freeze()
        fixture.write('src/options.rs', 'pub fn keep() -> usize { 1 }\n')
        process = fixture.prepare()
        self.assertEqual(process.returncode, 0, process.stderr)
        fixture.load()
        assignment = fixture.manifest['assignments'][fixture.seat]
        self.assertEqual(
            fixture.manifest['patch_sets'][assignment['patch_set']]['read_mode'], 'windows')
        evidence = load_evidence()
        facts = json.loads((fixture.session / 'r1-evidence.json').read_text())
        obligation = next(row for row in facts['unresolved_imports']
                          if row['path'] == 'src/consumer.rs')
        retired = next(row for row in obligation['candidate_symbols'] if row['name'] == 'retired')
        self.assertEqual(retired['blob_tree'], fixture.manifest['base_tree'])
        historical = [row for row in fixture.context['required_source_ranges']
                      if row['path'] == 'src/options.rs'
                      and row['blob_tree'] == fixture.manifest['base_tree']]
        self.assertTrue(historical, 'the deleted declaration must require exact historical segments')
        self.assertTrue(any(row['line_start'] <= 4 and row['line_end'] >= 6 for row in historical))
        target = evidence.repository_source_target(fixture.context, fixture.manifest['snapshot_tree'])
        source = (target, None, fixture.current_bytes(target)) if target is not None else None
        status, audit = fixture.audit(source=source)
        self.assertEqual(status, 0, audit['violations'])
        fixture.receipt_gate(audit)
        segment = historical[0]['segments'][0]['artifact']
        status, audit = fixture.audit(source=source, omitted_artifacts=(segment,))
        self.assertNotEqual(status, 0)
        self.assertIn('missing-required-source-segment',
                      {row['code'] for row in audit['violations']})
        evidence.validated_manifest(fixture.manifest_path)

    def test_historical_and_current_proofs_at_same_coordinates_do_not_cover_each_other(self):
        evidence = load_evidence()
        path = 'tests/policy.rs'
        assignment = {'adapter': 'codex', 'full_state': True}
        components = [{'id': 'policy', 'files': [path]}]
        facts = {
            'snapshot_tree': 'current', 'base_tree': 'historical',
            'hunks': [{'path': path, 'kind': 'modify', 'changed_lines': [2]}],
            'unresolved_imports': [{
                'path': 'src/consumer.rs', 'line_start': 1, 'line_end': 1,
                'candidate_symbols': [{
                    'path': path, 'name': 'retired', 'line_start': 2, 'line_end': 2,
                    'blob_tree': 'historical',
                }],
            }],
        }
        for delivered_tree, missing_tree in [('historical', 'current'), ('current', 'historical')]:
            with self.subTest(delivered_tree=delivered_tree):
                packet = {'required_source_ranges': [{
                    'path': path, 'line_start': 2, 'line_end': 2, 'blob_tree': delivered_tree,
                }]}
                ranges, _ = evidence.code_proof_obligations(
                    assignment, components, facts, packet, with_tree=True)
                self.assertIn((path, 2, 2, missing_tree), ranges)
                self.assertNotIn((path, 2, 2, delivered_tree), ranges)

    def test_owned_import_keeps_other_candidates_outside_assigned_files(self):
        evidence = load_evidence()
        assignment = {'adapter': 'codex', 'components': ['active']}
        components = [{'id': 'active', 'files': ['src/active.ts']}]
        facts = {'snapshot_tree': 'current', 'unresolved_imports': [{
            'path': 'src/consumer.ts', 'line_start': 1, 'line_end': 1,
            'candidate_targets': ['src/active.ts', 'lib/history.ts'],
            'candidate_symbols': [
                {'path': 'src/active.ts', 'line_start': 1, 'line_end': 2},
                {'path': 'lib/history.ts', 'line_start': 8, 'line_end': 10},
            ],
        }]}
        ranges, owners = evidence.code_proof_obligations(
            assignment, components, facts, {}, with_tree=True)
        self.assertIn(('lib/history.ts', 8, 10, 'current'), ranges)
        self.assertEqual(owners[('lib/history.ts', 'current')], {'src/active.ts'})

    def test_unsegmentable_non_source_fixture_drops_from_source_context(self):
        evidence = load_evidence()
        fixture_path = 'tests/fixtures/syncTransactions.testnet.json'
        test_path = 'tests/feature.test.ts'
        script_test_path = 'tests/helper.sh'
        config_path = 'tsconfig.json'
        assignment = {'adapter': 'agy', 'full_state': True}
        components = [{'id': 'comp', 'files': [fixture_path, test_path, script_test_path, 'src/consumer.ts']}]
        facts = {
            'snapshot_tree': 'current',
            'hunks': [
                {'path': fixture_path, 'kind': 'modify', 'changed_lines': [1]},
                {'path': test_path, 'kind': 'modify', 'changed_lines': [2]},
                {'path': script_test_path, 'kind': 'modify', 'changed_lines': [2]},
            ],
            'unresolved_imports': [{
                'path': 'src/consumer.ts',
                'line_start': 1,
                'line_end': 1,
                'candidate_symbols': [{'path': 'src/consumer.ts', 'line_start': 1, 'line_end': 1}],
                'config_ranges': [{'path': config_path, 'line_start': 1, 'line_end': 1}],
            }],
        }
        ranges, _ = evidence.code_proof_obligations(
            assignment, components, facts, {}, with_tree=True)
        self.assertFalse(any(row[0] == fixture_path for row in ranges))
        self.assertIn((test_path, 2, 2, 'current'), ranges)
        self.assertIn((script_test_path, 2, 2, 'current'), ranges)
        self.assertIn((config_path, 1, 1, 'current'), ranges)

        fixture = self.fixture()
        fixture.write('src/feature.ts', 'export function runFeature() { return 1; }\n')
        fixture.write(test_path, 'import { runFeature } from "../src/feature";\nexport const ok = runFeature();\n')
        fixture.write(fixture_path, '{"items":[]}\n')
        fixture.freeze()
        fixture.write('src/feature.ts', 'export function runFeature() { return 2; }\n')
        fixture.write(test_path, 'import { runFeature } from "../src/feature";\nexport const ok = runFeature() === 2;\n')
        fixture.write(fixture_path, '{"items":["' + ('x' * 25000) + '"]}\n')
        agy_seats = [
            {'seat': seat, 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-4-hydrogen-xhigh', 'effort': 'xhigh', 'extra': False}
            for seat in ('sol', 'second', 'third', 'fourth')
        ]
        (fixture.session / 'roster.json').write_text(json.dumps({'seats': agy_seats}))
        fixture.env['REVIEW_COUNCIL_HOST'] = 'agy'
        process = fixture.prepare()
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = evidence.expand_manifest(
            json.loads((fixture.session / 'r1-evidence.manifest.json').read_text()))
        context = manifest['source_context']['seats'][fixture.seat]
        delivered = [row for shard in context['shards'] for row in shard['ranges']]
        delivered += context['required_source_ranges']
        self.assertTrue(evidence.source_target_covered(
            {'path': test_path, 'line_start': 2, 'line_end': 2}, delivered))
        self.assertFalse(any(row['path'] == fixture_path for row in context['required_source_ranges']))
        seat_capacity = manifest['task_capacity']['seats'][fixture.seat]
        self.assertFalse(any(row['path'] == fixture_path for row in seat_capacity['mandatory_window_rows']))
        self.assertEqual(
            seat_capacity['mandatory_window_rows'],
            [{'line_end': 1, 'line_start': 1, 'path': 'src/feature.ts'}],
        )
        self.assertEqual(
            seat_capacity['repository_source_target'],
            {'line_end': 1, 'line_start': 1, 'path': 'src/feature.ts'},
        )
        self.assertEqual(seat_capacity['mandatory_repository_reads'], 1)
        self.assertEqual(evidence.capacity_refusal_rows(manifest['task_capacity']), [])
        evidence.validated_manifest(fixture.session / 'r1-evidence.manifest.json', fresh=True)

        many_fixtures = self.fixture()
        many_fixtures.write('src/feature.ts', 'export function runFeature() { return 1; }\n')
        many_fixtures.write(test_path, 'import { runFeature } from "../src/feature";\nexport const ok = runFeature();\n')
        for idx in range(15):
            many_fixtures.write(f'tests/fixtures/f_{idx:02d}.json', '{"items":[]}\n')
        many_fixtures.freeze()
        many_fixtures.write('src/feature.ts', 'export function runFeature() { return 2; }\n')
        many_fixtures.write(test_path, 'import { runFeature } from "../src/feature";\nexport const ok = runFeature() === 2;\n')
        for idx in range(15):
            many_fixtures.write(f'tests/fixtures/f_{idx:02d}.json', '{"items":["' + ('x' * 25000) + '"]}\n')
        many_proc = many_fixtures.prepare()
        self.assertEqual(many_proc.returncode, 0, many_proc.stderr)
        many_manifest = evidence.expand_manifest(
            json.loads((many_fixtures.session / 'r1-evidence.manifest.json').read_text()))
        many_cap = many_manifest['task_capacity']['seats'][many_fixtures.seat]
        self.assertEqual(
            many_cap['mandatory_window_rows'],
            [{'line_end': 1, 'line_start': 1, 'path': 'src/feature.ts'}],
        )
        self.assertEqual(
            many_cap['repository_source_target'],
            {'line_end': 1, 'line_start': 1, 'path': 'src/feature.ts'},
        )
        self.assertEqual(many_cap['mandatory_repository_reads'], 1)
        self.assertEqual(evidence.capacity_refusal_rows(many_manifest['task_capacity']), [])
        evidence.validated_manifest(many_fixtures.session / 'r1-evidence.manifest.json', fresh=True)

        bad_source = self.fixture()
        huge_test = 'tests/huge.test.ts'
        bad_source.write(huge_test, 'export const a = 1;\n')
        bad_source.freeze()
        bad_source.write(huge_test, 'export const a = "' + ('y' * 25000) + '";\n')
        (bad_source.session / 'roster.json').write_text(json.dumps({'seats': agy_seats}))
        bad_source.env['REVIEW_COUNCIL_HOST'] = 'agy'
        refused = bad_source.prepare()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('required source line exceeds visible segment limit', refused.stderr)

        bad_script = self.fixture()
        huge_script = 'tests/huge_test.sh'
        bad_script.write(huge_script, '#!/bin/sh\necho ok\n')
        bad_script.freeze()
        bad_script.write(huge_script, '#!/bin/sh\necho "' + ('y' * 25000) + '"\n')
        (bad_script.session / 'roster.json').write_text(json.dumps({'seats': agy_seats}))
        bad_script.env['REVIEW_COUNCIL_HOST'] = 'agy'
        script_refused = bad_script.prepare()
        self.assertNotEqual(script_refused.returncode, 0)
        self.assertIn('required source line exceeds visible segment limit', script_refused.stderr)


if __name__ == '__main__':
    unittest.main()
