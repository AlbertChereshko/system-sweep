"""Что показывает окно, без GTK: результат проверки и тексты. Модуль только читает."""

from dataclasses import dataclass, field

from .cleaner import CLEANABLE, build_plan, mount_points
from .scanner import SAFE, VIEW, reclaimable, run, scan
from .text import SHOWN, human, printable

NOTIFY_OVER = 2 * 1024**3  # уведомлять, если можно освободить больше


@dataclass
class Snapshot:
    items: list
    steps: dict = field(default_factory=dict)    # пункт -> Step, только то, что есть чем чистить
    skipped: dict = field(default_factory=dict)  # название -> почему чистить нечего

    @property
    def total(self):
        return reclaimable(self.items)

    def rows(self):
        """Пункты, которые можно отметить, в порядке сканера."""
        return [item for item in self.items if item.kind == SAFE]

    def view_only(self):
        return [item for item in self.items if item.kind == VIEW]

    def default_checked(self, skip=()):
        """Что отмечено само; skip: пункты, которые пользователь раз за разом снимает."""
        return {item.key for item in self.rows()
                if item.checked and item.key in self.steps and item.key not in skip}

    def selected_size(self, keys):
        return sum(step.size for key, step in self.steps.items() if key in keys)


def take(paths, runner=run, mounts=mount_points):
    """Проверка: размеры и список того, что чистилось бы. Ничего не удаляет."""
    items = scan(paths, runner)
    keys = [item.key for item in items if item.key in CLEANABLE and not item.error]
    steps, skipped = build_plan(keys, paths, runner, mounts)
    reasons = {}
    for title, reason in skipped:
        reasons[title] = "; ".join(filter(None, [reasons.get(title), printable(reason)]))
    return Snapshot(items, {step.key: step for step in steps}, reasons)


def should_notify(snapshot, limit=NOTIFY_OVER):
    return snapshot.total > limit


def notification_text(snapshot):
    return f"Можно освободить {human(snapshot.total)}"


def targets_text(step):
    """Полный список того, что будет удалено в пункте."""
    lines = [printable(target) for target in step.targets]
    if step.action:
        lines.insert(0, f"действие: {step.action}")
    return "\n".join(lines)


def result_text(results, log_path):
    lines = []
    for result in results:
        lines.append(f"{result.title}: освобождено {human(result.freed)}")
        for label, notes in (("оставлено", result.skipped), ("ошибка", result.errors)):
            lines += [f"  {label}: {printable(note)}" for note in notes[:SHOWN]]
            if len(notes) > SHOWN:
                lines.append(f"  … и ещё {len(notes) - SHOWN} в журнале")
    lines += [f"  вернуть: {result.restore}" for result in results if result.restore]
    lines += ["", f"Всего освобождено: {human(sum(r.freed for r in results))}",
              f"Журнал: {log_path}"]
    return "\n".join(lines)
