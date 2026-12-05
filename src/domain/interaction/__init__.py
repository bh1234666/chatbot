"""Public V5 interaction domain exports."""

from .model import (
    CallbackAuthentication, CallbackAuthenticationContext, ContentCandidate,
    ContextLaneKind, ContextProjection, ContextScope, ConversationKind,
    ConversationSelector, DeliveryIntent, DeliveryStatus,
    FeedbackDecision, FeedbackRateState, InteractionHealth, InteractionPolicy,
    InteractionPolicyDecision, InteractionSpan, InteractionValidationError, PatrolClaimUnavailable,
    MailboxClassification, MessageCompositionInput, NormalizedObservation, ObservationClaim, ObservationWindow,
    ObservationPart, ObservationPartKind, PersonaLabelBinding, PolicyAction,
    PinnedChannelEndpoint, ProtectedRawPayload, ProviderAttempt, ProviderCallbackEnvelope,
    ProviderOutcome, ProviderReceipt, PublicProgressFact, RawCallbackCommand,
    ReplyDraft, ReplyDraftStatus, ReplyMentionDecision, TaskMailboxMessage, canonical_hash,
    version_pinned_identity,
)

__all__ = [name for name in (
    "CallbackAuthentication", "CallbackAuthenticationContext", "ContentCandidate",
    "ContextLaneKind", "ContextProjection", "ContextScope", "ConversationKind",
    "ConversationSelector", "DeliveryIntent", "DeliveryStatus",
    "FeedbackDecision", "FeedbackRateState", "InteractionHealth", "InteractionPolicy",
    "InteractionPolicyDecision", "InteractionSpan", "InteractionValidationError", "PatrolClaimUnavailable",
    "MailboxClassification", "MessageCompositionInput", "NormalizedObservation", "ObservationClaim", "ObservationWindow",
    "ObservationPart", "ObservationPartKind", "PersonaLabelBinding", "PolicyAction",
    "PinnedChannelEndpoint", "ProtectedRawPayload", "ProviderAttempt", "ProviderCallbackEnvelope",
    "ProviderOutcome", "ProviderReceipt", "PublicProgressFact", "RawCallbackCommand",
    "ReplyDraft", "ReplyDraftStatus", "ReplyMentionDecision", "TaskMailboxMessage", "canonical_hash",
    "version_pinned_identity",
)]
