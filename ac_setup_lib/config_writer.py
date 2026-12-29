from __future__ import annotations

import configparser
import json
import logging
import math
import os
from pathlib import Path
from typing import Mapping, Sequence

from . import SetupError
from .env_utils import BackupManager, get_cm_local_appdata_dir
from .manifest import (
    UserConfig,
    VALID_CHASER_CAMERA_SCRIPTS,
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

def _fmt_num(value: float) -> str:
    """Компактно форматирует вещественное число для .ini (1.0 -> '1', 0.05 -> '0.05')."""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def _deg_to_rad_str(degrees: float) -> str:
    """Конвертирует градусы из config.json в радианы для system/cfg/chase_cam.ini (PITCH)."""
    rad = math.radians(degrees)
    if abs(rad) < 1e-9:
        return "0"
    text = f"{rad:.6f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def _rad_str_to_deg_str(raw_rad: str | None) -> str:
    """Форматирует значение PITCH из chase_cam.ini (в радианах) обратно в градусы для отчёта."""
    if raw_rad is None:
        return "?"
    try:
        deg = math.degrees(float(raw_rad.strip()))
        return _fmt_num(round(deg, 1))
    except ValueError:
        return raw_rad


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
    Natural Mod, Gamma-фильтры и встроенный default калиброваны под Gamma; PureLIFE LCS — под LCS.
    """
    low_filter = active_filter.strip().lower()
    if "gamma" in low_filter:
        return False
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
        seed_from_path: Path | None = None,
        removals: Mapping[str, Sequence[str]] | None = None,
    ) -> Path:
        """
        Делает бэкап существующего .ini и точечно обновляет только заданные секции/ключи,
        сохраняя все остальные строки файла нетронутыми.
        Если целевой файл ещё не существует, при наличии seed_from_path берёт его
        за основу (чтобы не терять заводские секции и ключи игры).
        Опциональный параметр removals удаляет устаревшие ключи-переопределения.
        """
        if path.is_file():
            backup_mgr.backup_file(path, base_dir, scope=scope)
            parser = self.read(path)
        elif seed_from_path is not None and seed_from_path.is_file():
            parser = self.read(seed_from_path)
            self._logger.debug(
                "Новый конфиг %s создан на основе шаблона %s", path, seed_from_path
            )
        else:
            parser = self.create_parser()

        if removals:
            for section, keys in removals.items():
                if parser.has_section(section):
                    for key in keys:
                        parser.remove_option(section, key)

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
    Применяет все конфиги v3.0 из config.json с опорой на реальные шаблоны игры и CSP v0.2.11:
    - параметры монитора, PP-фильтра (PureLIFE / Natural Mod / default), WeatherFX (LCS/Gamma), CSP Motion Blur и AMD FSR;
    - кокпит: FOV в video.ini и camera_onboard.ini ([MODE]) + гарантия секции [ROTATION] для взглядов LB/RB;
    - 3-е лицо: CSP Basic/DynaCam + точный патч system/cfg/chase_cam.ini (с переводом PITCH из градусов в радианы);
    - управление: освобождение крестовины через system/cfg/pitstop.ini (USE_MOUSE_PITSTOP=1) + presets/xbox_customs.ini;
    - звук: патч реального system/cfg/audio_engine.ini (MAX_CHANNELS=512) + CSP Audio Reverb;
    - реализм (assists.ini + JSON .cmpreset CM) и поддержка Lua/Python HUD-приложений (CMRT Essential HUD).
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

    def _patch_docs_ini(
        self,
        cfg: UserConfig,
        rel_path: str,
        updates: Mapping[str, Mapping[str, str]],
        seed_game_rel: str | None = None,
        removals: Mapping[str, Sequence[str]] | None = None,
    ) -> Path:
        target = cfg.ac_docs_dir / rel_path
        seed_path = (cfg.ac_game_dir / seed_game_rel) if seed_game_rel else None
        return self._ini.patch(
            path=target,
            updates=updates,
            backup_mgr=self._backup_mgr,
            base_dir=cfg.ac_docs_dir,
            scope="docs",
            seed_from_path=seed_path,
            removals=removals,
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

        def _is_pure_or_sol_variant(low: str) -> bool:
            cleaned = low.replace("purelife", "")
            return "pure" in cleaned or "sol" in cleaned

        def _pick_purelife() -> str | None:
            purelife_all = [n for n in available if "purelife" in n.lower()]
            if not purelife_all:
                return None
            # Сначала ищем варианты под Default WeatherFX (не требующие платного Pure / Sol)
            preferred = [n for n in purelife_all if not _is_pure_or_sol_variant(n.lower())]
            pools = (preferred, purelife_all) if preferred else (purelife_all,)
            for pool in pools:
                for name in pool:
                    low = name.lower()
                    if "lcs" in low and ("default" in low or "weatherfx" in low):
                        return name
                for name in pool:
                    if "lcs" in name.lower():
                        return name
                for name in pool:
                    low = name.lower()
                    if "default" in low or "weatherfx" in low:
                        return name
                if pool:
                    return pool[0]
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
        - Gamma (0) для Natural Mod и встроенного default;
        - LCS (1) для PureLIFE LCS.
        Записывает только ключи, реально существующие в шаблоне CSP (или базовый фоллбэк).
        """
        use_lcs = _filter_expects_lcs(cfg.pp_filter_choice, active_filter)
        lcs_flag = "1" if use_lcs else "0"
        self.resolved_weather_mode = "LCS" if use_lcs else "Gamma"

        tpl = self._read_csp_template(cfg, "weather_fx.ini")
        if tpl is not None and tpl.sections():
            updates: dict[str, dict[str, str]] = {"BASIC": {"ENABLED": "1"}}
            found_lcs_key = False
            found_scripts = False
            for sec in tpl.sections():
                opts = set(tpl.options(sec))
                if "CONTROLLER_SCRIPT" in opts:
                    updates.setdefault(sec, {})["CONTROLLER_SCRIPT"] = "base"
                    found_scripts = True
                if "WEATHER_SCRIPT" in opts:
                    updates.setdefault(sec, {})["WEATHER_SCRIPT"] = "default"
                    found_scripts = True
                for lcs_key in ("LCS", "USE_LINEAR_COLOR_SPACE", "LIGHTING_STYLE"):
                    if lcs_key in opts:
                        updates.setdefault(sec, {})[lcs_key] = lcs_flag
                        found_lcs_key = True
            if not found_scripts:
                updates.setdefault("WEATHER_FX", {}).update(
                    {"CONTROLLER_SCRIPT": "base", "WEATHER_SCRIPT": "default"}
                )
            if not found_lcs_key:
                updates.setdefault("WEATHER_FX", {})["LCS"] = lcs_flag
            return updates

        return {
            "BASIC": {"ENABLED": "1"},
            "WEATHER_FX": {
                "CONTROLLER_SCRIPT": "base",
                "WEATHER_SCRIPT": "default",
                "LCS": lcs_flag,
            },
        }

    def _build_chaser_camera_updates(
        self, cfg: UserConfig
    ) -> tuple[dict[str, dict[str, str]], dict[str, tuple[str, ...]]]:
        """
        Точечно настраивает секцию [BASIC] в cfg/extension/chaser_camera.ini:
        - basic: ENABLED=1 и удаление IMPLEMENTATION/SCRIPT (встроенный скрипт CSP Basic);
        - dynacam: ENABLED=1 + IMPLEMENTATION=dynacam;
        - off: ENABLED=0.
        Все остальные секции/ключи файла сохраняются нетронутыми.
        """
        mode = cfg.chaser_camera_script.strip().lower()
        if mode == "off":
            return {"BASIC": {"ENABLED": "0"}}, {}

        if mode == "dynacam":
            updates: dict[str, dict[str, str]] = {
                "BASIC": {
                    "ENABLED": "1",
                    "IMPLEMENTATION": "dynacam",
                }
            }
            tpl = self._read_csp_template(cfg, "chaser_camera.ini")
            if tpl is not None and tpl.has_section("BASIC"):
                if "SCRIPT" in set(tpl.options("BASIC")):
                    updates["BASIC"]["SCRIPT"] = "dynacam"
            return updates, {}

        # По умолчанию (basic): как сохраняет сам Content Manager — только ENABLED=1
        return {"BASIC": {"ENABLED": "1"}}, {"BASIC": ("IMPLEMENTATION", "SCRIPT")}

    def _build_camera_onboard_updates(
        self, cfg: UserConfig
    ) -> dict[str, dict[str, str]]:
        """
        Гарантирует рабочие углы обзора головы [ROTATION] (взгляд LB/RB в кокпите)
        без перезаписи уже настроенных пользователем положительных значений.
        """
        target = cfg.ac_docs_dir / "cfg" / "camera_onboard.ini"
        template = cfg.ac_game_dir / "system" / "cfg" / "camera_onboard.ini"
        source = target if target.is_file() else (template if template.is_file() else None)
        existing = self._ini.read(source) if source is not None else self._ini.create_parser()

        def _positive_or_default(sec: str, key: str, default_val: str) -> str:
            if existing.has_option(sec, key):
                raw = existing.get(sec, key, fallback="").strip()
                try:
                    if float(raw) > 0:
                        return raw
                except ValueError:
                    pass
            return default_val

        return {
            "MODE": {
                "FOV": str(cfg.cockpit_fov),
            },
            "ROTATION": {
                "HEAD_MAX_DEGREES": _positive_or_default("ROTATION", "HEAD_MAX_DEGREES", "60"),
                "SPEED": _positive_or_default("ROTATION", "SPEED", "20"),
            },
        }

    def _build_gamepad_fx_updates(self, cfg: UserConfig) -> dict[str, dict[str, str]]:
        """
        Точечно включает Gamepad FX ([BASIC] ENABLED=1) и скрипт Advanced Gamepad Assist
        ([JOYPAD_ASSIST] ENABLED=1 + IMPLEMENTATION=...), не трогая остальные секции файла.
        """
        script_name = self._detect_gamepad_assist_script(cfg)
        tpl = self._read_csp_template(cfg, "gamepad_fx.ini")
        if tpl is not None and tpl.sections():
            updates: dict[str, dict[str, str]] = {"BASIC": {"ENABLED": "1"}}
            found_script_key = False
            for sec in tpl.sections():
                opts = set(tpl.options(sec))
                if sec.upper() == "BASIC" and "ENABLED" in opts:
                    updates.setdefault(sec, {})["ENABLED"] = "1"
                has_script_opt = "IMPLEMENTATION" in opts or "SCRIPT" in opts
                if "IMPLEMENTATION" in opts:
                    updates.setdefault(sec, {})["IMPLEMENTATION"] = script_name
                    found_script_key = True
                if "SCRIPT" in opts:
                    updates.setdefault(sec, {})["SCRIPT"] = script_name
                    found_script_key = True
                if has_script_opt or sec.upper() in ("JOYPAD_ASSIST", "SCRIPT"):
                    if "ENABLED" in opts:
                        updates.setdefault(sec, {})["ENABLED"] = "1"
                    if "ACTIVE" in opts:
                        updates.setdefault(sec, {})["ACTIVE"] = "1"
            if not found_script_key:
                updates["JOYPAD_ASSIST"] = {
                    "ENABLED": "1",
                    "IMPLEMENTATION": script_name,
                }
            return updates

        return {
            "BASIC": {
                "ENABLED": "1",
            },
            "JOYPAD_ASSIST": {
                "ENABLED": "1",
                "IMPLEMENTATION": script_name,
            },
        }

    def _build_graphics_adjustments_updates(
        self, cfg: UserConfig
    ) -> dict[str, dict[str, str]]:
        """
        Настраивает graphics_adjustments.ini по реальному шаблону CSP:
        - уменьшает ближнюю плоскость отсечения (cockpit_near_plane), сохраняя второе
          число пары NEAR_PLANE (например, '0.05, 10') для внешних камер;
        - задаёт опциональный AMD FSR Ultra Quality без создания лишних секций.
        """
        fsr_flag = "1" if cfg.enable_amd_fsr else "0"
        near_str = _fmt_num(cfg.cockpit_near_plane)

        tpl = self._read_csp_template(cfg, "graphics_adjustments.ini")
        if tpl is not None and tpl.sections():
            updates: dict[str, dict[str, str]] = {"BASIC": {"ENABLED": "1"}}
            found_clip_plane = False
            for sec in tpl.sections():
                sec_up = sec.upper()
                opts = set(tpl.options(sec))

                if "FSR" in sec_up or "FIDELITYFX" in sec_up:
                    sec_upd = updates.setdefault(sec, {})
                    if "ACTIVE" in opts:
                        sec_upd["ACTIVE"] = fsr_flag
                    if "ENABLED" in opts:
                        sec_upd["ENABLED"] = fsr_flag
                    if cfg.enable_amd_fsr:
                        if "QUALITY" in opts:
                            sec_upd["QUALITY"] = "0"
                        if "SHARPNESS" in opts:
                            sec_upd["SHARPNESS"] = "0.45"
                        if "SHARPENING" in opts:
                            sec_upd["SHARPENING"] = "0.45"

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

        return {
            "BASIC": {"ENABLED": "1"},
            "ADAPTIVE_CLIP_PLANES": {
                "ENABLED": "1",
                "NEAR_PLANE": f"{near_str}, 10",
            },
            "AMD_FIDELITYFX_SUPER_RESOLUTION": {
                "ENABLED": fsr_flag,
                "QUALITY": "0",
                "SHARPENING": "0.45",
            },
        }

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
                "VISUALDAMAGE": "1" if cfg.visual_damage else "0",
                "DAMAGE": _fmt_num(cfg.damage_rate * 100.0),
                "FUEL_RATE": _fmt_num(cfg.fuel_rate),
                "TYRE_WEAR": _fmt_num(cfg.tyre_wear),
                "TYRE_BLANKETS": "1" if cfg.tyre_blankets else "0",
                "SLIPSTREAM": "1",
            },
        }

    def _write_cm_assists_preset(self, cfg: UserConfig) -> Path | None:
        r"""
        Создаёт канонический JSON-пресет сложности Content Manager в
        %LOCALAPPDATA%\AcTools Content Manager\Presets\Assists\<name>.cmpreset
        с точными именами полей CM (FuelConsumption, TyreWear, SlipSteam, Damage).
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
                "AutoBlip": bool(cfg.auto_blip),
                "StabilityControl": 0.0,
                "AutoBrake": False,
                "AutoShifter": bool(cfg.auto_shifter),
                "SlipSteam": 1.0,
                "AutoClutch": bool(cfg.auto_clutch),
                "Abs": 1,
                "TractionControl": 1,
                "VisualDamage": bool(cfg.visual_damage),
                "Damage": round(float(cfg.damage_rate * 100.0), 2),
                "TyreWear": round(float(cfg.tyre_wear), 2),
                "FuelConsumption": round(float(cfg.fuel_rate), 2),
                "TyreBlankets": bool(cfg.tyre_blankets),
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
        elif controls_path.is_file():
            existing = self._ini.read(controls_path)
            preset_rumble = updates.get("X360", {}).get("RUMBLE_INTENSITY", "").strip()
            if (
                preset_rumble
                and existing.get("HEADER", "INPUT_METHOD", fallback="").strip().upper() == "X360"
            ):
                cur_rumble = existing.get("X360", "RUMBLE_INTENSITY", fallback="").strip()
                try:
                    rumble_is_zero = float(cur_rumble) <= 0.0
                except ValueError:
                    rumble_is_zero = True
                if rumble_is_zero:
                    written.append(
                        self._patch_docs_ini(
                            cfg,
                            "cfg/controls.ini",
                            {"X360": {"RUMBLE_INTENSITY": preset_rumble}},
                        )
                    )

        return written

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
        if cfg.chaser_camera_script.strip().lower() not in VALID_CHASER_CAMERA_SCRIPTS:
            raise SetupError(
                f"Неизвестный скрипт camera.chaser_camera_script='{cfg.chaser_camera_script}'. "
                f"Допустимо: {', '.join(VALID_CHASER_CAMERA_SCRIPTS)}."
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

        # 2. Камера кокпита: сохраняем стоковый шаблон и гарантируем [ROTATION] для LB/RB
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/camera_onboard.ini",
                self._build_camera_onboard_updates(cfg),
                seed_game_rel="system/cfg/camera_onboard.ini",
            )
        )

        # 3. Камеры 3-го лица: в system/cfg/chase_cam.ini угол PITCH хранится в РАДИАНАХ!
        if cfg.patch_chase_cam and (cfg.ac_game_dir / "system" / "cfg" / "chase_cam.ini").is_file():
            modified.append(
                self._patch_game_ini(
                    cfg,
                    "system/cfg/chase_cam.ini",
                    {
                        "CHASE_0": {
                            "DISTANCE": _fmt_num(cfg.chase_0.distance),
                            "HEIGHT": _fmt_num(cfg.chase_0.height),
                            "PITCH": _deg_to_rad_str(cfg.chase_0.pitch),
                        },
                        "CHASE_1": {
                            "DISTANCE": _fmt_num(cfg.chase_1.distance),
                            "HEIGHT": _fmt_num(cfg.chase_1.height),
                            "PITCH": _deg_to_rad_str(cfg.chase_1.pitch),
                        },
                    },
                )
            )

        # 4. Реализм и автосцепление: cfg/assists.ini + JSON .cmpreset для Content Manager
        assists_updates = self._build_assists_dict(cfg)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/assists.ini",
                assists_updates,
                seed_game_rel="system/cfg/assists.ini",
                removals={"ASSISTS": ("VISUAL_DAMAGE", "DAMAGE_RATE")},
            )
        )
        cm_preset = self._write_cm_assists_preset(cfg)
        if cm_preset is not None:
            modified.append(cm_preset)

        # 5. Геймплей: Python Apps, полоса 1-8, стрелки соперников и пит-стоп мышью (освобождает крестовину)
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
                seed_game_rel="system/cfg/gameplay.ini",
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
                seed_game_rel="system/cfg/proximity_indicator.ini",
            )
        )
        if (cfg.ac_game_dir / "system" / "cfg" / "pitstop.ini").is_file():
            modified.append(
                self._patch_game_ini(
                    cfg,
                    "system/cfg/pitstop.ini",
                    {
                        "SETTINGS": {
                            "USE_MOUSE_PITSTOP": "1",
                        },
                    },
                )
            )

        # 6. Эталонный профиль Xbox Controller из presets/xbox_customs.ini
        modified.extend(self._apply_controls_preset(cfg))

        # 7. Расширенный лимит аудиоканалов в реальном system/cfg/audio_engine.ini (без создания лишних файлов)
        if (cfg.ac_game_dir / "system" / "cfg" / "audio_engine.ini").is_file():
            modified.append(
                self._patch_game_ini(
                    cfg,
                    "system/cfg/audio_engine.ini",
                    {
                        "SETTINGS": {
                            "MAX_CHANNELS": "512",
                        },
                    },
                )
            )

        # --- Конфиги CSP v0.2.11 (Documents/Assetto Corsa/cfg/extension/) ---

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

        # 10. Chaser Camera — встроенный Basic (по умолчанию) или DynaCam / выкл
        chaser_updates, chaser_removals = self._build_chaser_camera_updates(cfg)
        modified.append(
            self._patch_docs_ini(
                cfg,
                "cfg/extension/chaser_camera.ini",
                chaser_updates,
                removals=chaser_removals,
            )
        )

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

    def _read_any_ini_key(self, path: Path, keys: tuple[str, ...]) -> str | None:
        if not path.is_file():
            return None
        parser = self._ini.read(path)
        for sec in parser.sections():
            for k in keys:
                if parser.has_option(sec, k):
                    return parser.get(sec, k).strip()
        return None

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

        # 3. Advanced Gamepad Assist (наличие скрипта + активация в gamepad_fx.ini)
        assist_root = game / "extension" / "lua" / "joypad-assist"
        aga_matches = [
            p
            for p in (assist_root.iterdir() if assist_root.is_dir() else [])
            if p.is_dir()
            and "force" not in p.name.lower()
            and ("advanced" in p.name.lower() or "assist" in p.name.lower())
        ]
        gp_ini = docs / "cfg" / "extension" / "gamepad_fx.ini"
        gp_basic_en = self._read_ini_value(gp_ini, "BASIC", "ENABLED")
        gp_assist_en = self._read_ini_value(gp_ini, "JOYPAD_ASSIST", "ENABLED")
        gp_assist_impl = self._read_ini_value(gp_ini, "JOYPAD_ASSIST", "IMPLEMENTATION")
        aga_cfg_ok = (
            gp_basic_en == "1"
            and gp_assist_en == "1"
            and bool(gp_assist_impl)
            and any(p.name == gp_assist_impl for p in aga_matches)
        )
        aga_ok = bool(aga_matches) and aga_cfg_ok
        if not aga_matches:
            aga_detail = "Не найден в extension/lua/joypad-assist/"
        elif not aga_cfg_ok:
            aga_detail = (
                f"Найден ({aga_matches[0].name}), но не активен в gamepad_fx.ini "
                f"(ENABLED={gp_assist_en}, IMPL={gp_assist_impl})"
            )
        else:
            aga_detail = f"Активен ({gp_assist_impl}, ENABLED=1)"
        report.checks.append(("Advanced Gamepad Assist", aga_ok, aga_detail))

        # 4. PP-фильтр + соответствие WeatherFX (Gamma / LCS)
        active_filter = (
            self._read_ini_value(docs / "cfg" / "video.ini", "POST_PROCESS", "FILTER")
            or "default"
        )
        filter_file = game / "system" / "cfg" / "ppfilters" / f"{active_filter}.ini"
        filter_exists = filter_file.is_file() or active_filter == "default"

        expected_lcs = "1" if _filter_expects_lcs(cfg.pp_filter_choice, active_filter) else "0"
        expected_mode = "LCS" if expected_lcs == "1" else "Gamma"
        wfx_lcs = self._read_any_ini_key(
            docs / "cfg" / "extension" / "weather_fx.ini",
            ("LCS", "USE_LINEAR_COLOR_SPACE", "LIGHTING_STYLE"),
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

        # 5. Камера 3-го лица (CSP Chaser Camera + chase_cam.ini)
        chaser_ini = docs / "cfg" / "extension" / "chaser_camera.ini"
        chaser_en = self._read_ini_value(chaser_ini, "BASIC", "ENABLED")
        chaser_impl = self._read_ini_value(chaser_ini, "BASIC", "IMPLEMENTATION")
        mode = cfg.chaser_camera_script.strip().lower()
        if mode == "dynacam":
            dynacam_dir = game / "extension" / "lua" / "chaser-camera" / "dynacam"
            script_ok = (
                dynacam_dir.is_dir()
                and any(dynacam_dir.glob("*.lua"))
                and chaser_en == "1"
                and chaser_impl == "dynacam"
            )
            script_label = "DynaCam"
        elif mode == "off":
            script_ok = chaser_en == "0"
            script_label = "ВЫКЛ (сток AC)"
        else:
            script_ok = chaser_en == "1" and chaser_impl is None
            script_label = "Basic (GT-стиль)"

        if cfg.patch_chase_cam:
            chase_ini_path = game / "system" / "cfg" / "chase_cam.ini"
            chase0_dist = self._read_ini_value(chase_ini_path, "CHASE_0", "DISTANCE")
            chase0_h = self._read_ini_value(chase_ini_path, "CHASE_0", "HEIGHT")
            chase0_pitch = self._read_ini_value(chase_ini_path, "CHASE_0", "PITCH")
            chase1_dist = self._read_ini_value(chase_ini_path, "CHASE_1", "DISTANCE")
            chase1_h = self._read_ini_value(chase_ini_path, "CHASE_1", "HEIGHT")
            chase1_pitch = self._read_ini_value(chase_ini_path, "CHASE_1", "PITCH")
            chase_ini_ok = (
                _float_matches(chase0_dist, cfg.chase_0.distance)
                and _float_matches(chase0_h, cfg.chase_0.height)
                and _float_matches(chase0_pitch, math.radians(cfg.chase_0.pitch))
                and _float_matches(chase1_dist, cfg.chase_1.distance)
                and _float_matches(chase1_h, cfg.chase_1.height)
                and _float_matches(chase1_pitch, math.radians(cfg.chase_1.pitch))
            )
            chaser_ok = script_ok and chase_ini_ok
            chaser_detail = (
                f"{script_label}, Chase0={chase0_dist}м/{chase0_h}м ({_rad_str_to_deg_str(chase0_pitch)}°), "
                f"Chase1={chase1_dist}м/{chase1_h}м ({_rad_str_to_deg_str(chase1_pitch)}°)"
                if chaser_ok
                else f"Проблема Chaser Camera / chase_cam.ini (ENABLED={chaser_en}, IMPL={chaser_impl}, Chase0={chase0_dist}, Pitch1={_rad_str_to_deg_str(chase1_pitch)}°)"
            )
        else:
            chaser_ok = script_ok
            chaser_detail = (
                f"{script_label} (chase_cam.ini: сток AC)"
                if chaser_ok
                else f"Проблема Chaser Camera (ENABLED={chaser_en}, IMPL={chaser_impl})"
            )
        report.checks.append(("Камера 3-го лица (Chaser Camera)", chaser_ok, chaser_detail))

        # 6. HUD (CMRT Essential HUD в apps/lua/)
        lua_root = game / "apps" / "lua"
        cmrt_dirs = (
            [
                p
                for p in sorted(lua_root.iterdir(), key=lambda x: x.name.lower())
                if p.is_dir()
                and "cmrt" in p.name.lower()
                and (any(p.glob("*.lua")) or (p / "manifest.ini").is_file())
            ]
            if lua_root.is_dir()
            else []
        )
        hud_ok = bool(cmrt_dirs)
        report.checks.append(
            (
                "HUD (CMRT Essential HUD)",
                hud_ok,
                f"Установлен ({cmrt_dirs[0].name})"
                if hud_ok
                else "Не найден в apps/lua/",
            )
        )

        # 7. Тумблер Python-приложений + пит-стоп мышью (свободная крестовина D-Pad)
        py_master = self._read_ini_value(
            docs / "cfg" / "gameplay.ini", "PYTHON", "ENABLE_PYTHON"
        )
        pitstop_path = game / "system" / "cfg" / "pitstop.ini"
        if pitstop_path.is_file():
            mouse_pit = self._read_ini_value(pitstop_path, "SETTINGS", "USE_MOUSE_PITSTOP")
            pit_ok = mouse_pit == "1"
            pit_detail = f"USE_MOUSE_PITSTOP={mouse_pit}"
        else:
            pit_ok = True
            pit_detail = "pitstop.ini отсутствует"
        report.checks.append(
            (
                "Python Apps + пит-стоп мышью",
                py_master == ("1" if cfg.enable_python_apps else "0") and pit_ok,
                f"ENABLE_PYTHON={py_master}, {pit_detail}",
            )
        )

        # 8. Реализм, повреждения и JSON-пресет CM
        assists_path = docs / "cfg" / "assists.ini"
        auto_clutch = self._read_ini_value(assists_path, "ASSISTS", "AUTO_CLUTCH")
        auto_shift = self._read_ini_value(assists_path, "ASSISTS", "AUTO_SHIFTER")
        vis_dmg = self._read_ini_value(assists_path, "ASSISTS", "VISUALDAMAGE")
        dmg_rate = self._read_ini_value(assists_path, "ASSISTS", "DAMAGE")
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
                    and _float_matches(str(parsed_preset.get("Damage")), cfg.damage_rate * 100.0, tol=1e-2)
                    and _float_matches(str(parsed_preset.get("FuelConsumption")), cfg.fuel_rate, tol=1e-2)
                    and _float_matches(str(parsed_preset.get("TyreWear")), cfg.tyre_wear, tol=1e-2)
                    and _float_matches(str(parsed_preset.get("SlipSteam")), 1.0, tol=1e-2)
                )
            except (OSError, json.JSONDecodeError):
                cm_preset_valid = False

        assists_ok = (
            auto_clutch == ("1" if cfg.auto_clutch else "0")
            and auto_shift == ("1" if cfg.auto_shifter else "0")
            and vis_dmg == ("1" if cfg.visual_damage else "0")
            and _float_matches(dmg_rate, cfg.damage_rate * 100.0)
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

        # 9. Дисплей, FOV (video.ini + camera_onboard.ini [MODE]), поворот головы LB/RB ([ROTATION]), оверлеи
        vid_w = self._read_ini_value(docs / "cfg" / "video.ini", "VIDEO", "WIDTH")
        vid_h = self._read_ini_value(docs / "cfg" / "video.ini", "VIDEO", "HEIGHT")
        fov_vid = self._read_ini_value(docs / "cfg" / "video.ini", "CAMERA", "FOV")
        fov_val = self._read_ini_value(docs / "cfg" / "camera_onboard.ini", "MODE", "FOV")
        rot_deg = self._read_ini_value(
            docs / "cfg" / "camera_onboard.ini", "ROTATION", "HEAD_MAX_DEGREES"
        )
        rot_spd = self._read_ini_value(
            docs / "cfg" / "camera_onboard.ini", "ROTATION", "SPEED"
        )
        try:
            rot_ok = float(rot_deg or "0") > 0 and float(rot_spd or "0") > 0
        except ValueError:
            rot_ok = False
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
            and fov_vid == str(cfg.cockpit_fov)
            and fov_val == str(cfg.cockpit_fov)
            and rot_ok
            and prox_hide == expected_prox_hide
        )
        report.checks.append(
            (
                "Видео + FOV + Взгляд (LB/RB) + Оверлеи",
                disp_ok,
                f"{vid_w}x{vid_h}, FOV={fov_val}°, Glance={rot_deg}°/{rot_spd}, "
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

        # 11. Звук (реальный system/cfg/audio_engine.ini + CSP Reverb)
        audio_engine_path = game / "system" / "cfg" / "audio_engine.ini"
        reverb = self._read_ini_value(
            docs / "cfg" / "extension" / "general.ini", "AUDIO", "ADDITIONAL_REVERB"
        )
        if audio_engine_path.is_file():
            audio_channels = self._read_ini_value(
                audio_engine_path, "SETTINGS", "MAX_CHANNELS"
            )
            audio_ok = audio_channels == "512" and reverb == "1"
            audio_detail = f"audio_engine MAX_CHANNELS={audio_channels}, CSP Reverb={reverb}"
        else:
            audio_ok = reverb == "1"
            audio_detail = f"audio_engine.ini отсутствует, CSP Reverb={reverb}"
        report.checks.append(
            (
                "Звук (audio_engine.ini + CSP Reverb)",
                audio_ok,
                audio_detail,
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

