"""Check the Helium collection contract through the real Morning adapter."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'scripts')]
import radle_collection_admission as admission
import radle_collection_preflight as preflight
from radle_direct_morning import DirectMorningClient


class HeliumMorningTests(unittest.TestCase):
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

