"""Current authored text, separate from enriched model context.

Ingress retains this projection before appending media errors, quotations and
forwarded content. Retrieval and deterministic request inference share that
source boundary; neither may mistake runtime metadata for a user request.
"""


def qq_corpus_query_text(payload, fallback):
    from .qq_inbound_content import poke_notice
    if poke_notice(payload) is not None:
        return ''  # A native event description is not a person's authored request.
    segments = payload.get("message")
    if not isinstance(segments, list):
        # Legacy string/CQ inputs have no trustworthy typed text boundary.
        return fallback
    return "".join(str(data.get("text") or "")
                   for segment in segments if isinstance(segment, dict) and segment.get("type") == "text"
                   for data in [segment.get("data")] if isinstance(data, dict))


def runtime_authored_text(body):
    projection = body.get("_qq_effective_input") if body.get("channel") == "qq" else None
    if isinstance(projection, dict) and isinstance(projection.get("task_authored_text"), str):
        return projection["task_authored_text"].strip()
    if body.get("channel") == "qq" and isinstance(body.get("corpus_query_text"), str):
        # Empty is meaningful for a pure media/mention message.
        return body["corpus_query_text"].strip()
    return str(body.get("message") or "").strip()


def runtime_corpus_query(body):
    projection = body.get("_qq_effective_input") if body.get("channel") == "qq" else None
    if isinstance(projection, dict) and isinstance(projection.get("authored_query_text"), str):
        return projection["authored_query_text"].strip()
    return runtime_authored_text(body)
