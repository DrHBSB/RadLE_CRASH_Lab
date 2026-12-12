import hashlib
import json
from dataclasses import asdict
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import radle_benchmark as rb
import radle_job_queue as queue
from radle_attempt_artifacts import new_identity, persist
from radle_responses_recovery import recover_fields


class ArchiveReplayTest(unittest.TestCase):
    def test_archive_recovery_precedes_pending_inference_and_preserves_the_flag(self):
        for readable in ('A clear archived summary.', ''):
            with self.subTest(readable=bool(readable)), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp) / 'queue'
                folder.mkdir()
                client = SimpleNamespace()
                model = {'id': 'openai/gpt-6.3-astra', 'name': 'astra', 'api_surface': 'responses', 'stream': True,
                         'expected_provider': 'OpenAI', 'expected_returned_model_ids': ['openai/gpt-6.3-astra','openai/gpt-6.3-astra-20261211'],
                         'require_readable_reasoning': True, 'extra': {'reasoning': {'effort':'max','summary':'detailed'}}}
                content = [{'type':'text','text':'Synthetic task'}]
                params = rb.build_api_params(model, content, 32768, .01)
                job = queue.Job('98','astra',{}); pending = queue.Job('101','astra',{})
                identity = new_identity(job.case, job.model, 1, params)
                art = folder.parent / 'attempt_artifacts'
                prep = persist(art, identity, 'prepared', {'reasoning_retry': {'selected_effort':'max'}, 'api_surface':'responses', 'max_output_tokens':32768})
                disp = persist(art, identity, 'dispatch_entered', {'prepared':prep})
                usage = {'cost':.01,'input_tokens':10,'output_tokens':30,'output_tokens_details':{'reasoning_tokens':15}}
                raw = {'status':'completed','id':'gen-fixture','model':model['id'],'usage':usage,'output':[
                    {'type':'reasoning','summary':[{'type':'summary_text','text':readable}]},
                    {'type':'message','content':[{'type':'output_text','text':'{"diagnosis":"circle","likert_score":4}'}]}]}
                resp = persist(art, identity, 'response_received', raw)
                journal = folder/'events.jsonl'
                manifest = {'schema':1,'max_attempts':2,'contract':None,'initial_attempts':{},'jobs':{
                    j.key:hashlib.sha256(queue.encode(asdict(j)).encode()).hexdigest() for j in [job,pending]}}
                queue.append(journal,manifest)
                queue.append(journal,{'type':'start','key':job.key,'attempt':1})
                queue.append(journal,{'type':'result','key':job.key,'attempt':1,'status':'blocked','ready_at':0,'value':{
                    'execution_stage':'local_response_processing','response_received':True,'remote_outcome_unknown':False,
                    'request_identity':identity,'dispatch_receipt':disp,'response_receipt':resp,'attempt_history':{}}})
                original = journal.read_bytes()
                metadata = {'id':'gen-fixture','model':model['expected_returned_model_ids'][1],'provider_name':'OpenAI',
                            'total_cost':.01,'native_tokens_prompt':10,'native_tokens_completion':30,'native_tokens_reasoning':15}
                calls = []

                def lookup(response, client):
                    response.update(provider=metadata['provider_name'], generation_metadata=dict(metadata))

                def recovery(selected, state, path):
                    self.assertEqual(selected.key,job.key)
                    return recover_fields(rb, client, state, path, model, content, 32768, .01)

                def inference(selected, attempt):
                    calls.append((selected.case,attempt))
                    return queue.Outcome('success', {})

                from unittest.mock import patch
                with patch.object(rb,'enrich_openrouter_provider',side_effect=lookup):
                    metadata['provider_name'] = 'Wrong provider'
                    with self.assertRaisesRegex(ValueError,'provider or snapshot'):
                        queue.run([job,pending],inference,folder,concurrency=1,max_attempts=2,resume_blocked=True,archived_response_recovery=recovery)
                    self.assertEqual(journal.read_bytes(),original)
                    self.assertFalse(calls)
                    metadata['provider_name'] = 'OpenAI'
                    for _ in range(2):
                        result=queue.run([job,pending],inference,folder,concurrency=1,max_attempts=2,resume_blocked=True,archived_response_recovery=recovery)
                self.assertEqual(calls,[('101',1)])
                self.assertTrue(journal.read_bytes().startswith(original))
                self.assertEqual(result['states'],queue.replay(journal,manifest))
                state=result['states'][job.key]
                self.assertEqual((state['status'],state['attempts']),('success' if readable else 'flagged',1))
                self.assertEqual(state['value']['fields']['Reasoning_Raw_astra'],readable)
                self.assertEqual(state['value']['fields']['Diagnosis_astra'],'circle')
                events=[json.loads(line) for line in journal.read_bytes().splitlines()]
                self.assertEqual(sum(e.get('type')=='archived_response_recovered' for e in events),1)


if __name__ == '__main__':
    unittest.main()
