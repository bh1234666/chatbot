"""A narrow per-process Basalt dialect port; original provider intent is kept.

No network, model, prompt, tool, JSON-format or budget adaptation is performed
here. Original ModelAdapter remains the provider request and response owner.
"""
from functools import wraps
import inspect


def install_disabled_thinking(model_adapter_class):
    """Augment only the original explicitly disabled per-call intent.

    Install before backend.app is composed or its startup hooks run. This
    changes only the existing static option translator in this process, never
    urllib, shared inference services, the original source or request messages.
    """
    descriptor=inspect.getattr_static(model_adapter_class,'_provider_request_options')
    if not isinstance(descriptor,staticmethod):
        raise RuntimeError('Original provider option translator is not a static method')
    original=descriptor.__func__
    if not getattr(original,'_native009_basalt_disabled_thinking',False):
        @wraps(original)
        def translate(options):
            translated=original(options)
            if isinstance(options,dict) and options.get('thinking')=='disabled':
                # Keep the original DeepSeek-style thinking field as well.
                # The active Basalt OpenAI parser reads this template option.
                translated={**translated,'chat_template_kwargs':{
                    **(translated.get('chat_template_kwargs') or {}),
                    'enable_thinking':False}}
            return translated
        translate._native009_basalt_disabled_thinking=True
        model_adapter_class._provider_request_options=staticmethod(translate)
    return {'name':'basalt-explicit-disabled-thinking-v1',
            'scope':'ModelAdapter._provider_request_options in native009 process only',
            'condition':'original options.thinking == disabled',
            'addition':'chat_template_kwargs.enable_thinking=false',
            'preserved':'original translated fields, messages, tools, response_format, budgets and validation'}
