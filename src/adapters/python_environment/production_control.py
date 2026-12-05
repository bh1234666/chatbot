"""Production bridge to existing authority and resource-control owners."""
from src.application.python_environment.ports import AuthorityFact

class ExistingOwnerEnvironmentControlAdapter:
    def __init__(self,*,authority_owner,grant_owner,lease_owner,fence_owner,cancel_owner,budget_owner,clock):
        owners=(authority_owner,grant_owner,lease_owner,fence_owner,cancel_owner,budget_owner)
        if any(x is None for x in owners):raise ValueError("all existing control owners are required")
        if clock is None:raise ValueError("clock required")
        self.authority_owner,self.grant_owner,self.lease_owner,self.fence_owner,self.cancel_owner,self.budget_owner=owners;self.clock=clock
    def authorize_current(self,authority_ref,**expected):
        intent=self.authority_owner.resolve(authority_ref)
        for key,value in expected.items():
            if intent[key]!=value:raise PermissionError("authority binding mismatch: "+key)
        grant=self.grant_owner.resolve_current(intent["grant_ref"]);lease=self.lease_owner.resolve_current(intent["lease_ref"]);fence=self.fence_owner.current(intent["deployment_id"],intent["owner_scope"]);now=self.clock()
        common=("deployment_id","owner_scope","operation","capability","environment_selector","dependency_lock_hash","budget_ref","cancel_ref","grant_ref","lease_ref","limits")
        if any(grant.get(k)!=intent.get(k) or lease.get(k)!=intent.get(k) for k in common):raise PermissionError("authority/grant/lease relation mismatch")
        if grant.get("status")!="ACTIVE" or lease.get("status")!="ACTIVE":raise PermissionError("grant/lease inactive")
        if (grant.get("revision")!=intent.get("grant_revision") or grant.get("resource_version")!=intent.get("resource_version") or lease.get("resource_version")!=intent.get("resource_version") or lease.get("lease_epoch")!=intent.get("lease_epoch") or lease.get("fencing_token")!=intent.get("fencing_token") or fence!=intent.get("fencing_token")):raise PermissionError("revision/epoch/fence mismatch")
        if now>=intent["deadline"] or now>=grant["expires_at"] or now>=lease["expires_at"] or intent["deadline"]>grant["expires_at"] or intent["deadline"]>lease["expires_at"]:raise PermissionError("authority expired or deadline exceeds owners")
        return AuthorityFact(authority_ref,intent["deployment_id"],intent["owner_scope"],intent["operation"],intent["environment_selector"],intent["dependency_lock_hash"],intent["grant_ref"],intent["lease_ref"],fence,intent["cancel_ref"],intent["budget_ref"],tuple(sorted(intent["limits"].items())),intent["deadline"],intent["capability"],intent["grant_revision"],intent["resource_version"],intent["lease_epoch"],grant["expires_at"],lease["expires_at"])
    def assert_current(self,fact):
        current=self.authorize_current(fact.authority_ref,deployment_id=fact.deployment_id,owner_scope=fact.owner_scope,operation=fact.operation,environment_selector=fact.environment_selector,dependency_lock_hash=fact.dependency_lock_hash)
        if current!=fact:raise PermissionError("authority fact stale")
    def assert_not_cancelled(self,fact):self.cancel_owner.assert_not_cancelled(fact.cancel_ref)
    def reserve(self,fact,operation):return self.budget_owner.reserve(fact.budget_ref,operation,dict(fact.limits),fact.deadline)
    def consume(self,reservation_ref,receipt):self.budget_owner.consume(reservation_ref,receipt)
    def fail(self,reservation_ref,error):self.budget_owner.fail(reservation_ref,error)
