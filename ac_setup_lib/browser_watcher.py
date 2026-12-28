from __future__ import annotations

import logging
from pathlib import Path
import sys
import time
import webbrowser

from . import SetupError
from .archive_installer import ModInstaller
from .env_utils import StateStore, clean_windows_path
from .manifest import (
    ARCHIVE_EXTENSIONS,
    InstallResult,
    ModKind,
    ModSpec,
    TEMP_DOWNLOAD_EXTENSIONS,
)

if sys.platform == "win32":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]


_ARCHIVE_SIGNATURES: tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
)


def _is_temp_download_file(path: Path) -> bool:
    name_low = path.name.lower()
    return any(name_low.endswith(ext) for ext in TEMP_DOWNLOAD_EXTENSIONS)


def _is_archive_candidate(path: Path) -> bool:
    if not path.is_file():
        return False
    if _is_temp_download_file(path):
        return False
    return path.suffix.lower() in ARCHIVE_EXTENSIONS


def _has_matching_temp_sibling(path: Path) -> bool:
    """Проверяет, не дописывает ли браузер рядом временный файл с тем же именем."""
    for ext in TEMP_DOWNLOAD_EXTENSIONS:
        if path.with_name(path.name + ext).exists():
            return True
    return False


def _is_file_readable_archive(path: Path) -> bool:
    """Убеждается, что файл не заблокирован браузером/антивирусом и имеет сигнатуру архива."""
    try:
        with path.open("rb") as f:
            head = f.read(16)
    except OSError:
        return False
    if not head:
        return False
    return any(head.startswith(sig) for sig in _ARCHIVE_SIGNATURES)


def _drain_keyboard_buffer() -> None:
    if msvcrt is None:
        return
    try:
        while msvcrt.kbhit():
            msvcrt.getwch()
    except OSError:
        pass


def _poll_key_nonblocking() -> str | None:
    """Считывает одно нажатие клавиши в Windows-консоли без блокировки цикла ожидания."""
    if msvcrt is None or not sys.stdin.isatty():
        return None
    try:
        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0") and msvcrt.kbhit():
            msvcrt.getwch()
            return None
        return ch
    except OSError:
        return None


class BrowserAssistWatcher:
    """
    Интерактивный помощник Фазы 2 (v3.0):
    - работает с пользовательскими модами из mods.json (включая моды без marker_globs);
    - открывает страницу мода в браузере и перехватывает готовый архив в DOWNLOADS_DIR;
    - защищает от повторного выбора уже установленного архива;
    - корректно выходит из меню [M] по 0 или Enter.
    """

    def __init__(
        self,
        downloads_dir: Path,
        logger: logging.Logger,
        poll_interval: float = 0.8,
        stable_checks_required: int = 2,
    ) -> None:
        self._downloads_dir = downloads_dir
        self._logger = logger
        self._poll_interval = poll_interval
        self._stable_checks_required = stable_checks_required
        self._last_action: str = ""

    def take_snapshot(self) -> dict[Path, tuple[int, float]]:
        """Снимает снимок текущих архивов в DOWNLOADS_DIR: {путь: (размер, mtime)}."""
        snapshot: dict[Path, tuple[int, float]] = {}
        try:
            for item in self._downloads_dir.iterdir():
                if _is_archive_candidate(item):
                    try:
                        st = item.stat()
                        snapshot[item] = (st.st_size, st.st_mtime)
                    except OSError:
                        continue
        except OSError as exc:
            self._logger.debug("Ошибка чтения DOWNLOADS_DIR: %s", exc)
        return snapshot

    def _pick_existing_or_manual_archive(
        self,
        state: StateStore,
        current_state_key: str,
    ) -> Path | None:
        """Позволяет выбрать уже скачанный архив из DOWNLOADS_DIR или вставить путь вручную."""
        recent: list[Path] = []
        try:
            candidates = [
                p for p in self._downloads_dir.iterdir() if _is_archive_candidate(p)
            ]
            candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            recent = candidates[:15]
        except OSError:
            recent = []

        self._logger.info("")
        if recent:
            self._logger.info("  Последние архивы в %s:", self._downloads_dir)
            for idx, path in enumerate(recent, start=1):
                size_mb = path.stat().st_size / (1024 * 1024)
                prev_use = state.find_mod_by_archive(
                    path.name, exclude_key=current_state_key
                )
                used_tag = f"  [уже ставился для: {prev_use[1]}]" if prev_use else ""
                self._logger.info(
                    "    [%2d] %s (%.1f МБ)%s",
                    idx,
                    path.name,
                    size_mb,
                    used_tag,
                )
            self._logger.info(
                "  Введи номер архива (1-%d), вставь полный путь к файлу "
                "или введи 0 / нажми Enter для возврата к ожиданию:",
                len(recent),
            )
        else:
            self._logger.info("  В папке %s пока нет готовых архивов.", self._downloads_dir)
            self._logger.info(
                "  Вставь полный путь к файлу архива или введи 0 / нажми Enter для возврата:"
            )

        try:
            raw = input("  > ").strip()
        except EOFError:
            return None

        if not raw or raw == "0":
            return None

        if raw.isdigit() and recent:
            idx = int(raw)
            if 1 <= idx <= len(recent):
                return recent[idx - 1]
            self._logger.warning(
                "  Неверный номер: %s (допустимо 1-%d или 0).", raw, len(recent)
            )
            return None

        manual_path = Path(clean_windows_path(raw))
        if manual_path.is_file():
            return manual_path

        self._logger.warning("  Файл не найден: %s", manual_path)
        return None

    def _confirm_duplicate_archive(
        self,
        archive_path: Path,
        previous_mod_name: str,
        current_mod_name: str,
    ) -> bool:
        """Защита от случайного выбора того же архива для другого мода."""
        self._logger.warning("")
        self._logger.warning(
            "  [ВНИМАНИЕ] Архив '%s' уже использовался ранее для мода '%s'!",
            archive_path.name,
            previous_mod_name,
        )
        self._logger.warning(
            "  Сейчас устанавливается другой мод: '%s'.",
            current_mod_name,
        )
        if not sys.stdin.isatty():
            return False
        _drain_keyboard_buffer()
        try:
            ans = input("  Всё равно установить этот архив? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in ("y", "yes", "д", "да")

    def wait_for_new_archive(
        self,
        before_snapshot: dict[Path, tuple[int, float]],
        state: StateStore,
        current_state_key: str,
        timeout_sec: float | None = None,
        reopen_url: str | None = None,
    ) -> Path | None:
        """Ждёт появления и стабилизации нового архива в DOWNLOADS_DIR."""
        self._last_action = ""
        _drain_keyboard_buffer()

        started_at = time.monotonic()
        tracked: dict[Path, tuple[int, float, int]] = {}
        temp_notice_shown = False

        while True:
            key = _poll_key_nonblocking()
            if key is not None:
                low = key.lower()
                if key in ("\r", "\n") or low in ("s", "ы"):
                    self._last_action = "skip"
                    return None
                if low in ("q", "й"):
                    self._last_action = "quit"
                    return None
                if low in ("o", "щ") and reopen_url:
                    self._logger.info("  Повторно открываю страницу в браузере...")
                    try:
                        webbrowser.open(reopen_url)
                    except OSError as exc:
                        self._logger.warning("  Не удалось открыть браузер: %s", exc)
                if low in ("m", "ь"):
                    picked = self._pick_existing_or_manual_archive(
                        state=state,
                        current_state_key=current_state_key,
                    )
                    if picked is not None:
                        self._last_action = "picked"
                        return picked
                    self._logger.info("  Возврат к ожиданию нового архива в Загрузках...")
                    _drain_keyboard_buffer()

            active_temp_files = False
            current_candidates: dict[Path, tuple[int, float]] = {}
            try:
                for entry in self._downloads_dir.iterdir():
                    if _is_temp_download_file(entry):
                        active_temp_files = True
                        continue
                    if not _is_archive_candidate(entry):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    prev = before_snapshot.get(entry)
                    if prev is None or prev != (st.st_size, st.st_mtime):
                        current_candidates[entry] = (st.st_size, st.st_mtime)
            except OSError as exc:
                self._logger.debug("Ошибка сканирования DOWNLOADS_DIR: %s", exc)

            if active_temp_files and not temp_notice_shown:
                self._logger.info("  Обнаружена активная загрузка в браузере, жду завершения...")
                temp_notice_shown = True
            elif not active_temp_files:
                temp_notice_shown = False

            for stale in list(tracked.keys()):
                if stale not in current_candidates:
                    tracked.pop(stale, None)

            sorted_candidates = sorted(
                current_candidates.items(),
                key=lambda kv: kv[1][1],
                reverse=True,
            )
            for cand_path, (size, mtime) in sorted_candidates:
                if size <= 0 or _has_matching_temp_sibling(cand_path):
                    tracked[cand_path] = (size, mtime, 0)
                    continue

                prev_track = tracked.get(cand_path)
                if prev_track is not None and prev_track[0] == size and prev_track[1] == mtime:
                    stable_hits = prev_track[2] + 1
                else:
                    stable_hits = 1
                tracked[cand_path] = (size, mtime, stable_hits)

                if stable_hits >= self._stable_checks_required:
                    if _is_file_readable_archive(cand_path):
                        self._last_action = "detected"
                        return cand_path
                    self._logger.debug(
                        "Файл %s ещё заблокирован или не прошёл проверку сигнатуры, ждём...",
                        cand_path.name,
                    )

            if timeout_sec is not None and (time.monotonic() - started_at) >= timeout_sec:
                self._last_action = "timeout"
                return None

            time.sleep(self._poll_interval)

    def _is_spec_satisfied(
        self,
        spec: ModSpec,
        installer: ModInstaller,
        state: StateStore,
    ) -> bool:
        """
        Проверяет установленность мода:
        1) по файловым маркерам из mods.json (если заданы);
        2) по реальным путям installed_paths из StateStore (позволяет добавлять
           новые моды в mods.json вообще без ручного описания marker_globs).
        """
        if installer.is_mod_already_installed(spec):
            return True

        entry = state.get_entry(f"watcher:{spec.mod_id}")
        if entry is None:
            return False

        meta = entry.get("meta")
        if isinstance(meta, dict):
            recorded = meta.get("installed_paths")
            if isinstance(recorded, list) and recorded:
                for rel in recorded:
                    rel_norm = str(rel).replace("\\", "/").lower()
                    if spec.kind == ModKind.CAR and not rel_norm.startswith("content/cars/"):
                        continue
                    if spec.kind == ModKind.TRACK and not rel_norm.startswith("content/tracks/"):
                        continue
                    if spec.kind == ModKind.HUD_APP and not rel_norm.startswith(
                        ("apps/python/", "apps/lua/")
                    ):
                        continue
                    if (installer.ac_game_dir / str(rel)).exists():
                        return True
                # Записанные папки были удалены пользователем — предлагаем переустановить
                return False

        if not spec.marker_paths and not spec.marker_globs:
            return True

        return False

    def run(
        self,
        mods: list[ModSpec],
        installer: ModInstaller,
        state: StateStore,
    ) -> list[InstallResult]:
        """Последовательно проводит пользователя по недостающим [WATCHER]-модам."""
        results: list[InstallResult] = []
        pending: list[ModSpec] = []

        for spec in mods:
            if self._is_spec_satisfied(spec, installer, state):
                self._logger.info("  [OK] Уже установлен: %s (%s)", spec.name, spec.version)
                results.append(
                    InstallResult(
                        mod_id=spec.mod_id,
                        name=spec.name,
                        status="already_installed",
                        details="Мод уже присутствует в папке игры.",
                    )
                )
            else:
                pending.append(spec)

        if not pending:
            self._logger.info("  Все активные моды Фазы 2 уже установлены!")
            return results

        self._logger.info("")
        self._logger.info("  Отслеживаемая папка Загрузок: %s", self._downloads_dir)
        self._logger.info("  К установке в Browser-Assist: %d мод(ов).", len(pending))
        self._logger.info(
            "  Управление: [Enter / S] — пропустить мод | [M] — выбрать уже скачанный архив | "
            "[O] — открыть ссылку снова | [Q] — завершить Фазу 2 и перейти к конфигам."
        )

        stop_all = False
        total = len(pending)

        for idx, spec in enumerate(pending, start=1):
            if stop_all:
                results.append(
                    InstallResult(
                        mod_id=spec.mod_id,
                        name=spec.name,
                        status="skipped",
                        details="Пропущено (пользователь завершил Фазу 2 досрочно).",
                    )
                )
                continue

            state_key = f"watcher:{spec.mod_id}"
            self._logger.info("")
            self._logger.info("-" * 72)
            self._logger.info("  [%d/%d] %s (%s)", idx, total, spec.name, spec.version)
            if spec.expected_filename_hint:
                self._logger.info("  Ожидаемый архив: %s", spec.expected_filename_hint)
            if spec.install_notes:
                self._logger.info("  Примечание: %s", spec.install_notes)

            primary_url = spec.urls[0] if spec.urls else None
            before_snapshot = self.take_snapshot()

            if primary_url:
                self._logger.info("  Открываю в браузере: %s", primary_url)
                try:
                    webbrowser.open(primary_url)
                except OSError as exc:
                    self._logger.warning(
                        "  Не удалось автоматически открыть браузер (%s). Открой ссылку вручную.",
                        exc,
                    )
            else:
                self._logger.info(
                    "  Скачай архив вручную в %s (или нажми [M] для выбора, [Enter/S] для пропуска).",
                    self._downloads_dir,
                )

            while True:
                self._logger.info(
                    "  Жду готовый архив в Загрузках... "
                    "([Enter/S] пропуск | [M] выбрать вручную | [O] открыть ссылку | [Q] к конфигам)"
                )
                archive_path = self.wait_for_new_archive(
                    before_snapshot=before_snapshot,
                    state=state,
                    current_state_key=state_key,
                    timeout_sec=None,
                    reopen_url=primary_url,
                )

                if archive_path is None:
                    if self._last_action == "quit":
                        self._logger.info(
                            "  Фаза 2 завершена по запросу пользователя. "
                            "Оставшиеся моды можно докачать при следующем запуске."
                        )
                        stop_all = True
                    else:
                        self._logger.info("  -> Пропущено: %s", spec.name)
                    results.append(
                        InstallResult(
                            mod_id=spec.mod_id,
                            name=spec.name,
                            status="skipped",
                            details="Пропущено пользователем в Browser-Assist.",
                        )
                    )
                    break

                dup = state.find_mod_by_archive(
                    archive_path.name, exclude_key=state_key
                )
                if dup is not None:
                    if not self._confirm_duplicate_archive(
                        archive_path=archive_path,
                        previous_mod_name=dup[1],
                        current_mod_name=spec.name,
                    ):
                        self._logger.info(
                            "  Выбор отменён. Скачай правильный архив для '%s' "
                            "или нажми [M] / [Enter/S].",
                            spec.name,
                        )
                        continue

                self._logger.info("  Перехвачен архив: %s", archive_path.name)
                try:
                    st = archive_path.stat()
                    before_snapshot[archive_path] = (st.st_size, st.st_mtime)
                except OSError:
                    pass

                try:
                    res = installer.install_archive(archive_path, spec)
                    self._logger.info("  [OK] %s — %s", spec.name, res.details)
                    state.mark_completed(
                        key=state_key,
                        fingerprint=archive_path.name,
                        meta={
                            "mod_name": spec.name,
                            "archive": archive_path.name,
                            "installed_paths": res.installed_paths,
                        },
                    )
                    results.append(res)
                    break
                except SetupError as exc:
                    self._logger.error(
                        "  [ОШИБКА] Не удалось установить %s:\n  %s",
                        spec.name,
                        exc,
                    )
                    self._logger.info(
                        "  Можно скачать другой архив прямо сейчас, "
                        "нажать [M] для ручного выбора или [Enter/S] для пропуска."
                    )

        return results