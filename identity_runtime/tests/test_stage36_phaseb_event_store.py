# Copyright 2026 Operation Signal Forge contributors
# Licensed under the Apache License, Version 2.0
"""
WP-3.6.6 Blocker #4 — Phase B Event Store behavioral tests.

Covers:
  - Persistence and identity (first write, idempotent retry, payload conflict)
  - verification_event_id as sole identity (not operation_id)
  - D5.3 CME equality / inequality / indeterminate
  - UNCERTAIN → resolve state machine (all five resolution outcomes)
  - No blind retry before resolution
  - Adapter reconstruction with supplied regional state (simulated recovery only)
  - Dual-region durability (both commit, recovery fail, uncertain)
  - Original evidence never overwritten on conflict

Does NOT claim production durability, L3 verification, or Blocker #4 closure.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from identity_runtime.zk_abstraction.adapters.event_store_memory import (
    DURABILITY_PROFILE_ID,
    REASON_PAYLOAD_CONFLICT,
    REASON_RECOVERY_REGION_UNAVAILABLE,
    InMemoryDualRegionEventStore,
    RegionFault,
)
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
    EventStoreResolveResult,
    TrustedEvidenceView,
)
from identity_runtime.zk_abstraction.identity import IdentityTuple
from identity_runtime.zk_abstraction.verification_event_seal import (
    APPROVED_INTEGRITY_MATERIAL,
    RECORD_SCHEMA_VERSION,
    seal_verification_event,
)


def _clock() -> datetime:
    return datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)


def _identity(**overrides: str) -> IdentityTuple:
    base = dict(
        protocol_id="proto",
        protocol_version="1",
        scheme_id="scheme",
        scheme_version="1",
        policy_version="pol-1",
    )
    base.update(overrides)
    return IdentityTuple(**base)


class _FakeResult:
    def __init__(self, accepted: bool, status_code: str, identity_tuple: IdentityTuple):
        self.accepted = accepted
        self.status_code = status_code
        self.identity_tuple = identity_tuple


def _genuine_view(**id_overrides: str) -> TrustedEvidenceView:
    sealed = seal_verification_event(
        _FakeResult(True, "OK", _identity(**id_overrides)),
        recording_boundary_id="boundary-1",
        finalization_clock=_clock,
    )
    assert sealed.is_trusted_sealed and sealed.record is not None
    view = TrustedEvidenceView.from_trusted_sealed(sealed)
    assert view.is_trusted_view
    return view


def _genuine_view_pair(**id_overrides: str) -> tuple[TrustedEvidenceView, TrustedEvidenceView]:
    sealed = seal_verification_event(
        _FakeResult(True, "OK", _identity(**id_overrides)),
        recording_boundary_id="boundary-1",
        finalization_clock=_clock,
    )
    assert sealed.is_trusted_sealed and sealed.record is not None
    a = TrustedEvidenceView.from_trusted_sealed(sealed)
    b = TrustedEvidenceView.from_trusted_sealed(sealed)
    return a, b


P = ProfileContext(PROFILE_IDENTIFIER, PROFILE_VERSION)


# ---------------------------------------------------------------------------
# Persistence and identity
# ---------------------------------------------------------------------------


class TestPersistenceAndIdentity(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_first_persistence_confirmed(self) -> None:
        view = _genuine_view()
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        self.assertTrue(self.store.primary_contains(view.verification_event_id))
        self.assertTrue(self.store.recovery_contains(view.verification_event_id))

    def test_idempotent_retry_identical_evidence(self) -> None:
        a, b = _genuine_view_pair()
        first = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(first.result, EventStorePersistResult.CONFIRMED)
        # Same sealed payload, same id
        second = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(second.result, EventStorePersistResult.CONFIRMED)
        self.assertEqual(second.reason, "idempotent_confirmation")
        # Still only one logical event in each region
        self.assertTrue(self.store.primary_contains(a.verification_event_id))
        # Original finalization timestamp preserved
        resolved = self.store.resolve(a.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        assert resolved.evidence is not None
        self.assertEqual(
            resolved.evidence.verification_finalized_at,
            a.verification_finalized_at,
        )

    def test_same_id_different_payload_conflict(self) -> None:
        a = _genuine_view(protocol_id="proto-a")
        # Force same verification_event_id onto a different payload via setattr
        # (sealer mints unique ids; adversarial same-id different payload)
        b = _genuine_view(protocol_id="proto-b")
        object.__setattr__(b, "verification_event_id", a.verification_event_id)
        first = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(first.result, EventStorePersistResult.CONFIRMED)
        conflict = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(conflict.result, EventStorePersistResult.FAILED)
        self.assertEqual(conflict.reason, REASON_PAYLOAD_CONFLICT)
        # Original never overwritten
        resolved = self.store.resolve(a.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        assert resolved.evidence is not None
        self.assertEqual(resolved.evidence.protocol_id, "proto-a")

    def test_operation_id_not_used_as_identity(self) -> None:
        """Event Store keys solely by verification_event_id; no operation_id field."""
        view = _genuine_view()
        self.assertTrue(hasattr(view, "verification_event_id"))
        self.assertFalse(hasattr(view, "operation_id"))
        req = EventStorePersistRequest(evidence=view)
        self.assertEqual(req.verification_event_id, view.verification_event_id)
        # Persist succeeds using verification_event_id only
        out = self.store.persist(req)
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)

    def test_durability_profile_declared(self) -> None:
        self.assertEqual(
            self.store.durability_profile_id,
            DURABILITY_PROFILE_ID,
        )


# ---------------------------------------------------------------------------
# Comparison (D5.3 CME)
# ---------------------------------------------------------------------------


class TestComparison(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_jcs_equality_semantically_identical(self) -> None:
        a, b = _genuine_view_pair()
        self.assertEqual(cme(P, a, b), CmeOutcome.EQUAL)
        self.store.persist(EventStorePersistRequest(evidence=a))
        out = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)

    def test_integrity_relevant_value_difference(self) -> None:
        a = _genuine_view(protocol_id="alpha")
        b = _genuine_view(protocol_id="beta")
        object.__setattr__(b, "verification_event_id", a.verification_event_id)
        self.assertEqual(cme(P, a, b), CmeOutcome.NOT_EQUAL)
        self.store.persist(EventStorePersistRequest(evidence=a))
        out = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_PAYLOAD_CONFLICT)

    def test_malformed_comparison_inputs_fail_closed(self) -> None:
        """Indeterminate CME must not produce equality / CONFIRMED."""
        a = _genuine_view()
        self.store.persist(EventStorePersistRequest(evidence=a))
        # Inject rogue attribute so CME returns INDETERMINATE
        malformed = _genuine_view()
        object.__setattr__(malformed, "verification_event_id", a.verification_event_id)
        object.__setattr__(malformed, "rogue_dyn", "x")
        self.assertEqual(cme(P, malformed, a), CmeOutcome.INDETERMINATE)
        out = self.store.persist(EventStorePersistRequest(evidence=malformed))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertIn("indeterminate", out.reason)

    def test_hash_equality_insufficient(self) -> None:
        """Hash equality alone must not establish payload equality (D5.3 rule)."""
        a = _genuine_view(protocol_id="a")
        b = _genuine_view(protocol_id="b")
        object.__setattr__(b, "verification_event_id", a.verification_event_id)
        # Even if a hypothetical hash matched, CME must drive the decision
        self.assertEqual(cme(P, a, b), CmeOutcome.NOT_EQUAL)
        self.store.persist(EventStorePersistRequest(evidence=a))
        out = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)


# ---------------------------------------------------------------------------
# Uncertain outcomes and resolution state machine
# ---------------------------------------------------------------------------


class TestUncertainResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_uncertain_then_found_valid(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(self.store.was_uncertain(view.verification_event_id))
        # Clear fault so resolve can see the landed writes
        self.store.clear_fault()
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        assert resolved.evidence is not None
        # Exact payload match → may treat as confirmed under durability profile
        self.assertEqual(cme(P, resolved.evidence, view), CmeOutcome.EQUAL)
        # Retry after resolution with identical evidence → idempotent CONFIRMED
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.CONFIRMED)

    def test_uncertain_then_trustworthy_not_found(self) -> None:
        """Simulate uncertain write that did not land; both regions empty + up."""
        view = _genuine_view()
        # Force uncertain without actually writing by using a transient fault path:
        # write under uncertain, then manually clear both regions to simulate
        # a write that never became durable.
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        # Simulate non-landing: wipe both region stores
        self.store._primary.records.clear()
        self.store._recovery.records.clear()
        self.store.clear_fault()
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.NOT_FOUND)
        # NOT_FOUND is actionable: retry of original payload is a new first write
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.CONFIRMED)

    def test_uncertain_then_found_invalid_no_retry(self) -> None:
        """B4-RM-005A: FOUND_INVALID retains gate; persist blocked by resolve_required."""
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        a = _genuine_view(protocol_id="orig")
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=a))
        # Corrupt primary relative to recovery to force FOUND_INVALID on resolve
        corrupt = _genuine_view(protocol_id="corrupt")
        object.__setattr__(corrupt, "verification_event_id", a.verification_event_id)
        self.store._primary.records[a.verification_event_id] = corrupt
        self.store.clear_fault()
        resolved = self.store.resolve(a.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_INVALID)
        # Gate retained — subsequent persist rejected by unresolved-uncertain gate
        # (not merely by regional-divergence check)
        self.assertTrue(self.store.is_unresolved_uncertain(a.verification_event_id))
        retry = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)
        # Neither regional record overwritten
        self.assertEqual(
            self.store.primary_get(a.verification_event_id).protocol_id, "corrupt"
        )
        self.assertEqual(
            self.store.recovery_get(a.verification_event_id).protocol_id, "orig"
        )

    def test_uncertain_then_unavailable(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        self.store.set_fault(RegionFault.BOTH_UNAVAILABLE)
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.UNAVAILABLE)
        # UNAVAILABLE must not authorize retry
        # (persist will also fail under this fault)
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)

    def test_uncertain_then_lookup_uncertain(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        # Wipe records and leave only partial availability → LOOKUP_UNCERTAIN
        self.store._primary.records.clear()
        self.store._recovery.records.clear()
        self.store.set_fault(RegionFault.RECOVERY_UNAVAILABLE)
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.LOOKUP_UNCERTAIN)
        # LOOKUP_UNCERTAIN must not authorize retry as confirmed

    def test_no_blind_retry_before_resolution(self) -> None:
        """B4-RM-001: after UNCERTAIN, persist is rejected until resolve."""
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        first = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(first.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(self.store.is_unresolved_uncertain(view.verification_event_id))
        # Premature retry without resolve → FAILED (resolve required), even if fault cleared
        self.store.clear_fault()
        premature = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(premature.result, EventStorePersistResult.FAILED)
        self.assertEqual(premature.reason, REASON_RESOLVE_REQUIRED)


# ---------------------------------------------------------------------------
# Adapter reconstruction (simulated recovery; not durable process restart)
# ---------------------------------------------------------------------------


class TestAdapterReconstructionRecovery(unittest.TestCase):
    """
    Adapter reconstruction tests using supplied in-memory regional dictionaries.

    These tests demonstrate simulated recovery / adapter reconstruction only.
    They do NOT demonstrate durable process-restart recovery. Regional evidence
    supplied to a new adapter is distinct from process-local uncertainty
    bookkeeping (see B4-RM-004 / TestReconstructionUncertaintyBoundary).
    """

    def test_adapter_reconstruction_with_supplied_regional_evidence(self) -> None:
        store1 = InMemoryDualRegionEventStore()
        view = _genuine_view()
        out = store1.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        event_id = view.verification_event_id
        ts = view.verification_finalized_at

        # Simulated recovery: new adapter instance seeded from in-memory
        # regional dictionaries (not a durable process-restart demonstration).
        store2 = InMemoryDualRegionEventStore()
        store2._primary.records = dict(store1._primary.records)
        store2._recovery.records = dict(store1._recovery.records)
        # Uncertainty bookkeeping is process-local and starts empty
        self.assertEqual(len(store2._unresolved_uncertain), 0)

        resolved = store2.resolve(event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        assert resolved.evidence is not None
        self.assertEqual(resolved.evidence.verification_event_id, event_id)
        self.assertEqual(resolved.evidence.verification_finalized_at, ts)
        self.assertEqual(cme(P, resolved.evidence, view), CmeOutcome.EQUAL)

    def test_reconstruction_with_empty_regions_not_found(self) -> None:
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.persist(EventStorePersistRequest(evidence=view))
        # Simulated loss of both regional dictionaries
        store._primary.records.clear()
        store._recovery.records.clear()
        resolved = store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.NOT_FOUND)
        # A newly sealed event is a distinct event, not recovery of the prior one
        new_view = _genuine_view()
        self.assertNotEqual(new_view.verification_event_id, view.verification_event_id)
        self.assertIsNot(new_view, view)

    def test_resolve_preserves_id_and_timestamp(self) -> None:
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.persist(EventStorePersistRequest(evidence=view))
        resolved = store.resolve(view.verification_event_id)
        assert resolved.evidence is not None
        self.assertEqual(resolved.evidence.verification_event_id, view.verification_event_id)
        self.assertEqual(
            resolved.evidence.verification_finalized_at,
            view.verification_finalized_at,
        )


# ---------------------------------------------------------------------------
# Durability behavior
# ---------------------------------------------------------------------------


class TestDurability(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_primary_and_recovery_commit_succeed(self) -> None:
        view = _genuine_view()
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        self.assertTrue(self.store.primary_contains(view.verification_event_id))
        self.assertTrue(self.store.recovery_contains(view.verification_event_id))

    def test_primary_succeeds_recovery_fails_no_confirmed(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.RECOVERY_UNAVAILABLE)
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_RECOVERY_REGION_UNAVAILABLE)
        # Must not return CONFIRMED when recovery commitment fails
        self.assertNotEqual(out.result, EventStorePersistResult.CONFIRMED)

    def test_recovery_commitment_uncertain(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.RECOVERY_UNCERTAIN)
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)

    def test_no_false_confirmed_when_durability_unmet(self) -> None:
        view = _genuine_view()
        for fault in (
            RegionFault.RECOVERY_UNAVAILABLE,
            RegionFault.PRIMARY_UNAVAILABLE,
            RegionFault.BOTH_UNAVAILABLE,
            RegionFault.CROSS_REGION_UNCERTAIN,
        ):
            store = InMemoryDualRegionEventStore()
            store.set_fault(fault)
            out = store.persist(EventStorePersistRequest(evidence=view))
            self.assertNotEqual(
                out.result,
                EventStorePersistResult.CONFIRMED,
                msg=f"false CONFIRMED under fault {fault}",
            )

    def test_recovery_preserves_original_evidence_under_conflict(self) -> None:
        a = _genuine_view(protocol_id="keep-me")
        self.store.persist(EventStorePersistRequest(evidence=a))
        b = _genuine_view(protocol_id="attacker")
        object.__setattr__(b, "verification_event_id", a.verification_event_id)
        conflict = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(conflict.result, EventStorePersistResult.FAILED)
        self.assertEqual(conflict.reason, REASON_PAYLOAD_CONFLICT)
        # Both regions still hold original
        resolved = self.store.resolve(a.verification_event_id)
        assert resolved.evidence is not None
        self.assertEqual(resolved.evidence.protocol_id, "keep-me")
        self.assertEqual(
            resolved.evidence.verification_finalized_at,
            a.verification_finalized_at,
        )


# ---------------------------------------------------------------------------
# Request boundary regression
# ---------------------------------------------------------------------------


class TestRequestBoundary(unittest.TestCase):
    def test_untrusted_view_rejected_at_request(self) -> None:
        from identity_runtime.zk_abstraction.verification_event_seal import (
            APPROVED_INTEGRITY_MATERIAL,
            RECORD_SCHEMA_VERSION,
        )

        untrusted = TrustedEvidenceView(
            verification_event_id="ve_direct",
            verification_finalized_at="2026-12-04T12:00:00Z",
            verification_outcome="valid",
            protocol_id="proto",
            protocol_version="1",
            scheme_id="scheme",
            scheme_version="1",
            policy_version="pol-1",
            record_schema_version=RECORD_SCHEMA_VERSION,
            recording_boundary_id="boundary-1",
            integrity_material=dict(APPROVED_INTEGRITY_MATERIAL),
        )
        self.assertFalse(untrusted.is_trusted_view)
        with self.assertRaises(ValueError):
            EventStorePersistRequest(evidence=untrusted)



# ---------------------------------------------------------------------------
# B4-RM-001 — Resolve-before-retry enforcement
# ---------------------------------------------------------------------------


class TestResolveBeforeRetry(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_uncertain_then_persist_without_resolve_rejected(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        # Fault still active; persist without resolve must be rejected
        again = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(again.result, EventStorePersistResult.FAILED)
        self.assertEqual(again.reason, REASON_RESOLVE_REQUIRED)

    def test_uncertain_fault_cleared_but_no_resolve_still_rejected(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        self.store.clear_fault()
        self.assertTrue(self.store.is_unresolved_uncertain(view.verification_event_id))
        again = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(again.result, EventStorePersistResult.FAILED)
        self.assertEqual(again.reason, REASON_RESOLVE_REQUIRED)

    def test_uncertain_then_not_found_permits_retry(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        # Simulate non-landing write
        self.store._primary.records.clear()
        self.store._recovery.records.clear()
        self.store.clear_fault()
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.NOT_FOUND)
        self.assertFalse(self.store.is_unresolved_uncertain(view.verification_event_id))
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.CONFIRMED)

    def test_uncertain_then_found_valid_requires_cme_before_confirm(self) -> None:
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        self.store.clear_fault()
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        assert resolved.evidence is not None
        self.assertEqual(cme(P, resolved.evidence, view), CmeOutcome.EQUAL)
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.CONFIRMED)

    def test_uncertain_then_found_invalid_no_retry_confirm(self) -> None:
        """B4-RM-005A: FOUND_INVALID retains unresolved-uncertain gate."""
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        a = _genuine_view(protocol_id="orig")
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=a))
        corrupt = _genuine_view(protocol_id="corrupt")
        object.__setattr__(corrupt, "verification_event_id", a.verification_event_id)
        self.store._primary.records[a.verification_event_id] = corrupt
        self.store.clear_fault()
        resolved = self.store.resolve(a.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_INVALID)
        # Gate MUST remain set; persist fails closed with resolve_required
        self.assertTrue(self.store.is_unresolved_uncertain(a.verification_event_id))
        retry = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)
        # Neither regional record overwritten
        self.assertEqual(
            self.store.primary_get(a.verification_event_id).protocol_id, "corrupt"
        )
        self.assertEqual(
            self.store.recovery_get(a.verification_event_id).protocol_id, "orig"
        )

    def test_uncertain_then_unavailable_does_not_clear_gate(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        self.store.set_fault(RegionFault.BOTH_UNAVAILABLE)
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.UNAVAILABLE)
        self.assertTrue(self.store.is_unresolved_uncertain(view.verification_event_id))
        # Even after clearing availability, persist still blocked until definitive resolve
        self.store.clear_fault()
        again = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(again.result, EventStorePersistResult.FAILED)
        self.assertEqual(again.reason, REASON_RESOLVE_REQUIRED)

    def test_uncertain_then_lookup_uncertain_does_not_clear_gate(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        self.store.persist(EventStorePersistRequest(evidence=view))
        self.store._primary.records.clear()
        self.store._recovery.records.clear()
        self.store.set_fault(RegionFault.RECOVERY_UNAVAILABLE)
        resolved = self.store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.LOOKUP_UNCERTAIN)
        self.assertTrue(self.store.is_unresolved_uncertain(view.verification_event_id))
        self.store.clear_fault()
        again = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(again.result, EventStorePersistResult.FAILED)
        self.assertEqual(again.reason, REASON_RESOLVE_REQUIRED)


# ---------------------------------------------------------------------------
# B4-RM-002 — Regional divergence / no overwrite
# ---------------------------------------------------------------------------


class TestRegionalDivergence(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def _seed_divergent(self, proto_a: str = "A", proto_b: str = "B"):
        a = _genuine_view(protocol_id=proto_a)
        b = _genuine_view(protocol_id=proto_b)
        object.__setattr__(b, "verification_event_id", a.verification_event_id)
        self.store._primary.records[a.verification_event_id] = a
        self.store._recovery.records[a.verification_event_id] = b
        return a, b

    def test_primary_a_recovery_b_incoming_a(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_REGIONAL_DIVERGENCE,
        )
        a, b = self._seed_divergent()
        out = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_REGIONAL_DIVERGENCE)
        # Neither region changed
        self.assertEqual(self.store.primary_get(a.verification_event_id).protocol_id, "A")
        self.assertEqual(self.store.recovery_get(a.verification_event_id).protocol_id, "B")

    def test_primary_a_recovery_b_incoming_b(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_REGIONAL_DIVERGENCE,
        )
        a, b = self._seed_divergent()
        out = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_REGIONAL_DIVERGENCE)
        self.assertEqual(self.store.primary_get(a.verification_event_id).protocol_id, "A")
        self.assertEqual(self.store.recovery_get(a.verification_event_id).protocol_id, "B")

    def test_primary_a_recovery_absent(self) -> None:
        a = _genuine_view(protocol_id="only-primary")
        self.store._primary.records[a.verification_event_id] = a
        # Incoming equal to primary → idempotent path attempts dual-region fill
        out = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        # Recovery should now hold the same evidence (fill-in, not overwrite of divergent)
        rec = self.store.recovery_get(a.verification_event_id)
        self.assertIsNotNone(rec)
        self.assertEqual(cme(P, rec, a), CmeOutcome.EQUAL)

    def test_primary_absent_recovery_b(self) -> None:
        b = _genuine_view(protocol_id="only-recovery")
        self.store._recovery.records[b.verification_event_id] = b
        out = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        prim = self.store.primary_get(b.verification_event_id)
        self.assertIsNotNone(prim)
        self.assertEqual(cme(P, prim, b), CmeOutcome.EQUAL)

    def test_both_regions_identical_idempotent(self) -> None:
        a, b = _genuine_view_pair()
        self.store.persist(EventStorePersistRequest(evidence=a))
        out = self.store.persist(EventStorePersistRequest(evidence=b))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        self.assertEqual(out.reason, "idempotent_confirmation")
        self.assertEqual(
            self.store.primary_get(a.verification_event_id).verification_finalized_at,
            a.verification_finalized_at,
        )

    def test_one_region_unavailable_during_persistence(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RECOVERY_REGION_UNAVAILABLE,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.RECOVERY_UNAVAILABLE)
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_RECOVERY_REGION_UNAVAILABLE)
        self.assertNotEqual(out.result, EventStorePersistResult.CONFIRMED)

    def test_divergence_preserves_both_records(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_REGIONAL_DIVERGENCE,
        )
        a, b = self._seed_divergent("keep-A", "keep-B")
        eid = a.verification_event_id
        before_p = self.store.primary_get(eid)
        before_r = self.store.recovery_get(eid)
        out = self.store.persist(EventStorePersistRequest(evidence=a))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_REGIONAL_DIVERGENCE)
        after_p = self.store.primary_get(eid)
        after_r = self.store.recovery_get(eid)
        self.assertIs(after_p, before_p)
        self.assertIs(after_r, before_r)
        self.assertEqual(after_p.protocol_id, "keep-A")
        self.assertEqual(after_r.protocol_id, "keep-B")


# ---------------------------------------------------------------------------
# B4-RM-003 — Concurrent same-ID protection
# ---------------------------------------------------------------------------


class TestConcurrentSameId(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_concurrent_identical_requests(self) -> None:
        import concurrent.futures
        a, b = _genuine_view_pair()
        results = []

        def _persist(ev):
            return self.store.persist(EventStorePersistRequest(evidence=ev))

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_persist, a)
            f2 = pool.submit(_persist, b)
            results = [f1.result(), f2.result()]

        # Both must succeed as CONFIRMED (first write or idempotent)
        self.assertTrue(all(r.result == EventStorePersistResult.CONFIRMED for r in results))
        # Single authoritative payload in both regions
        prim = self.store.primary_get(a.verification_event_id)
        rec = self.store.recovery_get(a.verification_event_id)
        self.assertIsNotNone(prim)
        self.assertIsNotNone(rec)
        self.assertEqual(cme(P, prim, rec), CmeOutcome.EQUAL)
        self.assertEqual(cme(P, prim, a), CmeOutcome.EQUAL)

    def test_concurrent_different_payloads_same_id(self) -> None:
        import concurrent.futures
        a = _genuine_view(protocol_id="payload-A")
        b = _genuine_view(protocol_id="payload-B")
        object.__setattr__(b, "verification_event_id", a.verification_event_id)
        results = []

        def _persist(ev):
            return self.store.persist(EventStorePersistRequest(evidence=ev))

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_persist, a)
            f2 = pool.submit(_persist, b)
            results = [f1.result(), f2.result()]

        confirmed = [r for r in results if r.result == EventStorePersistResult.CONFIRMED]
        conflicts = [r for r in results if r.result == EventStorePersistResult.FAILED]
        # Exactly one becomes authoritative CONFIRMED; the other conflicts
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].reason, REASON_PAYLOAD_CONFLICT)
        # Both regions hold the same single authoritative payload
        prim = self.store.primary_get(a.verification_event_id)
        rec = self.store.recovery_get(a.verification_event_id)
        self.assertIsNotNone(prim)
        self.assertIsNotNone(rec)
        self.assertEqual(cme(P, prim, rec), CmeOutcome.EQUAL)
        # Authoritative payload is one of the two inputs, not a mix
        self.assertIn(
            cme(P, prim, a) if True else None,
            (CmeOutcome.EQUAL, CmeOutcome.NOT_EQUAL),
        )
        match_a = cme(P, prim, a) is CmeOutcome.EQUAL
        match_b = cme(P, prim, b) is CmeOutcome.EQUAL
        self.assertTrue(match_a ^ match_b)  # exactly one matches



# ---------------------------------------------------------------------------
# B4-RM-004 — Reconstruction uncertainty-state boundary
# ---------------------------------------------------------------------------


class TestReconstructionUncertaintyBoundary(unittest.TestCase):
    """
    Verify exact behavior of unresolved-uncertain state across adapter
    reconstruction. Distinguishes surviving regional evidence from
    process-local uncertainty bookkeeping.

    Disposition: the in-memory harness CANNOT preserve unresolved-uncertain
    across process restart. A future durable adapter must enforce that
    requirement. These tests document the observed harness behavior.
    """

    def _seed_uncertain_with_landed_writes(self):
        """Return (view, primary_records, recovery_records) after UNCERTAIN."""
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.set_fault(RegionFault.CROSS_REGION_UNCERTAIN)
        out = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(store.is_unresolved_uncertain(view.verification_event_id))
        # Surviving regional state (writes landed under uncertain fault)
        primary = dict(store._primary.records)
        recovery = dict(store._recovery.records)
        self.assertIn(view.verification_event_id, primary)
        self.assertIn(view.verification_event_id, recovery)
        return view, primary, recovery

    def _reconstruct(self, primary, recovery) -> InMemoryDualRegionEventStore:
        """Genuinely new adapter instance seeded only with regional evidence."""
        store2 = InMemoryDualRegionEventStore()
        store2._primary.records = dict(primary)
        store2._recovery.records = dict(recovery)
        # Process-local uncertainty set starts empty on new instance
        self.assertEqual(len(store2._unresolved_uncertain), 0)
        return store2

    def test_uncertain_then_reconstruction_loses_unresolved_gate(self) -> None:
        """Harness limitation: unresolved-uncertain does not survive reconstruction."""
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        store2 = self._reconstruct(primary, recovery)
        self.assertFalse(store2.is_unresolved_uncertain(view.verification_event_id))
        # Without durable uncertainty state, persist without resolve is NOT blocked
        # by the unresolved gate. Document this as the harness limitation.
        out = store2.persist(EventStorePersistRequest(evidence=view))
        # Evidence already present and equal → idempotent CONFIRMED path
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)
        self.assertEqual(out.reason, "idempotent_confirmation")

    def test_reconstruction_preserves_regional_evidence_and_identity(self) -> None:
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        store2 = self._reconstruct(primary, recovery)
        prim = store2.primary_get(view.verification_event_id)
        rec = store2.recovery_get(view.verification_event_id)
        self.assertIsNotNone(prim)
        self.assertIsNotNone(rec)
        self.assertEqual(prim.verification_event_id, view.verification_event_id)
        self.assertEqual(prim.verification_finalized_at, view.verification_finalized_at)
        self.assertEqual(cme(P, prim, view), CmeOutcome.EQUAL)
        self.assertEqual(cme(P, rec, view), CmeOutcome.EQUAL)

    def test_resolve_after_reconstruction_found_valid(self) -> None:
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        store2 = self._reconstruct(primary, recovery)
        resolved = store2.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        assert resolved.evidence is not None
        self.assertEqual(cme(P, resolved.evidence, view), CmeOutcome.EQUAL)
        # After resolve, subsequent persist is ordinary idempotent confirm
        out = store2.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)

    def test_resolve_after_reconstruction_not_found(self) -> None:
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        # Surviving state empty → trustworthy absence after restart
        store2 = self._reconstruct({}, {})
        resolved = store2.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.NOT_FOUND)
        # New first write of original evidence permitted
        out = store2.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)

    def test_resolve_after_reconstruction_found_invalid_divergence(self) -> None:
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        # Corrupt recovery relative to primary in surviving state
        corrupt = _genuine_view(protocol_id="divergent-after-restart")
        object.__setattr__(corrupt, "verification_event_id", view.verification_event_id)
        recovery = dict(recovery)
        recovery[view.verification_event_id] = corrupt
        store2 = self._reconstruct(primary, recovery)
        resolved = store2.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_INVALID)
        # Persist must not overwrite either region
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_REGIONAL_DIVERGENCE,
        )
        out = store2.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.FAILED)
        self.assertEqual(out.reason, REASON_REGIONAL_DIVERGENCE)
        self.assertEqual(
            store2.primary_get(view.verification_event_id).protocol_id,
            view.protocol_id,
        )
        self.assertEqual(
            store2.recovery_get(view.verification_event_id).protocol_id,
            "divergent-after-restart",
        )

    def test_resolve_after_reconstruction_unavailable(self) -> None:
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        store2 = self._reconstruct(primary, recovery)
        store2.set_fault(RegionFault.BOTH_UNAVAILABLE)
        resolved = store2.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.UNAVAILABLE)

    def test_resolve_after_reconstruction_lookup_uncertain(self) -> None:
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        # Empty regions + partial availability → LOOKUP_UNCERTAIN
        store2 = self._reconstruct({}, {})
        store2.set_fault(RegionFault.RECOVERY_UNAVAILABLE)
        resolved = store2.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.LOOKUP_UNCERTAIN)

    def test_harness_limitation_statement_documented(self) -> None:
        """Explicit assertion of the process-local uncertainty limitation."""
        view, primary, recovery = self._seed_uncertain_with_landed_writes()
        store2 = self._reconstruct(primary, recovery)
        # Gate is empty on new instance even though prior op was UNCERTAIN
        self.assertFalse(store2.is_unresolved_uncertain(view.verification_event_id))
        # Regional evidence survived; uncertainty bookkeeping did not
        self.assertTrue(store2.primary_contains(view.verification_event_id))
        self.assertTrue(store2.recovery_contains(view.verification_event_id))


# ---------------------------------------------------------------------------
# B4-RM-007 — Partial-commit uncertainty preservation
# ---------------------------------------------------------------------------


class TestPartialCommitUncertainty(unittest.TestCase):
    """
    B4-RM-007 / B4-GA-001: uncertain regional write + peer unavailable must
    preserve unresolved uncertainty, not downgrade to ordinary FAILED.
    """

    def setUp(self) -> None:
        self.store = InMemoryDualRegionEventStore()

    def test_primary_uncertain_recovery_unavailable_preserves_uncertainty(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        # Primary write acknowledgement uncertain; recovery unavailable
        self.store.set_fault(RegionFault.PRIMARY_UNCERTAIN)
        self.store._recovery.available = False
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(self.store.is_unresolved_uncertain(view.verification_event_id))
        # Primary may hold the landed write; recovery does not
        self.assertTrue(self.store.primary_contains(view.verification_event_id))
        # Restore availability; persist without resolve must be rejected
        self.store.clear_fault()
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)
        # Original primary evidence not overwritten
        prim = self.store.primary_get(view.verification_event_id)
        self.assertIsNotNone(prim)
        self.assertEqual(cme(P, prim, view), CmeOutcome.EQUAL)

    def test_recovery_uncertain_primary_unavailable_preserves_uncertainty(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        view = _genuine_view()
        self.store.set_fault(RegionFault.RECOVERY_UNCERTAIN)
        self.store._primary.available = False
        out = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(self.store.is_unresolved_uncertain(view.verification_event_id))
        self.assertTrue(self.store.recovery_contains(view.verification_event_id))
        self.store.clear_fault()
        retry = self.store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)
        rec = self.store.recovery_get(view.verification_event_id)
        self.assertIsNotNone(rec)
        self.assertEqual(cme(P, rec, view), CmeOutcome.EQUAL)

    def test_resolution_after_partial_uncertainty_gate_rules(self) -> None:
        """Only FOUND_VALID and trustworthy NOT_FOUND clear the gate."""
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        # --- FOUND_VALID clears ---
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.set_fault(RegionFault.PRIMARY_UNCERTAIN)
        store._recovery.available = False
        store.persist(EventStorePersistRequest(evidence=view))
        store.clear_fault()
        # Ensure recovery also holds equal evidence so resolve is FOUND_VALID
        store._recovery.records[view.verification_event_id] = store._primary.records[
            view.verification_event_id
        ]
        resolved = store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_VALID)
        self.assertFalse(store.is_unresolved_uncertain(view.verification_event_id))
        out = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)

        # --- NOT_FOUND clears ---
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.set_fault(RegionFault.PRIMARY_UNCERTAIN)
        store._recovery.available = False
        store.persist(EventStorePersistRequest(evidence=view))
        store._primary.records.clear()
        store._recovery.records.clear()
        store.clear_fault()
        resolved = store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.NOT_FOUND)
        self.assertFalse(store.is_unresolved_uncertain(view.verification_event_id))
        out = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(out.result, EventStorePersistResult.CONFIRMED)

        # --- FOUND_INVALID retains ---
        store = InMemoryDualRegionEventStore()
        view = _genuine_view(protocol_id="orig")
        store.set_fault(RegionFault.PRIMARY_UNCERTAIN)
        store._recovery.available = False
        store.persist(EventStorePersistRequest(evidence=view))
        corrupt = _genuine_view(protocol_id="corrupt")
        object.__setattr__(corrupt, "verification_event_id", view.verification_event_id)
        # Put divergent evidence in both regions so resolve sees divergence
        store._primary.records[view.verification_event_id] = view
        store._recovery.records[view.verification_event_id] = corrupt
        store.clear_fault()
        resolved = store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.FOUND_INVALID)
        self.assertTrue(store.is_unresolved_uncertain(view.verification_event_id))
        retry = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)

        # --- UNAVAILABLE retains ---
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.set_fault(RegionFault.PRIMARY_UNCERTAIN)
        store._recovery.available = False
        store.persist(EventStorePersistRequest(evidence=view))
        store.set_fault(RegionFault.BOTH_UNAVAILABLE)
        resolved = store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.UNAVAILABLE)
        self.assertTrue(store.is_unresolved_uncertain(view.verification_event_id))
        store.clear_fault()
        retry = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)

        # --- LOOKUP_UNCERTAIN retains ---
        store = InMemoryDualRegionEventStore()
        view = _genuine_view()
        store.set_fault(RegionFault.PRIMARY_UNCERTAIN)
        store._recovery.available = False
        store.persist(EventStorePersistRequest(evidence=view))
        store._primary.records.clear()
        store._recovery.records.clear()
        store.set_fault(RegionFault.RECOVERY_UNAVAILABLE)
        resolved = store.resolve(view.verification_event_id)
        self.assertEqual(resolved.result, EventStoreResolveResult.LOOKUP_UNCERTAIN)
        self.assertTrue(store.is_unresolved_uncertain(view.verification_event_id))
        store.clear_fault()
        retry = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)



# ---------------------------------------------------------------------------
# B4-RM-008 — Uncertainty preserved across post-write conflict returns
# ---------------------------------------------------------------------------


class TestPostWriteConflictUncertainty(unittest.TestCase):
    """
    After an uncertain regional write may have landed inside _commit_or_confirm,
    a peer-region conflict must not return ordinary FAILED without the gate.
    Exercises _commit_or_confirm directly so the post-write path is reached
    (persist-level same-ID inspection would otherwise short-circuit).
    """

    def test_primary_uncertain_then_recovery_conflict_preserves_uncertainty(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        store = InMemoryDualRegionEventStore()
        view = _genuine_view(protocol_id="incoming")
        other = _genuine_view(protocol_id="recovery-held")
        object.__setattr__(other, "verification_event_id", view.verification_event_id)
        # Peer already holds conflicting evidence; primary write will be uncertain
        store._recovery.records[view.verification_event_id] = other
        store._primary.last_write_uncertain = True
        store._recovery.last_write_uncertain = False
        out = store._commit_or_confirm(
            view.verification_event_id, view, idempotent=False
        )
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(store.is_unresolved_uncertain(view.verification_event_id))
        self.assertEqual(
            store.primary_get(view.verification_event_id).protocol_id, "incoming"
        )
        self.assertEqual(
            store.recovery_get(view.verification_event_id).protocol_id, "recovery-held"
        )
        # Subsequent persist blocked until resolve
        retry = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)
        self.assertEqual(
            store.recovery_get(view.verification_event_id).protocol_id, "recovery-held"
        )

    def test_recovery_uncertain_then_primary_conflict_preserves_uncertainty(self) -> None:
        from identity_runtime.zk_abstraction.adapters.event_store_memory import (
            REASON_RESOLVE_REQUIRED,
        )
        store = InMemoryDualRegionEventStore()
        view = _genuine_view(protocol_id="incoming")
        other = _genuine_view(protocol_id="primary-held")
        object.__setattr__(other, "verification_event_id", view.verification_event_id)
        store._primary.records[view.verification_event_id] = other
        store._primary.last_write_uncertain = False
        store._recovery.last_write_uncertain = True
        out = store._commit_or_confirm(
            view.verification_event_id, view, idempotent=False
        )
        self.assertEqual(out.result, EventStorePersistResult.UNCERTAIN)
        self.assertTrue(store.is_unresolved_uncertain(view.verification_event_id))
        self.assertEqual(
            store.recovery_get(view.verification_event_id).protocol_id, "incoming"
        )
        self.assertEqual(
            store.primary_get(view.verification_event_id).protocol_id, "primary-held"
        )
        retry = store.persist(EventStorePersistRequest(evidence=view))
        self.assertEqual(retry.result, EventStorePersistResult.FAILED)
        self.assertEqual(retry.reason, REASON_RESOLVE_REQUIRED)
        self.assertEqual(
            store.primary_get(view.verification_event_id).protocol_id, "primary-held"
        )


if __name__ == "__main__":
    unittest.main()
