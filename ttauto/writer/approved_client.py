"""Single explicitly approved DeepSeek text request; never a default route."""
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from ..queue import topic_review

import requests

from .. import db_guard
from ..spend_budget import reserve_dispatch, snapshot, _amount
from .model_client import ModelBudgetBlocked, ModelSpec, OpenAIChatClient, _api_key_printable_ascii

ENDPOINT = "https://api.deepseek.com/chat/completions"
MODELS = ("deepseek-flash", "deepseek-v4-pro")
PROVIDER = "deepseek"


def marked_file(path):
    p = Path(path).absolute()
    marker = db_guard.marker_path(p)
    if (p.resolve() != p or not p.is_file() or p.stat().st_nlink != 1
            or db_guard.role_of(p) != db_guard.ROLE_TEST
            or marker.is_symlink() or not marker.is_file()):
        raise ValueError("existing explicitly marked isolated database required")
    return p


class ApprovedSingleTaskBudget:
    review_model = None  # One call: mandatory independent review must fail closed.

    def __init__(self, *, path, account, envelope, task_id, revision_id, snapshot_sha256,
                 model, cap_fen, max_tokens, api_key, receipt_dir, approved=False,
                 provider_cap_confirmed=False):
        if approved is not True or provider_cap_confirmed is not True:
            raise ValueError("explicit single-call approval and provider spending limit required")
        if model not in MODELS or not _api_key_printable_ascii(api_key):
            raise ValueError("supported official model and dedicated key required")
        if type(max_tokens) is not int or not 128 <= max_tokens <= 2048:
            raise ValueError("output token limit must be 128..2048")
        if not re.fullmatch(r"r-[0-9a-f]{32}", revision_id) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_sha256):
            raise ValueError("prepared revision and snapshot required")
        self.path = marked_file(path)
        self.account, self.envelope, self.task_id = account, envelope, task_id
        self.revision_id, self.snapshot_sha256 = revision_id, snapshot_sha256
        self.model, self.cap_fen = model, _amount(cap_fen, positive=True)
        self.max_tokens, self._key = max_tokens, api_key
        self.receipt_dir = Path(receipt_dir)
        self._receipt = None
        if self.receipt_dir.resolve() != self.receipt_dir or not self.receipt_dir.is_dir():
            raise ValueError("isolated receipt directory required")
        if snapshot(self.path, account, envelope)["cap_fen"] != self.cap_fen:
            raise ValueError("approved cap differs from envelope")

    def require_scope(self, queue, mode, content_type):
        if mode != "dry_run" or content_type != "micro_post":
            raise ValueError("single micro-post only")
        if marked_file(queue.db_path).samefile(marked_file(self.path)):
            raise ValueError("queue and spending envelope must differ")

    def client_for(self, queue, revision, stage):
        def check():
            self.require_scope(queue, "dry_run", "micro_post")
            task = queue.get_task(self.task_id)
            if (stage != "generate" or revision.task_id != self.task_id
                    or revision.revision_id != self.revision_id
                    or revision.snapshot_sha256 != self.snapshot_sha256
                    or revision.content_type != "micro_post" or task is None
                    or task.status != "SELECTED" or task.source != "cctv_sports"
                    or queue.get_content_revision(self.task_id) != revision
                    or urlsplit(task.source_url or "").scheme != "https"
                    or urlsplit(task.source_url or "").hostname != "sports.cctv.com"):
                raise ValueError("approved selected sports revision differs")
            topic_review.require_pass(queue, task)
        try:
            check()
        except Exception:
            raise ModelBudgetBlocked("approved task revision invalid; no dispatch") from None
        attempt = revision.attempt_id("generate")
        owner = self

        class Session:
            def post(self, url, *, headers, json, timeout):
                if (url != ENDPOINT or headers.get("Authorization") != "Bearer " + owner._key
                        or json.get("model") != owner.model or json.get("max_tokens") != owner.max_tokens
                        or json.get("stream") is not False or json.get("thinking") != {"type": "disabled"}
                        or set(json) - {"model", "messages", "max_tokens", "temperature", "stream",
                                        "thinking", "response_format"}):
                    raise ModelBudgetBlocked("request differs from approved scope")
                messages = json.get("messages")
                if (not isinstance(messages, list) or len(messages) != 2
                        or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                               or not isinstance(m["content"], str) for m in messages)
                        or [m["role"] for m in messages] != ["system", "user"]
                        or sum(len(m["content"].encode("utf-8")) for m in messages) > 65536):
                    raise ModelBudgetBlocked("text request exceeds approved scope")
                try:
                    check()
                    reserve_dispatch(owner.path, owner.account, owner.envelope, attempt,
                                     PROVIDER, owner.cap_fen, authorized=True, single_use=True)
                except Exception:
                    raise ModelBudgetBlocked("single-call budget denied; no dispatch") from None
                with requests.Session() as session:
                    session.trust_env = False
                    session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
                    try:
                        response = session.post(ENDPOINT, headers=headers, json=json, timeout=timeout,
                                                allow_redirects=False, verify=True)
                    except requests.exceptions.Timeout:
                        raise requests.exceptions.Timeout("provider timeout") from None
                    except requests.exceptions.RequestException:
                        raise requests.exceptions.ConnectionError("provider request failed") from None
                owner.record_receipt(response, attempt)
                if not 200 <= response.status_code < 300 or owner._key in response.text:
                    response._content = b""
                return response

        spec = ModelSpec(base_url=ENDPOINT, model=self.model, api_key=self._key, provider=PROVIDER,
                         timeout_seconds=60, max_tokens=self.max_tokens, thinking_type="disabled",
                         source="approved-single-task")
        return OpenAIChatClient(spec, session=Session())

    def record_receipt(self, response, attempt):
        # Receipt is response metadata, NEVER a settlement or proof of actual fees.
        try:
            data = response.json()
        except (ValueError, TypeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        rid = data.get("id")
        rid = rid if isinstance(rid, str) and re.fullmatch(r"[\w.:-]{1,128}", rid) and self._key not in rid else None
        usage = data.get("usage")
        usage = {k: v for k, v in usage.items() if k in
                 ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens",
                  "prompt_cache_miss_tokens") and type(v) is int and v >= 0} if isinstance(usage, dict) else {}
        receipt = dict(schema="model-response-observation-v1", account_id=self.account,
                       envelope_id=self.envelope, attempt_id=attempt, provider=PROVIDER,
                       model=self.model, provider_response_id=rid, usage=usage,
                       http_status=response.status_code, actual_fen=None,
                       provider_billing_verified=False)
        path = self.receipt_dir / (attempt + ".json")
        with path.open("x", encoding="utf-8") as f:
            json.dump(receipt, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        self._receipt = receipt
