import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
import edge_tts
import requests
from PIL import Image, ImageDraw, ImageFont

WORK_DIR = Path("/tmp/short_build")
WORK_DIR.mkdir(parents=True, exist_ok=True)
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def set_output(key: str, value: str) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            if "\n" in value:
                f.write(f"{key}<<EOF\n{value}\nEOF\n")
            else:
                f.write(f"{key}={value}\n")


async def generate_tts(text: str, out_mp3: Path) -> None:
    communicate = edge_tts.Communicate(text or "Automated Short", "en-US-ChristopherNeural")
    await communicate.save(str(out_mp3))


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return max(float(res.stdout.strip()), 1.0)


def render_scene_frame(scene: dict, index: int, out_png: Path) -> None:
    w, h = 1080, 1920
    palette = [(24, 32, 56), (42, 28, 64), (20, 52, 58), (58, 34, 34)]
    bg = palette[index % len(palette)]
    img = Image.new("RGB", (w, h), color=bg)
    draw = ImageDraw.Draw(img)

    try:
        font_big = ImageFont.truetype(FONT_PATH, 54)
        font_small = ImageFont.truetype(FONT_PATH, 34)
    except OSError:
        font_big = ImageFont.load_default()
        font_small = ImageFont.load_default()

    caption = scene.get("caption") or scene.get("narration") or f"Scene {index + 1}"
    visual = scene.get("visual_prompt") or ""

    wrapped_cap = "\n".join(textwrap.wrap(caption, width=26))
    wrapped_vis = "\n".join(textwrap.wrap(visual[:180], width=38))

    draw.multiline_text((90, 420), wrapped_vis, fill=(180, 200, 220), font=font_small, spacing=12)
    draw.multiline_text((90, 1180), wrapped_cap, fill=(255, 255, 255), font=font_big, spacing=16)
    img.save(out_png)


def upload_to_supabase(local_path: Path, remote_path: str, content_type: str) -> str:
    supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
    service_key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    bucket = os.environ.get("SUPABASE_BUCKET") or "shorts-renders"

    upload_url = f"{supabase_url}/storage/v1/object/{bucket}/{remote_path}"
    headers = {
        "Authorization": f"Bearer {service_key}",
        "apikey": service_key,
        "Content-Type": content_type,
        "x-upsert": "true",
    }
    with open(local_path, "rb") as f:
        resp = requests.post(upload_url, headers=headers, data=f, timeout=120)
    resp.raise_for_status()
    return f"{supabase_url}/storage/v1/object/public/{bucket}/{remote_path}"


def main() -> None:
    try:
        raw_payload = json.loads(os.environ["PAYLOAD_JSON"])
        session_id = os.environ["SESSION_ID"]

        title = raw_payload.get("title", "Untitled Short")
        description = raw_payload.get("description", "#Shorts")
        tags = raw_payload.get("tags", ["shorts"])
        inner = raw_payload.get("payload", raw_payload)
        scenes = inner.get("scenes") or [
            {
                "scene_id": 1,
                "narration": inner.get("voiceover_text", title),
                "caption": title,
                "visual_prompt": description,
            }
        ]

        clip_paths = []
        for idx, scene in enumerate(scenes):
            narration = scene.get("narration") or scene.get("caption") or title
            audio_file = WORK_DIR / f"scene_{idx}.mp3"
            frame_file = WORK_DIR / f"scene_{idx}.png"
            clip_file = WORK_DIR / f"clip_{idx}.mp4"

            asyncio.run(generate_tts(narration, audio_file))
            dur = get_audio_duration(audio_file)
            render_scene_frame(scene, idx, frame_file)

            subprocess.run(
                [
                    "ffmpeg", "-y", "-loop", "1", "-i", str(frame_file),
                    "-i", str(audio_file), "-c:v", "libx264", "-tune", "stillimage",
                    "-c:a", "aac", "-b:a", "128k", "-pix_fmt", "yuv420p",
                    "-vf", "scale=1080:1920", "-t", f"{dur:.2f}", "-shortest",
                    str(clip_file),
                ],
                check=True,
            )
            clip_paths.append(clip_file)

        concat_list = WORK_DIR / "concat.txt"
        with open(concat_list, "w", encoding="utf-8") as f:
            for cp in clip_paths:
                f.write(f"file '{cp}'\n")

        final_mp4 = WORK_DIR / "final_short.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c:v", "libx264", "-crf", "26", "-preset", "fast",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                str(final_mp4),
            ],
            check=True,
        )

        # Keep file under 20 MB for Telegram preview compatibility
        if final_mp4.stat().st_size > 19 * 1024 * 1024:
            compressed_mp4 = WORK_DIR / "final_short_compressed.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(final_mp4),
                    "-c:v", "libx264", "-crf", "31", "-preset", "fast",
                    "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                    str(compressed_mp4),
                ],
                check=True,
            )
            final_mp4 = compressed_mp4

        thumb_png = WORK_DIR / "scene_0.png"
        video_url = upload_to_supabase(final_mp4, f"{session_id}/short.mp4", "video/mp4")
        thumb_url = upload_to_supabase(thumb_png, f"{session_id}/thumbnail.png", "image/png")

        set_output("status", "completed")
        set_output("video_url", video_url)
        set_output("thumbnail_url", thumb_url)
        set_output("title", title)
        set_output("description", description)
        set_output("tags_json", json.dumps(tags))
    except Exception as exc:
        set_output("status", "failed")
        set_output("error", str(exc)[:500])
        sys.exit(1)


if __name__ == "__main__":
    main()
