from __future__ import annotations

__version__ = "3.0.0"


class SetupError(Exception):
    """Ожидаемая ошибка установки с понятным сообщением для пользователя."""


class UserAbortError(Exception):
    """Пользователь осознанно прервал выполнение сценария."""


__all__ = [
    "__version__",
    "SetupError",
    "UserAbortError",
]