import os
from pathlib import Path

from dotenv import dotenv_values


class AgentConfigurationError(RuntimeError):
    pass


def create_chat_model():
    env_file = Path(__file__).resolve().parents[2] / ".env"
    file_values = dotenv_values(env_file, interpolate=False, encoding="utf-8-sig")

    def setting(name: str, default: str | None = None) -> str | None:
        return os.environ.get(name) or file_values.get(name) or default

    base_url = setting("LLM_BASE_URL")
    api_key = setting("LLM_API_KEY")
    model_name = setting("LLM_MODEL")
    auth_scheme = (setting("LLM_AUTH_SCHEME", "bearer") or "").strip().lower()
    if not all((base_url, api_key, model_name)):
        raise AgentConfigurationError("LLM_BASE_URL, LLM_API_KEY, and LLM_MODEL are required.")
    if auth_scheme != "bearer":
        raise AgentConfigurationError("The configured LangChain OpenAI integration requires bearer authentication.")

    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise AgentConfigurationError("Install the project dependencies to enable the LangChain agent.") from exc

    try:
        timeout = float(setting("LLM_TIMEOUT_SECONDS", "45"))
    except (TypeError, ValueError) as exc:
        raise AgentConfigurationError("LLM_TIMEOUT_SECONDS must be numeric.") from exc
    if timeout <= 0:
        raise AgentConfigurationError("LLM_TIMEOUT_SECONDS must be greater than zero.")

    return ChatOpenAI(
        model=model_name,
        api_key=api_key,
        base_url=base_url,
        use_responses_api=True,
        timeout=timeout,
        max_retries=0,
    )
