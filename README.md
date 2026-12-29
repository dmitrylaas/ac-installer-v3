<div align="center">
  <img src="favicon.svg" alt="Assetto Corsa Modular Installer (v3.0)" width="200" height="200" />
  <h1>Assetto Corsa Modular Installer</h1>
</div>

Набор Python-скриптов для быстрой установки и настройки Assetto Corsa под Windows. Скрипт сам скачивает базовые компоненты, подтягивает пакет SMP Racing eSports с Яндекс Диска, помогает установить отобранные моды с OverTake.gg и точечно прописывает рабочие конфиги для игры и Custom Shaders Patch.

Проект собирался под конкретную задачу: получить чистую и стабильную установку без модов со сломанными LOD или пропадающим звуком и без платных подписок вроде Pure или CMRT Complete. Все параметры вынесены в `config.json`, список модов лежит в `mods.json`, а раскладка геймпада хранится в `presets/xbox_customs.ini`.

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

Повторный запуск `RUN_SETUP.bat` безопасен: уже установленные моды и файлы SMP Racing пропускаются, пользовательские правки в существующих конфигах сохраняются, а все изменяемые файлы предварительно копируются в папку `_backup_YYYYMMDD_HHMMSS`.

## 🔄 Как проходит установка

Скрипт работает в четыре этапа.

### Фаза 1. Автоматическая загрузка ядра и SMP Racing
Без участия пользователя скачиваются и распаковываются:
- Content Manager (Lite) напрямую с официального сервера `acstuff.club` (резерв – `acstuff.ru`).
- Custom Shaders Patch `v0.2.11` (`dwrite.dll` и папка `extension/`).
- Advanced Gamepad Assist (последний релиз с GitHub).
- Пакет **SMP Racing eSports** с Яндекс Диска (ветка `/В сборе`: 26 автомобилей, 8 российских автодромов, шрифты и конфиги CSP; при кратковременных обрывах сети скрипт автоматически запрашивает свежую ссылку и повторяет загрузку).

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
Точечно обновляются файлы конфигурации в `Documents\Assetto Corsa\cfg\`, в папке игры (`system/cfg/chase_cam.ini`, `system/cfg/pitstop.ini`, `system/cfg/audio_engine.ini`) и JSON-пресет сложности в `%LOCALAPPDATA%\AcTools Content Manager\Presets\Assists\`. Новые пользовательские `.ini` создаются на основе заводских шаблонов игры и CSP, без лишних или фиктивных файлов. Все существующие файлы перед изменением сохраняются в бэкап.

### Фаза 4. Валидация
В конце запускается `InstallValidator` с 12 проверками: наличие Content Manager, CSP, наличие и активация Advanced Gamepad Assist (`[JOYPAD_ASSIST] ENABLED=1` в `gamepad_fx.ini`), соответствие PP-фильтра и режима освещения WeatherFX (LCS или Gamma), камера 3-го лица (`CSP Basic` и `chase_cam.ini`), наличие `CMRT Essential HUD` в `apps/lua/`, включённый пит-стоп мышью (`USE_MOUSE_PITSTOP=1`), параметры реализма и `.cmpreset`, разрешение экрана, `FOV 70°` и взгляды `LB/RB`, пресет управления, звук (`audio_engine.ini` + CSP Reverb) и пакет SMP Racing.

## 📦 Что входит в сборку

В `mods.json` собраны бесплатные моды с рабочими LOD и внятной физикой.

| Категория | Мод | Версия (в момент публикации) | Ссылка |
| :--- | :--- | :---: | :--- |
| Ядро (авто) | Content Manager (Lite) | Latest | [acstuff.club](https://acstuff.club/app/latest.zip) |
| Ядро (авто) | Custom Shaders Patch (CSP) | v0.2.11 | [acstuff.club](https://acstuff.club/patch/?get=0.2.11) |
| Ядро (авто) | Advanced Gamepad Assist | Latest | [GitHub](https://github.com/adam10603/AC-Advanced-Gamepad-Assist/releases/latest) |
| Ядро (авто) | SMP Racing eSports Pack (26 авто, 8 трасс) | `/В сборе` | [Яндекс Диск](https://disk.yandex.ru/d/qxXqHY6NW-Tehw) |
| Графика | PureLIFE PPFilter-Pack | v4.2.1 | [OverTake.gg](https://www.overtake.gg/downloads/purelife-ppfilter-pack-for-assetto-corsa.48009/) |
| HUD | CMRT Essential HUD (Lua) | v1.0.13 | [OverTake.gg](https://www.overtake.gg/downloads/cmrt-essential-hud.69475/) |
| Камера *(выкл.)* | DynaCam (опционально, по умолчанию CSP Basic) | v1.1-public | [OverTake.gg](https://www.overtake.gg/downloads/dynacam-csp-chaser-cam.58913/) |
| Автомобиль | Estonia-18 / 18M (Formula Easter) – jurik1984 | v1.2 | [OverTake.gg](https://www.overtake.gg/downloads/estonia-18-18m.27873/) |
| Автомобиль | Estonia-19 (Formula Easter) – jurik1984 | v1.1 | [OverTake.gg](https://www.overtake.gg/downloads/estonia-19.58575/) |
| Автомобиль | Estonia-21 / Formula Mondial – jurik1984 | v1.2 | [OverTake.gg](https://www.overtake.gg/downloads/estonia-21.13405/) |
| Автомобиль | Estonia-25 (F-1600 / F-4) – jurik1984 | v1.0 | [OverTake.gg](https://www.overtake.gg/downloads/estonia-25.32557/) |
| Автомобиль | Metalex MTX1-06 (Кубок Дружбы) – jurik1984 | v1.2.1 | [OverTake.gg](https://www.overtake.gg/downloads/metalex-mtx1-06.20176/) |
| Автомобиль | RAF 80 (Кубок Дружбы) – jurik1984 | v1.2 | [OverTake.gg](https://www.overtake.gg/downloads/raf-80.19563/) |
| Автомобиль | Melkus MT77 (Кубок Дружбы) – jurik1984 | v1.2.5 | [OverTake.gg](https://www.overtake.gg/downloads/melkus-mt77.18908/) |
| Автомобиль | Lada 2101 A2 group (Кубок Дружбы) – jurik1984 | v1.3.0 | [OverTake.gg](https://www.overtake.gg/downloads/lada-2101-a2-group.17475/) |
| Автомобиль | Lada 2105 A2 group (Кубок Дружбы) – jurik1984 | v1.3.0 | [OverTake.gg](https://www.overtake.gg/downloads/lada-2105-a2-group.20888/) |
| Автомобиль | Škoda 130 RS (Кубок Дружбы) – Fuzo | v1.9 | [OverTake.gg](https://www.overtake.gg/downloads/skoda-130-rs.26700/) |
| Автомобиль | Radical SR3 XXR *(нужен Ready to Race DLC)* | v1.4 | [OverTake.gg](https://www.overtake.gg/downloads/radical-sr3-xxr.57808/) |
| Автомобиль | Caterham Academy 2020 | v1.5 | [OverTake.gg](https://www.overtake.gg/downloads/caterham-academy-2020.17855/) |
| Автомобиль | Ginetta SuperCup 2017 | v1.7 | [OverTake.gg](https://www.overtake.gg/downloads/ginetta-supercup-2017.17522/) |
| Автомобиль | Hyundai Elantra N TCR (2024 specs) – Fuzo | v1.2 | [OverTake.gg](https://www.overtake.gg/downloads/hyundai-elantra-n-tcr-2024-specs.70615/) |
| Автомобиль | Cupra Leon Competición TCR (2024 specs) – Fuzo | v1.2 | [OverTake.gg](https://www.overtake.gg/downloads/cupra-leon-competici%C3%B3n-tcr-2024-specs.70614/) |
| Автомобиль | Škoda Octavia Cup 2008 – Fuzo | v1.1 | [OverTake.gg](https://www.overtake.gg/downloads/%C5%A0koda-octavia-cup-2008.47418/) |
| Трасса | Biķernieki Race Track (Латвия – LiDAR) | v0.6 | [OverTake.gg](https://www.overtake.gg/downloads/bikernieki-race-track.17186/) |
| Трасса | Auto24ring / Porsche Ring (Эстония – LiDAR) | v2.0 | [OverTake.gg](https://www.overtake.gg/downloads/auto24ring-estonia.20491/) |
| Трасса | Watkins Glen International – LilSki (LiDAR) | v1.1 | [OverTake.gg](https://www.overtake.gg/downloads/watkins-glen-international.20204/) |
| Трасса | Donington Park – Brun (LiDAR) | v2.02 | [OverTake.gg](https://www.overtake.gg/downloads/donington-park.3031/) |
| Трасса | Sachsenring 2022 (LiDAR) | v1.25 | [OverTake.gg](https://www.overtake.gg/downloads/sachsenring-2022.41511/) |
| Трасса | Ahvenisto Race Circuit (LiDAR) | v1.1.5 | [OverTake.gg](https://www.overtake.gg/downloads/ahvenisto-race-circuit.16490/) |
| Трасса | Thruxton (LiDAR) | v2.02 | [OverTake.gg](https://www.overtake.gg/downloads/thruxton.6192/) |
| Трасса | SLOVAKIA RING 2025 – Fuzo (LiDAR) | v1.8 | [OverTake.gg](https://www.overtake.gg/downloads/slovakia-ring-2025.58764/) |
| Трасса | Gunma Cycle Sports Center (Gunsai) | v1.2 | [OverTake.gg](https://www.overtake.gg/downloads/gunma-cycle-sports-center-aka-gunsai-touge-new-scratch-made.32941/) |

## 🛠️ Настройка под себя (`config.json`)

Все пользовательские параметры лежат в одном файле. После любой правки достаточно снова запустить `RUN_SETUP.bat`, чтобы обновить конфиги игры.

### Пути (`paths`)
- `ac_game_dir`: корневая папка игры (где лежит `acs.exe`). Пустая строка включает автопоиск.
- `downloads_dir`: папка, куда браузер сохраняет скачанные архивы.
- `ac_docs_dir`: папка `Documents\Assetto Corsa`.

### Экран и графика (`display`, `graphics`)
- `width`, `height`, `fullscreen`, `aa_samples`, `anisotropic`, `shadow_map_size`, `fps_cap_ms`: стандартные параметры `video.ini`.
- `pp_filter_choice`: выбор активного PP-фильтра (`"purelife"`, `"natural"` или `"default"`). По умолчанию стоит `"purelife"`. Скрипт сам подбирает цветовую модель в `weather_fx.ini`: для `purelife` включается **LCS** (`LCS=1`), для `natural` и `default` выставляется классическая **Gamma** (`LCS=0`).
- `enable_motion_blur`, `motion_blur_quality`, `motion_blur_amount`: включает Extra FX только ради CSP Motion Blur, принудительно отключая тяжёлые эффекты (SSLR, SSAO, TAA, Volumetric Headlights).
- `enable_amd_fsr`: включает AMD FSR в режиме Ultra Quality (`true` / `false`).

### Камеры (`camera`)
- `cockpit_fov`: угол обзора из салона (по умолчанию `70`, записывается в `camera_onboard.ini` и `video.ini`). Углы взгляда влево/вправо (`LB` / `RB`) сохраняются в `[ROTATION]` (`60° / 20`).
- `cockpit_near_plane`: ближняя плоскость отсечения (по умолчанию `0.05`), чтобы при близкой посадке не резался руль и приборная панель. Скрипт меняет только первое значение пары `NEAR_PLANE` в `graphics_adjustments.ini` (получается `0.05, 10`), не ломая тени на внешних камерах.
- `chaser_camera_script`: скрипт камеры 3-го лица в CSP (`"basic"` по умолчанию – стабильная камера в стиле Gran Turismo, `"dynacam"` или `"off"`).
- `patch_chase_cam`, `chase_0`, `chase_1`: параметры камер 3-го лица для `system/cfg/chase_cam.ini` (по умолчанию `3.0 м / 1.45 м / 0°` и `3.9 м / 1.9 м / -1°`; значения `pitch` задаются в градусах и автоматически переводятся в радианы).
- `neck_fx_preset`: пресет адаптивного движения головы в кокпите (`"balanced"`, `"dynamic"` или `"calm"`).

### Геймплей и HUD (`gameplay`, `hud`)
- `auto_clutch`, `auto_shifter`, `auto_blip`: настройки сцепления и переключения передач.
- `visual_damage`, `damage_rate`, `fuel_rate`, `tyre_wear`, `tyre_blankets`: параметры реализма (по умолчанию повреждения выключены, расход топлива и износ шин `1x`, грелки шин включены). Эти же значения записываются в JSON-пресет Content Manager с именем из `assists_preset_name`.
- `hide_leaderboard_bar`: скрывает стандартную верхнюю полосу позиций 1-8 (`true`).
- `show_proximity_arrows`: стандартные красные стрелки сближения AC. По умолчанию выключены (`false`), потому что в сборке стоит радар из CMRT Essential HUD.
- `enable_python_apps`: главный тумблер Python-приложений в `gameplay.ini` (оставлен включённым для совместимости со сторонними Python-модами).
- `use_new_taskbar`: `false` оставляет классическую панель приложений с кнопками 1-4.

### Управление и модули (`controls`, `content_manager`, `modules`)
- `controls.apply_preset`: копирует `presets/xbox_customs.ini` в `savedsetups/` и применяет к `controls.ini` (вибрация `RUMBLE_INTENSITY=0.7` – 70%). Дополнительно включается `USE_MOUSE_PITSTOP=1` в `system/cfg/pitstop.ini` (чтобы крестовина геймпада работала на TC, ABS, фары и взгляд назад) и активируется Advanced Gamepad Assist (`[JOYPAD_ASSIST] ENABLED=1` в `gamepad_fx.ini`). Если у вас уже настроен руль, скрипт не затрёт текущий `controls.ini`, пока `force_overwrite_controls` стоит в `false`, а при обнулённом `RUMBLE_INTENSITY=0` в режиме геймпада точечно восстановит только эту строку.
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
2. **Обновление и пресет сложности в Content Manager:** при первом запуске примите встроенное обновление Content Manager, затем на вкладке *Drive* нажмите на три точки рядом с *Tyre blankets* и один раз выберите `Xbox_Manual_AutoClutch`.
3. **Виджеты HUD и вибрация:** загрузитесь на любую трассу, наведите курсор на правый край экрана и включите нужные виджеты **CMRT Essential HUD**. Если нужна более выраженная вибрация поребриков и разгона, откройте там же *Advanced Gamepad Assist Config -> Extra settings*.
4. **КПП на Lada 2101 / 2105 A2:** по умолчанию в машинах стоит 4-ступенчатая коробка. 5-ступенчатый ряд выбирается в боксах во вкладке *Setup -> Gears*.
> [!NOTE]
> При первом выезде на трассу **Advanced Gamepad Assist** автоматически сбрасывает стандартную вибрацию (`Rumble`) в `0%`. Чтобы вернуть её, откройте на трассе **Advanced Gamepad Assist Config** -> иконка шестерёнки (⚙️) -> *Built-in setting shortcuts* -> **Rumble** и выставите комфортное значение (например, `70%`). После этого настройка сохраняется.

## 📄 Лицензия

Проект распространяется под лицензией MIT. Подробные условия использования приведены в файле [LICENSE](LICENSE).
