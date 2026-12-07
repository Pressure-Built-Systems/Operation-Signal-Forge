# Copyright 2026 Operation Signal Forge contributors
# Licensed under the Apache License, Version 2.0
"""
WP-3.6.6 Blocker #4 — Phase B Event Store persistence adapter (isolated engineering).

In-memory dual-region implementation of the Phase A EventStore Protocol.

Durability profile (declared, non-production):
  - Profile id: osf.eventstore.memory.dualregion/v1
  - CONFIRMED requires durable commitment in BOTH primary and recovery regions
    (owner-approved Phase B two-region commitment; RPO = 0 simulated).
  - When recovery-region commitment cannot be established, write availability
    is sacrificed: result is FAILED or UNCERTAIN — never a false CONFIRMED.
  - This adapter is an engineering test harness. It does NOT claim production
    durability, geographic independence, or L3 conformance.

Identity: verification_event_id only (never operation_id).
Equality: D5.3 CME (osf.cme.jcs v1) via TrustedEvidenceView operands.
Conflict reason: verification_event_payload_conflict (FailureClass.MISMATCHED mapping
is owner-approved; this adapter surfaces the reason string only).

Remediation notes (B4-RM-001/002/003/004):
  - Resolve-before-retry enforced via unresolved-uncertain state gate on persist.
  - Both regional records inspected before same-ID confirmation or write.
  - Thread lock protects check-then-commit sequence for concurrent same-ID safety.
  - B4-RM-004 LIMITATION: _unresolved_uncertain is process-local in-memory state.
    It does NOT survive adapter reconstruction / process restart. A future durable
    adapter MUST persist unresolved-uncertain bookkeeping (or equivalent) so that
    resolve-before-retry remains enforced across process boundaries. This harness
    deliberately does not introduce a database or file-backed uncertainty ledger.

No coupling to AuditPort. No new FailureClass members. No Phase A interface redesign.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from threading import RLock
from typing import Dict, Optional, Tuple

from identity_runtime.zk_abstraction.cme_jcs import (
    PROFILE_IDENTIFIER,
    PROFILE_VERSION,
    CmeOutcome,
    ProfileContext,
    cme,
)
from identity_runtime.zk_abstraction.event_store import (
    EventStorePersistOutcome,
    EventStorePersistRequest,
    EventStorePersistResult,
    EventStoreResolveOutcome,
    EventStoreResolveResult,
    TrustedEvidenceView,
)

# Stable reason codes (Rev 0.3 §13)
REASON_PAYLOAD_CONFLICT = "verification_event_payload_conflict"
REASON_DURABILITY_COMMIT_FAILED = "durability_commit_failed"
REASON_RECOVERY_REGION_UNAVAILABLE = "recovery_region_unavailable"
REASON_PRIMARY_REGION_UNAVAILABLE = "primary_region_unavailable"
REASON_INDETERMINATE_COMPARISON = "payload_comparison_indeterminate"
REASON_UNTRUSTED_EVIDENCE = "evidence_requires_trusted_view"
REASON_RESOLVE_REQUIRED = "resolve_required_before_retry"
REASON_REGIONAL_DIVERGENCE = "regional_evidence_divergence"

DURABILITY_PROFILE_ID = "osf.eventstore.memory.dualregion/v1"

# Caller-supplied profile context for all CME comparisons
_P = ProfileContext(PROFILE_IDENTIFIER, PROFILE_VERSION)


class RegionFault(str, Enum):
    """Injectable fault mode for controlled testing of uncertain / availability paths."""

    NONE = "none"
    PRIMARY_UNAVAILABLE = "primary_unavailable"
    RECOVERY_UNAVAILABLE = "recovery_unavailable"
    BOTH_UNAVAILABLE = "both_unavailable"
    # Simulate commit acknowledgement uncertainty (write may or may not have landed)
    PRIMARY_UNCERTAIN = "primary_uncertain"
    RECOVERY_UNCERTAIN = "recovery_uncertain"
    CROSS_REGION_UNCERTAIN = "cross_region_uncertain"


@dataclass
class _RegionStore:
    """Independent regional store. Keyed solely by verification_event_id."""

    name: str
    records: Dict[str, TrustedEvidenceView] = field(default_factory=dict)
    available: bool = True
    last_write_uncertain: bool = False

    def get(self, event_id: str) -> Optional[TrustedEvidenceView]:
        if not self.available:
            return None  # caller must interpret via availability flags
        return self.records.get(event_id)

    def put(self, event_id: str, evidence: TrustedEvidenceView) -> None:
        self.records[event_id] = evidence

    def contains(self, event_id: str) -> bool:
        return event_id in self.records


class InMemoryDualRegionEventStore:
    """
    Phase B Event Store adapter implementing the Phase A EventStore Protocol.

    Behavioral contracts implemented:
      - Accept only trusted sealed evidence (Phase A request boundary)
      - verification_event_id is the sole identity
      - Same-ID identical payload → idempotent CONFIRMED (no second event, no
        timestamp change)
      - Same-ID different payload → FAILED + verification_event_payload_conflict;
        original preserved
      - Malformed / indeterminate CME comparison → FAILED (fail-closed; never
        treated as equality)
      - UNCERTAIN requires resolve of original id before any retry semantics
        (B4-RM-001: enforced by unresolved-uncertain gate within process lifetime;
         B4-RM-004: gate is process-local and does not survive reconstruction)
      - Dual-region durability: CONFIRMED only when both regions commit
      - Regional divergence detected and fail-closed; no silent overwrite
        (B4-RM-002)
      - Concurrent same-ID persistence serialized (B4-RM-003)
      - Adapter reconstruction with supplied regional evidence can preserve
        the original event ID, timestamp, and sealed evidence when that evidence
        is available. This in-memory harness does not demonstrate durable
        process-restart recovery, and process-local unresolved-uncertainty
        bookkeeping does not survive adapter reconstruction

    Not implemented / out of scope:
      - Real network, real geographic regions, production durability claims
      - AuditPort coupling, Matrix authorization, Consume Ledger, freshness/replay
      - New FailureClass members
    """

    def __init__(self) -> None:
        self._primary = _RegionStore(name="primary")
        self._recovery = _RegionStore(name="recovery")
        self._fault: RegionFault = RegionFault.NONE
        # B4-RM-001: ids that returned UNCERTAIN and have not yet been resolved
        self._unresolved_uncertain: set[str] = set()
        # B4-RM-003: serialize check-then-commit for same-ID safety
        self._lock = RLock()

    # ------------------------------------------------------------------
    # Test / engineering control surface (not part of EventStore Protocol)
    # ------------------------------------------------------------------

    @property
    def durability_profile_id(self) -> str:
        return DURABILITY_PROFILE_ID

    def set_fault(self, fault: RegionFault) -> None:
        """Inject regional availability / uncertainty faults for tests."""
        self._fault = fault
        self._apply_fault_flags()

    def clear_fault(self) -> None:
        self._fault = RegionFault.NONE
        self._apply_fault_flags()

    def _apply_fault_flags(self) -> None:
        f = self._fault
        self._primary.available = f not in (
            RegionFault.PRIMARY_UNAVAILABLE,
            RegionFault.BOTH_UNAVAILABLE,
        )
        self._recovery.available = f not in (
            RegionFault.RECOVERY_UNAVAILABLE,
            RegionFault.BOTH_UNAVAILABLE,
        )
        self._primary.last_write_uncertain = f in (
            RegionFault.PRIMARY_UNCERTAIN,
            RegionFault.CROSS_REGION_UNCERTAIN,
        )
        self._recovery.last_write_uncertain = f in (
            RegionFault.RECOVERY_UNCERTAIN,
            RegionFault.CROSS_REGION_UNCERTAIN,
        )

    def primary_contains(self, event_id: str) -> bool:
        return self._primary.contains(event_id)

    def recovery_contains(self, event_id: str) -> bool:
        return self._recovery.contains(event_id)

    def primary_get(self, event_id: str) -> Optional[TrustedEvidenceView]:
        """Direct regional read for test inspection (bypasses availability gate)."""
        return self._primary.records.get(event_id)

    def recovery_get(self, event_id: str) -> Optional[TrustedEvidenceView]:
        """Direct regional read for test inspection (bypasses availability gate)."""
        return self._recovery.records.get(event_id)

    def was_uncertain(self, event_id: str) -> bool:
        return event_id in self._unresolved_uncertain

    def is_unresolved_uncertain(self, event_id: str) -> bool:
        return event_id in self._unresolved_uncertain

    # ------------------------------------------------------------------
    # EventStore Protocol
    # ------------------------------------------------------------------

    def persist(self, request: EventStorePersistRequest) -> EventStorePersistOutcome:
        """
        Attempt durable retention of trusted sealed evidence.

        Preconditions enforced by EventStorePersistRequest:
          - evidence is TrustedEvidenceView with is_trusted_view
          - verification_event_id non-empty

        B4-RM-001: if this event_id is in unresolved-uncertain state, reject
        until resolve() has cleared it.
        B4-RM-002: inspect both regional records before same-ID decisions.
        B4-RM-003: entire decision+commit sequence is locked.
        """
        with self._lock:
            evidence = request.evidence
            event_id = request.verification_event_id

            # B4-RM-001: enforce resolve-before-retry
            if event_id in self._unresolved_uncertain:
                return EventStorePersistOutcome(
                    result=EventStorePersistResult.FAILED,
                    reason=REASON_RESOLVE_REQUIRED,
                )

            # Regional availability gates
            if not self._primary.available and not self._recovery.available:
                return EventStorePersistOutcome(
                    result=EventStorePersistResult.FAILED,
                    reason=REASON_PRIMARY_REGION_UNAVAILABLE,
                )

            # B4-RM-002: inspect both regions
            primary_hit, recovery_hit = self._inspect_both(event_id)

            # Case: both regions have evidence
            if primary_hit is not None and recovery_hit is not None:
                regional_cmp = cme(_P, primary_hit, recovery_hit)
                if regional_cmp is CmeOutcome.EQUAL:
                    # Regions agree — compare incoming against authoritative
                    return self._same_id_decision(event_id, evidence, primary_hit)
                if regional_cmp is CmeOutcome.NOT_EQUAL:
                    # Divergence: fail closed, preserve both records, no overwrite
                    return EventStorePersistOutcome(
                        result=EventStorePersistResult.FAILED,
                        reason=REASON_REGIONAL_DIVERGENCE,
                    )
                # Indeterminate regional comparison — fail closed
                return EventStorePersistOutcome(
                    result=EventStorePersistResult.FAILED,
                    reason=REASON_INDETERMINATE_COMPARISON,
                )

            # Case: only primary has evidence
            if primary_hit is not None:
                return self._same_id_decision(event_id, evidence, primary_hit)

            # Case: only recovery has evidence
            if recovery_hit is not None:
                return self._same_id_decision(event_id, evidence, recovery_hit)

            # Case: both absent — new event id
            return self._commit_or_confirm(event_id, evidence, idempotent=False)

    def resolve(self, verification_event_id: str) -> EventStoreResolveOutcome:
        """
        Look up stored evidence by verification_event_id.

        B4-RM-001 / B4-RM-005A: only FOUND_VALID and trustworthy NOT_FOUND clear
        the unresolved-uncertain gate. FOUND_INVALID is terminal for the uncertain
        episode and MUST NOT clear the gate (subsequent persist fails closed with
        resolve_required). UNAVAILABLE / LOOKUP_UNCERTAIN also retain the gate.
        Clearing the gate does not itself authorize confirmation; persist still
        applies CME equality and durability rules.
        """
        with self._lock:
            if not verification_event_id or not str(verification_event_id).strip():
                return EventStoreResolveOutcome(
                    result=EventStoreResolveResult.NOT_FOUND,
                    evidence=None,
                    reason="empty_verification_event_id",
                )

            primary_up = self._primary.available
            recovery_up = self._recovery.available

            if not primary_up and not recovery_up:
                # Do NOT clear unresolved-uncertain: resolution did not succeed
                return EventStoreResolveOutcome(
                    result=EventStoreResolveResult.UNAVAILABLE,
                    evidence=None,
                    reason=REASON_PRIMARY_REGION_UNAVAILABLE,
                )

            primary_hit = self._primary.get(verification_event_id) if primary_up else None
            recovery_hit = self._recovery.get(verification_event_id) if recovery_up else None

            outcome: EventStoreResolveOutcome

            if primary_hit is not None and recovery_hit is not None:
                cmp = cme(_P, primary_hit, recovery_hit)
                if cmp is CmeOutcome.EQUAL:
                    outcome = EventStoreResolveOutcome(
                        result=EventStoreResolveResult.FOUND_VALID,
                        evidence=primary_hit,
                    )
                else:
                    outcome = EventStoreResolveOutcome(
                        result=EventStoreResolveResult.FOUND_INVALID,
                        evidence=primary_hit,
                        reason=REASON_REGIONAL_DIVERGENCE,
                    )
            elif primary_hit is not None:
                outcome = EventStoreResolveOutcome(
                    result=EventStoreResolveResult.FOUND_VALID,
                    evidence=primary_hit,
                )
            elif recovery_hit is not None:
                outcome = EventStoreResolveOutcome(
                    result=EventStoreResolveResult.FOUND_VALID,
                    evidence=recovery_hit,
                )
            elif primary_up and recovery_up:
                # Both reachable and both empty → trustworthy absence
                outcome = EventStoreResolveOutcome(
                    result=EventStoreResolveResult.NOT_FOUND,
                    evidence=None,
                )
            else:
                # Partial availability, no hit → cannot establish absence
                outcome = EventStoreResolveOutcome(
                    result=EventStoreResolveResult.LOOKUP_UNCERTAIN,
                    evidence=None,
                    reason="partial_region_availability",
                )

            # B4-RM-001 / B4-RM-005A: clear unresolved-uncertain only for
            # FOUND_VALID and trustworthy NOT_FOUND. FOUND_INVALID is terminal
            # and retains the gate. UNAVAILABLE / LOOKUP_UNCERTAIN retain the gate.
            if outcome.result in (
                EventStoreResolveResult.FOUND_VALID,
                EventStoreResolveResult.NOT_FOUND,
            ):
                self._unresolved_uncertain.discard(verification_event_id)

            return outcome

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _inspect_both(
        self, event_id: str
    ) -> Tuple[Optional[TrustedEvidenceView], Optional[TrustedEvidenceView]]:
        """Return (primary_hit, recovery_hit) respecting availability flags."""
        primary_hit = self._primary.get(event_id) if self._primary.available else None
        recovery_hit = self._recovery.get(event_id) if self._recovery.available else None
        return primary_hit, recovery_hit

    def _same_id_decision(
        self,
        event_id: str,
        incoming: TrustedEvidenceView,
        existing: TrustedEvidenceView,
    ) -> EventStorePersistOutcome:
        """Compare incoming against existing authoritative evidence for same ID."""
        comparison = cme(_P, incoming, existing)
        if comparison is CmeOutcome.EQUAL:
            return self._commit_or_confirm(event_id, existing, idempotent=True)
        if comparison is CmeOutcome.NOT_EQUAL:
            return EventStorePersistOutcome(
                result=EventStorePersistResult.FAILED,
                reason=REASON_PAYLOAD_CONFLICT,
            )
        return EventStorePersistOutcome(
            result=EventStorePersistResult.FAILED,
            reason=REASON_INDETERMINATE_COMPARISON,
        )

    def _commit_or_confirm(
        self,
        event_id: str,
        evidence: TrustedEvidenceView,
        *,
        idempotent: bool,
    ) -> EventStorePersistOutcome:
        """
        Dual-region durability commit.

        CONFIRMED only when both regions successfully hold the evidence.
        If recovery cannot commit, sacrifice write availability (FAILED /
        UNCERTAIN) rather than return a false CONFIRMED.

        B4-RM-007/008: if any regional write may have landed under uncertain
        acknowledgement, the outcome MUST be UNCERTAIN and the unresolved
        gate MUST be set — even when the peer region is unavailable or a
        later regional conflict is detected. A definite FAILED is returned
        only when no unresolved commit ambiguity remains.

        For idempotent confirmation of already-held equal evidence, still
        require both regions to hold the evidence under the durability profile.
        Does not overwrite divergent regional content (caller already gated).
        """
        primary_ok = False
        recovery_ok = False
        uncertain = False
        primary_unavailable = not self._primary.available
        recovery_unavailable = not self._recovery.available

        def _safe_put(region: _RegionStore) -> Optional[str]:
            """Write evidence if absent. Return conflict reason if present and unequal.
            Never overwrites unequal existing evidence.
            """
            if event_id not in region.records:
                region.put(event_id, evidence)
                return None
            existing = region.records[event_id]
            if cme(_P, existing, evidence) is not CmeOutcome.EQUAL:
                return REASON_PAYLOAD_CONFLICT
            return None

        def _after_uncertain_conflict() -> EventStorePersistOutcome:
            """B4-RM-008: once an uncertain write may have landed, preserve gate."""
            self._unresolved_uncertain.add(event_id)
            return EventStorePersistOutcome(
                result=EventStorePersistResult.UNCERTAIN,
                reason="cross_region_commit_uncertain",
            )

        def _attempt_primary() -> Optional[EventStorePersistOutcome]:
            nonlocal primary_ok, uncertain
            if primary_unavailable:
                return None
            if self._primary.last_write_uncertain:
                if not idempotent or event_id not in self._primary.records:
                    conflict = _safe_put(self._primary)
                    if conflict is not None:
                        if uncertain:
                            return _after_uncertain_conflict()
                        return EventStorePersistOutcome(
                            result=EventStorePersistResult.FAILED,
                            reason=conflict,
                        )
                uncertain = True
            else:
                conflict = _safe_put(self._primary)
                if conflict is not None:
                    if uncertain:
                        return _after_uncertain_conflict()
                    return EventStorePersistOutcome(
                        result=EventStorePersistResult.FAILED,
                        reason=conflict,
                    )
                primary_ok = True
            return None

        def _attempt_recovery() -> Optional[EventStorePersistOutcome]:
            nonlocal recovery_ok, uncertain
            if recovery_unavailable:
                return None
            if self._recovery.last_write_uncertain:
                if not idempotent or event_id not in self._recovery.records:
                    conflict = _safe_put(self._recovery)
                    if conflict is not None:
                        if uncertain:
                            return _after_uncertain_conflict()
                        return EventStorePersistOutcome(
                            result=EventStorePersistResult.FAILED,
                            reason=conflict,
                        )
                uncertain = True
            else:
                conflict = _safe_put(self._recovery)
                if conflict is not None:
                    if uncertain:
                        return _after_uncertain_conflict()
                    return EventStorePersistOutcome(
                        result=EventStorePersistResult.FAILED,
                        reason=conflict,
                    )
                recovery_ok = True
            return None

        # B4-RM-008: when only recovery is uncertain, attempt recovery first so a
        # subsequent primary conflict cannot erase a landed uncertain write.
        # Otherwise primary-first (existing dual-region order).
        recovery_uncertain_first = (
            not recovery_unavailable
            and self._recovery.last_write_uncertain
            and (primary_unavailable or not self._primary.last_write_uncertain)
        )
        if recovery_uncertain_first:
            early = _attempt_recovery()
            if early is not None:
                return early
            early = _attempt_primary()
            if early is not None:
                return early
        else:
            early = _attempt_primary()
            if early is not None:
                return early
            early = _attempt_recovery()
            if early is not None:
                return early

        # B4-RM-007: any uncertain regional write preserves unresolved state
        if uncertain:
            self._unresolved_uncertain.add(event_id)
            return EventStorePersistOutcome(
                result=EventStorePersistResult.UNCERTAIN,
                reason="cross_region_commit_uncertain",
            )

        if primary_ok and recovery_ok:
            self._unresolved_uncertain.discard(event_id)
            return EventStorePersistOutcome(
                result=EventStorePersistResult.CONFIRMED,
                reason="" if not idempotent else "idempotent_confirmation",
            )

        # No uncertain write landed — definite unavailability / durability failure
        if primary_unavailable and recovery_unavailable:
            return EventStorePersistOutcome(
                result=EventStorePersistResult.FAILED,
                reason=REASON_PRIMARY_REGION_UNAVAILABLE,
            )
        if primary_unavailable:
            return EventStorePersistOutcome(
                result=EventStorePersistResult.FAILED,
                reason=REASON_PRIMARY_REGION_UNAVAILABLE,
            )
        if recovery_unavailable:
            return EventStorePersistOutcome(
                result=EventStorePersistResult.FAILED,
                reason=REASON_RECOVERY_REGION_UNAVAILABLE,
            )

        return EventStorePersistOutcome(
            result=EventStorePersistResult.FAILED,
            reason=REASON_DURABILITY_COMMIT_FAILED,
        )
