"""Run from the panel directory with python -m unittest discover -s tests."""
import asyncio
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx

tmp = tempfile.TemporaryDirectory()
root = Path(tmp.name)
os.environ.update(PANEL_DATA=str(root / 'data'), MODELS_ROOT=str(root / 'models'),
                  MODELS_INI=str(root / 'models.ini'), API_KEY_FILE=str(root / 'test.key'),
                  PANEL_ADMIN_PASSWORD='temporary-test-only', LLM_ROUTER_URL='http://engine.test')
import app
from usage import Meter, Usage, day_window


class Counters(unittest.TestCase):
    def test_limit_is_atomic_and_persistent(self):
        day = day_window()[0]
        path = root / 'parallel.sqlite'
        db = Usage(path)
        with ThreadPoolExecutor(12) as pool:
            self.assertEqual(sum(pool.map(lambda _: db.reserve(day, 'a', 5), range(32))), 5)
        self.assertFalse(Usage(path).reserve(day, 'a', 5))
        self.assertTrue(db.reserve(day, 'b', 1))
        self.assertTrue(db.reserve('2099-12-31', 'a', 1))
        self.assertEqual(db.snapshot()['keys']['a']['requests'], 5)

    def test_event_split_and_missing(self):
        m = Meter('text/event-stream')
        for b in b'data: {"usage":null}\n\ndata: {"usage":{"prompt_tokens":7,"completion_tokens":9}}\r\ndata: [DONE]':
            m.feed(bytes([b]))
        m.end()
        self.assertEqual((m.prompt,m.output), (7,9))
        for bad in (b'No output', b'[]', b'{"usage":null}', b'?' * 1100000):
            m = Meter('application/json')
            m.feed(bad)
            m.end()
            self.assertFalse(m.measured)

    def test_cache(self):
        cfg = dict(num_attention_heads=32, num_hidden_layers=32, num_key_value_heads=8,
                   hidden_size=4096)
        self.assertEqual(app._cache_bytes(cfg, {})['bytes_per_token'], 131072)
        cfg['full_attention_interval'] = 4
        self.assertEqual(app._cache_bytes(cfg, {'cache-type-k':'q8_0','cache-type-v':'q8_0'})['bytes_per_token'], 17408)
        self.assertIsNone(app._cache_bytes({}, {}))
        self.assertEqual(app._fit_label(1, None), 'unknown')
        self.assertEqual(app._fit_label(1024**3, {'total_mb': 900}), 'spills')

    def test_shared_files_protected(self):
        app.MODELS_INI.write_text('; llm-model:begin a1\n[a1]\nmodel = '+str(app.MODELS_LLM_DIR / 'a1' / 'w.gguf') +
                                  '\n[a2]\nmodel = '+str(app.MODELS_LLM_DIR / 'a1' / 'w.gguf'))
        with self.assertRaises(app.HTTPException) as exc:
            app.api_model_delete('a1')
        self.assertEqual(exc.exception.status_code,409)


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class Gateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app), base_url='https://test')
        self.chunks = [b'data: {"text":"example"}\n\n', b'data: {"usa', b'ge":{"prompt_tokens":10,"completion_tokens":3},"timings":{"predicted_n":3,"predicted_ms":100}}\n\ndata: [DONE]\n\n']
        def handler(req):
            if req.url.path.endswith('error'):
                raise httpx.ConnectError('test')
            if req.url.path.endswith('models'):
                return httpx.Response(200,stream=Stream([b'{"data":[]}']))
            if req.url.path.endswith('json'):
                return httpx.Response(200,headers={'content-type':'application/json'},
                                      stream=Stream([b'{"usage":{"input_tokens":11,"output_tokens":4}}']))
            return httpx.Response(200,headers={'content-type':'text/event-stream'}, stream=Stream(self.chunks))
        app._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.client.cookies.set(app.COOKIE_NAME, app._make_session())

    async def asyncTearDown(self):
        await self.client.aclose()
        await app._http_client.aclose()
        app._http_client = None

    async def test_lab_restricts_admin_and_keeps_client_key_private(self):
        c = self.client
        with patch.object(app, 'LAB_MODE', True), patch.object(app, '_router_api_key', return_value=''):
            for path in ('/api/engines/switch', '/api/models/stories/delete', '/api/downloads'):
                self.assertEqual((await c.post(path, json={})).status_code, 403)
            key = (await c.post('/api/keys', json={'name':'lab-test'})).json()
            seen = []
            def upstream(req):
                seen.append(req.headers.get('authorization'))
                return httpx.Response(200, stream=Stream([b'{}']))
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                with patch.object(app, '_http_client', client):
                    r = await c.get('/v1/models', headers={'Authorization': 'Bearer ' + key['key']})
                    self.assertEqual(r.status_code, 200)
            self.assertEqual(seen, [None])
            self.assertEqual((await c.delete('/api/keys/' + key['entry']['id'])).status_code, 200)

    async def test_round_trip(self):
        c = self.client
        self.assertEqual((await c.post('/v1/chat/completions')).status_code,401)
        self.assertEqual((await c.post('/api/keys', json={'name':'demo','daily_limit':-1})).status_code,400)
        key = (await c.post('/api/keys', json={'name':'demo','daily_limit':1})).json()
        item = key['entry']
        self.assertNotIn('hash',item)
        c.headers['Authorization'] = 'Bearer '+key['key']
        r = await c.post('/v1/chat/completions',json={'stream':True})
        self.assertEqual(r.content,b''.join(self.chunks))
        r = await c.post('/v1/chat/completions')
        self.assertEqual(r.status_code,429)
        self.assertGreater(int(r.headers['retry-after']),0)
        self.assertEqual((await c.get('/v1/models')).status_code,200)
        url = '/api/keys/'+item['id']
        self.assertEqual((await c.patch(url,json={'daily_limit':0})).status_code,200)
        await c.post('/v1/json')
        self.assertEqual((await c.post('/v1/error')).status_code,502)
        row = app.USAGE.snapshot()['keys'][item['id']]
        self.assertEqual([row[k] for k in ('requests','errors','input','output','measured','decode_ms')],[3,1,21,7,2,100])
        app._load_keys()
        self.assertEqual(app._find_key(key['key'])['daily_limit'],0)
        c.cookies.clear()
        self.assertEqual((await c.patch(url,json={'daily_limit':1})).status_code,401)

    async def test_state_views(self):
        app.MODELS_INI.write_text('[*]\ncache-type-k = q8_0\n[m]\nmodel = w.gguf\n')
        with patch.object(app,'_docker_engine_status',return_value={'comfyui':True}) as status, \
                patch.object(app,'_gpu_info',return_value=None),patch.object(app,'_router_models',return_value=[]):
            c = self.client
            r = (await c.get('/api/state?view=models')).json()
            self.assertIsNone(r['usage'])
            self.assertEqual(len(r['models']),1)
            status.assert_not_called()
            self.assertTrue((await c.get('/api/state?view=engines')).json()['engines']['comfyui'])
            self.assertIn('history',(await c.get('/api/state?view=keys')).json()['usage'])
            c.cookies.clear()
            self.assertEqual((await c.get('/api/state?view=keys')).status_code,401)
