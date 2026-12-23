"""Owner-only one-request anonymous Basis initialize diagnostic, not capability qualification."""
import argparse
import json
import socket
import ssl
import time
import urllib.error
from basis_mcp_min import BasisAnonymous, PROTOCOL


def classify(exc):
    reason=exc.reason if isinstance(exc,urllib.error.URLError) else exc
    category=('certificate_verification' if isinstance(reason,ssl.SSLCertVerificationError) else
              'tls' if isinstance(reason,ssl.SSLError) else 'dns' if isinstance(reason,socket.gaierror) else
              'timeout' if isinstance(reason,TimeoutError) else 'connection' if isinstance(reason,ConnectionError) else 'network_other')
    return dict(category=category,exception_type=type(reason).__name__,errno=getattr(reason,'errno',None),verify_code=getattr(reason,'verify_code',None))


class ObservedOpener:
    def __init__(self,opener):self.opener=opener;self.failure=None
    def open(self,*args,**kwargs):
        try:return self.opener.open(*args,**kwargs)
        except urllib.error.HTTPError as exc:
            self.failure=dict(category='http',status=exc.code);raise
        except OSError as exc:
            self.failure=classify(exc);raise


def main():
    p=argparse.ArgumentParser();p.add_argument('--authorize-public-network',action='store_true',required=True);a=p.parse_args()
    b=BasisAnonymous(max_requests=1,timeout=25);b.opener=ObservedOpener(b.opener)
    out=dict(scope='initialize only, no tool call; success does not qualify specialist access',started_ms=int(time.time()*1000))
    try:
        r=b._rpc('initialize',dict(protocolVersion=PROTOCOL,capabilities={},clientInfo=dict(name='openbot-basis-diagnostic',version='1.0')))
        out.update(status='initialize_response',protocol=r.get('protocolVersion'))
    except Exception as exc:out.update(status='failed',failure=b.opener.failure or dict(category='protocol_or_response',exception_type=type(exc).__name__))
    out.update(attempts=b.attempts,finished_ms=int(time.time()*1000));print(json.dumps(out,indent=2))

if __name__=='__main__':main()
