"""Level UP: бот заходит в игру и раз в 10 минут «нажимает ходьбу» на 2 секунды.

Логика не привязана к сети: ей передаётся объект api движка PyRakBR (BotAPI),
поэтому её можно проверить тестом с подставным api и часами.
"""
import math
import random
import time

WALK_SECONDS = 2.0        # сколько секунд держим движение вперёд
WALK_INTERVAL = 600.0     # каждые 10 минут
FIRST_DELAY = 15.0        # пауза после входа в мир перед первой прогулкой
RETRY_DELAY = 30.0        # если в момент прогулки персонаж не готов (диалог, заморозка…)
WALK_DISTANCE = 25.0      # цель далеко, чтобы за 2 секунды её не достичь; движение прерываем сами
SPAWN_RETRY = 30.0        # как часто повторно выбирать спавн, если меню ещё открыто
KEYS_MODE = "always"      # клавиши во время движения: движок сам нажимает «вперёд» (см. docs/MOVEMENT.md)


class LevelUpWalker:
    def __init__(self, interval=WALK_INTERVAL, walk_seconds=WALK_SECONDS, first_delay=FIRST_DELAY,
                 distance=WALK_DISTANCE, rng=None, clock=time.monotonic, wall=time.time):
        self.interval = interval
        self.walk_seconds = walk_seconds
        self.first_delay = first_delay
        self.distance = distance
        self.rng = rng or random.Random()
        self.clock = clock
        self.wall = wall
        self.walks = 0
        self.last_walk = None   # время последней прогулки (unix)
        self.reset()

    def reset(self):
        """Вызывать при (пере)подключении: таймеры привязаны к сессии."""
        self.next_walk = None
        self.walk_until = None
        self.back_heading = None
        self.spawn_at = None

    @property
    def walking(self):
        return self.walk_until is not None

    def seconds_to_next(self):
        if self.next_walk is None:
            return None
        return max(0.0, self.next_walk - self.clock())

    def snapshot(self):
        left = self.seconds_to_next()
        return {"walks": self.walks, "last_walk": self.last_walk, "walking": self.walking,
                "next_walk_in": None if left is None else round(left)}

    def tick(self, api, in_world, ready, spawn_options=None):
        """Один шаг. Возвращает список заметок для журнала бота."""
        notes = []
        now = self.clock()

        if self.walk_until is not None:
            if now >= self.walk_until:
                self.walk_until = None
                try:
                    api.StopMoveToCoord()
                    notes.append("Level UP: прогулка 2 сек. завершена")
                except Exception as exc:
                    notes.append("Level UP: ошибка остановки движения (" + type(exc).__name__ + ")")
            return notes

        first_spawn = next((v for v in (spawn_options or []) if type(v) is int), None)
        if first_spawn is not None and (self.spawn_at is None or now - self.spawn_at >= SPAWN_RETRY):
            self.spawn_at = now
            try:
                sent = api.select_spawn(first_spawn)
                notes.append(f"Level UP: выбор спавна {first_spawn} " + ("отправлен" if sent else "не отправлен"))
            except Exception as exc:
                notes.append("Level UP: ошибка выбора спавна (" + type(exc).__name__ + ")")
            return notes

        if not in_world:
            self.next_walk = None
            return notes

        if self.next_walk is None:
            self.next_walk = now + self.first_delay
            notes.append(f"Level UP: в игре, первая прогулка через {int(self.first_delay)} сек.")
            return notes
        if now < self.next_walk:
            return notes
        if not ready:
            self.next_walk = now + RETRY_DELAY
            notes.append("Level UP: персонаж не готов к движению, повтор через 30 сек.")
            return notes

        try:
            x, y, z = api.getbotposition()
            heading = self.back_heading
            if heading is None:
                heading = self.rng.uniform(0.0, 2.0 * math.pi)
                back = (heading + math.pi) % (2.0 * math.pi)
            else:
                back = None
            api.MoveToCoord(x + self.distance * math.cos(heading), y + self.distance * math.sin(heading), z,
                            mode="walk", movement_keys_mode=KEYS_MODE, stop_on_dialog=False)
        except Exception as exc:
            self.next_walk = now + RETRY_DELAY
            notes.append("Level UP: не удалось начать движение (" + type(exc).__name__ + "), повтор через 30 сек.")
            return notes

        # Следующая прогулка идёт в обратную сторону, чтобы бот не уходил от точки спавна.
        self.back_heading = back
        self.walk_until = now + self.walk_seconds
        self.next_walk = now + self.interval
        self.walks += 1
        self.last_walk = self.wall()
        notes.append(f"Level UP: прогулка №{self.walks} начата")
        return notes
