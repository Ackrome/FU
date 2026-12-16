"""Панель сбора и проверки плейлиста в терминале."""

from time import monotonic

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.text import Text


def _clock(seconds):
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


class PlaylistProgress:
    """Показывает текущий канал, две стадии обхода и время оставшейся работы."""

    def __init__(self, country, total, *, check_only=False, country_code=""):
        self.console = Console()
        self.country = country
        self.flag = ""
        self.set_country_code(country_code)
        self.total = total
        self.check_only = check_only
        self.frame = None
        self.live = Live(console=self.console, get_renderable=self._render,
                         refresh_per_second=1, auto_refresh=self.console.is_terminal)

    def __enter__(self):
        self.live.start()
        return self

    def __exit__(self, *exc):
        self.live.stop()
        if not self.console.is_terminal and self.frame:
            self.console.print()

    def set_country_code(self, code):
        """Установить флаг по первому двухбуквенному коду из метаданных."""
        if self.flag or not isinstance(code, str) or self.console.encoding.lower() != "utf-8":
            return
        if len(code) == 2 and code.isascii() and code.isalpha():
            self.flag = " " + "".join(chr(0x1F1E6 + ord(c) - 65) for c in code.upper())

    def show(self, name, stage, *, fetched, checked, working, unavailable, skipped, errors, retries):
        """Передать снимок счётчиков. Первая отметка исключает ранее готовые каналы из ETA."""
        if self.frame is None:
            self.started = monotonic()
            self.initial = checked
        self.frame = name, stage, fetched, checked, working, unavailable, skipped, errors, retries
        if self.console.is_terminal:
            self.live.refresh()

    def _render(self):
        if self.frame is None:
            return ""
        name, stage, fetched, checked, working, unavailable, skipped, errors, retries = self.frame
        width = min(self.console.width, 96)
        compact = width < 26
        title = Text(self.country, style="bold")
        if title.cell_len + (3 if compact else 9) <= width:
            title.append(self.flag)
        digits = len(str(self.total))
        size = width - 4 - 15 - (digits * 2 + 2)
        body = title + Text("\n") if compact else Text()

        def bar(label, count, total, color):
            body.append(f"{label.split()[-1]:<6}" if compact else f"{label:<15}")
            if size >= 5:
                filled = int(size * count / total) if total else 0
                body.append("━" * filled, color)
                body.append("─" * (size - filled) + " ", "dim")
            body.append(f"{count:>{digits}}/{total:<{digits}}\n", "bold")

        if not self.check_only:
            bar("Сбор каналов", self.total, self.total, "cyan")
            bar("Получение URL", fetched, self.total, "cyan")
        bar("Проверка HLS", checked, self.total, "green")
        if name:
            steps = 1 if self.check_only else 2
            done = stage in {"Доступен", "Недоступен", "Пропущен", "Ошибка"}
            current = steps if done else int(not self.check_only and fetched > checked)
            bar("Канал", current, steps, "yellow")
            body.append(" ".join(name.split()), "bold")
            body.append(" · " + stage + "\n", "cyan")
        elif stage:
            body.append(stage + "\n", "bold")
        used = 0
        for key, value, style in (("Доступно", working, "green"), ("Недоступно", unavailable, "yellow"),
                                  ("Пропуски", skipped, "dim"), ("Ошибки", errors, "red"),
                                  ("Повторы", retries, "cyan")):
            label = f"{key} {value}"
            if used and used + 2 + len(label) > (width if compact else width - 4):
                body.append("\n")
                used = 0
            item = ("  " if used else "") + label
            body.append(item, style)
            used += len(item)
        elapsed = monotonic() - self.started
        completed = checked - self.initial
        left = self.total - checked
        eta = _clock(elapsed * left / completed) if completed > 0 else "—"
        body.append(f"\nПрошло {_clock(elapsed)}", "dim")
        body.append("   " if width >= 41 else "\n")
        body.append(f"Осталось ≈ {eta if left else '00:00:00'}", "dim")
        if compact:
            return body
        return Panel(body, title=title, title_align="left", border_style="cyan", width=width)
