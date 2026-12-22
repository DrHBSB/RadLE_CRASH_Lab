"""Generic Morning admission must not depend on a model count or model name."""
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import radle_collection_admission as admission


class SharedAdmissionTests(unittest.TestCase):
    def test_repeat_resumes_when_a_dispatched_cap_repair_is_ahead_of_checkpoint(self):
        import radle_benchmark as rb
        from radle_attempt_artifacts import new_identity, persist
        from radle_direct_morning import DirectMorningClient
        import radle_job_queue as queue
        from radle_reasoning_ceiling import CeilingPolicy
        from radle_attempt_ledger import read_ledger
        from radle_retry_policy import CAP_FOLLOWUP_ID, TIMEOUT_REPLACEMENT_ID, event_for
        from test_concurrent_collection import IntegrationTests

        fixture = IntegrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        path = Path(__file__).resolve().parents[1] / 'configs/radle_collection_gemini_repeats.json'
        config = next(arm for arm in admission.repeat_arm_configs(admission.load_config(path))
                      if arm['new_models'][0]['id'] == 'google/gemini-4-carbon')
        config['expected_cases'] = 2
        config['retry_authorization']['max_pairs'] = 2
        fixture.models = config['new_models']
        fixture.client = DirectMorningClient(None, 'fixture-key')
        ordinary = dict(test_limit=2, concurrency=1, max_attempts=2, max_output_tokens=32768,
                        allow_partial_result=True, resume_blocked=True)
        cap = {'modelVersion': 'gemini-4-carbon', 'responseId': 'capped',
               'candidates': [{'finishReason': 'MAX_TOKENS', 'content': {'parts': []}}],
               'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 3,
                                 'thoughtsTokenCount': 32765}}
        answer = {'modelVersion': 'gemini-4-carbon', 'responseId': 'saved',
                  'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
                      {'text': 'reasoning', 'thought': True},
                      {'text': '{"diagnosis":"circle","likert_score":4}'}]}}],
                  'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 9, 'thoughtsTokenCount': 11}}
        outcomes = iter([TimeoutError(), answer, cap])

        def request(payload=None, native='gemini-4-carbon'):
            if payload is None:
                return {'name': 'models/' + native, 'thinking': True, 'outputTokenLimit': 32768,
                        'supportedGenerationMethods': ['generateContent']}
            result = next(outcomes)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(fixture.client, '_gemini', side_effect=request) as provider:
            fixture.run_collection(**ordinary)
            timeout = dict(config['retry_authorization'], id=TIMEOUT_REPLACEMENT_ID, attempts_per_pair=1,
                           include_uncertain=True, include_exhausted=False)
            fixture.run_collection(**ordinary, retry_authorization=timeout)
            journal = Path(str(fixture.output) + '.concurrent/queue/events.jsonl')
            manifest = json.loads(journal.read_bytes().splitlines()[0])
            states = queue.replay(journal, manifest)
            key = queue.encode(['1', fixture.models[0]['name']])
            self.assertEqual((states[key]['status'], states[key]['attempts']), ('failed', 2))
            paths = {'raw_results_csv': fixture.output}
            self.assertFalse(admission.saved_collection_complete(rb, paths, fixture.models, config))
            cap_policy = dict(config['retry_authorization'], id=CAP_FOLLOWUP_ID,
                              attempts_per_pair=1, include_exhausted=False)
            model = fixture.models[0]
            catalog = {model['id']: {'supported_efforts': model['supported_reasoning_efforts']}}
            ceiling = CeilingPolicy(read_ledger(journal, manifest), catalog=catalog, first_hit_threshold=1)
            _, decision = ceiling.choose(model, '1', 3, 32768)
            self.assertEqual(decision['selected_effort'], 'medium')
            queue.append(journal, event_for(key, states[key], cap_policy))
            queue.append(journal, {'type': 'start', 'key': key, 'attempt': 3})
            identity = new_identity('1', model['name'], 3, {'synthetic_request': 3})
            artifacts = journal.parent.parent / 'attempt_artifacts'
            prepared = persist(artifacts, identity, 'prepared', {'reasoning_retry': decision})
            persist(artifacts, identity, 'dispatch_entered', {'prepared': prepared})
            saved_before = fixture.output.read_bytes()
            journal_before = journal.read_bytes()
            with self.assertRaisesRegex(RuntimeError, 'Audit journal/checkpoint disagreement'):
                rb.audit_saved_collection(fixture.output, fixture.models, 2, 32768)
            self.assertFalse(admission.saved_collection_complete(rb, paths, fixture.models, config))
            self.assertEqual(fixture.output.read_bytes(), saved_before)
            self.assertEqual(journal.read_bytes(), journal_before)
            single_arm = dict(config)
            single_arm.pop('repeat_arm', None)
            self.assertFalse(admission.saved_collection_complete(rb, paths, fixture.models, single_arm))
            self.assertEqual(fixture.output.read_bytes(), saved_before)
            self.assertEqual(journal.read_bytes(), journal_before)
            checkpoint = journal.parent.parent / 'checkpoint.json'
            checkpoint_before = checkpoint.read_bytes()
            future = json.loads(checkpoint_before)
            future['states'][key]['attempts'] = 4
            checkpoint.write_text(json.dumps(future), encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'Audit journal/checkpoint disagreement'):
                admission.saved_collection_complete(rb, paths, fixture.models, config)
            with self.assertRaisesRegex(RuntimeError, 'Audit journal/checkpoint disagreement'):
                admission.saved_collection_complete(rb, paths, fixture.models, single_arm)
            checkpoint.write_bytes(checkpoint_before)

            before_calls = sum(bool(c.args and c.args[0]) for c in provider.call_args_list)
            fixture.run_collection(**ordinary)
            fixture.run_collection(**ordinary, retry_authorization=config['retry_authorization'])
            self.assertEqual(sum(bool(c.args and c.args[0]) for c in provider.call_args_list), before_calls)
            self.assertEqual(before_calls, 3)
            self.assertTrue(journal.read_bytes().startswith(journal_before))
            states = queue.replay(journal, manifest)
            self.assertEqual((states[key]['status'], states[key]['attempts']), ('failed', 3))
            self.assertTrue(states[key]['value']['remote_outcome_unknown'])
            self.assertTrue(admission.saved_collection_complete(rb, paths, fixture.models, config))
            # The next pass initializes reasoning from actual archived artifacts. The
            # recovered result cites attempt 2; attempt 3 has its own prepared setting.
            fixture.run_collection(**ordinary, retry_authorization=timeout)
            ceiling = CeilingPolicy(read_ledger(journal, manifest), catalog=catalog, first_hit_threshold=1)
            self.assertEqual(ceiling.decisions[('1', model['name'])], (3, decision))
            self.assertEqual(sum(bool(c.args and c.args[0]) for c in provider.call_args_list), before_calls)

    def test_direct_smoke_captures_both_xhigh_models(self):
        from radle_direct_morning import DirectMorningClient
        import radle_collection_preflight as preflight

        models = [dict(name=f'gemini_4_{name}_xhigh_direct', id=f'google/gemini-4-{name}',
                       supported_reasoning_efforts=['xhigh', 'high', 'medium', 'low'],
                       expected_provider='Google AI Studio',
                       expected_returned_model_ids=[f'gemini-4-{name}', f'models/gemini-4-{name}'],
                       require_readable_reasoning=True, omit_sampling=True,
                       extra={'reasoning': {'effort': 'xhigh', 'exclude': False}})
                  for name in ('hydrogen', 'neon')]

        def respond(payload, *, native):
            generation = payload['generationConfig']
            self.assertEqual(generation, {'maxOutputTokens': 32768, 'responseMimeType': 'application/json',
                                         'thinkingConfig': {'thinkingLevel': 'XHIGH', 'includeThoughts': True}})
            self.assertEqual(payload['contents'][0]['parts'][1]['inlineData']['mimeType'], 'image/png')
            return {
                'responseId': 'fixture-' + native,
                'modelVersion': native,
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
                    {'thought': True, 'text': 'The boundary is round.'},
                    {'text': '{"diagnosis":"circle","likert_score":4}'},
                ]}}],
                'usageMetadata': {'promptTokenCount': 31, 'candidatesTokenCount': 11, 'thoughtsTokenCount': 17},
            }

        client = DirectMorningClient(None, 'fixture-key')
        with patch.object(client, '_gemini', side_effect=respond) as generate:
            receipts = preflight.direct_smoke(models, client, 32768)
        self.assertEqual(sorted(call.kwargs['native'] for call in generate.call_args_list),
                         ['gemini-4-hydrogen', 'gemini-4-neon'])
        self.assertEqual([receipt['reasoning_tokens'] for receipt in receipts], [17, 17])
        self.assertEqual([receipt['completion_tokens'] for receipt in receipts], [28, 28])
        self.assertTrue(all(receipt['pass'] and receipt['requested_effort'] == 'xhigh' for receipt in receipts))

        def respond_with_hydrogen_cap(payload, *, native):
            response = respond(payload, native=native)
            if native == 'gemini-4-hydrogen':
                response['candidates'] = [{'finishReason': 'MAX_TOKENS'}]
                response['usageMetadata'] = {'promptTokenCount': 31, 'thoughtsTokenCount': 32768}
            return response

        with patch.object(client, '_gemini', side_effect=respond_with_hydrogen_cap):
            hydrogen, neon = preflight.direct_smoke(models, client, 32768)
        self.assertFalse(hydrogen['pass'])
        self.assertEqual(hydrogen['finish_reason'], 'MAX_TOKENS')
        self.assertEqual(hydrogen['native_usage']['thoughtsTokenCount'], 32768)
        self.assertTrue(hydrogen['response_sha256'])
        self.assertTrue(neon['pass'])

    def test_preflight_can_smoke_one_selected_addition(self):
        import radle_collection_preflight as preflight
        models = [{'name': 'one', 'id': 'vendor/one'}, {'name': 'two', 'id': 'vendor/two'}]
        self.assertEqual(preflight.select_models(models, ['vendor/two']), [models[1]])
        with self.assertRaises(ValueError):
            preflight.select_models(models, ['vendor/missing'])

    def test_synthetic_smoke_rejects_missing_reasoning(self):
        import radle_collection_preflight as preflight
        fields = {'Diagnosis_model': 'circle', 'Likert_model': 4, 'Reasoning_Raw_model': ''}
        with self.assertRaisesRegex(ValueError, 'reasoning'):
            preflight.validate_smoke_fields(fields, {'name': 'model', 'require_readable_reasoning': True})
        fields['Reasoning_Raw_model'] = 'A circular shape is visible.'
        self.assertEqual(preflight.validate_smoke_fields(fields, {'name': 'model', 'require_readable_reasoning': True}), 28)

    def test_morning_launches_gemini_repeats_and_supports_openrouter_config(self):
        import radle_benchmark as rb

        root = Path(__file__).resolve().parents[1]
        notebook = json.loads((root / 'notebooks/RadLE_v1_5_Morning.ipynb').read_text(encoding='utf-8'))
        cells = notebook['cells']
        self.assertEqual(len(cells), 4)
        code = '\n'.join(''.join(cell['source']) for cell in cells)
        for cell in cells:
            self.assertEqual(cell['cell_type'], 'code')
            self.assertFalse(cell.get('outputs'))
            compile(''.join(cell['source']), 'Morning', 'exec')
        self.assertIn('radle_collection_admission.load_config', code)
        self.assertIn('userdata.get(_client_config.get("openrouter_secret_name", "OPENROUTER_API_KEY"))', code)
        self.assertIn('check_openrouter_funds(collection_client)', code)
        self.assertIn('key=collection_client.api_key', code)
        self.assertIn('allow_missing_reasoning=CONFIG.get("allow_missing_reasoning", False)', code)
        self.assertIn('smoke_first=False', code)
        self.assertIn('reuse_smoke_results=False', code)
        self.assertNotIn('radle_openrouter_15', code)
        self.assertNotIn('GeminiOnlyClient', code)
        setup = ''.join(cells[0]['source'])
        lingsante_path = root / 'configs/radle_collection_lingsante_computrix.json'
        lingsante = admission.load_config(lingsante_path)
        self.assertEqual(lingsante['contract_release'], 'codex/radle-morning-lingsante-computrix-repair-20261124')
        repeats_path = root / 'configs/radle_collection_gemini_repeats.json'
        repeats = admission.load_config(repeats_path)
        self.assertRegex(setup, r'REPO_REF = "[0-9a-f]{40}"')
        self.assertEqual(repeats['contract_release'], 'codex/radle-morning-gemini-repeats-20261206')
        self.assertIn('CONFIG_FILENAME = "radle_collection_gemini_helium.json"', setup)
        claude = admission.load_config(root / 'configs/radle_collection_claude56.json')
        self.assertEqual(claude['contract_release'], 'codex/radle-morning-claude56-direct-20261222')
        self.assertEqual(claude['transport'], 'anthropic_direct')
        self.assertEqual((claude['expected_cases'], claude['output_cap'], claude['concurrency'],
                          claude['ordinary_attempts']), (200, 32768, 1, 2))
        self.assertEqual(claude['retry_authorization']['max_pairs'], 400)
        self.assertEqual([m['expected_returned_model_ids'] for m in claude['new_models']],
                         [['claude-opus-5-6'], ['claude-sonnet-5-6']])
        self.assertTrue(all(m['extra']['reasoning'] == {'effort': 'max', 'exclude': False}
                            for m in claude['new_models']))
        self.assertIn('CONFIG.get("transport") in {"gemini_direct", "anthropic_direct"}', code)
        self.assertIn('anthropic==0.84.0', setup)
        arms = list(admission.repeat_arm_configs(repeats))
        models_by_arm = [arm['new_models'][0] for arm in arms]
        self.assertEqual([model['id'] for model in models_by_arm],
                         ['google/gemini-4-argon'] * 3 + ['google/gemini-4-carbon'] * 2
                         + ['google/gemini-4-neon'] * 2)
        self.assertEqual([model['extra']['reasoning']['effort'] for model in models_by_arm],
                         ['high'] * 5 + ['xhigh'] * 2)
        self.assertEqual([arm['parent_run'] for arm in arms],
                         [repeats['parent_run']] + [arm['run_label'] for arm in arms[:-1]])
        self.assertEqual(len({arm['retry_authorization']['id'] for arm in arms}), 7)
        self.assertEqual(sum(arm['expected_cases'] for arm in arms), 1400)
        self.assertTrue(all(arm['concurrency'] == 2 for arm in arms))
        self.assertEqual(arms[0]['required_parent_backup'], 'results_BACKUP_0056.csv')
        self.assertTrue(all('required_parent_backup' not in arm for arm in arms[1:]))
        self.assertIn('promote_repeat=IS_REPEAT_COLLECTION and number == len(ARM_CONFIGS)', code)
        self.assertNotIn('gpt62_private_final', setup)
        self.assertNotIn('GITHUB_TOKEN', setup)
        config = admission.load_config(root / 'configs/radle_collection.json')
        self.assertEqual(config['contract_release'], 'codex/radle-morning-gpt63-astra-20261212')
        self.assertFalse(config['finalize_private'])
        self.assertIn('rate_limit_repair_passes(RETRY_AUTHORIZATION, CONFIG.get("openrouter_rate_limit_repair_attempts", 1))', code)
        self.assertIn('for repair_id in (CONTENT_FILTER_FOLLOWUP_ID, CONTENT_FILTER_SECOND_ID)', code)
        self.assertEqual(config['parent_run'], 'gpt62_sol_pro_astra_max_openrouter_20261122')
        self.assertNotIn('required_parent_backup', config)
        self.assertTrue(config['automatic_repair'])
        self.assertEqual(config['openrouter_rate_limit_repair_attempts'], 2)
        self.assertTrue(config['allow_missing_reasoning'])
        self.assertEqual(config['transport'], 'openrouter')
        parent = [{'name': 'gemini_4_neon_xhigh_direct', 'id': 'google/gemini-4-neon'}]
        models = admission.added_models(admission.with_parent_models(config, parent), parent)
        self.assertEqual({m['id'] for m in models}, {'openai/gpt-6.3-astra'})
        self.assertEqual(config['expected_cases'] * len(models), 200)
        for model in models:
            params = rb.build_api_params(model, [{'type': 'text', 'text': 'fixture'}], config['output_cap'], .01)
            self.assertEqual(params['max_output_tokens'], 32768)
            self.assertNotIn('temperature', params)
            self.assertEqual(params['reasoning'], {'effort': 'max', 'summary': 'auto'})
            self.assertTrue(params['stream'])
            self.assertFalse(params['store'])
            self.assertEqual(params['extra_body']['provider'], {
                'only': ['openai'], 'allow_fallbacks': False, 'require_parameters': True,
                'data_collection': 'deny', 'zdr': True})
            self.assertTrue(model['require_readable_reasoning'])

    def test_parent_roster_is_inherited_from_its_contract(self):
        parent = [{'name': 'existing', 'id': 'vendor/old'}]
        config = {'new_models': [{'name': 'next', 'id': 'vendor/next'}],
                  'expected_cases': 200, 'retry_authorization': {'max_pairs': 200}}
        resolved = admission.with_parent_models(config, parent)
        self.assertEqual([m['name'] for m in resolved['models']], ['existing', 'next'])
        resolved['models'][0]['id'] = 'changed'
        self.assertEqual(parent[0]['id'], 'vendor/old')
        self.assertNotIn('models', config)

    def test_duplicate_addition_is_rejected(self):
        config = {'new_models': [{'name': 'existing', 'id': 'vendor/new'}]}
        with self.assertRaises(ValueError):
            admission.with_parent_models(config, [{'name': 'existing', 'id': 'vendor/old'}])

    def test_non_zdr_route_is_rejected_when_zdr_becomes_available(self):
        model = {'name': 'next', 'id': 'vendor/next', 'output_token_parameter': 'max_tokens',
                 'expected_provider': 'Vendor',
                 'extra': {'reasoning': {'effort': 'max', 'exclude': False}},
                 'provider_routing': {'only': ['vendor'], 'allow_fallbacks': False,
                                      'require_parameters': True, 'data_collection': 'deny'}}
        config = {'output_cap': 100, 'capabilities': {'vendor/next': {
            'canonical_id': 'vendor/next-v1', 'reasoning_efforts': ['max', 'high']}}}
        endpoint = {'tag': 'vendor', 'name': 'Vendor', 'provider_name': 'Vendor', 'status': 0,
                    'max_completion_tokens': 100,
                    'supported_parameters': ['reasoning', 'reasoning_effort', 'response_format', 'max_tokens']}
        data = {'/key': {}, '/models': {'data': [{'id': 'vendor/next', 'canonical_slug': 'vendor/next-v1',
                'architecture': {'input_modalities': ['text', 'image']},
                'reasoning': {'supported_efforts': ['max', 'high']}}]},
                '/models/vendor/next/endpoints': {'data': {'endpoints': [endpoint]}},
                '/endpoints/zdr': {'data': [{'model_id': 'vendor/next', 'tag': 'other', 'name': 'Other'}]}}
        def request(url, key=None):
            return 200, data[url.removeprefix('https://openrouter.ai/api/v1')]
        with self.assertRaisesRegex(RuntimeError, 'ZDR'):
            admission.preflight(config, [model], 'fixture', request)

    def test_new_model_is_derived_without_mutating_parent(self):
        parent = [{'name': 'existing', 'id': 'vendor/old', 'extra': {'reasoning': {'effort': 'high'}}}]
        new = {'name': 'next', 'id': 'vendor/next', 'extra': {'reasoning': {'effort': 'max'}}}
        original = copy.deepcopy(parent)
        config = {'models': copy.deepcopy(parent) + [new], 'expected_cases': 200,
                  'retry_authorization': {'max_pairs': 200}}
        selected = admission.added_models(config, parent)
        self.assertEqual(selected, [new])
        selected[0]['extra']['reasoning']['effort'] = 'low'
        self.assertEqual(parent, original)
        self.assertEqual(new['extra']['reasoning']['effort'], 'max')

    def test_changed_inherited_model_is_rejected(self):
        parent = [{'name': 'existing', 'id': 'vendor/old'}]
        config = {'models': [{'name': 'existing', 'id': 'vendor/changed'},
                             {'name': 'next', 'id': 'vendor/next'}],
                  'expected_cases': 200, 'retry_authorization': {'max_pairs': 200}}
        with self.assertRaises(RuntimeError):
            admission.added_models(config, parent)


if __name__ == '__main__':
    unittest.main()
