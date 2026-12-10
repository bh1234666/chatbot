"""Optional next reads after a literal miss. No archive contents leave this helper."""
import re


def terms(query):
    """Only use literal fragments typed in the query; no synonyms or inferred facts."""
    found=set()
    for word in re.findall(r'[\u3400-\u9fff]+|[a-zA-Z0-9]+',query):
        if word.isascii():
            if len(word)>1:found.add(word)
        else:
            for size in (2,3,4):
                found.update(word[i:i+size] for i in range(len(word)-size+1))
    return {v for v in found if v!=query}


def matcher(query):
    """One linear scan of each original; prefer the longest attested fragment."""
    fold=str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')
    wanted={part.translate(fold) for part in terms(query)}
    def match(text):
        body=(text or '').partition('\0')[0]
        best=None
        for run in re.finditer(r'[\u3400-\u9fff]+|[a-zA-Z0-9]+',body):
            word=run[0]
            if word.isascii():
                if word.translate(fold) in wanted and (best is None or len(word)>len(best)):best=word
            else:
                for size in (4,3,2):
                    if best is not None and len(best)>=size:break
                    hit=next((word[i:i+size] for i in range(len(word)-size+1) if word[i:i+size] in wanted),None)
                    if hit:
                        best=hit
                        break
        return best
    return match


def next_reads(args):
    """Suggest a few scoped searches, without testing any private text in the background."""
    q=args['query'].strip()
    if not q or '\0' in q or args.get('match_mode')=='number_unit' or 'message_id' in args:
        return {}
    scope={k:v for k,v in args.items() if k in ('sender_qq','since','until','before_watermark','after_watermark','order','limit')}
    browses=[dict(scope,order=order,limit=min(3,scope.get('limit',3))) for order in ('oldest','newest')]
    # Preserve the current exact search. Broader lexical search is opt-in.
    choices=[]
    if terms(q) and args.get('match_mode')!='overlap':
        choices.append(dict(args,query=q,match_mode='overlap',search_part='incoming'))
    choices.extend(browses)
    return {'navigation_after_miss':{'calls':[{'tool_id':'memory.retrieve','arguments':c} for c in choices],
        'scope':'No exact evidence was found on this page. These are optional queries, not archive hits. '
                'Search original speech using literal parts, or sample this same scoped timeline. '
                'Inspect authors, dates and nearby records before using any result.'}}
