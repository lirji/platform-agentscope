"""进程内只保留两个网关别名的健康状态。所有检查和状态变化都在短临界区内完成。"""

from dataclasses import dataclass
from threading import Lock
from time import monotonic
from weakref import ReferenceType, ref


@dataclass
class _State:
    failures: int = 0
    epoch: int = 0
    retry_at: float | None = None
    active: ReferenceType["Route"] | None = None


@dataclass(frozen=True)
class Route:
    """代次防止较早在途请求的结果覆盖新的熔断决定。"""

    model: str
    standby: bool
    epoch: int
    probe: bool


class ModelCircuit:
    """仅在调用开始时选择可用别名。半开时仅放行一个探测请求。"""

    def __init__(self, primary: str, standby: str, threshold: int, recovery: float) -> None:
        self._lock = Lock()
        self._routes = {name: _State() for name in (primary, standby) if name}
        self._primary = primary
        self._threshold = threshold
        self._recovery = recovery

    def select(self) -> Route | None:
        with self._lock:
            now = monotonic()
            for name, state in self._routes.items():
                probe = state.retry_at is not None
                if state.retry_at is not None:
                    if now < state.retry_at or (
                        state.active is not None and state.active() is not None
                    ):
                        continue
                    state.epoch += 1
                route = Route(name, name != self._primary, state.epoch, probe)
                # 放弃未开始迭代的流时不永久占住半开槽位。
                if probe:
                    state.active = ref(route)
                return route
            return None

    def finish(self, route: Route, healthy: bool | None) -> str:
        """取消、预算拒绝和请求错误不证明网关故障或恢复。"""
        with self._lock:
            state = self._routes[route.model]
            if route.epoch != state.epoch:
                return "stale"
            if healthy is None:
                if route.probe:
                    state.active = None
                    state.retry_at = monotonic()
                return "neutral"
            if healthy:
                state.failures = 0
                state.retry_at = None
                state.active = None
                return "recovered" if route.probe else "success"
            state.failures += 1
            if route.probe or state.failures >= self._threshold:
                state.epoch += 1
                state.retry_at = monotonic() + self._recovery
                state.active = None
                return "opened"
            return "failure"
