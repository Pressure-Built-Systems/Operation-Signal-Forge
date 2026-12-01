# Copyright 2026 Operation Signal Forge contributors
# Licensed under the Apache License, Version 2.0
"""
WP-3.6.6 Blocker #4 — D5.3 OSF CME (JCS) comparison boundary.

Profile: osf.cme.jcs version 1 (owner-authorized 2026-11-30).
Canonicalization: RFC 8785 via the `rfc8785` package.
Does not implement Event Store persistence, normative freeze, or L3 PASS claims.

Comparison interface: CME(P, A, B) with caller-supplied profile context P.

Trust boundary (remediation 2026-12-01):
  Only capability-validated TrustedEvidenceView (is_trusted_view) may participate.
  Bare VerificationEventRecord is not trusted provenance.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from typing import Any, Iterable, Mapping, Optional, Tuple

import rfc8785

from identity_runtime.zk_abstraction.event_store import TrustedEvidenceView
from identity_runtime.zk_abstraction.verification_event_seal import (
    APPROVED_INTEGRITY_MATERIAL,
)

# ---------------------------------------------------------------------------
# Profile constants (owner-authorized)
# ---------------------------------------------------------------------------

PROFILE_IDENTIFIER = "osf.cme.jcs"
PROFILE_VERSION = 1

_SUPPORTED_CONTEXTS = frozenset({(PROFILE_IDENTIFIER, PROFILE_VERSION)})

# Safe integer range: -(2^53 - 1) .. +(2^53 - 1)
_SAFE_INT_MIN = -(2**53 - 1)
_SAFE_INT_MAX = 2**53 - 1

# CME comparison-domain top-level fields (plan §4.1)
_DOMAIN_FIELDS: Tuple[str, ...] = (
    "verification_event_id",
    "verification_finalized_at",
    "verification_outcome",
    "protocol_id",
    "protocol_version",
    "scheme_id",
    "scheme_version",
    "policy_version",
    "record_schema_version",
    "recording_boundary_id",
    "integrity_material",
)
_DOMAIN_FIELD_SET = frozenset(_DOMAIN_FIELDS)

# Process-local / non-evidence attributes classified as excluded from domain
_EXCLUDED_ATTRS = frozenset({"_capability"})

# Optional profile assertion metadata (not comparison-domain bytes; recognized for U3a)
_OPTIONAL_ASSERTION_ATTRS = frozenset({
    "cme_profile_identifier",
    "cme_profile_version",
    "profile_identifier",
    "profile_version",
})

_INTEGRITY_KEYS = frozenset(APPROVED_INTEGRITY_MATERIAL.keys())


class CmeOutcome(str, Enum):
    """CME comparison outcome. INDETERMINATE is never equality."""

    EQUAL = "EQUAL"
    NOT_EQUAL = "NOT_EQUAL"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class ProfileContext:
    """Caller-supplied profile context P = (identifier, version)."""

    identifier: str
    version: int

    def as_pair(self) -> Tuple[str, int]:
        return (self.identifier, self.version)


def _is_true_int(value: Any) -> bool:
    return type(value) is int  # excludes bool


def validate_profile_context(p: Any) -> Optional[ProfileContext]:
    """
    Validate caller-supplied P. Returns ProfileContext or None if invalid.
    Never supplies a default.
    """
    if p is None:
        return None
    if isinstance(p, ProfileContext):
        ident, ver = p.identifier, p.version
    elif isinstance(p, tuple) and len(p) == 2:
        ident, ver = p[0], p[1]
    elif isinstance(p, Mapping):
        if "identifier" in p and "version" in p:
            ident, ver = p["identifier"], p["version"]
        elif "profile_identifier" in p and "profile_version" in p:
            ident, ver = p["profile_identifier"], p["profile_version"]
        else:
            return None
    else:
        return None
    if not isinstance(ident, str) or not ident:
        return None
    if not _is_true_int(ver):
        return None
    if (ident, ver) not in _SUPPORTED_CONTEXTS:
        return None
    return ProfileContext(identifier=ident, version=ver)


def _mangle_slot_name(cls: type, slot_name: str) -> str:
    """Apply Python private-attribute name mangling for __name slots."""
    if slot_name.startswith("__") and not slot_name.endswith("__"):
        stripped = cls.__name__.lstrip("_")
        if stripped:
            return f"_{stripped}{slot_name}"
    return slot_name


def _collect_instance_attr_names(operand: Any) -> frozenset:
    """
    Complete observed attribute name set for U3a unknown-field inspection.

    Union of:
      - dataclass field names (including subclass fields)
      - instance __dict__ keys (covers dynamically attached attrs when permitted)
      - bound slot names across the complete MRO of type(operand)
    Process-local exclusions are applied by the caller.
    """
    names: set[str] = set()
    if is_dataclass(operand) and not isinstance(operand, type):
        names.update(f.name for f in fields(operand))
    inst_dict = getattr(operand, "__dict__", None)
    if isinstance(inst_dict, dict):
        names.update(inst_dict.keys())
    operand_type = type(operand)
    for cls in operand_type.__mro__:
        slots = cls.__dict__.get("__slots__")
        if slots is None:
            continue
        if isinstance(slots, str):
            slot_iter: Iterable[Any] = (slots,)
        elif isinstance(slots, Iterable) and not isinstance(slots, (bytes, bytearray)):
            slot_iter = slots
        else:
            continue
        for s in slot_iter:
            if not isinstance(s, str) or not s:
                continue
            if s in ("__dict__", "__weakref__"):
                continue
            attr_name = _mangle_slot_name(cls, s)
            descr = cls.__dict__.get(attr_name)
            if descr is not None:
                try:
                    descr.__get__(operand, operand_type)
                except AttributeError:
                    continue
                names.add(attr_name)
            elif hasattr(operand, attr_name):
                names.add(attr_name)
    return frozenset(names)


def _inspect_unknown_fields(operand: Any) -> Optional[str]:
    """
    U3a: inspect complete instance attribute set before projection.

    Recognized sets (not unknown):
      - comparison-domain fields (_DOMAIN_FIELD_SET)
      - process-local exclusions (_EXCLUDED_ATTRS)
      - optional profile assertion metadata (_OPTIONAL_ASSERTION_ATTRS)

    Any other name yields unknown_field. Optional assertions are validated
    separately and are never projected into CME bytes.
    """
    if not isinstance(operand, TrustedEvidenceView):
        return "operand_type_unsupported"
    names = _collect_instance_attr_names(operand)
    observed = names - _EXCLUDED_ATTRS - _OPTIONAL_ASSERTION_ATTRS
    unknown = observed - _DOMAIN_FIELD_SET
    if unknown:
        return "unknown_field"
    return None


def _require_trusted(operand: Any) -> Optional[str]:
    """
    Trust boundary: capability-validated TrustedEvidenceView only.

    Uses the *canonical* TrustedEvidenceView.is_trusted_view getter so a
    subclass cannot override the property to forge trust. Capability identity
    remains the sealer/view module singleton check inside that getter.

    Bare VerificationEventRecord does not establish provenance.
    """
    if not isinstance(operand, TrustedEvidenceView):
        return "untrusted_or_unsupported_operand"
    # Class-level property getter — not the instance's potentially overridden descriptor
    trusted = TrustedEvidenceView.is_trusted_view.fget(operand)  # type: ignore[misc]
    if not trusted:
        return "untrusted_view"
    return None


def _get_field(operand: Any, name: str) -> Any:
    return getattr(operand, name)


def _validate_integrity_material(material: Any) -> Optional[str]:
    """ADR §6.3 exact four-key schema on nested mapping."""
    if material is None:
        return "integrity_material_missing"
    if not isinstance(material, Mapping):
        return "integrity_material_not_object"
    keys = frozenset(material.keys())
    if keys != _INTEGRITY_KEYS:
        return "integrity_material_key_set_mismatch"
    if material.get("metadata_schema") != APPROVED_INTEGRITY_MATERIAL["metadata_schema"]:
        return "integrity_material_schema_mismatch"
    ms = material.get("metadata_schema_version")
    if isinstance(ms, bool) or type(ms) is not int or ms != 1:
        return "integrity_material_schema_version_invalid"
    if material.get("integrity_profile_id") != "P0":
        return "integrity_material_profile_id"
    pv = material.get("integrity_profile_version")
    if isinstance(pv, bool) or type(pv) is not int or pv != 1:
        return "integrity_material_profile_version_invalid"
    for _k, v in material.items():
        if isinstance(v, bool) or not isinstance(v, (str, int)):
            return "integrity_material_value_not_scalar"
        if type(v) is not int and not isinstance(v, str):
            return "integrity_material_value_not_scalar"
        if type(v) is int:
            pass  # ok
        elif not isinstance(v, str):
            return "integrity_material_value_not_scalar"
    return None


def _check_required_and_nulls(projection: Mapping[str, Any]) -> Optional[str]:
    for name in _DOMAIN_FIELDS:
        if name not in projection:
            return "missing_required_field"
        if projection[name] is None:
            return "null_in_required_field"
    rbid = projection["recording_boundary_id"]
    if not isinstance(rbid, str) or not rbid.strip():
        return "recording_boundary_id_invalid"
    for name in _DOMAIN_FIELDS:
        if name == "integrity_material":
            continue
        val = projection[name]
        if not isinstance(val, str):
            return "field_type_invalid"
    return None


def _walk_numbers(obj: Any) -> Optional[str]:
    """Reject floats and out-of-range integers; bool is not int."""
    if isinstance(obj, Mapping):
        for v in obj.values():
            err = _walk_numbers(v)
            if err:
                return err
        return None
    if isinstance(obj, (list, tuple, set)):
        return "array_not_permitted"
    if isinstance(obj, bool):
        return "bool_not_permitted_as_number"
    if isinstance(obj, float):
        return "float_prohibited"
    if type(obj) is int:
        if obj < _SAFE_INT_MIN or obj > _SAFE_INT_MAX:
            return "integer_out_of_range"
        return None
    if isinstance(obj, str):
        return None
    return "unsupported_value_type"


def _project(operand: Any) -> Mapping[str, Any]:
    """U3b: build comparison-domain projection after U3a succeeds."""
    out: dict[str, Any] = {}
    for name in _DOMAIN_FIELDS:
        val = _get_field(operand, name)
        if name == "integrity_material" and isinstance(val, Mapping):
            out[name] = {str(k): v for k, v in val.items()}
        else:
            out[name] = val
    return out


def _optional_assertion_mismatch(operand: Any, p: ProfileContext) -> bool:
    """
    Optional profile assertion metadata (recognized non-comparison attrs).

    - Absence of both members of a pair: OK.
    - Both present and equal to P: OK.
    - Only one present, or values mismatch P, or wrong types: mismatch (fail closed).
    Never projected into CME comparison bytes.
    """
    pairs = (
        ("cme_profile_identifier", "cme_profile_version"),
        ("profile_identifier", "profile_version"),
    )
    names = _collect_instance_attr_names(operand)
    for id_attr, ver_attr in pairs:
        has_id = id_attr in names
        has_ver = ver_attr in names
        if not has_id and not has_ver:
            continue
        if has_id ^ has_ver:
            return True  # incomplete pair
        ident = getattr(operand, id_attr, None)
        ver = getattr(operand, ver_attr, None)
        if ident != p.identifier or ver != p.version:
            return True
    return False


def canonicalize_projection(projection: Mapping[str, Any]) -> bytes:
    """RFC 8785 canonical UTF-8 bytes for a validated projection."""
    return rfc8785.dumps(projection)


def _prepare(operand: Any, p: ProfileContext) -> Optional[bytes]:
    """
    Full validation + canonicalization pipeline for one operand.
    Returns canonical bytes or None → INDETERMINATE.
    Order: trust → optional assertion → U3a unknown fields → U3b project → …
    """
    if _require_trusted(operand) is not None:
        return None
    if _optional_assertion_mismatch(operand, p):
        return None
    if _inspect_unknown_fields(operand) is not None:
        return None
    projection = _project(operand)
    if _check_required_and_nulls(projection) is not None:
        return None
    if _validate_integrity_material(projection["integrity_material"]) is not None:
        return None
    if _walk_numbers(projection) is not None:
        return None
    try:
        return canonicalize_projection(projection)
    except Exception:
        return None


def cme(
    p: Any,
    a: Any,
    b: Any,
) -> CmeOutcome:
    """
    CME(P, A, B) — Canonical Mechanical Equality.

    P must be supplied by the caller on every invocation. No default profile.
    Operands must be capability-validated TrustedEvidenceView instances.
    """
    ctx = validate_profile_context(p)
    if ctx is None:
        return CmeOutcome.INDETERMINATE

    bytes_a = _prepare(a, ctx)
    if bytes_a is None:
        return CmeOutcome.INDETERMINATE
    bytes_b = _prepare(b, ctx)
    if bytes_b is None:
        return CmeOutcome.INDETERMINATE

    if bytes_a == bytes_b:
        return CmeOutcome.EQUAL
    return CmeOutcome.NOT_EQUAL


def cme_with_hash_guard(
    p: Any,
    a: Any,
    b: Any,
    hash_a: Optional[bytes] = None,
    hash_b: Optional[bytes] = None,
) -> CmeOutcome:
    """
    Same as cme(); optional hashes are ignored for equality establishment.
    Present to prove hash equality alone never yields EQUAL.
    """
    del hash_a, hash_b
    return cme(p, a, b)


__all__ = [
    "PROFILE_IDENTIFIER",
    "PROFILE_VERSION",
    "ProfileContext",
    "CmeOutcome",
    "cme",
    "cme_with_hash_guard",
    "validate_profile_context",
    "canonicalize_projection",
]
