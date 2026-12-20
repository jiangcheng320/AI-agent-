"""Budget-bound model client for an isolated, trusted local HTTP fixture only."""
import re
import sqlite3
from pathlib import Path

import requests

from .. import db_guard
from ..spend_budget import reserve_dispatch, _amount
from ..task_identity import task_attempt_id
from .model_client import ModelBudgetBlocked, ModelSpec, OpenAIChatClient

_FIXTURE_KEY = "offline-fixture-key"
_PROVIDER = "offline-loopback"


def _endpoint(value):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/(?:v1/)?chat/completions", value) if isinstance(value, str) else None
    if not match or int(match.group(1)) > 65535:
        raise ValueError("only an explicit loopback fixture endpoint is supported")
    return value


class _BudgetedSession:
    def __init__(self, endpoint, path, account_id, envelope_id, attempt_id, bound_fen, authorized, before_reserve=None):
        self.endpoint = _endpoint(endpoint)
        self.args = path, account_id, envelope_id, attempt_id, _PROVIDER, bound_fen
        self.authorized = authorized
        self.before_reserve = before_reserve

    def post(self, url, *, headers, json, timeout):
        if url != self.endpoint or headers.get("Authorization") != "Bearer " + _FIXTURE_KEY:
            raise ValueError("fixture endpoint or credential changed")
        # No external credentials, inherited proxies, redirect or transport retries.
        with requests.Session() as session:
            session.trust_env = False
            session.mount("http://", requests.adapters.HTTPAdapter(max_retries=0))
            try:
                if self.before_reserve is not None:
                    self.before_reserve()
                reserve_dispatch(*self.args, authorized=self.authorized)
            except (OSError, ValueError, sqlite3.Error):
                raise ModelBudgetBlocked("预算准入未通过，未发送模型请求") from None
            return session.post(self.endpoint, headers={"Authorization": "Bearer " + _FIXTURE_KEY,
                                "Content-Type": "application/json"}, json=json, timeout=timeout,
                                allow_redirects=False)


def build_offline_budgeted_client(*, endpoint, model, path, account_id, envelope_id,
                                  attempt_id, bound_fen, authorized=False, timeout_seconds=5,
                                  max_tokens=128, _before_reserve=None):
    """One durable attempt ID per client, including health probes and retries.

    Use only a trusted isolated local fixture without provider credentials or
    forwarding. This is not a sandbox, a production payment grant, or a
    settlement mechanism. Resolve unknown billing via separate local evidence.
    """
    session = _BudgetedSession(endpoint, path, account_id, envelope_id, attempt_id,
                               bound_fen, authorized, _before_reserve)
    spec = ModelSpec(base_url=session.endpoint, model=model, api_key=_FIXTURE_KEY,
                     provider=_PROVIDER, timeout_seconds=timeout_seconds,
                     max_tokens=max_tokens, source="offline-fixture")
    return OpenAIChatClient(spec, session=session)


def build_offline_task_client(*, task_id, content_type, revision, stage, **options):
    """Select a single stage's budget-bound client; no automatic settlement."""
    return build_offline_budgeted_client(
        attempt_id=task_attempt_id(task_id, content_type, revision, stage), **options)


class OfflineTaskBudget:
    """Explicit injection for one micro-post workflow in marked test databases.

    No environment/config activation, real model credential, payment permission,
    automatic settlement or default publishing-path change.
    """
    def __init__(self, *, endpoint, path, account_id, envelope_id, model, bound_fen,
                 review_model=None, review_bound_fen=None, authorized=False,
                 timeout_seconds=5, max_tokens=1024):
        self.endpoint = _endpoint(endpoint)
        self.path = Path(path).absolute()
        self.account_id, self.envelope_id = account_id, envelope_id
        self.model, self.bound_fen = model, _amount(bound_fen, positive=True)
        if not isinstance(model, str) or not model.strip():
            raise ValueError("fixture model required")
        if review_model is not None:
            if not isinstance(review_model, str) or not review_model.strip() or review_model == model:
                raise ValueError("distinct fixture review model required")
            _amount(review_bound_fen, positive=True)
        elif review_bound_fen is not None:
            raise ValueError("review bound requires review model")
        self.review_model, self.review_bound_fen = review_model, review_bound_fen
        self.authorized = authorized
        self.timeout_seconds, self.max_tokens = timeout_seconds, max_tokens

    def require_scope(self, queue, mode, content_type):
        if self.authorized is not True or mode != "dry_run" or content_type != "micro_post":
            raise ValueError("only explicitly authorized offline micro-post fixtures are supported")
        for path in (queue.db_path, self.path):
            # Require the existing explicit test marker, not environment alone.
            ident = db_guard.identity(path)
            marker = db_guard.marker_path(ident.path)
            if ident.role != db_guard.ROLE_TEST or not marker.is_file() or marker.is_symlink():
                raise ValueError("marked test database required")
        if self.path.samefile(queue.db_path):
            raise ValueError("queue and envelope must be separate databases")

    def client_for(self, queue, revision, stage):
        if stage not in ("generate", "review"):
            raise ValueError("unsupported offline model stage")
        def check():
            try:
                self.require_scope(queue, "dry_run", revision.content_type)
                task = queue.get_task(revision.task_id)
                if (task is None or task.status != "SELECTED"
                        or queue.get_content_revision(revision.task_id) != revision):
                    raise ValueError("task revision is no longer selected/current")
            except Exception:
                raise ModelBudgetBlocked("任务版本或隔离预算条件不再有效，未派发") from None
        check()
        model, bound = ((self.model, self.bound_fen) if stage == "generate"
                        else (self.review_model, self.review_bound_fen))
        if model is None:
            raise ModelBudgetBlocked("复审模型未配置，未派发")
        return build_offline_task_client(task_id=revision.task_id,
            content_type=revision.content_type, revision=revision.revision_id, stage=stage,
            endpoint=self.endpoint, model=model, path=self.path, account_id=self.account_id,
            envelope_id=self.envelope_id, bound_fen=bound, authorized=self.authorized,
            timeout_seconds=self.timeout_seconds, max_tokens=self.max_tokens,
            _before_reserve=check)
