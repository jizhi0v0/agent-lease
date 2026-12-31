import json
import select
import tempfile
import unittest
from pathlib import Path

from tests.test_lease import CONFIG, Session, wait_until

A = 'vm:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
B = 'vm:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'


class VMTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(HOME=tmp.name, AGENT_LEASE_HOME=tmp.name, AGENT_LEASE_TICK_SECONDS='0.05')
        self.configure(2)
        self.a, self.b, self.c = [Session(self, x) for x in 'abc']
        self.addCleanup(self.release)

    def release(self):
        for s in [self.a, self.b, self.c]:
            s.hook('sessionend', {})

    def configure(self, capacity):
        config = dict(CONFIG, vmpal=dict(capacity=capacity, pools={'test': [A[3:], B[3:]]}))
        (self.root / 'resources.json').write_text(json.dumps(config))

    def acquire(self, s, *names, code=0):
        result = s.run('acquire', *names, '--purpose', 'private verification')
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def status(self):
        return json.loads(self.a.run('status', '--json').stdout)

    def tool(self, s, action, vm=A, fixed=False):
        suffix = '_' + vm[3:].replace('-', '_') if fixed else ''
        return s.hook('pretooluse', dict(tool_name='mcp__vmpal' + suffix + '__vmpal_' + action,
                                         tool_input={} if fixed else {'vm': vm[3:].upper()}))

    def test_vm_isolation_and_foreground(self):
        self.acquire(self.a, 'screen', 'app')
        self.acquire(self.b, A)
        self.acquire(self.c, B)
        for tool in ('act', 'exec', 'screenshot', 'revert_snapshot', 'copy_out', 'send_files'):
            self.assertIsNone(self.tool(self.b, tool))
            self.assertIn(A, str(self.tool(self.c, tool)))
        self.assertIsNone(self.tool(self.b, 'act', fixed=True))
        self.assertIn(A, str(self.tool(self.a, 'act', fixed=True)))
        self.assertIn('screen', str(self.tool(self.b, 'show_vm')))
        self.assertIsNone(self.tool(self.a, 'status'))
        self.assertIn('UUID', str(self.tool(self.a, 'act', 'vm:guest')))
        self.a.run('release', 'screen', 'app')
        self.acquire(self.b, 'screen')
        self.assertIsNone(self.tool(self.b, 'show_vm'))

    def test_atomic_group_wait_cancel_and_nonconflict(self):
        self.acquire(self.a, 'screen')
        waiter = self.b.start('wait', 'screen', 'app')
        self.assertTrue(wait_until(lambda: self.status()['app']['queue']))
        self.assertIsNone(self.status()['app']['holder'])
        self.acquire(self.c, B)
        self.b.run('release', 'app')
        waiter.communicate(timeout=4)
        self.assertEqual(waiter.returncode, 1)
        self.assertFalse(self.status()['screen']['queue'])
        self.a.run('release', 'screen')
        self.acquire(self.c, 'app', 'screen')
        self.assertEqual(self.c.run('renew', 'app', 'screen').returncode, 0)

    def test_pool_fifo_capacity_and_stats(self):
        self.configure(1)
        self.acquire(self.a, B)
        self.acquire(self.b, '--pool', 'test', code=3)
        self.acquire(self.c, A, code=3)
        self.a.run('release', B)
        self.assertIn(A, self.acquire(self.b, '--pool', 'test'))
        self.assertFalse(self.status()[B]['queue'])
        self.b.hook('sessionend', {})
        self.acquire(self.c, A)
        stats = json.loads(self.c.run('stats').stdout)
        self.assertEqual(stats['vm']['acquired'], 3)
        log = (self.root / 'events.jsonl').read_text()
        for secret in (A, B, 'private verification', str(self.root), 'session_id'):
            self.assertNotIn(secret, log)

    def test_choose_unused_vm_and_session_end(self):
        self.acquire(self.a, A)
        self.assertIn(B, self.acquire(self.b, '--pool', 'test'))
        self.acquire(self.c, '--pool', 'test', code=3)
        self.b.hook('sessionend', {})
        self.assertIn(B, self.acquire(self.c, '--pool', 'test'))
        self.assertFalse(self.status()[A]['queue'])
        dynamic = A[:-1] + 'c'
        self.a.run('release', A)
        self.acquire(self.b, dynamic)
        self.b.hook('sessionend', {})
        self.assertIsNone(self.status()[dynamic]['holder'])
        self.acquire(self.a, 'vm:../x', code=2)

    def test_opposite_order_contenders_and_batch_guard(self):
        first = self.a.start('acquire', A, B, '--purpose', 'one')
        second = self.b.start('acquire', B, A, '--purpose', 'two')
        for process in (first, second):
            process.communicate(timeout=5)
        self.assertEqual(sorted((first.returncode, second.returncode)), [0, 3])
        winner, loser = (self.a, self.b) if first.returncode == 0 else (self.b, self.a)
        call = dict(tool_name='mcp__vmpal__vmpal_run_script',
                    tool_input={'vms': [A[3:]], 'inPlace': [B[3:]]})
        self.assertIsNone(winner.hook('pretooluse', call))
        self.assertIn(A, str(loser.hook('pretooluse', call)))
        waiter = loser.start('wait', A, B)
        winner.run('release', A, B)
        waiter.communicate(timeout=5)
        self.assertEqual(waiter.returncode, 0)
        state = self.status()
        self.assertEqual([state[n]['holder']['session_id'] for n in (A, B)], [loser.sid] * 2)

    def test_pool_cancel_and_impossible_request(self):
        self.configure(1)
        self.acquire(self.a, A)
        self.acquire(self.c, A, B, code=2)
        self.acquire(self.b, '--pool', 'test', code=3)
        self.assertEqual(self.b.run('release', '--pool', 'test').returncode, 0)
        self.assertFalse(self.status()[B]['queue'])
        self.assertEqual(self.a.run('release', '--pool', 'test').returncode, 1)
        self.assertEqual(self.status()[A]['holder']['session_id'], 'a')

    def test_capacity_fifo_across_disjoint_guests(self):
        self.configure(1)
        self.acquire(self.a, A)
        self.acquire(self.b, B, code=3)
        self.a.run('release', A)
        self.acquire(self.c, A, code=3)
        self.acquire(self.b, B)

    def test_group_grace_starts_only_when_runnable(self):
        self.acquire(self.a, 'screen')
        self.acquire(self.b, 'app', 'screen', code=3)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.2'
        import time
        time.sleep(.35)
        self.acquire(self.c, 'app', code=3)
        time.sleep(.35)
        self.b.run('release', 'screen')
        self.assertEqual([e['session_id'] for e in self.status()['app']['queue']], ['c'])
        self.acquire(self.c, 'app')

    def test_foreground_requires_present_screen(self):
        path = self.root / 'resources.json'
        config = json.loads(path.read_text())
        config['resources']['screen']['present_if_exists'] = str(self.root / 'missing')
        path.write_text(json.dumps(config))
        self.acquire(self.a, A)
        self.assertIn('screen', str(self.tool(self.a, 'show_vm')))

    @unittest.skipUnless(hasattr(select, 'kqueue'), 'requires vnode notifications')
    def test_screen_handoff_before_tick_and_separate_accounting(self):
        self.env['AGENT_LEASE_TICK_SECONDS'] = '10'
        msg = self.acquire(self.a, 'app', 'screen')
        self.assertIn('agent-lease release screen`', msg)
        waiter = self.b.start('wait', 'screen', '--purpose', 'test')
        self.assertTrue(wait_until(lambda: self.status()['screen']['queue']))
        self.assertEqual(self.a.run('release', 'screen').returncode, 0)
        out, err = waiter.communicate(timeout=3)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertIn('ACQUIRED screen', out)
        self.assertEqual(self.status()['app']['holder']['session_id'], 'a')
        group = json.loads(self.a.run('stats').stdout)['app+screen']
        self.assertEqual(group['screen_ended'], 1)
        self.assertGreater(group['screen_seconds'], 0)
        self.assertNotIn('released', group)
        self.a.run('release', 'app')
        final = json.loads(self.a.run('stats').stdout)['app+screen']
        self.assertEqual(final, dict(group, released=1))

    @unittest.skipUnless(hasattr(select, 'kqueue'), 'requires vnode notifications')
    def test_wake_on_cancel_and_owner_death(self):
        self.acquire(self.a, 'screen')
        self.env['AGENT_LEASE_TICK_SECONDS'] = '10'
        for session in (self.b, self.c):
            waiter = session.start('wait', 'screen', '--purpose', 'test')
            self.assertTrue(wait_until(lambda: self.status()['screen']['queue']))
            if session is self.b:
                session.run('release', 'screen')
                self.assertIn('cancelled', waiter.communicate(timeout=3)[1])
                self.assertEqual(waiter.returncode, 1)
            else:
                self.a.die()
                self.assertIn('ACQUIRED screen', waiter.communicate(timeout=3)[0])
        self.assertEqual(json.loads(self.c.run('stats').stdout)['screen']['screen_ended'], 1)

    def test_release_does_not_interrupt_expiry_accounting(self):
        import os
        import runpy
        from unittest.mock import patch
        from tests.test_lease import BIN
        with patch.dict(os.environ, self.env):
            lease = runpy.run_path(BIN)
        record = dict(session_id='a', holder_pid=self.a.pid, acquired_at=1)
        # The holder unlinked its record after release read it, and is
        # still writing its screen_ended event before unlocking.
        with patch.dict(lease['release'].__globals__, holder=lambda _: record), \
                patch.object(os, 'kill') as signal:
            self.assertEqual(lease['release']('screen', ('claude', 'a')), [])
            signal.assert_not_called()

    def test_screen_timer_stops_at_expiry(self):
        self.acquire(self.a, 'screen', '--minutes', '0.005')
        self.assertTrue(wait_until(lambda: json.loads(self.a.run('stats').stdout)['screen'].get('screen_ended')))
        self.assertIsNone(self.status()['screen']['holder'])
        stats = json.loads(self.a.run('stats').stdout)['screen']
        self.assertEqual(stats['screen_ended'], 1)
        self.assertGreaterEqual(stats['screen_seconds'], .3)

    def test_stats_group_units(self):
        self.acquire(self.a, 'app', 'screen')
        self.acquire(self.b, 'app', 'screen', code=3)
        self.b.run('release', 'app', 'screen')
        self.a.run('release', 'screen')
        self.a.run('release', 'app')
        group = json.loads(self.a.run('stats').stdout)['app+screen']
        self.assertEqual((group['acquired'], group['cancelled'], group['released']), (1, 1, 1))

    def test_dead_holder_aborts_whole_group(self):
        from tests.test_lease import BIN
        from unittest.mock import patch
        import importlib.util
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader('lease', loader=None))
        exec(compile(Path(BIN).read_text(), BIN, 'exec'), module.__dict__)
        module.HOME = str(self.root)
        module.STATE = str(self.root / 'state')
        module.CONFIG = str(self.root / 'resources.json')
        ident = dict(session_id='a', owner_pid=self.a.pid)
        # Simulate a holder that reported ready but exited before publication.
        with patch.object(module, 'spawn_holder', return_value=123456789), \
                patch.object(module.os, 'kill'):
            with self.assertRaises(SystemExit):
                module.attempt(['app', 'screen'], {}, ident, 1, None, module.load_config())
        self.assertFalse(any(self.root.glob('state/*/holder.json')))

    def test_vm_target_guards_and_partial_hint(self):
        for server, op, args in [('vmpal_macos', 'act', {}),
                                 ('vmpal', 'show_vm', {}),
                                 ('vmpal', 'start', {'background': False}),
                                 ('vmpal', 'key', {}),
                                 ('vmpal', 'run_script', {'inPlace': True})]:
            result = self.a.hook('pretooluse', dict(tool_name='mcp__' + server + '__vmpal_' + op,
                                                    tool_input=args))
            self.assertIn('UUID', str(result))
        self.assertIsNone(self.a.hook('pretooluse', dict(tool_name='mcp__vmpal__vmpal_list_containers')))
        self.configure(3)
        self.acquire(self.a, A)
        third = A[:-1] + 'c'
        call = dict(tool_name='mcp__vmpal__vmpal_run_script',
                    tool_input={'vms': [A[3:], B[3:], third[3:]]})
        reason = self.a.hook('pretooluse', call)['hookSpecificOutput']['permissionDecisionReason']
        self.assertNotIn(A, reason.split('Request together:')[-1])
        self.assertIn(B, reason.split('Request together:')[-1])
        self.assertIn('unknown command', self.a.run('bogus').stderr)

    def test_interrupted_group_cannot_block_or_jump(self):
        self.acquire(self.a, 'screen')
        self.acquire(self.b, 'screen', 'app', code=3)
        self.acquire(self.c, 'app', code=3)
        self.a.run('release', 'screen')
        next((self.root / 'state/screen/queue').glob('*.json')).unlink()
        self.acquire(self.b, 'screen', 'app', code=3)
        self.acquire(self.c, 'app')
        self.b.run('release', 'screen')
        self.assertFalse(self.status()['app']['queue'])

    def test_capacity_change_drops_impossible_ticket(self):
        self.acquire(self.a, A)
        self.acquire(self.b, A, B, code=3)
        self.configure(1)
        self.a.run('release', A)
        self.acquire(self.c, B)
        self.assertFalse(self.status()[A]['queue'])

    def test_expiry_grace_without_scheduler_traffic(self):
        import time
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.25'
        self.acquire(self.a, A, '--minutes', '0.01')
        self.acquire(self.b, A, code=3)
        self.assertTrue(wait_until(lambda: (self.root / 'state' / A / 'free_since').exists()))
        time.sleep(.4)
        self.acquire(self.c, A)

    def test_newly_available_capacity_gets_full_grace(self):
        import time
        self.configure(3)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.5'
        c, d, e = (A[:-1] + suffix for suffix in 'cde')
        self.acquire(self.a, A)
        self.acquire(self.b, B, c, d, code=3)
        self.acquire(self.c, e, code=3)
        time.sleep(.65)
        self.configure(2)
        self.acquire(self.a, e, code=3)
        self.acquire(self.c, e)

    def test_missing_leg_promotes_next_waiter_with_grace(self):
        import time
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.5'
        self.acquire(self.a, 'app')
        self.acquire(self.b, 'app', 'screen', code=3)
        self.acquire(self.c, 'screen', code=3)
        time.sleep(.65)
        queue = self.root / 'state/screen/queue'
        next(p for p in queue.glob('*.json') if json.loads(p.read_text())['session_id'] == 'b').unlink()
        self.acquire(self.a, 'screen', code=3)
        self.acquire(self.c, 'screen')

    def test_promotion_during_expiry_publication(self):
        import time
        self.configure(1)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.5'
        self.env['AGENT_LEASE_TICK_SECONDS'] = '5'
        self.acquire(self.a, A)
        self.acquire(self.b, B, code=3)
        time.sleep(.65)
        # Model a detached holder between removing its record and recording
        # free_since. Keep the real process alive for deterministic cleanup.
        state = self.root / 'state' / A
        record = state / 'holder.json'
        record.rename(state / 'saved')
        try:
            self.assertEqual([e['session_id'] for e in self.status()[B]['queue']], ['b'])
        finally:
            (state / 'saved').rename(record)

    def test_legacy_expiry_preserves_elapsed_grace_for_head_only(self):
        import time
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.5'
        # A pre-upgrade holder has no ticket. Its last action on expiry is
        # publishing free_since, without invoking the new scheduler.
        state = self.root / 'state/screen'
        self.status()
        record = state / 'holder.json'
        record.write_text(json.dumps(dict(session_id='old', holder_pid=self.a.pid,
                                          claude_pid=self.a.pid)))
        try:
            self.acquire(self.b, 'screen', 'app', code=3)
            self.acquire(self.c, 'screen', code=3)
        finally:
            record.unlink()
        (state / 'free_since').write_text(json.dumps(time.time()))
        time.sleep(.65)
        state = self.status()
        self.assertEqual([e['session_id'] for e in state['screen']['queue']], ['c'])
        self.assertFalse(state['app']['queue'])
        self.acquire(self.c, 'screen')

    def test_legacy_expiry_when_group_still_blocked(self):
        import time
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.5'
        self.acquire(self.a, 'app')
        self.status()
        state = self.root / 'state/screen'
        record = state / 'holder.json'
        record.write_text(json.dumps(dict(session_id='old', holder_pid=self.a.pid,
                                          claude_pid=self.a.pid)))
        try:
            self.acquire(self.b, 'screen', 'app', code=3)
        finally:
            record.unlink()
        (state / 'free_since').write_text(json.dumps(time.time()))
        time.sleep(.65)
        self.a.run('release', 'app')
        self.acquire(self.c, 'screen', code=3)
        self.acquire(self.b, 'screen', 'app')

    def legacy_competitors(self, capacity, first_released):
        import time
        self.configure(capacity)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.6'
        self.status()
        app, screen = (self.root / 'state' / n for n in ('app', 'screen'))
        for state in (app, screen):
            (state / 'holder.json').write_text(json.dumps(dict(
                session_id='old', holder_pid=self.c.pid, claude_pid=self.c.pid)))
        try:
            self.acquire(self.a, 'app', A, code=3)
            self.acquire(self.b, 'screen', B, code=3)
            for state in ([app, screen] if first_released else [screen]):
                (state / 'holder.json').unlink()
                (state / 'free_since').write_text(json.dumps(time.time()))
            time.sleep(.5)
            self.a.die()
            time.sleep(.25)
            return [e['session_id'] for e in self.status()[B]['queue']]
        finally:
            for state in (app, screen):
                (state / 'holder.json').unlink(missing_ok=True)

    def test_disjoint_legacy_groups_start_grace_after_capacity_promotion(self):
        self.assertEqual(self.legacy_competitors(1, True), ['b'])
        self.acquire(self.b, 'screen', B)

    def test_spare_capacity_preserves_elapsed_legacy_grace(self):
        self.assertEqual(self.legacy_competitors(2, True), [])

    def test_still_held_legacy_group_does_not_reserve_capacity(self):
        self.assertEqual(self.legacy_competitors(1, False), [])

    def mixed_capacity_queue(self, capacity, paired=False):
        import time
        self.configure(capacity)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.8'
        owner = Session(self, 'host')
        third = A[:-1] + 'c'
        self.acquire(owner, A)
        self.status()
        states = [self.root / 'state' / n for n in ('app', 'screen')]
        for state in states:
            (state / 'holder.json').write_text(json.dumps(dict(
                session_id='old', holder_pid=owner.pid, claude_pid=owner.pid)))
        try:
            first = [A, A[:-1] + 'd'] if paired else [A]
            second = [B, B[:-1] + 'e'] if paired else [B]
            self.acquire(self.a, *first, code=3)
            self.acquire(self.b, 'app', *second, code=3)
            self.acquire(self.c, 'screen', third, code=3)
            owner.run('release', A)
            for state in states:
                (state / 'holder.json').unlink()
                (state / 'free_since').write_text(json.dumps(time.time()))
            time.sleep(.55)
            self.a.die()
            time.sleep(.4)
            state = self.status()
            self.assertEqual(bool(state[B]['queue']), len(first) + len(second) > capacity)
            return [e['session_id'] for e in state[third]['queue']]
        finally:
            for state in states:
                (state / 'holder.json').unlink(missing_ok=True)

    def test_ready_owner_dies_before_legacy_capacity_promotion(self):
        self.assertEqual(self.mixed_capacity_queue(2), ['c'])

    def test_ready_owner_death_with_spare_capacity(self):
        self.assertEqual(self.mixed_capacity_queue(3), [])

    def test_larger_fifo_head_blocks_smaller_legacy_request(self):
        self.assertEqual(self.mixed_capacity_queue(3, paired=True), ['c'])

    def test_larger_fifo_head_fits_with_smaller_legacy_request(self):
        self.assertEqual(self.mixed_capacity_queue(5, paired=True), [])

    def test_legacy_competitor_promoted_behind_another_waiter(self):
        import time
        self.configure(1)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '0.8'
        self.status()
        states = [self.root / 'state' / n for n in ('app', 'screen')]
        for state in states:
            (state / 'holder.json').write_text(json.dumps(dict(
                session_id='old', holder_pid=self.c.pid, claude_pid=self.c.pid)))
        try:
            self.acquire(self.a, 'app', code=3)
            self.acquire(self.b, 'app', B, code=3)
            self.acquire(self.c, 'screen', A, code=3)
            self.a.die()
            for state in states:
                (state / 'holder.json').unlink()
                (state / 'free_since').write_text(json.dumps(time.time()))
            time.sleep(.55)
            self.b.die()
            time.sleep(.4)
            self.assertEqual([e['session_id'] for e in self.status()[A]['queue']], ['c'])
        finally:
            for state in states:
                (state / 'holder.json').unlink(missing_ok=True)

    def test_legacy_release_interrupts_running_grace_without_client_traffic(self):
        import time
        self.configure(1)
        self.env['AGENT_LEASE_GRACE_SECONDS'] = '1'
        self.status()
        states = [self.root / 'state' / n for n in ('app', 'screen')]
        for state in states:
            (state / 'holder.json').write_text(json.dumps(dict(
                session_id='old', holder_pid=self.c.pid, claude_pid=self.c.pid)))
        try:
            self.acquire(self.a, 'app', code=3)
            self.acquire(self.b, 'app', B, code=3)
            self.acquire(self.c, 'screen', A, code=3)
            (states[1] / 'holder.json').unlink()
            (states[1] / 'free_since').write_text(json.dumps(time.time()))
            ticket = self.status()[A]['queue'][0]['ticket']
            self.a.die()
            (states[0] / 'holder.json').unlink()
            (states[0] / 'free_since').write_text(json.dumps(time.time()))
            time.sleep(.7)
            clocks = json.loads((self.root / 'state/.grace.json').read_text())
            self.assertNotIn(ticket, clocks)
            self.b.die()
            time.sleep(.5)
            self.assertEqual([e['session_id'] for e in self.status()[A]['queue']], ['c'])
        finally:
            for state in states:
                (state / 'holder.json').unlink(missing_ok=True)

    def test_observer_rearms_after_renewal_and_exits_on_cancel(self):
        import fcntl
        self.status()
        state = self.root / 'state/screen'
        record = state / 'holder.json'
        record.write_text(json.dumps(dict(session_id='old', holder_pid=self.a.pid,
                                          claude_pid=self.a.pid, expires_at=0)))

        def observing():
            with (state / 'observer').open('a') as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False

        try:
            self.acquire(self.b, 'screen', code=3)
            self.assertTrue(observing())
            for _ in range(3):
                self.status()
            replacement = state / 'renewed'
            replacement.write_text(record.read_text())
            replacement.replace(record)
            self.assertTrue(observing())
            self.b.run('release', 'screen')
            self.assertTrue(wait_until(lambda: not observing()))
            self.acquire(self.b, 'screen', code=3)
            ticket = self.status()['screen']['queue'][0]['ticket']
            replacement.write_text(record.read_text())
            replacement.replace(record)
            self.assertTrue(observing())
        finally:
            record.unlink()
        clocks = self.root / 'state/.grace.json'
        self.assertTrue(wait_until(lambda: clocks.exists() and ticket in json.loads(clocks.read_text())))
        self.assertTrue(wait_until(lambda: not observing()))
