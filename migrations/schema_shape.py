"""Shared exact SQLite table-shape normalization for formal migrations."""
import re


def normalize_schema_sql(sql):
    # SQL layout is insignificant; literal contents and their case are not.
    pieces=re.split(r"('(?:''|[^'])*')",sql)
    for index in range(0,len(pieces),2):
        piece=re.sub(r'\bIF\s+NOT\s+EXISTS\b','',pieces[index],flags=re.IGNORECASE)
        pieces[index]=re.sub(r'[\s"`\[\];]+','',piece).lower()
    return ''.join(pieces)


def table_schema(connection,name):
    row=connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone()
    return normalize_schema_sql(row[0]) if row else None


