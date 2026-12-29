from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from pathlib import Path
from typing import Any

from . import SetupError
from .env_utils import clean_windows_path, resolve_environment


VALID_NECK_FX_PRESETS: tuple[str, ...] = ("balanced", "dynamic", "calm")
VALID_PP_FILTER_CHOICES: tuple[str, ...] = ("purelife", "natural", "default")
VALID_SHORTCUT_MODES: tuple[str, ...] = ("ask", "start_menu", "desktop", "both", "none")
VALID_CHASER_CAMERA_SCRIPTS: tuple[str, ...] = ("basic", "dynacam", "off")

ARCHIVE_EXTENSIONS: tuple[str, ...] = (".zip", ".7z", ".rar")
TEMP_DOWNLOAD_EXTENSIONS: tuple[str, ...] = (
    ".crdownload",
    ".part",
    ".tmp",
    ".opdownload",
    ".download",
)

WATCHER_JSON_SECTIONS: tuple[str, ...] = (
    "graphics_and_hud",
    "sounds",
    "cars",
    "tracks",
)


class ModKind(Enum):
    CONTENT_MANAGER = "content_manager"
    CSP = "csp"
    GAMEPAD_ASSIST = "gamepad_assist"
    SMP_PACK = "smp_pack"
    PP_FILTER = "pp_filter"
    HUD_APP = "hud_app"
    CHASER_CAMERA = "chaser_camera"
    SOUND_PACK = "sound_pack"
    CAR = "car"
    TRACK = "track"
    TRACK_SKIN = "track_skin"
    GENERIC = "generic"


@dataclass(frozen=True)
class ChaseCamPreset:
    distance: float
    height: float
    pitch: float


@dataclass(frozen=True)
class SmpPackConfig:
    enabled: bool
    name: str
    public_url: str
    preferred_branch: str = "В сборе"


@dataclass(frozen=True)
class UserConfig:
    # Пути
    ac_game_dir: Path
    downloads_dir: Path
    ac_docs_dir: Path
    # Дисплей
    width: int = 3440
    height: int = 1440
    fullscreen: bool = True
    aa_samples: int = 2
    anisotropic: int = 16
    shadow_map_size: int = 2048
    fps_cap_ms: int = 0
    # Графика
    pp_filter_choice: str = "purelife"
    enable_motion_blur: bool = True
    motion_blur_quality: int = 2
    motion_blur_amount: float = 0.85
    enable_amd_fsr: bool = False
    # Камеры (1-е лицо: FOV 70° + Neck FX; 3-е лицо: CSP Basic + GT-дистанция chase_cam.ini)
    cockpit_fov: int = 70
    cockpit_near_plane: float = 0.05
    chaser_camera_script: str = "basic"
    patch_chase_cam: bool = True
    chase_0: ChaseCamPreset = field(
        default_factory=lambda: ChaseCamPreset(distance=3.0, height=1.45, pitch=0.0)
    )
    chase_1: ChaseCamPreset = field(
        default_factory=lambda: ChaseCamPreset(distance=3.9, height=1.9, pitch=-1.0)
    )
    neck_fx_preset: str = "balanced"
    # Геймплей и реализм
    auto_clutch: bool = True
    auto_shifter: bool = False
    auto_blip: bool = True
    visual_damage: bool = False
    damage_rate: float = 0.0
    fuel_rate: float = 1.0
    tyre_wear: float = 1.0
    tyre_blankets: bool = True
    hide_leaderboard_bar: bool = True
    show_proximity_arrows: bool = False
    assists_preset_name: str = "Xbox_Manual_AutoClutch"
    # HUD
    enable_python_apps: bool = True
    use_new_taskbar: bool = False
    # Управление
    apply_controls_preset: bool = True
    controls_preset_path: Path | None = None
    force_overwrite_controls: bool = False
    # Content Manager
    cm_shortcut: str = "ask"
    # Модули и очистка
    install_smp_pack: bool = True
    run_browser_assist: bool = True
    cleanup_removed_cars: bool = False
    removed_cars_cleanup_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModSpec:
    mod_id: str
    name: str
    version: str
    kind: ModKind
    urls: tuple[str, ...] = ()
    source_mode: str = "watcher"  # "auto" | "watcher"
    github_repo: str = ""
    github_asset_name: str = ""
    marker_paths: tuple[str, ...] = ()
    marker_globs: tuple[str, ...] = ()
    expected_filename_hint: str = ""
    install_notes: str = ""
    optional_group: str | None = None
    enabled: bool = True
    section: str = ""


@dataclass(frozen=True)
class ModsCatalog:
    auto_core: list[ModSpec]
    smp_racing: SmpPackConfig
    watcher_mods: list[ModSpec]


@dataclass
class InstallResult:
    mod_id: str
    name: str
    status: str  # "installed" | "skipped" | "already_installed" | "failed"
    details: str = ""
    installed_paths: list[str] = field(default_factory=list)


@dataclass
class ValidationReport:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)
    cars_count: int = 0
    tracks_count: int = 0
    warnings: list[str] = field(default_factory=list)


def _load_json_dict(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise SetupError(
            f"Не найден обязательный файл конфигурации {label}:\n  {path}\n"
            "Убедись, что все файлы установщика распакованы в одну папку."
        )
    try:
        raw = path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SetupError(
            f"Ошибка синтаксиса JSON в файле {label} "
            f"(строка {exc.lineno}, столбец {exc.colno}):\n  {exc.msg}\n"
            "Проверь запятые, кавычки и парные скобки."
        ) from exc
    except OSError as exc:
        raise SetupError(f"Не удалось прочитать {label}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise SetupError(f"Корневой элемент {label} должен быть JSON-объектом {{...}}.")
    return parsed


def _as_dict(parent: dict[str, Any], key: str) -> dict[str, Any]:
    val = parent.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise SetupError(f"Параметр '{key}' в config.json должен быть объектом {{...}}.")
    return val


def _as_bool(data: dict[str, Any], key: str, default: bool) -> bool:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if isinstance(val, bool):
        return val
    raise SetupError(
        f"Параметр '{key}' в config.json должен быть true или false (получено: {val!r})."
    )


def _as_int(
    data: dict[str, Any],
    key: str,
    default: int,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise SetupError(
            f"Параметр '{key}' в config.json должен быть целым числом (получено: {val!r})."
        )
    if min_val is not None and val < min_val:
        raise SetupError(
            f"Параметр '{key}'={val} меньше допустимого минимума ({min_val})."
        )
    if max_val is not None and val > max_val:
        raise SetupError(
            f"Параметр '{key}'={val} больше допустимого максимума ({max_val})."
        )
    return val


def _as_float(
    data: dict[str, Any],
    key: str,
    default: float,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SetupError(
            f"Параметр '{key}' в config.json должен быть числом (получено: {val!r})."
        )
    fval = float(val)
    if min_val is not None and fval < min_val:
        raise SetupError(
            f"Параметр '{key}'={fval} меньше допустимого минимума ({min_val})."
        )
    if max_val is not None and fval > max_val:
        raise SetupError(
            f"Параметр '{key}'={fval} больше допустимого максимума ({max_val})."
        )
    return fval


def _as_str(data: dict[str, Any], key: str, default: str = "") -> str:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if not isinstance(val, str):
        raise SetupError(
            f"Параметр '{key}' в config.json должен быть строкой (получено: {val!r})."
        )
    return val


def _as_str_tuple(data: dict[str, Any], key: str) -> tuple[str, ...]:
    val = data.get(key)
    if val is None:
        return ()
    if isinstance(val, str):
        cleaned = val.strip()
        return (cleaned,) if cleaned else ()
    if isinstance(val, list):
        result: list[str] = []
        for item in val:
            if not isinstance(item, str):
                raise SetupError(
                    f"Все элементы списка '{key}' должны быть строками (получено: {item!r})."
                )
            stripped = item.strip()
            if stripped:
                result.append(stripped)
        return tuple(result)
    raise SetupError(f"Параметр '{key}' должен быть списком строк.")


def _parse_chase_cam(
    camera_sec: dict[str, Any],
    key: str,
    default: ChaseCamPreset,
) -> ChaseCamPreset:
    sub = _as_dict(camera_sec, key)
    return ChaseCamPreset(
        distance=_as_float(sub, "distance", default.distance, min_val=1.5, max_val=15.0),
        height=_as_float(sub, "height", default.height, min_val=0.3, max_val=5.0),
        pitch=_as_float(sub, "pitch", default.pitch, min_val=-15.0, max_val=25.0),
    )


def load_user_config(config_path: Path, script_dir: Path) -> UserConfig:
    """Читает и валидирует config.json, разрешая пути Windows и пресет управления."""
    raw = _load_json_dict(config_path, "config.json")

    paths_sec = _as_dict(raw, "paths")
    display_sec = _as_dict(raw, "display")
    graphics_sec = _as_dict(raw, "graphics")
    camera_sec = _as_dict(raw, "camera")
    gameplay_sec = _as_dict(raw, "gameplay")
    hud_sec = _as_dict(raw, "hud")
    controls_sec = _as_dict(raw, "controls")
    cm_sec = _as_dict(raw, "content_manager")
    modules_sec = _as_dict(raw, "modules")

    ac_game_dir, downloads_dir, ac_docs_dir = resolve_environment(
        raw_game=_as_str(paths_sec, "ac_game_dir", ""),
        raw_downloads=_as_str(paths_sec, "downloads_dir", ""),
        raw_docs=_as_str(paths_sec, "ac_docs_dir", ""),
        script_dir=script_dir,
    )

    pp_choice = _as_str(graphics_sec, "pp_filter_choice", "purelife").strip().lower()
    if pp_choice not in VALID_PP_FILTER_CHOICES:
        raise SetupError(
            f"Некорректное значение graphics.pp_filter_choice='{pp_choice}'. "
            f"Допустимо: {', '.join(VALID_PP_FILTER_CHOICES)}."
        )

    neck_preset = _as_str(camera_sec, "neck_fx_preset", "balanced").strip().lower()
    if neck_preset not in VALID_NECK_FX_PRESETS:
        raise SetupError(
            f"Некорректное значение camera.neck_fx_preset='{neck_preset}'. "
            f"Допустимо: {', '.join(VALID_NECK_FX_PRESETS)}."
        )

    chaser_script = _as_str(camera_sec, "chaser_camera_script", "basic").strip().lower()
    if chaser_script not in VALID_CHASER_CAMERA_SCRIPTS:
        raise SetupError(
            f"Некорректное значение camera.chaser_camera_script='{chaser_script}'. "
            f"Допустимо: {', '.join(VALID_CHASER_CAMERA_SCRIPTS)}."
        )

    cm_shortcut = _as_str(cm_sec, "shortcut", "ask").strip().lower()
    if cm_shortcut not in VALID_SHORTCUT_MODES:
        raise SetupError(
            f"Некорректное значение content_manager.shortcut='{cm_shortcut}'. "
            f"Допустимо: {', '.join(VALID_SHORTCUT_MODES)}."
        )

    apply_controls = _as_bool(controls_sec, "apply_preset", True)
    raw_preset_file = clean_windows_path(
        _as_str(controls_sec, "preset_file", "presets/xbox_customs.ini")
    )
    controls_preset_path: Path | None = None
    if apply_controls and raw_preset_file:
        candidate = Path(raw_preset_file)
        if not candidate.is_absolute():
            candidate = (script_dir / candidate).resolve()
        if not candidate.is_file():
            raise SetupError(
                f"Файл пресета управления controls.preset_file не найден:\n  {candidate}\n"
                "Проверь наличие файла presets/xbox_customs.ini или отключи controls.apply_preset."
            )
        controls_preset_path = candidate

    assists_name = _as_str(
        gameplay_sec, "assists_preset_name", "Xbox_Manual_AutoClutch"
    ).strip()
    if not assists_name:
        assists_name = "Xbox_Manual_AutoClutch"

    return UserConfig(
        ac_game_dir=ac_game_dir,
        downloads_dir=downloads_dir,
        ac_docs_dir=ac_docs_dir,
        width=_as_int(display_sec, "width", 3440, min_val=800, max_val=7680),
        height=_as_int(display_sec, "height", 1440, min_val=600, max_val=4320),
        fullscreen=_as_bool(display_sec, "fullscreen", True),
        aa_samples=_as_int(display_sec, "aa_samples", 2, min_val=0, max_val=8),
        anisotropic=_as_int(display_sec, "anisotropic", 16, min_val=0, max_val=16),
        shadow_map_size=_as_int(
            display_sec, "shadow_map_size", 2048, min_val=512, max_val=4096
        ),
        fps_cap_ms=_as_int(display_sec, "fps_cap_ms", 0, min_val=0, max_val=100),
        pp_filter_choice=pp_choice,
        enable_motion_blur=_as_bool(graphics_sec, "enable_motion_blur", True),
        motion_blur_quality=_as_int(
            graphics_sec, "motion_blur_quality", 2, min_val=0, max_val=4
        ),
        motion_blur_amount=_as_float(
            graphics_sec, "motion_blur_amount", 0.85, min_val=0.0, max_val=2.0
        ),
        enable_amd_fsr=_as_bool(graphics_sec, "enable_amd_fsr", False),
        cockpit_fov=_as_int(camera_sec, "cockpit_fov", 70, min_val=35, max_val=90),
        cockpit_near_plane=_as_float(
            camera_sec, "cockpit_near_plane", 0.05, min_val=0.01, max_val=0.50
        ),
        chaser_camera_script=chaser_script,
        patch_chase_cam=_as_bool(camera_sec, "patch_chase_cam", True),
        chase_0=_parse_chase_cam(
            camera_sec, "chase_0", ChaseCamPreset(distance=3.0, height=1.45, pitch=0.0)
        ),
        chase_1=_parse_chase_cam(
            camera_sec, "chase_1", ChaseCamPreset(distance=3.9, height=1.9, pitch=-1.0)
        ),
        neck_fx_preset=neck_preset,
        auto_clutch=_as_bool(gameplay_sec, "auto_clutch", True),
        auto_shifter=_as_bool(gameplay_sec, "auto_shifter", False),
        auto_blip=_as_bool(gameplay_sec, "auto_blip", True),
        visual_damage=_as_bool(gameplay_sec, "visual_damage", False),
        damage_rate=_as_float(gameplay_sec, "damage_rate", 0.0, min_val=0.0, max_val=1.0),
        fuel_rate=_as_float(gameplay_sec, "fuel_rate", 1.0, min_val=0.0, max_val=5.0),
        tyre_wear=_as_float(gameplay_sec, "tyre_wear", 1.0, min_val=0.0, max_val=5.0),
        tyre_blankets=_as_bool(gameplay_sec, "tyre_blankets", True),
        hide_leaderboard_bar=_as_bool(gameplay_sec, "hide_leaderboard_bar", True),
        show_proximity_arrows=_as_bool(gameplay_sec, "show_proximity_arrows", False),
        assists_preset_name=assists_name,
        enable_python_apps=_as_bool(hud_sec, "enable_python_apps", True),
        use_new_taskbar=_as_bool(hud_sec, "use_new_taskbar", False),
        apply_controls_preset=apply_controls,
        controls_preset_path=controls_preset_path,
        force_overwrite_controls=_as_bool(
            controls_sec, "force_overwrite_controls", False
        ),
        cm_shortcut=cm_shortcut,
        install_smp_pack=_as_bool(modules_sec, "install_smp_pack", True),
        run_browser_assist=_as_bool(modules_sec, "run_browser_assist", True),
        cleanup_removed_cars=_as_bool(modules_sec, "cleanup_removed_cars", False),
        removed_cars_cleanup_patterns=_as_str_tuple(raw, "removed_cars_cleanup_patterns"),
    )


def _parse_mod_kind(raw_kind: str, mod_id: str) -> ModKind:
    normalized = raw_kind.strip().lower()
    aliases = {
        "hud": "hud_app",
        "app": "hud_app",
    }
    normalized = aliases.get(normalized, normalized)
    try:
        return ModKind(normalized)
    except ValueError as exc:
        valid_values = ", ".join(k.value for k in ModKind)
        raise SetupError(
            f"Неизвестный тип мода kind='{raw_kind}' у '{mod_id}' в mods.json.\n"
            f"Допустимые значения kind: {valid_values}"
        ) from exc


def _parse_mod_entry(
    entry: Any,
    section: str,
    source_mode: str,
    seen_ids: set[str],
) -> ModSpec:
    if not isinstance(entry, dict):
        raise SetupError(
            f"Каждый элемент секции '{section}' в mods.json должен быть объектом {{...}}."
        )

    mod_id = str(entry.get("id") or "").strip()
    if not mod_id:
        raise SetupError(f"В секции '{section}' файла mods.json найден мод без поля 'id'.")
    if mod_id in seen_ids:
        raise SetupError(
            f"Дублирующийся id='{mod_id}' в mods.json. У каждого мода должен быть уникальный id."
        )
    seen_ids.add(mod_id)

    name = str(entry.get("name") or mod_id).strip()
    version = str(entry.get("version") or "Stable").strip()

    default_kind = {
        "cars": "car",
        "tracks": "track",
        "sounds": "sound_pack",
    }.get(section, "generic")
    raw_kind = str(entry.get("kind") or default_kind)
    kind = _parse_mod_kind(raw_kind, mod_id)

    # Поддерживаем и "urls": [...], и одиночную "url": "..." для удобства ручного редактирования
    urls_list = list(_as_str_tuple(entry, "urls"))
    single_url = entry.get("url")
    if isinstance(single_url, str) and single_url.strip():
        if single_url.strip() not in urls_list:
            urls_list.insert(0, single_url.strip())

    raw_group = entry.get("group")
    optional_group = (
        str(raw_group).strip().lower()
        if isinstance(raw_group, str) and raw_group.strip()
        else None
    )

    enabled_raw = entry.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        raise SetupError(
            f"Поле 'enabled' у мода '{mod_id}' в mods.json должно быть true или false."
        )

    return ModSpec(
        mod_id=mod_id,
        name=name,
        version=version,
        kind=kind,
        urls=tuple(urls_list),
        source_mode=source_mode,
        github_repo=str(entry.get("github_repo") or "").strip(),
        github_asset_name=str(entry.get("github_asset_name") or "").strip(),
        marker_paths=_as_str_tuple(entry, "marker_paths"),
        marker_globs=_as_str_tuple(entry, "marker_globs"),
        expected_filename_hint=str(entry.get("expected_filename_hint") or "").strip(),
        install_notes=str(entry.get("notes") or "").strip(),
        optional_group=optional_group,
        enabled=enabled_raw,
        section=section,
    )


def load_mods_catalog(mods_path: Path, cfg: UserConfig) -> ModsCatalog:
    """Читает mods.json, валидирует каталог и применяет фильтры из config.json."""
    raw = _load_json_dict(mods_path, "mods.json")
    seen_ids: set[str] = set()

    # 1. Базовые [AUTO]-компоненты
    raw_auto = raw.get("auto_core")
    if not isinstance(raw_auto, list):
        raise SetupError("Секция 'auto_core' в mods.json должна быть списком [...].")

    auto_core: list[ModSpec] = []
    for entry in raw_auto:
        spec = _parse_mod_entry(entry, "auto_core", "auto", seen_ids)
        if spec.enabled:
            auto_core.append(spec)

    # 2. SMP Racing eSports
    smp_raw = _as_dict(raw, "smp_racing")
    smp_enabled = _as_bool(smp_raw, "enabled", True) and cfg.install_smp_pack
    smp_cfg = SmpPackConfig(
        enabled=smp_enabled,
        name=_as_str(smp_raw, "name", "SMP Racing eSports Pack"),
        public_url=_as_str(
            smp_raw, "public_url", "https://disk.yandex.ru/d/qxXqHY6NW-Tehw"
        ).strip(),
        preferred_branch=_as_str(smp_raw, "preferred_branch", "В сборе").strip(),
    )

    # 3. Интерактивные [WATCHER]-моды по секциям
    watcher_mods: list[ModSpec] = []
    for sec_name in WATCHER_JSON_SECTIONS:
        sec_list = raw.get(sec_name)
        if sec_list is None:
            continue
        if not isinstance(sec_list, list):
            raise SetupError(f"Секция '{sec_name}' в mods.json должна быть списком [...].")
        for entry in sec_list:
            spec = _parse_mod_entry(entry, sec_name, "watcher", seen_ids)
            if not spec.enabled:
                continue
            watcher_mods.append(spec)

    return ModsCatalog(
        auto_core=auto_core,
        smp_racing=smp_cfg,
        watcher_mods=watcher_mods,
    )

