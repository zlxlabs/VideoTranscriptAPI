"""CapsWriter SDK samples_total wire-contract tests."""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import websockets
from capswriter_asr import transcribe_file


def _build_normal_wav(ffmpeg: str, out_path: Path) -> Path:
    """Synthesize a clean 1s 16 kHz mono WAV container."""
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000:duration=1",
            "-vn",
            "-c:a",
            "pcm_s16le",
            str(out_path),
        ],
        check=True,
    )
    return out_path


def _build_normal_m4a(ffmpeg: str, out_path: Path) -> Path:
    """Synthesize a clean 1s AAC audio container."""
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000:duration=1",
            "-vn",
            "-c:a",
            "aac",
            str(out_path),
        ],
        check=True,
    )
    return out_path


def _build_mismatched_duration_mp4(ffmpeg: str, out_path: Path) -> Path:
    """Synthesize an MP4 whose container duration (3s) differs from audio samples (1s)."""
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x64:rate=10:duration=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000:duration=1",
            "-c:v",
            "mpeg4",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(out_path),
        ],
        check=True,
    )
    return out_path


def _probe_duration_seconds(ffprobe: str, media_path: Path) -> float:
    """Read container format.duration via independent ffprobe."""
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    return float(payload["format"]["duration"])


async def _count_decoded_samples(ffmpeg: str, media_path: Path) -> int:
    """Count mono 16 kHz samples decoded independently from the fixture."""
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-i",
        str(media_path),
        "-map",
        "0:a:0",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-f",
        "s16le",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdout is not None
    sample_bytes = 0
    while chunk := await process.stdout.read(1024 * 1024):
        sample_bytes += len(chunk)
    return_code = await process.wait()
    if return_code != 0:
        raise RuntimeError(f"independent ffmpeg decode failed with exit code {return_code}")
    assert sample_bytes % 2 == 0
    return sample_bytes // 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture_name", "builder", "decoded_bounds", "min_probed_samples", "duration_relation"),
    [
        ("normal.wav", _build_normal_wav, (16000, 16000), 16000, "exact"),
        ("normal.m4a", _build_normal_m4a, (15000, 18000), None, "none"),
        ("mismatch.mp4", _build_mismatched_duration_mp4, (15000, 18000), 40000, "mismatch"),
    ],
    ids=("normal-wav", "normal-aac", "mismatched-container-duration"),
)
async def test_sdk_final_frame_samples_total_matches_independent_decode(
    fixture_name: str,
    builder,
    decoded_bounds: tuple[int, int],
    min_probed_samples: int | None,
    duration_relation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK's real final WS payload must use decoded samples, not duration."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    assert ffmpeg is not None, "ffmpeg is required for this cross-boundary contract"
    assert ffprobe is not None, "ffprobe is required to verify container duration"

    media_path = builder(ffmpeg, tmp_path / fixture_name)
    probed_duration = _probe_duration_seconds(ffprobe, media_path)
    probed_estimated_samples = round(probed_duration * 16000)
    decoded_samples = await _count_decoded_samples(ffmpeg, media_path)

    min_decoded, max_decoded = decoded_bounds
    if min_decoded == max_decoded:
        assert decoded_samples == min_decoded
    else:
        assert min_decoded <= decoded_samples <= max_decoded

    if min_probed_samples is not None:
        assert probed_estimated_samples >= min_probed_samples

    if duration_relation == "exact":
        assert probed_estimated_samples == decoded_samples == 16000
    elif duration_relation == "mismatch":
        assert probed_estimated_samples != decoded_samples

    # Ensure SDK does not depend on ffprobe during transcribe_file
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_ffprobe = fake_bin / "ffprobe"
    fake_ffprobe.write_text("#!/bin/sh\nexit 1\n", encoding="ascii")
    fake_ffprobe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{Path(ffmpeg).parent}")

    received_final: dict[str, object] | None = None

    async def receive_frames(websocket) -> None:
        nonlocal received_final
        async for message in websocket:
            frame = json.loads(message)
            if frame.get("is_final"):
                received_final = frame
                await websocket.send(
                    json.dumps(
                        {
                            "type": "result",
                            "task_id": frame["task_id"],
                            "is_final": True,
                            "text": "",
                            "tokens": [],
                            "timestamps": [],
                            "duration": 0.0,
                        }
                    )
                )
                return

    with patch("capswriter_asr.client._check_server", new=AsyncMock()):
        async with websockets.serve(
            receive_frames,
            "127.0.0.1",
            0,
            max_size=None,
            ping_interval=None,
        ) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            await transcribe_file(
                media_path,
                f"ws://127.0.0.1:{port}",
                encoding="flac",
                idle_timeout=30.0,
            )

    assert received_final is not None, "WS stub did not receive a final frame"
    print(
        "WS_SERVER_RECEIVED_FINAL_JSON="
        + json.dumps(received_final, ensure_ascii=True, separators=(",", ":"))
    )
    assert received_final["samples_total"] == decoded_samples
    if duration_relation == "mismatch":
        assert received_final["samples_total"] != probed_estimated_samples
