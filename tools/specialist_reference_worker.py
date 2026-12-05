"""Authenticated loopback bridge from the specialist reference to the existing advisor contract."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

from rotating_behavior_advisor_worker import AdvisorHTTPServer, file_sha256


def timestamp(item):
    raw = item.get("received_at") or item.get("sent_at")
    if type(raw) in (int, float):
        return float(raw)
    if isinstance(raw, str) and raw:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    raise ValueError("advisor record has no observed timestamp")


def source_key(item, self_user, unknown):
    if item.get("speaker_is_self") is True:
        return self_user
    raw = str(item.get("speaker_user") or "")
    if item.get("speaker_feature_explicit") is True and raw.startswith("user_"):
        return raw
    name = str(item.get("speaker_name") or "").strip()
    if not name:
        return unknown
    return "user_" + hashlib.sha256(("user:" + name).encode("utf-8")).hexdigest()[:10]


def focal_key(self_user, group_id, unknown):
    # The legacy archive feature may be the training UNKNOWN bucket. The
    # authenticated request still binds an explicit focal role; only records
    # marked speaker_is_self by the native account owner receive that role.
    if self_user == unknown:
        return 'live-self:' + hashlib.sha256((group_id + ':' + self_user).encode()).hexdigest()[:20]
    return self_user


def account_key(item,self_user,unknown):
    if item.get('speaker_is_self') is True:return self_user
    raw=str(item.get('speaker_account_id') or item.get('speaker_user') or '')
    if raw and raw!='unknown':
        if item.get('speaker_feature_explicit') is True and raw.startswith('user_'):return raw
        return 'live-user:'+hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]
    return source_key(item,self_user,unknown)


class SpecialistReferenceModel:
    def __init__(self, args):
        self.max_new_tokens = max(1, min(96, args.max_new_tokens))
        self.temperature = float(getattr(args, 'temperature', 0.0))
        self.repetition_penalty = float(getattr(args, 'repetition_penalty', 1.0))
        if not 0 <= self.temperature <= 1.5 or not 1 <= self.repetition_penalty <= 2:
            raise ValueError('generation settings out of range')
        self.checkpoint_sha256 = file_sha256(Path(args.checkpoint))
        self.vocab_sha256 = file_sha256(Path(args.vocab))
        self.protocol_sha256=file_sha256(Path(args.checkpoint).parent/'protocol.json')
        expected_protocol=str(getattr(args,'expected_protocol_sha256','') or '').upper()
        if expected_protocol and self.protocol_sha256!=expected_protocol:raise ValueError('wording protocol hash differs from configuration')
        activity = Path(args.activity)
        if self.checkpoint_sha256 != args.expected_sha256.upper():
            raise ValueError("wording adapter hash differs from configuration")
        if self.vocab_sha256 != args.expected_vocab_sha256.upper():
            raise ValueError("wording token rows hash differs from configuration")
        if file_sha256(activity) != args.expected_activity_sha256.upper():
            raise ValueError("participation head hash differs from configuration")
        root = Path(args.specialist_root).resolve(strict=True)
        if not (root / "hybrid_specialist.py").is_file():
            raise ValueError("specialist runtime source missing")
        sys.path.insert(0, str(root))
        from hybrid_specialist import HybridAdvisor
        from specialist_model import UNKNOWN
        self.unknown = UNKNOWN
        self.inference_backend=str(getattr(args,'inference_backend','nf4'))
        self.advisor = HybridAdvisor(Path(args.checkpoint).parent, activity,inference_backend=self.inference_backend)
        self.native_multiuser = self.advisor.codec.wording_input_format == 'multiuser-native-v1'
        if self.native_multiuser and not expected_protocol:raise ValueError('native task checkpoint requires a pinned protocol hash')

    def advise(self, request):
        started = time.monotonic()
        self_user = str(request.get("self_user") or "").strip()
        group_id = str(request.get("group_id") or "").strip()
        if not self_user or not group_id:
            raise ValueError("explicit self and group binding required")
        model_self = focal_key(self_user, group_id, self.unknown)
        raw = [row for row in request.get("timeline", []) if isinstance(row, dict)]
        current = request.get("current_message")
        if not isinstance(current, dict):
            raise ValueError("current message missing")
        if request.get("current_in_timeline") is not True:
            raw.append(current)
            raw.sort(key=timestamp)
        raw = raw[-30:]
        group_key = (group_id if group_id.startswith("group_") else "group_" +
                     hashlib.sha256(("group:" + group_id).encode("utf-8")).hexdigest()[:10])
        context = []
        native=getattr(self,'native_multiuser',False)
        key_for=account_key if native else source_key
        current_id=str(current.get('message_id') or '')
        bot_identity=str(request.get('bot_identity') or '')
        for index,item in enumerate(raw):
            key = key_for(item, model_self, self.unknown)
            text = str(item.get("text") or "")
            entry={"user": key, "grp": group_key, "text": text,
                            "ts": timestamp(item),
                            "quote_json": '["quoted"]' if item.get("reply_to") else "[]"}
            if native:
                entry.update(name=str(item.get('speaker_name') or ''),
                    record_id=str(item.get('message_id') or f'live:{index}'),
                    reply_to=item.get('reply_to'),
                    addressed_to=[model_self if str(target)==bot_identity and bot_identity else
                        key_for({'speaker_user':target},model_self,self.unknown)
                        for target in (item.get('addressed_to') or [])],
                    is_current=(item is current or (bool(current_id) and str(item.get('message_id') or '')==current_id)))
            context.append(entry)
        if native and not any(r.get('is_current') for r in context):
            raise ValueError('current message missing from native context')
        result = self.advisor.advise({"self_user": model_self, "context": context,
                                      "max_tokens": self.max_new_tokens,
                                      "temperature": self.temperature,
                                      "repetition_penalty": self.repetition_penalty})
        probability = min(1 - 1e-7, max(1e-7, result["participation_probability"]))
        log_odds = math.log(probability / (1 - probability))
        output = result["wording"]
        records = result["wording_records"]
        visible = context[-records:]
        prompt_tokens=result.get('wording_prompt_tokens')
        if prompt_tokens is None:
            encoded = self.advisor.codec.encode({"id": "live", "self_user": model_self,
                                                 "context": visible, "target": ""}, "wording")
            prompt_tokens=len(encoded['prompt'])
        scores = {"reply_logit_raw": log_odds, "eof_logit_raw": 0.0,
                  "reply_minus_eof_logit": log_odds,
                  "reply_probability_binary": probability,
                  "eof_probability_binary": 1 - probability,
                  "reply_probability_full_vocab": probability,
                  "eof_probability_full_vocab": 1 - probability,
                  "binary_argmax": "REPLY" if probability >= .5 else "EOF",
                  "global_top_token": "<REPLY>" if probability >= .5 else "<EOF>"}
        generation = {"method": "nf4_wording_reference_greedy" if self.temperature == 0 else "nf4_wording_reference_sampled",
                      "temperature": self.temperature,
                      "repetition_penalty": self.repetition_penalty,
                      "generation_status": "generated", "text": output["text"],
                      "nonempty": bool(output["text"].strip()),
                      "finish_reason": "eot" if output["stopped"] else "capacity",
                      "terminal_token": getattr(self.advisor.codec,'stop_token','<EOT>') if output["stopped"] else None,
                      "generated_tokens": output["tokens"],
                      "forced_rescue": False, "min_visible_tokens": 0,
                      "expression_validation": "fixed_and_source_disjoint_reference"}
        fidelity = {"level": "attributed_bounded_context",
                    "focal_role_remapped_from_unknown_feature": model_self != self_user,
                    "persona_self_user_exact": True,
                    "history_group_token": "exact_or_generic_from_training_catalog",
                    "mapped_human_users": sum(row["user"] in self.advisor.codec.actor_map
                                              for row in context if row["user"] != model_self),
                    "unknown_human_users_collapsed_to_U_OTHER": 0,
                    "unknown_human_users_collapsed_to_SOURCE_UNKNOWN": sum(
                        row["user"] == self.unknown for row in context),
                    "self_history_present": any(row["user"] == model_self for row in context),
                    "history_tokens": prompt_tokens,
                    "message_blocks": records,
                    "omitted_history_records": len(request.get("timeline", [])) +
                        (0 if request.get("current_in_timeline") is True else 1) - records,
                    "omitted_history_scope": "worker_received_history_budget",
                    "mention_target_encoding": "account_bound_targets_and_reply_ids" if native else "presence_only_target_unknown",
                    "nickname_identity_verified": False,
                    "cache_scope": "request_local", "cache_reused": False,
                    "cross_group_reuse": False}
        return {"schema": "afv2.rotating-behavior-result.v1",
                "model_identity": {"checkpoint_sha256": self.checkpoint_sha256,
                                   "vocab_sha256": self.vocab_sha256,
                                   "protocol_sha256": getattr(self,'protocol_sha256',None),
                                   "format": "specialist-reference-v1"},
                "decision_scores": scores,
                "participation_training": {
                    "objective": "observed_participation",
                    "label_policy": "first_next_distinct_speaker",
                    "window_max_messages": 5, "window_max_seconds": 120,
                    "population": "recent_active_noncurrent_speaker",
                    "normative": False, "calibrated_online": False,
                    "expression_reference_supported": True},
                "forced_reply_generation": generation,
                "input_fidelity": fidelity,
                "latency_ms": round((time.monotonic() - started) * 1000, 3)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--vocab", required=True)
    parser.add_argument("--expected-vocab-sha256", required=True)
    parser.add_argument("--expected-protocol-sha256",default='')
    parser.add_argument("--activity", required=True)
    parser.add_argument("--expected-activity-sha256", required=True)
    parser.add_argument("--specialist-root", required=True)
    parser.add_argument("--max-new-tokens", type=int, default=32)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--repetition-penalty", type=float, default=1.0)
    parser.add_argument('--inference-backend',choices=['nf4','merged-bf16'],default='nf4')
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("advisor worker must bind to loopback")
    model = SpecialistReferenceModel(args)
    token = os.environ.get("AFV2_ROTATING_BEHAVIOR_ADVISOR_TOKEN", "")
    server = AdvisorHTTPServer((args.host, args.port), model, token)
    print(json.dumps({"status": "ready", "port": args.port,
                      "checkpoint_sha256": model.checkpoint_sha256,
                      "checkpoint_format": "specialist-reference",
                      "input_fidelity": "attributed_bounded_context"}), flush=True)
    try:
        server.serve_forever(poll_interval=.25)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
