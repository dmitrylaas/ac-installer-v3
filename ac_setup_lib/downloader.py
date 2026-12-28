from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import html
import json
import logging
import os
from pathlib import Path
import re
import ssl
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen

from . import SetupError
from .manifest import ARCHIVE_EXTENSIONS


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/132.0.0.0 Safari/537.36 AC-Setup/3.0"
)

YANDEX_PUBLIC_RESOURCES_API = (
    "https://cloud-api.yandex.net/v1/disk/public/resources"
)
YANDEX_PUBLIC_DOWNLOAD_API = (
    "https://cloud-api.yandex.net/v1/disk/public/resources/download"
)

_ARCHIVE_MAGIC_SIGNATURES: tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
)


def _format_size(num_bytes: int) -> str:
    value = float(max(num_bytes, 0))
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024.0 or unit == "ГБ":
            return f"{value:.1f} {unit}" if unit != "Б" else f"{int(value)} {unit}"
        value /= 1024.0
    return f"{num_bytes} Б"


def _is_valid_archive_file(path: Path) -> bool:
    """Проверяет magic bytes скачанного файла, чтобы отсечь HTML-страницы ошибок."""
    try:
        with path.open("rb") as f:
            head = f.read(16)
    except OSError:
        return False
    return any(head.startswith(sig) for sig in _ARCHIVE_MAGIC_SIGNATURES)


def _normalize_asset_name(name: str) -> str:
    """Нормализует имя файла релиза GitHub (учитывает замену пробелов на точки/подчёркивания)."""
    return re.sub(r"[\s._-]+", "", name.strip().lower())


class HttpDownloader:
    """Надёжный HTTP-загрузчик на стандартной библиотеке: ретраи, зеркала, .tmp + os.replace."""

    def __init__(
        self,
        logger: logging.Logger,
        timeout: float = 60.0,
        max_retries: int = 3,
        chunk_size: int = 128 * 1024,
    ) -> None:
        self._logger = logger
        self._timeout = timeout
        self._max_retries = max_retries
        self._chunk_size = chunk_size
        self._ssl_ctx = ssl.create_default_context()

    def _build_request(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> Request:
        req_headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "*/*",
        }
        if headers:
            req_headers.update(headers)
        return Request(url, headers=req_headers, method="GET")

    def fetch_text(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        """Загружает текстовую/HTML-страницу с ретраями. Возвращает (final_url, body_text)."""
        merged_headers = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        if headers:
            merged_headers.update(headers)

        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                req = self._build_request(url, merged_headers)
                with urlopen(req, timeout=self._timeout, context=self._ssl_ctx) as resp:
                    final_url = str(resp.geturl() or url)
                    body = resp.read().decode("utf-8", errors="replace")
                return final_url, body
            except HTTPError as exc:
                last_error = exc
                self._logger.debug(
                    "HTTP %s при запросе %s (попытка %d/%d)",
                    exc.code,
                    url,
                    attempt,
                    self._max_retries,
                )
                if exc.code in (400, 401, 403, 404, 410):
                    break
            except (URLError, TimeoutError, ssl.SSLError, OSError) as exc:
                last_error = exc
                self._logger.debug(
                    "Сетевая ошибка при запросе %s (попытка %d/%d): %s",
                    url,
                    attempt,
                    self._max_retries,
                    exc,
                )

            if attempt < self._max_retries:
                time.sleep(2**attempt)

        raise SetupError(f"Не удалось получить страницу {url}: {last_error}")

    def fetch_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Загружает и декодирует JSON-ответ с ретраями и экспоненциальной паузой."""
        merged_headers = {"Accept": "application/json"}
        if headers:
            merged_headers.update(headers)

        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                req = self._build_request(url, merged_headers)
                with urlopen(req, timeout=self._timeout, context=self._ssl_ctx) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise SetupError(f"Неожиданный формат JSON-ответа от {url}")
                return parsed
            except HTTPError as exc:
                last_error = exc
                self._logger.debug(
                    "HTTP %s при запросе %s (попытка %d/%d)",
                    exc.code,
                    url,
                    attempt,
                    self._max_retries,
                )
                if exc.code in (400, 401, 403, 404, 410):
                    break
            except (
                URLError,
                TimeoutError,
                ssl.SSLError,
                OSError,
                json.JSONDecodeError,
            ) as exc:
                last_error = exc
                self._logger.debug(
                    "Сетевая ошибка при запросе %s (попытка %d/%d): %s",
                    url,
                    attempt,
                    self._max_retries,
                    exc,
                )

            if attempt < self._max_retries:
                time.sleep(2**attempt)

        raise SetupError(f"Не удалось получить данные с {url}: {last_error}")

    def _render_progress(
        self,
        label: str,
        downloaded: int,
        total: int,
        started_at: float,
    ) -> None:
        elapsed = max(time.monotonic() - started_at, 0.001)
        speed_mb = (downloaded / (1024 * 1024)) / elapsed
        if total > 0:
            pct = min(100.0, (downloaded * 100.0) / total)
            bar_len = 24
            filled = int(bar_len * pct / 100.0)
            bar = "#" * filled + "-" * (bar_len - filled)
            line = (
                f"\r  {label}: [{bar}] {pct:5.1f}% "
                f"({_format_size(downloaded)} / {_format_size(total)}, {speed_mb:.1f} МБ/с)"
            )
        else:
            line = (
                f"\r  {label}: {_format_size(downloaded)} "
                f"({speed_mb:.1f} МБ/с)"
            )
        sys.stdout.write(line + "   ")
        sys.stdout.flush()

    def _download_single_url(
        self,
        url: str,
        dest_path: Path,
        expected_archive: bool,
        progress_label: str,
    ) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_name(dest_path.name + ".tmp")

        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            tmp_path.unlink(missing_ok=True)
            printed_progress = False
            try:
                req = self._build_request(url)
                with urlopen(req, timeout=self._timeout, context=self._ssl_ctx) as resp:
                    total_hdr = resp.headers.get("Content-Length")
                    total_bytes = int(total_hdr) if total_hdr and total_hdr.isdigit() else 0
                    downloaded = 0
                    started_at = time.monotonic()
                    last_draw = 0.0

                    with tmp_path.open("wb") as out_f:
                        while True:
                            chunk = resp.read(self._chunk_size)
                            if not chunk:
                                break
                            out_f.write(chunk)
                            downloaded += len(chunk)

                            now = time.monotonic()
                            if now - last_draw >= 0.15:
                                self._render_progress(
                                    progress_label,
                                    downloaded,
                                    total_bytes,
                                    started_at,
                                )
                                printed_progress = True
                                last_draw = now

                    if printed_progress or downloaded > 0:
                        self._render_progress(
                            progress_label,
                            downloaded,
                            total_bytes or downloaded,
                            started_at,
                        )
                        sys.stdout.write("\n")
                        sys.stdout.flush()

                if downloaded == 0:
                    raise SetupError("Сервер вернул пустой файл (0 байт).")

                if expected_archive and not _is_valid_archive_file(tmp_path):
                    raise SetupError(
                        "Скачанный файл не является корректным архивом "
                        "(возможно, сервер вернул HTML-страницу или блокировку)."
                    )

                os.replace(tmp_path, dest_path)
                self._logger.debug(
                    "Успешно скачан файл %s (%d байт) с %s",
                    dest_path,
                    downloaded,
                    url,
                )
                return dest_path

            except HTTPError as exc:
                if printed_progress:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                last_error = exc
                self._logger.debug(
                    "HTTP %s при скачивании %s (попытка %d/%d)",
                    exc.code,
                    url,
                    attempt,
                    self._max_retries,
                )
                tmp_path.unlink(missing_ok=True)
                if exc.code in (400, 401, 403, 404, 410):
                    break
            except (URLError, TimeoutError, ssl.SSLError, OSError, SetupError) as exc:
                if printed_progress:
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                last_error = exc
                self._logger.debug(
                    "Ошибка при скачивании %s (попытка %d/%d): %s",
                    url,
                    attempt,
                    self._max_retries,
                    exc,
                )
                tmp_path.unlink(missing_ok=True)

            if attempt < self._max_retries:
                delay = 2**attempt
                self._logger.info(
                    "  Повторная попытка (%d/%d) через %d сек...",
                    attempt + 1,
                    self._max_retries,
                    delay,
                )
                time.sleep(delay)

        raise SetupError(f"Ошибка загрузки с {url}: {last_error}")

    def download_file(
        self,
        urls: Sequence[str],
        dest_path: Path,
        expected_archive: bool = True,
        progress_label: str = "Загрузка",
    ) -> Path:
        """Скачивает файл, последовательно перебирая основную ссылку и резервные зеркала."""
        if not urls:
            raise SetupError(f"Не задан ни один URL для загрузки: {progress_label}")

        errors: list[str] = []
        for idx, url in enumerate(urls, start=1):
            if idx > 1:
                self._logger.info("  Переключение на резервное зеркало: %s", url)
            try:
                return self._download_single_url(
                    url=url,
                    dest_path=dest_path,
                    expected_archive=expected_archive,
                    progress_label=progress_label,
                )
            except SetupError as exc:
                errors.append(str(exc))
                self._logger.warning("  Зеркало недоступно (%s): %s", url, exc)

        joined = "; ".join(errors)
        raise SetupError(
            f"Не удалось скачать '{progress_label}' ни с одного источника. Детали: {joined}"
        )


class GitHubReleaseClient:
    """
    Получает ссылку на архив последнего релиза GitHub.
    Приоритет — веб-редирект releases/latest + expanded_assets (обходит HTTP 403
    лимит анонимных запросов api.github.com), резерв — официальный GitHub Releases API.
    Поддерживает точный фильтр имени файла asset_name_filter (например, 'Content Manager.zip').
    """

    def __init__(self, downloader: HttpDownloader, logger: logging.Logger) -> None:
        self._downloader = downloader
        self._logger = logger

    def _extract_download_hrefs(
        self,
        html_text: str,
        repo: str,
    ) -> list[tuple[str, str]]:
        """Ищет ссылки вида /<repo>/releases/download/<tag>/<file> в HTML-разметке."""
        pattern = re.compile(
            r'href="((?:https://github\.com)?/'
            + re.escape(repo)
            + r'/releases/download/[^"]+)"',
            re.IGNORECASE,
        )
        found: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_href in pattern.findall(html_text):
            cleaned = html.unescape(raw_href).strip()
            full_url = (
                cleaned
                if cleaned.lower().startswith("http")
                else f"https://github.com{cleaned}"
            )
            if full_url in seen:
                continue
            seen.add(full_url)
            asset_name = unquote(full_url.split("?", 1)[0].rsplit("/", 1)[-1])
            if asset_name:
                found.append((asset_name, full_url))
        return found

    def _select_matching_asset(
        self,
        assets: Sequence[tuple[str, str]],
        preferred_extensions: tuple[str, ...],
        asset_name_filter: str = "",
    ) -> tuple[str, str] | None:
        """Выбирает нужный архив из списка ассетов релиза с учётом asset_name_filter."""
        cleaned_filter = asset_name_filter.strip()
        if cleaned_filter:
            target_norm = _normalize_asset_name(cleaned_filter)
            target_stem_norm = _normalize_asset_name(Path(cleaned_filter).stem)

            # 1. Точное совпадение (без учёта регистра и пробелов/точек/подчёркиваний)
            for asset_name, dl_url in assets:
                if _normalize_asset_name(asset_name) == target_norm:
                    return asset_name, dl_url

            # 2. Совпадение начала имени (например, с суффиксом версии), исключая debug/pdb-архивы
            excluded_tokens = ("pdb", "symbol", "debug", "source")
            for ext in preferred_extensions:
                for asset_name, dl_url in assets:
                    if not asset_name.lower().endswith(ext):
                        continue
                    stem_norm = _normalize_asset_name(Path(asset_name).stem)
                    if any(tok in stem_norm and tok not in target_stem_norm for tok in excluded_tokens):
                        continue
                    if target_stem_norm and stem_norm.startswith(target_stem_norm):
                        return asset_name, dl_url

            return None

        for ext in preferred_extensions:
            for asset_name, dl_url in assets:
                if asset_name.lower().endswith(ext):
                    return asset_name, dl_url
        return None

    def _get_via_web_redirect(
        self,
        repo: str,
        preferred_extensions: tuple[str, ...],
        asset_name_filter: str = "",
    ) -> tuple[str, str, str]:
        latest_url = f"https://github.com/{repo}/releases/latest"
        final_url, release_html = self._downloader.fetch_text(latest_url)

        tag_match = re.search(r"/releases/tag/([^/?#]+)", final_url)
        tag_name = unquote(tag_match.group(1)) if tag_match else "latest"

        assets = self._extract_download_hrefs(release_html, repo)
        if not assets and tag_match:
            expanded_url = (
                f"https://github.com/{repo}/releases/expanded_assets/{tag_match.group(1)}"
            )
            self._logger.debug("Запрос списка файлов релиза без API: %s", expanded_url)
            _, expanded_html = self._downloader.fetch_text(
                expanded_url,
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assets = self._extract_download_hrefs(expanded_html, repo)

        selected = self._select_matching_asset(
            assets,
            preferred_extensions=preferred_extensions,
            asset_name_filter=asset_name_filter,
        )
        if selected is not None:
            asset_name, dl_url = selected
            self._logger.debug(
                "GitHub Web (%s, %s): выбран файл %s",
                repo,
                tag_name,
                asset_name,
            )
            return tag_name, asset_name, dl_url

        filter_desc = f" (фильтр: '{asset_name_filter}')" if asset_name_filter else ""
        raise SetupError(
            f"На веб-странице релиза GitHub ({repo}, {tag_name}) не найдено подходящих архивов"
            f"{filter_desc} с расширениями {preferred_extensions}."
        )

    def _get_via_api(
        self,
        repo: str,
        preferred_extensions: tuple[str, ...],
        asset_name_filter: str = "",
    ) -> tuple[str, str, str]:
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        data = self._downloader.fetch_json(
            api_url,
            headers={"Accept": "application/vnd.github+json"},
        )
        tag_name = str(data.get("tag_name") or "latest")
        raw_assets = data.get("assets")
        if not isinstance(raw_assets, list) or not raw_assets:
            raise SetupError(
                f"В последнем релизе GitHub API ({repo}, {tag_name}) нет прикреплённых архивов."
            )

        pairs: list[tuple[str, str]] = []
        for asset in raw_assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            dl_url = str(asset.get("browser_download_url") or "")
            if name and dl_url:
                pairs.append((name, dl_url))

        selected = self._select_matching_asset(
            pairs,
            preferred_extensions=preferred_extensions,
            asset_name_filter=asset_name_filter,
        )
        if selected is not None:
            name, dl_url = selected
            self._logger.debug(
                "GitHub API (%s, %s): выбран файл %s",
                repo,
                tag_name,
                name,
            )
            return tag_name, name, dl_url

        filter_desc = f" (фильтр: '{asset_name_filter}')" if asset_name_filter else ""
        raise SetupError(
            f"В релизе GitHub API ({repo}, {tag_name}) нет подходящих архивов"
            f"{filter_desc} с расширениями {preferred_extensions}."
        )

    def get_latest_release_asset(
        self,
        repo: str,
        preferred_extensions: tuple[str, ...] = ARCHIVE_EXTENSIONS,
        asset_name_filter: str = "",
    ) -> tuple[str, str, str]:
        """Возвращает (tag_name, asset_name, browser_download_url) без риска API 403."""
        web_err: Exception | None = None
        try:
            return self._get_via_web_redirect(
                repo,
                preferred_extensions=preferred_extensions,
                asset_name_filter=asset_name_filter,
            )
        except SetupError as exc:
            web_err = exc
            self._logger.debug(
                "Веб-метод GitHub для %s не сработал (%s), пробуем API...",
                repo,
                exc,
            )

        try:
            return self._get_via_api(
                repo,
                preferred_extensions=preferred_extensions,
                asset_name_filter=asset_name_filter,
            )
        except SetupError as api_err:
            raise SetupError(
                f"Не удалось получить последний релиз {repo} (Web: {web_err}; API: {api_err})."
            ) from api_err


@dataclass(frozen=True)
class YandexUnit:
    """Единица загрузки SMP Racing: отдельная папка (скачивается как ZIP) или файл-архив."""

    remote_path: str
    name: str
    item_type: str  # "dir" | "file"
    target_rel: str
    modified: str
    md5: str
    size: int

    @property
    def fingerprint(self) -> str:
        if self.md5:
            return f"md5:{self.md5}"
        return f"meta:{self.item_type}:{self.size}:{self.modified}"


class YandexDiskClient:
    """
    Клиент Yandex Disk Public API с пагинацией.
    Загружает ветку '/В сборе' (content/cars/*, content/tracks/*, content/fonts, extension)
    поштучно компактными ZIP-пакетами, не дублируя '/По отдельности'.
    """

    def __init__(self, downloader: HttpDownloader, logger: logging.Logger) -> None:
        self._downloader = downloader
        self._logger = logger

    def _list_folder_items(
        self,
        public_url: str,
        remote_path: str = "",
        page_limit: int = 100,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset = 0
        root_meta: dict[str, Any] = {}
        res_type = "dir"

        while True:
            params: dict[str, Any] = {
                "public_key": public_url,
                "limit": page_limit,
                "offset": offset,
            }
            if remote_path:
                params["path"] = remote_path

            query_url = f"{YANDEX_PUBLIC_RESOURCES_API}?{urlencode(params)}"
            data = self._downloader.fetch_json(query_url)
            if not root_meta:
                root_meta = data
                res_type = str(data.get("type") or "")

            if res_type == "file":
                return "file", [], root_meta

            embedded = data.get("_embedded")
            if not isinstance(embedded, dict):
                break

            batch = embedded.get("items")
            if not isinstance(batch, list) or not batch:
                break

            for entry in batch:
                if isinstance(entry, dict):
                    items.append(entry)

            total = int(embedded.get("total") or len(items))
            offset += len(batch)
            if offset >= total:
                break

        return res_type, items, root_meta

    def _collect_archives_recursive(
        self,
        public_url: str,
        remote_path: str,
        collected: list[YandexUnit],
        page_limit: int = 100,
    ) -> None:
        res_type, items, root_meta = self._list_folder_items(
            public_url=public_url,
            remote_path=remote_path,
            page_limit=page_limit,
        )
        if res_type == "file":
            name = str(root_meta.get("name") or "")
            if name.lower().endswith(ARCHIVE_EXTENSIONS):
                collected.append(
                    YandexUnit(
                        remote_path=str(root_meta.get("path") or f"/{name}"),
                        name=name,
                        item_type="file",
                        target_rel="",
                        modified=str(root_meta.get("modified") or ""),
                        md5=str(root_meta.get("md5") or ""),
                        size=int(root_meta.get("size") or 0),
                    )
                )
            return

        for entry in items:
            e_type = str(entry.get("type") or "")
            e_name = str(entry.get("name") or "")
            e_path = str(entry.get("path") or "")
            if e_type == "dir" and e_path:
                self._collect_archives_recursive(
                    public_url, e_path, collected, page_limit=page_limit
                )
            elif e_type == "file" and e_name.lower().endswith(ARCHIVE_EXTENSIONS):
                collected.append(
                    YandexUnit(
                        remote_path=e_path or f"{remote_path}/{e_name}",
                        name=e_name,
                        item_type="file",
                        target_rel="",
                        modified=str(entry.get("modified") or ""),
                        md5=str(entry.get("md5") or ""),
                        size=int(entry.get("size") or 0),
                    )
                )

    def list_smp_units(
        self,
        public_url: str,
        preferred_branch: str = "В сборе",
        page_limit: int = 100,
    ) -> list[YandexUnit]:
        """Разбирает публичную папку SMP Racing по ветке preferred_branch."""
        res_type, root_items, root_meta = self._list_folder_items(
            public_url=public_url,
            remote_path="",
            page_limit=page_limit,
        )

        if res_type == "file":
            name = str(root_meta.get("name") or "")
            if name.lower().endswith(ARCHIVE_EXTENSIONS):
                return [
                    YandexUnit(
                        remote_path=str(root_meta.get("path") or f"/{name}"),
                        name=name,
                        item_type="file",
                        target_rel="",
                        modified=str(root_meta.get("modified") or ""),
                        md5=str(root_meta.get("md5") or ""),
                        size=int(root_meta.get("size") or 0),
                    )
                ]
            return []

        branch_needle = preferred_branch.strip().lower()
        bundle_root = ""
        if branch_needle:
            for entry in root_items:
                if entry.get("type") == "dir":
                    low_name = str(entry.get("name") or "").strip().lower()
                    if low_name == branch_needle or branch_needle in low_name:
                        bundle_root = str(entry.get("path") or "")
                        self._logger.debug("Найдена основная ветка SMP: %s", bundle_root)
                        break

        if bundle_root:
            _, base_items, _ = self._list_folder_items(
                public_url=public_url,
                remote_path=bundle_root,
                page_limit=page_limit,
            )
        else:
            base_items = root_items

        base_dirs = {
            str(e.get("name") or "").strip().lower(): e
            for e in base_items
            if e.get("type") == "dir"
        }

        units: list[YandexUnit] = []

        if "content" in base_dirs or "extension" in base_dirs:
            if "content" in base_dirs:
                content_path = str(base_dirs["content"].get("path") or "")
                _, content_children, _ = self._list_folder_items(
                    public_url=public_url,
                    remote_path=content_path,
                    page_limit=page_limit,
                )
                for sub in content_children:
                    if sub.get("type") != "dir":
                        continue
                    sub_name = str(sub.get("name") or "").strip()
                    sub_low = sub_name.lower()
                    sub_path = str(sub.get("path") or "")

                    if sub_low in ("cars", "tracks"):
                        _, leaf_items, _ = self._list_folder_items(
                            public_url=public_url,
                            remote_path=sub_path,
                            page_limit=page_limit,
                        )
                        for leaf in leaf_items:
                            l_type = str(leaf.get("type") or "")
                            l_name = str(leaf.get("name") or "").strip()
                            l_path = str(leaf.get("path") or "")
                            if not l_name or not l_path:
                                continue
                            if l_type == "dir":
                                units.append(
                                    YandexUnit(
                                        remote_path=l_path,
                                        name=l_name,
                                        item_type="dir",
                                        target_rel=f"content/{sub_low}/{l_name}",
                                        modified=str(leaf.get("modified") or ""),
                                        md5=str(leaf.get("md5") or ""),
                                        size=int(leaf.get("size") or 0),
                                    )
                                )
                            elif l_type == "file" and l_name.lower().endswith(
                                ARCHIVE_EXTENSIONS
                            ):
                                units.append(
                                    YandexUnit(
                                        remote_path=l_path,
                                        name=l_name,
                                        item_type="file",
                                        target_rel="",
                                        modified=str(leaf.get("modified") or ""),
                                        md5=str(leaf.get("md5") or ""),
                                        size=int(leaf.get("size") or 0),
                                    )
                                )
                    else:
                        units.append(
                            YandexUnit(
                                remote_path=sub_path,
                                name=sub_name,
                                item_type="dir",
                                target_rel=f"content/{sub_low}",
                                modified=str(sub.get("modified") or ""),
                                md5=str(sub.get("md5") or ""),
                                size=int(sub.get("size") or 0),
                            )
                        )

            if "extension" in base_dirs:
                ext_entry = base_dirs["extension"]
                ext_path = str(ext_entry.get("path") or "")
                units.append(
                    YandexUnit(
                        remote_path=ext_path,
                        name=str(ext_entry.get("name") or "extension"),
                        item_type="dir",
                        target_rel="extension",
                        modified=str(ext_entry.get("modified") or ""),
                        md5=str(ext_entry.get("md5") or ""),
                        size=int(ext_entry.get("size") or 0),
                    )
                )

            if units:
                def _sort_key(u: YandexUnit) -> tuple[int, str]:
                    t = u.target_rel.lower()
                    if t == "extension":
                        return (0, t)
                    if t.startswith("content/fonts"):
                        return (1, t)
                    if t.startswith("content/cars/"):
                        return (2, t)
                    if t.startswith("content/tracks/"):
                        return (3, t)
                    return (4, u.remote_path.lower())

                units.sort(key=_sort_key)
                return units

        fallback_archives: list[YandexUnit] = []
        self._collect_archives_recursive(
            public_url=public_url,
            remote_path=bundle_root,
            collected=fallback_archives,
            page_limit=page_limit,
        )
        fallback_archives.sort(key=lambda u: u.remote_path.lower())
        return fallback_archives

    def get_download_url(self, public_url: str, remote_path: str) -> str:
        """Запрашивает временную прямую ссылку на скачивание файла или папки (как ZIP)."""
        params: dict[str, str] = {"public_key": public_url}
        if remote_path:
            params["path"] = remote_path

        query_url = f"{YANDEX_PUBLIC_DOWNLOAD_API}?{urlencode(params)}"
        data = self._downloader.fetch_json(query_url)
        href = str(data.get("href") or "")
        if not href:
            raise SetupError(
                f"Яндекс Диск не вернул ссылку на скачивание для '{remote_path}'."
            )
        return href
