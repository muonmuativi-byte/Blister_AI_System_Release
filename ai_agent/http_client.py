"""Bounded HTTP calls; unavailable data must never mean a healthy machine."""
import requests

class AIServiceError(RuntimeError):
    def __init__(self, code, message, status_code=503):
        super().__init__(message)
        self.code = code
        self.status_code = status_code

def request_json(method, url, *, timeout, **kwargs):
    try:
        response = requests.request(method, url, timeout=timeout, **kwargs)
        response.raise_for_status()
        data = response.json()
    except requests.Timeout as exc:
        raise AIServiceError("UPSTREAM_TIMEOUT", "Dịch vụ dữ liệu hoặc AI phản hồi quá hạn.", 504) from exc
    except requests.RequestException as exc:
        raise AIServiceError("UPSTREAM_UNAVAILABLE", "Không kết nối được dịch vụ dữ liệu hoặc AI.") from exc
    except ValueError as exc:
        raise AIServiceError("INVALID_RESPONSE", "Dịch vụ trả dữ liệu không hợp lệ.", 502) from exc
    if not isinstance(data, dict):
        raise AIServiceError("INVALID_RESPONSE", "Dịch vụ trả dữ liệu không hợp lệ.", 502)
    return data
