"""Read verified corpus timelines as examples, without inferring reply edges."""
import json
import re


def supports_context(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='corpus_messages'").fetchone() is not None


def exact_short_hits(db, query, limit=6, *, strip_rendered_qq_markers=True):
    text = re.sub(r"\[(?:提及QQ|回复消息):[^\]]+\]", "", query) if strip_rendered_qq_markers else query
    text = " ".join(text.split())
    if not 0 < len(text) <= 32:
        return []
    return db.execute(
        "SELECT c.chunk_id,c.title,c.summary,c.confidence FROM corpus_messages m "
        "JOIN chunks c ON c.chunk_id=m.chunk_id WHERE length(m.normalized_text)<=32 "
        "AND m.chunk_id IS NOT NULL AND m.normalized_text=? LIMIT ?", (text, limit)).fetchall()


def contextualize_hits(db, hits):
    results, seen = [], set()
    metadata = db.execute("SELECT value FROM corpus_metadata WHERE key='unattributed_users'").fetchone()
    unattributed = set(json.loads(metadata[0])) if metadata else set()
    for hit in hits:
        anchor = db.execute("SELECT * FROM corpus_messages WHERE chunk_id=?", (hit["chunk_id"],)).fetchone()
        if anchor is None:
            results.append(hit)
            continue
        group, stamp, ordinal = anchor["source_group"], anchor["timestamp"], anchor["source_ordinal"]
        neighbors = []
        for operator, order in [("<", "DESC"), (">", "ASC")]:
            rows = db.execute(
                "SELECT m.*,c.summary FROM corpus_messages m LEFT JOIN chunks c ON c.chunk_id=m.chunk_id "
                "WHERE m.source_group=? AND m.timestamp BETWEEN ? AND ? "
                f"AND (m.timestamp,m.source_ordinal){operator}(?,?) "
                f"ORDER BY m.timestamp {order},m.source_ordinal {order} LIMIT 2",
                (group, stamp - 120, stamp + 120, stamp, ordinal)).fetchall()
            neighbors.extend(rows)
        events = sorted([*neighbors, {**dict(anchor), "summary": hit["summary"]}],
                        key=lambda row: (row["timestamp"], row["source_ordinal"]))
        ambiguous_times = []
        for event_time in sorted({event["timestamp"] for event in events}):
            total = db.execute(
                "SELECT COUNT(*) FROM corpus_messages WHERE source_group=? AND timestamp=?",
                (group, event_time)).fetchone()[0]
            if total > 1:
                shown = sum(event["timestamp"] == event_time for event in events)
                ambiguous_times.append({"offset_seconds": event_time - stamp, "selected_events": shown,
                                        "total_source_events": total, "omitted_events": total - shown})
        identities, lines = {}, []
        for event in events:
            speaker = event["source_user"]
            if speaker not in identities:
                identities[speaker] = chr(ord("A") + len(identities))
            label = "匹配原句" if event["source_ordinal"] == ordinal else "相邻发言"
            text = event["summary"] if event["summary"] is not None else "[非文本事件，内容未知]"
            attribution = "身份缺失（不可与其他发言归为同一人）" if speaker in unattributed else f"昵称别名{identities[speaker]}"
            lines.append(f"{label} · {attribution} · {event['timestamp'] - stamp:+d}s：\n{text}")
        summary = "同群时间邻近片段；相邻发言不保证是回复，同一昵称别名不保证是同一账号。\n" + "\n".join(lines)
        if ambiguous_times:
            timing_note = "；".join(
                f"{item['offset_seconds']:+d}s 原始记录有{item['total_source_events']}条，"
                f"本片段展示{item['selected_events']}条，未展示{item['omitted_events']}条"
                for item in ambiguous_times)
            summary = ("时间精度说明：" + timing_note + "。同一时间的展示顺序不代表先后；"
                       "导出行号只用于定位，不能据此建立连续复读或接话关系。\n" + summary)
        if summary in seen:
            continue
        seen.add(summary)
        results.append({**dict(hit), "title": "脱敏群聊时序片段（非回复配对）", "summary": summary,
                        "time_ordering": {"source_ordinal_is_chronology": False,
                                          "ambiguous_timestamps": ambiguous_times},
                        "context_window": True})
    return results


def literal_query_hits(db, query, limit=6):
    """Preserve an explicitly authored short query before lossy lexical fallback."""
    if not isinstance(query, str) or not 3 <= len(query.strip()) <= 32:
        return []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts_trigram'").fetchone() is None:
        return []
    expression = '"' + query.strip().replace('"', '""') + '"'
    return db.execute(
        "SELECT c.chunk_id,c.title,c.summary,c.confidence FROM chunks_fts_trigram f "
        "JOIN chunks c ON c.chunk_id=f.chunk_id WHERE chunks_fts_trigram MATCH ? "
        "ORDER BY bm25(chunks_fts_trigram) LIMIT ?", (expression, limit)).fetchall()
