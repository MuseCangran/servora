"""Explicit demo-only fault: perform the real write and lose only its response."""
from servora.contracts import ToolOutcome

class LoseCancelResponse:
    def __init__(self, backend):
        self.backend=backend
    async def execute(self, call):
        outcome=await self.backend.execute(call)
        if call.name=='cancel_order' and outcome.status=='ok':
            return ToolOutcome(call_id=call.call_id,status='unknown',data={'error':'demo_response_lost_after_business_commit'})
        return outcome
