<div align="center">
  <img src="favicon.svg" alt="Assetto Corsa Modular Installer (v3.0)" width="200" height="200" />
  <h1>Assetto Corsa Modular Installer (v3.0)</h1>
</div>

Набор Python-скриптов для быстрой установки и настройки Assetto Corsa под Windows. Скрипт сам скачивает базовые компоненты, подтягивает пакет SMP Racing eSports с Яндекс Диска, помогает установить отобранные моды с OverTake.gg и прописывает все рабочие конфиги для игры и Custom Shaders Patch.

Проект собирался под конкретную задачу: получить чистую и стабильную установку без бета-версий, без модов со сломанными LOD или пропадающим звуком и без платных подписок вроде Pure или CMRT Complete. Все параметры вынесены в `config.json`, список модов лежит в `mods.json`, а раскладка геймпада хранится в `presets/xbox_customs.ini`.

## ⚙️ Что понадобится перед запуском

- Windows 10 или Windows 11.
- Установленная в Steam Assetto Corsa (желательно чистая установка). Для официального мода Radical SR3 XXR нужен DLC **Ready to Race Pack**, для остальных машин достаточно базовой игры.
- Python 3.10 или выше (при установке с [python.org](https://www.python.org/downloads/) отметьте галочку *Add python.exe to PATH*). Сторонние библиотеки через `pip` не требуются, используется только стандартная библиотека Python.
- [7-Zip](https://www.7-zip.org/) или WinRAR для распаковки архивов `.7z` и `.rar`. Обычные `.zip` скрипт распаковывает сам.
- Аккаунт на [OverTake.gg](https://www.overtake.gg/) для скачивания модов во второй фазе (сайт не отдаёт файлы без авторизации в браузере).

## 🚀 Быстрый старт

1. Скачайте или склонируйте репозиторий в любую удобную папку.
2. Откройте `config.json` и проверьте блок `paths`. Если оставить `ac_game_dir`, `downloads_dir` и `ac_docs_dir` пустыми (`""`), скрипт найдёт пути сам через реестр Steam и системные папки Windows. Если игра или загрузки лежат на нестандартных дисках, укажите их явно (обратные слэши в JSON нужно удваивать, например `S:\\SteamLibrary\\steamapps\\common\\assettocorsa`).
3. При необходимости поменяйте разрешение экрана (`display.width` и `display.height`) под свой монитор. По умолчанию стоит `3440x1440`.
4. Запустите `RUN_SETUP.bat`.

Повторный запуск `RUN_SETUP.bat` безопасен: уже установленные моды и файлы SMP Racing пропускаются, а все перезаписываемые конфиги предварительно сохраняются в папку `_backup_YYYYMMDD_HHMMSS`.

## 🔄 Как проходит установка

Скрипт работает в четыре этапа.

### Фаза 1. Автоматическая загрузка ядра и SMP Racing
Без участия пользователя скачиваются и распаковываются:
- Content Manager (Lite) с GitHub (`gro-ove/actools`), при недоступности GitHub используется резервное зеркало `acstuff`.
- Custom Shaders Patch `v0.2.11` (`dwrite.dll` и папка `extension/`).
- Advanced Gamepad Assist (последний релиз с GitHub).
- Пакет **SMP Racing eSports** с Яндекс Диска (ветка `/В сборе`: 26 автомобилей, 8 российских автодромов, шрифты и конфиги CSP).

Перед загрузкой скрипт убирает случайный `extension/ext_config.ini`, если он попал в корень CSP, и чинит двойную вложенность папок в `content/tracks/`. Если автозагрузка какого-то компонента ядра сорвётся из-за сети, он автоматически перенесётся в очередь Фазы 2.

### Фаза 2. Полуавтоматическая установка модов (Browser-Assist)
OverTake.gg не позволяет скачивать архивы напрямую из скрипта, поэтому работает полуавтоматический режим. Установщик по очереди открывает страницу каждого мода в браузере и следит за папкой загрузок. Как только вы нажимаете *Download* и файл докачивается, скрипт сам перехватывает архив, определяет структуру мода и раскладывает его в нужные каталоги игры.

Управление в консоли во время ожидания архива:
- `Enter` или `S`: пропустить текущий мод.
- `M`: выбрать уже скачанный архив из списка последних файлов или вставить путь вручную.
- `O`: повторно открыть страницу мода в браузере.
- `Q`: завершить Фазу 2 досрочно и сразу перейти к настройке конфигов (пропущенные моды можно докачать при следующем запуске).

Если случайно выбрать архив, который уже ставился для другого мода, скрипт предупредит об этом.

### Фаза 3. Применение конфигов
Записываются 27 файлов конфигурации в `Documents\Assetto Corsa\cfg\`, в папку игры (`system/cfg/`) и в `%LOCALAPPDATA%\AcTools Content Manager\Presets\Assists\`. Все существующие файлы перед изменением копируются в бэкап.

### Фаза 4. Валидация
В конце запускается `InstallValidator` с 12 проверками: наличие Content Manager, CSP, Advanced Gamepad Assist, соответствие PP-фильтра и режима освещения WeatherFX (Gamma или LCS), настройки `DynaCam` и `chase_cam.ini`, активация `Sidekick` и `Helicorsa` в `python.ini`, параметры реализма, разрешение экрана, пресет управления, звук и пакет SMP Racing.

## 📦 Что входит в сборку

В `mods.json` собраны только завершённые бесплатные моды без статуса WIP, с рабочими LOD и внятной физикой.

- **Графика, камера и HUD (4 мода):** Natural Mod PP Filter (`v42.1`), DynaCam (`v1.1-public`), Sidekick (`v1.11.1`), Helicorsa (`v6`).
- **SMP Racing eSports:** 26 автомобилей и 8 российских трасс.
- **Автомобили (16 модов):** линейка Кубка Дружбы от `jurik1984` (Estonia-18/18M, Estonia-19, Estonia-21, Estonia-25, Metalex MTX1-06, RAF 80, Melkus MT77, Lada 2101 A2, Lada 2105 A2 — все в обновлённых версиях с LOD и CSP), Škoda 130 RS, Škoda Octavia Cup 2008, пара переднеприводных турингов Hyundai Elantra N TCR 2024 и Cupra Leon Competición TCR 2024 от `Fuzo`, а также британские монокубки Radical SR3 XXR, Caterham Academy 2020 и Ginetta SuperCup 2017.
- **Трассы (9 модов):** Biķernieki, Auto24ring, Watkins Glen, Donington Park, Sachsenring 2022, Ahvenisto, Thruxton, SLOVAKIA RING 2025 (все построены по данным LiDAR) и японский полигон Gunma Cycle Sports Center (Gunsai).

## 🛠️ Настройка под себя (`config.json`)

Все пользовательские параметры лежат в одном файле. После любой правки достаточно снова запустить `RUN_SETUP.bat`, чтобы обновить конфиги игры.

### Пути (`paths`)
- `ac_game_dir`: корневая папка игры (где лежит `acs.exe`). Пустая строка включает автопоиск.
- `downloads_dir`: папка, куда браузер сохраняет скачанные архивы.
- `ac_docs_dir`: папка `Documents\Assetto Corsa`.

### Экран и графика (`display`, `graphics`)
- `width`, `height`, `fullscreen`, `aa_samples`, `anisotropic`, `shadow_map_size`, `fps_cap_ms`: стандартные параметры `video.ini`.
- `pp_filter_choice`: выбор активного PP-фильтра (`"natural"`, `"purelife"` или `"default"`). Скрипт сам подбирает цветовую модель в `weather_fx.ini`: для `natural` и `default` выставляется классическая **Gamma** (`LCS=0`), для `purelife` включается **LCS** (`LCS=1`).
- `enable_motion_blur`, `motion_blur_quality`, `motion_blur_amount`: включает Extra FX только ради CSP Motion Blur, принудительно отключая тяжёлые эффекты (SSLR, SSAO, TAA, Volumetric Headlights).
- `enable_amd_fsr`: включает AMD FSR в режиме Ultra Quality (`true` / `false`).

### Камеры (`camera`)
- `cockpit_fov`: угол обзора из салона (по умолчанию `60`).
- `cockpit_near_plane`: ближняя плоскость отсечения (по умолчанию `0.05`), чтобы при близкой посадке не резался руль и приборная панель. Скрипт меняет только первое значение пары `NEAR_PLANE` в `graphics_adjustments.ini` (получается `0.05, 10`), не ломая тени на внешних камерах.
- `chase_fov`, `chase_0`, `chase_1`: настройки камер от 3-го лица для `DynaCam` (записываются в `system/cfg/chase_cam.ini` и пользовательский state-файл CSP).
- `neck_fx_preset`: пресет движения головы в кокпите (`"balanced"`, `"dynamic"` или `"calm"`).

### Геймплей и HUD (`gameplay`, `hud`)
- `auto_clutch`, `auto_shifter`, `auto_blip`: настройки сцепления и переключения передач.
- `visual_damage`, `damage_rate`, `fuel_rate`, `tyre_wear`, `tyre_blankets`: параметры реализма (по умолчанию повреждения выключены, расход топлива и износ шин 1x, грелки шин включены). Эти же значения дублируются в JSON-пресет Content Manager с именем из `assists_preset_name`.
- `hide_leaderboard_bar`: скрывает стандартную верхнюю полосу позиций 1–8 (`true`).
- `show_proximity_arrows`: стандартные красные стрелки сближения AC. По умолчанию выключены (`false`), потому что в сборке стоит радар Helicorsa.
- `enable_python_apps`: главный тумблер Python-приложений в `gameplay.ini` (нужен для работы Sidekick и Helicorsa).
- `use_new_taskbar`: `false` оставляет классическую панель приложений с кнопками 1–4.

### Управление и модули (`controls`, `content_manager`, `modules`)
- `controls.apply_preset`: копирует `presets/xbox_customs.ini` в `savedsetups/` и применяет к `controls.ini`. Если у вас уже настроен руль, скрипт не затрёт текущий `controls.ini`, пока `force_overwrite_controls` стоит в `false`.
- `content_manager.shortcut`: куда добавить ярлык Content Manager (`"ask"`, `"start_menu"`, `"desktop"`, `"both"` или `"none"`).
- `modules.install_smp_pack` и `modules.run_browser_assist`: позволяют отключить загрузку SMP Racing или всю Фазу 2.
- `modules.cleanup_removed_cars` и `removed_cars_cleanup_patterns`: перенос ненужных папок из `content/cars/` в бэкап по маскам имён (стоковые `ks_*` и `smp_*` защищены от удаления).

## 🧩 Редактирование списка модов (`mods.json`)

Любой мод можно отключить без удаления блока, поменяв `"enabled": true` на `"enabled": false`.

Чтобы добавить свой автомобиль, трассу или HUD-приложение, вставьте новый объект в секцию `cars`, `tracks` или `graphics_and_hud`:

```json
{
  "id": "my_custom_car",
  "enabled": true,
  "name": "Название мода",
  "version": "v1.0",
  "kind": "car",
  "urls": [
    "https://www.overtake.gg/downloads/..."
  ],
  "notes": "Краткая заметка (выводится в консоли)"
}
```

Допустимые значения `kind`: `car`, `track`, `track_skin`, `hud_app` (автоматически определяет Python и Lua приложения), `pp_filter`, `chaser_camera`, `sound_pack`. Поле `id` должно быть уникальным во всём файле. Указывать `marker_paths` или `marker_globs` для новых машин и трасс необязательно: установщик сохраняет реально распакованные пути в `_ac_setup_state.json` и при повторном запуске проверяет их наличие в папке игры.

## 📂 Структура проекта

```text
ac_installer_v3/
├── RUN_SETUP.bat                  # Точка входа (поиск Python 3.10+ и запуск)
├── ac_setup.py                    # Основной сценарий 4 фаз
├── config.json                    # Настройки путей, графики, камер, реализма и модулей
├── mods.json                      # Каталог модов и источников загрузки
├── presets/
│   └── xbox_customs.ini           # Раскладка геймпада Xbox
└── ac_setup_lib/
    ├── __init__.py                # Версия и базовые исключения
    ├── manifest.py                # Парсинг и валидация config.json и mods.json
    ├── env_utils.py               # Поиск Steam/архиваторов, логирование, BackupManager, StateStore
    ├── downloader.py              # HTTP-загрузчик, GitHub Web/API, клиент Яндекс Диска
    ├── archive_installer.py       # Распаковка архивов и раскладка модов по маркерам
    ├── browser_watcher.py         # Отслеживание папки загрузок в Фазе 2
    └── config_writer.py           # Патчер конфигов AC/CSP и InstallValidator
```

В процессе работы рядом со скриптом создаются `ac_setup.log` (подробный лог), `_ac_setup_state.json` (состояние установленных модов) и `_backup_YYYYMMDD_HHMMSS/` (резервные копии перезаписанных файлов).

## ✅ Чеклист перед первым заездом

1. **Steam (один раз):** ПКМ по Assetto Corsa в библиотеке -> Свойства -> Контроллер -> Отключить систему ввода Steam (*Disable Steam Input*). Без этого геймпад Xbox может двоить нажатия.
2. **Пресет сложности в Content Manager:** на вкладке *Drive* нажмите на три точки слева от *Tyre blankets* и выберите `Xbox_Manual_AutoClutch`.
3. **Расположение HUD:** загрузитесь на любую трассу, наведите курсор на правый край экрана и включите виджеты `Sidekick` и `Helicorsa` (в `python.ini` они уже активированы). Расставьте их по экрану.
4. **КПП на Lada 2101 / 2105 A2:** по умолчанию в машинах стоит 4-ступенчатая коробка. 5-ступенчатый ряд выбирается в боксах во вкладке *Setup -> Gears*.

## 📄 Лицензия

Проект распространяется под лицензией MIT. Подробные условия использования приведены в файле [LICENSE](LICENSE).
