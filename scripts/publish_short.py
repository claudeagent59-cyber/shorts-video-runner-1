import json
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YOUTUBE_TOKEN_URI = "https://oauth2.googleapis.com/token"


def set_output(key: str, value: str) -> None:
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        return
    delimiter = f"ghadelimiter_{uuid.uuid4().hex}"
    with open(output_file, "a", encoding="utf-8") as output:
        output.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def download_file(url: str, destination: Path) -> None:
    with requests.get(url, stream=True, timeout=(15, 180)) as response:
        response.raise_for_status()
        with destination.open("wb") as file:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    file.write(chunk)
    if destination.stat().st_size == 0:
        raise RuntimeError(f"Downloaded an empty file from {url}")


def validate_asset_url(url: str, session_id: str, filename: str) -> None:
    asset = urlsplit(url)
    supabase = urlsplit(os.environ["SUPABASE_URL"])
    bucket = quote(os.environ["SUPABASE_BUCKET"], safe="")
    expected_path = (
        f"/storage/v1/object/public/{bucket}/{session_id}/{filename}"
    )
    if (
        asset.scheme != "https"
        or asset.hostname != supabase.hostname
        or asset.port != supabase.port
        or asset.path != expected_path
        or asset.query
        or asset.fragment
    ):
        raise ValueError(f"{filename} URL must be its public object in the configured Supabase bucket")


def youtube_credentials() -> Credentials:
    credentials = Credentials(
        token=None,
        refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"],
        token_uri=YOUTUBE_TOKEN_URI,
        client_id=os.environ["YOUTUBE_CLIENT_ID"],
        client_secret=os.environ["YOUTUBE_CLIENT_SECRET"],
        scopes=[YOUTUBE_SCOPE],
    )
    credentials.refresh(Request())
    return credentials


def parse_tags(raw_tags: str) -> list[str]:
    try:
        parsed = json.loads(raw_tags)
    except json.JSONDecodeError:
        parsed = [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
    if not isinstance(parsed, list) or not all(isinstance(tag, str) for tag in parsed):
        raise ValueError("tags must be a JSON array of strings or comma-separated text")
    return parsed


def delete_supabase_assets(session_id: str) -> None:
    supabase_url = os.environ["SUPABASE_URL"].rstrip("/")
    service_key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    bucket = quote(os.environ["SUPABASE_BUCKET"], safe="")
    response = requests.delete(
        f"{supabase_url}/storage/v1/object/{bucket}",
        headers={
            "Authorization": f"Bearer {service_key}",
            "apikey": service_key,
            "Content-Type": "application/json",
        },
        json={
            "prefixes": [
                f"{session_id}/short.mp4",
                f"{session_id}/short_preview.mp4",
                f"{session_id}/thumbnail.png",
            ]
        },
        timeout=120,
    )
    response.raise_for_status()


def publish() -> tuple[str, str]:
    session_id = os.environ["SESSION_ID"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        raise ValueError("SESSION_ID must contain only letters, numbers, underscores, or hyphens")

    with tempfile.TemporaryDirectory(prefix="publish-short-") as temp_dir:
        video_path = Path(temp_dir) / "short.mp4"
        thumbnail_path = Path(temp_dir) / "thumbnail.png"
        video_url = os.environ["VIDEO_URL"]
        thumbnail_url = os.environ["THUMBNAIL_URL"]
        validate_asset_url(video_url, session_id, "short.mp4")
        validate_asset_url(thumbnail_url, session_id, "thumbnail.png")
        download_file(video_url, video_path)
        download_file(thumbnail_url, thumbnail_path)

        title = os.environ["TITLE"]
        description = os.environ["DESCRIPTION"]
        tags = parse_tags(os.environ.get("TAGS", "[]"))
        privacy_status = os.environ.get("PRIVACY_STATUS", "private")
        if privacy_status not in {"private", "unlisted", "public"}:
            raise ValueError("PRIVACY_STATUS must be private, unlisted, or public")

        youtube = build(
            "youtube",
            "v3",
            credentials=youtube_credentials(),
            cache_discovery=False,
        )
        upload = youtube.videos().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": title,
                    "description": description,
                    "tags": tags,
                    "categoryId": "22",
                },
                "status": {"privacyStatus": privacy_status},
            },
            media_body=MediaFileUpload(
                str(video_path), mimetype="video/mp4", resumable=True
            ),
        ).execute()
        video_id = upload["id"]
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(
                str(thumbnail_path), mimetype="image/png"
            ),
        ).execute()

    return video_id, f"https://www.youtube.com/watch?v={video_id}"


def main() -> None:
    status = "failed"
    error = ""
    video_id = ""
    youtube_url = ""
    try:
        if not os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip():
            print("YouTube upload skipped: YOUTUBE_REFRESH_TOKEN is not set")
            status = "skipped"
        else:
            video_id, youtube_url = publish()
            delete_supabase_assets(os.environ["SESSION_ID"])
            status = "completed"
    except Exception as exc:
        error = str(exc)[:1000]
        print(f"Publishing failed: {error}", file=sys.stderr)

    callback_url = os.environ.get("CALLBACK_URL", "").strip()
    if callback_url:
        callback_payload = {
            "youtube_video_id": video_id,
            "youtube_url": youtube_url,
            "status": status,
            "error": error,
        }
        try:
            response = requests.post(
                callback_url,
                json=callback_payload,
                headers={
                    "X-Render-Secret": os.environ["RENDER_CALLBACK_SECRET"],
                    "Content-Type": "application/json",
                },
                timeout=30,
            )
            response.raise_for_status()
        except Exception as exc:
            print(f"Completion callback failed: {exc}", file=sys.stderr)
            if not error:
                error = str(exc)[:1000]
            status = "failed"

    set_output("status", status)
    set_output("youtube_video_id", video_id)
    set_output("youtube_url", youtube_url)
    set_output("error", error)
    if status == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
