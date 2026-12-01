# Copyright 2026 Operation Signal Forge contributors
# Licensed under the Apache License, Version 2.0
"""D5.3 CME (osf.cme.jcs v1) conformance tests — readiness plan matrix + remediation."""

from __future__ import annotations

import json
import re
import unittest
from datetime import datetime, timezone
from typing import Any, Mapping

import rfc8785

from identity_runtime.zk_abstraction.cme_jcs import (
    PROFILE_IDENTIFIER,
    PROFILE_VERSION,
    CmeOutcome,
    ProfileContext,
    canonicalize_projection,
    cme,
    cme_with_hash_guard,
    validate_profile_context,
)
from identity_runtime.zk_abstraction.event_store import TrustedEvidenceView
from identity_runtime.zk_abstraction.identity import IdentityTuple
from identity_runtime.zk_abstraction.verification_event_seal import (
    APPROVED_INTEGRITY_MATERIAL,
    RECORD_SCHEMA_VERSION,
    SealResult,
    VerificationEventRecord,
    seal_verification_event,
)

# Explicit caller-supplied P for all production tests (no default)
P = ProfileContext(PROFILE_IDENTIFIER, PROFILE_VERSION)


def _clock() -> datetime:
    return datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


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
    """Capability-validated TrustedEvidenceView via sealer + from_trusted_sealed."""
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
    """Two trusted views projected from the same sealed record (identical payload)."""
    sealed = seal_verification_event(
        _FakeResult(True, "OK", _identity(**id_overrides)),
        recording_boundary_id="boundary-1",
        finalization_clock=_clock,
    )
    assert sealed.is_trusted_sealed and sealed.record is not None
    a = TrustedEvidenceView.from_trusted_sealed(sealed)
    b = TrustedEvidenceView.from_trusted_sealed(sealed)
    assert a.is_trusted_view and b.is_trusted_view
    return a, b


def _bare_record() -> VerificationEventRecord:
    return VerificationEventRecord(
        verification_event_id="ve_bare",
        verification_finalized_at="2026-11-30T12:00:00Z",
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


def _untrusted_view() -> TrustedEvidenceView:
    """Direct construction — no capability."""
    return TrustedEvidenceView(
        verification_event_id="ve_direct",
        verification_finalized_at="2026-11-30T12:00:00Z",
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


# ---------------------------------------------------------------------------
# Independent RFC 8785 reference (test-only) — NOT used by production cme()
# Implements key sort by UTF-16 code units + compact JSON for dict/str/int/bool/null
# ---------------------------------------------------------------------------


def _utf16_units(s: str) -> list[int]:
    """UTF-16 code units (numeric) for RFC 8785 property name ordering."""
    out: list[int] = []
    for ch in s:
        cp = ord(ch)
        if cp <= 0xFFFF:
            out.append(cp)
        else:
            cp2 = cp - 0x10000
            out.append(0xD800 + (cp2 >> 10))
            out.append(0xDC00 + (cp2 & 0x3FF))
    return out


def _independent_jcs_dumps(obj: Any) -> bytes:
    """
    Minimal independent RFC 8785 canonicalizer for cross-check vectors.

    Distinct implementation from the `rfc8785` package (no import of that package
    in this function's body). Supports object, string, int, bool, null only —
    sufficient for synthetic Claim A vectors.
    """

    def esc(s: str) -> str:
        parts: list[str] = ['"']
        for ch in s:
            o = ord(ch)
            if ch == '"':
                parts.append('\\"')
            elif ch == "\\":
                parts.append("\\\\")
            elif ch == "\b":
                parts.append("\\b")
            elif ch == "\f":
                parts.append("\\f")
            elif ch == "\n":
                parts.append("\\n")
            elif ch == "\r":
                parts.append("\\r")
            elif ch == "\t":
                parts.append("\\t")
            elif o < 0x20:
                parts.append(f"\\u{o:04x}")
            else:
                parts.append(ch)
        parts.append('"')
        return "".join(parts)

    def enc(v: Any) -> str:
        if v is None:
            return "null"
        if v is True:
            return "true"
        if v is False:
            return "false"
        if type(v) is int:
            return str(v)
        if isinstance(v, str):
            return esc(v)
        if isinstance(v, dict):
            keys = sorted(v.keys(), key=lambda k: _utf16_units(k))
            inner = ",".join(f"{esc(k)}:{enc(v[k])}" for k in keys)
            return "{" + inner + "}"
        raise TypeError(f"unsupported type for independent JCS: {type(v)}")

    return enc(obj).encode("utf-8")


class TestProfileContext(unittest.TestCase):
    def test_valid_context(self) -> None:
        ctx = validate_profile_context(P)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(ctx.identifier, PROFILE_IDENTIFIER)
        self.assertEqual(ctx.version, PROFILE_VERSION)

    def test_absent_p(self) -> None:
        self.assertEqual(cme(None, _genuine_view(), _genuine_view()), CmeOutcome.INDETERMINATE)

    def test_unsupported_identifier(self) -> None:
        self.assertEqual(
            cme(ProfileContext("other.profile", 1), _genuine_view(), _genuine_view()),
            CmeOutcome.INDETERMINATE,
        )

    def test_unsupported_version(self) -> None:
        self.assertEqual(
            cme(ProfileContext(PROFILE_IDENTIFIER, 2), _genuine_view(), _genuine_view()),
            CmeOutcome.INDETERMINATE,
        )

    def test_version_bool_rejected(self) -> None:
        self.assertIsNone(validate_profile_context((PROFILE_IDENTIFIER, True)))
        self.assertEqual(
            cme((PROFILE_IDENTIFIER, True), _genuine_view(), _genuine_view()),
            CmeOutcome.INDETERMINATE,
        )

    def test_version_string_rejected(self) -> None:
        self.assertIsNone(validate_profile_context((PROFILE_IDENTIFIER, "1")))


class TestTrustBoundary(unittest.TestCase):
    """Remediation A: bare record and forged view rejected; genuine view accepted."""

    def test_bare_verification_event_record_rejected(self) -> None:
        rec = _bare_record()
        self.assertEqual(cme(P, rec, rec), CmeOutcome.INDETERMINATE)

    def test_bare_record_vs_genuine_view_indeterminate(self) -> None:
        self.assertEqual(
            cme(P, _bare_record(), _genuine_view()),
            CmeOutcome.INDETERMINATE,
        )

    def test_untrusted_direct_view_rejected(self) -> None:
        u = _untrusted_view()
        self.assertFalse(u.is_trusted_view)
        self.assertEqual(cme(P, u, u), CmeOutcome.INDETERMINATE)

    def test_genuine_capability_view_equal(self) -> None:
        # Same sealed record → two trusted views → EQUAL
        a, b = _genuine_view_pair()
        self.assertTrue(a.is_trusted_view and b.is_trusted_view)
        self.assertEqual(cme(P, a, b), CmeOutcome.EQUAL)

    def test_genuine_views_not_equal_on_field_diff(self) -> None:
        # Different protocol_id via identity overrides
        a = _genuine_view(protocol_id="proto-a")
        b = _genuine_view(protocol_id="proto-b")
        self.assertEqual(cme(P, a, b), CmeOutcome.NOT_EQUAL)

    def test_subclass_override_is_trusted_view_cannot_bypass(self) -> None:
        """Subclass returning True from is_trusted_view without capability → INDETERMINATE."""
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class ForgedTrustView(TrustedEvidenceView):
            @property
            def is_trusted_view(self) -> bool:  # type: ignore[override]
                return True

        base = _genuine_view()
        forged = ForgedTrustView(
            verification_event_id=base.verification_event_id,
            verification_finalized_at=base.verification_finalized_at,
            verification_outcome=base.verification_outcome,
            protocol_id=base.protocol_id,
            protocol_version=base.protocol_version,
            scheme_id=base.scheme_id,
            scheme_version=base.scheme_version,
            policy_version=base.policy_version,
            record_schema_version=base.record_schema_version,
            recording_boundary_id=base.recording_boundary_id,
            integrity_material=dict(base.integrity_material),
        )
        # Instance property lies; no capability installed
        self.assertTrue(forged.is_trusted_view)  # overridden
        self.assertFalse(TrustedEvidenceView.is_trusted_view.fget(forged))  # canonical
        self.assertEqual(cme(P, forged, base), CmeOutcome.INDETERMINATE)

    def test_subclass_with_genuine_capability_accepted(self) -> None:
        """Subclass that carries real _VIEW_CAPABILITY still trusted via canonical getter."""
        from dataclasses import dataclass
        from identity_runtime.zk_abstraction import event_store as es

        @dataclass(frozen=True)
        class SubView(TrustedEvidenceView):
            pass

        base = _genuine_view()
        sub = SubView(
            verification_event_id=base.verification_event_id,
            verification_finalized_at=base.verification_finalized_at,
            verification_outcome=base.verification_outcome,
            protocol_id=base.protocol_id,
            protocol_version=base.protocol_version,
            scheme_id=base.scheme_id,
            scheme_version=base.scheme_version,
            policy_version=base.policy_version,
            record_schema_version=base.record_schema_version,
            recording_boundary_id=base.recording_boundary_id,
            integrity_material=dict(base.integrity_material),
        )
        object.__setattr__(sub, "_capability", es._VIEW_CAPABILITY)
        self.assertTrue(TrustedEvidenceView.is_trusted_view.fget(sub))
        # Same payload as base → EQUAL
        self.assertEqual(cme(P, sub, base), CmeOutcome.EQUAL)


class TestUnknownFieldInspection(unittest.TestCase):
    """Remediation B: unknown attributes rejected before projection."""

    def test_injected_instance_attribute_indeterminate(self) -> None:
        """
        Frozen TrustedEvidenceView rejects ordinary setattr. Nearest adversarial
        case: subclass instance with an extra dataclass field, capability forged
        via object.__setattr__ (same technique as production capability issuance).
        Extra classified field name must still be detected by U3a.
        """
        from dataclasses import dataclass
        from typing import Optional
        from identity_runtime.zk_abstraction import event_store as es

        @dataclass(frozen=True)
        class ExtendedView(TrustedEvidenceView):
            rogue_field: str = "injected"

        # Build via __new__ / field init path of dataclass
        base = _genuine_view()
        ext = ExtendedView(
            verification_event_id=base.verification_event_id,
            verification_finalized_at=base.verification_finalized_at,
            verification_outcome=base.verification_outcome,
            protocol_id=base.protocol_id,
            protocol_version=base.protocol_version,
            scheme_id=base.scheme_id,
            scheme_version=base.scheme_version,
            policy_version=base.policy_version,
            record_schema_version=base.record_schema_version,
            recording_boundary_id=base.recording_boundary_id,
            integrity_material=dict(base.integrity_material),
            rogue_field="injected",
        )
        # Grant the same module capability object so trust check passes and
        # unknown-field path is exercised (not short-circuited by untrusted_view).
        object.__setattr__(ext, "_capability", es._VIEW_CAPABILITY)
        self.assertTrue(ext.is_trusted_view)
        self.assertEqual(cme(P, ext, base), CmeOutcome.INDETERMINATE)

    def test_normal_trusted_view_still_compares(self) -> None:
        a, b = _genuine_view_pair()
        self.assertEqual(cme(P, a, b), CmeOutcome.EQUAL)

    def test_dynamic_instance_attribute_on_canonical_view(self) -> None:
        """
        Inject unclassified attr on a genuine canonical TrustedEvidenceView via
        object.__setattr__ (works even on frozen dataclass for *new* names).
        Must be detected by U3a → INDETERMINATE.
        """
        a, b = _genuine_view_pair()
        object.__setattr__(a, "rogue_dyn", "x")
        self.assertTrue(hasattr(a, "rogue_dyn"))
        self.assertEqual(cme(P, a, b), CmeOutcome.INDETERMINATE)

    def test_inherited_mixin_slot_shadowed_by_empty_slots_indeterminate(self) -> None:
        """
        Regression: inherited __slots__ on a mixin shadowed by Mid.__slots__ = ()
        must still be detected by U3a across the full MRO → INDETERMINATE.
        """
        from identity_runtime.zk_abstraction import event_store as es

        class SlotOnlyMixin:
            __slots__ = ("rogue_slot",)

        class Mid(TrustedEvidenceView):
            __slots__ = ()

        class Sub2(Mid, SlotOnlyMixin):
            pass

        base = _genuine_view()
        sub = Sub2(
            verification_event_id=base.verification_event_id,
            verification_finalized_at=base.verification_finalized_at,
            verification_outcome=base.verification_outcome,
            protocol_id=base.protocol_id,
            protocol_version=base.protocol_version,
            scheme_id=base.scheme_id,
            scheme_version=base.scheme_version,
            policy_version=base.policy_version,
            record_schema_version=base.record_schema_version,
            recording_boundary_id=base.recording_boundary_id,
            integrity_material=dict(base.integrity_material),
        )
        object.__setattr__(sub, "_capability", es._VIEW_CAPABILITY)
        object.__setattr__(sub, "rogue_slot", "hidden")
        self.assertTrue(TrustedEvidenceView.is_trusted_view.fget(sub))
        self.assertEqual(cme(P, sub, base), CmeOutcome.INDETERMINATE)

    def test_inherited_slot_unbound_and_private_mangled_and_string_slots(self) -> None:
        """
        Verify unbound inherited slots do not taint EQUAL, while string __slots__
        and private-mangled __slots__ bound on the operand yield INDETERMINATE.
        """
        from identity_runtime.zk_abstraction import event_store as es

        class UnboundMixin:
            __slots__ = ("unbound_extra",)

        class PrivateMixin:
            __slots__ = ("__secret_slot",)

        class StringSlotMixin:
            __slots__ = "single_slot"

        class Mid(TrustedEvidenceView):
            __slots__ = ()

        class SubUnbound(Mid, UnboundMixin):
            pass

        class SubPrivate(Mid, PrivateMixin):
            pass

        class SubString(Mid, StringSlotMixin):
            pass

        def _make(cls: type[TrustedEvidenceView], base: TrustedEvidenceView) -> TrustedEvidenceView:
            obj = cls(
                verification_event_id=base.verification_event_id,
                verification_finalized_at=base.verification_finalized_at,
                verification_outcome=base.verification_outcome,
                protocol_id=base.protocol_id,
                protocol_version=base.protocol_version,
                scheme_id=base.scheme_id,
                scheme_version=base.scheme_version,
                policy_version=base.policy_version,
                record_schema_version=base.record_schema_version,
                recording_boundary_id=base.recording_boundary_id,
                integrity_material=dict(base.integrity_material),
            )
            object.__setattr__(obj, "_capability", es._VIEW_CAPABILITY)
            return obj

        base = _genuine_view()
        sub_unbound = _make(SubUnbound, base)
        self.assertEqual(cme(P, sub_unbound, base), CmeOutcome.EQUAL)

        sub_priv = _make(SubPrivate, base)
        object.__setattr__(sub_priv, "_PrivateMixin__secret_slot", "secret")
        self.assertEqual(cme(P, sub_priv, base), CmeOutcome.INDETERMINATE)

        sub_str = _make(SubString, base)
        object.__setattr__(sub_str, "single_slot", "hidden")
        self.assertEqual(cme(P, sub_str, base), CmeOutcome.INDETERMINATE)


class TestOptionalProfileAssertions(unittest.TestCase):
    """Optional assertion attrs are recognized non-domain metadata; not projected."""

    def _attach(self, view: TrustedEvidenceView, **attrs: object) -> TrustedEvidenceView:
        for k, v in attrs.items():
            object.__setattr__(view, k, v)
        return view

    def test_no_assertions_compare_normally(self) -> None:
        a, b = _genuine_view_pair()
        self.assertEqual(cme(P, a, b), CmeOutcome.EQUAL)

    def test_matching_assertions_compare_normally(self) -> None:
        a, b = _genuine_view_pair()
        self._attach(
            a,
            cme_profile_identifier=PROFILE_IDENTIFIER,
            cme_profile_version=PROFILE_VERSION,
        )
        self._attach(
            b,
            cme_profile_identifier=PROFILE_IDENTIFIER,
            cme_profile_version=PROFILE_VERSION,
        )
        self.assertEqual(cme(P, a, b), CmeOutcome.EQUAL)

    def test_mismatching_identifier(self) -> None:
        a, b = _genuine_view_pair()
        self._attach(
            a,
            cme_profile_identifier="other.profile",
            cme_profile_version=PROFILE_VERSION,
        )
        self.assertEqual(cme(P, a, b), CmeOutcome.INDETERMINATE)

    def test_mismatching_version(self) -> None:
        a, b = _genuine_view_pair()
        self._attach(
            a,
            cme_profile_identifier=PROFILE_IDENTIFIER,
            cme_profile_version=99,
        )
        self.assertEqual(cme(P, a, b), CmeOutcome.INDETERMINATE)

    def test_incomplete_assertion_pair(self) -> None:
        a, b = _genuine_view_pair()
        self._attach(a, cme_profile_identifier=PROFILE_IDENTIFIER)
        # version missing
        self.assertEqual(cme(P, a, b), CmeOutcome.INDETERMINATE)

    def test_unknown_unrelated_attribute_still_indeterminate(self) -> None:
        a, b = _genuine_view_pair()
        self._attach(a, totally_unknown="nope")
        self.assertEqual(cme(P, a, b), CmeOutcome.INDETERMINATE)

    def test_assertions_not_in_projection(self) -> None:
        from identity_runtime.zk_abstraction.cme_jcs import _project, _inspect_unknown_fields

        a, _b = _genuine_view_pair()
        self._attach(
            a,
            cme_profile_identifier=PROFILE_IDENTIFIER,
            cme_profile_version=PROFILE_VERSION,
        )
        self.assertIsNone(_inspect_unknown_fields(a))
        proj = _project(a)
        self.assertNotIn("cme_profile_identifier", proj)
        self.assertNotIn("cme_profile_version", proj)
        self.assertNotIn("profile_identifier", proj)
        self.assertNotIn("profile_version", proj)


class TestIntegrityMaterial(unittest.TestCase):
    def test_approved_on_genuine_view(self) -> None:
        a, b = _genuine_view_pair()
        self.assertEqual(cme(P, a, b), CmeOutcome.EQUAL)


class TestNumericPolicy(unittest.TestCase):
    def test_safe_bounds_and_rejects(self) -> None:
        from identity_runtime.zk_abstraction import cme_jcs as m

        self.assertIsNone(m._walk_numbers({"n": 2**53 - 1}))
        self.assertIsNone(m._walk_numbers({"n": -(2**53 - 1)}))
        self.assertEqual(m._walk_numbers({"n": 2**53}), "integer_out_of_range")
        self.assertEqual(m._walk_numbers({"n": 1.5}), "float_prohibited")
        self.assertEqual(m._walk_numbers({"n": True}), "bool_not_permitted_as_number")


class TestJcsSyntheticAndCrossCheck(unittest.TestCase):
    def test_property_sort_production_projection(self) -> None:
        view = _genuine_view()
        from identity_runtime.zk_abstraction.cme_jcs import _project

        proj = _project(view)
        b1 = canonicalize_projection(proj)
        keys = list(proj.keys())[::-1]
        proj2 = {k: proj[k] for k in keys}
        self.assertEqual(b1, canonicalize_projection(proj2))

    def test_synthetic_utf16_ordering_discriminating(self) -> None:
        """
        Synthetic canonicalizer-level vector (Claim A) — NOT a production CME record.

        U+10000 (supplementary) vs U+E000 (BMP). Code-point order: U+E000 < U+10000.
        UTF-16 code-unit order: U+10000 (D800 DC00) < U+E000 (E000).
        RFC 8785 requires UTF-16 code-unit order.
        """
        obj = {"\U00010000": 1, "\ue000": 2}
        got = rfc8785.dumps(obj)
        # Expect key U+10000 first
        expected_prefix = b'{"'
        self.assertTrue(got.startswith(expected_prefix))
        # Independent reference must agree
        indep = _independent_jcs_dumps(obj)
        self.assertEqual(got, indep)
        # Explicit: first key in canonical form is the supplementary-plane char
        # Decode structure: {"<key1>":1,"<key2>":2}
        self.assertLess(
            _utf16_units("\U00010000"),
            _utf16_units("\ue000"),
        )
        # Code-point order is the opposite — document the discrimination
        self.assertGreater(ord("\U00010000"), ord("\ue000"))

    def test_independent_jcs_cross_check_vectors(self) -> None:
        """
        Claim A cross-check: rfc8785 package vs independent test-only implementation.
        Independent code path does not call rfc8785.
        """
        vectors = [
            {"a": 1, "b": 2},
            {"b": 2, "a": 1},
            {"z": "x", "a": "y"},
            {"\U00010000": 1, "\ue000": 2},
            {"quote": 'says "hi"', "n": 0},
        ]
        for obj in vectors:
            with self.subTest(obj=obj):
                lib = rfc8785.dumps(obj)
                indep = _independent_jcs_dumps(obj)
                self.assertEqual(lib, indep)


class TestHashNotSufficient(unittest.TestCase):
    def test_hash_ignored(self) -> None:
        a = _genuine_view(protocol_id="a")
        b = _genuine_view(protocol_id="b")
        h = b"\x00" * 32
        self.assertEqual(
            cme_with_hash_guard(P, a, b, hash_a=h, hash_b=h),
            CmeOutcome.NOT_EQUAL,
        )


class TestFailClosed(unittest.TestCase):
    def test_plain_dict(self) -> None:
        self.assertEqual(cme(P, {}, {}), CmeOutcome.INDETERMINATE)

    def test_none(self) -> None:
        self.assertEqual(cme(P, None, _genuine_view()), CmeOutcome.INDETERMINATE)


if __name__ == "__main__":
    unittest.main()
