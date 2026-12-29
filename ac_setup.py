from __future__ import annotations

# ==============================================================================
# Assetto Corsa — Модульный Установщик и Конфигуратор v3.0
# Все настройки (пути, монитор, FOV, камеры, графика, реализм, модули) -> config.json
# Каталог модов (можно свободно добавлять/отключать моды)               -> mods.json
# Эталонная раскладка геймпада Xbox                                     -> presets/xbox_customs.ini
# ==============================================================================

import logging
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

if sys.version_info < (3, 10):
    print(
        f"[ОШИБКА] Требуется Python 3.10 или выше. "
        f"Текущая версия: {sys.version.split()[0]}"
    )
    sys.exit(1)

from ac_setup_lib import SetupError, UserAbortError, __version__
from ac_setup_lib.archive_installer import ArchiveExtractor, ModInstaller
from ac_setup_lib.browser_watcher import BrowserAssistWatcher
from ac_setup_lib.config_writer import ConfigPatcher, InstallValidator
from ac_setup_lib.downloader import (
    GitHubReleaseClient,
    HttpDownloader,
    YandexDiskClient,
    YandexUnit,
)
from ac_setup_lib.env_utils import (
    BackupManager,
    StateStore,
    check_dir_writable,
    find_archive_tools,
    setup_logging,
)
from ac_setup_lib.manifest import (
    ARCHIVE_EXTENSIONS,
    InstallResult,
    ModKind,
    ModSpec,
    ModsCatalog,
    UserConfig,
    load_mods_catalog,
    load_user_config,
)


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9а-яА-ЯёЁ._-]+", "_", value.strip())
    slug = slug.strip("._-")
    return slug or "mod_item"


def _is_direct_download_url(url: str) -> bool:
    """Отличает прямую ссылку на архив/зеркало от веб-страницы GitHub Releases."""
    low = url.strip().lower()
    if "github.com/" in low and "/releases/latest" in low:
        return False
    base = low.split("?", 1)[0]
    return base.endswith(ARCHIVE_EXTENSIONS) or "acstuff." in low


def _print_banner(
    logger: logging.Logger,
    cfg: UserConfig,
    catalog: ModsCatalog,
    work_dir: Path,
    tools: dict[str, Path | None],
) -> None:
    logger.info("=" * 78)
    logger.info(
        "  Assetto Corsa — Модульный Установщик и Конфигуратор v%s",
        __version__,
    )
    logger.info("=" * 78)
    logger.info("  Папка игры (AC):      %s", cfg.ac_game_dir)
    logger.info("  Документы AC (cfg):   %s", cfg.ac_docs_dir)
    logger.info("  Папка Загрузок:       %s", cfg.downloads_dir)
    logger.info("  Рабочая папка логов:  %s", work_dir)
    chaser_name = getattr(cfg, "chaser_camera_script", "basic")
    chase_desc = (
        f"{chaser_name} | {cfg.chase_0.distance:.1f}м/{cfg.chase_0.height:.2f}м ({cfg.chase_0.pitch:.0f}°) / "
        f"{cfg.chase_1.distance:.1f}м ({cfg.chase_1.pitch:.0f}°)"
        if getattr(cfg, "patch_chase_cam", False)
        else f"{chaser_name} (chase_cam сток)"
    )
    logger.info(
        "  Экран и камеры:       %dx%d | Кокпит FOV=%d° (Near=%.2f) | 3-е лицо: %s",
        cfg.width,
        cfg.height,
        cfg.cockpit_fov,
        cfg.cockpit_near_plane,
        chase_desc,
    )
    logger.info(
        "  Реализм:              Виз.урон=%s | Мех.урон=%d%% | Топливо=%.1fx | Шины=%.1fx | AutoClutch=%s",
        "ВКЛ" if cfg.visual_damage else "ВЫКЛ",
        int(round(cfg.damage_rate * 100)),
        cfg.fuel_rate,
        cfg.tyre_wear,
        "ВКЛ" if cfg.auto_clutch else "ВЫКЛ",
    )
    logger.info(
        "  Графика и HUD:        Фильтр=%s | Блюр=%s | FSR=%s | PythonApps=%s | NewTaskbar=%s",
        cfg.pp_filter_choice,
        "CSP Motion Blur" if cfg.enable_motion_blur else "ВЫКЛ",
        "ВКЛ" if cfg.enable_amd_fsr else "ВЫКЛ",
        "ВКЛ" if cfg.enable_python_apps else "ВЫКЛ",
        "ДА" if cfg.use_new_taskbar else "НЕТ (кнопки 1-4)",
    )
    logger.info(
        "  Модули (mods.json):   Ядро=%d | SMP=%s | Browser-Assist=%d мод(ов) | Ярлык CM=%s",
        len(catalog.auto_core),
        "ДА" if catalog.smp_racing.enabled else "НЕТ",
        len(catalog.watcher_mods),
        cfg.cm_shortcut,
    )
    found_names = [k for k, v in tools.items() if v is not None]
    if found_names:
        logger.info("  Архиваторы:           zipfile + %s", ", ".join(found_names))
        logger.debug(
            "Пути архиваторов: %s",
            "; ".join(f"{k}={v}" for k, v in tools.items() if v is not None),
        )
    else:
        logger.warning(
            "  [ВНИМАНИЕ] Внешний распаковщик (.7z/.rar) не найден! "
            "Установи бесплатный 7-Zip: https://www.7-zip.org/"
        )
    logger.info("=" * 78)


def _download_auto_core_spec(
    spec: ModSpec,
    downloader: HttpDownloader,
    gh_client: GitHubReleaseClient,
    cache_dir: Path,
    logger: logging.Logger,
) -> tuple[Path, str]:
    """
    Скачивает компонент ядра [AUTO]:
    - если указан github_repo, берёт свежий стабильный релиз с GitHub (с учётом github_asset_name);
    - при сбое GitHub автоматически откатывается на прямые резервные зеркала из spec.urls (например, acstuff).
    """
    if spec.kind == ModKind.GAMEPAD_ASSIST or spec.github_repo:
        repo = spec.github_repo or "adam10603/AC-Advanced-Gamepad-Assist"
        try:
            tag_name, asset_name, dl_url = gh_client.get_latest_release_asset(
                repo,
                asset_name_filter=spec.github_asset_name,
            )
            logger.info("  Найден релиз GitHub: %s (%s)", tag_name, asset_name)
            archive_path = cache_dir / _slugify(asset_name)
            downloader.download_file(
                urls=(dl_url,),
                dest_path=archive_path,
                expected_archive=True,
                progress_label=f"{spec.name[:28]} {tag_name}",
            )
            return archive_path, f"{tag_name}:{asset_name}"
        except SetupError as gh_exc:
            direct_mirrors = [u for u in spec.urls if _is_direct_download_url(u)]
            if not direct_mirrors:
                raise
            logger.warning(
                "  GitHub (%s) временно недоступен (%s) — переключаюсь на резервные зеркала...",
                repo,
                gh_exc,
            )
            archive_name = _slugify(spec.expected_filename_hint or f"{spec.mod_id}.zip")
            archive_path = cache_dir / archive_name
            downloader.download_file(
                urls=direct_mirrors,
                dest_path=archive_path,
                expected_archive=True,
                progress_label=spec.name,
            )
            return archive_path, f"mirror:{spec.version}"

    archive_name = _slugify(spec.expected_filename_hint or f"{spec.mod_id}.zip")
    archive_path = cache_dir / archive_name
    downloader.download_file(
        urls=spec.urls,
        dest_path=archive_path,
        expected_archive=True,
        progress_label=spec.name,
    )
    return archive_path, spec.version


def _run_phase1_auto_core(
    cfg: UserConfig,
    catalog: ModsCatalog,
    installer: ModInstaller,
    downloader: HttpDownloader,
    gh_client: GitHubReleaseClient,
    state: StateStore,
    cache_dir: Path,
    logger: logging.Logger,
) -> tuple[list[InstallResult], list[ModSpec]]:
    """
    Устанавливает базовые [AUTO]-компоненты и выполняет профилактическую очистку/автопочинку.
    Если автоматическая загрузка компонента сорвалась, возвращает его
    в списке fallback_watcher_mods для подхвата в Фазе 2.
    """
    logger.info("")
    logger.info("[ФАЗА 1/4] Автоматическая загрузка ядра и профилактика (0 кликов)")
    logger.info("-" * 78)

    installer.cleanup_stray_extension_files()
    installer.repair_double_nested_tracks(state=state)
    if cfg.cleanup_removed_cars and cfg.removed_cars_cleanup_patterns:
        installer.cleanup_removed_cars(cfg.removed_cars_cleanup_patterns)

    results: list[InstallResult] = []
    fallback_watcher_mods: list[ModSpec] = []

    for spec in catalog.auto_core:
        state_key = f"auto:{spec.mod_id}"
        if installer.is_mod_already_installed(spec):
            logger.info("  [OK] Уже установлен: %s (%s)", spec.name, spec.version)
            if not state.is_completed(state_key):
                state.mark_completed(state_key, fingerprint=spec.version)

            if (
                spec.kind == ModKind.CONTENT_MANAGER
                and cfg.cm_shortcut != "none"
                and not state.is_completed("meta:cm_shortcut")
            ):
                created_links = installer.setup_cm_shortcuts(cfg.cm_shortcut)
                state.mark_completed(
                    "meta:cm_shortcut",
                    fingerprint=cfg.cm_shortcut,
                    meta={"shortcuts": created_links},
                )

            results.append(
                InstallResult(
                    mod_id=spec.mod_id,
                    name=spec.name,
                    status="already_installed",
                    details="Файлы компонента уже присутствуют в папке игры.",
                )
            )
            continue

        logger.info("  -> Установка: %s (%s)", spec.name, spec.version)
        archive_path: Path | None = None
        try:
            archive_path, fingerprint = _download_auto_core_spec(
                spec=spec,
                downloader=downloader,
                gh_client=gh_client,
                cache_dir=cache_dir,
                logger=logger,
            )
            res = installer.install_archive(archive_path, spec)
            logger.info("  [OK] %s — %s", spec.name, res.details)
            state.mark_completed(
                key=state_key,
                fingerprint=fingerprint,
                meta={"mod_name": spec.name, "installed_paths": res.installed_paths},
            )
            if spec.kind == ModKind.CONTENT_MANAGER:
                state.mark_completed("meta:cm_shortcut", fingerprint=cfg.cm_shortcut)
            results.append(res)
        except SetupError as exc:
            logger.error("  [ОШИБКА] %s: %s", spec.name, exc)
            if spec.urls and cfg.run_browser_assist:
                logger.info(
                    "  -> Перевожу '%s' в резервную очередь Browser-Assist (Фаза 2).",
                    spec.name,
                )
                fallback_watcher_mods.append(spec)
            results.append(
                InstallResult(
                    mod_id=spec.mod_id,
                    name=spec.name,
                    status="failed",
                    details=str(exc),
                )
            )
        finally:
            if archive_path is not None and archive_path.is_file():
                archive_path.unlink(missing_ok=True)

    return results, fallback_watcher_mods


def _is_smp_unit_installed(
    unit: YandexUnit,
    cfg: UserConfig,
    state: StateStore,
) -> bool:
    key = f"smp:{unit.remote_path}"
    if state.is_completed(key, fingerprint=unit.fingerprint):
        if unit.target_rel:
            target = cfg.ac_game_dir / Path(unit.target_rel)
            return target.is_dir() and any(target.iterdir())
        return True
    if unit.item_type == "dir" and unit.target_rel.startswith(
        ("content/cars/", "content/tracks/")
    ):
        target = cfg.ac_game_dir / Path(unit.target_rel)
        if target.is_dir() and any(target.iterdir()):
            return True
    return False


def _run_phase1_smp_pack(
    cfg: UserConfig,
    catalog: ModsCatalog,
    installer: ModInstaller,
    downloader: HttpDownloader,
    yd_client: YandexDiskClient,
    state: StateStore,
    cache_dir: Path,
    logger: logging.Logger,
) -> list[InstallResult]:
    results: list[InstallResult] = []
    smp_cfg = catalog.smp_racing
    if not smp_cfg.enabled:
        logger.info("")
        logger.info("  Загрузка пака SMP Racing отключена в config.json / mods.json.")
        return results

    logger.info("")
    logger.info(
        "  [%s] Получение структуры ветки '/%s' с Яндекс Диска...",
        smp_cfg.name,
        smp_cfg.preferred_branch,
    )
    try:
        units: list[YandexUnit] = yd_client.list_smp_units(
            public_url=smp_cfg.public_url,
            preferred_branch=smp_cfg.preferred_branch,
        )
    except SetupError as exc:
        logger.error(
            "  [ОШИБКА] Не удалось получить список SMP Racing с Яндекс Диска:\n  %s",
            exc,
        )
        return [
            InstallResult(
                mod_id="smp_racing_pack",
                name=smp_cfg.name,
                status="failed",
                details=str(exc),
            )
        ]

    if not units:
        logger.warning(
            "  [ВНИМАНИЕ] На Яндекс Диске SMP Racing не найдено объектов для загрузки."
        )
        return results

    pending: list[YandexUnit] = []
    already_count = 0
    for unit in units:
        if _is_smp_unit_installed(unit, cfg, state):
            already_count += 1
        else:
            pending.append(unit)

    logger.info(
        "  Найдено объектов SMP Racing: %d (уже установлено: %d, осталось скачать: %d).",
        len(units),
        already_count,
        len(pending),
    )

    if not pending:
        logger.info("  [OK] Весь пакет SMP Racing eSports уже установлен и актуален!")
        return [
            InstallResult(
                mod_id="smp_racing_pack",
                name=smp_cfg.name,
                status="already_installed",
                details=f"Все {len(units)} объектов SMP уже установлены.",
            )
        ]

    smp_cache = cache_dir / "smp"
    smp_cache.mkdir(parents=True, exist_ok=True)

    max_unit_attempts = 3
    for idx, unit in enumerate(pending, start=1):
        display_target = unit.target_rel or unit.remote_path.lstrip("/")
        logger.info("  [SMP %d/%d] %s", idx, len(pending), display_target)
        ext = ".zip" if unit.item_type == "dir" else Path(unit.name).suffix or ".zip"
        local_archive = smp_cache / f"{_slugify(unit.name)}{ext}"

        last_exc: SetupError | None = None
        for attempt in range(1, max_unit_attempts + 1):
            try:
                dl_url = yd_client.get_download_url(smp_cfg.public_url, unit.remote_path)
                downloader.download_file(
                    urls=(dl_url,),
                    dest_path=local_archive,
                    expected_archive=True,
                    progress_label=unit.name[:42],
                )
                install_res = installer.install_smp_unit_zip(local_archive, unit)
                logger.info("  [OK] %s — %s", unit.name, install_res.details)
                state.mark_completed(
                    key=f"smp:{unit.remote_path}",
                    fingerprint=unit.fingerprint,
                    meta={
                        "mod_name": f"SMP: {unit.name}",
                        "target_rel": unit.target_rel,
                        "installed_paths": install_res.installed_paths,
                    },
                )
                results.append(install_res)
                last_exc = None
                break
            except SetupError as exc:
                last_exc = exc
                if attempt < max_unit_attempts:
                    delay = 3 * attempt
                    logger.warning(
                        "  Обрыв при загрузке SMP '%s' (сессия %d/%d) — "
                        "запрашиваю новую ссылку через %d сек...",
                        unit.name,
                        attempt,
                        max_unit_attempts,
                        delay,
                    )
                    time.sleep(delay)
            finally:
                if local_archive.is_file():
                    local_archive.unlink(missing_ok=True)

        if last_exc is not None:
            logger.error("  [ОШИБКА] SMP '%s': %s", unit.name, last_exc)
            results.append(
                InstallResult(
                    mod_id=f"smp_{_slugify(unit.name)}",
                    name=f"SMP Racing: {unit.name}",
                    status="failed",
                    details=str(last_exc),
                )
            )

    return results


def _run_phase2_browser_assist(
    cfg: UserConfig,
    catalog: ModsCatalog,
    fallback_mods: list[ModSpec],
    installer: ModInstaller,
    state: StateStore,
    logger: logging.Logger,
) -> list[InstallResult]:
    logger.info("")
    logger.info("[ФАЗА 2/4] Интерактивный Browser-Assist + Auto-Watcher (mods.json)")
    logger.info("-" * 78)

    if not cfg.run_browser_assist:
        logger.info("  Пропущено (config.json -> modules.run_browser_assist = false).")
        return []

    watcher = BrowserAssistWatcher(downloads_dir=cfg.downloads_dir, logger=logger)
    queue = list(fallback_mods) + list(catalog.watcher_mods)
    results = watcher.run(mods=queue, installer=installer, state=state)
    for res in results:
        if (
            res.mod_id == "content_manager_lite"
            and res.status == "installed"
            and not state.is_completed("meta:cm_shortcut")
        ):
            state.mark_completed("meta:cm_shortcut", fingerprint=cfg.cm_shortcut)
    return results


def _run_phase3_configs(
    cfg: UserConfig,
    backup_mgr: BackupManager,
    logger: logging.Logger,
) -> ConfigPatcher:
    logger.info("")
    logger.info("[ФАЗА 3/4] Применение конфигов из config.json и presets/")
    logger.info("-" * 78)

    patcher = ConfigPatcher(backup_mgr=backup_mgr, logger=logger)
    modified = patcher.apply_all(cfg)
    logger.info("  [OK] Обновлено/создано файлов конфигурации: %d", len(modified))
    logger.info(
        "  Дисплей и графика: %dx%d, фильтр '%s' (%s), %s, FSR=%s",
        cfg.width,
        cfg.height,
        patcher.resolved_pp_filter,
        patcher.resolved_weather_mode,
        "CSP Motion Blur (без SSLR/SSAO)" if cfg.enable_motion_blur else "Extra FX=ВЫКЛ",
        "ВКЛ" if cfg.enable_amd_fsr else "ВЫКЛ",
    )
    chaser_name = getattr(cfg, "chaser_camera_script", "basic")
    chase_summary = (
        f"3-е лицо ({chaser_name}): {cfg.chase_0.distance:.1f}м/{cfg.chase_0.height:.2f}м ({cfg.chase_0.pitch:.0f}°) / "
        f"{cfg.chase_1.distance:.1f}м ({cfg.chase_1.pitch:.0f}°)"
        if getattr(cfg, "patch_chase_cam", False)
        else f"3-е лицо ({chaser_name}): сток AC"
    )
    logger.info(
        "  Камеры:            Кокпит FOV=%d° (Near=%.2f), %s, NeckFX=%s",
        cfg.cockpit_fov,
        cfg.cockpit_near_plane,
        chase_summary,
        cfg.neck_fx_preset,
    )
    logger.info(
        "  Реализм:           Виз.урон=%s, Мех.урон=%d%%, Топливо=%.1fx, Шины=%.1fx",
        "ВКЛ" if cfg.visual_damage else "ВЫКЛ",
        int(round(cfg.damage_rate * 100)),
        cfg.fuel_rate,
        cfg.tyre_wear,
    )
    if patcher.applied_controls_preset_name:
        logger.info(
            "  Управление:        Пресет '%s' установлен в savedsetups/ и controls.ini",
            patcher.applied_controls_preset_name,
        )
    if patcher.cm_assists_preset_path is not None:
        logger.info(
            "  Пресет CM:         Создан JSON-пресет '%s' (%s)",
            cfg.assists_preset_name,
            patcher.cm_assists_preset_path.name,
        )
    return patcher


def _run_phase4_validation(
    cfg: UserConfig,
    catalog: ModsCatalog,
    backup_mgr: BackupManager,
    log_path: Path,
    logger: logging.Logger,
) -> None:
    logger.info("")
    logger.info("[ФАЗА 4/4] Валидация установки и итоговый отчёт")
    logger.info("=" * 78)

    validator = InstallValidator(logger=logger)
    report = validator.validate(cfg, smp_enabled=catalog.smp_racing.enabled)

    for label, ok, detail in report.checks:
        tag = "[OK]" if ok else "[--]"
        logger.info("  %s %-46s | %s", tag, label, detail)

    logger.info("-" * 78)
    logger.info(
        "  Всего в игре: автомобилей = %d | трасс = %d",
        report.cars_count,
        report.tracks_count,
    )
    if backup_mgr.has_backups:
        logger.info("  Бэкап оригинальных/удалённых файлов: %s", backup_mgr.backup_root)
    logger.info("  Подробный лог:                       %s", log_path)

    if report.warnings:
        logger.info("")
        logger.warning("  На что обратить внимание:")
        for warn in report.warnings:
            logger.warning("   - %s", warn)

    logger.info("")
    logger.info("  ЧЕКЛИСТ ПЕРЕД ПЕРВЫМ ЗАЕЗДОМ:")
    logger.info(
        "   1. Steam (1 раз): ПКМ по Assetto Corsa -> Свойства -> Контроллер -> "
        "Отключить систему ввода Steam (Disable Steam Input)."
    )
    logger.info(
        "   2. Content Manager -> Drive -> внизу слева (три точки рядом с Tyre blankets) "
        "один раз выбери пресет '%s' (CM на чистом запуске ставит Pro в свою внутреннюю базу).",
        cfg.assists_preset_name,
    )
    logger.info(
        "   3. На трассе (правая панель): включи виджеты CMRT Essential HUD; если нужна более "
        "выраженная вибрация поребриков/разгона — открой Advanced Gamepad Assist Config -> Extra settings."
    )
    logger.info(
        "   4. Камеры: 1-е лицо — FOV %d° + адаптивный Neck FX; 3-е лицо — CSP Basic "
        "(стиль Gran Turismo). При желании правь в config.json -> camera.",
        cfg.cockpit_fov,
    )
    logger.info(
        "   5. Lada 2101 / 2105 A2 (Кубок Дружбы): по умолчанию 4-ступ. КПП — "
        "5-ступенчатый ряд выбирается в Setup -> Gears."
    )
    logger.info("=" * 78)


def _offer_launch_content_manager(cfg: UserConfig, logger: logging.Logger) -> None:
    cm_exe = cfg.ac_game_dir / "Content Manager.exe"
    if not cm_exe.is_file() or not sys.stdin.isatty():
        return

    try:
        answer = input("\nЗапустить Content Manager сейчас? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return

    if answer in ("y", "yes", "д", "да"):
        try:
            subprocess.Popen([str(cm_exe)], cwd=str(cfg.ac_game_dir))
            logger.info("Content Manager запущен.")
        except OSError as exc:
            logger.error("Не удалось запустить Content Manager: %s", exc)


def main() -> int:
    _configure_console_utf8()
    script_dir = Path(__file__).resolve().parent

    fallback_log_dir = script_dir if check_dir_writable(script_dir) else Path.home()
    log_path = fallback_log_dir / "ac_setup.log"
    logger = setup_logging(log_path)

    cache_dir: Path | None = None
    try:
        cfg = load_user_config(script_dir / "config.json", script_dir)
        catalog = load_mods_catalog(script_dir / "mods.json", cfg)

        work_dir = script_dir if check_dir_writable(script_dir) else cfg.ac_game_dir
        if work_dir != fallback_log_dir:
            log_path = work_dir / "ac_setup.log"
            logger = setup_logging(log_path)

        tools = find_archive_tools()
        _print_banner(logger, cfg, catalog, work_dir, tools)

        backup_mgr = BackupManager(backup_parent_dir=work_dir, logger=logger)
        state = StateStore(state_path=work_dir / "_ac_setup_state.json", logger=logger)
        cache_dir = work_dir / "_installer_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        downloader = HttpDownloader(logger=logger)
        gh_client = GitHubReleaseClient(downloader=downloader, logger=logger)
        yd_client = YandexDiskClient(downloader=downloader, logger=logger)
        extractor = ArchiveExtractor(tools=tools, logger=logger)
        installer = ModInstaller(
            ac_game_dir=cfg.ac_game_dir,
            backup_mgr=backup_mgr,
            extractor=extractor,
            logger=logger,
            cm_shortcut_mode=cfg.cm_shortcut,
        )

        _, fallback_mods = _run_phase1_auto_core(
            cfg, catalog, installer, downloader, gh_client, state, cache_dir, logger
        )
        _run_phase1_smp_pack(
            cfg, catalog, installer, downloader, yd_client, state, cache_dir, logger
        )
        _run_phase2_browser_assist(
            cfg, catalog, fallback_mods, installer, state, logger
        )
        _run_phase3_configs(cfg, backup_mgr, logger)
        _run_phase4_validation(cfg, catalog, backup_mgr, log_path, logger)
        _offer_launch_content_manager(cfg, logger)
        return 0

    except (KeyboardInterrupt, UserAbortError):
        logger.info("\nУстановка прервана пользователем. Прогресс сохранён.")
        return 130
    except SetupError as exc:
        logger.error("\n[ОШИБКА НАСТРОЙКИ]\n%s", exc)
        return 1
    except Exception as exc:
        logger.error(
            "\n[НЕПРЕДВИДЕННАЯ ОШИБКА] %s\n"
            "Полная техническая диагностика записана в лог: %s",
            exc,
            log_path,
        )
        logger.debug("Traceback:", exc_info=True)
        return 1
    finally:
        if cache_dir is not None and cache_dir.is_dir():
            shutil.rmtree(cache_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

