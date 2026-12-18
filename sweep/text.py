"""Тексты для людей: размеры, списки путей. Общие для консоли и окна."""

SHOWN = 10  # сколько путей показывать на пункт без полного списка


def human(size):
    for unit in ("Б", "КБ", "МБ"):
        if size < 1024:
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ".replace(".", ",")


def plural(count, one, few, many):
    """«1 файл», «2 файла», «5 файлов»."""
    if count % 100 in range(11, 15):
        return many
    return {1: one, 2: few, 3: few, 4: few}.get(count % 10, many)


def printable(text):
    """Имя файла не должно стирать или подделывать строки списка."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in str(text))


def describe(steps, skipped, full=False):
    lines = []
    for step in steps:
        root = " (пароль)" if step.needs_root else ""
        size = ("≥ " if step.partial else "") + human(step.size)
        lines.append(f"{step.title} [{step.key}]: {size}{root}")
        if step.action:
            lines.append(f"  действие: {step.action}")
        shown = step.targets if full else step.targets[:SHOWN]
        lines += [f"  {printable(target)}" for target in shown]
        if len(step.targets) > len(shown):
            lines.append(f"  … и ещё {len(step.targets) - len(shown)} (все: --full)")
    lines += [f"Пропущено: {title}: {printable(reason)}" for title, reason in skipped]
    lines.append(f"Всего: {human(sum(step.size for step in steps))}")
    return "\n".join(lines)
