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


if __name__ == '__main__':
    unittest.main()
