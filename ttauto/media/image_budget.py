"""Explicit remote image opt-in and atomic process-local estimated attempt caps."""
from decimal import Decimal, InvalidOperation
from threading import RLock

UNIT_COST_YUAN = 0.12
MAX_CALLS_PER_ARTICLE = 2
MAX_CALLS_PER_BATCH = 4
MAX_COST_YUAN = 0.5


def remote_image_allowed(env, *, base, model, expected_base, expected_model):
    if env.get("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED") != "1":
        return False, "未显式授权云端图片费用，禁止调用"
    if base != expected_base or model != expected_model:
        return False, "图片后端或模型不在既有估算价格范围内，禁止调用"
    return True, ""


def _money(value):
    if type(value) not in (int, float):
        raise ValueError("invalid estimated cost")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid estimated cost") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("invalid estimated cost")
    return result


class ImageCallBudget:
    """Attempt cap for one process; not actual billing or a durable monthly limit."""

    def __init__(self, *, max_per_article=MAX_CALLS_PER_ARTICLE,
                 max_per_batch=MAX_CALLS_PER_BATCH, unit_cost=UNIT_COST_YUAN,
                 max_cost=MAX_COST_YUAN):
        if any(type(n) is not int or n < 0 for n in (max_per_article, max_per_batch)):
            raise ValueError("invalid attempt cap")
        self._unit = _money(unit_cost)
        self._cap = _money(max_cost)
        if self._unit <= 0:
            raise ValueError("estimated unit cost must be positive")
        self.max_per_article = max_per_article
        self.max_per_batch = max_per_batch
        self.unit_cost = unit_cost
        self.max_cost = max_cost
        self.batch_calls = 0
        self.article_calls = {}
        self._lock = RLock()

    @property
    def estimated_cost_yuan(self):
        with self._lock:
            return round(float(self.batch_calls * self._unit), 4)

    def check(self, article_id=""):
        with self._lock:
            aid = article_id or "_"
            if self.article_calls.get(aid, 0) >= self.max_per_article:
                return False, "单篇图片调用次数已达上限"
            if self.batch_calls >= self.max_per_batch:
                return False, "全批图片调用次数已达上限"
            if (self.batch_calls + 1) * self._unit > self._cap:
                return False, "预计图片费用将超过全批预算"
            return True, ""

    def reserve(self, article_id=""):
        with self._lock:
            allowed, reason = self.check(article_id)
            if not allowed:
                return False, reason
            aid = article_id or "_"
            self.article_calls[aid] = self.article_calls.get(aid, 0) + 1
            self.batch_calls += 1
            return True, ""

    def consume(self, article_id=""):
        allowed, reason = self.reserve(article_id)
        if not allowed:
            raise ValueError(reason)

    def snapshot(self):
        with self._lock:
            return {"batch_calls": self.batch_calls, "article_calls": dict(self.article_calls),
                    "estimated_cost_yuan": self.estimated_cost_yuan,
                    "max_per_article": self.max_per_article, "max_per_batch": self.max_per_batch,
                    "max_cost_yuan": self.max_cost, "unit_cost_yuan": self.unit_cost,
                    "actual_cost_yuan": None, "scope": "process_local_estimated_attempts"}
