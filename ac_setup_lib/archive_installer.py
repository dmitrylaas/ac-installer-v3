from __future__ import annotations

import fnmatch
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

from . import SetupError
from .downloader import YandexUnit
from .env_utils import (
    BackupManager,
    FOLDERID_DESKTOP,
    StateStore,
    get_known_folder_path,
    get_start_menu_programs_dir,
)
from .manifest import ARCHIVE_EXTENSIONS, InstallResult, ModKind, ModSpec


_AC_GAME_ROOT_DIRS: frozenset[str] = frozenset(
    {"content", "extension", "apps", "system", "fonts"}
)
_CSP_EXTENSION_SUBDIRS: frozenset[str] = frozenset(
    {
        "lua",
        "config",
        "shaders",
        "textures",
        "internal",
        "weather",
        "weather-controllers",
        "sfx",
        "fonts",
    }
)
_IGNORED_ARCHIVE_ENTRIES: frozenset[str] = frozenset(
    {"__macosx", ".ds_store", "thumbs.db", "desktop.ini"}
)
_NON_PP_FILTER_INIS: frozenset[str] = frozenset(
    {"manifest.ini", "ext_config.ini", "config.ini", "settings.ini", "readme.ini"}
)


def _is_ignored_name(name: str) -> bool:
    return name.lower() in _IGNORED_ARCHIVE_ENTRIES


def _safe_zip_member_name(info: zipfile.ZipInfo) -> str:
    """Корректирует имя файла в ZIP (включая архивы с кириллицей без UTF-8 флага)."""
    name = info.filename
    if not (info.flag_bits & 0x800):
        try:
            raw_bytes = name.encode("cp437")
            for enc in ("utf-8", "cp866", "cp1251"):
                try:
                    return raw_bytes.decode(enc)
                except UnicodeDecodeError:
                    continue
        except UnicodeEncodeError:
            pass
    return name


def _detect_archive_format(archive_path: Path) -> str:
    """Определяет реальный формат архива по magic bytes с фоллбэком на расширение."""
    try:
        with archive_path.open("rb") as f:
            head = f.read(16)
        if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            return "zip"
        if head.startswith(b"7z\xbc\xaf\x27\x1c"):
            return "7z"
        if head.startswith(b"Rar!\x1a\x07"):
            return "rar"
    except OSError:
        pass

    ext = archive_path.suffix.lower()
    if ext == ".zip":
        return "zip"
    if ext == ".7z":
        return "7z"
    if ext == ".rar":
        return "rar"
    return "unknown"


class ArchiveExtractor:
    """Безопасная распаковка .zip (zipfile) и .7z/.rar (7z / UnRAR / WinRAR / tar)."""

    def __init__(
        self,
        tools: dict[str, Path | None],
        logger: logging.Logger,
    ) -> None:
        self._tools = tools
        self._logger = logger

    def has_external_extractor(self) -> bool:
        return any(
            self._tools.get(name) is not None
            for name in ("7z", "unrar", "winrar", "tar")
        )

    def _extract_zip(self, archive_path: Path, target_dir: Path) -> None:
        resolved_target = target_dir.resolve()
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    member_name = _safe_zip_member_name(info).replace("\\", "/")
                    if not member_name or member_name.startswith("/"):
                        continue

                    parts = [p for p in member_name.split("/") if p and p != "."]
                    if not parts or any(p == ".." for p in parts):
                        self._logger.warning(
                            "Пропущен небезопасный путь в архиве: %s", member_name
                        )
                        continue
                    if any(_is_ignored_name(p) for p in parts):
                        continue

                    dest_path = (resolved_target / Path(*parts)).resolve()
                    try:
                        dest_path.relative_to(resolved_target)
                    except ValueError:
                        self._logger.warning(
                            "Заблокирован выход за пределы каталога: %s", member_name
                        )
                        continue

                    if info.is_dir() or member_name.endswith("/"):
                        dest_path.mkdir(parents=True, exist_ok=True)
                    else:
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src, dest_path.open("wb") as dst:
                            shutil.copyfileobj(src, dst, length=128 * 1024)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
            raise SetupError(
                f"Архив повреждён или использует неподдерживаемый метод ZIP: {archive_path.name}"
            ) from exc

    def _run_external_tool(
        self,
        cmd: list[str],
        tool_label: str,
    ) -> tuple[bool, str]:
        self._logger.debug("Запуск распаковщика %s: %s", tool_label, cmd)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode == 0:
                return True, ""
            err_text = (proc.stderr or proc.stdout or "").strip()
            self._logger.debug(
                "%s вернул код %d: %s", tool_label, proc.returncode, err_text
            )
            return False, err_text
        except OSError as exc:
            return False, str(exc)

    def _extract_external(
        self,
        archive_path: Path,
        target_dir: Path,
        fmt: str,
    ) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)

        if fmt == "rar":
            order = ("unrar", "winrar", "7z", "tar")
        else:
            order = ("7z", "tar", "winrar")

        tried: list[str] = []
        last_err = ""
        for tool_key in order:
            tool_path = self._tools.get(tool_key)
            if tool_path is None:
                continue

            if tried:
                for child in list(target_dir.iterdir()):
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)

            if tool_key == "7z":
                cmd = [
                    str(tool_path),
                    "x",
                    "-y",
                    "-bd",
                    f"-o{target_dir}",
                    str(archive_path),
                ]
            elif tool_key in ("unrar", "winrar"):
                cmd = [
                    str(tool_path),
                    "x",
                    "-y",
                    "-o+",
                    str(archive_path),
                    str(target_dir) + os.sep,
                ]
            elif tool_key == "tar":
                cmd = [
                    str(tool_path),
                    "-xf",
                    str(archive_path),
                    "-C",
                    str(target_dir),
                ]
            else:
                continue

            tried.append(tool_key)
            ok, err_text = self._run_external_tool(cmd, tool_key)
            if ok and any(target_dir.iterdir()):
                return
            last_err = err_text

        if not tried:
            raise SetupError(
                f"Для распаковки архива '{archive_path.name}' ({fmt.upper()}) "
                "не найден подходящий архиватор.\n"
                "Установи бесплатный 7-Zip (https://www.7-zip.org/) и перезапусти RUN_SETUP.bat."
            )

        raise SetupError(
            f"Не удалось распаковать '{archive_path.name}' (пробовали: {', '.join(tried)}).\n"
            f"Если это новый RAR5/7z архив, установи последнюю версию 7-Zip (https://www.7-zip.org/).\n"
            f"Детали: {last_err[:300]}"
        )

    def extract(self, archive_path: Path, target_dir: Path) -> None:
        if not archive_path.is_file():
            raise SetupError(f"Файл архива не найден: {archive_path}")

        target_dir.mkdir(parents=True, exist_ok=True)
        fmt = _detect_archive_format(archive_path)
        self._logger.debug(
            "Распаковка %s (формат: %s) -> %s", archive_path.name, fmt, target_dir
        )

        if fmt == "zip":
            try:
                self._extract_zip(archive_path, target_dir)
                return
            except SetupError:
                if self._tools.get("7z") is not None:
                    self._logger.debug(
                        "zipfile не справился с %s, пробуем 7z", archive_path.name
                    )
                    self._extract_external(archive_path, target_dir, "7z")
                    return
                raise
        elif fmt in ("7z", "rar"):
            self._extract_external(archive_path, target_dir, fmt)
        else:
            self._extract_external(archive_path, target_dir, "7z")


def _list_visible_children(directory: Path) -> list[Path]:
    return [p for p in directory.iterdir() if not _is_ignored_name(p.name)]


def _is_car_dir(directory: Path) -> bool:
    if (directory / "data.acd").is_file():
        return True
    if (directory / "data" / "car.ini").is_file():
        return True
    if (directory / "ui" / "ui_car.json").is_file():
        return True
    if (directory / "ui_car.json").is_file():
        return True
    if (directory / "collider.kn5").is_file() and (directory / "skins").is_dir():
        return True
    return False


def _is_track_dir(directory: Path) -> bool:
    """
    Определяет реальную корневую папку трассы AC.
    Для многоконфигурационных трасс (<layout>/data/surfaces.ini) требует наличия
    корневых признаков трассы (*.kn5, models*.ini или ui/), чтобы корень архива
    с лежащей внутри папкой трассы никогда не путался с самой трассой.
    """
    if (directory / "ui" / "ui_track.json").is_file():
        return True
    if (directory / "ui_track.json").is_file():
        return True
    if (directory / "data" / "surfaces.ini").is_file():
        return True
    ui_dir = directory / "ui"
    if ui_dir.is_dir():
        for sub in ui_dir.iterdir():
            if sub.is_dir() and (sub / "ui_track.json").is_file():
                return True

    has_kn5 = any(directory.glob("*.kn5"))
    has_models_ini = any(directory.glob("models*.ini"))
    has_root_track_files = has_kn5 or has_models_ini or ui_dir.is_dir()

    if has_root_track_files:
        for sub in directory.iterdir():
            if sub.is_dir() and (sub / "data" / "surfaces.ini").is_file():
                return True
        if has_kn5 and (has_models_ini or ui_dir.is_dir()) and not _is_car_dir(directory):
            return True
    return False


def _is_real_csp_extension_dir(ext_dir: Path) -> bool:
    """Отличает системную папку CSP extension/ от локальной extension/ внутри машины или трассы."""
    if not ext_dir.is_dir():
        return False
    if (ext_dir / "ext_config.ini").is_file():
        return False
    sub_names = {
        p.name.lower() for p in _list_visible_children(ext_dir) if p.is_dir()
    }
    return bool(sub_names & _CSP_EXTENSION_SUBDIRS)


def _looks_like_python_app_dir(directory: Path) -> bool:
    return any(
        p.is_file() and p.suffix.lower() == ".py" and not _is_ignored_name(p.name)
        for p in directory.iterdir()
    )


def _looks_like_lua_app_dir(directory: Path) -> bool:
    has_lua = any(
        p.is_file() and p.suffix.lower() == ".lua" and not _is_ignored_name(p.name)
        for p in directory.iterdir()
    )
    return has_lua and (directory / "manifest.ini").is_file()


def _is_preserved_root_name(name: str) -> bool:
    low = name.lower()
    return low in _AC_GAME_ROOT_DIRS or low in {
        "cars",
        "tracks",
        "ppfilters",
        "sfx",
        "dynacam",
        "chaser-camera",
        "python",
        "lua",
        "skins",
    }


def _unwrap_redundant_folders(root: Path, preserve_apps: bool = False) -> Path:
    """Снимает лишние одиночные папки-обёртки, не разрушая структуру авто/трасс/приложений."""
    current = root
    for _ in range(5):
        children = _list_visible_children(current)
        if len(children) != 1 or not children[0].is_dir():
            break
        only_dir = children[0]
        if _is_preserved_root_name(only_dir.name):
            break
        if _is_car_dir(only_dir) or _is_track_dir(only_dir):
            break
        if preserve_apps and (
            _looks_like_python_app_dir(only_dir) or _looks_like_lua_app_dir(only_dir)
        ):
            break
        if (only_dir / "dwrite.dll").is_file():
            return only_dir
        current = only_dir
    return current


class ModInstaller:
    """
    Умный установщик модов Assetto Corsa v3.0:
    - выбор размещения ярлыков Content Manager (Пуск / Рабочий стол / Оба / Нет);
    - автопочинка двойной вложенности трасс в content/tracks/;
    - единый обработчик HUD_APP (автоопределение Python и Lua);
    - безопасная очистка удалённых авто в бэкап;
    - строгий пост-чек контракта CAR / TRACK.
    """

    def __init__(
        self,
        ac_game_dir: Path,
        backup_mgr: BackupManager,
        extractor: ArchiveExtractor,
        logger: logging.Logger,
        cm_shortcut_mode: str = "ask",
    ) -> None:
        self._ac_game_dir = ac_game_dir
        self._backup_mgr = backup_mgr
        self._extractor = extractor
        self._logger = logger
        self._cm_shortcut_mode = cm_shortcut_mode.strip().lower()

    @property
    def ac_game_dir(self) -> Path:
        return self._ac_game_dir

    def cleanup_stray_extension_files(self) -> list[str]:
        """Убирает (с бэкапом) случайный ext_config.ini в корне assettocorsa/extension/."""
        ext_root = self._ac_game_dir / "extension"
        if not ext_root.is_dir():
            return []
        cleaned: list[str] = []
        stray_cfg = ext_root / "ext_config.ini"
        if stray_cfg.is_file():
            self._backup_mgr.backup_file(stray_cfg, self._ac_game_dir, scope="game")
            stray_cfg.unlink(missing_ok=True)
            cleaned.append("extension/ext_config.ini")
            self._logger.info("  Очищен лишний файл в корне CSP: extension/ext_config.ini")
        return cleaned

    def repair_double_nested_tracks(
        self,
        state: StateStore | None = None,
    ) -> list[str]:
        """
        Автоматически исправляет трассы с двойной вложенностью вида
        content/tracks/<wrapper>/<real_track>/ (где <wrapper> не является трассой,
        а внутри лежит настоящая папка трассы) и синхронизирует StateStore.
        """
        tracks_root = self._ac_game_dir / "content" / "tracks"
        if not tracks_root.is_dir():
            return []

        repaired: list[str] = []
        for outer in sorted(list(tracks_root.iterdir()), key=lambda p: p.name.lower()):
            if not outer.is_dir() or outer.name.startswith("."):
                continue
            if _is_track_dir(outer):
                continue

            # Не трогаем папки, в корне которых уже есть игровые файлы трассы
            if any(outer.glob("*.kn5")) or any(outer.glob("models*.ini")) or (outer / "ui").is_dir():
                continue

            sub_dirs = [p for p in _list_visible_children(outer) if p.is_dir()]
            inner_tracks = [p for p in sub_dirs if _is_track_dir(p)]
            if not inner_tracks:
                continue

            # Защита: поднимаем наверх только если все подпапки — это трассы (или одна трасса)
            if len(inner_tracks) != len(sub_dirs):
                continue

            old_rel = f"content/tracks/{outer.name}"
            moved_names: list[str] = []
            for inner in inner_tracks:
                target = tracks_root / inner.name
                if target.resolve() == outer.resolve():
                    continue
                if target.exists():
                    self._copy_tree_merge(inner, target, backup_existing=False)
                    shutil.rmtree(inner, ignore_errors=True)
                else:
                    shutil.move(str(inner), str(target))
                moved_names.append(inner.name)
                repaired.append(f"{outer.name} -> {inner.name}")
                self._logger.info(
                    "  Исправлена двойная вложенность трассы: %s/%s -> content/tracks/%s",
                    outer.name,
                    inner.name,
                    inner.name,
                )

            # Убираем опустевшую или содержащую только readme-мусор обёртку
            if outer.is_dir():
                remaining_dirs = [p for p in _list_visible_children(outer) if p.is_dir()]
                if not remaining_dirs:
                    shutil.rmtree(outer, ignore_errors=True)

            if state is not None and moved_names:
                state.replace_installed_path(
                    old_rel,
                    [f"content/tracks/{name}" for name in moved_names],
                )

        return repaired

    def cleanup_removed_cars(self, patterns: tuple[str, ...]) -> list[str]:
        """Безопасно переносит в бэкап и удаляет авто по паттернам из config.json."""
        if not patterns:
            return []
        cars_root = self._ac_game_dir / "content" / "cars"
        if not cars_root.is_dir():
            return []

        lowered_patterns = [p.strip().lower() for p in patterns if p.strip()]
        removed: list[str] = []

        for car_dir in sorted(cars_root.iterdir(), key=lambda p: p.name.lower()):
            if not car_dir.is_dir():
                continue
            low_name = car_dir.name.lower()
            # Жёсткая защита стоковых авто Kunos и всех авто SMP Racing
            if low_name.startswith(("ks_", "smp_")):
                continue
            if any(fnmatch.fnmatch(low_name, pat) for pat in lowered_patterns):
                if self._backup_mgr.backup_and_remove_directory(
                    car_dir, self._ac_game_dir, scope="game"
                ):
                    removed.append(f"content/cars/{car_dir.name}")
                    self._logger.info(
                        "  Удалён исключённый автомобиль (сохранён в бэкапе): %s",
                        car_dir.name,
                    )
        return removed

    def is_mod_already_installed(self, spec: ModSpec) -> bool:
        """Проверяет наличие мода по его файловым маркерам."""
        if not spec.marker_paths and not spec.marker_globs:
            return False

        if spec.marker_paths:
            if all((self._ac_game_dir / rel).exists() for rel in spec.marker_paths):
                return True

        if spec.marker_globs:
            for pattern in spec.marker_globs:
                matches = list(self._ac_game_dir.glob(pattern))
                if spec.kind == ModKind.GAMEPAD_ASSIST:
                    matches = [m for m in matches if "force" not in m.name.lower()]
                if matches:
                    return True

        return False

    def _copy_tree_merge(
        self,
        src_dir: Path,
        dst_dir: Path,
        backup_existing: bool = False,
        backup_subpaths: tuple[str, ...] = ("content/gui", "sfx"),
    ) -> int:
        """Рекурсивно копирует дерево файлов в dst_dir с бэкапом перезаписываемых."""
        copied_count = 0
        for item in src_dir.rglob("*"):
            if _is_ignored_name(item.name):
                continue
            rel = item.relative_to(src_dir)
            if any(_is_ignored_name(part) for part in rel.parts):
                continue

            target = dst_dir / rel
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file():
                should_backup = backup_existing
                if not should_backup:
                    try:
                        rel_to_game = target.resolve().relative_to(
                            self._ac_game_dir.resolve()
                        )
                        rel_posix = rel_to_game.as_posix().lower()
                        if any(sub in rel_posix for sub in backup_subpaths):
                            should_backup = True
                    except ValueError:
                        pass
                if should_backup:
                    self._backup_mgr.backup_file(
                        target, self._ac_game_dir, scope="game"
                    )

            shutil.copy2(item, target)
            copied_count += 1
        return copied_count

    def _create_windows_shortcut(
        self,
        target_exe: Path,
        shortcut_dir: Path,
        shortcut_name: str,
    ) -> Path | None:
        """Создаёт ярлык .lnk в указанной папке Windows (Пуск или Рабочий стол)."""
        if sys.platform != "win32":
            return None
        try:
            shortcut_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._logger.debug("Не удалось подготовить папку ярлыка %s: %s", shortcut_dir, exc)
            return None

        link_path = shortcut_dir / f"{shortcut_name}.lnk"
        ps_script = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:AC_LNK_PATH); "
            "$s.TargetPath = $env:AC_LNK_TARGET; "
            "$s.WorkingDirectory = $env:AC_LNK_WORKDIR; "
            "$s.Save()"
        )
        env = os.environ.copy()
        env["AC_LNK_PATH"] = str(link_path)
        env["AC_LNK_TARGET"] = str(target_exe)
        env["AC_LNK_WORKDIR"] = str(target_exe.parent)

        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    ps_script,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and link_path.is_file():
                return link_path
        except OSError as exc:
            self._logger.debug("Ошибка создания ярлыка %s: %s", link_path, exc)
        return None

    def setup_cm_shortcuts(self, mode: str | None = None) -> list[str]:
        """Создаёт ярлыки Content Manager по режиму: ask | start_menu | desktop | both | none."""
        cm_exe = self._ac_game_dir / "Content Manager.exe"
        if sys.platform != "win32" or not cm_exe.is_file():
            return []

        resolved_mode = (mode or self._cm_shortcut_mode or "ask").strip().lower()
        if resolved_mode == "ask":
            if not sys.stdin.isatty():
                resolved_mode = "start_menu"
            else:
                self._logger.info("")
                self._logger.info("  Куда добавить ярлык Content Manager?")
                self._logger.info("    [1] Только в меню Пуск (рекомендуется — чистый рабочий стол)")
                self._logger.info("    [2] Только на рабочий стол")
                self._logger.info("    [3] И в меню Пуск, и на рабочий стол")
                self._logger.info("    [4] Не создавать ярлык")
                try:
                    choice = input("  Выбор [1-4, по умолчанию 1]: ").strip()
                except (EOFError, KeyboardInterrupt):
                    choice = "1"
                resolved_mode = {
                    "": "start_menu",
                    "1": "start_menu",
                    "2": "desktop",
                    "3": "both",
                    "4": "none",
                }.get(choice, "start_menu")

        created: list[str] = []
        if resolved_mode in ("start_menu", "both"):
            start_dir = get_start_menu_programs_dir()
            lnk = self._create_windows_shortcut(cm_exe, start_dir, "Content Manager")
            if lnk is not None:
                created.append(str(lnk))
                self._logger.info("  Создан ярлык в меню Пуск: %s", lnk)

        if resolved_mode in ("desktop", "both"):
            desktop_dir = get_known_folder_path(FOLDERID_DESKTOP, Path.home() / "Desktop")
            lnk = self._create_windows_shortcut(cm_exe, desktop_dir, "Content Manager")
            if lnk is not None:
                created.append(str(lnk))
                self._logger.info("  Создан ярлык на рабочем столе: %s", lnk)

        if resolved_mode == "none":
            self._logger.info("  Создание ярлыков Content Manager пропущено.")

        return created

    def _find_game_root_dir(self, root: Path) -> Path | None:
        """
        Ищет реальный корень AC внутри архива.
        Никогда не принимает папку машины/трассы за корень игры и отличает
        системную extension/ CSP от локального ext_config.ini мода.
        """
        candidates: list[Path] = []

        def _collect(directory: Path, level: int) -> None:
            if _is_car_dir(directory) or _is_track_dir(directory):
                return
            candidates.append(directory)
            if level >= 2:
                return
            for child in _list_visible_children(directory):
                if child.is_dir() and not _is_car_dir(child) and not _is_track_dir(child):
                    _collect(child, level + 1)

        _collect(root, 0)

        for cand in candidates:
            child_dirs = {
                p.name.lower(): p
                for p in _list_visible_children(cand)
                if p.is_dir()
            }
            matched = set(child_dirs.keys()) & _AC_GAME_ROOT_DIRS
            if not matched:
                continue

            if matched == {"extension"} and not _is_real_csp_extension_dir(
                child_dirs["extension"]
            ):
                continue

            return cand
        return None

    def _collect_specific_content_paths(self, root_dir: Path) -> list[str]:
        found: list[str] = []
        for sub_name, prefix in (
            ("content/cars", "content/cars"),
            ("content/tracks", "content/tracks"),
            ("apps/python", "apps/python"),
            ("apps/lua", "apps/lua"),
        ):
            src = root_dir / Path(sub_name)
            if src.is_dir():
                for child in _list_visible_children(src):
                    if child.is_dir():
                        found.append(f"{prefix}/{child.name}")
        return found

    def _install_content_manager(self, root: Path, spec: ModSpec) -> InstallResult:
        exe_candidates = [
            p
            for p in root.rglob("*")
            if p.is_file() and p.name.lower() == "content manager.exe"
        ]
        if not exe_candidates:
            raise SetupError(
                "В скачанном архиве Content Manager не найден файл 'Content Manager.exe'."
            )
        cm_exe_src = exe_candidates[0]
        dst_exe = self._ac_game_dir / "Content Manager.exe"
        if dst_exe.is_file():
            self._backup_mgr.backup_file(dst_exe, self._ac_game_dir, scope="game")
        shutil.copy2(cm_exe_src, dst_exe)

        installed = ["Content Manager.exe"]
        for sibling in cm_exe_src.parent.iterdir():
            if sibling == cm_exe_src or _is_ignored_name(sibling.name):
                continue
            if sibling.is_file() and sibling.suffix.lower() in (".dll", ".txt", ".md"):
                shutil.copy2(sibling, self._ac_game_dir / sibling.name)
                installed.append(sibling.name)

        self.setup_cm_shortcuts(self._cm_shortcut_mode)
        return InstallResult(
            mod_id=spec.mod_id,
            name=spec.name,
            status="installed",
            details="Установлен Content Manager.exe в корень игры.",
            installed_paths=installed,
        )

    def _install_csp(self, root: Path, spec: ModSpec) -> InstallResult:
        dwrite_files = [
            p
            for p in root.rglob("*")
            if p.is_file() and p.name.lower() == "dwrite.dll"
        ]
        if not dwrite_files:
            raise SetupError("В архиве CSP не найден файл dwrite.dll.")

        csp_root = dwrite_files[0].parent
        if not (csp_root / "extension").is_dir():
            raise SetupError("В архиве CSP не найдена папка extension/.")

        existing_dwrite = self._ac_game_dir / "dwrite.dll"
        if existing_dwrite.is_file():
            self._backup_mgr.backup_file(existing_dwrite, self._ac_game_dir, scope="game")

        copied = self._copy_tree_merge(csp_root, self._ac_game_dir, backup_existing=False)
        return InstallResult(
            mod_id=spec.mod_id,
            name=spec.name,
            status="installed",
            details=f"Распаковано {copied} файлов CSP ({spec.version}) в корень игры.",
            installed_paths=["dwrite.dll", "extension"],
        )

    def _install_gamepad_assist(self, root: Path, spec: ModSpec) -> InstallResult:
        game_root = self._find_game_root_dir(root)
        if game_root is None:
            raise SetupError(
                "В архиве Advanced Gamepad Assist не найдены папки apps/ и extension/."
            )

        copied = 0
        for child in _list_visible_children(game_root):
            low = child.name.lower()
            if child.is_dir() and low in ("apps", "extension", "content", "system"):
                if low == "extension" and not _is_real_csp_extension_dir(child):
                    continue
                copied += self._copy_tree_merge(
                    child, self._ac_game_dir / low, backup_existing=False
                )

        assist_root = self._ac_game_dir / "extension" / "lua" / "joypad-assist"
        found_assist = [
            p.name
            for p in (assist_root.iterdir() if assist_root.is_dir() else [])
            if p.is_dir()
            and "force" not in p.name.lower()
            and ("advanced" in p.name.lower() or "assist" in p.name.lower())
        ]
        if not found_assist:
            raise SetupError(
                "После распаковки архива не обнаружена папка скрипта Advanced Gamepad Assist "
                "в extension/lua/joypad-assist/."
            )

        return InstallResult(
            mod_id=spec.mod_id,
            name=spec.name,
            status="installed",
            details=f"Установлено {copied} файлов ({found_assist[0]}).",
            installed_paths=[f"extension/lua/joypad-assist/{found_assist[0]}"],
        )

    def _install_dynacam(self, root: Path, spec: ModSpec) -> InstallResult:
        """Спецправило: DynaCam строго в extension/lua/chaser-camera/dynacam/."""
        target_dir = self._ac_game_dir / "extension" / "lua" / "chaser-camera" / "dynacam"

        source_dir: Path | None = None
        for candidate in root.rglob("*"):
            if candidate.is_dir() and candidate.name.lower() == "dynacam":
                if any(candidate.glob("*.lua")) or (candidate / "manifest.ini").is_file():
                    source_dir = candidate
                    break

        if source_dir is None:
            lua_files = [
                p
                for p in root.rglob("*.lua")
                if not any(_is_ignored_name(part) for part in p.parts)
            ]
            if lua_files:
                source_dir = lua_files[0].parent

        if source_dir is None:
            raise SetupError(
                "Не удалось найти Lua-файлы DynaCam внутри архива. "
                "Убедись, что скачан именно архив DynaCam v1.1-public."
            )

        if target_dir.is_dir():
            self._backup_mgr.backup_directory(target_dir, self._ac_game_dir, scope="game")
        copied = self._copy_tree_merge(source_dir, target_dir, backup_existing=False)

        return InstallResult(
            mod_id=spec.mod_id,
            name=spec.name,
            status="installed",
            details=(
                f"Установлено {copied} файлов строго в "
                "extension/lua/chaser-camera/dynacam/."
            ),
            installed_paths=["extension/lua/chaser-camera/dynacam"],
        )

    def _install_pp_filter(self, root: Path, spec: ModSpec) -> InstallResult:
        """
        Устанавливает PP-фильтры (Natural Mod / PureLIFE Pack и др.).
        Все папки ppfilters (включая находящуюся внутри game_root) копируются единой
        очередью по приоритету так, чтобы версия под Default WeatherFX всегда
        копировалась последней и не перезаписывалась опциональными папками Pure/Sol.
        """
        dst_pp = self._ac_game_dir / "system" / "cfg" / "ppfilters"
        dst_pp.mkdir(parents=True, exist_ok=True)
        installed_inis: list[str] = []
        total_copied = 0

        pp_dirs = [
            p
            for p in root.rglob("*")
            if p.is_dir()
            and p.name.lower() == "ppfilters"
            and not any(_is_ignored_name(part) for part in p.parts)
        ]

        def _pp_priority(path: Path) -> tuple[int, str]:
            rel_low = path.relative_to(root).as_posix().lower()
            cleaned = rel_low.replace("purelife", "")
            is_default = "default" in cleaned or "weatherfx" in cleaned
            is_pure_or_sol = "pure" in cleaned or "sol" in cleaned
            is_lcs = "lcs" in cleaned

            if is_default and not is_pure_or_sol:
                rank = 3
            elif is_lcs and not is_pure_or_sol:
                rank = 2
            elif not is_pure_or_sol:
                rank = 1
            else:
                rank = 0
            return (rank, rel_low)

        pp_dirs.sort(key=_pp_priority)

        # 1. Копируем сопутствующие папки из game_root (кроме system/cfg/ppfilters —
        #    её обработаем в общей очереди приоритетов ниже, чтобы исключить перезапись).
        game_root = self._find_game_root_dir(root)
        game_root_pp = (
            (game_root / "system" / "cfg" / "ppfilters").resolve()
            if game_root is not None
            else None
        )
        if game_root is not None:
            for child in _list_visible_children(game_root):
                low = child.name.lower()
                if not child.is_dir() or low not in ("system", "extension", "content", "apps"):
                    continue
                if low == "extension" and not _is_real_csp_extension_dir(child):
                    continue
                if low == "system" and game_root_pp is not None and game_root_pp.is_dir():
                    for item in child.rglob("*"):
                        if _is_ignored_name(item.name):
                            continue
                        rel = item.relative_to(child)
                        if any(_is_ignored_name(part) for part in rel.parts):
                            continue
                        resolved_item = item.resolve()
                        if resolved_item == game_root_pp or game_root_pp in resolved_item.parents:
                            continue
                        target = self._ac_game_dir / "system" / rel
                        if item.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(item, target)
                            total_copied += 1
                else:
                    total_copied += self._copy_tree_merge(
                        child, self._ac_game_dir / low, backup_existing=False
                    )

        # 2. Единый проход по всем папкам ppfilters в порядке возрастания приоритета:
        #    бэкапим только те файлы, которые уже существовали в игре до установки архива.
        preexisting_files = {
            p.relative_to(dst_pp).as_posix().lower()
            for p in dst_pp.rglob("*")
            if p.is_file()
        }
        for pp_dir in pp_dirs:
            for item in pp_dir.rglob("*"):
                if _is_ignored_name(item.name):
                    continue
                rel = item.relative_to(pp_dir)
                if any(_is_ignored_name(part) for part in rel.parts):
                    continue
                target = dst_pp / rel
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file() and rel.as_posix().lower() in preexisting_files:
                    self._backup_mgr.backup_file(target, self._ac_game_dir, scope="game")
                shutil.copy2(item, target)
                total_copied += 1
            for ini_f in pp_dir.glob("*.ini"):
                installed_inis.append(ini_f.name)

        if not installed_inis:
            for ini_f in root.rglob("*.ini"):
                if _is_ignored_name(ini_f.name) or ini_f.name.lower() in _NON_PP_FILTER_INIS:
                    continue
                if any(_is_ignored_name(part) for part in ini_f.parts):
                    continue
                dst_file = dst_pp / ini_f.name
                if dst_file.is_file():
                    self._backup_mgr.backup_file(dst_file, self._ac_game_dir, scope="game")
                shutil.copy2(ini_f, dst_file)
                installed_inis.append(ini_f.name)
                total_copied += 1

        if not installed_inis:
            raise SetupError(
                f"В архиве '{spec.name}' не найдено ни одного .ini-файла PP-фильтра."
            )

        unique_inis = sorted(set(installed_inis))
        return InstallResult(
            mod_id=spec.mod_id,
            name=spec.name,
            status="installed",
            details=(
                f"Установлено {total_copied} файлов (фильтров .ini: {len(unique_inis)})."
            ),
            installed_paths=[f"system/cfg/ppfilters/{n}" for n in unique_inis],
        )

    def _find_python_entry_dirs(self, root: Path) -> list[Path]:
        candidates = [root] + sorted(
            (p for p in root.rglob("*") if p.is_dir() and not _is_ignored_name(p.name)),
            key=lambda p: len(p.parts),
        )
        matched: list[Path] = []
        for cand in candidates:
            if any(prev in cand.parents for prev in matched):
                continue
            py_files = [
                p for p in cand.iterdir() if p.is_file() and p.suffix.lower() == ".py"
            ]
            if not py_files:
                continue
            is_entry = any(p.stem.lower() == cand.name.lower() for p in py_files)
            if not is_entry:
                for py_f in py_files:
                    try:
                        if "def acMain" in py_f.read_text(encoding="utf-8", errors="replace"):
                            is_entry = True
                            break
                    except OSError:
                        continue
            if is_entry:
                matched.append(cand)
        return matched

    def _find_lua_entry_dirs(self, root: Path) -> list[Path]:
        candidates = [root] + sorted(
            (p for p in root.rglob("*") if p.is_dir() and not _is_ignored_name(p.name)),
            key=lambda p: len(p.parts),
        )
        with_manifest: list[Path] = []
        with_lua_only: list[Path] = []
        for cand in candidates:
            if any(prev in cand.parents for prev in with_manifest):
                continue
            if _looks_like_lua_app_dir(cand):
                with_manifest.append(cand)
            elif any(p.is_file() and p.suffix.lower() == ".lua" for p in cand.iterdir()):
                with_lua_only.append(cand)
        return with_manifest or with_lua_only

    def _install_hud_app(
        self,
        root: Path,
        spec: ModSpec,
        depth: int = 0,
    ) -> InstallResult:
        """Универсальный установщик пользовательских HUD/UI-приложений (Python или Lua)."""
        game_root = self._find_game_root_dir(root)
        if game_root is not None:
            app_paths = [
                p
                for p in self._collect_specific_content_paths(game_root)
                if p.lower().startswith(("apps/python/", "apps/lua/"))
            ]
            if app_paths:
                copied = 0
                for child in _list_visible_children(game_root):
                    low = child.name.lower()
                    if child.is_dir() and low in _AC_GAME_ROOT_DIRS:
                        if low == "extension" and not _is_real_csp_extension_dir(child):
                            continue
                        copied += self._copy_tree_merge(
                            child, self._ac_game_dir / low, backup_existing=False
                        )
                if copied > 0:
                    return InstallResult(
                        mod_id=spec.mod_id,
                        name=spec.name,
                        status="installed",
                        details=f"Установлено {copied} файлов ({', '.join(sorted(set(app_paths)))}).",
                        installed_paths=sorted(set(app_paths)),
                    )

        direct_paths: list[str] = []
        direct_copied = 0
        for child in _list_visible_children(root):
            low = child.name.lower()
            if child.is_dir() and low in ("python", "lua"):
                for app_dir in _list_visible_children(child):
                    if app_dir.is_dir():
                        dst = self._ac_game_dir / "apps" / low / app_dir.name
                        direct_copied += self._copy_tree_merge(app_dir, dst)
                        direct_paths.append(f"apps/{low}/{app_dir.name}")
        if direct_copied > 0 and direct_paths:
            return InstallResult(
                mod_id=spec.mod_id,
                name=spec.name,
                status="installed",
                details=f"Установлено {direct_copied} файлов ({', '.join(direct_paths)}).",
                installed_paths=direct_paths,
            )

        py_dirs = self._find_python_entry_dirs(root)
        lua_dirs = self._find_lua_entry_dirs(root)
        installed: list[str] = []
        copied = 0

        for src_dir in py_dirs:
            if src_dir != root:
                folder_name = src_dir.name
            else:
                first_py = next(src_dir.glob("*.py"), None)
                folder_name = first_py.stem if first_py else spec.mod_id
            dst = self._ac_game_dir / "apps" / "python" / folder_name
            copied += self._copy_tree_merge(src_dir, dst)
            installed.append(f"apps/python/{folder_name}")

        for src_dir in lua_dirs:
            if any(src_dir == p or p in src_dir.parents for p in py_dirs):
                continue
            folder_name = src_dir.name if src_dir != root else spec.mod_id
            dst = self._ac_game_dir / "apps" / "lua" / folder_name
            copied += self._copy_tree_merge(src_dir, dst)
            installed.append(f"apps/lua/{folder_name}")

        if copied > 0 and installed:
            return InstallResult(
                mod_id=spec.mod_id,
                name=spec.name,
                status="installed",
                details=f"Установлено {copied} файлов ({', '.join(installed)}).",
                installed_paths=installed,
            )

        if depth < 2:
            nested = [
                p
                for p in root.rglob("*")
                if p.is_file()
                and p.suffix.lower() in ARCHIVE_EXTENSIONS
                and not any(_is_ignored_name(part) for part in p.parts)
            ]
            if nested:
                nested_paths: list[str] = []
                for arc in nested:
                    sub_res = self._install_archive_internal(arc, spec, depth=depth + 1)
                    if sub_res.status == "installed":
                        nested_paths.extend(sub_res.installed_paths)
                if nested_paths:
                    return InstallResult(
                        mod_id=spec.mod_id,
                        name=spec.name,
                        status="installed",
                        details=(
                            f"Установлено из вложенных архивов: "
                            f"{', '.join(dict.fromkeys(nested_paths))}."
                        ),
                        installed_paths=list(dict.fromkeys(nested_paths)),
                    )

        raise SetupError(
            f"Не удалось найти файлы Python или Lua приложения в архиве '{spec.name}'."
        )

    def _install_sound_pack(self, root: Path, spec: ModSpec) -> InstallResult:
        """Установка звукового пака (ModKind.SOUND_PACK): замена sfx/ в существующих авто с бэкапом."""
        cars_root = self._ac_game_dir / "content" / "cars"
        sfx_dirs = [
            p
            for p in root.rglob("*")
            if p.is_dir()
            and p.name.lower() == "sfx"
            and not any(_is_ignored_name(part) for part in p.parts)
        ]

        if not sfx_dirs:
            raise SetupError(
                f"В архиве '{spec.name}' не найдены папки sfx/ с файлами звуков (.bank / GUIDs.txt)."
            )

        updated_cars: list[str] = []
        skipped_missing_cars: list[str] = []

        for sfx_src in sfx_dirs:
            car_folder_name = sfx_src.parent.name
            if car_folder_name.lower() in ("cars", "content", root.name.lower()):
                continue

            target_car_dir = cars_root / car_folder_name
            if not target_car_dir.is_dir():
                skipped_missing_cars.append(car_folder_name)
                continue

            target_sfx_dir = target_car_dir / "sfx"
            if target_sfx_dir.is_dir():
                self._backup_mgr.backup_directory(
                    target_sfx_dir, self._ac_game_dir, scope="game"
                )

            self._copy_tree_merge(sfx_src, target_sfx_dir, backup_existing=True)
            updated_cars.append(car_folder_name)

        if not updated_cars:
            if skipped_missing_cars:
                return InstallResult(
                    mod_id=spec.mod_id,
                    name=spec.name,
                    status="skipped",
                    details=(
                        f"Ни одна из {len(skipped_missing_cars)} машин пака не найдена в "
                        "content/cars/."
                    ),
                )
            raise SetupError(
                f"Не удалось сопоставить папки sfx/ из '{spec.name}' с авто в content/cars/."
            )

        extra = (
            f"; пропущено отсутствующих авто: {len(skipped_missing_cars)}"
            if skipped_missing_cars
            else ""
        )
        return InstallResult(
            mod_id=spec.mod_id,
            name=spec.name,
            status="installed",
            details=(
                f"Обновлён звук (с бэкапом оригинальных .bank/GUIDs.txt) для "
                f"{len(updated_cars)} авто{extra}."
            ),
            installed_paths=[f"content/cars/{c}/sfx" for c in updated_cars],
        )

    def _install_track_skin(self, root: Path, spec: ModSpec) -> InstallResult:
        """Установка скина трассы."""
        game_root = self._find_game_root_dir(root)
        if game_root is not None and (game_root / "content").is_dir():
            copied = 0
            for child in _list_visible_children(game_root):
                low = child.name.lower()
                if child.is_dir() and low in _AC_GAME_ROOT_DIRS:
                    if low == "extension" and not _is_real_csp_extension_dir(child):
                        continue
                    copied += self._copy_tree_merge(
                        child, self._ac_game_dir / low, backup_existing=True
                    )
            if copied > 0:
                return InstallResult(
                    mod_id=spec.mod_id,
                    name=spec.name,
                    status="installed",
                    details=f"Установлено {copied} файлов скина трассы в корень игры.",
                    installed_paths=["content/tracks"],
                )

        raise SetupError(
            f"Не удалось распознать целевую папку трассы в архиве скина '{spec.name}'."
        )

    def _validate_content_contract(
        self,
        spec: ModSpec,
        installed_paths: list[str],
    ) -> None:
        """Строгий пост-чек: мод CAR обязан попасть в content/cars/, TRACK — в content/tracks/."""
        if spec.kind == ModKind.CAR:
            has_car = any(
                p.replace("\\", "/").lower().startswith("content/cars/")
                for p in installed_paths
            )
            if not has_car:
                raise SetupError(
                    f"Архив для '{spec.name}' не содержит корректной папки автомобиля "
                    "(ни один файл не попал в content/cars/). Проверь, тот ли архив выбран."
                )
        elif spec.kind == ModKind.TRACK:
            has_track = any(
                p.replace("\\", "/").lower().startswith("content/tracks/")
                for p in installed_paths
            )
            if not has_track:
                raise SetupError(
                    f"Архив для '{spec.name}' не содержит корректной папки трассы "
                    "(ни один файл не попал в content/tracks/). Проверь, тот ли архив выбран."
                )

    def _install_by_markers(
        self,
        root: Path,
        spec: ModSpec,
        depth: int = 0,
    ) -> InstallResult:
        """Универсальный детектор со строгой проверкой контракта CAR/TRACK."""
        installed_paths: list[str] = []
        total_copied = 0

        game_root = self._find_game_root_dir(root)
        if game_root is not None:
            specific_paths = self._collect_specific_content_paths(game_root)
            root_matches_kind = True
            if spec.kind == ModKind.CAR:
                root_matches_kind = any(
                    p.lower().startswith("content/cars/") for p in specific_paths
                )
            elif spec.kind == ModKind.TRACK:
                root_matches_kind = any(
                    p.lower().startswith("content/tracks/") for p in specific_paths
                )

            if root_matches_kind:
                for child in _list_visible_children(game_root):
                    low = child.name.lower()
                    if child.is_dir() and low in _AC_GAME_ROOT_DIRS:
                        if low == "extension" and not _is_real_csp_extension_dir(child):
                            continue
                        dst_sub = self._ac_game_dir / low
                        total_copied += self._copy_tree_merge(
                            child, dst_sub, backup_existing=False
                        )
                        installed_paths.append(low)
                    elif child.is_file() and low == "dwrite.dll":
                        dst_file = self._ac_game_dir / child.name
                        if dst_file.is_file():
                            self._backup_mgr.backup_file(
                                dst_file, self._ac_game_dir, scope="game"
                            )
                        shutil.copy2(child, dst_file)
                        total_copied += 1
                        installed_paths.append(child.name)

                if total_copied > 0:
                    final_paths = sorted(set(specific_paths or installed_paths))
                    self._validate_content_contract(spec, final_paths)
                    return InstallResult(
                        mod_id=spec.mod_id,
                        name=spec.name,
                        status="installed",
                        details=(
                            f"Установлено {total_copied} файлов "
                            f"({', '.join(final_paths[:4])}"
                            f"{'...' if len(final_paths) > 4 else ''})."
                        ),
                        installed_paths=final_paths,
                    )

        for sub_name, target_rel in (("cars", "content/cars"), ("tracks", "content/tracks")):
            matching_dirs = [
                p
                for p in _list_visible_children(root)
                if p.is_dir() and p.name.lower() == sub_name
            ]
            for src_group in matching_dirs:
                for entry in _list_visible_children(src_group):
                    if entry.is_dir():
                        dst_entry = self._ac_game_dir / target_rel / entry.name
                        total_copied += self._copy_tree_merge(entry, dst_entry)
                        installed_paths.append(f"{target_rel}/{entry.name}")

        if total_copied > 0:
            self._validate_content_contract(spec, installed_paths)
            return InstallResult(
                mod_id=spec.mod_id,
                name=spec.name,
                status="installed",
                details=f"Установлено объектов: {len(installed_paths)} ({total_copied} файлов).",
                installed_paths=installed_paths,
            )

        found_cars: list[Path] = []
        found_tracks: list[Path] = []
        visited_roots: list[Path] = []

        def _is_under_visited(path: Path) -> bool:
            return any(vr in path.parents or vr == path for vr in visited_roots)

        all_dirs = [root] + sorted(
            (p for p in root.rglob("*") if p.is_dir() and not _is_ignored_name(p.name)),
            key=lambda p: len(p.parts),
        )
        for directory in all_dirs:
            if _is_under_visited(directory):
                continue
            if _is_car_dir(directory):
                found_cars.append(directory)
                visited_roots.append(directory)
            elif _is_track_dir(directory):
                found_tracks.append(directory)
                visited_roots.append(directory)

        for car_dir in found_cars:
            car_name = car_dir.name if car_dir != root else spec.mod_id
            dst_car = self._ac_game_dir / "content" / "cars" / car_name
            total_copied += self._copy_tree_merge(car_dir, dst_car)
            installed_paths.append(f"content/cars/{car_name}")

        for track_dir in found_tracks:
            track_name = track_dir.name if track_dir != root else spec.mod_id
            dst_track = self._ac_game_dir / "content" / "tracks" / track_name
            total_copied += self._copy_tree_merge(track_dir, dst_track)
            installed_paths.append(f"content/tracks/{track_name}")

        if total_copied > 0:
            self._validate_content_contract(spec, installed_paths)
            return InstallResult(
                mod_id=spec.mod_id,
                name=spec.name,
                status="installed",
                details=(
                    f"Автораскладка по маркерам: авто={len(found_cars)}, "
                    f"трасс={len(found_tracks)} ({total_copied} файлов)."
                ),
                installed_paths=installed_paths,
            )

        if depth < 2:
            nested_archives = [
                p
                for p in root.rglob("*")
                if p.is_file()
                and p.suffix.lower() in ARCHIVE_EXTENSIONS
                and not any(_is_ignored_name(part) for part in p.parts)
            ]
            if nested_archives:
                nested_installed: list[str] = []
                for nested in nested_archives:
                    self._logger.info("  Обнаружен вложенный архив: %s", nested.name)
                    sub_res = self._install_archive_internal(
                        nested, spec, depth=depth + 1
                    )
                    if sub_res.status == "installed":
                        nested_installed.extend(sub_res.installed_paths)
                if nested_installed:
                    self._validate_content_contract(spec, nested_installed)
                    return InstallResult(
                        mod_id=spec.mod_id,
                        name=spec.name,
                        status="installed",
                        details=(
                            f"Установлено из {len(nested_archives)} вложенных архивов "
                            f"({len(nested_installed)} элементов)."
                        ),
                        installed_paths=nested_installed,
                    )

        raise SetupError(
            f"Не удалось автоматически распознать структуру мода в архиве '{spec.name}'. "
            "Проверь, что скачан правильный архив."
        )

    def _install_archive_internal(
        self,
        archive_path: Path,
        spec: ModSpec,
        depth: int = 0,
    ) -> InstallResult:
        preserve_apps = spec.kind == ModKind.HUD_APP
        with tempfile.TemporaryDirectory(prefix="ac_setup_ext_") as tmp_dir:
            extract_root = Path(tmp_dir)
            self._extractor.extract(archive_path, extract_root)
            unwrapped = _unwrap_redundant_folders(
                extract_root, preserve_apps=preserve_apps
            )

            if spec.kind == ModKind.CONTENT_MANAGER:
                return self._install_content_manager(unwrapped, spec)
            if spec.kind == ModKind.CSP:
                return self._install_csp(unwrapped, spec)
            if spec.kind == ModKind.GAMEPAD_ASSIST:
                return self._install_gamepad_assist(unwrapped, spec)
            if spec.kind == ModKind.CHASER_CAMERA:
                return self._install_dynacam(unwrapped, spec)
            if spec.kind == ModKind.PP_FILTER:
                return self._install_pp_filter(unwrapped, spec)
            if spec.kind == ModKind.HUD_APP:
                return self._install_hud_app(unwrapped, spec, depth=depth)
            if spec.kind == ModKind.SOUND_PACK:
                return self._install_sound_pack(unwrapped, spec)
            if spec.kind == ModKind.TRACK_SKIN:
                return self._install_track_skin(unwrapped, spec)

            return self._install_by_markers(unwrapped, spec, depth=depth)

    def install_archive(self, archive_path: Path, spec: ModSpec) -> InstallResult:
        """Распаковывает архив во временную папку и устанавливает мод по правилам спецификации."""
        self._logger.debug("Начало установки %s из %s", spec.mod_id, archive_path)
        return self._install_archive_internal(archive_path, spec, depth=0)

    def install_smp_unit_zip(
        self,
        archive_path: Path,
        unit: YandexUnit,
    ) -> InstallResult:
        """
        Устанавливает скачанный с Яндекс Диска SMP-юнит:
        - для папки ('dir') из '/В сборе' кладёт ровно в unit.target_rel;
        - для архива ('file') использует стандартный детектор маркеров.
        """
        mod_spec = ModSpec(
            mod_id=f"smp_{unit.name}",
            name=f"SMP Racing: {unit.name}",
            version="YandexDisk",
            kind=ModKind.SMP_PACK,
            source_mode="auto",
        )
        if unit.item_type == "file" or not unit.target_rel:
            return self.install_archive(archive_path, mod_spec)

        with tempfile.TemporaryDirectory(prefix="ac_smp_ext_") as tmp_dir:
            extract_root = Path(tmp_dir)
            self._extractor.extract(archive_path, extract_root)

            source_dir = extract_root
            visible = _list_visible_children(extract_root)
            if (
                len(visible) == 1
                and visible[0].is_dir()
                and visible[0].name.lower() == unit.name.lower()
            ):
                source_dir = visible[0]

            dst_dir = self._ac_game_dir / Path(unit.target_rel)
            copied = self._copy_tree_merge(source_dir, dst_dir, backup_existing=False)
            if copied == 0:
                raise SetupError(
                    f"Скачанный ZIP-юнит SMP '{unit.name}' оказался пустым."
                )

            return InstallResult(
                mod_id=mod_spec.mod_id,
                name=mod_spec.name,
                status="installed",
                details=f"Установлено {copied} файлов -> {unit.target_rel}.",
                installed_paths=[unit.target_rel],
            )

