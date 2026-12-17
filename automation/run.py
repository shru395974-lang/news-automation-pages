import os
import re
import sys
import json
import time
import zipfile
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse, unquote
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import base64
import requests

VIDEO_EXTS = (".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpeg", ".mpg")

def env(name, required=True):
    value = os.getenv(name, "").strip()
    if required and not value:
        raise RuntimeError(f"Missing required GitHub variable/secret: {name}")
    return value

def local(tag):
    return tag.rsplit("}", 1)[-1].lower()

def media_urls(xml_text):
    root = ET.fromstring(xml_text)
    title = ""
    for node in root.iter():
        if local(node.tag) == "title" and node.text and node.text.strip():
            title = node.text.strip()
            break
    found = []
    for node in root.iter():
        tag = local(node.tag)
        if tag in ("enclosure", "content", "thumbnail"):
            url = node.attrib.get("url") or node.attrib.get("href")
            mime = (node.attrib.get("type") or "").lower()
            medium = (node.attrib.get("medium") or "").lower()
            if url and (mime.startswith("video/") or medium == "video" or urlparse(url).path.lower().endswith(VIDEO_EXTS)):
                found.append((url, title))
    for node in root.iter():
        if local(node.tag) == "link" and node.text:
            url = node.text.strip()
            if urlparse(url).path.lower().endswith(VIDEO_EXTS):
                found.append((url, title))
    unique, seen = [], set()
    for item in found:
        if item[0] not in seen:
            unique.append(item)
            seen.add(item[0])
    return unique

def safe_name(url, index):
    name = unquote(Path(urlparse(url).path).name) or f"video-{index}.mp4"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:100]
    return name if Path(name).suffix else name + ".mp4"

def refresh_token():
    response = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": env("GOOGLE_CLIENT_ID"),
        "client_secret": env("GOOGLE_CLIENT_SECRET"),
        "refresh_token": env("GOOGLE_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }, timeout=30)
    response.raise_for_status()
    return response.json()["access_token"]

def google_upload(access_token, zip_path, folder_id):
    metadata = {"name": zip_path.name, "mimeType": "application/zip", "parents": [folder_id]}
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Type": "application/zip",
    }
    init = requests.post(
        "https://www.googleapis.com/upload/drive/v3/files",
        params={"uploadType": "resumable", "fields": "id,name,webViewLink"},
        headers=headers, json=metadata, timeout=30)
    init.raise_for_status()
    upload_url = init.headers.get("Location")
    if not upload_url:
        raise RuntimeError("Google Drive did not return a resumable upload URL.")
    with zip_path.open("rb") as stream:
        upload = requests.put(
            upload_url,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/zip"},
            data=stream, timeout=900)
    upload.raise_for_status()
    data = upload.json()
    data.setdefault("webViewLink", f"https://drive.google.com/file/d/{data['id']}/view")
    return data
def send_email(access_token, recipient, subject, body):
    message = MIMEMultipart()
    message["To"] = recipient
    message["Subject"] = subject
    message.attach(MIMEText(body, "plain", "utf-8"))
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    response = requests.post(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"raw": raw}, timeout=30)
    response.raise_for_status()

def main():
    feeds = [x.strip() for x in env("RSS_FEEDS").splitlines() if x.strip()]
    recipient = os.getenv("EMAIL_TO", "shru395974@gmail.com").strip() or "shru395974@gmail.com"
    folder_id = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "1jBGAahjoFzQrQwE5gQRP2keAyTMDZYBB").strip() or "1jBGAahjoFzQrQwE5gQRP2keAyTMDZYBB"
    max_videos = int(os.getenv("MAX_VIDEOS_PER_RUN", "20"))
    max_mb = int(os.getenv("MAX_VIDEO_MB", "500"))
    candidates = []
    for feed in feeds:
        print(f"Reading feed: {feed}")
        response = requests.get(feed, timeout=45, headers={"User-Agent": "NewsAutomation/1.0"})
        response.raise_for_status()
        candidates.extend(media_urls(response.text))
    unique, seen = [], set()
    for url, title in candidates:
        if url not in seen:
            unique.append((url, title))
            seen.add(url)
    unique = unique[:max_videos]
    if not unique:
        raise RuntimeError("No direct video files were found in the configured RSS feeds. Nothing was uploaded or emailed.")
    with tempfile.TemporaryDirectory() as temp:
        temp_path = Path(temp)
        zip_path = temp_path / f"news-videos-{time.strftime('%Y%m%d-%H%M')}.zip"
        downloaded = []
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, (url, title) in enumerate(unique, 1):
                try:
                    response = requests.get(url, stream=True, timeout=(30, 180), headers={"User-Agent": "NewsAutomation/1.0"})
                    response.raise_for_status()
                    content_type = response.headers.get("Content-Type", "").lower()
                    if not (content_type.startswith("video/") or urlparse(url).path.lower().endswith(VIDEO_EXTS)):
                        print(f"Skipping non-video response: {url}")
                        continue
                    target = temp_path / safe_name(url, index)
                    total = 0
                    with target.open("wb") as output:
                        for chunk in response.iter_content(1024 * 1024):
                            if chunk:
                                total += len(chunk)
                                if total > max_mb * 1024 * 1024:
                                    raise RuntimeError(f"Video exceeds MAX_VIDEO_MB ({max_mb} MB)")
                                output.write(chunk)
                    if total:
                        archive.write(target, arcname=f"{index:02d}-{target.name}")
                        downloaded.append((target.name, title, total))
                        print(f"Downloaded {target.name} ({total} bytes)")
                except Exception as exc:
                    print(f"Could not download {url}: {exc}")
        if not downloaded:
            raise RuntimeError("No downloadable direct video files were found in the configured RSS feeds.")
        token = refresh_token()
        drive_file = google_upload(token, zip_path, folder_id)
        body = "\n".join([
            "התקבל עדכון אוטומטי של סרטוני חדשות.", "",
            f"מספר קבצים שנכללו: {len(downloaded)}",
            f"קובץ ZIP: {drive_file['name']}",
            f"קישור ל-Google Drive: {drive_file['webViewLink']}", "",
            "הקובץ מכיל סרטונים ישירים שנמצאו במקורות ה-RSS והיו ניתנים להורדה."
        ])
        send_email(token, recipient, "עדכון חדשות – קובצי וידאו", body)
        print(f"Uploaded to Drive: {drive_file['webViewLink']}")
        print(f"Notification sent to: {recipient}")

if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
