import argparse
from datetime import datetime, timezone
from enum import Enum
import json
import os
import re
import signal
import sys
import time
from typing import Any
from urllib.parse import unquote

import requests
from tqdm import tqdm


class OnlyHavenUtils:
    """Client CLI adapté à l'API OnlyHaven (OpenAPI 3.0.3)."""

    class FileType(Enum):
        VIDEO = {"type": "video", "extensions": [".m4v", ".mp4", ".webm", ".mov"]}
        IMAGE = {"type": "image", "extensions": [".jpg", ".jpeg", ".png", ".gif", ".webp"]}
        SOUND = {"type": "sound", "extensions": [".mp3", ".m4a", ".ogg", ".wav"]}
        ARCHIVE = {"type": "archive", "extensions": [".rar", ".zip", ".7z"]}
        DOCUMENT = {"type": "document", "extensions": [".pdf"]}
        OTHER = {"type": "other", "extensions": []}

        def __str__(self) -> str:
            return self.value["type"]

        @classmethod
        def _missing_(cls, label: Any) -> Any:
            for item in cls:
                if label == item.value["type"]:
                    return item
            return label

        @staticmethod
        def from_str(label: str) -> Any:
            for item in OnlyHavenUtils.FileType:
                if label == item.value["type"]:
                    return item
            return label

    def __init__(
        self,
        site: str,
        service: str = "onlyfans",
        media_base_url: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.site = site.removeprefix("https://").removeprefix("http://").rstrip("/")
        self.service = service
        self.base_url = f"https://{self.site}"
        # À ajuster si l'hébergeur sert les médias sous un préfixe différent de /data
        self.media_base_url = (media_base_url or f"{self.base_url}/data").rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}{path}"
        response = self.session.get(url, params=params, timeout=self.timeout)
        if response.status_code == 404:
            raise FileNotFoundError(f"Ressource introuvable ({url})")
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _classify_file(attachment: dict[str, Any]) -> "OnlyHavenUtils.FileType":
        kind = (attachment.get("kind") or "").lower()
        if kind in ("video",):
            return OnlyHavenUtils.FileType.VIDEO
        if kind in ("image", "gif"):
            return OnlyHavenUtils.FileType.IMAGE
        if kind in ("audio",):
            return OnlyHavenUtils.FileType.SOUND

        filename = attachment.get("originalFilename") or attachment.get("storageKey") or ""
        ext = os.path.splitext(filename.lower())[1]
        for file_type in OnlyHavenUtils.FileType:
            if ext in file_type.value["extensions"]:
                return file_type
        return OnlyHavenUtils.FileType.OTHER

    def _build_media_url(self, attachment: dict[str, Any]) -> str:
        storage_key = (attachment.get("storageKey") or "").lstrip("/")
        if storage_key:
            return f"{self.media_base_url}/{storage_key}"
        sha256 = attachment.get("sha256") or attachment.get("id") or ""
        return f"{self.media_base_url}/{sha256}"

    @staticmethod
    def _clean_title(title: str | None, fallback_id: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9 '\-_]+", "", (title or "").replace("/", "-")).strip()
        return cleaned or fallback_id

    @staticmethod
    def _format_ts(ts: int | float | None) -> str:
        if not ts:
            return "unknown"
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    def get_user_name(self, user_id: str) -> str:
        profile = self._get_json(f"/api/v1/{self.service}/user/{user_id}/profile")
        return profile.get("displayName") or profile.get("name") or user_id

    def get_user_posts(
        self,
        user_id: str,
        from_ts: int | None = None,
        to_ts: int | None = None,
        from_post_id: str | None = None,
        to_post_id: str | None = None,
        reverse_order: bool = False,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        offset = 0
        limit = max(1, min(50, page_size))
        collected: list[dict[str, Any]] = []
        waiting_for_start = bool(from_post_id or from_ts)

        while True:
            payload = self._get_json(
                f"/api/v1/{self.service}/user/{user_id}/posts",
                params={"o": offset, "n": limit},
            )
            posts = payload.get("posts") or []
            if not posts:
                break

            for post in posts:
                post_id = str(post.get("id", ""))
                added = int(post.get("added") or 0)

                if waiting_for_start:
                    matched_id = bool(from_post_id and post_id == from_post_id)
                    matched_ts = bool(from_ts and added >= from_ts)
                    if not (matched_id or matched_ts):
                        continue
                    waiting_for_start = False

                if (to_post_id and post_id == to_post_id) or (to_ts and added and added < to_ts):
                    return collected

                if reverse_order:
                    collected.insert(0, post)
                else:
                    collected.append(post)

            offset += len(posts)
            total = payload.get("total")
            if isinstance(total, int) and offset >= total:
                break

        return collected

    def get_user_files(
        self,
        user_id: str,
        file_type: "OnlyHavenUtils.FileType | None" = None,
        from_ts: int | None = None,
        to_ts: int | None = None,
        from_post_id: str | None = None,
        to_post_id: str | None = None,
        get_size: bool = False,
        reverse_order: bool = False,
    ) -> list[dict[str, Any]]:
        posts = self.get_user_posts(
            user_id=user_id,
            from_ts=from_ts,
            to_ts=to_ts,
            from_post_id=from_post_id,
            to_post_id=to_post_id,
            reverse_order=reverse_order,
        )

        files: list[dict[str, Any]] = []
        seen_urls: set[str] = set()

        for post in posts:
            post_id = str(post.get("id", ""))
            post_title = self._clean_title(post.get("title"), post_id)
            attachments = post.get("attachments") or []

            for idx, att in enumerate(attachments):
                ftype = self._classify_file(att)
                if file_type is not None and ftype != file_type:
                    continue

                url = self._build_media_url(att)
                if url in seen_urls:
                    continue
                seen_urls.add(url)

                name = (
                    att.get("originalFilename")
                    or os.path.basename(att.get("storageKey") or "")
                    or f"{post_id}_{idx}"
                )
                size = att.get("bytes")
                if get_size and size is None:
                    head = self.session.head(url, timeout=self.timeout)
                    size = int(head.headers.get("Content-Length", 0))

                files.append(
                    {
                        "name": name,
                        "full_path": url,
                        "type": ftype,
                        "post_id": post_id,
                        "post_title": post_title,
                        "added": post.get("added"),
                        "published": post.get("published"),
                        "size": int(size) if size is not None else None,
                    }
                )

        return files

    def display_user_files(
        self,
        user_id: str,
        file_type: "OnlyHavenUtils.FileType | None" = None,
        from_ts: int | None = None,
        to_ts: int | None = None,
        from_post_id: str | None = None,
        to_post_id: str | None = None,
        display_size: bool = False,
        reverse_order: bool = False,
    ) -> None:
        files = self.get_user_files(
            user_id=user_id,
            file_type=file_type,
            from_ts=from_ts,
            to_ts=to_ts,
            from_post_id=from_post_id,
            to_post_id=to_post_id,
            get_size=display_size,
            reverse_order=reverse_order,
        )

        total_size = 0
        for f in files:
            size_part = ""
            if display_size and f["size"] is not None:
                total_size += f["size"]
                size_part = f":{f['size']}"
            pub = self._format_ts(f["published"])
            print(f"{pub}:{f['type']}{size_part}:{f['post_title']}:{f['full_path']}:{f['name']}")

        if display_size:
            print(f"Total size:{total_size}")

    def download_user_files(
        self,
        user_id: str,
        file_type: "OnlyHavenUtils.FileType | None" = None,
        from_ts: int | None = None,
        to_ts: int | None = None,
        from_post_id: str | None = None,
        to_post_id: str | None = None,
        overwrite_file: bool = False,
        reverse_order: bool = False,
        quiet: bool = False,
        max_retries: int = 5,
    ) -> None:
        files = self.get_user_files(
            user_id=user_id,
            file_type=file_type,
            from_ts=from_ts,
            to_ts=to_ts,
            from_post_id=from_post_id,
            to_post_id=to_post_id,
            get_size=False,
            reverse_order=reverse_order,
        )
        user_name = unquote(self.get_user_name(user_id))

        counts: dict[str, int] = {}
        for f in files:
            key = f["type"].value["type"]
            counts[key] = counts.get(key, 0) + 1
        for k, v in counts.items():
            print(f"Nb {k}(s) : {v}")

        for f in files:
            directory = os.path.join(user_name, f["post_title"])
            os.makedirs(directory, exist_ok=True)
            file_path = os.path.join(directory, f["name"])
            tmp_path = f"{file_path}.tmp"

            published_ts = int(f["published"] or time.time())

            if not overwrite_file and os.path.isfile(file_path):
                if not quiet:
                    print(f"Download skipped, file already exists : '{file_path}'")
                os.utime(file_path, (published_ts, published_ts))
                continue

            if os.path.isfile(f"{file_path}.ignore"):
                if not quiet:
                    print(f"Download skipped, file ignored : '{file_path}'")
                continue

            retries = 0
            completed = False

            while retries < max_retries and not completed:
                try:
                    headers: dict[str, str] = {}
                    mode = "wb"
                    already = 0
                    if os.path.isfile(tmp_path):
                        already = os.path.getsize(tmp_path)
                        headers["Range"] = f"bytes={already}-"
                        mode = "ab"

                    with self.session.get(
                        f["full_path"],
                        stream=True,
                        headers=headers,
                        timeout=self.timeout,
                    ) as resp:
                        if resp.status_code == 416 and os.path.isfile(tmp_path):
                            os.replace(tmp_path, file_path)
                            completed = True
                            break
                        resp.raise_for_status()

                        content_len = resp.headers.get("Content-Length")
                        total_size = (
                            already + int(content_len)
                            if content_len and resp.status_code == 206
                            else int(content_len or 0)
                        )

                        with open(tmp_path, mode) as out, tqdm(
                            desc=file_path,
                            total=total_size or None,
                            unit="B",
                            unit_scale=True,
                            unit_divisor=1024,
                            initial=already,
                            disable=quiet,
                        ) as bar:
                            for chunk in resp.iter_content(chunk_size=8192):
                                if chunk:
                                    written = out.write(chunk)
                                    bar.update(written)

                    os.replace(tmp_path, file_path)
                    completed = True
                except requests.RequestException as exc:
                    retries += 1
                    if not quiet:
                        print(f"Retry {retries}/{max_retries} for '{file_path}' ({exc})")
                    time.sleep(min(2 * retries, 10))

            if completed:
                os.utime(file_path, (published_ts, published_ts))
            else:
                print(f"Failed to download '{file_path}' after {max_retries} retries.")

    def display_user_links(self, user_id: str) -> None:
        posts = self.get_user_posts(user_id)
        links: set[str] = set()
        for post in posts:
            text = f"{post.get('title') or ''} {post.get('captionText') or ''}"
            for match in re.findall(r"https?://[^\s<>\"']+", text):
                links.add(match.rstrip(".,);]"))
        for link in sorted(links):
            print(link)

    def display_user_collabs(self, user_id: str) -> None:
        posts = self.get_user_posts(user_id)
        handles: set[str] = set()
        for post in posts:
            text = f"{post.get('title') or ''} {post.get('captionText') or ''}"
            for handle in re.findall(r"@[A-Za-z0-9_.\-]+", text):
                handles.add(handle.lower().rstrip(".-"))
        for h in sorted(handles):
            print(h)


def _parse_date_to_ts(value: str) -> int:
    if value.isdigit():
        return int(value)
    dt = datetime.strptime(value, "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _signal_handler(signum: int, frame: Any) -> None:
    print("Program stopped")
    sys.exit(100)


signal.signal(signal.SIGINT, _signal_handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="OnlyHaven CLI utility")
    parser.add_argument("-w", "--web-site", required=True, help="Host API, ex: cum.st")
    parser.add_argument("-u", "--user-id", required=True, help="Identifiant créateur natif")
    parser.add_argument(
        "-s",
        "--service",
        default="onlyfans",
        choices=["onlyfans", "fansly", "patreon"],
        help="Service (défaut: onlyfans)",
    )
    parser.add_argument(
        "-a",
        "--action",
        required=True,
        choices=["download-files", "list-files", "list-collabs", "list-links"],
    )
    parser.add_argument(
        "-ft",
        "--file-type",
        choices=list(OnlyHavenUtils.FileType),
        type=OnlyHavenUtils.FileType.from_str,
    )
    parser.add_argument("--media-base-url", default=None, help="Préfixe URL des fichiers médias")
    parser.add_argument("-fd", "--from-date", type=_parse_date_to_ts, help="'YYYY/MM/DD HH:MM:SS' ou epoch")
    parser.add_argument("-td", "--to-date", type=_parse_date_to_ts, help="'YYYY/MM/DD HH:MM:SS' ou epoch")
    parser.add_argument("-fpi", "--from-post-id")
    parser.add_argument("-tpi", "--to-post-id")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("-owf", "--overwrite-file", action="store_true")
    parser.add_argument("-sfs", "--show-file-size", action="store_true")
    parser.add_argument("-ro", "--reverse-order", action="store_true")

    args = parser.parse_args()
    client = OnlyHavenUtils(
        site=args.web_site,
        service=args.service,
        media_base_url=args.media_base_url,
    )

    try:
        if args.action == "list-files":
            client.display_user_files(
                user_id=args.user_id,
                file_type=args.file_type,
                from_ts=args.from_date,
                to_ts=args.to_date,
                from_post_id=args.from_post_id,
                to_post_id=args.to_post_id,
                display_size=args.show_file_size,
                reverse_order=args.reverse_order,
            )
        elif args.action == "download-files":
            client.download_user_files(
                user_id=args.user_id,
                file_type=args.file_type,
                from_ts=args.from_date,
                to_ts=args.to_date,
                from_post_id=args.from_post_id,
                to_post_id=args.to_post_id,
                overwrite_file=args.overwrite_file,
                reverse_order=args.reverse_order,
                quiet=args.quiet,
            )
        elif args.action == "list-links":
            client.display_user_links(args.user_id)
        elif args.action == "list-collabs":
            client.display_user_collabs(args.user_id)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
