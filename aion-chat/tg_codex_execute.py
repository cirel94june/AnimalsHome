"""Internal SDK execution chain. No endpoint, real runtime or account setup.

Only trusted server callers may provide a stable authenticated private
Telegram request ID, a locally assembled context/transcript, and a verified
opaque owner scope. The context factory must recheck account and runtime
identity on every use. The dispatch gate must be explicitly supplied.
"""
from dataclasses import dataclass, field

import tg_shared_budget as b
import tg_codex_budget as budget
import tg_codex_session as sessions
import tg_codex_supervisor as supervisor_module
import tg_codex_transport as transport
import tg_codex_receipt as receipt


@dataclass(frozen=True)
class Completed:
    _plan: sessions.Plan = field(repr=False)
    _result: transport.Result = field(repr=False)

    def response(self):
        return {"text":self._result.text,
                "reported_usage":receipt.usage(self._plan,self._result)}

    def confirm_committed(self,registry,committed_reply):
        # Trusted authoritative storage receipt only, not a remote assertion.
        return registry.confirm(self._plan,scope=self._plan.scope,completed=True,
                   thread_id=self._result.thread_id,usage=self._result.thread_total,
                   reply=self._result.text,committed_reply=committed_reply)


async def execute(actor,request_id,key,grant_revision,policy_revision,*,
                  scope,fixed_context,messages,get_context,registry,supervisor,
                  dispatch_allowed,chat_kind="private",images=()):
    if (actor!="connor" or not isinstance(registry,sessions.Sessions)
            or not isinstance(supervisor,supervisor_module.Supervisor)
            or not callable(dispatch_allowed) or dispatch_allowed() is not True):
        raise b.Refused("sdk_disabled")
    with b.execution_lease(actor) as lease:
        auth=budget._authorize(get_context)(actor,key,grant_revision)
        plan=registry.begin(actor=actor,chat_kind=chat_kind,scope=scope,
                    account_binding=auth.snapshot["account_binding"],
                    model=auth.snapshot["model"],route_revision=grant_revision+":"+policy_revision,
                    fixed_context=fixed_context,messages=messages,**({"images":images} if images else {}))
        admission=None
        started=False
        result=None
        committed=False
        try:
            admission=budget.claim(actor,request_id,key,grant_revision,policy_revision,
                    input_bytes=plan.native_input_bytes(),lease=lease,get_context=get_context)
            if admission.authorization!=auth:
                raise b.Refused("grant_missing_or_changed")

            def check_runtime():
                if dispatch_allowed() is not True:
                    return False
                budget.check(admission,lease,get_context)
                return True

            def authorize_turn():
                nonlocal started
                if dispatch_allowed() is not True:
                    return False
                budget.check(admission,lease,get_context,transition=True)
                started=True
                return True

            result=await transport.execute(plan,model=plan.model,
                    cwd="/opt/animalshome-tg-codex/workspace",
                    isolated_process=lambda:supervisor.process(check_runtime),
                    check_runtime=check_runtime,authorize_turn=authorize_turn)
            if not started or supervisor.poisoned:
                raise b.Refused("sdk_cleanup_unconfirmed")
            if not budget.finish(admission,lease,"completed",plan=plan,result=result):
                raise b.Refused("sdk_receipt_unconfirmed")
            committed=True
            return Completed(plan,result)
        finally:
            if not committed:
                registry.forget(scope)
                # If cleanup or the completion write is ambiguous, keep the
                # row occupied. Never replace a completed receipt with failure.
                if admission is not None and not supervisor.poisoned and result is None:
                    budget.finish(admission,lease,"uncertain" if started else "not_sent")
