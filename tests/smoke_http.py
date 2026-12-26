"""Run the released launcher in an isolated directory and deliberately stop during repair."""
from pathlib import Path
from tempfile import TemporaryDirectory

import hashlib
import http.client
import json
import shutil
import socket
import subprocess
import sys
import time

def fetch(path, body=None, expect=200, extra=None):
    with_body = body is not None
    c = http.client.HTTPConnection("127.0.0.1",port, timeout=6)
    try:
        c.request('POST' if with_body else 'GET', path,
                  json.dumps(body,ensure_ascii=False).encode() if with_body else None,
                  headers={"Origin": f"http://127.0.0.1:{port}", "Content-Type":"application/json", **(extra or {})})
        r=c.getresponse()
        data=r.read()
        assert r.status==expect,(r.status,data[:180])
        if 'json' in r.headers['Content-Type']:
            return json.loads(data)
        return data
    finally:
        c.close()

def start():
    p=subprocess.Popen([sys.executable, '-B', '-X', 'utf8', 'start.py', '--no-browser','--port',str(port)], cwd=target)
    try:
        for _ in range(25):
            assert p.poll() is None
            try:
                if fetch('/api/health')['worker']:
                    return p
            except OSError:
                time.sleep(.1)
        raise RuntimeError('no worker')
    except BaseException:
        p.terminate()
        p.wait()
        raise

def until(url, stage):
    for i in range(180):
        r=fetch(url)
        if r['stage']==stage:
            return r
        time.sleep(.09)
    raise RuntimeError((url, r['stage'],r['message']))

with TemporaryDirectory(prefix="TraceLoop-check-") as temp:
    target=Path(temp)/'TraceLoop'
    shutil.copytree(Path(__file__).resolve().parents[1], target, ignore=shutil.ignore_patterns("data", "__pycache__", ".venv", ".git", ".pytest_cache"))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    p=start()
    try:
        assert b'TraceLoop' in fetch('/')
        assert len(fetch('/static/app.js'))>5000 and len(fetch('/static/style.css'))>2000
        template=fetch('/api/template')
        assert len(template['items']) == 10
        job=fetch('/api/runs',dict(scenario='A', max_rounds=3, auto_repair=True,spec=template),202,{'Idempotency-Key':'smoke-a'})
        url='/api/runs/'+job['id']
        r=until(url,'REPAIR')
        assert r['report']['effective']==9
        print('Stopping after persisted review', job['id'],r['stage'], r['revision'], flush=True)
    finally:
        p.terminate();p.wait()
    p=start()
    try:
        r=until(url,'END')
        assert r['status']=='SUCCEEDED'
        assert [h['round'] for h in r['history']]==[1,2,3]
        assert len([e for e in r['events'] if '初稿已保存' in e['msg']])==1
        assert hashlib.sha256(fetch(url+'/export')).hexdigest()==r['artifact_sha256']
        print('Recovered, published, verified',r['id'],r['message'],flush=True)
        ids={}
        for s in ['B','C','STUCK','CUSTOM']:
            extra=dict(cases=json.loads((target/'demo/custom.json').read_text(encoding='utf8'))) if s=='CUSTOM' else {}
            ids[s]=fetch('/api/runs',dict(scenario=s,**extra),202)['id']
        for s,rid in ids.items():
            u='/api/runs/'+rid
            r=until(u,'END')
            print(s, r["status"], [h["report"]["effective"] for h in r["history"]],flush=True)
            if s=='STUCK':
                assert r['status']=='INCOMPLETE'
                fetch(u+'/export',expect=409)
                assert fetch(u+'/export?draft=true').startswith(b'PK')
            else:
                assert r['status']=='SUCCEEDED'
                assert fetch(u+'/export').startswith(b'PK')
        assert len(fetch('/api/runs'))==5
    finally:
        p.terminate();p.wait()
print('HTTP smoke OK')
