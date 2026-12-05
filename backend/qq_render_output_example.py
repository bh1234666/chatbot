"""One valid ordered example for the existing R3 protocol, not an approval."""
import json


def output_example():
    anchor = {'record_id': 'input:focus', 'span': '本轮原文连续片段', 'speaker_qq': '123'}
    review = {
        'source_reading': {
            'focus_record_id': 'input:focus', 'requested_proposition': '按原始交流恢复的问题或陈述',
            'topic_qq': None, 'explicit_current_subject': None, 'source_spans': [anchor]},
        'candidate_readings': [{
            'span': '本轮候选连续片段', 'proposition': '此分句在当前交流中的完整含义',
            'claim_scope': 'current_expression', 'subject_qq': None,
            'relation': 'answers_request', 'source_spans': [], 'evidence_status': 'nonfactual',
            'source_entailment': '此处填写该句具体态度及其事实前提的实际核验，不能照抄占位说明'}],
        'speaker_and_target': 'consistent', 'claim_ownership': 'consistent',
        'identity_and_method': 'appropriate', 'no_added_content': True, 'historical_claims': [],
        'prepared_text_sha256': '复制render_binding.prepared_text_sha256',
        'context_sha256': '复制render_binding.context_sha256',
        'delivery_review': {'user_goal': '当前实际交流用途', 'user_next_step': '直接阅读',
                            'appropriate': True, 'reason': '此处填写本轮交付判断'},
    }
    return json.dumps({'schema': 'qq.persona-render.v1', 'attribution_review': review,
                       'status': 'rendered', 'text': '本轮完整正文'},
                      ensure_ascii=False, indent=2)


OUTPUT_GUIDE = (
    '\n输出一个完整JSON对象，不加Markdown围栏或JSON外的文字。仅有四个外层字段，按以下次序写：'
    'schema、attribution_review、status、text（拒绝时最后一个改为reason）。'
    '先完成attribution_review中的source_reading和candidate_readings，再填其余审核字段，最后按审查结果决定status；'
    '不能先接受候选再找依据。所有审核字段，包括delivery_review，均在attribution_review内。'
    '完整关闭attribution_review后再写外层status和text/reason；外层对象只在回复末尾关闭一次。'
    '以下为一个完整合法的rendered结构例子；其中记录ID、来源、判断、哈希、正文都是占位说明，必须据本轮原文填写：\n'
    + output_example() +
    '\n有实质问题时沿用相同外层结构，将status写为needs_preparation，删除外层text，改写外层reason为具体缺口。'
    '拒绝仍需完整source_reading、candidate_readings和两个绑定哈希；缺来源用[]，保留insufficient。'
    '各分句的claim_scope与evidence_status按实际命题选择，不能照抄例子的nonfactual。'
    '若修改正文，在attribution_review内增加覆盖最终稿的rendered_readings；原样通过不重复生成。'
    '审核字段按前述定义，不增添自创字段；不得捏造来源或把协议修复当作内容通过。\n'
)
