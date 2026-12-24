import contextlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'claudeswap.py'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # cost_web


def load(root):
    m = runpy.run_path(str(SCRIPT))
    g = m['main'].__globals__
    g['HOME'] = str(root)
    g['STATE_ROOT'] = str(root / '.claudeswap')
    g['BACKUP_ROOT'] = str(root / '.claudeswap/backups')
    g['SLOTS'] = [m['_slot']('claude' if i == 1 else f'claude{i}',
        str(root / ('.claude' if i == 1 else f'.claude{i}')),
        str(root / '.claude.json' if i == 1 else root / f'.claude{i}/.claude.json'))
        for i in range(1, 11)]
    g['real_running_sessions'] = g['running_sessions']
    g['running_sessions'] = lambda: []
    g['activate'] = lambda slots: None  # gerçek API/claude çağrısı yapma
    return g


class SwapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.slots = self.g['SLOTS']
        self.seed(0, 'one@example.test')

    def seed(self, index, email):
        s = self.slots[index]
        Path(s['dir']).mkdir(exist_ok=True)
        Path(s['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': email}, 'theme': str(index)}))
        Path(s['creds']).write_text(json.dumps({'claudeAiOauth': {'accessToken': email}}))

    def call(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.g['main'](['claudeswap', *args])

    def snapshot(self):
        return {(s['name'], k): self.g['read_bytes'](s[k]) for s in self.slots for k in ('json', 'creds')}

    def test_all_slots_and_roundtrip(self):
        for slot in self.slots[1:]:
            token = Path(self.slots[0]['creds']).read_bytes()
            self.call(slot['name'])
            self.assertFalse(Path(self.slots[0]['creds']).exists())
            self.assertEqual(Path(slot['creds']).read_bytes(), token)
            self.assertEqual(json.loads(Path(self.slots[0]['json']).read_text()), {'theme': '0'})
            self.call('one')
            self.assertEqual(Path(self.slots[0]['creds']).read_bytes(), token)

    def test_empty_idempotent(self):
        self.call('empty')
        before = self.snapshot()
        self.call('empty')
        self.assertEqual(before, self.snapshot())
        self.assertTrue(Path(self.slots[1]['creds']).exists())

    def test_full_and_ambiguous(self):
        for i in range(1, 10): self.seed(i, 'one@other.test')
        before = self.snapshot()
        for args in [('empty',), ('one',), ('claude11',), ('claude2', 'invalid'), ('a','b','c')]:
            with self.assertRaises(SystemExit): self.call(*args)
            self.assertEqual(before, self.snapshot())

    def test_bad_empty_candidate(self):
        slot = self.slots[1]
        Path(slot['dir']).mkdir()
        for bad in [b'{broken', b'[]', b'null', b'\xff']:
            Path(slot['json']).write_bytes(bad)
            before = self.snapshot()
            with self.assertRaises(SystemExit): self.call('empty')
            self.assertEqual(before, self.snapshot())

    def test_invalid_credentials_rejected(self):
        for bad in [b'broken', b'[]', b'{"claudeAiOauth": "wrong"}']:
            Path(self.slots[0]['creds']).write_bytes(bad)
            before = self.snapshot()
            with self.assertRaises(SystemExit): self.call('claude3')
            self.assertEqual(before, self.snapshot())

    def test_each_write_failure_restores(self):
        original = self.g['atomic_write']
        for failure_at in range(1, 5):
            calls = [0]
            def fail(path, data, private=False):
                calls[0] += 1
                if calls[0] == failure_at: raise OSError('test')
                original(path, data)
            self.g['atomic_write'] = fail
            before = self.snapshot()
            with self.assertRaises(SystemExit): self.call('claude3')
            self.assertEqual(before, self.snapshot())
        self.g['atomic_write'] = original

    def test_rollback_failure_reports_backup_and_attempts_all_files(self):
        calls = []
        def fail(path, data, private=False):
            calls.append(path)
            raise OSError('test')
        self.g['atomic_write'] = fail
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.g['main'](['claudeswap', 'claude3'])
        self.assertEqual(len(calls), 5)
        self.assertIn('Kurtarma yedeği:', err.getvalue())
        self.assertTrue(list((self.root / '.claudeswap/backups').glob('*/claude.credentials.json')))

    def test_concurrent_opposite_swaps(self):
        before = Path(self.slots[0]['creds']).read_bytes()
        bootstrap = "import runpy,sys; m=runpy.run_path(sys.argv[1]); g=m['load'](m['Path'](sys.argv[2])); g['main'](['claudeswap',*sys.argv[3:]])"
        procs = [subprocess.Popen([sys.executable, '-c', bootstrap, __file__, str(self.root),
                  *(['claude','claude3'] if i % 2 else ['claude3','claude'])],
                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(12)]
        for p in procs:
            _, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
        self.assertEqual(Path(self.slots[0]['creds']).read_bytes(), before)
        self.assertFalse(Path(self.slots[2]['creds']).exists())


class ApproveMovesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.slots = self.g['SLOTS']
        self.seed(0, 'ali@ornek.test', 'A', 'OA')
        self.seed(1, 'veli@ornek.test', 'B', 'OB')

    def seed(self, index, email, uuid, org):
        s = self.slots[index]
        Path(s['dir']).mkdir(exist_ok=True)
        Path(s['json']).write_text(json.dumps({'oauthAccount': {
            'emailAddress': email, 'accountUuid': uuid, 'organizationUuid': org},
            'approvedAccountMoves': {'login:X:OX>login:Y:OY': True}}))
        Path(s['creds']).write_text(json.dumps({'claudeAiOauth': {'accessToken': email}}))

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.g['main'](['claudeswap', *args])
        return out.getvalue()

    def moves(self, index):
        return json.loads(Path(self.slots[index]['json']).read_text()).get('approvedAccountMoves')

    def test_swap_approves_both_ways_in_both_profiles(self):
        self.assertIn('hesap sorusu çıkmaz', self.call('claude', 'claude2'))
        want = {'login:X:OX>login:Y:OY': True, 'login:A:OA>login:B:OB': True, 'login:B:OB>login:A:OA': True}
        self.assertEqual(self.moves(0), want)
        self.assertEqual(self.moves(1), want)
        self.assertEqual(json.loads(Path(self.slots[0]['json']).read_text())['oauthAccount']['emailAddress'],
                         'veli@ornek.test')

    def test_missing_ids_write_nothing(self):
        Path(self.slots[1]['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': 'veli@ornek.test'}}))
        self.call('claude', 'claude2')
        self.assertEqual(self.moves(0), {'login:X:OX>login:Y:OY': True})


class ExpiryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.g = load(Path(self.tmp.name))
        self.g['USE_COLOR'] = False
        for name in ('bold', 'dim', 'red', 'green', 'yellow'):
            self.g[name] = lambda s: s

    def test_list_columns(self):
        self.g['fetch_live'] = lambda i: {**i, 'status': 'test'}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['cmd_list']()
        self.assertNotIn('TOKEN BİTİŞ', out.getvalue())   # kullanıcı isteğiyle kaldırıldı
        self.assertIn('RESET', out.getvalue())

    def test_list_hides_sessions_process_shows_them(self):
        called = []
        self.g['fetch_live'] = lambda i: {**i, 'status': 'test'}
        self.g['running_sessions'] = lambda: called.append(1) or []
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['dispatch'](['clsw', 'list'])
        self.assertEqual(called, [])
        self.assertNotIn('Açık oturumlar\n', out.getvalue())
        self.assertIn('clsw process', out.getvalue())
        for cmd in ('process', 'proc', 'oturum', 'ps'):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.g['dispatch'](['clsw', cmd])
            self.assertIn('Açık oturumlar', out.getvalue(), cmd)
            self.assertNotIn('Hesaplar', out.getvalue(), cmd)

    def test_resets_cell(self):
        from datetime import datetime, timezone
        cell = self.g['resets_cell']
        now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
        grant = lambda **kw: {'resets_left': 1, 'ends_at': '2026-12-10T09:00:00+00:00',
                              'clears': ['five_hour', 'seven_day'], 'type': 'full', **kw}
        u = lambda *gs: {'cedar_ember': {'eligible': True, 'grants': list(gs)}}
        fable = grant(id='f', gives_back_weekly=True, ends_at='2027-03-09T07:59:00+00:00')
        self.assertEqual(cell(u(fable, grant(id='a')), now), '1 tam 10 Ara\n1 Fable 9 Mar')
        # aynı türler toplanır, en yakın bitiş gösterilir
        self.assertEqual(cell(u(grant(), grant(resets_left=2, ends_at='2026-11-30T09:00:00+00:00')), now),
                         '3 tam 30 Kas')
        # type yoksa clears'tan türetilir
        self.assertEqual(cell(u(grant(type=None, clears=['five_hour'])), now), '1 5 saat 10 Ara')
        self.assertEqual(cell(u(grant(type=None, clears=['seven_day'])), now), '1 Hafta 10 Ara')
        # kullanılmış, duraklatılmış, süresi geçmiş ve bozuk kayıtlar sayılmaz
        for bad in (grant(resets_left=0), grant(paused=True), grant(ends_at='2026-11-01T00:00:00+00:00'),
                    grant(resets_left=True), grant(resets_left='1'), 'x'):
            self.assertEqual(cell(u(bad), now), '-', bad)
        self.assertEqual(cell(u(grant(ends_at=None)), now), '1 tam')
        for missing in (None, {}, {'cedar_ember': None}, {'cedar_ember': {'eligible': False, 'grants': []}}):
            self.assertEqual(cell(missing, now), '-')

    def test_print_table_multiline(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['print_table'](['A', 'RESET', 'B'], [['x', '1 tam\n1 Fable (9 Mar)', 'ok'], ['yy', '-', 'z']])
        self.assertEqual(out.getvalue().splitlines(), [
            '  A   RESET            B',
            '  x   1 tam            ok',
            '      1 Fable (9 Mar)',
            '  yy  -                z',
        ])

    def test_cli_user_agent(self):
        ua = self.g['cli_user_agent']()   # test HOME'unda claude yok → sabit sürüm
        self.assertRegex(ua, r'^claude-cli/\d+\.\d+\.\d+ \(external, cli\)$')
        self.assertIn('cedar_ember=1', self.g['USAGE_PATH'])


class ActivateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.slots = self.g['SLOTS']

    def fake_live(self, **extra):
        self.g['fetch_live'] = lambda i: {**i, **extra}

    def info(self, token='t'):
        return {'slot': self.slots[1], 'exists': True, 'oauth': {'accessToken': token} if token else {}, 'email': 'x@y'}

    def test_needs_activation(self):
        na = self.g['needs_activation']
        self.g['slot_info'] = lambda s: self.info()
        cases = [
            ({'usage': {'five_hour': {'utilization': 0.0, 'resets_at': None}}}, True),
            ({'usage': {'five_hour': None}}, True),
            ({'usage': {}}, True),
            ({'usage': {'five_hour': {'utilization': 4.0, 'resets_at': '2026-11-18T18:20:00+00:00'}}}, False),
            ({'status': 'token süresi dolmuş', 'stale': True}, True),
            ({'status': 'token geçersiz'}, False),
            ({'status': 'limit bilgisi alınamadı (URLError)'}, False),
        ]
        for extra, want in cases:
            self.fake_live(**extra)
            self.assertEqual(bool(na(self.slots[1])), want, extra)
        self.g['slot_info'] = lambda s: self.info(token=None)
        self.fake_live(usage={'five_hour': None})
        self.assertIsNone(na(self.slots[1]))

    def test_claude_command_env(self):
        import os
        os.environ['CLAUDE_CONFIG_DIR'] = '/elsewhere'
        os.environ['CLAUDE_CODE_OAUTH_TOKEN'] = 'leak'
        try:
            cmd, env = self.g['claude_command'](self.slots[0])
            self.assertNotIn('CLAUDE_CONFIG_DIR', env)
            self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', env)
            cmd, env = self.g['claude_command'](self.slots[2])
            self.assertEqual(env['CLAUDE_CONFIG_DIR'], self.slots[2]['dir'])
            self.assertIn('-p', cmd)
            self.assertEqual(cmd[cmd.index('-p') + 1], 'sadece ok yaz')
        finally:
            del os.environ['CLAUDE_CONFIG_DIR'], os.environ['CLAUDE_CODE_OAUTH_TOKEN']

    def test_activate_only_needed_slots(self):
        m = runpy.run_path(str(SCRIPT))
        g = m['activate'].__globals__
        sent = []
        g['needs_activation'] = lambda s: {'slot': s, 'email': s['name']} if s['name'] == 'claude3' else None
        g['send_first_message'] = lambda s: (sent.append(s['name']), (True, 'ok'))[1]
        g['window_after'] = lambda s: {'utilization': 1.0, 'resets_at': None}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            g['activate']([g['SLOTS'][0], g['SLOTS'][2]])
        self.assertEqual(sent, ['claude3'])
        self.assertIn('aktif', out.getvalue())

    def test_dispatch_returns_changed_slots(self):
        for i, e in ((0, 'one@example.test'), (2, 'three@example.test')):
            s = self.slots[i]
            Path(s['dir']).mkdir(exist_ok=True)
            Path(s['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': e}}))
            Path(s['creds']).write_text(json.dumps({'claudeAiOauth': {'accessToken': e}}))
        got = []
        self.g['activate'] = lambda slots: got.append([s['name'] for s in slots])
        with contextlib.redirect_stdout(io.StringIO()):
            self.g['main'](['claudeswap', 'three'])
            self.g['main'](['claudeswap', 'three'])   # zaten claude'da → değişiklik yok
        self.assertEqual(got, [['claude', 'claude3'], []])



def iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')


def asst(mid, ts, out_tokens, inp=0, tools=(), model='claude-opus-5-5', cwd='/x'):
    content = [{'type': 'tool_use', 'id': t, 'name': 'Agent', 'input': {}} for t in tools] or [{'type': 'text', 'text': 'ok'}]
    return {'type': 'assistant', 'timestamp': iso(ts), 'cwd': cwd, 'entrypoint': 'cli', 'requestId': 'req_' + mid,
            'message': {'id': mid, 'model': model, 'content': content,
                        'usage': {'input_tokens': inp, 'output_tokens': out_tokens, 'cache_read_input_tokens': 0,
                                  'cache_creation_input_tokens': 0,
                                  'cache_creation': {'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0}}}}


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in records), encoding='utf-8')


class CostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.g['USE_COLOR'] = False
        self.g['busy_session_ids'] = lambda: set()
        self.slots = self.g['SLOTS']
        self.t0 = __import__('time').time() - 3600

    def seed_account(self, index, email, uuid):
        s = self.slots[index]
        Path(s['dir']).mkdir(exist_ok=True)
        Path(s['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': email, 'accountUuid': uuid}}))
        Path(s['creds']).write_text(json.dumps({'claudeAiOauth': {'accessToken': email}}))

    def seed_sessions(self):
        t0, cwd_a = self.t0, '/srv/ornek/bot'
        chan = ('<channel source="ornek" chat_id="-100" message_id="1" user="ali" user_id="42" '
                'ts="x">merhaba bot</channel>')
        a = Path(self.slots[0]['dir']) / 'projects' / '-bot' / 'sessA.jsonl'
        write_jsonl(a, [
            {'type': 'session-owner', 'accountUuid': 'U1', 'sessionId': 'sessA'},
            {'type': 'user', 'isMeta': True, 'origin': {'kind': 'channel', 'server': 'plugin:ornek-kanal'},
             'turnOrigin': 'peer', 'timestamp': iso(t0), 'cwd': cwd_a, 'entrypoint': 'cli', 'message': {'content': chan}},
            asst('msg_1', t0 + 1, 100, inp=1000, tools=['toolu_A'], cwd=cwd_a),
            asst('msg_1', t0 + 2, 100, inp=1000, tools=['toolu_A'], cwd=cwd_a),        # akış tekrarı: bir kez sayılır
            {'type': 'user', 'timestamp': iso(t0 + 3), 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_A'}]}},
            {'type': 'user', 'origin': {'kind': 'human'}, 'promptSource': 'typed', 'turnOrigin': 'human',
             'timestamp': iso(t0 + 60), 'cwd': cwd_a, 'entrypoint': 'cli', 'message': {'content': 'yerel iş'}},
            asst('msg_2', t0 + 61, 1000, cwd=cwd_a),
            {'type': 'user', 'isMeta': True, 'origin': {'kind': 'task-notification'}, 'turnOrigin': 'task_notification',
             'timestamp': iso(t0 + 120), 'cwd': cwd_a,
             'message': {'content': '<task-notification><tool-use-id>toolu_A</tool-use-id></task-notification>'}},
            asst('msg_3', t0 + 121, 500, cwd=cwd_a),
        ])
        sub = a.parent / 'sessA' / 'subagents' / 'agent-x.jsonl'
        write_jsonl(sub, [asst('msg_s1', t0 + 10, 2000)])
        (sub.parent / 'agent-x.meta.json').write_text(json.dumps({'toolUseId': 'toolu_A'}))
        b = Path(self.slots[1]['dir']) / 'projects' / '-is' / 'sessB.jsonl'
        pm = '/srv/ornek/is'
        write_jsonl(b, [
            {'type': 'session-owner', 'accountUuid': 'U2', 'sessionId': 'sessB'},
            {'type': 'user', 'promptSource': 'sdk', 'turnOrigin': 'sdk', 'timestamp': iso(t0 + 30), 'cwd': pm,
             'entrypoint': 'sdk-cli', 'message': {'content': 'Sürüm kararını ver; son satır tek JSON.'}},
            asst('msg_1', t0 + 31, 100, inp=1000, cwd=pm),                          # kopyalanmış geçmiş: sayılmaz
            asst('msg_b2', t0 + 32, 1000, model='claude-sonnet-5-5', cwd=pm),
        ])

    def test_message_cost(self):
        mc = self.g['message_cost']
        u = {'input_tokens': 1_000_000, 'output_tokens': 1_000_000, 'cache_read_input_tokens': 1_000_000,
             'cache_creation_input_tokens': 2_000_000,
             'cache_creation': {'ephemeral_5m_input_tokens': 1_000_000, 'ephemeral_1h_input_tokens': 1_000_000},
             'server_tool_use': {'web_search_requests': 2}}
        self.assertAlmostEqual(mc(u, 'claude-opus-5-5')[0], 4 + 20 + 0.2 + 5 + 8 + 0.02)
        self.assertAlmostEqual(mc(u, 'claude-haiku-5-5')[0], 0.1 + 0.5 + 0.01 + 0.125 + 0.2 + 0.02)
        old = {'input_tokens': 0, 'output_tokens': 0, 'cache_creation_input_tokens': 1_000_000}
        self.assertAlmostEqual(mc(old, 'claude-sonnet-5-5')[0], 2.5)          # ayrımsız yazma → 5 dk fiyatı
        usd, exact = mc(u, 'claude-opus-9-9')
        self.assertFalse(exact)
        self.assertGreater(usd, 0)
        self.assertEqual(mc(u, 'gpt-x'), (0.0, False))

    def test_turns_notification_subagent_and_dedupe(self):
        self.seed_sessions()
        rows = self.g['cost_rows'](self.t0 - 60)
        self.assertEqual([r['src'] for r in rows], ['kanal', 'p', 'terminal'])
        tg, p, tmux = rows
        self.assertAlmostEqual(tg['usd'], (1000 * 4 + 100 * 20 + 500 * 20 + 2000 * 20) / 1e6)
        self.assertEqual(tg['text'], 'merhaba bot')
        self.assertNotIn('tag', tg)                                         # kanal etiketindeki kişi bilgisi tutulmaz
        self.assertEqual(tg['accts'], ['U1'])
        self.assertAlmostEqual(tmux['usd'], 1000 * 20 / 1e6)
        self.assertAlmostEqual(p['usd'], 1000 * 10 / 1e6)                    # msg_1 kopyası sayılmadı
        self.assertEqual(p['job'], '/srv/ornek/is')
        self.assertEqual(p['slot'], 'claude2')
        # önbellekten aynı sonuç
        self.assertTrue((self.root / '.claudeswap' / 'cost-cache.json').exists())
        again = self.g['cost_rows'](self.t0 - 60)
        self.assertEqual([round(r['usd'], 9) for r in again], [round(r['usd'], 9) for r in rows])

    def test_tokens_follow_cost_rules(self):
        self.seed_sessions()
        tg, p, tmux = self.g['cost_rows'](self.t0 - 60)
        self.assertEqual(tg['tokens'], [1000, 100 + 500 + 2000, 0, 0])   # akış tekrarı bir kez, alt-agent dahil
        self.assertEqual(p['tokens'], [0, 1000, 0, 0])                   # kopyalanmış msg_1 sayılmaz
        self.assertEqual(tmux['tokens'], [0, 1000, 0, 0])
        self.assertEqual(self.g['usage_tokens']({'input_tokens': 3, 'output_tokens': 4, 'cache_read_input_tokens': 5,
                                                 'cache_creation_input_tokens': 6}), [3, 4, 5, 6])

    def test_collapse_and_session_rows(self):
        base = {'src': 'p', 'job': 'j', 'text': 'Sadece OK yaz.', 'usd': 0.01, 'accts': ['U1'], 'running': False,
                'exact': True, 'count': 1, 'models': {}, 'slot': 'claude', 'end': 0, 'channel': False}
        rows = [dict(base, ts=i, sid=f's{i}') for i in range(4)] + [dict(base, ts=9, sid='big', usd=1.0, text='iş')]
        out = self.g['collapse_rows'](rows)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]['count'], 4)
        self.assertAlmostEqual(out[0]['usd'], 0.04)
        self.seed_sessions()
        sess = self.g['session_rows'](self.g['cost_rows'](self.t0 - 60))
        self.assertEqual(len(sess), 2)
        self.assertEqual(sess[0]['n'], 2)
        self.assertEqual(sess[0]['src'], 'kanal')

    def test_swap_is_logged_and_shown(self):
        self.seed_account(0, 'one@example.test', 'U1')
        self.seed_account(2, 'three@example.test', 'U3')
        self.seed_sessions()
        with contextlib.redirect_stdout(io.StringIO()):
            self.g['main'](['clsw', 'claude3'])
        log = [json.loads(l) for l in (self.root / '.claudeswap' / 'swaps.jsonl').read_text().splitlines()]
        self.assertEqual(log[0]['profiller'], {'claude': ['one@example.test', 'three@example.test'],
                                               'claude3': ['three@example.test', 'one@example.test']})
        self.assertEqual(len(self.g['swap_events']()), 1)                   # yedek klasörü aynı değişimi tekrarlamaz
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['main'](['clsw', 'cost', 'hepsi'])
        text = out.getvalue()
        self.assertIn('HESAP DEĞİŞİKLİĞİ YAPILDI', text)
        self.assertIn('claude: one@example.test → three@example.test', text)
        self.assertIn('kanal', text)
        self.assertIn('claude -p', text)
        self.assertIn('/srv/ornek/is', text)
        self.assertIn('Toplam:', text)
        self.assertIn('one ', text)                                         # U1 → one@… hesap adı

    def test_swap_backfill_from_backup(self):
        import os
        d = self.root / '.claudeswap' / 'backups' / '20261101-120000'
        d.mkdir(parents=True)
        (d / 'claude.claude.json').write_text(json.dumps({'oauthAccount': {'emailAddress': 'a@x', 'accountUuid': 'UA'}}))
        (d / 'claude4.claude.json').write_text(json.dumps({'oauthAccount': {'emailAddress': 'b@x', 'accountUuid': 'UB'}}))
        os.utime(d, (1, 1))
        ev = self.g['swap_events']()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]['profiller'], {'claude': ['a@x', 'b@x'], 'claude4': ['b@x', 'a@x']})
        self.assertEqual(self.g['acct_label']('UB'), 'b')
        book = json.loads((self.root / '.claudeswap' / 'accounts.json').read_text())
        self.assertIn('20261101-120000', book['yedekler'])

    def test_parse_cost_args(self):
        import time
        pa = self.g['parse_cost_args']
        o = pa([])
        self.assertEqual((o['label'], o['limit'], o['mode'], o['src']), ('son 24 saat', 60, 'istem', None))
        o = pa(['3g', 'hepsi', 'oturum', 'kanal'])
        self.assertAlmostEqual(o['since'], time.time() - 3 * 86400, delta=5)
        self.assertEqual((o['label'], o['limit'], o['mode'], o['src']), ('son 3 gün', None, 'oturum', {'kanal'}))
        o = pa(['dün', '200'])
        self.assertEqual(o['until'] - o['since'] in (82800, 86400, 90000), True)
        self.assertEqual(o['limit'], 200)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            pa(['saçma'])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            pa(['geçiş'])                                                   # kayıtlı geçiş yok

    def test_swap_range(self):
        log = self.root / '.claudeswap' / 'swaps.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps({'ts': ts, 'profiller': {'claude': [a, b], 'claude3': [b, a]}}) + '\n'
                               for ts, a, b in [(1000.0, 'x@t', 'y@t'), (2000.0, 'y@t', 'z@t'), (3000.0, 'z@t', None)]))
        pa = self.g['parse_cost_args']
        o = pa(['geçiş'])
        self.assertEqual((o['since'], o['until']), (3000.0, None))
        self.assertIn('son hesap geçişinden beri', o['label'])
        self.assertIn('claude: z → giriş yok', o['label'])
        self.assertEqual(pa(['gecis2'])['since'], 2000.0)
        self.assertEqual(pa(['3geçiş', '200'])['since'], 1000.0)
        o = pa(['geçiş5'])                                                  # fazlası istenirse en eskisi
        self.assertEqual(o['since'], 1000.0)
        self.assertIn('yalnız 3 geçiş kayıtlı', o['label'])

    def test_truncation_shown_on_top(self):
        self.seed_sessions()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['main'](['clsw', 'cost', '1'])
        lines = out.getvalue().splitlines()
        self.assertIn('yalnız en yeni 1 tanesi gösteriliyor', lines[1])
        self.assertIn('clsw cost hepsi', lines[1])

    def test_short_model(self):
        sm = self.g['short_model']
        self.assertEqual(sm('claude-opus-5-5'), 'opus 5.5')
        self.assertEqual(sm('claude-opus-5'), 'opus 5')
        self.assertEqual(sm('claude-fable-5-2'), 'fable 5.2')



class RefreshTests(unittest.TestCase):
    """clsw list: süresi geçmiş access token'ı Claude Code gibi yeniler (kilit + CAS)."""

    def setUp(self):
        import time
        from unittest import mock
        self.time, self.mock = time, mock
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.slot = self.g['SLOTS'][1]
        Path(self.slot['dir']).mkdir()
        self.now_ms = int(time.time() * 1000)
        self.write(accessToken='old-at', refreshToken='old-rt', expiresAt=self.now_ms - 1000,
                   refreshTokenExpiresAt=self.now_ms + 10 * 86400000, scopes=['user:inference', 'user:profile'],
                   subscriptionType='pro', rateLimitTier='default_claude_ai')
        self.posts = []

    def write(self, **o):
        Path(self.slot['creds']).write_text(json.dumps({'claudeAiOauth': o, 'other': 1}))

    def creds(self):
        return json.loads(Path(self.slot['creds']).read_text())

    def respond(self, payload=None, code=200, during=None):
        test = self

        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def urlopen(req, timeout=None):
            test.posts.append((req.full_url, json.loads(req.data), dict(req.headers)))
            if during:
                during()
            if code != 200:
                import urllib.error
                raise urllib.error.HTTPError(req.full_url, code, 'x', {}, io.BytesIO(json.dumps(payload).encode()))
            return R(json.dumps(payload).encode())
        return self.mock.patch('urllib.request.urlopen', urlopen)

    def test_refreshes_and_keeps_other_fields(self):
        with self.respond({'access_token': 'new-at', 'refresh_token': 'new-rt', 'expires_in': 28800,
                           'refresh_token_expires_in': 30 * 86400, 'scope': 'user:inference user:profile'}):
            self.assertIsNone(self.g['refresh_oauth'](self.slot))
        url, body, headers = self.posts[0]
        self.assertEqual(url, 'https://platform.claude.com/v1/oauth/token')
        self.assertEqual(body, {'grant_type': 'refresh_token', 'refresh_token': 'old-rt',
                                'client_id': '9d1c250a-e61b-44d9-88ed-5944d1962f5e',
                                'scope': 'user:inference user:profile'})
        c = self.creds()
        o = c['claudeAiOauth']
        self.assertEqual((o['accessToken'], o['refreshToken']), ('new-at', 'new-rt'))
        self.assertGreater(o['expiresAt'], self.now_ms + 28000 * 1000)
        self.assertEqual(o['refreshTokenExpiresAt'], self.now_ms + 10 * 86400000)   # uzatılmaz (min)
        self.assertEqual((o['subscriptionType'], o['rateLimitTier'], c['other']), ('pro', 'default_claude_ai', 1))
        self.assertFalse(Path(self.slot['dir'], '.oauth_refresh.lock').exists())
        self.assertFalse(Path(self.slot['dir'] + '.lock').exists())

    def test_busy_lock_is_left_alone(self):
        for lock in (Path(self.slot['dir'], '.oauth_refresh.lock'), Path(self.slot['dir'] + '.lock')):
            lock.mkdir()
            with self.respond({'access_token': 'x', 'expires_in': 1}):
                self.assertEqual(self.g['refresh_oauth'](self.slot), 'kilit dolu')
            lock.rmdir()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.creds()['claudeAiOauth']['accessToken'], 'old-at')
        self.assertFalse(Path(self.slot['dir'], '.oauth_refresh.lock').exists())   # başkasının kilidine dokunmaz

    def test_cas_does_not_overwrite_sibling_write(self):
        sibling = lambda: self.write(accessToken='sib-at', refreshToken='sib-rt', expiresAt=self.now_ms + 9e6)
        with self.respond({'access_token': 'new-at', 'expires_in': 28800}, during=sibling):
            self.assertEqual(self.g['refresh_oauth'](self.slot), 'dosya yenileme sırasında değişti')
        self.assertEqual(self.creds()['claudeAiOauth']['accessToken'], 'sib-at')

    def test_invalid_grant_and_errors(self):
        with self.respond({'error': 'invalid_grant'}, code=400):
            self.assertEqual(self.g['refresh_oauth'](self.slot), 'token geçersiz')
        with self.respond({'error': 'x'}, code=500):
            self.assertEqual(self.g['refresh_oauth'](self.slot), 'yenileme hatası (500)')
        with self.respond({'nope': 1}):
            self.assertEqual(self.g['refresh_oauth'](self.slot), 'yenileme yanıtı bozuk')
        self.assertEqual(self.creds()['claudeAiOauth']['accessToken'], 'old-at')

    def test_refresh_if_stale(self):
        info = self.g['slot_info'](self.slot)
        with self.respond({'error': 'invalid_grant'}, code=400):
            out = self.g['refresh_if_stale'](info)
        self.assertEqual(self.g['fetch_live'](out)['status'], 'token geçersiz')
        with self.respond({'access_token': 'new-at', 'expires_in': 28800}):
            out = self.g['refresh_if_stale'](info)
        self.assertEqual(out['oauth']['accessToken'], 'new-at')
        n = len(self.posts)
        self.assertIs(self.g['refresh_if_stale'](out), out)          # geçerli token'a dokunmaz
        self.write(accessToken='a', refreshToken='r', expiresAt=self.now_ms - 1, refreshTokenExpiresAt=self.now_ms - 1)
        stale_login = self.g['slot_info'](self.slot)
        self.assertIs(self.g['refresh_if_stale'](stale_login), stale_login)   # giriş bitmiş: /login gerekir
        self.assertEqual(len(self.posts), n)


class UsageFallbackTests(unittest.TestCase):
    def setUp(self):
        import urllib.error
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.g['USE_COLOR'] = False
        s = self.g['SLOTS'][0]
        Path(s['dir']).mkdir(exist_ok=True)
        Path(s['creds']).write_text(json.dumps({'claudeAiOauth': {
            'accessToken': 'tok', 'refreshToken': 'r', 'expiresAt': 9e12, 'accountUuid': 'U-ayse'}}))
        Path(s['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': 'ayse@example.test', 'accountUuid': 'U-ayse'}}))
        self.usage_calls = 0
        self.measures = []

        def api_get(token, path):
            if path == 'profile':
                return {'account': {'email': 'ayse@example.test', 'uuid': 'U-ayse'}}
            self.usage_calls += 1
            raise urllib.error.HTTPError('u', 429, 'Too Many Requests', {'Retry-After': '199'}, None)
        self.g['api_get'] = api_get
        self.g['measure_usage'] = lambda slot, token: self.measures.append(token) or {
            'seven_day': {'utilization': 1.0, 'resets_at': '2026-11-28T20:00:00+00:00'}}

    def test_429_uses_measurement_then_cache(self):
        info = self.g['fetch_live'](self.g['slot_info'](self.g['SLOTS'][0]))
        self.assertNotIn('status', info)
        self.assertEqual(info['usage']['seven_day']['utilization'], 1.0)
        self.assertEqual(info['usage_src'], 'olcum')
        self.assertEqual(self.measures, ['tok'])
        info2 = self.g['fetch_live'](self.g['slot_info'](self.g['SLOTS'][0]))   # 5 dk içinde: yeniden ölçülmez
        self.assertEqual(self.measures, ['tok'])
        self.assertEqual(info2['usage']['seven_day']['utilization'], 1.0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['cmd_list']()
        self.assertIn('yedek ölçüm', out.getvalue())
        self.assertIn('%1', out.getvalue())

    def test_429_without_measurement_shows_error(self):
        self.g['measure_usage'] = lambda slot, token: None
        info = self.g['fetch_live'](self.g['slot_info'](self.g['SLOTS'][0]))
        self.assertEqual(info['status'], 'API hatası (429)')

    def test_api_success_is_cached_with_resets(self):
        self.g['api_get'] = lambda token, path: ({'account': {'email': 'ayse@example.test', 'uuid': 'U-ayse'}} if path == 'profile'
                                                 else {'five_hour': {'utilization': 5}, 'cedar_ember': {'grants': []}})
        self.g['fetch_live'](self.g['slot_info'](self.g['SLOTS'][0]))
        cache = json.loads((self.root / '.claudeswap' / 'usage-cache.json').read_text())
        self.assertEqual(cache['U-ayse']['src'], 'api')
        self.g['usage_cache_put']({'accountUuid': 'U-ayse'}, {'seven_day': {'utilization': 2}}, 'olcum')
        cache = json.loads((self.root / '.claudeswap' / 'usage-cache.json').read_text())
        self.assertEqual(cache['U-ayse']['usage']['cedar_ember'], {'grants': []})   # RESET hakları korunur


class FakeKeychain:
    """/usr/bin/security yerine: find-generic-password -w, add-generic-password (-i ile stdin'den), delete."""

    def __init__(self):
        self.items, self.calls, self.broken = {}, [], False

    def __call__(self, args, stdin=None):
        self.calls.append((list(args), stdin))
        if self.broken:
            return subprocess.CompletedProcess(args, 36, b'', b'User interaction is not allowed.')
        if args[0] == '-i':
            import shlex
            parts = shlex.split(stdin.decode())
            kv = dict(zip(parts[2::2], parts[3::2])) if parts[1] == '-U' else {}
            self.items[(kv['-a'], kv['-s'])] = bytes.fromhex(kv['-X'])
            return subprocess.CompletedProcess(args, 0, b'', b'')
        kv = dict(zip(args[1::2], args[2::2]))
        key = (kv.get('-a'), kv.get('-s'))
        if args[0] == 'find-generic-password':
            if key not in self.items:
                return subprocess.CompletedProcess(args, 44, b'', b'could not be found')
            return subprocess.CompletedProcess(args, 0, self.items[key] + b'\n', b'')
        if args[0] == 'delete-generic-password':
            if self.items.pop(key, None) is None:
                return subprocess.CompletedProcess(args, 44, b'', b'')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        raise AssertionError(args)


class KeychainTests(unittest.TestCase):
    """macOS: giriş Anahtar Zinciri'nde (Claude Code'un servis adıyla); clsw okur, taşır, siler."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.kc = FakeKeychain()
        self.g['_security'] = self.kc
        self.g['_keychain_account'] = lambda: 'kullanici'
        mk = self.g['_slot']
        self.slots = self.g['SLOTS'] = [
            mk('claude' if i == 1 else f'claude{i}', str(self.root / f'.c{i}'), str(self.root / f'.c{i}/.claude.json'),
               keychain=f'svc-{i}', config_env=True) for i in range(1, 11)]

    def seed(self, i, email, where='keychain'):
        s = self.slots[i]
        Path(s['dir']).mkdir(exist_ok=True)
        Path(s['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': email}}))
        data = json.dumps({'claudeAiOauth': {'accessToken': email}}).encode()
        if where == 'keychain':
            self.kc.items[('kullanici', s['keychain'])] = data
        else:
            Path(s['creds']).write_bytes(data)

    def token(self, i):
        return (json.loads(self.g['read_creds'](self.slots[i]) or b'{}').get('claudeAiOauth') or {}).get('accessToken')

    def call(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.g['main'](['clsw', *args])

    def test_service_name_matches_claude_code(self):
        import hashlib
        from unittest import mock
        ks = self.g['keychain_service']
        with mock.patch('sys.platform', 'darwin'):
            self.assertEqual(ks('/u/.claude2'), 'Claude Code-credentials-' + hashlib.sha256(b'/u/.claude2').hexdigest()[:8])
            self.assertEqual(ks(None), 'Claude Code-credentials')
        with mock.patch('sys.platform', 'linux'):
            self.assertIsNone(ks('/u/.claude2'))

    def test_swap_moves_keychain_logins(self):
        self.seed(0, 'one@example.test')
        self.seed(2, 'three@example.test')
        self.call('claude3')
        self.assertEqual(self.token(0), 'three@example.test')
        self.assertEqual(self.token(2), 'one@example.test')
        self.assertFalse(Path(self.slots[0]['creds']).exists())              # dosyaya yazılmadı
        for args, stdin in self.kc.calls:                                     # token komut satırında görünmez
            self.assertNotIn(b'example', b' '.join(a.encode() for a in args))
        self.call('claude3')                                                   # geri al
        self.assertEqual(self.token(0), 'one@example.test')

    def test_swap_with_empty_profile_clears_stale_file(self):
        self.seed(0, 'one@example.test')
        Path(self.slots[1]['dir']).mkdir()
        Path(self.slots[1]['creds']).write_text('{"claudeAiOauth": {"accessToken": "eski"}}')
        self.kc.items[('kullanici', 'svc-2')] = b'{}'
        self.call('claude2')
        self.assertEqual(self.token(1), 'one@example.test')                  # eski dosya değil, Anahtar Zinciri
        self.assertIsNone(self.token(0))
        self.assertEqual(self.kc.items[('kullanici', 'svc-1')], b'{}')        # çıkış yapılmış kayıt aynen taşındı
        self.assertFalse(Path(self.slots[0]['creds']).exists())

    def test_swap_into_profile_without_any_login(self):
        self.seed(0, 'one@example.test')
        Path(self.slots[3]['dir']).mkdir()
        Path(self.slots[3]['creds']).write_text('{"claudeAiOauth": {"accessToken": "eski"}}')   # kalıntı dosya
        self.kc.items.pop(('kullanici', 'svc-4'), None)
        self.call('claude4')                                                   # claude4 yalnız eski dosya: dolu sayılır
        self.assertEqual(self.token(3), 'one@example.test')
        self.assertEqual(self.token(0), 'eski')
        self.call('claude4')
        self.assertEqual(self.token(0), 'one@example.test')
        Path(self.slots[4]['dir']).mkdir()
        self.call('claude5')                                                   # hiç girişi yok
        self.assertIsNone(self.token(0))
        self.assertNotIn(('kullanici', 'svc-1'), self.kc.items)              # kayıt silindi, eski dosya da yok
        self.assertFalse(Path(self.slots[0]['creds']).exists())
        self.assertEqual(self.token(4), 'one@example.test')

    def test_locked_keychain_falls_back_to_file(self):
        self.seed(0, 'one@example.test', where='file')
        self.seed(2, 'three@example.test', where='file')
        self.kc.broken = True                                                  # ör. SSH oturumunda kilitli
        self.call('claude3')
        self.assertEqual(self.token(0), 'three@example.test')
        self.assertEqual(json.loads(Path(self.slots[2]['creds']).read_text())['claudeAiOauth']['accessToken'],
                         'one@example.test')

    def test_keychain_wins_over_stale_file(self):
        self.seed(0, 'yeni@example.test')
        Path(self.slots[0]['creds']).write_text('{"claudeAiOauth": {"accessToken": "eski"}}')
        self.assertEqual(self.token(0), 'yeni@example.test')
        self.assertEqual(self.g['creds_where'](self.slots[0]), 'Anahtar Zinciri')

    def test_hex_output_is_decoded(self):
        self.kc.items[('kullanici', 'svc-1')] = b'{"a": "\xc3\xa7"}'
        orig = self.kc.__call__

        def hex_out(args, stdin=None):
            r = orig(args, stdin)
            if args[0] == 'find-generic-password' and r.returncode == 0:
                r = subprocess.CompletedProcess(args, 0, r.stdout.rstrip(b'\n').hex().encode() + b'\n', b'')
            return r
        self.g['_security'] = hex_out
        self.assertEqual(json.loads(self.g['keychain_read']('svc-1')), {'a': 'ç'})

    def test_home_profile_follows_config_dir(self):
        import os, time
        f = self.g['_home_uses_config_dir']
        d, home_json = self.root / '.claude', self.root / '.claude.json'
        d.mkdir()
        self.assertTrue(f(str(d), str(home_json), {'CLAUDE_CONFIG_DIR': str(d)}))
        self.assertFalse(f(str(d), str(home_json), {'CLAUDE_CONFIG_DIR': str(self.root / 'baska')}))
        self.assertFalse(f(str(d), str(home_json), {}))                      # iç dosya yok
        home_json.write_text('{}')
        (d / '.claude.json').write_text('{}')
        os.utime(home_json, (time.time() - 100, time.time() - 100))
        self.assertTrue(f(str(d), str(home_json), {}))                       # iç dosya daha yeni
        os.utime(home_json, (time.time() + 100, time.time() + 100))
        self.assertFalse(f(str(d), str(home_json), {}))


class HelpTests(unittest.TestCase):
    def test_help_colored_only_on_terminal_and_text_kept(self):
        g = runpy.run_path(str(SCRIPT))['main'].__globals__
        g['USE_COLOR'] = False
        self.assertEqual(g['render_help'](g['HELP']), g['HELP'])
        g['USE_COLOR'] = True
        out = g['render_help'](g['HELP'])
        self.assertIn('\033[', out)
        self.assertEqual(g['ANSI'].sub('', out), g['HELP'])                 # renkler dışında metin aynı
        self.assertIn('\033[32mclsw list', out)                            # komutlar yeşil


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)

    def test_credentials_written_private_even_if_old_file_was_loose(self):
        import os, stat
        s = self.g['SLOTS'][1]
        Path(s['dir']).mkdir()
        Path(s['creds']).write_text('{}')
        os.chmod(s['creds'], 0o644)
        self.g['write_creds'](s, b'{"claudeAiOauth": {"accessToken": "x"}}')
        if os.name != 'nt':
            self.assertEqual(stat.S_IMODE(os.stat(s['creds']).st_mode), 0o600)

    def test_cached_prompt_text_is_masked(self):
        secret = 'Bearer ' + 'A1b2C3d4' * 5
        p = self.root / '.claude' / 'projects' / '-x' / 's.jsonl'
        write_jsonl(p, [{'type': 'user', 'origin': {'kind': 'human'}, 'promptSource': 'typed',
                         'timestamp': '2026-01-01T00:00:00Z', 'message': {'content': 'anahtar: ' + secret}},
                        asst('m1', 1767225601, 1)])
        ent = self.g['parse_session'](str(p))
        self.assertNotIn('A1b2C3d4', ent['turns'][0]['text'])
        self.assertIn('[gizli]', ent['turns'][0]['text'])

    def test_child_claude_env_drops_other_tokens(self):
        from unittest import mock
        with mock.patch.dict('os.environ', {'GH_TOKEN': 'gh', 'NPM_TOKEN': 'np', 'ANTHROPIC_API_KEY': 'k'}):
            _cmd, env = self.g['claude_command'](self.g['SLOTS'][1])
        for k in ('GH_TOKEN', 'NPM_TOKEN', 'ANTHROPIC_API_KEY'):
            self.assertNotIn(k, env)

    def test_update_never_sends_credentials_and_needs_digest(self):
        from unittest import mock
        seen = []

        def fake(req, timeout=None):
            seen.append((req.full_url, dict(req.header_items())))
            return contextlib.closing(io.BytesIO(json.dumps({'tag_name': 'v9.0.0', 'assets': []}).encode()))
        with mock.patch.dict('os.environ', {'GH_TOKEN': 'gizli', 'GITHUB_TOKEN': 'gizli'}), \
                mock.patch.object(self.g['urllib'].request, 'urlopen', fake):
            rel, err = self.g['latest_release']()
            with mock.patch.dict('os.environ', {'CLSW_RELEASES_API': 'http://ayna.example.com/r.json'}):
                self.assertIsNotNone(self.g['latest_release']()[1])           # https olmayan ayna reddedilir
        self.assertIsNone(err)
        self.assertEqual(len(seen), 1)
        self.assertFalse(any(k.lower() == 'authorization' for k in seen[0][1]))
        with self.assertRaises(RuntimeError):                                 # özetsiz arşiv kurulmaz
            self.g['download_asset']({'asset': {'browser_download_url': 'https://example.com/a.tar.gz'}},
                                     str(self.root / 'a'))
        with self.assertRaises(RuntimeError):
            self.g['download_asset']({'asset': {'browser_download_url': 'http://example.com/a.tar.gz',
                                                'digest': 'sha256:' + '0' * 64}}, str(self.root / 'a'))


class WebHostTests(unittest.TestCase):
    def test_host_header_checked(self):
        import cost_web
        h = cost_web.Handler.__new__(cost_web.Handler)
        port = cost_web.PORT
        for host, ok in ((f'127.0.0.1:{port}', True), (f'localhost:{port}', True), (f'[::1]:{port}', True),
                         (f'198.51.100.7:{port}', True), ('127.0.0.1', True),
                         (f'{cost_web._me}:{port}', True), (f'kotu.example.com:{port}', False),
                         ('127.0.0.1:1', False), ('', False)):
            h.headers = {'Host': host}
            self.assertEqual(h.host_ok(), ok, host)

    def test_allowed_checks_client_network_after_accepting_ip_host(self):
        import ipaddress
        import cost_web
        h = cost_web.Handler.__new__(cost_web.Handler)
        h.headers = {'Host': f'198.51.100.7:{cost_web.PORT}'}
        with mock.patch.object(cost_web, 'ALLOWED', [ipaddress.ip_network('198.51.100.0/24')]):
            h.client_address = ('198.51.100.9', 50000)
            self.assertTrue(h.allowed())
            h.client_address = ('203.0.113.5', 50000)
            self.assertFalse(h.allowed())


class ListCellTests(unittest.TestCase):
    def setUp(self):
        self.g = runpy.run_path(str(SCRIPT))['main'].__globals__
        self.g['USE_COLOR'] = False

    def test_expires_at_cell(self):
        g, now = self.g, 1_000_000.0
        cell = lambda o: g['expires_cell'](o, now)
        t = now + 25 * 86400
        self.assertEqual(cell({'refreshToken': 'r', 'refreshTokenExpiresAt': t * 1000}), g['clock'](t))
        self.assertTrue(cell({'refreshToken': 'r', 'refreshTokenExpiresAt': (now - 60) * 1000}).endswith('(dolmuş)'))
        g['USE_COLOR'] = True                                                 # renkliyken kırmızı yeter
        self.assertNotIn('dolmuş', cell({'refreshToken': 'r', 'refreshTokenExpiresAt': (now - 60) * 1000}))
        g['USE_COLOR'] = False
        self.assertEqual(cell({}), '-')                                       # giriş yok
        self.assertEqual(cell({'refreshToken': 'r'}), '?')

    def test_system_certs_used_only_when_own_path_missing(self):
        from unittest import mock
        import ssl, os
        g = self.g
        fake = ssl.DefaultVerifyPaths('/yok/cert.pem', '/yok/certs', 'SSL_CERT_FILE', '/yok/cert.pem',
                                      'SSL_CERT_DIR', '/yok/certs')
        env = {}
        with mock.patch('ssl.get_default_verify_paths', return_value=fake), \
                mock.patch('os.path.isfile', side_effect=lambda f: f == '/etc/ssl/certs/ca-certificates.crt'), \
                mock.patch('os.name', 'posix'):
            self.assertEqual(g['use_system_certs'](env), '/etc/ssl/certs/ca-certificates.crt')
        self.assertEqual(env['SSL_CERT_FILE'], '/etc/ssl/certs/ca-certificates.crt')
        self.assertIsNone(g['use_system_certs']({'SSL_CERT_FILE': '/x'}))     # kullanıcı ayarına dokunulmaz

    def test_update_box(self):
        g = self.g
        g['__version__'] = '1.1.0'
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            g['show_release']({'version': (1, 1, 1), 'notes': '- düzeltme\n- yeni sütun'})
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith('*****') and lines[-1] == lines[0])
        self.assertTrue(all(l.startswith('*') and l.endswith('*') for l in lines))
        self.assertEqual(len({len(l) for l in lines}), 1)                    # kutu düzgün
        self.assertIn('v1.1.0  →  v1.1.1', out.getvalue())
        self.assertIn('- yeni sütun', out.getvalue())


class GenerateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.g['USE_COLOR'] = False

    def gen(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            made = self.g['cmd_generate'](list(args))
        return made, out.getvalue()

    def test_generate_continues_after_highest_profile(self):
        import os
        for n in (2, 3, 6):
            (self.root / f'.claude{n}').mkdir()
        made, out = self.gen('3')
        self.assertEqual(made, [7, 8, 9])
        self.assertIn('claude7, claude8, claude9', out)
        for n in made:
            d = self.root / f'.claude{n}'
            self.assertTrue((d / '.clsw-profile').exists())
            name = f'claude{n}' + ('.cmd' if os.name == 'nt' else '')
            text = (self.root / '.local' / 'bin' / name).read_text()
            self.assertIn(f'.claude{n}', text)
            self.assertIn('claude', text)
            if os.name != 'nt':
                self.assertTrue(os.access(self.root / '.local' / 'bin' / name, os.X_OK))
        self.assertEqual(self.gen('1')[0], [10])                            # bir sonraki çağrı kaldığı yerden

    def test_existing_commands_count_and_slots_grow(self):
        import os
        b = self.root / '.local' / 'bin'
        b.mkdir(parents=True)
        (b / 'claude12.cmd').write_text('x')                                  # başka yoldan açılmış profil
        self.assertEqual(self.gen('2')[0], [13, 14])
        names = [s['name'] for s in self.g['_make_slots']()]
        self.assertEqual(names[0], 'claude')
        self.assertIn('claude14', names)
        self.assertEqual(len(names), 14)

    def test_generate_rejects_bad_input(self):
        for bad in ([], ['0'], ['21'], ['üç'], ['2', '3']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.gen(*bad)

    def test_dispatch_generate_and_help(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.g['dispatch'](['clsw', 'generate', '2']), [])
        self.assertTrue((self.root / '.claude2').exists() and (self.root / '.claude3').exists())
        self.assertIn('clsw generate 3', self.g['HELP'])


class PaymentTests(unittest.TestCase):
    """ÖDEME sütunu: sunucu sonraki ödeme gününü vermiyor; başlangıçtan aylık tahmin (~) ya da kullanıcının yazdığı gün."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.g = load(Path(self.tmp.name))
        self.g['USE_COLOR'] = False
        for name in ('bold', 'dim', 'red', 'green', 'yellow'):
            self.g[name] = lambda s: s
        self.g['fetch_live'] = lambda i: {**i, 'status': 'test'}

    def seed(self, index, email, uuid, start='2026-11-13T12:00:00.945401Z'):
        s = self.g['SLOTS'][index]
        Path(s['dir']).mkdir(exist_ok=True)
        Path(s['json']).write_text(json.dumps({'oauthAccount': {
            'emailAddress': email, 'accountUuid': uuid, 'subscriptionCreatedAt': start}}))

    def run_cmd(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.g['dispatch'](['clsw', *args])
        return out.getvalue()

    def row(self, email):
        return next(x for x in self.run_cmd('list').splitlines() if email in x)

    def test_next_monthly(self):
        from datetime import datetime as d
        nxt = self.g['next_monthly']
        self.assertEqual(nxt(d(2026, 11, 13, 18), d(2026, 12, 24)), d(2027, 1, 13, 18))        # yıl geçişi
        self.assertEqual(nxt(d(2026, 11, 13, 18), d(2026, 12, 13, 17)), d(2026, 12, 13, 18))   # bugün, saati gelmedi
        self.assertEqual(nxt(d(2026, 11, 13, 18), d(2026, 12, 13, 18)), d(2027, 1, 13, 18))    # saati geldi: sıradaki
        self.assertEqual(nxt(d(2026, 1, 31), d(2026, 2, 1)), d(2026, 2, 28))                   # kısa ay: son gün
        self.assertEqual(nxt(d(2026, 1, 31), d(2026, 2, 28)), d(2026, 3, 31))                  # 28'e kaymaz

    def test_payment_cell(self):
        from datetime import datetime, timezone
        cell = self.g['payment_cell']
        now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(cell('2026-11-13T12:00:00.945401Z', now=now), '~13 Oca 19g 21sa')
        local = datetime(2026, 12, 24, 18, 0).astimezone()
        self.assertEqual(cell('2026-11-13T12:00:00Z', 22, local), '22 Oca 28g 6sa')            # kullanıcının günü kazanır
        self.assertEqual(cell(None, 22, local), '22 Oca 28g 6sa')
        for bad in (None, '', 'bozuk'):
            self.assertEqual(cell(bad, now=now), '-', bad)

    def test_payment_cell_warns_in_last_three_days(self):
        from datetime import datetime, timezone
        self.g['yellow'] = lambda s: f'<{s}>'
        now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(self.g['payment_cell']('2026-11-26T12:00:00Z', now=now), '<~26 Ara> 1g 21sa')
        self.assertEqual(self.g['payment_cell']('2026-11-28T12:00:00Z', now=now), '~28 Ara 3g 21sa')

    def test_list_shows_payment_date(self):
        self.seed(0, 'a@example.test', 'U1')
        self.assertIn('ÖDEME', self.run_cmd('list'))
        self.assertRegex(self.row('a@example.test'), r' ~13 [A-ZŞ]\w{2} \d')

    def test_list_hides_date_of_another_account(self):
        self.seed(0, 'a@example.test', 'U1')
        self.g['fetch_live'] = lambda i: {**i, 'token_email': 'b@example.test'}               # "hesap uyuşmuyor"
        self.assertNotIn('~13', self.row('b@example.test  '))

    def test_day_is_stored_per_account_and_moves_with_it(self):
        self.seed(0, 'a@example.test', 'U1')
        self.assertIn("22", self.run_cmd('odeme', 'claude', '22'))
        self.seed(0, 'b@example.test', 'U2')
        self.seed(1, 'a@example.test', 'U1')
        self.assertRegex(self.row('a@example.test'), r' 22 [A-ZŞ]\w{2} \d')
        self.assertIn('~13', self.row('b@example.test'))
        self.run_cmd('ödeme', 'claude', '5')
        self.assertRegex(self.row('b@example.test'), r' 5 [A-ZŞ]\w{2} \d')
        self.assertRegex(self.row('a@example.test'), r' 22 [A-ZŞ]\w{2} \d')
        self.assertNotIn('~', self.run_cmd('list'))                                           # tahmin yoksa açıklaması da yok

    def test_bad_payment_day_rejected(self):
        self.seed(0, 'a@example.test', 'U1')
        for args in (['claude'], ['claude', '0'], ['claude', '32'], ['claude', 'x'], ['yok@example.test', '5'],
                     ['claude2', '5']):
            with self.assertRaises(SystemExit) as e:
                self.run_cmd('odeme', *args)
            self.assertEqual(e.exception.code, 2, args)
        self.assertIn('~13', self.row('a@example.test'))


class AutoPayTests(unittest.TestCase):
    """OTO ÖDEME sütunu: profile'daki abonelik durumu + kayıtlı ödeme yöntemi; sorunsuz durum önbellekte kalır."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.g['USE_COLOR'] = False
        self.calls, self.card_error = [], None
        self.org = {'subscription_status': 'active', 'billing_type': 'stripe_subscription',
                    'payment_auth_hosted_invoice_url': None}
        self.card = {'type': 'card', 'last4': '4242'}
        self.info = {'slot': self.g['SLOTS'][0], 'exists': True, 'email': 'a@example.test',
                     'oauth': {'accessToken': 't', 'accountUuid': 'U1', 'organizationUuid': 'O1', 'expiresAt': 9e12}}

        def fake(token, path):
            import urllib.error
            self.calls.append(path)
            if path == 'profile':
                return {'account': {'email': 'a@example.test', 'uuid': 'U1'}, 'organization': self.org}
            if path == 'organizations/O1/payment_method':
                if self.card_error:
                    raise urllib.error.HTTPError('u', self.card_error, 'x', {}, None)
                return self.card
            return {'five_hour': {'utilization': 5}}
        self.g['api_get'] = fake

    def live(self, **extra):
        self.calls.clear()
        return self.g['fetch_live'](dict(self.info, **extra))

    def cell(self, **sub):
        return self.g['autopay_cell']({'status': 'active', 'billing': 'stripe_subscription', 'card': True,
                                       'auth': False, **sub})

    def test_active_subscription_with_card_is_on(self):
        info = self.live()
        self.assertEqual(info['sub'], {'status': 'active', 'billing': 'stripe_subscription', 'card': True, 'auth': False})
        self.assertIn('organizations/O1/payment_method', self.calls)
        self.assertEqual(self.g['autopay_cell'](info['sub']), 'açık')
        self.assertNotIn('status', info)

    def test_healthy_state_is_cached(self):
        self.live()
        info = self.live()
        self.assertEqual(info['sub']['status'], 'active')
        self.assertNotIn('profile', self.calls)                              # bir saat içinde yeniden sorulmaz
        self.assertNotIn('organizations/O1/payment_method', self.calls)

    def test_problem_state_is_asked_again(self):
        self.org['subscription_status'] = 'canceled'
        self.assertEqual(self.g['autopay_cell'](self.live()['sub']), 'kapalı')
        cache = self.root / '.claudeswap' / 'sub-cache.json'
        old = json.loads(cache.read_text())
        old['U1']['ts'] -= 120                                               # iki dakika geçti
        cache.write_text(json.dumps(old))
        self.org['subscription_status'] = 'active'                           # abonelik yeniden başlatıldı
        self.assertEqual(self.g['autopay_cell'](self.live()['sub']), 'açık')

    def test_org_id_from_claude_json_when_login_has_none(self):
        info = self.live(oauth={'accessToken': 't', 'expiresAt': 9e12}, account_uuid='U1', org_uuid='O1')
        self.assertIs(info['sub']['card'], True)

    def test_no_card_on_file(self):
        self.card = None
        self.assertEqual(self.g['autopay_cell'](self.live()['sub']), 'kart yok')

    def test_refused_card_request_is_remembered(self):
        self.card_error = 403                                                # takım üyesi: ödeme yöntemini göremez
        info = self.live()
        self.assertNotIn('status', info)                                     # liste bozulmaz
        self.assertIsNone(info['sub']['card'])
        self.assertEqual(self.g['autopay_cell'](info['sub']), 'açık')
        self.live()
        self.assertNotIn('organizations/O1/payment_method', self.calls)      # kalıcı hata: önbellekte kalır

    def test_failed_card_request_is_asked_again(self):
        self.card_error = 500
        self.assertNotIn('status', self.live())
        self.live()
        self.assertIn('organizations/O1/payment_method', self.calls)         # geçici hata: bir dahakine yeniden

    def test_state_is_stored_under_the_account_of_the_token(self):
        self.live(oauth=dict(self.info['oauth'], accountUuid='BASKA'))       # "hesap uyuşmuyor": giriş başka hesap diyor
        cache = json.loads((self.root / '.claudeswap' / 'sub-cache.json').read_text())
        self.assertEqual(list(cache), ['U1'])                                # başka hesabın satırına karışmaz

    def test_profile_error_leaves_cell_empty(self):
        self.live()                                                          # kimlik önbellekte
        (self.root / '.claudeswap' / 'sub-cache.json').unlink()
        ok = self.g['api_get']

        def flaky(token, path):
            if path == 'profile':
                raise OSError('ağ')
            return ok(token, path)
        self.g['api_get'] = flaky
        info = self.live()
        self.assertNotIn('status', info)                                     # liste bozulmaz
        self.assertIsNone(info['sub'])
        self.assertEqual(self.g['autopay_cell'](None), '-')

    def test_cells(self):
        self.assertEqual(self.cell(), 'açık')
        self.assertEqual(self.cell(status='trialing'), 'açık')
        self.assertEqual(self.cell(status='canceled'), 'kapalı')
        self.assertEqual(self.cell(status='past_due'), 'ödeme gecikti')
        self.assertEqual(self.cell(status='yeni_durum'), 'yeni_durum')        # bilinmeyen değer olduğu gibi
        self.assertEqual(self.cell(auth=True), 'onay bekliyor')
        self.assertEqual(self.cell(card=False), 'kart yok')
        self.assertEqual(self.cell(card=False, billing='stripe_subscription_contracted'), 'açık')   # faturayla ödenen plan
        self.assertEqual(self.cell(status=None, billing='google_play_subscription', card=False), 'Google Play')
        self.assertEqual(self.cell(status=None, billing=None, card=None), '-')

    def test_list_shows_column_and_note(self):
        Path(self.info['slot']['dir']).mkdir(exist_ok=True)
        Path(self.info['slot']['json']).write_text(json.dumps({'oauthAccount': {
            'emailAddress': 'a@example.test', 'accountUuid': 'U1', 'organizationUuid': 'O1'}}))
        sub = {'status': 'canceled', 'billing': 'stripe_subscription', 'card': True, 'auth': False}
        self.g['fetch_live'] = lambda i: {**i, 'sub': sub if i['email'] else None}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.g['dispatch'](['clsw', 'list'])
        text = out.getvalue()
        self.assertIn('OTO ÖDEME', text.splitlines()[1])
        self.assertIn('kapalı', next(x for x in text.splitlines() if 'a@example.test' in x))
        self.assertIn('kapalı = ', text)                                      # yalnız görünen durumun açıklaması
        self.assertNotIn('kart yok = ', text)
        self.assertNotIn('açık = ', text)


class UsageCacheTests(unittest.TestCase):
    def setUp(self):
        import time
        self.time = time
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.calls, self.measured = [], []
        self.g['measure_usage'] = lambda slot, tok: self.measured.append(1) or {'five_hour': {'utilization': 9}}
        self.info = {'slot': self.g['SLOTS'][0], 'exists': True, 'email': 'a@example.test',
                     'oauth': {'accessToken': 't', 'accountUuid': 'U1', 'expiresAt': 9e12}}

    def put(self, age, src='api'):
        import json as j
        d = self.root / '.claudeswap'
        d.mkdir(exist_ok=True)
        (d / 'usage-cache.json').write_text(j.dumps({'U1': {'ts': self.time.time() - age, 'src': src,
                                                            'usage': {'five_hour': {'utilization': 1}}}}))

    def api(self, status_usage=None):
        import urllib.error

        def fake(token, path):
            self.calls.append(path)
            if path == 'profile':
                return {'account': {'email': 'a@example.test', 'uuid': 'U1'}}
            if status_usage:
                raise urllib.error.HTTPError('u', status_usage, 'x', {}, None)
            return {'five_hour': {'utilization': 5}}
        self.g['api_get'] = fake

    def test_fresh_result_skips_usage_api(self):
        self.put(10)
        self.api()
        info = self.g['fetch_live'](dict(self.info))
        self.assertEqual(info['usage']['five_hour']['utilization'], 1)
        self.assertEqual(self.calls, ['profile'])

    def test_profile_cached_per_token(self):
        self.api()
        info = self.g['fetch_live'](dict(self.info))
        self.assertEqual(info['token_email'], 'a@example.test')
        self.calls.clear()
        info = self.g['fetch_live'](dict(self.info))
        self.assertEqual(info['token_email'], 'a@example.test')
        self.assertNotIn('profile', self.calls)                              # ikinci list profili sormaz
        other = dict(self.info, oauth=dict(self.info['oauth'], refreshToken='baska-hesap'))
        self.calls.clear()
        self.g['fetch_live'](other)
        self.assertIn('profile', self.calls)                                 # yeni giriş: yeniden sorulur

    def test_rate_limited_uses_recent_cache_without_measuring(self):
        self.put(20 * 60)
        self.api(status_usage=429)
        info = self.g['fetch_live'](dict(self.info))
        self.assertEqual(info['usage']['five_hour']['utilization'], 1)
        self.assertEqual(self.measured, [])                                  # yavaş claude -p yok

    def test_cache_works_without_account_uuid_in_login(self):
        import json as j
        info = dict(self.info, oauth={'accessToken': 't', 'expiresAt': 9e12}, account_uuid='U9')
        self.api(status_usage=429)
        self.g['fetch_live'](dict(info))
        self.g['fetch_live'](dict(info))
        self.assertEqual(self.measured, [1])                                  # ikinci çağrı önbellekten
        cache = j.loads((self.root / '.claudeswap' / 'usage-cache.json').read_text())
        self.assertIn('U9', cache)

    def test_rate_limited_without_cache_measures_once(self):
        self.api(status_usage=429)
        info = self.g['fetch_live'](dict(self.info))
        self.assertEqual(self.measured, [1])
        self.assertEqual(info['usage']['five_hour']['utilization'], 9)


class OpenSessionSwapTests(unittest.TestCase):
    """Açık oturum varken değişim: güncel Claude Code oturumu engellemez; eski sürüm ve girişsiz kalacak profil sorulur;
    değişim token yenileme kilidini bekler ve tutar; .credentials.json zamanı tazelenir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.a, self.b = self.g['SLOTS'][0], self.g['SLOTS'][1]
        for s, email in ((self.a, 'one@example.test'), (self.b, 'two@example.test')):
            Path(s['dir']).mkdir(exist_ok=True)
            Path(s['json']).write_text(json.dumps({'oauthAccount': {'emailAddress': email}}))
            Path(s['creds']).write_text(json.dumps({'claudeAiOauth': {'accessToken': email}}))

    def session(self, slot, version):
        return {'pid': '1', 'slot': slot, 'etime': '01:00', 'cwd': '~', 'tty': '??', 'env': {}, 'version': version,
                'kind': 'terminal', 'what': 'terminal'}

    def swap(self, sessions, *extra):
        self.g['running_sessions'] = lambda: sessions
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(sys.stdin, 'isatty', lambda: False):
            try:
                self.g['dispatch'](['clsw', 'claude2', *extra])
            except SystemExit:
                pass
        c = Path(self.a['creds'])
        return out.getvalue(), json.loads(c.read_text())['claudeAiOauth']['accessToken'] if c.exists() else None

    def test_version_from_process_path(self):
        v = self.g['claude_version']
        self.assertEqual(v('/opt/app/share/claude/versions/2.1.332'), (2, 1, 332))
        self.assertEqual(v('/opt/homebrew/Caskroom/claude-code/2.1.329/claude'), (2, 1, 329))
        self.assertIsNone(v('/usr/local/bin/claude'))

    def test_current_claude_session_does_not_block(self):
        out, token = self.swap([self.session('claude', (2, 1, 332)), self.session('claude2', (2, 1, 330))])
        self.assertEqual(token, 'two@example.test')
        self.assertIn('kendiliğinden geçer', out)
        self.assertNotIn('kapatıp yeniden aç', out)

    def test_old_or_unknown_version_blocks_without_force(self):
        for version in ((2, 1, 329), None):
            out, token = self.swap([self.session('claude', version)])
            self.assertEqual(token, 'one@example.test', version)
            self.assertIn('--force', out)
        out, token = self.swap([self.session('claude', (2, 1, 300))], '--force')
        self.assertEqual(token, 'two@example.test')
        self.assertIn('kapatıp yeniden aç', out)

    def test_session_in_slot_left_without_login_is_asked(self):
        Path(self.b['creds']).unlink()
        out, _ = self.swap([self.session('claude', (2, 1, 332))])
        self.assertTrue(Path(self.a['creds']).exists())
        self.assertIn('girişsiz kalacak', out)
        self.swap([self.session('claude2', (2, 1, 332))])        # girişli olan claude2'ye gelir: sorun yok
        self.assertFalse(Path(self.a['creds']).exists())

    def test_waits_for_refresh_in_flight_and_holds_lock(self):
        import threading, time
        lock = Path(self.b['dir'], '.oauth_refresh.lock')
        lock.mkdir()
        seen = []
        real = self.g['write_creds']
        self.g['write_creds'] = lambda s, d: (seen.append(lock.exists() and Path(self.a['dir'], '.oauth_refresh.lock').exists()), real(s, d))[1]
        t = threading.Timer(0.5, lock.rmdir)
        t.start()
        start = time.time()
        _, token = self.swap([])
        t.join()
        self.assertGreaterEqual(time.time() - start, 0.4)        # yenileme bitene kadar bekledi
        self.assertEqual(token, 'two@example.test')
        self.assertEqual(seen, [True, True])                     # yazarken iki profilin kilidi de clsw'de
        self.assertFalse(lock.exists())
        self.assertFalse(Path(self.a['dir'], '.oauth_refresh.lock').exists())

    def test_stale_refresh_lock_is_taken_over(self):
        import os, time
        lock = Path(os.path.realpath(self.a['dir']) + '.lock')
        lock.mkdir()
        old = time.time() - 3600
        os.utime(lock, (old, old))
        _, token = self.swap([])
        self.assertEqual(token, 'two@example.test')
        self.assertFalse(lock.exists())

    def test_busy_refresh_lock_gives_up_untouched(self):
        lock = Path(self.a['dir'], '.oauth_refresh.lock')
        lock.mkdir()
        self.g['RefreshLocks'].WAIT = 0.3
        out, token = self.swap([])
        self.assertEqual(token, 'one@example.test')
        self.assertIn('token yeniliyor', out)
        self.assertTrue(lock.exists())                           # başkasının kilidine dokunmaz
        self.assertFalse(Path(self.b['dir'], '.oauth_refresh.lock').exists())

    def test_credentials_file_time_is_bumped(self):
        import os
        for s in (self.a, self.b):
            os.utime(s['creds'], (1000, 1000))
        self.g['write_creds'] = lambda s, d: None                # Anahtar Zinciri gibi: dosya yazılmaz
        self.swap([])
        for s in (self.a, self.b):
            self.assertGreater(os.path.getmtime(s['creds']), 1000)


class SessionDetailTests(unittest.TestCase):
    """clsw process: oturum kaydından son mesaj. Tur sürerken yazılan mesaj user satırı olmaz; kuyruğa girer
    (queue-operation), araya alınınca ek (queued_command) olarak kaydedilir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.g['USE_COLOR'] = False
        self.t0 = __import__('time').time() - 3600

    def prompt(self, text, dt):
        return {'type': 'user', 'promptSource': 'sdk', 'turnOrigin': 'sdk', 'timestamp': iso(self.t0 + dt),
                'entrypoint': 'sdk-cli', 'message': {'content': text}}

    def queued(self, text, dt, **extra):
        return {'type': 'attachment', 'timestamp': iso(self.t0 + dt + 20),
                'attachment': {'type': 'queued_command', 'prompt': text, 'commandMode': 'prompt',
                               'timestamp': iso(self.t0 + dt), **extra}}

    def summary(self, records):
        path = self.root / 'kayit.jsonl'
        write_jsonl(path, records)
        return self.g['transcript_summary'](str(path))

    def test_message_written_mid_turn_is_the_last_message(self):
        s = self.summary([self.prompt('[Ali] ilk iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                          self.queued('[Ali] arada yazdığım', 60), asst('m2', self.t0 + 90, 10)])
        self.assertEqual((s['kind'], s['text']), ('istem', '[Ali] arada yazdığım'))
        self.assertAlmostEqual(s['ts'], self.t0 + 60, places=3)

    def test_agent_report_delivered_mid_turn_is_not_a_user_message(self):
        report = '<agent-message from="a1">\n[Subagent hand-back] rapor</agent-message>'
        s = self.summary([self.prompt('asıl iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                          self.queued(report, 60, origin={'kind': 'peer', 'from': 'a1'}, isMeta=True),
                          asst('m2', self.t0 + 90, 10)])
        self.assertEqual(s['text'], 'asıl iş')

    def test_channel_message_delivered_mid_turn_is_a_channel_message(self):
        chan = '<channel source="ornek" chat_id="-100" message_id="2" user="ali" user_id="42" ts="x">arada gelen</channel>'
        s = self.summary([self.prompt('asıl iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                          self.queued(chan, 60, origin={'kind': 'channel', 'server': 'plugin:ornek-kanal'}, isMeta=True)])
        self.assertEqual((s['kind'], s['text']), ('kanal', 'arada gelen'))

    def test_message_waiting_in_queue_is_already_the_last_message(self):
        s = self.summary([self.prompt('asıl iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                          {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': iso(self.t0 + 120),
                           'content': '[Ali] sırada bekleyen'}])
        self.assertEqual((s['kind'], s['text']), ('istem', '[Ali] sırada bekleyen'))
        self.assertAlmostEqual(s['ts'], self.t0 + 120, places=3)

    def test_leaving_the_queue_is_not_a_new_message(self):
        s = self.summary([self.prompt('asıl iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                          {'type': 'queue-operation', 'operation': 'dequeue', 'timestamp': iso(self.t0 + 120)},
                          {'type': 'queue-operation', 'operation': 'remove', 'timestamp': iso(self.t0 + 121),
                           'content': 'eski mesaj', 'reason': 'absorbed_mid_turn'}])
        self.assertEqual((s['kind'], s['text']), ('istem', 'asıl iş'))

    def test_notification_waiting_in_queue_is_not_a_user_message(self):
        for i, note in enumerate(('<task-notification><task-id>t1</task-id></task-notification>',
                                  '<agent-message from="a1">\n[Subagent hand-back] rapor</agent-message>')):
            path = self.root / f'bildirim{i}.jsonl'
            write_jsonl(path, [self.prompt('asıl iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                               {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': iso(self.t0 + 120),
                                'content': note}])
            self.assertEqual(self.g['transcript_summary'](str(path))['text'], 'asıl iş', note)

    def test_channel_message_waiting_in_queue_is_a_channel_message(self):
        chan = '<channel source="ornek" chat_id="-100" message_id="3" user="ali" user_id="42" ts="x">sırada kanal</channel>'
        s = self.summary([self.prompt('asıl iş', 0), asst('m1', self.t0 + 1, 10, tools=['toolu_1']),
                          {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': iso(self.t0 + 120),
                           'content': chan}])
        self.assertEqual((s['kind'], s['text']), ('kanal', 'sırada kanal'))

    def test_last_message_is_found_beyond_the_tail_windows(self):
        self.g['TAIL_BYTES'] = (300, 900)                            # medya ağırlıklı oturum: mesajdan sonra çok kayıt
        s = self.summary([self.prompt('[Ali] videoyu hazırla', 0)]
                         + [asst(f'm{i}', self.t0 + i, 10, tools=[f'toolu_{i}']) for i in range(1, 12)])
        self.assertEqual((s['kind'], s['text']), ('istem', '[Ali] videoyu hazırla'))
        self.assertEqual(s['step'], 'alt-agent: ')                   # son adım yine kaydın sonundan

    def session(self, kind, records):
        path = self.root / 'oturum.jsonl'
        write_jsonl(path, records)
        return {'kind': kind, 'transcript': str(path), 'parent_claude': None}

    def test_p_session_shows_last_message_under_its_task(self):
        s = self.session('p', [self.prompt('[Ali] projeyi incele', 0), asst('m1', self.t0 + 1, 10),
                               self.prompt('[Ali] değişiklikleri yap', 600), asst('m2', self.t0 + 601, 10)])
        lines = self.g['detail_lines'](s)
        self.assertEqual([m for m, _ in lines], ['≡', '›', '▸'])
        self.assertEqual(lines[0][1], '«[Ali] projeyi incele»')
        self.assertIn('son istem: «[Ali] değişiklikleri yap»', lines[1][1])

    def test_one_shot_p_job_shows_only_its_task(self):
        s = self.session('p', [self.prompt('Sürüm kararını ver; son satır tek JSON.', 0), asst('m1', self.t0 + 1, 10)])
        self.assertEqual([m for m, _ in self.g['detail_lines'](s)], ['≡', '▸'])


class RecordSessionTests(unittest.TestCase):
    """clsw process, ps/lsof olmayan yerde (Windows): açık oturumlar <profil>/sessions/<pid>.json kayıtlarından."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = load(self.root)
        self.g['USE_COLOR'] = False
        self.now = __import__('time').time()

    def record(self, slot, pid, **over):
        d = Path(self.g['SLOTS'][slot]['dir']) / 'sessions'
        d.mkdir(parents=True, exist_ok=True)
        rec = {'pid': pid, 'sessionId': f'oturum{pid}', 'cwd': str(self.root / 'is'),
               'startedAt': int((self.now - 3725) * 1000), 'procStart': str(1000 + pid), 'version': '2.1.358',
               'kind': 'interactive', 'entrypoint': 'cli', 'status': 'idle',
               'statusUpdatedAt': int((self.now - 60) * 1000)}
        rec.update(over)
        (d / f'{pid}.json').write_text(json.dumps(rec))

    def find(self, procs):
        got = self.g['record_sessions'](procs, lambda pid: 1000 + pid)
        return sorted(got, key=lambda s: int(s['pid']))

    def test_open_sessions_come_from_session_records(self):
        self.record(0, 11)
        self.record(1, 22, entrypoint='sdk-cli', status='busy')
        got = self.find({'11': ('5', '', 'claude.exe'), '22': ('7', '', 'claude.exe')})
        self.assertEqual([(s['pid'], s['slot'], s['kind'], s['status']) for s in got],
                         [('11', 'claude', 'terminal', 'idle'), ('22', 'claude2', 'p', 'busy')])

    def test_closed_session_and_reused_pid_are_not_listed(self):
        self.record(0, 11)                                           # süreç kapanmış, kaydı kalmış
        self.record(0, 12, procStart='777')                          # pid başka bir sürece geçmiş
        self.assertEqual(self.find({'12': ('1', '', 'notepad.exe')}), [])

    def test_record_without_start_time_counts_only_for_a_claude_process(self):
        self.record(0, 11, procStart=None)                           # başlama zamanı yazmayan eski sürüm
        self.record(0, 12, procStart=None)
        got = self.find({'11': ('1', '', 'C:\\Users\\ali\\.local\\bin\\claude.exe'), '12': ('1', '', 'notepad.exe')})
        self.assertEqual([s['pid'] for s in got], ['11'])

    def test_table_columns_come_from_the_record(self):
        self.record(0, 11)
        self.record(0, 22, entrypoint='sdk-cli')
        term, job = self.find({'11': ('5', '', 'claude.exe'), '22': ('7', '', 'claude.exe')})
        self.assertEqual(self.g['fmt_etime'](term['etime']), '1sa 2dk')          # startedAt: 3725 sn önce
        self.assertEqual(term['version'], (2, 1, 358))
        self.assertEqual(term['what'], 'terminal · ' + term['cwd'])
        self.assertEqual(job['what'], 'claude -p · ' + job['cwd'])
        self.assertTrue(term['cwd'].endswith('is'))

    def test_session_started_by_another_session_names_it(self):
        self.record(0, 11)
        self.record(0, 33, entrypoint='sdk-cli')
        got = {s['pid']: s for s in self.find({'11': ('5', '', 'claude.exe'), '5': ('1', '', 'cmd.exe'),
                                               '33': ('20', '', 'claude.exe'), '20': ('11', '', 'bash.exe')})}
        self.assertEqual(got['33']['parent_claude'], '11')
        self.assertIsNone(got['11']['parent_claude'])

    def test_process_that_started_after_its_child_is_not_its_parent(self):
        self.record(0, 11)
        self.record(0, 33, entrypoint='sdk-cli')
        procs = {'33': ('20', '', 'claude.exe'), '20': ('11', '', 'node.exe'), '11': ('1', '', 'claude.exe')}
        born = {33: 1033, 20: 500, 11: 1011}                         # 20'nin ebeveyni ölmüş, pid'i 11'e geçmiş
        got = {s['pid']: s for s in self.g['record_sessions'](procs, born.get)}
        self.assertIsNone(got['33']['parent_claude'])

    def test_sessions_are_ordered_by_profile_then_kind(self):
        self.record(1, 5)
        self.record(0, 30, entrypoint='sdk-cli')
        self.record(0, 40)
        got = self.g['record_sessions']({p: ('1', '', 'claude.exe') for p in ('5', '30', '40')}, lambda pid: 1000 + pid)
        self.assertEqual([(s['slot'], s['kind'], s['pid']) for s in got],
                         [('claude', 'terminal', '40'), ('claude', 'p', '30'), ('claude2', 'terminal', '5')])

    @unittest.skipUnless(sys.platform == 'win32', 'Windows süreç tablosu')
    def test_windows_process_table_has_this_process(self):
        import os
        ppid, _tty, name = self.g['win_processes']()[str(os.getpid())]
        self.assertEqual(ppid, str(os.getppid()))
        self.assertEqual(name.lower(), os.path.basename(sys.executable).lower())

    @unittest.skipUnless(sys.platform == 'win32', 'Windows süreç başlama zamanı')
    def test_windows_process_start_time_is_stable_and_none_for_a_missing_pid(self):
        import os
        start = self.g['win_proc_start']
        first = start(os.getpid())
        self.assertIsInstance(first, int)
        self.assertGreater(first, 0)
        self.assertEqual(start(os.getpid()), first)
        self.assertIsNone(start(0x7FFFFFF0))                         # böyle bir süreç yok

    @unittest.skipUnless(sys.platform == 'win32', 'Windows: ps/lsof yok')
    def test_running_sessions_lists_a_live_process_with_a_record_on_windows(self):
        import os
        self.record(0, os.getpid(), procStart=str(self.g['win_proc_start'](os.getpid())))
        self.record(1, 0x7FFFFFF0)                                   # kapanmış oturumun kaydı
        got = self.g['real_running_sessions']()
        self.assertEqual([(s['pid'], s['slot'], s['kind']) for s in got], [(str(os.getpid()), 'claude', 'terminal')])


if __name__ == '__main__':
    unittest.main()
