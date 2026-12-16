"""Выбор стран и действия для сборщика плейлистов TVIVU."""

import questionary
from prompt_toolkit import Application
from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Dimension, FormattedTextControl, HSplit, Layout, Window


def choose_countries(countries, initial=()):
    """Вернуть отмеченные страны по алфавиту или текущую страну без отметок."""
    names = sorted(countries, key=str.casefold)
    if not names:
        return None
    selected = set(initial).intersection(names)
    current = next((i for i, name in enumerate(names) if name in selected), 0)
    if len(selected) == 1:
        selected.clear()  # После «Назад» одиночный выбор можно заменить стрелками.
    matches = names
    query = ""
    keys = KeyBindings()

    def header():
        return [("bold", "Выберите страны"), ("", f"   Найдено {len(matches)}"),
                ("fg:ansigreen", f"   Отмечено {len(selected)}\n"),
                ("fg:ansicyan", "Поиск  "), ("bold", query or "начните вводить название")]

    def rows():
        if not matches:
            return [("italic", "  Совпадений нет. Измените поиск или нажмите Esc.")]
        result = []
        for i, name in enumerate(matches):
            marker = "[x]" if name in selected else "[ ]"
            style = "fg:ansigreen" if name in selected else ""
            if i == current:
                style = "bold fg:ansicyan"
            prefix = "> " if i == current else "  "
            result.append((style, ("\n" if i else "") + f"{prefix}{marker} {name}"))
        return result

    @keys.add("up")
    @keys.add("down")
    def move(event):
        nonlocal current
        if matches:
            step = 1 if event.key_sequence[0].key == Keys.Down else -1
            current = (current + step) % len(matches)

    @keys.add(" ")
    def toggle(event):
        if matches:
            selected.symmetric_difference_update([matches[current]])

    @keys.add("enter")
    def accept(event):
        if selected:
            event.app.exit(result=[name for name in names if name in selected])
        elif matches:
            event.app.exit(result=[matches[current]])

    @keys.add("c-c", eager=True)
    @keys.add("c-d", eager=True)
    def cancel(event):
        event.app.exit()

    @keys.add("<any>")
    @keys.add("backspace")
    @keys.add("escape", eager=True)
    def search(event):
        nonlocal query, current, matches
        key = event.key_sequence[0].key
        if key == Keys.Escape:
            if not query:
                return event.app.exit()
            query = ""
        elif key == Keys.Backspace:
            query = query[:-1]
        elif event.data.isprintable():
            query += event.data
        else:
            return
        pattern = query.casefold()
        matches = [name for name in names if pattern in name.casefold()]
        current = 0

    choices = FormattedTextControl(rows, focusable=True, show_cursor=False,
                                   get_cursor_position=lambda: Point(x=0, y=current))
    hint = ("↑/↓ листать   Пробел отметить   Enter продолжить\n"
            "Backspace стереть   Esc сбросить поиск или выйти   Ctrl+C выход")
    body = HSplit([
        Window(FormattedTextControl(header), height=2),
        Window(choices, height=Dimension(min=1, max=13), dont_extend_height=True),
        Window(FormattedTextControl(hint), height=2, style="dim"),
    ])
    return Application(layout=Layout(body, choices), key_bindings=keys, erase_when_done=True).run()


def choose_action(countries, resumable, saved):
    """Предложить одно действие для выбора с учётом доступных файлов и прогресса."""
    count = len(countries)
    pending = len(resumable.intersection(countries))
    existing = len(saved.intersection(countries))
    title = ", ".join(countries) if count <= 3 else f"Выбрано стран — {count}"
    resume_note = f"  (заново для {count - pending} без прогресса)" if 0 < pending < count else ""
    update_note = f"  (заново для {count - existing} без файла)" if 0 < existing < count else ""
    check_note = f"  (только {existing} из {count})" if 0 < existing < count else ""
    choices = [
        questionary.Choice("Собрать заново", "new"),
        questionary.Choice("Продолжить предыдущий сбор" + resume_note, "resume",
                           disabled=None if pending else "нет сохранённого прогресса"),
        questionary.Choice("Обновить существующий плейлист" + update_note, "update",
                           disabled=None if existing else "нет плейлистов"),
        questionary.Choice("Проверить сохранённые потоки" + check_note, "check",
                           disabled=None if existing else "нет плейлистов"),
        questionary.Choice("Назад", "back"),
    ]
    return questionary.select(
        title, choices, default="resume" if pending else "new", pointer=">",
        instruction="(↑/↓ выбрать, Enter подтвердить, Ctrl+C выйти)",
        use_jk_keys=False, use_emacs_keys=False,
    ).ask(kbi_msg="Выбор отменён.")
