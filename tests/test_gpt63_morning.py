"""GPT-6.3 reuses the Morning runner with the verified Responses contract."""
import copy
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import radle_collection_admission as admission

RELEASE = 'codex/radle-morning-gpt63-astra-20261212'
MODEL_ID = 'openai/gpt-6.3-astra'


def fixture():
    model = dict(name='gpt_6_3_astra_max', id=MODEL_ID, api_surface='responses', stream=True,
                 output_token_parameter='max_tokens', expected_provider='OpenAI',
                 extra={'reasoning': {'effort': 'max', 'summary': 'auto'},
                        'text': {'format': {'type': 'json_object'}}},
                 provider_routing={'only': ['openai'], 'allow_fallbacks': False,
                                   'require_parameters': True, 'data_collection': 'deny', 'zdr': True})
    config = {'output_cap': 32768, 'capabilities': {MODEL_ID: {
        'canonical_id': MODEL_ID + '-20261211',
        'reasoning_efforts': ['max', 'xhigh', 'high', 'medium', 'low']}}}
    endpoint = dict(tag='openai', name='OpenAI Astra', provider_name='OpenAI', status=0,
                    max_completion_tokens=128000,
                    supported_parameters=['reasoning','reasoning_effort','response_format','max_tokens'])
    responses = {'/key': {}, '/models': {'data': [{'id': MODEL_ID,
        'canonical_slug': MODEL_ID+'-20261211', 'architecture': {'input_modalities':['text','image']},
        'reasoning': {'supported_efforts': ['max','xhigh','high','medium','low']}}]},
        '/models/'+MODEL_ID+'/endpoints': {'data': {'endpoints':[endpoint]}},
        '/endpoints/zdr': {'data':[dict(model_id=MODEL_ID,tag='openai',name='OpenAI Astra')]}}
    def request(url, key=None):
        return 200, responses[url.removeprefix('https://openrouter.ai/api/v1')]
    return model, config, request


def notebook_smoke(output):
    """Use actual notebook orchestration with mocked, streamed provider responses."""
    import base64
    import threading
    import time
    from types import SimpleNamespace
    import httpx
    from openai import OpenAI
    from openai.types.chat import ChatCompletion
    from PIL import Image
    import pandas as pd
    import radle_benchmark as rb
    import radle_concurrent_collection as collection
    import radle_job_queue as queue

    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    dataset = output/'dataset'
    if os.name == 'nt' and not str(dataset).startswith('\\\\?\\'):
        dataset = Path('\\\\?\\'+str(dataset))
    image_dir = dataset/'RadLE v2 Master Data'
    image_dir.mkdir(parents=True)
    image_cases = {}
    for case, color in enumerate(('red','green','blue'),1):
        path=image_dir/f'{case}.png';Image.new('RGB',(8,8),color).save(path)
        image_cases[base64.b64encode(path.read_bytes()).decode()] = str(case)
    config=admission.load_config(ROOT/'configs/radle_collection.json')
    config['expected_cases']=config['retry_authorization']['max_pairs']=3
    config_path=dataset/'fixture_config.json';config_path.write_text(json.dumps(config),encoding='utf-8')
    parent_models=[dict(name='gpt_6_2_astra_max',id='vendor/parent',require_readable_reasoning=True)]
    parent=rb.build_run_paths(dataset,run_label=config['parent_run'])
    parent_client=Mock();parent_client.with_options.return_value=parent_client
    parent_client.chat.completions.create.side_effect=lambda **_:ChatCompletion.model_validate({
        'id':'synthetic-parent','object':'chat.completion','created':1,'model':'vendor/parent','provider':'Fixture',
        'choices':[{'index':0,'finish_reason':'stop','message':{'role':'assistant','content':'{"diagnosis":"circle","likert_score":4}', 'reasoning':'Saved synthetic parent reasoning.'}}],
        'usage':{'prompt_tokens':10,'completion_tokens':20,'total_tokens':30}})
    collection.collect(rb,client=parent_client,image_folder=image_dir,output_csv=parent['raw_results_csv'],
                       models=parent_models,concurrency=1,max_attempts=2,max_output_tokens=32768)
    image_index=rb.build_image_index(image_dir)
    (Path(parent['run_root'])/'collection_contract.json').write_text(json.dumps(dict(models=parent_models,
        prompt_sha256=hashlib.sha256(rb.PROMPT.encode()).hexdigest(),output_cap=32768,case_ids=['1','2','3'],
        images={case:rb.rebuild_base_row(case,image_index[case])['Image_SHA256'] for case in image_index})),encoding='utf-8')
    parent_sha=hashlib.sha256(Path(parent['raw_results_csv']).read_bytes()).hexdigest()
    stop=threading.Event();calls=[];stage=['partial'];attempts={};ticks=[0]
    funds={'status':'available','key_limit_remaining':100,'account_remaining':100}
    summary='The synthetic circular boundary supports the saved circle answer.'
    def transport(request):
        assert request.url.path=='/api/v1/responses'
        payload=json.loads(request.content)
        part=next(p for p in payload['input'][0]['content'] if p['type']=='input_image')
        case=image_cases[part['image_url'].split(',',1)[1]]
        assert payload['model']==MODEL_ID and payload['reasoning']=={'effort':'max','summary':'auto'}
        assert payload['max_output_tokens']==32768 and payload['stream'] is True and payload['store'] is False
        assert payload['provider']==config['new_models'][0]['provider_routing']
        assert 'temperature' not in payload and payload['input'][0]['content'][0]['text']==rb.PROMPT
        attempts[case]=attempts.get(case,0)+1
        calls.append({'case':case,'attempt':attempts[case],'stage':stage[0]})
        if case=='2' and attempts[case]<=2:
            return httpx.Response(429,json={'error':{'message':'Synthetic rate limit','code':429}},headers={'retry-after':'0'})
        raw={'id':f'synthetic-{case}-{attempts[case]}','object':'response','created_at':1,'status':'completed',
             'model':MODEL_ID,'provider':'OpenAI',
             'output':[{'id':'reasoning','type':'reasoning','summary':[{'type':'summary_text','text':summary}]},
                       {'id':'answer','type':'message','role':'assistant','status':'completed','content':[{'type':'output_text','text':'{"diagnosis":"circle","likert_score":4}','annotations':[]}]}],
             'usage':{'input_tokens':10,'output_tokens':30,'total_tokens':40,'output_tokens_details':{'reasoning_tokens':15}}}
        events=[{'type':'response.reasoning_summary_text.delta','sequence_number':0,'item_id':'reasoning','output_index':0,'summary_index':0,'delta':summary},
                {'type':'response.reasoning_summary_text.done','sequence_number':1,'item_id':'reasoning','output_index':0,'summary_index':0,'text':summary},
                {'type':'response.completed','sequence_number':2,'response':raw}]
        if stage[0]=='partial':stop.set()
        return httpx.Response(200,headers={'content-type':'text/event-stream'},content=''.join('data: '+json.dumps(event)+'\n\n' for event in events))
    actual_time=time.time
    def clock():
        ticks[0]+=1;return actual_time()+ticks[0]*300
    fake_time=SimpleNamespace(time=clock,monotonic=time.monotonic)
    with httpx.Client(transport=httpx.MockTransport(transport)) as transport_client:
        client=OpenAI(api_key='synthetic-key',base_url='https://openrouter.ai/api/v1',max_retries=0,http_client=transport_client)
        with patch.object(admission,'preflight',return_value=[{'synthetic':True}]),patch.object(collection,'check_openrouter_funds',return_value=funds),patch.object(queue,'time',fake_time):
            paths,cohort,additions,receipt=admission.prepare(rb,dataset,config,key='synthetic-key')
            collection.collect(rb,client=client,image_folder=image_dir,output_csv=paths['raw_results_csv'],models=additions,
                               concurrency=1,max_attempts=2,max_output_tokens=32768,stop=stop,allow_partial_result=True)
            assert len(calls)==1 and calls[0]['case']=='1'
            journal=Path(str(paths['raw_results_csv'])+'.concurrent/queue/events.jsonl')
            prefix=journal.read_bytes();stage[0]='notebook'
            notebook=json.loads((ROOT/'notebooks/RadLE_v1_5_Morning.ipynb').read_bytes())
            namespace=dict(CONFIG_PATH=config_path,REPO_REF=RELEASE,collection_client=client,_USE_OPENROUTER=True,
                _USE_COMPUTRIX=False,_FINALIZE_PRIVATE=False,radle_benchmark=rb,radle_concurrent_collection=collection,
                run_autonomous_openrouter_workflow=rb.run_autonomous_openrouter_workflow)
            setup=''.join(notebook['cells'][2]['source']).replace('Path("/content/drive/MyDrive/CRASH Lab/RaDLE/CONFIDENTIAL/RadLE v2 Dataset")',repr(dataset))
            namespace[type(dataset).__name__]=type(dataset)
            exec(compile(setup,'Morning cell 3','exec'),namespace)
            # Cell 3 intentionally reloads admission; restore the synthetic metadata boundary.
            admission.preflight=Mock(return_value=[{'synthetic':True}])
            run=''.join(notebook['cells'][3]['source'])
            exec(compile(run,'Morning cell 4','exec'),namespace)
            assert attempts=={'1':1,'2':3,'3':1},attempts
            assert journal.read_bytes().startswith(prefix)
            before=len(calls);exec(compile(run,'Morning replay','exec'),namespace);assert len(calls)==before
            assert hashlib.sha256(Path(parent['raw_results_csv']).read_bytes()).hexdigest()==parent_sha
            frame=pd.read_csv(paths['raw_results_csv'],dtype=str,keep_default_na=False)
            assert set(frame['Diagnosis_gpt_6_3_astra_max'])=={'circle'}
            assert set(frame['Reasoning_Raw_gpt_6_3_astra_max'])=={summary}
            states=queue.replay(journal,json.loads(journal.read_bytes().splitlines()[0]))
            assert all(state['status']=='success' for state in states.values())
            assert not Path(paths['final_manifest_json']).exists()
            stream_count=len(list(Path(str(paths['raw_results_csv'])+'.concurrent/attempt_artifacts/responses').glob('*.jsonl')))
            assert stream_count==3,stream_count
    result={'result':'pass','provider_calls':0,'synthetic_inference_calls':len(calls),'partial_resume':True,
            'http429_repaired_once':True,'parent_unchanged':True,'readable_reasoning_csv_parity':True,
            'stream_archives':stream_count,'completed_replay_calls':0,'private_promotions':0,'journal_prefix_preserved':True}
    (output/'smoke_receipt.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    return result


class Gpt63Tests(unittest.TestCase):
    def test_actual_notebook_resumes_repairs_and_replays(self):
        import tempfile
        folder_root=str(ROOT/'outputs')
        if os.name=='nt':folder_root='\\\\?\\'+folder_root
        with tempfile.TemporaryDirectory(dir=folder_root,prefix='g63-') as folder,contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(notebook_smoke(Path(folder)/'fixture')['result'],'pass')
    def test_responses_summary_is_explicit_opt_in_without_chat_exclude_field(self):
        model, config, request = fixture()
        receipts = admission.preflight(config, [model], 'synthetic-key', request)
        self.assertTrue(receipts[0]['zdr_verified'])

    def test_responses_rejects_missing_summary_or_explicit_exclusion(self):
        for change in ('missing_summary', 'excluded'):
            with self.subTest(change=change):
                model, config, request = fixture()
                if change == 'missing_summary': model['extra']['reasoning'].pop('summary')
                else: model['extra']['reasoning']['exclude'] = True
                with self.assertRaisesRegex(RuntimeError, 'readable reasoning'):
                    admission.preflight(config, [model], 'synthetic-key', request)

    def test_chat_still_requires_explicit_reasoning_inclusion(self):
        model, config, request = fixture()
        model.pop('api_surface')
        with self.assertRaisesRegex(RuntimeError, 'readable reasoning'):
            admission.preflight(config, [model], 'synthetic-key', request)
        model['extra']['reasoning']['exclude'] = False
        self.assertTrue(admission.preflight(config, [model], 'synthetic-key', request))

    def test_repurposed_config_and_four_cell_runner(self):
        config = admission.load_config(ROOT/'configs/radle_collection.json')
        self.assertEqual(config['parent_run'], 'gpt62_sol_pro_astra_max_openrouter_20261122')
        self.assertEqual(config['run_label'], 'gpt63_astra_max_openrouter_20261212')
        self.assertEqual(config['retry_authorization']['max_pairs'], 200)
        self.assertEqual(config['ordinary_attempts'], 2)
        self.assertEqual(config['output_cap'], 32768)
        self.assertEqual(config['concurrency'], 1)
        self.assertTrue(config['automatic_repair'])
        self.assertFalse(config['finalize_private'])
        self.assertNotIn('required_parent_backup', config)
        self.assertEqual(len(config['new_models']), 1)
        model = config['new_models'][0]
        self.assertEqual(model['max_output_tokens'], config['output_cap'])
        expected, _, _ = fixture()
        for field in ('name','id','api_surface','stream','extra','provider_routing'):
            self.assertEqual(model[field], expected[field])
        notebook = json.loads((ROOT/'notebooks/RadLE_v1_5_Morning.ipynb').read_bytes())
        self.assertEqual(len(notebook['cells']), 4)
        setup = ''.join(notebook['cells'][0]['source'])
        # The historical Astra profile remains tested above; Morning's active
        # setup may advance to a newer admitted cohort without changing cells 2-4.
        self.assertIn('REPO_REF = "codex/radle-morning-qwen4-kimi-2slots-20261212"', setup)
        self.assertIn('CONFIG_FILENAME = "radle_collection_qwen4_kimi.json"', setup)
        for cell in notebook['cells']:
            self.assertEqual(cell['cell_type'], 'code')
            self.assertFalse(cell['outputs'])
            compile(''.join(cell['source']), 'Morning', 'exec')


if __name__ == '__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--smoke-output':
        print(json.dumps(notebook_smoke(sys.argv[2]),indent=2))
    else: unittest.main()
