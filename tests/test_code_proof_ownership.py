"""Boundary source proofs retain the component that assigned the source row."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from test_code_source_promotion import PromotionFixture
from test_deleted_source_proof import load_evidence


class CodeProofOwnershipTests(unittest.TestCase):
    def test_shared_generated_import_guidance_respects_proof_ownership(self):
        with tempfile.TemporaryDirectory(prefix='generated-import-proof-') as directory:
            fixture = PromotionFixture(Path(directory))
            producer = 'lib/venue.ts'
            consumer = 'scripts/venue.mjs'
            sibling = 'lib/format.ts'
            fixture.write(producer, 'export function qualifyVenue() { return 1; }\n')
            fixture.write(consumer, "import { qualifyVenue } from '../node_modules/.cache/venue.mjs';\n"
                          "qualifyVenue();\n")
            fixture.write(sibling, 'export function formatAmount() { return 1; }\n')
            fixture.freeze()
            fixture.write(producer, 'export function qualifyVenue() { return 2; }\n')
            fixture.write(sibling, 'export function formatAmount() { return 2; }\n')
            process = fixture.prepare()
            self.assertEqual(process.returncode, 0, process.stderr)
            fixture.load()

            facts = json.loads((fixture.session / 'r1-evidence.json').read_text())
            row = next(row for row in facts['unresolved_imports'] if row['path'] == consumer)
            self.assertIn(producer, row['candidate_targets'])
            evidence = load_evidence()
            components = [{'id': 'venue', 'files': [producer]}, {'id': 'format', 'files': [sibling]}]
            owner = {'adapter': 'codex', 'components': ['venue']}
            other = {'adapter': 'codex', 'components': ['format']}
            owned, _ = evidence.code_proof_obligations(owner, components, facts, {})
            unowned, _ = evidence.code_proof_obligations(other, components, facts, {})
            self.assertIn((consumer, row['line_start'], row['line_end']), owned)
            self.assertIn((producer, 1, 1), owned)
            self.assertFalse(any(path in {consumer, producer} for path, _, _ in unowned))

            index = (fixture.session / 'r1-evidence.md').read_text()
            self.assertIn('../node_modules/.cache/venue.mjs', index)
            shared_manifest, manifest_hash = evidence.validated_manifest(fixture.manifest_path)
            specialist = next(seat for seat, assignment in shared_manifest['assignments'].items()
                              if sibling in evidence.seat_assigned_files(assignment, shared_manifest['components'])
                              and producer not in evidence.seat_assigned_files(
                                  assignment, shared_manifest['components']))
            scoped_prompt = io.StringIO()
            with redirect_stdout(scoped_prompt):
                evidence.render_seat(shared_manifest, manifest_hash, specialist, None)
            for name, document in (('index', index), ('scoped prompt', scoped_prompt.getvalue())):
                with self.subTest(document=name):
                    self.assertIn('when the changed export is in your assigned patch', document)
                    self.assertIn('Other assignments use the same index.', document)

    def test_boundary_only_changed_symbol_keeps_routed_specialist_owner(self):
        evidence = load_evidence()
        components = [
            {'id': 'test', 'files': ['tests/policy.test.ts']},
            {'id': 'export', 'files': ['lib/external.ts']},
        ]
        facts = {'snapshot_tree': 'current', 'symbols': [
            {'path': 'lib/external.ts', 'name': 'external'},
        ]}
        packet = {'omitted_source_ranges': [{
            'path': 'lib/external.ts', 'line_start': 1, 'line_end': 2,
            'blob_tree': 'current', 'reasons': ['production-caller:external'],
            'component_ids': ['test'],
        }]}
        assignment = {'adapter': 'codex', 'full_state': False, 'components': ['test']}
        ranges, owners = evidence.code_proof_obligations(
            assignment, components, facts, packet, with_tree=True)
        self.assertEqual(ranges, [('lib/external.ts', 1, 2, 'current')])
        self.assertEqual(owners[('lib/external.ts', 'current')], {'tests/policy.test.ts'})

    def test_complete_prepare_proves_boundary_callers_under_assigned_component(self):
        with tempfile.TemporaryDirectory(prefix='code-proof-ownership-') as directory:
            fixture = PromotionFixture(Path(directory))
            fixture.write('lib/external.ts',
                          'export function external() { return 1; }\n'
                          'export function wrapper() { return external(); }\n')
            fixture.write('lib/secondary.ts', 'export function secondary() { return 1; }\n')
            fixture.write('tests/policy.test.ts',
                          "import { external } from '../lib/external';\n"
                          "import { secondary } from '../lib/secondary';\n"
                          "test('policy', () => expect(external() + secondary()).toBe(2));\n")
            fixture.freeze()
            fixture.write('lib/external.ts',
                          'export function external() { return 2; }\n'
                          'export function wrapper() { return external(); }\n')
            fixture.write('lib/secondary.ts', 'export function secondary() { return 2; }\n')
            fixture.write('tests/policy.test.ts',
                          "import { external } from '../lib/external';\n"
                          "import { secondary } from '../lib/secondary';\n"
                          "test('policy', () => expect(external() + secondary()).toBe(4));\n")
            process = fixture.prepare()
            self.assertEqual(process.returncode, 0, process.stderr)
            fixture.load()
            evidence = load_evidence()
            manifest = fixture.manifest
            component = next(row for row in manifest['components']
                             if row['files'] == ['tests/policy.test.ts'])
            specialist = component['specialists'][0]
            assignment = manifest['assignments'][specialist]
            self.assertFalse(assignment['full_state'])
            self.assertEqual(assignment['components'], [component['id']])
            self.assertIn('lib/external.ts', component['boundary'])
            context = manifest['source_context']['seats'][specialist]
            delivered = [row for shard in context['shards'] for row in shard['ranges']]
            delivered += context['required_source_ranges']
            caller = next(row for row in delivered
                          if row['path'] == 'lib/external.ts'
                          and 'production-caller:external' in row['reasons'])
            self.assertEqual(caller['component_ids'], [component['id']])
            self.assertIn('declaration:code-proof', caller['reasons'])
            facts = json.loads((fixture.session / 'r1-evidence.json').read_text())
            obligations, _ = evidence.code_proof_obligations(
                assignment, manifest['components'], facts, context)
            self.assertEqual(obligations, [])
            evidence.validated_manifest(fixture.manifest_path)


if __name__ == '__main__':
    unittest.main()
