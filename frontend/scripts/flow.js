(function(){
    var NS='http://www.w3.org/2000/svg';
    var SPEED_KEY='library_dashboard_flow_speed_v1';
    var PLANE_D='M 9.2 0 L 2.2 -2.1 L -3.4 -8.2 L -5.2 -7.4 L -2.1 -1.9 L -6.8 -1.4 L -8.6 -3.8 L -9.8 -3.3 L -8.4 0 L -9.8 3.3 L -8.6 3.8 L -6.8 1.4 L -2.1 1.9 L -5.2 7.4 L -3.4 8.2 L 2.2 2.1 Z';
    var SIM_FLIGHTS=[
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'你好在吗',excerpt:'你好在吗',reply_text:'您好！请问有什么图书馆相关问题需要咨询？',
            filter_label:'问候直返',filter_reason_label:'内置问候词精确匹配',stage_label:'问候零延迟直返',severity:'good',outbound_label:'微信实发',
            outbound_cls:'good',duration_ms:12,gate_id:'gate_instant',gate_label:'零延迟直返',waypoints:['inbound','filter','gate_instant'],
            waypoint_labels:['微信入站','前置过滤','零延迟直返'],edges:['e_in_flt','e_flt_instant'],detail_summary:'内置问候词精确匹配',tone:'green',
            status:'landed',simulated:true},
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'图书馆周末几点开门？',excerpt:'图书馆周末几点开门？',
            reply_text:'图书馆周一至周日 8:00–22:00 开放，法定节假日开放时间另行通知。',filter_label:'普通提问',filter_reason_label:'有效提问文本',
            stage_label:'Tier 1 精确别名',severity:'good',preset_id:'开馆时间',outbound_label:'微信实发',outbound_cls:'good',duration_ms:18,
            gate_id:'gate_instant',gate_label:'零延迟直返',waypoints:['inbound','filter','scheduler','tier1a','gate_instant'],
            waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1a 快道','零延迟直返'],edges:['e_in_flt','e_flt_sch','e_sch_t1a','e_t1a_instant'],
            detail_summary:'命中模板：开馆时间',tone:'green',status:'landed',simulated:true},
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'手机上怎么把借的书延长借期',excerpt:'手机上怎么把借的书延长借期',
            reply_text:'关注服务号后进入「我的借阅」即可在线办理续借，每册图书可在到期前续借一次。',filter_label:'普通提问',filter_reason_label:'有效提问文本',
            stage_label:'Tier 1 决策预设',severity:'good',decision_route_label:'公开咨询',decision_confidence:0.94,preset_id:'图书续借',
            outbound_label:'微信实发',outbound_cls:'good',duration_ms:860,gate_id:'gate_preset',gate_label:'预设与引导答复',waypoints:['inbound',
                'filter','scheduler','tier1b','gate_preset'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','预设与引导答复'],edges:['e_in_flt',
                'e_flt_sch','e_sch_t1b','e_t1b_preset'],detail_summary:'决策：公开咨询 0.94 · 命中模板：图书续借',tone:'green',status:'landed',
            simulated:true},
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'研讨室最多能预约几个小时？',excerpt:'研讨室最多能预约几个小时？',
            reply_text:'研讨室单次最长可预约 4 小时，需提前在图书馆预约系统提交申请并按时签到。',filter_label:'普通提问',filter_reason_label:'有效提问文本',
            stage_label:'Tier 2 简短答复',severity:'good',decision_route_label:'公开咨询',decision_confidence:0.91,section_title:'研讨室预约规则',
            outbound_label:'微信实发',outbound_cls:'good',duration_ms:1420,gate_id:'gate_rag',gate_label:'RAG 知识答复',waypoints:['inbound',
                'filter','scheduler','tier1b','tier2','gate_rag'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','Tier 2 RAG',
                'RAG 知识答复'],edges:['e_in_flt','e_flt_sch','e_sch_t1b','e_t1b_t2','e_t2_rag'],detail_summary:'决策：公开咨询 0.91 · 知识出处：《研讨室预约规则》',
            tone:'teal',status:'landed',simulated:true},
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'这个怎么办理啊',excerpt:'这个怎么办理啊',
            reply_text:'请问您具体想咨询哪项业务（例如借阅证办理、图书预约、研讨室预约或电子资源访问）？',filter_label:'普通提问',filter_reason_label:'有效提问文本',
            stage_label:'Tier 1 单次澄清',severity:'ochre',decision_route_label:'补充澄清',decision_confidence:0.86,outbound_label:'微信实发',
            outbound_cls:'good',duration_ms:940,gate_id:'gate_clarify',gate_label:'单次澄清追问',waypoints:['inbound','filter','scheduler',
                'tier1b','gate_clarify'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策','单次澄清追问'],edges:['e_in_flt','e_flt_sch',
                'e_sch_t1b','e_t1b_clarify'],detail_summary:'决策：补充澄清 0.86',tone:'ochre',status:'landed',simulated:true},
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'我的借阅证扣费有误麻烦查一下',excerpt:'我的借阅证扣费有误麻烦查一下',
            reply_text:'您的问题涉及个人借阅记录核查，已转交馆员人工跟进，工作人员将尽快回复您。',filter_label:'普通提问',filter_reason_label:'有效提问文本',stage_label:'决策转人工',
            severity:'ochre',decision_route_label:'人工跟进',decision_confidence:0.95,case_kind_label:'馆员待办工单',case_status_label:'待人工处理',
            staff_case_id:0,outbound_label:'影子留存',outbound_cls:'ochre',duration_ms:980,gate_id:'gate_staff',gate_label:'馆员人工工单',
            waypoints:['inbound','filter','scheduler','tier1b','gate_staff'],waypoint_labels:['微信入站','前置过滤','合批调度','Tier 1b 决策',
                '馆员人工工单'],edges:['e_in_flt','e_flt_sch','e_sch_t1b','e_t1b_staff'],detail_summary:'决策：人工跟进 0.95 · 馆员待办工单',tone:'ochre',
            status:'landed',simulated:true},
        {seq:0,time_hms:'演示',time_utc8:'演示试飞',message_text:'二楼东侧有同学晕倒需要急救',excerpt:'二楼东侧有同学晕倒需要急救',
            reply_text:'已收到您的紧急求助并同步值班馆员，请立即拨打校医院急救电话或联系附近保安工作人员！',filter_label:'紧急热线',filter_reason_label:'安全/医疗紧急词硬规则',
            stage_label:'硬正则紧急热线',severity:'urgent',case_kind_label:'紧急工单',case_status_label:'待人工处理',staff_case_id:0,
            outbound_label:'微信实发',outbound_cls:'good',duration_ms:9,gate_id:'gate_emergency',gate_label:'紧急热线直通',waypoints:['inbound',
                'filter','gate_emergency'],waypoint_labels:['微信入站','前置过滤','紧急热线直通'],edges:['e_in_flt','e_flt_emg'],
            detail_summary:'安全/医疗紧急词硬规则 · 紧急工单',tone:'rust',status:'landed',simulated:true}
    ];
    var pollTimer=null,rafId=0,focusTimer=0,simTimers=[],bootTimers=[],mountedPanel=null;
    function clearTimers(arr){while(arr.length){clearTimeout(arr.pop());}}
    function stopAll(){
        if(pollTimer){clearInterval(pollTimer);pollTimer=null;}
        if(rafId){cancelAnimationFrame(rafId);rafId=0;}
        if(focusTimer){clearTimeout(focusTimer);focusTimer=0;}
        clearTimers(simTimers);
        clearTimers(bootTimers);
    }

    function elNS(tag,cls){
        var n=document.createElementNS(NS,tag);
        if(cls)n.setAttribute('class',cls);
        return n;
    }

    function mk(tag,cls,txt){
        var n=document.createElement(tag);
        if(cls)n.className=cls;
        if(txt!==undefined&&txt!==null)n.textContent=String(txt);
        return n;
    }

    function reducedMotion(){
        try{
            return !!(window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        }catch(e){return false;}
    }

    function measureTextPx(str,cjkPx,asciiPx){
        var w=0;
        for(var i=0;i<str.length;i++){w+=str.charCodeAt(i)>127?cjkPx:asciiPx;}
        return w;
    }

    function trimChars(str,maxLen){
        var s=String(str||'').replace(/\s+/g,' ').trim();
        return s.length<=maxLen?s:(s.slice(0,maxLen-1)+'…');
    }

    function readSavedSpeed(){
        try{
            var v=parseFloat(window.localStorage?window.localStorage.getItem(SPEED_KEY):'1');
            return (v===0.25||v===0.5||v===1||v===2||v===4)?v:1;
        }catch(e){return 1;}
    }

    function writeSavedSpeed(v){
        try{
            if(window.localStorage)window.localStorage.setItem(SPEED_KEY,String(v));
        }catch(e){}
    }

    function init(){
        var panel=document.getElementById('flow-radar-panel');
        if(!panel||panel===mountedPanel)return;
        stopAll();
        mountedPanel=panel;
        var svg=document.getElementById('flow-radar-svg');
        var stageWrap=document.getElementById('flow-stage-wrap');
        var trailsLayer=document.getElementById('flow-trails-layer');
        var pulsesLayer=document.getElementById('flow-pulses-layer');
        var aircraftLayer=document.getElementById('flow-aircraft-layer');
        var stripList=document.getElementById('flow-strip-list');
        var emptyNote=document.getElementById('flow-empty-note');
        var detailCard=document.getElementById('flow-detail-card');
        var statusWrap=document.getElementById('flow-live-status');
        var statusText=document.getElementById('flow-live-status-text');
        var summaryChip=document.getElementById('flow-strip-summary');
        var liveBtn=document.getElementById('flow-live-toggle');
        var replayBtn=document.getElementById('flow-replay-btn');
        var demoBtn=document.getElementById('flow-demo-btn');
        var speedGroup=document.getElementById('flow-speed-group');
        var filterChip=document.getElementById('flow-node-filter-chip');
        var filterText=document.getElementById('flow-node-filter-text');
        var filterClear=document.getElementById('flow-node-filter-clear');
        if(!svg||!trailsLayer||!pulsesLayer||!aircraftLayer)return;
        var feedUrl=panel.getAttribute('data-feed-url')||'/dashboard/flow/feed';
        var seed={latest_seq:0,latest_run_id:0,active_batches:{active_total:0},counts:{gates:{},edges:{}},items:[]};
        try{
            var raw=panel.getAttribute('data-seed');
            if(raw)seed=JSON.parse(raw);
        }catch(e){}
        var latestSeq=Number(seed.latest_seq||0);
        var latestRunId=Number(seed.latest_run_id||0);
        var flightsBySeq=Object.create(null);
        var flightOrder=[];
        var activeFlights=[];
        var pulses=[];
        var liveOn=true,inFlightPoll=false,selectedNode='',selectedSeq=null,currentDetailItem=null;
        var polls=0,nextPageQuery='';
        var speedMult=readSavedSpeed(),lastTickNow=0;
        var pathCache=Object.create(null),nodePos=Object.create(null),edgeMeta=Object.create(null);
        [].slice.call(svg.querySelectorAll('.flow-corridor')).forEach(function(g){
            var eid=g.getAttribute('data-edge');
            var p=g.querySelector('.flow-corridor-base');
            if(eid&&p){
                pathCache[eid]=p;
                edgeMeta[eid]={g:g,from:g.getAttribute('data-from')||'',to:g.getAttribute('data-to')||''};
            }
        });
        [].slice.call(svg.querySelectorAll('[data-node]')).forEach(function(g){
            var nid=g.getAttribute('data-node');
            if(nid)nodePos[nid]={g:g,x:parseFloat(g.getAttribute('data-x')||'0'),y:parseFloat(g.getAttribute('data-y')||'0')};
        });
        function applySpeed(val){
            var v=parseFloat(val);
            if(!(v===0.25||v===0.5||v===1||v===2||v===4))v=1;
            speedMult=v;
            writeSavedSpeed(v);
            panel.style.setProperty('--flow-airway-dur',(3.6/v).toFixed(2)+'s');
            panel.style.setProperty('--flow-orbit-dur',(6.0/v).toFixed(2)+'s');
            if(speedGroup){
                [].slice.call(speedGroup.querySelectorAll('.flow-speed-btn')).forEach(function(btn){
                    btn.setAttribute('aria-pressed',parseFloat(btn.getAttribute('data-speed')||'1')===v?'true':'false');
                });
            }
        }
        function upsertFlight(item){
            if(!item||!item.seq)return;
            var k=String(item.seq);
            if(!flightsBySeq[k]){
                var i=0;
                while(i<flightOrder.length&&flightOrder[i]>item.seq)i++;
                if(i>=40)return;
                flightOrder.splice(i,0,item.seq);
                if(flightOrder.length>40)delete flightsBySeq[String(flightOrder.pop())];
            }
            flightsBySeq[k]=item;
        }
        (seed.items||[]).forEach(function(it){
            if(it&&it.seq){flightsBySeq[String(it.seq)]=it;flightOrder.push(it.seq);}
        });
        if(flightOrder.length){
            selectedSeq=flightOrder[0];
            currentDetailItem=flightsBySeq[String(flightOrder[0])]||null;
        }
        function setLiveState(kind,text){
            if(!statusWrap||!statusText)return;
            statusWrap.classList.toggle('is-paused',kind==='paused');
            statusWrap.classList.toggle('is-error',kind==='error');
            statusText.textContent=text;
        }
        function updateCountsUI(counts,activeBatches){
            if(counts&&counts.gates){
                Object.keys(counts.gates).forEach(function(gid){
                    var el=svg.querySelector('[data-gate-count="'+gid+'"]');
                    if(el)el.textContent=Number(counts.gates[gid]||0).toLocaleString();
                });
            }
            if(counts&&counts.edges){
                var maxE=0;
                Object.keys(counts.edges).forEach(function(k){var v=Number(counts.edges[k]||0);if(v>maxE)maxE=v;});
                Object.keys(counts.edges).forEach(function(eid){
                    var em=edgeMeta[eid];
                    if(!em)return;
                    var v=Number(counts.edges[eid]||0);
                    em.g.classList.toggle('is-busy',v>0);
                    var p=pathCache[eid];
                    if(p&&maxE>0&&v>0){
                        p.setAttribute('stroke-width',(1.35+(v/maxE)*2.0).toFixed(2));
                    }
                });
            }
            if(activeBatches){
                var tot=Number(activeBatches.active_total||0);
                var pill=svg.querySelector('[data-active-pill="scheduler"]');
                var cntEl=svg.querySelector('[data-active-count="scheduler"]');
                var holdEl=svg.querySelector('[data-hold-ring="scheduler"]');
                if(cntEl)cntEl.textContent='在途 '+tot;
                if(pill)pill.setAttribute('opacity',tot>0?'1':'0');
                if(holdEl)holdEl.classList.toggle('is-holding',tot>0);
                if(summaryChip)summaryChip.textContent='在途 '+tot+' · 统计口径近 7 日';
            }
        }
        function scrollToVisualizer(){
            var target=panel||stageWrap;
            if(!target||typeof target.scrollIntoView!=='function')return false;
            if(typeof target.getBoundingClientRect==='function'){
                var minTop=0;
                var topbar=document.querySelector?document.querySelector('.workspace-topbar'):null;
                if(topbar&&typeof topbar.getBoundingClientRect==='function'){
                    var tr=topbar.getBoundingClientRect();
                    if(tr&&tr.height>0&&tr.bottom>0)minTop=tr.bottom;
                }
                var pr=target.getBoundingClientRect();
                var sr=(stageWrap&&typeof stageWrap.getBoundingClientRect==='function')?stageWrap.getBoundingClientRect():pr;
                var vpH=window.innerHeight||(document.documentElement&&document.documentElement.clientHeight)||0;
                if(vpH>0&&pr.top>=minTop&&sr.top>=minTop&&sr.bottom<=vpH)return false;
            }
            var beh=reducedMotion()?'auto':'smooth';
            try{target.scrollIntoView({behavior:beh,block:'start'});}catch(e){target.scrollIntoView(true);}
            return beh==='smooth';
        }
        function focusAndReplay(item){
            if(!item)return;
            selectedSeq=item.seq||null;
            renderDetail(item);
            renderStrip();
            if(focusTimer){clearTimeout(focusTimer);focusTimer=0;}
            if(scrollToVisualizer()){
                focusTimer=setTimeout(function(){focusTimer=0;launchFlight(item,{replay:true,quiet:true});},260);
            }else{
                launchFlight(item,{replay:true,quiet:true});
            }
        }
        function renderDetail(item){
            if(!detailCard||!item)return;
            currentDetailItem=item;
            while(detailCard.firstChild)detailCard.removeChild(detailCard.firstChild);
            var head=mk('div','flow-detail-head');
            var badges=mk('div','flow-detail-badges');
            var tf=item.time_utc8||item.time_hms||'--';
            if(item.time_hms&&String(tf).indexOf(item.time_hms)<0)tf=tf+' ('+item.time_hms+')';
            badges.appendChild(mk('time','flow-detail-time',tf));
            var sev=item.severity||'muted';
            if(sev!=='good'&&sev!=='ochre'&&sev!=='urgent')sev='muted';
            badges.appendChild(mk('span','badge '+sev,item.stage_label||'分流中'));
            var ocls=item.outbound_cls||'muted';
            if(ocls!=='good'&&ocls!=='ochre'&&ocls!=='urgent')ocls='muted';
            badges.appendChild(mk('span','badge '+ocls,item.outbound_label||'—'));
            if(item.duration_ms!==null&&item.duration_ms!==undefined)badges.appendChild(mk('span','flow-detail-dur','耗时 '+Number(item.duration_ms)+'ms'));
            if(item.simulated)badges.appendChild(mk('span','badge muted','演示模拟'));
            head.appendChild(badges);
            var rBtn=mk('button','button button--quiet button--xs','重放此消息轨迹');
            rBtn.type='button';
            rBtn.addEventListener('click',function(){focusAndReplay(item);});
            head.appendChild(rBtn);
            detailCard.appendChild(head);
            var steps=mk('div','flow-detail-steps');
            var wps=item.waypoint_labels||[];
            wps.forEach(function(lbl,idx){
                if(idx>0){
                    var sp=mk('span','flow-step-sep','→');
                    sp.setAttribute('aria-hidden','true');
                    steps.appendChild(sp);
                }
                steps.appendChild(mk('span','flow-step-pill'+(idx===wps.length-1?' flow-step-pill--dest':''),lbl));
            });
            detailCard.appendChild(steps);
            var grid=mk('div','flow-detail-grid');
            var c1=mk('div','flow-detail-col');
            c1.appendChild(mk('span','flow-detail-label','读者原始消息'));
            c1.appendChild(mk('p','flow-detail-text',item.message_text||item.excerpt||'（空文本）'));
            var dl=mk('dl','flow-detail-facts');
            function addFact(k,v){
                if(!v)return;
                var d=mk('div','flow-fact');
                d.appendChild(mk('dt','',k));
                d.appendChild(mk('dd','',v));
                dl.appendChild(d);
            }
            var fltVal=(item.filter_label||'—')+(item.filter_reason_label?' · '+item.filter_reason_label:'');
            addFact('前置过滤',fltVal);
            addFact('最终去向',item.gate_label||'在途分诊中');
            if(item.decision_route_label){
                var dc=(item.decision_confidence!==null&&item.decision_confidence!==undefined)?('（置信度 '+Number(item.decision_confidence).toFixed(2)+'）'):'';
                addFact('决策路由',item.decision_route_label+dc);
            }
            if(item.preset_id)addFact('命中模板',item.preset_id);
            if(item.learned_rule_id!==null&&item.learned_rule_id!==undefined)addFact('自学习规则','已生效规则（免模型直返）');
            if(item.section_title)addFact('知识库出处','《'+item.section_title+'》'+(item.source_url?' · '+item.source_url:''));
            if(item.batch_message_count&&Number(item.batch_message_count)>1)addFact('合批消息','合并 '+Number(item.batch_message_count)+' 条连续消息');
            if(item.clarified_already)addFact('澄清上下文','本轮属于读者补充澄清后的续判');
            if(item.case_kind_label||item.staff_case_id){
                addFact('人工工单',(item.case_kind_label||'人工工单')+(item.case_status_label?' · '+item.case_status_label:''));
            }
            c1.appendChild(dl);
            grid.appendChild(c1);
            var c2=mk('div','flow-detail-col');
            c2.appendChild(mk('span','flow-detail-label','系统处理与回复内容'));
            var rep=item.reply_text||item.reply_excerpt||'';
            if(!rep){
                if(item.status==='in_flight')rep='（消息正在分诊处理中，尚未生成最终回复）';
                else if(item.gate_id==='gate_silent')rep='（已按规则静默归档，未向读者发送自动回复）';
                else rep='（暂无回复正文记录）';
            }
            c2.appendChild(mk('p','flow-detail-text flow-detail-reply',rep));
            grid.appendChild(c2);
            detailCard.appendChild(grid);
        }
        function applyNodeSelection(nid){
            selectedNode=(selectedNode===nid)?'':nid;
            var hasSel=!!selectedNode;
            var connectedNodes=Object.create(null);
            if(hasSel)connectedNodes[selectedNode]=1;
            Object.keys(edgeMeta).forEach(function(eid){
                var em=edgeMeta[eid];
                var hit=hasSel&&(em.from===selectedNode||em.to===selectedNode);
                if(hit){connectedNodes[em.from]=1;connectedNodes[em.to]=1;}
                em.g.classList.toggle('is-selected',hit);
                em.g.classList.toggle('is-dimmed',hasSel&&!hit);
            });
            Object.keys(nodePos).forEach(function(k){
                var g=nodePos[k].g;
                g.classList.toggle('is-selected',hasSel&&k===selectedNode);
                g.classList.toggle('is-dimmed',hasSel&&!connectedNodes[k]);
            });
            if(filterChip&&filterText){
                if(hasSel){
                    var titleEl=nodePos[selectedNode]&&nodePos[selectedNode].g.querySelector('.flow-gate-title,.flow-hub-title');
                    filterText.textContent='筛选节点：'+(titleEl?titleEl.textContent:selectedNode);
                    filterChip.hidden=false;
                }else{filterChip.hidden=true;}
            }
            renderStrip();
        }
        function spawnPulse(nodeId,tone){
            var np=nodePos[nodeId];
            if(!np)return;
            var c=elNS('circle','flow-pulse-ring flow-pulse-ring--'+(tone||'teal'));
            c.setAttribute('cx',String(np.x));
            c.setAttribute('cy',String(np.y));
            c.setAttribute('r','6');
            pulsesLayer.appendChild(c);
            pulses.push({el:c,progress:0,dur:680});
            if(np.g.classList.contains('flow-gate')){
                np.g.classList.add('is-landing');
                setTimeout(function(){np.g.classList.remove('is-landing');},Math.max(360,Math.round(920/speedMult)));
            }else{
                np.g.classList.add('is-lit');
                setTimeout(function(){np.g.classList.remove('is-lit');},Math.max(260,Math.round(560/speedMult)));
            }
            ensureLoop();
        }
        function buildPlaneTag(item){
            var line1=trimChars(item.excerpt||item.message_text||'新消息',13);
            var durPart=(item.duration_ms!==null&&item.duration_ms!==undefined)?(' · '+Number(item.duration_ms)+'ms'):'';
            var line2=trimChars((item.stage_label||'分流中')+durPart,22);
            var w1=measureTextPx(line1,10.0,6.0);
            var w2=measureTextPx(line2,8.8,5.2);
            var tagW=Math.max(100,Math.min(188,Math.ceil(Math.max(w1,w2)+18)));
            var tagG=elNS('g','flow-plane-tag');
            var bg=elNS('rect','flow-plane-tag-bg');
            bg.setAttribute('x',String(-tagW/2));
            bg.setAttribute('y','-40');
            bg.setAttribute('width',String(tagW));
            bg.setAttribute('height','28');
            bg.setAttribute('rx','5');
            var t1=elNS('text','flow-plane-tag-msg');
            t1.setAttribute('x','0');
            t1.setAttribute('y','-28');
            t1.setAttribute('text-anchor','middle');
            t1.textContent=line1;
            var t2=elNS('text','flow-plane-tag-sub');
            t2.setAttribute('x','0');
            t2.setAttribute('y','-16.5');
            t2.setAttribute('text-anchor','middle');
            t2.textContent=line2;
            tagG.appendChild(bg);
            tagG.appendChild(t1);
            tagG.appendChild(t2);
            return {g:tagG,bg:bg,t1:t1,t2:t2};
        }
        function updatePlaneTag(tag,item){
            var line1=trimChars(item.excerpt||item.message_text||'新消息',13);
            var durPart=(item.duration_ms!==null&&item.duration_ms!==undefined)?(' · '+Number(item.duration_ms)+'ms'):'';
            var line2=trimChars((item.stage_label||'分流中')+durPart,22);
            var w1=measureTextPx(line1,10.0,6.0);
            var w2=measureTextPx(line2,8.8,5.2);
            var tagW=Math.max(100,Math.min(188,Math.ceil(Math.max(w1,w2)+18)));
            tag.bg.setAttribute('x',String(-tagW/2));
            tag.bg.setAttribute('width',String(tagW));
            tag.t1.textContent=line1;
            tag.t2.textContent=line2;
        }
        function launchFlight(item,opts){
            opts=opts||{};
            if(!item||!item.edges||!item.edges.length)return;
            if(opts.focus){selectedSeq=item.seq||null;renderDetail(item);renderStrip();}
            if(item.seq){
                if(opts.replay){
                    for(var ri=activeFlights.length-1;ri>=0;ri--){
                        if(activeFlights[ri].seq===item.seq){
                            if(activeFlights[ri].g.parentNode)activeFlights[ri].g.parentNode.removeChild(activeFlights[ri].g);
                            if(activeFlights[ri].trail.parentNode)activeFlights[ri].trail.parentNode.removeChild(activeFlights[ri].trail);
                            activeFlights.splice(ri,1);
                        }
                    }
                }else{
                    for(var i=0;i<activeFlights.length;i++){
                        if(activeFlights[i].seq===item.seq&&!activeFlights[i].done&&item.status==='landed'){
                            var af=activeFlights[i];
                            var wasHolding=af.holding;
                            af.holding=false;
                            af.item=item;
                            if(wasHolding){
                                var nextSegs=[];
                                for(var j=af.edgesDone;j<item.edges.length;j++){
                                    var p=pathCache[item.edges[j]];
                                    if(p)nextSegs.push({eid:item.edges[j],path:p,len:p.getTotalLength(),
                                        to:(edgeMeta[item.edges[j]]&&edgeMeta[item.edges[j]].to)||''});
                                }
                                af.segs=nextSegs;
                                af.segIdx=0;
                                af.segProgress=0;
                            }else{
                                for(var k=af.segs.length;k<item.edges.length;k++){
                                    var pk=pathCache[item.edges[k]];
                                    if(pk)af.segs.push({eid:item.edges[k],path:pk,len:pk.getTotalLength(),
                                        to:(edgeMeta[item.edges[k]]&&edgeMeta[item.edges[k]].to)||''});
                                }
                            }
                            af.tone=item.tone||af.tone;
                            af.updateTone(af.tone);
                            updatePlaneTag(af.tag,item);
                            renderDetail(item);
                            ensureLoop();
                            return;
                        }
                    }
                }
            }
            var segs=[];
            item.edges.forEach(function(eid){
                var p=pathCache[eid];
                if(p)segs.push({eid:eid,path:p,len:p.getTotalLength(),to:(edgeMeta[eid]&&edgeMeta[eid].to)||''});
            });
            if(!segs.length)return;
            var tone=item.tone||'teal';
            var trail=elNS('polyline','flow-contrail flow-contrail--'+tone);
            trailsLayer.appendChild(trail);
            var g=elNS('g','flow-plane flow-plane--'+tone);
            var body=elNS('path','flow-plane-shape');
            body.setAttribute('d',PLANE_D);
            var planeWrap=elNS('g','flow-plane-rot');
            planeWrap.appendChild(body);
            var tag=buildPlaneTag(item);
            g.appendChild(planeWrap);
            g.appendChild(tag.g);
            var p0=segs[0].path.getPointAtLength(0);
            g.setAttribute('transform','translate('+p0.x.toFixed(1)+','+p0.y.toFixed(1)+')');
            aircraftLayer.appendChild(g);
            var fObj={
                seq:item.seq||0,item:item,tone:tone,g:g,planeWrap:planeWrap,tag:tag,trail:trail,
                segs:segs,segIdx:0,edgesDone:0,segProgress:0,pts:[],
                holding:false,holdAngle:0,holdNode:item.hold_node||'',done:false,fadeProgress:0,
                updateTone:function(t){
                    g.setAttribute('class','flow-plane flow-plane--'+t);
                    trail.setAttribute('class','flow-contrail flow-contrail--'+t);
                }
            };
            activeFlights.push(fObj);
            spawnPulse('inbound',tone);
            if(segs[0]&&edgeMeta[segs[0].eid])edgeMeta[segs[0].eid].g.classList.add('is-hot');
            if(!opts.quiet)renderDetail(item);
            ensureLoop();
        }
        function tick(now){
            rafId=0;
            var dt=(lastTickNow&&typeof now==='number')?Math.min(80,Math.max(0,now-lastTickNow)):16;
            if(typeof now==='number')lastTickNow=now;
            var hotEdges=Object.create(null);
            for(var i=activeFlights.length-1;i>=0;i--){
                var f=activeFlights[i];
                if(f.done){
                    f.fadeProgress=Math.min(1,f.fadeProgress+(dt/480)*Math.max(0.5,speedMult));
                    f.g.setAttribute('opacity',String((1-f.fadeProgress).toFixed(3)));
                    f.trail.setAttribute('opacity',String((0.72*(1-f.fadeProgress)).toFixed(3)));
                    if(f.fadeProgress>=1){
                        if(f.g.parentNode)f.g.parentNode.removeChild(f.g);
                        if(f.trail.parentNode)f.trail.parentNode.removeChild(f.trail);
                        activeFlights.splice(i,1);
                    }
                    continue;
                }
                if(f.holding){
                    var np=nodePos[f.holdNode||'scheduler'];
                    if(!np){f.done=true;continue;}
                    f.holdAngle+=(dt/1250)*Math.PI*2*speedMult;
                    var ox=np.x+Math.cos(f.holdAngle)*22,oy=np.y+Math.sin(f.holdAngle)*22;
                    var deg=(f.holdAngle+Math.PI/2)*(180/Math.PI);
                    f.g.setAttribute('transform','translate('+ox.toFixed(1)+','+oy.toFixed(1)+')');
                    f.planeWrap.setAttribute('transform','rotate('+deg.toFixed(1)+') scale(0.92)');
                    f.pts.push(ox.toFixed(1)+','+oy.toFixed(1));
                    if(f.pts.length>18)f.pts.shift();
                    f.trail.setAttribute('points',f.pts.join(' '));
                    continue;
                }
                var seg=f.segs[f.segIdx];
                if(!seg){f.done=true;continue;}
                hotEdges[seg.eid]=1;
                var segDur=Math.max(520,Math.min(1040,seg.len*2.35));
                f.segProgress=Math.min(1,f.segProgress+(dt/segDur)*speedMult);
                var t=f.segProgress;
                var ease=t<0.5?2*t*t:1-Math.pow(-2*t+2,2)/2;
                var dist=seg.len*ease;
                var pt=seg.path.getPointAtLength(dist);
                var pt2=seg.path.getPointAtLength(Math.min(seg.len,dist+2));
                var pt1=seg.path.getPointAtLength(Math.max(0,dist-2));
                var deg=Math.atan2(pt2.y-pt1.y,pt2.x-pt1.x)*(180/Math.PI);
                f.g.setAttribute('transform','translate('+pt.x.toFixed(1)+','+pt.y.toFixed(1)+')');
                f.planeWrap.setAttribute('transform','rotate('+deg.toFixed(1)+')');
                f.pts.push(pt.x.toFixed(1)+','+pt.y.toFixed(1));
                if(f.pts.length>20)f.pts.shift();
                f.trail.setAttribute('points',f.pts.join(' '));
                if(t>=1){
                    f.edgesDone+=1;
                    if(seg.to)spawnPulse(seg.to,f.tone);
                    f.segIdx+=1;
                    f.segProgress=0;
                    if(f.segIdx>=f.segs.length){
                        if(f.item.status==='in_flight'&&f.holdNode){f.holding=true;f.holdAngle=0;}
                        else{f.done=true;f.fadeProgress=0;}
                    }
                }
            }
            Object.keys(edgeMeta).forEach(function(eid){edgeMeta[eid].g.classList.toggle('is-hot',!!hotEdges[eid]);});
            for(var pIdx=pulses.length-1;pIdx>=0;pIdx--){
                var pr=pulses[pIdx];
                pr.progress=Math.min(1,pr.progress+(dt/pr.dur)*Math.max(0.5,speedMult));
                var pe=1-Math.pow(1-pr.progress,3);
                pr.el.setAttribute('r',(6+pe*20).toFixed(1));
                pr.el.setAttribute('opacity',(0.78*(1-pr.progress)).toFixed(3));
                if(pr.progress>=1){
                    if(pr.el.parentNode)pr.el.parentNode.removeChild(pr.el);
                    pulses.splice(pIdx,1);
                }
            }
            if(activeFlights.length||pulses.length){rafId=requestAnimationFrame(tick);}else{lastTickNow=0;}
        }
        function ensureLoop(){if(!rafId){lastTickNow=0;rafId=requestAnimationFrame(tick);}}
        function renderStrip(){
            if(!stripList)return;
            var focusedSeq='';
            var focused=document.activeElement;
            if(focused&&focused.getAttribute)focusedSeq=focused.getAttribute('data-replay-seq')||'';
            var visible=[];
            for(var i=0;i<flightOrder.length&&visible.length<12;i++){
                var it=flightsBySeq[String(flightOrder[i])];
                if(!it)continue;
                if(selectedNode&&(it.waypoints||[]).indexOf(selectedNode)<0&&it.gate_id!==selectedNode)continue;
                visible.push(it);
            }
            while(stripList.firstChild)stripList.removeChild(stripList.firstChild);
            if(!visible.length){
                stripList.hidden=true;
                if(emptyNote){
                    emptyNote.hidden=false;
                    emptyNote.textContent=selectedNode?'该节点暂无近期匹配消息，点击「×」清除筛选。':'当前暂无入站消息；新消息到达时将自动从左侧入站口起飞，也可点击上方「模拟试飞」预览全部 7 条处理航路。';
                }
                return;
            }
            stripList.hidden=false;
            if(emptyNote)emptyNote.hidden=true;
            visible.forEach(function(it){
                var seq=String(it.seq);
                var li=mk('li','flow-strip-item'+(it.status==='in_flight'?' is-in-flight':'')+(selectedSeq===it.seq?' is-active':''));
                li.setAttribute('data-seq',seq);
                li.setAttribute('data-gate',it.gate_id||'');
                var summary=mk('button','flow-strip-row');
                summary.type='button';
                summary.setAttribute('data-replay-seq',seq);
                summary.appendChild(mk('time','flow-strip-time',it.time_hms||'--:--:--'));
                summary.appendChild(mk('span','flow-strip-msg',it.excerpt||it.message_text||''));
                var sev=it.severity||'muted';
                if(sev!=='good'&&sev!=='ochre'&&sev!=='urgent')sev='muted';
                var stageLabel=it.stage_label||'';
                if(it.outbound_status==='failed'||it.outbound_status==='unknown'){sev=it.outbound_cls;stageLabel=it.outbound_label;}
                var stWrap=mk('span','flow-strip-stage');
                stWrap.appendChild(mk('span','badge '+sev,stageLabel));
                summary.appendChild(stWrap);
                summary.addEventListener('click',function(){focusAndReplay(it);});
                li.appendChild(summary);
                stripList.appendChild(li);
            });
            if(focusedSeq){
                [].slice.call(stripList.querySelectorAll('.flow-strip-row')).some(function(row){
                    if(row.getAttribute('data-replay-seq')===focusedSeq&&typeof row.focus==='function'){row.focus();return true;}
                    return false;
                });
            }
        }
        function replayRecent(){
            if(focusTimer){clearTimeout(focusTimer);focusTimer=0;}
            clearTimers(simTimers);
            clearTimers(bootTimers);
            var list=[];
            for(var i=0;i<flightOrder.length&&list.length<5;i++){
                var it=flightsBySeq[String(flightOrder[i])];
                if(it)list.push(it);
            }
            if(!list.length){runDemoWave();return;}
            var gap=Math.max(240,Math.round(780/speedMult));
            list.reverse().forEach(function(it,idx){
                simTimers.push(setTimeout(function(){launchFlight(it,{replay:true,quiet:idx<list.length-1});},idx*gap));
            });
        }
        function runDemoWave(){
            if(focusTimer){clearTimeout(focusTimer);focusTimer=0;}
            clearTimers(simTimers);
            clearTimers(bootTimers);
            var gap=Math.max(220,Math.round(680/speedMult));
            SIM_FLIGHTS.forEach(function(it,idx){
                simTimers.push(setTimeout(function(){launchFlight(it,{quiet:false});},idx*gap));
            });
        }
        function applyArrivals(items,delay,refreshHistory){
            var outboundChanged=false;
            if(refreshHistory)items.reverse();
            var arrived=items.filter(function(it){
                if(refreshHistory&&(it.seq>latestSeq||Number(it.run_id||0)>latestRunId))return false;
                var prev=flightsBySeq[String(it.seq)];
                if(!prev||prev.run_id!==it.run_id||prev.stage_label!==it.stage_label||prev.gate_id!==it.gate_id)return true;
                if(prev.outbound_status!==it.outbound_status){
                    upsertFlight(it);
                    outboundChanged=true;
                    if(currentDetailItem&&currentDetailItem.seq===it.seq)renderDetail(it);
                }
                return false;
            });
            if(arrived.length){
                var gap=Math.max(160,Math.round(380/speedMult));
                arrived.forEach(function(it,idx){
                    upsertFlight(it);
                    setTimeout(function(){
                        if(document.getElementById('flow-radar-panel')===panel)launchFlight(flightsBySeq[String(it.seq)]||it,{focus:idx===arrived.length-1});
                    },delay);
                    delay+=gap;
                });
            }
            if(outboundChanged||arrived.length)renderStrip();
            return delay;
        }
        function canPoll(){
            return liveOn&&!document.hidden&&document.getElementById('flow-radar-panel')===panel;
        }
        async function fetchFeed(query){
            var res=await fetch(feedUrl+'?limit=20'+query,{credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}});
            if(!res.ok)throw new Error('http '+res.status);
            return res.json();
        }
        async function pollFeed(){
            if(inFlightPoll||!canPoll())return;
            inFlightPoll=true;
            try{
                var after='&after_seq='+latestSeq+'&after_run_id='+latestRunId;
                var data,delay=0;
                do{
                    data=await fetchFeed(after+nextPageQuery);
                    if(!canPoll())return;
                    updateCountsUI(data.counts,data.active_batches);
                    delay=applyArrivals(data.items||[],delay);
                    nextPageQuery=data.has_more?'&through_seq='+data.latest_seq+'&through_run_id='+data.latest_run_id+'&page_after_seq='+data.next_page_after_seq:'';
                }while(nextPageQuery);
                latestSeq=Math.max(latestSeq,Number(data.latest_seq||0));
                latestRunId=Math.max(latestRunId,Number(data.latest_run_id||0));
                // Outbound rows can change without advancing either feed cursor.
                var refreshCounts=++polls%4===0;
                if(refreshCounts||flightOrder.some(function(seq,idx){
                    if(idx>=20)return false;
                    var status=flightsBySeq[String(seq)].outbound_status;
                    return status==='pending'||status==='sending';
                })){
                    data=await fetchFeed(refreshCounts?'':'&include_counts=0');
                    if(!canPoll())return;
                    updateCountsUI(data.counts,data.active_batches);
                    applyArrivals(data.items||[],delay,true);
                }
                var ts=data.snapshot_at_utc8?String(data.snapshot_at_utc8).slice(-8):'实时';
                setLiveState('live','实时追踪 · '+ts);
            }catch(e){if(canPoll())setLiveState('error','轮询异常，稍后重试');}
            finally{inFlightPoll=false;}
        }
        if(speedGroup){
            [].slice.call(speedGroup.querySelectorAll('.flow-speed-btn')).forEach(function(btn){
                btn.addEventListener('click',function(){applySpeed(btn.getAttribute('data-speed')||'1');});
            });
        }
        Object.keys(nodePos).forEach(function(nid){
            var g=nodePos[nid].g;
            g.addEventListener('click',function(){applyNodeSelection(nid);});
            g.addEventListener('keydown',function(e){
                if(e.key==='Enter'||e.key===' '){e.preventDefault();applyNodeSelection(nid);}
            });
        });
        if(filterClear)filterClear.addEventListener('click',function(){if(selectedNode)applyNodeSelection(selectedNode);});
        if(liveBtn)liveBtn.addEventListener('click',function(){
            liveOn=!liveOn;
            liveBtn.setAttribute('aria-pressed',liveOn?'true':'false');
            liveBtn.textContent=liveOn?'实时追踪':'已暂停';
            setLiveState(liveOn?'live':'paused',liveOn?'实时追踪已恢复':'实时追踪已暂停');
            if(liveOn)pollFeed();
        });
        if(replayBtn)replayBtn.addEventListener('click',replayRecent);
        if(demoBtn)demoBtn.addEventListener('click',runDemoWave);
        applySpeed(speedMult);
        if(currentDetailItem)renderDetail(currentDetailItem);
        renderStrip();
        setLiveState('live','实时追踪 · 2.5s');
        if(flightOrder.length){
            var boot=[];
            for(var b=0;b<flightOrder.length&&b<4;b++){
                var bi=flightsBySeq[String(flightOrder[b])];
                if(bi)boot.push(bi);
            }
            var bootGap=Math.max(240,Math.round(700/speedMult));
            boot.reverse().forEach(function(it,idx){
                bootTimers.push(setTimeout(function(){launchFlight(it,{quiet:idx<boot.length-1});},100+idx*bootGap));
            });
        }
        pollTimer=setInterval(pollFeed,2500);
    }
    if(typeof window!=='undefined'&&window.addEventListener){
        window.addEventListener('dashboard:content-swapped',init);
        document.addEventListener('visibilitychange',function(){
            if(!document.hidden&&mountedPanel&&
            !document.getElementById('flow-radar-panel')){stopAll();mountedPanel=null;}
        });
    }
    init();
})();
