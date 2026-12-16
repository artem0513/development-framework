from .deepseek import DeepSeekAdapter
from .deepseek_worker import OPENAI_COMPATIBLE_KEY_VARIABLE, is_allowed_base_url


class OpenAICompatibleAdapter(DeepSeekAdapter):
    name = 'openai-compatible'
    key_variable = OPENAI_COMPATIBLE_KEY_VARIABLE
    default_model = None
    default_base_url = None

    def is_base_url_allowed(self, base_url, config):
        return is_allowed_base_url(base_url)
