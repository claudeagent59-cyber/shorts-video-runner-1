# Shorts Video Runner

This repository renders vertical videos on GitHub Actions, stores the render
artifacts in Supabase Storage, and can publish the full-quality video to YouTube.
No local computer needs to remain online.

## GitHub Actions secrets

Add these repository secrets under **Settings → Secrets and variables → Actions**:

| Secret | Purpose |
| --- | --- |
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_SERVICE_ROLE_KEY` | Service-role key for uploading and deleting storage objects |
| `SUPABASE_BUCKET` | Supabase Storage bucket used for rendered files |
| `RENDER_CALLBACK_SECRET` | Value sent in the `X-Render-Secret` callback header |
| `YOUTUBE_CLIENT_ID` | OAuth client ID for YouTube Data API v3 |
| `YOUTUBE_CLIENT_SECRET` | OAuth client secret |
| `YOUTUBE_REFRESH_TOKEN` | OAuth refresh token authorized for the channel |

The Supabase bucket must allow public reads for the generated asset URLs to be
downloadable by the publishing runner. Keep its service-role key and YouTube
OAuth credentials in GitHub Secrets; do not put credentials in workflow inputs.

## Render a short

Run **Actions → Render YouTube Short → Run workflow** and provide:

- `chat_id` and `session_id`
- `callback_url` (leave empty to skip the callback)
- `payload`, a JSON object with optional `title`, `description`, `tags`, and a
  `payload` object containing `scenes` or `voiceover_text`
- `resolution`: `1080x1920` by default, or `2160x3840`

The `render-short.yml` workflow checks out this repository and
`claudeagent59-cyber/claude-animated-shorts`, installs Python and ffmpeg
dependencies, then runs `scripts/render_short.py`. It generates edge-tts
voiceover, scene visuals, a 1080x1920 PNG thumbnail, and the full-quality H.264
MP4 at the selected resolution. It separately encodes a Telegram preview below
20 MiB. The files are uploaded to `{session_id}/short.mp4`,
`{session_id}/short_preview.mp4`, and `{session_id}/thumbnail.png`. The workflow
posts render status and URLs to the callback URL, when provided.

## Publish a short

Run **Actions → Publish YouTube Short → Run workflow** with the `session_id`,
full-quality `video_url`, `thumbnail_url`, title, description, tags, and desired
privacy status (`private` by default). Supply `callback_url` if completion
notifications are needed.

The `publish-short.yml` workflow downloads the full-quality video and thumbnail
on the GitHub Actions runner, uploads them through the YouTube Data API v3,
applies the custom thumbnail, then deletes the three Supabase storage objects
for that session. Artifacts remain in storage if publishing fails, so the
workflow can be retried. If `YOUTUBE_REFRESH_TOKEN` is empty, the workflow
skips YouTube and leaves the Supabase assets in place. When configured, the
script posts the YouTube video ID, URL, status, and any error to the callback
URL using the `X-Render-Secret` header.
