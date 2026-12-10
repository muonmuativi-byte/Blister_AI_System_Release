from core.settings import OLLAMA_URL, OLLAMA_MODEL, GEMINI_API_KEY, GEMINI_MODEL
DATA_TIMEOUT=(3,5)
OLLAMA_TIMEOUT=(3,90)
GEMINI_TIMEOUT=(3,15)
# Compatibility URLs for external clients only; local agent uses database.service.
ANALYTICS_API='http://127.0.0.1:8000/analytics/all'
LATEST_ALARM_API='http://127.0.0.1:8000/latest-alarm'
MACHINE_STATUS_API='http://127.0.0.1:8000/machine-status'
