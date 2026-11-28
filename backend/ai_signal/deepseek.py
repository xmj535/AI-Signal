from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum

import httpx

from .analysis_data import as_object, read_json
from .analysis_diagnostics import AnalysisError, AnalysisErrorCode
from .collection_http import Budget, CollectionError, request_bounded
from .deepseek_usage import request_ledger


ENDPOINT = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-flash"
MAX_TOKENS = 4096
MAX_ATTEMPTS = 3
REQUEST_TIMEOUT = 55
TOTAL_TIMEOUT = 180
MAX_RESPONSE_BYTES = 256 * 1024
class DeepSeekErrorCode(StrEnum):
    MISSING_KEY = "deepseek_missing_key"
    CREDENTIAL_STORAGE = "deepseek_credential_storage"
    AUTH_FAILED = "deepseek_auth_failed"
    INSUFFICIENT_BALANCE = "deepseek_insufficient_balance"
    TEMPORARY_FAILURE = "deepseek_temporary_failure"


class DeepSeekError(AnalysisError):
    pass


def retry_delay(headers: httpx.Headers, attempt: int) -> float:
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(0, int(retry_after))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(retry_after)
                return max(0, (retry_at - datetime.now(UTC)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return 2 ** attempt


def request_completion(
    client: httpx.Client, api_key: str, model: str, messages: list[dict], budget: Budget
) -> dict:
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {
        "model": model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "max_tokens": MAX_TOKENS,
        "stream": False,
    }
    ledger = request_ledger.get()
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request_id = None

        def begin():
            nonlocal request_id
            request_id = ledger.begin(model, api_key, check_budget=lambda: budget.timeout(REQUEST_TIMEOUT))

        def finish(outcome, **response):
            if request_id is not None:
                ledger.finish(request_id, outcome, api_key, **response)

        try:
            status, response_headers, body = request_bounded(
                client, "POST", ENDPOINT, budget, max_bytes=MAX_RESPONSE_BYTES,
                headers=headers, json_body=payload, timeout=REQUEST_TIMEOUT, before_send=begin if ledger else None,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as error:
            finish("timeout" if isinstance(error, httpx.TimeoutException) else "network_error")
            reason = "DeepSeek 请求超时" if isinstance(error, httpx.TimeoutException) else "DeepSeek 网络连接失败"
            delay = retry_delay(httpx.Headers(), attempt)
        except httpx.DecodingError as error:
            finish("invalid_response")
            raise AnalysisError(AnalysisErrorCode.INVALID_RESPONSE, "DeepSeek HTTP 响应编码无效") from error
        except httpx.HTTPError as error:
            finish("network_error")
            raise ValueError("DeepSeek 请求失败") from error
        except CollectionError as error:
            finish("invalid_response")
            if budget.remaining() <= 0:
                raise DeepSeekError(DeepSeekErrorCode.TEMPORARY_FAILURE, "DeepSeek 整理总时限已到") from error
            raise AnalysisError(AnalysisErrorCode.INVALID_RESPONSE, str(error)) from error
        else:
            envelope = None
            if status == 200 or ledger:
                try:
                    envelope = read_json(body, "DeepSeek HTTP 响应")
                except ValueError as error:
                    if status == 200:
                        finish("invalid_response", http_status=status)
                        raise AnalysisError(AnalysisErrorCode.INVALID_RESPONSE, str(error)) from error
            finish("response" if status == 200 else "http_error", http_status=status, envelope=envelope)
            if status == 200:
                return envelope
            if status == 401:
                raise DeepSeekError(DeepSeekErrorCode.AUTH_FAILED, "DeepSeek 鉴权失败（HTTP 401）")
            if status == 402:
                raise DeepSeekError(DeepSeekErrorCode.INSUFFICIENT_BALANCE, "DeepSeek 余额不足（HTTP 402）")
            if status not in (408, 429) and not 500 <= status <= 599:
                raise ValueError(f"DeepSeek 请求失败（HTTP {status}）")
            reason = f"DeepSeek 临时错误（HTTP {status}）"
            delay = retry_delay(response_headers, attempt)
        if attempt == MAX_ATTEMPTS:
            raise DeepSeekError(DeepSeekErrorCode.TEMPORARY_FAILURE, f"{reason}，已用完 {MAX_ATTEMPTS} 次尝试")
        if not budget.wait(delay):
            raise DeepSeekError(DeepSeekErrorCode.TEMPORARY_FAILURE, f"{reason}，重试等待超出总时限")
    raise AssertionError("completion retry loop exhausted")


def response_finish_reason(envelope: dict) -> object:
    choices = envelope.get("choices")
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        return choices[0].get("finish_reason")
    return None


def response_content(envelope: dict) -> dict:
    choices = envelope.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("DeepSeek 响应缺少唯一的 completion")
    choice = as_object(choices[0], "DeepSeek completion")
    finish = choice.get("finish_reason")
    if finish == "length":
        raise ValueError("DeepSeek 输出截断（达到 tokens 上限）")
    if finish != "stop":
        raise ValueError("DeepSeek 输出未正常完成")
    content = as_object(choice.get("message"), "DeepSeek 消息").get("content")
    if content is None or (isinstance(content, str) and not content.strip()):
        raise ValueError("DeepSeek 返回空白内容")
    if not isinstance(content, str):
        raise ValueError("DeepSeek 输出内容类型无效")
    return read_json(content, "DeepSeek 输出")
