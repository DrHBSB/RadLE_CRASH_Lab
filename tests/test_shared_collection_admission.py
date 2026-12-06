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
        self.assertIn('userdata.get("OPENROUTER_API_KEY")', code)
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
        self.assertIn(f'REPO_REF = "{repeats["contract_release"]}"', setup)
        self.assertIn(f'CONFIG_FILENAME = "{repeats_path.name}"', setup)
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
        self.assertEqual(config['contract_release'], 'codex/radle-morning-gpt62-max-20261122')
        self.assertTrue(config['finalize_private'])
        self.assertIn('rate_limit_repair_passes(RETRY_AUTHORIZATION, CONFIG.get("openrouter_rate_limit_repair_attempts", 1))', code)
        self.assertIn('for repair_id in (CONTENT_FILTER_FOLLOWUP_ID, CONTENT_FILTER_SECOND_ID)', code)
        self.assertEqual(config['parent_run'], 'gemini_hydrogen_neon_xhigh_direct_20261120')
        self.assertEqual(config['required_parent_backup'], 'results_BACKUP_0056.csv')
        self.assertTrue(config['automatic_repair'])
        self.assertEqual(config['openrouter_rate_limit_repair_attempts'], 2)
        self.assertTrue(config['allow_missing_reasoning'])
        self.assertEqual(config['transport'], 'openrouter')
        parent = [{'name': 'gemini_4_neon_xhigh_direct', 'id': 'google/gemini-4-neon'}]
        models = admission.added_models(admission.with_parent_models(config, parent), parent)
        self.assertEqual({m['id'] for m in models}, {'openai/gpt-6.2-sol-pro', 'openai/gpt-6.2-astra'})
        self.assertEqual(config['expected_cases'] * len(models), 400)
        for model in models:
            params = rb.build_api_params(model, [{'type': 'text', 'text': 'fixture'}], config['output_cap'], .01)
            self.assertEqual(params['max_completion_tokens'], 32768)
            self.assertNotIn('temperature', params)
            self.assertEqual(params['extra_body']['reasoning'], {'effort': 'max', 'exclude': False})
            self.assertEqual(params['extra_body']['provider'], {
                'only': ['azure'], 'allow_fallbacks': False, 'require_parameters': True,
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
