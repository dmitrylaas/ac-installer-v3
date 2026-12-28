from __future__ import annotations

import configparser
import json
import logging
import os
from pathlib import Path
from typing import Mapping

from . import SetupError
from .env_utils import BackupManager, get_cm_local_appdata_dir
from .manifest import (
    UserConfig,
    VALID_NECK_FX_PRESETS,
    VALID_PP_FILTER_CHOICES,
    ValidationReport,
)


# Пресеты CSP Neck FX для кокпита (1-е лицо)
NECK_FX_PRESETS: dict[str, dict[str, dict[str, str]]] = {
    "balanced": {
        "BASIC": {
            "ENABLED": "1",
        },
        "ALIGNMENT_BASE": {
            "BLEND_WITH_HORIZON": "0.35",
            "LOCK_HORIZON": "0",
            "PITCH_FILTER": "0.35",
            "ROLL_FILTER": "0.35",
        },
        "LOOK_AHEAD": {
            "ENABLED": "1",
            "STEER_GAIN": "0.18",
            "VELOCITY_GAIN": "0.42",
            "VELOCITY_FILTER": "0.25",
            "MAX_ANGLE": "22",
            "REVERSE_LOOK_BACK": "0",
        },
        "G_FORCES": {
            "ENABLED": "1",
            "LATERAL_GAIN": "0.22",
            "LONGITUDINAL_GAIN": "0.20",
            "VERTICAL_GAIN": "0.25",
            "ROLL_GAIN": "0.15",
            "PITCH_GAIN": "0.18",
        },
        "TILT": {
            "SMOOTHING": "0.35",
        },
    },
    "dynamic": {
        "BASIC": {
            "ENABLED": "1",
        },
        "ALIGNMENT_BASE": {
            "BLEND_WITH_HORIZON": "0.20",
            "LOCK_HORIZON": "0",
            "PITCH_FILTER": "0.25",
            "ROLL_FILTER": "0.25",
        },
        "LOOK_AHEAD": {
            "ENABLED": "1",
            "STEER_GAIN": "0.28",
            "VELOCITY_GAIN": "0.60",
            "VELOCITY_FILTER": "0.20",
            "MAX_ANGLE": "30",
            "REVERSE_LOOK_BACK": "0",
        },
        "G_FORCES": {
            "ENABLED": "1",
            "LATERAL_GAIN": "0.35",
            "LONGITUDINAL_GAIN": "0.32",
            "VERTICAL_GAIN": "0.35",
            "ROLL_GAIN": "0.24",
            "PITCH_GAIN": "0.26",
        },
        "TILT": {
            "SMOOTHING": "0.25",
        },
    },
    "calm": {
        "BASIC": {
            "ENABLED": "1",
        },
        "ALIGNMENT_BASE": {
            "BLEND_WITH_HORIZON": "0.55",
            "LOCK_HORIZON": "0",
            "PITCH_FILTER": "0.50",
            "ROLL_FILTER": "0.50",
        },
        "LOOK_AHEAD": {
            "ENABLED": "1",
            "STEER_GAIN": "0.10",
            "VELOCITY_GAIN": "0.22",
            "VELOCITY_FILTER": "0.35",
            "MAX_ANGLE": "14",
            "REVERSE_LOOK_BACK": "0",
        },
        "G_FORCES": {
            "ENABLED": "1",
            "LATERAL_GAIN": "0.12",
            "LONGITUDINAL_GAIN": "0.10",
            "VERTICAL_GAIN": "0.15",
            "ROLL_GAIN": "0.08",
            "PITCH_GAIN": "0.10",
        },
        "TILT": {
            "SMOOTHING": "0.50",
        },
    },
}

_PYTHON_HUD_KEYWORDS: tuple[str, ...] = (
    "sidekick",
    "helicorsa",
)


def _fmt_num(value: float) -> str:
    """Компактно форматирует вещественное число для .ini (1.0 -> '1', 0.05 -> '0.05')."""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def _float_matches(raw_value: str | None, expected: float, tol: float = 1e-3) -> bool:
    if raw_value is None:
        return False
    try:
        return abs(float(raw_value.strip()) - expected) <= tol
    except ValueError:
        return False


def _patch_clip_plane_value(existing_raw: str | None, near_str: str, opt_up: str) -> str:
    """
    Обновляет ближнюю плоскость отсечения без затирания второго параметра.
    В CSP [ADAPTIVE_CLIP_PLANES] NEAR_PLANE задаётся парой значений (например, '0.1, 10'):
    первое — для вида из кокпита, второе — для внешних/дальних камер.
    """
    if existing_raw:
        # Убираем возможные inline-комментарии CSP (;)
        cleaned = existing_raw.split(";", 1)[0].strip()
        if "," in cleaned:
            parts = [p.strip() for p in cleaned.split(",")]
            if len(parts) >= 2 and parts[1]:
                parts[0] = near_str
                return ", ".join(parts)
    if opt_up == "NEAR_PLANE":
        return f"{near_str}, 10"
    return near_str


def _filter_expects_lcs(pp_filter_choice: str, active_filter: str) -> bool:
    """
    Определяет, нужен ли режим Linear Color Space (LCS=1) или классическая Gamma (LCS=0).
    Natural Mod и встроенный default калиброваны под Gamma; PureLIFE LCS — под LCS.
    """
    low_filter = active_filter.strip().lower()
    if "lcs" in low_filter:
        return True
    if "purelife" in low_filter and pp_filter_choice.strip().lower() == "purelife":
        return True
    return False


class ACIniHandler:
    """
    Регистрозависимый обработчик .ini для Assetto Corsa и CSP.
    Гарантирует: interpolation=None, strict=False, optionxform=str,
    space_around_delimiters=False, сохранение нетронутых секций/ключей и атомарную запись.
    """

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger

    def create_parser(self) -> configparser.ConfigParser:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.optionxform = str  # type: ignore[assignment]
        return parser

    def read(self, path: Path) -> configparser.ConfigParser:
        parser = self.create_parser()
        if not path.is_file():
            return parser

        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            parser.read_string(raw_text)
        except configparser.MissingSectionHeaderError:
            self._logger.warning(
                "Файл %s содержит строки до первой секции [SECTION] — пропускаем заголовок.",
                path,
            )
            lines = raw_text.splitlines()
            first_sec_idx = next(
                (i for i, line in enumerate(lines) if line.lstrip().startswith("[")),
                len(lines),
            )
            cleaned = "\n".join(lines[first_sec_idx:])
            if cleaned.strip():
                parser.read_string(cleaned)
        except configparser.Error as exc:
            self._logger.warning(
                "Нестандартный синтаксис в %s (%s) — создаём чистую структуру поверх бэкапа.",
                path,
                exc,
            )
            return self.create_parser()

        return parser

    def write_atomic(self, path: Path, parser: configparser.ConfigParser) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(path.name + ".tmp")
        with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
            parser.write(f, space_around_delimiters=False)
        os.replace(tmp_path, path)

    def patch(
        self,
        path: Path,
        updates: Mapping[str, Mapping[str, str]],
        backup_mgr: BackupManager,
        base_dir: Path,
        scope: str = "docs",
    ) -> Path:
        """Делает бэкап существующего .ini и аккуратно обновляет только заданные секции/ключи."""
        if path.is_file():
            backup_mgr.backup_file(path, base_dir, scope=scope)

        parser = self.read(path)
        for section, kv_map in updates.items():
            if not parser.has_section(section):
                parser.add_section(section)
            for key, value in kv_map.items():
                parser.set(section, key, str(value))

        self.write_atomic(path, parser)
        self._logger.debug("Обновлён конфиг: %s", path)
        return path


class ConfigPatcher:
    """
    Применяет все конфиги v3.0 из config.json с самоинтроспекцией шаблонов CSP v0.2.11:
    - параметры монитора, PP-фильтра (Natural Mod / PureLIFE / default), CSP Motion Blur и AMD FSR;
    - камеры: кокпит 60° + near_plane (сохраняя пару значений CSP) + реальный system/cfg/chase_cam.ini;
    - пользовательский state-файл DynaCam (без правки исходников мода);
    - реализм (повреждения, топливо, износ шин, автосцепление) в assists.ini + JSON .cmpreset CM;
    - общий тумблер Python-приложений (gameplay.ini) + автоактивация Sidekick и Helicorsa в python.ini;
    - классическая/новая панель HUD (gui.ini) и эталонный пресет управления из presets/xbox_customs.ini.
    """

    def __init__(
        self,
        backup_mgr: BackupManager,
        logger: logging.Logger,
    ) -> None:
        self._backup_mgr = backup_mgr
        self._logger = logger
        self._ini = ACIniHandler(logger)
        self.resolved_pp_filter: str = "default"
        self.resolved_weather_mode: str = "Gamma"
        self.cm_assists_preset_path: Path | None = None
        self.applied_controls_preset_name: str = ""
        self.dynacam_state_path: Path | None = None
        self.activated_python_apps: list[str] = []

    def _patch_docs_ini(
        self,
        cfg: UserConfig,
        rel_path: str,
        updates: Mapping[str, Mapping[str, str]],
    ) -> Path:
        target = cfg.ac_docs_dir / rel_path
        return self._ini.patch(
            path=target,
            updates=updates,
            backup_mgr=self._backup_mgr,
            base_dir=cfg.ac_docs_dir,
            scope="docs",
        )

    def _patch_game_ini(
        self,
        cfg: UserConfig,
        rel_path: str,
        updates: Mapping[str, Mapping[str, str]],
    ) -> Path:
        target = cfg.ac_game_dir / rel_path
        return self._ini.patch(
            path=target,
            updates=updates,
            backup_mgr=self._backup_mgr,
            base_dir=cfg.ac_game_dir,
            scope="game",
        )

    def _read_csp_template(
        self,
        cfg: UserConfig,
        filename: str,
    ) -> configparser.ConfigParser | None:
        tpl_path = cfg.ac_game_dir / "extension" / "config" / filename
        if not tpl_path.is_file():
            return None
        return self._ini.read(tpl_path)

    def _resolve_pp_filter(self, cfg: UserConfig) -> str:
        """Находит точное имя реально установленного PP-фильтра в system/cfg/ppfilters/."""
        choice = cfg.pp_filter_choice.strip().lower()
        if choice == "default":
            return "default"

        pp_dir = cfg.ac_game_dir / "system" / "cfg" / "ppfilters"
        available = (
            sorted(p.stem for p in pp_dir.glob("*.ini") if p.is_file())
            if pp_dir.is_dir()
            else []
        )
        available_low = {name.lower(): name for name in available}

        def _pick_natural() -> str | None:
            if "natural_mod_base" in available_low:
                return available_low["natural_mod_base"]
            if "natural_mod" in available_low:
                return available_low["natural_mod"]
            for name in available:
                if "natural_mod" in name.lower():
                    return name
            return None

        def _pick_purelife() -> str | None:
            for name in available:
                low = name.lower()
                if "purelife" in low and "lcs" in low and "default" in low:
                    return name
            for name in available:
                low = name.lower()
                if "purelife" in low and "lcs" in low:
                    return name
            for name in available:
                low = name.lower()
                if "purelife" in low and "default" in low:
                    return name
            for name in available:
                if "purelife" in name.lower():
                    return name
            return None

        if choice == "purelife":
            selected = _pick_purelife() or _pick_natural()
        else:
            selected = _pick_natural() or _pick_purelife()

        if selected:
            self._logger.debug("Выбран установленный PP-фильтр: %s", selected)
            return selected

        return "default"

    def _detect_gamepad_assist_script(self, cfg: UserConfig) -> str:
        """Находит папку именно Advanced Gamepad Assist, исключая встроенный gamepad_force."""
        assist_root = cfg.ac_game_dir / "extension" / "lua" / "joypad-assist"
        if assist_root.is_dir():
            for child in sorted(assist_root.iterdir()):
                if child.is_dir():
                    low = child.name.lower()
                    if "force" in low:
                        continue
                    if "advanced" in low or "assist" in low:
                        self._logger.debug("Определён скрипт Gamepad FX: %s", child.name)
                        return child.name
        return "Advanced Gamepad Assist"

    def _build_extra_fx_updates(self, cfg: UserConfig) -> dict[str, dict[str, str]]:
        """
        Включает Extra FX ТОЛЬКО ради CSP Motion Blur,
        принудительно отключая все тяжёлые модули (SSLR, SSAO, Volumetric, TAA и т.д.).
        """
        if not cfg.enable_motion_blur:
            return {"BASIC": {"ENABLED": "0"}}

        q_str = str(cfg.motion_blur_quality)
        amt_str = _fmt_num(cfg.motion_blur_amount)

        updates: dict[str, dict[str, str]] = {"BASIC": {"ENABLED": "1"}}
        tpl = self._read_csp_template(cfg, "extra_fx.ini")

        if tpl is not None and tpl.sections():
            found_mb = False
            for sec in tpl.sections():
                sec_up = sec.upper()
                if sec_up == "BASIC":
                    continue
                options = set(tpl.options(sec))
                toggle_keys = [k for k in ("ENABLED", "ACTIVE") if k in options]
                if not toggle_keys:
                    continue

                if "MOTION_BLUR" in sec_up:
                    found_mb = True
                    mb_cfg: dict[str, str] = {k: "1" for k in toggle_keys}
                    if "QUALITY" in options:
                        mb_cfg["QUALITY"] = q_str
                    if "AMOUNT" in options:
                        mb_cfg["AMOUNT"] = amt_str
                    if "LENGTH" in options:
                        mb_cfg["LENGTH"] = amt_str
                    updates[sec] = mb_cfg
                else:
                    updates[sec] = {k: "0" for k in toggle_keys}

            if not found_mb:
                updates["MOTION_BLUR"] = {
                    "ENABLED": "1",
                    "QUALITY": q_str,
                    "AMOUNT": amt_str,
                }
            return updates

        updates.update(
            {
                "MOTION_BLUR": {
                    "ENABLED": "1",
                    "QUALITY": q_str,
                    "AMOUNT": amt_str,
                },
                "LOCAL_REFLECTIONS": {"ENABLED": "0"},
                "AMBIENT_OCCLUSION": {"ENABLED": "0"},
                "SSAO": {"ENABLED": "0"},
                "TEMPORAL_AA": {"ENABLED": "0"},
                "TAA": {"ENABLED": "0"},
                "VOLUMETRIC_HEADLIGHTS": {"ENABLED": "0"},
                "BOUNCED_LIGHT": {"ENABLED": "0"},
                "LIGHT_BOUNCE": {"ENABLED": "0"},
                "GBUFFER_OPTIMIZATIONS": {"ENABLED": "0"},
            }
        )
        return updates

    def _build_weather_fx_updates(
        self,
        cfg: UserConfig,
        active_filter: str,
    ) -> dict[str, dict[str, str]]:
        """
        Настраивает Default WeatherFX с точным соответствием цветовой модели фильтру:
        - Gamma (LCS=0) для Natural Mod и встроенного default;
        - LCS (LCS=1) для PureLIFE LCS.
        """
        use_lcs = _filter_expects_lcs(cfg.pp_filter_choice, active_filter)
        lcs_flag = "1" if use_lcs else "0"
        self.resolved_weather_mode = "LCS" if use_lcs else "Gamma"

        updates: dict[str, dict[str, str]] = {
            "BASIC": {"ENABLED": "1"},
            "WEATHER_FX": {
                "CONTROLLER_SCRIPT": "base",
                "WEATHER_SCRIPT": "default",
                "LCS": lcs_flag,
            },
        }
        tpl = self._read_csp_template(cfg, "weather_fx.ini")
        if tpl is not None:
            for sec in tpl.sections():
                opts = set(tpl.options(sec))
                if "USE_LINEAR_COLOR_SPACE" in opts:
                    updates.setdefault(sec, {})["USE_LINEAR_COLOR_SPACE"] = lcs_flag
                if "LIGHTING_STYLE" in opts:
                    updates.setdefault(sec, {})["LIGHTING_STYLE"] = lcs_flag
        return updates

    def _build_chaser_camera_updates(self, cfg: UserConfig) -> dict[str, dict[str, str]]:
        """Активирует DynaCam в CSP Chaser Camera (без несуществующих ключей)."""
        updates: dict[str, dict[str, str]] = {
            "BASIC": {
                "ENABLED": "1",
                "IMPLEMENTATION": "dynacam",
            }
        }
        tpl = self._read_csp_template(cfg, "chaser_camera.ini")
        if tpl is not None and tpl.has_section("BASIC"):
            basic_opts = set(tpl.options("BASIC"))
            if "SCRIPT" in basic_opts:
                updates["BASIC"]["SCRIPT"] = "dynacam"
        return updates

    def _patch_dynacam_user_state(self, cfg: UserConfig) -> Path | None:
        """
        Выполняет самоинтроспекцию схемы extension/lua/chaser-camera/dynacam/settings.ini
        и записывает chase_fov в пользовательский файл переопределений CSP:
        Documents\Assetto Corsa\cfg\extension\state\lua\chaser_camera\dynacam__settings.ini
        (не изменяя исходный файл внутри папки мода).
        """
        dynacam_dir = cfg.ac_game_dir / "extension" / "lua" / "chaser-camera" / "dynacam"
        schema_ini = dynacam_dir / "settings.ini"
        if not schema_ini.is_file():
            return None

        schema_parser = self._ini.read(schema_ini)
        updates: dict[str, dict[str, str]] = {}
        chase_fov_str = str(cfg.chase_fov)

        fov_key_names = {"FOV", "BASE_FOV", "DEFAULT_FOV", "CAMERA_FOV", "CHASE_FOV", "VERTICAL_FOV"}
        for sec in schema_parser.sections():
            for opt in schema_parser.options(sec):
                opt_up = opt.upper()
                if opt_up in fov_key_names:
                    updates.setdefault(sec, {})[opt] = chase_fov_str

        if not updates:
            return None

        rel_state = "cfg/extension/state/lua/chaser_camera/dynacam__settings.ini"
        written = self._patch_docs_ini(cfg, rel_state, updates)
        self.dynacam_state_path = written
        return written

    def _build_gamepad_fx_updates(self, cfg: UserConfig) -> dict[str, dict[str, str]]:
        """Включает расширение Gamepad FX и скрипт Advanced Gamepad Assist."""
        script_name = self._detect_gamepad_assist_script(cfg)
        updates: dict[str, dict[str, str]] = {
            "BASIC": {
                "ENABLED": "1",
                "SCRIPT": script_name,
            },
            "SCRIPT": {
                "ACTIVE": "1",
                "ENABLED": "1",
                "IMPLEMENTATION": script_name,
                "SCRIPT": script_name,
            },
        }
        tpl = self._read_csp_template(cfg, "gamepad_fx.ini")
        if tpl is not None:
            for sec in tpl.sections():
                opts = set(tpl.options(sec))
                if "IMPLEMENTATION" in opts:
                    updates.setdefault(sec, {})["IMPLEMENTATION"] = script_name
                if "SCRIPT" in opts:
                    updates.setdefault(sec, {})["SCRIPT"] = script_name
                if sec.upper() == "SCRIPT" and "ACTIVE" in opts:
                    updates.setdefault(sec, {})["ACTIVE"] = "1"
                if sec.upper() == "BASIC" and "ENABLED" in opts:
                    updates.setdefault(sec, {})["ENABLED"] = "1"
        return updates

    def _build_graphics_adjustments_updates(
        self, cfg: UserConfig
    ) -> dict[str, dict[str, str]]:
        """
        Настраивает graphics_adjustments.ini:
        - уменьшает ближнюю плоскость отсечения (cockpit_near_plane), сохраняя второе
          число пары NEAR_PLANE (например, '0.05, 10') для внешних камер;
        - задаёт опциональный AMD FSR Ultra Quality.
        """
        fsr_flag = "1" if cfg.enable_amd_fsr else "0"
        near_str = _fmt_num(cfg.cockpit_near_plane)

        updates: dict[str, dict[str, str]] = {
            "BASIC": {"ENABLED": "1"},
            "FSR": {
                "ACTIVE": fsr_flag,
                "ENABLED": fsr_flag,
                "QUALITY": "0",
                "SHARPNESS": "0.45",
            },
            "AMD_FIDELITYFX_SUPER_RESOLUTION": {
                "ENABLED": fsr_flag,
                "QUALITY": "0",
                "SHARPENING": "0.45",
            },
        }

        tpl = self._read_csp_template(cfg, "graphics_adjustments.ini")
        found_clip_plane = False
        if tpl is not None:
            for sec in tpl.sections():
                sec_up = sec.upper()
                opts = set(tpl.options(sec))

                if "FSR" in sec_up or "FIDELITYFX" in sec_up:
                    sec_upd = updates.setdefault(sec, {})
                    if "ACTIVE" in opts:
                        sec_upd["ACTIVE"] = fsr_flag
                    if "ENABLED" in opts:
                        sec_upd["ENABLED"] = fsr_flag

                if "CLIP" in sec_up or "NEAR" in sec_up:
                    sec_upd = updates.setdefault(sec, {})
                    if "ENABLED" in opts:
                        sec_upd["ENABLED"] = "1"
                    if "ACTIVE" in opts:
                        sec_upd["ACTIVE"] = "1"
                    for opt in opts:
                        opt_up = opt.upper()
                        if opt_up in (
                            "NEAR_PLANE",
                            "COCKPIT_NEAR",
                            "COCKPIT_NEAR_PLANE",
                            "FIRST_PERSON_NEAR",
                            "NEAR_CLIP",
                        ):
                            raw_tpl_val = tpl.get(sec, opt, fallback="")
                            sec_upd[opt] = _patch_clip_plane_value(
                                raw_tpl_val, near_str, opt_up
                            )
                            found_clip_plane = True

        if not found_clip_plane:
            updates["ADAPTIVE_CLIP_PLANES"] = {
                "ENABLED": "1",
                "NEAR_PLANE": f"{near_str}, 10",
            }

        return updates

    def _build_gui_updates(self, cfg: UserConfig) -> dict[str, dict[str, str]]:
        """Управляет панелью HUD CSP (классическая с кнопками 1-4 или New taskbar)."""
        taskbar_flag = "1" if cfg.use_new_taskbar else "0"
        updates: dict[str, dict[str, str]] = {"BASIC": {"ENABLED": "1"}}

        tpl = self._read_csp_template(cfg, "gui.ini")
        found_taskbar = False
        if tpl is not None:
            for sec in tpl.sections():
                sec_up = sec.upper()
                if "TASKBAR" in sec_up:
                    opts = set(tpl.options(sec))
                    sec_upd = updates.setdefault(sec, {})
                    if "ENABLED" in opts:
                        sec_upd["ENABLED"] = taskbar_flag
                        found_taskbar = True
                    if "ACTIVE" in opts:
                        sec_upd["ACTIVE"] = taskbar_flag
                        found_taskbar = True
                    if "NEW_TASKBAR" in opts:
                        sec_upd["NEW_TASKBAR"] = taskbar_flag
                        found_taskbar = True

        if not found_taskbar:
            updates["NEW_TASKBAR"] = {"ENABLED": taskbar_flag}

        return updates

    def _build_assists_dict(self, cfg: UserConfig) -> dict[str, dict[str, str]]:
        return {
            "ASSISTS": {
                "IDEAL_LINE": "0",
                "AUTO_BLIP": "1" if cfg.auto_blip else "0",
                "STABILITY_CONTROL": "0",
                "AUTO_BRAKE": "0",
                "AUTO_SHIFTER": "1" if cfg.auto_shifter else "0",
                "ABS": "1",
                "TRACTION_CONTROL": "1",
                "AUTO_CLUTCH": "1" if cfg.auto_clutch else "0",
                "VISUAL_DAMAGE": "1" if cfg.visual_damage else "0",
                "DAMAGE_RATE": _fmt_num(cfg.damage_rate),
                "FUEL_RATE": _fmt_num(cfg.fuel_rate),
                "TYRE_WEAR": _fmt_num(cfg.tyre_wear),
                "TYRE_BLANKETS": "1" if cfg.tyre_blankets else "0",
                "SLIPSTREAM": "1",
            },
        }

    def _write_cm_assists_preset(self, cfg: UserConfig) -> Path | None:
        """
        Создаёт канонический JSON-пресет сложности Content Manager в
        %LOCALAPPDATA%\AcTools Content Manager\Presets\Assists\<name>.cmpreset
        (Content Manager читает .cmpreset строго в формате JSON).
        """
        try:
            cm_dir = get_cm_local_appdata_dir()
            presets_dir = cm_dir / "Presets" / "Assists"
            presets_dir.mkdir(parents=True, exist_ok=True)
            preset_path = presets_dir / f"{cfg.assists_preset_name}.cmpreset"

            if preset_path.is_file():
                self._backup_mgr.backup_file(preset_path, cm_dir, scope="cm_appdata")

            payload = {
                "IdealLine": False,
                "AutoClutch": bool(cfg.auto_clutch),
                "AutoBlip": bool(cfg.auto_blip),
                "AutoShifter": bool(cfg.auto_shifter),
                "AutoBrake": False,
                "TractionControl": 1,
                "Abs": 1,
                "StabilityControl": 0,
                "TyreBlankets": bool(cfg.tyre_blankets),
                "VisualDamage": bool(cfg.visual_damage),
                "Damage": int(round(cfg.damage_rate * 100)),
                "FuelRate": int(round(cfg.fuel_rate * 100)),
                "TyreWear": int(round(cfg.tyre_wear * 100)),
                "Slipstream": 1,
            }

            tmp_path = preset_path.with_name(preset_path.name + ".tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, preset_path)
            self._logger.debug("Записан JSON-пресет ассистов CM: %s", preset_path)
            self.cm_assists_preset_path = preset_path
            return preset_path
        except OSError as exc:
            self._logger.debug("Не удалось записать .cmpreset ассистов CM: %s", exc)
            return None

    def _apply_controls_preset(self, cfg: UserConfig) -> list[Path]:
        """
        Сохраняет эталонный пресет из presets/xbox_customs.ini в savedsetups/
        и применяет его к cfg/controls.ini (без затирания уже настроенного руля).
        """
        if not cfg.apply_controls_preset or cfg.controls_preset_path is None:
            return []

        preset_src = cfg.controls_preset_path
        preset_filename = preset_src.name
        preset_parser = self._ini.read(preset_src)

        updates: dict[str, dict[str, str]] = {}
        for sec in preset_parser.sections():
            updates[sec] = {k: preset_parser.get(sec, k) for k in preset_parser.options(sec)}

        if not updates:
            self._logger.warning("Файл пресета управления %s пуст — пропуск.", preset_src)
            return []

        launcher_sec = updates.setdefault("__LAUNCHER_CM", {})
        launcher_sec["PRESET_CHANGED"] = "0"
        launcher_sec["PRESET_NAME"] = f"savedsetups\\{preset_filename}"

        written: list[Path] = []
        saved_rel = f"cfg/controllers/savedsetups/{preset_filename}"
        written.append(self._patch_docs_ini(cfg, saved_rel, updates))
        self.applied_controls_preset_name = preset_filename

        controls_path = cfg.ac_docs_dir / "cfg" / "controls.ini"
        should_apply_main = cfg.force_overwrite_controls or not controls_path.is_file()
        if not should_apply_main:
            existing = self._ini.read(controls_path)
            if not existing.has_section("GEARUP"):
                should_apply_main = True
            elif existing.get("GLANCELEFT", "XBOXBUTTON", fallback="").strip() == "LB":
                should_apply_main = True

        if should_apply_main:
            written.append(self._patch_docs_ini(cfg, "cfg/controls.ini", updates))

        return written

    def _activate_python_hud_apps(self, cfg: UserConfig) -> list[str]:
        """Активирует установленные Python HUD-приложения (Sidekick, Helicorsa) в cfg/python.ini."""
        if not cfg.enable_python_apps:
            return []

        py_root = cfg.ac_game_dir / "apps" / "python"
        if not py_root.is_dir():
            return []

        matched_folders: list[str] = []
        for child in sorted(py_root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir():
                continue
            low = child.name.lower()
            if any(kw in low for kw in _PYTHON_HUD_KEYWORDS):
                matched_folders.append(child.name)

        if not matched_folders:
            return []

        python_ini_path = cfg.ac_docs_dir / "cfg" / "python.ini"
        existing_parser = self._ini.read(python_ini_path)
        existing_by_lower = {sec.lower(): sec for sec in existing_parser.sections()}

        updates: dict[str, dict[str, str]] = {}
        activated: list[str] = []
        for folder in matched_folders:
            sec_name = existing_by_lower.get(folder.lower(), folder.upper())
            updates[sec_name] = {"ACTIVE": "1"}
            activated.append(sec_name)

        self._ini.patch(
            path=python_ini_path,
            updates=updates,
            backup_mgr=self._backup_mgr,
            base_dir=cfg.ac_docs_dir,
            scope="docs",
        )
        return activated

    def apply_all(self, cfg: UserConfig) -> list[Path]:
        """Генерирует и патчит все .ini-файлы Assetto Corsa, CSP v0.2.11 и JSON-пресет CM."""
        preset_key = cfg.neck_fx_preset.strip().lower()
        if preset_key not in VALID_NECK_FX_PRESETS:
            raise SetupError(
                f"Неизвестный пресет camera.neck_fx_preset='{cfg.neck_fx_preset}'. "
                f"Допустимо: {', '.join(VALID_NECK_FX_PRESETS)}."
            )
        if cfg.pp_filter_choice.strip().lower() not in VALID_PP_FILTER_CHOICES:
            raise SetupError(
                f"Неизвестный выбор graphics.pp_filter_choice='{cfg.pp_filter_choice}'. "
                f"Допустимо: {', '.join(VALID_PP_FILTER_CHOICES)}."
            )

        cockpit_fov_str = str(cfg.cockpit_fov)
        self.resolved_pp_filter = self._resolve_pp_filter(cfg)
        modified: list[Path] = []

        # 1. Полный канонический video.ini из config.json
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/video.ini",
                {
                    "HEADER": {
                        "VERSION": "2",
                    },
                    "VIDEO": {
                        "FULLSCREEN": "1" if cfg.fullscreen else "0",
                        "ANISOTROPIC": str(cfg.anisotropic),
                        "AASAMPLES": str(cfg.aa_samples),
                        "VSYNC": "0",
                        "AAQUALITY": "0",
                        "SHADOW_MAP_SIZE": str(cfg.shadow_map_size),
                        "DISABLE_LEGACY_HDR": "1",
                        "FPS_CAP_MS": str(cfg.fps_cap_ms),
                        "WIDTH": str(cfg.width),
                        "HEIGHT": str(cfg.height),
                        "INDEX": "0",
                    },
                    "CAMERA": {
                        "MODE": "DEFAULT",
                        "FOV": cockpit_fov_str,
                    },
                    "EFFECTS": {
                        "MOTION_BLUR": "0",
                        "FX_AA": "0",
                        "SMOKE": "3",
                        "RENDER_SMOKE_IN_MIRROR": "0",
                    },
                    "CUBEMAP": {
                        "SIZE": "512",
                        "FACES_PER_FRAME": "1",
                        "FARPLANE": "400",
                    },
                    "MIRROR": {
                        "SIZE": "512",
                        "HQ": "0",
                    },
                    "ASSETTOCORSA": {
                        "HIDE_ARMS": "0",
                        "LOCK_STEER": "0",
                        "WORLD_DETAIL": "5",
                        "HIDE_STEER": "0",
                    },
                    "POST_PROCESS": {
                        "ENABLED": "1",
                        "HEAT_SHIMMER": "1",
                        "RAYS_OF_GOD": "1",
                        "FXAA": "0",
                        "QUALITY": "4",
                        "GLARE": "3",
                        "DOF": "0",
                        "FILTER": self.resolved_pp_filter,
                    },
                },
            )
        )

        # 2. Камера кокпита (FOV 60° по умолчанию)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/camera_onboard.ini",
                {
                    "MODE": {"FOV": cockpit_fov_str},
                    "CAMERA": {"FOV": cockpit_fov_str},
                },
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/camera_onboard_free.ini",
                {
                    "CAMERA": {"FOV": cockpit_fov_str},
                },
            )
        )

        # 3. Камеры 3-го лица (Chase 0 / Chase 1) — строго в assettocorsa/system/cfg/chase_cam.ini!
        modified.append(
            self._patch_game_ini(
                cfg,
                "system/cfg/chase_cam.ini",
                {
                    "CHASE_0": {
                        "DISTANCE": _fmt_num(cfg.chase_0.distance),
                        "HEIGHT": _fmt_num(cfg.chase_0.height),
                        "PITCH": _fmt_num(cfg.chase_0.pitch),
                    },
                    "CHASE_1": {
                        "DISTANCE": _fmt_num(cfg.chase_1.distance),
                        "HEIGHT": _fmt_num(cfg.chase_1.height),
                        "PITCH": _fmt_num(cfg.chase_1.pitch),
                    },
                },
            )
        )

        # 4. Реализм и автосцепление: cfg/assists.ini + JSON .cmpreset для Content Manager
        assists_updates = self._build_assists_dict(cfg)
        modified.append(self._patch_docs_ini(cfg, "cfg/assists.ini", assists_updates))
        cm_preset = self._write_cm_assists_preset(cfg)
        if cm_preset is not None:
            modified.append(cm_preset)

        # 5. Геймплей: главный тумблер Python-приложений + полоса 1-8 + стрелки соперников
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/gameplay.ini",
                {
                    "PYTHON": {
                        "ENABLE_PYTHON": "1" if cfg.enable_python_apps else "0",
                    },
                    "OVERLAY_LEADERBOARD": {
                        "ACTIVE": "0" if cfg.hide_leaderboard_bar else "1",
                    },
                    "GUI": {
                        "ACTIVE": "1",
                    },
                },
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/proximity_indicator.ini",
                {
                    "SETTINGS": {
                        "HIDE": "0" if cfg.show_proximity_arrows else "1",
                    },
                },
            )
        )

        # 6. Эталонный профиль Xbox Controller из presets/xbox_customs.ini
        modified.extend(self._apply_controls_preset(cfg))

        # 7. Расширенный лимит аудиоканалов для стабильного звука в плотном пелотоне
        modified.append(
            self._patch_game_ini(
                cfg,
                "system/cfg/audio.ini",
                {
                    "SETTINGS": {
                        "MAX_CHANNELS": "512",
                    },
                },
            )
        )

        # --- Конфиги CSP v0.2.11 (Documents\Assetto Corsa\cfg\extension\) ---

        # 8. WeatherFX (Default + автоподбор Gamma / LCS под активный PP-фильтр)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/weather_fx.ini",
                self._build_weather_fx_updates(cfg, self.resolved_pp_filter),
            )
        )

        # 9. Extra FX — ТОЛЬКО CSP Motion Blur (без SSLR/SSAO)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/extra_fx.ini",
                self._build_extra_fx_updates(cfg),
            )
        )

        # 10. Chaser Camera — DynaCam + пользовательский state-файл FOV
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/chaser_camera.ini",
                self._build_chaser_camera_updates(cfg),
            )
        )
        dynacam_state = self._patch_dynacam_user_state(cfg)
        if dynacam_state is not None:
            modified.append(dynacam_state)

        # 11. Gamepad FX — Advanced Gamepad Assist
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/gamepad_fx.ini",
                self._build_gamepad_fx_updates(cfg),
            )
        )

        # 12. Neck FX (кокпит)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/neck.ini",
                NECK_FX_PRESETS[preset_key],
            )
        )

        # 13. Lighting FX, Grass FX, Smart Shadows, Particles FX, Skidmarks FX, GUI (taskbar)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/lighting_fx.ini",
                {"BASIC": {"ENABLED": "1"}},
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/grass_fx.ini",
                {
                    "BASIC": {
                        "ENABLED": "1",
                        "DENSITY_MULT": "0.65",
                        "LOD_MULT": "0.85",
                        "MASK_MAIN_THRESHOLD": "0.5",
                    },
                },
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/smart_shadows.ini",
                {"BASIC": {"ENABLED": "1"}},
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/particles_fx.ini",
                {"BASIC": {"ENABLED": "1"}},
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/skidmarks_fx.ini",
                {"BASIC": {"ENABLED": "1"}},
            )
        )
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/gui.ini",
                self._build_gui_updates(cfg),
            )
        )

        # 14. FFB Tweaks — нейтральный задел под будущий руль Direct Drive
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/ffb_tweaks.ini",
                {
                    "BASIC": {"ENABLED": "0"},
                    "MORE_PHYSICALLY_ACCURATE": {
                        "ACTIVE": "0",
                        "GYRO_STRENGTH": "0.25",
                        "RANGE_COMPRESSION": "1.0",
                    },
                },
            )
        )

        # 15. CSP Audio Reverb
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/general.ini",
                {
                    "AUDIO": {
                        "ADDITIONAL_REVERB": "1",
                    },
                },
            )
        )

        # 16. Graphics Adjustments (near_plane для приборки + опциональный AMD FSR)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/graphics_adjustments.ini",
                self._build_graphics_adjustments_updates(cfg),
            )
        )

        # 17. Автоактивация Sidekick и Helicorsa в cfg/python.ini
        self.activated_python_apps = self._activate_python_hud_apps(cfg)
        if self.activated_python_apps:
            modified.append(cfg.ac_docs_dir / "cfg" / "python.ini")

        return modified


class InstallValidator:
    """Проверяет целостность ключевых файлов и конфигов после установки v3.0."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._ini = ACIniHandler(logger)

    def _read_ini_value(self, path: Path, section: str, key: str) -> str | None:
        if not path.is_file():
            return None
        parser = self._ini.read(path)
        if parser.has_option(section, key):
            return parser.get(section, key).strip()
        return None

    def _is_python_app_active(self, python_ini: Path, folder_name: str) -> bool:
        if not python_ini.is_file():
            return False
        parser = self._ini.read(python_ini)
        low_target = folder_name.lower()
        for sec in parser.sections():
            if sec.lower() == low_target:
                return parser.get(sec, "ACTIVE", fallback="0").strip() == "1"
        return False

    def _count_content_dirs(self, base_dir: Path) -> int:
        if not base_dir.is_dir():
            return 0
        return sum(
            1
            for item in base_dir.iterdir()
            if item.is_dir() and not item.name.startswith(".")
        )

    def _count_smp_tracks(self, tracks_dir: Path) -> int:
        if not tracks_dir.is_dir():
            return 0
        ru_tokens = (
            "smp_",
            "moscow",
            "sochi",
            "smolensk",
            "kazan",
            "nring",
            "myachkovo",
            "adm",
            "grozny",
            "togliatti",
        )
        return sum(
            1
            for item in tracks_dir.iterdir()
            if item.is_dir() and any(tok in item.name.lower() for tok in ru_tokens)
        )

    def validate(
        self,
        cfg: UserConfig,
        smp_enabled: bool | None = None,
    ) -> ValidationReport:
        report = ValidationReport()
        game = cfg.ac_game_dir
        docs = cfg.ac_docs_dir

        # 1. Content Manager
        cm_ok = (game / "Content Manager.exe").is_file()
        report.checks.append(
            (
                "Content Manager (Lite)",
                cm_ok,
                "Найден Content Manager.exe" if cm_ok else "Content Manager.exe не найден",
            )
        )

        # 2. CSP v0.2.11
        csp_ok = (game / "dwrite.dll").is_file() and (game / "extension").is_dir()
        report.checks.append(
            (
                "Custom Shaders Patch (CSP v0.2.11)",
                csp_ok,
                "Найдены dwrite.dll и extension/" if csp_ok else "Нет dwrite.dll или extension/",
            )
        )

        # 3. Advanced Gamepad Assist
        assist_root = game / "extension" / "lua" / "joypad-assist"
        aga_matches = [
            p
            for p in (assist_root.iterdir() if assist_root.is_dir() else [])
            if p.is_dir()
            and "force" not in p.name.lower()
            and ("advanced" in p.name.lower() or "assist" in p.name.lower())
        ]
        aga_ok = bool(aga_matches)
        report.checks.append(
            (
                "Advanced Gamepad Assist",
                aga_ok,
                f"Установлен ({aga_matches[0].name})"
                if aga_ok
                else "Не найден в extension/lua/joypad-assist/",
            )
        )

        # 4. PP-фильтр + соответствие WeatherFX (Gamma / LCS)
        active_filter = (
            self._read_ini_value(docs / "cfg" / "video.ini", "POST_PROCESS", "FILTER")
            or "default"
        )
        filter_file = game / "system" / "cfg" / "ppfilters" / f"{active_filter}.ini"
        filter_exists = filter_file.is_file() or active_filter == "default"

        expected_lcs = "1" if _filter_expects_lcs(cfg.pp_filter_choice, active_filter) else "0"
        expected_mode = "LCS" if expected_lcs == "1" else "Gamma"
        wfx_lcs = self._read_ini_value(
            docs / "cfg" / "extension" / "weather_fx.ini", "WEATHER_FX", "LCS"
        )
        wfx_mode_ok = wfx_lcs == expected_lcs
        pp_ok = filter_exists and wfx_mode_ok

        if not filter_exists:
            pp_detail = f"Фильтр {active_filter}.ini не найден"
        elif not wfx_mode_ok:
            pp_detail = (
                f"Активен: {active_filter}, но WeatherFX LCS={wfx_lcs} "
                f"(ожидалось {expected_mode}/LCS={expected_lcs})"
            )
        else:
            pp_detail = f"Активен: {active_filter} (WeatherFX: {expected_mode})"

        report.checks.append(
            (
                "PP-фильтр и WeatherFX",
                pp_ok,
                pp_detail,
            )
        )
        if active_filter == "default" and cfg.pp_filter_choice != "default":
            expected_label = (
                "Natural Mod PP Filter"
                if cfg.pp_filter_choice == "natural"
                else "PureLIFE PPFilter-Pack"
            )
            report.warnings.append(
                f"Сейчас в video.ini стоит стандартный фильтр default — "
                f"докачай {expected_label} при повторном запуске."
            )

        # 5. DynaCam + реальный system/cfg/chase_cam.ini
        dynacam_dir = game / "extension" / "lua" / "chaser-camera" / "dynacam"
        chaser_impl = self._read_ini_value(
            docs / "cfg" / "extension" / "chaser_camera.ini", "BASIC", "IMPLEMENTATION"
        )
        chase_ini_path = game / "system" / "cfg" / "chase_cam.ini"
        chase0_dist = self._read_ini_value(chase_ini_path, "CHASE_0", "DISTANCE")
        chase0_pitch = self._read_ini_value(chase_ini_path, "CHASE_0", "PITCH")
        chase1_dist = self._read_ini_value(chase_ini_path, "CHASE_1", "DISTANCE")
        chase1_pitch = self._read_ini_value(chase_ini_path, "CHASE_1", "PITCH")

        chase_ini_ok = (
            _float_matches(chase0_dist, cfg.chase_0.distance)
            and _float_matches(chase0_pitch, cfg.chase_0.pitch)
            and _float_matches(chase1_dist, cfg.chase_1.distance)
            and _float_matches(chase1_pitch, cfg.chase_1.pitch)
        )
        dynacam_ok = (
            dynacam_dir.is_dir()
            and any(dynacam_dir.glob("*.lua"))
            and chaser_impl == "dynacam"
            and chase_ini_ok
        )
        report.checks.append(
            (
                "DynaCam + system/cfg/chase_cam.ini",
                dynacam_ok,
                f"IMPL={chaser_impl}, Chase0={chase0_dist}м ({chase0_pitch}°), "
                f"Chase1={chase1_dist}м ({chase1_pitch}°)"
                if dynacam_ok
                else f"Проблема с DynaCam или chase_cam.ini (IMPL={chaser_impl}, Chase0={chase0_dist})",
            )
        )

        # 6. HUD (Sidekick + Helicorsa в apps/python/ и активация в python.ini)
        py_root = game / "apps" / "python"
        python_ini_path = docs / "cfg" / "python.ini"
        sidekick_dirs = (
            [p for p in py_root.iterdir() if p.is_dir() and "sidekick" in p.name.lower()]
            if py_root.is_dir()
            else []
        )
        helicorsa_dirs = (
            [p for p in py_root.iterdir() if p.is_dir() and "helicorsa" in p.name.lower()]
            if py_root.is_dir()
            else []
        )
        sk_active = any(self._is_python_app_active(python_ini_path, d.name) for d in sidekick_dirs)
        hc_active = any(self._is_python_app_active(python_ini_path, d.name) for d in helicorsa_dirs)
        hud_ok = bool(sidekick_dirs) and bool(helicorsa_dirs) and sk_active and hc_active
        hud_parts = [
            f"Sidekick={'OK' if (sidekick_dirs and sk_active) else 'нет'}",
            f"Helicorsa={'OK' if (helicorsa_dirs and hc_active) else 'нет'}",
        ]
        report.checks.append(("HUD (Sidekick + Helicorsa)", hud_ok, ", ".join(hud_parts)))

        # 7. Общий тумблер Python-приложений
        py_master = self._read_ini_value(
            docs / "cfg" / "gameplay.ini", "PYTHON", "ENABLE_PYTHON"
        )
        report.checks.append(
            (
                "Поддержка Python-приложений (gameplay.ini)",
                py_master == ("1" if cfg.enable_python_apps else "0"),
                f"ENABLE_PYTHON={py_master}",
            )
        )

        # 8. Реализм, повреждения и JSON-пресет CM
        assists_path = docs / "cfg" / "assists.ini"
        auto_clutch = self._read_ini_value(assists_path, "ASSISTS", "AUTO_CLUTCH")
        auto_shift = self._read_ini_value(assists_path, "ASSISTS", "AUTO_SHIFTER")
        vis_dmg = self._read_ini_value(assists_path, "ASSISTS", "VISUAL_DAMAGE")
        dmg_rate = self._read_ini_value(assists_path, "ASSISTS", "DAMAGE_RATE")
        fuel_rate = self._read_ini_value(assists_path, "ASSISTS", "FUEL_RATE")
        tyre_wear = self._read_ini_value(assists_path, "ASSISTS", "TYRE_WEAR")

        cm_preset_file = (
            get_cm_local_appdata_dir()
            / "Presets"
            / "Assists"
            / f"{cfg.assists_preset_name}.cmpreset"
        )
        cm_preset_valid = False
        if cm_preset_file.is_file():
            try:
                parsed_preset = json.loads(cm_preset_file.read_text(encoding="utf-8"))
                cm_preset_valid = (
                    isinstance(parsed_preset, dict)
                    and parsed_preset.get("AutoClutch") is cfg.auto_clutch
                    and parsed_preset.get("VisualDamage") is cfg.visual_damage
                    and parsed_preset.get("Damage") == int(round(cfg.damage_rate * 100))
                    and parsed_preset.get("FuelRate") == int(round(cfg.fuel_rate * 100))
                    and parsed_preset.get("TyreWear") == int(round(cfg.tyre_wear * 100))
                )
            except (OSError, json.JSONDecodeError):
                cm_preset_valid = False

        assists_ok = (
            auto_clutch == ("1" if cfg.auto_clutch else "0")
            and auto_shift == ("1" if cfg.auto_shifter else "0")
            and vis_dmg == ("1" if cfg.visual_damage else "0")
            and _float_matches(dmg_rate, cfg.damage_rate)
            and _float_matches(fuel_rate, cfg.fuel_rate)
            and _float_matches(tyre_wear, cfg.tyre_wear)
            and cm_preset_valid
        )
        report.checks.append(
            (
                "Реализм, урон и JSON-пресет CM",
                assists_ok,
                f"AutoClutch={auto_clutch}, VisDmg={vis_dmg}, Dmg={dmg_rate}, "
                f"Fuel={fuel_rate}x, Tyre={tyre_wear}x, CM={'OK' if cm_preset_valid else 'нет'}",
            )
        )

        # 9. Дисплей, FOV, Motion Blur, полоса 1-8
        vid_w = self._read_ini_value(docs / "cfg" / "video.ini", "VIDEO", "WIDTH")
        vid_h = self._read_ini_value(docs / "cfg" / "video.ini", "VIDEO", "HEIGHT")
        fov_val = self._read_ini_value(docs / "cfg" / "video.ini", "CAMERA", "FOV")
        efx_en = self._read_ini_value(
            docs / "cfg" / "extension" / "extra_fx.ini", "BASIC", "ENABLED"
        )
        lb_active = self._read_ini_value(
            docs / "cfg" / "gameplay.ini", "OVERLAY_LEADERBOARD", "ACTIVE"
        )
        prox_hide = self._read_ini_value(
            docs / "cfg" / "proximity_indicator.ini", "SETTINGS", "HIDE"
        )
        expected_prox_hide = "0" if cfg.show_proximity_arrows else "1"
        disp_ok = (
            vid_w == str(cfg.width)
            and vid_h == str(cfg.height)
            and fov_val == str(cfg.cockpit_fov)
            and prox_hide == expected_prox_hide
        )
        report.checks.append(
            (
                "Видео + FOV + Блюр + Оверлеи",
                disp_ok,
                f"{vid_w}x{vid_h}, FOV={fov_val}°, Near={_fmt_num(cfg.cockpit_near_plane)}, "
                f"Blur={efx_en}, Bar1-8={lb_active}, Arrows={'ВКЛ' if prox_hide == '0' else 'ВЫКЛ'}",
            )
        )

        # 10. Эталонный профиль управления Xbox
        if cfg.apply_controls_preset and cfg.controls_preset_path is not None:
            preset_name = cfg.controls_preset_path.name
            saved_preset = docs / "cfg" / "controllers" / "savedsetups" / preset_name
            ctrl_method = self._read_ini_value(
                docs / "cfg" / "controls.ini", "HEADER", "INPUT_METHOD"
            )
            ctrl_ok = saved_preset.is_file() and ctrl_method is not None
            report.checks.append(
                (
                    f"Пресет управления ({preset_name})",
                    ctrl_ok,
                    f"savedsetups={'OK' if saved_preset.is_file() else 'нет'}, "
                    f"активный режим={ctrl_method}",
                )
            )

        # 11. Звук
        audio_channels = self._read_ini_value(
            game / "system" / "cfg" / "audio.ini", "SETTINGS", "MAX_CHANNELS"
        )
        reverb = self._read_ini_value(
            docs / "cfg" / "extension" / "general.ini", "AUDIO", "ADDITIONAL_REVERB"
        )
        audio_ok = audio_channels == "512" and reverb == "1"
        report.checks.append(
            (
                "Звук (MAX_CHANNELS=512 + CSP Reverb)",
                audio_ok,
                f"MAX_CHANNELS={audio_channels}, ADDITIONAL_REVERB={reverb}",
            )
        )

        # 12. SMP Racing eSports
        cars_dir = game / "content" / "cars"
        tracks_dir = game / "content" / "tracks"
        smp_cars = list(cars_dir.glob("smp_*")) if cars_dir.is_dir() else []
        smp_tracks_cnt = self._count_smp_tracks(tracks_dir)
        check_smp = cfg.install_smp_pack if smp_enabled is None else smp_enabled
        if check_smp:
            smp_ok = len(smp_cars) >= 5
            report.checks.append(
                (
                    "SMP Racing eSports Pack",
                    smp_ok,
                    f"Российских авто (smp_*)={len(smp_cars)}, трасс={smp_tracks_cnt}",
                )
            )

        report.cars_count = self._count_content_dirs(cars_dir)
        report.tracks_count = self._count_content_dirs(tracks_dir)

        return report

