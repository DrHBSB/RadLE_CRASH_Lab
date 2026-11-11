import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import radle_job_queue as q
import radle_concurrent_collection as cc
import radle_benchmark as rb
import test_concurrent_collection as fixtures


class PacingTests(unittest.TestCase):
    def test_direct_morning_resumes_the_same_queue_with_provider_provenance(self):
        from radle_collection_admission import load_config
        from radle_direct_morning import DirectMorningClient
        fixture = fixtures.IntegrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = Path(__file__).resolve().parents[1]
        fixture.models = load_config(root / 'configs/radle_collection.json')['new_models']
        fable, carbon = fixture.models
        original = fixture.response(reasoning='visible').model_copy(update={
            'model': fable['id'], 'provider': 'Anthropic'})
        timeout = fixture.response().model_dump()
        timeout.update(model=None, choices=[], error={'code': 504})
        # The published collector saved Fable but treated Carbon's 504 as blocked.
        fixture.client.chat.completions.create.side_effect = [original, type(original).model_construct(**timeout)]
        with patch.object(cc, 'embedded_transient_error', return_value=None), contextlib.redirect_stdout(io.StringIO()):
            fixture.run_collection(test_limit=1, max_attempts=2, max_output_tokens=32768,
                                   concurrency=1, allow_partial_result=True)
        journal = Path(str(fixture.output) + '.concurrent') / 'queue' / 'events.jsonl'
        before = journal.read_bytes()
        client = DirectMorningClient('fake-anthropic', 'fake-gemini')
        carbon_response = dict(modelVersion='gemini-4-carbon', responseId='direct-carbon',
            candidates=[dict(finishReason='STOP', content=dict(parts=[
                dict(text='visible Gemini reasoning fake-gemini', thought=True),
                dict(text='{"diagnosis":"synthetic carbon","likert_score":3}')]))],
            usageMetadata=dict(promptTokenCount=20, candidatesTokenCount=40, thoughtsTokenCount=20))
        fixture.client = client
        console = io.StringIO()
        with (patch.object(client, 'spending_preflight', return_value={'status': 'available'}),
              patch.object(client, '_gemini', return_value=carbon_response) as generate,
              patch.object(client._anthropic.messages, 'stream') as fable_stream,
              contextlib.redirect_stdout(console)):
            frame = fixture.run_collection(test_limit=1, max_attempts=2, max_output_tokens=32768,
                                           concurrency=1, resume_blocked=True)
        fable_stream.assert_not_called()
        generate.assert_called_once()
        request = generate.call_args.args[0]
        self.assertEqual(request['generationConfig']['maxOutputTokens'], 32768)
        self.assertEqual(request['generationConfig']['thinkingConfig']['thinkingLevel'], 'HIGH')
        self.assertEqual(frame.loc[0, 'Diagnosis_' + fable['name']], 'synthetic finding')
        self.assertEqual(frame.loc[0, 'Diagnosis_' + carbon['name']], 'synthetic carbon')
        self.assertEqual(frame.loc[0, 'Transport_' + carbon['name']], 'google_gemini_direct')
        self.assertEqual(frame.loc[0, 'Reasoning_Raw_' + carbon['name']],
                         'visible Gemini reasoning [REDACTED_KEY]')
        self.assertNotIn('fake-gemini', journal.read_text(encoding='utf-8'))
        self.assertNotIn('visible Gemini reasoning', console.getvalue())
        self.assertIn('reasoning chars', console.getvalue())
        from radle_attempt_ledger import read_ledger
        manifest = json.loads(before.splitlines()[0])
        evidence = next(row for row in read_ledger(journal, manifest)
                        if row['event'] == 'result' and row['event_attempt'] == 2)
        self.assertEqual(evidence['transport'], 'google_gemini_direct')
        self.assertEqual(evidence['returned_provider_model'], 'gemini-4-carbon')
        self.assertEqual(evidence['reasoning_tokens'], 20)
        self.assertEqual(evidence['readable_reasoning_chars'],
                         len('visible Gemini reasoning [REDACTED_KEY]'))
        self.assertTrue(journal.read_bytes().startswith(before))
        starts = [e for e in map(json.loads, journal.read_bytes().splitlines()) if e.get('type') == 'start']
        self.assertEqual([e['attempt'] for e in starts], [1, 1, 2])

    def test_embedded_504_is_recognized_without_accepting_answer(self):
        response = {'id': 'gen-test', 'model': None, 'choices': [], 'usage': None,
                    'error': {'code': 504, 'message': 'The operation was aborted',
                              'metadata': {'error_type': 'timeout'}}}
        self.assertEqual(cc.embedded_transient_error(response), 504)
        response['choices'] = [{'message': {'content': 'a saved answer'}}]
        self.assertIsNone(cc.embedded_transient_error(response))
        response['choices'] = []
        response['output'] = [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'partial answer'}]}]
        self.assertIsNone(cc.embedded_transient_error(response))
        del response['output']
        del response['choices']
        self.assertEqual(cc.embedded_transient_error(response), 504)
        response['error']['code'] = 503
        self.assertIsNone(cc.embedded_transient_error(response))
        response['error']['code'] = 400
        self.assertIsNone(cc.embedded_transient_error(response))

    def test_embedded_504_uses_original_retry_budget(self):
        fixture = fixtures.IntegrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.client.base_url = 'https://openrouter.ai/api/v1'
        response = fixture.response(reasoning='visible').model_dump()
        response['choices'] = []
        response['error'] = {'code': 504, 'message': 'The operation was aborted',
                             'metadata': {'error_type': 'timeout'}}
        timeout = type(fixture.response()).model_validate(response)
        fixture.client.chat.completions.create.side_effect = [timeout, fixture.response(reasoning='visible')]
        with patch.object(cc, 'retry_delay', return_value=0), contextlib.redirect_stdout(io.StringIO()):
            result = fixture.run_collection(test_limit=1, max_attempts=2, concurrency=1)
        self.assertEqual(fixture.client.chat.completions.create.call_count, 2)
        self.assertEqual(result.loc[0, 'Diagnosis_any_model'], 'synthetic finding')
        journal = Path(str(fixture.output) + '.concurrent/queue/events.jsonl')
        events = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual([x['attempt'] for x in events if x.get('type') == 'start'], [1, 2])

    def test_unstarted_jobs_do_not_receive_repair_grants(self):
        policy = dict(id='test', max_pairs=4, attempts_per_pair=2, spacing_seconds=60,
                      include_uncertain=False, include_quota=False, include_exhausted=True)
        self.assertFalse(q.repair_candidate({'status': 'pending', 'attempts': 0, 'value': {}}, policy, 2))
        self.assertTrue(q.repair_candidate({'status': 'pending', 'attempts': 2, 'value': {}}, policy, 2))

    def test_unused_legacy_repair_grant_is_removed_without_call_or_reset(self):
        import radle_retry_policy as retry
        with tempfile.TemporaryDirectory() as folder:
            work = [q.Job('1', 'model', {})]
            stop = threading.Event(); stop.set()
            q.run(work, lambda *_: self.fail('unexpected request'), folder, max_attempts=2, stop=stop)
            journal = Path(folder) / 'events.jsonl'
            manifest = json.loads(journal.read_text().splitlines()[0])
            state = q.replay(journal, manifest)[work[0].key]
            policy = dict(id='old-pass', max_pairs=1, attempts_per_pair=2, spacing_seconds=60,
                          include_uncertain=False, include_quota=False, include_exhausted=True)
            q.append(journal, retry.event_for(work[0].key, state, policy))
            prior = journal.read_bytes()
            from radle_journal_recovery import repair_grants
            self.assertIn(work[0].key, repair_grants(prior, manifest, journal))
            result = q.run(work, lambda *_: self.fail('unexpected request'), folder, max_attempts=2,
                           resume_blocked=True, retry_authorization=policy)
            self.assertEqual(result['calls'], 0)
            self.assertTrue(journal.read_bytes().startswith(prior))
            restored = q.replay(journal, manifest)[work[0].key]
            self.assertEqual(restored['status'], 'pending')
            self.assertEqual(restored['attempts'], 0)
            self.assertNotIn('retry_policy', restored)
            self.assertNotIn('repair_attempt', restored)
            self.assertNotIn(work[0].key, repair_grants(journal.read_bytes(), manifest, journal))

    def test_unused_grant_after_recovered_checkpoint_can_be_revoked(self):
        import radle_retry_policy as retry
        from radle_journal_recovery import recover, repair_grants, sha
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'queue'; work = [q.Job('1', 'model', {})]
            stop = threading.Event(); stop.set()
            q.run(work, lambda *_: self.fail('unexpected request'), folder, max_attempts=2, stop=stop)
            journal = folder / 'events.jsonl'; manifest = json.loads(journal.read_bytes().splitlines()[0])
            csv_path = Path(root) / 'results.csv'; csv_path.write_text('Master_Case_ID\n1\n')
            checkpoint = Path(root) / 'checkpoint.json'
            checkpoint.write_text(json.dumps({'csv_sha256': sha(csv_path), 'states': {
                work[0].key: {'status': 'pending', 'attempts': 0}}}))
            with journal.open('ab') as handle: handle.write(b'corrupt tail\n')
            recover(q, journal, manifest, csv_path, checkpoint)
            state = q.replay(journal, manifest)[work[0].key]
            policy = dict(id='old-pass', max_pairs=1, attempts_per_pair=2, spacing_seconds=60,
                          include_uncertain=False, include_quota=False, include_exhausted=True)
            q.append(journal, retry.event_for(work[0].key, state, policy))
            q.run(work, lambda *_: self.fail('unexpected request'), folder, max_attempts=2,
                  resume_blocked=True, stop=stop)
            self.assertFalse(repair_grants(journal.read_bytes(), manifest, journal))

    def test_existing_blocked_504_reclassified_with_verified_original_receipt(self):
        import radle_attempt_artifacts as artifacts
        with tempfile.TemporaryDirectory() as folder:
            folder = str(Path(folder) / 'queue')
            work = [q.Job('1', 'model', {})]
            identity = {'attempt_id': 'a'*32, 'case': '1', 'model': 'model',
                        'journal_attempt': 1, 'request_sha256': 'b'*64}
            response = {'id': 'gen-old', 'model': None, 'choices': [],
                        'error': {'code': 504, 'metadata': {'error_type': 'timeout'}}}
            receipt = artifacts.persist(Path(folder).parent / 'attempt_artifacts', identity, 'response_received', response)
            def old_call(*_):
                return q.Outcome('blocked', {'execution_stage': 'local_response_processing',
                    'response_received': True, 'request_identity': identity, 'response_receipt': receipt})
            q.run(work, old_call, folder, concurrency=1, max_attempts=2)
            journal = Path(folder) / 'events.jsonl'; before = journal.read_bytes()
            seen = []
            result = q.run(work, lambda job, attempt: (seen.append(attempt) or q.Outcome('success')),
                           folder, concurrency=1, max_attempts=2, resume_blocked=True)
            self.assertEqual(seen, [2])
            self.assertEqual(result['states'][work[0].key]['attempts'], 2)
            self.assertTrue(journal.read_bytes().startswith(before))
            self.assertEqual(q.run(work, lambda *_: self.fail('saved pair resent'), folder,
                                   concurrency=1, max_attempts=2)['calls'], 0)

    def test_existing_response_with_bad_hash_is_never_retried(self):
        import radle_attempt_artifacts as artifacts
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'queue'; work = [q.Job('1', 'model', {})]
            identity = {'attempt_id': 'a'*32, 'case': '1', 'model': 'model',
                        'journal_attempt': 1, 'request_sha256': 'b'*64}
            receipt = artifacts.persist(Path(root) / 'attempt_artifacts', identity, 'response_received',
                {'id': 'gen-old', 'model': None, 'choices': [], 'error': {'code': 504}})
            q.run(work, lambda *_: q.Outcome('blocked', {'execution_stage': 'local_response_processing',
                'response_received': True, 'request_identity': identity, 'response_receipt': receipt}),
                folder, concurrency=1, max_attempts=2)
            Path(receipt['path']).write_text('tampered')
            seen = []
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                q.run(work, lambda *_: seen.append(True), folder, concurrency=1,
                      max_attempts=2, resume_blocked=True)
            self.assertEqual(seen, [])

    def test_damaged_journal_audit_preserves_both_correction_events(self):
        import radle_attempt_artifacts as artifacts
        import radle_retry_policy as retry
        from radle_journal_recovery import recover, sha
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'queue'; work = [q.Job('1', 'carbon', {}), q.Job('1', 'fable', {})]
            identity = {'attempt_id': 'a'*32, 'case': '1', 'model': 'carbon',
                        'journal_attempt': 1, 'request_sha256': 'b'*64}
            receipt = artifacts.persist(Path(root) / 'attempt_artifacts', identity, 'response_received',
                {'id': 'gen-old', 'model': None, 'choices': [], 'error': {'code': 504}})
            q.run(work, lambda *_: q.Outcome('blocked', {'execution_stage': 'local_response_processing',
                'response_received': True, 'request_identity': identity, 'response_receipt': receipt}),
                folder, concurrency=1, max_attempts=2)
            journal = folder / 'events.jsonl'; manifest = json.loads(journal.read_bytes().splitlines()[0])
            states = q.replay(journal, manifest)
            policy = dict(id='old-pass', max_pairs=2, attempts_per_pair=2, spacing_seconds=60,
                          include_uncertain=False, include_quota=False, include_exhausted=True)
            q.append(journal, retry.event_for(work[1].key, states[work[1].key], policy))
            stop = threading.Event(); stop.set()
            csv_path = Path(root) / 'results.csv'; csv_path.write_text('Master_Case_ID\n1\n')
            checkpoint = Path(root) / 'checkpoint.json'
            checkpoint.write_text(json.dumps({'csv_sha256': sha(csv_path), 'states': {
                key: {'status': state['status'], 'attempts': state['attempts']}
                for key, state in states.items()}}))
            q.run(work, lambda *_: self.fail('unexpected request'), folder, concurrency=1,
                  max_attempts=2, resume_blocked=True, stop=stop)
            with journal.open('ab') as handle: handle.write(b'corrupt tail\n')
            restored = recover(q, journal, manifest, csv_path, checkpoint, validate_only=True)
            self.assertEqual(restored[work[0].key]['status'], 'retry')
            self.assertEqual(restored[work[0].key]['attempts'], 1)
            self.assertEqual(restored[work[1].key]['status'], 'pending')
            self.assertNotIn('retry_policy', restored[work[1].key])
            self.assertEqual(recover(q, journal, manifest, csv_path, checkpoint), restored)
            self.assertEqual(q.replay(journal, manifest), restored)

    def test_paused_400_job_run_reconciles_unused_grants_and_resumes(self):
        import radle_attempt_artifacts as artifacts
        import radle_retry_policy as retry
        from radle_journal_recovery import repair_grants
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'queue'
            work = [q.Job('1', 'fable', {}), q.Job('1', 'carbon', {})]
            work += [q.Job(str(i), model, {}) for i in range(2, 201) for model in ('fable', 'carbon')]
            identity = {'attempt_id': 'a'*32, 'case': '1', 'model': 'carbon',
                        'journal_attempt': 1, 'request_sha256': 'b'*64}
            receipt = artifacts.persist(Path(root) / 'attempt_artifacts', identity, 'response_received',
                {'id': 'gen-old', 'model': None, 'choices': [], 'error': {'code': 504}})
            def initial(job, attempt):
                if job.model == 'fable':
                    return q.Outcome('success', {'saved': True})
                return q.Outcome('blocked', {'execution_stage': 'local_response_processing',
                    'response_received': True, 'request_identity': identity, 'response_receipt': receipt})
            first = q.run(work, initial, folder, concurrency=1, max_attempts=2)
            self.assertEqual(first['calls'], 2)
            policy = dict(id='old-pass', max_pairs=400, attempts_per_pair=2, spacing_seconds=60,
                          include_uncertain=False, include_quota=False, include_exhausted=True)
            journal = folder / 'events.jsonl'
            for key, state in first['states'].items():
                if state['status'] == 'pending':
                    q.append(journal, retry.event_for(key, state, policy))
            original = journal.read_bytes()
            self.assertEqual(sum(json.loads(x).get('type') == 'retry_pass_authorized'
                                 for x in original.splitlines()), 398)
            seen = []
            result = q.run(work, lambda job, attempt: (seen.append((job.key, attempt)) or q.Outcome('success')),
                           folder, concurrency=1, max_attempts=2, resume_blocked=True)
            self.assertTrue(result['complete'])
            self.assertEqual(len(seen), 399)
            self.assertNotIn(work[0].key, [key for key, _ in seen])
            self.assertIn((work[1].key, 2), seen)
            self.assertTrue(all(attempt == 1 for key, attempt in seen if key != work[1].key))
            self.assertTrue(journal.read_bytes().startswith(original))
            manifest = json.loads(original.splitlines()[0])
            self.assertFalse(repair_grants(journal.read_bytes(), manifest, journal))
            self.assertEqual(q.run(work, lambda *_: self.fail('saved answer resent'), folder,
                                   concurrency=1, max_attempts=2)['calls'], 0)

    def test_repair_with_ineligible_blocked_job_does_not_spin(self):
        with tempfile.TemporaryDirectory() as folder:
            work = [q.Job('1', 'model', {}), q.Job('2', 'model', {})]
            q.run(work, lambda *_: q.Outcome('blocked'), folder, concurrency=1, max_attempts=2)
            policy = dict(id='test', max_pairs=2, attempts_per_pair=2, spacing_seconds=60,
                          include_uncertain=False, include_quota=False, include_exhausted=True)
            stop = threading.Event()
            timer = threading.Timer(1, stop.set)
            timer.start()
            try:
                result = q.run(work, lambda *_: self.fail('unexpected request'), folder, max_attempts=2,
                               concurrency=1, resume_blocked=True, retry_authorization=policy, stop=stop)
            finally:
                timer.cancel()
            self.assertFalse(stop.is_set(), 'repair pass spun instead of returning')
            self.assertEqual(result['calls'], 0)
            self.assertTrue(result['paused'])

    def test_rate_limit_paces_other_cases_and_replays_without_more_calls(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job('1', 'a', {}), q.Job('2', 'a', {}), q.Job('3', 'b', {})]
            starts = {}
            limited_at = []
            def call(job, attempt):
                starts[job.case] = time.time()
                if job.case == '1':
                    limited_at.append(time.time())
                    return q.Outcome('retry', {'http_status': 429}, .08)
                return q.Outcome('success', {})
            result = q.run(jobs, call, folder, concurrency=1, max_attempts=1)
            self.assertGreaterEqual(starts['2'] - limited_at[0], .07)
            self.assertLess(starts['3'], starts['2'])
            self.assertEqual(result['calls'], 3)
            self.assertEqual(q.run(jobs, lambda *_: self.fail('resent'), folder, max_attempts=1)['calls'], 0)

    def test_failed_repair_preserves_model_cooldown(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job(str(i), 'a', {}) for i in (1, 2)]
            q.run(jobs, lambda *_: q.Outcome('terminal'), folder, max_attempts=1)
            starts = []
            def call(*_):
                starts.append(time.time())
                return q.Outcome('retry', {'http_status': 429}, .06)
            result = q.run(jobs, call, folder, concurrency=1, max_attempts=1, repair_once=True)
            self.assertGreaterEqual(starts[1] - starts[0], .05)
            self.assertTrue(all(s['status'] == 'failed' for s in result['states'].values()))
            self.assertTrue(q.model_pacing(result['states'])['a']['limited'])

    def test_replay_keeps_remaining_cooldown(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job('1', 'a', {}), q.Job('2', 'a', {})]
            q.run(jobs, lambda *_: q.Outcome('retry', {'http_status': 429}, .1), folder,
                  max_attempts=1, selected_keys={jobs[0].key})
            calls = []
            before = time.time()
            q.run(jobs, lambda *_: calls.append(time.time()) or q.Outcome('success'), folder, max_attempts=1)
            self.assertGreaterEqual(calls[0] - before, .07)

    def test_retry_after_formats_and_invalid_values(self):
        self.assertEqual(cc.retry_delay('120', 1, now=0), 120)
        self.assertEqual(cc.retry_delay('Thu, 01 Jan 1970 00:02:00 GMT', 1, now=0), 120)
        for value in (None, 'bad', 'nan', '-1', 'inf'):
            self.assertEqual(cc.retry_delay(value, 1, now=0), 60)

    def test_model_stays_single_slot_after_rate_limit_until_success(self):
        with tempfile.TemporaryDirectory() as folder:
            jobs = [q.Job(str(i), 'a', {}) for i in range(4)]
            q.run(jobs, lambda *_: q.Outcome('retry', {'http_status': 429}, .02), folder,
                  max_attempts=1, selected_keys={jobs[0].key})
            active = 0
            maximum = 0
            lock = threading.Lock()
            def call(*_):
                nonlocal active, maximum
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                time.sleep(.015)
                with lock:
                    active -= 1
                return q.Outcome('terminal')
            q.run(jobs, call, folder, max_attempts=1, concurrency=3)
            self.assertEqual(maximum, 1)

    def test_exhausted_display_and_historical_hold(self):
        states = {'["1","a"]': dict(status='pending', attempts=2, value={}),
                  '["2","a"]': dict(status='quota', attempts=2, value={})}
        self.assertEqual(cc.waiting_counts(states, (), 2), (0, 1))
        with patch.object(cc, 'notebook_display', return_value=None):
            ui = cc.LiveProgress([{'name':'a'}], ['1','2'], [q.Job('1','a',{}),q.Job('2','a',{})],
                                 {'1':['["1","a"]'],'2':['["2","a"]']}, 3, 2, '/absent')
        ui.publisher = lambda *_a, **_k: type('Handle', (), {'update': lambda *_a, **_k: None})()
        ui.update('heartbeat', None, states, ())
        self.assertNotIn('PAUSING', ui.render())
        self.assertIn('1 exhausted', ui.render())


class PartialAuditTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.IntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_partial_return_and_read_only_audit_never_resend(self):
        f = self.fixture
        def wrapped(jobs, call, folder, **options):
            return real_run(jobs, lambda job, attempt: q.Outcome('rejected') if job.case == '1' else call(job, attempt), folder, **options)
        real_run = q.run
        with patch.object(q, 'run', side_effect=wrapped), contextlib.redirect_stdout(io.StringIO()):
            frame = f.run_collection(max_attempts=2, allow_partial_result=True)
        self.assertEqual(len(frame.attrs['unresolved_pairs']), 1)
        before = f.output.read_bytes()
        journal = Path(str(f.output) + '.concurrent/queue/events.jsonl')
        journal_before = journal.read_bytes()
        f.client.chat.completions.create.reset_mock()
        result = rb.audit_saved_collection(f.output, f.models, 3, 16384)
        self.assertEqual(result['inference_calls'], 0)
        self.assertIsNone(result['final_manifest'])
        self.assertEqual(len(result['unresolved_pairs']), 1)
        f.client.chat.completions.create.assert_not_called()
        self.assertEqual(before, f.output.read_bytes())
        self.assertEqual(journal_before, journal.read_bytes())
        with self.assertRaisesRegex(RuntimeError, 'unresolved outcomes'), contextlib.redirect_stdout(io.StringIO()):
            f.run_collection(max_attempts=2)

    def test_audit_validates_damaged_journal_without_writes_or_calls(self):
        f = self.fixture
        with contextlib.redirect_stdout(io.StringIO()):
            f.run_collection(max_attempts=2)
        journal = Path(str(f.output) + '.concurrent/queue/events.jsonl')
        with journal.open('ab') as stream:
            stream.write(b'not json\n')
        folder = Path(str(f.output) + '.concurrent')
        before = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        csv_before = f.output.read_bytes()
        f.client.chat.completions.create.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()):
            result = rb.audit_saved_collection(f.output, f.models, 3, 16384)
        self.assertEqual(result['evidence_source'], 'validated_csv_bound_checkpoint')
        self.assertEqual(result['inference_calls'], 0)
        f.client.chat.completions.create.assert_not_called()
        self.assertEqual(csv_before, f.output.read_bytes())
        self.assertEqual(before, {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob('*') if p.is_file()})

    def test_audit_refuses_lock_and_hash_mismatch(self):
        f = self.fixture
        with contextlib.redirect_stdout(io.StringIO()):
            f.run_collection(max_attempts=2)
        lock = Path(str(f.output) + '.concurrent/writer.lock')
        lock.write_text('123')
        with self.assertRaisesRegex(RuntimeError, 'writer lock'):
            rb.audit_saved_collection(f.output, f.models, 3, 16384)
        lock.unlink()
        f.output.write_bytes(f.output.read_bytes() + b'\n')
        with self.assertRaisesRegex(RuntimeError, 'hash mismatch'):
            rb.audit_saved_collection(f.output, f.models, 3, 16384)

    def test_audit_workflow_cannot_promote(self):
        with self.assertRaisesRegex(RuntimeError, 'cannot promote'):
            rb.run_autonomous_openrouter_workflow(None, '.', {}, [], 3, {}, {}, 'fixture', audit_only=True, promote_private=True)

    def test_workflow_audits_partial_result_without_clean_gate(self):
        f = self.fixture
        import pandas as pd
        frame = pd.DataFrame({'Master_Case_ID':['1']})
        frame.attrs.update(unresolved_pairs=[{'status':'rejected'}], failed_pairs=[])
        with patch.object(rb, 'run_benchmark', return_value=frame) as collect, \
                patch.object(rb, 'audit_benchmark_output', return_value={'fixture':True}) as audit, \
                patch.object(rb, 'assert_clean_benchmark_audit') as gate, \
                patch.object(rb, 'promote_final_results') as promote:
            result = rb.run_autonomous_openrouter_workflow(None, f.root,
                {'raw_results_csv':str(f.output),'master_images_folder':str(f.images),'raw_backup_dir':str(f.root)},
                f.models, 3, {}, {}, 'fixture', smoke_first=False)
        self.assertEqual(result['status'], 'completed_with_unresolved')
        self.assertTrue(collect.call_args.kwargs['allow_partial_result'])
        audit.assert_called_once()
        gate.assert_not_called()
        promote.assert_not_called()


if __name__ == '__main__':
    unittest.main()
