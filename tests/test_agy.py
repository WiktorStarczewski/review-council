"""Antigravity (agy) host, bundle, installer, escalation chain, and stream-audit tests."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / 'plugins/review-council/scripts'
LIB = SCRIPTS / 'lib'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AgyHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agy-tests-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(('REV_', 'REVIEW_COUNCIL_'))
        }
        self.clean_env.update(
            HOME=str(self.root),
            REVIEW_COUNCIL_HOST='agy',
            REVIEW_COUNCIL_CONFIG=str(self.root / 'absent-config.json'),
        )

    def load_roster(self, host='agy'):
        env = dict(self.clean_env, REVIEW_COUNCIL_HOST=host)
        with patch.dict(os.environ, env, clear=True):
            return load('roster_' + host, LIB / 'roster.py')

    def load_workhorse(self, host='agy'):
        env = dict(self.clean_env, REVIEW_COUNCIL_HOST=host)
        with patch.dict(os.environ, env, clear=True):
            return load('workhorse_' + host, LIB / 'workhorse.py')

    def test_bundle_build_structure_and_strict_validation(self):
        builder = load('build_agy_plugin', REPO / 'scripts/build-agy-plugin.py')
        dest = self.root / 'out/review-council'
        self.assertEqual(builder.build(dest), dest)
        manifest = json.loads((dest / 'plugin.json').read_text(encoding='utf-8'))
        source_manifest = json.loads(
            (REPO / 'plugins/review-council/.claude-plugin/plugin.json').read_text(encoding='utf-8')
        )
        self.assertEqual(manifest['name'], 'review-council')
        self.assertEqual(manifest['version'], source_manifest['version'])
        self.assertTrue((dest / 'skills/rev/SKILL.md').is_file())
        self.assertTrue((dest / 'skills/rev/phases/10-setup.md').is_file())
        self.assertTrue((dest / 'skills/stack/SKILL.md').is_file())
        self.assertTrue((dest / 'docs/agy.md').is_file())
        self.assertTrue((dest / 'scripts/seats.d/agy.sh').is_file())
        self.assertIn('REVIEW_COUNCIL_HOST=agy', (dest / 'skills/rev/SKILL.md').read_text())
        self.assertIn('Exit 4 means the Antigravity (`agy`) writer is missing',
                      (dest / 'skills/rev/SKILL.md').read_text())
        self.assertIn('Adapters `agy`, `codex` and `claude` launch through `rev-seat.sh`.',
                      (dest / 'skills/rev/SKILL.md').read_text())
        self.assertIn('REVIEW_COUNCIL_HOST=agy', (dest / 'skills/stack/SKILL.md').read_text())
        self.assertIn('helium', (dest / 'skills/rev/SKILL.md').read_text())
        self.assertIn('REVIEW_COUNCIL_HOST=agy', (dest / 'scripts/roster.sh').read_text())
        self.assertIn('REVIEW_COUNCIL_HOST=agy', (dest / 'scripts/stack.sh').read_text())
        for absent in ('.claude-plugin', '.codex-plugin', '.cursor-plugin', 'hooks',
                       'codex-skills', 'cursor-skills', 'pi-skills'):
            self.assertFalse((dest / absent).exists(), absent)
        # Replacing an existing owned bundle cleanly drops stale files.
        stale = dest / 'stale.txt'
        stale.write_text('old\n', encoding='utf-8')
        self.assertEqual(builder.build(dest), dest)
        self.assertFalse(stale.exists())
        # Refusing an existing directory whose plugin.json is valid non-object JSON raises ValueError.
        non_obj_dest = self.root / 'non-obj/review-council'
        non_obj_dest.mkdir(parents=True)
        (non_obj_dest / 'plugin.json').write_text('[]\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            builder.build(non_obj_dest)
        if shutil.which('agy'):
            proc = subprocess.run(
                ['agy', 'plugin', 'validate', '--strict', str(dest)],
                env=self.clean_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_install_agy_script_options_source_and_ref_clone(self):
        installer = REPO / 'install-agy.sh'
        help_res = subprocess.run(['bash', str(installer), '--help'],
                                  capture_output=True, text=True, check=False)
        self.assertEqual(help_res.returncode, 0)
        self.assertIn('install-agy.sh [--ref <branch-or-tag>]', help_res.stdout)

        bad_opt = subprocess.run(['bash', str(installer), '--nope'],
                                 capture_output=True, text=True, check=False)
        self.assertEqual(bad_opt.returncode, 2)

        rel_env = dict(os.environ, REVIEW_COUNCIL_SOURCE=str(REPO),
                       REVIEW_COUNCIL_AGY_DEST='relative/review-council')
        rel_res = subprocess.run(['bash', str(installer)], env=rel_env,
                                 capture_output=True, text=True, check=False)
        self.assertEqual(rel_res.returncode, 2)

        bad_name = subprocess.run(
            ['bash', str(installer)],
            env=dict(os.environ, REVIEW_COUNCIL_SOURCE=str(REPO),
                     REVIEW_COUNCIL_AGY_DEST=str(self.root / 'wrong-name')),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_name.returncode, 2)

        dest = self.root / 'gemini-plugins/review-council'
        ok = subprocess.run(
            ['bash', str(installer)],
            env=dict(os.environ, REVIEW_COUNCIL_SOURCE=str(REPO),
                     REVIEW_COUNCIL_AGY_DEST=str(dest)),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertTrue((dest / 'plugin.json').is_file())
        self.assertIn(str(dest), ok.stdout)

        # Clone path passes selected --ref to git.
        bindir = self.root / 'bin'
        bindir.mkdir()
        capture = self.root / 'git-args.txt'
        fake_git = bindir / 'git'
        fake_git.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > "$CAPTURE"\nexit 9\n')
        fake_git.chmod(0o755)
        env = dict(os.environ)
        env.pop('REVIEW_COUNCIL_SOURCE', None)
        env.update(
            PATH=str(bindir) + os.pathsep + env.get('PATH', ''),
            REVIEW_COUNCIL_AGY_DEST=str(self.root / 'cloned/review-council'),
            CAPTURE=str(capture),
        )
        clone_res = subprocess.run(['bash', str(installer), '--ref', 'review-council--v0.9.16'],
                                   env=env, capture_output=True, text=True, check=False)
        self.assertEqual(clone_res.returncode, 9)
        self.assertIn('review-council--v0.9.16', capture.read_text(encoding='utf-8'))

    def test_panel_request_agy_chain_and_toc_refusal(self):
        pr = load('panel_request_under_test', LIB / 'panel_request.py')
        self.assertEqual(
            pr.chain_for('agy'),
            ('helium', 'luna', 'sonnet', 'sol', 'neon', 'opus'),
        )
        session = self.root / 'sess'
        base = self.root / 'config.json'
        base.write_text('{}\n', encoding='utf-8')
        cfg_path = pr.write_session(session, 'review branch', base, host='agy')
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        req = json.loads((session / 'panel-request.json').read_text(encoding='utf-8'))
        self.assertEqual(cfg['agy_models'], ['latest-helium'] * 4)
        self.assertEqual(cfg['panel_fallback'], 'luna')
        self.assertEqual(req['chain'], ['helium', 'luna', 'sonnet', 'sol', 'neon', 'opus'])

        explicit_neon = pr.write_session(session / 'neon', '2*neon', base, host='agy')
        self.assertEqual(
            json.loads(explicit_neon.read_text(encoding='utf-8'))['agy_models'],
            ['latest-neon', 'latest-neon'],
        )

        # Google ToC compliance: helium/neon and agy_models are forbidden off agy host.
        for host in ('claude', 'codex', 'cursor', 'pi'):
            with self.assertRaises(ValueError, msg=host):
                pr.session_config({}, pr.parse_panel_request('4*helium'), host=host)
            with self.assertRaises(ValueError, msg=host):
                pr.session_config({}, pr.parse_panel_request('2*neon'), host=host)
            with self.assertRaises(ValueError, msg=host):
                pr.session_config({'agy_models': ['latest-helium']},
                                 pr.parse_panel_request('4*luna'), host=host)

    def test_roster_agy_detection_fallback_and_off_host_isolation(self):
        bindir = self.root / 'agy-bin'
        bindir.mkdir()
        agy_shim = bindir / 'agy'
        agy_shim.write_text(
            '#!/bin/bash\n'
            'if [ "${1:-}" = models ]; then\n'
            '  printf "gemini-helium-low    Gemini Helium (Low)\\n"\n'
            '  printf "gemini-helium-high   Gemini Helium (High)\\n"\n'
            '  printf "gemini-helium-xhigh  Gemini Helium (Extra High)\\n"\n'
            '  printf "gemini-4-neon-xhigh      Gemini 4 Neon (Extra High)\\n"\n'
            '  exit 0\n'
            'fi\n'
            'if [ "${1:-}" = "--version" ]; then\n'
            '  echo "1.5.15"\n'
            '  exit 0\n'
            'fi\n'
            'echo "{\\"event\\":\\"result\\",\\"result\\":{\\"status\\":\\"SUCCESS\\",\\"response\\":\\"OK\\"}}"\n',
            encoding='utf-8',
        )
        agy_shim.chmod(0o755)
        cfg_file = self.root / 'agy-cfg.json'
        cfg_file.write_text(
            json.dumps({'agy_models': ['latest-helium', 'latest-neon'],
                        'min_labs': 1, 'claude_seats': 0, 'extras': False}),
            encoding='utf-8',
        )
        env = dict(
            self.clean_env,
            PATH=str(bindir) + ':/usr/bin:/bin',
            REVIEW_COUNCIL_HOST='agy',
            REVIEW_COUNCIL_CONFIG=str(cfg_file),
        )
        out = subprocess.run([str(SCRIPTS / 'roster.sh'), '--json'],
                             env=env, capture_output=True, text=True, check=False)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        doc = json.loads(out.stdout)
        self.assertEqual(
            [(s['adapter'], s['lab'], s['model'], s['effort'], bool(s.get('padded')))
             for s in doc['seats']],
            [
                ('agy', 'google', 'gemini-helium-xhigh', 'xhigh', False),
                ('agy', 'google', 'gemini-4-neon-xhigh', 'xhigh', False),
                ('agy', 'google', 'gemini-helium-xhigh', 'xhigh', True),
            ],
        )

        # Normal mode fallback to luna when agy binary is absent.
        fallback_cfg = self.root / 'agy-fallback.json'
        fallback_cfg.write_text(json.dumps({
            'panel_mode': 'normal', 'panel_family': 'helium', 'panel_fallback': 'luna',
            'agy_models': ['latest-helium'] * 2, 'claude_seats': 0,
            'extras': False, 'min_labs': 1,
        }), encoding='utf-8')
        codex_cache = self.root / 'models_cache.json'
        codex_cache.write_text(json.dumps({'models': [
            {'slug': 'gpt-5.6-luna', 'visibility': 'list',
             'supported_reasoning_levels': [{'effort': 'xhigh'}, {'effort': 'high'}]}
        ]}), encoding='utf-8')
        codex_bin = self.root / 'codex-only'
        codex_bin.mkdir()
        fake_codex = codex_bin / 'codex'
        fake_codex.write_text('#!/bin/bash\n[ "${1:-}" = login ] && echo "Logged in" && exit 0\necho "0.1.0"\n')
        fake_codex.chmod(0o755)
        fb_env = dict(
            self.clean_env,
            PATH=str(codex_bin) + ':/usr/bin:/bin',
            REVIEW_COUNCIL_HOST='agy',
            REVIEW_COUNCIL_CONFIG=str(fallback_cfg),
            REVIEW_COUNCIL_CODEX_MODELS_CACHE=str(codex_cache),
        )
        fb_out = subprocess.run([str(SCRIPTS / 'roster.sh'), '--json'],
                                env=fb_env, capture_output=True, text=True, check=False)
        self.assertEqual(fb_out.returncode, 0, fb_out.stdout + fb_out.stderr)
        fb_doc = json.loads(fb_out.stdout)
        self.assertTrue(all(s['adapter'] == 'codex' and s['model'] == 'gpt-5.6-luna'
                            for s in fb_doc['seats']))

        # Off-agy host rejects agy_models with exit 6 and never probes agy.
        off_out = subprocess.run(
            [str(SCRIPTS / 'roster.sh'), '--json'],
            env=dict(env, REVIEW_COUNCIL_HOST='claude'),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(off_out.returncode, 6)
        self.assertEqual(json.loads(off_out.stdout).get('strict_class'), 'config')

        # Excluding agy with agy_models returns clean exit 6 config refusal (no crash).
        excl_cfg = self.root / 'agy-exclude.json'
        excl_cfg.write_text(
            json.dumps({'agy_models': ['latest-helium'], 'exclude': ['agy'],
                        'min_labs': 1, 'claude_seats': 0, 'extras': False}),
            encoding='utf-8',
        )
        excl_out = subprocess.run(
            [str(SCRIPTS / 'roster.sh'), '--json'],
            env=dict(env, REVIEW_COUNCIL_CONFIG=str(excl_cfg)),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(excl_out.returncode, 6, excl_out.stdout + excl_out.stderr)
        self.assertEqual(json.loads(excl_out.stdout).get('strict_class'), 'config')

        # Documented low/medium agy_effort works both with and without agy_models.
        for cfg_payload in (
            {'agy_models': ['latest-helium'], 'agy_effort': 'low',
             'min_labs': 1, 'claude_seats': 0, 'extras': False},
            {'agy_effort': 'low', 'min_labs': 1, 'claude_seats': 0, 'extras': False},
        ):
            eff_cfg = self.root / 'agy-effort-low.json'
            eff_cfg.write_text(json.dumps(cfg_payload), encoding='utf-8')
            eff_out = subprocess.run(
                [str(SCRIPTS / 'roster.sh'), '--json'],
                env=dict(env, REVIEW_COUNCIL_CONFIG=str(eff_cfg)),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(eff_out.returncode, 0, eff_out.stdout + eff_out.stderr)
            agy_rows = [s for s in json.loads(eff_out.stdout)['seats'] if s['adapter'] == 'agy']
            self.assertTrue(agy_rows)
            self.assertTrue(all(s['model'] == 'gemini-helium-low' and s['effort'] == 'low'
                                for s in agy_rows))

        # Invalid agy_effort without agy_models and off-host agy_effort both exit 6.
        bad_eff = self.root / 'agy-effort-bad.json'
        bad_eff.write_text(json.dumps({'agy_effort': 'bogus'}), encoding='utf-8')
        bad_out = subprocess.run(
            [str(SCRIPTS / 'roster.sh'), '--json'],
            env=dict(env, REVIEW_COUNCIL_CONFIG=str(bad_eff)),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_out.returncode, 6)
        self.assertEqual(json.loads(bad_out.stdout).get('strict_class'), 'config')

        low_only = self.root / 'agy-effort-low-only.json'
        low_only.write_text(json.dumps({'agy_effort': 'low'}), encoding='utf-8')
        off_eff = subprocess.run(
            [str(SCRIPTS / 'roster.sh'), '--json'],
            env=dict(env, REVIEW_COUNCIL_HOST='claude', REVIEW_COUNCIL_CONFIG=str(low_only)),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(off_eff.returncode, 6)

        # brief_line does not print agy x unavailable when panel_mode omits agy (4*luna / high).
        roster_mod = self.load_roster('agy')
        banner = roster_mod.brief_line(
            {'seats': [{'seat': 'codex-luna', 'lab': 'openai', 'adapter': 'codex',
                        'model': 'gpt-5.6-luna', 'effort': 'xhigh', 'extra': False}],
             'excluded': [], 'degraded': False},
            {'codex-luna': 'codex'},
        )
        self.assertNotIn('agy', banner)

    def test_workhorse_agy_chain_launch_and_toc_guard(self):
        wh_agy = self.load_workhorse('agy')
        self.assertEqual(
            wh_agy.order_for('agy'),
            ('helium', 'luna', 'sonnet', 'sol', 'neon', 'opus'),
        )
        rec = wh_agy.resolve_available(
            'agy',
            helium=('gemini-helium-high', 'high'),
            luna=('gpt-5.6-luna', 'high'),
            sonnet={'adapter': 'claude', 'model': 'sonnet', 'effort': 'high'},
            sol=('gpt-5.6-sol', 'high'),
            neon=('gemini-4-neon-high', 'high'),
            opus={'adapter': 'claude', 'model': 'opus', 'effort': 'high'},
        )
        self.assertEqual(rec['family'], 'helium')
        self.assertEqual(
            rec['available'],
            ['helium', 'luna', 'sonnet', 'sol', 'neon', 'opus'],
        )
        plan_spec = wh_agy.launch_spec(rec, 'plan', self.root, self.root,
                                       self.root / 'prompt.md')
        self.assertIn('--sandbox', plan_spec['argv'])
        self.assertTrue(any(arg.startswith('--print=Read ') for arg in plan_spec['argv']))
        impl_spec = wh_agy.launch_spec(rec, 'implement', self.root, self.root,
                                       self.root / 'prompt.md', cluster='C-01')
        self.assertIn('--dangerously-skip-permissions', impl_spec['argv'])
        with self.assertRaises(ValueError):
            wh_agy.launch_spec(rec, 'review', self.root, self.root,
                               self.root / 'prompt.md', out=self.root / 'out.json')

        # Off-agy host must refuse helium/neon workhorses and never run agy in _run_exec.
        for host in ('claude', 'codex', 'cursor', 'pi'):
            with self.assertRaises(ValueError, msg=host):
                wh_agy.resolve_available(host, helium=('gemini-helium-high', 'high'))
            with self.assertRaises(ValueError, msg=host):
                wh_agy.resolve_available(host, neon=('gemini-4-neon-high', 'high'))

        # Verify escalation sequence across sol -> neon -> opus on agy session.
        session = self.root / 'esc-session'
        session.mkdir()
        wh_agy.write_record(session / 'workhorse.json', rec)
        rows = [{'seat': 'codex-sol', 'adapter': 'codex', 'model': 'gpt-5.6-sol',
                 'effort': 'high', 'extra': False}]
        (session / 'roster.json').write_text(json.dumps({'seats': rows}), encoding='utf-8')
        cands = {
            'helium': {'adapter': 'agy', 'model': 'gemini-helium-high', 'effort': 'high', 'lab': 'google'},
            'luna': {'adapter': 'codex', 'model': 'gpt-5.6-luna', 'effort': 'high', 'lab': 'openai'},
            'sonnet': {'adapter': 'claude', 'model': 'sonnet', 'effort': 'high', 'lab': 'anthropic'},
            'sol': {'adapter': 'codex', 'model': 'gpt-5.6-sol', 'effort': 'high', 'lab': 'openai'},
            'neon': {'adapter': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'lab': 'google'},
            'opus': {'adapter': 'claude', 'model': 'opus', 'effort': 'high', 'lab': 'anthropic'},
        }
        chosen, existing = wh_agy.choose_escalation('agy', 'sol', rows, cands)
        self.assertFalse(existing)
        self.assertEqual((chosen['family'], chosen['adapter'], chosen['model']),
                         ('neon', 'agy', 'gemini-4-neon-high'))

        # Google ToC: _run_exec refuses running an agy spec without REVIEW_COUNCIL_HOST=agy.
        with patch.dict(os.environ, {'REVIEW_COUNCIL_HOST': 'claude'}, clear=False):
            plan_spec_out = dict(plan_spec, out=str(self.root / 'refused-plan.md'))
            self.assertEqual(wh_agy._run_exec(plan_spec_out), 1)
            esc_path = session / 'escalation.json'
            esc_path.write_text(json.dumps({
                'version': 1, 'family': 'helium', 'seat': 'escalate-helium',
                'lab': 'google', 'adapter': 'agy', 'model': 'gemini-helium-high',
                'effort': 'high', 'extra': False,
            }), encoding='utf-8')
            with self.assertRaises(ValueError):
                wh_agy.read_escalation(esc_path)
            with self.assertRaises(ValueError):
                wh_agy.escalate(session, 'codex-sol')
            with self.assertRaises(ValueError):
                wh_agy.advance(session)

        # Evidence replacement helpers refuse agy/helium/neon off REVIEW_COUNCIL_HOST=agy.
        ev = load('rev_evidence_under_test', SCRIPTS / 'rev-evidence.py')
        ev_sess = self.root / 'ev-session'
        ev_sess.mkdir()
        (ev_sess / 'workhorse.json').write_text(json.dumps(rec), encoding='utf-8')
        (ev_sess / 'panel-request.json').write_text(json.dumps({
            'version': 1, 'host': 'agy',
            'chain': ['helium', 'luna', 'sonnet', 'sol', 'neon', 'opus'],
        }), encoding='utf-8')
        repair_manifest = {
            'phase': 'repair',
            'assignments': {'escalate-neon': {'adapter': 'agy'}},
            'replacement_executor': {
                'seat': 'escalate-neon', 'family': 'neon', 'adapter': 'agy',
                'model': 'gemini-4-neon-high', 'effort': 'high', 'extra': False,
            },
        }
        with patch.dict(os.environ, {'REVIEW_COUNCIL_HOST': 'agy'}, clear=False):
            self.assertEqual(
                ev.session_chain(ev_sess),
                ('helium', 'luna', 'sonnet', 'sol', 'neon', 'opus'),
            )
            self.assertEqual(ev.replacement_executor_row(repair_manifest)['family'], 'neon')
        with patch.dict(os.environ, {'REVIEW_COUNCIL_HOST': 'claude'}, clear=False):
            self.assertEqual(ev.session_chain(ev_sess), ('luna', 'sonnet', 'sol', 'opus'))
            with self.assertRaises(ValueError):
                ev.replacement_executor_row(repair_manifest)

    def test_agy_helium_unversioned_sorting_and_retired_hydrogen_rejected(self):
        roster_mod = self.load_roster('agy')
        catalog_text = (
            'gemini-helium-xhigh     Gemini Helium (XHigh)\n'
            'gemini-helium-high      Gemini Helium (High)\n'
            'gemini-4-neon-xhigh     Gemini Neon (XHigh)\n'
            'gemini-5-helium-xhigh   Gemini 5 Helium (XHigh)\n'
        )
        listed = roster_mod.parse_agy_models(catalog_text)
        self.assertEqual(
            roster_mod.select_agy_model(listed, 'helium', 'xhigh'),
            ('gemini-5-helium-xhigh', 'xhigh'),
        )
        unversioned = roster_mod.parse_agy_models(
            'gemini-helium-xhigh  Gemini Helium (XHigh)\n'
            'gemini-helium-high   Gemini Helium (High)\n'
            'gemini-4-neon-xhigh  Gemini Neon (XHigh)\n'
        )
        self.assertEqual(
            roster_mod.select_agy_model(unversioned, 'helium', 'xhigh'),
            ('gemini-helium-xhigh', 'xhigh'),
        )
        self.assertEqual(
            roster_mod.select_agy_model(unversioned, 'neon', 'xhigh'),
            ('gemini-4-neon-xhigh', 'xhigh'),
        )
        # Retired hydrogen selectors and slugs are rejected as config errors.
        pr = load('panel_request_retired', LIB / 'panel_request.py')
        self.assertIsNone(pr.parse_panel_request('4*hydrogen'))
        for bad in ('latest-hydrogen', 'gemini-4-hydrogen-xhigh'):
            _, err, cause = roster_mod.resolve_agy_config({'agy_models': [bad]}, (unversioned, None))
            self.assertEqual(cause, 'config', bad)
            self.assertTrue(err, bad)
        wh = self.load_workhorse('agy')
        with self.assertRaises(ValueError):
            wh.validate_record({
                'version': 1, 'host': 'agy', 'family': 'hydrogen',
                'available': ['hydrogen'], 'reason': 'host agy; selected hydrogen',
                'lab': 'google', 'seat': 'workhorse', 'adapter': 'agy',
                'model': 'gemini-4-hydrogen-high', 'effort': 'high',
            })

    def test_seat_adapter_read_audit_and_usage_end_to_end(self):
        usage = load('usage_under_test', LIB / 'usage.py')
        repo = self.root / 'repo'
        repo.mkdir()
        session = self.root / 'session'
        session.mkdir()
        target_file = repo / 'hello.txt'
        target_file.write_bytes(b'line one\nline two\n')
        prompt = session / 'r1-agy-1.prompt.md'
        # >130 KiB prompt verifies stdin stream-json delivery avoids Linux MAX_ARG_STRLEN E2BIG.
        large_pad = 'x' * (135 * 1024)
        prompt.write_text(f'Review this repo.\n{large_pad}\n', encoding='utf-8')
        roster = {
            'seats': [{
                'seat': 'agy-1', 'lab': 'google', 'adapter': 'agy',
                'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False,
            }]
        }
        (session / 'roster.json').write_text(json.dumps(roster), encoding='utf-8')

        findings = {
            'summary': 'No actionable issues found.',
            'findings': [],
        }
        stream_events = [
            {'event': 'init', 'init': {'model': 'gemini-helium-xhigh'}},
            {'event': 'step_update', 'step_update': {
                'step_type': 'tool', 'step_index': 2, 'state': 'ACTIVE',
                'tool_name': 'run_command',
                'tool_info': {'name': 'run_command',
                              'parameters': {'CommandLine': f"sed -n '1,2p' {target_file}"}},
            }},
            {'event': 'step_update', 'step_update': {
                'step_type': 'tool', 'step_index': 2, 'state': 'DONE',
                'tool_name': 'run_command',
                'tool_info': {
                    'name': 'run_command',
                    'parameters': {'CommandLine': f"sed -n '1,2p' {target_file}"},
                    'output': 'Created At: 2026-11-23T00:00:00Z\nCompleted At: 2026-11-23T00:00:01Z\nCommand exited with code 0.\n\nCommand output:\nline one\r\nline two\r\n',
                },
            }},
            {'event': 'result', 'result': {
                'status': 'SUCCESS',
                'structured_output': findings,
                'num_turns': 1,
                'usage': {
                    'input_tokens': 1200,
                    'output_tokens': 80,
                    'thinking_tokens': 30,
                    'cache_read_tokens': 400,
                    'total_tokens': 1280,
                },
            }},
        ]
        bindir = self.root / 'seat-bin'
        bindir.mkdir()
        events_json = self.root / 'events.json'
        events_json.write_text('\n'.join(json.dumps(ev) for ev in stream_events) + '\n', encoding='utf-8')
        captured_argv = self.root / 'agy-argv.txt'
        captured_stdin = self.root / 'agy-stdin.jsonl'
        fake_agy = bindir / 'agy'
        fake_agy.write_text(
            '#!/bin/bash\n'
            f'printf "%s\\n" "$@" > "{captured_argv}"\n'
            f'cat > "{captured_stdin}"\n'
            f'cat "{events_json}"\n',
            encoding='utf-8',
        )
        fake_agy.chmod(0o755)

        seat_env = dict(
            self.clean_env,
            PATH=str(bindir) + os.pathsep + os.environ.get('PATH', ''),
            REVIEW_COUNCIL_HOST='agy',
        )
        run = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '1', str(prompt)],
            cwd=repo, env=seat_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        argv_lines = captured_argv.read_text(encoding='utf-8').splitlines()
        self.assertIn('--input-format', argv_lines)
        self.assertIn('stream-json', argv_lines)
        self.assertFalse(any(a.startswith('--print') for a in argv_lines))
        stdin_doc = json.loads(captured_stdin.read_text(encoding='utf-8').strip())
        self.assertEqual(stdin_doc['event'], 'user')
        self.assertEqual(stdin_doc['message']['content'], prompt.read_text(encoding='utf-8'))
        self.assertEqual((session / 'r1-agy-1.exit').read_text().strip(), '0')
        self.assertEqual(json.loads((session / 'r1-agy-1.json').read_text()), findings)
        self.assertIn('tool_call run_command:', (session / 'r1-agy-1.log').read_text())

        audit_doc = json.loads((session / 'r1-agy-1.read-audit.json').read_text())
        self.assertEqual(audit_doc['status'], 'valid')

        # Verify read audit handles CRLF repository files and leaves non-run_command outputs raw.
        rra = load('review_read_audit_under_test', LIB / 'review-read-audit.py')
        calls = rra.extract_calls('agy', stream_events[1])
        self.assertEqual(calls[0][1], 'run_command')
        self.assertEqual(calls[0][2]['command'], f"sed -n '1,2p' {target_file}")
        outputs = rra.extract_outputs('agy', stream_events[2])
        self.assertEqual(outputs[0][0], calls[0][0])
        self.assertTrue(outputs[0][1])
        self.assertEqual(outputs[0][2].encode('utf-8'), target_file.read_bytes())

        crlf_file = repo / 'crlf.ts'
        crlf_file.write_bytes(b'const a = 1;\r\nconst b = 2;\r\n')
        self.assertTrue(rra.delivered_matches(
            'agy', 'run_command', outputs[0][2], crlf_file, 1, 2) is False)
        self.assertTrue(rra.delivered_matches(
            'agy', 'run_command', 'const a = 1;\nconst b = 2;\n', crlf_file, 1, 2))
        self.assertFalse(rra.delivered_matches(
            'codex', 'command_execution', 'const a = 1;\nconst b = 2;\n', crlf_file, 1, 2))
        raw_non_cmd = rra.extract_outputs('agy', {'event': 'step_update', 'step_update': {
            'step_type': 'tool', 'step_index': 9, 'state': 'DONE',
            'tool_info': {'name': 'custom_tool', 'output': 'a\r\nb\r\n'},
        }})
        self.assertEqual(raw_non_cmd[0][2], 'a\r\nb\r\n')

        # Verify stream-summary tolerates non-object nested fields on agy events.
        malformed_out = self.root / 'malformed-out.json'
        sum_proc = subprocess.run(
            ['python3', str(LIB / 'stream-summary.py'), 'agy', str(malformed_out)],
            input='\n'.join([
                json.dumps({'event': 'init', 'init': 'bad'}),
                json.dumps({'event': 'step_update', 'step_update': []}),
                json.dumps({'event': 'step_update', 'step_update': {
                    'step_type': 'tool', 'state': 'ACTIVE', 'tool_info': 'bad',
                }}),
                json.dumps({'event': 'result', 'result': []}),
            ]) + '\n',
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(sum_proc.returncode, 0, sum_proc.stderr)

        # Verify stack.sh refuses REVIEW_COUNCIL_HOST=agy in a repo checkout without an agy skill.
        stack_repo = self.root / 'stack-repo'
        stack_repo.mkdir()
        subprocess.run(['git', '-C', str(stack_repo), 'init', '-q'], check=True)
        subprocess.run(['git', '-C', str(stack_repo), 'config', 'user.email', 'test@example.invalid'], check=True)
        subprocess.run(['git', '-C', str(stack_repo), 'config', 'user.name', 'Test'], check=True)
        (stack_repo / 'f.txt').write_text('one\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(stack_repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(stack_repo), 'commit', '-qm', 'init'], check=True)
        stack_cfg = self.root / 'stack-config.sh'
        stack_cfg.write_text(
            'PASSES=1\nMAX_ATTEMPTS=1\n'
            f'legs() {{ run_leg "{stack_repo}" 1 leg1 "check"; }}\n',
            encoding='utf-8',
        )
        agy_roster_bin = self.root / 'stack-agy-bin'
        agy_roster_bin.mkdir()
        (agy_roster_bin / 'agy').write_text(
            '#!/bin/bash\n'
            '[ "${1:-}" = models ] && { printf "gemini-helium-xhigh  H\\n"; exit 0; }\n'
            'echo "1.5.15"\n',
            encoding='utf-8',
        )
        (agy_roster_bin / 'agy').chmod(0o755)
        agy_cfg = self.root / 'stack-agy-cfg.json'
        agy_cfg.write_text(json.dumps({'min_labs': 1, 'claude_seats': 0, 'extras': False}), encoding='utf-8')
        stack_env = dict(
            self.clean_env,
            PATH=str(agy_roster_bin) + ':/usr/bin:/bin',
            REVIEW_COUNCIL_HOST='agy',
            REVIEW_COUNCIL_CONFIG=str(agy_cfg),
            REV_STACK_FOREGROUND='1',
            ROOT=str(self.root / 'stack-root'),
            LOG=str(self.root / 'stack.log'),
        )
        stack_res = subprocess.run(
            [str(SCRIPTS / 'stack.sh'), str(stack_cfg)],
            cwd=repo, env=stack_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(stack_res.returncode, 0)
        self.assertIn('missing Antigravity rev skill', stack_res.stdout + stack_res.stderr)

        # Verify usage extraction from agy stream.
        item, _msgs, _ids, invalid = usage.read_stream(session / 'r1-agy-1.stream.ndjson', 'agy')
        self.assertEqual(invalid, [])
        self.assertEqual(item['provider'], 'agy')
        self.assertEqual(item['input_tokens'], 1200)
        self.assertEqual(item['output_tokens'], 80)
        self.assertEqual(item['reasoning_output_tokens'], 30)
        self.assertEqual(item['cache_read_input_tokens'], 400)

        # Google ToC check: running an agy seat off agy host is refused.
        refused = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '2', str(prompt)],
            cwd=repo, env=dict(seat_env, REVIEW_COUNCIL_HOST='claude'),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn('REVIEW_COUNCIL_HOST=agy', refused.stderr)

    def _init_git_repo(self, repo_dir):
        repo_dir.mkdir(parents=True, exist_ok=True)
        for cmd in (
            ['init', '-q'],
            ['config', 'user.name', 'Test'],
            ['config', 'user.email', 'test@example.invalid'],
            ['config', 'commit.gpgsign', 'false'],
            ['config', 'core.hooksPath', str(self.root / 'no-hooks')],
        ):
            subprocess.run(['git', '-C', str(repo_dir), *cmd], check=True)

    def _prepare_evidence_fixture(self, name, seats, *, patch_bytes_target=20000,
                                  patch_chunks_mode='auto', short_lines=False, session_dir=None):
        repo = self.root / (name + '-repo')
        session = Path(session_dir) if session_dir is not None else (self.root / (name + '-session'))
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()

        # Build a large changed file (~patch_bytes_target) with an unchanged >10 KiB declaration
        # body on fn00 (so it cannot be patch-proven and produces required source segments) plus
        # callers whose windows exceed 8 KiB so source-context shards pack up to the 8 KiB cap.
        decls = []
        if short_lines:
            # 80 modified lines -> ~167 diff lines (1 window <= 240 lines) and ~12 KiB bytes
            # (~13.6 KiB visible): >8 KiB triggers chunks for agy, <=30 KiB stays windows for codex.
            decls.append('def fn00():\n' + ''.join(
                f'    v{i:02d} = "val_{i:02d}_{"x" * 58}"\n' for i in range(80)
            ) + '    return v00\n')
        else:
            fn0_lines = ['def fn00():'] + [
                f'    _u{i:02d} = "{"u" * 190}"' for i in range(52)
            ] + ['    return "old"']
            decls.append('\n'.join(fn0_lines) + '\n')
            for i in range(1, 7):
                decls.append(f'def fn{i:02d}():\n    return "{"a" * (max(100, patch_bytes_target // 6))}"\n')
        (repo / 'src/lib.py').write_text('\n'.join(decls), encoding='utf-8')
        # Add callers whose 5-line call-site windows total > 8 KiB.
        for i in range(6):
            pad = 'c' * 1900
            (repo / f'src/caller{i}.py').write_text(
                f'from src.lib import fn00\n'
                f'def caller{i}():\n    _pad = "{pad}"\n    return fn00()\n',
                encoding='utf-8',
            )

        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        # Modify lib.py so its diff exceeds patch_bytes_target while keeping fn00's body unchanged.
        if short_lines:
            updated = '\n'.join(decls).replace('"val_', '"new_')
        else:
            updated_decls = [decls[0].replace('    return "old"', '    return "new"')]
            for i in range(1, 7):
                updated_decls.append(
                    f'def fn{i:02d}():\n    return "{"z" * (max(100, patch_bytes_target // 6))}"\n'
                )
            updated = '\n'.join(updated_decls)
        (repo / 'src/lib.py').write_text(updated, encoding='utf-8')

        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('src/lib.py\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        (session / 'roster.json').write_text(json.dumps({'seats': seats}), encoding='utf-8')

        env = dict(
            self.clean_env,
            REV_PATCH_CHUNKS=patch_chunks_mode,
            REV_SOURCE_CONTEXT='1',
        )
        prep = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(session), '1', '--phase', 'discovery', '--full-seat', seats[0]['seat']],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)
        ev = load('rev_evidence_agy_cap', SCRIPTS / 'rev-evidence.py')
        manifest_path = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(manifest_path.read_text(encoding='utf-8')))
        return ev, repo, session, manifest_path, manifest, env

    def test_agy_evidence_artifacts_capped_at_8kib_and_mixed_panel_isolated(self):
        # 1) Pure agy panel with >16 KiB patch, >10 KiB source context, and >10 KiB required range.
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        ev, repo, session, manifest_path, manifest, _ = self._prepare_evidence_fixture(
            'agy-only', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        ev.validated_manifest(manifest_path, fresh=True)
        assignment = manifest['assignments']['agy-1']
        self.assertEqual(assignment['patch_read_mode'], 'chunks')
        patch_set = manifest['patch_sets'][assignment['patch_set']]
        self.assertGreater(len(patch_set['chunks']), 2)
        reconstructed = b''
        for chunk in patch_set['chunks']:
            self.assertLessEqual(chunk['bytes'], 8192)
            self.assertLessEqual(chunk['predicted_visible_bytes'], 8192)
            reconstructed += (session / chunk['artifact']).read_bytes()
        self.assertEqual(reconstructed, Path(assignment['patch']).read_bytes())

        ctx = manifest['source_context']['seats']['agy-1']
        self.assertEqual(manifest['source_context']['max_shard_bytes'], 16384)
        self.assertTrue(ctx['shards'])
        for shard in ctx['shards']:
            self.assertLessEqual(shard['bytes'], 8192)
            self.assertLessEqual(shard['predicted_visible_bytes'], 8192)
        segmented = [row for row in ctx['required_source_ranges'] if row['segments']]
        self.assertTrue(segmented)
        for row in segmented:
            for seg in row['segments']:
                self.assertLessEqual(seg['predicted_visible_bytes'], 8192)

        # 2) Mixed panel (agy + codex) on the same patch keeps distinct patch_sets and validates.
        mixed_seats = [
            {'seat': 'agy-1', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
            {'seat': 'codex-luna', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-5.6-luna', 'effort': 'xhigh', 'extra': False},
            {'seat': 'agy-2', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
        ]
        ev_mix, _repo_m, sess_m, mpath_m, man_mix, _ = self._prepare_evidence_fixture(
            'mixed', mixed_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        ev_mix.validated_manifest(mpath_m, fresh=True)
        agy_set_id = man_mix['assignments']['agy-1']['patch_set']
        codex_set_id = man_mix['assignments']['codex-luna']['patch_set']
        self.assertNotEqual(agy_set_id, codex_set_id)
        for chunk in man_mix['patch_sets'][agy_set_id]['chunks']:
            self.assertLessEqual(chunk['predicted_visible_bytes'], 8192)
        self.assertTrue(any(
            chunk['bytes'] > 8192 for chunk in man_mix['patch_sets'][codex_set_id]['chunks']
        ))

        # Validation must reject a mixed-adapter patch set or oversized agy shard.
        bad_mix = json.loads(mpath_m.read_text(encoding='utf-8'))
        for agy_seat in ('agy-1', 'agy-2'):
            bad_mix['assignments'][agy_seat]['patch_set'] = codex_set_id
            bad_mix['assignments'][agy_seat]['patch_read_mode'] = (
                man_mix['patch_sets'][codex_set_id]['read_mode']
            )
        with self.assertRaisesRegex(ValueError, 'incompatible adapter limits'):
            ev_mix.validate_patch_sets(sess_m, bad_mix, set())

        bad_shard = ev_mix.expand_manifest(json.loads(mpath_m.read_text(encoding='utf-8')))
        bad_shard['source_context']['seats']['agy-1']['shards'][0]['predicted_visible_bytes'] = 9000
        bad_evidence = json.loads((sess_m / 'r1-evidence.json').read_text(encoding='utf-8'))
        bad_evidence['source_context'] = bad_shard['source_context']
        with self.assertRaisesRegex(ValueError, 'shard bounds'):
            ev_mix.validate_source_context(sess_m, bad_shard, bad_evidence)

    def test_agy_auto_patch_mode_switches_to_chunks_past_8kib_window(self):
        # ~12 KiB in <240 short lines: agy switches to chunks, codex stays in windows.
        seats = [
            {'seat': 'agy-1', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
            {'seat': 'codex-luna', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-5.6-luna', 'effort': 'xhigh', 'extra': False},
            {'seat': 'agy-2', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
        ]
        ev, _repo, _session, mpath, manifest, _ = self._prepare_evidence_fixture(
            'auto-mode', seats, patch_chunks_mode='auto', short_lines=True,
        )
        ev.validated_manifest(mpath, fresh=True)
        self.assertEqual(manifest['assignments']['agy-1']['patch_read_mode'], 'chunks')
        self.assertEqual(manifest['assignments']['codex-luna']['patch_read_mode'], 'windows')

    def test_agy_read_audit_valid_under_10kib_run_command_truncation(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'e2e-trunc', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        prompt_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check truncation cap',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_out.returncode, 0, prompt_out.stdout + prompt_out.stderr)
        prompt_path = session / 'r1-agy-1.prompt.md'
        self.assertIn('below ~8 KiB', prompt_path.read_text(encoding='utf-8'))

        # Simulate agy run_command truncating any formatted output over 10,240 bytes.
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        run = self._run_fake_agy_seat(
            'e2e', repo, session, prompt_path, 'agy-1',
            pre_cmds + idx_cmds + post_cmds, simulate_truncation=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        audit = json.loads((session / 'r1-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['status'], 'valid', audit)

    def _prepare_nav_overflow_fixture(self, name, seats, *, caller_count=14, include_crlf=False):
        repo = self.root / (name + '-repo')
        session = self.root / (name + '-session')
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()
        (repo / 'tests').mkdir()

        fn0_lines = ['def fn00():'] + [
            f'    _u{i:02d} = "{"u" * 190}"' for i in range(52)
        ] + ['    return "old"']
        decls = ['\n'.join(fn0_lines) + '\n']
        for i in range(1, 12):
            decls.append(
                f'def fn{i:02d}_{"n" * 40}():\n    return "{"a" * 300}"\n'
            )
        (repo / 'src/lib.py').write_text('\n'.join(decls), encoding='utf-8')
        for i in range(caller_count):
            (repo / f'src/caller_{i:02d}_{"c" * 32}.py').write_text(
                f'from src.lib import fn00\n'
                f'def caller_{i:02d}():\n    _pad = "{"c" * 1900}"\n    return fn00()\n',
                encoding='utf-8',
            )
        for i in range(12):
            (repo / f'tests/test_nav_{i:02d}_{"t" * 32}.py').write_text(
                f'from src.lib import fn00\n'
                f'def test_nav_{i:02d}():\n    assert fn00() is not None\n',
                encoding='utf-8',
            )
        scripts = {f'test:gate:{i:02d}': f'echo {"g" * 420}' for i in range(12)}
        (repo / 'package.json').write_text(json.dumps({'scripts': scripts}, indent=2) + '\n',
                                           encoding='utf-8')
        if include_crlf:
            (repo / 'src/crlf_ref.py').write_bytes(
                b'def crlf_helper():\r\n    return "crlf-ok"\r\n'
            )

        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        updated_decls = [decls[0].replace('    return "old"', '    return "new"')]
        for i in range(1, 12):
            updated_decls.append(
                f'def fn{i:02d}_{"n" * 40}():\n    return "{"z" * 300}"\n'
            )
        (repo / 'src/lib.py').write_text('\n'.join(updated_decls), encoding='utf-8')
        if include_crlf:
            (repo / 'src/crlf_ref.py').write_bytes(
                b'def crlf_helper():\r\n    return "crlf-updated"\r\n'
            )

        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        changed_files = 'src/lib.py\nsrc/crlf_ref.py\n' if include_crlf else 'src/lib.py\n'
        (session / 'files.txt').write_text(changed_files, encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        (session / 'roster.json').write_text(json.dumps({'seats': seats}), encoding='utf-8')

        env = dict(self.clean_env, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='1')
        prep = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(session), '1', '--phase', 'discovery', '--full-seat', seats[0]['seat']],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)
        ev = load('rev_evidence_nav_cap', SCRIPTS / 'rev-evidence.py')
        manifest_path = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(manifest_path.read_text(encoding='utf-8')))
        return ev, repo, session, manifest_path, manifest, env

    def _build_seat_read_commands(self, session, manifest, seat, *, index_cmds=None):
        ctx = manifest['source_context']['seats'][seat]
        patch_set = manifest['patch_sets'][manifest['assignments'][seat]['patch_set']]
        if patch_set['read_mode'] == 'chunks':
            patch_cmds = [
                f'cat -- {shlex.quote(str(session / c["artifact"]))}'
                for c in patch_set['chunks']
            ]
        else:
            lines = manifest['assignments'][seat]['patch_lines']
            patch_path = manifest['assignments'][seat]['patch']
            patch_cmds = []
            start = 1
            while start <= lines:
                end = min(lines, start + 239)
                patch_cmds.append(f"sed -n '{start},{end}p' {shlex.quote(patch_path)}")
                start = end + 1
        packet_cmds = [f'cat -- {shlex.quote(str(session / s["artifact"]))}' for s in ctx['shards']]
        seg_cmds = [
            f'cat -- {shlex.quote(str(session / seg["artifact"]))}'
            for row in ctx['required_source_ranges'] for seg in row['segments']
        ]
        evidence_md = session / 'r1-evidence.md'
        if index_cmds is None:
            index_cmds = [f'cat -- {shlex.quote(str(evidence_md))}']
        target_cmds = []
        if ctx['source_read_required']:
            target = (manifest.get('task_capacity', {}).get('seats', {})
                      .get(seat, {}).get('repository_source_target'))
            if target is not None:
                start = target['line_start']
                while start <= target['line_end']:
                    end = min(target['line_end'], start + 29)
                    target_cmds.append(f"sed -n '{start},{end}p' {shlex.quote(target['path'])}")
                    start = end + 1
            else:
                target_cmds.append("sed -n '1,20p' 'src/lib.py'")
        return patch_cmds + packet_cmds + seg_cmds, index_cmds, target_cmds

    def _build_fake_agy_events(self, repo, read_cmds, *, simulate_truncation=False,
                               output_transform=None):
        events = [{'event': 'init', 'init': {'model': 'gemini-helium-xhigh'}}]
        for idx, cmd in enumerate(read_cmds, 1):
            events.append({'event': 'step_update', 'step_update': {
                'step_type': 'tool', 'step_index': idx, 'state': 'ACTIVE',
                'tool_name': 'run_command',
                'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': cmd}},
            }})
            raw_out = subprocess.run(
                cmd, shell=True, cwd=repo, capture_output=True, check=True,
            ).stdout.decode('utf-8', errors='replace')
            formatted = re.sub(
                r'(?<!\r)\n',
                '\r\n',
                'Created At: 2026-11-23T00:00:00Z\n'
                'Completed At: 2026-11-23T00:00:01Z\n'
                'Command exited with code 0.\n\n'
                f'Command output:\n{raw_out}',
            )
            if output_transform is not None:
                formatted = output_transform(idx, cmd, formatted)
            if simulate_truncation and len(formatted.encode('utf-8')) > 10240:
                formatted = (
                    "The tool's output was truncated due to being too long.\n"
                    + formatted[:500]
                )
            events.append({'event': 'step_update', 'step_update': {
                'step_type': 'tool', 'step_index': idx, 'state': 'DONE',
                'tool_name': 'run_command',
                'tool_info': {
                    'name': 'run_command',
                    'parameters': {'CommandLine': cmd},
                    'output': formatted,
                },
            }})
        events.append({'event': 'result', 'result': {
            'status': 'SUCCESS',
            'structured_output': {'summary': 'No actionable issues found.', 'findings': []},
            'num_turns': len(read_cmds),
            'usage': {'input_tokens': 1000, 'output_tokens': 50, 'total_tokens': 1050},
        }})
        return events

    def _run_fake_agy_seat(self, name, repo, session, prompt_path, seat, read_cmds,
                           *, simulate_truncation=False, output_transform=None):
        events = self._build_fake_agy_events(
            repo, read_cmds, simulate_truncation=simulate_truncation,
            output_transform=output_transform,
        )
        bindir = self.root / f'{name}-bin'
        bindir.mkdir(exist_ok=True)
        ev_file = self.root / f'{name}-events.jsonl'
        ev_file.write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
        fake_agy = bindir / 'agy'
        fake_agy.write_text(f'#!/bin/bash\ncat >/dev/null\ncat "{ev_file}"\n', encoding='utf-8')
        fake_agy.chmod(0o755)
        seat_env = dict(
            self.clean_env,
            PATH=str(bindir) + os.pathsep + os.environ.get('PATH', ''),
            REVIEW_COUNCIL_HOST='agy',
        )
        return subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), seat, str(session), '1', str(prompt_path)],
            cwd=repo, env=seat_env, capture_output=True, text=True, check=False, timeout=60,
        )

    def _audit_fake_agy_stream(self, rra, tag, repo, session, prompt_path, seat, result_file,
                               read_cmds, *, simulate_truncation=False, output_transform=None):
        events = self._build_fake_agy_events(
            repo, read_cmds, simulate_truncation=simulate_truncation,
            output_transform=output_transform,
        )
        stream = self.root / f'{tag}.ndjson'
        stream.write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
        doc, _ = rra.assessed(types.SimpleNamespace(
            adapter='agy', raw=str(stream), prompt=str(prompt_path),
            root=str(repo), session=str(session), deps=None, seat=seat,
            result=str(result_file), out=str(self.root / f'{tag}-audit.json'),
        ))
        return doc, {r['code'] for r in doc['violations'] + doc['advisories']}

    def test_agy_navigation_index_capped_at_8kib_and_non_agy_keeps_16kib(self):
        codex_seats = [
            {'seat': f'codex-{i}', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-5.6-luna', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        ev_c, _repo_c, sess_c, mpath_c, _man_c, _env_c = self._prepare_nav_overflow_fixture(
            'nav-codex', codex_seats,
        )
        ev_c.validated_manifest(mpath_c, fresh=True)
        codex_index = (sess_c / 'r1-evidence.md').read_bytes()
        self.assertGreater(len(codex_index), 10240)
        self.assertLessEqual(len(codex_index), 16384)

        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        ev_a, repo_a, sess_a, mpath_a, man_a, env_a = self._prepare_nav_overflow_fixture(
            'nav-agy', agy_seats,
        )
        ev_a.validated_manifest(mpath_a, fresh=True)
        agy_index = (sess_a / 'r1-evidence.md').read_bytes()
        self.assertLessEqual(len(agy_index), 8192)
        agy_text = agy_index.decode('utf-8')
        for heading in (
            'Symbols:', 'Call Sites:', 'Related Tests:',
            'Unresolved or aliased imports:', 'Gates:', 'Instructions:',
        ):
            self.assertIn(heading, agy_text)
        self.assertEqual(agy_text.count('Omitted:'), 6)
        self.assertEqual(agy_text.count('complete list SHA-256:'), 6)
        self.assertIn('Lexical navigation only; open source to prove findings.', agy_text)

        mixed_seats = [
            {'seat': 'agy-1', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
            {'seat': 'codex-luna', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-5.6-luna', 'effort': 'xhigh', 'extra': False},
            {'seat': 'agy-2', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
        ]
        ev_m, _repo_m, sess_m, mpath_m, _man_m, _env_m = self._prepare_nav_overflow_fixture(
            'nav-mixed', mixed_seats,
        )
        ev_m.validated_manifest(mpath_m, fresh=True)
        self.assertLessEqual(len((sess_m / 'r1-evidence.md').read_bytes()), 8192)

        # Simulated 10,240-byte run_command truncation passes end-to-end on the capped agy index.
        prompt_res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(sess_a), '1', 'agy-1',
             man_a['assignments']['agy-1']['bundle'], 'check nav cap',
             '--evidence', str(mpath_a)],
            env=env_a, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_res.returncode, 0, prompt_res.stdout + prompt_res.stderr)
        prompt_path = sess_a / 'r1-agy-1.prompt.md'
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(sess_a, man_a, 'agy-1')
        run = self._run_fake_agy_seat(
            'nav-agy', repo_a, sess_a, prompt_path, 'agy-1',
            pre_cmds + idx_cmds + post_cmds, simulate_truncation=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        audit = json.loads((sess_a / 'r1-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['status'], 'valid', audit)

        # Fixed metadata alone exceeding the 8 KiB agy cap must fail closed.
        oversized = {
            section: [] for section in (
                'symbols', 'call_sites', 'related_tests',
                'unresolved_imports', 'gates', 'instructions',
            )
        }
        oversized['limitations'] = ['x' * 8500]
        with self.assertRaisesRegex(ValueError, 'navigation packet exceeds byte limit'):
            ev_a.markdown(oversized, total_limit=ev_a.AGY_NAVIGATION_TOTAL_LIMIT)

    def test_agy_pty_crcrlf_line_endings_pass_byte_exact_audit(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_nav_overflow_fixture(
            'crcrlf', agy_seats, include_crlf=True,
        )
        prompt_res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check pty crcrlf',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_res.returncode, 0, prompt_res.stdout + prompt_res.stderr)
        prompt_path = session / 'r1-agy-1.prompt.md'
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        crlf_read = ["sed -n '1,5p' 'src/crlf_ref.py'"]
        all_cmds = pre_cmds + idx_cmds + post_cmds + crlf_read

        def inject_pty_crcrlf(_idx, cmd, formatted):
            # Replace wrapper and body CRLFs with \r\r\n and \r\r\r\n like macOS PTY capture.
            out = formatted.replace('code 0.\r\n\r\nCommand output:\r\n',
                                    'code 0.\r\r\n\r\r\nCommand output:\r\r\n', 1)
            lines = out.split('\r\n')
            if len(lines) > 6:
                lines[5] = lines[5] + '\r'
                lines[6] = lines[6] + '\r\r'
            if 'crlf_ref.py' in cmd and len(lines) > 7:
                # Mix \r\n and \r\r\n inside a CRLF source file.
                return '\r\n'.join(lines[:-1]) + '\r\r\n'
            return '\r\n'.join(lines)

        run = self._run_fake_agy_seat(
            'crcrlf', repo, session, prompt_path, 'agy-1',
            all_cmds, output_transform=inject_pty_crcrlf,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        audit = json.loads((session / 'r1-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['status'], 'valid', audit)
        self.assertEqual(audit['violations'], [])
        self.assertEqual(audit['advisories'], [])

        # Negative checks: a lone mid-line \r or altered source byte must fail mismatch checks.
        rra = load('rra_crcrlf', LIB / 'review-read-audit.py')
        ev_file = self.root / 'crcrlf-events.jsonl'
        base_events = [json.loads(line) for line in ev_file.read_text(encoding='utf-8').splitlines()]

        bad_patch_events = json.loads(json.dumps(base_events))
        for ev in bad_patch_events:
            su = ev.get('step_update')
            if isinstance(su, dict) and su.get('state') == 'DONE' and su.get('step_index') == 1:
                head_sep = 'Command output:\r\r\n'
                header, body = su['tool_info']['output'].split(head_sep, 1)
                su['tool_info']['output'] = header + head_sep + body.replace('\n', '\rmidline\n', 1)
        bad_patch_stream = self.root / 'bad-patch.ndjson'
        bad_patch_stream.write_text(
            '\n'.join(json.dumps(e) for e in bad_patch_events) + '\n', encoding='utf-8',
        )
        res_patch, _ = rra.assessed(types.SimpleNamespace(
            adapter='agy', raw=str(bad_patch_stream), prompt=str(prompt_path),
            root=str(repo), session=str(session), deps=None, seat='agy-1',
            result=str(session / 'r1-agy-1.json'), out=str(self.root / 'bad-patch-audit.json'),
        ))
        self.assertIn('assigned-patch-output-mismatch',
                      {r['code'] for r in res_patch['violations']})

        bad_src_events = json.loads(json.dumps(base_events))
        for ev in bad_src_events:
            su = ev.get('step_update')
            if (isinstance(su, dict) and su.get('state') == 'DONE'
                    and 'crlf_ref.py' in (su.get('tool_info') or {}).get('parameters', {}).get('CommandLine', '')):
                su['tool_info']['output'] = su['tool_info']['output'].replace(
                    'crlf-updated', 'crlf-tamperd',
                )
        bad_src_stream = self.root / 'bad-src.ndjson'
        bad_src_stream.write_text(
            '\n'.join(json.dumps(e) for e in bad_src_events) + '\n', encoding='utf-8',
        )
        res_src, _ = rra.assessed(types.SimpleNamespace(
            adapter='agy', raw=str(bad_src_stream), prompt=str(prompt_path),
            root=str(repo), session=str(session), deps=None, seat='agy-1',
            result=str(session / 'r1-agy-1.json'), out=str(self.root / 'bad-src-audit.json'),
        ))
        self.assertIn('source-output-mismatch',
                      {r['code'] for r in res_src['violations'] + res_src['advisories']})

    def test_agy_multi_window_evidence_index_reads_credit_post_index_source_after_completion(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_nav_overflow_fixture(
            'multi-idx', agy_seats,
        )
        ctx = manifest['source_context']['seats']['agy-1']
        self.assertTrue(ctx['source_read_required'])
        self.assertIsNotNone(
            manifest['task_capacity']['seats']['agy-1']['repository_source_target'],
        )
        prompt_res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check multi-window index',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_res.returncode, 0, prompt_res.stdout + prompt_res.stderr)
        prompt_path = session / 'r1-agy-1.prompt.md'
        result_file = session / 'r1-agy-1.json'
        result_file.write_text(
            json.dumps({'summary': 'No actionable issues found.', 'findings': []}),
            encoding='utf-8',
        )

        ev_path = session / 'r1-evidence.md'
        total_lines = len(ev_path.read_bytes().splitlines())
        self.assertGreaterEqual(total_lines, 30)
        q_ev = shlex.quote(str(ev_path))
        mid = total_lines // 3
        mid2 = (2 * total_lines) // 3
        pre_cmds, _cat_idx, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')

        rra = load('rra_multi_idx', LIB / 'review-read-audit.py')

        def audit_cmds(tag, cmds, *, force_cat_truncated=False, inject_crcrlf_on=None,
                       corrupt_cmd=None):
            def transform(_idx, cmd, formatted):
                if force_cat_truncated and cmd.startswith('cat -- ') and 'evidence.md' in cmd:
                    return (
                        "The tool's output was truncated due to being too long.\n"
                        + formatted[:500]
                    )
                if inject_crcrlf_on and inject_crcrlf_on in cmd:
                    formatted = formatted.replace('\r\n', '\r\r\n')
                if corrupt_cmd and corrupt_cmd in cmd:
                    formatted = formatted[:-3] + 'X\r\n'
                return formatted

            return self._audit_fake_agy_stream(
                rra, tag, repo, session, prompt_path, 'agy-1', result_file,
                cmds, output_transform=transform,
            )

        # 1. Truncated cat followed by ordered sed -n windows + trailing past-EOF window + post-index source.
        slice1 = f"sed -n '1,{mid}p' {q_ev}"
        slice2 = f"sed -n '{mid + 1},{mid2}p' {q_ev}"
        slice3 = f"sed -n '{mid2 + 1},{total_lines + 40}p' {q_ev}"
        past_eof = f"sed -n '{total_lines + 41},{total_lines + 100}p' {q_ev}"
        doc1, codes1 = audit_cmds(
            'multi-ok',
            pre_cmds + [f'cat -- {q_ev}', slice1, slice2, slice3, past_eof] + post_cmds,
            force_cat_truncated=True,
            inject_crcrlf_on=f'{mid + 1},{mid2}p',
        )
        self.assertEqual(doc1['status'], 'valid', doc1)
        self.assertNotIn('missing-evidence-index', codes1)
        self.assertNotIn('missing-required-source-read', codes1)
        self.assertTrue(doc1['post_index_source_ranges'])

        # 2. Gap in slices fails both index and required post-index source.
        doc2, codes2 = audit_cmds('multi-gap', pre_cmds + [slice1, slice3] + post_cmds)
        self.assertEqual(doc2['status'], 'invalid')
        self.assertIn('missing-evidence-index', codes2)
        self.assertIn('missing-required-source-read', codes2)
        self.assertEqual(doc2['post_index_source_ranges'], [])

        # 3. Source read before completing all index windows earns no post-index credit.
        doc3, codes3 = audit_cmds(
            'multi-early',
            pre_cmds + [slice1] + post_cmds + [slice2, slice3],
        )
        self.assertEqual(doc3['status'], 'invalid')
        self.assertIn('missing-required-source-read', codes3)
        self.assertIn('evidence-read-order', codes3)
        self.assertEqual(doc3['post_index_source_ranges'], [])

        # 4. Compound, piped, and byte-altered index slices fail missing-evidence-index.
        for tag, bad_slices in (
            ('compound', [f"{slice1}; :", slice2, slice3]),
            ('piped', [f"{slice1} | head -20", slice2, slice3]),
        ):
            _doc, codes = audit_cmds('multi-' + tag, pre_cmds + bad_slices + post_cmds)
            self.assertIn('missing-evidence-index', codes)
        _doc_corr, codes_corr = audit_cmds(
            'multi-corrupt',
            pre_cmds + [slice1, slice2, slice3] + post_cmds,
            corrupt_cmd=f'{mid + 1},{mid2}p',
        )
        self.assertIn('missing-evidence-index', codes_corr)

        # 5. manifest is None prompt path with >10 KiB r1-evidence.md.
        no_man_sess = self.root / 'no-manifest-session'
        no_man_sess.mkdir()
        big_index = no_man_sess / 'r1-evidence.md'
        big_lines = [f'# line {i:03d} ' + ('k' * 90) for i in range(1, 131)]
        big_index.write_text('\n'.join(big_lines) + '\n', encoding='utf-8')
        self.assertGreater(len(big_index.read_bytes()), 10240)

        target_file = repo / 'src/lib.py'
        target_raw = target_file.read_bytes().splitlines(keepends=True)[:10]
        target_sha = hashlib.sha256(b''.join(target_raw)).hexdigest()
        head_tree = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD^{tree}'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        blob_oid = subprocess.run(
            ['git', '-C', str(repo), 'hash-object', str(target_file)],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        no_man_prompt = no_man_sess / 'r1-agy-1.prompt.md'
        no_man_prompt.write_text(
            '## Scope\n'
            f'Evidence navigation index: {big_index}\n'
            f'Required post-index original-source target: src/lib.py:1-10 tree {head_tree} '
            f'blob {blob_oid} content SHA-256 {target_sha} reasons ["declaration:fn00"]\n',
            encoding='utf-8',
        )
        no_man_res = no_man_sess / 'r1-agy-1.json'
        no_man_res.write_text(
            json.dumps({'summary': 'No actionable issues found.', 'findings': []}),
            encoding='utf-8',
        )
        q_big = shlex.quote(str(big_index))

        def audit_no_man(tag, cmds, *, force_cat_truncated=False):
            def transform(_idx, cmd, formatted):
                if force_cat_truncated and cmd.startswith('cat -- '):
                    return (
                        "The tool's output was truncated due to being too long.\n"
                        + formatted[:500]
                    )
                return formatted

            doc, _ = self._audit_fake_agy_stream(
                rra, tag, repo, no_man_sess, no_man_prompt, 'agy-1', no_man_res,
                cmds, output_transform=transform,
            )
            return doc

        nm_ok = audit_no_man(
            'noman-ok',
            [
                f'cat -- {q_big}',
                f"sed -n '1,50p' {q_big}",
                f"sed -n '51,100p' {q_big}",
                f"sed -n '101,150p' {q_big}",
                "sed -n '1,10p' 'src/lib.py'",
            ],
            force_cat_truncated=True,
        )
        self.assertEqual(nm_ok['status'], 'valid', nm_ok)
        self.assertTrue(nm_ok['post_index_source_ranges'])

        nm_gap = audit_no_man(
            'noman-gap',
            [
                f"sed -n '1,50p' {q_big}",
                f"sed -n '101,150p' {q_big}",
                "sed -n '1,10p' 'src/lib.py'",
            ],
        )
        self.assertEqual(nm_gap['status'], 'invalid')
        self.assertIn('missing-evidence-index', {r['code'] for r in nm_gap['violations']})
        self.assertIn('missing-required-source-read', {r['code'] for r in nm_gap['violations']})

    def test_agy_prompts_cap_source_windows_at_100_lines(self):
        seats = [
            {'seat': 'agy-1', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
            {'seat': 'claude-1', 'lab': 'anthropic', 'adapter': 'claude',
             'model': 'sonnet', 'effort': 'max', 'extra': False},
            {'seat': 'codex-luna', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-5.6-luna', 'effort': 'xhigh', 'extra': False},
        ]
        _ev, _repo, sess, mpath, man, env = self._prepare_nav_overflow_fixture('prompt-lines', seats)
        for seat in ('agy-1', 'claude-1'):
            res = subprocess.run(
                [str(SCRIPTS / 'rev-prompt.sh'), str(sess), '1', seat,
                 man['assignments'][seat]['bundle'], 'check prompt line limit',
                 '--evidence', str(mpath)],
                env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        agy_prompt = (sess / 'r1-agy-1.prompt.md').read_text(encoding='utf-8')
        claude_prompt = (sess / 'r1-claude-1.prompt.md').read_text(encoding='utf-8')
        self.assertIn('at most 100 lines', agy_prompt)
        self.assertIn('END - START + 1 <= 100', agy_prompt)
        self.assertIn('and at most 240 lines for assigned-patch windows', agy_prompt)
        self.assertIn('under 400 characters', agy_prompt)
        self.assertIn('512 characters', agy_prompt)
        self.assertIn('> /dev/null', agy_prompt)
        self.assertIn('output was truncated due to being too long', agy_prompt)
        self.assertIn('Use existing CI evidence for runtime checks', agy_prompt)
        self.assertIn('pnpm --filter', agy_prompt)
        self.assertIn('node --test', agy_prompt)
        self.assertIn('yarn --cwd', agy_prompt)
        self.assertIn('yarn jest', agy_prompt)
        self.assertNotIn('Test runners on existing files', agy_prompt)
        self.assertNotIn('at most 240 lines.', agy_prompt)
        self.assertIn('END - START + 1 <= 240', claude_prompt)
        self.assertNotIn('under 400 characters', claude_prompt)
        self.assertNotIn('512 characters', claude_prompt)
        self.assertNotIn('> /dev/null', claude_prompt)
        self.assertNotIn('pnpm --filter', claude_prompt)
        self.assertNotIn('node --test', claude_prompt)
        self.assertNotIn('yarn --cwd', claude_prompt)
        self.assertNotIn('yarn jest', claude_prompt)
        self.assertIn('Required post-index original-source target: ', agy_prompt)
        self.assertIn('For agy: run `sed -n ', agy_prompt)
        self.assertIn('without widening the line window', agy_prompt)

    def test_agy_evidence_read_line_limit_caps_mandatory_windows_and_triggers_plan_promotion(self):
        ev = load('rev_evidence_agy_lines', SCRIPTS / 'rev-evidence.py')
        self.assertEqual(ev.read_line_limit('agy'), 100)
        self.assertEqual(ev.read_line_limit('codex'), 200)
        self.assertEqual(ev.read_line_limit('claude'), 240)

        wide_clusters = [{
            'id': 'C-1',
            'paths': [{'path': 'scripts/topology.test.mjs', 'line_start': 102, 'line_end': 334}],
        }]
        self.assertEqual(
            ev.mandatory_repository_windows(
                {'adapter': 'agy', 'plan_clusters': ['C-1']}, wide_clusters, []),
            [
                ('scripts/topology.test.mjs', 102, 201),
                ('scripts/topology.test.mjs', 202, 301),
                ('scripts/topology.test.mjs', 302, 334),
            ],
        )
        self.assertEqual(
            ev.mandatory_repository_windows(
                {'adapter': 'codex', 'plan_clusters': ['C-1']}, wide_clusters, []),
            [
                ('scripts/topology.test.mjs', 102, 301),
                ('scripts/topology.test.mjs', 302, 334),
            ],
        )
        self.assertEqual(
            ev.mandatory_repository_windows(
                {'adapter': 'claude', 'plan_clusters': ['C-1']}, wide_clusters, []),
            [('scripts/topology.test.mjs', 102, 334)],
        )

        clusters = [{
            'id': f'C-{i}',
            'paths': [{'path': f'src/mod_{i}.mjs', 'line_start': 1, 'line_end': 200}],
        } for i in range(7)]
        omitted = [{
            'path': f'src/mod_{i}.mjs', 'line_start': 1, 'line_end': 200,
            'priority': i, 'blob_tree': 'snap',
            'reasons': [f'declaration:plan-site:C-{i}'],
        } for i in range(7)]
        cluster_ids = [f'C-{i}' for i in range(7)]

        self.assertEqual(
            ev.grouped_plan_source_promotions(
                {'adapter': 'claude', 'plan_clusters': cluster_ids},
                clusters, [], omitted, lambda _index, _row: 1),
            [],
        )
        selected = ev.grouped_plan_source_promotions(
            {'adapter': 'agy', 'plan_clusters': cluster_ids},
            clusters, [], omitted, lambda _index, _row: 1)
        self.assertGreaterEqual(len(selected), 1)
        delivered = [omitted[index] for index in selected]
        remaining_windows = ev.mandatory_repository_windows(
            {'adapter': 'agy', 'plan_clusters': cluster_ids}, clusters, delivered)
        self.assertLessEqual(len(remaining_windows), 12)
        self.assertTrue(all(end - start + 1 <= 100 for _, start, end in remaining_windows))

    def test_evidence_index_past_eof_read_and_blocked_turn_pacing(self):
        rra = load('review_read_audit_index_edges', LIB / 'review-read-audit.py')
        repo = self.root / 'edge-repo'
        session = self.root / 'edge-session'
        repo.mkdir()
        session.mkdir()
        index_path = session / 'r1-evidence.md'
        index_text = ''.join(f'line {i}\n' for i in range(1, 11))
        index_path.write_text(index_text, encoding='utf-8')

        calls = {
            'past-eof': ('Read', {'file_path': str(index_path), 'offset': 500, 'limit': 50}, 't1'),
            'full': ('Read', {'file_path': str(index_path)}, 't2'),
        }
        outputs = {
            'past-eof': {'success': True, 'value': ''},
            'full': {'success': True, 'value': index_text},
        }
        paced, verified, complete, _ = rra.collect_evidence_index_reads(
            'claude', calls, outputs, set(), index_path, repo,
        )
        self.assertEqual((paced, verified, complete), ({'full'}, {'full'}, 'full'))

        blocked_paced, blocked_verified, blocked_complete, _ = rra.collect_evidence_index_reads(
            'claude', calls, outputs, {'full'}, index_path, repo,
        )
        self.assertEqual((blocked_paced, blocked_verified, blocked_complete),
                         ({'full'}, set(), None))

    def test_agy_validated_manifest_accepts_legacy_240_line_manifest_and_restores_100_limit(self):
        ev = load('rev_evidence_agy_legacy', SCRIPTS / 'rev-evidence.py')
        repo = self.root / 'legacy-agy-repo'
        session = self.root / 'legacy-agy-session'
        (repo / 'src').mkdir(parents=True)
        session.mkdir()
        subprocess.run(['git', '-C', str(repo), 'init', '-q', '-b', 'main'], check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.com'], check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test User'], check=True)

        base_lines = ['def helper():\n'] + [
            f'    x_{i} = "{"a" * 70}_{i}"\n' for i in range(1, 160)
        ]
        (repo / 'src/mod.py').write_text(''.join(base_lines) + '    return x_159\n', encoding='utf-8')
        big_lines = [f'line_{i:03d} = "{"b" * 160}"\n' for i in range(1, 230)]
        (repo / 'src/big.py').write_text(''.join(big_lines), encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        updated_lines = list(base_lines)
        updated_lines[158] = '    x_158 = "changed"\n'
        (repo / 'src/mod.py').write_text(''.join(updated_lines) + '    return x_158\n', encoding='utf-8')
        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('src/mod.py\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        seats = [{
            'seat': 'gemini-helium', 'lab': 'google', 'adapter': 'agy',
            'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False,
        }]
        (session / 'roster.json').write_text(json.dumps({'seats': seats}), encoding='utf-8')
        plan_path = session / 'r1p-source-plan.md'
        plan_bytes = (
            '## C-1: Validate helper\n\n'
            'Findings: F1\n'
            'Rule: Validate helper lines safely across the full module.\n'
            'Sites: src/big.py:1-220 (found by: `rg --hidden --no-ignore --glob \'!.git/**\' --null -n -- \'helper|line_001\' .`)\n'
            'Prediction: Helper returns updated values cleanly.\n'
            'Regression: src/mod.py - Update assertion for helper.\n'
        ).encode('utf-8')
        plan_path.write_bytes(plan_bytes)
        plan_sha = hashlib.sha256(plan_bytes).hexdigest()

        old_env = os.environ.copy()
        os.environ['REV_PATCH_CHUNKS'] = 'auto'
        os.environ['REV_SOURCE_CONTEXT'] = '0'
        try:
            args = argparse.Namespace(
                session=str(session), label='1p', phase='plan', full_seat='gemini-helium',
                assignment=['gemini-helium=plan-completeness'], seat=None, parent_assignment=None,
                head=None, plan=str(plan_path), plan_sha256=plan_sha,
                numeric_round=None, numeric_minimum=None, numeric_panel=None,
                pr_progress_from=None, pr_progress_head=None, pr_progress_live_head=None,
                pr_progress_tree=None, pr_progress_path=None, pr_progress_reason=None,
            )
            with ev._with_agy_read_line_limit(ev.READ_LINES):
                ev.prepare(args)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

        mpath = session / 'r1p-evidence.manifest.json'
        self.assertEqual(ev.read_line_limit('agy'), 100)
        with self.assertRaises(ValueError) as primary_err:
            ev._validated_manifest(mpath, fresh=False, seen=None, offline=False, replay_plan_searches=True)
        self.assertIn('invalid mandatory source window', str(primary_err.exception))

        manifest, _mh = ev.validated_manifest(
            mpath, fresh=False, offline=False, replay_plan_searches=True,
        )
        self.assertEqual(manifest['source_context']['seats']['gemini-helium']['mandatory_source_windows'], [
            {'path': 'src/big.py', 'line_start': 1, 'line_end': 220},
            {'path': 'src/mod.py', 'line_start': 1, 'line_end': 1},
        ])
        self.assertEqual(ev.read_line_limit('agy'), 100)

        tampered = json.loads(mpath.read_text(encoding='utf-8'))
        tampered['source_context']['seats']['gemini-helium']['mandatory_source_windows'][0]['line_end'] = 149
        mpath.write_text(json.dumps(tampered), encoding='utf-8')
        with self.assertRaises(ValueError):
            ev.validated_manifest(mpath, fresh=False, offline=False, replay_plan_searches=True)
        self.assertEqual(ev.read_line_limit('agy'), 100)

    def _build_agy_events_with_failures(self, repo, steps):
        events = [{'event': 'init', 'init': {'model': 'gemini-helium-xhigh'}}]
        for idx, item in enumerate(steps, 1):
            sandbox_notice = False
            no_output = False
            if isinstance(item, tuple):
                if len(item) == 3:
                    cmd, code, raw_out = item
                else:
                    cmd, code, raw_out, sandbox_notice = item
                    if raw_out is None:
                        no_output = True
                        raw_out = ''
            else:
                cmd = item
                proc = subprocess.run(
                    cmd, shell=True, cwd=repo,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    check=False,
                )
                code = proc.returncode
                raw_out = proc.stdout.decode('utf-8', errors='replace')
            events.append({'event': 'step_update', 'step_update': {
                'step_type': 'tool', 'step_index': idx, 'state': 'ACTIVE',
                'tool_name': 'run_command',
                'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': cmd}},
            }})
            notice = (
                'There were sandbox errors that may or may not be related to the failure. '
                'If you think the failure is because of running in the sandbox, you can run the '
                'command again with `BypassSandbox` set to true to request explicit user '
                'permission.\n\n'
            ) if sandbox_notice else ''
            trailer = 'No output from the command.' if no_output else f'Command output:\n{raw_out}'
            formatted = re.sub(
                r'(?<!\r)\n',
                '\r\n',
                'Created At: 2026-11-23T00:00:00Z\n'
                'Completed At: 2026-11-23T00:00:01Z\n'
                f'Command exited with code {code}.\n\n'
                f'{notice}{trailer}',
            )
            events.append({'event': 'step_update', 'step_update': {
                'step_type': 'tool', 'step_index': idx, 'state': 'DONE',
                'tool_name': 'run_command',
                'tool_info': {
                    'name': 'run_command',
                    'parameters': {'CommandLine': cmd},
                    'output': formatted,
                },
            }})
        events.append({'event': 'result', 'result': {
            'status': 'SUCCESS',
            'structured_output': {'summary': 'No actionable issues found.', 'findings': []},
            'num_turns': len(steps),
            'usage': {'input_tokens': 1000, 'output_tokens': 50, 'total_tokens': 1050},
        }})
        return events

    def _audit_agy_steps(self, rra, tag, repo, session, prompt_path, seat, result_file, steps):
        events = self._build_agy_events_with_failures(repo, steps)
        stream = self.root / f'{tag}.ndjson'
        stream.write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
        doc, _ = rra.assessed(types.SimpleNamespace(
            adapter='agy', raw=str(stream), prompt=str(prompt_path),
            root=str(repo), session=str(session), deps=None, seat=seat,
            result=str(result_file), out=str(self.root / f'{tag}-audit.json'),
        ))
        return doc, {r['code'] for r in doc['violations'] + doc['advisories']}

    def _prepare_agy_typo_fixture(self, name):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            name, agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        prompt_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check typoed session artifacts',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_out.returncode, 0, prompt_out.stdout + prompt_out.stderr)
        prompt_path = session / 'r1-agy-1.prompt.md'
        result_file = self.root / f'{name}-result.json'
        result_file.write_text('{"summary":"No actionable issues found.","findings":[]}\n',
                               encoding='utf-8')
        rra = load('review_read_audit_typo', LIB / 'review-read-audit.py')
        return repo, session, manifest, prompt_path, result_file, rra

    def test_agy_skips_failed_typo_of_missing_authorized_session_artifact(self):
        repo, session, manifest, prompt_path, result_file, rra = (
            self._prepare_agy_typo_fixture('typo-session')
        )
        ctx = manifest['source_context']['seats']['agy-1']
        patch_set = manifest['patch_sets'][manifest['assignments']['agy-1']['patch_set']]
        self.assertEqual(patch_set['read_mode'], 'chunks')
        self.assertTrue(ctx['shards'])
        segments = [seg['artifact'] for row in ctx['required_source_ranges']
                    for seg in row['segments']]
        self.assertTrue(segments)

        chunk_name = patch_set['chunks'][0]['artifact']
        typo_chunk = session / re.sub(r'-(\d+)\.txt$', r'-0\1.txt', chunk_name)
        packet_name = ctx['shards'][0]['artifact']
        typo_packet = session / re.sub(r'-(\d+)\.json$', r'-0\1.json', packet_name)
        seg_name = segments[0]
        typo_seg = session / re.sub(r'-(\d+)-(\d+)\.txt$', r'-0\1-\2.txt', seg_name)
        for path in (typo_chunk, typo_packet, typo_seg):
            self.assertFalse(path.exists(), path)

        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        expansion_limit = manifest['task_capacity']['seats']['agy-1'][
            'repository_expansion_call_limit'
        ]
        self.assertLessEqual(len(post_cmds), expansion_limit)
        padded_post = list(post_cmds) + [
            "sed -n '1,10p' 'src/lib.py'" for _ in range(expansion_limit - len(post_cmds))
        ]
        typo_cmds = [
            f'cat -- {shlex.quote(str(typo_chunk))}',
            f'cat -- {shlex.quote(str(typo_packet))}',
            f'cat -- {shlex.quote(str(typo_seg))}',
            f"sed -n '1,100p' {shlex.quote(str(typo_seg))}",
            f'head -n 20 {shlex.quote(str(typo_seg))}',
        ]
        doc, codes = self._audit_agy_steps(
            rra, 'typo-valid', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + typo_cmds + idx_cmds + padded_post,
        )
        self.assertEqual(doc['status'], 'valid', doc)
        self.assertEqual(codes, set(), doc)
        self.assertEqual(doc['opened_patch_chunks'], len(patch_set['chunks']))

        # A real expansion call past the limit must still emit repository-expansion-call-limit.
        over_doc, over_codes = self._audit_agy_steps(
            rra, 'typo-over-limit', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + typo_cmds + idx_cmds + padded_post + ["sed -n '1,10p' 'src/lib.py'"],
        )
        self.assertEqual(over_doc['status'], 'valid', over_doc)
        self.assertEqual(over_doc['violations'], [])
        self.assertEqual(over_codes, {'repository-expansion-call-limit'})

        # Reading only the typoed segment without the real segment grants no credit.
        without_real = [cmd for cmd in pre_cmds if str(session / seg_name) not in cmd]
        miss_doc, miss_codes = self._audit_agy_steps(
            rra, 'typo-missing-real', repo, session, prompt_path, 'agy-1', result_file,
            without_real + [f'cat -- {shlex.quote(str(typo_seg))}'] + idx_cmds + post_cmds,
        )
        self.assertEqual(miss_doc['status'], 'invalid', miss_doc)
        self.assertIn('missing-required-source-segment', miss_codes)

    def test_agy_rejects_nonexistent_sibling_or_unsafe_session_reads(self):
        repo, session, manifest, prompt_path, result_file, rra = (
            self._prepare_agy_typo_fixture('typo-unsafe')
        )
        ctx = manifest['source_context']['seats']['agy-1']
        seg_name = next(
            seg['artifact'] for row in ctx['required_source_ranges'] for seg in row['segments']
        )
        typo_seg = session / re.sub(r'-(\d+)-(\d+)\.txt$', r'-0\1-\2.txt', seg_name)
        real_seg = session / seg_name
        other_patch = 'p98' if manifest['assignments']['agy-1']['patch_set'] == 'p99' else 'p99'
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')

        unsafe_cases = [
            ('sibling-result', f'cat -- {shlex.quote(str(session / "r1-agy-2.json"))}',
             'unnamed-session-artifact'),
            ('sibling-segment',
             f'cat -- {shlex.quote(str(session / "r1-agy-2-source-segment-001-001.txt"))}',
             'unnamed-session-artifact'),
            ('other-patch-set',
             f'cat -- {shlex.quote(str(session / f"r1-patch-{other_patch}-001.txt"))}',
             'unnamed-session-artifact'),
            ('findings-ledger', f'cat -- {shlex.quote(str(session / "findings.md"))}',
             'unnamed-session-artifact'),
            ('own-result', f'cat -- {shlex.quote(str(session / "r1-agy-1.json"))}',
             'unnamed-session-artifact'),
            ('multi-operand',
             f'cat -- {shlex.quote(str(typo_seg))} {shlex.quote(str(real_seg))}',
             'unnamed-session-artifact'),
            ('stdin-dash', f'cat -- {shlex.quote(str(typo_seg))} -',
             'unnamed-session-artifact'),
            ('compound-sibling',
             f'cat -- {shlex.quote(str(typo_seg))}; cat -- {shlex.quote(str(session / "findings.md"))}',
             'unnamed-session-artifact'),
            ('extra-stdout-line',
             (f'cat -- {shlex.quote(str(typo_seg))}', 1,
              f'leaked-line\ncat: {typo_seg}: No such file or directory\n'),
             'unnamed-session-artifact'),
            ('refused-command',
             ("python3 -c 'print(1)' " + shlex.quote(str(typo_seg)), 1,
              f'cat: {typo_seg}: No such file or directory\n'),
             'unsupported-shell-command'),
        ]
        for label, bad_step, expected_code in unsafe_cases:
            with self.subTest(case=label):
                doc, _ = self._audit_agy_steps(
                    rra, f'unsafe-{label}', repo, session, prompt_path, 'agy-1', result_file,
                    pre_cmds + [bad_step] + idx_cmds + post_cmds,
                )
                self.assertEqual(doc['status'], 'invalid', (label, doc))
                self.assertIn(expected_code, [row['code'] for row in doc['violations']],
                              (label, doc))

        # Symlink topologies at or targeting typo paths exist on disk and must stay fatal.
        typo_seg_other = session / re.sub(r'-(\d+)-(\d+)\.txt$', r'-00\1-\2.txt', seg_name)
        for tag, link_path, link_target, expected_code in (
            ('dangling-outside', typo_seg, '/nonexistent/target', 'path-outside-scope'),
            ('symlink-sibling', typo_seg, str(session / 'r1-agy-2.json'),
             'unnamed-session-artifact'),
            ('dangling-to-typo', typo_seg_other, str(typo_seg), 'unnamed-session-artifact'),
        ):
            os.symlink(link_target, link_path)
            try:
                with self.subTest(case=tag):
                    doc, _ = self._audit_agy_steps(
                        rra, f'unsafe-{tag}', repo, session, prompt_path, 'agy-1',
                        result_file,
                        pre_cmds + [f'cat -- {shlex.quote(str(link_path))}'] + idx_cmds
                        + post_cmds,
                    )
                    self.assertEqual(doc['status'], 'invalid', (tag, doc))
                    self.assertIn(expected_code, [row['code'] for row in doc['violations']],
                                  (tag, doc))
            finally:
                link_path.unlink()

    def _prepare_multi_range_agy_fixture(self, name):
        repo = self.root / f'{name}-repo'
        session = self.root / f'{name}-session'
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()

        fn_alpha = ['def alpha():'] + [
            f'    _a{i:02d} = "{"a" * 190}"' for i in range(52)
        ] + ['    return "old"']
        (repo / 'src/alpha.py').write_text('\n'.join(fn_alpha) + '\n', encoding='utf-8')
        fn_beta = ['def beta():'] + [
            f'    _b{i:02d} = "{"b" * 190}"' for i in range(52)
        ] + ['    return "old"']
        (repo / 'src/beta.py').write_text('\n'.join(fn_beta) + '\n', encoding='utf-8')
        for i in range(6):
            pad = 'c' * 1900
            (repo / f'src/caller{i}.py').write_text(
                f'from src.alpha import alpha\nfrom src.beta import beta\n'
                f'def caller{i}():\n    _pad = "{pad}"\n    return alpha() + beta()\n',
                encoding='utf-8',
            )
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        fn_alpha[-1] = '    return "new"'
        fn_beta[-1] = '    return "new"'
        (repo / 'src/alpha.py').write_text('\n'.join(fn_alpha) + '\n', encoding='utf-8')
        (repo / 'src/beta.py').write_text('\n'.join(fn_beta) + '\n', encoding='utf-8')
        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('src/alpha.py\nsrc/beta.py\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        (session / 'roster.json').write_text(json.dumps({'seats': seats}), encoding='utf-8')
        env = dict(self.clean_env, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='1')
        subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(session), '1', '--phase', 'discovery', '--full-seat', 'agy-1'],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        ev = load('rev_evidence_multi_range', SCRIPTS / 'rev-evidence.py')
        mpath = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(mpath.read_text(encoding='utf-8')))
        res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check cross-range segments',
             '--evidence', str(mpath)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_path = Path(res.stdout.strip())
        return repo, session, manifest, prompt_path, env

    def test_agy_cross_range_segment_transposition_valid_while_unsafe_reorders_stay_fatal(self):
        repo, session, manifest, prompt_path, _env = self._prepare_multi_range_agy_fixture(
            'multi-range',
        )
        ctx = manifest['source_context']['seats']['agy-1']
        ranges = [row for row in ctx['required_source_ranges'] if row['segments']]
        self.assertGreaterEqual(len(ranges), 2)
        self.assertGreaterEqual(len(ranges[0]['segments']), 2)

        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        range_cmds = [
            [f'cat -- {shlex.quote(str(session / seg["artifact"]))}' for seg in row['segments']]
            for row in ranges
        ]
        all_seg_cmds = [cmd for cmds in range_cmds for cmd in cmds]
        prefix_cmds = pre_cmds[:len(pre_cmds) - len(all_seg_cmds)]

        rra = load('review_read_audit_cross_range', LIB / 'review-read-audit.py')
        result_file = self.root / 'multi-range-result.json'
        result_file.write_text('{"summary":"No actionable issues found.","findings":[]}\n',
                               encoding='utf-8')

        # 1) Complete phase-2-bounded cross-range transposition (range 1 before range 0).
        transposed = range_cmds[1] + range_cmds[0] + [c for grp in range_cmds[2:] for c in grp]
        doc, codes = self._audit_fake_agy_stream(
            rra, 'cross-transposed', repo, session, prompt_path, 'agy-1', result_file,
            prefix_cmds + transposed + idx_cmds + post_cmds,
        )
        self.assertEqual(doc['status'], 'valid', doc)
        self.assertEqual(doc['violations'], [], doc)
        self.assertEqual(codes, {'evidence-read-order'})
        self.assertEqual(doc['required_source_ranges_covered'], len(ranges))

        # 2) Within-range reordering remains fatal.
        within = list(range_cmds[0])[::-1] + [c for grp in range_cmds[1:] for c in grp]
        doc_w, _ = self._audit_fake_agy_stream(
            rra, 'cross-within', repo, session, prompt_path, 'agy-1', result_file,
            prefix_cmds + within + idx_cmds + post_cmds,
        )
        self.assertEqual(doc_w['status'], 'invalid', doc_w)
        self.assertIn('reordered-required-source-segments', {r['code'] for r in doc_w['violations']})

        # 3) Interleaving segments from two ranges remains fatal.
        interleaved = [range_cmds[0][0], range_cmds[1][0]] + range_cmds[0][1:] + range_cmds[1][1:] + [
            c for grp in range_cmds[2:] for c in grp
        ]
        doc_i, _ = self._audit_fake_agy_stream(
            rra, 'cross-interleaved', repo, session, prompt_path, 'agy-1', result_file,
            prefix_cmds + interleaved + idx_cmds + post_cmds,
        )
        self.assertEqual(doc_i['status'], 'invalid', doc_i)
        self.assertIn('reordered-required-source-segments', {r['code'] for r in doc_i['violations']})

        # 4) Incomplete cross-range transposition (range 1 before partial range 0) remains fatal.
        incomplete = range_cmds[1] + range_cmds[0][:-1] + [
            c for grp in range_cmds[2:] for c in grp
        ]
        doc_m, _ = self._audit_fake_agy_stream(
            rra, 'cross-incomplete', repo, session, prompt_path, 'agy-1', result_file,
            prefix_cmds + incomplete + idx_cmds + post_cmds,
        )
        self.assertEqual(doc_m['status'], 'invalid', doc_m)
        m_codes = {r['code'] for r in doc_m['violations']}
        self.assertIn('missing-required-source-segment', m_codes)
        self.assertIn('reordered-required-source-segments', m_codes)

        # 5) Reading a transposed segment after evidence.md crosses phase barrier and remains fatal.
        post_idx = range_cmds[1] + idx_cmds + range_cmds[0] + [
            c for grp in range_cmds[2:] for c in grp
        ]
        doc_p, _ = self._audit_fake_agy_stream(
            rra, 'cross-post-index', repo, session, prompt_path, 'agy-1', result_file,
            prefix_cmds + post_idx + post_cmds,
        )
        self.assertEqual(doc_p['status'], 'invalid', doc_p)
        self.assertIn('reordered-required-source-segments', {r['code'] for r in doc_p['violations']})

    def _write_resumable_fake_agy(self, name, repo, t1_cmds, t2_cmds_fn=None, *,
                                  conv_id='conv-test-1', t1_truncate_cmd=None,
                                  t1_summary='No actionable issues found.',
                                  t2_structured_output=None,
                                  t2_raw_override=None,
                                  t2_exit_code=0,
                                  echo_prior_steps=False, bad_exit_cmds=()):
        """Build a stateful fake agy CLI supporting Turn 1 and --resume Turn 2."""
        bindir = self.root / f'{name}-bin'
        bindir.mkdir(exist_ok=True)
        invocations = self.root / f'{name}-calls.json'
        invocations.write_text('[]', encoding='utf-8')
        if bad_exit_cmds:
            # Build events for failing/non-zero commands directly without running them cleanly.
            t1_events = self._build_agy_events_with_failures(
                repo, [(cmd, 1, 'Command blocked\n') if cmd in bad_exit_cmds else cmd for cmd in t1_cmds],
            )
        else:
            t1_events = self._build_fake_agy_events(repo, t1_cmds)
        for ev in t1_events:
            if ev.get('event') == 'step_update':
                ev['step_update']['conversation_id'] = conv_id
            elif ev.get('event') == 'result':
                ev['result']['conversation_id'] = conv_id
                ev['result']['structured_output'] = {'summary': t1_summary, 'findings': []}
        if t1_truncate_cmd is not None:
            for ev in t1_events:
                if ev.get('event') == 'step_update':
                    su = ev['step_update']
                    ti = su.get('tool_info') or {}
                    cmd = (ti.get('parameters') or {}).get('CommandLine')
                    if su.get('state') == 'DONE' and cmd == t1_truncate_cmd:
                        ti['output'] = "The tool's output was truncated due to being too long.\nPreview..."
        t1_max = max(
            (ev['step_update']['step_index'] for ev in t1_events if ev.get('event') == 'step_update'),
            default=0,
        )
        t1_file = self.root / f'{name}-t1.jsonl'
        t1_file.write_text('\n'.join(json.dumps(e) for e in t1_events) + '\n', encoding='utf-8')

        t2_file = self.root / f'{name}-t2.jsonl'
        if t2_raw_override is not None:
            t2_file.write_text(t2_raw_override, encoding='utf-8')
        elif t2_cmds_fn is not None:
            t2_cmds = t2_cmds_fn()
            raw_t2 = self._build_fake_agy_events(repo, t2_cmds)
            offset_t2 = []
            if echo_prior_steps:
                offset_t2.append({'event': 'step_update', 'step_update': {
                    'step_type': 'thought', 'step_index': 0, 'state': 'DONE',
                    'conversation_id': conv_id,
                }})
                offset_t2.extend(ev for ev in t1_events if ev.get('event') == 'step_update')
            for ev in raw_t2:
                if ev.get('event') == 'init':
                    offset_t2.append(ev)
                elif ev.get('event') == 'step_update':
                    su = dict(ev['step_update'])
                    su['conversation_id'] = conv_id
                    su['step_index'] = su['step_index'] + t1_max
                    offset_t2.append({'event': 'step_update', 'step_update': su})
                elif ev.get('event') == 'result':
                    res = dict(ev['result'])
                    res['conversation_id'] = conv_id
                    res['num_turns'] = 2
                    if t2_structured_output is not None:
                        res['structured_output'] = t2_structured_output
                    offset_t2.append({'event': 'result', 'result': res})
            t2_file.write_text('\n'.join(json.dumps(e) for e in offset_t2) + '\n', encoding='utf-8')

        fake_agy = bindir / 'agy'
        fake_agy.write_text(
            f'''#!{sys.executable}
import json, sys
from pathlib import Path

inv_path = Path({str(invocations)!r})
calls = json.loads(inv_path.read_text(encoding='utf-8'))
stdin_raw = sys.stdin.read().strip()
msg = json.loads(stdin_raw)['message']['content'] if stdin_raw else ''
calls.append({{'argv': sys.argv[1:], 'prompt': msg}})
inv_path.write_text(json.dumps(calls), encoding='utf-8')
if '--resume' in sys.argv:
    sys.stdout.write(Path({str(t2_file)!r}).read_text(encoding='utf-8'))
    sys.exit({t2_exit_code!r})
else:
    sys.stdout.write(Path({str(t1_file)!r}).read_text(encoding='utf-8'))
''',
            encoding='utf-8',
        )
        fake_agy.chmod(0o755)
        return bindir, invocations

    def test_agy_seat_resumes_once_on_truncated_source_target_and_filters_replayed_steps(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'resume-trunc', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        prompt_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check truncated target recovery',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_path = Path(prompt_out.stdout.strip())
        prompt_text = prompt_path.read_text(encoding='utf-8')
        m = re.search(
            r'^Required post-index original-source target: (.+):([1-9][0-9]*)-([1-9][0-9]*) ',
            prompt_text, re.M,
        )
        self.assertIsNotNone(m, prompt_text[:2000])
        t_path, t_start, t_end = m.group(1), int(m.group(2)), int(m.group(3))
        self.assertIn(
            f"For agy: run `sed -n '{t_start},{t_end}p' {shlex.quote(t_path)}` first without widening",
            prompt_text,
        )

        # Also add a pinned dependency root (REV_DEPS_DIR) and read from it in Turn 1 so we verify
        # --deps is forwarded into agy-gap-check.
        deps_dir = self.root / 'deps'
        (deps_dir / 'sample-crate').mkdir(parents=True)
        (deps_dir / 'sample-crate/lib.rs').write_text('pub fn dep_ok() -> bool { true }\n', encoding='utf-8')

        pre_cmds, idx_cmds, _target_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        widened_cmd = f"sed -n '1,35p' {shlex.quote(t_path)}"
        dep_cmd = f"sed -n '1,5p' {shlex.quote(str(deps_dir / 'sample-crate/lib.rs'))}"
        exact_target_cmd = f"sed -n '{t_start},{t_end}p' {shlex.quote(t_path)}"

        t2_output = {'summary': 'Turn 2 verified summary.', 'findings': []}
        bindir, invocations = self._write_resumable_fake_agy(
            'trunc', repo,
            t1_cmds=pre_cmds + idx_cmds + [widened_cmd, dep_cmd],
            t2_cmds_fn=lambda: [exact_target_cmd],
            conv_id='conv-trunc-1',
            t1_truncate_cmd=widened_cmd,
            t2_structured_output=t2_output,
            echo_prior_steps=True,
        )
        seat_env = dict(
            env,
            PATH=str(bindir) + os.pathsep + os.environ.get('PATH', ''),
            REVIEW_COUNCIL_HOST='agy',
            REV_DEPS_DIR=str(deps_dir),
            TMPDIR='../../nonexistent-relative-tmp',
        )
        run = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '1', str(prompt_path)],
            cwd=repo, env=seat_env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr + (session / 'r1-agy-1.log').read_text())
        calls = json.loads(invocations.read_text(encoding='utf-8'))
        self.assertEqual(len(calls), 2)
        self.assertIn('--resume', calls[1]['argv'])
        self.assertEqual(calls[1]['argv'][calls[1]['argv'].index('--resume') + 1], 'conv-trunc-1')
        self.assertIn(f"sed -n '{t_start},{t_end}p' {shlex.quote(t_path)}", calls[1]['prompt'])
        self.assertIn('truncated due to being too long', calls[1]['prompt'])

        out_doc = json.loads((session / 'r1-agy-1.json').read_text(encoding='utf-8'))
        self.assertEqual(out_doc, t2_output)

        # Verify replayed step_updates (including step_index=0 non-tool step) were stripped from RAW.
        stream_events = [
            json.loads(line)
            for line in (session / 'r1-agy-1.stream.ndjson').read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        done_pairs = [
            (ev['step_update'].get('step_index'), ev['step_update'].get('state'),
             ev['step_update'].get('step_type'))
            for ev in stream_events
            if ev.get('event') == 'step_update'
        ]
        self.assertEqual(len(done_pairs), len(set(done_pairs)), done_pairs)
        self.assertNotIn((0, 'DONE', 'thought'), done_pairs)

        audit = json.loads((session / 'r1-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['status'], 'valid', audit)
        self.assertEqual(audit['violations'], [], audit)
        self.assertIn('resuming conversation conv-trunc-1', (session / 'r1-agy-1.log').read_text())

    def test_agy_seat_clears_stale_output_when_turn2_fails_or_leaves_gaps(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'resume-stale', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        prompt_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check turn2 failures',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_path = Path(prompt_out.stdout.strip())
        pre_cmds, idx_cmds, _target_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')

        # 1) Turn 2 exits 0 with non-SUCCESS result (no $TURN2_OUT): Turn 1 $OUT must be cleared
        # and rev-seat must exit 2 instead of auditing stale Turn-1 findings.
        err_stream = (
            json.dumps({'event': 'init', 'init': {'model': 'gemini-helium-xhigh'}}) + '\n'
            + json.dumps({'event': 'result', 'result': {
                'conversation_id': 'conv-stale-0', 'status': 'ERROR',
                'is_error': True, 'num_turns': 2,
            }}) + '\n'
        )
        bindir_err, inv_err = self._write_resumable_fake_agy(
            'stale-rc0', repo,
            t1_cmds=pre_cmds + idx_cmds,
            conv_id='conv-stale-0',
            t2_raw_override=err_stream,
            t2_exit_code=0,
        )
        run_err = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '1', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_err) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_err.returncode, 2, run_err.stdout + run_err.stderr)
        self.assertEqual(len(json.loads(inv_err.read_text(encoding='utf-8'))), 2)
        self.assertFalse((session / 'r1-agy-1.json').exists())

        # 2) Turn 2 exits 1 without output: cleared $OUT yields exit 2 (missing output), not 1.
        bindir_rc1, inv_rc1 = self._write_resumable_fake_agy(
            'stale-rc1', repo,
            t1_cmds=pre_cmds + idx_cmds,
            conv_id='conv-stale-1',
            t2_raw_override='',
            t2_exit_code=1,
        )
        run_rc1 = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '2', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_rc1) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_rc1.returncode, 2, run_rc1.stdout + run_rc1.stderr)
        self.assertEqual(len(json.loads(inv_rc1.read_text(encoding='utf-8'))), 2)
        self.assertFalse((session / 'r2-agy-1.json').exists())

        # 3) Turn 2 succeeds cleanly but still leaves required target unread: at most one resume.
        bindir_gap, inv_gap = self._write_resumable_fake_agy(
            'still-gap', repo,
            t1_cmds=pre_cmds + idx_cmds,
            t2_cmds_fn=lambda: [],
            conv_id='conv-gap-1',
        )
        run_gap = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '3', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_gap) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_gap.returncode, 2, run_gap.stdout + run_gap.stderr)
        self.assertEqual(len(json.loads(inv_gap.read_text(encoding='utf-8'))), 2)

        # 4) Missing a non-tail segment (recoverable=False) skips resume cleanly.
        seg_cmds = [c for c in pre_cmds if '-source-segment-' in c]
        self.assertGreaterEqual(len(seg_cmds), 2)
        non_seg_pre = [c for c in pre_cmds if '-source-segment-' not in c]
        non_tail_pre = non_seg_pre + seg_cmds[1:]
        bindir_nontail, inv_nontail = self._write_resumable_fake_agy(
            'nontail', repo,
            t1_cmds=non_tail_pre + idx_cmds,
            conv_id='conv-nontail-1',
        )
        run_nontail = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '4', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_nontail) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_nontail.returncode, 2, run_nontail.stdout + run_nontail.stderr)
        self.assertEqual(len(json.loads(inv_nontail.read_text(encoding='utf-8'))), 1)

    def test_agy_cross_range_transposition_recovers_truncated_target_and_post_expansion_index(self):
        repo, session, manifest, prompt_path, env = self._prepare_multi_range_agy_fixture(
            'multi-resume',
        )
        ctx = manifest['source_context']['seats']['agy-1']
        ranges = [row for row in ctx['required_source_ranges'] if row['segments']]
        self.assertGreaterEqual(len(ranges), 2)
        pre_cmds, idx_cmds, target_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        range_cmds = [
            [f'cat -- {shlex.quote(str(session / seg["artifact"]))}' for seg in row['segments']]
            for row in ranges
        ]
        all_seg_cmds = [cmd for cmds in range_cmds for cmd in cmds]
        prefix_cmds = pre_cmds[:len(pre_cmds) - len(all_seg_cmds)]
        transposed = range_cmds[1] + range_cmds[0] + [c for grp in range_cmds[2:] for c in grp]

        prompt_text = prompt_path.read_text(encoding='utf-8')
        m = re.search(
            r'^Required post-index original-source target: (.+):([1-9][0-9]*)-([1-9][0-9]*) ',
            prompt_text, re.M,
        )
        self.assertIsNotNone(m, prompt_text[:2000])
        t_path, t_start, t_end = m.group(1), int(m.group(2)), int(m.group(3))
        widened_cmd = f"sed -n '1,35p' {shlex.quote(t_path)}"
        exact_target_cmd = f"sed -n '{t_start},{t_end}p' {shlex.quote(t_path)}"

        # 1) Transposed phase-2 segments + truncated post-index target recovers via --resume.
        bindir_a, inv_a = self._write_resumable_fake_agy(
            'multi-trunc', repo,
            t1_cmds=prefix_cmds + transposed + idx_cmds + [widened_cmd],
            t2_cmds_fn=lambda: [exact_target_cmd],
            conv_id='conv-multi-trunc',
            t1_truncate_cmd=widened_cmd,
        )
        run_a = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '1', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_a) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_a.returncode, 0, run_a.stdout + run_a.stderr)
        self.assertEqual(len(json.loads(inv_a.read_text(encoding='utf-8'))), 2)
        audit_a = json.loads((session / 'r1-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit_a['status'], 'valid', audit_a)
        self.assertEqual({row['code'] for row in audit_a['advisories']}, {'evidence-read-order'})

        # 2) Transposed segments + Turn-1 expansion before reading evidence.md: Turn 2 reads
        # evidence.md and the post-index target after Turn-1 expansion and still passes
        # evidence_phase_barrier_ok.
        expansion_cmd = "sed -n '1,5p' 'src/caller0.py'"
        bindir_b, inv_b = self._write_resumable_fake_agy(
            'multi-idx', repo,
            t1_cmds=prefix_cmds + transposed + [expansion_cmd],
            t2_cmds_fn=lambda: idx_cmds + target_cmds,
            conv_id='conv-multi-idx',
        )
        run_b = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '2', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_b) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_b.returncode, 0, run_b.stdout + run_b.stderr)
        self.assertEqual(len(json.loads(inv_b.read_text(encoding='utf-8'))), 2)
        audit_b = json.loads((session / 'r2-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit_b['status'], 'valid', audit_b)
        self.assertEqual(audit_b['violations'], [], audit_b)
        self.assertEqual({row['code'] for row in audit_b['advisories']}, {'evidence-read-order'})

    def test_agy_prompt_splits_over_100_line_target_and_formats_missing_actions(self):
        rra = load('review_read_audit_actions', LIB / 'review-read-audit.py')
        self.assertNotIn('sed -n', rra.format_agy_missing_action('/tmp/r1-agy-1-source-packet-001.md'))
        self.assertIn('in full', rra.format_agy_missing_action('/tmp/r1-agy-1-source-packet-001.md'))
        self.assertNotIn('sed -n', rra.format_agy_missing_action('/tmp/r1-patch-001.diff'))
        self.assertNotIn('sed -n', rra.format_agy_missing_action('/tmp/r1-agy-1-source-segment-001-001.md'))
        idx_action = rra.format_agy_missing_action('/tmp/r1-evidence.md')
        self.assertIn('sed -n', idx_action)
        self.assertIn(
            'consecutive `sed -n` windows (at most 100 lines',
            rra.format_agy_missing_action(
                'original source src/big.py lines 1-140 with a bounded Read (offset and limit)'
            ),
        )

        # Build a repo whose unsegmented post-index target unconditionally spans >100 short lines (<8 KiB).
        repo = self.root / 'over100-repo'
        session = self.root / 'over100-session'
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()
        body = ['def long_short_fn():'] + [f'    x{i:03d} = "{chr(97 + (i % 26)) * 24}"' for i in range(138)] + ['    return "old"']
        updated_body = body[:-1] + ['    return "new"']
        for i in range(5):
            (repo / f'src/mod_{i}.py').write_text('\n'.join(body) + '\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        for i in range(5):
            (repo / f'src/mod_{i}.py').write_text('\n'.join(updated_body) + '\n', encoding='utf-8')
        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\nREV_ROOT={shlex.quote(str(repo))}\nREV_SCOPE=branch\n',
            encoding='utf-8',
        )
        files_list = ''.join(f'src/mod_{i}.py\n' for i in range(5))
        (session / 'files.txt').write_text(files_list, encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        (session / 'roster.json').write_text(json.dumps({'seats': seats}), encoding='utf-8')
        env = dict(self.clean_env, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='1')
        subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(session), '1', '--phase', 'discovery', '--full-seat', 'agy-1'],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        ev = load('rev_evidence_over100', SCRIPTS / 'rev-evidence.py')
        mpath = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(mpath.read_text(encoding='utf-8')))
        res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check over100 target prompt',
             '--evidence', str(mpath)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_text = Path(res.stdout.strip()).read_text(encoding='utf-8')
        m = re.search(
            r'^Required post-index original-source target: (.+):([1-9][0-9]*)-([1-9][0-9]*) ',
            prompt_text, re.M,
        )
        self.assertIsNotNone(m, prompt_text[:2500])
        self.assertGreater(int(m.group(3)) - int(m.group(2)) + 1, 100, m.group(0))
        self.assertIn('consecutive `sed -n` windows of at most 100 lines', prompt_text)
        self.assertNotIn(f"sed -n '{m.group(2)},{m.group(3)}p'", prompt_text)

    def test_agy_seat_resumes_once_on_missing_tail_source_segment(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'resume-tail-seg', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        prompt_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check missing tail segment recovery',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_path = Path(prompt_out.stdout.strip())
        pre_cmds, idx_cmds, target_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        last_seg_cmd = pre_cmds[-1]
        self.assertIn('-source-segment-', last_seg_cmd)

        bindir, invocations = self._write_resumable_fake_agy(
            'tailseg', repo,
            t1_cmds=pre_cmds[:-1] + idx_cmds + target_cmds,
            t2_cmds_fn=lambda: [last_seg_cmd],
            conv_id='conv-tail-seg',
        )
        seat_env = dict(
            env,
            PATH=str(bindir) + os.pathsep + os.environ.get('PATH', ''),
            REVIEW_COUNCIL_HOST='agy',
        )
        run = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '1', str(prompt_path)],
            cwd=repo, env=seat_env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr + (session / 'r1-agy-1.log').read_text())
        calls = json.loads(invocations.read_text(encoding='utf-8'))
        self.assertEqual(len(calls), 2)
        self.assertIn('cat -- ', calls[1]['prompt'])
        self.assertIn('-source-segment-', calls[1]['prompt'])

        audit = json.loads((session / 'r1-agy-1.read-audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['status'], 'valid', audit)
        self.assertEqual(audit['violations'], [], audit)
        self.assertIn('evidence-read-order', {row['code'] for row in audit['advisories']})

    def test_agy_seat_skips_resume_on_incomplete_proof_or_fatal_command(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'no-resume', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        prompt_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check skip resume rules',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_path = Path(prompt_out.stdout.strip())
        pre_cmds, idx_cmds, _target_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')

        # 1) INCOMPLETE PROOF result does not resume.
        bindir_inc, inv_inc = self._write_resumable_fake_agy(
            'noresume-inc', repo,
            t1_cmds=pre_cmds + idx_cmds,
            conv_id='conv-inc',
            t1_summary='INCOMPLETE PROOF: stopped before required target.',
        )
        run_inc = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-1', str(session), '1', str(prompt_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_inc) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_inc.returncode, 2, run_inc.stdout + run_inc.stderr)
        self.assertEqual(len(json.loads(inv_inc.read_text(encoding='utf-8'))), 1)

        # 2) Fatal unsupported-shell-command alongside missing target does not resume.
        prompt2_out = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-2',
             manifest['assignments']['agy-2']['bundle'], 'check skip resume on fatal cmd',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt2_path = Path(prompt2_out.stdout.strip())
        pre2_cmds, idx2_cmds, _ = self._build_seat_read_commands(session, manifest, 'agy-2')
        bad_cmd = 'pnpm --filter @miden-sdk/miden-sdk test'
        bindir_bad, inv_bad = self._write_resumable_fake_agy(
            'noresume-bad', repo,
            t1_cmds=pre2_cmds + idx2_cmds + [bad_cmd],
            conv_id='conv-bad',
            bad_exit_cmds={bad_cmd},
        )
        run_bad = subprocess.run(
            [str(SCRIPTS / 'rev-seat.sh'), 'agy-2', str(session), '1', str(prompt2_path)],
            cwd=repo,
            env=dict(env, PATH=str(bindir_bad) + os.pathsep + os.environ.get('PATH', ''),
                     REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(run_bad.returncode, 2, run_bad.stdout + run_bad.stderr)
        self.assertEqual(len(json.loads(inv_bad.read_text(encoding='utf-8'))), 1)

    def test_agy_sandbox_error_notice_wrapper_on_typo_and_exit_zero_rejection(self):
        repo, session, manifest, prompt_path, result_file, rra = (
            self._prepare_agy_typo_fixture('sandbox-notice')
        )
        ctx = manifest['source_context']['seats']['agy-1']
        seg_name = next(
            seg['artifact'] for row in ctx['required_source_ranges'] for seg in row['segments']
        )
        typo_seg = session / re.sub(r'-(\d+)-(\d+)\.txt$', r'-0\1-\2.txt', seg_name)
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        expansion_limit = manifest['task_capacity']['seats']['agy-1'][
            'repository_expansion_call_limit'
        ]
        padded_post = list(post_cmds) + [
            "sed -n '1,10p' 'src/lib.py'" for _ in range(expansion_limit - len(post_cmds))
        ]
        typo_step = (
            f'cat -- {shlex.quote(str(typo_seg))}',
            1,
            f'cat: {typo_seg}: No such file or directory\n',
            True,
        )
        no_out_step = (
            f'cat -- {shlex.quote(str(typo_seg))}',
            1,
            None,
            True,
        )
        # Sandbox warning wrapper on missing-file typo skips cleanly without using expansion budget.
        doc, codes = self._audit_agy_steps(
            rra, 'sandbox-notice-ok', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + [typo_step] + idx_cmds + padded_post,
        )
        self.assertEqual(doc['status'], 'valid', doc)
        self.assertEqual(doc['violations'], [])
        self.assertEqual(codes, set(), doc)

        # Missing-file typo without sandbox notice succeeds, and sandbox notice + No output stays unrecognized.
        self.assertEqual(rra.parse_agy_command_output(
            'Command exited with code 1.\n\n'
            'There were sandbox errors that may or may not be related to the failure. '
            'If you think the failure is because of running in the sandbox, you can run the '
            'command again with `BypassSandbox` set to true to request explicit user permission.\n\n'
            'No output from the command.'
        ), (1, ''))
        # Never mask an exit-0 wrapper carrying the sandbox failure notice as clean exit 0.
        self.assertIsNone(rra.parse_agy_command_output(
            'Command exited with code 0.\n\n'
            'There were sandbox errors that may or may not be related to the failure. '
            'If you think the failure is because of running in the sandbox, you can run the '
            'command again with `BypassSandbox` set to true to request explicit user permission.\n\n'
            'Command output:\nok\n'
        ))
        self.assertIsNone(rra.agy_exit_code('agy', {'event': 'step_update', 'step_update': {
            'step_type': 'tool', 'state': 'DONE', 'tool_info': {
                'name': 'run_command',
                'output': (
                    'Command exited with code 0.\n\n'
                    'There were sandbox errors that may or may not be related to the failure. '
                    'If you think the failure is because of running in the sandbox, you can run the '
                    'command again with `BypassSandbox` set to true to request explicit user '
                    'permission.\n\nNo output from the command.'
                ),
            },
        }}))
        bad_doc, bad_codes = self._audit_agy_steps(
            rra, 'sandbox-no-out', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + [no_out_step] + idx_cmds + padded_post,
        )
        self.assertEqual(bad_doc['status'], 'invalid', bad_doc)
        self.assertIn('unnamed-session-artifact', bad_codes)

    def test_parent_dir_typo_on_authorized_artifact_and_security_negatives(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        # Nest session under long UUID-like and medium parent directories to test both thresholds.
        conv_dir = 'f4bb9529-9088-484b-b8d3-ea455de8de3d'
        short_dir = 'short'
        nested = self.root / 'nested-parent' / conv_dir / 'scratch123' / short_dir / 'session'
        _ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'parent-typo', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
            session_dir=nested,
        )
        subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check parent typos',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=True, timeout=60,
        )
        prompt_path = session / 'r1-agy-1.prompt.md'
        result_file = self.root / 'nested-result.json'
        result_file.write_text('{"summary":"ok","findings":[]}\n', encoding='utf-8')
        rra = load('review_read_audit_parent_typo', LIB / 'review-read-audit.py')
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        chunk_name = manifest['patch_sets'][manifest['assignments']['agy-1']['patch_set']]['chunks'][0]['artifact']

        typo_conv = session.parent.parent.parent.parent / 'f4bb9529-9088-484b-8b3d-ea455de8de3d' / 'scratch123' / short_dir / 'session' / chunk_name
        typo_med = session.parent.parent.parent / 'scrach123' / short_dir / 'session' / chunk_name
        self.assertFalse(typo_conv.exists())
        doc, codes = self._audit_agy_steps(
            rra, 'parent-typo-ok', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + [
                (f'cat -- {shlex.quote(str(typo_conv))}', 1, f'cat: {typo_conv}: No such file or directory\n', True),
                (f'cat -- {shlex.quote(str(typo_med))}', 1, f'cat: {typo_med}: No such file or directory\n', True),
            ] + idx_cmds + post_cmds,
        )
        self.assertEqual(doc['status'], 'valid', doc)
        self.assertEqual(codes, set(), doc)

        # Direct Read-tool check on nonexistent parent typo.
        self.assertTrue(rra.missing_session_artifact_read(
            'claude', 'Read', {'file_path': str(typo_conv)},
            {'success': False, 'value': 'File does not exist.'},
            repo, session.resolve(), { (session / chunk_name).resolve() },
        ))

        # Security negatives: ALL must fail the audit!
        existing_sib = session.parent.parent.parent.parent / 'f4bb9529-9088-484b-b8d4-ea455de8de3d' / 'scratch123' / short_dir / 'session'
        existing_sib.mkdir(parents=True, exist_ok=True)
        symlink_ancestor = session.parent.parent.parent.parent / 'f4bb9529-9088-484b-b8e3-ea455de8de3d'
        os.symlink('/nonexistent/target', symlink_ancestor)
        try:
            negatives = [
                ('existing-sibling-dir', str(existing_sib / chunk_name), f'cat: {existing_sib / chunk_name}: No such file or directory\n'),
                ('symlink-ancestor', str(symlink_ancestor / 'scratch123' / short_dir / 'session' / chunk_name),
                 f"cat: {symlink_ancestor / 'scratch123' / short_dir / 'session' / chunk_name}: No such file or directory\n"),
                ('short-component', str(session.parent.parent / 'shrot' / 'session' / chunk_name),
                 f"cat: {session.parent.parent / 'shrot' / 'session' / chunk_name}: No such file or directory\n"),
                ('distance-too-large', str(session.parent.parent.parent / 'scrXXXX3' / short_dir / 'session' / chunk_name),
                 f"cat: {session.parent.parent.parent / 'scrXXXX3' / short_dir / 'session' / chunk_name}: No such file or directory\n"),
                ('two-diff-dirs', str(session.parent.parent.parent.parent / 'f4bb9529-9088-484b-8b3d-ea455de8de3d' / 'scrach123' / short_dir / 'session' / chunk_name),
                 f"cat: {session.parent.parent.parent.parent / 'f4bb9529-9088-484b-8b3d-ea455de8de3d' / 'scrach123' / short_dir / 'session' / chunk_name}: No such file or directory\n"),
                ('unauthorized-name', str(typo_conv.parent / 'findings.md'),
                 f"cat: {typo_conv.parent / 'findings.md'}: No such file or directory\n"),
                ('sibling-seat-name', str(typo_conv.parent / 'r1-agy-2.json'),
                 f"cat: {typo_conv.parent / 'r1-agy-2.json'}: No such file or directory\n"),
                ('dotdot-traversal', f"{session.parent.parent.parent}/../f4bb9529-9088-484b-8b3d-ea455de8de3d/scratch123/{short_dir}/session/{chunk_name}",
                 f"cat: {session.parent.parent.parent}/../f4bb9529-9088-484b-8b3d-ea455de8de3d/scratch123/{short_dir}/session/{chunk_name}: No such file or directory\n"),
                ('permission-denied', str(typo_conv), f'cat: {typo_conv}: Permission denied\n'),
                ('extra-stdout-line', str(typo_conv), f'leak\ncat: {typo_conv}: No such file or directory\n'),
            ]
            for label, bad_path, err_out in negatives:
                with self.subTest(case=label):
                    neg_doc, _ = self._audit_agy_steps(
                        rra, f'parent-neg-{label}', repo, session, prompt_path, 'agy-1', result_file,
                        pre_cmds + [(f'cat -- {shlex.quote(bad_path)}', 1, err_out, False)] + idx_cmds + post_cmds,
                    )
                    self.assertEqual(neg_doc['status'], 'invalid', (label, neg_doc))
        finally:
            symlink_ancestor.unlink()

    def test_agy_repository_read_budget_multiplier_and_codex_turn_limit(self):
        limits = load('review_limits_agy_budget', LIB / 'review_limits.py')
        for slug in ('gemini-helium-xhigh', 'gemini-4-neon-high', 'google/gemini-4.5-helium-max', 'gemini-4-hydrogen-xhigh'):
            self.assertEqual(limits.repository_read_budget_multiplier_for_model(slug), 12, slug)
            self.assertEqual(limits.repository_refutation_call_reserve_for_model(slug), 48, slug)
            self.assertEqual(limits.repository_expansion_call_limit_for_seat(True, {'path': 'a.py'}, slug), 192, slug)
            self.assertEqual(limits.mandatory_repository_read_limit_for_seat(True, {'path': 'a.py'}, slug), 144, slug)
            self.assertEqual(limits.repository_expansion_call_limit_for_seat(True, None, slug), 240, slug)
            self.assertEqual(limits.mandatory_repository_read_limit_for_seat(True, None, slug), 192, slug)
            self.assertEqual(limits.codex_review_turn_call_limit_for_model(slug), 2, slug)

        for slug in ('gpt-6-luna', 'luna'):
            self.assertEqual(limits.repository_read_budget_multiplier_for_model(slug), 6, slug)
            self.assertEqual(limits.codex_review_turn_call_limit_for_model(slug), 6, slug)

        for slug in ('gpt-6-sol', 'claude-opus-4', None):
            self.assertEqual(limits.repository_read_budget_multiplier_for_model(slug), 1, slug)
            self.assertEqual(limits.codex_review_turn_call_limit_for_model(slug), 2, slug)

    def test_agy_large_no_context_scope_prepares_and_audits_up_to_scaled_limit(self):
        repo = self.root / 'large-agy-repo'
        session = self.root / 'large-agy-session'
        (repo / 'src').mkdir(parents=True)
        (repo / 'tests').mkdir(parents=True)
        session.mkdir()
        self._init_git_repo(repo)

        module_count = 25
        (repo / 'src/lib.py').write_text('def core():\n    return "old"\n', encoding='utf-8')
        for m in range(module_count):
            (repo / f'tests/test_mod_{m:02d}.py').write_text(
                f'from src.lib import core\n\ndef test_mod_{m:02d}():\n    assert core() == "old"\n',
                encoding='utf-8',
            )
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        files_changed = ['src/lib.py']
        (repo / 'src/lib.py').write_text('def core():\n    return "new"\n', encoding='utf-8')
        for m in range(module_count):
            rel = f'tests/test_mod_{m:02d}.py'
            files_changed.append(rel)
            (repo / rel).write_text(
                f'from src.lib import core\n\ndef test_mod_{m:02d}():\n    assert core() == "new"\n',
                encoding='utf-8',
            )

        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\nREV_ROOT={shlex.quote(str(repo))}\nREV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text(''.join(f'{f}\n' for f in files_changed), encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        (session / 'roster.json').write_text(json.dumps({'seats': agy_seats}), encoding='utf-8')

        env = dict(self.clean_env, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='0')
        prep = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(session), '1', '--phase', 'discovery', '--full-seat', 'agy-1'],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)

        ev = load('rev_evidence_agy_large', SCRIPTS / 'rev-evidence.py')
        manifest_path = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(manifest_path.read_text(encoding='utf-8')))
        seat_cap = manifest['task_capacity']['seats']['agy-1']
        self.assertGreater(seat_cap['mandatory_repository_reads'], 16)
        self.assertEqual(seat_cap['mandatory_repository_read_limit'], 192)
        self.assertEqual(seat_cap['repository_expansion_call_limit'], 240)
        self.assertEqual(seat_cap['repository_refutation_call_reserve'], 48)
        ev.validated_manifest(manifest_path, fresh=True)

        prompt_res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check scaled limit',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_res.returncode, 0, prompt_res.stdout + prompt_res.stderr)
        prompt_path = Path(prompt_res.stdout.strip().splitlines()[-1])
        self.assertIn('240 total; finish required reads by call 192', prompt_path.read_text(encoding='utf-8'))

        # Verify read audit accepts up to 240 expansion calls and rejects call 241.
        rra = load('review_read_audit_agy_scaled', LIB / 'review-read-audit.py')
        pre_cmds, idx_cmds, _ = self._build_seat_read_commands(session, manifest, 'agy-1')
        sed_cmd = "sed -n '1,10p' 'tests/test_mod_00.py'"
        sed_out = subprocess.run(
            sed_cmd, shell=True, cwd=repo, capture_output=True, text=True, check=True,
        ).stdout
        ok_step = (sed_cmd, 0, sed_out, False)
        result_file = self.root / 'large-agy-result.json'
        result_file.write_text('{"summary":"No actionable issues found.","findings":[]}\n', encoding='utf-8')
        doc_ok, codes_ok = self._audit_agy_steps(
            rra, 'scaled-ok', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + idx_cmds + [ok_step] * 240,
        )
        self.assertEqual(doc_ok['status'], 'valid', doc_ok)
        self.assertNotIn('repository-expansion-call-limit', codes_ok)
        _, codes_over = self._audit_agy_steps(
            rra, 'scaled-over', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + idx_cmds + [ok_step] * 241,
        )
        self.assertIn('repository-expansion-call-limit', codes_over)

    def test_agy_legacy_unscaled_manifest_validation_and_audit_compat(self):
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 4)
        ]
        ev, repo, session, manifest_path, manifest, env = self._prepare_evidence_fixture(
            'agy-legacy-1x', agy_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        legacy = json.loads(manifest_path.read_text(encoding='utf-8'))
        for seat_name in ('agy-1', 'agy-2', 'agy-3'):
            seat_row = legacy['task_capacity']['seats'][seat_name]
            seat_row['repository_refutation_call_reserve'] = 4
            seat_row['repository_expansion_call_limit'] = 16 if seat_row['repository_source_target'] is not None else 20
            seat_row['mandatory_repository_read_limit'] = seat_row['repository_expansion_call_limit'] - 4
            seat_row['repository_refutation_turns'] = 4
            seat_row['projected_turns'] -= 44
        manifest_path.write_text(json.dumps(legacy), encoding='utf-8')
        ev.validated_manifest(manifest_path, fresh=False)

        prompt_res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1', 'agy-1',
             manifest['assignments']['agy-1']['bundle'], 'check legacy limit',
             '--evidence', str(manifest_path)],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prompt_res.returncode, 0, prompt_res.stdout + prompt_res.stderr)
        prompt_path = Path(prompt_res.stdout.strip().splitlines()[-1])
        legacy_exp = legacy['task_capacity']['seats']['agy-1']['repository_expansion_call_limit']
        rra = load('review_read_audit_agy_legacy_1x', LIB / 'review-read-audit.py')
        pre_cmds, idx_cmds, post_cmds = self._build_seat_read_commands(session, manifest, 'agy-1')
        sed_cmd = "sed -n '1,10p' 'src/lib.py'"
        sed_out = subprocess.run(
            sed_cmd, shell=True, cwd=repo, capture_output=True, text=True, check=True,
        ).stdout
        ok_step = (sed_cmd, 0, sed_out, False)
        result_file = self.root / 'legacy-agy-result.json'
        result_file.write_text('{"summary":"No actionable issues found.","findings":[]}\n', encoding='utf-8')
        doc_ok, codes_ok = self._audit_agy_steps(
            rra, 'legacy-ok', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + idx_cmds + post_cmds + [ok_step] * (legacy_exp - len(post_cmds)),
        )
        self.assertEqual(doc_ok['status'], 'valid', doc_ok)
        self.assertNotIn('repository-expansion-call-limit', codes_ok)
        _, codes_over = self._audit_agy_steps(
            rra, 'legacy-over', repo, session, prompt_path, 'agy-1', result_file,
            pre_cmds + idx_cmds + post_cmds + [ok_step] * (legacy_exp - len(post_cmds) + 1),
        )
        self.assertIn('repository-expansion-call-limit', codes_over)

        tampered = json.loads(manifest_path.read_text(encoding='utf-8'))
        tampered['task_capacity']['seats']['agy-1']['mandatory_repository_read_limit'] += 1
        manifest_path.write_text(json.dumps(tampered), encoding='utf-8')
        with self.assertRaises(ValueError):
            ev.validated_manifest(manifest_path, fresh=False)

    def test_mixed_agy_and_luna_manifest_and_legacy_compat(self):
        mixed_seats = [
            {'seat': 'agy-1', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False},
            {'seat': 'luna-1', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-6-luna', 'effort': 'xhigh', 'extra': False},
            {'seat': 'agy-2', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh', 'extra': False},
        ]
        ev, _repo, _session, manifest_path, manifest, _env = self._prepare_evidence_fixture(
            'agy-mixed-luna', mixed_seats, patch_bytes_target=20000, patch_chunks_mode='auto',
        )
        ev.validated_manifest(manifest_path, fresh=True)
        seats_cap = manifest['task_capacity']['seats']
        self.assertEqual(seats_cap['agy-1']['repository_refutation_call_reserve'], 48)
        self.assertEqual(
            seats_cap['agy-1']['repository_expansion_call_limit'],
            192 if seats_cap['agy-1']['repository_source_target'] is not None else 240,
        )
        self.assertEqual(seats_cap['agy-2']['repository_refutation_call_reserve'], 48)
        self.assertEqual(
            seats_cap['agy-2']['repository_expansion_call_limit'],
            192 if seats_cap['agy-2']['repository_source_target'] is not None else 240,
        )
        self.assertEqual(seats_cap['luna-1']['repository_refutation_call_reserve'], 24)
        self.assertEqual(
            seats_cap['luna-1']['repository_expansion_call_limit'],
            96 if seats_cap['luna-1']['repository_source_target'] is not None else 120,
        )

        # Rewrite only agy seats to legacy 1x budgets; luna-1 stays 6x.
        legacy = json.loads(manifest_path.read_text(encoding='utf-8'))
        for seat_name in ('agy-1', 'agy-2'):
            seat_row = legacy['task_capacity']['seats'][seat_name]
            seat_row['repository_refutation_call_reserve'] = 4
            seat_row['repository_expansion_call_limit'] = 16 if seat_row['repository_source_target'] is not None else 20
            seat_row['mandatory_repository_read_limit'] = seat_row['repository_expansion_call_limit'] - 4
            seat_row['repository_refutation_turns'] = 4
            seat_row['projected_turns'] -= 44
        manifest_path.write_text(json.dumps(legacy), encoding='utf-8')
        ev.validated_manifest(manifest_path, fresh=False)

        tampered_luna = json.loads(manifest_path.read_text(encoding='utf-8'))
        tampered_luna['task_capacity']['seats']['luna-1']['repository_refutation_call_reserve'] = 4
        manifest_path.write_text(json.dumps(tampered_luna), encoding='utf-8')
        with self.assertRaises(ValueError):
            ev.validated_manifest(manifest_path, fresh=False)

        tampered_agy = json.loads(manifest_path.read_text(encoding='utf-8'))
        tampered_agy['task_capacity']['seats']['agy-1']['mandatory_repository_read_limit'] += 1
        manifest_path.write_text(json.dumps(tampered_agy), encoding='utf-8')
        with self.assertRaises(ValueError):
            ev.validated_manifest(manifest_path, fresh=False)

    def test_agy_split_full_state_owner_falls_back_to_owner_budget_past_smaller_codex_chain_floor(self):
        repo = self.root / 'share-floor-repo'
        session = self.root / 'share-floor-session'
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()

        comp_files = [f'src/mod_{i:02d}.py' for i in range(6)]
        for i, rel in enumerate(comp_files):
            imp = f'from src.mod_{i - 1:02d} import fn_{i - 1:02d}\n' if i > 0 else ''
            body = ''.join(f'    k_{j:03d} = "old_{i:02d}_{j:03d}_{"x" * 72}"\n' for j in range(520))
            ret = f'fn_{i - 1:02d}()' if i > 0 else 'k_000'
            (repo / rel).write_text(f'{imp}def fn_{i:02d}():\n{body}    return {ret}\n', encoding='utf-8')
        solo_body = ''.join(f'    s_{j:03d} = "old_{j:03d}_{"y" * 160}"\n' for j in range(1800))
        (repo / 'src/solo.py').write_text(f'def solo():\n{solo_body}    return s_000\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        for i, rel in enumerate(comp_files):
            imp = f'from src.mod_{i - 1:02d} import fn_{i - 1:02d}\n' if i > 0 else ''
            body = ''.join(f'    k_{j:03d} = "new_{i:02d}_{j:03d}_{"x" * 72}"\n' for j in range(520))
            ret = f'fn_{i - 1:02d}()' if i > 0 else 'k_000'
            (repo / rel).write_text(f'{imp}def fn_{i:02d}():\n{body}    return {ret}\n', encoding='utf-8')
        solo_new = ''.join(f'    s_{j:03d} = "new_{j:03d}_{"y" * 160}"\n' for j in range(1800))
        (repo / 'src/solo.py').write_text(f'def solo():\n{solo_new}    return s_000\n', encoding='utf-8')

        all_files = comp_files + ['src/solo.py']
        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('\n'.join(all_files) + '\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 5)
        ]
        (session / 'roster.json').write_text(json.dumps({'seats': agy_seats}), encoding='utf-8')

        cache = self.root / 'small-codex-cache.json'
        cache.write_text(json.dumps({
            'client_version': '0.0.0-test',
            'models': [
                {'slug': 'gpt-6-luna', 'visibility': 'list',
                 'context_window': 300_000, 'effective_context_window_percent': 100,
                 'supported_reasoning_levels': [{'effort': 'xhigh'}]},
                {'slug': 'gpt-6-sol', 'visibility': 'list',
                 'context_window': 300_000, 'effective_context_window_percent': 100,
                 'supported_reasoning_levels': [{'effort': 'xhigh'}]},
            ],
        }), encoding='utf-8')
        env = dict(
            self.clean_env,
            REV_PATCH_CHUNKS='auto',
            REV_SOURCE_CONTEXT='0',
            REVIEW_COUNCIL_CODEX_MODELS_CACHE=str(cache),
        )
        prep = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(session), '1', '--phase', 'discovery'],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)
        ev = load('rev_evidence_share_floor', SCRIPTS / 'rev-evidence.py')
        manifest_path = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(manifest_path.read_text(encoding='utf-8')))
        self.assertIn('shares', manifest)
        ev.validated_manifest(manifest_path, fresh=True)

        # If owner itself has only the small 165k budget, indivisible component overflow still refuses.
        codex_session = self.root / 'codex-small-session'
        codex_session.mkdir(parents=True, exist_ok=True)
        for name in ('scope.env', 'files.txt', 'untracked.txt'):
            (codex_session / name).write_text((session / name).read_text(encoding='utf-8'), encoding='utf-8')
        codex_seats = [
            {'seat': f'codex-{i}', 'lab': 'openai', 'adapter': 'codex',
             'model': 'gpt-6-luna', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 5)
        ]
        (codex_session / 'roster.json').write_text(json.dumps({'seats': codex_seats}), encoding='utf-8')
        env_codex = dict(env, REVIEW_COUNCIL_HOST='codex')
        prep_small = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(codex_session), '1', '--phase', 'discovery'],
            env=env_codex, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertNotEqual(prep_small.returncode, 0)
        self.assertIn('cannot be split', prep_small.stderr)

        # Finding 1 regression: a single indivisible component whose chunk cost exceeds share_capacity(550k)
        # due to packet reserve yet whose unsplit projected total <= 550k must succeed without split refusal.
        single_repo = self.root / 'agy-single-fit-repo'
        single_session = self.root / 'agy-single-fit-session'
        single_session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(single_repo)
        (single_repo / 'src').mkdir()
        big_old = ''.join(f'    v_{j:04d} = "old_{j:04d}_{"a" * 165}"\n' for j in range(2800))
        (single_repo / 'src/big.py').write_text(f'def big():\n{big_old}    return v_0000\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(single_repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(single_repo), 'commit', '-qm', 'base'], check=True)
        sbase = subprocess.run(
            ['git', '-C', str(single_repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        big_new = ''.join(f'    v_{j:04d} = "new_{j:04d}_{"a" * 165}"\n' for j in range(2800))
        (single_repo / 'src/big.py').write_text(f'def big():\n{big_new}    return v_0000\n', encoding='utf-8')
        (single_session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(sbase)}\n'
            f'REV_ROOT={shlex.quote(str(single_repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (single_session / 'files.txt').write_text('src/big.py\n', encoding='utf-8')
        (single_session / 'untracked.txt').write_text('', encoding='utf-8')
        (single_session / 'roster.json').write_text(json.dumps({'seats': agy_seats}), encoding='utf-8')
        prep_single = subprocess.run(
            [sys.executable, str(SCRIPTS / 'rev-evidence.py'), 'prepare',
             str(single_session), '1', '--phase', 'discovery'],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
        self.assertEqual(prep_single.returncode, 0, prep_single.stdout + prep_single.stderr)
        single_man = ev.expand_manifest(json.loads((single_session / 'r1-evidence.manifest.json').read_text(encoding='utf-8')))
        self.assertNotIn('shares', single_man)
        self.assertLessEqual(single_man['task_capacity']['seats']['agy-1']['projected_context_tokens'], 550_000)

    def test_agy_actual_patch_chunk_sizes_accounts_for_short_line_and_visible_limits(self):
        ev = load('rev_evidence_actual_chunks', SCRIPTS / 'rev-evidence.py')
        # 1200 9-byte lines = 10.8 KiB raw (2 naive 8 KiB chunks), while +8 prefix reserve pushes
        # visible bytes to 20.4 KiB (> 16 KiB -> 3 actual chunks).
        short_diff = (''.join(f'+x{i:04d}=1\n' for i in range(1200))).encode('utf-8')
        raw_limit, visible_limit = ev.patch_chunk_limits('agy')
        naive = ev.patch_chunk_sizes(len(short_diff), raw_limit)
        actual = ev.actual_patch_chunk_sizes(short_diff, raw_limit, visible_limit)
        self.assertGreater(len(actual), len(naive))
        self.assertGreater(
            ev.actual_patch_read_tokens(short_diff, raw_limit, visible_limit),
            sum(ev.context_budget.read_tokens(chunk, 'patch') for chunk in naive),
        )
        comp = [{'id': 'c1', 'files': ['src/a.py']}]
        packet = {'required_source_ranges': [], 'shards': []}
        costs = ev.component_context_costs(comp, {'src/a.py': short_diff}, packet, raw_limit, visible_limit)
        self.assertEqual(costs['c1'], ev.actual_patch_read_tokens(short_diff, raw_limit, visible_limit))

    def test_agy_verification_capacity_partitions_connected_specialist(self):
        ev = load('rev_evidence_agy_partition', SCRIPTS / 'rev-evidence.py')
        repo = self.root / 'agy-partition-repo'
        session = self.root / 'agy-partition-session'
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()

        for i in range(6):
            imp = f'from src.mod_{i - 1:02d} import fn_{i - 1:02d}\n' if i > 0 else ''
            body = ''.join(f'    v_{j:03d} = "old_{i:02d}_{j:03d}_{"x" * 70}"\n' for j in range(180))
            ret = f'fn_{i - 1:02d}()' if i > 0 else 'v_000'
            (repo / f'src/mod_{i:02d}.py').write_text(f'{imp}def fn_{i:02d}():\n{body}    return {ret}\n', encoding='utf-8')
        (repo / 'src/consumer.py').write_text(
            'from src.mod_04 import fn_04\ndef consume():\n    return fn_04()\n', encoding='utf-8',
        )
        (repo / 'src/helper_a.py').write_text('def helper_a():\n    return "old_a"\n', encoding='utf-8')
        (repo / 'src/helper_b.py').write_text('def helper_b():\n    return "old_b"\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        base_tree = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD^{tree}'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        for i in range(6):
            imp = f'from src.mod_{i - 1:02d} import fn_{i - 1:02d}\n' if i > 0 else ''
            body = ''.join(f'    v_{j:03d} = "new_{i:02d}_{j:03d}_{"x" * 70}"\n' for j in range(180))
            ret = f'fn_{i - 1:02d}()' if i > 0 else 'v_000'
            (repo / f'src/mod_{i:02d}.py').write_text(f'{imp}def fn_{i:02d}():\n{body}    return {ret}\n', encoding='utf-8')
        (repo / 'src/consumer.py').write_text(
            'from src.mod_00 import fn_00\nfrom src.mod_05 import fn_05\n'
            'def consume():\n    return fn_00(), fn_05()\n',
            encoding='utf-8',
        )
        (repo / 'src/helper_a.py').write_text('def helper_a():\n    return "new_a"\n', encoding='utf-8')
        (repo / 'src/helper_b.py').write_text('def helper_b():\n    return "new_b"\n', encoding='utf-8')

        all_files = sorted(f'src/mod_{i:02d}.py' for i in range(6)) + [
            'src/consumer.py', 'src/helper_a.py', 'src/helper_b.py',
        ]
        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('\n'.join(sorted(all_files)) + '\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 5)
        ]
        roster = {'seats': agy_seats}
        (session / 'roster.json').write_text(json.dumps(roster), encoding='utf-8')

        bundles = ('correctness-boundaries', 'security-state-api',
                   'concurrency-resources-performance', 'tests-observability-maintenance-regression')
        args = argparse.Namespace(
            session=str(session), label='1', phase='verification', head=None,
            assignment=[f'{row["seat"]}={bundle}' for row, bundle in zip(agy_seats, bundles, strict=True)],
            full_seat='agy-4', plan=None, plan_sha256=None, full_plan_review=False,
            parent_assignment=None, same_model_retry=False,
            pr_progress_from=None, pr_progress_head=None, pr_progress_live_head=None,
            pr_progress_tree=None, pr_progress_reason=None, pr_progress_path=[],
            numeric_round=None, numeric_min_rounds=None, numeric_panel=None,
        )
        env = dict(self.clean_env, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='1')
        with patch.dict(os.environ, env, clear=True), \
             patch.object(ev.context_budget, 'AGY_CONTEXT_WINDOW', 160_000):
            ev.prepare(args)

        manifest_path = session / 'r1-evidence.manifest.json'
        manifest_raw = manifest_path.read_bytes()
        manifest_hash = hashlib.sha256(manifest_raw).hexdigest()
        manifest = ev.expand_manifest(json.loads(manifest_raw))

        self.assertTrue(manifest.get('partitioned_shares'))
        self.assertTrue(manifest['source_context'].get('compact_proofs'))
        self.assertNotIn('patch_backed_navigation_reused', manifest['source_context'])
        self.assertIn('agy-1', manifest['shares'])
        self.assertIn('agy-4', manifest['shares'])

        launch = ev.launch_seats(manifest, roster)
        self.assertEqual({logical for _, logical in launch}, {row['seat'] for row in agy_seats})
        assigned = manifest['assignments']
        self.assertEqual(set(assigned), {physical for physical, _ in launch})

        for logical, record in manifest['shares'].items():
            parts = record['seats']
            self.assertGreaterEqual(len(parts), 2)
            claimed = []
            for physical in parts:
                self.assertEqual(assigned[physical]['scope'], 'share')
                self.assertEqual(assigned[physical]['share_of'], logical)
                claimed.extend(assigned[physical]['share_paths'])
            self.assertEqual(len(claimed), len(set(claimed)))
            if logical == 'agy-1':
                self.assertEqual(
                    sorted(claimed),
                    sorted(['src/consumer.py'] + [f'src/mod_{i:02d}.py' for i in range(6)]),
                )

        consumer_seat = next(
            physical for physical in manifest['shares']['agy-1']['seats']
            if 'src/consumer.py' in assigned[physical]['share_paths']
        )
        consumer_row = assigned[consumer_seat]
        self.assertTrue(consumer_row.get('partition_interfaces'))
        self.assertTrue(consumer_row.get('historical_partition_interfaces'))
        all_ifaces = {p for peers in consumer_row['partition_interfaces'].values() for p in peers}
        all_hist = {p for peers in consumer_row['historical_partition_interfaces'].values() for p in peers}
        self.assertIn('src/mod_05.py', all_ifaces)
        self.assertIn('src/mod_04.py', all_hist)

        consumer_pkt = manifest['source_context']['seats'][consumer_seat]
        iface_ranges = [
            row for shard in consumer_pkt['shards'] for row in shard['ranges']
            if 'declaration:partition-interface' in row.get('reasons', [])
        ] + [
            row for row in consumer_pkt['required_source_ranges']
            if 'declaration:partition-interface' in row.get('reasons', [])
        ]
        self.assertTrue(any(row['path'] == 'src/mod_05.py' for row in iface_ranges))
        self.assertTrue(any(row['path'] == 'src/mod_04.py' and row['blob_tree'] == base_tree for row in iface_ranges))

        for seat, cap in manifest['task_capacity']['seats'].items():
            self.assertLessEqual(cap['projected_context_tokens'], cap['context_budget_tokens'], seat)

        with patch.dict(os.environ, env, clear=True):
            ev.validated_manifest(manifest_path, fresh=True)

        panel_tsv = session / 'r1-panel.tsv'
        panel_tsv.write_text(''.join(
            f'{physical}\t{assigned[physical]["bundle"]}\tVerify partitioned change\n'
            for physical, _ in launch
        ), encoding='utf-8')
        prompt_res = subprocess.run(
            [str(SCRIPTS / 'rev-prompt.sh'), str(session), '1',
             '--panel', str(panel_tsv), '--phase', 'verification',
             '--evidence', str(manifest_path), '--vacuity'],
            env=dict(self.clean_env, REVIEW_COUNCIL_HOST='agy'),
            capture_output=True, text=True, check=False, timeout=30,
        )
        self.assertEqual(prompt_res.returncode, 0, prompt_res.stdout + prompt_res.stderr)
        prompt_paths = [Path(line) for line in prompt_res.stdout.splitlines() if line.strip()]
        self.assertEqual(len(prompt_paths), len(launch))
        for prompt_path in prompt_paths:
            text = prompt_path.read_text(encoding='utf-8')
            self.assertEqual(text.count(f'Evidence manifest SHA-256: {manifest_hash}'), 1)

        no_compact = json.loads(manifest_raw)
        no_compact['source_context'].pop('compact_proofs', None)
        with self.assertRaisesRegex(ValueError, 'invalid path-partitioned capacity shares'):
            ev.validate_share_records(no_compact)

        mixed_adapter = json.loads(manifest_raw)
        first_seat = next(iter(mixed_adapter['assignments']))
        mixed_adapter['assignments'][first_seat]['adapter'] = 'codex'
        with self.assertRaisesRegex(ValueError, 'invalid path-partitioned capacity shares'):
            ev.validate_share_records(mixed_adapter)

        bad_phase = json.loads(manifest_raw)
        bad_phase['phase'] = 'discovery'
        with self.assertRaisesRegex(ValueError, 'invalid path-partitioned capacity shares'):
            ev.validate_share_records(bad_phase)

    def test_agy_verification_capacity_partitions_single_oversized_component(self):
        ev = load('rev_evidence_agy_single_comp', SCRIPTS / 'rev-evidence.py')
        repo = self.root / 'agy-single-comp-repo'
        session = self.root / 'agy-single-comp-session'
        session.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / 'src').mkdir()

        for i in range(6):
            imp = f'from src.mod_{i - 1:02d} import fn_{i - 1:02d}\n' if i > 0 else ''
            body = ''.join(f'    v_{j:03d} = "old_{i:02d}_{j:03d}_{"x" * 70}"\n' for j in range(180))
            ret = f'fn_{i - 1:02d}()' if i > 0 else 'v_000'
            (repo / f'src/mod_{i:02d}.py').write_text(f'{imp}def fn_{i:02d}():\n{body}    return {ret}\n', encoding='utf-8')
        (repo / 'src/consumer.py').write_text(
            'from src.mod_05 import fn_05\ndef consume():\n    return fn_05()\n', encoding='utf-8',
        )
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        base = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        for i in range(6):
            imp = f'from src.mod_{i - 1:02d} import fn_{i - 1:02d}\n' if i > 0 else ''
            body = ''.join(f'    v_{j:03d} = "new_{i:02d}_{j:03d}_{"x" * 70}"\n' for j in range(180))
            ret = f'fn_{i - 1:02d}()' if i > 0 else 'v_000'
            (repo / f'src/mod_{i:02d}.py').write_text(f'{imp}def fn_{i:02d}():\n{body}    return {ret}\n', encoding='utf-8')
        (repo / 'src/consumer.py').write_text(
            'from src.mod_00 import fn_00\nfrom src.mod_05 import fn_05\n'
            'def consume():\n    return fn_00(), fn_05()\n',
            encoding='utf-8',
        )

        all_files = sorted(f'src/mod_{i:02d}.py' for i in range(6)) + ['src/consumer.py']
        (session / 'scope.env').write_text(
            f'REV_BASE={shlex.quote(base)}\n'
            f'REV_ROOT={shlex.quote(str(repo))}\n'
            'REV_SCOPE=branch\n',
            encoding='utf-8',
        )
        (session / 'files.txt').write_text('\n'.join(sorted(all_files)) + '\n', encoding='utf-8')
        (session / 'untracked.txt').write_text('', encoding='utf-8')
        agy_seats = [
            {'seat': f'agy-{i}', 'lab': 'google', 'adapter': 'agy',
             'model': 'gemini-helium-xhigh', 'effort': 'xhigh', 'extra': False}
            for i in range(1, 5)
        ]
        roster = {'seats': agy_seats}
        (session / 'roster.json').write_text(json.dumps(roster), encoding='utf-8')

        bundles = ('correctness-boundaries', 'security-state-api',
                   'concurrency-resources-performance', 'tests-observability-maintenance-regression')
        args = argparse.Namespace(
            session=str(session), label='1', phase='verification', head=None,
            assignment=[f'{row["seat"]}={bundle}' for row, bundle in zip(agy_seats, bundles, strict=True)],
            full_seat='agy-4', plan=None, plan_sha256=None, full_plan_review=False,
            parent_assignment=None, same_model_retry=False,
            pr_progress_from=None, pr_progress_head=None, pr_progress_live_head=None,
            pr_progress_tree=None, pr_progress_reason=None, pr_progress_path=[],
            numeric_round=None, numeric_min_rounds=None, numeric_panel=None,
        )
        env = dict(self.clean_env, REV_PATCH_CHUNKS='auto', REV_SOURCE_CONTEXT='1')
        with patch.dict(os.environ, env, clear=True), \
             patch.object(ev.context_budget, 'AGY_CONTEXT_WINDOW', 160_000):
            ev.prepare(args)

        manifest_path = session / 'r1-evidence.manifest.json'
        manifest = ev.expand_manifest(json.loads(manifest_path.read_text(encoding='utf-8')))
        self.assertEqual(len(manifest['components']), 1)
        self.assertTrue(manifest.get('partitioned_shares'))
        self.assertTrue(manifest['source_context'].get('compact_proofs'))
        self.assertIn('agy-4', manifest['shares'])
        for seat, cap in manifest['task_capacity']['seats'].items():
            self.assertLessEqual(cap['projected_context_tokens'], cap['context_budget_tokens'], seat)
        with patch.dict(os.environ, env, clear=True):
            ev.validated_manifest(manifest_path, fresh=True)


if __name__ == '__main__':
    unittest.main()
