"""Optional OS/container boundary; never execute model Python in the host process."""
import json
import re
import subprocess
import uuid
import shutil


class IsolatedRunner:
    def __init__(self,image_id=None,qualified=False,timeout=30,memory_mb=512):
        self.image_id=image_id;self.qualified=qualified;self.timeout=timeout;self.memory_mb=memory_mb
        self.available=bool(qualified and isinstance(image_id,str) and re.fullmatch(r'sha256:[a-f0-9]{64}',image_id) and shutil.which('docker'))
    def command(self,name):
        return ['docker','run','--name',name,'--rm','-i','--pull','never','--network','none','--read-only',
                '--cap-drop','ALL','--security-opt','no-new-privileges','--user','65534:65534','--pids-limit','32',
                '--memory',f'{self.memory_mb}m','--memory-swap',f'{self.memory_mb}m','--cpus','1','--ulimit','nofile=64:64',
                '--log-driver','none','--entrypoint','python',self.image_id]
    def run(self,data,cutoff_ms,code,extra=None):
        if not self.available:raise RuntimeError('CAPABILITY_DISABLED: no operator-qualified isolated worker; use callable batch operations')
        if not isinstance(code,str) or len(code)>32000:raise ValueError('code size limit')
        payload=json.dumps(dict(data=data,cutoff_ms=cutoff_ms,code=code,extra=extra or {}),allow_nan=False,separators=(',',':')).encode()
        if len(payload)>128*1024*1024:raise ValueError('input size limit; narrow authorized scope')
        name='c03-'+uuid.uuid4().hex
        cmd=self.command(name)+['-B','/app/c03_worker.py']
        try:
            proc=subprocess.run(cmd,input=payload,capture_output=True,timeout=self.timeout,check=False)
            if proc.returncode!=0:raise RuntimeError('isolated worker failed: '+proc.stderr[:600].decode(errors='replace'))
            if len(proc.stdout)>4*1024*1024:raise ValueError('output size limit')
            return json.loads(proc.stdout)
        except subprocess.TimeoutExpired as exc:raise RuntimeError('isolated computation timed out') from exc
        finally:
            try:
                cleanup=subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=10,check=False)
                if cleanup.returncode and b'No such container' not in cleanup.stderr:
                    self.available=False
                    raise RuntimeError('worker cleanup not confirmed; computation disabled pending operator inspection')
            except (OSError,subprocess.TimeoutExpired) as exc:
                self.available=False
                raise RuntimeError('worker cleanup unavailable; computation disabled pending operator inspection') from exc
