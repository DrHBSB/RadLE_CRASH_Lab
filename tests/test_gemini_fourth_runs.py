"""Fourth total Gemini runs must reuse the previous requests and Morning workflow."""
import base64
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import radle_benchmark as rb
import radle_collection_admission as admission
import radle_concurrent_collection as collection
import radle_job_queue as queue
import radle_private_finalization as finalization
from radle_direct_morning import DirectMorningClient, ROUTES

CONFIG = ROOT / 'configs/radle_collection_gemini_fourth_runs.json'
OLD_CONFIG = ROOT / 'configs/radle_collection_gemini_repeats.json'
RELEASE = 'codex/radle-morning-gemini-fourth-20261212'


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def notebook_smoke(output):
    """Execute actual collection cells against synthetic native replies and saved journals."""
    from PIL import Image
    import pandas as pd

    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    dataset = output / 'dataset'
    if os.name == 'nt' and not str(dataset).startswith('\\\\?\\'):
        dataset = Path('\\\\?\\' + str(dataset))
    if dataset.exists():
        raise RuntimeError('Use a fresh smoke output; preserve previous evidence')
    image_dir = dataset / 'RadLE v2 Master Data'
    image_dir.mkdir(parents=True)
    image_cases = {}
    for case, color in enumerate(('red', 'green', 'blue'), 1):
        path = image_dir / f'{case}.png'
        Image.new('RGB', (8, 8), color).save(path)
        image_cases[base64.b64encode(path.read_bytes()).decode()] = str(case)
    config = admission.load_config(CONFIG)
    config['expected_cases'] = config['retry_authorization']['max_pairs'] = 3
    config_path = dataset / 'smoke_config.json'
    config_path.write_text(json.dumps(config), encoding='utf-8')
    client = DirectMorningClient(None, 'synthetic-key')
    stop = threading.Event()
    mutex = threading.Lock()
    stats = dict(active=0, peak=0, phase='parent', partial_completed=0, cap_injected=False)
    requests = []

    def native_reply(payload=None, native='gemini-4-carbon'):
        if payload is None:
            return dict(name='models/' + native, thinking=True, outputTokenLimit=32768,
                        supportedGenerationMethods=['generateContent'])
        parts = payload['contents'][0]['parts']
        case = image_cases[next(part['inlineData']['data'] for part in parts if 'inlineData' in part)]
        generation = payload['generationConfig']
        assert set(generation) == {'maxOutputTokens', 'responseMimeType', 'thinkingConfig'}
        assert generation['maxOutputTokens'] == 32768
        assert generation['thinkingConfig']['includeThoughts'] is True
        assert any(part.get('text') == rb.PROMPT for part in parts)
        effort = generation['thinkingConfig']['thinkingLevel']
        with mutex:
            phase = stats['phase']
            stats['active'] += 1
            stats['peak'] = max(stats['peak'], stats['active'])
            requests.append(dict(phase=phase, native=native, case=case, effort=effort))
            capped = phase == 'notebook' and native == 'gemini-4-carbon' and case == '1' and not stats['cap_injected']
            if capped:
                stats['cap_injected'] = True
        time.sleep(.025)
        with mutex:
            stats['active'] -= 1
            if phase == 'partial':
                stats['partial_completed'] += 1
                if stats['partial_completed'] == 2:
                    stop.set()
        if capped:
            return dict(modelVersion=native, responseId='synthetic-cap', candidates=[dict(
                finishReason='MAX_TOKENS', content={'parts': []})],
                usageMetadata=dict(promptTokenCount=10, candidatesTokenCount=3, thoughtsTokenCount=32765))
        return dict(modelVersion=native, responseId=f'synthetic-{phase}-{native}-{case}', candidates=[dict(
            finishReason='STOP', content={'parts': [dict(thought=True, text='The synthetic shape is a circle.'),
                                                  dict(text='{"diagnosis":"circle","likert_score":4}') ]})],
            usageMetadata=dict(promptTokenCount=10, candidatesTokenCount=11, thoughtsTokenCount=17))

    # Seed a complete, journal-backed synthetic parent containing all prior seven arms.
    old = admission.load_config(OLD_CONFIG)
    parent_models = [dict(old['new_models'][0], name='gemini_4_argon')]
    parent_models[0].pop('repeats')
    parent_models += [arm['new_models'][0] for arm in admission.repeat_arm_configs(old)]
    parent = rb.build_run_paths(dataset, run_label=config['parent_run'])
    native_time = time.time
    ticks = [0]

    def advancing_time():
        ticks[0] += 1
        return native_time() + ticks[0] * 120

    fast_clock = SimpleNamespace(time=advancing_time, monotonic=time.monotonic)
    with patch.object(client, '_gemini', side_effect=native_reply), patch.object(queue, 'time', fast_clock):
        collection.collect(rb, client=client, image_folder=image_dir, output_csv=parent['raw_results_csv'],
                           models=parent_models, concurrency=2, max_attempts=2, max_output_tokens=32768)
        index = rb.build_image_index(image_dir)
        contract = dict(models=parent_models, prompt_sha256=hashlib.sha256(rb.PROMPT.encode()).hexdigest(),
                        output_cap=32768, case_ids=['1', '2', '3'],
                        images={case: rb.rebuild_base_row(case, index[case])['Image_SHA256'] for case in index})
        (Path(parent['run_root']) / 'collection_contract.json').write_text(json.dumps(contract), encoding='utf-8')
        parent_before = digest(parent['raw_results_csv'])
        arms = list(admission.repeat_arm_configs(config))
        first, cohort, additions, receipt = admission.prepare(rb, dataset, arms[0], preflight_transport=client)
        stats['phase'] = 'partial'
        collection.collect(rb, client=client, image_folder=image_dir, output_csv=first['raw_results_csv'],
                           models=additions, concurrency=2, max_attempts=2, max_output_tokens=32768,
                           stop=stop, allow_partial_result=True)
        partial = rb.audit_saved_collection(first['raw_results_csv'], additions, 3, 32768)
        assert len(partial['unresolved_pairs']) == 1
        journal = Path(str(first['raw_results_csv']) + '.concurrent/queue/events.jsonl')
        journal_before = journal.read_bytes()
        partial_calls = [dict(request) for request in requests if request['phase'] == 'partial']
        assert len(partial_calls) == 2
        notebook = json.loads((ROOT / 'notebooks/RadLE_v1_5_Morning.ipynb').read_text(encoding='utf-8'))
        namespace = dict(CONFIG_PATH=config_path, REPO_REF=RELEASE, collection_client=client,
                         _USE_OPENROUTER=False, _USE_COMPUTRIX=False, _FINALIZE_PRIVATE=False,
                         radle_benchmark=rb, radle_concurrent_collection=collection,
                         run_autonomous_openrouter_workflow=rb.run_autonomous_openrouter_workflow, ROUTES=ROUTES)
        setup = ''.join(notebook['cells'][2]['source'])
        setup = setup.replace('Path("/content/drive/MyDrive/CRASH Lab/RaDLE/CONFIDENTIAL/RadLE v2 Dataset")', repr(dataset))
        # repr(Path) produces WindowsPath; supply it rather than changing released code.
        namespace[type(dataset).__name__] = type(dataset)
        exec(compile(setup, 'Morning cell 3', 'exec'), namespace)
        code = ''.join(notebook['cells'][3]['source'])
        stats['phase'] = 'notebook'
        exec(compile(code, 'Morning cell 4', 'exec'), namespace)
        assert journal.read_bytes().startswith(journal_before)
        replayed_cases = [request['case'] for request in requests
                          if request['phase'] == 'notebook' and request['native'] == 'gemini-4-argon']
        assert len(replayed_cases) == 1 and replayed_cases[0] not in {r['case'] for r in partial_calls}
        carbon = [r for r in requests if r['phase'] == 'notebook' and r['native'] == 'gemini-4-carbon' and r['case'] == '1']
        assert carbon[0]['effort'] == 'HIGH' and any(r['effort'] == 'MEDIUM' for r in carbon)
        assert stats['peak'] == 2
        assert digest(parent['raw_results_csv']) == parent_before
        last = namespace['AUTO_WORKFLOW_RESULT']
        manifest = last['private_final_manifest']
        assert manifest['outcome_counts']['failed'] == 0
        before_replay = len(requests)
        final_path = rb.build_run_paths(dataset, run_label=arms[-1]['run_label'])['final_manifest_json']
        manifest_before = digest(final_path)
        exec(compile(code, 'Morning cell 4 replay', 'exec'), namespace)
        assert len(requests) == before_replay
        assert digest(final_path) == manifest_before
        assert len(list((dataset / 'Runs').glob('gemini_fourth_*/final/*manifest.json'))) == 1
        frame = pd.read_csv(last['final_source_csv'], dtype=str, keep_default_na=False)
        for arm in arms:
            assert frame['Diagnosis_' + arm['new_models'][0]['name']].eq('circle').all()
        receipt = dict(result='pass', actual_provider_calls=0, new_arms=3, production_case_model_pairs=600,
                       synthetic_cases_per_arm=3, concurrent_slots_observed=stats['peak'],
                       resumed_partial_arm=True, preserved_parent_sha256=parent_before,
                       preserved_journal_prefix=True, automatic_cap_retry_efforts=[r['effort'] for r in carbon],
                       fixture_clock_accelerated=True, private_promotions=1, full_replay_calls=0,
                       private_manifest_sha256=manifest_before)
        (output / 'smoke_receipt.json').write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
        return receipt


class FourthRunTests(unittest.TestCase):
    def test_exact_three_arms_and_faithful_payloads(self):
        old = admission.load_config(OLD_CONFIG)
        new = admission.load_config(CONFIG)
        snapshot = copy.deepcopy(new)
        arms = list(admission.repeat_arm_configs(new))
        self.assertEqual(new, snapshot)
        self.assertEqual(len(arms), 3)
        self.assertEqual([a['new_models'][0]['name'] for a in arms],
                         ['gemini_4_argon_direct_run_4', 'gemini_4_carbon_direct_run_4', 'gemini_4_neon_direct_run_4'])
        self.assertEqual([a['parent_run'] for a in arms], [new['parent_run']] + [a['run_label'] for a in arms[:-1]])
        client = DirectMorningClient(None, 'synthetic-key')
        for old_model, arm in zip(old['new_models'], arms):
            model = arm['new_models'][0]
            expected = {k: v for k, v in old_model.items() if k != 'repeats'}
            expected['name'] = model['name']
            self.assertEqual(model, expected)
            self.assertEqual(arm['concurrency'], 2)
            self.assertEqual(arm['output_cap'], 32768)
            self.assertEqual(arm['ordinary_attempts'], 2)
            self.assertTrue(arm['automatic_repair'])
            content = [{'type': 'text', 'text': rb.PROMPT},
                       {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,c3ludGhldGlj'}}]
            previous = dict(expected, name='previous')
            first = client.prepare_request(previous, rb.build_api_params(previous, content, 32768, .01))[1]
            current = client.prepare_request(model, rb.build_api_params(model, content, 32768, .01))[1]
            self.assertEqual(current, first)
        self.assertEqual(sum(a['expected_cases'] for a in arms), 600)

    def test_old_seven_arms_keep_their_original_names_and_order(self):
        old = admission.load_config(OLD_CONFIG)
        arms = list(admission.repeat_arm_configs(old))
        self.assertEqual([a['new_models'][0]['name'] for a in arms],
                         [f'gemini_4_argon_direct_repeat_{n}' for n in (1, 2, 3)] +
                         [f'gemini_4_carbon_direct_repeat_{n}' for n in (1, 2)] +
                         [f'gemini_4_neon_direct_repeat_{n}' for n in (1, 2)])
        self.assertEqual([a['parent_run'] for a in arms], [old['parent_run']] + [a['run_label'] for a in arms[:-1]])

    def test_actual_notebook_repairs_resumes_and_replays_without_calls(self):
        folder_root = str(ROOT / 'outputs')
        if os.name == 'nt':
            folder_root = '\\\\?\\' + folder_root
        with tempfile.TemporaryDirectory(dir=folder_root, prefix='fourth-test-') as folder, contextlib.redirect_stdout(io.StringIO()):
            receipt = notebook_smoke(Path(folder) / 'fourth')
        self.assertEqual(receipt['result'], 'pass')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--smoke-output':
        print(json.dumps(notebook_smoke(sys.argv[2]), indent=2))
    else:
        unittest.main()
