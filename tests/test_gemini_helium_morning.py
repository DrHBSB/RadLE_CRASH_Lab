"""Check the Helium collection contract through the real Morning adapter."""
import json
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'scripts')]
import radle_collection_admission as admission
import radle_collection_preflight as preflight
from radle_direct_morning import DirectMorningClient


class HeliumMorningTests(unittest.TestCase):
    def test_stale_lock_archive_requires_matching_backups(self):
        import radle_helium_recovery as recovery
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'gemini_helium_xhigh_direct_20261222'
            backup = root / recovery.BACKUP_NAME
            backup.mkdir(parents=True)
            expected = {}
            for relative in recovery.BACKUP_SHA256:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(relative, encoding='utf-8')
                (backup / path.name).write_bytes(path.read_bytes())
                expected[relative] = recovery.digest(path)
            folder = root / 'raw/results.csv.concurrent'
            locks = [folder / 'writer.lock', folder / 'queue/writer.lock']
            for lock in locks:
                lock.write_text('3435', encoding='utf-8')
            with patch.object(recovery, 'BACKUP_SHA256', expected):
                (backup / 'checkpoint.json').write_text('changed', encoding='utf-8')
                with self.assertRaisesRegex(RuntimeError, 'evidence or backup changed'):
                    recovery.archive_stale_helium_locks(root)
                self.assertTrue(all(lock.exists() for lock in locks))
                (backup / 'checkpoint.json').write_bytes((folder / 'checkpoint.json').read_bytes())
                recovery.archive_stale_helium_locks(root)
                self.assertTrue(all(not lock.exists() for lock in locks))
                self.assertTrue(all(lock.with_name(recovery.ARCHIVE_NAME).read_text() == '3435' for lock in locks))
                recovery.archive_stale_helium_locks(root)

    def test_single_arm_replays_success_ahead_of_checkpoint(self):
        import radle_benchmark as rb
        import radle_job_queue as queue
        from test_concurrent_collection import IntegrationTests
        fixture = IntegrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config = admission.load_config(ROOT / 'configs/radle_collection_gemini_helium.json')
        config['expected_cases'] = config['retry_authorization']['max_pairs'] = 1
        fixture.models = config['new_models']
        fixture.client = DirectMorningClient(None, 'fixture')
        answer = {'modelVersion': 'gemini-helium', 'responseId': 'saved',
                  'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
                      {'text': 'reasoning', 'thought': True},
                      {'text': '{"diagnosis":"circle","likert_score":4}'}]}}],
                  'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 11,
                                    'thoughtsTokenCount': 17}}

        def request(payload=None, native='gemini-helium'):
            if payload is None:
                return {'name': 'models/' + native, 'thinking': True, 'outputTokenLimit': 32768,
                        'supportedGenerationMethods': ['generateContent']}
            return answer

        options = dict(test_limit=1, concurrency=1, max_attempts=2, max_output_tokens=32768,
                       allow_partial_result=True, resume_blocked=True)
        with patch.object(fixture.client, '_gemini', side_effect=request) as calls:
            fixture.run_collection(**options)
            folder = Path(str(fixture.output) + '.concurrent')
            journal = folder / 'queue/events.jsonl'
            saved_journal = journal.read_bytes()
            saved_answer = fixture.output.read_bytes()
            checkpoint = folder / 'checkpoint.json'
            old = json.loads(checkpoint.read_bytes())
            key = queue.encode(['1', fixture.models[0]['name']])
            fixture.output.write_bytes((folder / 'baseline.csv').read_bytes())
            old['csv_sha256'] = hashlib.sha256(fixture.output.read_bytes()).hexdigest()
            old['states'][key] = {'status': 'pending', 'attempts': 0}
            checkpoint.write_text(json.dumps(old), encoding='utf-8')
            with self.assertRaises(rb.AuditJournalAheadOfCheckpoint):
                rb.audit_saved_collection(fixture.output, fixture.models, 1, 32768)
            self.assertFalse(admission.saved_collection_complete(rb, {'raw_results_csv': fixture.output},
                                                                 fixture.models, config))
            fixture.run_collection(**options)
            self.assertEqual(sum(bool(c.args and c.args[0]) for c in calls.call_args_list), 1)
            self.assertTrue(journal.read_bytes().startswith(saved_journal))
            self.assertEqual(fixture.output.read_bytes(), saved_answer)

    def test_config_and_direct_payload(self):
        config = admission.load_config(ROOT / 'configs/radle_collection_gemini_helium.json')
        self.assertEqual((config['transport'], config['expected_cases'], config['concurrency'],
                          config['output_cap']), ('gemini_direct', 200, 2, 32768))
        self.assertEqual(config['retry_authorization']['max_pairs'], 200)
        model, = config['new_models']
        self.assertEqual(model['id'], 'google/gemini-helium')
        client = DirectMorningClient(None, 'fixture')

        def respond(payload, *, native):
            self.assertEqual(native, 'gemini-helium')
            self.assertEqual(payload['generationConfig'], {
                'maxOutputTokens': 32768, 'responseMimeType': 'application/json',
                'thinkingConfig': {'thinkingLevel': 'XHIGH', 'includeThoughts': True}})
            self.assertEqual(payload['contents'][0]['parts'][1]['inlineData']['mimeType'], 'image/png')
            return {'responseId': 'test', 'modelVersion': native,
                    'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
                        {'thought': True, 'text': 'Synthetic shape reasoning'},
                        {'text': json.dumps({'diagnosis': 'circle', 'likert_score': 4})}]}}],
                    'usageMetadata': {'promptTokenCount': 31, 'candidatesTokenCount': 11,
                                      'thoughtsTokenCount': 17}}

        with patch.object(client, '_gemini', side_effect=respond) as call:
            receipt, = preflight.direct_smoke([model], client, config['output_cap'])
        self.assertEqual(call.call_count, 1)
        self.assertTrue(receipt['pass'])
        self.assertEqual(receipt['requested_effort'], 'xhigh')
        self.assertEqual(receipt['reasoning_tokens'], 17)
        self.assertEqual(receipt['completion_tokens'], 28)
        self.assertFalse(client.spending_preflight.__self__._anthropic)


if __name__ == '__main__':
    unittest.main()
