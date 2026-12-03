"""Run with the original pattern package on PYTHONPATH and its dependencies."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

try:
    import httpx
    import pattern.common
except ImportError as error:
    raise unittest.SkipTest('Needs original pattern package and its dependencies') from error

source=Path(__file__).resolve().parents[1]/'sv_utm.py'
spec=importlib.util.spec_from_file_location('pattern.sv_utm_demo',source)
sv=importlib.util.module_from_spec(spec);spec.loader.exec_module(sv)

class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{'SV_KEY':'test-key-for-offline-tests-only','API_URL':'http://utm',
                                       'SR_URL':'http://sr','API_BACKEND':'utm'})
        self.env.start();self.addCleanup(self.env.stop)
        self.job={'operation_id':str(uuid4()),'params':{},'resource':{
            'vm_count':1,'disk_bytes':4*1024**3,'ram_mib':512,'cpu_mcpu':1000},'reconcile':False}

    async def test_async_acceptance_then_reconcile_sends_only_one_create(self):
        calls=[];done=False
        def handler(request):
            calls.append(request.method)
            if request.method=='POST':return httpx.Response(202,json={'running':False,'backend':'utm'})
            obj={'operation_id':self.job['operation_id'],'object_id':'real-id','running':True,
                 'resource':self.job['resource']} if done else None
            return httpx.Response(200,json={'object':obj,'definitive_absence':False})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(await sv.outcome(client,self.job),('unknown',None))
            done=True;self.job['reconcile']=True
            self.assertEqual(await sv.outcome(client,self.job),('completed','real-id'))
        self.assertEqual(calls,['POST','GET','GET'])

    async def test_unknown_does_not_release_the_reservation(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(503,json={}))) as client:
            self.assertEqual(await sv.outcome(client,self.job),('unknown',None))

    async def test_mismatching_actual_resources_do_not_complete(self):
        self.job['reconcile']=True
        obj={'operation_id':self.job['operation_id'],'object_id':'real-id','running':True,
             'resource':dict(self.job['resource'],ram_mib=1024)}
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'object':obj}))) as client:
            self.assertEqual(await sv.outcome(client,self.job),('limits_mismatch',None))

    async def test_health_does_not_label_model_api_as_real(self):
        def handler(request):
            return httpx.Response(200,json={'ready':True} if request.url.host=='sr' else {'ready':True,'backend':'model'})
        factory=SimpleNamespace(AsyncClient=lambda **kwargs:httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                                HTTPError=httpx.HTTPError,ConnectError=httpx.ConnectError)
        with patch.object(sv,'httpx',factory):result=await sv.ready()
        self.assertEqual(result.status_code,503)

if __name__=='__main__':unittest.main()
