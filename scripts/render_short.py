import asyncio
import json
import os
import re
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path
from urllib.parse import quote

import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFont

WORK_DIR = Path("/tmp/short_build")
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
PREVIEW_LIMIT = 20 * 1024 * 1024
RESOLUTIONS = {"1080x1920": (1080, 1920), "2160x3840": (2160, 3840)}


def set_output(key: str, value: str) -> None:
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        return
    delimiter = f"ghadelimiter_{uuid.uuid4().hex}"
    with open(output_file, "a", encoding="utf-8") as output:
        output.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


async def generate_tts(text: str, out_mp3: Path) -> None:
    await edge_tts.Communicate(
        text or "Automated Short",
        os.environ.get("TTS_VOICE", "en-US-ChristopherNeural"),
    ).save(str(out_mp3))


def get_audio_duration(audio_path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return max(float(result.stdout.strip()), 1.0)


def render_scene_frame(scene: dict, index: int, out_png: Path) -> None:
    width, height = (1080, 1920)
    palette = [(24, 32, 56), (42, 28, 64), (20, 52, 58), (58, 34, 34)]
    image = Image.new("RGB", (width, height), color=palette[index % len(palette)])
    draw = ImageDraw.Draw(image)
    try:
        font_big = ImageFont.truetype(FONT_PATH, 54)
        font_small = ImageFont.truetype(FONT_PATH, 34)
    except OSError:
        font_big = ImageFont.load_default()
        font_small = ImageFont.load_default()

    caption = str(scene.get("caption") or scene.get("narration") or f"Scene {index + 1}")
    visual = str(scene.get("visual_prompt") or "")
    draw.multiline_text(
        (90, 420), "\n".join(textwrap.wrap(visual[:180], width=38)),
        fill=(180, 200, 220), font=font_small, spacing=12,
    )
    draw.multiline_text(
        (90, 1180), "\n".join(textwrap.wrap(caption, width=26)),
        fill=(255, 255, 255), font=font_big, spacing=16,
    )
    image.save(out_png)


def upload_to_supabase(local_path: Path, remote_path: str, content_type: str) -> str:
    supabase_url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    bucket = os.environ.get("SUPABASE_BUCKET", "").strip().strip("/")
    if not supabase_url.startswith("https://"):
        raise ValueError("SUPABASE_URL must start with https://")
    if not service_key:
        raise ValueError("SUPABASE_SERVICE_ROLE_KEY must not be empty")
    if not bucket:
        raise ValueError("SUPABASE_BUCKET must not be empty")

    encoded_path = quote(remote_path, safe="/")
    response = requests.post(
        f"{supabase_url}/storage/v1/object/{quote(bucket, safe='')}/{encoded_path}",
        headers={
            "Authorization": f"Bearer {service_key}",
            "apikey": service_key,
            "Content-Type": content_type,
            "x-upsert": "true",
        },
        data=local_path.read_bytes(),
        timeout=120,
    )
    response.raise_for_status()
    return (
        f"{supabase_url}/storage/v1/object/public/"
        f"{quote(bucket, safe='')}/{encoded_path}"
    )


def encode_preview(source: Path, output: Path) -> None:
    for scale_down in (False, True):
        for crf in range(31, 37):
            output.unlink(missing_ok=True)
            command = [
                "ffmpeg", "-y", "-i", str(source),
                "-c:v", "libx264", "-crf", str(crf), "-preset", "medium",
                "-c:a", "aac", "-b:a", "96k",
            ]
            if scale_down:
                command.extend(
                    ["-vf", f"scale=720:1280:force_original_aspect_ratio=decrease,"
                     "pad=720:1280:(ow-iw)/2:(oh-ih)/2"]
                )
            command.extend(["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)])
            subprocess.run(command, check=True, capture_output=True, text=True)
            if output.stat().st_size < PREVIEW_LIMIT:
                return
    raise RuntimeError("Could not encode Telegram preview below 20 MiB")


def main() -> None:
    try:
        raw_payload = json.loads(os.environ["PAYLOAD_JSON"])
        session_id = os.environ["SESSION_ID"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
            raise ValueError("SESSION_ID must contain only letters, numbers, underscores, or hyphens")
        resolution = os.environ.get("RESOLUTION", "1080x1920")
        if resolution not in RESOLUTIONS:
            raise ValueError(f"Unsupported resolution: {resolution}")
        width, height = RESOLUTIONS[resolution]
        if not isinstance(raw_payload, dict):
            raise ValueError("PAYLOAD_JSON must contain a JSON object")

        title = str(raw_payload.get("title", "Untitled Short"))
        description = str(raw_payload.get("description", "#Shorts"))
        tags = raw_payload.get("tags", ["shorts"])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("tags must be a JSON array of strings")
        inner = raw_payload.get("payload", raw_payload)
        if not isinstance(inner, dict):
            raise ValueError("payload must be a JSON object")
        scenes = inner.get("scenes") or [{
            "narration": inner.get("voiceover_text", title),
            "caption": title,
            "visual_prompt": description,
        }]
        if not isinstance(scenes, list) or not scenes:
            raise ValueError("payload scenes must be a non-empty list")
        if not all(isinstance(scene, dict) for scene in scenes):
            raise ValueError("Every scene must be a JSON object")

        WORK_DIR.mkdir(parents=True, exist_ok=True)
        clip_paths = []
        thumbnail_path = WORK_DIR / "thumbnail.png"
        for index, scene in enumerate(scenes):
            audio_path = WORK_DIR / f"scene_{index}.mp3"
            frame_path = WORK_DIR / f"scene_{index}.png"
            clip_path = WORK_DIR / f"clip_{index}.mp4"
            asyncio.run(generate_tts(
                str(scene.get("narration") or scene.get("caption") or title),
                audio_path,
            ))
            duration = get_audio_duration(audio_path)
            render_scene_frame(scene, index, frame_path)
            if index == 0:
                with Image.open(frame_path) as thumbnail:
                    thumbnail.save(thumbnail_path, format="PNG", optimize=True)

            subprocess.run(
                [
                    "ffmpeg", "-y", "-loop", "1", "-i", str(frame_path),
                    "-i", str(audio_path), "-c:v", "libx264", "-tune", "stillimage",
                    "-c:a", "aac", "-b:a", "128k",
                    "-vf", f"scale={width}:{height}", "-t", f"{duration:.2f}",
                    "-shortest", "-pix_fmt", "yuv420p", str(clip_path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            clip_paths.append(clip_path)

        concat_path = WORK_DIR / "concat.txt"
        concat_path.write_text(
            "".join(f"file '{path}'\n" for path in clip_paths),
            encoding="utf-8",
        )
        full_video = WORK_DIR / "short.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_path),
                "-c:v", "libx264", "-crf", "26", "-preset", "fast",
                "-c:a", "aac", "-b:a", "128k", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(full_video),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        preview_video = WORK_DIR / "short_preview.mp4"
        encode_preview(full_video, preview_video)
        video_url = upload_to_supabase(full_video, f"{session_id}/short.mp4", "video/mp4")
        preview_url = upload_to_supabase(
            preview_video, f"{session_id}/short_preview.mp4", "video/mp4"
        )
        thumbnail_url = upload_to_supabase(
            thumbnail_path, f"{session_id}/thumbnail.png", "image/png"
        )

        set_output("status", "completed")
        set_output("video_url", video_url)
        set_output("preview_video_url", preview_url)
        set_output("thumbnail_url", thumbnail_url)
        set_output("title", title)
        set_output("description", description)
        set_output("tags_json", json.dumps(tags))
    except Exception as exc:
        set_output("status", "failed")
        set_output("error", str(exc)[:500])
        print(f"Render failed: {str(exc)[:500]}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
