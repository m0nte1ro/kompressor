"""Subtitle-only policy, independent of compression eligibility and presets."""
from pathlib import Path

from app.models.probe import MediaProbeResult


def subtitle_tracks(probe: MediaProbeResult | None):
    return [s for s in probe.streams if s.kind == "subtitle"] if probe else []


def subtitle_reasons(item, tags: list[str], keep_indices: list[int] | None = None) -> list[str]:
    reasons = []
    probe = item.probe
    if "Preserve A/V" in tags:
        reasons.append("Preserve A/V protects this source from modification.")
    if not item.revision_id:
        reasons.append("No captured filesystem revision; scan the library first.")
    if item.hardlinks != 1:
        reasons.append("Hardlinked sources or unknown link counts cannot be modified.")
    if Path(item.path).suffix.lower() != ".mkv" or not probe or "matroska" not in probe.container.split(","):
        reasons.append("Only probed MKV sources are supported.")
    if probe:
        video = [s for s in probe.streams if s.kind == "video"]
        if not video or any(s.kind == "data" or s.dispositions.get("attached_pic") for s in probe.streams):
            reasons.append("Unsupported stream layout; no data or attached-picture video streams.")
        # HDR classification is a transcoding constraint, not a remux constraint.
        # All video tracks (including separate DV enhancement tracks) are copied.
        # Validate the actual data, not an incomplete scanner classification.
    indices = {s.index for s in subtitle_tracks(probe)}
    if not indices:
        reasons.append("No embedded subtitles are available.")
    if keep_indices is not None:
        chosen = set(keep_indices)
        if len(chosen) != len(keep_indices) or not chosen <= indices:
            reasons.append("Selection contains duplicate or unknown subtitle stream indices.")
        elif chosen == indices:
            reasons.append("Select at least one subtitle to remove.")
    return reasons
