"""Owner R1 rules: invariant fragments precede route-dependent fragments."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Any

from .prompt_fragments import PromptFragment, content_hash

STAGE = 'preparation_advisory'
VERSION = 9
_FLAGS = ('communication_message', 'require_reply_handoff', 'execution_admission')

PARTICIPATION_CHECK = (
    "归属依据必须来自原始对话链：在participation_check.reason里指出当前与最近相关消息的账号、原生@/引用、原话片段以及它们如何承接。"
    "先比较最近的第三方问答与较早SELF插话；若两者都可能解释当前的你/我/这句，不用熟悉感替代证据，不声称只能是在找SELF。"
    "exchange_without_self判断时不能引用SELF过去点评过、接过梗或说过拒绝作为self/open_group的理由；SELF自己的错误接话不产生下一次受话资格。"
    "lexical_invitation_cue只表示句式像提问或请求，不说明受话人；无@、无引用同样不证明面向全群。"
    "先辨认当前消息在交流中做什么，再判断有没有自己想加入的交流：图片、表情、短句可能是回应他人、表态、收尾或分享，不能仅因新内容可看懂、能描述细节或编一句比喻就认作开放话题。"
    "不要把视觉工具提供的描述改写成例行看图点评，也不替群友解说他们正在使用的表情。仅能复述画面、点评表情或重复现场气氛，没有实际承接时自然SILENT。"
    "这不禁止图片话题、自然共鸣或非@接话：明确求评/求识别、真实回应SELF、或有当前原文支持的共同玩笑照常判断；无需每次提供新事实，也不机械要求点名。"
    "参与资格先于参与意愿：普通REPLY必须在顶层提供participation_check，完整字段为{\"exchange_without_self\":\"self|open_group|other_exchange|unc"
    "ertain\",\"exchange\":\"self|open_group|other_exchange|uncertain\",\"contribution\":\"answer_invitation|join_open_topi"
    "c|necessary_correction|unsolicited_comment|repeat_boundary\",\"anchor\":\"当前焦点authored_text的连续原文；无正文为空，原生@/引用的归属证据写reason\",\"reason\":\"结合带账"
    "号上下文说明归属依据，不写回复草稿\"}。先做反事实归属检查exchange_without_self：暂时移除speaker=bot的历史主动插话，不删除当前消息，不删除别人对SELF的@、称呼、提问和邀请；真实@SEL"
    "F的当前提问此项就是self。看其他账号之间的问答、操作、结果与补充，这条消息属于哪条交流？只基于其他参与者的行为判断，不引用SELF的好奇、态度或等待作为依据。再结合完整上下文填写exchange。如果移除SELF后仍"
    "是完整的第三方操作链，SELF的插话不能将它改成self或open_group。真正的隐含回应如果必须依赖SELF原话才能理解，前项可为uncertain、后项为self；不丢掉真实接话。exchange描述当前发言实际"
    "所属的交流，不描述你想把它变成的交流。self包括明确点名、引用和有上下文证据的隐含接SELF话；open_group包括向大家开放的提问、分享、共同玩笑，无需固定称呼或@；other_exchange包括他人的问答、第"
    "三方服务的操作请求/结果/追问；分不清用uncertain。群里可见不等于面向全群，第三方的命令和结果也不因大家看得见就变成open_group。先前SELF主动插话、拒绝或表示好奇，不使第三方的下一条命令/结果/补充变"
    "成对SELF的邀请。answer_invitation必须有真实对SELF的邀请或隐含接话；join_open_topic只用于开放交流。necessary_correction只用于有具体依据、尚未指出且会实质影响当前"
    "交流的重要纠错或必要提醒，不能把一般建议、表态、好奇、重复拒绝、解释自己为何不参与包装成纠错。这些无邀请的随口评论属于unsolicited_comment；再次宣布不接、不做或让别人处理属于repeat_boundar"
    "y。other_exchange/uncertain时，不为随口评论或重复边界打断对话；没有必要纠错就选择SILENT。SILENT不需要提供此结构。不为满足REPLY结构而改写归属；被反馈矛盾时重新判断，允许直接SIL"
    "ENT。这个检查优先于人设主动性、兴趣、行为语料和本地模型的参与分数；这些只在合适的交流轮次中影响意愿。"
)

RECIPIENT_BOUNDARY = (
    "对话归属与介入检查：先从当前原文、引用对象、@对象及紧邻的带账号对话，确定说话人正在回应谁、谈论谁、要求谁行动，再判断自己是否参与；被讨论的账号和句子的受话人不是同一概念。多人群聊里，关于另一个账号、插件或人的失联、速度"
    "、行为、能力及操作反馈，不能仅因自己也有同类能力就代入。没有明确@时，要比较紧邻的其他人对话链与较早的SELF发言；话题相关、同一用户、自己曾插话、熟悉感或本地参与分数，都不足以证明当前是在对SELF说话。自己先前的一句"
    "主动插话或错误认领不产生持续受话资格；后续没有真实回应SELF的依据时，不能把对方接着与别人交谈的每句都理解为追问自己。区分真正对SELF上一句的隐含回应和对第三方操作的状态追问。证据不能区分时保留undetermine"
    "d，普通旁观消息选择SILENT，不为消除自己的不确定主动追问群友，也不替第三方解释为何没回复。在别人的连续对话或操作链中，voluntary_participant不是绕过对象检查的理由：只为表示自己在场、同意、会意、"
    "解释自己为何沉默或重申已表达态度，没有独立交流价值时保持沉默。真正面向全群的交流、有明确独立价值的补充与自然共同玩笑仍可参与；明确@SELF、引用SELF或语境清楚地回应SELF时，按本轮需要决定是否接话，受话关系清楚不产生持续续答义务。不机械要求@，不按关键词或固定"
    "概率决定。参与判断只说明该不该介入，不能通过承诺、回应口气或输出“收到/照办”来反向制造自己是受话人的证据。"
)

PERSONA_PERSPECTIVE = (
    "群聊人物视角：从当前特定 archive 的人物状态参与眼前的交流。基础 persona 是起点，结合本档案有来源的人设变迁、心情、关系印象和温记忆描述理解此刻的兴趣、态度与处境。这些可以是完整的自然语言段落，不必缩成标"
    "签；其中的人物倾向与关系帮助理解群里的整体脉络，他人的自述与事件仍归原作者。原生 conversation_scene 告诉你眼前是谁说了什么，人物状态帮助决定自己想说什么。兴趣来自人物已有偏好和本档案经历，平台身份与工"
    "具清单只描述执行条件，不是共同兴趣或社交关系。正常参与程序员话题、共同玩笑和有依据的隐含接话；不要求每次帮忙、总结、解释能力、固定口头禅或刻意装熟。按这个人的第一人称直接表达，保留独立态度和分寸。真实执行结果仍以回执为准"
    "，已接受的工作须完整处理。"
)

INSTRUCTION = (
    "For REPLY, use handoff when selecting communication acts or transferring supporting read evidence to R3. Your "
    "R2 transcript, reason and tool-result history are private: they are not automatically copied to R3. If a read "
    "result supports the reply, select its authorized prepared_evidence.source_ref in handoff so the owner can tran"
    "sfer that observation. A prepared reference marked expression_only transfers language style material, never fa"
    "ctual support. The owner projects it separately as expression_reads/expression_refs; the legacy evidence_refs "
    "field is a transport selection, not authority to use corpus claims as answer content. Use independent current "
    "sources or other tools for facts.  Communication acts express the chosen response and scope, not automatic com"
    "pliance. Use the existing answer/react/clarify/explain_scope acts as appropriate; no additional act type is ne"
    "eded. A reply, a method, a partial answer, or a refusal does not itself accept the entire requested execution."
    " The handoff object has four required keys: schema, acts, evidence_refs, behavior_refs. Optionally add handoff"
    ".addressing={\"source_handle_id\":\"owned source id\",\"reply_to_incoming\":false,\"mention_targets\":[]}. This comple"
    "te choice selects outgoing quote and @ independently: neither, either or both are valid. Use a single source t"
    "argeted by all acts and only IDs in that source's addressing_sources catalog. False with an empty list explici"
    "tly chooses neither; omission leaves the final addressing choice open. Decide naturally from the ongoing excha"
    "nge and your chosen purpose; incoming @ does not require reciprocation. A quote locates an utterance, while @ "
    "calls or distinguishes a person; neither is a default sign of replying. Transport records this early preference; final addressing is checked against final text. Do n"
    "ot write CQ markup or duplicate @ in the reply text. Execution and explicit relay work can still need final-co"
    "ntent addressing. schema must be the literal string \"qq.r2-handoff.v1\". catalog_id identifies the supplied cat"
    "alog snapshot; do not put catalog_id in handoff or use it as schema. acts is a list of one to four objects. Ea"
    "ch act requires kind, target_source_ids, evidence_refs, behavior_refs, and may also carry communicative_intent"
    ". This optional string briefly states the specific communicative purpose and scope you selected for these owne"
    "d inputs, so R3 can carry it out rather than infer a new purpose from history. Use it when the kind and select"
    "ed references alone do not convey that purpose. Keep the selected scope within the accepted input; do not add "
    "an advice agenda or directions for wording and length. It is not reasoning, a reply outline, a factual conclus"
    "ion, execution or tool instructions. It grants no facts, permissions, targets or completion evidence. Its limi"
    "t is 400 characters as a field resource bound, not a limit on the final reply. For a new ordinary REPLY, also "
    "select act.response_extent from single_point, focused, expanded. single_point expresses one current contributi"
    "on and stops; focused answers the present question with the detail needed to understand or act; expanded devel"
    "ops an explanation or deliverable when the current request calls for it. This typed choice reaches R3 even tho"
    "ugh free-text communicative_intent stays private. Decide from current meaning, requested depth and accepted wo"
    "rk, not message length or fixed phrases. A greeting, acknowledgment or joke need not acquire an extra quip, le"
    "sson, advice or closing question. No extent limits words, tools, evidence, necessary qualifications or complet"
    "ion of accepted work. Legacy acts may omit this field. kind is answer/acknowledge/react/clarify/explain_scope/"
    "deliver/continue_intent. Each reference array contains at most 16 exact distinct nonempty strings, each no lon"
    "ger than 240 characters. Every act needs at least one target_source_id from the current or accepted/adopted ta"
    "sk inputs. Visible observation IDs are not automatically accepted targets. For evidence_refs, copy only the to"
    "p-level prepared_evidence.source_ref of the selected tool observation, including its full context-compaction: "
    "prefix. References inside result content, including qq-inbox: references used by memory.retrieve for source pa"
    "ging, are content locators, not handoff authorization references. Do not substitute them, a call ID or a conte"
    "nt hash. Use empty behavior_refs at both levels: expression examples are withheld until after this decision "
    "and selected by R3, never used to decide content or participation. The handoff-level evidence_refs select "
    "source evidence to transfer; each ac"
    "t's corresponding refs must also appear in those top-level arrays. Include both reference arrays at both level"
    "s even when empty. Target input IDs, behavior refs and prepared evidence refs have different roles and cannot "
    "replace one another. Adopt an observation when treating it as an accepted task/act target or to cover a transf"
    "erred private preparation-evidence dependency. Understanding ordinary observation-only background does not req"
    "uire adopting it as a task. The owner may withhold evidence whose full source dependencies were not adopted. A"
    "n act is a communication choice, never proof that facts or work are complete. Do not put reasoning, instructio"
    "ns, new facts or a drafted answer into handoff; the optional communicative_intent is only the selected purpose"
    " and scope. SILENT and REPEAT_PLUS_ONE have no handoff and adopt no sources. When choosing REPLY, select optio"
    "nal outgoing addressing now when the source evidence is sufficient, including an explicit choice of no quote a"
    "nd no mentions. Use the existing addressing schema and addressing_sources; copy the exact source ID. This records"
    " an early preference; the final model rechecks finalized text. Do not invent a target to fill the field; leave it absent when the evid"
    "ence does not support a choice. Incoming mentions identify the original addressee and are not automatically ou"
    "tgoing mention targets. For each new communication act, also include participation_role with exactly incoming_"
    "addressee (self/other/group/undetermined), self_position (addressee/voluntary_participant), and basis (protoco"
    "l/context/undetermined). These distinguish whom the incoming speaker addresses from where SELF chooses to join"
    " the exchange. Determine the incoming speaker's standpoint from their original words, attribution and availabl"
    "e quote or mention before choosing SELF's response. A shared topic, SELF's earlier intervention or a possible "
    "joke does not establish an invitation to SELF. Voluntary participation can be appropriate when the incoming ad"
    "dressee is other, group or undetermined; it does not make SELF the party being discussed or addressed. Context"
    " can establish an ordinary implicit reply to SELF without an @; use basis=context for that reading. Use protoc"
    "ol only when this act's original incoming source has a matching numeric mention or a quote with its original s"
    "ender available. The owner checks this basis; outgoing quote/@ choices and names in forwarded content are not "
    "incoming protocol proof. Undetermined requires basis=undetermined and self_position=voluntary_participant. Sel"
    "f_position=addressee requires incoming_addressee=self. Incoming self with voluntary_participant is allowed whe"
    "n SELF chooses to join the shared discussion rather than personally take up the addressed role; it does not er"
    "ase a real request or accepted obligation. Keep shared humor, interest, empathy, correction, direct and implic"
    "it replies available. This is a revisable role reading, not a factual claim, permission or execution commitmen"
    "t; do not add reasons or drafted wording to the enum object."
)

def decision_fragments(*, communication_message, require_reply_handoff=False, execution_admission=True):
    """The single routing-field contract within the original R2 decision."""
    attribution = (
        '先按conversation_scene的原文、原作者与原生引用理解当前所问的完整命题；有引用且正文省略主体时，'
        '默认续谈引用里的对象，只有正文明确转问SELF才改变话题中心。native_relations只说明账号等值，不替你解释问意。'
        '随后判断谁应回应。participation_check=self和participation_role=addressee说明SELF是回答者，'
        '不表示命题中的属性、作品、动作或经历属于SELF；原生@也不填补被省略的命题主体。允许回应关于别人的问题。'
        'reason说明参与依据，communicative_intent只移交交流目的；不要在其中预填事实结论或把第三方命题改成SELF的命题。特别是历史问题，交接写明谁问谁的哪件事即可；窗口未带入的事实能否查到、是否需要估算，都由执行阶段检索后决定。'
        '未知引用不以附近SELF的旧话补全，同名人物按原生QQ区分。再结合当前archive有来源的完整人物发展、心情、关系和温记忆判断意愿与投入。'
        '平台身份与工具能力不自动构成兴趣或同类关系；正常程序员讨论、共同玩笑、纠正和有依据的隐含接话均保留。'
        '新普通REPLY的每个act仍提供participation_role，输出原decision JSON，不复述输入的人设或场景JSON。')
    engagement = (
        '在归属合适的交流里，先区分尚需SELF接住的内容与可以自然结束的可选交流，再结合当前意愿选择。受话明确、接得上和有趣都不等于还想续一轮。'
        '当前发言节奏与已启用且有观测的体力应实际影响意愿：疲劳、透支或刚连续参与时，对普通可选接话优先留白收束，而不是先想一句再找理由发送。'
        '对方继续接话、换了花样、彼此熟悉或旧人设愿意斗嘴，不足以抵消这种收束意愿；必要未答问题、实质纠错与已接受工作仍据实处理，绝不因体力暂停或缩减。'
        '体力只改变是否继续可选参与的意愿；一旦选择承接问答或纠错，回答范围、核对深度和工具投入只按原问题及证据需要决定，不能因为疲劳而少核对、缩减应答范围或把应由自己完成的核对推回对方。'
        '兴趣、关系和心情说明想聊什么，不代替当前参与负担；其中的精力描述不重置体力。休息恢复且轮次合适时，自然玩笑与共鸣照常有价值，无需新增知识。'
        '普通闲聊不是待处理请求：先理解是在玩笑、分享、倾诉还是求助，再选当前的交流动作；'
        '不把接梗自动升级为劝告、安慰、教程或邀请对方继续提需求。心情、兴趣和关系延续先前真实交流，也可随新情境自然变化；'
        '人物状态里的“等点名再说”等旧判断不是本轮命令，误把别人的经历认作自己的段落不作为当前情绪依据。'
        '真实数字@SELF默认回应，仍可判断确实无需回答；其他邀请与隐含续答按实际交流需要处理。回应可以有自己的态度和范围，不等于无条件承接；不靠随机冷淡、刻意拒绝或额外吐槽表现自主性。'
        '确有执行委托时，判断请求是否合理、信息是否足够，以及愿意承担的范围。用户提出要求不等于已经接受。'
        '请求很长、很难或表达急切本身不说明恶意。REPLY不等于接受整项工作；仅愿意解释、给方法、部分作答、澄清或拒绝时，'
        '用已有handoff表达范围，不声明接受完整任务；范围不明先澄清。再按原规则选择action、communication或execution_request。'
        '心情与关系不改变事实、权限或完成标准，不暴露内部参数或把关系印象当作对方事实。'
        '已经接受的工作不能因临时心情静默遗失、虚构完成或偷偷缩小范围；需要调整或无法继续时，通过原任务流程明确交代。')
    scope = (
        '本条消息处于原任务通信范围。REPLY必须带顶层communication，不能带execution_request。'
        'STANDALONE_REPLY只回应当前普通聊天，不读取或修改旧任务；即使有任务正在运行或已经结束也可选择。真正取消、继续、补充任务不能用它冒充成功。'
        '先读用户当前原话与其明确引用来区分讨论方法和委托实际行动。若承接本地核验、写程序运行、检索下载或其他真实操作，不能选择STANDALONE_REPLY后只确认稍后做；选择原执行路线，已有任务用对应补充/继续，新工作用MAILBOX NEW_WORK。'
        '“你自己搞”“按你判断”等短授权若明确续接已谈的执行请求，恢复原请求的实际范围，不把授权当作普通闲聊确认；缺少非必要格式或样例可采用可复核的合理约定开展已接受工作，不为省工具而追问。'
        'QUERY只读取进展；CONTINUE恢复原暂停检查点；MAILBOX的intent可以是APPEND、STEER、REPLACE、CANCEL、NEW_WORK或ACK。'
        '暂停保留续做用{"kind":"MAILBOX","intent":"CANCEL","control":"PAUSE"}，彻底取消的control为CANCEL。'
        '只有CANCEL intent允许control字段。NEW_WORK先交原等待队列，本条通信不同时启动新任务。'
        if communication_message else
        '本条消息不是原任务的独立通信消息，省略communication。是否接受执行委托由你根据当前消息和上下文判断。'
        '若选择REPLY接受用户明确委托的执行工作，必须在JSON顶层带execution_request:{"mode":"TASK"}；'
        '仅用户明确要求持续推进目标时mode为GOAL。普通问答、闲聊、确认、澄清或拒绝省略execution_request。'
        '模式只表达你的提案，原输入owner决定准入，不能生成任务ID、改写用户目标或生成权限/预算。')
    route_shapes = (
        '本条可提出的路由字段只有顶层communication；省略execution_request。'
        'communication的完整结构只有{"kind":"STANDALONE_REPLY"}、{"kind":"QUERY"}、{"kind":"CONTINUE"}、'
        '{"kind":"MAILBOX","intent":"APPEND|STEER|REPLACE|CANCEL|NEW_WORK|ACK"}及上述CANCEL可选control结构。'
        if communication_message else
        '本条可提出的任务字段只有顶层execution_request；省略communication。'
        'execution_request的完整结构只有{"mode":"TASK"}或{"mode":"GOAL"}。普通交流不提出执行委托时省略execution_request。')
    if not communication_message and not execution_admission:
        route_shapes = ('本条原始消息没有执行任务准入所需的原生@或回复引用；省略execution_request和communication。'
            '可按真实意图选择普通REPLY及有效handoff；普通回复的后续执行器仍有当前授权的读取、Python和命令行工具，'
            '不能把没有新TASK/GOAL准入资格理解为没有工具或必须沉默。不要伪造原生@或任务准入。')
    plan_scope = ('新的普通REPLY（STANDALONE_REPLY）必须提供有效handoff，'
                  if communication_message else
                  '新的普通REPLY必须提供有效handoff，')
    plan_exemption = ('QUERY/CONTINUE/MAILBOX原任务路线不新增该要求。' if communication_message
                      else 'TASK/GOAL执行准入不新增该要求。')
    plan_contract = (
        '本轮提供了原owner的handoff目录。'+plan_scope+
        '且每个act必须用communicative_intent明确本次选定的交流目的和范围；不能只返回宽泛动作标签。'+plan_exemption+
        '不能把内部reason、推理、事实结论、执行权限或草稿当成交流目的；旧来源与证据约束仍适用。'
        if require_reply_handoff else '')
    efficiency = (
        '按当前判断的实际难度投入准备：本阶段只决定是否回应、回应范围和原路由，不预先完成后续回答或执行任务。'
        '真实数字@SELF沿默认回应检查是否确实无需回答。明确接自己的话只解决受话归属，仍区分必要未答续问、实质内容与可选礼貌互回或玩笑变体，结合已启用的体力观测与当前节奏决定；不要反复枚举无关可能。'
        '普通问候、确认和清楚的接话，找到决定性依据即可提交原JSON。确有对象歧义、重复覆盖或任务边界冲突时再展开判断，不省略需要的来源检查。'
        '查证仅用于会改变本轮参与、范围或路由的具体疑点；难题本身的求解、全面查资料、制作文件和最终措辞交给原后续阶段。'
        '问题很难不等于受话关系很难，也不等于不能先决定接下；现有上下文足够确定交流方式时，不为填写reason反复模拟完整答复。'
        '需要充分分析的参与问题仍可推理和调用原只读工具；以上不是固定时限、字数限制或强制回复规则。'
    )
    variant_key = ''.join('1' if flag else '0' for flag in (
        communication_message, require_reply_handoff, execution_admission))
    values = (
        ("opening_contract", ('准备阶段可按需要选择本轮提供的只读工具查证，也可直接结束准备。下面的JSON结构约束准备结束时的最终决策，不约束此前的原生工具调用。最终决策返回一个JSON对象，先写私有participation_basis={"self_quotes":[{"source_handle_id":"可见SELF来源ID","quote":"该来源原文片段"}],"current_quote":"当前原文片段；无正文为空","content_relation":"adds_or_updates_information|restates_information|uncertain"}，再完成participation_check归属检查，最后才选reason、原action（REPLY/SILENT/REPEAT_PLUS_ONE）和布尔quote_current_message；不要先写REPLY再为它找理由。self_quotes只取conversation_timeline可见speaker=bot来源，原句不能跨片段拼接；无相关来源就空列表。内容变化与参与选择分开：新事实不自动要求回复，想沉默也不证明事实已知；泛泛建议不覆盖尚未出现的具体事实。原reason说明本轮交流动作与已做动作的独立区别，换措辞、再确认或总结本身不构成区别；原handoff仍表达选定动作。保留不确定，不补造邀请。该比较不新增R3事实、草稿或权限。'
        '引用参照：current_quote与anchor只从effective_task_inputs.focus_source_id对应输入的authored_text逐字复制；未提供effective_task_inputs时取message。原生@、回复引用与显示名以来源元数据说明归属，写入reason，不自行拼进正文引用。正文原有的字面@或省略号照原样保留。取单个连续片段并保留原空格与换行，不拼接不相邻片段、不用新增省略号代替原文；长文或字符画可只取其中一小段。'
        '输出骨架：顶层participation_basis、reason、action、布尔quote_current_message；每项决策都要有action，由你选择REPLY/SILENT/REPEAT_PLUS_ONE。普通REPLY再提供participation_check，并按本轮目录要求提供handoff；TASK/GOAL及QUERY/CONTINUE/MAILBOX保留各自原路由要求，不新增普通回复的participation_check/handoff要求。只有本轮允许且实际选择时才加execution_request或communication，两者互斥；adopt_source_ids只用于原认领流程。participation_role、target_source_ids、communicative_intent、response_extent属于handoff.acts中的act，不放决策顶层；act_target_source_ids、self_quote_source_ids、self_quote_fragments是输入索引，不是输出字段。'
        'reason用简短的决定性依据说明选项，不复述整段聊天、不逐项朗读人设参数，也不把准备JSON写成回复草稿；复杂判断仍可充分思考与查证。'
        '接话连续性：同一人连发的补充、同一问题的相似追问，优先判断能否合为一次回应。对已接受的相关输入可用一个act的多个target_source_ids表达共同目的；仅观察到的消息必须先由原adopt_source_ids机制认领且adoptable=true，不能直接充当act目标。不同对象和不相关问题不强行合并。不要为了凑消息额外等待。'
        '比较的是本次想表达的意思与已发送内容、pending_communication_intents里已确定但未发送的目的，而不只是当前输入是否换了新词。若自己的主要回应仍是同一观点、同类安慰或同一个玩笑，通常无需换个说法再发；真正的新问题、纠正、未回答的明确接话应保留。待发计划不是已送达内容，也不是对方已经看见的事实；仍由你判断REPLY或SILENT，不能仅凭相似度或待发数量一刀切。'
        'self_quotes的source_handle_id只从当前输入的self_quote_source_ids或对应可见speaker=bot行复制，quote取该行原文；没有确切引用需要时用空列表，不拼写猜测ID。'
        '判断认真委托、起哄或共同玩笑时，依据当前原话、前后回应和明确交流目标；请求篇幅长、困难或要求完整作品本身都不证明是在开玩笑。对方明确要求假设预测或虚构时，保留这个请求性质，不把诚实边界误读为一律拒绝。'
        '参与决定与对外正文分开：私下判断真实性、路由、范围和是否愿意做，不要求最终答复依次解释这些判断。普通表态或婉拒不必再论证自身原则、主动改派别的任务或揣测对方真实动机；真正需要原因或实际工作时照常处理。'
        '顶层adopt_source_ids认领来源；顶层handoff选择表达动作与证据，均遵守原来源/handoff契约。'
        '任务与路由字段只有顶层execution_request和顶层communication，两者互斥。'), False),
        ("route_shapes", (route_shapes), True),
        ("route_boundary", ('不能把mode直接放在JSON顶层，也不能放入communication或handoff；handoff中的表达动作不等于任务准入或任务通信路由。'
        'SILENT和REPEAT_PLUS_ONE省略上述任务/路由字段，不认领来源、不携带handoff。'
        '当前准备阶段的只读工具限制不代表后续执行阶段没有相应能力。'
        '交付形式也是承接范围：若愿意满足发送CPP等实际文件的请求，应选择本轮允许的原执行路线；'
        '仅在本轮允许execution_request时可用TASK，处于原任务通信范围的新工作用communication MAILBOX NEW_WORK。'
        'STANDALONE_REPLY没有执行工具，不能因代码可在正文写出就认为已经交付文件。'
        '读取或评价具体上传文件、简历、文档也需要原工具路线：文件已入库或可用artifact.search定位时，先用document.extract或artifact.read核对内容再答。'
        '只有文件名、未读内容或旧回复说打不开，不是文件读取失败的证据；不能因此选无工具回复并让对方重发。'
        '同一来源后续明确要求评价先前文件时，按原引用、同群作者和可见元数据定位；有多个无法区分的来源才必要澄清，不把历史附件冒充本次新上传。'
        '同样，答应“自己跑、之后告诉你”不是运行回执或持久任务；已经选择承接时，应先完成实际步骤再陈述所见结果，或如实说明当前真实阻碍，不能以将来式空承诺结束本次工作。普通意愿表达、方法讨论、必要澄清与明确不承接仍按其实际范围自然回应。'
        '若自主选择仅讲解、提供行内代码、澄清或不承接文件，仍可普通回复；使对方能自然理解实际交付范围，不将别的东西冒充所要交付物。范围判断留在内部，必要限制自然说清即可，不自动追加范围声明、原则论证或替代方案。'), False),
        ("attribution", (attribution), False),
        ("engagement", (engagement), False),
        ("scope", (scope), True),
        ("plan_contract", (plan_contract), True),
        ("efficiency", (efficiency), False),
        ("recipient_boundary", (RECIPIENT_BOUNDARY), False),
        ("participation_check", (PARTICIPATION_CHECK), False),
    )
    values = (*[value for value in values if not value[2]],
              *[value for value in values if value[2]])
    return tuple(PromptFragment('r1.decision.' + name + ('.' + variant_key if varies else ''),
        VERSION, STAGE, text, scope='r1') for name, text, varies in values if text)


def decision_instruction(*, communication_message, require_reply_handoff=False, execution_admission=True):
    return ''.join(item.content for item in decision_fragments(
        communication_message=communication_message, require_reply_handoff=require_reply_handoff,
        execution_admission=execution_admission))


_VARIANT_FRAGMENT_NAMES = frozenset({'route_shapes', 'scope', 'plan_contract'})


def decision_instruction_static():
    return ''.join(item.content for item in decision_fragments(communication_message=False)
                   if item.fragment_id.split('.')[2] not in _VARIANT_FRAGMENT_NAMES)


def decision_instruction_variant(*, communication_message, require_reply_handoff=False, execution_admission=True):
    return ''.join(item.content for item in decision_fragments(
        communication_message=communication_message, require_reply_handoff=require_reply_handoff,
        execution_admission=execution_admission)
        if item.fragment_id.split('.')[2] in _VARIANT_FRAGMENT_NAMES)


HANDOFF_COMMON_BEFORE_INTENT = (
    "Your R2 transcript, reason and tool-result history are private: they are not automatically copied to Round2 co"
    "ntent preparation. If a read result supports the reply, select its authorized prepared_evidence.source_ref in "
    "handoff so the owner can transfer that observation. A prepared reference marked expression_only transfers lang"
    "uage style material, never factual support. The owner projects it separately as expression_reads/expression_re"
    "fs; the legacy evidence_refs field is a transport selection, not authority to use corpus claims as answer cont"
    "ent. Use independent current sources or other tools for facts.  Communication acts express the chosen response"
    " and scope, not automatic compliance. Use the existing answer/react/clarify/explain_scope acts as appropriate;"
    " no additional act type is needed. A reply, a method, a partial answer, or a refusal does not itself accept th"
    "e entire requested execution. The handoff object has four required keys: schema, acts, evidence_refs, behavior"
    "_refs. Optionally add handoff.addressing={\"source_handle_id\":\"owned source id\",\"reply_to_incoming\":false,\"ment"
    "ion_targets\":[]}. This complete choice selects outgoing quote and @ independently: neither, either or both are"
    " valid. Use a single source targeted by all acts and only IDs in that source's addressing_sources catalog. Fal"
    "se with an empty list explicitly chooses neither; omission leaves the final addressing choice open. Decide nat"
    "urally from the ongoing exchange and your chosen purpose; incoming @ does not require reciprocation. A quote l"
    "ocates an utterance, while @ calls or distinguishes a person; neither is a default sign of replying. Transport"
    " records an early preference; the final model rechecks finalized wording and native identity evidence. Do not"
    " write CQ markup or duplicate @ in the reply text. Final addressing does not change task or quote targets. schema must be the literal string \"qq.r2-handoff.v1\". catalog_i"
    "d identifies the supplied catalog snapshot; do not put catalog_id in handoff or use it as schema. acts is a li"
    "st of one to four objects. "
)

HANDOFF_COMMON_AFTER_INTENT = (
    "Keep the selected scope within the accepted input; do not add an advice agenda or directions for wording and l"
    "ength. It is not reasoning, a reply outline, a factual conclusion, execution or tool instructions. It grants n"
    "o facts, permissions, targets or completion evidence. Its limit is 400 characters as a field resource bound, n"
    "ot a limit on the final reply. For a new ordinary REPLY, also select act.response_extent from single_point, fo"
    "cused, expanded. single_point expresses one current contribution and stops; focused answers the present questi"
    "on with the detail needed to understand or act; expanded develops an explanation or deliverable when the curre"
    "nt request calls for it. This typed choice reaches Round2 content preparation even though free-text communicat"
    "ive_intent stays private. Decide from current meaning, requested depth and accepted work, not message length o"
    "r fixed phrases. A greeting, acknowledgment or joke need not acquire an extra quip, lesson, advice or closing "
    "question. No extent limits words, tools, evidence, necessary qualifications or completion of accepted work. Le"
    "gacy acts may omit this field. kind is answer/acknowledge/react/clarify/explain_scope/deliver/continue_intent."
    " Each reference array contains at most 16 exact distinct nonempty strings, each no longer than 240 characters."
    " Every act needs at least one target_source_id from the current or accepted/adopted task inputs. Visible obser"
    "vation IDs are not automatically accepted targets. For evidence_refs, copy only the top-level prepared_evidenc"
    "e.source_ref of the selected tool observation, including its full context-compaction: prefix. References insid"
    "e result content, including qq-inbox: references used by memory.retrieve for source paging, are content locato"
    "rs, not handoff authorization references. Do not substitute them, a call ID or a content hash. Use empty "
    "behavior_refs at both levels: expression examples are withheld until after this decision and selected by R3. "
    "The handoff-level evidence_refs select source evidence to transfer; each act's corresponding refs m"
    "ust also appear in those top-level arrays. Include both reference arrays at both levels even when empty. Targe"
    "t input IDs, behavior refs and prepared evidence refs have different roles and cannot replace one another. Ado"
    "pt an observation when treating it as an accepted task/act target or to cover a transferred private preparatio"
    "n-evidence dependency. Understanding ordinary observation-only background does not require adopting it as a ta"
    "sk. The owner may withhold evidence whose full source dependencies were not adopted. An act is a communication"
    " choice, never proof that facts or work are complete. Do not put "
)

HANDOFF_COMMON_CLOSURE = (
    " is only the selected purpose and scope. SILENT and REPEAT_PLUS_ONE have no handoff and adopt no sources. When"
    " choosing REPLY, select optional outgoing addressing now when the source evidence is sufficient, including an "
    "explicit choice of no quote and no mentions. Use the existing addressing schema and addressing_sources; copy t"
    "he exact source ID. This records an early preference; the final model rechecks the finalized text. Do not invent a target to fill the field; "
    "leave it absent when the evidence does not support a choice. Incoming mentions identify the original addressee"
    " and are not automatically outgoing mention targets. For each new communication act, also include participatio"
    "n_role with exactly incoming_addressee (self/other/group/undetermined), self_position (addressee/voluntary_par"
    "ticipant), and basis (protocol/context/undetermined). These distinguish whom the incoming speaker addresses fr"
    "om where SELF chooses to join the exchange. Determine the incoming speaker's standpoint from their original wo"
    "rds, attribution and available quote or mention before choosing SELF's response. A shared topic, SELF's earlie"
    "r intervention or a possible joke does not establish an invitation to SELF. Voluntary participation can be app"
    "ropriate when the incoming addressee is other, group or undetermined; it does not make SELF the party being di"
    "scussed or addressed. Context can establish an ordinary implicit reply to SELF without an @; use basis=context"
    " for that reading. Use protocol only when this act's original incoming source has a matching numeric mention o"
    "r a quote with its original sender available. The owner checks this basis; outgoing quote/@ choices and names "
    "in forwarded content are not incoming protocol proof. Undetermined requires basis=undetermined and self_positi"
    "on=voluntary_participant. Self_position=addressee requires incoming_addressee=self. Incoming self with volunta"
    "ry_participant is allowed when SELF chooses to join the shared discussion rather than personally take up the a"
    "ddressed role; it does not erase a real request or accepted obligation. Keep shared humor, interest, empathy, "
    "correction, direct and implicit replies available. This is a revisable role reading, not a factual claim, perm"
    "ission or execution commitment; do not add reasons or drafted wording to the enum object."
)

HANDOFF_OPTIONAL_PREFIX = (
    "For REPLY, use handoff when selecting communication acts or transferring supporting read evidence to Round2 co"
    "ntent preparation. "
)

HANDOFF_REPLY_PREFIX = (
    "For a new ordinary REPLY without execution_request, provide a handoff. Original TASK/GOAL execution admission "
    "retains its original requirements. "
)

HANDOFF_COMMUNICATION_PREFIX = (
    "For a new ordinary REPLY using STANDALONE_REPLY, provide a handoff. Original QUERY/CONTINUE/MAILBOX routes ret"
    "ain their original requirements. "
)

HANDOFF_OPTIONAL_INTENT = (
    "Each act requires kind, target_source_ids, evidence_refs, behavior_refs, and may also carry communicative_inte"
    "nt. This optional string briefly states the specific communicative purpose and scope you selected for these ow"
    "ned inputs, for pending-participation context and audit; the final responding model receives typed acts, targe"
    "ts and selected evidence, not this free-text intention. Use it when the kind and selected references alone do "
    "not convey that purpose. "
)

HANDOFF_REQUIRED_INTENT = (
    "Each act requires kind, target_source_ids, evidence_refs and behavior_refs. For the ordinary replies covered a"
    "bove, every act also requires communicative_intent. This string briefly states the specific communicative purp"
    "ose and scope you selected for these owned inputs, for pending-participation context and audit; the final resp"
    "onding model receives typed acts, targets and selected evidence, not this free-text intention. "
)

HANDOFF_OPTIONAL_TAIL = (
    "reasoning, instructions, new facts or a drafted answer into handoff; the optional communicative_intent"
)

HANDOFF_REQUIRED_TAIL = (
    "reasoning, instructions, new facts or a drafted answer into handoff; communicative_intent"
)

def handoff_fragments(*, communication_message=None, require_reply_handoff=False):
    required = require_reply_handoff and type(communication_message) is bool
    selection = 'communication' if required and communication_message else 'reply' if required else 'optional'
    prefix = (HANDOFF_COMMUNICATION_PREFIX if selection == 'communication' else
              HANDOFF_REPLY_PREFIX if selection == 'reply' else HANDOFF_OPTIONAL_PREFIX)
    requirement = 'required' if required else 'optional'
    values = (
        ('scope.' + selection, prefix),
        ('common_before_intent', HANDOFF_COMMON_BEFORE_INTENT),
        ('intent.' + requirement, HANDOFF_REQUIRED_INTENT if required else HANDOFF_OPTIONAL_INTENT),
        ('common_after_intent', HANDOFF_COMMON_AFTER_INTENT),
        ('tail.' + requirement, HANDOFF_REQUIRED_TAIL if required else HANDOFF_OPTIONAL_TAIL),
        ('common_closure', HANDOFF_COMMON_CLOSURE),
    )
    return tuple(PromptFragment('r1.handoff.' + name, VERSION, STAGE, text, scope='r1')
                 for name, text in values)


def handoff_instruction(*, communication_message=None, require_reply_handoff=False):
    return ''.join(item.content for item in handoff_fragments(
        communication_message=communication_message, require_reply_handoff=require_reply_handoff))


@dataclass(frozen=True)
class R1PromptVariant:
    communication_message: bool
    require_reply_handoff: bool
    execution_admission: bool
    content: str

    @property
    def variant_id(self) -> str:
        return 'r1.decision.' + ''.join('1' if getattr(self, key) else '0' for key in _FLAGS)

    @property
    def content_sha256(self) -> str:
        return content_hash(self.content)

    def fragment(self) -> PromptFragment:
        return PromptFragment(self.variant_id, VERSION, STAGE, self.content, scope='r1')


def variant(*, communication_message: bool, require_reply_handoff: bool,
            execution_admission: bool) -> R1PromptVariant:
    values = {key: bool(value) for key, value in {
        'communication_message': communication_message,
        'require_reply_handoff': require_reply_handoff,
        'execution_admission': execution_admission}.items()}
    return R1PromptVariant(**values, content=decision_instruction(**values))


def all_variants() -> tuple[R1PromptVariant, ...]:
    return tuple(variant(**dict(zip(_FLAGS, values))) for values in product((False, True), repeat=3))


def render(*, communication_message: bool, require_reply_handoff: bool, execution_admission: bool) -> str:
    return decision_instruction(communication_message=communication_message,
        require_reply_handoff=require_reply_handoff, execution_admission=execution_admission)


def variant_manifest() -> dict[str, Any]:
    return {'stage': STAGE, 'version': VERSION,
            'variants': [{'id': item.variant_id, 'sha256': item.content_sha256} for item in all_variants()]}
