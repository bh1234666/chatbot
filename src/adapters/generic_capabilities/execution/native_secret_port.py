"""F3 purpose authorization through the original endpoint and SecretRef owners.

Original environment references and DPAPI SecretRefs retain exact F3 types.
DPAPI vault entries are never relabelled as OS_KEYRING. This adapter returns no
secret values, and grants no authority to execute a provider operation.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json

from src.domain.generic_capabilities.execution import (
    ExecutionContractError, ProviderBinding, ProviderReadiness,
    SecretPurposeRequirement, SecretPurposeAuthorization,
    SecretAuthorizationDecision, canonical_hash,
)
from .native_provider_ports import NativeProviderBindingPort, _PROVIDER_PREFIX


class NativeSecretPurposeAuthorizationPort:
    def __init__(self, control, *, owner_scope: str, principal_id: str):
        if not owner_scope or not principal_id:
            raise ExecutionContractError("secret authorization requires owner and principal")
        self.control, self.owner_scope, self.principal_id = control, owner_scope, principal_id
        self.providers = NativeProviderBindingPort(control, owner_scope=owner_scope)

    def authorize(self, requirement, *, binding, owner_now):
        if (type(requirement) is not SecretPurposeRequirement or type(binding) is not ProviderBinding
                or not isinstance(owner_now, datetime) or owner_now.tzinfo is None):
            raise ExecutionContractError("secret authorization inputs are not typed owner facts")
        now = datetime.now(timezone.utc)
        if abs((owner_now - now).total_seconds()) > 5:
            raise ExecutionContractError("secret authorization clock is not current")
        authorized = False
        reference = None
        # An arbitrary caller-supplied binding cannot select an unrelated secret.
        if (binding.owner_scope == requirement.owner_scope == self.owner_scope
                and binding.deployment_id == self.control.store.deployment_id
                and requirement in binding.secret_requirements
                and requirement.provider_id == binding.provider_id
                and requirement.allowed_operation == "invoke"
                and requirement.secret_reference_type in {"ENVIRONMENT_REFERENCE", "DPAPI_SECRET_REF"}
                and requirement.data_egress_ceiling == binding.data_egress
                and binding.readiness is ProviderReadiness.READY
                and binding.readiness_fresh_until > now):
            current = self.providers.read_binding(binding.provider_binding_ref)
            if current == binding:
                with closing(self.control.store.connect()) as tx:
                    tx.execute("PRAGMA query_only=ON")
                    actor = tx.execute("SELECT owner_scope,principal_type,status,capabilities_json FROM principals "
                        "WHERE principal_id=?", (self.principal_id,)).fetchone()
                # Current local operator authority is the existing endpoint-management authority.
                if (actor is not None and actor["owner_scope"] == self.owner_scope
                        and actor["status"] == "ACTIVE" and actor["principal_type"] == "operator"
                        and "system.operator" in json.loads(actor["capabilities_json"])):
                    facts = self.providers.configurations._resolve(binding.provider_binding_ref, _PROVIDER_PREFIX)
                    purpose = next((p for p in facts[2] if p["purpose"] == requirement.purpose_id), None) if facts else None
                    valid = False
                    if purpose and requirement.secret_reference_type == 'ENVIRONMENT_REFERENCE':
                        valid = self.control.validate_environment_secret_ref(
                            requirement.purpose_id, purpose["secret_ref"], purpose["version"])
                    elif purpose and requirement.secret_reference_type == 'DPAPI_SECRET_REF':
                        # Resolve only through original Control's redacted
                        # probe. Never expose material or substitute a vault.
                        probe = self.control.resolve_secret_ref(purpose['secret_ref'])
                        valid = (probe.get('usable') is True and probe.get('status')=='current'
                            and probe.get('purpose')==requirement.purpose_id
                            and probe.get('version')==purpose['version'])
                    if valid:
                        # Recheck the endpoint/secret version pin after resolving the environment reference.
                        authorized = self.providers.read_binding(binding.provider_binding_ref) == binding
                        with closing(self.control.store.connect()) as tx:
                            current_actor=tx.execute('SELECT owner_scope,principal_type,status,capabilities_json FROM principals WHERE principal_id=?',(self.principal_id,)).fetchone()
                        authorized = authorized and bool(current_actor is not None
                            and current_actor['owner_scope']==self.owner_scope
                            and current_actor['principal_type']=='operator' and current_actor['status']=='ACTIVE'
                            and 'system.operator' in json.loads(current_actor['capabilities_json']))
                        if authorized:
                            reference = "native-secret-ref:" + canonical_hash({
                                "purpose": requirement.purpose_id, "version": purpose["version"],
                                "owner_scope": self.owner_scope, "binding": binding.provider_binding_ref})
        expires = min(now + timedelta(seconds=30), binding.readiness_fresh_until) if authorized else now + timedelta(seconds=1)
        identity = canonical_hash({"principal_id": self.principal_id, "requirement": requirement.requirement_ref,
            "binding": binding.provider_binding_ref, "authorized_at": now.isoformat(), "authorized": authorized})
        return SecretPurposeAuthorization("native-secret-authority:" + identity,
            requirement.requirement_ref, requirement.purpose_id, requirement.owner_scope,
            binding.provider_binding_ref, binding.provider_id, binding.provider_version,
            binding.configuration.configuration_snapshot_ref, binding.configuration.configuration_revision,
            binding.configuration_fingerprint, requirement.allowed_operation, requirement.data_egress_ceiling,
            requirement.secret_reference_type, reference,
            SecretAuthorizationDecision.AUTHORIZED if authorized else SecretAuthorizationDecision.DENIED,
            "native-secret-decision:" + identity, now, expires)
