"""Ошибки предметной области без зависимости от HTTP и HTML."""


class NotFoundError(LookupError):
    """Запрошенная сущность не существует."""


class ConflictError(ValueError):
    """Операция противоречит текущему состоянию данных."""


class InvalidDataError(ValueError):
    """Данные существуют, но несовместимы друг с другом."""

    def __init__(self, message: str, *, field: str = "body") -> None:
        super().__init__(message)
        self.field = field
