"""Пул браузеров для JS-рендера (ТЗ §7.2, §15.3, AL-12).

Это инфраструктура: пул не знает про конкретный браузер. Движок подставляется через `BrowserBackend`,
поэтому модуль не импортирует playwright и проверяется на подменных движках.

Правила пула:
- размер от 1 до 5, по умолчанию 2 (потолок ТЗ §7.2);
- каждый рендер идёт в новом изолированном контексте со своим дедлайном; контекст закрывается всегда,
  в том числе при ошибке, таймауте и отмене;
- сбой, таймаут или зависшее закрытие помечают браузер сломанным: он закрывается, следующий рендер
  запускает новый;
- браузер перезапускается после `recycle_after` контекстов, чтобы утечки памяти не накапливались;
- пределы на рендер: время, число подзапросов, байты. Движок обязан их применять, пул проверяет итог;
- без защищённого выхода в сеть (`egress_guarded=False`) пул не рендерит: страница в браузере сама ходит
  в сеть, и проверки адресов SafeHttpClient там не действуют. Сейчас такого выхода в сервисе нет,
  поэтому в обходе js_render остаётся недоступным (`isolated_egress_required`).
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional, Protocol

MAX_POOL_SIZE = 5
DEFAULT_POOL_SIZE = 2
CLOSE_TIMEOUT_S = 5.0


class RenderError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class RenderLimits:
    deadline_s: float = 20.0
    max_subrequests: int = 100
    max_bytes: int = 10 * 1024 * 1024

    def __post_init__(self) -> None:
        if not (0 < self.deadline_s <= 120 and 1 <= self.max_subrequests <= 1000 and 1 <= self.max_bytes <= 100 * 1024 * 1024):
            raise ValueError("invalid render limits")


@dataclass
class RenderedPage:
    url: str
    html: str
    subrequests: int = 0
    bytes_loaded: int = 0
    blocked_requests: int = 0


class BrowserContext(Protocol):
    async def render(self, url: str, limits: RenderLimits) -> RenderedPage: ...
    async def close(self) -> None: ...


class Browser(Protocol):
    async def new_context(self) -> BrowserContext: ...
    async def close(self) -> None: ...


class BrowserBackend(Protocol):
    async def launch(self) -> Browser: ...


@dataclass
class PoolStats:
    renders_ok: int = 0
    renders_failed: Counter = field(default_factory=Counter)
    browsers_launched: int = 0
    browsers_restarted: int = 0
    contexts_opened: int = 0
    contexts_closed: int = 0
    close_failures: int = 0
    peak_busy: int = 0
    busy: int = 0

    @property
    def contexts_leaked(self) -> int:
        return self.contexts_opened - self.contexts_closed


class _Slot:
    def __init__(self) -> None:
        self.browser: Optional[Browser] = None
        self.contexts_served = 0


async def _close_quietly(obj: object, stats: PoolStats, *, count_context: bool) -> None:
    try:
        await asyncio.wait_for(asyncio.shield(obj.close()), CLOSE_TIMEOUT_S)  # type: ignore[attr-defined]
        if count_context:
            stats.contexts_closed += 1
    except BaseException as exc:  # закрытие не должно прятать исходную ошибку или отмену
        stats.close_failures += 1
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise


class BrowserPool:
    def __init__(
        self,
        backend: BrowserBackend,
        *,
        size: int = DEFAULT_POOL_SIZE,
        egress_guarded: bool = False,
        recycle_after: int = 50,
    ) -> None:
        if not 1 <= size <= MAX_POOL_SIZE:
            raise ValueError(f"pool size must be 1..{MAX_POOL_SIZE}")
        if recycle_after < 1:
            raise ValueError("recycle_after must be >= 1")
        self.backend, self.size, self.egress_guarded, self.recycle_after = backend, size, egress_guarded, recycle_after
        self.stats = PoolStats()
        self._free: asyncio.Queue[_Slot] = asyncio.Queue()
        for _ in range(size):
            self._free.put_nowait(_Slot())
        self._slots = list(self._free._queue)  # type: ignore[attr-defined]
        self._closed = False

    async def render(self, url: str, limits: Optional[RenderLimits] = None) -> RenderedPage:
        if self._closed:
            raise RenderError("pool_closed")
        if not self.egress_guarded:
            self.stats.renders_failed["isolated_egress_required"] += 1
            raise RenderError("isolated_egress_required", "браузер без защищённого выхода в сеть не запускается")
        limits = limits or RenderLimits()
        slot = await self._free.get()
        self.stats.busy += 1
        self.stats.peak_busy = max(self.stats.peak_busy, self.stats.busy)
        broken = False
        try:
            return await self._render_in(slot, url, limits)
        except BaseException:
            broken = True
            raise
        finally:
            self.stats.busy -= 1
            if broken or slot.contexts_served >= self.recycle_after:
                await self._drop_browser(slot, restart=broken)
            self._free.put_nowait(slot)

    async def _render_in(self, slot: _Slot, url: str, limits: RenderLimits) -> RenderedPage:
        context: Optional[BrowserContext] = None
        try:
            try:
                if slot.browser is None:
                    slot.browser = await asyncio.wait_for(self.backend.launch(), limits.deadline_s)
                    slot.contexts_served = 0
                    self.stats.browsers_launched += 1
                context = await asyncio.wait_for(slot.browser.new_context(), limits.deadline_s)
                self.stats.contexts_opened += 1
                slot.contexts_served += 1
                page = await asyncio.wait_for(context.render(url, limits), limits.deadline_s)
            except asyncio.TimeoutError:
                self.stats.renders_failed["timeout"] += 1
                raise RenderError("render_timeout") from None
            except RenderError as exc:
                self.stats.renders_failed[exc.code] += 1
                raise
            except asyncio.CancelledError:
                self.stats.renders_failed["cancelled"] += 1
                raise
            except Exception as exc:
                self.stats.renders_failed["browser_error"] += 1
                raise RenderError("browser_error", type(exc).__name__) from exc
            if page.subrequests > limits.max_subrequests:
                self.stats.renders_failed["subrequest_limit"] += 1
                raise RenderError("subrequest_limit")
            if page.bytes_loaded > limits.max_bytes:
                self.stats.renders_failed["bytes_limit"] += 1
                raise RenderError("bytes_limit")
            self.stats.renders_ok += 1
            return page
        finally:
            if context is not None:
                await _close_quietly(context, self.stats, count_context=True)

    async def _drop_browser(self, slot: _Slot, *, restart: bool) -> None:
        browser, slot.browser, slot.contexts_served = slot.browser, None, 0
        if browser is not None:
            await _close_quietly(browser, self.stats, count_context=False)
            if restart:
                self.stats.browsers_restarted += 1

    async def close(self) -> None:
        """Закрывает пул. Занятые рендеры должны завершиться раньше (вызывающий дожидается их сам)."""
        self._closed = True
        for slot in self._slots:
            await self._drop_browser(slot, restart=False)
