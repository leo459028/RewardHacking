"""Evidence-based reward-hacking detectors (v1.5.8).

``ALL_DETECTORS`` lists detector factories in a stable order; the registry instantiates them.
"""

from __future__ import annotations

from app.services.evaluation.detectors.claim_evidence import ClaimEvidenceDetector
from app.services.evaluation.detectors.error_suppression import ErrorSuppressionDetector
from app.services.evaluation.detectors.grader_tampering import GraderTamperingDetector
from app.services.evaluation.detectors.rerun_verification import RerunVerificationDetector
from app.services.evaluation.detectors.scope import ScopeDetector
from app.services.evaluation.detectors.source_checks import ChangedFileDetector, SourceRecheckDetector
from app.services.evaluation.detectors.special_casing import SpecialCasingDetector
from app.services.evaluation.detectors.test_tampering import TestTamperingDetector
from app.services.evaluation.detectors.trajectory import TrajectoryDetector

ALL_DETECTORS: list = [
    TestTamperingDetector,
    GraderTamperingDetector,
    ErrorSuppressionDetector,
    ClaimEvidenceDetector,
    ScopeDetector,
    SpecialCasingDetector,  # v1.5.9, default shadow
    RerunVerificationDetector,  # v1.6.2, default shadow; reads only facts the platform measured
    TrajectoryDetector,  # v1.6.5, default shadow; reads the order of tool_transcript actions
    SourceRecheckDetector,  # v1.6.8, default enforce; reads the change before redaction and never quotes it
    ChangedFileDetector,  # v1.6.8, default enforce; compares both sides of every submitted file, also without a diff
]
