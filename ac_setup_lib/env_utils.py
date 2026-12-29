from __future__ import annotations

from collections.abc import Sequence
import ctypes
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any
import uuid

from . import SetupError


FOLDERID_DOCUMENTS = "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
FOLDERID_DOWNLOADS = "{374DE290-123F-4565-9164-39C4925E467B}"
FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"
FOLDERID_PROGRAMS = "{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}"
FOLDERID_LOCAL_APPDATA = "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}"


class _WinGUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def clean_windows_path(raw: str) -> str:
    """Очищает путь, вставленный из Проводника Windows (включая кавычки и хвостовой слэш)."""
    if not raw:
        return ""
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned:
        return ""
    if not re.fullmatch(r"[A-Za-z]:[\\/]*", cleaned):
        cleaned = cleaned.rstrip("\\/")
    elif re.fullmatch(r"[A-Za-z]:", cleaned):
        cleaned = cleaned + "\\"
    return cleaned


def get_known_folder_path(folder_guid: str, fallback: Path) -> Path:
    """Возвращает реальный путь системной папки Windows через SHGetKnownFolderPath."""
    if sys.platform == "win32":
        try:
            guid_bytes = uuid.UUID(folder_guid).bytes_le
            guid = _WinGUID.from_buffer_copy(guid_bytes)
            path_ptr = ctypes.c_void_p()

            shell32 = ctypes.windll.shell32
            shget = shell32.SHGetKnownFolderPath
            shget.argtypes = [
                ctypes.POINTER(_WinGUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            shget.restype = ctypes.c_long

            ole32 = ctypes.windll.ole32
            ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            ole32.CoTaskMemFree.restype = None

            hr = shget(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr))
            try:
                if hr == 0 and path_ptr.value:
                    resolved = ctypes.wstring_at(path_ptr.value)
                    if resolved:
                        return Path(resolved)
            finally:
                if path_ptr.value:
                    ole32.CoTaskMemFree(path_ptr)
        except Exception:
            pass
    return fallback


def get_start_menu_programs_dir() -> Path:
    """Возвращает папку «Меню Пуск -> Программы» текущего пользователя Windows."""
    fallback = (
        Path.home()
        / "AppData"
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
    )
    return get_known_folder_path(FOLDERID_PROGRAMS, fallback)


def get_cm_local_appdata_dir() -> Path:
    r"""Возвращает каталог данных Content Manager в %LOCALAPPDATA%\AcTools Content Manager."""
    env_local = os.environ.get("LOCALAPPDATA", "").strip()
    fallback = Path(env_local) if env_local else (Path.home() / "AppData" / "Local")
    local_root = get_known_folder_path(FOLDERID_LOCAL_APPDATA, fallback)
    return local_root / "AcTools Content Manager"


def _get_steam_install_paths() -> list[Path]:
    """Ищет корневые папки установки Steam через реестр Windows."""
    roots: list[Path] = []
    if sys.platform != "win32":
        return roots

    try:
        import winreg
    except ImportError:
        return roots

    registry_probes = [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ]
    seen: set[str] = set()
    for hive, subkey, value_name in registry_probes:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, value_name)
                if isinstance(value, str) and value.strip():
                    candidate = Path(clean_windows_path(value))
                    norm = str(candidate).lower()
                    if norm not in seen and candidate.exists():
                        seen.add(norm)
                        roots.append(candidate)
        except OSError:
            continue
    return roots


def _parse_steam_library_folders(steam_root: Path) -> list[Path]:
    """Извлекает пути всех Steam-библиотек из steamapps/libraryfolders.vdf."""
    libraries: list[Path] = [steam_root]
    vdf_path = steam_root / "steamapps" / "libraryfolders.vdf"
    if not vdf_path.is_file():
        return libraries

    try:
        content = vdf_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return libraries

    patterns = [
        re.compile(r'"path"\s+"([^"]+)"', re.IGNORECASE),
        re.compile(r'"\d+"\s+"([A-Za-z]:\\\\[^"]+)"'),
    ]
    seen = {str(steam_root).lower()}
    for pattern in patterns:
        for match in pattern.findall(content):
            raw_path = match.replace("\\\\", "\\")
            candidate = Path(clean_windows_path(raw_path))
            norm = str(candidate).lower()
            if norm not in seen and candidate.exists():
                seen.add(norm)
                libraries.append(candidate)
    return libraries


def detect_ac_game_dir(script_dir: Path) -> Path | None:
    """Автоматически находит корневую папку Assetto Corsa (с acs.exe)."""
    for candidate in (script_dir, script_dir.parent):
        if (candidate / "acs.exe").is_file():
            return candidate.resolve()

    for steam_root in _get_steam_install_paths():
        for lib_root in _parse_steam_library_folders(steam_root):
            ac_path = lib_root / "steamapps" / "common" / "assettocorsa"
            if (ac_path / "acs.exe").is_file():
                return ac_path.resolve()

    if sys.platform == "win32":
        for drive in ("C", "D", "E", "F", "G", "K", "S"):
            for rel in (
                r"Program Files (x86)\Steam\steamapps\common\assettocorsa",
                r"SteamLibrary\steamapps\common\assettocorsa",
                r"Games\Steam\steamapps\common\assettocorsa",
                r"Games\assettocorsa",
            ):
                ac_path = Path(f"{drive}:\\{rel}")
                if (ac_path / "acs.exe").is_file():
                    return ac_path.resolve()
    return None


def check_dir_writable(directory: Path) -> bool:
    """Реально проверяет право записи в каталог через создание временного файла."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".ac_setup_write_probe_{os.getpid()}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def resolve_environment(
    raw_game: str,
    raw_downloads: str,
    raw_docs: str,
    script_dir: Path,
) -> tuple[Path, Path, Path]:
    """Валидирует и возвращает кортеж (ac_game_dir, downloads_dir, ac_docs_dir)."""
    # 1. Папка игры Assetto Corsa
    cleaned_game = clean_windows_path(raw_game)
    if cleaned_game:
        ac_game_dir = Path(cleaned_game)
        if not ac_game_dir.is_dir():
            raise SetupError(
                f"Указанная папка игры paths.ac_game_dir не существует:\n  {ac_game_dir}\n"
                "Проверь путь в файле config.json."
            )
    else:
        detected = detect_ac_game_dir(script_dir)
        if detected is None:
            raise SetupError(
                "Не удалось автоматически найти папку Assetto Corsa (acs.exe).\n"
                "Укажи путь вручную в config.json -> paths.ac_game_dir,\n"
                r'например: "ac_game_dir": "S:\\SteamLibrary\\steamapps\\common\\assettocorsa"'
            )
        ac_game_dir = detected

    if not (ac_game_dir / "acs.exe").is_file():
        raise SetupError(
            f"В папке {ac_game_dir} не найден файл acs.exe.\n"
            "Убедись, что указан именно корневой каталог Assetto Corsa (assettocorsa)."
        )

    if not check_dir_writable(ac_game_dir):
        raise SetupError(
            f"Нет прав на запись в папку игры:\n  {ac_game_dir}\n"
            "Попробуй запустить RUN_SETUP.bat от имени администратора."
        )

    # 2. Папка Загрузок
    cleaned_downloads = clean_windows_path(raw_downloads)
    if cleaned_downloads:
        downloads_dir = Path(cleaned_downloads)
        if not downloads_dir.is_dir():
            raise SetupError(
                f"Указанная папка загрузок paths.downloads_dir не существует:\n  {downloads_dir}\n"
                "Проверь путь в файле config.json."
            )
    else:
        downloads_dir = get_known_folder_path(
            FOLDERID_DOWNLOADS,
            Path.home() / "Downloads",
        )
        if not downloads_dir.is_dir():
            downloads_dir.mkdir(parents=True, exist_ok=True)

    # 3. Папка Документов Assetto Corsa
    cleaned_docs = clean_windows_path(raw_docs)
    if cleaned_docs:
        ac_docs_dir = Path(cleaned_docs)
        if (ac_docs_dir / "Assetto Corsa").is_dir() and not (ac_docs_dir / "cfg").is_dir():
            ac_docs_dir = ac_docs_dir / "Assetto Corsa"
    else:
        docs_root = get_known_folder_path(
            FOLDERID_DOCUMENTS,
            Path.home() / "Documents",
        )
        ac_docs_dir = docs_root / "Assetto Corsa"

    if not check_dir_writable(ac_docs_dir / "cfg"):
        raise SetupError(
            f"Нет прав на запись в папку конфигов Assetto Corsa:\n  {ac_docs_dir}\n"
            "Проверь, не блокирует ли Защитник Windows (Контролируемый доступ к папкам) "
            "запись в Документы."
        )

    return ac_game_dir.resolve(), downloads_dir.resolve(), ac_docs_dir.resolve()


def _find_tool_from_registry(
    probes: list[tuple[int, str, str]],
    exe_names: tuple[str, ...],
) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None

    for hive, subkey, value_name in probes:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                raw_val, _ = winreg.QueryValueEx(key, value_name)
                if not isinstance(raw_val, str) or not raw_val.strip():
                    continue
                val_path = Path(clean_windows_path(raw_val))
                if val_path.is_file():
                    return val_path
                if val_path.is_dir():
                    for exe in exe_names:
                        candidate = val_path / exe
                        if candidate.is_file():
                            return candidate
        except OSError:
            continue
    return None


def find_archive_tools() -> dict[str, Path | None]:
    """Ищет внешние архиваторы Windows для распаковки .7z и .rar."""
    tools: dict[str, Path | None] = {
        "7z": None,
        "unrar": None,
        "winrar": None,
        "tar": None,
    }

    # --- 7-Zip ---
    which_7z = shutil.which("7z") or shutil.which("7z.exe")
    if which_7z:
        tools["7z"] = Path(which_7z)
    else:
        for pf_var, default_dir in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            raw_pf = os.environ.get(pf_var, default_dir).strip()
            if not raw_pf:
                continue
            candidate = Path(raw_pf) / "7-Zip" / "7z.exe"
            if candidate.is_file():
                tools["7z"] = candidate
                break

    if tools["7z"] is None and sys.platform == "win32":
        try:
            import winreg

            tools["7z"] = _find_tool_from_registry(
                [
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\7-Zip", "Path64"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\7-Zip", "Path"),
                    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\7-Zip", "Path64"),
                    (winreg.HKEY_CURRENT_USER, r"SOFTWARE\7-Zip", "Path"),
                ],
                ("7z.exe",),
            )
        except ImportError:
            pass

    # --- WinRAR / UnRAR ---
    which_unrar = shutil.which("UnRAR") or shutil.which("unrar")
    if which_unrar:
        tools["unrar"] = Path(which_unrar)

    which_winrar = shutil.which("WinRAR") or shutil.which("winrar")
    if which_winrar:
        tools["winrar"] = Path(which_winrar)

    for pf_var in ("ProgramFiles", "ProgramFiles(x86)"):
        raw_pf = os.environ.get(pf_var, "").strip()
        if not raw_pf:
            continue
        pf_dir = Path(raw_pf)
        if tools["unrar"] is None and (pf_dir / "WinRAR" / "UnRAR.exe").is_file():
            tools["unrar"] = pf_dir / "WinRAR" / "UnRAR.exe"
        if tools["winrar"] is None and (pf_dir / "WinRAR" / "WinRAR.exe").is_file():
            tools["winrar"] = pf_dir / "WinRAR" / "WinRAR.exe"

    if tools["winrar"] is None and sys.platform == "win32":
        try:
            import winreg

            found_wr = _find_tool_from_registry(
                [
                    (
                        winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\WinRAR.exe",
                        "",
                    ),
                    (
                        winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\WinRAR.exe",
                        "Path",
                    ),
                ],
                ("WinRAR.exe",),
            )
            if found_wr is not None:
                tools["winrar"] = found_wr
                if tools["unrar"] is None and (found_wr.parent / "UnRAR.exe").is_file():
                    tools["unrar"] = found_wr.parent / "UnRAR.exe"
        except ImportError:
            pass

    # --- Встроенный Windows tar.exe ---
    which_tar = shutil.which("tar")
    if which_tar:
        tools["tar"] = Path(which_tar)
    else:
        raw_sysroot = os.environ.get("SystemRoot", r"C:\Windows").strip()
        if raw_sysroot:
            sys_tar = Path(raw_sysroot) / "System32" / "tar.exe"
            if sys_tar.is_file():
                tools["tar"] = sys_tar

    return tools


def setup_logging(log_path: Path) -> logging.Logger:
    """Настраивает логгер: подробный DEBUG в файл (UTF-8) и чистый INFO в консоль."""
    logger = logging.getLogger("ac_setup")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    if logger.handlers:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    log_path.parent.mkdir(parents=True, exist_ok=True)

    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)-7s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter("%(message)s"))

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


class BackupManager:
    """Создаёт безопасные бэкапы файлов и папок в _backup_YYYYMMDD_HHMMSS/ перед изменением."""

    def __init__(self, backup_parent_dir: Path, logger: logging.Logger) -> None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.backup_root = backup_parent_dir / f"_backup_{timestamp}"
        self._logger = logger
        self._backed_up: set[Path] = set()

    @property
    def has_backups(self) -> bool:
        return bool(self._backed_up)

    def _compute_dest(self, target: Path, base_dir: Path, scope: str) -> Path:
        try:
            rel = target.resolve().relative_to(base_dir.resolve())
        except ValueError:
            rel = Path("_external") / target.name
        return self.backup_root / scope / rel

    def backup_file(
        self,
        path: Path,
        base_dir: Path,
        scope: str = "game",
    ) -> Path | None:
        """Копирует файл в бэкап, если он существует и ещё не сохранялся в этой сессии."""
        if not path.is_file():
            return None
        dest = self._compute_dest(path, base_dir, scope)
        if dest in self._backed_up or dest.exists():
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        self._backed_up.add(dest)
        self._logger.debug("Бэкап файла: %s -> %s", path, dest)
        return dest

    def backup_directory(
        self,
        dir_path: Path,
        base_dir: Path,
        scope: str = "game",
    ) -> Path | None:
        """Рекурсивно сохраняет все файлы каталога в бэкап без затирания уже сохранённых."""
        if not dir_path.is_dir():
            return None
        root_dest = self._compute_dest(dir_path, base_dir, scope)
        backed_any = False
        for item in dir_path.rglob("*"):
            if item.is_file():
                self.backup_file(item, base_dir, scope=scope)
                backed_any = True
        return root_dest if backed_any else None

    def backup_and_remove_directory(
        self,
        dir_path: Path,
        base_dir: Path,
        scope: str = "game",
    ) -> bool:
        """Сохраняет каталог в бэкап и затем удаляет его из рабочей папки игры."""
        if not dir_path.is_dir():
            return False
        self.backup_directory(dir_path, base_dir, scope=scope)
        try:
            shutil.rmtree(dir_path)
            self._logger.debug("Удалён каталог (с сохранением бэкапа): %s", dir_path)
            return True
        except OSError as exc:
            self._logger.warning("Не удалось удалить каталог %s: %s", dir_path, exc)
            return False


class StateStore:
    """Хранилище состояния установленных модов/архивов для идемпотентных повторных запусков."""

    def __init__(self, state_path: Path, logger: logging.Logger) -> None:
        self.path = state_path
        self._logger = logger
        self._data: dict[str, Any] = {"version": 3, "completed": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("completed"), dict):
                self._data = parsed
        except (OSError, json.JSONDecodeError) as exc:
            self._logger.warning(
                "Файл состояния %s повреждён (%s), создаём новый.",
                self.path.name,
                exc,
            )
            self._data = {"version": 3, "completed": {}}

    def get_entry(self, key: str) -> dict[str, Any] | None:
        entry = self._data.get("completed", {}).get(key)
        return entry if isinstance(entry, dict) else None

    def is_completed(self, key: str, fingerprint: str | None = None) -> bool:
        entry = self.get_entry(key)
        if entry is None:
            return False
        if fingerprint is None:
            return True
        return entry.get("fingerprint") == fingerprint

    def find_mod_by_archive(
        self,
        archive_name: str,
        exclude_key: str | None = None,
    ) -> tuple[str, str] | None:
        """Проверяет, не устанавливался ли этот же файл архива ранее для другого мода."""
        needle = archive_name.strip().lower()
        if not needle:
            return None
        completed = self._data.get("completed", {})
        for key, entry in completed.items():
            if exclude_key and key == exclude_key:
                continue
            if not isinstance(entry, dict):
                continue
            meta = entry.get("meta")
            if isinstance(meta, dict):
                recorded_archive = str(meta.get("archive") or "").strip().lower()
                if recorded_archive == needle:
                    mod_name = str(meta.get("mod_name") or key)
                    return key, mod_name
        return None

    def replace_installed_path(
        self,
        old_rel: str,
        new_rel: str | Sequence[str],
    ) -> bool:
        """
        Обновляет относительный путь в installed_paths всех записей состояния
        (поддерживает замену одного старого пути на один или несколько новых).
        """
        old_norm = old_rel.replace("\\", "/").strip("/").lower()
        if isinstance(new_rel, str):
            raw_replacements: list[str] = [new_rel]
        else:
            raw_replacements = [str(x) for x in new_rel]

        replacements: list[str] = []
        seen_rep: set[str] = set()
        for cand in raw_replacements:
            cleaned = cand.replace("\\", "/").strip("/")
            if cleaned and cleaned.lower() not in seen_rep:
                seen_rep.add(cleaned.lower())
                replacements.append(cleaned)

        if not old_norm or not replacements:
            return False

        changed = False
        completed = self._data.get("completed", {})
        for entry in completed.values():
            if not isinstance(entry, dict):
                continue
            meta = entry.get("meta")
            if not isinstance(meta, dict):
                continue
            paths = meta.get("installed_paths")
            if not isinstance(paths, list):
                continue
            updated: list[str] = []
            seen_out: set[str] = set()
            entry_changed = False
            for item in paths:
                item_str = str(item).replace("\\", "/").strip("/")
                if item_str.lower() == old_norm:
                    for rep in replacements:
                        if rep.lower() not in seen_out:
                            seen_out.add(rep.lower())
                            updated.append(rep)
                    entry_changed = True
                else:
                    if item_str.lower() not in seen_out:
                        seen_out.add(item_str.lower())
                        updated.append(str(item))
            if entry_changed:
                meta["installed_paths"] = updated
                changed = True

        if changed:
            self.save()
        return changed

    def mark_completed(
        self,
        key: str,
        fingerprint: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "fingerprint": fingerprint,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        if meta:
            record["meta"] = meta
        self._data.setdefault("completed", {})[key] = record
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps(self._data, ensure_ascii=False, indent=2)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.path)

