"use strict";

const state={csrf:null,scope:null,summary:null,endpoints:[],groups:[],archives:[],personas:[],corpora:[],logs:[],grants:[],loginWindows:new Set(),personaImport:null,editingEndpoint:null};
const $=id=>document.getElementById(id);
const LANG_KEY="afv2-language";let uiLanguage=localStorage.getItem(LANG_KEY)==="en"?"en":"zh";const EN={"QQ 控制中心":"QQ Control Center","本地 Agent":"Local Agent","设置":"Settings","监控":"Monitor","QQ 控制":"QQ Control","连接中":"Connecting","登录与运行":"Login & runtime","群组与 BotCtl":"Groups & BotCtl","Archive / Persona":"Archive / Persona","最近会话":"Recent sessions","QQ 日志与诊断":"QQ logs & diagnostics","高级 Endpoint":"Advanced endpoints","刷新状态":"Refresh status","登录说明":"Login guidance","刷新":"Refresh","加入 / 恢复参与":"Join / resume","Archive 名称":"Archive name","已发布 Persona":"Published Persona","创建并设为当前 Archive":"Create and activate Archive","全部 QQ 类别":"All QQ categories","全部级别":"All levels","高级 Endpoint 配置":"Advanced endpoint configuration","运行方式":"Launch mode","接收方式":"Ingress mode","允许真实出站发送":"Allow real outbound delivery","创建 QQ Endpoint 草稿":"Create QQ endpoint draft","安全保存":"Save securely","操作结果":"Operation result","启动 NapCat/QQ 并登录":"Start NapCat/QQ and sign in","刷新 / 重试回读":"Refresh / retry readback","取消 / 关闭登录窗口":"Cancel / close login window","退出账号":"Sign out account","控制面不可用":"Control plane unavailable","QQ 登录与运行状态":"QQ login and runtime status","状态来自 NapCat/OneBot 的实时回读；未观察或未登录绝不显示在线。":"Status comes from live NapCat/OneBot readback; unobserved or logged-out states are never shown as online.","群组与 BotCtl":"Groups and BotCtl","BotCtl 群组管理":"BotCtl group management","QQ群号":"QQ group ID","Active Archive":"Active Archive","QQ Endpoint":"QQ endpoint","暂不绑定 Endpoint":"Do not bind endpoint yet","Archive 与版本化 Persona":"Archive and versioned Persona","Archive":"Archive","公开 PersonaView":"Public PersonaView","最近 QQ 会话":"Recent QQ sessions","QQ 日志与错误诊断":"QQ logs and error diagnostics","按事件、群号、Endpoint、状态筛选":"Filter by event, group, endpoint or status","日常操作请使用前面的群组、Archive 和日志；这里仅管理 NapCat 传输适配。":"Use Groups, Archive and Logs for routine work; this section only manages the NapCat transport adapter.","NapCat OneBot HTTP":"NapCat OneBot HTTP","WebSocket URL":"WebSocket URL","Bot Identity（可空，登录后回读）":"Bot identity (optional; read back after login)","本机登录界面 URL（可空）":"Local login UI URL (optional)","消息分段上限":"Message part limit","超时秒数":"Timeout seconds","创建 QQ Endpoint 草稿":"Create QQ endpoint draft","功能探测":"Functional probe","校验":"Validate","发布":"Publish","切换":"Switch","详情":"Details","设为管理群":"Set admin group","取消管理群":"Unset admin group","退出群":"Leave group","重新加入":"Rejoin","Purpose":"Purpose","Secret":"Secret"};
Object.assign(EN,window.AFV2I18N?.catalog.en||{});
Object.assign(EN,{"存档与人设":"Archives & personas","管理每个群的记忆、人物设定与音色。":"Manage each group's memory, persona and voice.","新建人设":"New persona","新建存档":"New archive","群聊存档":"Group archives","人物设定":"Personas","独立保存群聊记忆、心情、印象与资助记录。":"Separate group memories, moods, impressions and funding records.","查看已发布的性格、表达习惯与固定音色。":"Published personality, speaking style and voice.","当前存档":"Current archive","使用中":"Active","所属群":"Group","使用人设":"Persona","心情与记忆":"Mood & memory","功德榜":"Token supporters","群聊记忆 · 展开全文":"Group memory · read more","存档技术信息":"Archive technical details","当前存档使用的人设":"Used by the current archive","人物描述 · 展开全文":"Description · read more","音色描述 · 展开全文":"Voice description · read more","回复风格":"Response style","自主发言":"Proactive participation","语音":"Voice","按用户要求使用":"Available on request","已开启":"Enabled","未开启":"Off","已禁用":"Disabled","已发布":"Published","草稿":"Draft","已校验":"Validated","待发布":"Ready to publish","全部参数与技术信息":"All parameters & technical details","设置与导入":"Settings & import","编辑与新建人设":"Edit or create a persona","展开设置":"Open settings","选择已发布人设":"Choose a published persona","查看操作详情":"Operation details","还没有群聊记忆":"No group memory yet","暂无人物描述":"No persona description yet"});
Object.assign(EN,{"NapCat本机进程=已发现":"Local NapCat process=detected","非本启动器托管":"managed outside this launcher","QQ 已登录；本机进程归属未确认":"QQ is signed in; local process ownership is unconfirmed","未确认本启动器托管的 NapCat 进程":"No NapCat process managed by this launcher has been confirmed"});
Object.assign(EN,{"群参与、巡查与 Persona 行为标签":"Group participation, patrol & Persona behavior labels","无论巡查是否开启，授权群消息都会先持久观察；巡查只决定非 @ 消息是否可能形成回复。标签不授予发送权限。":"Authorized group messages are durably observed whether patrol is enabled or not. Patrol only decides whether a non-mention may produce a reply. Labels grant no delivery authority.","群号 / Conversation ID":"Group / Conversation ID","回复模式":"Reply mode","仅被 @ 时回复":"Reply only when mentioned","允许主动巡查":"Allow proactive patrol","无人 @ 时允许巡查决策":"Allow patrol decisions without a mention","冷却秒数":"Cooldown seconds","每日主动回复上限":"Daily proactive reply limit","回复 @ 策略":"Reply mention strategy","由 LLM 从候选人中决定":"LLM chooses from candidate identities","@ 发言者":"Mention sender","不 @":"No mention","自动反馈":"Automatic feedback","关闭":"Off","仅里程碑":"Milestones only","里程碑与社交化反馈":"Milestones and social feedback","读取当前策略":"Read current policy","预览巡查":"Preview patrol","保存 Persona 行为策略":"Save Persona behavior policy","尚未读取群参与策略。":"Group participation policy has not been read."});
Object.assign(EN,{"主动巡逻冷却（秒，0=无冷却）":"Proactive patrol cooldown (seconds, 0=no cooldown)","主动巡逻每日上限（0=不限）":"Daily proactive patrol limit (0=unlimited)","允许此群自动回复":"Allow automatic replies in this group","取消编辑":"Cancel editing","保存 Endpoint 修改":"Save endpoint changes","无人 @ 时参与意愿（0–100，不是抽签概率）":"Willingness to join without mention (0–100, not a random probability)"});
Object.assign(EN,{"后台理解未 @ 消息":"Understand unmentioned messages in background","仅空闲时处理":"Process only while idle","理解策略":"Understanding strategy","仅文字提取":"Text extraction only","图像语义补充":"Image semantics supplement","后台优先级":"Background priority","后台并发":"Background concurrency","排队上限":"Queue limit","每小时任务上限（0=不限）":"Hourly job limit (0=unlimited)","预算隔离范围":"Budget isolation scope","每日任务上限":"Daily job limit","每日 token 上限":"Daily token limit","单任务 token 上限":"Per-job token limit","记忆 TTL（秒）":"Memory TTL (seconds)","读取文件内容（谨慎）":"Read file contents (use cautiously)","读取后台任务状态":"Read background job status","尚未读取后台任务状态。":"Background job status has not been read."});
function translateNode(node){if(node.nodeType===Node.TEXT_NODE){const parent=node.parentElement;if(!parent||(parent.closest("pre,code,#activity,.log-row")&&!parent.closest("[data-i18n-force]")))return;const raw=node.nodeValue,trim=raw.trim();if(!trim)return;if(node.__afv2Original===undefined&&(/[\u3400-\u9fff]/.test(trim)||EN[trim]))node.__afv2Original=trim;const original=node.__afv2Original;if(original){const value=uiLanguage==="en"?(window.AFV2I18N?.t(original)||EN[original]||original):original;node.nodeValue=raw.slice(0,raw.indexOf(trim))+value+raw.slice(raw.indexOf(trim)+trim.length);}}else if([Node.ELEMENT_NODE,Node.DOCUMENT_NODE,Node.DOCUMENT_FRAGMENT_NODE].includes(node.nodeType)){if(node.nodeType===Node.ELEMENT_NODE)for(const attr of ["placeholder","title","aria-label"]){const raw=node.getAttribute?.(attr);if(!raw)continue;const key=`i18n${attr.replace(/[^a-z]/gi,"")}`;if(!node.dataset[key]&&(/[\u3400-\u9fff]/.test(raw)||EN[raw]))node.dataset[key]=raw;const original=node.dataset[key];if(original)node.setAttribute(attr,uiLanguage==="en"?(window.AFV2I18N?.t(original)||EN[original]||original):original);}for(const child of node.childNodes)translateNode(child);}}
function applyLanguage(root=document){window.AFV2I18N?.setLanguage(uiLanguage);window.AFV2I18N?.apply(root);document.documentElement.lang=uiLanguage==="en"?"en":"zh-CN";translateNode(root);const toggle=$("language-toggle");toggle.textContent=uiLanguage==="en"?"ZH":"EN";toggle.setAttribute("aria-label",uiLanguage==="en"?"Switch to Chinese":"切换到英文");}
const languageObserver=new MutationObserver(records=>{for(const record of records)for(const node of record.addedNodes)translateNode(node);});
const text=(tag,value,cls="")=>{const node=document.createElement(tag);node.textContent=value??"";if(cls)node.className=cls;return node;};
const json=value=>JSON.stringify(value,null,2);
const localTime=value=>{if(!value)return"—";const date=new Date(value);return Number.isNaN(date.getTime())?String(value):date.toLocaleString();};
function activity(value,summary){const source=summary||(typeof value==="string"?value:"QQ 操作完成，已刷新真实状态。");$("activity-summary").textContent=source;$("activity").textContent=typeof value==="string"?value:json(value);applyLanguage($("activity-summary"));}
function empty(root,message="暂无数据"){root.replaceChildren(text("p",message,"empty-state"));}
function card(title,lines=[]){const node=text("article","","data-card");node.append(text("h3",title));for(const line of lines)node.append(text("p",line));return node;}
function action(label,handler,cls=""){const button=text("button",label,cls);button.type="button";button.addEventListener("click",()=>Promise.resolve(handler()).catch(error=>activity(error.message)));return button;}
function actions(...buttons){const root=text("div","","actions");root.append(...buttons);return root;}
function statusBadge(label,ok=false,pending=false){return text("span",label,`status ${ok?"ready":pending?"pending":"offline"}`);}
function managementCard(title,badge,{current=false}={}){
  const item=text("article","",`data-card qq-management-card${current?" is-current":""}`);
  const heading=text("div","","qq-card-heading");heading.append(text("h4",title),badge);item.append(heading);return item;
}
function cardFacts(entries){
  const list=text("dl","","qq-card-facts");
  for(const [label,value] of entries){const row=document.createElement("div");row.append(text("dt",label),text("dd",value));list.append(row);}
  return list;
}
function technicalDetails(label,value){const details=text("details","","qq-card-details");details.append(text("summary",label),text("pre",json(value)));return details;}
function readableText(label,value){
  const details=text("details","","qq-readable-details"),summary=text("summary","");
  summary.append(text("span",label,"qq-readable-label"),text("span",value.length>160?`${value.slice(0,160)}…`:value,"qq-text-preview"));
  details.append(summary,text("p",value,"qq-full-text"));return details;
}
function openManagementForm(id,focusId){const form=$(id);form.open=true;form.scrollIntoView({block:"start"});if(focusId)$(focusId).focus({preventScroll:true});}
function closeLoginWindows(){let closed=0;for(const popup of state.loginWindows){try{if(popup&&!popup.closed){popup.close();closed+=1;}}catch(_){/* provider window already detached */}}state.loginWindows.clear();return closed;}
function pruneLoginWindows(){for(const popup of state.loginWindows){try{if(!popup||popup.closed)state.loginWindows.delete(popup);}catch(_){state.loginWindows.delete(popup);}}}
function loginWindowMessage(popup,title,message,detail=""){
  if(!popup||popup.closed)return;
  const render=()=>{try{if(popup.closed)return;const doc=popup.document,heading=doc.getElementById("login-window-title"),body=doc.getElementById("login-window-message"),extra=doc.getElementById("login-window-detail"),tr=value=>uiLanguage==="en"?(window.AFV2I18N?.t(value)||value):value;if(!heading||!body||!extra)return;doc.documentElement.lang=uiLanguage==="en"?"en":"zh-CN";doc.title=tr(title);heading.textContent=tr(title);body.textContent=tr(message);extra.textContent=detail;extra.hidden=!detail;}catch(_){/* provider navigation owns the window */}};
  render();
  try{popup.addEventListener("load",render,{once:true});}catch(_){/* provider navigation may already be cross-origin */}
}
function reportLoginWindowStable(popup,detail){setTimeout(()=>{try{activity(detail,popup&&!popup.closed?"登录窗口保持打开。":"登录窗口意外关闭。");}catch(_){activity(detail,"登录窗口状态无法验证。");}},1500);}
async function waitLoginAccess(endpointId,popup,timeoutMs=20000){const deadline=Date.now()+timeoutMs;let access=null;do{access=await api(`/api/qq-admin/login/${encodeURIComponent(endpointId)}:open-ui`,{method:"POST",body:"{}"});if(access.reachable===true)return access;loginWindowMessage(popup,"NapCat/QQ 正在启动","真实进程已启动，正在等待本机登录界面就绪……",access.error||"等待端口监听");await new Promise(resolve=>setTimeout(resolve,750));}while(Date.now()<deadline);return access;}

async function api(path,options={}){
  const headers=new Headers(options.headers||{}),method=options.method||"GET",mutation=!['GET','HEAD'].includes(method),contract=options.contract===true,csrf=options.csrfProof||state.csrf;
  if(options.body)headers.set("Content-Type","application/json");
  if(csrf&&mutation)headers.set("X-CSRF-Token",csrf);
  if(contract||/^\/api\/(?:channel-admin|channels|tasks|interaction-health)(?:\/|$)/.test(path)){headers.set("X-Contract-Version","1.0");if(mutation)headers.set("Idempotency-Key",options.idempotencyKey||crypto.randomUUID());}
  const request={...options,method,headers,credentials:"same-origin",cache:"no-store"};delete request.contract;delete request.csrfProof;delete request.idempotencyKey;
  const response=await fetch(path,request);
  let payload={};try{payload=await response.json();}catch(_){throw new Error(`HTTP ${response.status}: 非 JSON 响应`);}
  if(!response.ok)throw new Error(`${payload.error?.code||response.status}: ${payload.error?.message||"请求失败"}`);
  return payload.data;
}
function authMutation(configuration){const requestId=crypto.randomUUID();return {method:"POST",contract:true,csrfProof:"local-bootstrap-proof",idempotencyKey:requestId,body:json({request_id:requestId,input:{configuration}})};}

async function establishSession(){
  const health=await api("/api/health/ready"),ready=health?.attributes||health;
  try{const session=await api("/api/auth/session");state.csrf=session.csrf_token;state.scope=session.owner_scope;}
  catch(_){
    let bootstrap;try{bootstrap=(await api("/api/auth/bootstrap",authMutation({instance_nonce:ready.instance_nonce}))).attributes;}catch(error){if(!/(?:BOOTSTRAP_ALREADY_CONSUMED|VERSION_CONFLICT|Local bootstrap was already consumed)/.test(error.message))throw error;bootstrap=await api("/api/auth/local-reentry/request",{method:"POST",body:json({instance_nonce:ready.instance_nonce})});}
    const session=(await api("/api/auth/exchange",authMutation({credential:bootstrap.credential,deployment_id:ready.deployment_id}))).attributes;
    state.csrf=session.csrf_token;state.scope=session.owner_scope;
  }
  $("health").textContent=`${ready.status} · QQ control`;
  $("health").className=`status ${ready.traffic_gate_open?"ready":"pending"}`;
}

function showSection(name){
  if(!document.getElementById(`section-${name}`))name="status";
  document.querySelectorAll("[data-section]").forEach(node=>node.classList.toggle("active",node.dataset.section===name));
  document.querySelectorAll(".page-section").forEach(node=>node.classList.toggle("hidden",node.id!==`section-${name}`));
  document.querySelectorAll("[data-section]").forEach(node=>{if(node.dataset.section===name)node.setAttribute("aria-current","page");else node.removeAttribute("aria-current");});
  if(location.hash!==`#${name}`)history.replaceState(null,"",`#${name}`);
}

async function loadSummary(refresh=false){
  state.summary=await api("/api/qq-admin/summary");
  const banner=$("qq-connection-summary");let anyLogged=false;
  const root=$("qq-login-cards");root.replaceChildren();
  for(const endpoint of state.summary.endpoints){
    let observation=endpoint.observation;
    if(refresh)observation=await api(`/api/qq-admin/login/${encodeURIComponent(endpoint.id)}:refresh`,{method:"POST",body:"{}"});
    const logged=observation.state==="QQ_LOGGED_IN";
    anyLogged=anyLogged||logged;
    const item=card(`QQ Endpoint · ${observation.state}`,[
      `${endpoint.id} · ${endpoint.status} · ${endpoint.launch_mode}`,
      `process_started=${observation.process_started} · NapCat_ready=${observation.napcat_ready}`,
      `账号=${observation.bot_identity||"未回读"} · verification=${observation.verification}`,
      `最后观察=${observation.observed_at?localTime(observation.observed_at):"尚未观察"} · error=${observation.last_error||"—"}`,
      observation.local_launcher?.available?`本机启动器=${observation.local_launcher.launcher_path}`:"本机启动器=未发现",
      observation.local_launcher?.process_started?`启动PID=${observation.local_launcher.launcher_pid} · 可见窗口=${observation.local_launcher.visible_window_count} · 部署所有=${observation.local_launcher.owned_by_deployment}`:
        (observation.local_launcher?.external_provider_pids?.length?`NapCat本机进程=已发现 · PID=${observation.local_launcher.external_provider_pids.join(",")} · 非本启动器托管`:
          (logged?"QQ 已登录；本机进程归属未确认":"未确认本启动器托管的 NapCat 进程")),
    ]);
    item.prepend(statusBadge(logged?"QQ_LOGGED_IN":observation.state,logged,["PROCESS_STARTED","NAPCAT_READY","QR_PENDING","DEVICE_CONFIRMATION"].includes(observation.state)));
    const loginActions=[
      action("刷新 / 重试回读",async()=>{activity(await api(`/api/qq-admin/login/${encodeURIComponent(endpoint.id)}:refresh`,{method:"POST",body:"{}"}));await loadSummary(false);},"secondary"),
      action("启动 NapCat/QQ 并登录",async()=>{
        const popup=window.open("/qq-login-window","_blank");
        if(!popup){activity("POPUP_BLOCKED: no popup/process started","浏览器阻止了登录窗口；未启动 popup/process。请允许本站弹出窗口后重试。");return;}
        state.loginWindows.add(popup);loginWindowMessage(popup,"正在启动 NapCat/QQ","正在自动发现并打开本机登录窗口，请稍候……");
        try{popup.opener=null;}catch(_){/* browser may already detach the opener */}
        let started=null;
        try{
          started=await api(`/api/qq-admin/login/${encodeURIComponent(endpoint.id)}:start-local`,{method:"POST",body:"{}"});
          activity(started,"NapCat/QQ 真实进程已启动，正在等待登录界面。");
          const access=await waitLoginAccess(endpoint.id,popup);
          if(access.mode==="native_window"&&access.reachable===true){
            const detail=`launcher=${started.launcher_path} · provider_pids=${(started.provider_pids||[]).join(",")||"none"} · windows=${started.visible_window_count}`;
            loginWindowMessage(popup,"NapCat/QQ 已打开","请在刚打开的真实 NapCat/QQ 窗口完成登录。",detail);
            activity(detail,"NapCat/QQ 原生登录窗口已确认；浏览器辅助页不作为存活证明。");await loadSummary(true);return;
          }
          if(access.reachable!==true){
            const detail=`${access.error||"NAPCAT_LOGIN_UI_NOT_READY"} · launcher=${started.launcher_path} · exit=${started.exit_code??"running"}`;
            try{popup.close();}catch(_){}state.loginWindows.delete(popup);
            activity(detail,"NapCat 登录界面启动超时；未确认可用 popup，不显示保持打开。");await loadSummary(true);return;
          }
          if(popup.closed)throw new Error("LOGIN_POPUP_CLOSED: 登录窗口已被关闭，请重新点击开始登录");
          popup.location.replace(access.url);reportLoginWindowStable(popup,"NAPCAT_LOGIN_UI_REACHABLE");await loadSummary(true);
        }catch(error){
          try{popup.close();}catch(_){}state.loginWindows.delete(popup);
          await loadSummary(false);
          const suffix=started?"popup closed; inspect live process readback":"no popup/process started";
          activity(`${error.message} · ${suffix}`,`NapCat/QQ 启动失败：${error.message}；${suffix}。`);
        }
      }),
      action("取消 / 关闭登录窗口",async()=>{const closed=closeLoginWindows();activity(`closed_windows=${closed}`,"已显式关闭登录窗口；未改写 QQ 登录状态。");await loadSummary(false);},"secondary"),
      action("退出账号",async()=>{if(!confirm("确定请求 NapCat 退出当前 QQ 账号？"))return;activity(await api(`/api/qq-admin/login/${encodeURIComponent(endpoint.id)}:logout`,{method:"POST",body:"{}"}));closeLoginWindows();await loadSummary(false);},"danger")
    ];
    item.append(actions(...loginActions));
    root.append(item);
  }
  const receivingOnly=state.summary.observation_only===true;
  const receivingLabel=uiLanguage==="en"?"Receive-only observation · QQ replies disabled":"只收观察 · QQ 回复已关闭";
  banner.textContent=`${anyLogged?"CONNECTED · VERIFIED":"NOT_CONNECTED · UNVERIFIED"}${receivingOnly?" · "+receivingLabel:""}`;
  banner.className=`qq-state-banner status ${receivingOnly?"pending":anyLogged?"ready":"offline"}`;
  if(!state.summary.endpoints.length)empty(root,"尚未配置 QQ Endpoint；请到“高级 Endpoint”创建、校验并发布。");
}

function personaLabel(persona){return `${persona.name||persona.alias||persona.stable_id} · v${persona.version} · ${persona.status}`;}
const personaVoicePreviews=new Map();
function personaVoicePreviewKey(persona){return `${persona.stable_id}|${persona.version}|${persona.voice?.fingerprint||persona.fingerprint}`;}
function clearPersonaVoicePreviews(personas=[]){
  const available=new Set(personas.filter(item=>item.status==="PUBLISHED"&&item.parameters?.voice_reply_preference!==-1).map(personaVoicePreviewKey));
  for(const [key,preview] of personaVoicePreviews)if(!available.has(key)){
    preview.disposed=true;preview.audio?.pause();if(preview.url)URL.revokeObjectURL(preview.url);personaVoicePreviews.delete(key);
  }
}
globalThis.addEventListener?.("pagehide",()=>clearPersonaVoicePreviews());
async function previewPublishedPersonaVoice(persona,button){
  const key=personaVoicePreviewKey(persona);
  let preview=personaVoicePreviews.get(key);
  if(!preview){preview={requestId:crypto.randomUUID(),busy:false};personaVoicePreviews.set(key,preview);}
  if(preview.busy)return;
  preview.busy=true;button.disabled=true;button.textContent=preview.audio?"准备播放…":"正在生成试听…";
  try{
    if(!preview.audio){
      const response=await fetch(`/api/persona-admin/personas/${encodeURIComponent(persona.stable_id)}:preview-voice`,{
        method:"POST",credentials:"same-origin",cache:"no-store",
        headers:{"Content-Type":"application/json","X-CSRF-Token":state.csrf},
        body:json({request_id:preview.requestId,expected_version:persona.version,transcript:"你好，很高兴见到你。"})});
      if(!response.ok){
        let payload={};try{payload=await response.json();}catch(_){}
        const code=payload.error?.code||String(response.status);
        // A lost response retains its request id. Only a definite failed attempt
        // starts a new generation when the operator explicitly clicks again.
        if(!["PERSONA_VOICE_PREVIEW_IN_PROGRESS","PERSONA_VOICE_PREVIEW_BUSY"].includes(code))preview.requestId=crypto.randomUUID();
        throw new Error(`${code}: ${payload.error?.message||"这次没能生成试听，请稍后再试。"}`);
      }
      const blob=await response.blob();if(preview.disposed)return;
      if(!blob.size||!blob.type.startsWith("audio/"))throw new Error("试听响应不是有效音频，请刷新后重试。");
      preview.url=URL.createObjectURL(blob);preview.audio=document.createElement("audio");
      preview.audio.controls=true;preview.audio.preload="auto";preview.audio.src=preview.url;
      preview.audio.setAttribute("aria-label",`${persona.name||persona.alias||"人设"}音色试听`);
      preview.panel=text("div","","persona-voice-preview");
      preview.status=text("p","试听已生成，可播放或下载。","muted");preview.status.setAttribute("aria-live","polite");
      const download=text("a","下载试听音频");download.href=preview.url;download.download="persona-voice-preview.wav";
      preview.panel.append(preview.audio,preview.status,download);
      preview.audio.addEventListener("error",()=>{preview.status.textContent="浏览器无法播放音频，可下载试听；无需重新生成。";});
      preview.audio.addEventListener("playing",()=>{preview.status.textContent="正在播放试听。";});
      preview.audio.addEventListener("ended",()=>{preview.status.textContent="试听播放完毕，可再次播放。";});
    }
    button.closest("article")?.append(preview.panel);
    preview.audio.currentTime=0;
    try{await preview.audio.play();}
    catch(error){
      preview.status.textContent=error.name==="NotAllowedError"?"试听已生成，请点击播放器的播放按钮。":"浏览器无法自动播放，可使用播放器或下载试听。";
      activity(error.message,preview.status.textContent);
    }
  }catch(error){activity(error.message,"这次没能生成试听；可再次点击重试。");}
  finally{preview.busy=false;button.disabled=false;button.textContent=preview.audio?"重新播放试听":"试听已发布音色";}
}
async function loadCorpora(){const result=await api("/api/corpora");state.corpora=result.items||[];const root=$("corpus-list");root.replaceChildren();for(const corpus of state.corpora)root.append(card(`${corpus.corpus_id} · v${corpus.version}`,[`${corpus.tier} · ${corpus.status} · ${corpus.enabled?"启用":"停用"}`,`格式 ${corpus.format} · ${corpus.record_count} 条`,`脱敏 ${corpus.deidentification_status} · 身份置信度 ${corpus.identity_confidence}`,`SHA-256 ${corpus.sha256}`,`健康 ${json(corpus.health||{})}`]));if(!state.corpora.length)empty(root,"尚未注册 Corpus。");}
async function registerCorpus(event){event.preventDefault();const corpusId=$("corpus-id").value.trim(),requestId=crypto.randomUUID(),expectedVersion=Math.max(0,...state.corpora.filter(item=>item.corpus_id===corpusId).map(item=>Number(item.version)||0));const body={request_id:requestId,expected_version:expectedVersion,corpus_id:corpusId,tier:$("corpus-tier").value,path:$("corpus-path").value.trim(),format:$("corpus-format").value,fts_path:$("corpus-fts-path").value.trim()||null,sha256:$("corpus-sha256").value.trim()||null,deidentification_status:"audited_deidentified",identity_confidence:$("corpus-confidence").value,default:$("corpus-default").checked};const result=await api("/api/corpora",{method:"POST",body:json(body)});activity(result,"只读 Corpus 已注册并校验。源文件未修改。");await loadCorpora();}
async function loadPersonasAndArchives(){
  [state.personas,state.archives]=await Promise.all([api("/api/persona-public"),api("/api/qq-admin/archives")]);
  const personaSelect=$("archive-persona"),archiveSelect=$("group-archive");
  const privateArchive=$("endpoint-private-archive"),selectedPrivate=privateArchive.value;
  privateArchive.replaceChildren(new Option("未授权私聊任务",""));
  for(const archive of state.archives.filter(item=>item.status==="ACTIVE"))privateArchive.append(new Option(archive.name||archive.archive_id,archive.archive_id));
  privateArchive.value=selectedPrivate;
  personaSelect.replaceChildren();archiveSelect.replaceChildren();
  for(const persona of state.personas.filter(item=>item.status==="PUBLISHED")){const option=text("option",personaLabel(persona));option.value=persona.stable_id;option.dataset.version=persona.version;personaSelect.append(option);}
  for(const archive of state.archives){const option=text("option",`${archive.name}${archive.is_current?" · 当前":""}`);option.value=archive.archive_id;option.selected=archive.is_current===true;archiveSelect.append(option);}
  const archives=$("archive-list");archives.replaceChildren();
  $("archive-count").textContent=state.archives.length;
  for(const archive of [...state.archives].sort((a,b)=>Number(b.is_current)-Number(a.is_current))){
    const persona=state.personas.find(item=>item.stable_id===archive.persona.stable_id&&item.version===archive.persona.version);
    const badge=statusBadge(archive.is_current?"当前存档":archive.status==="ACTIVE"?"使用中":archive.status,archive.status==="ACTIVE");
    const item=managementCard(archive.name||"未命名存档",badge,{current:archive.is_current});
    item.append(cardFacts([["所属群",archive.group_id||"尚未分配"],["使用人设",`${persona?.name||persona?.alias||archive.persona.stable_id} · v${archive.persona.version}`]]));
    item.append(actions(action("心情与记忆",()=>window.ArchivePersonaState.open(archive,api)),action("功德榜",()=>window.ArchiveTokenFunding.open(archive,api),"secondary")));
    item.append(archive.last_summary?readableText("群聊记忆 · 展开全文",archive.last_summary):text("p","还没有群聊记忆","muted"));
    item.append(technicalDetails("存档技术信息",{archive_id:archive.archive_id,status:archive.status,revision:archive.version,persona:archive.persona}));
    archives.append(item);
  }
  if(!state.archives.length)empty(archives,"默认 Archive 初始化失败，请刷新或查看诊断日志。");
  clearPersonaVoicePreviews(state.personas);
  const personas=$("persona-list");personas.replaceChildren();
  $("persona-count").textContent=state.personas.length;
  const currentPersona=state.archives.find(item=>item.is_current)?.persona;
  const isCurrent=persona=>persona.stable_id===currentPersona?.stable_id&&persona.version===currentPersona?.version;
  for(const persona of [...state.personas].sort((a,b)=>Number(isCurrent(b))-Number(isCurrent(a)))){
    const p=persona.parameters||{},status={PUBLISHED:"已发布",DRAFT:"草稿",VALIDATED:"已校验",SHADOW:"待发布"}[persona.status]||persona.status;
    const item=managementCard(`${persona.name||persona.alias||persona.stable_id} · v${persona.version}`,statusBadge(status,persona.status==="PUBLISHED",persona.status!=="PUBLISHED"));
    if(isCurrent(persona))item.append(text("p","当前存档使用的人设","qq-current-label"));
    if(persona.description?.length>220)item.append(readableText("人物描述 · 展开全文",persona.description));
    else item.append(text("p",persona.description||"暂无人物描述","qq-persona-description"));
    const styles={natural:"自然",concise:"简洁",detailed:"详细",playful:"活泼",formal:"正式"};
    const voicePreference=p.voice_reply_preference===-1?"已禁用":p.voice_reply_preference>0?`自主语音倾向 ${Math.round(p.voice_reply_preference*100)}%`:"按用户要求使用";
    item.append(cardFacts([["回复风格",styles[p.response_style]||p.response_style||"自然"],["自主发言",p.proactive_enabled?"已开启":"未开启"],["语音",voicePreference]]));
    if(p.voice_description)item.append(readableText("音色描述 · 展开全文",p.voice_description));
    const controls=[];
    if(!["authoritative-file","built-in-contract-v1"].includes(persona.binding_source))controls.push(action(persona.status==="PUBLISHED"?"编辑下一版本":"编辑",()=>editPersona(persona),"secondary"));
    if(persona.status==="PUBLISHED"&&persona.parameters?.voice_reply_preference!==-1){let previewButton;previewButton=action("试听已发布音色",()=>previewPublishedPersonaVoice(persona,previewButton),"secondary");controls.push(previewButton);}
    if(persona.status==="DRAFT")controls.push(action("校验",()=>personaTransition(persona,"validate")));
    if(["VALIDATED","SHADOW"].includes(persona.status))controls.push(action("发布",()=>personaTransition(persona,"publish")));
    if(controls.length)item.append(actions(...controls));
    const preview=personaVoicePreviews.get(personaVoicePreviewKey(persona));if(preview?.panel)item.append(preview.panel);
    item.append(technicalDetails("全部参数与技术信息",{stable_id:persona.stable_id,alias:persona.alias,parameters:p,corpus_context:persona.corpus_context||{mode:"none"},binding:persona.binding_source,fingerprint:persona.fingerprint,public_capabilities:persona.public_capabilities||[]}));
    personas.append(item);
  }
  if(!state.personas.length)empty(personas,"没有已发布 Persona。请由 Persona 管理接口创建、校验并发布版本。");
}

const DYNAMICS_ASSISTANT={dynamics_version:1,emotional_stability:.9,event_sensitivity:.2,recovery_rate:.65,decay_rate:.35,baseline_valence:0,baseline_arousal:.25,baseline_energy:.55,belief_persistence:.45,belief_update_threshold:.6,relationship_plasticity:.2,expression_intensity:.25,conflict_tolerance:.8,voice_text_link:"linked"};
const DYNAMICS_HUMAN={dynamics_version:1,emotional_stability:.68,event_sensitivity:.48,recovery_rate:.42,decay_rate:.28,baseline_valence:.12,baseline_arousal:.36,baseline_energy:.62,belief_persistence:.7,belief_update_threshold:.58,relationship_plasticity:.32,expression_intensity:.42,conflict_tolerance:.68,voice_text_link:"linked"};
const DYNAMICS_FIELDS={emotional_stability:"persona-emotional-stability",event_sensitivity:"persona-event-sensitivity",recovery_rate:"persona-recovery-rate",decay_rate:"persona-decay-rate",baseline_valence:"persona-baseline-valence",baseline_arousal:"persona-baseline-arousal",baseline_energy:"persona-baseline-energy",belief_persistence:"persona-belief-persistence",belief_update_threshold:"persona-belief-update-threshold",relationship_plasticity:"persona-relationship-plasticity",expression_intensity:"persona-expression-intensity",conflict_tolerance:"persona-conflict-tolerance"};
function personaDynamicsDefinition(){const result={dynamics_version:Number($("persona-dynamics-version").value),voice_text_link:$("persona-voice-text-link").value};if(!Number.isInteger(result.dynamics_version)||result.dynamics_version<1)throw new Error("人格动力学版本必须是正整数");for(const [key,id] of Object.entries(DYNAMICS_FIELDS)){const raw=Number($(id).value),minimum=key==="baseline_valence"?-100:0;if(!Number.isFinite(raw)||raw<minimum||raw>100)throw new Error(`${$(id).closest("label")?.firstChild?.textContent?.trim()||key}超出允许范围`);result[key]=raw/100;}return result;}
function applyDynamics(value,identity=null){const dynamics={...DYNAMICS_ASSISTANT,...(value||{})};$("persona-dynamics-version").value=dynamics.dynamics_version;$("persona-voice-text-link").value=dynamics.voice_text_link;for(const [key,id] of Object.entries(DYNAMICS_FIELDS))$(id).value=Math.round(Number(dynamics[key])*100);$("persona-dynamics-identity").value=identity?`v${identity.version} · ${identity.fingerprint}`:"";}
function applyDynamicsPreset(kind){const current=Number($("persona-dynamics-version").value)||1,source=kind==="human"?DYNAMICS_HUMAN:DYNAMICS_ASSISTANT;applyDynamics({...source,dynamics_version:current});$("persona-auto-fill-status").textContent=kind==="human"?"已套用真人连续波动预设；保存已有Persona时如数值变化，请提高动力学版本。":"已套用Assistant / Robot稳定预设；保存已有Persona时如数值变化，请提高动力学版本。";}
function personaDefinition(){return {stable_id:$("persona-stable-id").value.trim(),name:$("persona-name-input").value.trim(),alias:$("persona-alias-input").value.trim(),description:$("persona-description").value.trim(),corpus_mode:$("persona-corpus-mode").value,corpus_id:$("persona-corpus-id").value.trim()||null,parameters:{response_style:$("persona-response-style").value,verbosity:Number($("persona-verbosity").value),initiative:Number($("persona-initiative").value),emotion:Number($("persona-emotion").value),intermediate_feedback:$("persona-feedback").checked,proactive_enabled:$("persona-proactive-enabled").checked,unmentioned_reply_probability:Number($("persona-unmentioned-probability").value)/100,voice_reply_preference:$("persona-voice-forbidden").checked?-1:Number($("persona-voice-preference").value)/100,voice_version:Number($("persona-voice-version").value),voice_mode:$("persona-voice-mode").value,voice_description:$("persona-voice-description").value.trim(),voice_sample_artifact_ref:$("persona-voice-sample-ref").value.trim(),voice_sample_transcript:$("persona-voice-sample-transcript").value.trim(),social_style:$("persona-social-style").value,humor:Number($("persona-humor").value),empathy:Number($("persona-empathy").value),assertiveness:Number($("persona-assertiveness").value),emoji_frequency:Number($("persona-emoji-frequency").value),self_disclosure:Number($("persona-self-disclosure").value),relationship_style:$("persona-relationship-style").value,conflict_style:$("persona-conflict-style").value,addressing_style:$("persona-addressing-style").value,speech_traits:$("persona-speech-traits").value.trim(),interests:$("persona-interests").value.trim(),boundaries:$("persona-boundaries").value.trim(),behavior_dynamics:personaDynamicsDefinition()},public_capabilities:$("persona-capabilities-input").value.split(",").map(value=>value.trim()).filter(Boolean),system_prompt:$("persona-system-prompt").value};}
function applyPersonaDraft(persona,{generated=false}={}){const p=persona.parameters||{};if(persona.stable_id&&!$("persona-stable-id").disabled)$("persona-stable-id").value=persona.stable_id;$("persona-name-input").value=persona.name||"";$("persona-alias-input").value=persona.alias||persona.name||"";$("persona-description").value=persona.description||"";$("persona-response-style").value=p.response_style||"natural";$("persona-verbosity").value=p.verbosity??2;$("persona-initiative").value=p.initiative??2;$("persona-emotion").value=p.emotion??2;$("persona-feedback").checked=p.intermediate_feedback!==false;$("persona-proactive-enabled").checked=p.proactive_enabled===true;$("persona-unmentioned-probability").value=Math.round((p.unmentioned_reply_probability??.15)*100);$("persona-voice-forbidden").checked=p.voice_reply_preference===-1;$("persona-voice-preference").disabled=p.voice_reply_preference===-1;$("persona-voice-preference").value=Math.round(Math.max(0,p.voice_reply_preference??0)*100);$("persona-voice-version").value=p.voice_version??persona.voice?.version??1;$("persona-voice-mode").value=p.voice_mode||"disabled";$("persona-voice-description").value=p.voice_description||"";$("persona-voice-sample-ref").value=p.voice_sample_artifact_ref||"";$("persona-voice-sample-transcript").value=p.voice_sample_transcript||"";$("persona-voice-identity").value=persona.voice?`${persona.voice.identity} · v${persona.voice.version} · ${persona.voice.fingerprint}`:"";applyDynamics(p.behavior_dynamics,persona.behavior_dynamics);$("persona-social-style").value=p.social_style||"warm";$("persona-humor").value=p.humor??2;$("persona-empathy").value=p.empathy??3;$("persona-assertiveness").value=p.assertiveness??2;$("persona-emoji-frequency").value=p.emoji_frequency??1;$("persona-self-disclosure").value=p.self_disclosure??1;$("persona-relationship-style").value=p.relationship_style||"balanced";$("persona-conflict-style").value=p.conflict_style||"calm";$("persona-addressing-style").value=p.addressing_style||"contextual";$("persona-speech-traits").value=p.speech_traits||"";$("persona-interests").value=p.interests||"";$("persona-boundaries").value=p.boundaries||"";$("persona-capabilities-input").value=(persona.public_capabilities||[]).join(", ");if(generated&&persona.system_prompt)$("persona-system-prompt").value=persona.system_prompt;}
function resetPersonaForm(){for(const id of ["persona-edit-id","persona-edit-version","persona-stable-id","persona-name-input","persona-alias-input","persona-description","persona-capabilities-input","persona-system-prompt","persona-generation-brief","persona-generation-guidance","persona-voice-description","persona-voice-sample-ref","persona-speech-traits","persona-interests","persona-boundaries","persona-corpus-id","persona-corpus-context"])$(id).value="";$("persona-corpus-mode").value="none";$("persona-stable-id").disabled=false;applyPersonaDraft({parameters:{},public_capabilities:[]});$("persona-auto-fill-status").textContent="";}
function applyPersonaCorpus(persona){const context=persona.corpus_context||{mode:"none"};$("persona-corpus-mode").value=context.mode||"none";$("persona-corpus-id").value=context.corpus_id||"";$("persona-corpus-context").value=json(context);}
function editPersona(persona){$("persona-edit-id").value=persona.stable_id;$("persona-edit-version").value=persona.version;$("persona-stable-id").value=persona.stable_id;$("persona-stable-id").disabled=true;applyPersonaDraft(persona);applyPersonaCorpus(persona);$("persona-system-prompt").value="";openManagementForm("persona-editor","persona-name-input");}
async function autoFillPersona(){const brief=$("persona-generation-brief").value.trim();if(!brief)throw new Error("请先填写总体人物描述");$("persona-auto-fill").disabled=true;$("persona-auto-fill-status").textContent="正在生成…";try{const result=await api("/api/persona-admin/generate",{method:"POST",body:json({brief,guidance:$("persona-generation-guidance").value.trim()})});applyPersonaDraft(result.draft,{generated:true});$("persona-auto-fill-status").textContent="已生成草案，请检查后保存";}finally{$("persona-auto-fill").disabled=false;}}
function uploadPersonaVoice(file){return new Promise((resolve,reject)=>{const xhr=new XMLHttpRequest(),form=new FormData();form.append("file",file,file.name);xhr.open("POST","/api/files");xhr.withCredentials=true;if(state.csrf)xhr.setRequestHeader("X-CSRF-Token",state.csrf);xhr.onload=()=>{let payload={};try{payload=JSON.parse(xhr.responseText);}catch(_){}if(xhr.status>=200&&xhr.status<300)resolve(payload.data);else reject(new Error(payload.error?.message||`HTTP ${xhr.status}`));};xhr.onerror=()=>reject(new Error("语音样本上传失败"));xhr.send(form);});}
async function savePersona(event){event.preventDefault();const id=$("persona-edit-id").value,definition=personaDefinition();let saved;if(id){if(!definition.system_prompt)delete definition.system_prompt;saved=await api(`/api/persona-admin/personas/${encodeURIComponent(id)}`,{method:"PATCH",body:json({expected_version:Number($("persona-edit-version").value),patch:definition})});}else{saved=await api("/api/persona-admin/personas",{method:"POST",body:json({definition})});}const dynamics=saved.behavior_dynamics||{};activity(saved,`${id?"人设草稿版本已保存":"人设草稿已创建"}；动力学 v${dynamics.version??"?"} · fingerprint ${dynamics.fingerprint??"待生成"}。校验并发布后生效。`);resetPersonaForm();await loadPersonasAndArchives();}
async function personaTransition(persona,command){const saved=await api(`/api/persona-admin/personas/${encodeURIComponent(persona.stable_id)}:${command}`,{method:"POST",body:json({expected_version:persona.version})});activity(saved,command==="publish"?"人设版本已发布，无需重启。":"人设校验完成。");await loadPersonasAndArchives();}
function parsePersonaImport(){let value;try{value=JSON.parse($("persona-import-json").value);}catch(error){throw new Error(`PERSONA_IMPORT_JSON_INVALID: ${error.message}`);}if(!value||Array.isArray(value)||typeof value!=="object")throw new Error("PERSONA_IMPORT_INVALID: 根节点必须是 JSON 对象");return value;}
async function previewPersonaImport(){state.personaImport=parsePersonaImport();const preview=await api("/api/persona-admin/import:preview",{method:"POST",body:json(state.personaImport)});$("persona-import-readback").textContent=json(preview);$("persona-import-commit").disabled=false;}
async function commitPersonaImport(){if(!state.personaImport)throw new Error("请先校验预览");const saved=await api("/api/persona-admin/import",{method:"POST",body:json(state.personaImport)});activity(saved,"人设 JSON 已导入为当前账号作用域内的草稿。");state.personaImport=null;$("persona-import-commit").disabled=true;$("persona-import-readback").textContent=json({imported:true,persona:saved});await loadPersonasAndArchives();}

async function loadEndpoints(){
  state.endpoints=(await api("/api/endpoints")).filter(endpoint=>endpoint.data.kind==="qq");
  const select=$("group-endpoint");select.replaceChildren();const none=text("option","暂不绑定 Endpoint");none.value="";select.append(none);
  const published=state.endpoints.filter(endpoint=>endpoint.status==="PUBLISHED");
  for(const endpoint of state.endpoints){const option=text("option",`${endpoint.id} · ${endpoint.status}`);option.value=endpoint.id;option.selected=endpoint.id===published[0]?.id;select.append(option);}
  const grantSelect=$("grant-endpoint");grantSelect.replaceChildren();
  for(const endpoint of state.endpoints.filter(item=>item.status==="PUBLISHED")){const option=text("option",endpoint.id);option.value=endpoint.id;grantSelect.append(option);}
  const root=$("endpoint-list");root.replaceChildren();
  for(const endpoint of state.endpoints){
    const item=card(`QQ Endpoint · ${endpoint.status}`,[endpoint.id,`${endpoint.data.launch_mode} · ${endpoint.data.address||"disabled"}`,`v${endpoint.version} · ingress=${endpoint.data.configuration?.ingress_mode||"callback"}`]);
    const controls=[];
    if(endpoint.status==="DRAFT")controls.push(action("校验",()=>endpointAction(endpoint,"validate")));
    if(endpoint.status==="VALIDATED")controls.push(action("发布",()=>endpointAction(endpoint,"publish")));
    controls.push(action("编辑",()=>editEndpoint(endpoint),"secondary"));
    if(endpoint.status==="PUBLISHED")controls.push(action("功能探测",()=>endpointAction(endpoint,"probe"),"secondary"));
    item.append(actions(...controls));root.append(item);
  }
  if(!state.endpoints.length)empty(root,"尚无 QQ Endpoint。");
}

function grantCommand(input,expectedVersion){const request_id=crypto.randomUUID(),body={request_id,input};if(Number.isInteger(expectedVersion))body.expected_version=expectedVersion;return {method:"POST",contract:true,body:json(body)};}
function groupCommand(configuration){const request_id=crypto.randomUUID();return {method:"POST",contract:true,body:json({request_id,input:{configuration}})};}
async function loadGrants(){state.grants=(await api("/api/qq-admin/recipient-grants",{contract:true})).items||[];const root=$("recipient-grant-list");root.replaceChildren();for(const grant of state.grants){const item=card(`${grant.recipient_type} ${grant.recipient_id} · ${grant.status}`,[`${grant.endpoint_id} · v${grant.version}`,`${grant.allowed_kinds.join(", ")} · auto_reply=${grant.auto_reply}`,`expires=${grant.expires_at}`,`${grant.reason} · ${grant.test_scope}`]);const controls=[];if(grant.status==="DRAFT")controls.push(action("启用",async()=>{activity(await api(`/api/qq-admin/recipient-grants/${encodeURIComponent(grant.grant_id)}:enable`,grantCommand({},grant.version)));await loadGrants();}));if(!["REVOKED","EXPIRED"].includes(grant.status))controls.push(action("撤销",async()=>{activity(await api(`/api/qq-admin/recipient-grants/${encodeURIComponent(grant.grant_id)}:revoke`,grantCommand({},grant.version)));await loadGrants();},"danger"));item.append(actions(...controls));root.append(item);}if(!state.grants.length)empty(root,"尚无 Recipient Grant。");}
async function createGrant(event){event.preventDefault();const allowed_kinds=[];if($("grant-kind-text").checked)allowed_kinds.push("text");if($("grant-kind-file").checked)allowed_kinds.push("file");const endpoint_id=$("grant-endpoint").value,recipient_id=$("grant-recipient").value.trim(),expiry=$("grant-expiry").value,existing=state.grants.find(item=>item.endpoint_id===endpoint_id&&item.recipient_type==="group"&&item.recipient_id===recipient_id),expected=existing&&["REVOKED","EXPIRED"].includes(existing.status)?existing.version:0,input={endpoint_id,recipient_type:"group",recipient_id,allowed_kinds,auto_reply:$("grant-auto-reply").checked,expires_at:expiry?new Date(expiry).toISOString():null,reason:$("grant-reason").value.trim(),test_scope:$("grant-scope").value.trim()};activity(await api("/api/qq-admin/recipient-grants",grantCommand(input,expected)));await loadGrants();}

async function loadGroups(){
  state.groups=await api("/api/qq-admin/groups");
  const recent=$("recent-group"),root=$("group-list");recent.replaceChildren();root.replaceChildren();
  for(const group of state.groups){
    const option=text("option",`群 ${group.group_id}`);option.value=group.group_id;recent.append(option);
    const active=group.archives.find(archive=>archive.is_active);
    const persona=state.personas.find(item=>item.stable_id===active?.persona.stable_id);
    const item=card(`QQ群 ${group.group_id}${group.is_admin?" · 管理群":""}`,[
      `参与状态：${group.participate?"已加入":"已退出"}`,
      `Archive：${active?.name||group.active_archive_id||"—"}`,
      `人设: ${persona?.name||active?.persona_label||"—"}`,
      `Endpoint: ${group.endpoint_id||"未绑定"}`,`Archive 数量: ${group.archives.length}`,
    ]);
    const archivePicker=document.createElement("select");archivePicker.setAttribute("aria-label",`切换群 ${group.group_id} 的 Archive`);
    for(const archive of state.archives.filter(item=>!item.group_id||item.group_id===group.group_id)){const archiveOption=text("option",archive.name);archiveOption.value=archive.archive_id;archiveOption.selected=archive.archive_id===group.active_archive_id;archivePicker.append(archiveOption);}
    item.append(actions(
      archivePicker,
      action("切换",async()=>{activity(await api(`/api/qq-admin/groups/${group.group_id}:switch`,groupCommand({archive_id:archivePicker.value})));await loadGroups();}),
      action("详情",()=>activity(group),"secondary"),
      action(group.is_admin?"取消管理群":"设为管理群",async()=>{activity(await api(`/api/qq-admin/groups/${group.group_id}:admin`,groupCommand({enabled:!group.is_admin})));await loadGroups();},"secondary"),
      action(group.participate?"退出群":"重新加入",async()=>{if(group.participate){activity(await api(`/api/qq-admin/groups/${group.group_id}:leave`,groupCommand({expected_version:group.version})));}else{activity(await api(`/api/qq-admin/groups/${group.group_id}:join`,groupCommand({archive_id:group.active_archive_id,endpoint_id:group.endpoint_id})));}await loadGroups();},group.participate?"danger":"")
    ));
    root.append(item);
  }
  if(!state.groups.length){empty(root,"尚无 QQ 群配置。先创建 Archive，再加入群。");recent.append(text("option","尚无群组"));}
}

async function loadRecent(){
  const group=$("recent-group").value,root=$("recent-list");
  if(!group||!/^\d+$/.test(group)){empty(root,"请选择已配置 QQ 群。");return;}
  const rows=await api(`/api/qq-admin/groups/${encodeURIComponent(group)}/recent?limit=${encodeURIComponent($("recent-limit").value)}`);root.replaceChildren();
  for(const row of rows){const lines=[`message=${row.message_key} · watermark=${row.watermark}`,`handle=${row.handle_id}`,`endpoint=${row.endpoint_id} · bot=${row.bot_identity}`,`inbox=${row.inbox_status}`];if(row.patrol_action)lines.push(`巡逻=${row.patrol_action} · ${row.patrol_reason||"未提供原因"}`);root.append(card(`${localTime(row.time)} · ${row.operation_status}`,lines));}
  if(!rows.length)empty(root,"该群尚无真实 QQ 入站会话。");
}

function renderLogs(){
  const query=$("log-search").value.toLowerCase(),root=$("qq-logs");root.replaceChildren();
  for(const event of state.logs.filter(item=>!query||json(item).toLowerCase().includes(query))){const row=text("div","",`log-row ${event.level==="ERROR"?"error":""}`);row.append(text("time",localTime(event.time)),text("strong",event.level),text("span",`${event.category} · ${event.event}`),text("code",json({group_id:event.group_id,archive_id:event.archive_id,endpoint_id:event.endpoint_id,data:event.data})));root.append(row);}
  if(!root.children.length)root.append(text("p","暂无匹配的真实 QQ 事件。","empty-state"));
}
async function loadLogs(){const params=new URLSearchParams({limit:"300"});if($("log-category").value)params.set("category",$("log-category").value);if($("log-level").value)params.set("level",$("log-level").value);state.logs=await api(`/api/qq-admin/events?${params}`);renderLogs();}

async function createArchive(event){event.preventDefault();const option=$("archive-persona").selectedOptions[0];const created=await api("/api/qq-admin/archives",{method:"POST",body:json({name:$("archive-name").value.trim(),persona_id:option.value,persona_version:Number(option.dataset.version)})});$("archive-name").value="";activity(created);await Promise.all([loadPersonasAndArchives(),loadGroups()]);}
async function joinGroup(event){event.preventDefault();const group=$("group-id").value.trim();activity(await api(`/api/qq-admin/groups/${encodeURIComponent(group)}:join`,groupCommand({archive_id:$("group-archive").value,endpoint_id:$("group-endpoint").value||null})));$("group-id").value="";await loadGroups();}
async function createEndpoint(event){
  event.preventDefault();const configuration={ingress_mode:$("endpoint-ingress").value,max_text_part_length:Number($("endpoint-part-limit").value),request_timeout_seconds:Number($("endpoint-timeout").value),voice_request_timeout_seconds:Number($("endpoint-voice-timeout").value),outbound_enabled:$("endpoint-outbound").checked,default_persona_id:state.personas.find(item=>item.status==="PUBLISHED"&&item.stable_id==="default-qq-assistant-v1")?.stable_id||"default-qq-assistant-v1"};
  const optional={websocket_url:$("endpoint-websocket").value,bot_identity:$("endpoint-bot").value,login_ui_url:$("endpoint-login-ui").value,callback_secret_purpose:$("endpoint-callback-purpose").value,outbound_secret_purpose:$("endpoint-outbound-purpose").value};for(const [key,value] of Object.entries(optional))if(value)configuration[key]=value;
  const input={address:$("endpoint-address").value,launch_mode:$("endpoint-mode").value,configuration};
  configuration.private_archive_id=$("endpoint-private-archive").value||null;
  configuration.allowed_private_users=$("endpoint-private-users").value.split(/[,，\s]+/).map(value=>value.trim()).filter(Boolean);
  const saved=state.editingEndpoint?await api(`/api/endpoints/${encodeURIComponent(state.editingEndpoint.id)}`,{method:"PATCH",body:json({expected_version:state.editingEndpoint.version,patch:input})}):await api("/api/endpoints",{method:"POST",body:json({kind:"qq",...input})});activity(saved);resetEndpointForm();await loadEndpoints();
}
function editEndpoint(endpoint){const c=endpoint.data.configuration||{};state.editingEndpoint=endpoint;$("endpoint-address").value=endpoint.data.address||"";$("endpoint-mode").value=endpoint.data.launch_mode||"external";$("endpoint-ingress").value=c.ingress_mode||"callback";$("endpoint-websocket").value=c.websocket_url||"";$("endpoint-bot").value=c.bot_identity||"";$("endpoint-login-ui").value=c.login_ui_url||"";$("endpoint-callback-purpose").value=c.callback_secret_purpose||"";$("endpoint-outbound-purpose").value=c.outbound_secret_purpose||"";$("endpoint-part-limit").value=c.max_text_part_length||1500;$("endpoint-timeout").value=c.request_timeout_seconds||10;$("endpoint-voice-timeout").value=c.voice_request_timeout_seconds||60;$("endpoint-private-archive").value=c.private_archive_id||"";$("endpoint-private-users").value=(c.allowed_private_users||[]).join(", ");$("endpoint-outbound").checked=c.outbound_enabled===true;$("endpoint-submit").textContent="保存 Endpoint 修改";$("endpoint-reset").classList.remove("hidden");$("endpoint-address").focus();}
function resetEndpointForm(){state.editingEndpoint=null;$("endpoint-form").reset();$("endpoint-part-limit").value=1500;$("endpoint-timeout").value=10;$("endpoint-voice-timeout").value=60;$("endpoint-private-archive").value="";$("endpoint-private-users").value="";$("endpoint-submit").textContent="创建 QQ Endpoint 草稿";$("endpoint-reset").classList.add("hidden");}
async function endpointAction(endpoint,command){activity(await api(`/api/endpoints/${endpoint.id}:${command}`,{method:"POST",body:json({expected_version:endpoint.version})}));await Promise.all([loadEndpoints(),loadSummary(false)]);}
async function storeSecret(event){event.preventDefault();const purpose=$("secret-purpose").value.trim(),input=$("secret-value"),request_id=crypto.randomUUID();try{let version=0;try{version=(await api(`/api/secrets/${encodeURIComponent(purpose)}`)).version;}catch(_){}const saved=await api(`/api/secrets/${encodeURIComponent(purpose)}`,{method:"PUT",body:json({purpose,secret_value:input.value,expected_version:version,request_id})});$("secret-status").textContent=`已保存 ${saved.secret_ref} · v${saved.version}`;}finally{input.value="";}}

function policyPath(){return "/api/qq-admin/groups/global/interaction-policy";}
function policyReadback(value){$("interaction-policy-readback").textContent=json(value);}
function applyPolicyView(value){const policy=value?.policy||value?.interaction_policy||value;if(Number.isInteger(value?.version))$("policy-version").value=value.version;if(Number.isInteger(policy?.cooldown_seconds))$("policy-cooldown").value=policy.cooldown_seconds;if(Number.isInteger(policy?.daily_limit))$("policy-daily-limit").value=policy.daily_limit;if(typeof policy?.background_media_understanding==="boolean")$("policy-background-enabled").checked=policy.background_media_understanding;if(typeof policy?.background_media_idle_only==="boolean")$("policy-background-idle").checked=policy.background_media_idle_only;if(policy?.background_media_strategy)$("policy-background-strategy").value=policy.background_media_strategy;if(Number.isInteger(policy?.background_media_priority))$("policy-background-priority").value=policy.background_media_priority;if(Number.isInteger(policy?.background_media_max_concurrency))$("policy-background-concurrency").value=policy.background_media_max_concurrency;if(Number.isInteger(policy?.background_media_queue_limit))$("policy-background-queue").value=policy.background_media_queue_limit;if(Number.isInteger(policy?.background_media_budget_per_hour))$("policy-background-hourly").value=policy.background_media_budget_per_hour;if(policy?.background_media_budget_scope)$("policy-background-budget-scope").value=policy.background_media_budget_scope;if(Number.isInteger(policy?.background_media_daily_job_budget))$("policy-background-daily-jobs").value=policy.background_media_daily_job_budget;if(Number.isInteger(policy?.background_media_daily_token_budget))$("policy-background-daily-tokens").value=policy.background_media_daily_token_budget;if(Number.isInteger(policy?.background_media_max_tokens_per_job))$("policy-background-max-tokens").value=policy.background_media_max_tokens_per_job;if(Number.isInteger(policy?.background_media_ttl_seconds))$("policy-background-ttl").value=policy.background_media_ttl_seconds;if(typeof policy?.background_file_content_enabled==="boolean")$("policy-background-file-content").checked=policy.background_file_content_enabled;policyReadback(value);}
async function readInteractionPolicy(){applyPolicyView(await api(policyPath()));}
async function saveInteractionPolicy(event){event.preventDefault();const policy={reply_mode:"patrol",patrol_enabled:true,cooldown_seconds:Number($("policy-cooldown").value),daily_limit:Number($("policy-daily-limit").value),mention_strategy:"llm",feedback_mode:"social",background_media_understanding:$("policy-background-enabled").checked,background_media_idle_only:$("policy-background-idle").checked,background_media_strategy:$("policy-background-strategy").value,background_media_priority:Number($("policy-background-priority").value),background_media_max_concurrency:Number($("policy-background-concurrency").value),background_media_queue_limit:Number($("policy-background-queue").value),background_media_budget_per_hour:Number($("policy-background-hourly").value),background_media_budget_scope:$("policy-background-budget-scope").value,background_media_daily_job_budget:Number($("policy-background-daily-jobs").value),background_media_daily_token_budget:Number($("policy-background-daily-tokens").value),background_media_max_tokens_per_job:Number($("policy-background-max-tokens").value),background_media_ttl_seconds:Number($("policy-background-ttl").value),background_file_content_enabled:$("policy-background-file-content").checked},version=Number($("policy-version").value);const result=await api(policyPath(),{method:"PUT",body:json({expected_version:version,policy})});applyPolicyView(result);}
async function readBackgroundJobs(){const value=await api("/api/background-media/jobs?limit=100");$("background-media-jobs-readback").textContent=json(value);}
async function previewPatrol(){const result=await api(policyPath());policyReadback({...result,preview:"真实巡查由新消息触发；本操作不调用模型或发送 QQ 消息。"});}

document.querySelectorAll("[data-section]").forEach(button=>button.addEventListener("click",()=>{showSection(button.dataset.section);if(button.dataset.section==="logs")loadLogs().catch(error=>activity(error.message));}));
$("refresh-status").addEventListener("click",()=>loadSummary(true).catch(error=>activity(error.message)));
$("refresh-groups").addEventListener("click",()=>loadGroups().catch(error=>activity(error.message)));
$("refresh-archives").addEventListener("click",()=>loadPersonasAndArchives().catch(error=>activity(error.message)));
$("new-persona").addEventListener("click",()=>{resetPersonaForm();openManagementForm("persona-editor","persona-generation-brief");});
$("new-archive").addEventListener("click",()=>openManagementForm("archive-creator","archive-name"));
$("refresh-recent").addEventListener("click",()=>loadRecent().catch(error=>activity(error.message)));
$("refresh-logs").addEventListener("click",()=>loadLogs().catch(error=>activity(error.message)));
$("refresh-endpoints").addEventListener("click",()=>loadEndpoints().catch(error=>activity(error.message)));
$("refresh-grants").addEventListener("click",()=>loadGrants().catch(error=>activity(error.message)));
$("log-category").addEventListener("change",()=>loadLogs().catch(error=>activity(error.message)));
$("log-level").addEventListener("change",()=>loadLogs().catch(error=>activity(error.message)));
$("log-search").addEventListener("input",renderLogs);
$("recent-group").addEventListener("change",()=>loadRecent().catch(error=>activity(error.message)));
$("recent-limit").addEventListener("change",()=>loadRecent().catch(error=>activity(error.message)));
$("archive-form").addEventListener("submit",event=>createArchive(event).catch(error=>activity(error.message)));
$("persona-form").addEventListener("submit",event=>savePersona(event).catch(error=>activity(error.message)));
$("persona-dynamics-assistant-preset").addEventListener("click",()=>applyDynamicsPreset("assistant"));
$("persona-dynamics-human-preset").addEventListener("click",()=>applyDynamicsPreset("human"));
$("corpus-form").addEventListener("submit",event=>registerCorpus(event).catch(error=>activity(error.message)));
$("persona-form-reset").addEventListener("click",resetPersonaForm);
$("persona-auto-fill").addEventListener("click",()=>autoFillPersona().catch(error=>{$("persona-auto-fill-status").textContent=error.message;}));
$("persona-voice-sample-file").addEventListener("change",async event=>{const file=event.target.files?.[0];if(!file)return;$("persona-auto-fill-status").textContent="正在上传音频…";try{const uploaded=await uploadPersonaVoice(file);const ref=uploaded?.artifact_ref||`artifact:${uploaded?.id||""}`;if(ref==="artifact:")throw new Error("上传结果缺少 ArtifactRef");$("persona-voice-sample-ref").value=ref;$("persona-voice-mode").value="clone";$("persona-auto-fill-status").textContent="克隆参考音频已上传";}catch(error){$("persona-auto-fill-status").textContent=error.message;}});
$("persona-import-preview").addEventListener("click",()=>previewPersonaImport().catch(error=>{$("persona-import-readback").textContent=json({error:error.message});$("persona-import-commit").disabled=true;state.personaImport=null;}));
$("persona-import-commit").addEventListener("click",()=>commitPersonaImport().catch(error=>{$("persona-import-readback").textContent=json({error:error.message});}));
$("persona-import-file").addEventListener("change",async event=>{const file=event.target.files?.[0];if(!file)return;$("persona-import-json").value=await file.text();state.personaImport=null;$("persona-import-commit").disabled=true;});
$("group-join-form").addEventListener("submit",event=>joinGroup(event).catch(error=>activity(error.message)));
$("endpoint-form").addEventListener("submit",event=>createEndpoint(event).catch(error=>activity(error.message)));
$("endpoint-reset").addEventListener("click",resetEndpointForm);
$("persona-voice-forbidden").addEventListener("change",()=>{$("persona-voice-preference").disabled=$("persona-voice-forbidden").checked;});
$("recipient-grant-form").addEventListener("submit",event=>createGrant(event).catch(error=>activity(error.message)));
$("secret-form").addEventListener("submit",event=>storeSecret(event).catch(error=>activity(error.message)));
$("interaction-policy-form").addEventListener("submit",event=>saveInteractionPolicy(event).catch(error=>policyReadback({error:error.message})));
$("policy-read").addEventListener("click",()=>readInteractionPolicy().catch(error=>policyReadback({error:error.message})));
$("background-media-jobs-read").addEventListener("click",()=>readBackgroundJobs().catch(error=>{$("background-media-jobs-readback").textContent=json({error:error.message});}));
$("language-toggle").addEventListener("click",()=>{uiLanguage=uiLanguage==="zh"?"en":"zh";localStorage.setItem(LANG_KEY,uiLanguage);applyLanguage();});
document.addEventListener("visibilitychange",pruneLoginWindows);
window.ArchivePersonaState?.bind(api);
window.ArchiveTokenFunding?.bind(api);

languageObserver.observe(document.body,{childList:true,subtree:true});applyLanguage();showSection(location.hash.slice(1)||"status");
window.addEventListener("hashchange",()=>{const section=location.hash.slice(1);if(document.getElementById(`section-${section}`))showSection(section);});
(async()=>{await establishSession();await Promise.all([loadEndpoints(),loadPersonasAndArchives(),loadCorpora()]);await loadGroups();await Promise.all([loadSummary(true),loadLogs(),loadRecent(),loadGrants(),readInteractionPolicy()]);$("notice").textContent="QQ 控制面已连接。QQ 账号状态仍以 OneBot 实时回读为准。";applyLanguage();})().catch(error=>{activity(error.message);$("health").textContent="控制面不可用";$("health").className="status offline";$("notice").textContent="启动或授权失败，请查看操作结果。";applyLanguage();});
