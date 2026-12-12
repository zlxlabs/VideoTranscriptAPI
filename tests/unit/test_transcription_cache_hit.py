"""Unit tests for the single "should this cached layer be redone" judge that
the cache-hit path and the recalibrate path both consume (utils/llm_status.py,
#417 #442).

The judge deliberately reads only the trusted terminal status of the current
media/variant plus the recorded source fingerprint -- never whether an
artifact file happens to exist. These tests pin every state transition that
used to be guessed in two independent places.

All console output must be in English only (no emoji, no Chinese).
"""

import pytest

from video_transcript_api.utils.llm_status import (
    LayerValidity,
    artifact_layer_validity,
    calibration_content_fingerprint,
    transcript_source_fingerprint,
)
from video_transcript_api.utils.llm_status import CalibrationStatus, SummaryStatus


def _cache(*, calibration_status=None, summary_status=None, **extra):
    status = {}
    if calibration_status is not None:
        status["calibration_status"] = calibration_status
    if summary_status is not None:
        status["summary_status"] = summary_status
    cache = {"llm_status": status, **extra}
    return cache


def _provenance_calibration(content_fingerprint):
    return {
        "llm_status": {
            "calibration_status": CalibrationStatus.FULL,
            "artifact_provenance": {
                "schema_version": "artifact-provenance-v1",
                "layers": {"calibration": {"content_fingerprint": content_fingerprint}},
            },
        },
    }


def _provenance_summary(
    transcript_data,
    *,
    status=SummaryStatus.GENERATED,
    recorded_transcript=None,
):
    recorded = transcript_data if recorded_transcript is None else recorded_transcript
    return {
        "transcript_data": transcript_data,
        "llm_status": {
            "summary_status": status,
            "artifact_provenance": {
                "schema_version": "artifact-provenance-v1",
                "layers": {
                    "summary": {
                        "transcript_source_fingerprint": (
                            transcript_source_fingerprint(recorded)
                        ),
                    }
                },
            },
        },
    }


class TestCalibrationLayerValidity:
    def test_trusted_terminal_status_with_artifact_is_satisfied(self):
        for status in (CalibrationStatus.FULL, CalibrationStatus.PARTIAL):
            assert artifact_layer_validity(
                _cache(calibration_status=status),
                layer="calibration",
                artifact_present=True,
            ) is LayerValidity.SATISFIED

    def test_pending_placeholder_is_never_satisfied(self):
        """#417: the fast-track placeholder means "deferred", not "done"."""
        assert artifact_layer_validity(
            _cache(calibration_status=CalibrationStatus.PENDING),
            layer="calibration",
            artifact_present=True,
        ) is LayerValidity.REDO

    def test_fully_degraded_round_is_redone(self):
        # A calibration round that degraded every unit still writes a
        # fallback text file; it is a failure, not a finished calibration.
        assert artifact_layer_validity(
            _cache(calibration_status=CalibrationStatus.NONE),
            layer="calibration",
            artifact_present=True,
        ) is LayerValidity.REDO

    def test_missing_status_is_not_trusted(self):
        """Half-committed rounds and pre-honest-state caches both look like
        "artifact on disk, no status": not trusted, redone once."""
        assert artifact_layer_validity(
            {"llm_calibrated": "text"}, layer="calibration", artifact_present=True,
        ) is LayerValidity.REDO

    def test_missing_artifact_is_not_satisfied(self):
        assert artifact_layer_validity(
            _cache(calibration_status=CalibrationStatus.FULL),
            layer="calibration",
            artifact_present=False,
        ) is LayerValidity.REDO

    def test_disabled_is_reported_separately(self):
        assert artifact_layer_validity(
            _cache(calibration_status=CalibrationStatus.DISABLED),
            layer="calibration",
            artifact_present=True,
        ) is LayerValidity.DISABLED

    def test_superseded_source_fingerprint_forces_redo(self):
        cache = _provenance_calibration(calibration_content_fingerprint("old transcript"))
        cache["transcript_data"] = "a different transcript"
        assert artifact_layer_validity(
            cache, layer="calibration", artifact_present=True,
        ) is LayerValidity.REDO

    def test_matching_source_fingerprint_stays_satisfied(self):
        cache = _provenance_calibration(calibration_content_fingerprint("transcript"))
        cache["transcript_data"] = "transcript"
        assert artifact_layer_validity(
            cache, layer="calibration", artifact_present=True,
        ) is LayerValidity.SATISFIED

    def test_unusable_source_fingerprint_does_not_force_redo(self):
        """Legacy caches without a recorded fingerprint keep their trusted
        status instead of being redone on every request."""
        legacy = _cache(calibration_status=CalibrationStatus.FULL)
        legacy["transcript_data"] = "transcript"
        assert artifact_layer_validity(
            legacy, layer="calibration", artifact_present=True,
        ) is LayerValidity.SATISFIED

    def test_superseded_structured_source_fingerprint_forces_redo(self):
        structured = _provenance_calibration(
            calibration_content_fingerprint("old formatted transcript")
        )
        structured["transcript_data"] = {
            "segments": [{"start": 0.0, "end": 1.0, "text": "new transcript"}]
        }
        assert artifact_layer_validity(
            structured, layer="calibration", artifact_present=True,
        ) is LayerValidity.REDO

    def test_matching_structured_source_fingerprint_stays_satisfied(self):
        transcript_data = {
            "segments": [{"start": 0.0, "end": 1.0, "text": "same transcript"}]
        }
        structured = _provenance_calibration(
            calibration_content_fingerprint("formatted transcript")
        )
        calibration_record = structured["llm_status"]["artifact_provenance"][
            "layers"
        ]["calibration"]
        calibration_record["transcript_source_fingerprint"] = (
            transcript_source_fingerprint(transcript_data)
        )
        structured["transcript_data"] = transcript_data
        assert artifact_layer_validity(
            structured, layer="calibration", artifact_present=True,
        ) is LayerValidity.SATISFIED


class TestSummaryLayerValidity:
    def test_generated_and_skipped_short_are_satisfied(self):
        for status in (SummaryStatus.GENERATED, SummaryStatus.SKIPPED_SHORT):
            assert artifact_layer_validity(
                _provenance_summary("transcript", status=status),
                layer="summary",
                artifact_present=True,
            ) is LayerValidity.SATISFIED

    def test_pending_summary_is_redone(self):
        assert artifact_layer_validity(
            _provenance_summary("transcript", status=SummaryStatus.PENDING),
            layer="summary",
            artifact_present=True,
        ) is LayerValidity.REDO

    def test_disabled_summary_is_reported_separately(self):
        """#442: the layer the user switched off must stay recognisable as
        "off" so recalibrate does not silently reopen it."""
        assert artifact_layer_validity(
            _cache(summary_status=SummaryStatus.DISABLED),
            layer="summary",
            artifact_present=False,
        ) is LayerValidity.DISABLED

    def test_legacy_summary_file_without_status_is_redone(self):
        """#442: a leftover llm_summary.txt is not evidence of a finished
        summary -- only the honest status is."""
        assert artifact_layer_validity(
            {"llm_summary": "legacy summary text"},
            layer="summary",
            artifact_present=True,
        ) is LayerValidity.REDO

    def test_legacy_summary_without_source_fingerprint_is_redone(self):
        """A summary lacking its own transcript_source_fingerprint cannot prove
        it matches the current transcript -- even if calibration carries a
        matching fingerprint."""
        no_provenance = _cache(summary_status=SummaryStatus.GENERATED)
        no_provenance["transcript_data"] = "current transcript"
        assert artifact_layer_validity(
            no_provenance, layer="summary", artifact_present=True,
        ) is LayerValidity.REDO

        only_calibration_fp = {
            "transcript_data": "current transcript",
            "llm_status": {
                "calibration_status": CalibrationStatus.FULL,
                "summary_status": SummaryStatus.GENERATED,
                "artifact_provenance": {
                    "schema_version": "artifact-provenance-v1",
                    "layers": {
                        "calibration": {
                            "transcript_source_fingerprint": (
                                transcript_source_fingerprint("current transcript")
                            ),
                        },
                        "summary": {"recipe_version": "summary-v1"},
                    },
                },
            },
        }
        assert artifact_layer_validity(
            only_calibration_fp, layer="summary", artifact_present=True,
        ) is LayerValidity.REDO

    def test_generation_mismatch_forces_redo(self):
        assert artifact_layer_validity(
            _provenance_summary("transcript", status=SummaryStatus.GENERATED),
            layer="summary",
            artifact_present=True,
            generation_mismatch=True,
        ) is LayerValidity.REDO

    def test_summary_uses_own_source_fingerprint_independent_of_calibration(self):
        # Even after calibration has been updated to the new transcript, a
        # summary whose own source fingerprint still points at the old
        # transcript must be redone.
        stale_summary = {
            "transcript_data": "new transcript",
            "llm_status": {
                "calibration_status": CalibrationStatus.FULL,
                "summary_status": SummaryStatus.GENERATED,
                "artifact_provenance": {
                    "schema_version": "artifact-provenance-v1",
                    "layers": {
                        "calibration": {
                            "transcript_source_fingerprint": (
                                transcript_source_fingerprint("new transcript")
                            ),
                        },
                        "summary": {
                            "transcript_source_fingerprint": (
                                transcript_source_fingerprint("old transcript")
                            ),
                        },
                    },
                },
            },
        }
        assert artifact_layer_validity(
            stale_summary, layer="summary", artifact_present=True,
        ) is LayerValidity.REDO

        # Conversely, when summary's own fingerprint matches the current
        # transcript, summary is satisfied even if calibration's fingerprint
        # belongs to an older round or is absent.
        fresh_summary = {
            "transcript_data": "new transcript",
            "llm_status": {
                "calibration_status": CalibrationStatus.FULL,
                "summary_status": SummaryStatus.GENERATED,
                "artifact_provenance": {
                    "schema_version": "artifact-provenance-v1",
                    "layers": {
                        "calibration": {
                            "transcript_source_fingerprint": (
                                transcript_source_fingerprint("old transcript")
                            ),
                        },
                        "summary": {
                            "transcript_source_fingerprint": (
                                transcript_source_fingerprint("new transcript")
                            ),
                        },
                    },
                },
            },
        }
        assert artifact_layer_validity(
            fresh_summary, layer="summary", artifact_present=True,
        ) is LayerValidity.SATISFIED


class TestJudgeContract:
    def test_unknown_layer_fails_fast(self):
        with pytest.raises(ValueError, match="artifact_layer_validity: unknown layer 'chapters'"):
            artifact_layer_validity(
                _cache(), layer="chapters", artifact_present=True,
            )
