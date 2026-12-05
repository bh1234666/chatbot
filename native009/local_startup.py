"""Install the portable server fixes before composing the Windows application."""

import os
from pathlib import Path

from . import (
    authorization_recovery,
    cache_checkpoint_binding,
    concurrency_runtime,
    context_recovery,
    goal_continuation,
    process_capacity,
    provider_dialect,
    runtime_clock_context,
    settlement_binding,
    tokenizer_binding,
)


def load_application():
    from backend.domain import ModelAdapter

    bindings = Path(__file__).resolve().parent
    source = bindings.parent
    data = Path(os.environ.get("AFV2_DATA_DIR", source / "data")).resolve()
    provider_dialect.install_disabled_thinking(ModelAdapter)
    authorization_recovery.install()
    settlement_binding.install()
    context_recovery.install(bindings, source_root=source, data_dir=data)
    # The original Windows launch proxy and other providers have no Basalt
    # count_tokens route. Use localhost's original Basalt counter only when
    # the operator has explicitly installed and enabled that service.
    if os.environ.get("AFV2_NATIVE009_LOCAL_BASALT_COUNTER") == "1":
        tokenizer_binding.install(bindings)
    cache_checkpoint_binding.install(bindings)
    process_capacity.install()
    goal_continuation.install()
    runtime_clock_context.install()
    concurrency_runtime.install()
    from backend import app as application

    concurrency_runtime.bind(application)
    return application.app
