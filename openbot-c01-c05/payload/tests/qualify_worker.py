"""OPTIONAL trusted host qualification of a locally built, inspected Docker image.
Never invoked during normal tests. No image pull or external network request.
Run only with explicit owner authorization; inspect Docker engine security separately.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import uuid
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
from c03_sandbox import IsolatedRunner


def main():
    p=argparse.ArgumentParser();p.add_argument('--image-id',required=True);p.add_argument('--authorize-local-container',action='store_true',required=True);a=p.parse_args()
    runner=IsolatedRunner(a.image_id,qualified=True,timeout=15)
    if not runner.available:raise SystemExit('Docker or immutable image ID unavailable; novel computation remains disabled.')
    image=json.loads(subprocess.check_output(['docker','image','inspect',a.image_id],timeout=10))[0]
    assert image['Id']==a.image_id and not image.get('Config',{}).get('Volumes'), 'Inspect image identity/declared mounts'
    # Same isolation flags as actual execution, trusted diagnostic only.
    name='c03-qualify-'+uuid.uuid4().hex
    check='''import os, json, socket
ok={"uid_nonroot": os.getuid()!=0, "interfaces": [v[1] for v in socket.if_nameindex()]}
try:
    open('/app/qualification_write_probe','w').close();ok['readonly_app']=False
except OSError:ok['readonly_app']=True
ok['host_mount_paths_absent']=not any(os.path.exists(p) for p in ['/var/run/docker.sock','/run/docker.sock','/host','/mnt/c'])
print(json.dumps(ok))'''
    try:
        q=subprocess.run(runner.command(name)+['-c',check],capture_output=True,timeout=20,check=True);v=json.loads(q.stdout)
        assert v['uid_nonroot'] and v['readonly_app'] and v['host_mount_paths_absent'] and v['interfaces']==['lo'],v
    finally:
        subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=10)
    data={'BTCUSDT':{'1h':[]}}
    out=runner.run(data,1,'result={"BTCUSDT":{"status":"insufficient","n":len(data["BTCUSDT"]["1h"])}}');assert out['BTCUSDT']['n']==0
    for code in ('import os','x=(1).__class__','result=open("/etc/passwd").read()'):
        try:runner.run(data,1,code)
        except RuntimeError:pass
        else:raise AssertionError('unsafe operation accepted')
    runner.timeout=3
    try:runner.run(data,1,'while True:\n    pass')
    except RuntimeError as exc:
        assert 'timed out' in str(exc) and runner.available,str(exc)
    else:raise AssertionError('timeout control failed')
    print(json.dumps({'status':'qualification_checks_passed','image_id':a.image_id,'container_checks':v,'safe_computation':True,'blocked_operations':3,'timeout':True,'note':'Operator must separately inspect Docker engine trust, no host mounts or ambient credentials, cgroup enforcement and actual OpenBot integration. This is not a production security certification.'},indent=2))

if __name__=='__main__':main()
