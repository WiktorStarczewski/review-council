"""Evidence validation reads Git blobs without starting one git process per blob."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_deleted_source_proof import load_evidence


class BlobBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='evidence-blobs-')
        base = Path(cls.temp.name).resolve()
        cls.root, cls.session = base / 'repo', base / 'session'
        cls.root.mkdir()
        cls.session.mkdir()
        config = base / 'gitconfig'
        config.write_text('[user]\n\tname = t\n\temail = t@t\n[commit]\n\tgpgsign = false\n')
        cls.env = dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM='1')
        cls.git('init', '-q')
        cls.bodies = {f'file{index:02d}.txt': f'line {index}\n'.encode() * (index + 1)
                      for index in range(30)}
        for name, body in cls.bodies.items():
            (cls.root / name).write_bytes(body)
        cls.git('add', '.')
        cls.git('commit', '-qm', 'base')
        cls.tree = cls.git('rev-parse', 'HEAD^{tree}')
        (cls.session / 'scope.env').write_text(
            f"REV_BASE={shlex.quote(cls.git('rev-parse', 'HEAD'))}\n"
            f'REV_ROOT={shlex.quote(str(cls.root))}\nREV_SCOPE=branch\n')
        cls.evidence = load_evidence()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @classmethod
    def git(cls, *args):
        return subprocess.run(['git', '-C', str(cls.root), *args], env=cls.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def started(self, call):
        """Run `call` and list the processes it starts; subprocess.run starts each by Popen."""
        commands = []
        real_popen = subprocess.Popen

        def popen(argv, *args, **kwargs):
            commands.append(argv)
            return real_popen(argv, *args, **kwargs)

        with patch.object(self.evidence.subprocess, 'Popen', popen):
            value = call()
        return value, commands

    def test_blob_reads_share_one_git_process(self):
        repository = self.evidence.Repository(self.session)
        entries = repository.entries(self.tree)
        bodies, commands = self.started(
            lambda: {name: repository.blob(entries[name]) for name in sorted(entries)})
        self.assertEqual(bodies, self.bodies)
        self.assertLessEqual(len(commands), 1,
                             f'{len(commands)} git processes read {len(entries)} blobs')

    def test_repeated_object_queries_start_one_git_process_each(self):
        names = sorted(self.bodies)[:10]
        entries = self.evidence.Repository(self.session).entries(self.tree)

        def queries():
            # The read audit's required-source lookups, once per assess pass, each pass with a
            # fresh repository view.
            answers = []
            for _ in range(3):
                repository = self.evidence.Repository(self.session)
                for name in names:
                    answers.append(repository.git('ls-tree', '-z', self.tree, '--', name))
                    answers.append(repository.git('cat-file', 'blob', entries[name][1]))
            return answers

        answers, commands = self.started(queries)
        expected = []
        for name in names:
            expected.append(subprocess.run(
                ['git', '-C', str(self.root), 'ls-tree', '-z', self.tree, '--', name],
                env=self.env, check=True, capture_output=True).stdout)
            expected.append(self.bodies[name])
        self.assertEqual(answers, expected * 3)
        lookups = [command for command in commands if 'rev-parse' not in command]
        self.assertLessEqual(len(lookups), len(names) + 1,
                             f'{len(lookups)} git processes answered {len(answers)} object queries')

    def test_a_missing_or_non_blob_object_fails_as_the_one_shot_read_does(self):
        repository = self.evidence.Repository(self.session)
        missing = ('100644', '0' * 40)
        with self.assertRaisesRegex(ValueError, '^git cat-file: '):
            repository.blob(missing)
        with self.assertRaisesRegex(ValueError, '^git cat-file: '):
            repository.blob(('100644', self.tree))
        self.assertEqual(repository.blob(('160000', self.tree)), b'')
        entries = repository.entries(self.tree)
        self.assertEqual(repository.blob(entries['file03.txt']), self.bodies['file03.txt'])

    def test_oversized_binary_blobs_stay_binary_and_nontext(self):
        repository = self.evidence.Repository(self.session)
        binary_path = self.root / 'oversized_bin.wasm'
        late_binary_path = self.root / 'oversized_late.wasm'
        text_path = self.root / 'oversized_utf8.txt'
        binary_path.write_bytes(b'\x00asm' + b'x' * 32)
        late_binary_path.write_bytes(b'a' * 24 + b'\x00' + b'b' * 16)
        text_path.write_bytes('ok'.encode('utf-8') * 20)
        try:
            self.git('add', 'oversized_bin.wasm', 'oversized_late.wasm', 'oversized_utf8.txt')
            next_tree = self.git('write-tree')
            entries = repository.entries(next_tree)
            blobs = dict(repository.iter_blobs(entries, max_bytes=16))
        finally:
            self.git('reset', '-q', 'HEAD', '--', 'oversized_bin.wasm', 'oversized_late.wasm', 'oversized_utf8.txt')
            for tmp in (binary_path, late_binary_path, text_path):
                tmp.unlink(missing_ok=True)

        self.assertIs(blobs['oversized_bin.wasm'], self.evidence.OVERSIZED_BINARY_BLOB)
        self.assertIs(blobs['oversized_late.wasm'], self.evidence.OVERSIZED_BINARY_BLOB)
        self.assertIs(blobs['oversized_utf8.txt'], self.evidence.OVERSIZED_BLOB)
        self.assertTrue(self.evidence.blob_is_binary(self.evidence.OVERSIZED_BINARY_BLOB))
        self.assertFalse(self.evidence.blob_is_binary(self.evidence.OVERSIZED_BLOB))
        pointer = self.evidence.binary_file_pointer(
            b'diff --git a/oversized_bin.wasm b/oversized_bin.wasm\n',
            'oversized_bin.wasm',
            None,
            self.evidence.OVERSIZED_BINARY_BLOB,
        )
        self.assertIn(b'\nafter oversized', pointer)

        wasm_id = ('100644', 'a' * 40)
        text_id = ('100644', 'b' * 40)
        base_facts = {'hunks': [], 'call_sites': [], 'related_tests': [], 'gates': [], 'symbols': []}
        wasm_component = {'id': 'comp-wasm', 'files': ['src/mod.wasm'], 'boundary': [], 'edges': []}
        wasm_assignment = {'sol': {'adapter': 'codex', 'full_state': True, 'components': ['comp-wasm']}}
        ctx = self.evidence.plan_source_context(
            'head-tree',
            'base-tree',
            base_facts,
            [wasm_component],
            wasm_assignment,
            'sol',
            'r5',
            ({'src/mod.wasm': wasm_id}, {}, {wasm_id: self.evidence.OVERSIZED_BINARY_BLOB}, {}),
            compact=True,
        )
        self.assertEqual(ctx['seats']['sol']['required_source_ranges'], [])

        text_component = {'id': 'comp-text', 'files': ['src/big.ts'], 'boundary': [], 'edges': []}
        text_assignment = {'sol': {'adapter': 'codex', 'full_state': True, 'components': ['comp-text']}}
        with self.assertRaisesRegex(ValueError, 'assigned semantic component has no representable changed-source context'):
            self.evidence.plan_source_context(
                'head-tree',
                'base-tree',
                base_facts,
                [text_component],
                text_assignment,
                'sol',
                'r5',
                ({'src/big.ts': text_id}, {}, {text_id: self.evidence.OVERSIZED_BLOB}, {}),
                compact=True,
            )

    def test_iter_blobs_streams_multichunk_utf8_boundaries_and_binary_without_nul(self):
        repository = self.evidence.Repository(self.session)
        split_utf8_path = self.root / 'split_utf8.txt'
        invalid_utf8_path = self.root / 'invalid_no_nul.bin'
        truncated_eof_path = self.root / 'truncated_eof.bin'
        split_utf8_path.write_bytes(b'a' * 65535 + b'\xc3\xa9' + b'b' * 100)
        invalid_utf8_path.write_bytes(b'a' * 70000 + b'\xff' + b'b' * 100)
        truncated_eof_path.write_bytes(b'a' * 70000 + b'\xe2\x82')
        try:
            self.git('add', 'split_utf8.txt', 'invalid_no_nul.bin', 'truncated_eof.bin')
            next_tree = self.git('write-tree')
            entries = repository.entries(next_tree)
            blobs = dict(repository.iter_blobs(entries, max_bytes=1024))
        finally:
            self.git('reset', '-q', 'HEAD', '--', 'split_utf8.txt', 'invalid_no_nul.bin', 'truncated_eof.bin')
            for tmp in (split_utf8_path, invalid_utf8_path, truncated_eof_path):
                tmp.unlink(missing_ok=True)

        self.assertIs(blobs['split_utf8.txt'], self.evidence.OVERSIZED_BLOB)
        self.assertIs(blobs['invalid_no_nul.bin'], self.evidence.OVERSIZED_BINARY_BLOB)
        self.assertIs(blobs['truncated_eof.bin'], self.evidence.OVERSIZED_BINARY_BLOB)

    def test_review_origin_handles_oversized_binary_and_text_blobs(self):
        import argparse
        import contextlib
        import io
        import json

        temp = tempfile.TemporaryDirectory(prefix='review-origin-oversized-')
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        repo = base / 'repo'
        session = base / 'session'
        repo.mkdir()
        session.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL=str(self.temp.name + '/gitconfig'), GIT_CONFIG_NOSYSTEM='1')

        def git(*args):
            return subprocess.run(
                ['git', '-C', str(repo), *args], env=env, check=True,
                capture_output=True, text=True,
            ).stdout.strip()

        git('init', '-q')
        (repo / 'main.py').write_text('def run():\n    return 1\n', encoding='utf-8')
        git('add', 'main.py')
        git('commit', '-qm', 'base')
        base_commit = git('rev-parse', 'HEAD')
        git('checkout', '-qb', 'feature')
        (repo / 'main.py').write_text('def run():\n    return 2\n', encoding='utf-8')
        (repo / 'big.wasm').write_bytes(b'\x00asm' + b'x' * 2_050_000)
        (repo / 'big.txt').write_bytes(b'line\n' * 420_000)

        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base_commit)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\nREV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('main.py\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('big.wasm\nbig.txt\n', encoding='utf-8')
        (session / 'roster.json').write_text(json.dumps({'seats': [
            {'seat': 'sol', 'adapter': 'codex'},
        ]}), encoding='utf-8')

        r1 = session / 'r1-coverage.receipt.json'
        git('add', 'main.py')
        tree1 = git('write-tree')
        r1.write_text(json.dumps({'snapshot_tree': tree1}), encoding='utf-8')

        manifest_name = 'r2-evidence.manifest.json'
        manifest = {
            'snapshot_tree': None,
            'assignments': {'sol': {'bundle': 'correctness-boundaries'}},
        }
        # Re-add big.wasm and big.txt for round 2 snapshot while r1 sits at tree1.
        git('add', 'big.wasm', 'big.txt')
        tree2 = git('write-tree')
        manifest['snapshot_tree'] = tree2
        manifest_bytes = (json.dumps(manifest) + '\n').encode('utf-8')
        (session / manifest_name).write_bytes(manifest_bytes)
        result_bytes = (json.dumps({
            'summary': 's',
            'findings': [
                {'file': 'big.wasm', 'line_start': 1, 'line_end': 1, 'severity': 'P3'},
                {'file': 'big.txt', 'line_start': 1, 'line_end': 1, 'severity': 'P3'},
            ],
        }) + '\n').encode('utf-8')
        (session / 'r2-sol.json').write_bytes(result_bytes)
        (session / 'r2-coverage.receipt.json').write_bytes((json.dumps({
            'manifest': manifest_name,
            'manifest_sha256': self.evidence.digest(manifest_bytes),
            'snapshot_tree': tree2,
            'selected_generations': {'sol': {'label': '2', 'seat': 'sol'}},
            'results': {'r2-sol.json': self.evidence.digest(result_bytes)},
        }) + '\n').encode('utf-8'))

        buf = io.StringIO()
        with patch.object(self.evidence, 'validated_manifest', return_value=(manifest, self.evidence.digest(manifest_bytes))), \
             contextlib.redirect_stdout(buf):
            self.evidence.review_origin(argparse.Namespace(session=str(session), label='2', base_tree=tree1))
        out = json.loads(buf.getvalue())
        self.assertEqual(out['citations'], 2)


if __name__ == '__main__':
    unittest.main()
