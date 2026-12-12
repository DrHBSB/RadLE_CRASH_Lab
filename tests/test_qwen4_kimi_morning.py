"""Three-arm Morning admission: actual cells, synthetic parent and no live calls."""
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
from unittest.mock import Mock, patch

import httpx
from openai import OpenAI
from openai.types.chat import ChatCompletion
from PIL import Image
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import radle_benchmark as rb
import radle_collection_admission as admission
import radle_concurrent_collection as collection
import radle_job_queue as queue
from radle_reasoning_ceiling import CeilingPolicy
from radle_retry_policy import RATE_LIMIT_FOLLOWUP_ID, CONTENT_FILTER_FOLLOWUP_ID, CONTENT_FILTER_SECOND_ID

RELEASE = 'codex/radle-morning-qwen4-kimi-2slots-20261212'
CONFIG = 'radle_collection_qwen4_kimi.json'


def notebook_smoke(output):
    output = Path(output).resolve()
    output.mkdir(parents=True)
    dataset = output / 'dataset'
    if os.name == 'nt' and not str(dataset).startswith('\\\\?\\'):
        dataset = Path('\\\\?\\' + str(dataset))
    images = dataset / 'RadLE v2 Master Data'
    images.mkdir(parents=True)
    cases = {}
    for case, color in enumerate(('red', 'green', 'blue'), 1):
        path = images / f'{case}.png'
        Image.new('RGB', (8, 8), color).save(path)
        cases[base64.b64encode(path.read_bytes()).decode()] = str(case)
    config = admission.load_config(ROOT / 'configs' / CONFIG)
    config['expected_cases'] = 3
    config['retry_authorization']['max_pairs'] = 9
    config['concurrency'] = 1  # Reproduce the already admitted one-slot run.
    config_path = dataset / 'fixture_config.json'
    config_path.write_text(json.dumps(config))
    models = config['new_models']
    parent_models = [dict(name='saved_parent', id='vendor/parent', require_readable_reasoning=True)]
    parent = rb.build_run_paths(dataset, run_label=config['parent_run'])
    parent_client = Mock()
    parent_client.with_options.return_value = parent_client
    parent_client.chat.completions.create.side_effect = lambda **_: ChatCompletion.model_validate({
        'id':'synthetic-parent','object':'chat.completion','created':1,'model':'vendor/parent','provider':'Fixture',
        'choices':[{'index':0,'finish_reason':'stop','message':{'role':'assistant','content':'{"diagnosis":"circle","likert_score":4}','reasoning':'Saved parent reasoning.'}}],
        'usage':{'prompt_tokens':10,'completion_tokens':20,'total_tokens':30}})
    collection.collect(rb, client=parent_client, image_folder=images, output_csv=parent['raw_results_csv'],
                       models=parent_models, concurrency=1, max_attempts=2, max_output_tokens=32768)
    index = rb.build_image_index(images)
    Path(parent['run_root'], 'collection_contract.json').write_text(json.dumps(dict(models=parent_models,
        prompt_sha256=hashlib.sha256(rb.PROMPT.encode()).hexdigest(),output_cap=32768,case_ids=['1','2','3'],
        images={case:rb.rebuild_base_row(case,index[case])['Image_SHA256'] for case in index})))
    parent_bytes = Path(parent['raw_results_csv']).read_bytes()
    stop = threading.Event()
    calls, attempts, ticks = [], {}, [0]
    stage = ['partial']
    funds = {'status':'available','key_limit_remaining':100,'account_remaining':100}
    summary = 'The synthetic image has the circular boundary expected for this test.'
    rate_pair, filter_pair = ('2', models[0]['id']), ('2', models[2]['id'])
    parallel = dict(active=0, maximum=0, resumed_starts=0)
    parallel_lock = threading.Lock()
    first_two = threading.Barrier(2)
    def respond(request):
        assert request.url.path == '/api/v1/chat/completions'
        payload = json.loads(request.content)
        model = next(m for m in models if m['id'] == payload['model'])
        parts = payload['messages'][0]['content']
        image = next(p for p in parts if p['type'] == 'image_url')
        case = cases[image['image_url']['url'].split(',', 1)[1]]
        assert payload['reasoning'] == model['extra']['reasoning']
        assert payload['provider'] == model['provider_routing']
        assert payload['max_tokens'] == 32768 and payload['response_format'] == {'type':'json_object'}
        assert not {'temperature','top_p','seed'} & set(payload)
        assert parts[0]['text'] == rb.PROMPT
        pair = case, model['id']
        attempts[pair] = attempts.get(pair, 0) + 1
        calls.append(dict(case=case, model=model['name'], attempt=attempts[pair], stage=stage[0]))
        if pair == rate_pair and attempts[pair] <= 2:
            return httpx.Response(429, json={'error':{'message':'Synthetic rate limit','code':429}}, headers={'retry-after':'0'})
        filtered = pair == filter_pair and attempts[pair] <= 3
        body = dict(id=f'synthetic-{case}-{model["name"]}-{attempts[pair]}',object='chat.completion',created=1,
            model=model['id'],provider=model['expected_provider'],
            choices=[dict(index=0,finish_reason='content_filter' if filtered else 'stop',message=dict(role='assistant',
                content='' if filtered else '{"diagnosis":"circle","likert_score":4}',reasoning='' if filtered else summary))],
            usage=dict(prompt_tokens=10,completion_tokens=30,total_tokens=40,completion_tokens_details=dict(reasoning_tokens=15)))
        if stage[0] == 'partial':
            stop.set()
        return httpx.Response(200, json=body)
    def transport(request):
        with parallel_lock:
            parallel['active'] += 1
            parallel['maximum'] = max(parallel['maximum'], parallel['active'])
            if stage[0] == 'notebook':
                parallel['resumed_starts'] += 1
                meet = parallel['resumed_starts'] <= 2
            else:
                meet = False
        try:
            if meet:
                first_two.wait(timeout=15)
            return respond(request)
        finally:
            with parallel_lock:
                parallel['active'] -= 1
    actual_time = time.time
    def clock():
        ticks[0] += 1
        return actual_time() + ticks[0] * 300
    with httpx.Client(transport=httpx.MockTransport(transport)) as http_client:
        client = OpenAI(api_key='synthetic-key',base_url='https://openrouter.ai/api/v1',max_retries=0,http_client=http_client)
        with patch.object(admission,'preflight',return_value=[{'synthetic':True}]), \
             patch.object(collection,'check_openrouter_funds',return_value=funds), \
             patch.object(queue,'time',SimpleNamespace(time=clock,monotonic=time.monotonic)):
            paths, cohort, additions, receipt = admission.prepare(rb,dataset,config,key='synthetic-key')
            collection.collect(rb,client=client,image_folder=images,output_csv=paths['raw_results_csv'],models=additions,
                concurrency=1,max_attempts=2,max_output_tokens=32768,stop=stop,allow_partial_result=True)
            assert len(calls) == 1
            journal=Path(str(paths['raw_results_csv'])+'.concurrent/queue/events.jsonl')
            prefix=journal.read_bytes()
            frozen_contract=Path(paths['run_root'],'collection_contract.json').read_bytes()
            config['concurrency']=2
            config_path.write_text(json.dumps(config))
            stage[0]='notebook'
            notebook=json.loads((ROOT/'notebooks/RadLE_v1_5_Morning.ipynb').read_bytes())
            namespace=dict(CONFIG_PATH=config_path,REPO_REF=RELEASE,collection_client=client,_USE_OPENROUTER=True,
                _USE_COMPUTRIX=False,_FINALIZE_PRIVATE=False,radle_benchmark=rb,radle_concurrent_collection=collection,
                run_autonomous_openrouter_workflow=rb.run_autonomous_openrouter_workflow)
            setup=''.join(notebook['cells'][2]['source']).replace('Path("/content/drive/MyDrive/CRASH Lab/RaDLE/CONFIDENTIAL/RadLE v2 Dataset")',repr(dataset))
            namespace[type(dataset).__name__]=type(dataset)
            exec(compile(setup,'Morning cell 3','exec'),namespace)
            admission.preflight=Mock(return_value=[{'synthetic':True}])
            run=''.join(notebook['cells'][3]['source'])
            exec(compile(run,'Morning cell 4','exec'),namespace)
            assert attempts[rate_pair] == 3 and attempts[filter_pair] == 4, attempts
            assert len(calls) == 14 and len(attempts) == 9
            assert journal.read_bytes().startswith(prefix)
            assert Path(paths['run_root'],'collection_contract.json').read_bytes()==frozen_contract
            assert parallel['maximum']==2,parallel
            saved=queue.replay(journal,json.loads(journal.read_bytes().splitlines()[0]))
            assert all(s['status']=='success' for s in saved.values())
            rate_state=saved[queue.encode(['2',models[0]['name']])]
            filter_state=saved[queue.encode(['2',models[2]['name']])]
            assert rate_state['retry_authorizations'] == [RATE_LIMIT_FOLLOWUP_ID]
            assert filter_state['retry_authorizations'] == [CONTENT_FILTER_FOLLOWUP_ID,CONTENT_FILTER_SECOND_ID]
            before=len(calls)
            exec(compile(run,'Morning completed replay','exec'),namespace)
            assert len(calls)==before
            assert Path(parent['raw_results_csv']).read_bytes()==parent_bytes
            frame=pd.read_csv(paths['raw_results_csv'],dtype=str,keep_default_na=False)
            for model in models:
                assert set(frame['Diagnosis_'+model['name']])=={'circle'}
                assert set(frame['Reasoning_Raw_'+model['name']])=={summary}
            rb.assert_openrouter_run_gate(frame,models,3,
                {m['name']:set(m['expected_returned_model_ids']) for m in models},
                {m['name']:m['expected_provider'] for m in models},expected_reasoning_rows='all')
            assert 'Diagnosis_saved_parent' in frame and set(frame['Diagnosis_saved_parent'])=={'circle'}
            assert not Path(paths['final_manifest_json']).exists()
    result=dict(result='pass',provider_calls=0,synthetic_inference_calls=len(calls),new_pairs=9,
        ordinary_attempts=2,http429_followup_grants=1,content_filter_followup_grants=2,
        partial_resume=True,parent_unchanged=True,journal_prefix_preserved=True,
        readable_reasoning_csv_parity=True,combined_audit=True,all_three_run_gates=True,
        completed_replay_calls=0,private_promotions=0,calls=calls)
    result.update(resumed_from_slots=1,resumed_to_slots=2,max_parallel_requests=parallel['maximum'],
                  frozen_collection_contract_unchanged=True)
    (output/'smoke_receipt.json').write_text(json.dumps(result,indent=2)+'\n')
    return result


class MorningTests(unittest.TestCase):
    def test_actual_client_cell_uses_configured_suv_secret(self):
        self.check_client_secret('SUV_OPENROUTER_API_KEY', True)

    def test_actual_client_cell_keeps_legacy_secret_default(self):
        self.check_client_secret('OPENROUTER_API_KEY', False)

    def check_client_secret(self, expected, configured):
        config=json.loads((ROOT/'configs'/CONFIG).read_text())
        if not configured:
            config.pop('openrouter_secret_name')
        root=ROOT/'tmp/t'
        root.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as folder:
            path=Path(folder)/'config.json'
            path.write_text(json.dumps(config))
            userdata=SimpleNamespace(get=Mock(return_value='synthetic-test-key'))
            source=''.join(json.loads((ROOT/'notebooks/RadLE_v1_5_Morning.ipynb').read_text())['cells'][1]['source'])
            namespace=dict(CONFIG_PATH=path,userdata=userdata)
            with patch('openai.OpenAI') as factory, contextlib.redirect_stdout(io.StringIO()):
                exec(compile(source,'Morning actual client cell','exec'),namespace)
            userdata.get.assert_called_once_with(expected)
            self.assertEqual(factory.call_args.kwargs['api_key'],'synthetic-test-key')
            self.assertEqual(factory.call_args.kwargs['max_retries'],0)

    def test_profile_and_notebook(self):
        c=admission.load_config(ROOT/'configs'/CONFIG)
        self.assertEqual(c['retry_authorization']['max_pairs'],600)
        self.assertEqual(c['expected_cases'],200)
        self.assertEqual(c['ordinary_attempts'],2)
        self.assertEqual(c['concurrency'],2)
        self.assertEqual(c['contract_release'],'codex/radle-morning-qwen4-kimi-suv-20261212')
        self.assertEqual(c['openrouter_secret_name'],'SUV_OPENROUTER_API_KEY')
        self.assertTrue(c['automatic_repair'] and c['allow_missing_reasoning'])
        self.assertFalse(c['finalize_private'])
        self.assertEqual(len(c['new_models']),3)
        self.assertEqual([m['extra']['reasoning']['effort'] for m in c['new_models']],['xhigh','xhigh','max'])
        n=json.loads((ROOT/'notebooks/RadLE_v1_5_Morning.ipynb').read_text())
        self.assertEqual(len(n['cells']),4)
        self.assertIn('REPO_REF = "'+RELEASE+'"',''.join(n['cells'][0]['source']))
        self.assertIn('CONFIG_FILENAME = "'+CONFIG+'"',''.join(n['cells'][0]['source']))
        for cell in n['cells']:
            compile(''.join(cell['source']),'Morning','exec')
            self.assertFalse(cell['outputs'])

    def test_openrouter_concurrency_is_bounded_and_identity_is_unchanged(self):
        original=admission.load_config(ROOT/'configs'/CONFIG)
        with tempfile.TemporaryDirectory(dir=ROOT/'tmp/t') as folder:
            path=Path(folder)/'config.json'
            for slots in (1,2):
                config=copy.deepcopy(original)
                config['concurrency']=slots
                path.write_text(json.dumps(config))
                self.assertEqual(admission.load_config(path)['concurrency'],slots)
            for slots in (0,-1,3,4,True,1.5):
                config=copy.deepcopy(original)
                config['concurrency']=slots
                path.write_text(json.dumps(config))
                with self.assertRaises(ValueError):
                    admission.load_config(path)

    def test_actual_notebook_resume_repair_and_replay(self):
        root=str(ROOT/'tmp/t')
        Path(root).mkdir(parents=True,exist_ok=True)
        if os.name=='nt':
            root='\\\\?\\'+root
        with tempfile.TemporaryDirectory(dir=root) as folder,contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(notebook_smoke(Path(folder)/'fixture')['result'],'pass')

    def test_accepted_missing_reasoning_is_flagged_and_never_resent(self):
        from test_concurrent_collection import IntegrationTests
        fixture=IntegrationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        model=admission.load_config(ROOT/'configs'/CONFIG)['new_models'][0]
        fixture.models=[model]
        def response(**_):
            raw=fixture.response(diagnosis='circle').model_dump()
            raw['model']=model['id']
            raw['provider']=model['expected_provider']
            return ChatCompletion.model_validate(raw)
        fixture.client.chat.completions.create.side_effect=response
        with contextlib.redirect_stdout(io.StringIO()):
            frame=fixture.run_collection(max_attempts=2,concurrency=1,allow_partial_result=True)
            fixture.run_collection(max_attempts=2,concurrency=1,allow_partial_result=True)
        self.assertEqual(fixture.client.chat.completions.create.call_count,3)
        self.assertTrue((frame['Diagnosis_'+model['name']]=='circle').all())
        journal=Path(str(fixture.output)+'.concurrent/queue/events.jsonl')
        states=queue.replay(journal,json.loads(journal.read_bytes().splitlines()[0]))
        self.assertTrue(all(s['status']=='flagged' and s['attempts']==1 for s in states.values()))

    def test_all_ladders_step_down_only_with_two_distinct_cap_hits(self):
        config=admission.load_config(ROOT/'configs'/CONFIG)
        for model in config['new_models']:
            catalog={model['id']:{'supported_efforts':model['supported_reasoning_efforts']}}
            policy=CeilingPolicy(catalog=catalog)
            for attempt in (1,2):
                policy.received('1',model['name'],attempt,32768,dict(completion_tokens=32768,finish_reason='length',response_id=f'hit-{attempt}'))
                if attempt==1:
                    self.assertEqual(policy.choose(model,'1',2,32768)[1]['selected_effort'],model['extra']['reasoning']['effort'])
            chosen,decision=policy.choose(model,'1',3,32768)
            self.assertEqual(decision['selected_effort'],model['supported_reasoning_efforts'][1])
            self.assertEqual(chosen['provider_routing'],model['provider_routing'])
            expected=rb._expected_request_extra(model)
            actual=rb._expected_request_extra(chosen)
            row={'Reasoning_Effort_Requested_'+model['name']:decision['selected_effort'],
                 'Reasoning_Retry_Metadata_'+model['name']:json.dumps(decision)}
            self.assertTrue(rb._recorded_stepdown_extra(model,expected,actual,row))
            decision['ceiling_hits_before']=1
            row['Reasoning_Retry_Metadata_'+model['name']]=json.dumps(decision)
            self.assertFalse(rb._recorded_stepdown_extra(model,expected,actual,row))


if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--smoke-output':
        print(json.dumps(notebook_smoke(sys.argv[2]),indent=2))
    else:
        unittest.main()
