"""Loopback worker for the optional Persona-bound rotating behavior model.

This process owns the torch dependency and checkpoint memory.  It has no QQ,
NapCat, database, filesystem-write, tool-dispatch, or network-client ability;
the only interface is an authenticated loopback HTTP endpoint.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as functional


SPECIAL = ["<PAD>", "<UNK>", "<BOS>", "<EOS>", "<GROUP>", "<USER>",
           "<U_SELF>", "<U_OTHER>", "<NAME>", "</NAME>", "<TEXT>",
           "<EOT>", "<REPLY>", "<EOF>", "<DECIDE>"]
MAX_REQUEST_BYTES = 4 * 1024 * 1024


def _first_reply_soft_reference(
        logits: torch.Tensor, tokens: list[str], eof_id: int,
) -> tuple[float, int, float]:
    """Extract finite first-token EOF/text references for downstream prompts.

    The values are observations only.  In particular, this helper never masks
    logits and never changes the generation path.  A malformed/all-nonfinite
    distribution degrades to a deterministic zero-confidence reference.
    """
    vector = logits[0].float() if logits.ndim > 1 else logits.float()
    text_ids = [index for index, token in enumerate(tokens)
                if len(str(token)) == 1 and str(token).strip()]
    if not text_ids:
        text_ids = [index for index, token in enumerate(tokens)
                    if index != eof_id and str(token).strip()]
    if not text_ids:
        text_ids = [0]
    finite = torch.isfinite(vector)
    if not bool(finite.any()):
        return 0.0, int(text_ids[0]), 0.0
    safe = torch.where(finite, vector, torch.full_like(vector, -torch.inf))
    probabilities = torch.softmax(safe, dim=-1)
    eof_probability = float(probabilities[eof_id].item()) if 0 <= eof_id < vector.numel() else 0.0
    candidate_ids = torch.tensor(text_ids, dtype=torch.long, device=vector.device)
    candidate_probs = probabilities.index_select(0, candidate_ids)
    reference_offset = int(torch.argmax(candidate_probs).item())
    reference_id = int(candidate_ids[reference_offset].item())
    reference_probability = float(candidate_probs[reference_offset].item())
    return eof_probability, reference_id, reference_probability


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


class Codec:
    def __init__(self, vocab: dict[str, Any]) -> None:
        self.tokens = list(vocab["tokens"])
        self.ids = {token: index for index, token in enumerate(self.tokens)}
        self.user_index = dict(vocab["user_index"])
        self.special = {token: self.ids[token] for token in SPECIAL}
        self.char_ids = {token: index for index, token in enumerate(self.tokens)
                         if len(token) == 1}

    def user_token(self, user: str) -> int:
        index = self.user_index.get(user)
        if index is None:
            return self.special["<U_OTHER>"]
        return self.ids[f"<USER_{int(index):04d}>"]

    def text(self, value: str) -> list[int]:
        return [self.char_ids.get(character, self.special["<UNK>"])
                for character in value]

    def training_history_record(self, item: dict[str, Any], self_user: str) -> list[int]:
        # build_rotating_pairs.py staged the field as ``grp`` while Codec.record
        # read ``group``.  The resulting fine-tune history therefore used the
        # generic group marker.  Preserve that actual checkpoint contract.
        user = self_user if item.get("speaker_is_self") is True else str(
            item.get("speaker_user") or "")
        # The rotating staging audit found every training ``name`` field empty.
        # Runtime display names would shift the decision position out of the
        # checkpoint's actual input distribution, so compatibility v1 omits it.
        name = ""
        text = str(item.get("text") or "")[:2000]
        return ([self.special["<GROUP>"], self.user_token(user), self.special["<NAME>"]]
                + self.text(name) + [self.special["</NAME>"], self.special["<TEXT>"]]
                + self.text(text) + [self.special["<EOT>"]])


class LongContextCodec:
    """Runtime projection matching ``build_long_context_dataset.LongCodec``."""

    def __init__(self, vocab: dict[str, Any]) -> None:
        self.tokens = list(vocab["tokens"])
        self.ids = {token: index for index, token in enumerate(self.tokens)}
        self.user_index = {str(key): int(value) for key, value in
                           (vocab.get("user_index") or {}).items()}
        self.group_index = {str(key): int(value) for key, value in
                            (vocab.get("group_index") or {}).items()}
        self.msg_type_index = {str(key): int(value) for key, value in
                               (vocab.get("msg_type_index") or {}).items()}
        self.sub_type_index = {str(key): int(value) for key, value in
                              (vocab.get("sub_type_index") or {}).items()}
        self.char_ids = {token: index for index, token in enumerate(self.tokens)
                         if len(token) == 1}
        for required in ("<U_SELF>", "<U_OTHER>", "<DECIDE>", "<REPLY>",
                         "<EOF>", "<EOT>", "<TEXT>", "<UNK>"):
            if required not in self.ids:
                raise RuntimeError(f"long-context vocabulary lacks {required}")

    def user_token(self, user: str) -> int:
        index = self.user_index.get(str(user or ""))
        token = f"<USER_{index:05d}>" if index is not None else "<U_OTHER>"
        return self.ids.get(token, self.ids["<U_OTHER>"])

    def speaker_feature(self, item: dict[str, Any]) -> tuple[str, str]:
        speaker = str(item.get("speaker_user") or "")
        if item.get("speaker_is_self") is True:
            return speaker, "persona_bound_self"
        if (speaker in self.user_index or item.get("speaker_feature_explicit") is True
                or (speaker and not (speaker.isascii() and speaker.isdigit()))):
            return speaker, "explicit_training_key"
        # The source dataset anonymized its nickname feature, not a verified
        # QQ identity. Reuse that feature without changing any real user owner.
        name = str(item.get("speaker_name") or "unknown")
        feature = "user_" + hashlib.sha256(("user:" + name).encode("utf-8")).hexdigest()[:10]
        return feature, "training_nickname_feature"

    def group_token(self, group: str) -> int:
        group = str(group or "")
        feature = group if group in self.group_index else "group_" + hashlib.sha256(
            ("group:" + group).encode("utf-8")).hexdigest()[:10]
        index = self.group_index.get(feature)
        token = f"<GROUP_{index:04d}>" if index is not None else "<GROUP>"
        return self.ids.get(token, self.ids["<GROUP>"])

    def text(self, value: str) -> list[int]:
        return [self.char_ids.get(character, self.ids["<UNK>"])
                for character in str(value)]

    def _gap_token(self, gap: float | None) -> int:
        if gap is None:
            token = "<GAP_UNKNOWN>"
        elif gap < 5:
            token = "<GAP_0_5S>"
        elif gap < 30:
            token = "<GAP_5_30S>"
        elif gap < 120:
            token = "<GAP_30_120S>"
        elif gap <= 900:
            token = "<GAP_2_15M>"
        else:
            token = "<GAP_15M_PLUS>"
        return self.ids[token]

    @staticmethod
    def _timestamp(item: dict[str, Any]) -> float | None:
        raw = item.get("received_at", item.get("sent_at"))
        if type(raw) in {int, float}:
            return float(raw)
        if isinstance(raw, str) and raw:
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
        return None

    def record(self, item: dict[str, Any], group_id: str,
               gap: float | None) -> tuple[list[int], dict[str, Any]]:
        text = str(item.get("text") or "")[:4000]
        message_type = str(item.get("message_type") or "0")
        sub_type = str(item.get("sub_type") or "0")
        msg_index = self.msg_type_index.get(message_type)
        sub_index = self.sub_type_index.get(f"{message_type}:{sub_type}")
        msg_token = (f"<MSGTYPE_{msg_index:03d}>" if msg_index is not None
                     else "<MSGTYPE_OTHER>")
        sub_token = (f"<MSGSUB_{sub_index:03d}>" if sub_index is not None
                     else "<MSGSUB_OTHER>")
        reply_to = str(item.get("reply_to") or "")
        quote_token = "<QUOTE_1>" if reply_to else "<QUOTE_NONE>"
        addressed = item.get("addressed_to") if isinstance(item.get("addressed_to"), list) else []
        mention = bool(addressed or "@[USER]" in text)
        mention_token = "<MENTION_TARGET_UNKNOWN>" if mention else "<MENTION_NONE>"
        media_kinds = item.get("media_kinds") if isinstance(item.get("media_kinds"), list) else []
        media_text = " ".join(str(value).lower() for value in media_kinds)
        if "image" in media_text or "表情" in text or "[图片]" in text:
            media_token = "<MEDIA_IMAGE>"
        elif media_kinds or any(marker in text for marker in ("[文件]", "[视频]", "[语音]")):
            media_token = "<MEDIA_FILE>"
        elif "[url]" in text.casefold():
            media_token = "<MEDIA_LINK>"
        else:
            media_token = "<MEDIA_NONE>"
        timestamp = self._timestamp(item)
        try:
            hour = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(
                timezone(timedelta(hours=8))).hour if timestamp is not None else 0
        except (ValueError, OverflowError, OSError):
            hour = 0
        speaker, speaker_basis = self.speaker_feature(item)
        ids = [
            self.group_token(group_id), self.user_token(speaker), self._gap_token(gap),
            self.ids[f"<HOUR_{hour:02d}>"], self.ids[msg_token], self.ids[sub_token],
            self.ids[quote_token], self.ids[mention_token], self.ids[media_token],
            self.ids["<TEXT>"], *self.text(text), self.ids["<EOT>"],
        ]
        metadata = {
            "speaker_source_key": str(item.get("speaker_user") or ""),
            "speaker_feature_key": speaker,
            "speaker_feature_basis": speaker_basis,
            "message_id": str(item.get("message_id") or "")[:160],
            "watermark": item.get("watermark"),
            "received_at": item.get("received_at"),
            "contains_quote": bool(reply_to),
            "contains_mention": mention,
            "contains_media": media_token != "<MEDIA_NONE>",
            "is_self_message": item.get("speaker_is_self") is True,
        }
        return ids, metadata


class CausalSelfAttention(nn.Module):
    def __init__(self, dim: int, heads: int) -> None:
        super().__init__()
        self.qkv = nn.Linear(dim, dim * 3, bias=False)
        self.proj = nn.Linear(dim, dim, bias=False)
        self.heads = heads
        self.dim = dim

    def forward(self, value):
        batch, turns, channels = value.shape
        query, key, data = self.qkv(value).view(
            batch, turns, 3, self.heads, channels // self.heads).unbind(2)
        query, key, data = (item.transpose(1, 2) for item in (query, key, data))
        attended = functional.scaled_dot_product_attention(
            query, key, data, dropout_p=0.0, is_causal=True)
        return self.proj(attended.transpose(1, 2).contiguous().view(
            batch, turns, channels))


class Block(nn.Module):
    def __init__(self, dim: int, heads: int, mlp: int) -> None:
        super().__init__()
        self.first_norm = nn.LayerNorm(dim)
        self.second_norm = nn.LayerNorm(dim)
        self.attention = CausalSelfAttention(dim, heads)
        self.feed_forward = nn.Sequential(
            nn.Linear(dim, mlp), nn.GELU(), nn.Linear(mlp, dim))

    def forward(self, value):
        value = value + self.attention(self.first_norm(value))
        return value + self.feed_forward(self.second_norm(value))


class TinyGPT(nn.Module):
    def __init__(self, vocab_size: int, *, dim: int, layers: int,
                 heads: int, mlp: int, max_seq: int) -> None:
        super().__init__()
        self.token_embedding = nn.Embedding(vocab_size, dim)
        self.position_embedding = nn.Embedding(max_seq, dim)
        self.blocks = nn.ModuleList([Block(dim, heads, mlp) for _ in range(layers)])
        self.norm = nn.LayerNorm(dim)
        self.language_model = nn.Linear(dim, vocab_size, bias=False)
        self.language_model.weight = self.token_embedding.weight
        self.max_seq = max_seq

    def forward(self, token_ids):
        if token_ids.shape[1] > self.max_seq:
            token_ids = token_ids[:, -self.max_seq:]
        positions = torch.arange(token_ids.shape[1], device=token_ids.device)
        value = self.token_embedding(token_ids) + self.position_embedding(positions)[None, :, :]
        for block in self.blocks:
            value = block(value)
        return self.language_model(self.norm(value))


class AdvisorModel:
    def __init__(self, args: argparse.Namespace) -> None:
        checkpoint_path = Path(args.checkpoint).resolve(strict=True)
        vocab_path = Path(args.vocab).resolve(strict=True)
        actual_hash = file_sha256(checkpoint_path)
        actual_vocab_hash = file_sha256(vocab_path)
        expected_hash = str(args.expected_sha256 or "").upper()
        expected_vocab_hash = str(args.expected_vocab_sha256 or "").upper()
        if not expected_hash or actual_hash != expected_hash:
            raise RuntimeError("checkpoint SHA-256 does not match the configured identity")
        if not expected_vocab_hash or actual_vocab_hash != expected_vocab_hash:
            raise RuntimeError("vocabulary SHA-256 does not match the configured identity")
        vocab = json.loads(vocab_path.read_text("utf-8"))
        state = torch.load(checkpoint_path, map_location="cpu", weights_only=False)
        config = state["config"]
        if len(vocab.get("tokens") or []) != int(config["vocab_size"]):
            raise RuntimeError("vocabulary size does not match checkpoint")
        self.codec = Codec(vocab)
        self.model = TinyGPT(
            int(config["vocab_size"]), dim=int(config["dim"]),
            layers=int(config["layers"]), heads=int(config["heads"]),
            mlp=int(config["mlp"]), max_seq=int(config["seq_len"]))
        # The checkpoint uses the original trainer's public state-dict names.
        translated = {}
        replacements = {
            "tok.": "token_embedding.", "pos.": "position_embedding.",
            "lm.": "language_model.", ".n1.": ".first_norm.",
            ".n2.": ".second_norm.", ".attn.": ".attention.",
            ".ff.": ".feed_forward.",
        }
        for key, value in state["model"].items():
            translated_key = key
            for source, destination in replacements.items():
                translated_key = translated_key.replace(source, destination)
            translated[translated_key] = value
        self.model.load_state_dict(translated, strict=True)
        requested_device = str(args.device or "auto").lower()
        if requested_device == "auto":
            requested_device = "cuda" if torch.cuda.is_available() else "cpu"
        if requested_device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("configured CUDA device is unavailable")
        self.device = torch.device(requested_device)
        if self.device.type == "cuda":
            self.model.half()
        self.model.to(self.device).eval()
        self.checkpoint_sha256 = actual_hash
        self.vocab_sha256 = actual_vocab_hash
        self.context_tokens = max(32, min(self.model.max_seq - 4, int(args.context_tokens)))
        self.max_new_tokens = max(1, min(256, int(args.max_new_tokens)))
        self.min_visible_tokens = max(0, min(16, int(args.min_visible_tokens)))
        self.lock = threading.Lock()

    def next_logits(self, token_ids: list[int]) -> torch.Tensor:
        tensor = torch.tensor([token_ids[-self.model.max_seq:]], dtype=torch.long,
                              device=self.device)
        with torch.inference_mode():
            return self.model(tensor)[0, -1].float()

    def advise(self, request: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        self_user = str(request.get("self_user") or "")
        if self_user not in self.codec.user_index:
            raise ValueError("persona self_user is absent from the checkpoint vocabulary")
        timeline = [item for item in request.get("timeline") or [] if isinstance(item, dict)]
        current = request.get("current_message")
        if not isinstance(current, dict):
            raise ValueError("current_message is required")
        timeline = (timeline + [current])[-64:]
        history: list[int] = []
        mapped_human_users: set[str] = set()
        unknown_human_users: set[str] = set()
        for item in timeline:
            if item.get("speaker_is_self") is not True:
                speaker = str(item.get("speaker_user") or "")
                (mapped_human_users if speaker in self.codec.user_index
                 else unknown_human_users).add(speaker)
            history.extend(self.codec.training_history_record(item, self_user))
            history = history[-self.context_tokens:]
        prefix = ([self.codec.special["<U_SELF>"], self.codec.user_token(self_user)]
                  + history + [self.codec.special["<DECIDE>"]])
        with self.lock:
            logits = self.next_logits(prefix)
            reply_id = self.codec.special["<REPLY>"]
            eof_id = self.codec.special["<EOF>"]
            reply_logit = float(logits[reply_id])
            eof_logit = float(logits[eof_id])
            binary = torch.softmax(torch.stack((logits[reply_id], logits[eof_id])), dim=0)
            full = torch.softmax(logits, dim=0)
            global_top_id = int(torch.argmax(logits).item())
            generation = self._forced_reply(prefix)
        scores = {
            "reply_logit_raw": reply_logit,
            "eof_logit_raw": eof_logit,
            "reply_minus_eof_logit": reply_logit - eof_logit,
            "reply_probability_binary": float(binary[0]),
            "eof_probability_binary": float(binary[1]),
            "reply_probability_full_vocab": float(full[reply_id]),
            "eof_probability_full_vocab": float(full[eof_id]),
            "binary_argmax": "REPLY" if reply_logit >= eof_logit else "EOF",
            "global_top_token": self.codec.tokens[global_top_id],
        }
        if not all(math.isfinite(value) for key, value in scores.items()
                   if key not in {"binary_argmax", "global_top_token"}):
            raise RuntimeError("model returned a non-finite decision score")
        return {
            "schema": "afv2.rotating-behavior-result.v1",
            "model_identity": {
                "checkpoint_sha256": self.checkpoint_sha256,
                "vocab_sha256": self.vocab_sha256,
                "format": "rotating-next-turn-v1",
            },
            "decision_scores": scores,
            "forced_reply_generation": generation,
            "input_fidelity": {
                "level": "self_only",
                "persona_self_user_exact": True,
                "history_group_token": "generic_training_compatible",
                "mapped_human_users": len(mapped_human_users),
                "unknown_human_users_collapsed_to_U_OTHER": len(unknown_human_users),
                "speaker_identity_note": (
                    "Only the Persona self identity is guaranteed exact; unmapped live QQ users share U_OTHER."
                ),
            },
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
        }

    def _forced_reply(self, prefix: list[int]) -> dict[str, Any]:
        token_ids = prefix + [self.codec.special["<REPLY>"]]
        generated: list[int] = []
        visible_tokens = 0
        rescued = False
        terminal = {self.codec.special["<EOT>"], self.codec.special["<EOF>"],
                    self.codec.special["<PAD>"]}
        first_logits = self.next_logits(token_ids)
        first_eof_probability, first_reference_token, first_reference_probability = (
            _first_reply_soft_reference(first_logits, self.codec.tokens,
                                        self.codec.special["<EOF>"]))
        for _ in range(self.max_new_tokens):
            logits = first_logits if not generated else self.next_logits(token_ids)
            if visible_tokens < self.min_visible_tokens:
                logits = logits.clone()
                for token in terminal:
                    logits[token] = -torch.inf
                rescued = True
            token = int(torch.argmax(logits).item())
            generated.append(token)
            token_ids.append(token)
            if len(self.codec.tokens[token]) == 1:
                visible_tokens += 1
            if token in terminal or len(self.codec.tokens[token]) != 1:
                break
        text = "".join(self.codec.tokens[token] for token in generated
                       if len(self.codec.tokens[token]) == 1)
        final = self.codec.tokens[generated[-1]] if generated else None
        if text.strip():
            status = "nonempty_forced_rescue" if rescued else "nonempty"
        elif final in {"<EOT>", "<EOF>", "<PAD>"}:
            status = "empty_immediate_terminal"
        else:
            status = "empty_nontext_special"
        return {
            "method": ("forced_REPLY_with_min_visible_token_rescue" if rescued
                       else "forced_REPLY_greedy"),
            "forced_rescue": rescued,
            "min_visible_tokens": self.min_visible_tokens,
            "generation_status": status,
            "text": text,
            "nonempty": bool(text.strip()),
            "terminal_token": final if final and len(final) != 1 else None,
            "generated_tokens": len(generated),
            "first_token_eof_probability": first_eof_probability,
            "first_token_non_eof_reference": first_reference_token,
            "first_token_non_eof_reference_text": self.codec.tokens[first_reference_token],
            "first_token_non_eof_reference_probability": first_reference_probability,
        }


def _load_long_context_module(path: Path, expected_sha256: str):
    actual = file_sha256(path)
    if not expected_sha256 or actual != expected_sha256.upper():
        raise RuntimeError("long-context model source SHA-256 does not match identity")
    name = "afv2_optional_long_context_model"
    specification = importlib.util.spec_from_file_location(name, path)
    if specification is None or specification.loader is None:
        raise RuntimeError("long-context model source cannot be imported")
    module = importlib.util.module_from_spec(specification)
    sys.modules[name] = module
    specification.loader.exec_module(module)
    return module, actual


class TargetedAdvisorModel:
    """Optional 32K targeted-checkpoint advisor with scoped shared KV caches."""

    def __init__(self, args: argparse.Namespace) -> None:
        checkpoint_path = Path(args.checkpoint).resolve(strict=True)
        vocab_path = Path(args.vocab).resolve(strict=True)
        model_path = Path(args.long_context_model).resolve(strict=True)
        actual_hash = file_sha256(checkpoint_path)
        actual_vocab_hash = file_sha256(vocab_path)
        if actual_hash != str(args.expected_sha256 or "").upper():
            raise RuntimeError("checkpoint SHA-256 does not match the configured identity")
        if actual_vocab_hash != str(args.expected_vocab_sha256 or "").upper():
            raise RuntimeError("vocabulary SHA-256 does not match the configured identity")
        self.long_context, self.model_source_sha256 = _load_long_context_module(
            model_path, str(args.expected_long_context_model_sha256 or ""))
        vocab = json.loads(vocab_path.read_text("utf-8"))
        checkpoint = torch.load(checkpoint_path, map_location="cpu", weights_only=False)
        metadata = checkpoint.get("participation_training")
        self.participation_training = dict(metadata) if isinstance(metadata, dict) else None
        state = checkpoint.get("model", checkpoint)
        if not isinstance(state, dict) or "tok.weight" not in state:
            raise RuntimeError("targeted checkpoint has no model state")
        identity = checkpoint.get("identity") or {}
        source = identity.get("source") or {}
        config = (checkpoint.get("config") or source.get("old_checkpoint_config")
                  or identity.get("old_checkpoint_config") or {})
        layer_ids = {int(key.split(".")[1]) for key in state
                     if key.startswith("blocks.") and key.split(".")[1].isdigit()}
        architecture = {
            "vocab_size": int(state["tok.weight"].shape[0]),
            "dim": int(config.get("dim", state["tok.weight"].shape[1])),
            "layers": int(config.get("layers", max(layer_ids) + 1)),
            "heads": int(config.get("heads", args.heads)),
            "mlp": int(config.get("mlp", state["blocks.0.ff.0.weight"].shape[0])),
        }
        if architecture["vocab_size"] != len(vocab.get("tokens") or []):
            raise RuntimeError("long-context vocabulary size does not match checkpoint")
        max_seq = int(args.max_seq)
        history_budget = min(int(args.context_tokens), max_seq - 4)
        self.model = self.long_context.TinyGPTLongContext(
            **architecture, max_seq=max_seq, history_budget=history_budget)
        self.model.load_tinygpt_state_dict({"model": state})
        requested_device = str(args.device or "auto").lower()
        if requested_device == "auto":
            requested_device = "cuda" if torch.cuda.is_available() else "cpu"
        if requested_device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("configured CUDA device is unavailable")
        self.device = torch.device(requested_device)
        if self.device.type == "cuda":
            self.model.half()
        self.model.to(self.device).eval()
        del checkpoint, state
        self.codec = LongContextCodec(vocab)
        self.checkpoint_sha256 = actual_hash
        self.vocab_sha256 = actual_vocab_hash
        self.context_tokens = history_budget
        self.max_new_tokens = max(1, min(256, int(args.max_new_tokens)))
        self.min_visible_tokens = max(0, min(16, int(args.min_visible_tokens)))
        self.model_version = ":".join((actual_hash, actual_vocab_hash,
                                       self.model_source_sha256))
        self.policy = self.long_context.DynamicKVPolicy(
            recent_tokens=int(args.recent_cache_tokens),
            warm_tokens=int(args.warm_cache_tokens))
        self.cache_pool = self.long_context.GroupKVCachePool(
            total_gpu_budget_bytes=int(args.total_gpu_cache_budget_bytes),
            non_cache_reserve_bytes=int(args.non_cache_reserve_bytes),
            per_group_target_bytes=int(args.per_group_cache_target_bytes),
            per_group_limit_bytes=int(args.per_group_cache_limit_bytes),
            max_gpu_resident_groups=max(1, int(
                getattr(args, "max_gpu_resident_groups", 2))),
            policy=self.policy)
        self.max_gpu_resident_groups = self.cache_pool.max_gpu_resident_groups
        self._decision_logits: dict[tuple[tuple[object, ...], str], torch.Tensor] = {}
        self._base_fingerprints: dict[tuple[object, ...], str] = {}
        self.lock = threading.Lock()

    def _history(self, request: dict[str, Any]) -> tuple[list[int], tuple[Any, ...], dict[str, int]]:
        group_id = str(request.get("group_id") or "")
        timeline = [item for item in request.get("timeline") or [] if isinstance(item, dict)]
        current = request.get("current_message")
        if not isinstance(current, dict):
            raise ValueError("current_message is required")
        # The model's training contract is ``history_then_self_query``: the
        # just-arrived message is part of history, followed by the candidate
        # Persona identity and ``<DECIDE>``.  Keep it in the targeted path too;
        # omitting it would make EOF/REPLY scores depend only on stale turns.
        items = list(timeline)
        current_id = str(current.get("message_id") or "")
        current_watermark = current.get("watermark")
        already_current = bool(items and (
            (current_id and str(items[-1].get("message_id") or "") == current_id)
            or (current_watermark is not None and
                items[-1].get("watermark") == current_watermark)))
        if request.get("current_in_timeline") is True:
            matches = [i for i, item in enumerate(items)
                       if current_id and str(item.get("message_id") or "") == current_id
                       and item.get("watermark") == current_watermark]
            if len(matches) != 1:
                raise ValueError("refreshed current must occur exactly once")
            index = matches[0]
            if (items[index].get("speaker_user") != current.get("speaker_user")
                    or items[index].get("speaker_is_self") is True):
                raise ValueError("refreshed current sender mismatch")
            items[index] = current
        elif already_current:
            # Late media/text recovery may update the same ingested message.
            # The explicit current payload owns this turn, not its stale copy.
            items[-1] = current
        else:
            items.append(current)
        records: list[tuple[list[int], dict[str, Any]]] = []
        previous_timestamp: float | None = None
        mapped, unknown = set(), set()
        self_token = self.codec.user_token(str(request.get("self_user") or ""))
        for item in items:
            timestamp = self.codec._timestamp(item)
            gap = (None if timestamp is None or previous_timestamp is None
                   else max(0.0, timestamp - previous_timestamp))
            record, metadata = self.codec.record(item, group_id, gap)
            # A nickname feature is not a self identity. Keep the focal token
            # exclusive to source-attributed self, including explicit-map collisions.
            collision = (not metadata.get("is_self_message")
                         and self_token != self.codec.ids["<U_OTHER>"]
                         and record[1] == self_token)
            metadata["external_self_feature_collision"] = collision
            if collision:
                record[1] = self.codec.ids["<U_OTHER>"]
            records.append((record, metadata))
            if timestamp is not None:
                previous_timestamp = timestamp
        kept: list[tuple[list[int], dict[str, Any]]] = []
        count = 0
        cropped_records = cropped_text_tokens = 0
        for record in reversed(records):
            if kept and count + len(record[0]) > self.context_tokens:
                break
            if len(record[0]) > self.context_tokens:
                # LongCodec records have ten structural prefix tokens and EOT.
                # Crop only text: a raw suffix loses speaker/time/media meaning.
                if self.context_tokens < 11:
                    raise ValueError("context budget cannot retain one structured record")
                prefix, text, ending = record[0][:10], record[0][10:-1], record[0][-1:]
                text_budget = self.context_tokens - 11
                retained = text[-text_budget:] if text_budget else []
                cropped_records += 1
                cropped_text_tokens += len(text) - len(retained)
                record = (prefix + retained + ending, record[1])
            kept.append(record)
            count += len(record[0])
        kept.reverse()
        if request.get("current_in_timeline") is True and not any(
                str(metadata.get("message_id") or "") == current_id
                and metadata.get("watermark") == current_watermark for _, metadata in kept):
            raise ValueError("refreshed current fell outside context budget")
        token_ids: list[int] = []
        specs = []
        nickname_users = set()
        feature_sources: dict[str, set[str]] = {}
        for ordinal, (record, metadata) in enumerate(kept):
            if not metadata.get("is_self_message"):
                source = metadata["speaker_source_key"]
                feature = metadata["speaker_feature_key"]
                (mapped if record[1] != self.codec.ids["<U_OTHER>"] else unknown).add(source)
                if metadata["speaker_feature_basis"] == "training_nickname_feature":
                    nickname_users.add(source)
                    feature_sources.setdefault(feature, set()).add(source)
            start = len(token_ids)
            token_ids.extend(record)
            end = len(token_ids)
            protected = any(bool(metadata.get(key)) for key in
                            ("contains_quote", "contains_mention", "contains_media",
                             "is_self_message"))
            specs.append(self.long_context.KVBlockSpec(
                f"live:{ordinal}:{metadata.get('watermark')}:{metadata.get('message_id')}",
                start, end, protected=protected, rebuild_metadata=metadata))
        return token_ids, tuple(specs), {
            "mapped_human_users": len(mapped),
            "unknown_human_users_collapsed_to_U_OTHER": len(unknown),
            "self_history_present": any(metadata.get("is_self_message") is True for _, metadata in kept),
            "training_nickname_feature_users": len(nickname_users),
            "nickname_feature_collisions": sum(len(sources) > 1 for sources in feature_sources.values()),
            "external_self_feature_collision_users": len({
                metadata["speaker_source_key"] for _, metadata in kept
                if metadata.get("external_self_feature_collision")}),
            "nickname_identity_verified": False,
            "group_feature_mapped": self.codec.group_token(group_id) != self.codec.ids["<GROUP>"],
            "mention_target_encoding": "presence_only_target_unknown",
            # Whole records omitted by this worker budget, not upstream history selection.
            "omitted_history_records": len(records) - len(kept),
            "omitted_history_scope": "worker_received_history_budget",
            "cropped_message_records": cropped_records,
            "cropped_text_tokens": cropped_text_tokens,
            "structural_record_head_preserved": True,
        }

    @staticmethod
    def _scope(request: dict[str, Any]) -> tuple[str, str, str | int | None]:
        identity = request.get("cache_identity")
        if not isinstance(identity, dict):
            return "", "", None
        return (str(identity.get("group_id") or ""),
                str(identity.get("archive_id") or ""), identity.get("watermark"))

    def _retain_current_snapshot(self, current_key):
        """Under self.lock, retire only recomputable sibling watermark caches."""
        identity = self.cache_pool.group_key(current_key)
        def obsolete(key):
            return key != current_key and self.cache_pool.group_key(key) == identity
        # The SHA-pinned pool keeps CPU-offloaded entries indefinitely. Its
        # watermark entries are derived KV state, never authoritative memory.
        for key in tuple(self.cache_pool._entries):
            if obsolete(key):
                self.cache_pool._entries.pop(key)
        for key in tuple(self._base_fingerprints):
            if obsolete(key):
                self._base_fingerprints.pop(key)
        for key in tuple(self._decision_logits):
            if obsolete(key[0]):
                self._decision_logits.pop(key)

    def advise(self, request: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        self_user = str(request.get("self_user") or "")
        if self_user not in self.codec.user_index:
            raise ValueError("persona self_user is absent from long-context vocabulary")
        group_id, archive_id, watermark = self._scope(request)
        request_group = str(request.get("group_id") or "")
        scoped = bool(group_id and archive_id and watermark is not None
                      and group_id == request_group)
        token_ids, block_specs, fidelity = self._history(request)
        if not token_ids:
            raise ValueError("long-context history is empty")
        input_fingerprint = hashlib.sha256(json.dumps({
            "token_ids": token_ids,
            "blocks": [{"block_id": block.block_id, "protected": block.protected,
                        "metadata": block.rebuild_metadata} for block in block_specs],
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        history = torch.tensor([token_ids], dtype=torch.long, device=self.device)
        suffix = torch.tensor([[
            self.codec.ids["<U_SELF>"], self.codec.user_token(self_user),
            self.codec.ids["<DECIDE>"],
        ]], dtype=torch.long, device=self.device)
        cache_reused = False
        with self.lock, torch.inference_mode():
            base = None
            pool_key = None
            if scoped:
                pool_key = (archive_id, group_id, watermark, self.model_version)
                self._retain_current_snapshot(pool_key)
                # A watermark identifies ingress order, not an immutable view
                # of its recovered content or supplied conversation history.
                if self._base_fingerprints.get(pool_key) == input_fingerprint:
                    base = self.cache_pool.get_base(pool_key)
                cache_reused = base is not None
            if base is None:
                base = self.model.prefill_base(
                    history, cache_dtype="fp16", cache_blocks=block_specs,
                    group_id=(group_id if scoped else request_group or "unscoped"),
                    archive_id=(archive_id if scoped else None), watermark=watermark,
                    version=self.model_version)
                base = self.long_context.retier_context_cache(base, policy=self.policy)
                if scoped:
                    pool_key = self.cache_pool.put_base(base)
                    self._base_fingerprints[pool_key] = input_fingerprint
                    base = self.cache_pool.get_base(pool_key) or base
            decision_key = (pool_key, self_user) if pool_key is not None else None
            branch = (self.cache_pool.get_branch(pool_key, self_user)
                      if pool_key is not None else None)
            cached_logits = (self._decision_logits.get(decision_key)
                             if decision_key is not None else None)
            if branch is None or cached_logits is None:
                logits, branch = self.model.branch_decision(
                    base, suffix, cache_dtype="fp16", self_id=self_user)
                cached_logits = logits.detach().cpu()
                if pool_key is not None:
                    self.cache_pool.put_branch(pool_key, self_user, branch)
                    self._decision_logits[decision_key] = cached_logits
            logits = cached_logits[0].to(self.device).float()
            training = self.participation_training or {}
            participation_only = (
                training.get("objective") == "observed_participation"
                and training.get("population") == "recent_active_noncurrent_speaker"
                and training.get("normative") is False and training.get("calibrated_online") is False
                and type(training.get("window_max_messages")) is int
                and 1 <= training["window_max_messages"] <= 100
                and type(training.get("window_max_seconds")) is int
                and 1 <= training["window_max_seconds"] <= 3600
                and training.get("expression_reference_supported") is not True)
            # Training metadata describes assessed capabilities; it must not
            # suppress the requested forced-REPLY sample or alter its scores.
            reply_id, eof_id = self.codec.ids["<REPLY>"], self.codec.ids["<EOF>"]
            reply_logit, eof_logit = float(logits[reply_id]), float(logits[eof_id])
            binary = torch.softmax(torch.stack((logits[reply_id], logits[eof_id])), dim=0)
            full = torch.softmax(logits, dim=0)
            global_top_id = int(torch.argmax(logits).item())
            scores = {
                "reply_logit_raw": reply_logit,
                "eof_logit_raw": eof_logit,
                "reply_minus_eof_logit": reply_logit - eof_logit,
                "reply_probability_binary": float(binary[0]),
                "eof_probability_binary": float(binary[1]),
                "reply_probability_full_vocab": float(full[reply_id]),
                "eof_probability_full_vocab": float(full[eof_id]),
                "binary_argmax": "REPLY" if reply_logit >= eof_logit else "EOF",
                "global_top_token": self.codec.tokens[global_top_id],
            }
            if not all(math.isfinite(value) for key, value in scores.items()
                       if key not in {"binary_argmax", "global_top_token"}):
                raise RuntimeError("model returned a non-finite decision score")
            try:
                generation = self._forced_reply(branch)
            except Exception as exc:
                generation = {
                    "method": "forced_REPLY_cached_greedy",
                    "generation_status": "unavailable",
                    "finish_reason": "generation_error",
                    "error_type": type(exc).__name__,
                    "text": "", "nonempty": False,
                    "forced_rescue": False,
                    "min_visible_tokens": self.min_visible_tokens,
                    "terminal_token": None, "generated_tokens": 0,
                }
            if participation_only:
                generation["expression_validation"] = "not_expression_validated"
        return {
            "schema": "afv2.rotating-behavior-result.v1",
            "model_identity": {
                "checkpoint_sha256": self.checkpoint_sha256,
                "vocab_sha256": self.vocab_sha256,
                "format": "targeted-long-context-v1",
            },
            "decision_scores": scores,
            "participation_training": self.participation_training,
            "forced_reply_generation": generation,
            "input_fidelity": {
                "level": "attributed_long_context",
                "persona_self_user_exact": True,
                "history_group_token": "exact_or_generic_from_longctx_vocab",
                **fidelity,
                "history_tokens": len(token_ids),
                "self_history_present": fidelity["self_history_present"],
                "message_blocks": len(block_specs),
                "cache_scope": "group_archive_watermark" if scoped else "unscoped_rebuild",
                "cache_reused": cache_reused,
                "cross_group_reuse": False,
            },
            "cache": {
                "total_budget_bytes": self.cache_pool.total_gpu_budget_bytes,
                "per_group_target_bytes": self.cache_pool.per_group_target_bytes,
                "per_group_limit_bytes": self.cache_pool.per_group_limit_bytes,
                "max_gpu_resident_groups": self.max_gpu_resident_groups,
                "resident_group_count": self.cache_pool.gpu_resident_group_count,
                "gpu_resident_group_count": self.cache_pool.gpu_resident_group_count,
                "offloaded_group_count": len(self.cache_pool.offloaded_group_keys()),
                # Keep the compact two-field view for existing diagnostics;
                # identities below include model version for unambiguous cache
                # accounting when a worker is hot-swapped.
                "resident_group_keys": [
                    [str(identity[0]), str(identity[1])]
                    for identity in self.cache_pool.resident_group_keys()
                ],
                "offloaded_group_keys": [
                    [str(identity[0]), str(identity[1])]
                    for identity in self.cache_pool.offloaded_group_keys()
                ],
                "resident_group_identities": [
                    [str(identity[0]), str(identity[1]), str(identity[2])]
                    for identity in self.cache_pool.resident_group_keys()
                ],
                "offloaded_group_identities": [
                    [str(identity[0]), str(identity[1]), str(identity[2])]
                    for identity in self.cache_pool.offloaded_group_keys()
                ],
                "base_gpu_bytes": base.gpu_nbytes,
                "retained_snapshot_count": len(self.cache_pool._entries),
                "retained_fingerprint_count": len(self._base_fingerprints),
                "retained_decision_count": len(self._decision_logits),
            },
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
        }

    def _forced_reply(self, branch) -> dict[str, Any]:
        reply = torch.tensor([[self.codec.ids["<REPLY>"]]], dtype=torch.long,
                             device=self.device)
        logits, generated_branch = self.model.continue_from_branch(
            branch, reply, cache_dtype="fp16")
        first_logits = logits[0].float()
        finite = torch.isfinite(first_logits)
        text_ids = torch.tensor(
            [index for index, token in enumerate(self.codec.tokens)
             if len(token) == 1 and token.strip()], dtype=torch.long,
            device=self.device)
        if finite.any() and text_ids.numel():
            safe = torch.where(finite, first_logits, torch.full_like(first_logits, -torch.inf))
            probs = torch.softmax(safe, dim=-1)
            ref_offset = int(torch.argmax(probs.index_select(0, text_ids)).item())
            first_ref = int(text_ids[ref_offset].item())
            first_eof_probability = float(probs[self.codec.ids["<EOF>"]].item())
            first_ref_probability = float(probs[first_ref].item())
        else:
            first_ref = None
            first_eof_probability = None
            first_ref_probability = None
        generated: list[int] = []
        visible_tokens = 0
        rescued = False
        terminal = {self.codec.ids["<EOT>"], self.codec.ids["<EOF>"],
                    self.codec.ids.get("<PAD>", -1)}
        finish_reason = "capacity"
        for _ in range(self.max_new_tokens):
            next_logits = logits[0].float()
            if not torch.isfinite(next_logits).all():
                finish_reason = "nonfinite_logits"
                break
            if visible_tokens < self.min_visible_tokens:
                # A space or structural token cannot satisfy a visible-text
                # minimum. Keep the original greedy choice once it is met.
                original_token = int(torch.argmax(next_logits).item())
                masked = torch.full_like(next_logits, -torch.inf)
                masked[text_ids] = next_logits[text_ids]
                if not torch.isfinite(masked).any():
                    finish_reason = "no_visible_token"
                    break
                next_logits = masked
                rescued = rescued or int(torch.argmax(next_logits).item()) != original_token
            token = int(torch.argmax(next_logits).item())
            generated.append(token)
            if len(self.codec.tokens[token]) == 1 and self.codec.tokens[token].strip():
                visible_tokens += 1
            if token in terminal or len(self.codec.tokens[token]) != 1:
                finish_reason = {"<EOT>": "eot", "<EOF>": "eof", "<PAD>": "pad"}.get(
                    self.codec.tokens[token], "nontext_special")
                break
            if len(generated) >= self.max_new_tokens:
                break
            value = torch.tensor([[token]], dtype=torch.long, device=self.device)
            logits, generated_branch = self.model.continue_from_branch(
                generated_branch, value, cache_dtype="fp16")
        text = "".join(self.codec.tokens[token] for token in generated
                       if len(self.codec.tokens[token]) == 1)
        final = self.codec.tokens[generated[-1]] if generated else None
        status = ("nonempty_forced_rescue" if text.strip() and rescued else "nonempty"
                  if text.strip() else "empty_immediate_terminal"
                  if final in {"<EOT>", "<EOF>", "<PAD>"} else "empty_nontext_special")
        return {
            "method": ("forced_REPLY_with_min_visible_token_rescue" if rescued
                       else "forced_REPLY_cached_greedy"),
            "forced_rescue": rescued,
            "min_visible_tokens": self.min_visible_tokens,
            "generation_status": status,
            "finish_reason": finish_reason,
            "text": text,
            "nonempty": bool(text.strip()),
            "terminal_token": final if final and len(final) != 1 else None,
            "generated_tokens": len(generated),
            "first_token_eof_probability": first_eof_probability,
            "first_token_non_eof_reference": first_ref,
            "first_token_non_eof_reference_text": (
                self.codec.tokens[first_ref] if first_ref is not None else None),
            "first_token_non_eof_reference_probability": first_ref_probability,
        }


class AdvisorHTTPServer(HTTPServer):
    def __init__(self, address, model: AdvisorModel | TargetedAdvisorModel,
                 token: str) -> None:
        super().__init__(address, AdvisorHandler)
        self.model = model
        self.token = token


class AdvisorHandler(BaseHTTPRequestHandler):
    server: AdvisorHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _write(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in {10053, 10054, 10058}:
                raise
            self.close_connection = True

    def do_GET(self) -> None:
        if self.path != "/health":
            self._write(404, {"error": "not_found"})
            return
        self._write(200, {"status": "ready", "schema": "afv2.rotating-behavior-worker.v1"})

    def do_POST(self) -> None:
        if self.path != "/advise":
            self._write(404, {"error": "not_found"})
            return
        if self.server.token and self.headers.get("Authorization") != "Bearer " + self.server.token:
            self._write(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 2 or length > MAX_REQUEST_BYTES:
                raise ValueError("request size is invalid")
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(request, dict) or request.get("schema") != "afv2.rotating-behavior-request.v1":
                raise ValueError("request schema is invalid")
            result = self.server.model.advise(request)
            status = 200
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            return
        except (ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            status, result = 422, {"error": type(exc).__name__, "message": str(exc)[:240]}
        except Exception as exc:
            status, result = 503, {"error": type(exc).__name__, "message": str(exc)[:240]}
        # Response I/O is outside inference handling: a failed write is never a second 503.
        self._write(status, result)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--host", default="127.0.0.1")
    result.add_argument("--port", type=int, required=True)
    result.add_argument("--checkpoint", required=True)
    result.add_argument("--expected-sha256", required=True)
    result.add_argument("--vocab", required=True)
    result.add_argument("--expected-vocab-sha256", required=True)
    result.add_argument("--checkpoint-format", choices=("legacy", "targeted-long-context"),
                        default="legacy")
    result.add_argument("--long-context-model", default="")
    result.add_argument("--expected-long-context-model-sha256", default="")
    result.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    result.add_argument("--context-tokens", type=int, default=448)
    result.add_argument("--max-seq", type=int, default=32768)
    result.add_argument("--heads", type=int, default=16)
    result.add_argument("--max-new-tokens", type=int, default=64)
    result.add_argument("--min-visible-tokens", type=int, default=0)
    result.add_argument("--recent-cache-tokens", type=int, default=4096)
    result.add_argument("--warm-cache-tokens", type=int, default=8192)
    result.add_argument("--total-gpu-cache-budget-bytes", type=int, default=2 * 1024**3)
    result.add_argument("--non-cache-reserve-bytes", type=int, default=512 * 1024**2)
    result.add_argument("--per-group-cache-target-bytes", type=int, default=768 * 1024**2)
    result.add_argument("--per-group-cache-limit-bytes", type=int, default=1000 * 1024**2)
    result.add_argument("--max-gpu-resident-groups", type=int, default=2)
    return result


def main() -> int:
    args = parser().parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("behavior advisor must bind to loopback")
    model = (TargetedAdvisorModel(args) if args.checkpoint_format == "targeted-long-context"
             else AdvisorModel(args))
    token = os.environ.get("AFV2_ROTATING_BEHAVIOR_ADVISOR_TOKEN", "")
    server = AdvisorHTTPServer((args.host, args.port), model, token)
    print(json.dumps({"status": "ready", "port": args.port,
                      "checkpoint_sha256": model.checkpoint_sha256,
                      "checkpoint_format": args.checkpoint_format,
                      "input_fidelity": ("attributed_long_context"
                                         if args.checkpoint_format == "targeted-long-context"
                                         else "self_only")}), flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
