"""Run-budget adapter for the unchanged anonymous Basis transport. No new provider mechanism."""
from basis_mcp_min import BasisAnonymous

class AccountedBasis(BasisAnonymous):
    def __init__(self, ledger, max_requests=15, timeout=25):
        super().__init__(max_requests=max_requests, timeout=timeout)
        if ledger is None:raise ValueError('Basis requires a shared run ledger')
        self.ledger=ledger

    def _rpc(self,method,params,notification=False):
        if self.stopped or self.attempts>=self.max_requests:
            return super()._rpc(method,params,notification)
        tag=params.get('name',method) if method=='tools/call' else method
        self.ledger.record_external('basis_mcp',tag,count=1)
        try:return super()._rpc(method,params,notification)
        except Exception as exc:
            if self.stopped:
                code=str(exc)
                denied=code in {'HTTP_401','HTTP_403','HTTP_418','HTTP_429','HTTP_451'}
                self.ledger.record_external('basis_mcp',tag,count=0,denied=denied,stop_reason=code[:200])
            raise
