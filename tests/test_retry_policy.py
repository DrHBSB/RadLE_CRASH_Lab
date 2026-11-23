import json
import csv
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import radle_job_queue as q
import radle_retry_policy as policy
from radle_journal_recovery import repair_grants


class RetryPolicyTests(unittest.TestCase):
    def settings(self, ident='test-pass'):
        return dict(id=ident, max_pairs=10, attempts_per_pair=2, spacing_seconds=60,
                    include_uncertain=True, include_quota=True, include_exhausted=True)

    def seed(self, folder, status='terminal', value=None):
        jobs = [q.Job('1', 'model', {})]
        result = q.run(jobs, lambda *_: q.Outcome(status, value or {}), folder, max_attempts=1)
        return jobs, result

    def run_pass(self, jobs, folder, call, ident='test-pass'):
        return q.run(jobs, call, folder, max_attempts=1, resume_blocked=True,
                     retry_authorization=self.settings(ident))

    def test_two_spaced_attempts_then_zero_on_rerun(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs, _ = self.seed(folder)
            seen = []
            def call(job, attempt):
                seen.append(attempt)
                return q.Outcome('terminal', {})
            clock_start = int(time.time()) + 100
            with patch.object(q.time, 'time', side_effect=range(clock_start, clock_start + 100000, 70)):
                result = self.run_pass(jobs, folder, call)
            self.assertEqual(seen, [2, 3])
            state = next(iter(result['states'].values()))
            self.assertEqual(state['attempts'], 3)
            self.assertGreaterEqual(state['ready_at'], 100060)
            self.run_pass(jobs, folder, lambda *_: self.fail('repeated grant'))

    def test_success_stops_second_attempt_and_is_protected(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs, _ = self.seed(folder)
            result = self.run_pass(jobs, folder, lambda *_: q.Outcome('success', {}))
            self.assertEqual(result['calls'], 1)
            self.run_pass(jobs, folder, lambda *_: self.fail('saved response resent'), 'other-pass')

    def test_rate_limit_followup_sends_only_one_attempt_for_confirmed_429(self):
        grant = dict(self.settings(policy.RATE_LIMIT_FOLLOWUP_ID), attempts_per_pair=1,
                     spacing_seconds=120, include_uncertain=False, include_quota=False)
        results = {
            'rate_limited': q.Outcome('terminal', {'http_status': 429}),
            'filtered': q.Outcome('terminal', {'response_metadata': {'finish_reason': 'content_filter'},
                                               'response_received': True, 'response_receipt': {'stage': 'response_received'}}),
            'saved': q.Outcome('success', {}),
            'unknown': q.Outcome('uncertain', {'remote_outcome_unknown': True}),
        }
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job(case, 'sol-pro' if case == 'rate_limited' else 'astra', {}) for case in results]
            q.run(jobs, lambda job, _: results[job.case], folder, max_attempts=1)
            seen = []
            def call(job, attempt):
                seen.append((job.case, attempt))
                return q.Outcome('retry', {'http_status': 429}, retry_after=120)
            options = dict(max_attempts=1, resume_blocked=True, retry_authorization=grant)
            q.run(jobs, call, folder, **options)
            q.run(jobs, call, folder, **options)
            self.assertEqual(seen, [('rate_limited', 2)])
            def retry_filtered(job, attempt):
                seen.append((job.case, attempt))
                return q.Outcome('terminal', results['filtered'].value)
            options['retry_authorization'] = dict(grant, id=policy.CONTENT_FILTER_FOLLOWUP_ID)
            q.run(jobs, retry_filtered, folder, **options)
            q.run(jobs, retry_filtered, folder, **options)
            self.assertEqual(seen, [('rate_limited', 2), ('filtered', 2)])
            options['retry_authorization'] = dict(grant, id=policy.CONTENT_FILTER_SECOND_ID, spacing_seconds=60)
            with patch.object(q.time, 'time', side_effect=range(int(time.time()) + 130, int(time.time()) + 10000, 70)):
                q.run(jobs, retry_filtered, folder, **options)
                q.run(jobs, retry_filtered, folder, **options)
            self.assertEqual(seen, [('rate_limited', 2), ('filtered', 2), ('filtered', 3)])
            first, second = policy.rate_limit_repair_passes(grant, 2)
            self.assertEqual(first, grant)
            options['retry_authorization'] = second
            with patch.object(q.time, 'time', side_effect=range(int(time.time()) + 130, int(time.time()) + 10000, 70)):
                q.run(jobs, call, folder, **options)
                q.run(jobs, call, folder, **options)
            self.assertEqual(seen, [('rate_limited', 2), ('filtered', 2), ('filtered', 3), ('rate_limited', 3)])

    def test_new_unknown_quota_rejection_or_block_stops_pair(self):
        for status in ['uncertain', 'quota', 'blocked', 'rejected']:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                jobs, _ = self.seed(folder)
                result = self.run_pass(jobs, folder, lambda *_: q.Outcome(status, {}))
                self.assertEqual(result['calls'], 1)
                self.run_pass(jobs, folder, lambda *_: self.fail('held outcome resent'))

    def test_old_unknown_and_quota_are_explicitly_eligible(self):
        for status in ['uncertain', 'quota', 'terminal']:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                jobs, _ = self.seed(folder, status, {'remote_outcome_unknown': status == 'uncertain'})
                result = self.run_pass(jobs, folder, lambda *_: q.Outcome('success', {}))
                self.assertEqual(result['calls'], 1)

    def test_timeout_replacement_uses_one_grant_and_survives_rerun(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job(str(i), 'model', {}) for i in range(3)]
            error = dict(execution_stage='request_error', error_type='TimeoutError',
                         http_status=None, error_receipt={'stage': 'request_error'})
            results = {'0': q.Outcome('uncertain', error),
                       '1': q.Outcome('uncertain', {}),
                       '2': q.Outcome('terminal', {})}
            q.run(jobs, lambda job, _: results[job.case], folder, max_attempts=2)
            settings = dict(self.settings(policy.TIMEOUT_REPLACEMENT_ID),
                            attempts_per_pair=1, include_exhausted=False)
            with patch.object(q.time, 'time', side_effect=range(int(time.time()) + 100, int(time.time()) + 10000, 70)):
                def replace(job, attempt):
                    self.assertEqual((job.case, attempt), ('0', 2))
                    return q.Outcome('retry', {'http_status': 503})
                result = q.run(jobs, replace, folder, max_attempts=2, resume_blocked=True,
                               retry_authorization=settings, first_503_seen=set())
            self.assertEqual(result['calls'], 1)
            self.assertFalse(policy.eligible(result['states'][jobs[0].key], self.settings()))
            self.assertEqual(q.run(jobs, lambda *_: self.fail('replacement resent'), folder,
                                   max_attempts=2, resume_blocked=True,
                                   retry_authorization=settings)['calls'], 0)

    def test_timeout_cap_chain_steps_down_once_across_resume(self):
        from radle_attempt_artifacts import new_identity, persist, response_metadata
        from radle_attempt_ledger import read_ledger
        from radle_reasoning_ceiling import CeilingPolicy

        cap = 32768
        model = dict(id='model', name='model', extra={'reasoning': {'effort': 'xhigh'}})
        timeout = dict(execution_stage='request_error', error_type='TimeoutError',
                       http_status=None, error_receipt={'stage': 'request_error'})
        replacement_policy = dict(self.settings(policy.TIMEOUT_REPLACEMENT_ID),
                                  attempts_per_pair=1, include_exhausted=False)
        cap_policy = dict(replacement_policy, id=policy.CAP_FOLLOWUP_ID, include_uncertain=False)
        for final in (q.Outcome('success', {}), q.Outcome('retry', {'http_status': 503})):
            with self.subTest(final=final.status), tempfile.TemporaryDirectory() as folder:
                queue_dir = Path(folder) / 'queue'
                jobs, _ = self.seed(queue_dir, 'uncertain', timeout)
                job, = jobs
                catalog = {'model': {'supported_efforts': ['xhigh', 'high', 'medium', 'low']}}

                def replace(_, attempt):
                    _, decision = CeilingPolicy(catalog=catalog, first_hit_threshold=1).choose(
                        model, job.case, attempt, cap)
                    response = dict(choices=[{'finish_reason': 'length', 'message': {'content': ''}}],
                                    usage={'completion_tokens': cap})
                    receipt = persist(Path(folder) / 'attempt_artifacts',
                                      new_identity(job.case, job.model, attempt, {}),
                                      'response_received', response)
                    return q.Outcome('retry', dict(
                        reason='output_cap_reached_without_final_answer', response_received=True,
                        response_receipt=receipt, response_metadata=response_metadata(response),
                        attempt_history=dict(collection_attempt=attempt, max_output_tokens=cap,
                                             reasoning_retry=decision)))

                capped = q.run(jobs, replace, queue_dir, max_attempts=1, resume_blocked=True,
                               retry_authorization=replacement_policy)
                state = capped['states'][job.key]
                self.assertEqual((state['status'], state['attempts']), ('failed', 2))
                self.assertFalse(policy.eligible(state, self.settings()))
                self.assertFalse(policy.eligible(dict(state, value=dict(state['value'], response_received=False)),
                                                 cap_policy))
                journal = queue_dir / 'events.jsonl'
                with journal.open(encoding='utf-8') as stream:
                    manifest = json.loads(next(stream))
                history = read_ledger(journal, manifest)

                def step_down(_, attempt):
                    ceiling = CeilingPolicy(history, catalog=catalog, first_hit_threshold=1)
                    _, decision = ceiling.choose(model, job.case, attempt, cap)
                    self.assertEqual((attempt, decision['selected_effort'], decision['max_output_tokens']),
                                     (3, 'high', cap))
                    return final

                after_spacing = time.time() + cap_policy['spacing_seconds'] + 1
                with patch.object(q.time, 'time', return_value=after_spacing):
                    repaired = q.run(jobs, step_down, queue_dir, max_attempts=1, resume_blocked=True,
                                     retry_authorization=cap_policy, first_503_seen=set())
                state = repaired['states'][job.key]
                self.assertEqual((state['attempts'], state['repair_attempt']), (3, 3))
                self.assertEqual(state['retry_authorizations'],
                                 [policy.TIMEOUT_REPLACEMENT_ID, policy.CAP_FOLLOWUP_ID])
                for settings in (None, self.settings(), replacement_policy, cap_policy):
                    again = q.run(jobs, lambda *_: self.fail('fourth request'), queue_dir,
                                  max_attempts=1, resume_blocked=True, retry_authorization=settings)
                    self.assertEqual(again['calls'], 0)

    def test_undispatched_timeout_grant_does_not_overwrite_original_outcome(self):
        with tempfile.TemporaryDirectory() as folder:
            error = dict(execution_stage='request_error', error_type='TimeoutError',
                         http_status=None, error_receipt={'stage': 'request_error'})
            jobs, result = self.seed(folder, 'uncertain', error)
            key = jobs[0].key
            settings = dict(self.settings(policy.TIMEOUT_REPLACEMENT_ID), attempts_per_pair=1)
            q.append(Path(folder) / 'events.jsonl', policy.event_for(key, result['states'][key], settings))
            original = dict(self.settings(), include_uncertain=False)
            held = q.run(jobs, lambda *_: self.fail('wrong pass dispatched'), folder,
                         max_attempts=1, resume_blocked=True, retry_authorization=original)
            self.assertEqual(held['states'][key]['status'], 'uncertain')
            recovered = q.run(jobs, lambda *_: q.Outcome('success', {}), folder,
                              max_attempts=1, resume_blocked=True, retry_authorization=settings)
            self.assertEqual(recovered['states'][key]['status'], 'success')

    def test_refusal_flag_and_block_are_protected(self):
        for status in ['rejected', 'flagged', 'blocked', 'success']:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                jobs, _ = self.seed(folder, status)
                self.run_pass(jobs, folder, lambda *_: self.fail('protected pair resent'))

    def test_policy_bound_and_prior_fingerprint_fail_closed(self):
        state = dict(status='terminal', attempts=2, value={})
        event = policy.event_for('key', state, self.settings())
        state['attempts'] = 3
        with self.assertRaises(ValueError):
            policy.apply(state, event)
        with tempfile.TemporaryDirectory() as folder:
            jobs, _ = self.seed(folder)
            bad = self.settings(); bad['attempts_per_pair'] = 3
            with self.assertRaises(ValueError):
                q.run(jobs, lambda *_: self.fail(), folder, resume_blocked=True, retry_authorization=bad)

    def test_archive_grants_preserve_generic_authority(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs, _ = self.seed(folder)
            result = self.run_pass(jobs, folder, lambda *_: q.Outcome('success', {}))
            journal = Path(folder) / 'events.jsonl'
            data = journal.read_bytes(); manifest = json.loads(data.splitlines()[0])
            grants = repair_grants(data, manifest, journal)
            grant = next(iter(grants.values()))
            self.assertEqual(grant['repair_attempt'], 3)
            self.assertEqual(grant['retry_authorizations'], ['test-pass'])
            self.assertEqual(q.replay(journal, manifest), result['states'])

    def test_other_pair_runs_while_first_pair_cools_down(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job(str(i), 'model', {}) for i in (1, 2)]
            q.run(jobs, lambda *_: q.Outcome('terminal', {}), folder, max_attempts=1)
            seen = []
            def call(job, attempt):
                seen.append((job.case, attempt))
                return q.Outcome('terminal', {})
            clock_start = int(time.time()) + 100
            # Clock advances deterministically while real code enforces60second ready_at.
            with patch.object(q.time, 'time', side_effect=range(clock_start, clock_start + 100000, 70)):
                self.run_pass(jobs, folder, call)
            self.assertEqual(seen[:2], [('1', 2), ('2', 2)])
            self.assertEqual(len(seen), 4)

    def test_damaged_journal_recovery_retains_pass_and_never_repeats(self):
        from radle_journal_recovery import recover, sha
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            jobs, _ = self.seed(folder)
            result = self.run_pass(jobs, folder, lambda *_: q.Outcome('success', {}))
            journal = folder / 'events.jsonl'
            manifest = json.loads(journal.read_bytes().splitlines()[0])
            output = folder / 'results.csv'
            with output.open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=['Master_Case_ID', 'Diagnosis_model', 'Raw_Response_model'])
                writer.writeheader(); writer.writerow(dict(Master_Case_ID='1', Diagnosis_model='saved', Raw_Response_model='answer'))
            checkpoint = folder / 'checkpoint.json'
            checkpoint.write_text(json.dumps(dict(csv_sha256=sha(output), states=result['states'])))
            with journal.open('ab') as stream:
                stream.write(b'corrupt line\n')
            restored = recover(q, journal, manifest, output, checkpoint)
            self.assertEqual(next(iter(restored.values()))['retry_authorizations'], ['test-pass'])
            self.run_pass(jobs, folder, lambda *_: self.fail('recovered saved pair resent'))

    def test_pending_exhausted_and_max_pair_limit(self):
        state = dict(status='pending', attempts=2, value={})
        event = policy.event_for('key', state, self.settings())
        self.assertEqual(event['attempt'], 4)
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job(str(i), 'model', {}) for i in (1, 2)]
            q.run(jobs, lambda *_: q.Outcome('terminal', {}), folder, max_attempts=1)
            settings = self.settings(); settings['max_pairs'] = 1
            with self.assertRaisesRegex(ValueError, 'maximum pair count'):
                q.run(jobs, lambda *_: self.fail(), folder, max_attempts=1,
                      resume_blocked=True, retry_authorization=settings)

    def test_collector_billing_and_capture_wiring(self):
        import contextlib
        import io
        import test_concurrent_collection as fixtures
        import radle_concurrent_collection as collector
        fixture = fixtures.IntegrationTests(); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        response = fixture.response()
        response.choices[0].message.content = ''
        fixture.client.chat.completions.create.side_effect = lambda **_: response
        with contextlib.redirect_stdout(io.StringIO()):
            fixture.run_collection(max_attempts=1, concurrency=1, allow_partial_result=True)
        fixture.client.chat.completions.create.reset_mock()
        with patch.object(collector, 'check_openrouter_funds', return_value={'status': 'exhausted'}), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'billing check'):
                fixture.run_collection(max_attempts=1, concurrency=1, resume_blocked=True,
                                       allow_partial_result=True, retry_authorization=self.settings())
        fixture.client.chat.completions.create.assert_not_called()
        fixture.client.chat.completions.create.side_effect = lambda **_: fixture.response()
        with patch.object(collector, 'check_openrouter_funds', return_value={'status': 'available'}), contextlib.redirect_stdout(io.StringIO()):
            fixture.run_collection(max_attempts=1, concurrency=1, resume_blocked=True,
                                   allow_partial_result=True, retry_authorization=self.settings())
        self.assertEqual(fixture.client.chat.completions.create.call_count, 3)
        artifacts = list(Path(str(fixture.output) + '.concurrent/attempt_artifacts').glob('*.response_received.*.json'))
        self.assertEqual(len(artifacts), 6)

    def test_legacy_first_repair_can_enter_generic_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs, _ = self.seed(folder)
            q.run(jobs, lambda *_: q.Outcome('terminal', {}), folder, max_attempts=1, repair_once=True)
            self.run_pass(jobs, folder, lambda *_: q.Outcome('success', {}))
            journal = Path(folder) / 'events.jsonl'
            data = journal.read_bytes(); manifest = json.loads(data.splitlines()[0])
            self.assertEqual(next(iter(repair_grants(data, manifest, journal).values()))['retry_authorizations'], ['test-pass'])


if __name__ == '__main__':
    unittest.main()
